# SPDX-License-Identifier: Apache-2.0
"""Credentials that cannot be sent as an ASCII HTTP header are refused."""

from __future__ import annotations

import json

import pytest

from geolens_cli import auth as _auth
from geolens_cli import config as _config
from geolens_cli._sdk_helpers import EXIT_USAGE
from geolens_cli.main import AppState, app
from geolens_cli.output import Formatter

INSTANCE = "https://geolens.example.org/api"
BAD_BEARER = "abcdefghij\u00e9"
BAD_API_KEY = "key-\u00e9-tail"


@pytest.fixture(autouse=True)
def _clean_geolens_env(monkeypatch) -> None:
    monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
    monkeypatch.delenv("GEOLENS_TOKEN", raising=False)


def _seed_stored(kind: str, value: str, *, no_keyring: bool) -> None:
    _config.write_default_instance(INSTANCE, "probe@example.org")
    _auth.replace_credentials(INSTANCE, kind, value, no_keyring=no_keyring)


def _fail_make_client(*_args, **_kwargs):
    raise AssertionError("make_client must not run for a rejected credential")


def _assert_no_secret_or_traceback(output: str, value: str) -> None:
    assert value not in output
    assert "\\u00e9" not in output
    assert "Traceback" not in output


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize(
    "kind,no_keyring,value,expected_phrase",
    [
        ("bearer", True, BAD_BEARER, "stored bearer token"),
        ("bearer", False, BAD_BEARER, "stored bearer token"),
        ("api_key", True, BAD_API_KEY, "stored API key"),
        ("api_key", False, BAD_API_KEY, "stored API key"),
    ],
)
def test_stored_non_ascii_credential_is_refused_before_any_request(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
    kind,
    no_keyring,
    value,
    expected_phrase,
) -> None:
    _seed_stored(kind, value, no_keyring=no_keyring)
    config_path = _config.config_path()
    credentials_path = _config.credentials_path()
    config_before = config_path.read_bytes()
    credentials_before = (
        credentials_path.read_bytes() if credentials_path.exists() else None
    )
    keyring_before = dict(mock_keyring)
    monkeypatch.setattr("geolens_cli.main.make_client", _fail_make_client)

    args = ["--json", "whoami"] if json_mode else ["whoami"]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_USAGE, result.output
    assert expected_phrase in result.output
    assert "geolens login" in result.output
    _assert_no_secret_or_traceback(result.output, value)
    if json_mode:
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert expected_phrase in payload["error"]
    assert config_path.read_bytes() == config_before
    assert (
        credentials_path.read_bytes() if credentials_path.exists() else None
    ) == credentials_before
    assert mock_keyring == keyring_before


@pytest.mark.parametrize("json_mode", [False, True])
def test_non_ascii_env_token_is_refused_and_names_the_variable(
    runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode
) -> None:
    _seed_stored("bearer", "ascii-stored-token", no_keyring=True)
    monkeypatch.setenv("GEOLENS_TOKEN", BAD_BEARER)
    monkeypatch.setattr("geolens_cli.main.make_client", _fail_make_client)

    args = ["--json", "whoami"] if json_mode else ["whoami"]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_USAGE, result.output
    assert "GEOLENS_TOKEN" in result.output
    assert "ASCII" in result.output
    _assert_no_secret_or_traceback(result.output, BAD_BEARER)
    if json_mode:
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert "GEOLENS_TOKEN" in payload["error"]


def test_valid_ascii_stored_credential_still_builds_a_client(
    tmp_xdg_home, mock_keyring
) -> None:
    _config.write_default_instance(INSTANCE, None)
    _auth.replace_credentials(INSTANCE, "bearer", "plain-ascii-token", no_keyring=True)
    state = AppState(
        output=Formatter(json_mode=False, quiet=True, verbose=False),
        config=_config.load_config(),
    )

    sdk = state.sdk()

    assert sdk.credential_kind == "bearer"
    assert sdk.client.token == "plain-ascii-token"


def test_ascii_env_token_keeps_its_precedence(
    tmp_xdg_home, mock_keyring, monkeypatch
) -> None:
    _config.write_default_instance(INSTANCE, None)
    _auth.replace_credentials(INSTANCE, "bearer", "stored-ascii", no_keyring=True)
    monkeypatch.setenv("GEOLENS_TOKEN", "env-ascii-token")
    state = AppState(
        output=Formatter(json_mode=False, quiet=True, verbose=False),
        config=_config.load_config(),
    )

    sdk = state.sdk()

    assert sdk.credential_kind == "bearer"
    assert sdk.credential_provenance == "env"
    assert sdk.client.token == "env-ascii-token"


def test_logout_still_clears_a_stored_non_ascii_profile(
    runner, tmp_xdg_home, mock_keyring
) -> None:
    _seed_stored("bearer", BAD_BEARER, no_keyring=False)

    result = runner.invoke(app, ["logout"])

    assert result.exit_code == 0, result.output
    _assert_no_secret_or_traceback(result.output, BAD_BEARER)
    assert mock_keyring == {}
