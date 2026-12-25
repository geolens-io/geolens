# SPDX-License-Identifier: Apache-2.0
"""Unusable proxy and CA bundle settings produce a clear exit 2 error."""

from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path

import certifi
import pytest

from geolens_cli import auth as _auth
from geolens_cli import config as _config
from geolens_cli._sdk_helpers import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    EXIT_USAGE,
    ClientConfigurationError,
    make_client,
)
from geolens_cli.main import app

INSTANCE = "https://geolens.example.org/api"
ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "GEOLENS_INSTANCE",
    "GEOLENS_TOKEN",
)


@pytest.fixture(autouse=True)
def _clean_client_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _seed_login(no_keyring: bool = True) -> None:
    _config.write_default_instance(INSTANCE, "probe@example.org")
    _auth.replace_credentials(INSTANCE, "bearer", "ascii-token", no_keyring=no_keyring)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _configure_failure(monkeypatch, tmp_path: Path, scenario: str):
    if scenario == "socks_proxy":
        monkeypatch.setenv("HTTP_PROXY", "socks5://127.0.0.1:1080")
        monkeypatch.setitem(sys.modules, "socksio", None)
        return (
            ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SOCKS"),
            ("127.0.0.1", "socks5", "socksio", "ImportError", "Traceback"),
        )
    if scenario == "invalid_proxy_port":
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.test:notaport")
        return (
            ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "port"),
            (
                "proxy.example.test",
                "notaport",
                "Invalid port",
                "InvalidURL",
                "Traceback",
            ),
        )
    if scenario == "unknown_proxy_scheme":
        monkeypatch.setenv("HTTPS_PROXY", "foo://proxy.example.test:1")
        return (
            ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "not valid"),
            (
                "foo://",
                "proxy.example.test",
                "Unknown scheme",
                "ValueError",
                "Traceback",
            ),
        )
    ca_path = tmp_path / "missing-geolens-ca.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    return (
        ("SSL_CERT_FILE", "SSL_CERT_DIR"),
        (str(ca_path), "No such file", "Errno", "Traceback"),
    )


@pytest.mark.parametrize(
    "scenario",
    ["socks_proxy", "invalid_proxy_port", "unknown_proxy_scheme", "missing_ca"],
)
@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("option", [None, "--token", "--api-key"])
def test_command_reports_unusable_client_environment(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    tmp_path,
    scenario,
    json_mode,
    option,
):
    _seed_login()
    before = _snapshot(tmp_xdg_home)
    phrases, forbidden = _configure_failure(monkeypatch, tmp_path, scenario)

    args = ["--json"] if json_mode else []
    if option is None:
        args.append("whoami")
    else:
        secret = secrets.token_urlsafe(24)
        args += ["login", INSTANCE, option, secret, "--verify"]
        forbidden += (secret,)
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_USAGE, result.output
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1
    other_setting = "PROXY" if scenario == "missing_ca" else "SSL_CERT"
    assert other_setting not in result.output
    if json_mode:
        payload = json.loads(result.output)
        assert payload["ok"] is False
        message = payload["error"]
    else:
        message = result.output
        assert "Error:" in message
    for phrase in phrases:
        assert phrase in message
    lowered = result.output.lower()
    for bad in forbidden:
        assert bad.lower() not in lowered
    assert _snapshot(tmp_xdg_home) == before
    assert mock_keyring == {}


@pytest.mark.parametrize("json_mode", [False, True])
def test_login_reports_unusable_client_environment_before_contacting_server(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
):
    monkeypatch.setenv("HTTP_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setitem(sys.modules, "socksio", None)
    monkeypatch.setattr(
        "geolens_cli.main.getpass.getpass", lambda *_args, **_kwargs: "secret"
    )

    args = (["--json"] if json_mode else []) + ["login", INSTANCE]
    result = runner.invoke(app, args, input="alice\n")

    assert result.exit_code == EXIT_USAGE, result.output
    if json_mode:
        payload = json.loads(result.output.strip().splitlines()[-1])
        assert payload["ok"] is False
        assert "HTTP_PROXY" in payload["error"]
    else:
        assert "HTTP_PROXY" in result.output
    lowered = result.output.lower()
    for bad in ("127.0.0.1", "socks5", "socksio", "traceback"):
        assert bad not in lowered
    assert mock_keyring == {}
    assert not list(tmp_xdg_home.rglob("*.toml"))


def test_interactive_login_with_closed_stdin_reports_one_json_error(
    runner, tmp_xdg_home, monkeypatch
):
    monkeypatch.setenv("HTTP_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setitem(sys.modules, "socksio", None)

    result = runner.invoke(app, ["--json", "login", INSTANCE], input="")

    assert result.exit_code == EXIT_USAGE, result.output
    assert result.stdout == ""
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, result.stderr
    payload = json.loads(lines[0])
    assert payload["ok"] is False
    assert "HTTP_PROXY" in payload["error"]
    assert "traceback" not in result.stderr.lower()
    assert not list(tmp_xdg_home.rglob("*.toml"))


@pytest.mark.parametrize("json_mode", [False, True])
def test_bad_instance_port_is_not_reported_as_a_proxy_problem(
    runner, tmp_xdg_home, monkeypatch, json_mode
):
    monkeypatch.setattr(
        "geolens_cli.main.getpass.getpass", lambda *_args, **_kwargs: "secret"
    )
    bad_instance = "https://geolens.example.org:notaport/api"
    args = (["--json"] if json_mode else []) + ["login", bad_instance]

    result = runner.invoke(app, args, input="alice\n")

    assert result.exit_code == EXIT_USAGE, result.output
    lowered = result.output.lower()
    assert "instance url" in lowered
    assert "port" in lowered
    for bad in ("notaport", "invalid port", "invalidurl", "http_proxy", "traceback"):
        assert bad not in lowered
    assert not list(tmp_xdg_home.rglob("*.toml"))


def test_logout_still_clears_saved_login_when_proxy_setting_is_unusable(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
):
    _seed_login(no_keyring=False)
    monkeypatch.setenv("HTTP_PROXY", "foo://proxy.example.test:1")

    result = runner.invoke(app, ["logout"])

    assert result.exit_code == 0, result.output
    assert "Logged out" in result.output
    lowered = result.output.lower()
    for bad in ("foo://", "proxy.example.test", "traceback"):
        assert bad not in lowered
    assert mock_keyring == {}
    assert not _config.config_path().exists()


def test_working_proxy_and_ca_settings_still_build_a_client(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())

    client = make_client(INSTANCE)

    assert client.client.get_httpx_client().timeout.read == DEFAULT_HTTP_TIMEOUT_SECONDS


def test_make_client_does_not_echo_proxy_url_or_credentials(monkeypatch):
    monkeypatch.setenv(
        "HTTPS_PROXY", "foo://secret-user:secret-pass@proxy.example.test:1"
    )

    with pytest.raises(ClientConfigurationError) as excinfo:
        make_client(INSTANCE)

    message = str(excinfo.value)
    assert "HTTPS_PROXY" in message
    for leaked in (
        "secret-user",
        "secret-pass",
        "proxy.example.test",
        "foo://",
        "Unknown scheme",
    ):
        assert leaked not in message


@pytest.mark.parametrize("json_mode", [False, True])
def test_retry_after_a_token_refresh_reports_unusable_client_environment(
    runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode
):
    """The settings can break between the first request and its retry."""
    from types import SimpleNamespace

    _seed_login()

    def rejected(**_kwargs):
        monkeypatch.setenv("HTTPS_PROXY", "foo://proxy.example.test:1")
        return SimpleNamespace(status_code=401, parsed=None)

    monkeypatch.setattr("geolens.api.auth.me_auth_me_get.sync_detailed", rejected)
    monkeypatch.setattr(_auth, "try_refresh", lambda _instance: "refreshed-token")

    result = runner.invoke(app, [*(["--json"] if json_mode else []), "whoami"])

    assert result.exit_code == EXIT_USAGE, result.output
    assert "The proxy settings are not valid" in result.stderr
    assert "proxy.example.test" not in result.output
    if json_mode:
        assert json.loads(result.stderr)["ok"] is False
