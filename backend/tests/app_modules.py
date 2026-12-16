"""Syntax trees for structural checks over the backend application."""

import ast
from collections.abc import Iterator
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent / "app"


def iter_app_modules() -> Iterator[tuple[str, ast.Module]]:
    """Yield each app-relative path and a fresh tree in sorted path order."""
    for path in sorted(APP_ROOT.rglob("*.py")):
        rel = path.relative_to(APP_ROOT).as_posix()
        yield rel, ast.parse(path.read_text(encoding="utf-8"))
