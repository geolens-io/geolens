"""A version 2 republish that changes only a dataset's sharing publishes it without importing the data again.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.modules.auth.models import User
from app.modules.catalog.datasets.domain.models import DatasetGroupGrant
from app.platform.jobs.models import IngestJob
from app.processing.ingest.manifest_dataset_fields import (
    GroupsOutsideEntry,
    ManifestEntryFields,
)
from app.processing.ingest.manifest_publication import changes_only_sharing
from app.processing.ingest.manifest_sharing_update import SHARING_CHANGED
from app.processing.ingest.publication import WriteAccessRevoked
from app.processing.ingest.manifest_sources import (
    classify_manifest_source,
    manifest_dataset_fingerprint,
    manifest_job_metadata,
)
from tests.factories import create_dataset, stored_api_key
from tests.test_manifest_dataset_fields import (
    _admin,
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
    # The source's routing only names the job's file, so the fixture's serves.
    prepared = await classify_manifest_source(
        _request(_entry(entry["key"])).datasets[0].sources[0]
    )
    session.add(
        IngestJob(
            dataset_id=dataset.id,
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
    assert "A056" in [m.code for m in result.messages]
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
