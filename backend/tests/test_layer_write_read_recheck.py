"""A layer add, diff or full replace is refused, writing nothing, when the
caller can no longer edit the map or read a dataset its layers name once the
write holds the map and the datasets it waited on.

Each test lets the route's checks pass and changes the caller's standing or
the dataset from another session at the moment the write is judged again:
after its locks, before the caller is read.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import GroupMember
from app.modules.catalog.datasets.domain.models import Record
from app.modules.catalog.maps.models import Map, MapLayer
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


def _make_private(record_id: uuid.UUID):
    return update(Record).where(Record.id == record_id).values(visibility="private")


async def share_with_new_group(
    client: AsyncClient, admin: dict, dataset_id: uuid.UUID, member_ids: list
) -> uuid.UUID:
    """Share ``dataset_id`` with a new group of ``member_ids``; return the group."""
    group = await _new_group(client, admin, [str(m) for m in member_ids])
    shared = await client.put(
        f"/datasets/{dataset_id}/groups/", json={"group_ids": [group]}, headers=admin
    )
    assert shared.status_code == 200, shared.text
    return uuid.UUID(group)


def _leave(group_id: uuid.UUID, user_id: uuid.UUID):
    return delete(GroupMember).where(
        GroupMember.group_id == group_id, GroupMember.user_id == user_id
    )


async def _map(client: AsyncClient, headers: dict) -> uuid.UUID:
    created = await client.post(
        "/maps/", json={"name": f"m-{uuid.uuid4().hex[:8]}"}, headers=headers
    )
    assert created.status_code == 201, created.text
    return uuid.UUID(created.json()["id"])


async def _layer_count(session: AsyncSession, map_id: uuid.UUID) -> int:
    return await session.scalar(
        select(sa.func.count()).select_from(MapLayer).where(MapLayer.map_id == map_id)
    )


async def test_a_layer_on_a_dataset_withdrawn_during_the_add_is_refused(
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
    resp = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(dataset_id)},
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Cannot access this dataset"
    assert "sample_values" not in resp.text
    assert await _layer_count(test_db_session, map_id) == 0


async def test_a_layer_add_by_an_account_deactivated_during_the_wait_is_refused(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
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
    assert resp.status_code == 401, resp.text
    assert await _layer_count(test_db_session, map_id) == 0


async def test_a_layer_diff_by_an_admin_demoted_during_the_wait_is_refused(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    admin_headers, admin_id = people["admin"]
    dataset = await create_dataset(
        test_db_session, created_by=people["target"], visibility="private"
    )
    dataset_id = dataset.id
    map_id = await _map(client, admin_headers)

    judged = at_recheck(_move_to_role(admin_id, "editor"))
    resp = await client.patch(
        f"/maps/{map_id}/layers",
        json={"added": [{"dataset_id": str(dataset_id)}]},
        headers=admin_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert await _layer_count(test_db_session, map_id) == 0


async def test_a_full_layer_replace_onto_a_dataset_made_private_meanwhile_is_refused(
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
        json={"layers": [{"dataset_id": str(dataset_id)}]},
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert await _layer_count(test_db_session, map_id) == 0


def _add(map_id, dataset_id, headers):
    return lambda client: client.post(
        f"/maps/{map_id}/layers", json={"dataset_id": str(dataset_id)}, headers=headers
    )


def _diff(map_id, dataset_id, headers):
    return lambda client: client.patch(
        f"/maps/{map_id}/layers",
        json={"added": [{"dataset_id": str(dataset_id)}]},
        headers=headers,
    )


def _replace(map_id, dataset_id, headers):
    return lambda client: client.put(
        f"/maps/{map_id}",
        json={"layers": [{"dataset_id": str(dataset_id)}]},
        headers=headers,
    )


@pytest.mark.parametrize("write", [_add, _diff, _replace], ids=["add", "diff", "put"])
async def test_an_admin_demoted_while_a_layer_write_waits_cannot_edit_anothers_map(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
    write,
) -> None:
    owner_headers, _ = people["owner"]
    admin_headers, admin_id = people["admin"]
    dataset = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    dataset_id = dataset.id
    map_id = await _map(client, owner_headers)

    judged = at_recheck(_move_to_role(admin_id, "editor"))
    resp = await write(map_id, dataset_id, admin_headers)(client)

    assert judged()
    assert resp.status_code == 403, resp.text
    assert await _layer_count(test_db_session, map_id) == 0


async def test_a_full_replace_restyling_a_layer_its_caller_lost_meanwhile_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=people["target"], visibility="private"
    )
    dataset_id = dataset.id
    group = await share_with_new_group(
        client, admin_auth_header, dataset_id, [owner_id]
    )
    map_id = await _map(client, owner_headers)
    added = await _add(map_id, dataset_id, owner_headers)(client)
    assert added.status_code == 201, added.text
    layer_id = added.json()["id"]
    restyled = {"circle-color": "#123456"}

    judged = at_recheck(_leave(group, owner_id))
    resp = await client.put(
        f"/maps/{map_id}",
        json={
            "layers": [
                {"id": layer_id, "dataset_id": str(dataset_id), "paint": restyled}
            ]
        },
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    test_db_session.expire_all()
    stored = await test_db_session.scalar(
        select(MapLayer.paint).where(MapLayer.id == uuid.UUID(layer_id))
    )
    assert stored != restyled


async def test_a_generated_map_is_refused_a_layer_its_caller_lost_meanwhile(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    from app.modules.auth.models import User
    from app.modules.catalog.authorization import get_user_roles
    from app.platform.extensions import get_processing_port
    from app.processing.ai import service as ai_service
    from app.processing.ai.schemas import LLMLayerSpec, LLMMapSpec

    _, owner_id = people["owner"]
    restricted = await create_dataset(
        test_db_session, created_by=people["target"], visibility="private"
    )
    public = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    restricted_id, public_id = restricted.id, public.id
    group = await share_with_new_group(
        client, admin_auth_header, restricted_id, [owner_id]
    )
    user = await test_db_session.get(User, owner_id)
    roles = await get_user_roles(test_db_session, user)
    name = f"generated {uuid.uuid4().hex[:6]}"
    spec = LLMMapSpec(
        name=name,
        center_lng=0.0,
        center_lat=0.0,
        zoom=2.0,
        layers=[
            LLMLayerSpec(dataset_id=str(restricted_id)),
            LLMLayerSpec(dataset_id=str(public_id)),
        ],
    )

    judged = at_recheck(_leave(group, owner_id))
    try:
        outcome = await ai_service._validate_and_persist_map(
            test_db_session, user, roles, spec, port=get_processing_port()
        )
    except Exception as exc:  # broad: the test asserts on whichever refusal
        outcome = exc
    finally:
        await test_db_session.rollback()

    assert judged()
    assert getattr(outcome, "status_code", None) == 403, outcome
    assert not await test_db_session.scalar(select(Map.id).where(Map.name == name))
