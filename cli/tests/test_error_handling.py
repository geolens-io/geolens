# SPDX-License-Identifier: Apache-2.0
"""Consistent CLI error handling: SDK failures, empty secrets, bad config."""

from __future__ import annotations

import json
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
