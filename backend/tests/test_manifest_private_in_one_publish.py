"""One publish that lowers the sharing of a dataset and of the shared maps that show it.

The maps lose their readers first, so the dataset can follow. A map the publish
doesn't lower still blocks the dataset, and nothing ever gains a reader.
"""

from __future__ import annotations

import shutil
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select, update

import app.core.db as db_module
from app.core.processing_port import DATASET_UNAVAILABLE
from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import DatasetGroupGrant
from app.modules.catalog.maps import manifest_apply, manifest_narrowing
from app.modules.catalog.maps.models import Map, MapGroupGrant, MapShareToken
from app.modules.catalog.stories.models import Story
from app.platform.catalog_locks import CatalogLockConflict
from app.platform.extensions.defaults_processing_port import DefaultProcessingPort
from app.platform.jobs.models import IngestJob
from app.processing.ingest import manifest_maps, manifest_service
from app.processing.ingest.manifest_reservation import downloading_stage_marker
from tests.factories import create_dataset, stored_api_key
from tests.test_manifest_blocked_reapply import _KEY as _HELD_KEY, _held_apply
from tests.test_manifest_dataset_fields import (
    _manifest_dataset,
    _publish_key,
    _queue_update,
    _record,
    _request,
    _run_update,
    _set_record,
    _stage_fixture,
    _uploaded,
)
from tests.test_manifest_groups import (
    _admin_user,
    _dataset_grants,
    _editor,
    _group,
    _map_grants,
    _map_needing,
)
from tests.test_manifest_maps_apply import _apply as _apply_maps
from tests.test_manifest_maps_apply import _history, _layer, _layers, _map, _map_row
from tests.test_manifest_reapply_publication import _entry as _held_entry
from tests.test_manifest_sharing_update import _published_v2

pytestmark = pytest.mark.anyio

DATA = "parks-data"
MAP = "parks-map"


def _map_entry(**fields) -> dict:
    return _map(MAP, _layer(dataset_key=DATA), **fields)


async def _both(session, user, data, level: str) -> tuple[uuid.UUID, uuid.UUID]:
    """A dataset and a map on it, both published at ``level``."""
    _stage_fixture()
    dataset_id = await _published_v2(session, user, data(visibility=level))
    await _set_record(session, dataset_id, level, "published")
    response = await _apply_maps(session, user, _map_entry(visibility=level))
    assert response.maps[0].action == "create", response.maps
    return dataset_id, response.maps[0].map_id


@pytest.fixture
async def user(client, admin_auth_header, test_db_session, clean_tables):
    """The publisher, on a server with another account that can be cut out."""
    await _editor(client, test_db_session, admin_auth_header)
    headers, publisher = await _editor(client, test_db_session, admin_auth_header)
    test_db_session.info["publisher_headers"] = headers
    return publisher


@pytest.fixture
async def data(client, test_db_session, user):
    """Builds the dataset's entry, always over the same uploaded file."""
    headers = test_db_session.info["publisher_headers"]
    sent = await _uploaded(client, headers, DATA)
    return lambda **sharing: {**sent, **sharing}


async def _publish(session, user, entry: dict, *maps: dict, also=None, **extra):
    """The dataset's result, the maps' results and the queued task. ``also``
    is a second dataset entry of the same publish."""
    if also is not None:
        extra["datasets"] = [entry, also]
    results = []
    real = manifest_service.run_manifest_maps

    async def kept(*args, **kwargs):
        maps = await real(*args, **kwargs)
        # The publish's own answer comes last, after any dry run it makes.
        results[:] = maps
        return maps

    with patch.object(manifest_service, "run_manifest_maps", kept):
        result, task = await _queue_update(
            session, user, entry, maps=list(maps), **extra
        )
    return result, results, task


async def _level(session, map_id) -> str:
    return (await _map_row(session, map_id)).visibility


def _coded(result) -> list[tuple[str, str]]:
    return [(m.code, m.severity) for m in result.messages]


async def _reshare(map_id, visibility: str) -> None:
    async with db_module.async_session() as other:
        await other.execute(
            update(Map).where(Map.id == map_id).values(visibility=visibility)
        )
        await other.commit()


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("new_map", [True, False], ids=["map", "dataset"])
async def test_create_only_conflict_leaves_the_map_and_dataset_shared(
    test_db_session, user, data, new_map, dry_run
):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    result, [on_map], task = await _publish(
        test_db_session,
        user,
        data(visibility="private", create_only=not new_map),
        _map_entry(visibility="private", create_only=new_map),
        dry_run=dry_run,
    )
    assert _coded(result) == [("A056" if new_map else "A050", "error")]
    assert _coded(on_map) == [("A050" if new_map else "A052", "error")]
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"


@pytest.mark.parametrize("before", ["internal", "public"])
async def test_one_publish_makes_the_dataset_and_its_map_private(
    test_db_session, user, data, before
):
    dataset_id, map_id = await _both(test_db_session, user, data, before)
    sent = data(visibility="private"), _map_entry(visibility="private")

    result, [checked], _ = await _publish(test_db_session, user, *sent, dry_run=True)

    assert (result.action, result.visibility, _coded(result)) == (
        "update",
        "private",
        [],
    )
    assert (checked.action, checked.visibility, _coded(checked)) == (
        "update",
        "private",
        [],
    )
    assert await _record(test_db_session, dataset_id) == (before, "published")
    assert await _level(test_db_session, map_id) == before

    result, [written], _ = await _publish(test_db_session, user, *sent)

    assert (result.action, result.visibility, _coded(result)) == (
        "update",
        "private",
        [],
    )
    assert (written.action, written.visibility, _coded(written)) == (
        "update",
        "private",
        [],
    )
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert await _level(test_db_session, map_id) == "private"
    assert {
        "field": "visibility",
        "previous": before,
        "current": "private",
    } in [event.details for event in await _history(test_db_session, map_id)]


async def test_a_repeated_publish_brings_both_back_to_private(
    test_db_session, user, data
):
    dataset_id, map_id = await _both(test_db_session, user, data, "private")
    await _set_record(test_db_session, dataset_id, "internal", "published")
    await _reshare(map_id, "internal")

    result, [written], _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private"),
    )

    assert (result.action, _coded(result)) == ("update", []), result
    assert written.action == "update", written
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert await _level(test_db_session, map_id) == "private"


async def test_one_publish_shares_both_with_a_group_only(
    client, admin_auth_header, test_db_session, user, data
):
    group = await _group(test_db_session, user.id)
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    sharing = {"visibility": "private", "groups": [str(group.id)]}
    sent = data(**sharing), _map_entry(**sharing)

    checked, [checked_map], _ = await _publish(
        test_db_session, user, *sent, dry_run=True
    )
    assert (checked.action, checked_map.action) == ("update", "update")
    result, [written], _ = await _publish(test_db_session, user, *sent)

    assert (result.action, written.action) == ("update", "update"), result
    assert await _record(test_db_session, dataset_id) == ("restricted", "published")
    assert await _dataset_grants(test_db_session, dataset_id) == {group.id}
    assert await _level(test_db_session, map_id) == "restricted"
    assert await _map_grants(test_db_session, map_id) == {group.id}


async def _restricted(session, dataset_id, map_id, *groups) -> None:
    await _set_record(session, dataset_id, "restricted", "published")
    await _reshare(map_id, "restricted")
    for group in groups:
        session.add(DatasetGroupGrant(dataset_id=dataset_id, group_id=group.id))
        session.add(MapGroupGrant(map_id=map_id, group_id=group.id))
    await session.commit()


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize("swap", [False, True], ids=["removed", "swapped"])
async def test_a_group_leaves_both_but_a_swap_is_refused_as_before(
    client, admin_auth_header, test_db_session, user, data, swap, dry_run
):
    """Swapping a group gives the map new readers too, so the publish doesn't
    lower the map first and the dataset stays as it is."""
    _, member = await _editor(client, test_db_session, admin_auth_header)
    kept = await _group(test_db_session, user.id)
    left = await _group(test_db_session, user.id, member.id)
    new = await _group(test_db_session, user.id)
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    await _restricted(test_db_session, dataset_id, map_id, kept, left)
    groups = {"groups": [str(kept.id), *([str(new.id)] if swap else [])]}

    result, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(**groups),
        _map_entry(**groups),
        dry_run=dry_run,
    )

    stays = {kept.id, left.id}
    after = stays if swap or dry_run else {kept.id}
    assert result.action == ("error" if swap else "update"), result
    assert on_map.action == ("error" if swap else "update"), on_map
    assert await _dataset_grants(test_db_session, dataset_id) == after
    assert await _map_grants(test_db_session, map_id) == after


@pytest.mark.parametrize("reshared", [False, True], ids=["left_private", "reshared"])
async def test_replaced_data_becomes_private_when_its_job_publishes(
    client, admin_auth_header, test_db_session, clean_tables, reshared
):
    """A map shared again while the job waits blocks the job as it always
    has: the data and its readers stay as they were."""
    _stage_fixture()
    owner = await _admin_user(test_db_session)
    await _editor(client, test_db_session, admin_auth_header)
    dataset_id = await _manifest_dataset(
        test_db_session, owner, DATA, "internal", "published"
    )
    made = await _apply_maps(test_db_session, owner, _map_entry(visibility="internal"))
    map_id = made.maps[0].map_id
    entry = await _uploaded(client, admin_auth_header, DATA, visibility="private")
    owner = await _admin_user(test_db_session)

    checked, [checked_map], _ = await _publish(
        test_db_session, owner, entry, _map_entry(visibility="private"), dry_run=True
    )
    assert (checked.action, checked_map.action) == ("update", "update"), checked
    owner = await _admin_user(test_db_session)
    result, [waiting], task = await _publish(
        test_db_session, owner, entry, _map_entry(visibility="private")
    )

    assert (result.action, _coded(result)) == ("update", [])
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "private"
    assert waiting.action == "error"
    assert _coded(waiting) == [("A052", "error"), ("A077", "info")]
    assert waiting.messages[1].message == (
        "This publish took readers away from the map 'Springfield parks' and "
        "left it Private: only its owner and administrators could then see it. "
        "When it answered, the rest of the map was not updated, and these "
        "datasets were still shared as before: Road centerlines (Internal)."
    )
    assert waiting.messages[1].fix == (
        "See the datasets' own messages, then publish again."
    )

    if reshared:
        await _reshare(map_id, "internal")
        with pytest.raises(ValueError, match="used in shared maps: Springfield parks"):
            await _run_update(test_db_session, result, task)
    else:
        job = await _run_update(test_db_session, result, task)
        assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, dataset_id) == (
        "internal" if reshared else "private",
        "published",
    )


@pytest.mark.requires_ogr2ogr
@pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr")
async def test_a_held_dataset_is_named_with_the_level_it_still_has(
    test_db_session, clean_tables
):
    entry = {
        **_held_entry(_HELD_KEY, title="Resurveyed roads", intent="published"),
        "visibility": "private",
    }
    held = await _held_apply(test_db_session, _request(entry), visibility="internal")
    layer = _layer("roads", dataset_id=str(held.dataset_id))
    layer.pop("dataset_key", None)
    owner = await _admin_user(test_db_session)
    made = await _apply_maps(
        test_db_session, owner, _map(MAP, layer, visibility="internal")
    )
    map_id = made.maps[0].map_id
    owner = await _admin_user(test_db_session)

    result, [on_map], _ = await _publish(
        test_db_session, owner, entry, _map(MAP, layer, visibility="private")
    )

    assert (result.action, result.run_id) == ("blocked", held.run_id), result
    assert _coded(on_map) == [("A052", "error"), ("A077", "info")]
    assert "left it Private: only its owner" in on_map.messages[1].message
    assert on_map.messages[1].message.endswith("as before: Roads (Internal).")
    assert (await _record(test_db_session, held.dataset_id))[0] == "internal"
    assert await _level(test_db_session, map_id) == "private"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_a_map_the_publish_does_not_name_still_blocks_the_dataset(
    test_db_session, user, data, dry_run
):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    other = Map(name="Unnamed", created_by=user.id, visibility="internal")
    test_db_session.add(other)
    await test_db_session.flush()
    test_db_session.add(
        manifest_narrowing.MapLayer(map_id=other.id, dataset_id=dataset_id)
    )
    await test_db_session.commit()
    other_id = other.id

    result, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private"),
        dry_run=dry_run,
    )

    assert _coded(result) == [("A056", "error")]
    assert result.messages[0].message.endswith(
        "Cannot restrict visibility: dataset is used in shared maps: "
        "Springfield parks, Unnamed. The dataset keeps the level it has, Internal."
    )
    assert _coded(on_map) == [("A052", "error")]
    assert on_map.messages[0].message.endswith(": its dataset couldn't be published.")
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, other_id) == "internal"
    assert await _level(test_db_session, map_id) == "internal"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_a_map_left_wider_than_the_dataset_still_blocks_it(
    test_db_session, user, data, dry_run
):
    dataset_id, map_id = await _both(test_db_session, user, data, "public")

    result, _, _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="internal"),
        dry_run=dry_run,
    )

    assert _coded(result) == [("A056", "error")]
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _level(test_db_session, map_id) == "public"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_an_internal_map_does_not_block_a_dataset_that_becomes_internal(
    test_db_session, user, data, dry_run
):
    dataset_id, _ = await _both(test_db_session, user, data, "public")

    result, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(visibility="internal"),
        _map_entry(visibility="internal"),
        dry_run=dry_run,
    )

    assert (result.action, on_map.action) == ("update", "update"), result
    assert await _record(test_db_session, dataset_id) == (
        "public" if dry_run else "internal",
        "published",
    )


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_a_map_left_with_a_group_the_dataset_drops_still_blocks_it(
    client, admin_auth_header, test_db_session, user, data, dry_run
):
    _, member = await _editor(client, test_db_session, admin_auth_header)
    group = await _group(test_db_session, user.id, member.id)
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")

    result, _, _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private", groups=[str(group.id)]),
        dry_run=dry_run,
    )

    assert _coded(result) == [("A056", "error")]
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"


async def test_a_map_shared_again_before_the_dataset_is_changed_blocks_it(
    test_db_session, user, data
):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    real = manifest_service._run_entries

    async def shared_again_first(*args):
        if args[1].dry_run:
            return await real(*args)
        assert await _level(test_db_session, map_id) == "private"
        await _reshare(map_id, "internal")
        return await real(*args)

    with patch.object(manifest_service, "_run_entries", shared_again_first):
        result, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
        )

    assert _coded(result) == [("A056", "error")]
    assert "used in shared maps: Springfield parks" in result.messages[0].message
    assert "keeps the level it has, Internal" in result.messages[0].message
    assert on_map.action == "error"
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"


async def test_a_narrowing_that_fails_halfway_leaves_the_map_and_blocks_the_dataset(
    test_db_session, user, data
):
    dataset_id, map_id = await _both(test_db_session, user, data, "public")
    await _share_link(test_db_session, map_id, user.id)
    real = manifest_narrowing._narrow

    async def fails_after_writing(*args):
        await real(*args)
        raise RuntimeError("the connection went away")

    with patch.object(manifest_narrowing, "_narrow", fails_after_writing):
        result, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
        )

    assert _coded(result) == [("A056", "error")]
    assert _coded(on_map) == [("A052", "error"), ("A099", "error")]
    assert on_map.messages[1].message == manifest_apply.MAP_APPLY_FAILED
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _level(test_db_session, map_id) == "public"
    assert await _live_links(test_db_session, map_id) == 1


async def _share_link(session, map_id, user_id) -> None:
    session.add(
        MapShareToken(
            map_id=map_id,
            token_hash=uuid.uuid4().hex,
            token_hint="shared",
            created_by=user_id,
        )
    )
    await session.commit()


async def _live_links(session, map_id) -> int:
    rows = await session.scalars(
        select(MapShareToken.is_active)
        .where(MapShareToken.map_id == map_id)
        .execution_options(populate_existing=True)
    )
    return sum(rows.all())


async def test_a_public_maps_share_link_ends_with_the_first_step(
    test_db_session, user, data
):
    _, map_id = await _both(test_db_session, user, data, "public")
    await _share_link(test_db_session, map_id, user.id)
    assert await _live_links(test_db_session, map_id) == 1
    seen = []
    real = manifest_service._run_entries

    async def look(*args):
        if args[1].dry_run:
            return await real(*args)
        seen.append(await _live_links(test_db_session, map_id))
        return await real(*args)

    with patch.object(manifest_service, "_run_entries", look):
        await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
        )

    assert seen == [0]


async def test_a_map_the_caller_cannot_write_is_left_alone(
    client, admin_auth_header, test_db_session, user, data
):
    """Nor may a caller who can't edit maps lower their own through a publish."""
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    sent = data(visibility="private"), _map_entry(visibility="private")
    _, stranger = await _editor(client, test_db_session, admin_auth_header)

    result, [on_map], _ = await _publish(test_db_session, stranger, *sent)
    assert result.action == on_map.action == "error"
    assert "A077" not in [m.code for m in on_map.messages]
    assert await _level(test_db_session, map_id) == "internal"

    async def refused(*_args):
        return False

    with (
        patch.object(manifest_narrowing, "_may_edit_maps", refused),
        patch("app.modules.catalog.maps.manifest_apply._may_edit_maps", refused),
    ):
        result, [on_map], _ = await _publish(test_db_session, user, *sent)
    assert _coded(result) == [("A056", "error")]
    assert "A003" in [m.code for m in on_map.messages]
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"


async def test_a_map_right_lost_while_waiting_for_the_map_leaves_it_as_it_is(
    test_db_session, user, data
):
    """The write is judged again under the map's lock."""
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    real = manifest_apply.lock_map_layers

    async def transferred_first(session, locked_id):
        admin_id = (await _admin_user(test_db_session)).id
        async with db_module.async_session() as other:
            await other.execute(
                update(Map).where(Map.id == map_id).values(created_by=admin_id)
            )
            await other.commit()
        await real(session, locked_id)

    with patch.object(manifest_apply, "lock_map_layers", transferred_first):
        _, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
        )

    assert "A077" not in [m.code for m in on_map.messages]
    assert await _level(test_db_session, map_id) == "internal"
    assert dataset_id is not None


@pytest.mark.parametrize("before", ["internal", "private"])
async def test_a_publish_key_lowers_its_owners_map_and_widens_nothing(
    client, test_db_session, user, data, before
):
    dataset_id, map_id = await _both(test_db_session, user, data, before)
    level = "private" if before == "internal" else "internal"

    with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
        result, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility=level),
            _map_entry(visibility=level),
        )

    assert result.action != "error", result
    assert on_map.action == "update", on_map
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert await _level(test_db_session, map_id) == "private"


async def test_widening_both_is_unchanged(test_db_session, user, data):
    dataset_id, map_id = await _both(test_db_session, user, data, "private")
    levels = []
    real = manifest_service._run_entries

    async def look(*args):
        levels.append(await _level(test_db_session, map_id))
        return await real(*args)

    with patch.object(manifest_service, "_run_entries", look):
        result, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="internal"),
            _map_entry(visibility="internal"),
        )

    assert levels == ["private"]
    assert (result.action, on_map.action) == ("update", "update")
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize("refused", ["map", "other_dataset"])
async def test_a_publish_that_would_not_write_the_map_leaves_its_sharing_and_links(
    test_db_session, user, data, refused, dry_run
):
    """Ending a share link can't be undone, so the publish is judged whole
    before any map is lowered."""
    dataset_id, map_id = await _both(test_db_session, user, data, "public")
    await _share_link(test_db_session, map_id, user.id)
    layers = [_layer(dataset_key=DATA)]
    extra, fields = {}, {}
    if refused == "map":
        fields["basemap_style"] = "no-such-basemap"
    else:
        layers.append(_layer("roads", dataset_key="roads-data"))
        extra["also"] = {
            **data(visibility="private"),
            "key": "roads-data",
            "sources": [
                {"type": "vector", "uri": "not-there.geojson", "format": "geojson"}
            ],
        }

    result, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map(MAP, *layers, visibility="private", **fields),
        dry_run=dry_run,
        **extra,
    )

    assert _coded(result) == [("A056", "error")]
    assert result.messages[0].message.endswith("the level it has, Public.")
    assert on_map.action == "error"
    assert "A077" not in [m.code for m in on_map.messages]
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _level(test_db_session, map_id) == "public"
    assert await _live_links(test_db_session, map_id) == 1


async def test_a_busy_map_is_named_as_the_reason(test_db_session, user, data):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")

    async def busy(*_args):
        raise CatalogLockConflict("held")

    with patch.object(manifest_narrowing, "_lock_map_key", busy):
        result, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
        )

    assert _coded(result) == [("A056", "error")]
    assert _coded(on_map) == [("A052", "error"), ("A099", "error")]
    assert on_map.messages[1].message == manifest_apply.MAP_BUSY
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"


async def test_a_map_edited_after_the_dry_run_keeps_its_level_and_links(
    test_db_session, user, data
):
    """The dry run judged another version of the map, whose publish may now
    be refused after its links ended."""
    dataset_id, map_id = await _both(test_db_session, user, data, "public")
    await _share_link(test_db_session, map_id, user.id)
    real = manifest_narrowing._narrow_one

    async def edited_first(*args, judged, **kwargs):
        if judged is not None:
            async with db_module.async_session() as other:
                await other.execute(
                    update(Map).where(Map.id == map_id).values(name="Renamed")
                )
                await other.commit()
        return await real(*args, judged=judged, **kwargs)

    with patch.object(manifest_narrowing, "_narrow_one", edited_first):
        result, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
        )

    assert _coded(result) == [("A056", "error")]
    assert _coded(on_map) == [("A052", "error"), ("A099", "error")]
    assert on_map.messages[1].message == manifest_narrowing.MAP_CHANGED
    assert await _record(test_db_session, dataset_id) == ("public", "published")
    assert await _level(test_db_session, map_id) == "public"
    assert await _live_links(test_db_session, map_id) == 1


async def test_several_maps_of_one_publish_are_all_lowered(test_db_session, user, data):
    """Lowering one doesn't make the next look edited."""
    group = await _group(test_db_session, user.id)
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    layer = _layer(dataset_key=DATA)
    second = _map("second-map", layer, visibility="internal")
    third = _map("third-map", layer, visibility="internal")
    made = await _apply_maps(test_db_session, user, second, third)
    ids = [map_id, *(result.map_id for result in made.maps)]
    sharing = {"visibility": "private", "groups": [str(group.id)]}

    result, maps, _ = await _publish(
        test_db_session,
        user,
        data(**sharing),
        _map_entry(**sharing),
        {**second, "visibility": "private"},
        {**third, **sharing},
    )

    assert (result.action, [m.action for m in maps]) == ("update", ["update"] * 3)
    assert (await _record(test_db_session, dataset_id))[0] == "restricted"
    assert [await _level(test_db_session, id_) for id_ in ids] == [
        "restricted",
        "private",
        "restricted",
    ]


async def test_a_map_published_alone_to_a_group_records_the_level_it_had(
    test_db_session, user, data
):
    group = await _group(test_db_session, user.id)
    _, map_id = await _both(test_db_session, user, data, "internal")

    entry = _map_entry(visibility="private", groups=[str(group.id)])
    await _apply_maps(test_db_session, user, entry)

    assert [
        (event.details["previous"], event.details["current"])
        for event in await _history(test_db_session, map_id)
        if event.action == "map.visibility_update"
    ] == [("internal", "restricted")]


async def test_a_layer_by_id_keeps_the_general_answer(test_db_session, user, data):
    """What a key belongs to isn't told to a layer that names the dataset by id."""
    dataset_id, _ = await _both(test_db_session, user, data, "internal")
    test_db_session.add(other := Map(name="Other", created_by=user.id))
    other.visibility = "internal"
    await test_db_session.flush()
    test_db_session.add(
        manifest_narrowing.MapLayer(map_id=other.id, dataset_id=dataset_id)
    )
    await test_db_session.commit()

    result, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map(MAP, _layer(dataset_id=str(dataset_id)), visibility="private"),
    )

    assert _coded(result) == [("A056", "error")]
    [told] = on_map.messages
    assert told.code == "A052"
    assert told.message.endswith(DATASET_UNAVAILABLE)


async def test_a_dataset_already_at_its_groups_level_needs_no_map_lowered(
    test_db_session, user, data
):
    group = await _group(test_db_session, user.id)
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    await _set_record(test_db_session, dataset_id, "restricted", "published")
    test_db_session.add(DatasetGroupGrant(dataset_id=dataset_id, group_id=group.id))
    await test_db_session.commit()
    sharing = {"visibility": "private", "groups": [str(group.id)]}
    levels = []
    real = manifest_service._run_entries

    async def look(*args):
        levels.append(await _level(test_db_session, map_id))
        return await real(*args)

    with patch.object(manifest_service, "_run_entries", look):
        _, [on_map], _ = await _publish(
            test_db_session, user, data(**sharing), _map_entry(**sharing)
        )

    assert (levels, on_map.action) == (["internal"], "update")
    assert await _level(test_db_session, map_id) == "restricted"


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "no_link"])
async def test_a_waiting_map_says_when_its_links_ended(
    client, admin_auth_header, test_db_session, clean_tables, linked
):
    _stage_fixture()
    owner = await _admin_user(test_db_session)
    await _manifest_dataset(test_db_session, owner, DATA, "public", "published")
    made = await _apply_maps(test_db_session, owner, _map_entry(visibility="public"))
    map_id = made.maps[0].map_id
    owner = await _admin_user(test_db_session)
    await test_db_session.execute(
        delete(MapShareToken).where(MapShareToken.map_id == map_id)
    )
    if linked:
        await _share_link(test_db_session, map_id, owner.id)
    await test_db_session.commit()
    entry = await _uploaded(client, admin_auth_header, DATA, visibility="private")
    owner = await _admin_user(test_db_session)

    _, [waiting], _ = await _publish(
        test_db_session, owner, entry, _map_entry(visibility="private")
    )

    assert _coded(waiting) == [("A052", "error"), ("A077", "info")]
    ended = "Its share links and embeds stopped working." in waiting.messages[1].message
    assert ended == linked
    assert await _live_links(test_db_session, map_id) == 0


async def test_a_map_left_as_it_is_leaves_the_maps_that_depend_on_it(
    test_db_session, user, data
):
    """One map in error keeps the dataset shared, which fails the other map
    too, so neither is lowered."""
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    other = _map("roads-map", _layer(dataset_key=DATA), visibility="internal")
    made = await _apply_maps(test_db_session, user, other)
    other_id = made.maps[0].map_id

    result, maps, _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private"),
        {**other, "visibility": "private", "basemap_style": "no-such-basemap"},
    )

    assert _coded(result) == [("A056", "error")]
    assert [m.action for m in maps] == ["error", "error"]
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"
    assert await _level(test_db_session, other_id) == "internal"


async def test_maps_that_fail_one_after_another_end_the_judging(
    client, test_db_session, user, data
):
    """The third map's error keeps the roads shared, which fails the second
    map, which keeps the parks shared, which fails the first. None is lowered,
    and the publish is judged once for each map it drops."""
    parks_id, first_id = await _both(test_db_session, user, data, "internal")
    headers = test_db_session.info["publisher_headers"]
    roads = await _uploaded(client, headers, "roads-data")
    roads_id = await _published_v2(
        test_db_session, user, {**roads, "visibility": "internal"}
    )
    await _set_record(test_db_session, roads_id, "internal", "published")
    parks_layer = _layer(dataset_key=DATA)
    roads_layer = _layer("roads", dataset_key="roads-data")
    second = _map("second-map", parks_layer, roads_layer, visibility="internal")
    third = _map("third-map", roads_layer, visibility="internal")
    made = await _apply_maps(test_db_session, user, second, third)
    ids = [first_id, *(result.map_id for result in made.maps)]
    runs = []
    real = manifest_service._run_entries

    async def counted(*args):
        runs.append(args[1].dry_run)
        return await real(*args)

    with patch.object(manifest_service, "_run_entries", counted):
        result, maps, _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
            {**second, "visibility": "private"},
            {**third, "visibility": "private", "basemap_style": "no-such-basemap"},
            also={**roads, "visibility": "private"},
        )

    assert runs == [True, True, True, False]
    assert result.action == "error"
    assert [on_map.action for on_map in maps] == ["error"] * 3
    assert [await _level(test_db_session, id_) for id_ in ids] == ["internal"] * 3
    for dataset_id in (parks_id, roads_id):
        assert (await _record(test_db_session, dataset_id))[0] == "internal"


@pytest.mark.parametrize(("limit", "level"), [(2, "private"), (1, "internal")])
async def test_no_map_is_lowered_when_the_dry_runs_run_out(
    client, test_db_session, user, data, monkeypatch, limit, level
):
    """The roads map fails the first dry run; the second passes."""
    monkeypatch.setattr(manifest_narrowing, "MAX_DRY_RUNS", limit)
    parks_id, map_id = await _both(test_db_session, user, data, "internal")
    headers = test_db_session.info["publisher_headers"]
    roads = await _uploaded(client, headers, "roads-data", visibility="internal")
    roads_id = await _published_v2(test_db_session, user, roads)
    await _set_record(test_db_session, roads_id, "internal", "published")
    failing = _map("roads-map", _layer(dataset_key="roads-data"), visibility="internal")
    made = await _apply_maps(test_db_session, user, failing)

    await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private"),
        {**failing, "visibility": "private", "basemap_style": "no-such-basemap"},
        also={**roads, "visibility": "private"},
    )

    assert (await _record(test_db_session, parks_id))[0] == level
    assert await _level(test_db_session, map_id) == level
    assert await _level(test_db_session, made.maps[0].map_id) == "internal"


async def test_the_dry_run_does_not_publish_another_entrys_draft(
    client, test_db_session, user, data
):
    """The dry run takes the intent of the roads' abandoned download. The
    apply settles that download, so the roads keep their own status."""
    await _both(test_db_session, user, data, "internal")
    headers = test_db_session.info["publisher_headers"]
    sent = await _uploaded(client, headers, "roads-data")
    roads_id = await _manifest_dataset(
        test_db_session, user, "roads-data", "internal", "draft"
    )
    fingerprint = manifest_service.manifest_dataset_fingerprint(
        _request(sent).datasets[0]
    )
    test_db_session.add(
        IngestJob(
            source_filename="roads.geojson",
            created_by=user.id,
            status="running",
            started_at=datetime.now(timezone.utc) - timedelta(days=2),
            user_metadata={
                "manifest_key": "roads-data",
                "manifest_version": "2",
                "manifest_fingerprint": fingerprint,
                "manifest_publication_intent": "published",
                **downloading_stage_marker(),
            },
        )
    )
    await test_db_session.commit()
    del sent["publication"]

    result, [on_map], task = await _publish(
        test_db_session,
        user,
        sent,
        _map_entry(visibility="private"),
        also=data(visibility="private"),
    )

    assert (result.action, on_map.action) == ("update", "update"), result
    assert "A022" in [m.code for m in result.messages]
    assert (await _run_update(test_db_session, result, task)).status == "complete"
    assert await _record(test_db_session, roads_id) == ("internal", "draft")


@pytest.mark.parametrize(
    "by_hand", ["nothing", "added", "removed", "swapped", "private", "internal"]
)
async def test_a_republished_group_map_ends_shared_as_the_manifest_says(
    test_db_session, user, data, by_hand
):
    """Sharing the map already has isn't written again; any change made in
    between is put back."""
    _, map_id = await _both(test_db_session, user, data, "internal")
    first, second, third = [
        (await _group(test_db_session, user.id)).id for _ in range(3)
    ]
    entry = _map_entry(visibility="private", groups=[str(first), str(second)])
    await _apply_maps(test_db_session, user, entry)
    assert await _map_grants(test_db_session, map_id) == {first, second}
    if by_hand in ("added", "swapped"):
        test_db_session.add(MapGroupGrant(map_id=map_id, group_id=third))
    if by_hand in ("removed", "swapped"):
        await test_db_session.execute(
            delete(MapGroupGrant).where(
                MapGroupGrant.map_id == map_id, MapGroupGrant.group_id == second
            )
        )
    await test_db_session.commit()
    if by_hand in ("private", "internal"):
        await _reshare(map_id, by_hand)
    audited = await _audited(test_db_session, map_id, "groups")

    [again] = (await _apply_maps(test_db_session, user, entry)).maps

    assert (again.action, again.visibility) == ("update", "restricted"), again
    assert await _level(test_db_session, map_id) == "restricted"
    assert await _map_grants(test_db_session, map_id) == {first, second}
    written = await _audited(test_db_session, map_id, "groups") - audited
    # An internal map keeps its grants, so there only the level is written.
    assert written == int(by_hand not in ("nothing", "internal"))


async def _sharing_changes(session, map_id) -> list[tuple[str, str]]:
    """Every level change the map's history tells of since it was created."""
    changes = []
    for event in await _history(session, map_id):
        moved = event.details
        if event.action == "manifest.publish":
            moved = moved.get("visibility")
        elif event.action != "map.visibility_update":
            continue
        if moved:
            changes.append((moved["previous"], moved["current"]))
    assert changes.pop(0) == ("private", "internal")
    return changes


async def _audited(session, map_id, field: str) -> int:
    rows = await session.scalars(
        select(AuditLog.details).where(
            AuditLog.resource_id == map_id, AuditLog.action == "map.update"
        )
    )
    return sum(field in (details.get("changed_fields") or ()) for details in rows)


@pytest.mark.parametrize("to_group", [False, True], ids=["private", "group"])
async def test_the_map_records_one_change_of_sharing_and_no_edit(
    test_db_session, user, data, to_group
):
    """The step that lowers the map is no edit made in GeoLens: the same
    request and the next ones still replace its styling."""
    group = await _group(test_db_session, user.id)
    _, map_id = await _both(test_db_session, user, data, "internal")
    sharing = {"visibility": "private"}
    if to_group:
        sharing["groups"] = [str(group.id)]
    level = "restricted" if to_group else "private"
    audited = await _audited(test_db_session, map_id, "visibility")

    for opacity in (0.4, 0.7):
        layer = _layer(dataset_key=DATA, opacity=opacity)
        entry = _map(MAP, layer, styling="replace_if_unedited", **sharing)
        _, [on_map], _ = await _publish(test_db_session, user, data(**sharing), entry)

        assert (on_map.action, on_map.styling, _coded(on_map)) == (
            "update",
            "applied",
            [],
        )
        [stored] = await _layers(test_db_session, map_id)
        assert stored.opacity == opacity
        assert await _sharing_changes(test_db_session, map_id) == [("internal", level)]
        assert await _audited(test_db_session, map_id, "visibility") == audited + 1
        assert await _audited(test_db_session, map_id, "groups") == int(to_group)
    assert await _level(test_db_session, map_id) == level


@pytest.mark.parametrize("before", ["internal", "public", "restricted"])
@pytest.mark.parametrize("to_group", [False, True], ids=["private", "group"])
async def test_the_history_of_a_lowered_map_is_one_change_then_the_publish(
    client, admin_auth_header, test_db_session, user, data, before, to_group
):
    _, member = await _editor(client, test_db_session, admin_auth_header)
    kept = await _group(test_db_session, user.id)
    left = await _group(test_db_session, user.id, member.id)
    level = "internal" if before == "restricted" else before
    dataset_id, map_id = await _both(test_db_session, user, data, level)
    if before == "restricted":
        await _restricted(test_db_session, dataset_id, map_id, kept, left)
    known = {event.id for event in await _history(test_db_session, map_id)}
    sharing = {"visibility": "private", "groups": [str(kept.id)] if to_group else []}

    result, [on_map], _ = await _publish(
        test_db_session, user, data(**sharing), _map_entry(**sharing)
    )

    after = "restricted" if to_group else "private"
    assert (result.action, on_map.action) == ("update", "update"), result
    assert await _level(test_db_session, map_id) == after
    changed = [("map.visibility_update", before, after)] if before != after else []
    assert [
        (event.action, event.details.get("previous"), event.details.get("current"))
        for event in await _history(test_db_session, map_id)
        if event.id not in known
    ] == [*changed, ("manifest.publish", None, None)]


@pytest.mark.parametrize("theirs", [True, False], ids=["another_owner", "own"])
async def test_only_the_callers_own_datasets_decide_that_a_map_is_lowered_first(
    client, admin_auth_header, test_db_session, user, data, theirs
):
    """Lowering the map for a key of somebody else's would tell the caller
    how that dataset is shared."""
    _, map_id = await _both(test_db_session, user, data, "internal")
    await _set_record(
        test_db_session,
        (await _layers(test_db_session, map_id))[0].dataset_id,
        "private",
        "published",
    )
    _, other = await _editor(client, test_db_session, admin_auth_header)
    headers = test_db_session.info["publisher_headers"]
    roads = await _uploaded(client, headers, "roads-data", visibility="internal")
    roads_id = await _published_v2(test_db_session, other if theirs else user, roads)
    await _set_record(test_db_session, roads_id, "internal", "published")
    # On the map, but in no layer the publish names.
    test_db_session.add(manifest_narrowing.MapLayer(map_id=map_id, dataset_id=roads_id))
    await test_db_session.commit()
    levels = []
    real = manifest_service._run_entries

    async def look(*args):
        if not args[1].dry_run:
            levels.append(await _level(test_db_session, map_id))
        return await real(*args)

    with patch.object(manifest_service, "_run_entries", look):
        _, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
            also={**roads, "visibility": "private"},
        )

    assert levels == ["internal" if theirs else "private"]
    assert "A077" not in [m.code for m in on_map.messages]


async def test_the_map_sent_again_after_the_job_is_written_as_if_first(
    client, admin_auth_header, test_db_session, clean_tables
):
    _stage_fixture()
    owner = await _admin_user(test_db_session)
    await _editor(client, test_db_session, admin_auth_header)
    await _manifest_dataset(test_db_session, owner, DATA, "internal", "published")
    made = await _apply_maps(test_db_session, owner, _map_entry(visibility="internal"))
    map_id = made.maps[0].map_id
    entry = await _uploaded(client, admin_auth_header, DATA, visibility="private")
    sent = _map(
        MAP,
        _layer(dataset_key=DATA, opacity=0.4),
        styling="replace_if_unedited",
        visibility="private",
    )
    owner = await _admin_user(test_db_session)
    result, _, task = await _publish(test_db_session, owner, entry, sent)
    await _run_update(test_db_session, result, task)

    owner = await _admin_user(test_db_session)
    again = await _apply_maps(test_db_session, owner, sent)

    [written] = again.maps
    assert (written.action, written.styling, _coded(written)) == (
        "update",
        "applied",
        [],
    )
    [stored] = await _layers(test_db_session, map_id)
    assert stored.opacity == 0.4
    assert await _sharing_changes(test_db_session, map_id) == [("internal", "private")]


async def test_a_map_with_datasets_the_publish_leaves_out_is_lowered_alone(
    test_db_session, user, data
):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    other = await create_dataset(
        test_db_session, created_by=user.id, name="Roads", visibility="internal"
    )
    other_id = other.id
    entry = _map(
        MAP,
        _layer(dataset_key=DATA),
        _layer("roads", dataset_id=str(other_id)),
        visibility="internal",
    )
    await _apply_maps(test_db_session, user, entry)

    result, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        {**entry, "visibility": "private"},
    )

    assert (result.action, on_map.action) == ("update", "update"), on_map
    assert await _record(test_db_session, dataset_id) == ("private", "published")
    assert (await _record(test_db_session, other_id))[0] == "internal"
    assert await _level(test_db_session, map_id) == "private"
    assert len(await _layers(test_db_session, map_id)) == 2


@pytest.mark.parametrize("with_dataset", [False, True], ids=["map_step", "one_publish"])
async def test_a_map_in_a_published_story_is_lowered_as_the_map_alone_is(
    test_db_session, user, data, with_dataset
):
    """A story's reach is judged when the story is written, not its maps."""
    _, map_id = await _both(test_db_session, user, data, "internal")
    scene = {"chapters": [{"id": "one", "scene": {"map_id": str(map_id)}}]}
    story = Story(
        title="Parks",
        visibility="internal",
        draft=scene,
        published=scene,
        created_by=user.id,
    )
    test_db_session.add(story)
    await test_db_session.commit()
    story_id = story.id
    try:
        entry = _map_entry(visibility="private")
        if with_dataset:
            _, [on_map], _ = await _publish(
                test_db_session, user, data(visibility="private"), entry
            )
        else:
            [on_map] = (await _apply_maps(test_db_session, user, entry)).maps

        assert (on_map.action, _coded(on_map)) == ("update", [])
        assert await _level(test_db_session, map_id) == "private"
        stories = select(Story.visibility, Story.published).where(Story.id == story_id)
        assert (await test_db_session.execute(stories)).one() == ("internal", scene)
    finally:
        await test_db_session.execute(delete(Story).where(Story.id == story_id))
        await test_db_session.commit()


async def test_a_map_stays_as_it_is_when_no_dataset_needs_it_lowered(
    test_db_session, user, data
):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    await _set_record(test_db_session, dataset_id, "private", "published")

    _, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private", basemap_style="no-such-basemap"),
    )

    assert _coded(on_map) == [("A099", "error")]
    assert await _level(test_db_session, map_id) == "internal"


async def test_a_port_without_the_step_publishes_as_before(test_db_session, user, data):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")

    class Older:
        """A port written before the step existed."""

        def __getattr__(self, name):
            if name == "maps_narrowed_first":
                raise AttributeError(name)
            return getattr(DefaultProcessingPort(), name)

    with patch.object(manifest_maps, "get_processing_port", Older):
        result, [on_map], _ = await _publish(
            test_db_session,
            user,
            data(visibility="private"),
            _map_entry(visibility="private"),
        )

    assert _coded(result) == [("A056", "error")]
    assert _coded(on_map) == [("A052", "error")]
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, map_id) == "internal"


async def test_another_owners_shared_map_is_not_lowered(
    client, admin_auth_header, test_db_session, user, data
):
    """It never blocked the dataset either: it only loses the layer."""
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    _, other = await _editor(client, test_db_session, admin_auth_header)
    group = await _group(test_db_session, other.id)
    await _map_needing(test_db_session, other, group, dataset_id)

    result, _, _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private"),
    )

    assert result.action == "update", result
    levels = await test_db_session.scalars(
        select(Map.visibility).where(Map.created_by == other.id)
    )
    assert levels.all() == ["restricted"]
    assert await _level(test_db_session, map_id) == "private"
