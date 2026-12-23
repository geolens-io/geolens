"""Who the workspace routes let in, by role, credential and tenancy mode."""

from __future__ import annotations

import base64
import hashlib
import uuid

import pytest
from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.orm.attributes import set_committed_value

from app.core.config import settings
from app.core.dependencies import get_db
from app.core.identity import Identity
from app.core.permissions import DEFAULT_ROLE_PERMISSIONS, TRANSFER_WORKSPACE
from app.modules.auth.dependencies import require_permission
from app.modules.auth.models import ApiKey, User
from app.modules.workspace.access import (
    single_tenant_only,
    transfer_roles,
    workspace_administrator,
)
from tests import conftest
from tests.factories import create_dataset, create_user, get_user_id

pytestmark = pytest.mark.anyio

_PATH = "/admin/workspace/probe"
_ELSEWHERE = "/workspace-probe"
_KEY_NAME = "workspace access test"


@pytest.fixture
async def workspace(test_db_session, monkeypatch):
    """A client for an app that serves one GET and one POST workspace route,
    with the capability granted to the admin role."""
    monkeypatch.setitem(DEFAULT_ROLE_PERMISSIONS["admin"], TRANSFER_WORKSPACE, True)
    router = APIRouter(
        prefix="/admin/workspace", dependencies=[Depends(single_tenant_only)]
    )

    @router.api_route("/probe", methods=["GET", "POST"])
    async def probe(user: Identity = Depends(workspace_administrator)) -> str:
        return str(user.id)

    app = FastAPI()
    app.include_router(router)
    app.get(_ELSEWHERE, dependencies=[Depends(require_permission(TRANSFER_WORKSPACE))])(
        lambda: "served"
    )
    app.dependency_overrides[get_db] = conftest._override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as workspace_client:
        yield workspace_client
    # A live dataset key left behind would stop a downgrade test.
    await test_db_session.rollback()
    await test_db_session.execute(delete(ApiKey).where(ApiKey.name == _KEY_NAME))
    await test_db_session.commit()


async def _key(session, user_id: uuid.UUID, scope: str) -> str:
    """Store a live ``scope`` key of ``user_id`` and return its secret."""
    secret = f"workspace-access-{uuid.uuid4().hex}"
    dataset_id = None
    if scope.startswith("dataset_"):
        dataset_id = (await create_dataset(session, created_by=user_id)).id
    session.add(
        ApiKey(
            user_id=user_id,
            key_hash=hashlib.sha256(secret.encode()).hexdigest(),
            name=_KEY_NAME,
            key_epoch=await session.scalar(
                select(User.key_epoch).where(User.id == user_id)
            ),
            scope=scope,
            dataset_id=dataset_id,
        )
    )
    await session.commit()
    return secret


def _basic(secret: str) -> dict[str, str]:
    login = base64.b64encode(f"any:{secret}".encode()).decode()
    return {"Authorization": f"Basic {login}"}


async def _both(workspace: AsyncClient, **kwargs) -> tuple[int, int]:
    return (
        (await workspace.get(_PATH, **kwargs)).status_code,
        (await workspace.post(_PATH, **kwargs)).status_code,
    )


@pytest.mark.parametrize(
    ("active", "status"),
    [(False, "active"), (True, "pending"), (True, "suspended"), (True, "deactivated")],
)
async def test_transfer_roles_rechecks_activity_and_approval(
    workspace, test_db_session, monkeypatch, active, status
):
    admin_id = await get_user_id(test_db_session, "admin")
    roles = await transfer_roles(test_db_session, admin_id, None)
    assert roles and "admin" in roles

    # The users table keeps these fields in sync. Vary them independently
    # on the refreshed identity without writing an inconsistent row.
    refresh = test_db_session.refresh

    async def refresh_account(user):
        await refresh(user)
        set_committed_value(user, "is_active", active)
        set_committed_value(user, "status", status)

    monkeypatch.setattr(test_db_session, "refresh", refresh_account)
    assert await transfer_roles(test_db_session, admin_id, None) is None


async def test_an_administrators_session_passes(
    workspace, admin_auth_header, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")

    response = await workspace.get(_PATH, headers=admin_auth_header)

    assert (response.status_code, response.json()) == (200, str(admin_id))
    assert await _both(workspace, headers=admin_auth_header) == (200, 200)


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("full", (200, 200)),
        ("read_only", (403, 403)),
        ("publish", (403, 403)),
        ("map_author", (403, 403)),
        ("dataset_write", (401, 401)),
        ("dataset_append", (401, 401)),
    ],
)
async def test_an_administrators_key_in_the_header(
    workspace, test_db_session, scope, expected
):
    admin_id = await get_user_id(test_db_session, "admin")
    secret = await _key(test_db_session, admin_id, scope)

    assert await _both(workspace, headers={"X-Api-Key": secret}) == expected


@pytest.mark.parametrize("scope", ["full", "read_only"])
@pytest.mark.parametrize("sent_in", ["address", "basic"])
async def test_an_administrators_key_anywhere_else(
    workspace, test_db_session, scope, sent_in
):
    admin_id = await get_user_id(test_db_session, "admin")
    secret = await _key(test_db_session, admin_id, scope)
    sent = (
        {"params": {"api_key": secret}}
        if sent_in == "address"
        else {"headers": _basic(secret)}
    )

    refused = await workspace.get(_PATH, **sent)

    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "api_key_scope"
    assert await _both(workspace, **sent) == (403, 401)


async def test_a_read_only_key_is_refused_by_this_dependency_on_a_get(
    workspace, test_db_session
):
    """The scope rule lets the key read, so its own refusal isn't what answers."""
    admin_id = await get_user_id(test_db_session, "admin")
    secret = await _key(test_db_session, admin_id, "read_only")

    response = await workspace.get(_PATH, headers={"X-Api-Key": secret})

    assert response.json()["detail"]["code"] == "api_key_scope"
    assert "X-Api-Key" in response.json()["detail"]["message"]


@pytest.mark.parametrize("scope", ["publish", "map_author"])
async def test_the_capability_is_an_admin_one_wherever_a_route_is_mounted(
    workspace, admin_auth_header, test_db_session, scope
):
    admin_id = await get_user_id(test_db_session, "admin")
    secret = await _key(test_db_session, admin_id, scope)

    session = await workspace.get(_ELSEWHERE, headers=admin_auth_header)
    key = await workspace.get(_ELSEWHERE, headers={"X-Api-Key": secret})

    assert (session.status_code, key.status_code) == (200, 403)
    assert key.json()["detail"]["code"] == "api_key_scope"


async def test_an_editor_is_refused(
    client, workspace, admin_auth_header, test_db_session
):
    headers, editor_id = await create_user(client, admin_auth_header, "editor")
    secret = await _key(test_db_session, uuid.UUID(editor_id), "full")

    assert await _both(workspace, headers=headers) == (403, 403)
    assert await _both(workspace, headers={"X-Api-Key": secret}) == (403, 403)


async def test_without_the_grant_an_administrator_is_refused(
    workspace, admin_auth_header, monkeypatch
):
    monkeypatch.delitem(DEFAULT_ROLE_PERMISSIONS["admin"], TRANSFER_WORKSPACE)

    assert await _both(workspace, headers=admin_auth_header) == (403, 403)


async def test_multi_tenant_mode_answers_404(workspace, admin_auth_header, monkeypatch):
    monkeypatch.setattr(settings, "geolens_tenancy_mode", "multi_tenant")

    assert await _both(workspace, headers=admin_auth_header) == (404, 404)
