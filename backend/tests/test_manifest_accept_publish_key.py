"""Accepting a held manifest replacement with a publish key."""

from __future__ import annotations

import shutil
from dataclasses import replace
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app.modules.auth.models import User
from app.modules.catalog.collections.models import Collection, CollectionDataset
from app.modules.catalog.datasets.api.refresh_acceptance import (
    dispatch_upload_acceptance,
)
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.write_recheck import PUBLIC_VISIBILITY_DENIED
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.request_credential import (
    _SESSION_KEY,
    ApiKeyCredential,
    record_api_key,
)
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import apply_manifest
from app.processing.ingest.manifest_sources import manifest_dataset_fingerprint
from tests.factories import create_user
from tests.test_manifest_blocked_reapply import _KEY, _held_apply
from tests.test_manifest_reapply_publication import (
    _entry,
    _http_request,
    _reupload_task,
    _run_worker,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]


async def _hold(session, *, record: tuple[str, str], **held_metadata):
    """A held replacement whose entry asks for ``held_metadata``, over a
    dataset whose record is ``record``. The fixture's admin applies from local
    staging; the run counts as read from a raw seed source only when
    ``held_metadata`` says so."""
    held = await _held_apply(session)
    job = await session.get(IngestJob, held.job_id)
    job.user_metadata = {
        **{k: v for k, v in job.user_metadata.items() if k != "admitted_raw_source"},
        **held_metadata,
    }
    record_id = select(Dataset.record_id).where(Dataset.id == held.dataset_id)
    await session.execute(
        update(Record)
        .where(Record.id == record_id.scalar_subquery())
        .values(visibility=record[0], record_status=record[1])
    )
    await session.commit()
    return held


async def _accept(session, held, *, publish_key: bool, before_worker=None) -> IngestJob:
    """Accept the held run, as a publish key or not, and run its worker,
    awaiting ``before_worker()`` in between. Raises what the accept refuses
    with."""
    dataset = (
        await session.execute(
            select(Dataset)
            .options(selectinload(Dataset.record))
            .where(Dataset.id == held.dataset_id)
        )
    ).scalar_one()
    if publish_key:
        record_api_key(
            session,
            ApiKeyCredential(id=uuid.uuid4(), scope="publish", dataset_id=None),
        )
    defer = AsyncMock()
    try:
        with patch(
            "app.modules.catalog.datasets.api.refresh_acceptance.defer_async_with_tenant",
            new=defer,
        ):
            accepted = await dispatch_upload_acceptance(
                session,
                dataset=dataset,
                dataset_id=held.dataset_id,
                user=held.user,
                run_id=held.run_id,
                token=None,
            )
    finally:
        session.info.pop(_SESSION_KEY, None)
    if before_worker is not None:
        await before_worker()
    task = SimpleNamespace(defer_async=SimpleNamespace(await_args=defer.await_args))
    await _run_worker(task)
    return (
        await session.execute(
            select(IngestJob)
            .where(IngestJob.id == accepted.job_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _record(session, dataset_id) -> tuple[str, str]:
    return tuple(
        (
            await session.execute(
                select(Record.visibility, Record.record_status)
                .join(Dataset, Dataset.record_id == Record.id)
                .where(Dataset.id == dataset_id)
                .execution_options(populate_existing=True)
            )
        ).one()
    )


def _v2(**metadata) -> dict:
    """What a version 2 apply stores besides what the held fixture has."""
    return {"manifest_version": "2", **metadata}


async def test_a_publish_key_accepting_a_held_v2_narrowing_applies_it(
    test_db_session, clean_tables
):
    held = await _hold(
        test_db_session,
        record=("public", "published"),
        **_v2(visibility="private", manifest_requested_visibility="private"),
    )

    job = await _accept(test_db_session, held, publish_key=True)

    assert (job.status, job.error_message) == ("complete", None)
    assert uuid.UUID(job.user_metadata["admitted_publish_key"])
    assert await _record(test_db_session, held.dataset_id) == ("private", "published")


async def test_a_publish_key_accepting_a_held_v2_widening_keeps_the_level(
    test_db_session, clean_tables
):
    """As the key's own apply of it would: the data is replaced and the
    dataset keeps its level."""
    held = await _hold(
        test_db_session,
        record=("private", "published"),
        **_v2(visibility="internal", manifest_requested_visibility="internal"),
    )

    job = await _accept(test_db_session, held, publish_key=True)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, held.dataset_id) == ("private", "published")
    assert {
        "kind": "manifest_widening_kept",
        "details": {"visibility": "internal"},
    } in job.user_metadata["warnings"]


@pytest.mark.parametrize("publish_key", [False, True], ids=["session", "key"])
async def test_an_accept_after_a_narrowing_holds_back_the_planned_groups(
    test_db_session, clean_tables, publish_key
):
    """The apply shared an internal dataset with a group, which changed no
    audience; the dataset was made private before anyone accepted."""
    from app.modules.auth.models import Group, GroupMember
    from app.modules.catalog.datasets.domain.models import DatasetGroupGrant

    held = await _hold(test_db_session, record=("private", "published"))
    group = Group(name=f"grp-{uuid.uuid4().hex[:8]}")
    test_db_session.add(group)
    await test_db_session.flush()
    group_id = group.id
    test_db_session.add(GroupMember(group_id=group_id, user_id=held.user.id))
    job_row = await test_db_session.get(IngestJob, held.job_id)
    job_row.user_metadata = {
        **job_row.user_metadata,
        **_v2(
            manifest_groups=[str(group_id)],
            manifest_groups_planned_from="internal",
        ),
    }
    await test_db_session.commit()

    job = await _accept(test_db_session, held, publish_key=publish_key)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, held.dataset_id) == ("private", "published")
    granted = await test_db_session.scalars(
        select(DatasetGroupGrant.group_id).where(
            DatasetGroupGrant.dataset_id == held.dataset_id
        )
    )
    assert list(granted) == []
    assert {
        "kind": "manifest_groups_left_off",
        "details": {"group_ids": [str(group_id)], "reason": "held_back"},
    } in job.user_metadata["warnings"]


async def test_a_publish_key_accepting_a_held_v1_run_keeps_the_publication(
    test_db_session, clean_tables
):
    """Version 1: the held entry may be another credential's, so the dataset
    keeps its visibility and status, and no key limits are recorded."""
    held = await _hold(test_db_session, record=("private", "draft"))

    job = await _accept(test_db_session, held, publish_key=True)

    assert (job.status, job.error_message) == ("complete", None)
    assert "admitted_publish_key" not in job.user_metadata
    assert await _record(test_db_session, held.dataset_id) == ("private", "draft")


async def test_a_publish_key_accepting_a_now_public_draft_falls_back(
    test_db_session, clean_tables
):
    """The entry kept the visibility and asked to publish; the dataset became
    a public draft meanwhile, which a key may not publish."""
    held = await _hold(
        test_db_session,
        record=("public", "draft"),
        **_v2(manifest_public_fallback="internal"),
    )
    job_row = await test_db_session.get(IngestJob, held.job_id)
    job_row.user_metadata = {
        k: v for k, v in job_row.user_metadata.items() if k != "visibility"
    }
    await test_db_session.commit()

    job = await _accept(test_db_session, held, publish_key=True)

    assert (job.status, job.error_message) == ("complete", None)
    assert [w["kind"] for w in job.user_metadata["warnings"]] == [
        "manifest_public_fallback"
    ]
    assert await _record(test_db_session, held.dataset_id) == ("internal", "published")


class _Restriction:
    """``restrict_public_visibility``, switched by the test."""

    on = False

    async def get(self, _db):
        return self.on

    get_uncached = get


@pytest.fixture
def _restriction(monkeypatch) -> _Restriction:
    import app.core.persistent_config as pc

    restriction = _Restriction()
    monkeypatch.setattr(pc, "RESTRICT_PUBLIC_VISIBILITY", restriction)
    return restriction


async def _owned_by_an_editor(client, session, admin_auth_header, held):
    _, user_id = await create_user(client, admin_auth_header, "editor")
    editor = await session.get(User, uuid.UUID(user_id))
    record_id = select(Dataset.record_id).where(Dataset.id == held.dataset_id)
    await session.execute(
        update(Record)
        .where(Record.id == record_id.scalar_subquery())
        .values(created_by=editor.id)
    )
    await session.commit()
    return replace(held, user=editor)


async def _consumed(session, run_id) -> bool:
    verification = await session.scalar(
        select(DatasetRefreshRun.verification)
        .where(DatasetRefreshRun.id == run_id)
        .execution_options(populate_existing=True)
    )
    return "acceptance_consumed_by_run_id" in verification


async def test_an_owner_cannot_accept_a_held_v1_public_once_public_is_restricted(
    client, test_db_session, admin_auth_header, clean_tables, _restriction
):
    """Held while anyone could set public; the restriction was turned on
    before the non-admin owner accepted. Nothing changes until it is off."""
    held = await _hold(
        test_db_session, record=("private", "draft"), visibility="public"
    )
    held = await _owned_by_an_editor(client, test_db_session, admin_auth_header, held)
    version = await test_db_session.scalar(
        select(Dataset.current_version).where(Dataset.id == held.dataset_id)
    )
    _restriction.on = True

    with pytest.raises(HTTPException) as refused:
        await _accept(test_db_session, held, publish_key=False)

    assert refused.value.status_code == 403
    assert refused.value.detail == PUBLIC_VISIBILITY_DENIED
    assert await _record(test_db_session, held.dataset_id) == ("private", "draft")
    assert version == await test_db_session.scalar(
        select(Dataset.current_version)
        .where(Dataset.id == held.dataset_id)
        .execution_options(populate_existing=True)
    )
    assert not await _consumed(test_db_session, held.run_id)

    _restriction.on = False
    job = await _accept(test_db_session, held, publish_key=False)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, held.dataset_id) == ("public", "published")


async def test_an_admin_accepts_a_held_v1_public_while_public_is_restricted(
    test_db_session, clean_tables, _restriction
):
    """The worker checks again that the accepter is still an admin."""
    held = await _hold(
        test_db_session, record=("private", "draft"), visibility="public"
    )
    _restriction.on = True

    job = await _accept(test_db_session, held, publish_key=False)

    assert (job.status, job.error_message) == ("complete", None)
    assert job.user_metadata["admitted_public_visibility"] is True
    assert await _record(test_db_session, held.dataset_id) == ("public", "published")


async def test_a_held_v1_run_carrying_no_public_is_accepted_while_public_is_restricted(
    client, test_db_session, admin_auth_header, clean_tables, _restriction
):
    held = await _hold(
        test_db_session, record=("private", "draft"), visibility="internal"
    )
    held = await _owned_by_an_editor(client, test_db_session, admin_auth_header, held)
    _restriction.on = True

    job = await _accept(test_db_session, held, publish_key=False)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, held.dataset_id) == (
        "internal",
        "published",
    )


async def _someone_elses_collection(client, session, admin_auth_header) -> Collection:
    _, other_id = await create_user(client, admin_auth_header, "editor")
    other = await session.get(User, uuid.UUID(other_id))
    collection = Collection(name=f"theirs-{uuid.uuid4().hex[:8]}", created_by=other.id)
    session.add(collection)
    await session.commit()
    return collection


@pytest.mark.parametrize(
    "publish_key,joins", [(True, False), (False, True)], ids=["key", "full"]
)
async def test_an_accepted_run_joins_another_users_collection_only_without_a_key(
    client, test_db_session, admin_auth_header, clean_tables, publish_key, joins
):
    """An admin reaches other people's collections; their publish key doesn't."""
    collection = await _someone_elses_collection(
        client, test_db_session, admin_auth_header
    )
    held = await _hold(
        test_db_session,
        record=("private", "draft"),
        **_v2(manifest_collection_id=str(collection.id)),
    )

    job = await _accept(test_db_session, held, publish_key=publish_key)

    assert (job.status, job.error_message) == ("complete", None)
    member = await test_db_session.scalar(
        select(CollectionDataset.dataset_id).where(
            CollectionDataset.collection_id == collection.id
        )
    )
    assert (member == held.dataset_id) is joins
    warnings = [w["kind"] for w in (job.user_metadata or {}).get("warnings", [])]
    assert ("manifest_collection_refused" in warnings) is not joins


# ---------------------------------------------------------------------------
# Re-applying an unchanged entry whose replacement is held
# ---------------------------------------------------------------------------


def _v2_resurveyed(**extra) -> ManifestApplyRequest:
    """The held fixture's entry, in version 2, naming public."""
    entry = _entry(_KEY, title="Resurveyed roads", intent="published")
    return ManifestApplyRequest.model_validate(
        {
            "manifest_version": "2",
            "client": {"id": "geolens-qgis", "version": "0.2.0"},
            "catalog": {"title": "Manifest catalog"},
            "datasets": [{**entry, "visibility": "public"}],
            **extra,
        }
    )


async def _held_v2(session, **stored):
    """A held replacement of the version 2 entry, storing ``stored``."""
    held = await _hold(
        session,
        record=("private", "draft"),
        **_v2(manifest_requested_visibility="public", **stored),
    )
    job = await session.get(IngestJob, held.job_id)
    job.user_metadata = {
        **job.user_metadata,
        "manifest_fingerprint": manifest_dataset_fingerprint(
            _v2_resurveyed().datasets[0]
        ),
    }
    await session.commit()
    return held


async def _reapply(session, held, request):
    with _reupload_task() as task:
        response = await apply_manifest(session, request, held.user, _http_request())
    return response.results[0], task


def _restricted():
    async def gate(db, user, visibility, **kwargs):
        if visibility == "public":
            raise HTTPException(status_code=403, detail="restricted")

    return patch(
        "app.modules.catalog.authorization.check_public_visibility_allowed",
        new=AsyncMock(side_effect=gate),
    )


async def _stored(session, job_id) -> dict:
    return (
        await session.execute(
            select(IngestJob.user_metadata)
            .where(IngestJob.id == job_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def test_an_unchanged_held_v2_entry_deciding_the_same_reports_it_blocked(
    test_db_session, clean_tables
):
    held = await _held_v2(test_db_session, visibility="public")

    result, task = await _reapply(test_db_session, held, _v2_resurveyed())

    assert (result.action, result.run_id) == ("blocked", held.run_id), result
    task.defer_async.assert_not_awaited()


async def test_a_held_public_entry_reapplied_under_the_restriction_queues_internal(
    test_db_session, clean_tables
):
    """The re-apply decides otherwise, so it is queued past the hold and the
    response matches its job. The superseded run, accepted later, is judged
    for the accepter: still refused public, and it stored no fallback, so the
    accept is refused and the dataset is left as it was."""
    held = await _held_v2(test_db_session, visibility="public")

    with _restricted():
        result, task = await _reapply(
            test_db_session, held, _v2_resurveyed(public_fallback="internal")
        )
        assert result.action == "update", result
        assert [(m.code, m.severity) for m in result.messages] == [("A020", "warning")]
        queued = await _stored(test_db_session, result.job_id)
        assert (queued["visibility"], queued["manifest_public_fallback"]) == (
            "internal",
            "internal",
        )

        with pytest.raises(HTTPException) as refused:
            await _accept(test_db_session, held, publish_key=False)
        assert refused.value.status_code == 403
        assert "public" in str(refused.value.detail).lower()
        assert await _record(test_db_session, held.dataset_id) == ("private", "draft")

        # The run the re-apply queued is held for the same dropped column;
        # accepting it publishes what the response said.
        await _run_worker(task)
        run_id = await test_db_session.scalar(
            select(DatasetRefreshRun.id)
            .where(DatasetRefreshRun.ingest_job_id == result.job_id)
            .execution_options(populate_existing=True)
        )
        accepted = await _accept(
            test_db_session, replace(held, run_id=run_id), publish_key=False
        )

    assert (accepted.status, accepted.error_message) == ("complete", None)
    assert await _record(test_db_session, held.dataset_id) == (
        "internal",
        "published",
    )


@pytest.mark.parametrize(
    "stored",
    [
        {"visibility": "internal"},
        {"visibility": "public", "admitted_publish_key": "k"},
    ],
    ids=["fallback-then-public", "key-then-signed-in"],
)
async def test_a_held_entry_decided_otherwise_now_is_queued_past_the_hold(
    test_db_session, clean_tables, stored
):
    """Held internal by a fallback, then named public with nothing refusing
    it; or held by a publish key, then applied by its owner signed in."""
    held = await _held_v2(test_db_session, **stored)

    result, task = await _reapply(test_db_session, held, _v2_resurveyed())

    assert result.action == "update", result
    task.defer_async.assert_awaited_once()
    queued = await _stored(test_db_session, result.job_id)
    assert queued["visibility"] == "public"
    assert "admitted_publish_key" not in queued


async def test_a_held_v1_run_is_not_reused_by_a_v2_apply(test_db_session, clean_tables):
    """The versions decide visibility differently, so the entry is queued past
    the hold rather than reporting the v1 run as its own."""
    held = await _hold(test_db_session, record=("private", "draft"))
    job = await test_db_session.get(IngestJob, held.job_id)
    job.user_metadata = {
        **job.user_metadata,
        "manifest_fingerprint": manifest_dataset_fingerprint(
            _v2_resurveyed().datasets[0]
        ),
    }
    await test_db_session.commit()

    result, task = await _reapply(test_db_session, held, _v2_resurveyed())

    assert result.action == "update", result
    task.defer_async.assert_awaited_once()


async def test_a_held_entry_reapplied_keeps_its_a020_warning(
    test_db_session, clean_tables
):
    """Held internal by the fallback, then applied again the same way."""
    held = await _held_v2(
        test_db_session, visibility="internal", manifest_public_fallback="internal"
    )

    with _restricted():
        result, task = await _reapply(
            test_db_session, held, _v2_resurveyed(public_fallback="internal")
        )

    assert (result.action, result.run_id) == ("blocked", held.run_id), result
    assert [(m.code, m.severity) for m in result.messages] == [("A020", "warning")]
    task.defer_async.assert_not_awaited()


async def test_a_held_entry_reapplied_after_an_edit_carries_a053(
    test_db_session, clean_tables
):
    held = await _held_v2(test_db_session)
    completed = (
        await test_db_session.execute(
            select(IngestJob).where(
                IngestJob.dataset_id == held.dataset_id,
                IngestJob.status == "complete",
            )
        )
    ).scalar_one()
    completed.user_metadata = {
        **completed.user_metadata,
        "manifest_tile_cache_version": 1,
    }
    await test_db_session.execute(
        update(Dataset)
        .where(Dataset.id == held.dataset_id)
        .values(tile_cache_version=2)
    )
    await test_db_session.commit()

    result, task = await _reapply(test_db_session, held, _v2_resurveyed())

    assert (result.action, result.run_id) == ("blocked", held.run_id), result
    assert [(m.code, m.severity) for m in result.messages] == [("A053", "warning")]
    assert "Accepting the held replacement overwrites" in result.messages[0].message
    assert "queued replacement" not in result.messages[0].message
    task.defer_async.assert_not_awaited()


async def test_an_accepted_run_with_attributes_needs_edit_metadata_when_it_publishes(
    test_db_session, clean_tables, monkeypatch
):
    from app.modules.auth import permissions

    held = await _hold(
        test_db_session,
        record=("private", "draft"),
        **_v2(manifest_attributes=[{"source_name": "name", "title": "Place"}]),
    )
    effective = permissions.get_effective_permissions

    async def narrowed(db):
        matrix = await effective(db)
        matrix["admin"]["edit_metadata"] = False
        return matrix

    # Accepted while held, revoked before the publish.
    real_run_worker = _run_worker

    async def revoke_then_run(task):
        monkeypatch.setattr(permissions, "get_effective_permissions", narrowed)
        await real_run_worker(task)

    monkeypatch.setattr(
        "tests.test_manifest_accept_publish_key._run_worker", revoke_then_run
    )
    job = await _accept(test_db_session, held, publish_key=False)

    assert job.status == "failed"
    assert "can no longer modify this dataset" in job.error_message
    assert await _record(test_db_session, held.dataset_id) == ("private", "draft")


@pytest.mark.parametrize(
    "version,name",
    [
        ("2", "app.ingest.tasks.reupload_manifest_v2_file"),
        ("1", "app.ingest.tasks.reupload_verified_file"),
    ],
    ids=["v2", "v1"],
)
async def test_an_accepted_run_is_queued_under_its_versions_task_name(
    test_db_session, clean_tables, version, name
):
    held = await _hold(
        test_db_session,
        record=("private", "draft"),
        **(_v2() if version == "2" else {}),
    )
    dataset = (
        await test_db_session.execute(
            select(Dataset)
            .options(selectinload(Dataset.record))
            .where(Dataset.id == held.dataset_id)
        )
    ).scalar_one()
    defer = AsyncMock()
    with patch(
        "app.modules.catalog.datasets.api.refresh_acceptance.defer_async_with_tenant",
        new=defer,
    ):
        await dispatch_upload_acceptance(
            test_db_session,
            dataset=dataset,
            dataset_id=held.dataset_id,
            user=held.user,
            run_id=held.run_id,
            token=None,
        )

    assert defer.await_args.args[0].name == name


async def test_an_owner_accepting_a_publish_keys_held_run_is_judged_as_the_owner(
    test_db_session, clean_tables
):
    """The accept is the owner's act: the key's limits don't follow the run.
    The key's entry kept the visibility and asked to publish; the owner made
    the dataset a public draft since, and accepts signed in."""
    held = await _hold(
        test_db_session,
        record=("public", "draft"),
        **_v2(admitted_publish_key=str(uuid.uuid4())),
    )
    job_row = await test_db_session.get(IngestJob, held.job_id)
    job_row.user_metadata = {
        k: v for k, v in job_row.user_metadata.items() if k != "visibility"
    }
    await test_db_session.commit()

    job = await _accept(test_db_session, held, publish_key=False)

    assert (job.status, job.error_message) == ("complete", None)
    assert "admitted_publish_key" not in job.user_metadata
    assert await _record(test_db_session, held.dataset_id) == ("public", "published")


@pytest.mark.parametrize(
    "applied_by_key", [True, False], ids=["key-applied", "restriction-lifted"]
)
async def test_an_accept_never_widens_past_what_the_apply_stored(
    test_db_session, clean_tables, applied_by_key
):
    """A public entry with the fallback was stored internal, because a key
    applied it or the restriction was on. The owner accepts signed in, with
    public allowed now: the run publishes what the apply stored."""
    marker = {"admitted_publish_key": str(uuid.uuid4())} if applied_by_key else {}
    held = await _hold(
        test_db_session,
        record=("internal", "published"),
        **_v2(
            visibility="internal",
            manifest_requested_visibility="public",
            manifest_public_fallback="internal",
            **marker,
        ),
    )

    job = await _accept(test_db_session, held, publish_key=False)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, held.dataset_id) == ("internal", "published")


async def test_an_accept_at_the_current_level_keeps_it_when_the_dataset_widens(
    test_db_session, clean_tables
):
    """Stored internal after a public fell back, accepted while the dataset
    is internal; the dataset is made public before the run publishes, with
    public allowed. The run publishes the apply's internal."""
    held = await _hold(
        test_db_session,
        record=("internal", "published"),
        **_v2(
            visibility="internal",
            manifest_requested_visibility="public",
            manifest_public_fallback="internal",
        ),
    )

    async def made_public():
        record_id = select(Dataset.record_id).where(Dataset.id == held.dataset_id)
        await test_db_session.execute(
            update(Record)
            .where(Record.id == record_id.scalar_subquery())
            .values(visibility="public")
        )
        await test_db_session.commit()

    job = await _accept(
        test_db_session, held, publish_key=False, before_worker=made_public
    )

    assert (job.status, job.error_message) == ("complete", None)
    assert job.user_metadata["visibility"] == "internal"
    assert await _record(test_db_session, held.dataset_id) == ("internal", "published")


async def test_a_publish_key_cannot_accept_a_held_run_from_a_raw_seed_source(
    test_db_session, clean_tables
):
    """Only an admin may apply from a raw seed source, and a key is judged
    without its owner's admin role; the accept is refused, consuming nothing."""
    held = await _hold(
        test_db_session, record=("private", "draft"), admitted_raw_source=True
    )

    with pytest.raises(HTTPException) as refused:
        await _accept(test_db_session, held, publish_key=True)

    assert refused.value.status_code == 403
    assert refused.value.detail["code"] == "api_key_scope"
    accepted = await test_db_session.scalar(
        select(IngestJob.id).where(
            IngestJob.user_metadata["accepted_refresh_run_id"].astext
            == str(held.run_id)
        )
    )
    assert accepted is None
    verification = await test_db_session.scalar(
        select(DatasetRefreshRun.verification)
        .where(DatasetRefreshRun.id == held.run_id)
        .execution_options(populate_existing=True)
    )
    assert "acceptance_consumed_by_run_id" not in verification


async def test_a_held_v2_run_stores_its_live_version_where_an_earlier_api_cannot_read_it(
    test_db_session, clean_tables
):
    """An earlier API's accept reads ``live_version`` only, so it refuses a
    version 2 hold as superseded, consuming nothing; this API accepts it."""
    held = await _held_apply(test_db_session, request=_v2_resurveyed())
    verification = await test_db_session.scalar(
        select(DatasetRefreshRun.verification)
        .where(DatasetRefreshRun.id == held.run_id)
        .execution_options(populate_existing=True)
    )
    assert "live_version" not in verification
    assert isinstance(verification["manifest_v2_live_version"], int)

    job = await _accept(test_db_session, held, publish_key=False)

    assert (job.status, job.error_message) == ("complete", None)


async def test_a_held_v1_run_keeps_its_live_version_key(test_db_session, clean_tables):
    held = await _held_apply(test_db_session)
    verification = await test_db_session.scalar(
        select(DatasetRefreshRun.verification).where(
            DatasetRefreshRun.id == held.run_id
        )
    )
    assert isinstance(verification["live_version"], int)
    assert "manifest_v2_live_version" not in verification


async def test_an_accept_whose_task_lookup_fails_gives_the_acceptance_back(
    test_db_session, clean_tables
):
    """The lookup runs inside the dispatch guard, which fails the job and its
    run; the held run can then be accepted again."""
    from unittest.mock import MagicMock

    held = await _hold(test_db_session, record=("private", "draft"), **_v2())
    dataset = (
        await test_db_session.execute(
            select(Dataset)
            .options(selectinload(Dataset.record))
            .where(Dataset.id == held.dataset_id)
        )
    ).scalar_one()
    port = MagicMock()
    port.manifest_v2_reupload_task.side_effect = RuntimeError("no task registry")
    with (
        patch(
            "app.modules.catalog.datasets.api.refresh_acceptance.get_catalog_port",
            return_value=port,
        ),
        pytest.raises(HTTPException),
    ):
        await dispatch_upload_acceptance(
            test_db_session,
            dataset=dataset,
            dataset_id=held.dataset_id,
            user=held.user,
            run_id=held.run_id,
            token=None,
        )

    failed = await test_db_session.scalar(
        select(IngestJob.status)
        .where(
            IngestJob.user_metadata["accepted_refresh_run_id"].astext
            == str(held.run_id)
        )
        .execution_options(populate_existing=True)
    )
    assert failed == "failed"
    verification = await test_db_session.scalar(
        select(DatasetRefreshRun.verification)
        .where(DatasetRefreshRun.id == held.run_id)
        .execution_options(populate_existing=True)
    )
    assert "acceptance_consumed_by_run_id" not in verification

    job = await _accept(test_db_session, held, publish_key=False)
    assert (job.status, job.error_message) == ("complete", None)


async def test_an_accept_does_not_restore_a_grant_revoked_since_the_plan(
    test_db_session, clean_tables
):
    """The held entry kept groups A and B; B was removed before the accept."""
    from app.modules.auth.models import Group, GroupMember
    from app.modules.catalog.datasets.domain.models import DatasetGroupGrant

    held = await _hold(test_db_session, record=("restricted", "published"))
    ids = []
    for _ in range(2):
        group = Group(name=f"grp-{uuid.uuid4().hex[:8]}")
        test_db_session.add(group)
        await test_db_session.flush()
        test_db_session.add(GroupMember(group_id=group.id, user_id=held.user.id))
        ids.append(group.id)
    kept, revoked = ids
    test_db_session.add(DatasetGroupGrant(dataset_id=held.dataset_id, group_id=kept))
    job_row = await test_db_session.get(IngestJob, held.job_id)
    job_row.user_metadata = {
        **job_row.user_metadata,
        **_v2(
            manifest_groups=[str(kept), str(revoked)],
            manifest_groups_planned_from="restricted",
            manifest_groups_granted=[str(kept), str(revoked)],
        ),
    }
    await test_db_session.commit()

    job = await _accept(test_db_session, held, publish_key=False)

    assert (job.status, job.error_message) == ("complete", None)
    granted = await test_db_session.scalars(
        select(DatasetGroupGrant.group_id).where(
            DatasetGroupGrant.dataset_id == held.dataset_id
        )
    )
    assert set(granted) == {kept}
    assert {
        "kind": "manifest_groups_left_off",
        "details": {"group_ids": [str(revoked)], "reason": "held_back"},
    } in job.user_metadata["warnings"]
