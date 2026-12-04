"""An enabled generic OIDC provider needs a discovery URL or an authorization
endpoint; a stored one with neither is not offered at sign-in or counted as a way in."""

from __future__ import annotations

import secrets
import uuid

import pytest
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

ENDPOINT_REFUSAL = "discovery URL or an authorization endpoint"
DISCOVERY_URL = "https://idp.example.com/.well-known/openid-configuration"


def _slug() -> str:
    return f"oidc-{uuid.uuid4().hex[:8]}"


def _new_provider(**overrides) -> dict:
    return {
        "slug": _slug(),
        "display_name": "Company SSO",
        "provider_type": "oidc",
        "client_id": f"client-{uuid.uuid4().hex[:8]}",
        "client_secret": secrets.token_urlsafe(24),
        **overrides,
    }


async def _endpointless_provider(
    db: AsyncSession, *, enabled: bool = True
) -> OAuthProvider:
    """A row saved before the endpoint rule, with neither discovery nor endpoints."""
    provider = OAuthProvider(
        slug=_slug(),
        display_name="Half-configured SSO",
        provider_type="oidc",
        client_id=f"client-{uuid.uuid4().hex[:8]}",
        client_secret_encrypted=encrypt_secret(secrets.token_urlsafe(24)),
        default_role="viewer",
        enabled=enabled,
    )
    db.add(provider)
    await db.commit()
    return provider


@pytest.fixture
async def no_providers(client: AsyncClient, admin_auth_header: dict, test_db_session):
    await _purge_all_oauth_providers(test_db_session)
    yield
    await _reset_password_login_enabled(client, admin_auth_header)
    await _purge_all_oauth_providers(test_db_session)


@pytest.mark.usefixtures("no_providers")
async def test_create_refuses_an_enabled_provider_with_no_endpoint(
    client: AsyncClient, admin_auth_header: dict
):
    resp = await client.post(
        "/settings/oauth-providers/", json=_new_provider(), headers=admin_auth_header
    )

    assert resp.status_code == 422, resp.text
    assert ENDPOINT_REFUSAL in resp.json()["detail"]


@pytest.mark.usefixtures("no_providers")
@pytest.mark.parametrize(
    "fields",
    [
        {"enabled": False},
        {"discovery_url": DISCOVERY_URL},
        {
            "authorize_url": "https://idp.example.com/authorize",
            "token_url": "https://idp.example.com/token",
            "userinfo_url": "https://idp.example.com/userinfo",
        },
    ],
    ids=["disabled", "discovery", "explicit-endpoints"],
)
async def test_create_accepts_a_disabled_or_reachable_provider(
    client: AsyncClient, admin_auth_header: dict, fields: dict
):
    resp = await client.post(
        "/settings/oauth-providers/",
        json=_new_provider(**fields),
        headers=admin_auth_header,
    )

    assert resp.status_code == 201, resp.text


@pytest.mark.usefixtures("no_providers")
async def test_update_refuses_to_drop_the_last_endpoint(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    provider = await _make_enabled_oauth_provider(test_db_session)
    await test_db_session.commit()

    resp = await client.put(
        f"/settings/oauth-providers/{provider.id}",
        json={"discovery_url": None},
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert ENDPOINT_REFUSAL in resp.json()["detail"]


@pytest.mark.usefixtures("no_providers")
async def test_update_refuses_to_enable_a_provider_with_no_endpoint(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    provider = await _endpointless_provider(test_db_session, enabled=False)

    resp = await client.put(
        f"/settings/oauth-providers/{provider.id}",
        json={"enabled": True},
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert ENDPOINT_REFUSAL in resp.json()["detail"]


@pytest.mark.usefixtures("no_providers")
async def test_import_refuses_an_enabled_provider_with_no_endpoint(
    client: AsyncClient, admin_auth_header: dict
):
    resp = await client.post(
        "/config-ops/import/?mode=merge",
        json={"oauth_providers": [_new_provider()]},
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert ENDPOINT_REFUSAL in resp.json()["detail"]


@pytest.mark.usefixtures("no_providers")
async def test_sign_in_does_not_offer_a_stored_provider_with_no_endpoint(
    client: AsyncClient, test_db_session
):
    provider = await _endpointless_provider(test_db_session)

    resp = await client.get("/auth/oauth/providers/")

    assert resp.status_code == 200, resp.text
    assert provider.slug not in {p["slug"] for p in resp.json()}


@pytest.mark.usefixtures("no_providers")
async def test_password_login_stays_on_with_only_a_provider_with_no_endpoint(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    await _endpointless_provider(test_db_session)

    resp = await client.put(
        "/settings/",
        json={"settings": {"password_login_enabled": False}},
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text


@pytest.mark.usefixtures("no_providers")
async def test_the_last_reachable_provider_cannot_be_deleted(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    reachable = await _make_enabled_oauth_provider(test_db_session)
    await test_db_session.commit()
    await _endpointless_provider(test_db_session)
    await _set_password_login_enabled(client, admin_auth_header, False)

    resp = await client.delete(
        f"/settings/oauth-providers/{reachable.id}", headers=admin_auth_header
    )

    assert resp.status_code == 422, resp.text


@pytest.mark.usefixtures("no_providers")
async def test_an_import_that_repairs_a_stored_provider_counts_it(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    provider = await _endpointless_provider(test_db_session)

    resp = await client.post(
        "/config-ops/import/?mode=merge",
        json={
            "settings": {"password_login_enabled": False},
            "oauth_providers": [
                {
                    "slug": provider.slug,
                    "discovery_url": DISCOVERY_URL,
                    "client_secret": secrets.token_urlsafe(24),
                }
            ],
        },
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text


@pytest.mark.usefixtures("no_providers")
async def test_an_import_cannot_turn_off_password_login_beside_an_untouched_provider_with_no_endpoint(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    await _endpointless_provider(test_db_session)

    resp = await client.post(
        "/config-ops/import/?mode=merge",
        json={"settings": {"password_login_enabled": False}},
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert "every login method" in resp.json()["detail"]
