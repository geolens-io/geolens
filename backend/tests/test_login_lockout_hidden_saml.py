"""The guards against turning off every login method do not count an enabled
SAML provider that Community sign-in does not offer."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.oauth.encryption import encrypt_secret
from app.modules.auth.oauth.models import OAuthProvider
from tests.test_sso_login_mode import (
    _make_enabled_oauth_provider,
    _purge_all_oauth_providers,
    _reset_password_login_enabled,
    _set_password_login_enabled,
)


async def _saml_provider(db: AsyncSession, *, enabled: bool = True) -> OAuthProvider:
    provider = OAuthProvider(
        slug=f"saml-{uuid.uuid4().hex[:8]}",
        display_name="Left over from Enterprise",
        provider_type="saml",
        client_id="unused",
        client_secret_encrypted=encrypt_secret("unused"),
        default_role="viewer",
        enabled=enabled,
    )
    db.add(provider)
    await db.commit()
    return provider


@pytest.fixture
async def hidden_saml(client: AsyncClient, admin_auth_header: dict, test_db_session):
    """Community with one enabled SAML provider; password login is restored
    and the providers removed afterwards."""
    await _purge_all_oauth_providers(test_db_session)
    await _saml_provider(test_db_session)
    yield
    await _reset_password_login_enabled(client, admin_auth_header)
    await _purge_all_oauth_providers(test_db_session)


async def _password_login(client: AsyncClient, header: dict) -> bool:
    resp = await client.get("/settings/all/", headers=header)
    assert resp.status_code == 200, resp.text
    values = {
        item["key"]: item["value"]
        for items in resp.json()["tabs"].values()
        for item in items
    }
    return values["password_login_enabled"]


@pytest.mark.usefixtures("hidden_saml")
async def test_a_settings_save_cannot_turn_off_password_login(
    client: AsyncClient, admin_auth_header: dict
):
    resp = await client.put(
        "/settings/",
        json={"settings": {"password_login_enabled": False}},
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert await _password_login(client, admin_auth_header) is True


@pytest.mark.usefixtures("hidden_saml")
async def test_a_config_import_cannot_turn_off_password_login(
    client: AsyncClient, admin_auth_header: dict
):
    resp = await client.post(
        "/config-ops/import/?mode=merge",
        json={"settings": {"password_login_enabled": False}},
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert "every login method" in resp.json()["detail"]
    assert await _password_login(client, admin_auth_header) is True


@pytest.mark.usefixtures("hidden_saml")
@pytest.mark.parametrize("method", ["put", "delete"])
async def test_the_last_offered_provider_cannot_be_turned_off(
    client: AsyncClient, admin_auth_header: dict, test_db_session, method: str
):
    oidc = await _make_enabled_oauth_provider(test_db_session)
    await test_db_session.commit()
    await _set_password_login_enabled(client, admin_auth_header, False)

    path = f"/settings/oauth-providers/{oidc.id}"
    if method == "put":
        resp = await client.put(
            path, json={"enabled": False}, headers=admin_auth_header
        )
    else:
        resp = await client.delete(path, headers=admin_auth_header)

    assert resp.status_code == 422, resp.text


async def test_an_import_naming_a_hidden_provider_cannot_turn_off_password_login(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    await _purge_all_oauth_providers(test_db_session)
    saml = await _saml_provider(test_db_session, enabled=False)
    try:
        resp = await client.post(
            "/config-ops/import/?mode=merge",
            json={
                "settings": {"password_login_enabled": False},
                "oauth_providers": [{"slug": saml.slug}],
            },
            headers=admin_auth_header,
        )

        assert resp.status_code == 422, resp.text
        assert await _password_login(client, admin_auth_header) is True
    finally:
        await _reset_password_login_enabled(client, admin_auth_header)
        await _purge_all_oauth_providers(test_db_session)


@pytest.mark.usefixtures("hidden_saml")
async def test_a_refused_settings_save_probes_no_embedding_model(
    client: AsyncClient, admin_auth_header: dict, monkeypatch
):
    import app.modules.settings.router as settings_router

    probe = AsyncMock(return_value=1536)
    monkeypatch.setattr(settings_router, "_detect_dims_for_requested_model", probe)

    resp = await client.put(
        "/settings/",
        json={
            "settings": {
                "password_login_enabled": False,
                "embedding_model": f"model-{uuid.uuid4().hex[:8]}",
            }
        },
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    probe.assert_not_awaited()


async def test_a_delete_decides_on_the_provider_as_a_concurrent_change_left_it(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    import asyncio

    import app.core.db as db_module
    from app.core.persistent_config import PASSWORD_LOGIN_ENABLED
    from tests.test_map_share_waits_on_dataset_change import _until_blocked

    await _purge_all_oauth_providers(test_db_session)
    oidc = await _make_enabled_oauth_provider(test_db_session)
    oidc.enabled = False
    await test_db_session.commit()
    try:
        async with db_module.async_session() as holder:
            # As an import that turns the provider on and password login off.
            await holder.execute(
                sa.update(OAuthProvider)
                .where(OAuthProvider.id == oidc.id)
                .values(enabled=True)
            )
            await PASSWORD_LOGIN_ENABLED.set(holder, False, commit=False)
            delete = asyncio.create_task(
                client.delete(
                    f"/settings/oauth-providers/{oidc.id}", headers=admin_auth_header
                )
            )
            try:
                await _until_blocked(holder, delete)
                await holder.commit()
                resp = await delete
            finally:
                if not delete.done():
                    delete.cancel()
                await asyncio.gather(delete, return_exceptions=True)

        assert resp.status_code == 422, resp.text
    finally:
        await _reset_password_login_enabled(client, admin_auth_header)
        await _purge_all_oauth_providers(test_db_session)
