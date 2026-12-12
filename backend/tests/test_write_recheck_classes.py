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
import dataclasses
import uuid
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as db_module
from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY, ROLE_PERMISSIONS
from app.modules.auth.models import ApiKey, User
from app.modules.auth.permissions import caller_roles_now
from app.modules.catalog import write_recheck
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
)
from app.modules.catalog.authorization import lock_dataset_rows_for_write
from app.modules.catalog.datasets.domain.service import get_dataset
from app.modules.catalog.maps import manifest_apply, service_crud
from app.modules.catalog.maps._router_helpers import _readable_terrain
from app.modules.catalog.maps.models import Map, MapGroupGrant
from app.modules.catalog.write_recheck import ACCOUNT_BUSY
from app.modules.embed_tokens.models import EmbedToken
from app.platform import catalog_locks
from app.platform.jobs.models import IngestJob
from app.platform.record_audience import PUBLIC_VISIBILITY_DENIED
from app.platform.extensions import DefaultProcessingPort
from app.processing.ingest import router as ingest_router
from app.processing.ingest import vrt_admission
from app.platform.request_credential import record_api_key
from app.processing.ingest.manifest_dataset_fields import apply_dataset_fields
from tests.factories import create_dataset, stored_api_key
from tests.test_dataset_group_grants import _new_group
from tests.test_layer_write_read_recheck import _layer_count, _leave, _map
from tests.test_manifest_maps_apply import _apply, _as_publish_key
from tests.test_manifest_maps_apply import _dataset as _manifest_dataset
from tests.test_manifest_maps_apply import _layer as _manifest_layer
from tests.test_manifest_maps_apply import _map as _manifest_map
from tests.test_manifest_maps_dry_run import _person
from tests.test_map_share_waits_on_dataset_change import _until_blocked
from tests.test_vrt_source_authz_1172 import (
    _create_raster_dataset,
    _create_vrt_dataset,
    _link_source,
)
from tests.write_recheck_races import (  # noqa: F401 - fixtures
    _commit,
    _deactivate,
    _transfer_map,
    _move_to_role,
    _then,
    at_recheck,
    people,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("fenced_test_sessions", "clean_tables"),
]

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


async def test_a_publisher_who_signed_out_meanwhile_publishes_no_map(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    at_recheck,  # noqa: F811
) -> None:
    """Signing out moves the account's token version, which ends the session
    a manifest run was sent with. The run keeps its caller in plain values."""
    editor, _ = await _person(client, test_db_session, admin_auth_header)
    dataset_id = await _manifest_dataset(test_db_session, editor.id)
    signed_in = await test_db_session.get(User, editor.id)
    key = f"recheck-{uuid.uuid4().hex[:8]}"

    judged = at_recheck(
        update(User)
        .where(User.id == editor.id)
        .values(token_version=User.token_version + 1)
    )
    [result] = (
        await _apply(
            test_db_session,
            signed_in,
            _manifest_map(key, _manifest_layer(dataset_id=str(dataset_id))),
        )
    ).maps

    assert judged()
    assert (result.action, result.map_id) == ("error", None), result
    assert _REVOKED in result.messages[0].message
    assert not await test_db_session.scalar(
        select(Map.id).where(Map.manifest_key == key)
    )


async def test_a_publish_key_run_outlives_its_owner_signing_out(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    at_recheck,  # noqa: F811
) -> None:
    """A run sent with a key is judged on the key, whatever becomes of the
    sessions its owner holds elsewhere."""
    editor, _ = await _person(client, test_db_session, admin_auth_header)
    dataset_id = await _manifest_dataset(test_db_session, editor.id)
    await _as_publish_key(test_db_session, editor)
    signed_in = await test_db_session.get(User, editor.id)
    key = f"recheck-{uuid.uuid4().hex[:8]}"

    judged = at_recheck(
        update(User)
        .where(User.id == editor.id)
        .values(token_version=User.token_version + 1)
    )
    [result] = (
        await _apply(
            test_db_session,
            signed_in,
            _manifest_map(key, _manifest_layer(dataset_id=str(dataset_id))),
        )
    ).maps

    assert judged()
    assert result.action == "create", result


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

    judged = at_recheck(_make_private(record_id))
    resp = await client.put(
        f"/maps/{map_id}",
        json={"terrain_config": _terrain(dem_id)},
        headers=owner_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert not await test_db_session.scalar(
        select(Map.terrain_config).where(Map.id == map_id)
    )


def _terrain(dem_id: uuid.UUID) -> dict:
    return {"enabled": True, "source_dataset_id": str(dem_id), "exaggeration": 1.0}


async def test_a_style_import_leaves_off_a_dem_made_private_meanwhile(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    """An import drops a terrain binding its caller can't read, whenever the
    DEM stopped being readable; only a create or an update is refused."""
    owner_headers, _ = people["owner"]
    dem = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    style = {
        "version": 8,
        "sources": {},
        "layers": [],
        "metadata": {"geolens": {"terrain_config": _terrain(dem.id)}},
    }

    judged = at_recheck(_make_private(dem.record_id))
    resp = await client.post("/maps/import", json=style, headers=owner_headers)

    assert judged()
    assert resp.status_code == 201, resp.text
    imported = resp.json()["map"]
    assert imported["terrain_config"] is None
    assert not await test_db_session.scalar(
        select(Map.terrain_config).where(Map.id == uuid.UUID(imported["id"]))
    )


async def test_a_dem_read_without_refusal_is_not_asked_of_a_later_judgement(
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
) -> None:
    _, owner_id = people["owner"]
    dem = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    terrain, record_id = _terrain(dem.id), dem.record_id

    async with db_module.async_session() as session:
        owner = await session.get(User, owner_id)
        write_recheck.expect_caller_row(session, owner)
        assert await _readable_terrain(session, owner, terrain, refuse=False)
        await _commit(_make_private(record_id))

        await write_recheck.recheck_after_locks(session)


async def test_a_copy_leaves_off_a_dem_made_private_meanwhile(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, _ = people["owner"]
    dem = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    source = await _map(client, owner_headers)
    bound = await client.put(
        f"/maps/{source}",
        json={"terrain_config": _terrain(dem.id)},
        headers=owner_headers,
    )
    assert bound.status_code == 200, bound.text

    judged = at_recheck(_make_private(dem.record_id))
    resp = await client.post(f"/maps/{source}/duplicate/", headers=owner_headers)

    assert judged()
    assert resp.status_code == 201, resp.text
    assert resp.json()["terrain_config"] is None
    assert not await test_db_session.scalar(
        select(Map.terrain_config).where(Map.forked_from == source)
    )


async def test_a_copy_that_waits_on_its_source_is_judged_after_the_wait(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    patient_locks: None,
) -> None:
    """The copy names its source, so it waits for a write that holds the
    source's row, and is judged on the caller as they stand after it."""
    owner_headers, owner_id = people["owner"]
    source = await _map(client, owner_headers)

    async with db_module.async_session() as holder:
        await holder.execute(select(Map.id).where(Map.id == source).with_for_update())
        copy = asyncio.create_task(
            client.post(f"/maps/{source}/duplicate/", headers=owner_headers)
        )
        try:
            await _until_blocked(holder, copy)
            await holder.execute(_deactivate(owner_id))
        finally:
            await holder.commit()
        resp = await copy

    assert (resp.status_code, resp.json()["detail"]) == (401, _REVOKED), resp.text
    assert not await test_db_session.scalar(
        select(Map.id).where(Map.forked_from == source)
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


@pytest.fixture
def patient_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a request wait on a held row for as long as the test holds it. The
    request budget is two seconds, which a slow runner can spend before the
    test has seen the request wait and let it go."""
    monkeypatch.setattr(catalog_locks, "REQUEST_LOCK_TIMEOUT", "60s")
    monkeypatch.setattr(write_recheck, "REQUEST_LOCK_TIMEOUT", "60s")
    monkeypatch.setattr(service_crud, "REQUEST_LOCK_TIMEOUT", "60s")


async def test_a_share_that_waits_on_its_sharers_account_sees_the_deactivation(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    patient_locks: None,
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
    patient_locks: None,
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


async def test_a_publish_that_holds_its_dataset_does_not_wait_for_an_account_being_changed(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
) -> None:
    """A publish job shares its dataset once it holds the dataset's rows. An
    account change holds the account and waits for those rows, so the share
    is refused at once instead of waiting: no grant is written, the job
    carries the groups warning, and the account change goes through when the
    publish commits. Publishing again then shares the dataset."""
    _, owner_id = people["owner"]
    dataset_id = (
        await create_dataset(test_db_session, created_by=owner_id, visibility="private")
    ).id
    await test_db_session.commit()
    group = await _new_group(client, admin_auth_header, [str(owner_id)])
    stored = {"manifest_key": "roads", "manifest_groups": [group]}

    async def share_as_a_job(worker: AsyncSession, job: SimpleNamespace):
        dataset = await get_dataset(worker, dataset_id)
        return await apply_dataset_fields(worker, job, dataset, stored)

    job = SimpleNamespace(created_by=owner_id, user_metadata={})
    async with (
        db_module.async_session() as worker,
        db_module.async_session() as change,
    ):
        await lock_dataset_rows_for_write(worker, await get_dataset(worker, dataset_id))
        await change.execute(
            select(User.id).where(User.id == owner_id).with_for_update()
        )
        touch = asyncio.create_task(
            change.execute(
                update(Dataset)
                .where(Dataset.id == dataset_id)
                .values(publication_version=Dataset.publication_version + 1)
            )
        )
        try:
            await _until_blocked(worker, touch)

            share = await share_as_a_job(worker, job)

            # Still waiting on the dataset: neither side gave way to the other.
            assert not touch.done()
            await worker.commit()
            await touch
            await change.commit()
        finally:
            touch.cancel()

    assert share.kept_because == (
        "The group change was refused: This account is being changed. Retry shortly."
    )
    assert job.user_metadata["warnings"] == [
        {
            "kind": "manifest_groups_left_off",
            "details": {"group_ids": [group], "reason": "refused"},
        }
    ]
    assert await _dataset_groups(test_db_session, dataset_id) == set()

    again = SimpleNamespace(created_by=owner_id, user_metadata={})
    async with db_module.async_session() as worker:
        share = await share_as_a_job(worker, again)
        # A publish takes more rows after its share, which stands as judged.
        await worker.execute(
            select(Dataset.id).where(Dataset.id == dataset_id).with_for_update()
        )
        await worker.commit()
    assert share.shared and "warnings" not in again.user_metadata
    assert await _dataset_groups(test_db_session, dataset_id) == {uuid.UUID(group)}


async def test_a_publish_outlasts_a_moment_on_its_submitters_account(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in or a session refresh holds the account for an instant. The
    share asks again, and shares the dataset once the account is free."""
    _, owner_id = people["owner"]
    dataset_id = (
        await create_dataset(test_db_session, created_by=owner_id, visibility="private")
    ).id
    await test_db_session.commit()
    group = await _new_group(client, admin_auth_header, [str(owner_id)])
    job = SimpleNamespace(created_by=owner_id, user_metadata={})

    async with (
        db_module.async_session() as worker,
        db_module.async_session() as refresh,
    ):
        await refresh.execute(
            select(User.id).where(User.id == owner_id).with_for_update()
        )
        # The refresh ends between the share's first look and its second.
        monkeypatch.setattr(write_recheck, "_between_account_tries", refresh.commit)
        share = await apply_dataset_fields(
            worker,
            job,
            await get_dataset(worker, dataset_id),
            {"manifest_key": "roads", "manifest_groups": [group]},
        )
        await worker.commit()

    assert share.shared and "warnings" not in job.user_metadata
    assert await _dataset_groups(test_db_session, dataset_id) == {uuid.UUID(group)}


async def test_an_admin_demoted_meanwhile_cannot_hand_their_own_map_to_another_owner(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    """The map stays theirs to edit, so only the transfer's own rule, an
    admin as committed, refuses it."""
    admin_headers, admin_id = people["admin"]
    map_id = await _map(client, admin_headers)

    judged = at_recheck(_move_to_role(admin_id, "editor"))
    resp = await client.patch(
        f"/maps/{map_id}",
        json={"owner_id": str(people["target"])},
        headers=admin_headers,
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Only an admin may transfer ownership."
    assert (
        await test_db_session.scalar(select(Map.created_by).where(Map.id == map_id))
        == admin_id
    )


async def test_a_map_made_private_meanwhile_is_not_copied(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    admin_headers, _ = people["admin"]
    source = await _map(client, admin_headers)
    await _commit(update(Map).where(Map.id == source).values(visibility="public"))

    judged = at_recheck(
        update(Map).where(Map.id == source).values(visibility="private")
    )
    resp = await client.post(f"/maps/{source}/duplicate/", headers=owner_headers)

    assert judged()
    assert resp.status_code == 404, resp.text
    assert not await test_db_session.scalar(
        select(Map.id).where(Map.created_by == owner_id)
    )


@pytest.fixture
async def public_unrestricted(client: AsyncClient):
    """Anyone may make their own work public, until the test says otherwise."""
    async with db_module.async_session() as session:
        await RESTRICT_PUBLIC_VISIBILITY.set(session, False)
    yield
    async with db_module.async_session() as session:
        await RESTRICT_PUBLIC_VISIBILITY.reset(session)


async def test_an_embed_token_leaves_out_no_dataset_withdrawn_from_its_minter_meanwhile(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
    public_unrestricted: None,
) -> None:
    """A token's scope is the datasets its minter can see once the mint has
    waited on its rows; one withdrawn meanwhile refuses the mint, unnamed."""
    owner_headers, _ = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    map_id = await _map(client, owner_headers)
    added = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(dataset.id)},
        headers=owner_headers,
    )
    assert added.status_code == 201, added.text

    judged = at_recheck(_make_private(dataset.record_id))
    resp = await client.post(
        f"/maps/{map_id}/embed-tokens/", json={"name": "embed"}, headers=owner_headers
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["datasets"] == []
    assert not await test_db_session.scalar(
        select(EmbedToken.id).where(EmbedToken.map_id == map_id)
    )


async def test_an_embed_token_is_scoped_by_the_roles_its_minter_holds_after_the_wait(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
    public_unrestricted: None,
) -> None:
    """An admin's map can show a dataset only an admin reads. Once the minter
    is an editor, that dataset is past what they can see."""
    admin_headers, admin_id = people["admin"]
    dataset = await create_dataset(
        test_db_session, created_by=people["target"], visibility="private"
    )
    map_id = await _map(client, admin_headers)
    added = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(dataset.id)},
        headers=admin_headers,
    )
    assert added.status_code == 201, added.text

    judged = at_recheck(_move_to_role(admin_id, "editor"))
    resp = await client.post(
        f"/maps/{map_id}/embed-tokens/", json={"name": "embed"}, headers=admin_headers
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["datasets"] == []
    assert not await test_db_session.scalar(
        select(EmbedToken.id).where(EmbedToken.map_id == map_id)
    )


async def test_public_visibility_restricted_meanwhile_keeps_a_map_from_going_public(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
    public_unrestricted: None,
) -> None:
    owner_headers, _ = people["owner"]
    map_id = await _map(client, owner_headers)

    async def restrict_public() -> None:
        async with db_module.async_session() as session:
            await RESTRICT_PUBLIC_VISIBILITY.set(session, True)

    judged = at_recheck(restrict_public)
    resp = await client.put(
        f"/maps/{map_id}", json={"visibility": "public"}, headers=owner_headers
    )

    assert judged()
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == PUBLIC_VISIBILITY_DENIED
    assert (
        await test_db_session.scalar(select(Map.visibility).where(Map.id == map_id))
        != "public"
    )


@pytest.mark.usefixtures("_init_tile_pool_for_tests")
async def test_a_source_withdrawn_meanwhile_is_not_added_to_a_vrt(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    at_recheck,  # noqa: F811
) -> None:
    owner_headers, owner_id = people["owner"]
    vrt = await _create_vrt_dataset(test_db_session, created_by=owner_id)
    for position in range(2):
        linked = await _create_raster_dataset(test_db_session, created_by=owner_id)
        await _link_source(test_db_session, vrt, linked, position)
    source = await _create_raster_dataset(
        test_db_session, created_by=people["target"], visibility="public"
    )
    record_id = await test_db_session.scalar(
        select(Dataset.record_id).where(Dataset.id == source)
    )
    await test_db_session.commit()

    judged = at_recheck(_make_private(record_id))
    resp = await client.post(
        f"/ingest/vrt/{vrt}/sources/",
        json={"source_dataset_id": str(source)},
        headers=owner_headers,
    )

    assert judged()
    assert (resp.status_code, resp.json()["detail"]) == (404, "Dataset not found")
    assert not await test_db_session.scalar(
        select(IngestJob.id).where(IngestJob.dataset_id == vrt)
    )


@pytest.mark.parametrize(
    ("recorded", "admitted"),
    [("its own key", True), ("another account's key", False), ("another scope", False)],
)
async def test_a_request_is_judged_by_its_callers_own_key_at_its_scope(
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    recorded: str,
    admitted: bool,
) -> None:
    owner = await test_db_session.get(User, people["owner"][1])
    other = await test_db_session.get(User, people["target"])
    key = await stored_api_key(
        test_db_session, other if recorded == "another account's key" else owner
    )
    if recorded == "another scope":
        key = dataclasses.replace(key, scope="full")
    record_api_key(test_db_session, key)

    if admitted:
        assert await caller_roles_now(test_db_session, owner) == {"editor"}
    else:
        with pytest.raises(HTTPException) as refused:
            await caller_roles_now(test_db_session, owner)
        assert refused.value.status_code == 401


async def test_a_map_publish_that_outwaits_its_publishers_account_names_the_account(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A map publish holds nothing an account change waits for, so it waits
    for the account. The budget is cut short here; the holder never lets go."""
    editor, _ = await _person(client, test_db_session, admin_auth_header)
    dataset_id = await _manifest_dataset(test_db_session, editor.id)
    key = f"recheck-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(write_recheck, "REQUEST_LOCK_TIMEOUT", "50ms")

    async with db_module.async_session() as holder:
        await holder.execute(
            select(User.id).where(User.id == editor.id).with_for_update()
        )
        [result] = (
            await _apply(
                test_db_session,
                editor,
                _manifest_map(key, _manifest_layer(dataset_id=str(dataset_id))),
            )
        ).maps

    assert (result.action, result.map_id) == ("error", None), result
    assert result.messages[0].message == ACCOUNT_BUSY
    assert not await test_db_session.scalar(
        select(Map.id).where(Map.manifest_key == key)
    )


@pytest.mark.usefixtures("_init_tile_pool_for_tests")
@pytest.mark.parametrize("route", ["add a source", "remove a source", "regenerate"])
async def test_a_vrt_change_waits_for_its_callers_account_before_it_holds_the_vrt(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    patient_locks: None,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """The job a VRT change creates references its caller. An account change
    holds the account and then the datasets it touches, so the VRT change
    takes them in that order too."""
    owner_headers, owner_id = people["owner"]
    vrt = await _create_vrt_dataset(test_db_session, created_by=owner_id)
    sources = [
        await _create_raster_dataset(test_db_session, created_by=owner_id)
        for _ in range(4)
    ]
    for position, linked in enumerate(sources[:3]):
        await _link_source(test_db_session, vrt, linked, position)
    await test_db_session.commit()

    async def no_source_errors(*args, **kwargs):
        return []

    # The staged rasters have no files to compare.
    monkeypatch.setattr(ingest_router, "validate_sources_async", no_source_errors)
    method, url, body = {
        "add a source": (
            "POST",
            f"/ingest/vrt/{vrt}/sources/",
            {"source_dataset_id": str(sources[3])},
        ),
        "remove a source": ("DELETE", f"/ingest/vrt/{vrt}/sources/{sources[0]}/", None),
        "regenerate": ("POST", f"/datasets/{vrt}/vrt/regenerate/", None),
    }[route]

    async with db_module.async_session() as holder:
        await holder.execute(
            select(User.id).where(User.id == owner_id).with_for_update()
        )
        change = asyncio.create_task(
            client.request(method, url, json=body, headers=owner_headers)
        )
        try:
            await _until_blocked(holder, change)
            async with db_module.async_session() as probe:
                try:
                    await probe.execute(
                        select(Dataset.id)
                        .where(Dataset.id == vrt)
                        .with_for_update(nowait=True)
                    )
                    vrt_is_free = True
                except DBAPIError:
                    vrt_is_free = False
                await probe.rollback()
        finally:
            await holder.commit()
        resp = await change

    assert vrt_is_free
    # The answer depends on whether a queue runs; the stored job does not.
    assert await test_db_session.scalar(
        select(IngestJob.id).where(IngestJob.dataset_id == vrt)
    ), resp.text


@pytest.mark.usefixtures("_init_tile_pool_for_tests")
async def test_a_port_without_the_missing_read_keyword_still_removes_a_vrt_source(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only adding a source asks for a withdrawn read to answer 404, so a
    port that judges without that keyword serves every other change."""
    owner_headers, owner_id = people["owner"]
    vrt = await _create_vrt_dataset(test_db_session, created_by=owner_id)
    sources = [
        await _create_raster_dataset(test_db_session, created_by=owner_id)
        for _ in range(3)
    ]
    for position, linked in enumerate(sources):
        await _link_source(test_db_session, vrt, linked, position)
    await test_db_session.commit()

    class PortWithoutTheKeyword(DefaultProcessingPort):
        async def recheck_after_locks(
            self, session, user, *, dataset_reads=(), references_caller=False
        ):
            return await super().recheck_after_locks(
                session,
                user,
                dataset_reads=dataset_reads,
                references_caller=references_caller,
            )

    monkeypatch.setattr(vrt_admission, "get_processing_port", PortWithoutTheKeyword)

    resp = await client.delete(
        f"/ingest/vrt/{vrt}/sources/{sources[0]}/", headers=owner_headers
    )

    # The answer depends on whether a queue runs; the stored job does not.
    assert await test_db_session.scalar(
        select(IngestJob.id).where(IngestJob.dataset_id == vrt)
    ), resp.text


async def test_a_manifest_map_refused_at_the_judgement_does_not_refuse_the_next(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each map of a manifest is its own transaction, judged for what it
    needs: the first map, handed to another owner meanwhile, is not asked of
    the second."""
    editor, _ = await _person(client, test_db_session, admin_auth_header)
    dataset_id = await _manifest_dataset(test_db_session, editor.id)
    stem = f"recheck-{uuid.uuid4().hex[:8]}"
    maps = [
        _manifest_map(f"{stem}-{name}", _manifest_layer(dataset_id=str(dataset_id)))
        for name in ("a", "b")
    ]
    created = (await _apply(test_db_session, editor, *maps)).maps
    assert [result.action for result in created] == ["create", "create"]

    # Handed over once the publisher is found to own it, before its row is held.
    monkeypatch.setattr(
        manifest_apply,
        "check_map_ownership",
        _then(
            manifest_apply.check_map_ownership,
            _transfer_map(created[0].map_id, people["target"]),
        ),
    )
    first, second = (await _apply(test_db_session, editor, *maps)).maps

    assert (first.action, first.map_id) == ("error", None), first
    assert (second.action, second.map_id) == ("update", created[1].map_id), second
