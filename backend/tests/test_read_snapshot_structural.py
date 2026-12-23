"""Every GET and HEAD route reads on one snapshot unless it is listed here,
read-only POST searches are marked, and route modules open their own sessions
only in the listed helpers."""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path

import pytest

from app.core.db.read_snapshot import read_committed_session, snapshot_read

pytestmark = pytest.mark.architecture

_BACKEND = Path(__file__).resolve().parents[1]

# GET and HEAD handlers that keep a READ COMMITTED session. Shrink-only.
READ_COMMITTED_GETS = {
    "app.modules.auth.oauth.router.oauth_login": "writes sign-in state",
    "app.modules.auth.oauth.router.oauth_callback": "creates users and links",
    "app.processing.export.router.export_dataset_endpoint": "writes export jobs",
    "app.platform.jobs.router.get_job_status": "settles stale jobs",
    "app.processing.tiles.router.raster_auth_check": "tile routes; before leaving this list, _cached_snapshot and _check_cold_rehydrate must read in a new snapshot",
    "app.processing.tiles.router.raster_tile_proxy": "tile routes; before leaving this list, _cached_snapshot and _check_cold_rehydrate must read in a new snapshot",
    "app.processing.tiles.router.cluster_tile_endpoint": "tile routes; before leaving this list, _cached_snapshot and _check_cold_rehydrate must read in a new snapshot",
    "app.processing.tiles.router.tile_endpoint": "tile routes; before leaving this list, _cached_snapshot and _check_cold_rehydrate must read in a new snapshot",
}

# POST handlers that only read, so they run on one snapshot like a GET.
SNAPSHOT_POSTS = {"app.standards.stac.router.search_post"}

# POST handlers whose path or name says search or query but that need a
# writable session or read no catalog rows.
WRITABLE_SEARCH_POSTS = {
    "app.modules.catalog.search.router_saved.create_saved_search_endpoint": (
        "saves a search"
    ),
    "app.modules.catalog.sources.stac_router.stac_search": (
        "searches a remote STAC API"
    ),
    "app.processing.ai.query_router.sandbox_query_endpoint": (
        "runs in the SQL sandbox's own transaction"
    ),
}

# Functions in route modules that open a session of their own with
# ``async_session()``, not the guarded ``side_session()``. Shrink-only.
OWN_SESSION_FUNCTIONS = {
    "app/modules/admin/router.py": {
        "export_users_csv.csv_generator",
        "_queue_backfill_for_other_tenants",
    },
    "app/modules/audit/router.py": {
        "_AuditExportStream._logs",
        "_AuditExportStream._named_logs",
    },
    "app/standards/ogc/desktop.py": {"desktop_entry_gate"},
    "app/processing/ingest/router.py": {"bulk_register_tables._register_one"},
}

# Every file that may name a session-mode marker: markers set on a router or
# an include would escape the per-route checks above.
_MARKER_FILES = {
    "read_committed_session": {
        "app/core/db/read_snapshot.py",
        "app/modules/auth/oauth/router.py",
        "app/processing/export/router.py",
        "app/platform/jobs/router.py",
        "app/processing/tiles/router.py",
    },
    "snapshot_read": {
        "app/core/db/read_snapshot.py",
        "app/core/dependencies.py",
        "app/standards/stac/router.py",
    },
}


def _key(route) -> str:
    endpoint = route.endpoint
    while hasattr(endpoint, "__wrapped__"):
        endpoint = endpoint.__wrapped__
    return f"{endpoint.__module__}.{endpoint.__qualname__}"


def _marked(route, marker) -> bool:
    return any(d.dependency is marker for d in route.dependencies)


@functools.cache
def _routes() -> tuple:
    from fastapi.routing import APIRoute, iter_route_contexts

    from app.api.main import app
    from app.modules.workspace.router import router as workspace_exports

    # Not mounted while WORKSPACE_TRANSFER_ENABLED is off; checked all the same.
    return tuple(
        (ctx.path or ctx.route.path, ctx.route)
        for ctx in iter_route_contexts([*app.routes, *workspace_exports.routes])
        if isinstance(ctx.route, APIRoute)
    )


def test_only_listed_get_routes_keep_a_read_committed_session():
    marked = {
        _key(route)
        for _path, route in _routes()
        if _marked(route, read_committed_session)
    }
    unlisted = marked - set(READ_COMMITTED_GETS)
    assert not unlisted, (
        f"{sorted(unlisted)} opt out of the read snapshot. A GET that writes "
        "should write on a side session instead; list it only if it can't."
    )
    stale = set(READ_COMMITTED_GETS) - marked
    assert not stale, f"{sorted(stale)} no longer opt out; remove them from the list"
    assert len(READ_COMMITTED_GETS) <= 8


def test_every_registration_of_an_opted_out_handler_opts_out():
    unmarked = [
        (path, sorted(route.methods))
        for path, route in _routes()
        if _key(route) in READ_COMMITTED_GETS
        and not _marked(route, read_committed_session)
    ]
    assert not unmarked, f"{unmarked} read on the snapshot while a sibling opts out"


def test_the_opt_out_marker_sits_only_on_get_routes():
    for path, route in _routes():
        if _marked(route, read_committed_session):
            assert route.methods <= {"GET", "HEAD"}, (path, route.methods)


def test_read_only_search_posts_run_on_one_snapshot():
    for path, route in _routes():
        if "POST" not in route.methods:
            continue
        key = _key(route)
        marked = _marked(route, snapshot_read)
        assert marked == (key in SNAPSHOT_POSTS), (path, key)
        named_search = any(
            word in f"{path} {route.name}" for word in ("search", "query")
        )
        if named_search:
            assert key in SNAPSHOT_POSTS or key in WRITABLE_SEARCH_POSTS, (
                f"{key} ({path}) looks like a read-only search: mark it with "
                "snapshot_read, or list why it needs a writable session"
            )


def test_every_listed_snapshot_post_exists():
    keys = {_key(route) for _path, route in _routes()}
    assert SNAPSHOT_POSTS <= keys
    assert set(WRITABLE_SEARCH_POSTS) <= keys


def _qualified_calls(tree: ast.AST, name: str) -> set[str]:
    found: set[str] = set()

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, [*scope, child.name])
                continue
            called = (
                child.func.id
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                else child.func.attr
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                else None
            )
            if called == name:
                found.add(".".join(scope) or "<module>")
            visit(child, scope)

    visit(tree, [])
    return found


_ROUTE_DECORATOR = r"@[a-z_]*router\.(get|head|post|put|patch|delete|api_route)\("


def _app_files_matching(pattern: str) -> set[str]:
    """The files under ``app`` whose source matches ``pattern``, as paths
    relative to ``backend``. Read from disk, since the API container the
    suite also runs in has no git metadata."""
    found = re.compile(pattern)
    return {
        path.relative_to(_BACKEND).as_posix()
        for path in (_BACKEND / "app").rglob("*.py")
        if found.search(path.read_text())
    }


@pytest.mark.parametrize(
    "method", ["get", "head", "post", "put", "patch", "delete", "api_route"]
)
def test_a_route_module_is_found_by_a_route_of_any_method(method):
    assert re.search(_ROUTE_DECORATOR, f'@search_router.{method}(\n    "/x",\n)')


def test_route_modules_open_their_own_sessions_only_in_listed_functions():
    seen: dict[str, set[str]] = {}
    for module in _app_files_matching(_ROUTE_DECORATOR):
        calls = _qualified_calls(
            ast.parse((_BACKEND / module).read_text()), "async_session"
        )
        if calls:
            seen[module] = calls
    unlisted = {
        module: calls - OWN_SESSION_FUNCTIONS.get(module, set())
        for module, calls in seen.items()
    }
    unlisted = {module: calls for module, calls in unlisted.items() if calls}
    assert not unlisted, (
        f"{unlisted} open a session that reads outside the request's snapshot. "
        "Read on the request session; write on a side session only."
    )
    stale = {
        module: listed - seen.get(module, set())
        for module, listed in OWN_SESSION_FUNCTIONS.items()
    }
    assert not any(stale.values()), f"remove {stale} from the list"


@pytest.mark.parametrize("marker", sorted(_MARKER_FILES))
def test_session_mode_markers_are_named_only_in_known_files(marker):
    assert _app_files_matching(rf"\b{marker}\b") == _MARKER_FILES[marker]


# Where a "catalog:" cache key may be written without a generation around it:
# the invalidation pattern, and the search key body build_cache_key fences.
_UNFENCED_CATALOG_KEYS = {
    ("app/platform/cache/tiles.py", "invalidate_catalog_cache"),
    ("app/modules/catalog/search/cache.py", "search_cache_key"),
}


def _string_start(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        return _string_start(node.values[0])
    return None


def _unfenced_keys(tree: ast.AST, prefix: str) -> list[tuple[str, int]]:
    """``prefix`` string literals that aren't the key of a fenced_cache_key call,
    as (enclosing function, line)."""
    fenced: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", None))
            == "fenced_cache_key"
            and len(node.args) >= 3
        ):
            fenced.add(id(node.args[2]))
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name
            start = _string_start(child)
            if (
                start is not None
                and start.startswith(prefix)
                and id(child) not in fenced
                and not isinstance(node, ast.JoinedStr)
            ):
                found.append((scope, child.lineno))
            visit(child, inner)

    visit(tree, "<module>")
    return found


def test_catalog_cache_keys_carry_the_cache_generation():
    offenders = []
    for path in (_BACKEND / "app").rglob("*.py"):
        rel = str(path.relative_to(_BACKEND))
        for scope, line in _unfenced_keys(ast.parse(path.read_text()), "catalog:"):
            if (rel, scope) not in _UNFENCED_CATALOG_KEYS:
                offenders.append(f"{rel}:{line} in {scope}")
    assert not offenders, (
        "build catalog cache keys through fenced_cache_key so a fill from "
        f"before a write is never read after it: {offenders}"
    )


def test_the_settings_that_decide_access_egress_or_cacheability_are_fenced():
    from app.core.persistent_config import _registry

    fenced = {config.key for config in _registry if config.fenced}
    assert fenced == {
        "role_permissions",
        "restrict_public_visibility",
        "enable_dataset_editing",
        "ai_enabled",
        "semantic_search_enabled",
        "tile_cache_ttl",
    }


# Callers that may let a snapshot session begin its next transaction without
# re-reading the caller. Shrink-only.
_ADMIT_NEXT_SNAPSHOT_CALLERS = {
    "app/core/db/read_snapshot.py",
    "app/modules/auth/permissions.py",
    "app/modules/catalog/datasets/domain/service_query.py",
}


def test_only_listed_modules_admit_a_new_snapshot_without_a_caller_re_read():
    assert (
        _app_files_matching(r"\badmit_next_snapshot\b") == _ADMIT_NEXT_SNAPSHOT_CALLERS
    )
