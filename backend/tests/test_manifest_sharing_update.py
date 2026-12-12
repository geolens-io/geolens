"""A version 2 republish that changes only a dataset's sharing publishes it without importing the data again.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, text, update

import app.core.db as db_module
from app.modules.audit.models import AuditLog
from app.modules.auth.models import Group, User
from app.modules.catalog.collections.models import Collection
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
)
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.processing.ingest.manifest_dataset_fields import (
    GroupsOutsideEntry,
    ManifestEntryFields,
)
from app.processing.ingest.manifest_publication import changes_only_sharing
from app.processing.ingest.manifest_sharing_update import SHARING_CHANGED
from app.processing.ingest.publication import (
    PublicVisibilityRefused,
    WriteAccessRevoked,
)
from app.processing.ingest.manifest_sources import (
    classify_manifest_source,
    manifest_dataset_fingerprint,
    manifest_job_metadata,
)
from tests.factories import create_dataset, stored_api_key
from tests.test_manifest_dataset_fields import (
    _admin,
    _bump_tile_cache_version,
    _entry,
    _in_flight,
    _publish_key,
    _queue_update,
    _record,
    _request,
    _set_record,
    _stage_fixture,
    _uploaded,
)
from tests.test_manifest_groups import _dataset_grants, _group
from tests.test_manifest_maps_apply import _count, _layer, _map
from tests.test_manifest_raster_replace import (
    _apply as _apply_raster,
    _cleanup as _cleanup_raster,
    _delete_job,
    _entry as _raster_entry,
    _pending_upload,
    _published as _published_raster,
    _request as _raster_request,
    _resurveyed,
)
from tests.test_manifest_raster_replace import raster_storage as raster_storage
from tests import test_previous_version_2590 as previous_versions
from tests.write_recheck_races import (
    _commit,
    _deactivate,
    _move_to_role,
    _transfer_dataset,
)
from tests.write_recheck_races import people as people

pytestmark = pytest.mark.anyio


def _v2_metadata(entry: dict, prepared) -> dict:
    """What a version 2 apply of ``entry`` stores on its job."""
    request = _request(entry)
    dataset = request.datasets[0]
    return manifest_job_metadata(
        dataset,
        prepared,
        fingerprint=manifest_dataset_fingerprint(dataset),
        fields=ManifestEntryFields.of(request, dataset),
    )


async def _imported_v2(session, user, entry: dict, dataset_id: uuid.UUID) -> None:
    """Record that an earlier version 2 apply of ``entry`` imported the dataset."""
    # The source's routing only names the job's file, so the fixture's serves.
    prepared = await classify_manifest_source(
        _request(_entry(entry["key"])).datasets[0].sources[0]
    )
    session.add(
        IngestJob(
            dataset_id=dataset_id,
            source_filename=prepared.source_filename,
            created_by=user.id,
            status="complete",
            completed_at=datetime.now(timezone.utc),
            user_metadata={
                **_v2_metadata(entry, prepared),
                "manifest_tile_cache_version": 1,
            },
        )
    )
    await session.commit()


async def _published_v2(session, user, entry: dict) -> uuid.UUID:
    """A dataset an earlier version 2 apply of ``entry`` created."""
    dataset = await create_dataset(
        session,
        created_by=user.id,
        name="Road centerlines",
        table_name=f"manifest_share_{uuid.uuid4().hex[:10]}",
        record_type="vector_dataset",
        feature_count=1,
    )
    await _imported_v2(session, user, entry, dataset.id)
    return dataset.id


async def _latest_job(session, key: str) -> IngestJob:
    return (
        await session.execute(
            select(IngestJob)
            .where(IngestJob.user_metadata["manifest_key"].astext == key)
            .order_by(IngestJob.created_at.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def test_only_the_stored_sharing_may_differ_for_an_entry_to_change_only_sharing():
    group = str(uuid.uuid4())
    sent = _entry("share-unit", visibility="internal", groups=[group])
    prepared = await classify_manifest_source(_request(sent).datasets[0].sources[0])
    stored = _v2_metadata(sent, prepared)

    def entry(**overrides):
        return _request(_entry("share-unit", **overrides)).datasets[0]

    assert changes_only_sharing(entry(visibility="private"), stored)
    assert changes_only_sharing(entry(groups=[str(uuid.uuid4())]), stored)
    assert changes_only_sharing(entry(visibility="internal", groups=[group]), stored)
    assert not changes_only_sharing(
        entry(visibility="private", title="Renamed"), stored
    )
    assert not changes_only_sharing(
        entry(visibility="private"), {**stored, "manifest_version": None}
    )
    assert not changes_only_sharing(
        entry(visibility="private"),
        {**stored, "manifest_groups_requested": ["not-a-uuid"]},
    )


async def test_a_sharing_change_is_published_without_importing_the_data(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    mine = await _group(test_db_session, user.id)
    key = "share-only"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")

    changed = _entry(key, visibility="private", groups=[str(mine.id)])
    result, task = await _queue_update(test_db_session, user, changed)

    assert (result.action, result.message, result.errors) == (
        "update",
        SHARING_CHANGED,
        [],
    )
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("restricted", "published")
    assert await _dataset_grants(test_db_session, dataset_id) == {mine.id}
    job = await _latest_job(test_db_session, key)
    assert (job.id, job.status, job.dataset_id) == (
        result.job_id,
        "complete",
        dataset_id,
    )

    sent = _request(changed).datasets[0]
    assert (
        job.user_metadata["manifest_fingerprint"],
        job.user_metadata["manifest_requested_visibility"],
        job.user_metadata["manifest_groups_requested"],
    ) == (manifest_dataset_fingerprint(sent), "private", [str(mine.id)])

    again, task = await _queue_update(test_db_session, user, changed)

    assert (again.action, again.job_id) == ("skip", result.job_id)
    task.defer_async.assert_not_awaited()


async def test_a_dry_run_of_a_sharing_change_writes_nothing(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-dry"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="internal")
    )
    await _set_record(test_db_session, dataset_id, "internal", "published")
    jobs_before = (await _latest_job(test_db_session, key)).id

    result, task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private"), dry_run=True
    )

    assert (result.action, result.visibility) == ("update", "private")
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert (await _latest_job(test_db_session, key)).id == jobs_before


async def test_a_change_beside_sharing_still_imports_the_data(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-and-title"
    await _published_v2(test_db_session, user, _entry(key, visibility="public"))

    result, task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private", title="Renamed")
    )

    assert result.action == "update", result
    assert result.message != SHARING_CHANGED
    task.defer_async.assert_awaited_once()


async def test_a_publish_key_cannot_widen_through_a_sharing_change(
    client, admin_auth_header, test_db_session, clean_tables
):
    user = await _admin(test_db_session)
    key = "share-key-widen"
    sent = await _uploaded(client, admin_auth_header, key, visibility="private")
    dataset_id = await _published_v2(test_db_session, user, sent)
    await _set_record(test_db_session, dataset_id, "private", "published")

    with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
        result, task = await _queue_update(
            test_db_session, user, {**sent, "visibility": "internal"}
        )

    assert (result.action, result.message) == (
        "update",
        f"{SHARING_CHANGED} Cancel the unused upload.",
    ), result
    assert _codes(result) == ["A056"]
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("private", "published")


async def test_a_publish_key_narrows_a_rasters_sharing_without_a054(
    test_db_session, raster_storage
):
    user = await _admin(test_db_session)
    published = await _published_raster(test_db_session, raster_storage, user)
    upload_id = await _pending_upload(test_db_session, user.id, published.staged)
    checksum = _resurveyed(published)
    sent = _raster_entry(
        published.key, f"upload:{uuid.uuid4()}", checksum, visibility="internal"
    )
    prepared = await classify_manifest_source(
        _raster_request(
            _raster_entry(published.key, published.uri, checksum), version="2"
        )
        .datasets[0]
        .sources[0]
    )
    request = _raster_request(sent, version="2")
    seed = await _latest_job(test_db_session, published.key)
    seed.user_metadata = {
        **seed.user_metadata,
        **manifest_job_metadata(
            request.datasets[0],
            prepared,
            fingerprint=manifest_dataset_fingerprint(request.datasets[0]),
            fields=ManifestEntryFields.of(request, request.datasets[0]),
        ),
    }
    await test_db_session.commit()
    await _set_record(test_db_session, published.dataset_id, "internal", "published")
    try:
        with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
            result, defer = await _apply_raster(
                test_db_session,
                _raster_request(
                    _raster_entry(
                        published.key,
                        f"upload:{upload_id}",
                        checksum,
                        visibility="private",
                    ),
                    version="2",
                ),
                user,
            )

        assert "A054" not in [m.code for m in result.messages]
        assert (result.action, result.message) == (
            "update",
            f"{SHARING_CHANGED} Cancel the unused upload.",
        )
        defer.assert_not_awaited()
        assert await _record(test_db_session, published.dataset_id) == (
            "private",
            "published",
        )
    finally:
        await _delete_job(test_db_session, upload_id)
        await _cleanup_raster(test_db_session, published)


async def test_groups_alone_change_on_republish(test_db_session, clean_tables):
    _stage_fixture()
    user = await _admin(test_db_session)
    first = await _group(test_db_session, user.id)
    second = await _group(test_db_session, user.id)
    key = "share-groups"
    dataset_id = await _published_v2(
        test_db_session,
        user,
        _entry(key, visibility="private", groups=[str(first.id)]),
    )
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    test_db_session.add(DatasetGroupGrant(dataset_id=dataset_id, group_id=first.id))
    await test_db_session.commit()

    result, task = await _queue_update(
        test_db_session,
        user,
        _entry(key, visibility="private", groups=[str(second.id)]),
    )

    assert (result.action, result.message) == ("update", SHARING_CHANGED), result
    task.defer_async.assert_not_awaited()
    assert await _dataset_grants(test_db_session, dataset_id) == {second.id}


@pytest.mark.parametrize("form", ["key", "id"])
async def test_a_map_layer_may_use_a_dataset_whose_sharing_the_apply_published(
    test_db_session, clean_tables, form
):
    from app.modules.catalog.maps.models import Map
    from app.processing.ingest.manifest_maps import run_manifest_maps
    from app.processing.ingest.manifest_schemas import ManifestApplyEntryResult
    from tests.test_manifest_maps_apply import (
        _count,
        _dataset,
        _map,
        _maps_only,
        _reference,
    )
    from tests.test_manifest_maps_dry_run import (
        _admin as _map_admin,
        _local_dataset_entry,
        _published_under,
    )

    admin = await _map_admin(test_db_session)
    dataset_id = await _dataset(test_db_session, admin.id)
    await _published_under(test_db_session, admin.id, "qgis-parks", dataset_id)
    request = _maps_only(
        _map("qgis-map-a", _reference(form, dataset_id)),
        datasets=[_local_dataset_entry("qgis-parks")],
    )
    shared = ManifestApplyEntryResult(
        dataset_key="qgis-parks",
        action="update",
        message=SHARING_CHANGED,
        dataset_id=dataset_id,
    )
    shared.mark_settled()

    [result] = await run_manifest_maps(test_db_session, request, admin, [shared])

    assert (result.action, result.messages) == ("create", [])
    assert await _count(test_db_session, Map, "qgis-map-a") == 1


async def _jobs_of(session, key: str) -> int:
    return len(
        (
            await session.execute(
                select(IngestJob.id).where(
                    IngestJob.user_metadata["manifest_key"].astext == key
                )
            )
        ).all()
    )


async def test_a_failed_sharing_publish_leaves_no_job_and_no_sharing(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-rollback"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")

    with patch(
        "app.processing.ingest.manifest_dataset_fields.hold_to_entry_groups",
        new=AsyncMock(side_effect=GroupsOutsideEntry(None)),
    ):
        result, task = await _queue_update(
            test_db_session, user, _entry(key, visibility="private")
        )

    assert result.action == "error", result
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _jobs_of(test_db_session, key) == 1


async def test_an_in_flight_import_of_the_key_is_handled_as_before(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-in-flight"
    published = _entry(key, visibility="public")
    dataset_id = await _published_v2(test_db_session, user, published)
    await _set_record(test_db_session, dataset_id, "public", "published")
    await _in_flight(test_db_session, user, published, manifest_version="2")

    result, task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private")
    )

    assert (result.action, result.message) == (
        "error",
        "Manifest dataset key already has an in-flight apply",
    )
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _jobs_of(test_db_session, key) == 2


def _committing_first(statement):
    """``lock_catalog_rows`` as it runs after another request committed
    ``statement`` while this one waited for the rows."""
    from app.modules.catalog import authorization

    real = authorization.lock_catalog_rows
    committed = False

    async def lock(*args, **kwargs):
        nonlocal committed
        if not committed:
            committed = True
            await _commit(statement)
        return await real(*args, **kwargs)

    return patch.object(authorization, "lock_catalog_rows", new=lock)


async def test_a_dataset_transferred_during_the_wait_keeps_its_sharing(
    test_db_session, people
):
    _stage_fixture()
    user = await _admin(test_db_session)
    user_id = user.id
    key = f"share-transfer-{uuid.uuid4().hex[:6]}"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")
    try:
        with _committing_first(_transfer_dataset(dataset_id, people["target"])):
            result, task = await _queue_update(
                test_db_session, user, _entry(key, visibility="private")
            )

        assert (result.action, [m.code for m in result.messages]) == (
            "error",
            ["A050"],
        ), result
        task.defer_async.assert_not_awaited()
        assert await _record(test_db_session, dataset_id) == ("public", "published")
        assert await _jobs_of(test_db_session, key) == 1
    finally:
        await _commit(_transfer_dataset(dataset_id, user_id))


@pytest.mark.parametrize("ended", [_move_to_role, _deactivate])
async def test_a_write_right_ended_during_the_wait_is_refused_as_an_import_is(
    client, test_db_session, people, ended
):
    owner_headers, owner_id = people["owner"]
    owner = await test_db_session.get(User, owner_id)
    key = f"share-revoked-{uuid.uuid4().hex[:6]}"
    sent = await _uploaded(client, owner_headers, key, visibility="private")
    dataset_id = await _published_v2(test_db_session, owner, sent)
    await _set_record(test_db_session, dataset_id, "private", "published")
    statement = (
        _move_to_role(owner_id, "viewer")
        if ended is _move_to_role
        else _deactivate(owner_id)
    )

    with _committing_first(statement):
        result, task = await _queue_update(
            test_db_session, owner, {**sent, "visibility": "internal"}
        )

    assert (result.action, result.message) == ("error", str(WriteAccessRevoked()))
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert await _jobs_of(test_db_session, key) == 1


async def test_the_sharing_is_written_only_after_the_rows_are_locked_and_rechecked(
    test_db_session, clean_tables
):
    from app.modules.catalog import authorization
    from app.platform.extensions.defaults_processing_port import DefaultProcessingPort
    from app.processing.ingest import manifest_sharing_update, tasks_common

    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-order"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")
    calls: list[str] = []

    def spy(owner, name):
        real = getattr(owner, name)

        async def recorded(*args, **kwargs):
            calls.append(name)
            return await real(*args, **kwargs)

        return patch.object(owner, name, new=recorded)

    with (
        spy(authorization, "lock_catalog_rows"),
        spy(authorization, "recheck_dataset_write_access"),
        spy(manifest_sharing_update, "require_submitter_can_write"),
        spy(tasks_common, "apply_manifest_replacement"),
        spy(DefaultProcessingPort, "update_dataset_metadata"),
    ):
        result, _task = await _queue_update(
            test_db_session, user, _entry(key, visibility="private")
        )

    assert result.message == SHARING_CHANGED, result
    # The metadata edit takes the rows again, which it already holds.
    assert calls[:5] == [
        "lock_catalog_rows",
        "recheck_dataset_write_access",
        "require_submitter_can_write",
        "apply_manifest_replacement",
        "update_dataset_metadata",
    ]


async def _audited(session, dataset_id: uuid.UUID) -> list[tuple]:
    return [
        tuple(row)
        for row in await session.execute(
            select(AuditLog.user_id, AuditLog.action, AuditLog.details).where(
                AuditLog.resource_id == dataset_id
            )
        )
    ]


def _codes(result) -> list[str]:
    return [message.code for message in result.messages]


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_edits_made_before_a_sharing_change_still_warn_the_next_replacement(
    test_db_session, clean_tables, dry_run
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-edited"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")
    await _bump_tile_cache_version(test_db_session, dataset_id)

    shared, _task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private")
    )
    assert (shared.message, _codes(shared)) == (SHARING_CHANGED, [])

    replaced, _task = await _queue_update(
        test_db_session,
        user,
        _entry(key, visibility="private", title="New data"),
        dry_run=dry_run,
    )

    assert (replaced.action, _codes(replaced)) == ("update", ["A053"])


async def test_a_sharing_change_records_no_edit_baseline_its_import_lacked(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-no-baseline"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")
    imported = await _latest_job(test_db_session, key)
    imported.user_metadata = {
        name: value
        for name, value in imported.user_metadata.items()
        if name != "manifest_tile_cache_version"
    }
    await test_db_session.commit()

    result, _task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private")
    )

    assert result.message == SHARING_CHANGED, result
    job = await _latest_job(test_db_session, key)
    assert job.id == result.job_id
    assert "manifest_tile_cache_version" not in job.user_metadata


async def test_a_sharing_change_is_audited_as_a_metadata_edit(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    mine = await _group(test_db_session, user.id)
    key = "share-audit"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="private")
    )
    await _set_record(test_db_session, dataset_id, "private", "published")

    await _queue_update(test_db_session, user, _entry(key, visibility="public"))
    await _queue_update(
        test_db_session, user, _entry(key, visibility="private", groups=[str(mine.id)])
    )

    audited = await _audited(test_db_session, dataset_id)
    assert len(audited) == 2
    assert (user.id, "metadata.edit", {"visibility": "public"}) in audited
    assert (
        user.id,
        "metadata.edit",
        {"visibility": "restricted", "group_ids": [str(mine.id)]},
    ) in audited


async def test_a_refused_sharing_change_is_not_audited(test_db_session, clean_tables):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-audit-refused"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")

    # The last write before the commit.
    with patch(
        "app.processing.ingest.manifest_sharing_update.ledger.complete",
        new=AsyncMock(side_effect=WriteAccessRevoked()),
    ):
        result, _task = await _queue_update(
            test_db_session, user, _entry(key, visibility="private")
        )

    assert result.action == "error", result
    assert await _audited(test_db_session, dataset_id) == []


async def test_a_sharing_change_after_a_held_run_is_queued_as_an_update(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-held"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")
    held = await _in_flight(
        test_db_session,
        user,
        _entry(key, visibility="internal", title="Resurveyed"),
        manifest_version="2",
    )
    held.status = "failed"
    held.dataset_id = dataset_id
    test_db_session.add(
        DatasetRefreshRun(
            dataset_id=dataset_id,
            ingest_job_id=held.id,
            origin_kind="upload",
            trigger="manual",
            status="blocked",
            triggered_by=user.id,
        )
    )
    await test_db_session.commit()

    result, task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private")
    )

    assert result.action == "update", result
    assert result.message != SHARING_CHANGED
    task.defer_async.assert_awaited_once()
    assert await _record(test_db_session, dataset_id) == ("public", "published")


async def test_one_apply_publishes_sharing_and_a_map_on_the_same_dataset(
    test_db_session, clean_tables
):
    from app.modules.catalog.maps.models import Map

    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-with-map"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")

    result, _task = await _queue_update(
        test_db_session,
        user,
        _entry(key, visibility="private"),
        maps=[_map("share-map", _layer(dataset_key=key))],
    )

    assert result.message == SHARING_CHANGED, result
    assert await _count(test_db_session, Map, "share-map") == 1


async def test_a_sharing_change_of_a_busy_dataset_answers_busy_instead_of_waiting(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-busy"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")

    async with db_module.async_session() as other:
        await other.execute(
            text("SELECT id FROM catalog.datasets WHERE id = :id FOR UPDATE"),
            {"id": dataset_id},
        )
        result, _task = await asyncio.wait_for(
            _queue_update(test_db_session, user, _entry(key, visibility="private")),
            timeout=20,
        )
        await other.rollback()

    assert (result.action, result.errors) == ("error", ["dataset_busy"])
    assert await _jobs_of(test_db_session, key) == 1


async def test_a_sharing_change_links_the_tiles_a_repeat_links(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-links"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")
    changed = _entry(key, visibility="internal")

    shared, _task = await _queue_update(test_db_session, user, changed)
    repeated, _task = await _queue_update(test_db_session, user, changed)

    assert (shared.message, repeated.action) == (SHARING_CHANGED, "skip")
    assert shared.links.tiles is not None
    assert shared.links == repeated.links


async def test_a_sharing_change_queues_a_new_embedding_for_the_title_it_writes(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-embedding"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")
    record_id = await test_db_session.scalar(
        select(Dataset.record_id).where(Dataset.id == dataset_id)
    )
    await _commit(
        update(Record).where(Record.id == record_id).values(title="Edited in GeoLens")
    )

    with patch(
        "app.processing.embeddings.helpers.defer_async_with_tenant", new=AsyncMock()
    ) as defer:
        result, _task = await _queue_update(
            test_db_session, user, _entry(key, visibility="private")
        )

    assert result.message == SHARING_CHANGED, result
    assert [call.kwargs for call in defer.await_args_list] == [
        {"record_id": str(record_id)}
    ]


async def test_a_group_deleted_during_the_wait_is_reported_left_off(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    key = "share-group-gone"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="private")
    )
    await _set_record(test_db_session, dataset_id, "private", "published")

    with _committing_first(delete(Group).where(Group.id == group.id)):
        result, _task = await _queue_update(
            test_db_session,
            user,
            _entry(key, visibility="private", groups=[str(group.id)]),
        )

    assert (result.action, _codes(result)) == ("update", ["A058"]), result
    assert str(group.id) in result.messages[0].message
    assert (result.visibility, result.groups) == ("private", [])


async def test_a_group_share_refused_under_the_lock_is_reported(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    key = "share-group-refused"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="private")
    )
    await _set_record(test_db_session, dataset_id, "private", "published")

    with patch(
        "app.modules.catalog.datasets.domain.service_sharing.write_group_grants",
        new=AsyncMock(side_effect=RuntimeError("raced")),
    ):
        result, _task = await _queue_update(
            test_db_session,
            user,
            _entry(key, visibility="private", groups=[str(group.id)]),
        )

    assert (result.action, _codes(result)) == ("update", ["A058"]), result
    assert "refused or held back" in result.messages[0].message
    assert (result.visibility, result.groups) == ("private", [])
    assert await _dataset_grants(test_db_session, dataset_id) == set()


def _restrict_public(monkeypatch, *, when: str) -> None:
    """Restrict public visibility to admins ``before`` the request, or while
    it waits for the dataset's rows."""
    import app.core.persistent_config as pc
    from app.modules.catalog import authorization

    class _Restriction:
        on = when == "before"

        async def get(self, _db):
            return self.on

        get_uncached = get

    restriction = _Restriction()
    monkeypatch.setattr(pc, "RESTRICT_PUBLIC_VISIBILITY", restriction)
    real = authorization.lock_catalog_rows

    async def lock(*args, **kwargs):
        restriction.on = True
        return await real(*args, **kwargs)

    monkeypatch.setattr(authorization, "lock_catalog_rows", lock)


@pytest.mark.parametrize("restricted", ["before", "during the wait"])
async def test_a_sharing_change_cannot_make_a_dataset_public_while_that_is_restricted(
    client, test_db_session, people, monkeypatch, restricted
):
    _restrict_public(monkeypatch, when=restricted)
    headers, owner_id = people["owner"]
    owner = await test_db_session.get(User, owner_id)
    key = f"share-public-{uuid.uuid4().hex[:6]}"
    sent = await _uploaded(client, headers, key, visibility="internal")
    dataset_id = await _published_v2(test_db_session, owner, sent)
    await _set_record(test_db_session, dataset_id, "internal", "published")

    result, _task = await _queue_update(
        test_db_session, owner, {**sent, "visibility": "public"}
    )

    refusal = "A020" if restricted == "before" else str(PublicVisibilityRefused())
    assert result.action == "error", result
    assert refusal in [*_codes(result), result.message]
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _jobs_of(test_db_session, key) == 1
    assert await _audited(test_db_session, dataset_id) == []


@pytest.mark.parametrize("restricted", ["before", "during the wait"])
async def test_a_public_fallback_taken_by_a_sharing_change_is_warned_of_once(
    client, test_db_session, people, monkeypatch, restricted
):
    _restrict_public(monkeypatch, when=restricted)
    headers, owner_id = people["owner"]
    owner = await test_db_session.get(User, owner_id)
    key = f"share-fallback-{uuid.uuid4().hex[:6]}"
    sent = await _uploaded(client, headers, key, visibility="private")
    dataset_id = await _published_v2(test_db_session, owner, sent)
    await _set_record(test_db_session, dataset_id, "private", "published")

    result, _task = await _queue_update(
        test_db_session,
        owner,
        {**sent, "visibility": "public"},
        public_fallback="internal",
    )

    assert (result.action, _codes(result)) == ("update", ["A020"]), result
    assert result.visibility == "internal"
    assert await _record(test_db_session, dataset_id) == ("internal", "published")


async def test_a_level_narrowed_during_the_wait_is_reported_kept_for_a_publish_key(
    client, admin_auth_header, test_db_session, clean_tables
):
    user = await _admin(test_db_session)
    key = "share-key-raced"
    sent = await _uploaded(client, admin_auth_header, key, visibility="private")
    dataset_id = await _published_v2(test_db_session, user, sent)
    await _set_record(test_db_session, dataset_id, "internal", "published")
    record_id = await test_db_session.scalar(
        select(Dataset.record_id).where(Dataset.id == dataset_id)
    )
    narrowed = update(Record).where(Record.id == record_id).values(visibility="private")

    with (
        _publish_key(test_db_session, await stored_api_key(test_db_session, user)),
        _committing_first(narrowed),
    ):
        result, _task = await _queue_update(
            test_db_session, user, {**sent, "visibility": "internal"}
        )

    assert (result.action, _codes(result)) == ("update", ["A056"]), result
    assert result.visibility == "private"
    assert await _record(test_db_session, dataset_id) == ("private", "published")


async def test_a_sharing_change_answers_busy_while_the_callers_account_is_locked(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-account-busy"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public")
    )
    await _set_record(test_db_session, dataset_id, "public", "published")

    async with db_module.async_session() as other:
        await other.execute(
            text("SELECT id FROM catalog.users WHERE id = :id FOR UPDATE"),
            {"id": user.id},
        )
        result, _task = await asyncio.wait_for(
            _queue_update(test_db_session, user, _entry(key, visibility="private")),
            timeout=20,
        )
        await other.rollback()

    assert (result.action, result.errors) == ("error", ["dataset_busy"])
    assert "SQL" not in result.message
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _jobs_of(test_db_session, key) == 1


async def test_a_collection_deleted_during_the_wait_is_reported_refused(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    collection = Collection(name=f"share-{uuid.uuid4().hex[:8]}", created_by=user.id)
    test_db_session.add(collection)
    await test_db_session.commit()
    key = "share-collection-gone"
    within = {"collection": {"id": str(collection.id)}}
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="public", **within)
    )
    await _set_record(test_db_session, dataset_id, "public", "published")

    with _committing_first(delete(Collection).where(Collection.id == collection.id)):
        result, _task = await _queue_update(
            test_db_session, user, _entry(key, visibility="private", **within)
        )

    assert (result.message, _codes(result)) == (SHARING_CHANGED, ["A033"]), result
    assert await _record(test_db_session, dataset_id) == ("private", "published")


async def test_a_reupload_running_during_a_sharing_change_keeps_what_it_published(
    client, test_db_session, clean_tables
):
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    admin_id, dataset = await previous_versions._seed(test_db_session)
    key = "share-during-reupload"
    sent = _entry(key, visibility="public", description="As published")
    await _imported_v2(test_db_session, user, sent, dataset.id)
    shared = {**sent, "visibility": "private", "groups": [str(group.id)]}
    stager = previous_versions._stager

    def sharing_first(cities):
        async def stage(*args, **kwargs):
            result, _task = await _queue_update(test_db_session, user, shared)
            assert result.message == SHARING_CHANGED, result
            return await stager(cities)(*args, **kwargs)

        return stage

    try:
        with patch.object(previous_versions, "_stager", sharing_first):
            await previous_versions._replace(
                test_db_session, dataset, admin_id, ["paris"]
            )

        names = await previous_versions._names(test_db_session, dataset.table_name)
        assert names == ["Paris"]
        assert await _record(test_db_session, dataset.id) == ("restricted", "published")
        assert await _dataset_grants(test_db_session, dataset.id) == {group.id}
        texts = await test_db_session.execute(
            select(Record.title, Record.summary)
            .join(Dataset, Dataset.record_id == Record.id)
            .where(Dataset.id == dataset.id)
        )
        assert tuple(texts.one()) == ("Road centerlines", "As published")
        # The re-upload's data is not the manifest's, so replacing it warns.
        replaced, _task = await _queue_update(
            test_db_session, user, {**shared, "title": "New data"}, dry_run=True
        )
        assert "A053" in _codes(replaced)
    finally:
        await previous_versions._cleanup(test_db_session, dataset)
