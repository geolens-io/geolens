# SPDX-License-Identifier: Apache-2.0
"""Consistent CLI error handling: SDK failures, empty secrets, bad config."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from types import SimpleNamespace

import httpx
import pytest
import typer

from geolens_cli._sdk_helpers import (
    EXIT_NETWORK,
    EXIT_USAGE,
    call_sdk,
    reset_error_output,
    set_error_output,
    unwrap,
)
from geolens_cli.config import ConfigFileCorrupt, config_path, load_config
from geolens_cli.main import app
from geolens_cli.output import Formatter


@pytest.fixture
def json_output():
    token = set_error_output(
        Formatter(json_mode=True, mask=lambda text: text.replace("s3cr3t", "*"))
    )
    yield
    reset_error_output(token)


@pytest.mark.parametrize(
    "error",
    [
        httpx.DecodingError("corrupt gzip body"),
        httpx.TooManyRedirects("redirect loop"),
        httpx.ProxyError("proxy refused"),
        httpx.UnsupportedProtocol("unsupported scheme"),
    ],
)
def test_call_sdk_maps_every_transport_failure_to_exit_network(error, capsys):
    def fail(**_kwargs):
        raise error

    with pytest.raises(typer.Exit) as excinfo:
        call_sdk(fail)
    assert excinfo.value.exit_code == EXIT_NETWORK
    assert f"Network error: {type(error).__name__}" in capsys.readouterr().err


def test_call_sdk_error_is_a_json_object_in_json_mode(json_output, capsys):
    def fail(**_kwargs):
        raise httpx.DecodingError("corrupt gzip body")

    with pytest.raises(typer.Exit):
        call_sdk(fail)
    payload = json.loads(capsys.readouterr().err)
    assert payload == {"ok": False, "error": "Network error: DecodingError"}


def test_unwrap_error_is_masked_json_in_json_mode(json_output, capsys):
    from geolens.models.problem_detail import ProblemDetail

    resp = SimpleNamespace(
        status_code=HTTPStatus(403),
        parsed=ProblemDetail(
            title="Forbidden", status=403, detail="token s3cr3t rejected"
        ),
    )
    with pytest.raises(typer.Exit):
        unwrap(resp)
    payload = json.loads(capsys.readouterr().err)
    assert payload == {"ok": False, "error": "Permission denied: token * rejected"}


@pytest.mark.parametrize(
    "args,input_text",
    [
        (["login", "https://x.example.com", "--token", "-"], ""),
        (["login", "https://x.example.com", "--token", "-"], "\n"),
        (["login", "https://x.example.com", "--api-key", "-"], ""),
        (["login", "https://x.example.com", "--token", ""], None),
        (["login", "https://x.example.com", "--api-key", "  "], None),
    ],
)
def test_login_rejects_an_empty_secret_instead_of_prompting(
    runner, tmp_xdg_home, mock_keyring, args, input_text
):
    result = runner.invoke(app, args, input=input_text)
    assert result.exit_code == EXIT_USAGE, result.output
    assert "must not be empty" in result.output
    assert "Username" not in result.output
    assert mock_keyring == {}


def test_corrupt_config_toml_surfaces_the_parse_error(tmp_xdg_home):
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text("[default\ninstance = ")
    with pytest.raises(ConfigFileCorrupt) as excinfo:
        load_config()
    assert excinfo.value.path == path
    assert excinfo.value.detail


def test_corrupt_config_toml_is_reported_by_the_cli(runner, tmp_xdg_home, mock_keyring):
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text("not = [valid")
    result = runner.invoke(app, ["--json", "whoami"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "is corrupt" in payload["error"]
    assert str(path) in payload["error"]
    assert "No instance configured" not in result.output


def _write_corrupt_config() -> tuple:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not = [valid")
    return path, path.read_bytes()


@pytest.mark.parametrize("override", ["flag", "env"])
def test_logout_override_works_with_a_corrupt_config(
    runner, tmp_xdg_home, mock_keyring, monkeypatch, override
):
    # A malformed config.toml must not block logging out of an instance
    # named by --instance or GEOLENS_INSTANCE: the stored default is
    # never needed, the server session is still revoked, the selected
    # credential is cleared and the file is left exactly as it was.
    monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
    monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
    instance = "https://prod.example.com/api"
    result = runner.invoke(app, ["login", instance, "--token", "tok-prod"])
    assert result.exit_code == 0, result.output
    assert mock_keyring.get(("geolens", instance)) == "tok-prod"

    path, before = _write_corrupt_config()
    calls = []

    class _Resp:
        status_code = 204

    monkeypatch.setattr(
        "geolens.api.auth.logout_current_session_auth_logout_session_post"
        ".sync_detailed",
        lambda **kw: calls.append(kw) or _Resp(),
    )
    if override == "flag":
        result = runner.invoke(app, ["--instance", instance, "logout"])
    else:
        result = runner.invoke(app, ["logout"], env={"GEOLENS_INSTANCE": instance})
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert mock_keyring.get(("geolens", instance)) is None
    assert path.read_bytes() == before


def test_offline_schema_works_with_a_corrupt_config(
    runner, tmp_xdg_home, mock_keyring
):
    path, before = _write_corrupt_config()
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0, result.output
    assert "$defs" in json.loads(result.output)
    assert path.read_bytes() == before


def test_login_refuses_to_overwrite_a_corrupt_config(
    runner, tmp_xdg_home, mock_keyring
):
    path, before = _write_corrupt_config()
    result = runner.invoke(
        app, ["login", "https://prod.example.com/api", "--token", "tok"]
    )
    assert result.exit_code == 1, result.output
    assert "is corrupt" in result.output
    assert mock_keyring == {}
    assert path.read_bytes() == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes only")
def test_an_unreadable_config_is_reported_as_unreadable(
    runner, tmp_xdg_home, mock_keyring
):
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text("[default]\ninstance = 'https://x.example/api'\n")
    path.chmod(0)
    try:
        result = runner.invoke(app, ["--json", "whoami"])
    finally:
        path.chmod(0o600)
    assert result.exit_code == 1, result.output
    error = json.loads(result.stderr)["error"]
    assert "could not be read" in error
    assert "corrupt" not in error
    assert error.count(str(path)) == 1


@pytest.mark.parametrize(
    "text",
    ['default = "x"\n', "[default]\ninstance = 5\n"],
    ids=["default-not-a-table", "instance-not-a-string"],
)
def test_a_wrong_type_config_is_reported_by_the_cli(
    runner, tmp_xdg_home, mock_keyring, text
):
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text(text)
    result = runner.invoke(app, ["--json", "whoami"])
    assert result.exit_code == 1, result.output
    error = json.loads(result.stderr)["error"]
    assert "is corrupt" in error and str(path) in error
