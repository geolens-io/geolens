"""An account write that claims a user name or email another open transaction
is claiming in a different letter case waits for it and is refused."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from unittest.mock import AsyncMock

import pytest

import app.core.db as db_module
from app.modules.admin.schemas import UserUpdate
from app.modules.admin.service import AdminService
from app.modules.auth.oauth import service as oauth_service
from app.modules.auth.oauth.schemas import OAuthProviderCreate
from app.modules.auth.service import AuthService
from tests.test_map_share_waits_on_dataset_change import _until_blocked

_PASSWORD = "Aa1!" + secrets.token_urlsafe(12)


@pytest.fixture(autouse=True)
async def _drop_new_accounts(client):
    """Remove the accounts a test committed, so a later test picking any user
    from the shared database never gets one of these pending sign-ups."""
    import sqlalchemy as sa

    from app.modules.auth.models import User

    async with db_module.async_session() as session:
        before = set((await session.scalars(sa.select(User.id))).all())
    yield
    async with db_module.async_session() as session:
        await session.execute(sa.delete(User).where(User.id.not_in(before)))
        await session.commit()


async def _register(session, name: str, email: str | None = None) -> None:
    await AuthService(session).register_user(name, _PASSWORD, email=email)


async def _admin_create(session, name: str, email: str | None = None) -> None:
    await AdminService(session).create_user(name, _PASSWORD, email=email)


async def _admin_set_email(session, name: str, email: str | None = None) -> None:
    user = await AdminService(session).create_user(name, _PASSWORD)
    await AdminService(session).update_user_with_snapshot(
        user.id, UserUpdate(email=email)
    )


async def _sso_first_sign_in(session, name: str, email: str | None = None):
    provider = await oauth_service.create_provider(
        session,
        OAuthProviderCreate(
            slug=f"race-{uuid.uuid4().hex[:8]}",
            display_name="Race",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id=f"client-{uuid.uuid4().hex[:8]}",
            client_secret="test-secret",
            enabled=True,
            default_role="viewer",
        ),
    )
    return await oauth_service.find_or_create_oauth_user(
        session,
        provider,
        {
            "sub": f"race-{uuid.uuid4().hex}",
            "email": email,
            "email_verified": True,
            "name": name,
        },
        {},
    )


@pytest.mark.parametrize(
    ("second", "field"),
    [
        (_register, "username"),
        (_register, "email"),
        (_admin_create, "username"),
        (_admin_create, "email"),
        (_admin_set_email, "email"),
        (_sso_first_sign_in, "email"),
    ],
)
async def test_a_case_variant_waits_for_the_open_claim_and_is_refused(
    client, monkeypatch, second, field: str
):
    monkeypatch.setattr(
        oauth_service.REGISTRATION_ENABLED,
        "get_uncached",
        AsyncMock(return_value=True),
    )
    suffix = uuid.uuid4().hex[:10]
    name, email = f"Race{suffix}", f"Race{suffix}@example.com"
    if field == "username":
        claimed = {"name": name.lower()}
    else:
        claimed = {"name": f"other{suffix}", "email": email.upper()}

    async with db_module.async_session() as first:
        await _register(first, name, email)
        async with db_module.async_session() as other:
            task = asyncio.create_task(second(other, **claimed))
            try:
                await _until_blocked(first, task)
                await first.commit()
                with pytest.raises(
                    (ValueError, oauth_service.OAuthAccountNotLinkableError)
                ):
                    await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_a_refused_sign_up_releases_its_claim_before_the_decoy_email(
    client, monkeypatch
):
    import sqlalchemy as sa

    import app.modules.auth.verification_email as verification_email
    from app.core.config import settings
    from app.modules.auth.router import (
        EMAIL_VERIFICATION_REQUIRED,
        REGISTRATION_ENABLED,
    )

    monkeypatch.setattr(
        REGISTRATION_ENABLED, "get_uncached", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        EMAIL_VERIFICATION_REQUIRED, "get_uncached", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com", raising=False)
    sending, release = asyncio.Event(), asyncio.Event()

    async def held_send(*args, **kwargs):
        sending.set()
        await release.wait()

    monkeypatch.setattr(verification_email, "send_verification_email", held_send)
    suffix = uuid.uuid4().hex[:10]
    taken_email = f"taken{suffix}@example.com"
    async with db_module.async_session() as session:
        await _register(session, f"owner{suffix}", taken_email)
        await session.commit()

    name = f"Free{suffix}"
    refused = asyncio.create_task(
        client.post(
            "/auth/register/",
            json={"username": name, "password": _PASSWORD, "email": taken_email},
        )
    )
    try:
        await asyncio.wait_for(sending.wait(), timeout=30)
        async with db_module.async_session() as other:
            # Fails at once if the refused sign-up still holds the name.
            await other.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
            await _register(other, name.lower(), f"other{suffix}@example.com")
            await other.rollback()
    finally:
        release.set()
        resp = await refused
    assert resp.status_code == 201, resp.text


async def test_an_admin_create_hashes_before_waiting_for_the_name(client, monkeypatch):
    import app.modules.admin.service as admin_service

    hashed = asyncio.Event()
    real_hash = admin_service.hash_password_async

    async def recording_hash(password: str) -> str:
        hashed.set()
        return await real_hash(password)

    monkeypatch.setattr(admin_service, "hash_password_async", recording_hash)
    name = f"Race{uuid.uuid4().hex[:10]}"
    async with db_module.async_session() as first:
        await _register(first, name)
        async with db_module.async_session() as other:
            task = asyncio.create_task(_admin_create(other, name.lower()))
            try:
                await _until_blocked(first, task)
                assert hashed.is_set()
                await first.commit()
                with pytest.raises(ValueError):
                    await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_an_sso_sign_in_waits_for_a_claim_on_its_suffixed_name(
    client, monkeypatch
):
    monkeypatch.setattr(
        oauth_service.REGISTRATION_ENABLED,
        "get_uncached",
        AsyncMock(return_value=True),
    )
    suffixes = iter(["abcd1234", "ffff0000"])
    monkeypatch.setattr(oauth_service.secrets, "token_hex", lambda _n: next(suffixes))
    base = f"race{uuid.uuid4().hex[:10]}"
    async with db_module.async_session() as session:
        await _register(session, base)
        await session.commit()

    async with db_module.async_session() as first:
        await _register(first, f"{base}_ABCD1234")
        async with db_module.async_session() as other:
            task = asyncio.create_task(_sso_first_sign_in(other, base))
            try:
                await _until_blocked(first, task)
                await first.commit()
                user = await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert user.username == f"{base}_ffff0000"


@pytest.mark.parametrize("taken", [False, True])
async def test_a_sign_up_reads_the_verification_setting_before_registering(
    client, monkeypatch, taken: bool
):
    from app.modules.auth.router import (
        EMAIL_VERIFICATION_REQUIRED,
        REGISTRATION_ENABLED,
    )

    monkeypatch.setattr(
        REGISTRATION_ENABLED, "get_uncached", AsyncMock(return_value=True)
    )
    calls: list[str] = []
    read_setting = EMAIL_VERIFICATION_REQUIRED.get_uncached
    register = AuthService.register_user

    async def recording_read(db):
        calls.append("setting")
        return await read_setting(db)

    async def recording_register(self, *args, **kwargs):
        calls.append("register")
        return await register(self, *args, **kwargs)

    name = f"Order{uuid.uuid4().hex[:10]}"
    if taken:
        async with db_module.async_session() as session:
            await _register(session, name)
            await session.commit()
    monkeypatch.setattr(EMAIL_VERIFICATION_REQUIRED, "get_uncached", recording_read)
    monkeypatch.setattr(AuthService, "register_user", recording_register)

    resp = await client.post(
        "/auth/register/", json={"username": name.lower(), "password": _PASSWORD}
    )

    assert resp.status_code == 201, resp.text
    assert "setting" in calls
    assert calls.index("setting") < calls.index("register")
