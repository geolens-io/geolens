"""A version 2 entry published again unchanged puts back the visibility and groups it names, and leaves everything else in the dataset alone.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, update

import app.core.db as db_module
from app.core.config import settings
from app.core.identity import IdentitySnapshot
from app.modules.auth.models import User
from app.modules.catalog.collections.models import CollectionDataset
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
)
from app.platform.jobs.models import IngestJob
from app.platform.jobs.sweep import fail_stale_jobs
from app.platform.record_audience import VISIBILITY_ORDER
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.refresh.service import create_pending_run
from app.processing.ingest.manifest_links import level_with_groups
from app.processing.ingest.manifest_service import MANIFEST_KEY_NOT_OWNED
from app.processing.ingest.manifest_sharing_update import (
    SHARING_CHANGED,
    SHARING_NARROWED,
    SHARING_RESTORED,
    SHARING_WOULD_BE_RESTORED,
    _narrowed,
)
from tests import test_previous_version_2590 as previous_versions
from tests.factories import stored_api_key
from tests.test_manifest_dataset_fields import (
    _admin,
    _entry,
    _in_flight,
    _publish_key,
    _published_by_manifest,
    _queue_update,
    _record,
    _request,
    _set_record,
    _stage_fixture,
    _uploaded,
)
from tests.test_manifest_groups import (
    _dataset_grants,
    _editor,
    _group,
    _shared_through,
)
from tests.test_manifest_maps_apply import (
    _apply as _apply_maps,
    _dataset as _map_dataset,
    _layer,
    _map,
)
from tests.test_manifest_sharing_update import (
    _apply_until_it_waits,
    _audited,
    _bump_tile_cache_version,
    _codes,
    _delete_a_feature,
    _imported_v2,
    _latest_job,
    _published_v2,
    _restore_previous,
    _restrict_public,
    _tile_version,
)
from tests.write_recheck_races import _commit, _transfer_dataset
from tests.write_recheck_races import people as people

pytestmark = pytest.mark.anyio


async def _dataset_jobs(session, dataset_id: uuid.UUID) -> int:
    return await session.scalar(
        select(func.count())
        .select_from(IngestJob)
        .where(IngestJob.dataset_id == dataset_id)
    )


async def _publication_version(session, dataset_id: uuid.UUID) -> int:
    return await session.scalar(
        select(Dataset.publication_version).where(Dataset.id == dataset_id)
    )


async def _state(session, dataset_id: uuid.UUID) -> tuple:
    """All an apply that writes nothing must leave alone."""
    return (
        await _record(session, dataset_id),
        await _dataset_grants(session, dataset_id),
        await _dataset_jobs(session, dataset_id),
        await _publication_version(session, dataset_id),
        await _tile_version(session, dataset_id),
        await session.scalar(
            select(Record.updated_at)
            .join(Dataset, Dataset.record_id == Record.id)
            .where(Dataset.id == dataset_id)
        ),
        len(await _audited(session, dataset_id)),
    )


async def _grant(session, dataset_id: uuid.UUID, *groups) -> None:
    session.add_all(
        [
            DatasetGroupGrant(dataset_id=dataset_id, group_id=group.id)
            for group in groups
        ]
    )
    await session.commit()


async def _share_in_geolens(client, headers, dataset_id, *groups) -> None:
    response = await client.put(
        f"/datasets/{dataset_id}/groups/",
        json={"group_ids": [str(group.id) for group in groups]},
        headers=headers,
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("changes", [{}, {"title": "Changed"}], ids=["same", "changed"])
async def test_create_only_never_restores_sharing_or_replaces_the_dataset(
    client, admin_auth_header, test_db_session, clean_tables, changes
):
    _stage_fixture()
    user = await _admin(test_db_session)
    added = await _group(test_db_session, user.id)
    entry = _entry("restore-create-only", visibility="private", groups=[])
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")
    await _share_in_geolens(client, admin_auth_header, dataset_id, added)
    before = await _state(test_db_session, dataset_id)

    result, task = await _queue_update(
        test_db_session, user, {**entry, **changes, "create_only": True}
    )

    assert (result.action, _codes(result)) == ("error", ["A050"])
    task.defer_async.assert_not_awaited()
    assert await _state(test_db_session, dataset_id) == before


async def test_a_group_added_in_geolens_is_removed_by_the_same_publish(
    client, admin_auth_header, test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    added = await _group(test_db_session, user.id)
    key = "restore-added"
    entry = _entry(key, visibility="private", groups=[])
    dataset_id = await _published_v2(test_db_session, user, entry)
    published_by = (await _latest_job(test_db_session, key)).id
    await _set_record(test_db_session, dataset_id, "private", "published")
    await _share_in_geolens(client, admin_auth_header, dataset_id, added)
    assert await _record(test_db_session, dataset_id) == ("restricted", "published")
    signed_for = await _publication_version(test_db_session, dataset_id)
    audited = len(await _audited(test_db_session, dataset_id))

    result, task = await _queue_update(test_db_session, user, entry)

    assert (result.action, result.message) == ("update", SHARING_RESTORED), result
    assert (result.visibility, result.groups) == ("private", [])
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert await _dataset_grants(test_db_session, dataset_id) == set()
    # Tile URLs signed for the group's members end with their access.
    assert await _publication_version(test_db_session, dataset_id) > signed_for
    assert len(await _audited(test_db_session, dataset_id)) == audited + 1
    job = await test_db_session.get(IngestJob, result.job_id)
    assert (job.status, job.dataset_id) == ("complete", dataset_id)
    assert (await _latest_job(test_db_session, key)).id == published_by

    before = await _state(test_db_session, dataset_id)
    again, task = await _queue_update(test_db_session, user, entry)

    assert (again.action, again.job_id, _codes(again)) == ("skip", published_by, [])
    task.defer_async.assert_not_awaited()
    assert await _state(test_db_session, dataset_id) == before


async def test_a_group_removed_in_geolens_is_shared_with_again(
    client, admin_auth_header, test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    mine = await _group(test_db_session, user.id)
    key = "restore-removed"
    entry = _entry(key, visibility="private", groups=[str(mine.id)])
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    await _grant(test_db_session, dataset_id, mine)
    await _share_in_geolens(client, admin_auth_header, dataset_id)
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    before = await _state(test_db_session, dataset_id)

    preview, task = await _queue_update(test_db_session, user, entry, dry_run=True)

    assert (preview.action, preview.message, _codes(preview)) == (
        "update",
        SHARING_WOULD_BE_RESTORED,
        ["A057"],
    ), preview
    assert mine.name in preview.messages[0].message
    assert (preview.visibility, preview.groups) == ("restricted", [mine.name])
    assert await _state(test_db_session, dataset_id) == before

    result, task = await _queue_update(test_db_session, user, entry)

    assert (result.action, result.message, _codes(result)) == (
        "update",
        SHARING_RESTORED,
        ["A057"],
    ), result
    [warned] = result.messages
    assert "is now visible to" in warned.message and mine.name in warned.message
    assert (result.visibility, result.groups) == ("restricted", [mine.name])
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("restricted", "published")
    assert await _dataset_grants(test_db_session, dataset_id) == {mine.id}
    assert (
        user.id,
        "metadata.edit",
        {"visibility": "restricted", "group_ids": [str(mine.id)]},
    ) in await _audited(test_db_session, dataset_id)


@pytest.mark.parametrize(
    "now, warned",
    [("private", ["A057"]), ("public", [])],
    ids=["narrowed", "widened"],
)
async def test_a_visibility_changed_in_geolens_is_set_back(
    test_db_session, clean_tables, now, warned
):
    _stage_fixture()
    user = await _admin(test_db_session)
    entry = _entry(f"restore-level-{now}", visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, now, "published")

    preview, _task = await _queue_update(test_db_session, user, entry, dry_run=True)
    assert (preview.action, _codes(preview)) == ("update", warned), preview
    assert await _record(test_db_session, dataset_id) == (now, "published")

    result, task = await _queue_update(test_db_session, user, entry)

    assert (result.message, result.visibility) == (SHARING_RESTORED, "internal")
    assert _codes(result) == warned
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("internal", "published")


async def test_private_without_groups_ends_a_group_share_and_keeps_its_grant(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    entry = _entry("restore-private", visibility="private")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    await _grant(test_db_session, dataset_id, group)

    result, _task = await _queue_update(test_db_session, user, entry)

    assert (result.message, result.visibility, result.groups) == (
        SHARING_RESTORED,
        "private",
        [],
    )
    assert await _dataset_grants(test_db_session, dataset_id) == {group.id}
    again, _task = await _queue_update(test_db_session, user, entry)
    assert again.action == "skip"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize(
    "named, now, granted",
    [
        ({}, "public", True),
        ({"groups": []}, "public", False),
        ({"visibility": "internal"}, "internal", True),
        ({"visibility": "private", "groups": ["mine"]}, "restricted", True),
        ({"visibility": "internal", "groups": ["mine"]}, "internal", True),
    ],
    ids=["neither", "level_omitted", "groups_omitted", "restricted", "both"],
)
async def test_a_dataset_shared_as_its_entry_names_is_skipped_and_not_written(
    test_db_session, clean_tables, named, now, granted, dry_run
):
    _stage_fixture()
    user = await _admin(test_db_session)
    mine = await _group(test_db_session, user.id)
    if named.get("groups"):
        named = {**named, "groups": [str(mine.id)]}
    entry = _entry("restore-matches", **named)
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, now, "published")
    if granted:
        await _grant(test_db_session, dataset_id, mine)
    before = await _state(test_db_session, dataset_id)

    result, task = await _queue_update(test_db_session, user, entry, dry_run=dry_run)

    assert (result.action, _codes(result)) == ("skip", []), result
    task.defer_async.assert_not_awaited()
    assert await _state(test_db_session, dataset_id) == before


async def test_a_version_1_entry_leaves_the_sharing_alone(
    test_db_session, clean_tables
):
    from tests.test_manifest_dataset_fields import _apply, _request

    _stage_fixture()
    user = await _admin(test_db_session)
    entry = _entry("restore-v1")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "internal", "published")

    response, _queue = await _apply(test_db_session, user, _request(entry, version="1"))

    assert response.results[0].action == "skip", response.results[0]
    assert await _record(test_db_session, dataset_id) == ("internal", "published")


async def test_a_publish_key_restores_no_group_and_says_so_without_writing(
    client, admin_auth_header, test_db_session, clean_tables
):
    user = await _admin(test_db_session)
    mine = await _group(test_db_session, user.id)
    entry = await _uploaded(
        client,
        admin_auth_header,
        "restore-key-add",
        visibility="private",
        groups=[str(mine.id)],
    )
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")
    credential = await stored_api_key(test_db_session, user)
    before = await _state(test_db_session, dataset_id)

    for _ in range(2):
        with _publish_key(test_db_session, credential):
            result, _task = await _queue_update(test_db_session, user, entry)

        assert (result.action, _codes(result)) == ("skip", ["A056"]), result
        assert await _state(test_db_session, dataset_id) == before


async def test_a_publish_key_widens_no_level_and_may_remove_a_group(
    client, admin_auth_header, test_db_session, clean_tables
):
    user = await _admin(test_db_session)
    added = await _group(test_db_session, user.id)
    level = await _uploaded(
        client, admin_auth_header, "restore-key-level", visibility="internal"
    )
    groups = await _uploaded(
        client, admin_auth_header, "restore-key-remove", visibility="private", groups=[]
    )
    levelled = await _published_v2(test_db_session, user, level)
    grouped = await _published_v2(test_db_session, user, groups)
    await _set_record(test_db_session, levelled, "private", "published")
    await _set_record(test_db_session, grouped, "restricted", "published")
    await _grant(test_db_session, grouped, added)

    with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
        kept, _task = await _queue_update(test_db_session, user, level)
        removed, _task = await _queue_update(test_db_session, user, groups)

    assert (kept.action, _codes(kept)) == ("skip", ["A056"]), kept
    assert await _record(test_db_session, levelled) == ("private", "published")
    assert (removed.action, _codes(removed)) == ("update", []), removed
    assert f"upload:{removed.unused_upload_id}" == groups["sources"][0]["uri"]
    assert await _record(test_db_session, grouped) == ("private", "published")
    assert await _dataset_grants(test_db_session, grouped) == set()


async def _apply_with_map(session, user, entry: dict, entry_map: dict, **extra):
    """Apply a dataset entry and a map entry in one manifest; both results."""
    answer = await _apply_maps(session, user, entry_map, datasets=[entry], **extra)
    return answer.results[0], answer.maps[0]


async def _published_with_map(session, user, entry: dict) -> tuple[uuid.UUID, dict]:
    """Publish ``entry`` and a private map of it, with a map entry that
    repeats that map."""
    dataset_id = await _published_v2(session, user, entry)
    await _set_record(
        session, dataset_id, entry.get("visibility", "private"), "published"
    )
    entry_map = _map(
        f"{entry['key']}-map",
        _layer(dataset_key=entry["key"]),
        visibility="private",
        groups=[],
    )
    _, created = await _apply_with_map(session, user, entry, entry_map)
    assert created.action == "create", created
    return dataset_id, entry_map


async def test_a_map_and_dataset_shared_in_geolens_are_both_private_after_one_apply(
    client, admin_auth_header, test_db_session, clean_tables
):
    from tests.test_manifest_groups import _map_grants, _map_row

    _stage_fixture()
    user = IdentitySnapshot.of(await _admin(test_db_session))
    _, member = await _editor(client, test_db_session, admin_auth_header)
    group = await _group(test_db_session, user.id, member.id)
    entry = _entry("restore-with-map", visibility="private", groups=[])
    dataset_id, entry_map = await _published_with_map(test_db_session, user, entry)
    _, shown = await _apply_with_map(test_db_session, user, entry, entry_map)
    response = await client.put(
        f"/maps/{shown.map_id}/groups/",
        json={"group_ids": [str(group.id)], "confirm": "share_datasets"},
        headers=admin_auth_header,
    )
    assert response.status_code == 200, response.text
    assert await _dataset_grants(test_db_session, dataset_id) == {group.id}

    checked, again = await _apply_with_map(
        test_db_session, user, entry, entry_map, dry_run=True
    )
    assert (checked.action, _codes(checked), again.action) == ("update", [], "update")
    assert (checked.visibility, checked.groups) == ("private", [])
    assert await _dataset_grants(test_db_session, dataset_id) == {group.id}
    assert await _map_grants(test_db_session, shown.map_id) == {group.id}

    narrowed, _ = await _apply_with_map(test_db_session, user, entry, entry_map)

    assert (narrowed.message, _codes(narrowed)) == (SHARING_RESTORED, []), narrowed
    assert await _map_grants(test_db_session, shown.map_id) == set()
    assert await _dataset_grants(test_db_session, dataset_id) == set()
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert (await _map_row(test_db_session, shown.map_id)).visibility == "private"


async def test_a_group_swap_a_publish_key_may_not_make_leaves_the_map_entry_to_run(
    client, admin_auth_header, test_db_session, clean_tables
):
    user = await _admin(test_db_session)
    named = await _group(test_db_session, user.id)
    other = await _group(test_db_session, user.id)
    entry = await _uploaded(
        client,
        admin_auth_header,
        "restore-key-swap",
        visibility="private",
        groups=[str(named.id)],
    )
    dataset_id, entry_map = await _published_with_map(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    await test_db_session.execute(
        delete(DatasetGroupGrant).where(DatasetGroupGrant.dataset_id == dataset_id)
    )
    await _grant(test_db_session, dataset_id, other)
    before = await _state(test_db_session, dataset_id)

    with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
        result, again = await _apply_with_map(test_db_session, user, entry, entry_map)

    assert (result.action, result.errors) == ("skip", []), result
    assert [(m.code, m.severity) for m in result.messages] == [("A056", "warning")]
    assert again.action == "update", again
    assert await _state(test_db_session, dataset_id) == before


@pytest.mark.parametrize("exists", [False, True], ids=["unknown", "not_a_member"])
async def test_a_group_left_off_doesnt_make_every_publish_a_change(
    client, admin_auth_header, test_db_session, clean_tables, exists
):
    headers, editor = await _editor(client, test_db_session, admin_auth_header)
    mine = await _group(test_db_session, editor.id)
    left_off = (await _group(test_db_session)).id if exists else uuid.uuid4()
    entry = await _uploaded(
        client,
        headers,
        "restore-left-off",
        visibility="private",
        groups=[str(mine.id), str(left_off)],
    )
    dataset_id = await _published_v2(test_db_session, editor, entry)
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    await _grant(test_db_session, dataset_id, mine)
    before = await _state(test_db_session, dataset_id)

    for dry_run in (True, False, False):
        result, _task = await _queue_update(
            test_db_session, editor, entry, dry_run=dry_run
        )

        assert (result.action, _codes(result)) == ("skip", ["A058"]), result
        assert str(left_off) in result.messages[0].message
        assert await _state(test_db_session, dataset_id) == before


async def _edited_record(session, dataset_id: uuid.UUID) -> tuple:
    return tuple(
        (
            await session.execute(
                select(Record.title, Record.summary, Record.license)
                .join(Dataset, Dataset.record_id == Record.id)
                .where(Dataset.id == dataset_id)
            )
        ).one()
    )


async def test_what_was_edited_in_geolens_stays_when_the_sharing_is_restored(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "restore-edited-record"
    entry = _entry(
        key,
        visibility="private",
        description="As published",
        metadata={"crs": "EPSG:4326", "license": "CC-BY-4.0", "tags": ["roads"]},
    )
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "public", "draft")
    record_id = select(Dataset.record_id).where(Dataset.id == dataset_id)
    await _commit(
        update(Record)
        .where(Record.id == record_id.scalar_subquery())
        .values(title="Edited", summary="Edited too", license="ODbL-1.0")
    )

    result, _task = await _queue_update(test_db_session, user, entry)

    assert (result.message, _codes(result)) == (SHARING_RESTORED, []), result
    # The entry's intent is published; the draft set in GeoLens stays one.
    assert await _record(test_db_session, dataset_id) == ("private", "draft")
    assert await _edited_record(test_db_session, dataset_id) == (
        "Edited",
        "Edited too",
        "ODbL-1.0",
    )


@pytest.mark.parametrize("change", [_restore_previous, _delete_a_feature])
@pytest.mark.parametrize(
    "now, ends, message",
    [
        ("public", "internal", SHARING_NARROWED),
        ("private", "private", None),
    ],
    ids=["raised", "lowered"],
)
async def test_a_level_only_comes_down_on_data_changed_in_geolens(
    client,
    admin_auth_header,
    test_db_session,
    clean_tables,
    change,
    now,
    ends,
    message,
):
    _stage_fixture()
    user = await _admin(test_db_session)
    admin_id, dataset = await previous_versions._seed(test_db_session)
    entry = _entry("restore-changed-data", visibility="internal")
    try:
        await previous_versions._replace(test_db_session, dataset, admin_id, ["paris"])
        await _imported_v2(test_db_session, user, entry, dataset.id)
        await _set_record(test_db_session, dataset.id, now, "published")
        await change(client, admin_auth_header, test_db_session, dataset)
        rows = await previous_versions._names(test_db_session, dataset.table_name)
        version = await _tile_version(test_db_session, dataset.id)
        before = await _state(test_db_session, dataset.id)

        preview, _task = await _queue_update(test_db_session, user, entry, dry_run=True)
        assert _codes(preview) == ["A053"], preview
        assert await _state(test_db_session, dataset.id) == before

        result, task = await _queue_update(test_db_session, user, entry)

        assert preview.action == result.action == ("update" if message else "skip")
        assert _codes(result) == ["A053"], result
        assert message is None or result.message == message
        task.defer_async.assert_not_awaited()
        assert await _record(test_db_session, dataset.id) == (ends, "published")
        assert (
            await previous_versions._names(test_db_session, dataset.table_name) == rows
        )
        assert await _tile_version(test_db_session, dataset.id) == version
        if message is None:
            assert await _state(test_db_session, dataset.id) == before

        # The data still counts as changed for the next publish that differs.
        changed, task = await _queue_update(
            test_db_session, user, {**entry, "visibility": "public"}
        )
        assert "A053" in _codes(changed), changed
        assert changed.message != SHARING_CHANGED
        task.defer_async.assert_awaited_once()
    finally:
        await previous_versions._cleanup(test_db_session, dataset)


@pytest.mark.parametrize(
    "level, has, names, ends, action, kept_back",
    [
        ("restricted", "a", "ab", "a", "skip", True),
        ("restricted", "ab", "a", "a", "update", False),
        ("restricted", "ac", "ab", "a", "update", True),
        ("private", "", "a", "", "skip", True),
        ("private", "a", "a", "a", "skip", True),
        ("internal", "ab", "a", "a", "update", False),
    ],
    ids=[
        "removed_stays_removed",
        "extra_removed",
        "one_of_each",
        "all_removed_stay_removed",
        "dormant_grant_stays_dormant",
        "level_raised",
    ],
)
async def test_groups_are_only_removed_on_data_changed_in_geolens(
    test_db_session, clean_tables, level, has, names, ends, action, kept_back
):
    _stage_fixture()
    user = await _admin(test_db_session)
    groups = {name: await _group(test_db_session, user.id) for name in "abc"}
    entry = _entry(
        "restore-edited-groups",
        visibility="private",
        groups=[str(groups[name].id) for name in names],
    )
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, level, "published")
    await _grant(test_db_session, dataset_id, *(groups[name] for name in has))
    await _bump_tile_cache_version(test_db_session, dataset_id)
    before = await _state(test_db_session, dataset_id)
    expected_level = "restricted" if level == "internal" else level

    preview, _task = await _queue_update(test_db_session, user, entry, dry_run=True)
    assert await _state(test_db_session, dataset_id) == before
    result, task = await _queue_update(test_db_session, user, entry)

    for answer in (preview, result):
        assert answer.action == action, answer
        assert _codes(answer) == ["A053"]
        [warning] = answer.messages
        assert "isn't sent again" in warning.message
        assert ("narrower sharing" in warning.message) is kept_back
        assert warning.severity == ("warning" if kept_back else "info")
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == (expected_level, "published")
    assert await _dataset_grants(test_db_session, dataset_id) == {
        groups[name].id for name in ends
    }
    if action == "skip":
        assert await _state(test_db_session, dataset_id) == before
    again, _task = await _queue_update(test_db_session, user, entry)
    assert again.action == "skip", again


async def test_groups_within_a_wider_named_level_stay_on_changed_data(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    entry = _entry("restore-edited-within", visibility="internal", groups=[])
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    await _grant(test_db_session, dataset_id, group)
    await _bump_tile_cache_version(test_db_session, dataset_id)
    before = await _state(test_db_session, dataset_id)

    result, _task = await _queue_update(test_db_session, user, entry)

    assert (result.action, _codes(result)) == ("skip", ["A053"]), result
    assert await _state(test_db_session, dataset_id) == before


async def test_a_publish_key_isnt_told_that_changed_data_would_widen_the_sharing(
    client, admin_auth_header, test_db_session, clean_tables
):
    user = await _admin(test_db_session)
    entry = await _uploaded(
        client, admin_auth_header, "restore-edited-key", visibility="internal"
    )
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")
    await _bump_tile_cache_version(test_db_session, dataset_id)

    signed_in, _task = await _queue_update(test_db_session, user, entry)
    with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
        by_key, _task = await _queue_update(test_db_session, user, entry)

    in_geolens = "To share it with more people, change its sharing in GeoLens"
    assert [(m.code, m.fix) for m in signed_in.messages] == [
        ("A053", f"{in_geolens}, or publish changed data.")
    ]
    assert [(m.code, m.fix) for m in by_key.messages] == [("A053", f"{in_geolens}.")]


async def test_only_a_group_that_can_be_shared_with_counts_as_kept_back(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    entry = _entry(
        "restore-edited-unknown",
        visibility="private",
        groups=[str(group.id), str(uuid.uuid4())],
    )
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    await _grant(test_db_session, dataset_id, group)
    await _bump_tile_cache_version(test_db_session, dataset_id)

    result, _task = await _queue_update(test_db_session, user, entry)

    assert (result.action, _codes(result)) == ("skip", ["A058", "A053"]), result
    assert "narrower sharing" not in result.messages[1].message


async def test_data_changed_during_the_wait_keeps_the_narrower_sharing(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    entry = _entry("restore-edit-race", visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")

    async with db_module.async_session() as other:
        await other.execute(
            update(Dataset)
            .where(Dataset.id == dataset_id)
            .values(tile_cache_version=Dataset.tile_cache_version + 1)
        )
        result, _task = await _apply_until_it_waits(
            test_db_session, user, entry, then=other.commit
        )

    assert (result.action, _codes(result)) == ("skip", ["A053"]), result
    assert await _record(test_db_session, dataset_id) == ("private", "published")


_NOT_SENT = "Your data isn't sent again, and GeoLens keeps its version."


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize("visibility", [None, "private"], ids=["unnamed", "named"])
async def test_only_a_publish_that_replaces_data_changed_in_geolens_warns(
    test_db_session, clean_tables, visibility, dry_run
):
    """A repeated publish overwrites nothing, so it only notes the change."""
    _stage_fixture()
    user = await _admin(test_db_session)
    entry = _entry(f"repeat-edited-{uuid.uuid4().hex[:6]}", visibility=visibility)
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")

    same, _task = await _queue_update(test_db_session, user, entry, dry_run=dry_run)
    assert (same.action, same.messages) == ("skip", []), same

    await _bump_tile_cache_version(test_db_session, dataset_id)
    before = await _state(test_db_session, dataset_id)
    result, task = await _queue_update(test_db_session, user, entry, dry_run=dry_run)

    assert (result.action, result.errors) == ("skip", []), result
    [note] = result.messages
    assert (note.code, note.severity) == ("A053", "info")
    assert _NOT_SENT in note.message
    assert "publish again" in note.fix
    task.defer_async.assert_not_awaited()
    assert await _state(test_db_session, dataset_id) == before

    [source] = entry["sources"]
    uri = f"{uuid.uuid4().hex}.geojson"
    (Path(settings.upload_staging_dir) / uri).write_text(
        '{"type": "FeatureCollection", "features": []}'
    )
    changed = {**entry, "sources": [{**source, "uri": uri}]}
    replaced, _task = await _queue_update(
        test_db_session, user, changed, dry_run=dry_run
    )
    assert replaced.action == "update", replaced
    [warning] = replaced.messages
    assert (warning.code, warning.severity) == ("A053", "warning")
    assert _NOT_SENT not in warning.message


async def test_a_repeated_version_1_publish_answers_the_same_on_changed_data(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "repeat-edited-v1"
    dataset_id = await _published_by_manifest(test_db_session, user, key)

    same, _task = await _queue_update(test_db_session, user, _entry(key), version="1")
    await _bump_tile_cache_version(test_db_session, dataset_id)
    edited, _task = await _queue_update(test_db_session, user, _entry(key), version="1")

    assert same.action == "skip", same
    assert edited.model_dump() == same.model_dump()


def _readers(level: str, groups: set, role_granted: bool) -> set:
    """Who reads a dataset besides its owner and admins."""
    members = {"role", *_GROUPS}
    return {
        "private": set(),
        "restricted": groups | ({"role"} if role_granted else set()),
        "internal": members | {"signed in"},
        "public": members | {"signed in", "anonymous"},
    }[level]


_GROUPS = (uuid.uuid4(), uuid.uuid4())
_SUBSETS = [set(), {_GROUPS[0]}, {_GROUPS[1]}, set(_GROUPS)]


async def test_narrowed_sharing_never_lets_anyone_new_in():
    """Every level, group and role mix, against every sharing an entry names."""
    for level, granted, role, named, groups in itertools.product(
        VISIBILITY_ORDER,
        _SUBSETS,
        (False, True),
        (None, "private", "internal", "public"),
        (None, *_SUBSETS),
    ):
        entry = _request(_entry("narrowed", visibility=named)).datasets[0]
        entry = entry.model_copy(
            update={"groups": None if groups is None else list(groups)}
        )
        left = _narrowed(entry, level, granted)
        kept = granted if left.groups is None else set(left.groups)
        names = None if left.groups is None else [str(g) for g in left.groups]
        after = level_with_groups(left.visibility or level, names, role)

        assert _readers(after, kept, role) <= _readers(level, granted, role), (
            level,
            granted,
            role,
            named,
            groups,
        )


async def test_a_publish_that_recorded_no_data_version_counts_as_changed(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "restore-no-baseline"
    entry = _entry(key, visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    imported = await _latest_job(test_db_session, key)
    imported.user_metadata = {
        name: value
        for name, value in imported.user_metadata.items()
        if name != "manifest_tile_cache_version"
    }
    await test_db_session.commit()

    await _set_record(test_db_session, dataset_id, "private", "published")
    kept, _task = await _queue_update(test_db_session, user, entry)
    assert (kept.action, _codes(kept)) == ("skip", ["A053"]), kept
    assert "can't tell" in kept.messages[0].message

    await _set_record(test_db_session, dataset_id, "public", "published")
    lowered, task = await _queue_update(test_db_session, user, entry)
    assert (lowered.message, _codes(lowered)) == (SHARING_NARROWED, []), lowered
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    task.defer_async.assert_not_awaited()


@pytest.mark.parametrize(
    "create_only, pending_owner",
    [(False, None), (True, None), (True, "caller"), (True, "other")],
)
async def test_another_owners_sharing_is_not_restored(
    test_db_session, clean_tables, people, create_only, pending_owner
):
    _stage_fixture()
    user = await _admin(test_db_session)
    entry = _entry(f"restore-owner-{uuid.uuid4().hex[:6]}", visibility="private")
    dataset_id = await _published_v2(test_db_session, user, entry)
    if pending_owner is not None:
        job = await _in_flight(test_db_session, user, entry, reupload=True)
        job.status = "pending"
        job.dataset_id = dataset_id
        if pending_owner == "other":
            job.created_by = people["target"]
        await test_db_session.commit()
    user_id = user.id
    await _set_record(test_db_session, dataset_id, "public", "published")
    await _commit(_transfer_dataset(dataset_id, people["target"]))
    if create_only:
        message = "This dataset key is already in use."
        fix = "Use a different key for the new dataset."
    else:
        message = MANIFEST_KEY_NOT_OWNED
        fix = (
            "Publish as new with a new key, or ask an admin to transfer "
            "the dataset to you."
        )

    try:
        for dry_run in (True, False):
            result, task = await _queue_update(
                test_db_session,
                await _admin(test_db_session),
                {**entry, "create_only": create_only},
                dry_run=dry_run,
            )

            assert (result.action, result.message, result.errors) == (
                "error",
                message,
                [message],
            ), result
            assert [
                (m.code, m.severity, m.message, m.fix) for m in result.messages
            ] == [("A050", "error", message, fix)]
            assert result.dataset_id is result.job_id is result.run_id is None
            assert result.visibility is result.links is result.groups is None
            assert not result.job_pending
            task.defer_async.assert_not_awaited()
            assert await _record(test_db_session, dataset_id) == ("public", "published")
    finally:
        await _commit(_transfer_dataset(dataset_id, user_id))


async def test_a_dataset_transferred_during_the_wait_is_neither_skipped_nor_shared(
    test_db_session, clean_tables, people
):
    _stage_fixture()
    user = await _admin(test_db_session)
    user_id = user.id
    entry = _entry(f"restore-transfer-{uuid.uuid4().hex[:6]}", visibility="private")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")
    try:
        async with db_module.async_session() as other:
            await _lock(other, dataset_id)
            await other.execute(_transfer_dataset(dataset_id, people["target"]))
            result, _task = await _apply_until_it_waits(
                test_db_session, user, entry, then=other.commit
            )

        assert (result.action, _codes(result)) == ("error", ["A050"]), result
    finally:
        await _commit(_transfer_dataset(dataset_id, user_id))


async def _lock(session, dataset_id: uuid.UUID) -> None:
    await session.execute(
        select(Dataset.id).where(Dataset.id == dataset_id).with_for_update()
    )


@pytest.mark.parametrize("starts", ["matching", "differing"])
async def test_sharing_changed_during_the_wait_is_what_the_publish_judges(
    test_db_session, clean_tables, starts
):
    _stage_fixture()
    user = await _admin(test_db_session)
    group = await _group(test_db_session, user.id)
    entry = _entry(f"restore-race-{starts}", visibility="internal", groups=[])
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "internal", "published")
    if starts == "differing":
        await _grant(test_db_session, dataset_id, group)

    async with db_module.async_session() as other:
        await _lock(other, dataset_id)
        if starts == "matching":
            other.add(DatasetGroupGrant(dataset_id=dataset_id, group_id=group.id))
            await other.flush()
        else:
            await other.execute(
                delete(DatasetGroupGrant).where(
                    DatasetGroupGrant.dataset_id == dataset_id
                )
            )
        result, _task = await _apply_until_it_waits(
            test_db_session, user, entry, then=other.commit
        )

    expected = "update" if starts == "matching" else "skip"
    assert result.action == expected, result
    assert await _dataset_grants(test_db_session, dataset_id) == set()


@pytest.mark.parametrize(
    "starts, becomes, action",
    [("internal", "public", "update"), ("public", "internal", "skip")],
    ids=["matching", "differing"],
)
async def test_a_level_changed_during_the_wait_is_what_the_publish_judges(
    test_db_session, clean_tables, starts, becomes, action
):
    _stage_fixture()
    user = await _admin(test_db_session)
    entry = _entry(f"restore-level-race-{starts}", visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, starts, "published")
    record_id = select(Dataset.record_id).where(Dataset.id == dataset_id)

    async with db_module.async_session() as other:
        await _lock(other, dataset_id)
        await other.execute(
            update(Record)
            .where(Record.id == record_id.scalar_subquery())
            .values(visibility=becomes)
            .execution_options(synchronize_session=False)
        )
        result, _task = await _apply_until_it_waits(
            test_db_session, user, entry, then=other.commit
        )

    assert result.action == action, result
    assert await _record(test_db_session, dataset_id) == ("internal", "published")


@pytest.mark.parametrize("repeats", [True, False], ids=["repeated", "changed"])
async def test_the_dataset_page_keeps_the_import_warnings_after_a_sharing_publish(
    client, admin_auth_header, test_db_session, clean_tables, repeats
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "restore-import-warnings"
    entry = _entry(key, visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    imported = await _latest_job(test_db_session, key)
    imported_id = imported.id
    imported.user_metadata = {**imported.user_metadata, "archive_failed": True}
    await test_db_session.commit()
    now = "public" if repeats else "internal"
    await _set_record(test_db_session, dataset_id, now, "published")

    result, _task = await _queue_update(
        test_db_session,
        user,
        entry if repeats else {**entry, "visibility": "private"},
    )
    latest = await client.get(
        f"/jobs/by-dataset/{dataset_id}", headers=admin_auth_header
    )

    assert result.message == (SHARING_RESTORED if repeats else SHARING_CHANGED)
    assert result.job_id != imported_id
    assert (latest.json()["id"], latest.json()["archive_failed"]) == (
        str(imported_id),
        True,
    )


@pytest.mark.parametrize("repeats", [True, False], ids=["repeated", "changed"])
async def test_the_job_purge_keeps_the_last_import_behind_a_sharing_publish(
    client, admin_auth_header, test_db_session, clean_tables, monkeypatch, repeats
):
    monkeypatch.setattr(settings, "ingest_jobs_retention_days", 30)
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "restore-job-purge"
    entry = _entry(key, visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    imported = await _latest_job(test_db_session, key)
    imported.created_at -= timedelta(days=50)
    imported.completed_at -= timedelta(days=50)
    if repeats:
        then = imported.created_at + timedelta(days=5)
        imported = IngestJob(
            status="complete",
            created_by=user.id,
            dataset_id=dataset_id,
            source_filename="replaced-in-geolens.geojson",
            created_at=then,
            completed_at=then,
        )
        test_db_session.add(imported)
    await test_db_session.commit()
    imported_id = imported.id
    now = "public" if repeats else "internal"
    await _set_record(test_db_session, dataset_id, now, "published")
    result, _task = await _queue_update(
        test_db_session,
        user,
        entry if repeats else {**entry, "visibility": "private"},
    )
    assert (result.action, result.job_id != imported_id) == ("update", True), result

    async def shown() -> str | None:
        response = await client.get(
            f"/jobs/by-dataset/{dataset_id}", headers=admin_auth_header
        )
        return (response.json() or {}).get("id")

    assert await shown() == str(imported_id)
    await fail_stale_jobs(test_db_session)

    assert await shown() == str(imported_id)


async def test_sharing_is_not_restored_while_another_run_may_replace_the_data(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    user_id = user.id
    entry = _entry("restore-active-run", visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "internal", "published")
    await create_pending_run(
        test_db_session,
        dataset_id=dataset_id,
        origin_kind="upload",
        trigger="manual",
        triggered_by=user_id,
        ingest_job_id=None,
        feature_count_before=1,
    )
    await test_db_session.commit()

    matching, _task = await _queue_update(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")
    differing, _task = await _queue_update(
        test_db_session, await _admin(test_db_session), entry
    )

    assert matching.action == "skip", matching
    assert (differing.action, differing.errors) == ("error", ["dataset_busy"])
    assert await _record(test_db_session, dataset_id) == ("private", "published")


async def test_an_in_flight_job_of_the_entry_still_answers_for_it(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "restore-in-flight"
    entry = _entry(key, visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "private", "published")
    queued = await _in_flight(
        test_db_session,
        user,
        entry,
        manifest_version="2",
        visibility="internal",
        manifest_requested_visibility="internal",
    )

    result, _task = await _queue_update(test_db_session, user, entry)

    assert (result.action, result.job_id, result.job_pending) == (
        "skip",
        queued.id,
        True,
    ), result
    assert await _record(test_db_session, dataset_id) == ("private", "published")


async def test_a_held_run_stays_newer_than_the_publish_it_waits_behind(
    test_db_session, clean_tables
):
    from app.processing.ingest.manifest_sharing_update import _held_run_waits

    _stage_fixture()
    user = await _admin(test_db_session)
    key = "restore-held"
    entry = _entry(key, visibility="internal")
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "public", "published")
    published = await _latest_job(test_db_session, key)
    published_id = published.id
    held = await _in_flight(
        test_db_session, user, {**entry, "title": "Resurveyed"}, manifest_version="2"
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

    result, _task = await _queue_update(test_db_session, user, entry)
    again, _task = await _queue_update(test_db_session, user, entry)

    assert result.message == SHARING_RESTORED, result
    assert (again.action, again.job_id) == ("skip", published_id)
    published = await test_db_session.get(IngestJob, published_id)
    assert await _held_run_waits(test_db_session, key, published)


async def test_public_is_not_restored_for_a_caller_the_restriction_bars(
    client, test_db_session, clean_tables, people, monkeypatch
):
    _restrict_public(monkeypatch, when="before")
    headers, owner_id = people["owner"]
    # A plain value: a refused apply rolls back, which expires the row.
    owner = IdentitySnapshot.of(await test_db_session.get(User, owner_id))
    entry = await _uploaded(
        client, headers, f"restore-public-{uuid.uuid4().hex[:6]}", visibility="public"
    )
    dataset_id, entry_map = await _published_with_map(test_db_session, owner, entry)

    matching, _task = await _queue_update(test_db_session, owner, entry)
    await _set_record(test_db_session, dataset_id, "internal", "published")
    refused, again = await _apply_with_map(test_db_session, owner, entry, entry_map)
    fallback, _task = await _queue_update(
        test_db_session, owner, entry, public_fallback="internal"
    )

    assert (matching.action, _codes(matching)) == ("skip", []), matching
    assert (refused.action, refused.errors, again.action) == ("skip", [], "update")
    [kept] = refused.messages
    assert (kept.code, kept.severity) == ("A020", "warning")
    assert "keeps the sharing it has" in kept.message
    assert (fallback.action, _codes(fallback)) == ("skip", ["A020"]), fallback
    assert await _record(test_db_session, dataset_id) == ("internal", "published")


async def test_a_caller_barred_from_public_can_still_remove_a_group_from_a_public_dataset(
    client, test_db_session, clean_tables, people, monkeypatch
):
    _restrict_public(monkeypatch, when="before")
    headers, owner_id = people["owner"]
    owner = IdentitySnapshot.of(await test_db_session.get(User, owner_id))
    added = await _group(test_db_session, owner_id)
    entry = await _uploaded(
        client,
        headers,
        f"restore-public-group-{uuid.uuid4().hex[:6]}",
        visibility="public",
        groups=[],
    )
    dataset_id = await _published_v2(test_db_session, owner, entry)
    await _set_record(test_db_session, dataset_id, "public", "published")
    await _grant(test_db_session, dataset_id, added)

    result, _task = await _queue_update(test_db_session, owner, entry)

    assert (result.action, _codes(result)) == ("update", []), result
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _dataset_grants(test_db_session, dataset_id) == set()


async def test_a_group_one_of_the_owners_maps_needs_is_not_removed(
    client, admin_auth_header, test_db_session, clean_tables
):
    _stage_fixture()
    user = IdentitySnapshot.of(await _admin(test_db_session))
    _, member = await _editor(client, test_db_session, admin_auth_header)
    entry = _entry("restore-map-needs", visibility="private", groups=[])
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    await _shared_through(test_db_session, user, member, dataset_id)
    before = await _state(test_db_session, dataset_id)

    for dry_run in (True, False):
        result, _task = await _queue_update(
            test_db_session, user, entry, dry_run=dry_run
        )

        assert (result.action, _codes(result)) == ("skip", ["A056"]), result
        assert await _state(test_db_session, dataset_id) == before


async def test_a_restored_dataset_joins_the_collection_its_entry_names(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    entry = _entry(
        "restore-collection",
        visibility="internal",
        collection={"name": f"restore-{uuid.uuid4().hex[:8]}"},
    )
    dataset_id = await _published_v2(test_db_session, user, entry)
    await _set_record(test_db_session, dataset_id, "public", "published")

    result, _task = await _queue_update(test_db_session, user, entry)

    assert (result.message, _codes(result)) == (SHARING_RESTORED, []), result
    assert await test_db_session.scalar(
        select(func.count())
        .select_from(CollectionDataset)
        .where(CollectionDataset.dataset_id == dataset_id)
    )


async def test_a_repeated_map_entry_already_restores_its_groups(
    client, admin_auth_header, test_db_session, clean_tables
):
    from tests.test_manifest_groups import _map_grants, _map_row

    _, editor = await _editor(client, test_db_session, admin_auth_header)
    dataset_id = await _map_dataset(test_db_session, editor.id)
    added = await _group(test_db_session, editor.id)
    entry = _map(
        "restore-map",
        _layer(dataset_id=str(dataset_id)),
        visibility="private",
        groups=[],
    )
    [created] = (await _apply_maps(test_db_session, editor, entry)).maps
    response = await client.put(
        f"/maps/{created.map_id}/groups/",
        json={"group_ids": [str(added.id)], "confirm": "map_only"},
        headers=admin_auth_header,
    )
    assert response.status_code == 200, response.text
    assert await _map_grants(test_db_session, created.map_id) == {added.id}

    [again] = (await _apply_maps(test_db_session, editor, entry)).maps

    assert (again.action, again.visibility) == ("update", "private")
    assert await _map_grants(test_db_session, created.map_id) == set()
    row = await _map_row(test_db_session, created.map_id)
    assert row.visibility == "private"
