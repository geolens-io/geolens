"""OGC API Features Part 3 queryables, schema introspection, and CQL2
filtering.

Builds the `DatasetQueryables` JSON Schema from a dataset's `column_info`
(`/collections/{id}/queryables`), parses CQL2-Text into SQL WHERE
fragments, and validates queryables against the dataset schema before
query execution.

Only CQL2 is supported; the legacy CQL1/WFS 2.0 syntax is rejected.
"""

import contextlib
import functools
import json
import math
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from collections.abc import Callable
from typing import Any

import structlog
from fastapi import HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import and_
from sqlalchemy.exc import DBAPIError

from app.core.db.compiled_cache import UncachedClause
from app.core.db.pg_ranges import INT8_MAX, INT8_MIN, check_pg_value_range
from app.core.db.sqlstate import (
    GEOMETRY_FAULT_SQLSTATE,
    is_caller_type_fault,
    sqlstate,
)
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.standards.ogc.cql2_text import STRING_LITERAL, read_timestamp
from app.standards.ogc.cql2_text import parse as parse_cql2_text
from app.standards.ogc.utils import build_url
from app.modules.catalog.search.schemas import OGCRecordResponse

logger = structlog.stdlib.get_logger(__name__)


class DatasetQueryables(BaseModel):
    """Queryable properties for the datasets collection.

    Each field corresponds to a filterable property exposed via the
    /collections/datasets/queryables endpoint.
    """

    title: str = Field(description="Dataset title")
    description: str | None = Field(default=None, description="Dataset description")
    geometry_type: str | None = Field(default=None, description="Geometry type")
    srid: int | None = Field(
        default=None, description="Spatial Reference ID (EPSG code)"
    )
    source_organization: str | None = Field(
        default=None, description="Data source organization"
    )
    license: str | None = Field(default=None, description="Data license")
    created: datetime | None = Field(
        default=None, description="Record creation timestamp"
    )
    updated: datetime | None = Field(
        default=None, description="Record last update timestamp"
    )
    data_vintage_start: date | None = Field(
        default=None, description="Data vintage start date"
    )
    data_vintage_end: date | None = Field(
        default=None, description="Data vintage end date"
    )


# Maps OGC queryable property names to SQLAlchemy model columns. Shared
# metadata fields live on Record.
FIELD_MAPPING = {
    "title": Record.title,
    "description": Record.summary,
    "geometry_type": Dataset.geometry_type,
    "srid": Dataset.srid,
    "source_organization": Record.source_organization,
    "license": Record.license,
    "created": Record.created_at,
    "updated": Record.updated_at,
    "data_vintage_start": Record.temporal_start,
    "data_vintage_end": Record.temporal_end,
    "geometry": Record.spatial_extent,  # spatial predicates
}


# Failures the pure translation steps raise when a decoded filter has the wrong
# shape: a non-iterable member list, an unhashable property name, a missing key,
# the wrong arity. None of these code paths touch the database or authorization.
_MALFORMED_FILTER_ERRORS = (
    TypeError,
    ValueError,
    KeyError,
    IndexError,
    AttributeError,
)


@contextlib.contextmanager
def _malformed_filter_is_400():
    try:
        yield
    except HTTPException:
        raise
    except _MALFORMED_FILTER_ERRORS as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid CQL2 expression: {e}",
        ) from e


def _refuse_nul_in_json(node: Any) -> None:
    """400 when a decoded CQL2 JSON string holds a NUL.

    A ``\\u0000`` escape survives the query-string guard and decodes to a real
    NUL, which PostgreSQL refuses once the literal is bound. Iterative, so a
    deeply nested filter cannot exhaust the stack here.
    """
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str) and "\x00" in item:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid CQL2 expression: must not contain a NUL byte",
            )


# PostgreSQL's refusal of other text quotes it cut off inside a character, and
# the driver then fails to decode the error.
_SRID_RE = re.compile(r"-?[0-9]+")
_RELATE_PATTERN_RE = re.compile(r"[012TF*]{9}", re.IGNORECASE | re.ASCII)


def _refuse_unusable_geometry(geometry: dict) -> None:
    """Raise HTTPException(400) for a geometry literal with a bad CRS or depth.

    pygeoif reads a collection's members again at every level above them, so
    only a few levels are allowed.
    """
    crs = geometry.get("crs", {}).get("properties", {}).get("name", "4326")
    if not _SRID_RE.fullmatch(crs.rpartition("::")[-1]):
        raise ValueError("a geometry's crs must be like urn:ogc:def:crs:EPSG::4326")
    level = [geometry]
    for _ in range(MAX_COLLECTION_DEPTH + 1):
        level = [
            member
            for parent in level
            if isinstance(parent, dict)
            and isinstance(members := parent.get("geometries"), (list, tuple))
            for member in members
        ]
    if level:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid CQL2 expression: a geometry collection can nest at most "
                f"{MAX_COLLECTION_DEPTH} levels"
            ),
        )


def _refuse_deep_nesting(root: Any) -> None:
    """Raise HTTPException(400) where a filter nests past ``MAX_FILTER_DEPTH``.

    A run of one AND or OR counts once: it parses as a chain as deep as it is
    long, and SQLAlchemy flattens it. The walk keeps its own list of nodes, so
    it needs no recursion. Geometry literals are checked on the way.
    """
    from pygeofilter import ast as pgf_ast
    from pygeofilter import values as pgf_values

    pending = [(root, 1)]
    while pending:
        node, depth = pending.pop()
        if depth > MAX_FILTER_DEPTH:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_FILTER_TOO_DEEP_DETAIL,
            )
        for child in node if isinstance(node, list) else node.get_sub_nodes():
            if isinstance(child, pgf_values.Geometry):
                _refuse_unusable_geometry(child.geometry)
            if isinstance(child, pgf_ast.Attribute) or not isinstance(
                child, (pgf_ast.Node, list)
            ):
                continue
            same_run = isinstance(node, pgf_ast.Combination) and type(child) is type(
                node
            )
            pending.append((child, depth if same_run else depth + 1))


def parse_cql2_filter(filter_expr: str, filter_lang: str) -> Any:
    """Parse a CQL2 filter expression into an AST.

    Args:
        filter_expr: The CQL2 filter expression string.
        filter_lang: Either "cql2-text" or "cql2-json".

    Returns:
        Parsed AST from pygeofilter.

    Raises:
        HTTPException(400): On unsupported filter-lang, invalid expression or
            nesting past ``MAX_FILTER_DEPTH``.
    """
    try:
        ast_root = _parse_cql2(filter_expr, filter_lang)
    except RecursionError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_FILTER_TOO_DEEP_DETAIL,
        )
    # A member list that isn't a list fails here, where the nodes are first walked.
    with _malformed_filter_is_400():
        _refuse_deep_nesting(ast_root)
    return ast_root


def _parse_cql2(filter_expr: str, filter_lang: str) -> Any:
    from lark.exceptions import (
        UnexpectedCharacters,
        UnexpectedInput,
        UnexpectedToken,
    )

    if filter_lang == "cql2-text":
        try:
            return parse_cql2_text(filter_expr)
        except (
            UnexpectedToken,
            UnexpectedCharacters,
            UnexpectedInput,
            ValueError,
            KeyError,
            TypeError,
        ) as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid CQL2 expression: {e}",
            )
    elif filter_lang == "cql2-json":
        from pygeofilter import ast as pgf_ast
        from pygeofilter.parsers.cql2_json import parse

        try:
            filter_dict = (
                json.loads(filter_expr) if isinstance(filter_expr, str) else filter_expr
            )
            # pygeofilter decodes a string root again, which would hide its
            # contents from the NUL check, and other roots aren't expressions.
            if not isinstance(filter_dict, dict):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid CQL2 expression: the filter must be a JSON object",
                )
            _refuse_nul_in_json(filter_dict)
            filter_dict = _normalize_cql2_json(filter_dict)
        except (*_MALFORMED_FILTER_ERRORS, OverflowError) as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid CQL2 expression: {e}",
            )
        # pygeofilter's json walker raises bare Exception on an embedded filter-lang
        # key; every parse failure on caller input is a 400.
        try:
            expression = parse(filter_dict)
        except (HTTPException, RecursionError):
            raise
        except (
            Exception
        ) as e:  # broad: pygeofilter raises bare Exception on caller input
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid CQL2 expression: {e}",
            )
        # pygeofilter unwraps a {"filter": ...} member and hands back whatever
        # it holds; only a predicate or a combination of them is a filter.
        if not isinstance(expression, (pgf_ast.Condition, pgf_ast.Predicate)):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid CQL2 expression: the filter is not a predicate",
            )
        return expression
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported filter-lang: {filter_lang}. Use cql2-text or cql2-json.",
        )


_TIMESTAMPTZ_PROPERTIES = frozenset({"created", "updated"})


def _read_as_utc(value):
    """A naive date or datetime literal (or interval of them) as UTC.

    A naive value binds in the database session's TimeZone, which moves the
    day it names on a non-UTC server.
    """
    from pygeofilter.values import Interval

    if isinstance(value, Interval):
        value.start, value.end = _read_as_utc(value.start), _read_as_utc(value.end)
    elif isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    elif isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc)
    return value


def _pin_timestamptz_literals(root: Any) -> None:
    """Read the literals compared with created/updated as UTC, in place.

    Iterative: a filter near the length cap nests deeper than the stack allows.
    """
    from pygeofilter import ast as pgf_ast

    pending = [root]
    while pending:
        node = pending.pop()
        sides = (getattr(node, "lhs", None), getattr(node, "rhs", None))
        if any(
            isinstance(side, pgf_ast.Attribute) and side.name in _TIMESTAMPTZ_PROPERTIES
            for side in sides
        ):
            for field in ("lhs", "rhs", "low", "high"):
                if hasattr(node, field):
                    setattr(node, field, _read_as_utc(getattr(node, field)))
            if isinstance(node, pgf_ast.In):
                node.sub_nodes = [_read_as_utc(sub) for sub in node.sub_nodes]
        pending.extend(
            child for child in node.get_sub_nodes() if isinstance(child, pgf_ast.Node)
        )


# ``extent_match(match, missing_as_empty=True)``: rows whose extent satisfies
# ``match``. A missing extent is tested as an empty geometry unless
# ``missing_as_empty`` is False.
ExtentMatch = Callable[..., Any]

# The pygeofilter nodes that may name the ``geometry`` queryable. Comparing,
# ordering or listing a geometry has no meaning in CQL2, and evaluated on the
# stored column it would read a VRT's hidden extent.
_GEOMETRY_PARENTS = (
    "SpatialComparisonPredicate",
    "SpatialDistancePredicate",
    "Relate",
    "BBox",
    "IsNull",
)


def _refuse_scalar_geometry(node: Any, parent: Any = None) -> None:
    """Raise ValueError where ``geometry`` is used outside a spatial or null test."""
    from pygeofilter import ast as pgf_ast

    if isinstance(node, pgf_ast.Attribute) and node.name == "geometry":
        allowed = tuple(getattr(pgf_ast, name) for name in _GEOMETRY_PARENTS)
        if not isinstance(parent, allowed):
            raise ValueError("geometry can only be used in a spatial predicate")
    subnodes = node.get_sub_nodes() if hasattr(node, "get_sub_nodes") else None
    for sub in subnodes if isinstance(subnodes, list) else [subnodes]:
        if sub is not None:
            _refuse_scalar_geometry(sub, node)


def _spatial_operand_error(node: Any) -> str | None:
    """Return why an operand of the spatial predicate *node* isn't a geometry.

    PostgreSQL would read a string or a text column as WKT, and its error can
    quote that text cut inside a character, which the driver fails to decode.
    """
    from pygeofilter import ast as pgf_ast
    from pygeofilter import values as pgf_values

    for operand in node.get_sub_nodes():
        if isinstance(operand, pgf_ast.Attribute):
            if operand.name != "geometry":
                return "spatial predicates apply to the geometry property"
        elif not isinstance(operand, (pgf_values.Geometry, pgf_values.Envelope)):
            return "spatial predicates need a geometry literal (WKT or GeoJSON)"
    if isinstance(node, pgf_ast.Relate) and not _RELATE_PATTERN_RE.fullmatch(
        node.pattern
    ):
        return "a RELATE pattern takes nine of the characters 0, 1, 2, T, F and *"
    if isinstance(node, pgf_ast.BBox) and not (
        node.crs is None or _SRID_RE.fullmatch(str(node.crs))
    ):
        return "a BBOX crs must be an EPSG code"
    return None


def _operand_error(node: Any) -> str | None:
    """Return why an operand of *node* is of a kind CQL2 doesn't allow there."""
    from pygeofilter import ast as pgf_ast

    if isinstance(
        node,
        (
            pgf_ast.SpatialComparisonPredicate,
            pgf_ast.SpatialDistancePredicate,
            pgf_ast.Relate,
            pgf_ast.BBox,
        ),
    ):
        return _spatial_operand_error(node)
    operands = node.get_sub_nodes()
    predicates = (pgf_ast.Condition, pgf_ast.Predicate)
    if isinstance(node, (pgf_ast.Not, pgf_ast.Combination)):
        if not all(isinstance(operand, (*predicates, bool)) for operand in operands):
            return "logical operators take predicates as operands"
    elif not isinstance(node, pgf_ast.IsNull) and any(
        isinstance(operand, predicates) for operand in operands
    ):
        return "a predicate can't be used as a value"
    if isinstance(node, pgf_ast.Arithmetic):
        for operand in operands:
            if not isinstance(operand, (pgf_ast.Node, int, float)):
                return "arithmetic takes numbers"
            # Python multiplies literals exactly, to more digits than a bind can hold.
            if isinstance(operand, int) and not INT8_MIN <= operand <= INT8_MAX:
                return "a number in arithmetic is out of range"
            if (
                isinstance(operand, pgf_ast.Attribute)
                and operand.name not in FIELD_MAPPING
            ):
                return f"unknown property {operand.name!r} in arithmetic"
    if isinstance(node, pgf_ast.Like):
        pattern = node.pattern
        parts = (
            pattern.arguments if isinstance(pattern, pgf_ast.Function) else [pattern]
        )
        if not all(isinstance(part, str) for part in parts):
            return "LIKE pattern must be a string"
    return None


def _refuse_misplaced_operands(root: Any) -> None:
    """Raise ValueError where an operand is of a kind CQL2 doesn't allow there.

    The evaluator would take it anyway: it computes literal arithmetic in Python,
    reads an unknown property as a string holding its name, and copies an operand
    of BETWEEN into both of its comparisons. NOT, AND and OR take a predicate or a
    boolean literal; no queryable here is boolean, so a property there only fails
    later, as a type error from PostgreSQL. Of the other nodes, only IS NULL takes
    a predicate. Iterative, like the other walks over a filter near the length
    cap.
    """
    from pygeofilter import ast as pgf_ast

    pending = [root]
    while pending:
        node = pending.pop()
        if error := _operand_error(node):
            raise ValueError(error)
        pending.extend(
            child for child in node.get_sub_nodes() if isinstance(child, pgf_ast.Node)
        )


# pg types of the queryables above, in the vocabulary the feature-filter
# literal checks use.
_QUERYABLE_PG_TYPES = {
    "title": "text",
    "description": "text",
    "geometry_type": "text",
    "srid": "integer",
    "source_organization": "text",
    "license": "text",
    "created": "timestamp with time zone",
    "updated": "timestamp with time zone",
    "data_vintage_start": "date",
    "data_vintage_end": "date",
}


def _literal_fits(value: Any, pg_type: str) -> bool:
    if pg_type == "text":
        return isinstance(value, str)
    if pg_type == "integer":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, date)  # datetime is a date


def _interval_fits(value: Any) -> bool:
    from pygeofilter.values import Interval

    if isinstance(value, Interval):
        return all(
            end is None or isinstance(end, (date, timedelta))
            for end in (value.start, value.end)
        )
    return isinstance(value, date)


def _mistyped_temporal_errors(node: Any) -> list[str]:
    from pygeofilter import ast as pgf_ast

    for attr, other in ((node.lhs, node.rhs), (node.rhs, node.lhs)):
        pg_type = (
            _QUERYABLE_PG_TYPES.get(attr.name)
            if isinstance(attr, pgf_ast.Attribute)
            else None
        )
        if pg_type is None or isinstance(other, pgf_ast.Node):
            continue
        if pg_type not in ("timestamp with time zone", "date"):
            return [f"a temporal predicate does not apply to the {pg_type} property"]
        if not _interval_fits(other):
            return [f"temporal literal {other!r} is not a date or timestamp"]
    return []


def _is_plain_literal(value: Any) -> bool:
    from pygeofilter.values import Interval

    return isinstance(value, (str, int, float, bool, date, list, Interval))


def _mistyped_like_errors(node: Any, pg_type: str | None) -> list[str]:
    if pg_type and pg_type != "text":
        return ["LIKE only applies to string properties"]
    if (
        pg_type
        and _is_plain_literal(node.pattern)
        and not isinstance(node.pattern, str)
    ):
        return ["LIKE pattern must be a string"]
    return []


def _mistyped_literal_errors(node: Any) -> list[str]:
    """The literal-type errors of one node comparing a queryable with literals.

    Only a bare queryable against plain literals is judged. Functions,
    arithmetic, other properties and unknown names are left to the evaluator.
    """
    from pygeofilter import ast as pgf_ast

    def queryable(operand: Any) -> str | None:
        if isinstance(operand, pgf_ast.Attribute):
            return _QUERYABLE_PG_TYPES.get(operand.name)
        return None

    def judge(pg_type: str, values: list[Any]) -> list[str]:
        return [
            f"literal {v!r} does not match the property's {pg_type} type"
            for v in values
            if _is_plain_literal(v) and not _literal_fits(v, pg_type)
        ]

    if isinstance(node, pgf_ast.Comparison):
        for attr, other in ((node.lhs, node.rhs), (node.rhs, node.lhs)):
            if pg_type := queryable(attr):
                return judge(pg_type, [other])
    elif isinstance(node, pgf_ast.Between):
        operands = [node.lhs, node.low, node.high]
        for i, attr in enumerate(operands):
            if pg_type := queryable(attr):
                return judge(pg_type, operands[:i] + operands[i + 1 :])
    elif isinstance(node, pgf_ast.In):
        if pg_type := queryable(node.lhs):
            return judge(pg_type, list(node.sub_nodes))
    elif isinstance(node, pgf_ast.Like):
        return _mistyped_like_errors(node, queryable(node.lhs))
    elif isinstance(node, pgf_ast.TemporalPredicate):
        return _mistyped_temporal_errors(node)
    return []


def _refuse_mistyped_literals(root: Any) -> None:
    """Raise HTTPException(400) where a literal doesn't fit its queryable.

    PostgreSQL would otherwise refuse the comparison at execution, which
    surfaces as a 500. Iterative, like the other walks over a filter near the
    length cap.
    """
    from pygeofilter import ast as pgf_ast

    errors: list[str] = []
    pending = [root]
    while pending:
        node = pending.pop()
        errors.extend(_mistyped_literal_errors(node))
        pending.extend(
            child for child in node.get_sub_nodes() if isinstance(child, pgf_ast.Node)
        )
    if errors:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid CQL2 expression: " + "; ".join(sorted(set(errors))),
        )


@functools.cache
def _extent_evaluator() -> type:
    from pygeofilter import ast as pgf_ast
    from pygeofilter.backends.evaluator import handle
    from pygeofilter.backends.sqlalchemy import filters
    from pygeofilter.backends.sqlalchemy.evaluate import SQLAlchemyFilterEvaluator

    class ExtentEvaluator(SQLAlchemyFilterEvaluator):
        """Tests each spatial predicate on the extent ``extent_match`` resolves."""

        def __init__(self, extent_match: ExtentMatch):
            super().__init__(FIELD_MAPPING, None)
            self._extent_match = extent_match
            self._geometry_tests = 0

        def extent_match(self, match, **options):
            self._geometry_tests += 1
            if self._geometry_tests > MAX_GEOMETRY_TESTS:
                raise ValueError(
                    f"a filter can test the geometry at most {MAX_GEOMETRY_TESTS} times"
                )
            return self._extent_match(match, **options)

        def _leaf(self, lhs, rhs, test):
            extent = FIELD_MAPPING["geometry"]
            if lhs is extent and rhs is extent:
                return self.extent_match(lambda geom: test(geom, geom))
            if lhs is extent:
                return self.extent_match(lambda geom: test(geom, rhs))
            if rhs is extent:
                return self.extent_match(lambda geom: test(lhs, geom))
            return test(lhs, rhs)

        @handle(pgf_ast.IsNull)
        def null(self, node, lhs):
            if lhs is not FIELD_MAPPING["geometry"]:
                return super().null(node, lhs)
            op = "is_not_null" if node.not_ else "is_null"
            return self.extent_match(
                lambda geom: filters.runop(geom, None, op), missing_as_empty=False
            )

        @handle(pgf_ast.SpatialComparisonPredicate, subclasses=True)
        def spatial_operation(self, node, lhs, rhs):
            op = node.op.name
            return self._leaf(
                lhs,
                rhs,
                lambda a, b: filters.spatial(a, b, op),
            )

        @handle(pgf_ast.Relate)
        def spatial_pattern(self, node, lhs, rhs):
            return self._leaf(
                lhs,
                rhs,
                lambda a, b: filters.spatial(a, b, "RELATE", pattern=node.pattern),
            )

        @handle(pgf_ast.SpatialDistancePredicate, subclasses=True)
        def spatial_distance(self, node, lhs, rhs):
            return self._leaf(
                lhs,
                rhs,
                lambda a, b: filters.spatial(
                    a, b, node.op.value, distance=node.distance, units=node.units
                ),
            )

        @handle(pgf_ast.BBox)
        def bbox(self, node, lhs):
            box = filters.parse_bbox(
                [node.minx, node.miny, node.maxx, node.maxy], node.crs
            )
            return self._leaf(
                lhs, box, lambda a, b: filters.spatial(a, b, "INTERSECTS")
            )

    return ExtentEvaluator


def _translation_detail(exc: Exception) -> str:
    if isinstance(exc, RecursionError):
        return _FILTER_TOO_DEEP_DETAIL
    return f"Invalid CQL2 expression: {exc}"


def _tests_geometry(ast_root: Any) -> bool:
    """Whether a parsed filter holds a spatial predicate or a geometry literal."""
    from pygeofilter import ast as pgf_ast
    from pygeofilter import values as pgf_values

    spatial = (
        pgf_ast.SpatialComparisonPredicate,
        pgf_ast.SpatialDistancePredicate,
        pgf_ast.Relate,
        pgf_ast.BBox,
        pgf_values.Geometry,
        pgf_values.Envelope,
    )
    pending = [ast_root]
    while pending:
        node = pending.pop()
        if isinstance(node, spatial):
            return True
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, pgf_ast.Node):
            pending.extend(node.get_sub_nodes() or ())
    return False


def cql2_fault_detail(exc: DBAPIError, ast_root: Any) -> str | None:
    """Return the 400 detail for a database error that a CQL2 filter caused.

    ``ast_root`` is the parsed filter the failed statement carried. None when
    the filter isn't to blame. The same codes can come from a fault of our own,
    so each refusal is logged.
    """
    if is_caller_type_fault(exc):
        detail = "CQL2 filter is not evaluable against this collection's property types"
    elif sqlstate(exc) == GEOMETRY_FAULT_SQLSTATE and _tests_geometry(ast_root):
        detail = "Invalid spatial filter geometry"
    else:
        return None
    logger.warning(
        "cql2_filter_refused_by_database", sqlstate=sqlstate(exc), error=str(exc.orig)
    )
    return detail


def apply_cql2_filter(
    stmt: Any,
    filter_expr: str,
    filter_lang: str = "cql2-text",
    *,
    extent_match: ExtentMatch,
) -> Any:
    """Parse a CQL2 expression and apply it as a WHERE clause to a SQLAlchemy statement.

    Args:
        stmt: SQLAlchemy select statement to add the filter to.
        filter_expr: The CQL2 filter expression string.
        filter_lang: Either "cql2-text" or "cql2-json".
        extent_match: Builds each spatial predicate on the ``geometry``
            queryable, so a caller can test the extent its requester sees.

    Returns:
        The statement with the CQL2 filter applied.

    Raises:
        HTTPException(400): On invalid CQL2 expression or filter translation error.
    """
    ast = parse_cql2_filter(filter_expr, filter_lang)
    try:
        _pin_timestamptz_literals(ast)
        _refuse_misplaced_operands(ast)
        _refuse_scalar_geometry(ast)
        _refuse_mistyped_literals(ast)
        sa_filter = _extent_evaluator()(extent_match).evaluate(ast)
    except HTTPException:
        raise
    except Exception as e:  # broad: to_filter errors vary by unsupported CQL2 shape
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=_translation_detail(e)
        )
    return stmt.where(UncachedClause(and_(sa_filter)))


def build_queryables_response(public_api_url: str) -> dict:
    """Build a JSON Schema describing queryable properties (OGC Part 3)."""
    schema = DatasetQueryables.model_json_schema()
    schema["$id"] = build_url(
        "/collections/datasets/queryables", base_url=public_api_url
    )
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["type"] = "object"
    schema["additionalProperties"] = True

    # Add geometry property (not on the Pydantic model since it's spatial-only)
    props = schema.setdefault("properties", {})
    props["geometry"] = {
        "description": "Dataset spatial extent",
        "format": "geometry-polygon",
    }

    return schema


def build_record_schema_response(public_api_url: str) -> dict:
    """Build a JSON Schema describing the full OGC Record structure."""
    schema = OGCRecordResponse.model_json_schema()
    schema["$id"] = build_url("/collections/datasets/schema", base_url=public_api_url)
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return schema


# Per-dataset feature-collection filtering (OGC Features Part 3)
#
# The Records collection above filters ORM columns through a static
# FIELD_MAPPING. Feature collections filter *arbitrary per-dataset data
# tables*, so the mapping is built per request from the live table schema and
# the resulting SQLAlchemy expression is compiled into a parameterized SQL
# fragment that features.service.get_features() appends to its WHERE clauses.
# Identifiers only ever come from the live schema vetted by
# _FEATURE_QUERYABLE_NAME_RE; values only ever travel as bind parameters.

# The compiled fragment quotes any name that needs it ("Zone"), so ASCII
# letters of either case are safe. Anything else stays out: a colon inside
# text() reads as a bind parameter even when quoted (Socrata ships ':id'), and
# the bind rename below would match it too.
_FEATURE_QUERYABLE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,62}$")

# Cap caller filter size before parsing: deeply nested cql2-json otherwise
# recurses arbitrarily and un-indexed predicates cost per byte anyway.
MAX_FEATURE_FILTER_LENGTH = 10_000

# Ceiling on COMPILED binds, which the character cap above
# doesn't bound usefully. render_postcompile=True expands IN to one bind
# per member, so the shortest members (one digit + separator) reach 4,995
# binds inside a 9,998-character filter, measured. Each bind costs a
# BindParameter, a wire parameter, and a term in the predicate.
#
# 1,000 sits well above what QGIS/pygeoapi emit (bbox, datetime, simple
# attribute predicates, no long IN lists); a realistic-identifier list
# hits the character cap around 2,000 members anyway.
MAX_FEATURE_FILTER_BINDS = 1_000

# One compiled scanner for the whole bind rename: a per-bind ``re.subn`` is N
# passes over an O(N) string, which an anonymous caller could turn into
# seconds of blocking. ``(?<!:)`` skips ``::casts``. The greedy ``\w+``
# consumes the whole identifier, so ``:param_1`` can't match the leading half
# of ``:param_10``. A name that is not a compiled bind is handed back as is.
_BIND_NAME_RE = re.compile(r"(?<!:):(\w+)")

# A run of ANDs or ORs inside MAX_FEATURE_FILTER_LENGTH can still pass the
# interpreter recursion limit: ``a=1 OR `` is 8 chars, so a 10,000-char filter
# reaches ~1,250 terms against a default limit of 1,000. RecursionError
# subclasses RuntimeError, so it escapes every ValueError-only except clause;
# each recursive walk raises it through this coded 400.
_FILTER_TOO_DEEP_DETAIL = "Invalid CQL2 expression: filter nests too deeply"
# SQLAlchemy compiles the filter after these guards, so depth is checked at parse.
MAX_FILTER_DEPTH = 50
# Each test of a catalog record's extent compiles its own visibility subquery.
MAX_GEOMETRY_TESTS = 20
# GeoJSON advises against nesting collections at all.
MAX_COLLECTION_DEPTH = 5

_GEOMETRY_MARKER = "geometry"

# Postgres type -> JSON Schema fragment for the queryables document. A column
# whose type is absent here is not filterable and is omitted from queryables.
_PG_TYPE_TO_SCHEMA: dict[str, dict] = {
    "text": {"type": "string"},
    "character varying": {"type": "string"},
    "character": {"type": "string"},
    "smallint": {"type": "integer"},
    "integer": {"type": "integer"},
    "bigint": {"type": "integer"},
    "real": {"type": "number"},
    "double precision": {"type": "number"},
    "numeric": {"type": "number"},
    "boolean": {"type": "boolean"},
    "date": {"type": "string", "format": "date"},
    "timestamp without time zone": {"type": "string", "format": "date-time"},
    "timestamp with time zone": {"type": "string", "format": "date-time"},
    "uuid": {"type": "string", "format": "uuid"},
}

_STRING_PG_TYPES = {"text", "character varying", "character"}
_INTEGER_PG_TYPES = {"smallint", "integer", "bigint"}
_NUMBER_PG_TYPES = {"real", "double precision", "numeric"}
_TEMPORAL_PG_TYPES = {
    "date",
    "timestamp without time zone",
    "timestamp with time zone",
}


def feature_queryable_columns(
    column_info: list[dict], geometry_type: str | None
) -> dict[str, str]:
    """Map queryable property name -> postgres type for one feature table.

    ``column_info`` rows come from the live schema
    (CatalogPort.get_column_info), NOT from the stored Dataset.column_info —
    same authority rule as live_property_columns: stored metadata
    can drift from the table on re-upload, and the filter's allowed set must
    match what the SQL will see.

    The spatial ``geometry`` queryable wins over any attribute column
    literally named ``geometry`` (the attribute becomes non-filterable).
    """
    out: dict[str, str] = {}
    for col in column_info:
        name = col.get("name")
        pg_type = col.get("type")
        if (
            isinstance(name, str)
            and pg_type in _PG_TYPE_TO_SCHEMA
            and _FEATURE_QUERYABLE_NAME_RE.match(name)
        ):
            out[name] = pg_type
    if geometry_type:
        out[_GEOMETRY_MARKER] = _GEOMETRY_MARKER
    return out


def build_feature_queryables_response(
    dataset_id: str,
    title: str | None,
    queryables: dict[str, str],
    public_api_url: str,
) -> dict:
    """JSON Schema queryables document for one feature collection (Part 3).

    ``additionalProperties: false`` is deliberate: it is the Part 3 lever that
    makes rejecting filters on non-queryable properties (400) spec-conformant.
    """
    props: dict[str, dict] = {}
    for name, pg_type in sorted(queryables.items()):
        if pg_type == _GEOMETRY_MARKER:
            props[name] = {
                "description": "Feature geometry",
                "format": "geometry-any",
            }
        else:
            props[name] = dict(_PG_TYPE_TO_SCHEMA[pg_type])
    schema: dict = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": build_url(
            f"/collections/{dataset_id}/queryables", base_url=public_api_url
        ),
        "type": "object",
        "properties": props,
        "additionalProperties": False,
    }
    if title:
        schema["title"] = title
    return schema


def _is_finite_number(value) -> bool:
    """True for a finite int/float; False for NaN/Infinity and for integers
    too large for a C double (math.isfinite raises
    OverflowError on those, which would 500 on caller input)."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def _finite_coords(obj) -> bool:
    if isinstance(obj, (list, tuple)):
        return all(_finite_coords(o) for o in obj)
    return _is_finite_number(obj)


def _finite_geojson(geom) -> bool:
    """True when every coordinate in a GeoJSON geometry dict is finite.

    The JSON normalizer returns geometry dicts verbatim, so a NaN coordinate
    would otherwise compile to a degenerate geometry that silently matches
    nothing.
    """
    if not isinstance(geom, dict):
        return False
    for sub in geom.get("geometries", []):
        if not _finite_geojson(sub):
            return False
    return _finite_coords(geom.get("coordinates", []))


def _bbox_ring(minx, miny, maxx, maxy) -> list:
    return [
        [
            [minx, miny],
            [maxx, miny],
            [maxx, maxy],
            [minx, maxy],
            [minx, miny],
        ]
    ]


def _bbox_geometry(minx, miny, maxx, maxy) -> dict:
    """GeoJSON geometry for a BBox literal.

    Minx > maxx is a legal antimeridian-crossing box (same
    convention as ``bbox=``) — split at the dateline into a MultiPolygon
    (mirroring get_features()) rather than inverting it into nearly the
    whole globe as one rectangle would. Non-finite coordinates and
    inverted latitude bounds are rejected rather than built into a
    silently wrong geometry; degenerate boxes (equal bounds) become a
    point/line instead of a zero-area ring PostGIS may reject.
    """
    for v in (minx, miny, maxx, maxy):
        if not _is_finite_number(v):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="BBox coordinates must be finite numbers",
            )
    if miny > maxy:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="BBox miny must be less than or equal to maxy",
        )
    if minx > maxx:
        if miny == maxy or minx == 180 or maxx == -180:
            # A crossing box with a zero-dimension half would need mixed
            # geometry types; an equivalent non-crossing box expresses it.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "degenerate antimeridian-crossing BBox is not supported; "
                    "use a non-crossing box or two filters"
                ),
            )
        return {
            "type": "MultiPolygon",
            "coordinates": [
                _bbox_ring(minx, miny, 180, maxy),
                _bbox_ring(-180, miny, maxx, maxy),
            ],
        }
    if minx == maxx and miny == maxy:
        return {"type": "Point", "coordinates": [minx, miny]}
    if minx == maxx or miny == maxy:
        return {
            "type": "LineString",
            "coordinates": [[minx, miny], [maxx, maxy]],
        }
    return {"type": "Polygon", "coordinates": _bbox_ring(minx, miny, maxx, maxy)}


# datetime.fromisoformat alone takes more than CQL2 clients mean: any character
# between the date and the time, so a count of milliseconds reads as a date.
_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?: ?(?:Z|[+-]\d{2}(?::?\d{2})?))?)?",
    re.ASCII | re.IGNORECASE,
)


def _read_timestamp(value: str) -> datetime:
    if not _TIMESTAMP_RE.fullmatch(value):
        raise ValueError("a timestamp must be a full date, or a date and time")
    # fromisoformat refuses a space before the offset after a short fraction.
    return read_timestamp(re.sub(" (?=[Z+-])", "", value.upper()))


def _json_interval(ends: Any) -> Any:
    from pygeofilter.util import parse_date, parse_duration
    from pygeofilter.values import Interval

    def read(end: str) -> date | timedelta | None:
        if end == "..":
            return None
        for reader in (parse_date, parse_duration):
            try:
                return reader(end)
            except ValueError:
                continue
        return _read_timestamp(end)

    if not isinstance(ends, list) or len(ends) != 2:
        raise ValueError("an interval takes two ends")
    return Interval(read(ends[0]), read(ends[1]))


def _normalize_cql2_json(node):
    """Rewrite final-spec (21-065r2) JSON shapes pygeofilter 0.4.0 mis-parses.

    Verified against the vendored parser:
    - ``between``: the spec defines flat 3-element ``args``; the parser reads
      the draft nested ``[expr, [low, high]]`` and TypeErrors on the flat form.
    - ``{"bbox": [...]}``: the parser unpacks GeoJSON bbox order into
      ``values.Envelope(x1, x2, y1, y2)``, scrambling axes so the SQLAlchemy
      backend renders a silently wrong polygon. Rewritten to an explicit
      GeoJSON Polygon, which renders correctly via parse_geometry.
    - ``{"timestamp": ...}`` and ``{"interval": [...]}``: the parser reads them
      with a natural-language date library, whose cost grows steeply with the
      length of the string. Here each is a full date, or a date and time.
    """
    from pygeofilter.values import Geometry

    if isinstance(node, list):
        return [_normalize_cql2_json(n) for n in node]
    if not isinstance(node, dict):
        return node
    if "type" in node and "coordinates" in node:
        # A GeoJSON geometry may carry the optional
        # ``bbox`` member; it is metadata, not a BBox literal — rewriting it
        # would silently replace the shape with its bounding rectangle. Wrapped
        # here, because the parser would read a plain dict's ``filter`` member, or
        # a function's arguments, without the rewriting below.
        return Geometry(node)
    if node.get("type") == "GeometryCollection":
        raise ValueError("a geometry collection can only be written in CQL2 text")
    if "bbox" in node:
        bbox = node["bbox"]
        if not (
            isinstance(bbox, list)
            and len(bbox) in (4, 6)
            and all(_is_finite_number(v) and not isinstance(v, bool) for v in bbox)
        ):
            raise ValueError("a bbox takes four or six finite numbers")
        if len(bbox) == 6:  # 3D bbox: Z bounds are ignored, like parse_bbox
            bbox = [bbox[0], bbox[1], bbox[3], bbox[4]]
        return _bbox_geometry(*bbox)
    if isinstance(node.get("timestamp"), str):
        return _read_timestamp(node["timestamp"])
    if "interval" in node:
        return _json_interval(node["interval"])
    out = {k: _normalize_cql2_json(v) for k, v in node.items()}
    args = out.get("args")
    if out.get("op") == "between" and isinstance(args, list) and len(args) == 3:
        out["args"] = [args[0], [args[1], args[2]]]
    return out


def _rewrite_text_bbox_literals(node):
    """Rewrite cql2-text ``BBOX(minx,miny,maxx,maxy)`` geometry literals.

    The text grammar only knows BBOX as the legacy 5-argument
    *predicate*, so a Part 3 BBox literal inside e.g. S_INTERSECTS parses as a
    generic ``Function("bbox", [4 numbers])`` that the SQLAlchemy backend
    KeyErrors on. Rewrite it to a Polygon literal. Anything else is left
    untouched for validation to reject.
    """
    from pygeofilter import ast as pgf_ast
    from pygeofilter import values as pgf_values

    if isinstance(node, (list, tuple)):
        return type(node)(_rewrite_text_bbox_literals(n) for n in node)
    if isinstance(node, pgf_ast.Function) and str(node.name).lower() == "bbox":
        args = node.arguments
        if len(args) == 4 and all(
            isinstance(a, (int, float)) and not isinstance(a, bool) for a in args
        ):
            return pgf_values.Geometry(_bbox_geometry(*args))
        return node
    if isinstance(node, pgf_ast.BBox) and node.crs is None:
        # The legacy BBOX(prop, ...) predicate renders a
        # planar rectangle upstream, inverting antimeridian-crossing boxes.
        # Route it through the same split geometry as the BBox literal.
        return pgf_ast.GeometryIntersects(
            node.lhs,
            pgf_values.Geometry(
                _bbox_geometry(node.minx, node.miny, node.maxx, node.maxy)
            ),
        )
    if isinstance(node, pgf_ast.Node):
        for field, value in vars(node).items():
            setattr(node, field, _rewrite_text_bbox_literals(value))
    return node


def _require_attribute(node, queryables: dict[str, str], errors: list[str]):
    """Return the pg type of an Attribute node, recording an error otherwise."""
    from pygeofilter import ast as pgf_ast

    if not isinstance(node, pgf_ast.Attribute):
        errors.append("predicate operand must be a property name")
        return None
    pg_type = queryables.get(node.name)
    if pg_type is None:
        errors.append(f"unknown or non-filterable property {node.name!r}")
    return pg_type


def _checked_temporal(value, pg_type: str, errors: list[str]):
    """``_checked_value`` for a date or timestamp property."""
    if not isinstance(value, (date, datetime)):
        errors.append(
            f"property typed {pg_type!r} needs a DATE('...')/TIMESTAMP('...') "
            'literal (cql2-json: {"date"/"timestamp": ...})'
        )
    elif (
        pg_type == "timestamp without time zone"
        and isinstance(value, datetime)
        and value.tzinfo is not None
    ):
        try:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        except OverflowError:
            errors.append(f"{value.isoformat()} is outside the supported years in UTC")
    elif pg_type == "timestamp with time zone":
        # Naive values bind in the database session's TimeZone; pin UTC.
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        if not isinstance(value, datetime):
            return datetime.combine(value, time.min, tzinfo=timezone.utc)
    return value


def _checked_uuid(value, errors: list[str]):
    """``_checked_value`` for a uuid property: the canonical string form.

    A string, not a UUID: pygeofilter's evaluator has no handler for UUID
    objects, so ``compile_feature_cql2_ast`` converts it at bind time.
    """
    if isinstance(value, str):
        try:
            return str(uuid.UUID(value))
        except ValueError:
            pass
    errors.append(f"literal {value!r} is not a uuid")
    return value


def _checked_value(value, pg_type: str | None, errors: list[str]):
    """Type-check a literal against a property's pg type; return it normalized.

    Catching type mismatches here turns the mainline user typo (``name > 5``
    on a text column) into a 400 naming the mismatch, instead of a database
    error surfacing as a misleading 503/500. Also normalizes
    tz-aware datetime literals for timestamp-without-tz columns, which asyncpg
    would otherwise refuse at bind time.
    """
    from pygeofilter import ast as pgf_ast

    if isinstance(value, pgf_ast.Node):
        errors.append("nested expressions are not supported in comparisons")
        return value
    if pg_type is None:
        return value  # the attribute side already recorded an error
    if pg_type in _TEMPORAL_PG_TYPES:
        return _checked_temporal(value, pg_type, errors)
    if pg_type == "uuid":
        return _checked_uuid(value, errors)
    if pg_type in _STRING_PG_TYPES:
        ok = isinstance(value, str)
    elif pg_type in _INTEGER_PG_TYPES:
        # An out-of-range literal raises inside the driver's encode path
        # rather than comparing, so the bound is the column's OWN width,
        # read from the same table the property-filter path uses.
        # `cat = 2147483648` on an integer column is a legal int4/int8
        # comparison no stored value can satisfy, so it would answer 200 with
        # zero features instead of saying the literal was out of
        # range.
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif pg_type in _NUMBER_PG_TYPES:
        # Python's JSON decoder accepts NaN/Infinity tokens; `height <
        # Infinity` would otherwise match every finite row instead of being
        # rejected as an invalid filter.
        ok = (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and _is_finite_number(value)
        )
    elif pg_type == "boolean":
        ok = isinstance(value, bool)
    else:  # geometry marker in a scalar position
        ok = False
    if not ok:
        errors.append(
            f"literal {value!r} does not match the property's {pg_type!r} type"
        )
        return value
    try:
        check_pg_value_range(pg_type, value)
    except ValueError as exc:
        errors.append(f"literal {value!r} {exc}")
    return value


def _validate_scalar_predicate(node, queryables: dict[str, str], errors: list[str]):
    """Comparison / BETWEEN / LIKE / IN / IS NULL over attribute columns."""
    from pygeofilter import ast as pgf_ast

    geom_error = "geometry needs a spatial predicate (e.g. S_INTERSECTS)"
    if isinstance(node, pgf_ast.Comparison):
        lhs_attr = isinstance(node.lhs, pgf_ast.Attribute)
        rhs_attr = isinstance(node.rhs, pgf_ast.Attribute)
        if not lhs_attr and not rhs_attr:
            errors.append("comparison must reference a property")
            return
        lhs_t = _require_attribute(node.lhs, queryables, errors) if lhs_attr else None
        rhs_t = _require_attribute(node.rhs, queryables, errors) if rhs_attr else None
        if _GEOMETRY_MARKER in (lhs_t, rhs_t):
            errors.append(geom_error)
        elif lhs_attr and not rhs_attr:
            node.rhs = _checked_value(node.rhs, lhs_t, errors)
        elif rhs_attr and not lhs_attr:
            node.lhs = _checked_value(node.lhs, rhs_t, errors)
        # property-to-property comparisons pass through; the execute-time
        # guard maps an incomparable pair to 400.
    elif isinstance(node, pgf_ast.Between):
        pg_type = _require_attribute(node.lhs, queryables, errors)
        if pg_type == _GEOMETRY_MARKER:
            errors.append(geom_error)
            return
        node.low = _checked_value(node.low, pg_type, errors)
        node.high = _checked_value(node.high, pg_type, errors)
    elif isinstance(node, pgf_ast.Like):
        pg_type = _require_attribute(node.lhs, queryables, errors)
        if pg_type is not None and pg_type not in _STRING_PG_TYPES:
            errors.append("LIKE only applies to string properties")
        if not isinstance(node.pattern, str):
            errors.append("LIKE pattern must be a string")
    elif isinstance(node, pgf_ast.In):
        pg_type = _require_attribute(node.lhs, queryables, errors)
        if pg_type == _GEOMETRY_MARKER:
            errors.append(geom_error)
            return
        node.sub_nodes = [
            _checked_value(sub, pg_type, errors) for sub in node.sub_nodes
        ]
    else:  # IsNull
        _require_attribute(node.lhs, queryables, errors)


def _validate_spatial_predicate(node, queryables: dict[str, str], errors: list[str]):
    """S_* binary predicates and the legacy BBOX(prop, ...) predicate."""
    from pygeofilter import ast as pgf_ast
    from pygeofilter import values as pgf_values

    if isinstance(node, pgf_ast.BBox):
        # crs-less BBox predicates were rewritten to S_INTERSECTS above; only
        # a crs-qualified form reaches here, and only CRS84 boxes are defined.
        errors.append("BBOX with an explicit CRS is not supported")
        return
    attr_side, literal_side = node.lhs, node.rhs
    if isinstance(literal_side, pgf_ast.Attribute) and not isinstance(
        attr_side, pgf_ast.Attribute
    ):
        attr_side, literal_side = literal_side, attr_side
    pg_type = _require_attribute(attr_side, queryables, errors)
    if pg_type is not None and pg_type != _GEOMETRY_MARKER:
        errors.append(
            "spatial predicates apply to the geometry property"
            if _GEOMETRY_MARKER in queryables
            else "this collection has no geometry"
        )
    if not isinstance(literal_side, (pgf_values.Geometry, pgf_values.Envelope)):
        errors.append(
            "spatial predicates need a geometry literal (WKT, BBOX or GeoJSON)"
        )
    elif isinstance(literal_side, pgf_values.Geometry) and not _finite_geojson(
        literal_side.geometry
    ):
        errors.append("geometry literal coordinates must be finite numbers")


def _validate_feature_filter_node(node, queryables: dict[str, str], errors: list[str]):
    """Whitelist walk: every supported predicate shape is handled explicitly.

    Anything unlisted (functions, arithmetic, arrays, S_DWITHIN/S_BEYOND with
    its inverted upstream unit math, T_* predicates with their collapsed
    BETWEEN semantics) is rejected up front, so only constructs with tests
    behind the advertised conformance classes ever reach SQL.
    """
    from pygeofilter import ast as pgf_ast

    if isinstance(node, (pgf_ast.And, pgf_ast.Or)):
        _validate_feature_filter_node(node.lhs, queryables, errors)
        _validate_feature_filter_node(node.rhs, queryables, errors)
    elif isinstance(node, pgf_ast.Not):
        _validate_feature_filter_node(node.sub_node, queryables, errors)
    elif isinstance(
        node,
        (pgf_ast.Comparison, pgf_ast.Between, pgf_ast.Like, pgf_ast.In, pgf_ast.IsNull),
    ):
        _validate_scalar_predicate(node, queryables, errors)
    elif isinstance(node, pgf_ast.SpatialDistancePredicate):
        errors.append("S_DWITHIN/S_BEYOND are not supported")
    elif isinstance(node, pgf_ast.Relate):
        errors.append("RELATE is not supported")
    elif isinstance(node, (pgf_ast.SpatialComparisonPredicate, pgf_ast.BBox)):
        _validate_spatial_predicate(node, queryables, errors)
    elif isinstance(node, pgf_ast.TemporalPredicate):
        errors.append(
            "temporal predicates (T_*) are not supported; use >=/<= comparisons "
            "on date/timestamp properties"
        )
    else:
        errors.append(f"unsupported expression: {type(node).__name__}")


def _quote_single_char_attributes(expr: str) -> str:
    """Double-quote lone single-letter identifiers in a cql2-text filter.

    pygeofilter's unquoted-attribute token needs at least two
    characters, so a conforming client filtering on a common GIS column
    like ``x`` gets a parse error even though queryables advertises it —
    ``"x"`` parses fine, so quote the bare form. String literals and quoted
    names are held out verbatim; outside them a lone letter can only be an
    identifier (keywords/functions/units are longer, ``1e5``-style exponents
    are protected by the lookarounds). Dotted names are left alone.
    """
    # The last branch takes an unterminated string whole, so its letters aren't quoted.
    parts = re.split(rf"(\"[^\"]*\"|{STRING_LITERAL}|'[\s\S]*)", expr)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r'(?<![\w".])([A-Za-z])(?![\w".(])', r'"\1"', parts[i])
    return "".join(parts)


def parse_feature_cql2(filter_expr: str, filter_lang: str) -> Any:
    """Length-cap, parse, and shim-rewrite a feature-collection filter.

    Split from compilation so the router can
    order its checks precisely: a parse failure is the caller's bug and 400s
    with no database access at all; table availability (503) is checked next;
    only then does schema-dependent validation/compilation run.
    """
    if len(filter_expr) > MAX_FEATURE_FILTER_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(f"filter exceeds the {MAX_FEATURE_FILTER_LENGTH}-character limit"),
        )
    if filter_lang == "cql2-text":
        filter_expr = _quote_single_char_attributes(filter_expr)
    ast_root = parse_cql2_filter(filter_expr, filter_lang)
    try:
        with _malformed_filter_is_400():
            return _rewrite_text_bbox_literals(ast_root)
    except RecursionError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_FILTER_TOO_DEEP_DETAIL,
        )


def compile_feature_cql2(
    filter_expr: str,
    filter_lang: str,
    queryables: dict[str, str],
) -> tuple[str, dict]:
    """Parse + compile in one step (kept for callers that need no ordering)."""
    return compile_feature_cql2_ast(
        parse_feature_cql2(filter_expr, filter_lang), queryables
    )


def _refuse_unsupported_filter(ast_root: Any, queryables: dict[str, str]) -> None:
    """Run the whitelist walk and turn anything it refuses into a 400.

    A function rather than an inline block so both refusals the walk can
    produce -- the collected ``errors`` and the RecursionError a filter nested
    past the interpreter limit raises out of the walk itself -- leave through
    one place.
    """
    errors: list[str] = []
    try:
        _validate_feature_filter_node(ast_root, queryables, errors)
    except RecursionError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_FILTER_TOO_DEEP_DETAIL,
        )
    if errors:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported CQL2 filter: " + "; ".join(sorted(set(errors))),
        )


def compile_feature_cql2_ast(
    ast_root: Any,
    queryables: dict[str, str],
    *,
    bind_prefix: str = "cql2",
) -> tuple[str, dict]:
    """Compile a parsed CQL2 AST into a (sql_fragment, bind_params) pair.

    The fragment references only unqualified, live-schema-vetted column names
    (bare ``sqlalchemy.column()`` — a table-qualified column would not resolve
    against the ``t`` alias both feature queries use) and carries every value
    as a ``:<bind_prefix>_N`` bind parameter, so it can be appended verbatim
    to get_features()'s WHERE clauses inside ``text()``. Distinct prefixes let
    fragments compiled for different tables share one statement.

    Raises HTTPException(400) on any unsupported or type-mismatched filter.
    """
    from geoalchemy2 import Geometry
    from pygeofilter.backends.sqlalchemy import to_filter
    from sqlalchemy import column as sa_column
    from sqlalchemy import types as sa_types
    from sqlalchemy.dialects import postgresql

    with _malformed_filter_is_400():
        _refuse_unsupported_filter(ast_root, queryables)

    # The asyncpg dialect casts every bind to its
    # SQLAlchemy type ($1::FLOAT ...), and a float8-cast bind against a REAL
    # column promotes the stored float4 for comparison — 0.1::real =
    # 0.1::float8 is FALSE. NUMERIC through float8 loses precision the same
    # way. Each numeric family therefore keeps its own database type, and
    # the compiled bind types are carried into execution (see the returned
    # BindParameter list).
    sa_type_for_pg = {
        **{t: sa_types.Text() for t in _STRING_PG_TYPES},
        **{t: sa_types.BigInteger() for t in _INTEGER_PG_TYPES},
        "real": sa_types.REAL(),
        "double precision": sa_types.Float(),
        "numeric": sa_types.Numeric(),
        "boolean": sa_types.Boolean(),
        "date": sa_types.Date(),
        "timestamp without time zone": sa_types.DateTime(),
        "timestamp with time zone": sa_types.DateTime(timezone=True),
        # A native uuid bind compiles to ``:name::UUID``, and text() does not
        # read a name followed by a colon as a parameter.
        "uuid": sa_types.Uuid(native_uuid=False),
    }
    field_mapping = {}
    for name, pg_type in queryables.items():
        if pg_type == _GEOMETRY_MARKER:
            field_mapping[name] = sa_column("geom_4326", Geometry(srid=4326))
        else:
            field_mapping[name] = sa_column(name, sa_type_for_pg[pg_type])

    try:
        sa_filter = to_filter(ast_root, field_mapping, undefined_as_null=False)
        compiled = sa_filter.compile(
            dialect=postgresql.dialect(paramstyle="named"),
            compile_kwargs={"render_postcompile": True},
        )
    except HTTPException:
        raise
    except (
        Exception
    ) as e:  # broad: same contract as apply_cql2_filter — 400 on caller input
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=_translation_detail(e)
        )

    from sqlalchemy import bindparam

    sql = str(compiled)
    params = list(compiled.params.items())
    if len(params) > MAX_FEATURE_FILTER_BINDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"filter expands to more than {MAX_FEATURE_FILTER_BINDS} parameters"
            ),
        )

    binds: list = []
    # The rendered replacement per compiled bind name, applied in the single pass
    # below so the rename cost doesn't grow with the square of the bind count.
    rendered: dict[str, str] = {}
    for i, (key, value) in enumerate(params):
        new_key = f"{bind_prefix}_{i}"
        # Keep the compiled bind's SQLAlchemy type so
        # execution doesn't re-infer it from the Python value. A
        # render_postcompile-expanded IN member is named <base>_<n>; its
        # BindParameter lives under the base key. (Explicit None checks: a
        # BindParameter defines no truthiness.)
        bp = compiled.binds.get(key)
        if bp is None:
            bp = compiled.binds.get(re.sub(r"_\d+$", "", key))
        if bp is not None and isinstance(bp.type, sa_types.REAL):
            # Same float8-cast promotion as above (the asyncpg dialect renders the same
            # ::FLOAT cast for REAL; verified against 2.0.52). An explicit outer cast is
            # constant-folded at plan time, so the comparison happens in float4 and stays
            # index-friendly.
            rendered[key] = f"CAST(:{new_key} AS REAL)"
        else:
            rendered[key] = f":{new_key}"
        if (
            bp is not None
            and isinstance(bp.type, sa_types.Numeric)
            and not isinstance(bp.type, sa_types.Float)
            and isinstance(value, float)
        ):
            # Binding the float raw sends its full
            # binary expansion (19.99 -> 19.98999...) into the NUMERIC
            # comparison; the decimal text form is what the caller wrote.
            # (Done here, not in the AST walk — pygeofilter's evaluator has
            # no handler for Decimal literals. Note Float subclasses Numeric
            # and REAL subclasses Float, hence the isinstance pair.)
            value = Decimal(str(value))
        bind_type = bp.type if bp is not None else None
        if isinstance(bind_type, sa_types.Uuid):
            # Compiled non-native (see sa_type_for_pg), executed native.
            bind_type = sa_types.Uuid()
            value = uuid.UUID(value)
        binds.append(
            bindparam(new_key, value, type_=bind_type)
            if bind_type is not None
            else bindparam(new_key, value)
        )

    if rendered:
        # ONE scan. re.sub never rescans what a replacement emitted, so a new
        # ``:cql2_N`` name cannot be re-matched by a later bind.
        seen: dict[str, int] = {}

        def _rename(match: re.Match) -> str:
            key = match.group(1)
            replacement = rendered.get(key)
            if replacement is None:
                return match.group(0)
            seen[key] = seen.get(key, 0) + 1
            return replacement

        sql = _BIND_NAME_RE.sub(_rename, sql)
        # Every compiled bind must appear in the rendered statement exactly once, or
        # the fragment is not safe to append and the request is refused.
        if any(seen.get(key, 0) != 1 for key in rendered):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid CQL2 expression: parameter rendering failed",
            )
    return f"({sql})", binds
