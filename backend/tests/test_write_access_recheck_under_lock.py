"""Dataset and map write guards hold at the moment of writing.

A guard runs when the request starts; the row lock comes later. Each test
lets the guard pass, commits a change to the caller's standing from a second
session, and only then lets the write take its lock, so the order is fixed
without timing. The write must be refused with the guard's own 404 or 403.

Requirements: the docker database must be running with migrations applied.
"""

import gc
import uuid
import weakref
from collections.abc import AsyncIterator

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as db_module
from app.modules.auth.models import ApiKey, Role, User, UserRole
from app.modules.catalog.authorization import (
    DATASET_WRITE_DENIED,
    check_dataset_write_access,
)
from app.modules.catalog.datasets.api import router as datasets_router
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.datasets.domain.service import get_dataset
from app.modules.catalog.features.service import lock_catalog_rows_for_write
from app.modules.catalog.maps import service_update as map_update
from app.modules.catalog.maps.models import Map
from app.modules.catalog.records import router as records_router
from app.modules.catalog.stories.service import (
    check_story_ownership,
    get_story,
    lock_story,
)
from app.modules.catalog.write_recheck import recheck_record_write_access
from app.platform.extensions import DefaultPermissionExtension
from app.platform.request_credential import record_api_key
from app.modules.catalog.maps.service import (
    check_map_ownership,
    get_map,
    lock_map_for_asset_write,
    lock_map_layers,
)
from tests.factories import (
    create_dataset,
    create_map_via_api,
    create_user,
    stored_api_key,
)
from tests.write_recheck_races import delete_users

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("clean_tables")]


@pytest.fixture
async def people(client: AsyncClient, admin_auth_header: dict):
    ids: list[uuid.UUID] = []
    try:
        owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
        ids.append(uuid.UUID(owner_id))
        _, target_id = await create_user(client, admin_auth_header, "editor")
        ids.append(uuid.UUID(target_id))
        _, admin_id = await create_user(client, admin_auth_header, "admin")
        ids.append(uuid.UUID(admin_id))
        yield {
            "owner": (owner_headers, ids[0]),
            "target": ids[1],
            "admin": ids[2],
        }
    finally:
        if ids:
            await delete_users(*ids)


@pytest.fixture
async def request_session(
    client: AsyncClient,
    people: dict,  # noqa: ARG001 - set up first, so the users go after this session
) -> AsyncIterator[AsyncSession]:
    """The session a request handler would hold, apart from the test's own."""
    async with db_module.async_session() as session:
        yield session


async def _set_dataset_owner(
    session: AsyncSession, dataset_id: uuid.UUID, owner_id: uuid.UUID, **values
) -> None:
    record_id = select(Dataset.record_id).where(Dataset.id == dataset_id)
    await session.execute(
        update(Record)
        .where(Record.id == record_id.scalar_subquery())
        .values(created_by=owner_id, **values)
    )
    await session.commit()


async def _admitted_dataset_writer(
    session: AsyncSession, dataset_id: uuid.UUID, user_id: uuid.UUID
) -> Dataset:
    dataset = await get_dataset(session, dataset_id)
    await check_dataset_write_access(
        session, dataset, dataset_id, await session.get(User, user_id)
    )
    return dataset


async def _refused(write) -> int:
    with pytest.raises(HTTPException) as refused:
        await write
    return refused.value.status_code


async def test_owner_patch_is_refused_when_a_transfer_lands_mid_request(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    dataset_id, record_id = dataset.id, dataset.record_id
    original = datasets_router.check_public_visibility_allowed

    # Runs after the handler's write guard and before it locks the rows.
    async def transfer_then_continue(db, user, visibility, **kwargs):
        await _set_dataset_owner(test_db_session, dataset_id, people["target"])
        return await original(db, user, visibility, **kwargs)

    monkeypatch.setattr(
        datasets_router, "check_public_visibility_allowed", transfer_then_continue
    )
    resp = await client.patch(
        f"/datasets/{dataset_id}", json={"title": "renamed"}, headers=owner_headers
    )

    assert resp.status_code == 403, resp.text
    title = await test_db_session.scalar(
        select(Record.title).where(Record.id == record_id)
    )
    assert title != "renamed"


async def test_owner_patch_is_refused_when_the_role_loses_edit_metadata(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    dataset_id, record_id = dataset.id, dataset.record_id
    original = datasets_router.check_public_visibility_allowed
    viewer = select(Role.id).where(Role.name == "viewer").scalar_subquery()

    # Runs after require_permission and the write guard, before the lock.
    async def demote_then_continue(db, user, visibility, **kwargs):
        await test_db_session.execute(
            update(UserRole).where(UserRole.user_id == owner_id).values(role_id=viewer)
        )
        await test_db_session.commit()
        return await original(db, user, visibility, **kwargs)

    monkeypatch.setattr(
        datasets_router, "check_public_visibility_allowed", demote_then_continue
    )
    resp = await client.patch(
        f"/datasets/{dataset_id}", json={"title": "renamed"}, headers=owner_headers
    )

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Missing permission: edit_metadata"
    title = await test_db_session.scalar(
        select(Record.title).where(Record.id == record_id)
    )
    assert title != "renamed"


async def test_former_owner_gets_404_once_the_dataset_is_private(
    test_db_session: AsyncSession, request_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    dataset = await _admitted_dataset_writer(request_session, created.id, owner_id)

    await _set_dataset_owner(
        test_db_session, created.id, people["target"], visibility="private"
    )

    assert await _refused(lock_catalog_rows_for_write(request_session, dataset)) == 404


async def test_demoted_admin_is_refused_under_the_lock(
    test_db_session: AsyncSession, request_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    dataset = await _admitted_dataset_writer(
        request_session, created.id, people["admin"]
    )

    await test_db_session.execute(
        delete(UserRole).where(UserRole.user_id == people["admin"])
    )
    await test_db_session.commit()

    assert await _refused(lock_catalog_rows_for_write(request_session, dataset)) == 403


async def test_deactivated_owner_is_refused_under_the_lock(
    test_db_session: AsyncSession, request_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    dataset = await _admitted_dataset_writer(request_session, created.id, owner_id)

    await test_db_session.execute(
        update(User)
        .where(User.id == owner_id)
        .values(status="deactivated", is_active=False)
    )
    await test_db_session.commit()

    assert await _refused(lock_catalog_rows_for_write(request_session, dataset)) == 401


async def test_recheck_costs_one_query_per_transaction(
    test_db_session: AsyncSession, request_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    unadmitted = await get_dataset(request_session, created.id)
    statements: list[str] = []

    def count(conn, cursor, statement, *args) -> None:
        statements.append(statement)

    engine = request_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        await lock_catalog_rows_for_write(request_session, unadmitted)
        without_writer = len(statements)
        await request_session.rollback()

        dataset = await _admitted_dataset_writer(request_session, created.id, owner_id)
        statements.clear()
        await lock_catalog_rows_for_write(request_session, dataset)
        first = len(statements)
        statements.clear()
        await lock_catalog_rows_for_write(request_session, dataset)
        again = len(statements)
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert first == without_writer + 1
    assert again == without_writer


async def test_map_save_is_refused_when_a_transfer_lands_mid_request(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_headers, _ = people["owner"]
    map_id = uuid.UUID((await create_map_via_api(client, owner_headers))["id"])
    original = map_update.check_public_visibility_allowed

    # Runs after the handler's ownership check and before it writes the row.
    async def transfer_then_continue(db, user, visibility, **kwargs):
        await test_db_session.execute(
            update(Map).where(Map.id == map_id).values(created_by=people["target"])
        )
        await test_db_session.commit()
        return await original(db, user, visibility, **kwargs)

    monkeypatch.setattr(
        map_update, "check_public_visibility_allowed", transfer_then_continue
    )
    resp = await client.put(
        f"/maps/{map_id}", json={"name": "renamed"}, headers=owner_headers
    )

    assert resp.status_code == 403, resp.text
    assert await test_db_session.scalar(select(Map.name).where(Map.id == map_id)) != (
        "renamed"
    )


@pytest.mark.parametrize("lock", [lock_map_layers, lock_map_for_asset_write])
async def test_map_row_locks_refuse_a_former_owner(
    client: AsyncClient,
    test_db_session: AsyncSession,
    request_session: AsyncSession,
    people: dict,
    lock,
) -> None:
    owner_headers, owner_id = people["owner"]
    map_id = uuid.UUID((await create_map_via_api(client, owner_headers))["id"])
    map_obj = await get_map(request_session, map_id)
    await check_map_ownership(
        map_obj, await request_session.get(User, owner_id), request_session
    )

    await test_db_session.execute(
        update(Map).where(Map.id == map_id).values(created_by=people["target"])
    )
    await test_db_session.commit()

    assert await _refused(lock(request_session, map_id)) == 403


async def test_admitted_writers_end_with_their_session(
    test_db_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    async with db_module.async_session() as session:
        dataset = await _admitted_dataset_writer(session, created.id, owner_id)
        await lock_catalog_rows_for_write(session, dataset)
        await session.commit()
        held = weakref.ref(session.sync_session)
    del session, dataset
    gc.collect()

    assert held() is None


async def test_bulk_delete_reports_a_refusal_under_the_lock_per_item(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    dataset_id, title = dataset.id, dataset.record.title
    original = datasets_router.delete_dataset

    async def transfer_then_delete(db, *args, **kwargs):
        await _set_dataset_owner(test_db_session, dataset_id, people["target"])
        return await original(db, *args, **kwargs)

    monkeypatch.setattr(datasets_router, "delete_dataset", transfer_then_delete)
    resp = await client.post(
        "/datasets/bulk-delete/",
        json={"datasets": [{"dataset_id": str(dataset_id), "confirm_title": title}]},
        headers=owner_headers,
    )

    assert resp.status_code == 200, resp.text
    [item] = resp.json()["results"]
    assert item["status"] == "error"
    assert item["detail"] == DATASET_WRITE_DENIED
    assert await test_db_session.scalar(
        select(Dataset.id).where(Dataset.id == dataset_id)
    )


@pytest.mark.parametrize(
    ("with_key", "change", "refused"),
    [
        (False, "signed_out", 401),
        (True, "key_revoked", 401),
        (True, "key_expired", 401),
        # A key outlives its owner's sessions.
        (True, "signed_out", None),
        (False, None, None),
    ],
)
async def test_dataset_lock_judges_the_session_or_key_the_writer_came_with(
    test_db_session: AsyncSession,
    request_session: AsyncSession,
    people: dict,
    with_key: bool,
    change: str | None,
    refused: int | None,
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    key = None
    if with_key:
        owner = await test_db_session.get(User, owner_id)
        key = await stored_api_key(test_db_session, owner, "full")
        record_api_key(request_session, key)
    dataset = await _admitted_dataset_writer(request_session, created.id, owner_id)

    if change == "signed_out":
        await test_db_session.execute(
            update(User)
            .where(User.id == owner_id)
            .values(token_version=User.token_version + 1)
        )
    elif change == "key_revoked":
        await test_db_session.execute(
            update(ApiKey).where(ApiKey.id == key.id).values(is_active=False)
        )
    elif change == "key_expired":
        # After the writer's transaction began, which the guard's reads did.
        await test_db_session.execute(
            update(ApiKey)
            .where(ApiKey.id == key.id)
            .values(expires_at=func.clock_timestamp())
        )
    await test_db_session.commit()

    write = lock_catalog_rows_for_write(request_session, dataset)
    if refused is None:
        await write
    else:
        assert await _refused(write) == refused


@pytest.mark.parametrize("credential", ["session", "key", "key_expiry"])
async def test_owner_patch_is_refused_when_its_session_or_key_ends_mid_request(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,
    monkeypatch: pytest.MonkeyPatch,
    credential: str,
) -> None:
    headers, owner_id = people["owner"]
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    dataset_id, record_id = dataset.id, dataset.record_id
    ended = (
        update(User)
        .where(User.id == owner_id)
        .values(token_version=User.token_version + 1)
    )
    if credential != "session":
        made = await client.post(
            "/auth/api-keys/", json={"name": "writer", "scope": "full"}, headers=headers
        )
        assert made.status_code == 201, made.text
        headers = {"X-Api-Key": made.json()["key"]}
        ended = (
            update(ApiKey)
            .where(ApiKey.user_id == owner_id)
            .values(
                {"is_active": False}
                if credential == "key"
                else {"expires_at": func.clock_timestamp()}
            )
        )
    original = datasets_router.check_public_visibility_allowed

    # Runs after the handler's write guard and before it locks the rows.
    async def end_then_continue(db, user, visibility, **kwargs):
        await test_db_session.execute(ended)
        await test_db_session.commit()
        return await original(db, user, visibility, **kwargs)

    monkeypatch.setattr(
        datasets_router, "check_public_visibility_allowed", end_then_continue
    )
    resp = await client.patch(
        f"/datasets/{dataset_id}", json={"title": "renamed"}, headers=headers
    )

    assert resp.status_code == 401, resp.text
    title = await test_db_session.scalar(
        select(Record.title).where(Record.id == record_id)
    )
    assert title != "renamed"


async def test_a_later_transaction_checks_again(
    test_db_session: AsyncSession, request_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    dataset = await _admitted_dataset_writer(request_session, created.id, owner_id)
    await lock_catalog_rows_for_write(request_session, dataset)
    await request_session.commit()

    await _set_dataset_owner(test_db_session, created.id, people["target"])

    assert await _refused(lock_catalog_rows_for_write(request_session, dataset)) == 403


async def test_a_dataset_deleted_before_the_lock_is_not_found(
    test_db_session: AsyncSession, request_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    dataset = await _admitted_dataset_writer(request_session, created.id, owner_id)

    await test_db_session.execute(delete(Record).where(Record.id == dataset.record_id))
    await test_db_session.commit()

    assert await _refused(lock_catalog_rows_for_write(request_session, dataset)) == 404


async def _admitted_map_writer(
    client: AsyncClient, session: AsyncSession, people: dict, user_id: uuid.UUID
) -> uuid.UUID:
    owner_headers, _ = people["owner"]
    map_id = uuid.UUID((await create_map_via_api(client, owner_headers))["id"])
    map_obj = await get_map(session, map_id)
    await check_map_ownership(map_obj, await session.get(User, user_id), session)
    return map_id


async def test_map_lock_refuses_a_demoted_admin(
    client: AsyncClient,
    test_db_session: AsyncSession,
    request_session: AsyncSession,
    people: dict,
) -> None:
    map_id = await _admitted_map_writer(
        client, request_session, people, people["admin"]
    )

    await test_db_session.execute(
        delete(UserRole).where(UserRole.user_id == people["admin"])
    )
    await test_db_session.commit()

    assert await _refused(lock_map_layers(request_session, map_id)) == 403


async def test_map_lock_refuses_a_deactivated_owner(
    client: AsyncClient,
    test_db_session: AsyncSession,
    request_session: AsyncSession,
    people: dict,
) -> None:
    _, owner_id = people["owner"]
    map_id = await _admitted_map_writer(client, request_session, people, owner_id)

    await test_db_session.execute(
        update(User)
        .where(User.id == owner_id)
        .values(status="deactivated", is_active=False)
    )
    await test_db_session.commit()

    assert await _refused(lock_map_layers(request_session, map_id)) == 401


async def _deactivate(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(status="deactivated", is_active=False)
    )
    await session.commit()


async def test_record_recheck_refuses_a_deactivated_owner(
    test_db_session: AsyncSession, request_session: AsyncSession, people: dict
) -> None:
    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    await records_router._check_record_ownership(
        request_session, created.record_id, await request_session.get(User, owner_id)
    )

    await _deactivate(test_db_session, owner_id)

    refused = recheck_record_write_access(request_session, created.record_id)
    assert await _refused(refused) == 401


async def test_story_lock_refuses_a_deactivated_owner(
    client: AsyncClient,
    test_db_session: AsyncSession,
    request_session: AsyncSession,
    people: dict,
) -> None:
    owner_headers, owner_id = people["owner"]
    created = await client.post(
        "/stories/", json={"title": "A story"}, headers=owner_headers
    )
    assert created.status_code == 201, created.text
    story_id = uuid.UUID(created.json()["id"])
    owner = await request_session.get(User, owner_id)
    await check_story_ownership(
        request_session, await get_story(request_session, story_id), owner
    )

    await _deactivate(test_db_session, owner_id)

    assert await _refused(lock_story(request_session, story_id, owner)) == 401


async def test_a_map_deleted_before_the_lock_is_not_found(
    client: AsyncClient,
    test_db_session: AsyncSession,
    request_session: AsyncSession,
    people: dict,
) -> None:
    _, owner_id = people["owner"]
    map_id = await _admitted_map_writer(client, request_session, people, owner_id)

    await test_db_session.execute(delete(Map).where(Map.id == map_id))
    await test_db_session.commit()

    assert await _refused(lock_map_layers(request_session, map_id)) == 404


async def test_a_stand_in_writer_reaches_the_extension_as_a_full_identity(
    test_db_session: AsyncSession,
    request_session: AsyncSession,
    people: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guard handed only the caller's id still gives an overlay the contract."""
    from types import SimpleNamespace

    from app.platform import extensions
    from tests.test_manifest_run_admission import _ContractReadingExtension

    _, owner_id = people["owner"]
    created = await create_dataset(test_db_session, created_by=owner_id)
    dataset = await get_dataset(request_session, created.id)
    # The guard is handed a caller object carrying the id alone.
    stand_in = SimpleNamespace(id=owner_id)
    await check_dataset_write_access(
        request_session, dataset, created.id, stand_in, user_roles={"editor"}
    )
    monkeypatch.setitem(
        extensions._extensions, "permission", _ContractReadingExtension()
    )

    await lock_catalog_rows_for_write(request_session, dataset)


class _RolesDecideExtension(DefaultPermissionExtension):
    """Grants from the identity's own roles, ignoring the roles it is handed."""

    async def check_permission(self, db, user, capability, **kwargs):
        kwargs["user_roles"] = {role.name for role in user.roles}
        return await super().check_permission(db, user, capability, **kwargs)


@pytest.mark.parametrize("demoted", [True, False])
@pytest.mark.parametrize("kind", ["dataset", "map"])
async def test_an_overlay_deciding_from_identity_roles_sees_them_as_committed(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    demoted: bool,
) -> None:
    from app.platform import extensions

    owner_headers, owner_id = people["owner"]
    monkeypatch.setitem(extensions._extensions, "permission", _RolesDecideExtension())
    viewer = select(Role.id).where(Role.name == "viewer").scalar_subquery()
    router = datasets_router if kind == "dataset" else map_update
    original = router.check_public_visibility_allowed

    # Runs after require_permission and the write guard, before the lock.
    async def demote_then_continue(db, user, visibility, **kwargs):
        if demoted:
            await test_db_session.execute(
                update(UserRole)
                .where(UserRole.user_id == owner_id)
                .values(role_id=viewer)
            )
            await test_db_session.commit()
        return await original(db, user, visibility, **kwargs)

    monkeypatch.setattr(router, "check_public_visibility_allowed", demote_then_continue)
    if kind == "dataset":
        dataset = await create_dataset(test_db_session, created_by=owner_id)
        resp = await client.patch(
            f"/datasets/{dataset.id}", json={"title": "renamed"}, headers=owner_headers
        )
    else:
        map_id = (await create_map_via_api(client, owner_headers))["id"]
        resp = await client.put(
            f"/maps/{map_id}", json={"name": "renamed"}, headers=owner_headers
        )

    if demoted:
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == "Missing permission: edit_metadata"
    else:
        assert resp.status_code == 200, resp.text
