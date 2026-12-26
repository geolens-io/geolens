# SPDX-License-Identifier: Apache-2.0
"""A connection that fails at a proxy names the proxy, never its login."""

from __future__ import annotations

import httpx
import pytest

from geolens_cli._sdk_helpers import network_error_text
from geolens_cli.main import app
from tests.test_publish_unit import _seed_login

_INSTANCE = "https://x.example.com/api"


@pytest.fixture
def proxy_env(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    return monkeypatch


def test_a_dead_proxy_is_named_without_its_login(
    runner, tmp_xdg_home, mock_keyring, proxy_env
):
    # Port 9 on the loopback address: nothing listens there.
    proxy_env.setenv("HTTPS_PROXY", "http://someone:hunter2pw@127.0.0.1:9")
    _seed_login(_INSTANCE, mock_keyring)
    result = runner.invoke(app, ["whoami"])
    assert result.exit_code == 4
    assert "proxy 127.0.0.1:9" in result.output
    assert "someone" not in result.output and "hunter2pw" not in result.output


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({}, None),
        ({"HTTPS_PROXY": "proxy.example:3128"}, "proxy.example:3128"),
        ({"ALL_PROXY": "socks5://u:p@[::1]:1080"}, "[::1]:1080"),
        ({"HTTPS_PROXY": "http://p.example:1", "NO_PROXY": "x.example.com"}, None),
        ({"HTTP_PROXY": "http://p.example:1"}, None),
        ({"HTTPS_PROXY": "http://user:12/34@p.example:1"}, None),
        ({"HTTPS_PROXY": "http://user:pa#ss@p.example:1"}, None),
    ],
)
def test_the_proxy_named_is_the_one_the_request_used(proxy_env, env, named):
    for name, value in env.items():
        proxy_env.setenv(name, value)
    if not env:
        proxy_env.setattr("urllib.request.getproxies", dict)
    error = httpx.ConnectError("x", request=httpx.Request("GET", _INSTANCE))
    text = network_error_text(error)
    assert text.startswith("Network error: ConnectError")
    if named:
        assert f"through the proxy {named}. " in text
    else:
        assert text == "Network error: ConnectError"


@pytest.mark.parametrize(
    ("url", "no_proxy"),
    [
        ("https://x.example.com:8443/api", "x.example.com:8443"),
        ("https://x.example.com:8443/api", "x.example.com:9443"),
        ("https://x.example.com:8443/api", "x.example.com"),
        ("https://x.example.com/api", "x.example.com:443"),
        ("https://x.example.com/api", "x.example.com:8443"),
        ("https://127.0.0.1:8443/api", "127.0.0.1"),
        ("https://127.0.0.1:8443/api", "127.0.0.1:8443"),
        ("https://127.0.0.1/api", "127.0.0.1:8443"),
        ("https://[::1]:8443/api", "::1"),
        ("https://[::1]:8443/api", "::1:8443"),
        ("https://[::1:8443]/api", "::1"),
        ("https://[::1:8443]/api", "::1:8443"),
    ],
)
def test_a_port_in_no_proxy_counts_as_it_does_for_the_request(
    proxy_env, url, no_proxy
):
    proxy_env.setenv("HTTPS_PROXY", "http://p.example:1")
    proxy_env.setenv("NO_PROXY", no_proxy)
    dialled = []

    def refuse(address, *args, **kwargs):
        dialled.append(address[0])
        raise ConnectionRefusedError

    proxy_env.setattr("socket.create_connection", refuse)
    with httpx.Client() as client, pytest.raises(httpx.ConnectError) as failed:
        client.get(url)

    assert len(dialled) == 1
    assert ("p.example:1" in network_error_text(failed.value)) == (
        dialled == ["p.example"]
    )


def test_a_refused_api_key_is_named_with_the_right_article(runner, tmp_xdg_home):
    refused = runner.invoke(
        app, ["login", _INSTANCE, "--api-key", "kéy", "--no-keyring"]
    )
    assert "Pass an API key that" in refused.output
