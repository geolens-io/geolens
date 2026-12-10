"""A map, layer or sharing write is judged again, as a new request would be,
once it has waited on the rows it changes.

One test per kind of change that can land while a write waits: the caller's
role, account, API key or key epoch, a group membership, a dataset's
visibility and the permission matrix. Each commits the change from another
session at the moment the write is judged again (the ``_before_recheck``
seam), then asserts the status a new request would get and that nothing was
written. Two tests use real lock waits: an account change the write waits
on, and a share and a deactivation that take their rows in one order.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as db_module
from app.core.persistent_config import ROLE_PERMISSIONS
from app.modules.auth.models import ApiKey, User
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
)
from app.modules.catalog.maps.models import Map, MapGroupGrant
from tests.factories import create_dataset
from tests.test_dataset_group_grants import _new_group
from tests.test_layer_write_read_recheck import _layer_count, _leave, _map
from tests.test_manifest_maps_apply import _apply, _as_publish_key
from tests.test_manifest_maps_apply import _dataset as _manifest_dataset
from tests.test_manifest_maps_apply import _layer as _manifest_layer
from tests.test_manifest_maps_apply import _map as _manifest_map
from tests.test_manifest_maps_dry_run import _person
from tests.test_map_share_waits_on_dataset_change import _until_blocked
from tests.write_recheck_races import (  # noqa: F401 - fixtures
    _deactivate,
    _move_to_role,
    at_recheck,
    people,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("clean_tables")]

_REVOKED = "Could not validate credentials"


def _make_private(record_id: uuid.UUID):
    return update(Record).where(Record.id == record_id).values(visibility="private")


async def _map_groups(session: AsyncSession, map_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        await session.scalars(
            select(MapGroupGrant.group_id).where(MapGroupGrant.map_id == map_id)
        )
    )


async def _dataset_groups(session: AsyncSession, dataset_id: uuid.UUID) -> set:
    return set(
        await session.scalars(
            select(DatasetGroupGrant.group_id).where(
                DatasetGroupGrant.dataset_id == dataset_id
            )
        )
    )


async def test_an_admin_demoted_meanwhile_cannot_change_anothers_layers(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    admin_headers, admin_id = people["admin"]
    dataset = await create_dataset(
        test_db_session, created_by=owner_id, visibility="public"
    )
    dataset_id = dataset.id
    map_id = await _map(client, owner_headers)

    judged = at_recheck(_move_to_role(admin_id, "editor"))
    resp = await client.patch(
        f"/maps/{map_id}/layers",
        json={"added": [{"dataset_id": str(dataset_id)}]},
        headers=admin_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert await _layer_count(test_db_session, map_id) == 0


async def test_an_account_deactivated_meanwhile_adds_no_layer(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=owner_id, visibility="public"
    )
    dataset_id = dataset.id
    map_id = await _map(client, owner_headers)

    judged = at_recheck(_deactivate(owner_id))
    resp = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(dataset_id)},
        headers=owner_headers,
    )

    assert judged()
    assert (resp.status_code, resp.json()["detail"]) == (401, _REVOKED), resp.text
    assert await _layer_count(test_db_session, map_id) == 0


async def test_a_map_author_key_revoked_meanwhile_saves_nothing(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    """A map_author key may save a map's view and add layers, never replace
    them, so its full save here moves the view."""
    owner_headers, _ = people["owner"]
    minted = await client.post(
        "/auth/api-keys/",
        json={"name": "author", "scope": "map_author"},
        headers=owner_headers,
    )
    assert minted.status_code == 201, minted.text
    key_id, key = uuid.UUID(minted.json()["id"]), {"X-Api-Key": minted.json()["key"]}
    map_id = await _map(client, key)

    judged = at_recheck(
        update(ApiKey).where(ApiKey.id == key_id).values(is_active=False)
    )
    resp = await client.put(f"/maps/{map_id}", json={"zoom": 12}, headers=key)

    assert judged()
    assert (resp.status_code, resp.json()["detail"]) == (401, _REVOKED), resp.text
    assert await test_db_session.scalar(select(Map.zoom).where(Map.id == map_id)) != 12


async def test_a_publish_key_whose_epoch_moved_meanwhile_publishes_no_map(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    at_recheck,  # noqa: F811
) -> None:
    """A password change moves the owner's key epoch, which ends its keys."""
    editor, _ = await _person(client, test_db_session, admin_auth_header)
    dataset_id = await _manifest_dataset(test_db_session, editor.id)
    await _as_publish_key(test_db_session, editor)
    key = f"recheck-{uuid.uuid4().hex[:8]}"

    judged = at_recheck(
        update(User).where(User.id == editor.id).values(key_epoch=User.key_epoch + 1)
    )
    [result] = (
        await _apply(
            test_db_session,
            editor,
            _manifest_map(key, _manifest_layer(dataset_id=str(dataset_id))),
        )
    ).maps

    assert judged()
    assert (result.action, result.map_id) == ("error", None), result
    assert _REVOKED in result.messages[0].message
    assert not await test_db_session.scalar(
        select(Map.id).where(Map.manifest_key == key)
    )


async def test_an_owner_who_left_the_group_meanwhile_cannot_share_their_map_with_it(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    map_id = await _map(client, owner_headers)
    group = uuid.UUID(await _new_group(client, admin_auth_header, [str(owner_id)]))

    judged = at_recheck(_leave(group, owner_id))
    resp = await client.put(
        f"/maps/{map_id}/groups/",
        json={"group_ids": [str(group)]},
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert (
        resp.json()["detail"] == "You can share a map only with groups you belong to."
    )
    assert await _map_groups(test_db_session, map_id) == set()


async def test_a_full_save_onto_a_dataset_made_private_meanwhile_is_refused(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, _ = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    dataset_id, record_id = dataset.id, dataset.record_id
    map_id = await _map(client, owner_headers)

    judged = at_recheck(_make_private(record_id))
    resp = await client.put(
        f"/maps/{map_id}",
        json={"name": "Renamed", "layers": [{"dataset_id": str(dataset_id)}]},
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert await _layer_count(test_db_session, map_id) == 0
    assert await test_db_session.scalar(select(Map.name).where(Map.id == map_id)) != (
        "Renamed"
    )


async def test_a_terrain_binding_to_a_dem_made_private_meanwhile_is_refused(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, _ = people["owner"]
    dem = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    dem_id, record_id = dem.id, dem.record_id
    map_id = await _map(client, owner_headers)
    terrain = {"enabled": True, "source_dataset_id": str(dem_id), "exaggeration": 1.0}

    judged = at_recheck(_make_private(record_id))
    resp = await client.put(
        f"/maps/{map_id}", json={"terrain_config": terrain}, headers=owner_headers
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert not await test_db_session.scalar(
        select(Map.terrain_config).where(Map.id == map_id)
    )


@pytest.fixture
async def default_permissions(client: AsyncClient):
    """Put the permission matrix back to its defaults after the test."""
    yield
    async with db_module.async_session() as session:
        await ROLE_PERMISSIONS.reset(session)


async def test_a_permission_withdrawn_meanwhile_refuses_a_dataset_share(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
    default_permissions,
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=owner_id, visibility="private"
    )
    dataset_id = dataset.id
    group = await _new_group(client, admin_auth_header, [str(owner_id)])

    async def editors_lose_edit_metadata() -> None:
        async with db_module.async_session() as session:
            await ROLE_PERMISSIONS.set(session, {"editor": {"edit_metadata": False}})

    judged = at_recheck(editors_lose_edit_metadata)
    resp = await client.put(
        f"/datasets/{dataset_id}/groups/",
        json={"group_ids": [group]},
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Missing permission: edit_metadata"
    assert await _dataset_groups(test_db_session, dataset_id) == set()


async def test_a_share_that_waits_on_its_sharers_account_sees_the_deactivation(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
) -> None:
    """The grant row references the sharer, so the share waits for a change
    to their account, and is judged on the account as that change left it."""
    owner_headers, owner_id = people["owner"]
    map_id = await _map(client, owner_headers)
    group = await _new_group(client, admin_auth_header, [str(owner_id)])

    async with db_module.async_session() as holder:
        await holder.execute(
            select(User.id).where(User.id == owner_id).with_for_update()
        )
        share = asyncio.create_task(
            client.put(
                f"/maps/{map_id}/groups/",
                json={"group_ids": [group]},
                headers=owner_headers,
            )
        )
        try:
            await _until_blocked(holder, share)
            await holder.execute(_deactivate(owner_id))
        finally:
            await holder.commit()
        resp = await share

    assert (resp.status_code, resp.json()["detail"]) == (401, _REVOKED), resp.text
    assert await _map_groups(test_db_session, map_id) == set()


async def _until_two_wait(holder: AsyncSession, tasks: list[asyncio.Task]) -> None:
    """Return once two backends of this database wait on a lock; fail if a
    request finishes first."""
    waiting = sa.text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database()"
        " AND cardinality(pg_blocking_pids(pid)) > 0"
    )
    for _ in range(600):
        if any(task.done() for task in tasks):
            pytest.fail("a request finished without waiting")
        # The activity view is snapshotted once per transaction.
        await holder.execute(sa.text("SELECT pg_stat_clear_snapshot()"))
        if await holder.scalar(waiting) >= 2:
            return
        # test-wait: poll interval until both requests wait on a row
        await asyncio.sleep(0.05)
    pytest.fail("the two requests never both waited")


async def test_a_dataset_share_and_its_sharers_deactivation_do_not_deadlock(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
) -> None:
    """A deactivation holds the account, then writes the datasets shared with
    its groups. The share takes the account first too, so with the share
    parked on the dataset and the deactivation started behind it, each
    finishes in turn instead of waiting on the other."""
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=owner_id, visibility="private"
    )
    dataset_id = dataset.id
    first = await _new_group(client, admin_auth_header, [str(owner_id)])
    second = await _new_group(client, admin_auth_header, [str(owner_id)])
    shared = await client.put(
        f"/datasets/{dataset_id}/groups/",
        json={"group_ids": [first]},
        headers=owner_headers,
    )
    assert shared.status_code == 200, shared.text

    async with db_module.async_session() as holder:
        await holder.execute(
            select(Dataset.id).where(Dataset.id == dataset_id).with_for_update()
        )
        share = asyncio.create_task(
            client.put(
                f"/datasets/{dataset_id}/groups/",
                json={"group_ids": [first, second]},
                headers=owner_headers,
            )
        )
        tasks = [share]
        try:
            await _until_blocked(holder, share)
            tasks.append(
                asyncio.create_task(
                    client.post(
                        f"/admin/users/{owner_id}/deactivate/",
                        headers=admin_auth_header,
                    )
                )
            )
            await _until_two_wait(holder, tasks)
        finally:
            await holder.commit()
        resp, deactivated = await asyncio.gather(*tasks)

    assert resp.status_code == 200, resp.text
    assert deactivated.status_code == 200, deactivated.text
    assert await _dataset_groups(test_db_session, dataset_id) == {
        uuid.UUID(first),
        uuid.UUID(second),
    }
