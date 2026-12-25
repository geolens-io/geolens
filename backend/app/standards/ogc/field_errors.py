"""Field-level entries for a request validation problem, safe to return.

Pydantic's error dicts carry the submitted value in ``input``, in ``msg``
and in several ``ctx`` members, and a ``loc`` can name a dictionary key or
an undeclared field the caller chose. An entry here keeps only the parts the
route's own schema defines: path segments that are declared parameter or
field names, list indexes, the error ``type``, and numeric limits.
"""

import math
from collections.abc import Iterator, Mapping, Sequence
from types import UnionType
from typing import Annotated, Any, Union, get_args, get_origin

from fastapi.dependencies.models import Dependant
from pydantic import BaseModel, RootModel

MAX_FIELD_ERRORS = 50

# Limits a validator was declared with. ``actual_length``, which list and dict
# errors carry, is left out: it describes what the caller sent.
_LIMIT_CTX_KEYS = frozenset(
    {
        "min_length",
        "max_length",
        "gt",
        "ge",
        "lt",
        "le",
        "multiple_of",
        "max_digits",
        "decimal_places",
        "min_classes",
    }
)

_PARAM_SOURCES = {
    "path": "path_params",
    "query": "query_params",
    "header": "header_params",
    "cookie": "cookie_params",
}


def _strip_annotated(annotation: Any) -> Any:
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    return annotation


def _non_none_members(annotation: Any) -> list[Any]:
    annotation = _strip_annotated(annotation)
    if get_origin(annotation) in (Union, UnionType):
        return [
            _strip_annotated(arg)
            for arg in get_args(annotation)
            if arg is not type(None)
        ]
    return [annotation]


def _model_of(annotation: Any) -> type[BaseModel] | None:
    members = _non_none_members(annotation)
    if len(members) == 1 and isinstance(members[0], type):
        if issubclass(members[0], BaseModel):
            return members[0]
    return None


def _item_of(annotation: Any) -> Any | None:
    """The element type behind a list index, or None when it isn't a sequence."""
    members = _non_none_members(annotation)
    if len(members) != 1:
        return None
    origin = get_origin(members[0])
    if not isinstance(origin, type) or issubclass(origin, (str, bytes, Mapping)):
        return None
    if not issubclass(origin, (Sequence, set, frozenset)):
        return None
    args = [arg for arg in get_args(members[0]) if arg is not Ellipsis]
    return args[0] if args else Any


def _field_annotation(model: type[BaseModel], part: str) -> Any | None:
    if issubclass(model, RootModel):
        # pydantic reports a root model's errors without ``root`` in the loc,
        # so a part named ``root`` would be a caller's key.
        inner = _model_of(model.model_fields["root"].annotation)
        return _field_annotation(inner, part) if inner is not None else None
    for name, field in model.model_fields.items():
        if part in (name, field.alias, field.validation_alias):
            return field.annotation
    return None


def _declared_path(annotation: Any, parts: Sequence[Any]) -> list[str | int]:
    """The leading parts of ``parts`` that the schema names, stopping at the first it doesn't."""
    declared: list[str | int] = []
    for part in parts:
        if isinstance(part, int) and not isinstance(part, bool):
            annotation = _item_of(annotation)
        elif isinstance(part, str) and (model := _model_of(annotation)) is not None:
            annotation = _field_annotation(model, part)
        else:
            annotation = None
        if annotation is None:
            break
        declared.append(part)
    return declared


def _dependants(dependant: Dependant) -> Iterator[Dependant]:
    yield dependant
    for sub in dependant.dependencies:
        yield from _dependants(sub)


def _param_annotation(route: Any, source: str, name: Any) -> Any | None:
    dependant = getattr(route, "dependant", None)
    if dependant is None or not isinstance(name, str):
        return None
    for current in _dependants(dependant):
        for param in getattr(current, _PARAM_SOURCES[source]):
            if name in (param.alias, param.name):
                return param.field_info.annotation
            # A query or header model's members are reported under their own names.
            model = _model_of(param.field_info.annotation)
            if model is not None and (found := _field_annotation(model, name)):
                return found
    return None


def _safe_loc(loc: Sequence[Any], route: Any) -> list[str | int]:
    if not loc or loc[0] not in ("body", *_PARAM_SOURCES):
        return []
    source = loc[0]
    if source == "body":
        body_field = getattr(route, "body_field", None)
        if body_field is None:
            return [source]
        return [source, *_declared_path(body_field.field_info.annotation, loc[1:])]
    if len(loc) < 2:
        return [source]
    annotation = _param_annotation(route, source, loc[1])
    if annotation is None:
        return [source]
    return [source, loc[1], *_declared_path(annotation, loc[2:])]


def safe_ctx(ctx: Mapping[str, Any] | None) -> dict[str, int | float]:
    """The numeric declared limits in a pydantic error ``ctx``."""
    if not ctx:
        return {}
    return {
        key: value
        for key, value in ctx.items()
        if key in _LIMIT_CTX_KEYS
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    }


def field_errors(
    errors: Sequence[Mapping[str, Any]], route: Any
) -> list[dict[str, Any]]:
    """``{loc, type, ctx}`` for at most ``MAX_FIELD_ERRORS`` validation errors.

    ``route`` is the matched route (``request.scope["route"]``) whose declared
    parameters and body schema bound each ``loc``; without one, only the
    location prefix survives.
    """
    return [
        {
            "loc": _safe_loc(error.get("loc") or (), route),
            "type": str(error.get("type", "")),
            "ctx": safe_ctx(error.get("ctx")),
        }
        for error in errors[:MAX_FIELD_ERRORS]
    ]
