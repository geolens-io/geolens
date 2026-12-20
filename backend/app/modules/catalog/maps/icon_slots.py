"""Static sprite references in a saved layer."""

from collections import ChainMap
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from app.modules.catalog.maps.sprites import DEFAULT_ICONS
from app.modules.catalog.maps.style_import import GEOLENS_SPRITE_ID
from app.modules.catalog.maps.style_json import _references_builtin_fill_pattern

_PREFIX = f"{GEOLENS_SPRITE_ID}:"
_BUILTINS = frozenset(icon.slug for icon in DEFAULT_ICONS)
_PATTERNS = (
    "fill-pattern",
    "line-pattern",
    "fill-extrusion-pattern",
    "background-pattern",
)


type _Scope = ChainMap[str, _Binding]


@dataclass(slots=True)
class _Binding:
    value: Any
    scope: _Scope
    visited: bool = False


def _outputs(expr: list) -> Iterator[int]:
    """Visit result positions only. Inputs, labels and property names are data."""
    n = len(expr)
    match expr[0]:
        case "match" if n >= 5 and n % 2:
            yield from range(3, n - 1, 2)
            yield n - 1
        case "case" if n >= 4 and not n % 2:
            yield from range(2, n - 1, 2)
            yield n - 1
        case "step" if n >= 5 and n % 2:
            yield from range(2, n, 2)
        case "interpolate" if n >= 7 and n % 2:
            yield from range(4, n, 2)
        case "image" | "to-string" if n == 2:
            yield 1
        case "literal" if n == 2 and isinstance(expr[1], str):
            yield 1
        case "coalesce" | "string":
            yield from range(1, n)


def _slots(layout: dict, paint: dict, style: dict | None) -> Iterator[Any]:
    yield layout.get("icon-image")
    for key in _PATTERNS:
        yield paint.get(key)
    if not style:
        return
    for config in (style, style.get("builder")):
        symbol = config.get("symbol") if isinstance(config, dict) else None
        if not isinstance(symbol, dict):
            continue
        yield symbol.get("iconImage")
        yield symbol.get("icon_image")
        categories = symbol.get("categories")
        if isinstance(categories, list):
            for entry in categories:
                if isinstance(entry, dict) and entry.get("value") is not None:
                    yield entry.get("icon")


def _references(layout: dict, paint: dict, style: dict | None) -> Iterator[str]:
    root: _Scope = ChainMap()
    pending = [(value, root) for value in _slots(layout, paint, style)]
    while pending:
        value, scope = pending.pop()
        if isinstance(value, str):
            yield value
            continue
        if isinstance(value, dict) and isinstance(value.get("stops"), list):
            pending.append((value.get("default"), scope))
            pending.extend(
                (pair[1], scope)
                for pair in value["stops"]
                if isinstance(pair, list) and len(pair) == 2
            )
            continue
        if not isinstance(value, list) or not value:
            continue

        if value[0] == "let" and len(value) >= 4 and not len(value) % 2:
            # Bindings see the outer scope, even if a local name shadows one.
            local = {
                value[i]: _Binding(value[i + 1], scope)
                for i in range(1, len(value) - 1, 2)
                if isinstance(value[i], str)
            }
            pending.append((value[-1], scope.new_child(local)))
        elif value[0] == "var" and len(value) == 2 and isinstance(value[1], str):
            bound = scope.get(value[1])
            if bound is not None and not bound.visited:
                # Follow a declaration once, only when an icon output uses it.
                bound.visited = True
                if isinstance(bound.value, (str, list)):
                    pending.append((bound.value, bound.scope))
        else:
            pending.extend((value[i], scope) for i in _outputs(value))


def visit_icons(layout: dict, paint: dict, style: dict | None) -> set[str]:
    """Collect uploaded sprite candidates from the layer's icon outputs."""
    found = set()
    for name in _references(layout, paint, style):
        slug = name.removeprefix(_PREFIX)
        if ":" in slug or slug in _BUILTINS or _references_builtin_fill_pattern(slug):
            continue
        found.add(slug)
    return found
