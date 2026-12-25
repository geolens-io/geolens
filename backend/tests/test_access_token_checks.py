"""Optional and required sign-in judge an access token alike and answer differently.

The first tests call the two resolvers with a stubbed user lookup, one case per
check. The last sends tokens to one route of each kind.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from starlette.requests import Request

from app.core.config import settings
from app.modules.auth.dependencies import (
    _resolve_optional_identity,
    _resolve_required_identity,
)
from tests.factories import create_user

pytestmark = pytest.mark.anyio

USER_ID = uuid.uuid4()
HOUR = timedelta(hours=1)

REFUSED = ("Could not validate credentials", "Bearer")
EXPIRED = (
    "The access token expired",
    'Bearer error="invalid_token", error_description="The access token expired"',
)


class _Session:
    """Answers the user lookup with the stored user when it asks for that id."""

    def __init__(self, user: SimpleNamespace) -> None:
        self._user = user

    async def execute(self, statement):
        found = self._user.id in statement.compile().params.values()
        return SimpleNamespace(scalar_one_or_none=lambda: self._user if found else None)


def _at_call_time(values: dict) -> dict:
    """Turn each timedelta into that offset from the current time."""
    now = datetime.now(UTC)
    return {
        name: now + value if isinstance(value, timedelta) else value
        for name, value in values.items()
    }


def _user(**changes) -> SimpleNamespace:
    fields = {
        "id": USER_ID,
        "is_active": True,
        "status": "active",
        "token_version": 2,
        "sessions_revoked_at": None,
    }
    return SimpleNamespace(**_at_call_time(fields | changes))


def _token(*, secret_suffix: str = "", **changes) -> str:
    """Sign an access token.

    A claim changed to None is left out; a timedelta is an offset from now.
    """
    claims = {
        "sub": str(USER_ID),
        "token_version": 2,
        "iat": timedelta(),
        "exp": HOUR,
    } | changes
    return jwt.encode(
        {
            name: value
            for name, value in _at_call_time(claims).items()
            if value is not None
        },
        settings.jwt_secret_key.get_secret_value() + secret_suffix,
        algorithm=settings.jwt_algorithm,
    )


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
        }
    )


async def test_a_valid_token_resolves_to_its_user():
    user = _user(sessions_revoked_at=-HOUR)
    session = _Session(user)
    assert await _resolve_optional_identity(_request(), _token(), session) is user
    assert await _resolve_required_identity(_request(), _token(), session) is user


@pytest.mark.parametrize(
    ("claims", "account", "refusal"),
    [
        pytest.param({"exp": -HOUR}, {}, EXPIRED, id="expired"),
        pytest.param({"exp": -HOUR, "sub": None}, {}, EXPIRED, id="expired-no-sub"),
        pytest.param({"secret_suffix": "-other"}, {}, REFUSED, id="wrong-signature"),
        pytest.param(None, {}, REFUSED, id="malformed"),
        pytest.param({"sub": None}, {}, REFUSED, id="no-sub"),
        pytest.param({"sub": "admin"}, {}, REFUSED, id="sub-not-a-uuid"),
        pytest.param({"sub": str(uuid.uuid4())}, {}, REFUSED, id="unknown-user"),
        pytest.param({}, {"is_active": False}, REFUSED, id="inactive"),
        pytest.param({}, {"status": "pending"}, REFUSED, id="status-pending"),
        pytest.param({"token_version": 1}, {}, REFUSED, id="stale-version"),
        pytest.param({"token_version": None}, {}, REFUSED, id="no-version"),
        pytest.param(
            {"iat": -HOUR},
            {"sessions_revoked_at": timedelta()},
            REFUSED,
            id="before-revocation-horizon",
        ),
    ],
)
async def test_a_rejected_token_is_anonymous_or_a_401(claims, account, refusal):
    token = "not-a-jwt" if claims is None else _token(**claims)
    session = _Session(_user(**account))
    assert await _resolve_optional_identity(_request(), token, session) is None

    with pytest.raises(HTTPException) as excinfo:
        await _resolve_required_identity(_request(), token, session)
    detail, challenge = refusal
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail == detail
    assert excinfo.value.headers == {"WWW-Authenticate": challenge}


async def _bearer_headers(
    case: str, client: AsyncClient, admin_auth_header: dict
) -> dict[str, str]:
    if case == "missing":
        return {}
    if case == "malformed":
        return {"Authorization": "Bearer not-a-jwt"}

    headers, _ = await create_user(client, admin_auth_header, "viewer")
    signed_in = await client.get("/auth/me/", headers=headers)
    assert signed_in.status_code == 200, signed_in.text
    if case == "revoked":
        resp = await client.post("/auth/logout/", headers=headers)
        assert resp.status_code == 204, resp.text
        return headers

    assert case == "expired"
    claims = jwt.decode(
        headers["Authorization"].removeprefix("Bearer "),
        settings.jwt_secret_key.get_secret_value(),
        algorithms=[settings.jwt_algorithm],
    )
    return {"Authorization": f"Bearer {_token(**claims | {'exp': -HOUR})}"}


@pytest.mark.parametrize(
    ("case", "required", "optional"),
    [
        ("missing", (401, *REFUSED), (200, None, None)),
        ("malformed", (401, *REFUSED), (401, "Not authenticated", "Bearer")),
        ("expired", (401, *EXPIRED), (401, "Not authenticated", "Bearer")),
        ("revoked", (401, *REFUSED), (401, "Not authenticated", "Bearer")),
    ],
)
async def test_routes_answer_a_token_that_signs_nobody_in(
    client: AsyncClient, admin_auth_header: dict, case, required, optional
):
    headers = await _bearer_headers(case, client, admin_auth_header)
    for path, answer in (("/auth/me/", required), ("/collections", optional)):
        resp = await client.get(path, headers=headers)
        status, detail, challenge = answer
        assert resp.status_code == status, (path, resp.text)
        assert resp.json().get("detail") == detail, path
        assert resp.headers.get("WWW-Authenticate") == challenge, path
