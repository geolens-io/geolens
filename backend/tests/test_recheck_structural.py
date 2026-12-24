"""Structural guard for writes that are judged again after their locks.

A map, layer or sharing write checks its caller when the request starts and
again, as a new request would be, once it holds every row it waits on
(``write_recheck.recheck_after_locks``). A session fence refuses a guarded
write that was not judged after its last lock. This module pins the three
lists that fence and its tests depend on, each exact in both directions:

- every write route that reaches a map or sharing write entry point, in the
  handler or one level of ``app.*`` helpers, has an interleaving test in
  ``RECHECKED_WRITE_ROUTES``;
- the tables the fence guards are the declared ones;
- every ``system_write`` call site, a write for no caller, is listed with the
  reason nobody is there to judge.

Detection follows the route walk of ``test_rule1_structural`` and shares its
limits: one level of directly-called plain functions, resolved through module
globals and function-local imports.
"""

from __future__ import annotations

import ast
import importlib
import pathlib
from functools import lru_cache
from typing import Any

import pytest

from app.platform import write_fence
from tests.test_recheck_routes import ROUTE_CASES
from tests.test_rule1_structural import (
    _local_imports,
    _one_level_expansion,
    _parse,
    _source_of,
    _unwrap,
)

_APP = pathlib.Path(__file__).resolve().parents[1] / "app"

# Functions that write a map, its layers, its links or a sharing grant.
_WRITE_ENTRY_POINTS = (
    "app.modules.catalog.maps.service_crud:create_map",
    "app.modules.catalog.maps.service_crud:update_map",
    "app.modules.catalog.maps.service_crud:duplicate_map",
    "app.modules.catalog.maps.service_crud:delete_map",
    "app.modules.catalog.maps.service_crud:lock_map_for_asset_write",
    "app.modules.catalog.maps.service_update:apply_map_create",
    "app.modules.catalog.maps.service_update:apply_map_update",
    "app.modules.catalog.maps.service_layers:add_layer",
    "app.modules.catalog.maps.service_layers:remove_layer",
    "app.modules.catalog.maps.service_layers:remove_layers_bulk",
    "app.modules.catalog.maps.service_diff:apply_layer_diff",
    "app.modules.catalog.maps.service_column_rename:rename_column_on_maps",
    "app.modules.catalog.maps.service_groups:set_map_groups",
    "app.modules.catalog.maps.service_public:create_share_token",
    "app.modules.catalog.maps.service_public:update_share_token",
    "app.modules.catalog.maps.service_public:revoke_share_token",
    "app.modules.catalog.maps.service_public:revoke_share_token_by_map",
    "app.modules.catalog.ownership:transfer_map_owner",
    "app.modules.catalog.datasets.domain.service_sharing:set_dataset_groups",
    "app.modules.embed_tokens.service:create_embed_token",
    "app.modules.embed_tokens.service:update_embed_token",
    "app.modules.embed_tokens.service:revoke_embed_token",
    "app.modules.embed_tokens.service:bulk_revoke_embed_tokens",
    "app.processing.ingest.manifest_service:apply_manifest",
    "app.platform.catalog_locks:admit_vrt_mutation",
    "app.processing.ai.service:generate_map_from_prompt",
    "app.processing.ai.service:stream_generate_map",
)


@lru_cache(maxsize=1)
def _entry_points() -> dict[int, str]:
    found = {}
    for spec in _WRITE_ENTRY_POINTS:
        module, name = spec.split(":")
        found[id(_unwrap(getattr(importlib.import_module(module), name)))] = spec
    return found


def _calls(fn: Any, source: str) -> set[str]:
    """The write entry points ``fn`` calls directly, by spec."""
    tree = _parse(source)
    if tree is None:
        return set()
    scope = {**getattr(fn, "__globals__", {}), **_local_imports(fn, tree)}
    entry_points = _entry_points()
    called = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            target = scope.get(func.id)
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            target = getattr(scope.get(func.value.id), func.attr, None)
        else:
            continue
        spec = entry_points.get(id(_unwrap(target))) if target is not None else None
        if spec is not None:
            called.add(spec)
    return called


@lru_cache(maxsize=1)
def _write_routes() -> dict[str, set[str]]:
    """Each write route's handler name, with the entry points it reaches."""
    from fastapi.routing import APIRoute, iter_route_contexts

    from app.api.main import app

    routes: dict[str, set[str]] = {}
    modules: dict[str, str] = {}
    for ctx in iter_route_contexts(app.routes):
        route = ctx.route
        if not isinstance(route, APIRoute):
            continue
        if not (route.methods or set()) - {"GET", "HEAD", "OPTIONS"}:
            continue
        fn = _unwrap(route.endpoint)
        source = _source_of(fn)
        reached = _calls(fn, source)
        for helper, helper_source, _ in _one_level_expansion(fn, source).values():
            # A helper that declares a system write acts for no caller.
            if "system_write(" not in helper_source:
                reached |= _calls(helper, helper_source)
        if reached:
            name = fn.__qualname__
            assert modules.setdefault(name, fn.__module__) == fn.__module__, (
                f"two write handlers are named {name}; key the table by module"
            )
            routes[name] = reached
    return routes


_ROUTE_CASE = (
    "tests/test_recheck_routes.py"
    "::test_a_caller_demoted_when_the_write_is_judged_again_is_refused"
)
_GENERATED_MAP = (
    "tests/test_layer_write_read_recheck.py"
    "::test_a_generated_map_is_refused_a_layer_its_caller_lost_meanwhile"
)

# Write route handler -> the test that changes the caller's standing at the
# moment the route's write is judged again.
RECHECKED_WRITE_ROUTES: dict[str, str] = {
    **{name: f"{_ROUTE_CASE}[{name}]" for name in ROUTE_CASES},
    # Both generate through the same persist step, which the test calls.
    "generate_map_endpoint": _GENERATED_MAP,
    "generate_map_stream_endpoint": _GENERATED_MAP,
    "rename_column_endpoint": (
        "tests/test_column_rename_follows_maps.py"
        "::test_a_caller_demoted_while_the_rename_waited_changes_nothing"
    ),
    "apply_manifest_endpoint": (
        "tests/test_write_recheck_classes.py"
        "::test_a_publish_key_whose_epoch_moved_meanwhile_publishes_no_map"
    ),
}

# Tables the fence guards, and the columns it guards on tables it otherwise
# leaves alone.
_GUARDED_TABLES = {
    "maps",
    "map_layers",
    "map_group_grants",
    "dataset_group_grants",
    "map_share_tokens",
    "embed_tokens",
}
_GUARDED_COLUMNS = {"records": {"visibility"}}

# Every write made for no caller: file -> the reasons its call sites give.
SYSTEM_WRITES: dict[str, list[str]] = {
    "modules/catalog/group_sharing.py": ["a deleted group's last grant leaves with it"],
    "modules/catalog/maps/clear_unstamped_images.py": [
        "an operator's sweep of unstamped map images"
    ],
    "modules/catalog/maps/repair_stored_layers.py": [
        "an operator's repair of stored map layers"
    ],
    "modules/catalog/maps/service_group_gaps.py": [
        "a trial grant its savepoint rolls back"
    ],
    "modules/catalog/maps/service_images.py": [
        "maps a committed dataset delete left stale"
    ],
    "modules/embed_tokens/service.py": ["an embed token's use counter"],
    "platform/extensions/defaults_processing_port.py": [
        "ingest metadata a worker applies"
    ],
    "processing/ingest/manifest_publication.py": [
        "a worker narrowing the record it created"
    ],
}


def _system_write_sites() -> dict[str, list[str]]:
    """Each ``system_write(session, reason)`` call under ``app/``, by file."""
    sites: dict[str, list[str]] = {}
    for path in sorted(_APP.rglob("*.py")):
        text = path.read_text()
        if "system_write(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call) or "system_write" not in (
                getattr(node.func, "id", None),
                getattr(node.func, "attr", None),
            ):
                continue
            reason = node.args[1] if len(node.args) > 1 else None
            assert isinstance(reason, ast.Constant) and isinstance(reason.value, str), (
                f"{path}:{node.lineno}: a system write states its reason inline"
            )
            sites.setdefault(str(path.relative_to(_APP)), []).append(reason.value)
    return sites


def test_system_write_keeps_its_name_where_it_is_imported() -> None:
    """``_system_write_sites`` finds a call by this name, so an import under
    another one would leave its calls out of ``SYSTEM_WRITES``."""
    renamed = [
        f"{path.relative_to(_APP)}:{node.lineno}"
        for path in sorted(_APP.rglob("*.py"))
        if "system_write" in (text := path.read_text())
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.ImportFrom)
        for name in node.names
        if name.name == "system_write" and name.asname not in (None, "system_write")
    ]
    assert not renamed, renamed


@pytest.mark.architecture
def test_the_route_walk_finds_the_reference_write_routes() -> None:
    """Detection self-check, so the exact table below can't pass on an empty
    walk: three routes that reach their write through a helper, a service
    call and the processing package."""
    routes = _write_routes()
    assert "app.modules.catalog.maps.service_layers:add_layer" in routes.get(
        "add_layer_endpoint", ()
    )
    assert "app.modules.catalog.ownership:transfer_map_owner" in routes.get(
        "patch_map_endpoint", ()
    )
    assert "app.processing.ingest.manifest_service:apply_manifest" in routes.get(
        "apply_manifest_endpoint", ()
    )


@pytest.mark.architecture
def test_every_map_or_sharing_write_route_has_an_interleaving_test() -> None:
    routes = _write_routes()
    untested = sorted(set(routes) - set(RECHECKED_WRITE_ROUTES))
    assert not untested, (
        "Write routes that reach a map or sharing write with no test of a "
        "change landing while the write waits. Add a request to ROUTE_CASES "
        f"in tests/test_recheck_routes.py: {untested}"
    )
    stale = sorted(set(RECHECKED_WRITE_ROUTES) - set(routes))
    assert not stale, f"Listed routes that reach no such write any more: {stale}"


@pytest.mark.architecture
@pytest.mark.parametrize("test_id", sorted(set(RECHECKED_WRITE_ROUTES.values())))
def test_each_listed_interleaving_test_exists(test_id: str) -> None:
    path, _, name = test_id.partition("::")
    name, _, case = name.partition("[")
    source = (_APP.parent / path).read_text()
    assert f"async def {name}(" in source, test_id
    if case:
        assert case.rstrip("]") in ROUTE_CASES, test_id


@pytest.mark.architecture
def test_the_fence_guards_the_declared_tables() -> None:
    """A table added to or dropped from the fence is a reviewed change here,
    and each name is a real table and column."""
    from app.core.db import Base

    tables = {table.name: table for table in Base.metadata.tables.values()}
    assert set(write_fence.GUARDED_TABLES) == _GUARDED_TABLES
    assert {
        table: set(columns) for table, columns in write_fence.GUARDED_COLUMNS.items()
    } == _GUARDED_COLUMNS
    assert _GUARDED_TABLES <= set(tables)
    for table, columns in _GUARDED_COLUMNS.items():
        assert columns <= set(tables[table].columns.keys())


@pytest.mark.architecture
def test_every_system_write_is_listed_with_its_reason() -> None:
    assert _system_write_sites() == SYSTEM_WRITES
