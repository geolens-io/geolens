# SPDX-License-Identifier: Apache-2.0
"""Registration self-checks for the MCP server module (test #827, mock tier).

DB-less: asserts the MCPServer instance in server.py registers exactly the
advertised tools with the argument schemas agents rely on, and that
the decorated functions stay plain callables (the live-contract tier in
test_live_contract.py invokes them as normal functions).
"""

from __future__ import annotations

import ast
import asyncio
import re
import threading
from pathlib import Path

import pytest
from mcp import Client

from geolens_mcp import server
from geolens_mcp.client import ConfigError

# name -> (required args, all advertised args). A drift here is a breaking
# change for every configured MCP client, so the sets are pinned exactly.
EXPECTED_TOOLS = {
    "search_datasets": ({"query"}, {"query", "limit", "offset"}),
    "get_dataset_schema": ({"dataset_id"}, {"dataset_id"}),
    "get_features": ({"dataset_id"}, {"dataset_id", "limit", "offset", "bbox"}),
    "list_maps": (set(), {"search", "limit", "offset"}),
    "get_map": ({"map_id"}, {"map_id"}),
    "list_stories": (set(), {"search", "limit", "offset"}),
    "get_story": ({"story_id"}, {"story_id"}),
    "aggregate": ({"dataset_id", "request"}, {"dataset_id", "request"}),
    # Sandboxed read-only SQL. restrict_tables is REQUIRED — the
    # backend refuses an unscoped query, so the schema must say so too.
    "query": ({"sql", "restrict_tables"}, {"sql", "restrict_tables", "row_limit"}),
    # Map authoring, for a map_author API key.
    "create_map": ({"name"}, {"name", "description", "basemap"}),
    "add_layer": (
        {"map_id", "dataset_id"},
        {"map_id", "dataset_id", "style", "popup_fields"},
    ),
    "update_layer_style": (
        {"map_id", "layer_id"},
        {"map_id", "layer_id", "style", "popup_fields"},
    ),
    "set_camera": (
        {"map_id"},
        {"map_id", "center", "zoom", "pitch", "bearing", "expected_updated_at"},
    ),
    "set_basemap": (
        {"map_id", "basemap"},
        {"map_id", "basemap", "expected_updated_at"},
    ),
}


def _tools():
    return asyncio.run(server.mcp.list_tools())


def test_registers_exactly_the_advertised_tools():
    assert {t.name for t in _tools()} == set(EXPECTED_TOOLS)


def test_tool_argument_schemas_match_contract():
    for tool in _tools():
        required, props = EXPECTED_TOOLS[tool.name]
        assert set(tool.input_schema.get("required") or []) == required, tool.name
        assert set(tool.input_schema.get("properties") or {}) == props, tool.name


def test_every_tool_has_a_description():
    # Descriptions are the agent-facing docs — an empty one ships a mystery tool.
    for tool in _tools():
        assert tool.description and tool.description.strip(), tool.name


def test_dataset_tool_descriptions_explain_source_trust_contract():
    descriptions = {tool.name: tool.description for tool in _tools()}

    search = descriptions["search_datasets"]
    assert "source_origin" in search
    assert "overdue" in search
    assert "null" in search
    assert "get_dataset_schema" in search

    detail = descriptions["get_dataset_schema"]
    assert "inaccessible" in detail
    assert "last_checked_at" in detail
    assert "last_refreshed_at" in detail
    assert "Raw provider URLs" in detail
    assert "value_labels" in detail


def test_tool_functions_stay_plain_callables():
    # The live tier (and any direct import) calls these as normal functions; an
    # MCP SDK upgrade whose decorator returns a wrapper would break that quietly.
    for name in EXPECTED_TOOLS:
        assert callable(getattr(server, name)), name


def test_tools_require_config_only_when_invoked(monkeypatch):
    # Importing/listing must never need GEOLENS_INSTANCE — only invocation does.
    monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
    monkeypatch.setattr(server, "_api", None)
    assert {t.name for t in _tools()} == set(EXPECTED_TOOLS)
    with pytest.raises(ConfigError):
        server.list_maps()


def _call(name, arguments):
    return asyncio.run(server.mcp.call_tool(name, arguments))


def test_limit_schemas_advertise_and_enforce_the_documented_maximum():
    schemas = {t.name: t.input_schema["properties"] for t in _tools()}
    for name in ("search_datasets", "get_features", "list_maps", "list_stories"):
        assert schemas[name]["limit"]["maximum"] == 200, name
        assert schemas[name]["limit"]["minimum"] == 1, name
    assert schemas["query"]["row_limit"]["maximum"] == 1000


def test_over_limit_call_is_rejected_before_any_request(monkeypatch):
    monkeypatch.setattr(server, "_api", _Recorder())
    with pytest.raises(Exception, match="200"):
        _call("get_features", {"dataset_id": "x", "limit": 201})
    assert server._api.calls == []


def test_unsupported_argument_is_rejected_not_ignored(monkeypatch):
    monkeypatch.setattr(server, "_api", _Recorder())
    with pytest.raises(Exception, match="filter"):
        _call("get_features", {"dataset_id": "x", "filter": "pop > 5"})
    assert server._api.calls == []


class _Recorder:
    def __init__(self):
        self.calls = []

    def get_features(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"features": []}


class _Slow:
    def __init__(self):
        self.release = threading.Event()
        self.started = threading.Event()

    def get_map(self, map_id):
        self.started.set()
        self.release.wait(5)
        return {"id": map_id}


def test_slow_tool_call_does_not_block_the_event_loop(monkeypatch):
    slow = _Slow()
    monkeypatch.setattr(server, "_api", slow)

    async def scenario():
        call = asyncio.create_task(server.mcp.call_tool("get_map", {"map_id": "m"}))
        await asyncio.to_thread(slow.started.wait, 2)
        # test-wait: proves the event loop is not blocked while the tool call is in flight
        await asyncio.wait_for(asyncio.sleep(0.05), timeout=1)
        assert not call.done()
        slow.release.set()
        await call

    asyncio.run(scenario())


def test_cancelled_tool_call_returns_no_result(monkeypatch):
    slow = _Slow()
    monkeypatch.setattr(server, "_api", slow)

    async def scenario():
        call = asyncio.create_task(server.mcp.call_tool("get_map", {"map_id": "m"}))
        await asyncio.to_thread(slow.started.wait, 2)
        call.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await call
        finally:
            slow.release.set()

    asyncio.run(scenario())


def test_published_schemas_forbid_additional_properties():
    for tool in _tools():
        assert tool.input_schema.get("additionalProperties") is False, tool.name


class _Failing:
    def get_map(self, map_id):
        raise RuntimeError("GeoLens API 404 for /maps/m: Map not found")


def test_client_error_reaches_the_agent(monkeypatch):
    monkeypatch.setattr(server, "_api", _Failing())

    async def scenario():
        async with Client(server.mcp) as client:
            return await client.call_tool("get_map", {"map_id": "m"})

    result = asyncio.run(scenario())
    assert result.is_error
    assert "GeoLens API 404 for /maps/m: Map not found" in result.content[0].text


class _Pretty:
    def get_map(self, map_id):
        return {"id": map_id, "layers": [{"name": "é"}], "when": object}


def test_tool_results_are_compact_json_text(monkeypatch):
    monkeypatch.setattr(server, "_api", _Pretty())

    async def scenario():
        async with Client(server.mcp) as client:
            return await client.call_tool("get_map", {"map_id": "m"})

    text = asyncio.run(scenario()).content[0].text

    assert "\n" not in text
    assert ": " not in text.replace("<class 'object'>", "")
    assert '"name":"é"' in text


_VALIDATOR = (
    Path(__file__).resolve().parents[2] / "backend/app/platform/sandbox/validator.py"
)
# Spellings the description gives for one sandbox name.
_SPATIAL_ALIASES = {"st_makepoint": "st_point"}


def _sandbox_postgis_allowlist() -> set[str]:
    # The MCP package depends only on the SDK, so the backend is read as source.
    tree = ast.parse(_VALIDATOR.read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "_ALLOWED_POSTGIS_FUNCTIONS"
        ):
            return set(ast.literal_eval(node.value.args[0]))
    raise AssertionError(f"_ALLOWED_POSTGIS_FUNCTIONS not found in {_VALIDATOR}")


def test_query_description_lists_the_sandbox_postgis_allowlist():
    description = {tool.name: tool.description for tool in _tools()}["query"]
    advertised = {
        _SPATIAL_ALIASES.get(name.lower(), name.lower())
        for name in re.findall(r"\bST_\w+", description)
    }
    assert advertised == _sandbox_postgis_allowlist()


def test_aggregate_description_names_refusal_codes_and_query_points_to_it():
    descriptions = {tool.name: tool.description for tool in _tools()}
    for code in ("too_wide", "query_busy", "query_at_capacity", "query_unavailable"):
        assert code in descriptions["aggregate"]
    for op in ("count", "stats", "value_counts", "histogram", "group_by", "rows"):
        assert f'"op": "{op}"' in descriptions["aggregate"]
    assert "`aggregate`" in descriptions["query"]
