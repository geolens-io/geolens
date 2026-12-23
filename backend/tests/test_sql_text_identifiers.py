"""Every quoted identifier built for ``text()`` comes from ``app.platform.sql_text``."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1] / "app"
HELPER = "app/platform/sql_text.py"

# Sites that wrap an interpolated value in double quotes by hand, per module.
# Each is an identifier checked against a plain-identifier pattern first (so
# nothing in it needs escaping) or is not SQL at all (ETags, headers, HTML).
# Counts are exact: a site that moves to the helper lowers its entry.
HAND_QUOTED_ALLOWLIST: dict[str, int] = {
    "app/core/db/tenant_session.py": 1,
    "app/modules/catalog/datasets/api/router.py": 1,
    "app/modules/catalog/datasets/api/router_export.py": 1,
    "app/modules/catalog/datasets/api/router_pointcloud.py": 1,
    "app/modules/catalog/datasets/api/router_tiles3d.py": 1,
    "app/modules/catalog/datasets/domain/_sql_safety.py": 1,
    "app/modules/catalog/datasets/domain/column_stats.py": 1,
    "app/modules/catalog/features/service.py": 4,
    "app/modules/catalog/layers/service.py": 1,
    "app/modules/catalog/link_preview.py": 1,
    "app/modules/catalog/maps/_router_helpers.py": 1,
    "app/modules/catalog/maps/router_sharing.py": 1,
    "app/modules/catalog/stories/router_assets.py": 1,
    "app/platform/analysis_sql/spatial_join.py": 2,
    "app/platform/http/content_disposition.py": 1,
    "app/platform/jobs/attempt_tables.py": 1,
    "app/platform/jobs/sweep.py": 1,
    "app/platform/sandbox/executor.py": 1,
    "app/processing/ai/chat_dataset.py": 1,
    "app/processing/ai/chat_service.py": 1,
    "app/processing/analysis/provenance.py": 1,
    "app/processing/analysis/tasks.py": 4,
    "app/processing/export/artifact_cache.py": 1,
    "app/processing/export/ogr.py": 2,
    "app/processing/export/service.py": 1,
    "app/processing/ingest/manifest_share_links.py": 1,
    "app/processing/ingest/metadata_geometry.py": 1,
    "app/processing/ingest/metadata_sql.py": 1,
    "app/processing/ingest/tasks_arcgis.py": 1,
    "app/processing/ingest/tasks_reupload_install.py": 2,
    "app/processing/ingest/tasks_vector.py": 1,
    "app/processing/tiles/responses.py": 1,
    "app/processing/tiles/service.py": 4,
    "app/standards/ogc/utils.py": 3,
}


def _modules() -> list[tuple[str, ast.Module]]:
    return [
        (path.relative_to(APP_ROOT.parent).as_posix(), ast.parse(path.read_text()))
        for path in sorted(APP_ROOT.rglob("*.py"))
    ]


def _is_str(node: ast.AST, value: str | None = None) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and (value is None or node.value == value)
    )


def _escapes_for_text(node: ast.AST) -> bool:
    """A ``.replace('"', '""')`` or ``.replace(":", "\\:")`` call."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "replace"
        and len(node.args) == 2
    ):
        return False
    old, new = node.args
    return (_is_str(old, '"') and _is_str(new, '""')) or (
        _is_str(old, ":") and _is_str(new, "\\:")
    )


def _hand_quoted(node: ast.AST) -> bool:
    """A value wrapped in double quotes by an f-string or a concatenation."""
    if isinstance(node, ast.JoinedStr):
        parts = node.values
        return any(
            isinstance(part, ast.FormattedValue)
            and 0 < i < len(parts) - 1
            and _is_str(parts[i - 1])
            and parts[i - 1].value.endswith('"')
            and _is_str(parts[i + 1])
            and parts[i + 1].value.startswith('"')
            for i, part in enumerate(parts)
        )
    return (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Add)
        and _is_str(node.left)
        and node.left.value.endswith('"')
        and not _is_str(node.right)
    )


def test_identifier_escapes_live_only_in_the_helper():
    offenders = [
        f"{rel}:{node.lineno}"
        for rel, tree in _modules()
        if rel != HELPER
        for node in ast.walk(tree)
        if _escapes_for_text(node)
    ]
    assert not offenders, (
        "Quote names with app.platform.sql_text.quote_ident_for_text (inside "
        "text()) or quote_ident (SQL run as written):\n" + "\n".join(offenders)
    )


def test_hand_quoted_values_match_the_allowlist_exactly():
    found = Counter(
        rel
        for rel, tree in _modules()
        if rel != HELPER
        for node in ast.walk(tree)
        if _hand_quoted(node)
    )
    assert dict(found) == HAND_QUOTED_ALLOWLIST, (
        "A value wrapped in double quotes by hand. Allowlist counts may only go "
        "down: lower an entry when a site moves to the helper. A new quoted "
        "identifier belongs in app/platform/sql_text.py "
        "(quote_ident_for_text inside text(), quote_ident for SQL run as written).\n"
        f"found: {dict(sorted(found.items()))}"
    )


def test_detectors_see_the_hand_built_forms():
    tree = ast.parse(
        "a = '\"' + name.replace('\"', '\"\"') + '\"'\n"
        "b = name.replace(':', '\\\\:')\n"
        "c = f'\"{name}\"'\n"
    )
    nodes = list(ast.walk(tree))
    assert sum(_escapes_for_text(n) for n in nodes) == 2
    assert sum(_hand_quoted(n) for n in nodes) == 2
