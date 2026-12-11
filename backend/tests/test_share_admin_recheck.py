"""A group share is judged again once it holds its rows: an admin who lost
the role is refused a group they haven't joined, as any other owner is, and
an owner deactivated meanwhile is refused outright.

Each test lets the handler's guard pass and commits the change from another
session at the moment the share is judged again: after its locks, before the
caller is read.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain.models import DatasetGroupGrant
from app.modules.catalog.maps.models import MapGroupGrant
from tests.factories import create_dataset
from tests.test_dataset_group_grants import _new_group
from tests.write_recheck_races import (  # noqa: F401 - fixtures
    _deactivate,
    _move_to_role,
    at_recheck,
    people,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("fenced_test_sessions", "clean_tables"),
]


def _demote(user_id: uuid.UUID):
    return _move_to_role(user_id, "editor")


async def test_a_map_share_by_a_demoted_admin_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    admin_headers, admin_id = people["admin"]
    created = await client.post(
        "/maps/", json={"name": f"m-{uuid.uuid4().hex[:8]}"}, headers=admin_headers
    )
    assert created.status_code == 201, created.text
    map_id = uuid.UUID(created.json()["id"])
    unjoined = await _new_group(client, admin_auth_header, [])

    judged = at_recheck(_demote(admin_id))
    resp = await client.put(
        f"/maps/{map_id}/groups/", json={"group_ids": [unjoined]}, headers=admin_headers
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert not await test_db_session.scalar(
        select(MapGroupGrant.group_id).where(MapGroupGrant.map_id == map_id)
    )


async def test_a_dataset_share_by_a_demoted_admin_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    admin_headers, admin_id = people["admin"]
    dataset = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    dataset_id = dataset.id
    unjoined = await _new_group(client, admin_auth_header, [])

    judged = at_recheck(_demote(admin_id))
    resp = await client.put(
        f"/datasets/{dataset_id}/groups/",
        json={"group_ids": [unjoined]},
        headers=admin_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert not await test_db_session.scalar(
        select(DatasetGroupGrant.group_id).where(
            DatasetGroupGrant.dataset_id == dataset_id
        )
    )


async def _map_with_layer(client: AsyncClient, headers: dict, dataset_id) -> uuid.UUID:
    created = await client.post(
        "/maps/", json={"name": f"m-{uuid.uuid4().hex[:8]}"}, headers=headers
    )
    assert created.status_code == 201, created.text
    map_id = uuid.UUID(created.json()["id"])
    layer = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(dataset_id)},
        headers=headers,
    )
    assert layer.status_code == 201, layer.text
    return map_id


async def _map_groups(session: AsyncSession, map_id: uuid.UUID) -> set:
    session.expire_all()
    return set(
        await session.scalars(
            select(MapGroupGrant.group_id).where(MapGroupGrant.map_id == map_id)
        )
    )


@pytest.mark.parametrize(
    ("change", "refusal"),
    [(_deactivate, 401), (_demote, 403)],
    ids=["deactivated", "demoted"],
)
async def test_a_map_share_whose_admin_loses_standing_during_the_layer_wait_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
    change,
    refusal: int,
) -> None:
    admin_headers, admin_id = people["admin"]
    dataset = await create_dataset(test_db_session, created_by=admin_id)
    map_id = await _map_with_layer(client, admin_headers, dataset.id)
    unjoined = await _new_group(client, admin_auth_header, [])

    judged = at_recheck(change(admin_id))
    resp = await client.put(
        f"/maps/{map_id}/groups/",
        json={"group_ids": [unjoined]},
        headers=admin_headers,
    )

    assert judged()
    assert resp.status_code == refusal, resp.text
    assert await _map_groups(test_db_session, map_id) == set()


async def test_an_owner_deactivated_during_the_layer_wait_cannot_share_with_their_group(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    map_id = await _map_with_layer(client, owner_headers, dataset.id)
    joined = await _new_group(client, admin_auth_header, [str(owner_id)])

    judged = at_recheck(_deactivate(owner_id))
    resp = await client.put(
        f"/maps/{map_id}/groups/",
        json={"group_ids": [joined]},
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 401, resp.text
    assert await _map_groups(test_db_session, map_id) == set()


async def test_a_share_that_shares_its_datasets_rechecks_every_group_after_that_wait(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    admin_headers, admin_id = people["admin"]
    dataset = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    dataset_id = dataset.id
    # An editor in the group can't read the dataset, so the share shares it.
    members = [str(admin_id), str(people["owner"][1])]
    joined = await _new_group(client, admin_auth_header, members)
    unjoined = await _new_group(client, admin_auth_header, [])
    already = await client.put(
        f"/datasets/{dataset_id}/groups/",
        json={"group_ids": [unjoined]},
        headers=admin_headers,
    )
    assert already.status_code == 200, already.text
    map_id = await _map_with_layer(client, admin_headers, dataset_id)

    # Judged once the share holds the map and every dataset it shares.
    judged = at_recheck(_demote(admin_id))
    resp = await client.put(
        f"/maps/{map_id}/groups/",
        json={"group_ids": [joined, unjoined], "confirm": "share_datasets"},
        headers=admin_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert await _map_groups(test_db_session, map_id) == set()
    assert set(
        await test_db_session.scalars(
            select(DatasetGroupGrant.group_id).where(
                DatasetGroupGrant.dataset_id == dataset_id
            )
        )
    ) == {uuid.UUID(unjoined)}
