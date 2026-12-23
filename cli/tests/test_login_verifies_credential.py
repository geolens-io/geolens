# SPDX-License-Identifier: Apache-2.0
"""`geolens login --token/--api-key --verify` checks the credential with
`/auth/me` before storing it, and leaves the existing login alone when the
check fails. Without `--verify`, login stores a well-formed credential and sends
no request."""

from __future__ import annotations

import functools
import json
import secrets
from urllib.parse import urlsplit

import geolens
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
profile = pytest.mark.parametrize("prior_login", ["seeded", "fresh"])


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


def _prepare_profile(prior_login, mock_keyring) -> tuple:
    """Seed an earlier login, or keep a first login's empty profile; return its state."""
    if prior_login == "seeded":
        _seed_existing_login(mock_keyring)
    state = _stored_state(mock_keyring)
    if prior_login == "fresh":
        assert state == (None, None, {}), "a fresh profile has no config or credential"
    return state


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
    verify=True,
):
    args = ["--json"] if json_mode else []
    args += ["login", instance_url, option, "-" if from_stdin else secret]
    if no_keyring:
        args.append("--no-keyring")
    if verify:
        args.append("--verify")
    return runner.invoke(app, args, input=f"{secret}\n" if from_stdin else None)


def _json_or_none(line):
    try:
        return json.loads(line)
    except ValueError:
        return None


def _assert_only_a_json_error(output, text=None):
    """The formatter's --json error object, holding ``text`` if given, alone."""
    errors = [_json_or_none(line) for line in output.splitlines()]
    assert len(errors) == 1, output
    assert isinstance(errors[0], dict), output
    assert errors[0].keys() == {"ok", "error"}
    assert errors[0]["ok"] is False
    if text is not None:
        assert text in errors[0]["error"]


def _request_paths(fake_geolens):
    return [urlsplit(seen.url).path for seen in fake_geolens.seen]


def _problem(status):
    return (status, {"detail": "Rejected", "status": status, "title": "Rejected"})


# Every answer but 200 refuses the credential, with the exit code unwrap() gives it.
REJECTIONS = {
    "401": (_problem(401), 3),
    "403": (_problem(403), 3),
    "500": (_problem(500), 5),
    "302-to-sign-in": (
        lambda _seen: httpx.Response(
            302, headers={"location": "https://sso.example.org/sign-in"}
        ),
        1,
    ),
    "204": (lambda _seen: httpx.Response(204), 1),
    "429": (_problem(429), 1),
}


@credential
@source
@output_mode
@store
@profile
@pytest.mark.parametrize(
    ("reply", "exit_code"), list(REJECTIONS.values()), ids=list(REJECTIONS)
)
def test_a_rejected_credential_leaves_the_existing_login_untouched(
    runner,
    fake_geolens,
    mock_keyring,
    option,
    from_stdin,
    json_mode,
    no_keyring,
    prior_login,
    reply,
    exit_code,
):
    before = _prepare_profile(prior_login, mock_keyring)
    fake_geolens.routes[ME] = reply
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


KIND_NAMES = {"--token": "bearer token", "--api-key": "API key"}


CHANGE_PASSWORD = "Change your password before you continue."
# id: (status, the problem's detail, the reason login must not repeat)
REJECTION_REASONS = {
    "401": (401, "Could not validate credentials", "Could not validate credentials"),
    "403": (403, "Not enough permissions", "Not enough permissions"),
    "403-coded": (
        403,
        {"code": "PASSWORD_CHANGE_REQUIRED", "message": CHANGE_PASSWORD},
        CHANGE_PASSWORD,
    ),
}


@credential
@output_mode
@pytest.mark.parametrize(
    ("status", "detail", "reason"),
    list(REJECTION_REASONS.values()),
    ids=list(REJECTION_REASONS),
)
def test_a_rejection_names_only_the_credential_and_the_status(
    runner, fake_geolens, mock_keyring, option, json_mode, status, detail, reason
):
    # The user is already running login, so the reply must not send them to it.
    fake_geolens.routes[ME] = (
        status,
        {"detail": detail, "status": status, "title": "Rejected"},
    )
    secret = secrets.token_urlsafe(24)

    result = _login(runner, option, secret, from_stdin=False, json_mode=json_mode)

    assert result.exit_code == 3, result.output
    line = f"The server rejected this {KIND_NAMES[option]} ({status})."
    assert line in result.output
    assert reason not in result.output
    assert "geolens login" not in result.output
    assert secret not in result.output
    if json_mode:
        _assert_only_a_json_error(result.output, line)


SERVER_TEXT = "text-the-server-wrote"
# id: (status, exit code, extra response headers, plain-text body); a body holds
# SERVER_TEXT and the supplied secret, in a problem's detail and title unless plain.
FAILED_CHECKS = {
    "401": (401, 3, None, False),
    "403": (403, 3, None, False),
    "404": (404, 1, None, False),
    "429": (429, 1, None, False),
    "500": (500, 5, None, False),
    "502-plain": (502, 5, None, True),
    "503": (503, 5, None, False),
    "504-plain": (504, 5, None, True),
    "302": (302, 1, {"location": f"https://sso.example.org/{SERVER_TEXT}"}, False),
    # A problem body cannot be read as the user, so this is a foreign reply.
    "200-problem": (200, 4, None, False),
}


@credential
@output_mode
@pytest.mark.parametrize(
    ("status", "exit_code", "headers", "plain"),
    list(FAILED_CHECKS.values()),
    ids=list(FAILED_CHECKS),
)
def test_a_failed_check_shows_no_text_from_the_reply(
    runner,
    fake_geolens,
    mock_keyring,
    option,
    json_mode,
    status,
    exit_code,
    headers,
    plain,
):
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    secret = secrets.token_urlsafe(24)
    said = f"{SERVER_TEXT} {secret}"
    if plain:
        fake_geolens.routes[ME] = lambda _seen: httpx.Response(status, text=said)
    else:
        body = {"detail": said, "title": said, "status": status}
        fake_geolens.routes[ME] = (status, body, headers) if headers else (status, body)

    result = _login(runner, option, secret, from_stdin=False, json_mode=json_mode)

    assert result.exit_code == exit_code, result.output
    assert SERVER_TEXT not in result.output
    assert secret not in result.output
    if status != 200:
        assert f"this {KIND_NAMES[option]} ({status})" in result.output
    assert _stored_state(mock_keyring) == before
    if json_mode:
        _assert_only_a_json_error(result.output)


@credential
@source
@output_mode
@profile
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
    runner,
    fake_geolens,
    mock_keyring,
    option,
    from_stdin,
    json_mode,
    prior_login,
    error,
):
    before = _prepare_profile(prior_login, mock_keyring)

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


def _redirect(location):
    return lambda _seen: httpx.Response(302, headers={"location": location})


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
    "json-200-numeric-user-id": (200, {**USER, "id": 5}),
    # httpx cannot parse a location that is a scheme with no slash after it.
    "redirect-mailto": _redirect(f"mailto:{SERVER_TEXT}@example.org"),
    "redirect-app": _redirect(f"app:{SERVER_TEXT}"),
    "redirect-about": _redirect(f"about:{SERVER_TEXT}"),
    "redirect-http": _redirect(f"http:{SERVER_TEXT}"),
}


@credential
@output_mode
@profile
@pytest.mark.parametrize(
    "reply", list(FOREIGN_REPLIES.values()), ids=list(FOREIGN_REPLIES)
)
def test_a_reply_from_something_else_leaves_the_existing_login_untouched(
    runner, fake_geolens, mock_keyring, option, json_mode, prior_login, reply
):
    before = _prepare_profile(prior_login, mock_keyring)
    fake_geolens.routes[ME] = reply
    secret = secrets.token_urlsafe(24)

    result = _login(runner, option, secret, from_stdin=False, json_mode=json_mode)

    assert _request_paths(fake_geolens) == [ME_PATH], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 4, result.output
    # The wording is left open: malformed replies may get a shared message.
    if json_mode:
        _assert_only_a_json_error(result.output)
    assert SERVER_TEXT not in result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output
    assert "Traceback" not in result.output


@credential
@source
@output_mode
@store
@profile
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
    prior_login,
    env_token,
    instance_url,
):
    # GEOLENS_TOKEN (set by fake_geolens) and the seeded login are both
    # credentials the check must not use in place of the supplied one.
    if not env_token:
        monkeypatch.delenv("GEOLENS_TOKEN")
    before = _prepare_profile(prior_login, mock_keyring)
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
    args.append("--verify")

    result = runner.invoke(app, args, input=stdin)

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == exit_code, result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output


# Characters a pasted secret picks up; an HTTP header can carry none of them.
NOT_ASCII = {"accented": "\u00e9", "no-break-space": "\u00a0", "curly-quote": "\u201d"}


@credential
@source
@output_mode
@pytest.mark.parametrize("character", list(NOT_ASCII.values()), ids=list(NOT_ASCII))
@pytest.mark.parametrize("verify", [False, True], ids=["offline", "verify"])
def test_a_secret_that_is_not_ascii_is_refused_before_any_request(
    runner, fake_geolens, mock_keyring, option, from_stdin, json_mode, character, verify
):
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    fake_geolens.routes[ME] = USER
    ascii_part = secrets.token_urlsafe(24)
    secret = ascii_part[:12] + character + ascii_part[12:]

    result = _login(
        runner,
        option,
        secret,
        from_stdin=from_stdin,
        json_mode=json_mode,
        verify=verify,
    )

    assert fake_geolens.seen == [], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output
    assert f"{option} must use only ASCII characters" in result.output
    if json_mode:
        _assert_only_a_json_error(result.output, "ASCII")
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output


def _unreachable(_seen):
    raise httpx.ConnectError("connection refused")


@credential
@source
@profile
def test_without_verify_the_credential_is_stored_without_any_request(
    runner, fake_geolens, mock_keyring, monkeypatch, option, from_stdin, prior_login
):
    # A script can set up a profile before the server is reachable.
    def fail_client(*_args, **_kwargs):
        pytest.fail("offline login must not build an HTTP client")

    monkeypatch.setattr("geolens_cli.main.make_client", fail_client)
    _prepare_profile(prior_login, mock_keyring)
    fake_geolens.routes[ME] = _unreachable
    secret = secrets.token_urlsafe(24)
    kind, stored_line = OPTIONS[option]

    result = _login(runner, option, secret, from_stdin=from_stdin, verify=False)

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == 0, result.output
    assert stored_line in result.output
    assert secret not in result.output
    assert (
        _config.config_path().read_text()
        == f'[default]\ninstance = "{GEOLENS_INSTANCE}"\n'
    )
    monkeypatch.delenv("GEOLENS_TOKEN")
    active = _auth.resolve_active_credential(GEOLENS_INSTANCE)
    assert (active.kind, active.value) == (kind, secret)


def test_verify_with_the_password_login_asks_only_for_the_token(
    runner, fake_geolens, mock_keyring, monkeypatch
):
    # That login already gets its token from the server, so --verify adds nothing.
    access_token = secrets.token_urlsafe(24)
    fake_geolens.routes["POST /auth/login"] = {
        "access_token": access_token,
        "token_type": "bearer",
        "refresh_token": None,
        "expires_in": 3600,
    }
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "pw")

    result = runner.invoke(
        app, ["login", GEOLENS_INSTANCE, "--verify"], input="operator\n"
    )

    assert _request_paths(fake_geolens) == [
        urlsplit(GEOLENS_INSTANCE).path + "/auth/login"
    ]
    assert result.exit_code == 0, result.output
    assert "Logged in to" in result.output
    monkeypatch.delenv("GEOLENS_TOKEN")
    active = _auth.resolve_active_credential(GEOLENS_INSTANCE)
    assert (active.kind, active.value) == ("bearer", access_token)


@output_mode
@pytest.mark.parametrize("options", [[], ["--verify"]], ids=["plain", "verify"])
def test_the_password_login_refuses_a_url_with_a_username_or_password(
    runner, fake_geolens, mock_keyring, monkeypatch, json_mode, options
):
    def no_prompt(_prompt):
        raise AssertionError("a refused URL must not lead to a password prompt")

    monkeypatch.setattr("getpass.getpass", no_prompt)
    instance_url, url_parts = _fill_userinfo("https://{u}:{p}@geolens.example.org/api")
    args = ["--json"] if json_mode else []

    result = runner.invoke(
        app, [*args, "login", instance_url, *options], input="operator\n"
    )

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == 2, result.output
    assert "username or password" in result.output
    assert _stored_state(mock_keyring) == (None, None, {})
    for hidden in url_parts:
        assert hidden not in result.output
    if json_mode:
        _assert_only_a_json_error(result.output, "username or password")


BAD_PORT_URLS = {
    "not-a-number": "https://geolens.example.org:abc/api",
    "two-numbers": "https://geolens.example.org:80:90/api",
    "ipv6-not-a-number": "https://[::1]:abc/api",
    "above-65535": "https://geolens.example.org:65536/api",
    "out-of-range": "https://geolens.example.org:99999/api",
}
# Ports the check can use; an empty port means the scheme's default.
GOOD_PORT_URLS = {
    "8000": "http://localhost:8000/api",
    "0": "https://geolens.example.org:0/api",
    "65535": "https://geolens.example.org:65535/api",
    "ipv6-8080": "https://[::1]:8080/api",
    "ipv4-8000": "http://127.0.0.1:8000/api",
    "empty": "https://geolens.example.org:/api",
}


@credential
@output_mode
@profile
@pytest.mark.parametrize(
    "instance_url", list(BAD_PORT_URLS.values()), ids=list(BAD_PORT_URLS)
)
def test_verify_refuses_an_unusable_port_before_any_request(
    runner, fake_geolens, mock_keyring, option, json_mode, prior_login, instance_url
):
    before = _prepare_profile(prior_login, mock_keyring)
    fake_geolens.routes[ME] = USER
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        json_mode=json_mode,
        instance_url=instance_url,
    )

    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output
    assert fake_geolens.seen == [], result.output
    assert "port" in result.output
    assert _stored_state(mock_keyring) == before
    assert secret not in result.output
    if json_mode:
        _assert_only_a_json_error(result.output, "port")


@credential
def test_without_verify_a_port_that_is_not_a_number_is_refused(
    runner, fake_geolens, mock_keyring, option
):
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        instance_url=BAD_PORT_URLS["not-a-number"],
        verify=False,
    )

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == 2, result.output
    assert "port must be a number from 0 to 65535" in result.output
    assert _stored_state(mock_keyring) == (None, None, {})
    assert secret not in result.output


@credential
@output_mode
def test_verify_refuses_a_bad_port_without_echoing_the_url_userinfo(
    runner, fake_geolens, mock_keyring, option, json_mode
):
    # URL userinfo can hold a credential, so the refusal must not repeat the URL.
    user, password = secrets.token_hex(6), secrets.token_urlsafe(12)
    instance_url = f"https://{user}:{password}@geolens.example.org:abc/api"
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        json_mode=json_mode,
        instance_url=instance_url,
    )

    assert result.exit_code == 2, result.output
    assert fake_geolens.seen == [], result.output
    assert "port must be a number from 0 to 65535" in result.output
    assert user not in result.output
    assert password not in result.output
    assert secret not in result.output


@credential
@pytest.mark.parametrize(
    "instance_url", list(GOOD_PORT_URLS.values()), ids=list(GOOD_PORT_URLS)
)
def test_verify_checks_a_usable_port_there_and_stores_the_credential(
    runner, fake_geolens, mock_keyring, monkeypatch, option, instance_url
):
    fake_geolens.routes[ME] = USER
    secret = secrets.token_urlsafe(24)
    kind, stored_line = OPTIONS[option]

    result = _login(runner, option, secret, from_stdin=False, instance_url=instance_url)

    assert result.exit_code == 0, result.output
    assert _request_paths(fake_geolens) == [ME_PATH], result.output
    sent = urlsplit(fake_geolens.seen[0].url)
    given = urlsplit(instance_url)
    assert (sent.hostname, sent.port) == (given.hostname, given.port)
    assert f"{stored_line} {instance_url}" in result.output
    monkeypatch.delenv("GEOLENS_TOKEN")
    active = _auth.resolve_active_credential(instance_url)
    assert (active.kind, active.value) == (kind, secret)


HOSTLESS_URLS = {
    "path-only": "https:///api",
    "scheme-only": "https://",
    "port-only": "http://:8000",
    "port-and-path": "https://:443/api",
    "query-only": "https://?x=1",
    "fragment-only": "https://#x",
    "empty-userinfo": "https://@/api",
}


@credential
@output_mode
@profile
@pytest.mark.parametrize(
    "instance_url", list(HOSTLESS_URLS.values()), ids=list(HOSTLESS_URLS)
)
def test_verify_refuses_a_url_without_a_hostname_before_any_request(
    runner, fake_geolens, mock_keyring, option, json_mode, prior_login, instance_url
):
    before = _prepare_profile(prior_login, mock_keyring)
    fake_geolens.routes[ME] = USER
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        json_mode=json_mode,
        instance_url=instance_url,
    )

    assert fake_geolens.seen == [], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output
    assert "must include a host name" in result.output
    assert _stored_state(mock_keyring) == before
    stored_form = _config.normalize_instance_url(instance_url)
    for hidden in (instance_url, stored_form, secret):
        assert hidden not in result.output
    if json_mode:
        _assert_only_a_json_error(result.output, "must include a host name")


@credential
def test_without_verify_a_url_without_a_hostname_is_stored_as_given(
    runner, fake_geolens, mock_keyring, monkeypatch, option
):
    instance_url = HOSTLESS_URLS["port-and-path"]
    secret = secrets.token_urlsafe(24)
    kind, stored_line = OPTIONS[option]

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        instance_url=instance_url,
        verify=False,
    )

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == 0, result.output
    assert f"{stored_line} {instance_url}" in result.output
    assert (
        _config.config_path().read_text() == f'[default]\ninstance = "{instance_url}"\n'
    )
    monkeypatch.delenv("GEOLENS_TOKEN")
    active = _auth.resolve_active_credential(instance_url)
    assert (active.kind, active.value) == (kind, secret)


# {u} and {p} stand for random values, {eu} and {ep} for the same values
# percent-encoded.
USERINFO_URLS = {
    "user-and-password": "https://{u}:{p}@geolens.example.org/api",
    "http": "http://{u}:{p}@geolens.example.org/api",
    "user-only": "https://{u}@geolens.example.org/api",
    "empty-password": "https://{u}:@geolens.example.org/api",
    "password-only": "https://:{p}@geolens.example.org/api",
    "percent-encoded": "https://{eu}:{ep}@geolens.example.org/api",
    "blank-user": "https://%20@geolens.example.org/api",
    "encoded-at-sign": "https://{u}%40x:{p}@geolens.example.org/api",
    "two-at-signs": "https://{u}@b:{p}@geolens.example.org/api",
    "accented-user": "https://{u}\u00e9@geolens.example.org/api",
    "ipv6-host": "https://{u}:{p}@[::1]:80/api",
}
# URLs login cannot use at all, even without the username and password.
INVALID_USERINFO_URLS = {
    "upper-case-scheme": "HTTPS://{u}:{p}@geolens.example.org/api",
    "no-scheme": "{u}:{p}@geolens.example.org",
    "ftp": "ftp://{u}:{p}@geolens.example.org",
    "invalid-host": "https://{u}:{p}@geolens\u2100x.example.org",
}


def _fill_userinfo(template):
    """The URL with random userinfo, and the parts of it no output may repeat."""
    user, password = secrets.token_hex(6), secrets.token_urlsafe(12)
    encoded_user, encoded_password = (
        "".join(f"%{byte:02x}" for byte in text.encode()) for text in (user, password)
    )
    url = template.format(u=user, p=password, eu=encoded_user, ep=encoded_password)
    host = url.rpartition("@")[2].removesuffix("/api")
    return url, (url, host, user, password, encoded_user, encoded_password)


@credential
@source
@output_mode
@profile
@pytest.mark.parametrize(
    "template", list(USERINFO_URLS.values()), ids=list(USERINFO_URLS)
)
def test_verify_refuses_a_url_with_a_username_or_password_before_any_request(
    runner,
    fake_geolens,
    mock_keyring,
    option,
    from_stdin,
    json_mode,
    prior_login,
    template,
):
    # The server would accept the URL's credentials, whatever the supplied secret is.
    before = _prepare_profile(prior_login, mock_keyring)
    fake_geolens.routes[ME] = USER
    instance_url, url_parts = _fill_userinfo(template)
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=from_stdin,
        json_mode=json_mode,
        instance_url=instance_url,
    )

    assert fake_geolens.seen == [], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output
    assert "username or password" in result.output
    assert _stored_state(mock_keyring) == before
    for hidden in (*url_parts, secret):
        assert hidden not in result.output
    if json_mode:
        _assert_only_a_json_error(result.output, "username or password")


@credential
@output_mode
@pytest.mark.parametrize("empty", [False, True], ids=["secret", "empty-secret"])
@pytest.mark.parametrize(
    "template",
    list(INVALID_USERINFO_URLS.values()),
    ids=list(INVALID_USERINFO_URLS),
)
def test_verify_refuses_an_invalid_url_without_echoing_it(
    runner, fake_geolens, mock_keyring, option, json_mode, empty, template
):
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    fake_geolens.routes[ME] = USER
    instance_url, url_parts = _fill_userinfo(template)
    secret = "" if empty else secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        json_mode=json_mode,
        instance_url=instance_url,
    )

    assert fake_geolens.seen == [], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output
    assert _stored_state(mock_keyring) == before
    for hidden in filter(None, (*url_parts, secret)):
        assert hidden not in result.output
    assert "must be a valid http or https URL" in result.output
    if json_mode:
        _assert_only_a_json_error(result.output)


# URLs urlsplit can parse but the HTTP client cannot use.
UNUSABLE_URLS = {
    "ipv4": "https://192.168.1.256/api",
    "tab": "https://geolens\t.example.org/api",
    "zero-width-space": "https://geolens\u200b.example.org/api",
    "ellipsis": "https://geolens\u2026example.org/api",
    "long-label": f"https://{'a' * 64}\u00e9.example.org/api",
}


@credential
@output_mode
@pytest.mark.parametrize(
    "instance_url", list(UNUSABLE_URLS.values()), ids=list(UNUSABLE_URLS)
)
def test_verify_refuses_a_url_the_http_client_cannot_use(
    runner, fake_geolens, mock_keyring, option, json_mode, instance_url
):
    _seed_existing_login(mock_keyring)
    before = _stored_state(mock_keyring)
    fake_geolens.routes[ME] = USER
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        json_mode=json_mode,
        instance_url=instance_url,
    )

    assert fake_geolens.seen == [], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output
    assert _stored_state(mock_keyring) == before
    if json_mode:
        _assert_only_a_json_error(result.output)
    # JSON escapes some of these characters, so look in the decoded message.
    message = json.loads(result.output)["error"] if json_mode else result.output
    assert "instance URL" in message
    assert "proxy" not in message.lower()
    assert instance_url.split("/")[2] not in message
    assert secret not in message


PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
# id: (variable, value, the part of the value no output may repeat)
UNUSABLE_PROXIES = {
    "no-proxy-ipv6-range": ("NO_PROXY", "fd00::/8", "fd00"),
    "https-unknown-scheme": (
        "HTTPS_PROXY",
        "foo://proxy.example.test:1",
        "proxy.example.test",
    ),
    "http-socks-scheme": (
        "HTTP_PROXY",
        "socks://proxy.example.test:1080",
        "proxy.example.test",
    ),
    "all-unknown-scheme": (
        "ALL_PROXY",
        "foo://proxy.example.test:1",
        "proxy.example.test",
    ),
}


@credential
@output_mode
@profile
@pytest.mark.parametrize(
    ("variable", "value", "hidden"),
    list(UNUSABLE_PROXIES.values()),
    ids=list(UNUSABLE_PROXIES),
)
def test_verify_refuses_a_proxy_variable_the_http_client_cannot_use(
    runner,
    fake_geolens,
    mock_keyring,
    monkeypatch,
    option,
    json_mode,
    prior_login,
    variable,
    value,
    hidden,
):
    before = _prepare_profile(prior_login, mock_keyring)
    fake_geolens.routes[ME] = USER
    # httpx reads the proxy variables only when it is given no transport.
    mounts = {"all://": httpx.MockTransport(fake_geolens.handle)}
    monkeypatch.setattr(
        geolens,
        "GeolensClient",
        functools.partial(geolens.GeolensClient, httpx_args={"mounts": mounts}),
    )
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv(variable, value)
    secret = secrets.token_urlsafe(24)

    result = _login(runner, option, secret, from_stdin=False, json_mode=json_mode)

    assert fake_geolens.seen == [], result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output
    assert _stored_state(mock_keyring) == before
    assert variable in result.output
    assert "SSL_CERT" not in result.output
    assert hidden not in result.output
    assert secret not in result.output
    if json_mode:
        _assert_only_a_json_error(result.output)


@pytest.mark.parametrize("name", ["ftp", "no-scheme"])
@pytest.mark.parametrize(
    "options",
    [["--token", "{s}"], ["--api-key", "{s}"], ["--verify"]],
    ids=["token", "api-key", "password-login-with-verify"],
)
def test_a_login_that_checks_no_supplied_credential_does_not_echo_the_invalid_url(
    runner, fake_geolens, mock_keyring, options, name
):
    instance_url, url_parts = _fill_userinfo(INVALID_USERINFO_URLS[name])
    secret = secrets.token_urlsafe(24)
    args = ["--json", "login", instance_url]
    args += [option.replace("{s}", secret) for option in options]

    result = runner.invoke(app, args)

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == 2, result.output
    _assert_only_a_json_error(result.output, "must be a valid http or https URL")
    assert _stored_state(mock_keyring) == (None, None, {})
    for hidden in (*url_parts, secret):
        assert hidden not in result.output


@credential
@pytest.mark.parametrize("userinfo", ["", ":"], ids=["empty", "colon-only"])
def test_verify_checks_the_supplied_credential_at_a_url_with_empty_userinfo(
    runner, fake_geolens, mock_keyring, monkeypatch, option, userinfo
):
    # Such a URL holds no credential the HTTP client could send instead.
    instance_url = f"https://{userinfo}@geolens.example.org/api"
    fake_geolens.routes[ME] = USER
    secret = secrets.token_urlsafe(24)
    kind, stored_line = OPTIONS[option]

    result = _login(runner, option, secret, from_stdin=False, instance_url=instance_url)

    assert result.exit_code == 0, result.output
    assert _request_paths(fake_geolens) == [ME_PATH], result.output
    me = fake_geolens.seen[0]
    if kind == "bearer":
        assert me.headers.get("authorization") == f"Bearer {secret}"
        assert "x-api-key" not in me.headers
    else:
        assert me.headers.get("x-api-key") == secret
        assert "authorization" not in me.headers
    assert stored_line in result.output
    monkeypatch.delenv("GEOLENS_TOKEN")
    active = _auth.resolve_active_credential(instance_url)
    assert (active.kind, active.value) == (kind, secret)


@credential
def test_without_verify_a_url_with_a_username_and_password_is_refused(
    runner, fake_geolens, mock_keyring, option
):
    instance_url, url_parts = _fill_userinfo("https://{u}:{p}@geolens.example.org/api")
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        instance_url=instance_url,
        verify=False,
    )

    assert fake_geolens.seen == [], result.output
    assert result.exit_code == 2, result.output
    assert "username or password" in result.output
    assert _stored_state(mock_keyring) == (None, None, {})
    for hidden in (*url_parts, secret):
        assert hidden not in result.output


@credential
@output_mode
def test_a_reply_from_something_else_does_not_echo_the_url(
    runner, fake_geolens, mock_keyring, option, json_mode
):
    # A URL's path can hold a credential, so the error must not repeat the URL.
    path_secret = secrets.token_urlsafe(12)
    instance_url = f"https://geolens.example.org/{path_secret}/api"
    reply = FOREIGN_REPLIES["json-200-other-shape"]
    fake_geolens.routes[f"GET /{path_secret}/api/auth/me/"] = reply
    secret = secrets.token_urlsafe(24)

    result = _login(
        runner,
        option,
        secret,
        from_stdin=False,
        json_mode=json_mode,
        instance_url=instance_url,
    )

    assert result.exit_code == 4, result.output
    assert len(fake_geolens.seen) == 1, result.output
    assert path_secret not in result.output
    assert "geolens.example.org" not in result.output
    assert secret not in result.output
