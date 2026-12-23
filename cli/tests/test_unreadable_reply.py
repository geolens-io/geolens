# SPDX-License-Identifier: Apache-2.0
"""Unreadable server replies become exit 4 errors, not tracebacks.

The generated SDK parses every documented status before the CLI can see it,
so these tests use a MockTransport with the real parser instead of mocking
the SDK function.
"""

from __future__ import annotations

import functools
import json

import httpx
import pytest
import typer

import geolens
from geolens_cli._sdk_helpers import (
    EXIT_AUTH,
    EXIT_NETWORK,
    EXIT_SERVER,
    call_sdk,
)
from geolens_cli.main import app

INSTANCE = "https://geolens.example.org/api"
HTML_MARKER = "wrong-host-marker"
JSON_MARKER = "wrong-service-marker"


class Reply:
    def __init__(self, response: httpx.Response, marker: str) -> None:
        self.response = response
        self.marker = marker


def _html(status: int) -> Reply:
    return Reply(
        httpx.Response(
            status,
            text=f"<html><body>{HTML_MARKER}</body></html>",
            headers={"content-type": "text/html"},
        ),
        HTML_MARKER,
    )


def _json(status: int, body: object) -> Reply:
    return Reply(httpx.Response(status, json=body), JSON_MARKER)


UNREADABLE_REPLIES = [
    pytest.param(_html(404), id="html-404"),
    pytest.param(_html(200), id="html-200"),
    pytest.param(_html(401), id="html-401"),
    pytest.param(_json(404, {"detail": JSON_MARKER}), id="json-404-wrong-shape"),
    pytest.param(_json(403, {"detail": JSON_MARKER}), id="json-403-wrong-shape"),
    pytest.param(_json(401, {"message": JSON_MARKER}), id="json-401-wrong-shape"),
    pytest.param(_json(200, {"ok": True}), id="json-200-empty-object"),
    pytest.param(_json(200, {"id": 42}), id="json-200-numeric-id"),
    pytest.param(_json(200, JSON_MARKER), id="json-200-scalar"),
]


def _patch_sdk(monkeypatch, reply: httpx.Response, *, env_token: str | None):
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return reply

    monkeypatch.setenv("GEOLENS_INSTANCE", INSTANCE)
    if env_token is None:
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GEOLENS_TOKEN", env_token)
    monkeypatch.setattr(
        geolens,
        "GeolensClient",
        functools.partial(
            geolens.GeolensClient,
            httpx_args={"transport": httpx.MockTransport(handle)},
        ),
    )
    return seen


@pytest.mark.parametrize("reply", UNREADABLE_REPLIES)
def test_whoami_reports_an_unreadable_reply_without_the_raw_body(
    runner, tmp_xdg_home, monkeypatch, reply
):
    _patch_sdk(monkeypatch, reply.response, env_token="test-token")

    result = runner.invoke(app, ["--instance", INSTANCE, "whoami"])

    assert result.exit_code == EXIT_NETWORK, result.output
    assert "Server response could not be read" in result.output
    assert "Traceback" not in result.output
    assert reply.marker not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(_html(404), id="html-404"),
        pytest.param(_json(200, {"ok": True}), id="json-200-empty-object"),
    ],
)
def test_unreadable_reply_is_a_json_error_in_json_mode(
    runner, tmp_xdg_home, monkeypatch, reply
):
    _patch_sdk(monkeypatch, reply.response, env_token="test-token")

    result = runner.invoke(app, ["--json", "--instance", INSTANCE, "whoami"])

    assert result.exit_code == EXIT_NETWORK, result.output
    assert json.loads(result.stderr) == {
        "ok": False,
        "error": "Server response could not be read",
    }
    assert reply.marker not in result.output
    assert "Traceback" not in result.output


def test_stored_bearer_401_html_reply_never_reaches_refresh(
    runner, tmp_xdg_home, mock_keyring, monkeypatch
):
    login = runner.invoke(app, ["login", INSTANCE, "--token", "stored-token"])
    assert login.exit_code == 0, login.output
    _patch_sdk(
        monkeypatch,
        httpx.Response(
            401,
            text=f"<html><body>{HTML_MARKER}</body></html>",
            headers={"content-type": "text/html"},
        ),
        env_token=None,
    )

    refresh_calls = []

    def spy(instance):
        refresh_calls.append(instance)
        return None

    monkeypatch.setattr("geolens_cli.auth.try_refresh", spy)

    result = runner.invoke(app, ["whoami"])

    assert result.exit_code == EXIT_NETWORK, result.output
    assert "Server response could not be read" in result.output
    assert HTML_MARKER not in result.output
    assert refresh_calls == []


def test_whoami_still_reports_a_well_formed_503_as_exit_server(
    runner, tmp_xdg_home, monkeypatch
):
    _patch_sdk(
        monkeypatch,
        httpx.Response(
            503,
            json={
                "title": "Service Unavailable",
                "status": 503,
                "detail": "maintenance window",
            },
        ),
        env_token="test-token",
    )

    result = runner.invoke(app, ["--instance", INSTANCE, "whoami"])

    assert result.exit_code == EXIT_SERVER, result.output
    assert "Server error (503)" in result.output
    assert "maintenance window" in result.output


def test_whoami_still_reports_403_as_exit_auth(runner, tmp_xdg_home, monkeypatch):
    _patch_sdk(
        monkeypatch,
        httpx.Response(
            403,
            json={"title": "Forbidden", "status": 403, "detail": "not allowed"},
        ),
        env_token="test-token",
    )

    result = runner.invoke(app, ["--instance", INSTANCE, "whoami"])

    assert result.exit_code == EXIT_AUTH, result.output
    assert "Permission denied" in result.output


@pytest.mark.parametrize(
    "error",
    [
        TypeError("bad request value"),
        ValueError("bad request value"),
        KeyError("missing request key"),
        AttributeError("bad request attribute"),
    ],
)
def test_call_sdk_propagates_request_side_errors(error):
    def broken(**_kwargs):
        raise error

    with pytest.raises(type(error)):
        call_sdk(broken)


def test_call_sdk_leaves_unexpected_errors_and_exits_alone():
    class ProgrammingError(RuntimeError):
        pass

    def broken(**_kwargs):
        raise ProgrammingError("bug outside response parsing")

    with pytest.raises(ProgrammingError, match="bug outside response parsing"):
        call_sdk(broken)

    def exits(**_kwargs):
        raise typer.Exit(7)

    with pytest.raises(typer.Exit) as excinfo:
        call_sdk(exits)
    assert excinfo.value.exit_code == 7
