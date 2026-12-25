"""One publish that lowers the sharing of a dataset and of the shared maps that show it.

The maps lose their readers first, so the dataset can follow. A map the publish
doesn't lower still blocks the dataset, and nothing ever gains a reader.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import select, update

import app.core.db as db_module
from app.modules.catalog.datasets.domain.models import DatasetGroupGrant
from app.modules.catalog.maps import manifest_apply, manifest_narrowing
from app.modules.catalog.maps.models import Map, MapGroupGrant, MapShareToken
from app.platform.extensions.defaults_processing_port import DefaultProcessingPort
from app.processing.ingest import manifest_maps, manifest_service
from tests.factories import stored_api_key
from tests.test_manifest_dataset_fields import (
    _manifest_dataset,
    _publish_key,
    _queue_update,
    _record,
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
from tests.test_manifest_maps_apply import _history, _layer, _map, _map_row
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
    headers = test_db_session.info.pop("publisher_headers")
    sent = await _uploaded(client, headers, DATA)
    return lambda **sharing: {**sent, **sharing}


async def _publish(session, user, entry: dict, *maps: dict, **extra):
    """The dataset's result, the maps' results and the queued task."""
    results = []
    real = manifest_service.run_manifest_maps

    async def kept(*args, **kwargs):
        maps = await real(*args, **kwargs)
        results.extend(maps)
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
    assert "visible to nobody else" in waiting.messages[1].message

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
        "Cannot restrict visibility: dataset is used in shared maps: Unnamed"
    )
    assert _coded(on_map) == [("A052", "error"), ("A077", "info")]
    assert on_map.messages[0].message.endswith(": its dataset couldn't be published.")
    assert await _record(test_db_session, dataset_id) == ("internal", "published")
    assert await _level(test_db_session, other_id) == "internal"
    assert await _level(test_db_session, map_id) == (
        "internal" if dry_run else "private"
    )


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
    assert await _level(test_db_session, map_id) == (
        "public" if dry_run else "internal"
    )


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
    assert await _level(test_db_session, map_id) == (
        "internal" if dry_run else "restricted"
    )


async def test_a_map_shared_again_before_the_dataset_is_changed_blocks_it(
    test_db_session, user, data
):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")
    real = manifest_service._run_entries

    async def shared_again_first(*args):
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
    assert _coded(on_map) == [("A052", "error")]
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
async def test_a_map_with_an_error_of_its_own_says_its_sharing_was_lowered(
    test_db_session, user, data, dry_run
):
    dataset_id, map_id = await _both(test_db_session, user, data, "internal")

    result, [on_map], _ = await _publish(
        test_db_session,
        user,
        data(visibility="private"),
        _map_entry(visibility="private", basemap_style="no-such-basemap"),
        dry_run=dry_run,
    )

    assert result.action == "update", result
    assert _coded(on_map) == [("A099", "error"), ("A077", "info")]
    assert ("would still lower" in on_map.messages[1].message) == dry_run
    assert await _level(test_db_session, map_id) == (
        "internal" if dry_run else "private"
    )
    assert dataset_id is not None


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
