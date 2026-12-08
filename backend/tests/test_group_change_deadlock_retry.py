"""A group membership change that loses a deadlock to a publish sharing with the group runs once more; a second loss answers 503."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.audit.models import AuditLog
from app.modules.auth.models import Group, GroupMember
from app.modules.catalog import group_access
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
)
from app.modules.catalog.group_sharing import lock_share_groups
from app.modules.catalog.maps.models import Map
from app.modules.catalog.stories.models import Story
from app.platform.catalog_locks import lock_catalog_rows
from tests.factories import create_user, get_user_id
from tests.test_admin_groups import _wait_until_blocking
from tests.test_dataset_group_grants import _new_group
from tests.test_tile_signature_revocation_1963 import _make_vector

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("_init_tile_pool_for_tests"),
]

# Bounded only so a backend that never parks fails readably instead of
# hanging; not an assertion about how long anything took.
_BARRIER_POLLS = 3000
_BARRIER_INTERVAL_SECONDS = 0.01


@pytest.fixture
async def shared(client: AsyncClient, admin_auth_header: dict, test_db_session):
    """A dataset shared with an empty group, and a viewer to add to it."""
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _make_vector(
        test_db_session, created_by=admin_id, visibility="private"
    )
    group_id = await _new_group(client, admin_auth_header, [])
    shared = await client.put(
        f"/datasets/{dataset.id}/groups/",
        json={"group_ids": [group_id]},
        headers=admin_auth_header,
    )
    assert shared.status_code == 200, shared.text
    _, user_id = await create_user(client, admin_auth_header, "viewer")
    table = dataset.table_name
    yield {
        "dataset": dataset,
        "dataset_id": dataset.id,
        "group": uuid.UUID(group_id),
        "user": uuid.UUID(user_id),
    }
    await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table}"))
    await test_db_session.commit()


async def _members(session: AsyncSession, group_id: uuid.UUID) -> list[uuid.UUID]:
    rows = await session.scalars(
        select(GroupMember.user_id).where(GroupMember.group_id == group_id)
    )
    return list(rows)


async def _await_lock_wait(probe: AsyncSession, pid: int) -> None:
    for _ in range(_BARRIER_POLLS):
        wait_event_type = await probe.scalar(
            text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
            {"pid": pid},
        )
        await probe.rollback()
        if wait_event_type == "Lock":
            return
        # test-wait: poll interval until the backend parks on a lock
        await asyncio.sleep(_BARRIER_INTERVAL_SECONDS)
    pytest.fail(f"backend {pid} never waited on a lock")


async def test_a_change_that_loses_a_deadlock_to_a_publish_runs_again(
    client: AsyncClient, admin_auth_header: dict, test_db_session, shared
):
    """The publish takes the dataset then the group; the change takes the
    group then the dataset and closes the cycle, so with the publish's
    deadlock_timeout raised, PostgreSQL always picks the change."""
    dataset: Dataset = shared["dataset"]
    group_id, user_id = shared["group"], shared["user"]
    factory = async_sessionmaker(test_db_session.bind, expire_on_commit=False)

    async with factory() as publish, factory() as user_holder, factory() as probe:
        # Parks the change after it locks the group and before it writes the
        # dataset: adding a member takes the user's row FOR KEY SHARE.
        await user_holder.execute(
            text("SELECT id FROM catalog.users WHERE id = :id FOR UPDATE"),
            {"id": user_id},
        )
        await publish.execute(text("SET LOCAL deadlock_timeout = '10min'"))
        publish_pid = await publish.scalar(text("SELECT pg_backend_pid()"))
        await lock_catalog_rows(
            publish,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=None,
        )

        adding = asyncio.create_task(
            client.post(
                f"/admin/groups/{group_id}/members/",
                json={"user_ids": [str(user_id)]},
                headers=admin_auth_header,
            )
        )
        await _wait_until_blocking(user_holder)

        sharing = asyncio.create_task(
            lock_share_groups(
                publish,
                {group_id},
                select(DatasetGroupGrant.group_id).where(
                    DatasetGroupGrant.dataset_id == dataset.id
                ),
                dataset.tenant_id,
            )
        )
        await _await_lock_wait(probe, publish_pid)

        await user_holder.rollback()
        await sharing
        await publish.commit()
        resp = await adding

    assert resp.status_code == 200, resp.text
    assert resp.json()["member_count"] == 1
    test_db_session.expire_all()
    assert await _members(test_db_session, group_id) == [user_id]


class _Orig(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(("deadlocks", "status", "members"), [(1, 200, 1), (2, 503, 0)])
async def test_one_deadlock_is_retried_and_a_second_answers_503(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    shared,
    monkeypatch,
    deadlocks: int,
    status: int,
    members: int,
):
    real = group_access.bump_publication_versions
    calls = 0

    async def bump(session, dataset_ids):
        nonlocal calls
        calls += 1
        if calls <= deadlocks:
            raise DBAPIError("UPDATE catalog.datasets", {}, _Orig("40P01"))
        await real(session, dataset_ids)

    monkeypatch.setattr(group_access, "bump_publication_versions", bump)

    resp = await client.post(
        f"/admin/groups/{shared['group']}/members/",
        json={"user_ids": [str(shared["user"])]},
        headers=admin_auth_header,
    )

    assert resp.status_code == status, resp.text
    assert calls == 2
    test_db_session.expire_all()
    assert len(await _members(test_db_session, shared["group"])) == members


def _deadlock_after_first_bump(monkeypatch) -> list[int]:
    """Make the first version bump land and then lose a deadlock, so the
    retry has to undo the first attempt's writes; return the call counter."""
    real = group_access.bump_publication_versions
    calls = [0]

    async def bump(session, dataset_ids):
        calls[0] += 1
        await real(session, dataset_ids)
        if calls[0] == 1:
            raise DBAPIError("UPDATE catalog.datasets", {}, _Orig("40P01"))

    monkeypatch.setattr(group_access, "bump_publication_versions", bump)
    return calls


async def _version(session: AsyncSession, dataset_id: uuid.UUID) -> int:
    session.expire_all()
    return (
        await session.scalar(
            select(Dataset.publication_version).where(Dataset.id == dataset_id)
        )
        or 0
    )


async def _add_member(client: AsyncClient, headers: dict, shared) -> None:
    added = await client.post(
        f"/admin/groups/{shared['group']}/members/",
        json={"user_ids": [str(shared["user"])]},
        headers=headers,
    )
    assert added.status_code == 200, added.text


async def test_a_member_removal_that_loses_a_deadlock_runs_again(
    client: AsyncClient, admin_auth_header: dict, test_db_session, shared, monkeypatch
):
    await _add_member(client, admin_auth_header, shared)
    before = await _version(test_db_session, shared["dataset_id"])
    calls = _deadlock_after_first_bump(monkeypatch)

    resp = await client.delete(
        f"/admin/groups/{shared['group']}/members/{shared['user']}",
        headers=admin_auth_header,
    )

    assert resp.status_code == 204, resp.text
    assert calls[0] == 2
    assert await _members(test_db_session, shared["group"]) == []
    assert await _version(test_db_session, shared["dataset_id"]) == before + 1


async def test_a_group_delete_that_loses_a_deadlock_runs_again(
    client: AsyncClient, admin_auth_header: dict, test_db_session, shared, monkeypatch
):
    group_id = shared["group"]
    await _add_member(client, admin_auth_header, shared)
    made = await client.post(
        "/maps/",
        json={"name": f"retry-{uuid.uuid4().hex[:8]}"},
        headers=admin_auth_header,
    )
    assert made.status_code == 201, made.text
    map_id = uuid.UUID(made.json()["id"])
    shared_map = await client.put(
        f"/maps/{map_id}/groups/",
        json={"group_ids": [str(group_id)]},
        headers={**admin_auth_header, "X-GeoLens-Map-Visibility": "restricted"},
    )
    assert shared_map.status_code == 200, shared_map.text
    made = await client.post(
        "/stories/", json={"title": "Retry", "summary": ""}, headers=admin_auth_header
    )
    assert made.status_code == 201, made.text
    story_id = uuid.UUID(made.json()["id"])
    shared_story = await client.put(
        f"/stories/{story_id}/groups/",
        json={"group_ids": [str(group_id)]},
        headers=admin_auth_header,
    )
    assert shared_story.status_code == 200, shared_story.text
    test_db_session.expire_all()
    assert (
        await test_db_session.scalar(select(Map.visibility).where(Map.id == map_id))
        == "restricted"
    )
    assert (
        await test_db_session.scalar(
            select(Story.visibility).where(Story.id == story_id)
        )
        == "restricted"
    )
    name = await test_db_session.scalar(select(Group.name).where(Group.id == group_id))
    before = await _version(test_db_session, shared["dataset_id"])
    calls = _deadlock_after_first_bump(monkeypatch)

    resp = await client.delete(f"/admin/groups/{group_id}", headers=admin_auth_header)

    assert resp.status_code == 204, resp.text
    assert calls[0] == 2
    test_db_session.expire_all()
    assert (
        await test_db_session.scalar(select(Group.id).where(Group.id == group_id))
        is None
    )
    assert await _members(test_db_session, group_id) == []
    assert (
        await test_db_session.scalar(select(Map.visibility).where(Map.id == map_id))
        == "private"
    )
    assert (
        await test_db_session.scalar(
            select(Story.visibility).where(Story.id == story_id)
        )
        == "private"
    )
    assert await _version(test_db_session, shared["dataset_id"]) == before + 1
    details = list(
        await test_db_session.scalars(
            select(AuditLog.details).where(
                AuditLog.action == "group.delete", AuditLog.resource_id == group_id
            )
        )
    )
    assert details == [
        {
            "name": name,
            "member_count": 1,
            "member_ids": [str(shared["user"])],
            "member_ids_truncated": False,
        }
    ]
