# SPDX-License-Identifier: Apache-2.0
"""`geolens login --token/--api-key` checks the credential with `/auth/me`
before storing it, and leaves the existing login alone when the check fails."""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

import httpx
import pytest

from geolens_cli import auth as _auth
from geolens_cli import config as _config
from geolens_cli.main import app

from .conftest import GEOLENS_INSTANCE

ME = "GET /auth/me/"
ME_PATH = urlsplit(GEOLENS_INSTANCE).path + "/auth/me/"
USER = {
    "id": "00000000-0000-4000-8000-000000000001",
    "username": "operator",
    "email": "operator@example.org",
    "is_active": True,
    "status": "active",
    "last_login_at": None,
    "created_at": "2026-10-01T00:00:00Z",
    "roles": ["viewer"],
    "can_reset_password": False,
}

OPTIONS = {
    "--token": ("bearer", "Stored bearer token for"),
    "--api-key": ("api_key", "Stored API key for"),
}

credential = pytest.mark.parametrize("option", sorted(OPTIONS))
source = pytest.mark.parametrize("from_stdin", [False, True], ids=["argv", "stdin"])
output_mode = pytest.mark.parametrize("json_mode", [False, True], ids=["human", "json"])


@pytest.fixture
def login_credential_check_passes():
    """Overrides conftest's fixture of this name: these tests run the real check."""


def _seed_existing_login(mock_keyring) -> None:
    """Store an earlier password login: a bearer and its refresh token."""
    _auth.replace_credentials(
        GEOLENS_INSTANCE,
        "bearer",
        secrets.token_urlsafe(24),
        refresh_token=secrets.token_urlsafe(24),
    )
    _config.write_default_instance(GEOLENS_INSTANCE, username="earlier-user")
    assert mock_keyring, "the seeded login should be in the keyring"


def _stored_state(mock_keyring) -> tuple:
    def read(path):
        return path.read_bytes() if path.exists() else None

    return (
        read(_config.config_path()),
        read(_config.credentials_path()),
        dict(mock_keyring),
    )


def _login(runner, option, secret, *, from_stdin, json_mode=False):
    args = ["--json"] if json_mode else []
    args += ["login", GEOLENS_INSTANCE, option, "-" if from_stdin else secret]
    return runner.invoke(app, args, input=f"{secret}\n" if from_stdin else None)


def _request_paths(fake_geolens):
    return [urlsplit(seen.url).path for seen in fake_geolens.seen]


@credential
@source
@output_mode
@pytest.mark.parametrize(
    ("status", "exit_code"),
    [(401, 3), (403, 3), (500, 5)],
)
def test_a_rejected_credential_leaves_the_existing_login_untouched(
    runner,
    fake_geolens,
    mock_keyring,
    option,
    from_stdin,
    json_mode,
    status,
    exit_code,
):
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    fake_geolens.routes[ME] = (
        status,
        {"detail": "Rejected", "status": status, "title": "Rejected"},
    )
    secret = secrets.token_urlsafe(24)

    result = _login(runner, option, secret, from_stdin=from_stdin, json_mode=json_mode)

    # A refresh request would spend the earlier login's refresh token.
    assert _request_paths(fake_geolens) == [ME_PATH], result.output
    assert result.exit_code == exit_code, result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output
    assert "Traceback" not in result.output


@credential
@source
@output_mode
@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("timed out"),
        httpx.ReadTimeout("timed out"),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
    ],
    ids=lambda error: type(error).__name__,
)
def test_an_unreachable_server_leaves_the_existing_login_untouched(
    runner, fake_geolens, mock_keyring, option, from_stdin, json_mode, error
):
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)

    def unreachable(_seen):
        raise error

    fake_geolens.routes[ME] = unreachable
    secret = secrets.token_urlsafe(24)

    result = _login(runner, option, secret, from_stdin=from_stdin, json_mode=json_mode)

    assert _request_paths(fake_geolens) == [ME_PATH], result.output
    assert result.exit_code == 4, result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output
    assert "Traceback" not in result.output


@credential
@output_mode
@pytest.mark.parametrize("status", [401, 404, 200])
def test_a_reply_that_is_not_json_leaves_the_existing_login_untouched(
    runner, fake_geolens, mock_keyring, option, json_mode, status
):
    # A mistyped instance URL reaches a site that answers with its own HTML page.
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    fake_geolens.routes[ME] = httpx.Response(
        status,
        text="<html><body>Not GeoLens</body></html>",
        headers={"content-type": "text/html"},
    )
    secret = secrets.token_urlsafe(24)

    result = _login(runner, option, secret, from_stdin=False, json_mode=json_mode)

    assert _request_paths(fake_geolens) == [ME_PATH], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 4, result.output
    assert "instance URL" in result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output
    assert "Traceback" not in result.output


@credential
@source
@output_mode
@pytest.mark.parametrize("env_token", [True, False], ids=["env-token", "no-env-token"])
def test_an_accepted_credential_is_checked_as_supplied_then_stored(
    runner,
    fake_geolens,
    mock_keyring,
    monkeypatch,
    option,
    from_stdin,
    json_mode,
    env_token,
):
    # GEOLENS_TOKEN (set by fake_geolens) and the seeded login are both
    # credentials the check must not use in place of the supplied one.
    if not env_token:
        monkeypatch.delenv("GEOLENS_TOKEN")
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    stored_when_checked = []

    def accept(_seen):
        stored_when_checked.append(_stored_state(mock_keyring))
        return USER

    fake_geolens.routes[ME] = accept
    secret = secrets.token_urlsafe(24)
    kind, stored_line = OPTIONS[option]

    result = _login(runner, option, secret, from_stdin=from_stdin, json_mode=json_mode)

    assert _request_paths(fake_geolens) == [ME_PATH], result.output
    assert result.exit_code == 0, result.output
    me = fake_geolens.seen[0]
    if kind == "bearer":
        assert me.headers.get("authorization") == f"Bearer {secret}"
        assert "x-api-key" not in me.headers
    else:
        assert me.headers.get("x-api-key") == secret
        assert "authorization" not in me.headers
    assert stored_when_checked == [before], "the credential was stored before the check"
    assert stored_line in result.output
    assert secret not in result.output
    monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
    active = _auth.resolve_active_credential(GEOLENS_INSTANCE)
    assert (active.kind, active.value) == (kind, secret)
