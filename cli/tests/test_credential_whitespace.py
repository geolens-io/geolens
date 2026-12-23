# SPDX-License-Identifier: Apache-2.0
"""Credentials with surrounding whitespace or non-ASCII characters."""

from __future__ import annotations

import json

import pytest

from geolens_cli import auth as _auth
from geolens_cli import config as _config
from geolens_cli._sdk_helpers import EXIT_USAGE
from geolens_cli.main import AppState, app
from geolens_cli.output import Formatter

INSTANCE = "https://geolens.example.org/api"
BAD_VALUES = [
    ("trailing_space", "abc.def.ghi ", "whitespace", "abc.def.ghi"),
    ("leading_space", " abc.def.ghi", "whitespace", "abc.def.ghi"),
    ("non_ascii", "abc.def.ghi\u00e9", "ASCII", "abc.def.ghi"),
]


@pytest.fixture(autouse=True)
def _clean_geolens_env(monkeypatch):
    for name in ("GEOLENS_INSTANCE", "GEOLENS_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def _seed_login(
    value: str = "previous-token", kind: str = "bearer", *, no_keyring: bool = True
):
    _config.write_default_instance(INSTANCE, "probe@example.org")
    _auth.replace_credentials(INSTANCE, kind, value, no_keyring=no_keyring)


def _snapshot(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _fail_make_client(*_args, **_kwargs):
    raise AssertionError("make_client must not be called")


def _assert_error_output(result, json_mode, *, phrases, forbidden):
    assert result.exit_code == EXIT_USAGE, result.output
    if json_mode:
        payload = json.loads(result.output)
        assert payload["ok"] is False
        message = payload["error"]
    else:
        message = result.output
        assert "Error:" in message
    for phrase in phrases:
        assert phrase in message
    for bad in forbidden:
        assert bad.lower() not in result.output.lower()
    assert "Traceback" not in result.output


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("option", ["--token", "--api-key"])
@pytest.mark.parametrize("bad_name,bad_value,keyword,base", BAD_VALUES)
def test_login_rejects_unusable_supplied_credential(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
    option,
    bad_name,
    bad_value,
    keyword,
    base,
):
    _seed_login()
    before = _snapshot(tmp_xdg_home)
    monkeypatch.setattr("geolens_cli.main.make_client", _fail_make_client)

    args = (["--json"] if json_mode else []) + [
        "login",
        INSTANCE,
        option,
        bad_value,
    ]
    result = runner.invoke(app, args)

    _assert_error_output(
        result,
        json_mode,
        phrases=(option, keyword),
        forbidden=(base, "\\u00e9", "LocalProtocolError"),
    )
    assert _snapshot(tmp_xdg_home) == before
    assert mock_keyring == {}


@pytest.mark.parametrize("json_mode", [False, True])
def test_login_rejects_stdin_token_with_trailing_space(
    runner, tmp_xdg_home, mock_keyring, json_mode
):
    args = (["--json"] if json_mode else []) + [
        "login",
        INSTANCE,
        "--token",
        "-",
        "--no-keyring",
    ]
    result = runner.invoke(app, args, input="abc.def.ghi \n")

    _assert_error_output(
        result,
        json_mode,
        phrases=("--token", "whitespace"),
        forbidden=("abc.def.ghi", "\\u00e9", "Traceback"),
    )
    assert not list(tmp_xdg_home.rglob("*.toml"))
    assert mock_keyring == {}


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("bad_name,bad_value,keyword,base", BAD_VALUES)
@pytest.mark.parametrize(
    "kind,store_kind",
    [("bearer", "bearer"), ("api_key", "api_key"), ("env", "bearer")],
)
def test_stored_or_env_credential_is_rejected_before_any_request(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
    kind,
    store_kind,
    bad_name,
    bad_value,
    keyword,
    base,
):
    if kind == "env":
        _seed_login("valid-ascii-token", store_kind)
        monkeypatch.setenv("GEOLENS_TOKEN", bad_value)
        expected_phrase = "GEOLENS_TOKEN"
    else:
        _seed_login(bad_value, store_kind)
        expected_phrase = (
            "stored API key" if kind == "api_key" else "stored bearer token"
        )
    before = _snapshot(tmp_xdg_home)
    monkeypatch.setattr("geolens_cli.main.make_client", _fail_make_client)

    args = ["--json", "whoami"] if json_mode else ["whoami"]
    result = runner.invoke(app, args)

    phrases = (expected_phrase, keyword)
    if kind != "env":
        phrases += ("geolens login",)
    _assert_error_output(
        result,
        json_mode,
        phrases=phrases,
        forbidden=(base, "\\u00e9", "LocalProtocolError"),
    )
    assert _snapshot(tmp_xdg_home) == before
    assert mock_keyring == {}


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize(
    "kind,field,label",
    [
        ("bearer", "bearer_token", "stored bearer token"),
        ("api_key", "api_key", "stored API key"),
    ],
)
def test_saved_integer_is_rejected_before_client_setup(
    runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode, kind, field, label
):
    _config.write_default_instance(INSTANCE, None)
    number = "23719"
    _config.credentials_path().write_text(
        f'["{INSTANCE}"]\nactive_kind = "{kind}"\n{field} = {number}\n',
        encoding="utf-8",
    )
    before = _snapshot(tmp_xdg_home)
    monkeypatch.setattr("geolens_cli.main.make_client", _fail_make_client)

    args = ["--json", "whoami"] if json_mode else ["whoami"]
    result = runner.invoke(app, args)

    _assert_error_output(
        result,
        json_mode,
        phrases=(label, "must be a string", "geolens login"),
        forbidden=(number, "AttributeError"),
    )
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1
    assert _snapshot(tmp_xdg_home) == before
    assert mock_keyring == {}


def test_login_accepts_a_valid_ascii_credential(
    runner, tmp_xdg_home, mock_keyring, monkeypatch
):
    monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
    result = runner.invoke(
        app, ["login", INSTANCE, "--token", "abc.def.ghi", "--no-keyring"]
    )
    assert result.exit_code == 0, result.output
    assert "Stored bearer token" in result.output
    assert _auth.resolve_active_credential(INSTANCE).value == "abc.def.ghi"


def test_ascii_stored_credential_still_builds_a_client(tmp_xdg_home, mock_keyring):
    _seed_login("plain-ascii-token", "bearer")
    state = AppState(
        output=Formatter(json_mode=False, quiet=True, verbose=False),
        config=_config.load_config(),
    )
    sdk = state.sdk()
    assert sdk.credential_kind == "bearer"
    assert _auth.resolve_active_credential(INSTANCE).value == "plain-ascii-token"


def test_logout_still_clears_an_affected_profile_locally(
    runner, tmp_xdg_home, mock_keyring, monkeypatch
):
    _seed_login("affected-token ", "bearer", no_keyring=False)
    calls = []

    def record_make_client(*args, **kwargs):
        calls.append((args, kwargs))
        return _fail_make_client(*args, **kwargs)

    monkeypatch.setattr("geolens_cli._sdk_helpers.make_client", record_make_client)

    result = runner.invoke(app, ["logout"])

    assert result.exit_code == 0, result.output
    assert "Logged out" in result.output
    assert "affected-token" not in result.output
    assert "Traceback" not in result.output
    assert calls
    assert mock_keyring == {}
    assert not _config.config_path().exists()
