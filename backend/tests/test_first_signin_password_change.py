"""A user who must change their password can only read their profile, change it and sign out."""

import hashlib
import uuid

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import update

from app.modules.auth.models import User
from app.modules.auth.providers import AuthenticatedIdentity
from app.modules.auth.service import AuthService
from tests.factories import create_user

PASSWORD = "TestPass1234!"  # create_user's password
NEW_PASSWORD = "Fresh-Start-5678"


async def _flag(session, user_id: str, value: bool = True) -> None:
    await session.execute(
        update(User)
        .where(User.id == uuid.UUID(user_id))
        .values(must_change_password=value)
    )
    await session.commit()


async def _flagged_admin(client, admin_auth_header, session):
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    await _flag(session, user_id)
    me = await client.get("/auth/me/", headers=headers)
    return headers, me.json()["username"]


def _assert_refused(resp) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "password_change_required"


async def test_flagged_user_reads_profile_but_nothing_else(
    client: AsyncClient, admin_auth_header, test_db_session
):
    headers, _ = await _flagged_admin(client, admin_auth_header, test_db_session)

    me = await client.get("/auth/me/", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["must_change_password"] is True

    _assert_refused(await client.get("/admin/users/", headers=headers))
    _assert_refused(await client.get("/auth/me/permissions/", headers=headers))
    # An anonymous-capable read refuses the credential too.
    _assert_refused(await client.get("/search/datasets/", headers=headers))
    # A route on the fail-open lane refuses it before the handler runs.
    _assert_refused(
        await client.get("/tiles/data.missing_table/0/0/0.pbf", headers=headers)
    )
    _assert_refused(
        await client.post("/auth/api-keys/", json={"name": "k"}, headers=headers)
    )


async def test_admins_see_who_must_change_their_password(
    client: AsyncClient, admin_auth_header, test_db_session
):
    _, user_id = await create_user(client, admin_auth_header, "viewer")
    await _flag(test_db_session, user_id)

    one = await client.get(f"/admin/users/{user_id}", headers=admin_auth_header)
    assert one.status_code == 200, one.text
    assert one.json()["must_change_password"] is True


async def test_anonymous_reads_are_unaffected(
    client: AsyncClient, admin_auth_header, test_db_session
):
    await _flagged_admin(client, admin_auth_header, test_db_session)

    assert (await client.get("/search/datasets/")).status_code == 200


async def test_api_key_of_a_flagged_user_is_refused(
    client: AsyncClient, admin_auth_header, test_db_session
):
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    created = await client.post(
        "/auth/api-keys/", json={"name": "before"}, headers=headers
    )
    assert created.status_code == 201, created.text
    key_headers = {"X-Api-Key": created.json()["key"]}
    assert (await client.get("/admin/users/", headers=key_headers)).status_code == 200

    await _flag(test_db_session, user_id)

    _assert_refused(await client.get("/admin/users/", headers=key_headers))


async def test_changing_the_password_lifts_the_requirement(
    client: AsyncClient, admin_auth_header, test_db_session
):
    headers, username = await _flagged_admin(client, admin_auth_header, test_db_session)

    same = await client.post(
        "/auth/change-password/",
        json={"current_password": PASSWORD, "new_password": PASSWORD},
        headers=headers,
    )
    assert same.status_code == 400, same.text
    _assert_refused(await client.get("/admin/users/", headers=headers))

    changed = await client.post(
        "/auth/change-password/",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=headers,
    )
    assert changed.status_code == 204, changed.text

    login = await client.post(
        "/auth/login", data={"username": username, "password": NEW_PASSWORD}
    )
    assert login.status_code == 200, login.text
    fresh = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert (await client.get("/admin/users/", headers=fresh)).status_code == 200
    me = await client.get("/auth/me/", headers=fresh)
    assert me.json()["must_change_password"] is False


async def test_flagged_user_can_sign_out(
    client: AsyncClient, admin_auth_header, test_db_session
):
    headers, _ = await _flagged_admin(client, admin_auth_header, test_db_session)

    assert (await client.post("/auth/logout/", headers=headers)).status_code == 204


async def test_sso_user_is_never_asked(
    client: AsyncClient, test_db_session, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.core.config import settings
    from app.modules.auth.oauth import service as oauth_service
    from app.modules.auth.oauth.schemas import OAuthProviderCreate

    monkeypatch.setattr(settings, "geolens_admin_password_generated", True)
    monkeypatch.setattr(
        oauth_service.REGISTRATION_ENABLED,
        "get_uncached",
        AsyncMock(return_value=True),
    )
    suffix = uuid.uuid4().hex[:8]
    provider = await oauth_service.create_provider(
        test_db_session,
        OAuthProviderCreate(
            slug=f"sso-{suffix}",
            display_name="SSO",
            provider_type="oidc",
            client_id=f"client-{suffix}",
            client_secret="test-secret",
            enabled=True,
            default_role="viewer",
        ),
    )
    await test_db_session.commit()
    user = await oauth_service.find_or_create_oauth_user(
        test_db_session,
        provider,
        {
            "sub": f"sso-sub-{suffix}",
            "email": f"sso-{suffix}@example.com",
            "email_verified": True,
            "name": "SSO User",
        },
        {},
    )
    await test_db_session.commit()
    token = await AuthService(test_db_session).create_access_token(
        AuthenticatedIdentity(user_id=user.id, username=user.username)
    )
    headers = {"Authorization": f"Bearer {token}"}

    me = await client.get("/auth/me/", headers=headers)
    assert me.json()["must_change_password"] is False
    assert (
        await client.get("/auth/me/permissions/", headers=headers)
    ).status_code == 200


class _SeedResult:
    def __init__(self, value) -> None:
        self.value = value

    def scalar(self):
        return self.value

    def scalar_one(self):
        return self.value


class _SeedSession:
    """Answers the seed's advisory lock, user count and admin role lookups."""

    def __init__(self, user_count: int) -> None:
        self.results = [None, _SeedResult(user_count), _SeedResult(uuid.uuid4())]
        self.added: list = []

    async def execute(self, _statement, _parameters=None):
        return self.results.pop(0)

    def add(self, value) -> None:
        self.added.append(value)

    async def flush(self) -> None:
        for value in self.added:
            if isinstance(value, User):
                value.id = uuid.uuid4()

    async def commit(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None


async def _seed(
    monkeypatch,
    *,
    generated: bool,
    user_count: int,
    password: str = "Seeded-Admin-1",
    password_hash: str = "",
) -> list:
    import app.core.db as db_module
    from app.core.config import settings
    from app.modules.auth import seeding

    session = _SeedSession(user_count)
    monkeypatch.setattr(db_module, "async_session", lambda: session)
    monkeypatch.setattr(settings, "geolens_admin_password_generated", generated)
    monkeypatch.setattr(settings, "geolens_admin_password", SecretStr(password))
    monkeypatch.setattr(
        settings, "geolens_admin_password_generated_hash", password_hash
    )
    await seeding.seed_initial_admin()
    return [value for value in session.added if isinstance(value, User)]


def _sha256(value: str) -> str:
    # codeql[py/weak-sensitive-data-hashing] test-only digest: compares a recorded fingerprint, not password storage
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("generated", [True, False])
async def test_seeded_admin_must_change_only_a_generated_password(
    monkeypatch, generated
):
    (admin,) = await _seed(monkeypatch, generated=generated, user_count=0)

    assert admin.must_change_password is generated


@pytest.mark.parametrize(
    "recorded_hash, expected",
    [
        ("match", True),
        ("match-upper", True),
        ("mismatch", False),
        ("missing", True),
        ("malformed", True),
    ],
)
async def test_seeded_admin_marker_checked_against_recorded_hash(
    monkeypatch, recorded_hash, expected
):
    password = "Seeded-Admin-1"
    if recorded_hash == "match":
        recorded = _sha256(password)
    elif recorded_hash == "match-upper":
        recorded = _sha256(password).upper()
    elif recorded_hash == "mismatch":
        # The operator replaced the generated password, or an interrupted
        # install left the old password under the marker: either way the
        # marker no longer describes this password.
        recorded = _sha256("Some-Other-Password-2")
    elif recorded_hash == "malformed":
        recorded = "not-a-sha256-digest"
    else:
        # Installs that predate the recorded hash trust the marker as before.
        recorded = ""
    (admin,) = await _seed(
        monkeypatch,
        generated=True,
        user_count=0,
        password=password,
        password_hash=recorded,
    )

    assert admin.must_change_password is expected


async def test_seeded_admin_marker_still_gates_a_matching_hash(monkeypatch):
    password = "Seeded-Admin-1"
    (admin,) = await _seed(
        monkeypatch,
        generated=False,
        user_count=0,
        password=password,
        password_hash=_sha256(password),
    )

    assert admin.must_change_password is False


async def test_restart_never_flags_an_existing_admin(monkeypatch):
    assert await _seed(monkeypatch, generated=True, user_count=1) == []
