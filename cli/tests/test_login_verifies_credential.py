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
store = pytest.mark.parametrize(
    "no_keyring", [False, True], ids=["keyring", "no-keyring"]
)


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


def _login(
    runner,
    option,
    secret,
    *,
    from_stdin,
    json_mode=False,
    no_keyring=False,
    instance_url=GEOLENS_INSTANCE,
):
    args = ["--json"] if json_mode else []
    args += ["login", instance_url, option, "-" if from_stdin else secret]
    if no_keyring:
        args.append("--no-keyring")
    return runner.invoke(app, args, input=f"{secret}\n" if from_stdin else None)


def _request_paths(fake_geolens):
    return [urlsplit(seen.url).path for seen in fake_geolens.seen]


@credential
@source
@output_mode
@store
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
    no_keyring,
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

    result = _login(
        runner,
        option,
        secret,
        from_stdin=from_stdin,
        json_mode=json_mode,
        no_keyring=no_keyring,
    )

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
    # A transport failure keeps its own message, not the wrong-server one.
    assert "instance URL" not in result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output
    assert "Traceback" not in result.output


def _html_page(status):
    return lambda _seen: httpx.Response(
        status,
        text="<html><body>Not GeoLens</body></html>",
        headers={"content-type": "text/html"},
    )


# Answers a mistyped instance URL can get from a site or service that is not GeoLens.
FOREIGN_REPLIES = {
    "html-401": _html_page(401),
    "html-404": _html_page(404),
    "html-200": _html_page(200),
    "json-404-framework-default": (404, {"detail": "Not Found"}),
    "json-403-framework-default": (403, {"detail": "Not authenticated"}),
    "json-401-gateway": (401, {"message": "Unauthorized"}),
    "json-200-other-shape": (200, {"ok": True}),
    "json-200-number": (200, 5),
}


@credential
@output_mode
@pytest.mark.parametrize(
    "reply", list(FOREIGN_REPLIES.values()), ids=list(FOREIGN_REPLIES)
)
def test_a_reply_from_something_else_leaves_the_existing_login_untouched(
    runner, fake_geolens, mock_keyring, option, json_mode, reply
):
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    fake_geolens.routes[ME] = reply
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
@store
@pytest.mark.parametrize("env_token", [True, False], ids=["env-token", "no-env-token"])
@pytest.mark.parametrize(
    "instance_url",
    # login stores and checks the normalised URL, which adds the /api prefix.
    [GEOLENS_INSTANCE, GEOLENS_INSTANCE.removesuffix("/api") + "/"],
    ids=["canonical-url", "url-without-api"],
)
def test_an_accepted_credential_is_checked_as_supplied_then_stored(
    runner,
    fake_geolens,
    mock_keyring,
    monkeypatch,
    option,
    from_stdin,
    json_mode,
    no_keyring,
    env_token,
    instance_url,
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

    result = _login(
        runner,
        option,
        secret,
        from_stdin=from_stdin,
        json_mode=json_mode,
        no_keyring=no_keyring,
        instance_url=instance_url,
    )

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


INVALID_LOGINS = {
    # id: (instance URL, options after it, stdin, exit code); a None URL means
    # the canonical one with a corrupt config.toml. {s} stands for the secret.
    "blank-token": (GEOLENS_INSTANCE, ["--token", "  "], None, 2),
    "blank-api-key": (GEOLENS_INSTANCE, ["--api-key", "  "], None, 2),
    "empty-api-key": (GEOLENS_INSTANCE, ["--api-key", ""], None, 2),
    "blank-token-on-stdin": (GEOLENS_INSTANCE, ["--token", "-"], "  \n", 2),
    "blank-api-key-on-stdin": (GEOLENS_INSTANCE, ["--api-key", "-"], " \n", 2),
    "empty-token-on-stdin": (GEOLENS_INSTANCE, ["--token", "-"], "\n", 2),
    "both-options": (GEOLENS_INSTANCE, ["--token", "{s}", "--api-key", "{s}"], None, 2),
    "non-http-url": ("ftp://geolens.example.org/api", ["--token", "{s}"], None, 2),
    "corrupt-config-token": (None, ["--token", "{s}"], None, 1),
    "corrupt-config-api-key": (None, ["--api-key", "{s}"], None, 1),
}


@pytest.mark.parametrize(
    ("instance_url", "options", "stdin", "exit_code"),
    list(INVALID_LOGINS.values()),
    ids=list(INVALID_LOGINS),
)
def test_an_invalid_login_is_refused_before_any_request(
    runner, fake_geolens, mock_keyring, instance_url, options, stdin, exit_code
):
    _seed_existing_login(mock_keyring)
    if instance_url is None:
        _config.config_path().write_text("[default\n")
        instance_url = GEOLENS_INSTANCE
    before = _stored_state(mock_keyring)
    fake_geolens.routes[ME] = USER
    secret = secrets.token_urlsafe(24)
    args = ["login", instance_url, *(o.replace("{s}", secret) for o in options)]

    result = runner.invoke(app, args, input=stdin)

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == exit_code, result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output
