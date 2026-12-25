"""Publish messages use no word that belongs to one program or to the API."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_APP = Path(__file__).parents[1] / "app"
_MODULES = sorted(
    path
    for folder in ("processing/ingest", "modules/catalog/maps")
    for path in (_APP / folder).glob("manifest_*.py")
    # Its texts are the API reference, which names fields and routes.
    if path.name != "manifest_schemas.py"
)
_FOREIGN = (
    "Use Organization",
    "or sign in",
    "Send styling",
    "GET /",
    "capabilities list",
    "manifest's view",
    "manifest's styling",
    "Continue",
)


def _texts(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


@pytest.mark.parametrize("path", _MODULES, ids=lambda path: path.name)
def test_publish_messages_name_no_programs_own_words(path):
    found = {(word, text) for text in _texts(path) for word in _FOREIGN if word in text}
    assert not found
