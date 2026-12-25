# SPDX-License-Identifier: Apache-2.0
"""An instance address with credentials or no host is refused, never sent or shown.

The tools run against a local HTTP server, because the ``Authorization`` header
httpx derives from an address is only visible on a real request.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from geolens_mcp import server

SECRET = "s3cret"
WITHOUT_CREDENTIALS = "without a username or password"
BAD_PORT = "port must be a number from 0 to 65535"
NOT_A_URL = "must be a valid http or https URL"
NO_HOST = "must include a host name"


@pytest.fixture
def instance(monkeypatch):
    """A fake GeoLens: its ``host:port`` and the auth headers it received."""
    seen: list[tuple[str | None, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.headers["Authorization"], self.headers["X-Api-Key"]))
            body = b'{"maps":[]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    for name in ("GEOLENS_API_KEY", "GEOLENS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(server, "_api", None)
    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        yield f"127.0.0.1:{httpd.server_port}", seen
        httpd.shutdown()
        thread.join()


def _list_maps():
    return asyncio.run(server.mcp.call_tool("list_maps", {}))


@pytest.mark.parametrize("credential", ["GEOLENS_TOKEN", "GEOLENS_API_KEY", None])
@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("http://bob:s3cret@{host}", WITHOUT_CREDENTIALS),
        ("http://bob:s3cret@{host}/api", WITHOUT_CREDENTIALS),
        ("  http://bob:s3cret@{host}  ", WITHOUT_CREDENTIALS),
        ("http://bob@{host}", WITHOUT_CREDENTIALS),
        ("http://bob:@{host}", WITHOUT_CREDENTIALS),
        ("http://:s3cret@{host}", WITHOUT_CREDENTIALS),
        ("http://%62ob:s3cret%40x@{host}", WITHOUT_CREDENTIALS),
        ("http://bob:s3cret@x@{host}", WITHOUT_CREDENTIALS),
        ("HTTP://bob:s3cret@{host}", WITHOUT_CREDENTIALS),
        ("ftp://bob:s3cret@{host}", WITHOUT_CREDENTIALS),
        ("//bob:s3cret@{host}", WITHOUT_CREDENTIALS),
        ("bob:s3cret@{host}", NOT_A_URL),
        ("http://bob:s3cret@127.0.0.1:port", BAD_PORT),
        ("http://bob:s3cret@127.0.0.1:99999", BAD_PORT),
        ("http://bob:s3cret/x@{host}", BAD_PORT),
        ("http://{host}:s3cret", BAD_PORT),
        ("http://[bob:s3cret@{host}", NOT_A_URL),
        ("http://bob:s3cret\u2100@{host}", NOT_A_URL),
        ("http:///bob:s3cret@{host}", NO_HOST),
        ("HTTPS:///bob:s3cret@{host}", NO_HOST),
        ("https:bob:s3cret@{host}", NO_HOST),
    ],
)
def test_address_is_refused_without_a_request_or_the_password(
    instance, monkeypatch, caplog, address, expected, credential
):
    host, seen = instance
    if credential:
        monkeypatch.setenv(credential, "configured")
    monkeypatch.setenv("GEOLENS_INSTANCE", address.format(host=host))
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ToolError) as caught:
        _list_maps()

    assert expected in str(caught.value)
    assert seen == []
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    assert SECRET not in caplog.text


@pytest.mark.parametrize("userinfo", ["", "@", ":@"])
@pytest.mark.parametrize(
    ("credential", "headers"),
    [
        ("GEOLENS_TOKEN", ("Bearer configured", None)),
        ("GEOLENS_API_KEY", (None, "configured")),
    ],
)
def test_address_without_credentials_sends_the_configured_one(
    instance, monkeypatch, userinfo, credential, headers
):
    host, seen = instance
    monkeypatch.setenv(credential, "configured")
    monkeypatch.setenv("GEOLENS_INSTANCE", f"http://{userinfo}{host}")

    _list_maps()

    assert seen == [headers]
