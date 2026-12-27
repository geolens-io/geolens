"""A version 2 republish that changes only a dataset's sharing, or a raster's details under a publish key, imports no data, unless the data changed since the last publish.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from pathlib import Path

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, text, update

import app.core.db as db_module
from app.core.config import settings
from app.modules.audit.models import AuditLog
from app.modules.auth.models import Group, User
from app.modules.catalog.collections.models import Collection
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
    RecordKeyword,
)
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.refresh.service import create_pending_run
from app.processing.ingest.manifest_dataset_fields import (
    GroupsOutsideEntry,
    ManifestEntryFields,
)
from app.processing.ingest.manifest_publication import changes_only_sharing
from app.processing.ingest.manifest_sharing_update import (
    DETAILS_CHANGED,
    DETAILS_WOULD_CHANGE,
    SHARING_CHANGED,
    SHARING_WOULD_CHANGE,
)
from app.processing.ingest.publication import (
    PublicVisibilityRefused,
    WriteAccessRevoked,
)
from app.processing.ingest.manifest_sources import (
    classify_manifest_source,
    manifest_dataset_fingerprint,
    manifest_job_metadata,
)
from app.processing.raster.models import RasterAsset
from tests.factories import create_dataset, stored_api_key
from tests.test_dataset_refresh_runs import (
    _stubbed_reupload_dispatch,
    _upload_for_reupload,
)
from tests.test_manifest_dataset_fields import (
    _FIXTURE,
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
    """Record that an earlier version 2 apply of ``entry`` imported the data
    the dataset holds now."""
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
                "manifest_tile_cache_version": await _tile_version(session, dataset_id),
            },
        )
    )
    await session.commit()


async def _tile_version(session, dataset_id: uuid.UUID) -> int:
    return await session.scalar(
        select(Dataset.tile_cache_version).where(Dataset.id == dataset_id)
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
    assert f"upload:{result.unused_upload_id}" == sent["sources"][0]["uri"]
    assert result.unused_upload_id != result.job_id
    assert _codes(result) == ["A056"]
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("private", "published")


async def test_a_kept_level_doesnt_hide_that_the_publish_opens_a_draft(
    client, admin_auth_header, test_db_session, clean_tables
):
    """The key may not widen a shared draft, but publishing it lets its groups in."""
    user = await _admin(test_db_session)
    sent = await _uploaded(
        client, admin_auth_header, "share-key-draft", visibility="private"
    )
    dataset_id = await _published_v2(test_db_session, user, sent)
    await _set_record(test_db_session, dataset_id, "restricted", "draft")

    with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
        result, _ = await _queue_update(
            test_db_session, user, {**sent, "visibility": "internal"}
        )

    assert _codes(result) == ["A056", "A057"]
    kept, opened = result.messages
    assert "can't share" in kept.message and "Nobody" not in kept.message
    assert "because this publish marks it published" in opened.message
    assert await _audited(test_db_session, dataset_id) == [
        (user.id, "metadata.edit", {"record_status": "published"})
    ]
    assert await _record(test_db_session, dataset_id) == ("restricted", "published")


@pytest.mark.parametrize("changed", [False, True], ids=["unchanged", "changed"])
async def test_a_publish_key_changes_a_rasters_sharing_only_while_its_data_is_unchanged(
    test_db_session, raster_storage, changed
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
    if changed:
        await _bump_tile_cache_version(test_db_session, published.dataset_id)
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

        defer.assert_not_awaited()
        record = await _record(test_db_session, published.dataset_id)
        if changed:
            assert (result.action, _codes(result)) == ("error", ["A054"]), result
            assert record == ("internal", "published")
        else:
            assert "A054" not in _codes(result)
            assert (result.action, result.message) == (
                "update",
                f"{SHARING_CHANGED} Cancel the unused upload.",
            )
            assert record == ("private", "published")
    finally:
        await _delete_job(test_db_session, upload_id)
        await _cleanup_raster(test_db_session, published)


@pytest.mark.parametrize(
    "case", ["same_file", "dry_run", "other_file", "other_crs", "changed_in_geolens"]
)
async def test_a_publish_key_updates_a_rasters_details_when_it_sends_the_same_file(
    test_db_session, raster_storage, case
):
    user = await _admin(test_db_session)
    published = await _published_raster(test_db_session, raster_storage, user)
    checksum = _resurveyed(published)
    await test_db_session.execute(
        update(RasterAsset)
        .where(RasterAsset.dataset_id == published.dataset_id)
        .values(
            source_sha256="b" * 64
            if case == "other_file"
            else checksum.removeprefix("sha256:")
        )
    )
    await test_db_session.commit()
    if case == "changed_in_geolens":
        await _bump_tile_cache_version(test_db_session, published.dataset_id)
    cog = select(RasterAsset.asset_uri).where(
        RasterAsset.dataset_id == published.dataset_id
    )
    cog_before = await test_db_session.scalar(cog)
    first = await _pending_upload(test_db_session, user.id, published.staged)
    second = await _pending_upload(test_db_session, user.id, published.staged)
    crs = "EPSG:3857" if case == "other_crs" else "EPSG:4326"

    async def publish(upload_id):
        entry = _raster_entry(
            published.key,
            f"upload:{upload_id}",
            checksum,
            title="Renamed terrain",
            metadata={"crs": crs, "tags": ["survey"]},
        )
        return await _apply_raster(
            test_db_session,
            _raster_request(entry, version="2", dry_run=case == "dry_run"),
            user,
        )

    async def title():
        return await test_db_session.scalar(
            select(Record.title)
            .join(Dataset, Dataset.record_id == Record.id)
            .where(Dataset.id == published.dataset_id)
        )

    title_before = await title()
    try:
        with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
            result, defer = await publish(first)
            defer.assert_not_awaited()
            if case == "same_file":
                assert (result.action, result.message, result.errors) == (
                    "update",
                    f"{DETAILS_CHANGED} Cancel the unused upload.",
                    [],
                ), result
                assert result.unused_upload_id == first
                assert await title() == "Renamed terrain"
                tags = await test_db_session.scalars(
                    select(RecordKeyword.keyword).where(
                        RecordKeyword.record_id == published.record_id
                    )
                )
                assert "survey" in set(tags)
                # The visibility and status didn't move, so they aren't named.
                assert await _audited(test_db_session, published.dataset_id) == [
                    (
                        user.id,
                        "metadata.edit",
                        {"title": "Renamed terrain", "keywords": ["survey"]},
                    )
                ]
                again, _defer = await publish(second)
                assert (again.action, again.job_id) == ("skip", result.job_id), again
                await _bump_tile_cache_version(test_db_session, published.dataset_id)
                edited, _defer = await publish(second)
                [note] = edited.messages
                assert (edited.action, note.code) == ("skip", "A053"), edited
                assert note.severity == "info"
                assert note.fix == (
                    "To keep the version in GeoLens, do nothing. To use your data "
                    "instead, publish it as new."
                )
            elif case == "dry_run":
                assert (result.action, result.message) == (
                    "update",
                    DETAILS_WOULD_CHANGE,
                ), result
            else:
                assert (result.action, _codes(result)) == ("error", ["A054"]), result
        if case != "same_file":
            assert await title() == title_before
        assert await test_db_session.scalar(cog) == cog_before
    finally:
        await _delete_job(test_db_session, first)
        await _delete_job(test_db_session, second)
        await _cleanup_raster(test_db_session, published)


_DEM = "https://93.184.216.34/rasters/dem.tif"
_SUM = f"sha256:{'c' * 64}"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize(
    ("last", "sent", "crs", "updated"),
    [
        ((_DEM, None), (_DEM, None), "EPSG:4326", True),
        ((_DEM, _SUM), (_DEM, _SUM), "EPSG:4326", True),
        ((_DEM, None), (_DEM.replace("dem", "other"), None), "EPSG:4326", False),
        ((_DEM, None), (f"{_DEM}?v=2", None), "EPSG:4326", False),
        ((_DEM, None), (_DEM, _SUM), "EPSG:4326", False),
        ((_DEM, _SUM), (_DEM, None), "EPSG:4326", False),
        ((_DEM, _SUM), (_DEM, _SUM.replace("c", "d")), "EPSG:4326", False),
        ((_DEM, None), (_DEM, None), "EPSG:3857", False),
        ((_DEM, None), (_DEM, None), "changed in GeoLens", False),
        ((_DEM, None), (_DEM, None), "older publish", False),
        # Both are stored with the token redacted.
        (
            (f"{_DEM}?token=first", None),
            (f"{_DEM}?token=second", None),
            "EPSG:4326",
            False,
        ),
        (
            (f"{_DEM}?token=first", None),
            (f"{_DEM}?token=%3Credacted%3E", None),
            "EPSG:4326",
            False,
        ),
    ],
    ids=[
        "same",
        "matching_checksum",
        "other_address",
        "other_query",
        "checksum_added",
        "checksum_removed",
        "other_checksum",
        "other_crs",
        "changed_in_geolens",
        "older_publish",
        "other_token",
        "redacted_token",
    ],
)
async def test_a_publish_key_updates_the_details_of_a_raster_named_by_the_same_address(
    test_db_session, raster_storage, last, sent, crs, updated, dry_run
):
    user = await _admin(test_db_session)
    published = await _published_raster(test_db_session, raster_storage, user)

    def entry(source, **fields):
        uri, checksum = source
        built = _raster_entry(published.key, uri, checksum, **fields)
        if checksum is None:
            del built["sources"][0]["checksum"]
        return _raster_request(built, version="2", dry_run=dry_run)

    original = entry(last).datasets[0]
    stored = manifest_job_metadata(
        original,
        await classify_manifest_source(original.sources[0]),
        fingerprint=manifest_dataset_fingerprint(original),
    )
    if crs == "older publish":
        del stored["manifest_source_by_address"]
    job = await _latest_job(test_db_session, published.key)
    job.user_metadata = {**job.user_metadata, **stored}
    if checksum := original.sources[0].checksum:
        await test_db_session.execute(
            update(RasterAsset)
            .where(RasterAsset.dataset_id == published.dataset_id)
            .values(source_sha256=checksum.removeprefix("sha256:"))
        )
    await test_db_session.commit()
    if crs == "changed in GeoLens":
        await _bump_tile_cache_version(test_db_session, published.dataset_id)
    asset = select(RasterAsset.asset_uri, RasterAsset.source_sha256).where(
        RasterAsset.dataset_id == published.dataset_id
    )
    asset_before = tuple((await test_db_session.execute(asset)).one())
    title = (
        select(Record.title)
        .join(Dataset, Dataset.record_id == Record.id)
        .where(Dataset.id == published.dataset_id)
    )
    title_before = await test_db_session.scalar(title)
    metadata = {"crs": crs if crs.startswith("EPSG") else "EPSG:4326"}
    if not checksum:
        metadata["tags"] = ["survey"]
    request = entry(sent, title="Renamed terrain", metadata=metadata)
    try:
        with (
            _publish_key(test_db_session, await stored_api_key(test_db_session, user)),
            patch(
                "app.processing.ingest.manifest_service._stage_source_if_needed",
                new=AsyncMock(),
            ) as stage,
        ):
            result, defer = await _apply_raster(test_db_session, request, user)
        stage.assert_not_awaited()
        defer.assert_not_awaited()
        if updated:
            assert result.action == "update", result
            assert result.message == (
                DETAILS_WOULD_CHANGE if dry_run else DETAILS_CHANGED
            )
            if checksum:
                assert not result.messages
            else:
                [message] = result.messages
                assert (message.code, message.severity) == ("A054", "warning")
                assert "didn't read the file at its address again" in message.message
        else:
            [message] = result.messages
            assert message.code == "A054"
            assert (result.action, message.severity) == ("error", "error"), result
        assert await test_db_session.scalar(title) == (
            "Renamed terrain" if updated and not dry_run else title_before
        )
        assert tuple((await test_db_session.execute(asset)).one()) == asset_before
    finally:
        await _cleanup_raster(test_db_session, published)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_visibility_only_at_the_same_raster_address_skips_a054(
    test_db_session, raster_storage, dry_run
):
    user = await _admin(test_db_session)
    published = await _published_raster(test_db_session, raster_storage, user)
    try:
        entry = _raster_entry(published.key, _DEM, _SUM, visibility="internal")
        del entry["sources"][0]["checksum"]
        previous = _raster_request(entry, version="2")
        original = previous.datasets[0]
        job = await _latest_job(test_db_session, published.key)
        job.user_metadata = {
            **job.user_metadata,
            **manifest_job_metadata(
                original,
                await classify_manifest_source(original.sources[0]),
                fingerprint=manifest_dataset_fingerprint(original),
                fields=ManifestEntryFields.of(previous, original),
            ),
        }
        await _set_record(
            test_db_session, published.dataset_id, "internal", "published"
        )

        entry["visibility"] = "private"
        request = _raster_request(entry, version="2", dry_run=dry_run)
        with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
            result, defer = await _apply_raster(test_db_session, request, user)

        defer.assert_not_awaited()
        assert result.action == "update"
        assert result.message == (SHARING_WOULD_CHANGE if dry_run else SHARING_CHANGED)
        assert "A054" not in _codes(result)
        assert await _record(test_db_session, published.dataset_id) == (
            "internal" if dry_run else "private",
            "published",
        )
    finally:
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


async def _restore_previous(client, headers, session, dataset) -> None:
    await previous_versions._restore(client, headers, session, dataset, 1)
    assert await previous_versions._names(session, dataset.table_name) == ["New York"]


async def _delete_a_feature(client, headers, _session, dataset) -> None:
    response = await client.delete(
        f"/api/datasets/{dataset.id}/features/1", headers=headers
    )
    assert response.status_code == 204, response.text


async def _add_a_column(client, headers, _session, dataset) -> None:
    response = await client.post(
        f"/api/layers/{dataset.id}/columns/",
        json={"column": {"name": "owner_phone", "type": "text"}},
        headers=headers,
    )
    assert response.status_code == 201, response.text


async def _replace_in_the_web_app(_client, _headers, session, dataset) -> None:
    admin_id = (await _admin(session)).id
    await previous_versions._replace(session, dataset, admin_id, ["london"])


@pytest.mark.parametrize(
    "change",
    [_restore_previous, _delete_a_feature, _add_a_column, _replace_in_the_web_app],
)
async def test_a_dataset_changed_in_geolens_is_imported_again_with_its_new_sharing(
    client, admin_auth_header, test_db_session, clean_tables, change
):
    _stage_fixture()
    user = await _admin(test_db_session)
    admin_id, dataset = await previous_versions._seed(test_db_session)
    key = "share-changed-data"
    try:
        await previous_versions._replace(test_db_session, dataset, admin_id, ["paris"])
        await _imported_v2(
            test_db_session, user, _entry(key, visibility="private"), dataset.id
        )
        await _set_record(test_db_session, dataset.id, "private", "published")
        await change(client, admin_auth_header, test_db_session, dataset)

        for dry_run in (True, False):
            result, task = await _queue_update(
                test_db_session,
                user,
                _entry(key, visibility="public"),
                dry_run=dry_run,
            )

            # A dry run also warns that the dataset becomes more visible.
            assert (result.action, _codes(result)) == (
                "update",
                ["A053", "A057"] if dry_run else ["A053"],
            ), result
            assert "Its data is unchanged" not in result.message
            assert task.defer_async.await_count == (0 if dry_run else 1)
            # Public only once the queued import has replaced the data.
            assert await _record(test_db_session, dataset.id) == (
                "private",
                "published",
            )
    finally:
        await previous_versions._cleanup(test_db_session, dataset)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_a_narrower_sharing_of_an_edited_dataset_also_imports_the_data(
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

    result, task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private"), dry_run=dry_run
    )

    assert (result.action, _codes(result)) == ("update", ["A053"]), result
    assert "Its data is unchanged" not in result.message
    assert task.defer_async.await_count == (0 if dry_run else 1)
    assert await _record(test_db_session, dataset_id) == ("public", "published")


async def test_a_sharing_change_imports_the_data_when_the_last_publish_recorded_no_version(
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

    result, task = await _queue_update(
        test_db_session, user, _entry(key, visibility="private")
    )

    # Nothing shows that the data changed either, so there is no A053.
    assert (result.action, _codes(result)) == ("update", []), result
    assert "Its data is unchanged" not in result.message
    task.defer_async.assert_awaited_once()
    assert await _record(test_db_session, dataset_id) == ("public", "published")


async def _apply_until_it_waits(session, user, entry: dict, *, then):
    """Apply ``entry``, and run ``then`` once the apply waits on a lock."""
    async with db_module.async_session() as observer:
        applying = asyncio.create_task(_queue_update(session, user, entry))
        try:
            for _ in range(200):
                if await previous_versions._admission_waits_on_a_lock(observer):
                    break
                assert not applying.done(), applying.result()
                # test-wait: poll interval until the apply waits for the rows
                await asyncio.sleep(0.02)
            else:
                pytest.fail("the apply never waited for the dataset's rows")
            await then()
            return await asyncio.wait_for(applying, timeout=20)
        finally:
            applying.cancel()


async def test_data_changed_while_a_sharing_change_waits_for_the_rows_refuses_it_as_busy(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-changed-in-wait"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="private")
    )
    await _set_record(test_db_session, dataset_id, "private", "published")
    changed = _entry(key, visibility="public")

    async with db_module.async_session() as editor:
        await editor.execute(
            update(Dataset)
            .where(Dataset.id == dataset_id)
            .values(tile_cache_version=Dataset.tile_cache_version + 1)
        )
        result, task = await _apply_until_it_waits(
            test_db_session, user, changed, then=editor.commit
        )

    assert (result.action, result.errors) == ("error", ["dataset_busy"]), result
    assert result.message == (
        "The dataset's data changed while its sharing was being published. "
        "Publish again."
    )
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert await _jobs_of(test_db_session, key) == 1

    retried, task = await _queue_update(
        test_db_session, await _admin(test_db_session), changed
    )

    assert (retried.action, _codes(retried)) == ("update", ["A053"]), retried
    task.defer_async.assert_awaited_once()


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize("before", ["needs_import", "update_sharing"])
async def test_a_dataset_deleted_while_its_sharing_change_is_planned_is_not_owned(
    test_db_session, clean_tables, before, dry_run
):
    from app.processing.ingest import manifest_service

    _stage_fixture()
    user = await _admin(test_db_session)
    key = "share-deleted"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="private")
    )
    record_id = await test_db_session.scalar(
        select(Dataset.record_id).where(Dataset.id == dataset_id)
    )
    step = getattr(manifest_service, before)

    async def deleted_first(*args, **kwargs):
        await _commit(delete(Record).where(Record.id == record_id))
        return await step(*args, **kwargs)

    with patch.object(manifest_service, before, new=deleted_first):
        result, task = await _queue_update(
            test_db_session, user, _entry(key, visibility="public"), dry_run=dry_run
        )

    assert (result.action, _codes(result), result.message) == (
        "error",
        ["A050"],
        manifest_service.MANIFEST_KEY_NOT_OWNED,
    ), result
    task.defer_async.assert_not_awaited()


async def test_repeated_sharing_changes_all_keep_the_data(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    key = "share-twice"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="private")
    )
    await _set_record(test_db_session, dataset_id, "private", "published")

    for sharing, warned in (
        ({"visibility": "public"}, ["A057"]),
        ({"visibility": "private", "groups": [str(group.id)]}, []),
        ({"visibility": "internal", "groups": []}, ["A057"]),
    ):
        result, task = await _queue_update(
            test_db_session, user, _entry(key, **sharing)
        )

        assert (result.message, _codes(result)) == (SHARING_CHANGED, warned), result
        assert all("is now visible to" in m.message for m in result.messages)
        task.defer_async.assert_not_awaited()

    assert await _record(test_db_session, dataset_id) == ("internal", "published")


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

    assert (result.action, _codes(result)) == ("update", ["A020", "A057"]), result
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


async def test_a_sharing_change_during_a_running_reupload_is_refused_as_busy(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    admin_id, dataset = await previous_versions._seed(test_db_session)
    key = "share-during-reupload"
    sent = _entry(key, visibility="public")
    await _imported_v2(test_db_session, user, sent, dataset.id)
    shared = {**sent, "visibility": "private"}
    stager = previous_versions._stager
    refused = []

    def sharing_first(cities):
        async def stage(*args, **kwargs):
            async with db_module.async_session() as session:
                result, _task = await _queue_update(
                    session, await _admin(session), shared
                )
            refused.append((result.action, result.errors))
            return await stager(cities)(*args, **kwargs)

        return stage

    try:
        with patch.object(previous_versions, "_stager", sharing_first):
            await previous_versions._replace(
                test_db_session, dataset, admin_id, ["paris"]
            )

        assert refused == [("error", ["dataset_busy"])]
        names = await previous_versions._names(test_db_session, dataset.table_name)
        assert names == ["Paris"]
        assert await _record(test_db_session, dataset.id) == ("public", "published")
        assert await _jobs_of(test_db_session, key) == 1
        # Applied again once the re-upload has ended, the entry imports its data.
        again, task = await _queue_update(
            test_db_session, await _admin(test_db_session), shared
        )
        assert (again.action, _codes(again)) == ("update", ["A053"]), again
        task.defer_async.assert_awaited_once()
    finally:
        await previous_versions._cleanup(test_db_session, dataset)


async def _commit_a_reupload(client, headers, _session, dataset, _admin_id) -> None:
    with _stubbed_reupload_dispatch():
        job_id = await _upload_for_reupload(client, dataset.id, headers)
        response = await client.post(
            f"/datasets/{dataset.id}/reupload/{job_id}/commit",
            json={},
            headers=headers,
        )
    assert response.status_code == 202, response.text


async def _start_a_restore(client, headers, _session, dataset, _admin_id) -> None:
    with patch(
        "app.modules.catalog.datasets.api.router_previous_version."
        "defer_async_with_tenant",
        new=AsyncMock(),
    ):
        response = await client.post(
            f"/datasets/{dataset.id}/previous-version/restore",
            json={"expected_version_number": 1},
            headers=headers,
        )
    assert response.status_code == 202, response.text


async def _accept_a_held_run(client, headers, session, dataset, admin_id) -> None:
    held = IngestJob(
        dataset_id=dataset.id,
        status="failed",
        source_filename="roads.geojson",
        file_path=str(Path(settings.upload_staging_dir) / _FIXTURE),
        created_by=admin_id,
        user_metadata={"reupload": True, "dataset_id": str(dataset.id)},
    )
    session.add(held)
    await session.flush()
    version = (
        await previous_versions._dataset_row(session, dataset.id)
    ).current_version
    run = DatasetRefreshRun(
        dataset_id=dataset.id,
        ingest_job_id=held.id,
        origin_kind="upload",
        trigger="manual",
        status="blocked",
        triggered_by=admin_id,
        verification={"review_fingerprint": "fp", "live_version": version},
    )
    session.add(run)
    await session.commit()
    with patch(
        "app.modules.catalog.datasets.api.refresh_acceptance.defer_async_with_tenant",
        new=AsyncMock(),
    ):
        response = await client.post(
            f"/datasets/{dataset.id}/refresh",
            json={"accept_blocked_run_id": str(run.id)},
            headers=headers,
        )
    assert response.status_code == 202, response.text


@pytest.mark.parametrize("status", ["pending", "running"])
@pytest.mark.parametrize(
    "start", [_commit_a_reupload, _start_a_restore, _accept_a_held_run]
)
async def test_a_sharing_change_is_refused_as_busy_while_another_run_is_active(
    client, admin_auth_header, test_db_session, clean_tables, start, status
):
    _stage_fixture()
    admin_id, dataset = await previous_versions._seed(test_db_session)
    key = "share-active-run"
    changed = _entry(key, visibility="public")
    try:
        await previous_versions._replace(test_db_session, dataset, admin_id, ["paris"])
        await _imported_v2(
            test_db_session,
            await _admin(test_db_session),
            _entry(key, visibility="private"),
            dataset.id,
        )
        await _set_record(test_db_session, dataset.id, "private", "published")
        version = await _tile_version(test_db_session, dataset.id)
        await start(client, admin_auth_header, test_db_session, dataset, admin_id)
        moved = await test_db_session.execute(
            update(DatasetRefreshRun)
            .where(
                DatasetRefreshRun.dataset_id == dataset.id,
                DatasetRefreshRun.status == "pending",
            )
            .values(status=status)
        )
        assert moved.rowcount == 1
        await test_db_session.commit()

        result, task = await _queue_update(
            test_db_session, await _admin(test_db_session), changed
        )

        assert (result.action, result.errors) == ("error", ["dataset_busy"]), result
        assert result.message == (
            "A refresh, replacement or restore is running for this dataset. "
            "Wait for it to finish, then publish again."
        )
        task.defer_async.assert_not_awaited()
        assert await _tile_version(test_db_session, dataset.id) == version
        assert await _record(test_db_session, dataset.id) == ("private", "published")
        assert await _jobs_of(test_db_session, key) == 1
    finally:
        await previous_versions._cleanup(test_db_session, dataset)


@pytest.mark.parametrize("admitted", [True, False], ids=["committed", "rolled_back"])
async def test_a_sharing_change_waits_for_a_run_being_admitted_and_judges_it(
    test_db_session, clean_tables, admitted
):
    _stage_fixture()
    user = await _admin(test_db_session)
    user_id = user.id
    key = "share-run-admitted"
    dataset_id = await _published_v2(
        test_db_session, user, _entry(key, visibility="private")
    )
    await _set_record(test_db_session, dataset_id, "private", "published")

    async with db_module.async_session() as door:
        # An admission between its run's insert and its commit, before it takes
        # any of the dataset's rows itself.
        await create_pending_run(
            door,
            dataset_id=dataset_id,
            origin_kind="upload",
            trigger="manual",
            triggered_by=user_id,
            ingest_job_id=None,
            feature_count_before=1,
        )
        result, _task = await _apply_until_it_waits(
            test_db_session,
            user,
            _entry(key, visibility="public"),
            then=door.commit if admitted else door.rollback,
        )

    if admitted:
        assert (result.action, result.errors) == ("error", ["dataset_busy"]), result
        assert await _record(test_db_session, dataset_id) == ("private", "published")
        assert await _jobs_of(test_db_session, key) == 1
    else:
        assert result.message == SHARING_CHANGED, result
        assert await _record(test_db_session, dataset_id) == ("public", "published")
