"""Feature query service: paginated GeoJSON features from PostGIS data tables."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from shapely import to_geojson
from shapely.errors import GEOSException
from shapely.geometry import shape as shapely_shape
from shapely.geometry.base import BaseGeometry
from shapely.validation import explain_validity
from sqlalchemy import bindparam, func, select, text
from sqlalchemy import types as sa_types
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.feature_ids import GID_UNUSABLE_SQL
from app.core.db.sqlstate import TABLE_ABSENT, WRONG_OBJECT_TYPE, sqlstate
from app.core.db.pg_ranges import (
    INT8_MAX,
    INT8_MIN,
    check_int8_range,
    check_pg_value_range,
)
from app.core.geo import seam_extent_wkt_for_table
from app.modules.catalog.features.idempotency import (  # noqa: F401 - façade for other domains
    current_table_oid,
)
from app.platform.extensions import get_catalog_port
from app.platform.sql_text import quote_ident_for_text
from app.platform.timestamptz_text import utc_timestamptz_text

if TYPE_CHECKING:
    from app.modules.catalog.datasets.domain.models import Dataset

_COLUMN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _parse_int(raw: str) -> int:
    # The per-type bound is applied by check_pg_value_range,
    # which knows whether the column is int2, int4 or int8.
    return int(raw)


def _parse_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("must be a finite number")
    return value


def _parse_decimal(raw: str) -> Decimal:
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("must be a decimal number") from exc
    if not value.is_finite():
        raise ValueError("must be a finite number")
    return value


_BOOLEAN_LITERALS = {
    "true": True,
    "t": True,
    "yes": True,
    "y": True,
    "1": True,
    "false": False,
    "f": False,
    "no": False,
    "n": False,
    "0": False,
}


def _parse_bool(raw: str) -> bool:
    try:
        return _BOOLEAN_LITERALS[raw.strip().lower()]
    except KeyError as exc:
        raise ValueError("must be true or false") from exc


def _parse_naive_timestamp(raw: str) -> datetime:
    # A `timestamp without time zone` column cannot be compared with an aware
    # value: asyncpg refuses it at bind time. Normalize to UTC, the same
    # narrowing standards/ogc/filtering.py applies to CQL2 literals.
    value = datetime.fromisoformat(raw)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


# Pair each parser with its database bind type so non-text comparisons match
# the types advertised by queryables.
_PROPERTY_FILTER_BINDS: dict[str, tuple[Callable[[str], Any], Any]] = {
    "text": (str, sa_types.Text()),
    "character varying": (str, sa_types.Text()),
    "character": (str, sa_types.Text()),
    "smallint": (_parse_int, sa_types.BigInteger()),
    "integer": (_parse_int, sa_types.BigInteger()),
    "bigint": (_parse_int, sa_types.BigInteger()),
    "real": (_parse_float, sa_types.REAL()),
    "double precision": (_parse_float, sa_types.Float()),
    "numeric": (_parse_decimal, sa_types.Numeric()),
    "boolean": (_parse_bool, sa_types.Boolean()),
    "date": (date.fromisoformat, sa_types.Date()),
    "timestamp without time zone": (_parse_naive_timestamp, sa_types.DateTime()),
    "timestamp with time zone": (
        datetime.fromisoformat,
        sa_types.DateTime(timezone=True),
    ),
}


def _property_filter_bind(param_name: str, column: str, pg_type: str | None, raw: str):
    """Return a typed BindParameter for one `column = value` filter, or None.

    None means "no mapping for this column type": the caller keeps today's raw
    string bind, and the routers classify whatever the database says about it.
    Raises ValueError, naming the property, when the value does not parse for
    the column's type — the caller's 400, not a database round trip.
    """
    mapping = _PROPERTY_FILTER_BINDS.get(pg_type or "")
    if mapping is None:
        return None
    parse, sa_type = mapping
    try:
        value = parse(raw)
        # In range for the COLUMN, not merely parseable as a
        # Python value — 1e100 against a real column or 2147483648 against
        # an integer column is a legal comparison no stored value can
        # satisfy, silently answering 200 with zero features otherwise.
        check_pg_value_range(pg_type or "", value)
    except (ValueError, TypeError) as exc:
        raise ValueError(
            f"Invalid value for property {column!r} (type {pg_type}): {exc}"
        ) from exc
    return bindparam(param_name, value, type_=sa_type)


# Maps GeoJSON geometry type to the set of compatible PostGIS geometry types.
# Single types are allowed into Multi columns (PostGIS promotes implicitly).
GEOJSON_TYPE_MAP: dict[str, set[str]] = {
    "Point": {"Point", "MultiPoint"},
    "MultiPoint": {"MultiPoint"},
    "LineString": {"LineString", "MultiLineString"},
    "MultiLineString": {"MultiLineString"},
    "Polygon": {"Polygon", "MultiPolygon"},
    "MultiPolygon": {"MultiPolygon"},
    # Storable in a generic GEOMETRY column (map presence is
    # enough) and in a typed GEOMETRYCOLLECTION column (the dataset check
    # constraint allows it); every other typed dataset reports a mismatch.
    # Nested collections are rejected earlier at the schema guard.
    "GeometryCollection": {"GeometryCollection"},
}


_MULTI_TYPES = {"MULTIPOINT", "MULTILINESTRING", "MULTIPOLYGON"}


class UnwritablePropertyError(ValueError):
    """A real column that the stricter feature-write name rules cannot address.

    Reject such names, including _notes and :id, to prevent silent data loss.
    """


class UnknownPropertyError(ValueError):
    """A property key that is not in the dataset's stored column list."""

    def __init__(self, columns: list[str]) -> None:
        super().__init__(f"Unknown property columns: {', '.join(columns)}")
        self.columns = columns


class FeatureNotFoundError(ValueError):
    """The addressed feature row does not exist."""


class RepeatedFeatureIdError(Exception):
    """A write by ``gid`` named an id that more than one row carries.

    A view's ``gid`` carries no constraint, so one id can name several rows.
    The write statement itself matches no row in that case.
    """

    def __init__(self, gids: list[int]) -> None:
        super().__init__("Nothing was changed: a feature id names more than one row.")
        self.gids = gids


def is_writable_feature_column(name: str) -> bool:
    """Whether the feature write path can address a column by this name.

    The canonical predicate: ``create_empty_dataset`` refuses to build a column
    that would fail it, and the write guards refuse to half-write one that
    already exists.
    """
    return bool(_COLUMN_NAME_RE.match(name))


def _reject_unknown_properties(
    properties: dict | None,
    column_info: list[dict],
    *,
    replaces_all: bool = False,
) -> None:
    """Raise if a property key names no real attribute column, or an unwritable one.

    A silently dropped unknown key is a PUT footgun (not
    written, and replace nulls the column) — reject as a 400 instead.

    A real but unwritable column is refused too. ``replaces_all``
    writes EVERY known column, so one unwritable column blocks the whole PUT.
    """
    allowed = {c["name"] for c in column_info}
    if properties:
        unknown = sorted(k for k in properties if k not in allowed)
        if unknown:
            raise UnknownPropertyError(unknown)
    named = allowed if replaces_all else {k for k in (properties or {}) if k in allowed}
    unwritable = sorted(n for n in named if not is_writable_feature_column(n))
    if unwritable:
        raise UnwritablePropertyError(
            f"Unwritable property columns: {', '.join(unwritable)}. "
            "A writable column name is at most 63 characters, starts with a "
            "lowercase letter, and holds only lowercase letters, digits and "
            "underscores."
        )


def _geometry_sql(dataset_geometry_type: str) -> str:
    """Return the SQL expression for geometry insertion.

    If the dataset column is a Multi* type, wrap with ST_Multi to promote
    single-part geometries. ST_Multi is a no-op on already-multi geometries.
    """
    base = "ST_GeomFromGeoJSON(:geojson)"
    if dataset_geometry_type.strip().upper() in _MULTI_TYPES:
        return f"ST_Multi({base})"
    return base


def _geom_write_exprs(
    dataset_geometry_type: str, dataset_srid: int | None
) -> tuple[str, str]:
    """SQL expressions for the (geom, geom_4326) write pair.

    GeoJSON is WGS84, so ST_GeomFromGeoJSON yields SRID 4326 — correct for
    geom_4326, but file-ingested layers keep their source CRS in `geom`, so
    writing 4326 there would violate the typmod. Transform when the
    dataset's actual SRID differs.
    """
    base = _geometry_sql(dataset_geometry_type)
    if dataset_srid and dataset_srid != 4326:
        return f"ST_Transform({base}, {int(dataset_srid)})", base
    return base, base


def parse_bbox(bbox: str | Sequence[float]) -> list[float]:
    """Parse a bbox into a 4-element ``[minx, miny, maxx, maxy]`` list.

    Accepts a comma-separated string or an already-split sequence (e.g. STAC
    POST bodies), 4 values (2D) or 6 (3D, Z ignored). Allows
    antimeridian-crossing boxes (minx > maxx) and degenerate ones
    (miny == maxy), per OGC/STAC's lower <= upper bbox convention. Raises
    ValueError on a bad value count or invalid latitude bounds.
    """
    if isinstance(bbox, str):
        parts = bbox.split(",")
        if len(parts) not in (4, 6):
            raise ValueError("bbox must have 4 or 6 comma-separated values")
        values = [float(p) for p in parts]
    else:
        values = [float(v) for v in bbox]
        if len(values) not in (4, 6):
            raise ValueError("bbox must have 4 or 6 values")
    # Reject NaN/Inf coordinates. Python's float() accepts "nan",
    # "inf", "-inf" (and JSON 1e400 parses to +Inf) — PostGIS handles these
    # inconsistently, risking malformed geometries. This is the single home
    # for the guard; do not let another copy grow elsewhere.
    for i, v in enumerate(values):
        if not math.isfinite(v):
            raise ValueError(
                f"bbox coordinate at index {i} is non-finite ({v!r}); "
                "only finite floats are accepted"
            )
    if len(values) == 6:
        # 3D bbox: extract 2D envelope (minx, miny, maxx, maxy)
        values = [values[0], values[1], values[3], values[4]]
    # Only validate latitude (lon wraps at antimeridian). Equality passes: the
    # spec bound is lower <= upper, and a degenerate box is a legal filter.
    if values[1] > values[3]:
        raise ValueError("bbox miny must be less than or equal to maxy")
    return values


async def live_property_columns(
    db: AsyncSession,
    table_name: str,
    *,
    only: list[str] | None = None,
) -> str:
    """Quoted select-list of the table's live columns minus gid/geom/geom_4326.

    `to_jsonb` serializes EVERY column first, and the
    geometry→jsonb cast raises on curved input in `geom` — projecting here
    keeps the cast from ever seeing it. Queries live schema, not
    `Dataset.column_info`, which can drift on re-upload. Names are
    quoted with `quote_ident_for_text`, so the list is valid only inside
    `text()`.
    ``only`` keeps just the named columns; an empty list keeps none. A
    timestamptz column is projected under its own name as the UTC text vector
    tiles carry, so a value reads the same on every route whatever the
    session's TimeZone.
    """
    allowed = None if only is None else set(only)
    columns = []
    for name, is_timestamptz, _ in await _table_columns(db, table_name):
        if name in ("gid", "geom", "geom_4326") or (
            allowed is not None and name not in allowed
        ):
            continue
        quoted = quote_ident_for_text(name)
        columns.append(
            f"{utc_timestamptz_text(quoted)} AS {quoted}" if is_timestamptz else quoted
        )
    return ", ".join(columns)


async def _table_columns(
    db: AsyncSession, table_name: str
) -> list[tuple[str, bool, bool]]:
    """The tenant-schema table's live columns in column order.

    Each comes with whether it is a timestamptz, and whether its type's text
    form can be far larger than its stored value (numeric and JSON, and arrays
    of them: `1e-16000` is stored in 10 bytes).
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    result = await db.execute(
        text(
            "SELECT a.attname, a.atttypid = 'timestamptz'::regtype, "
            "a.atttypid = ANY(ARRAY['numeric', 'numeric[]', 'json', 'json[]', "
            "'jsonb', 'jsonb[]']::regtype[]) "
            "FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = :tn "
            "AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"
        ).bindparams(schema=tenant_data_schema(current_tenant_var.get()), tn=table_name)
    )
    return [
        (name, bool(is_timestamptz), bool(text_sized))
        for name, is_timestamptz, text_sized in result.all()
    ]


async def _source_geom_is_geometry(db: AsyncSession, table_name: str) -> bool:
    """True when the table's `geom` column is a PostGIS geometry (not geography)."""
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    return bool(
        await db.scalar(
            text(
                "SELECT a.atttypid = 'geometry'::regtype FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = :tn "
                "AND a.attname = 'geom' AND a.attnum > 0 AND NOT a.attisdropped"
            ).bindparams(
                schema=tenant_data_schema(current_tenant_var.get()), tn=table_name
            )
        )
    )


async def live_column_names(db: AsyncSession, table_name: str) -> set[str]:
    """The data table's live column names, any relation kind; empty when it's missing."""
    return {name for name, _, _ in await _table_columns(db, table_name)}


async def unknown_property_detail(
    db: AsyncSession, error: UnknownPropertyError, table_name: str, *, registered: bool
) -> str:
    """The refusal text, plus the way out when the column was added after registration.

    Reads use the live table while writes check the stored column list, so a
    column added in SQL to a registered table is readable but not yet writable
    until a refresh re-reads the table.
    """
    detail = str(error)
    if not registered:
        return detail
    live = {name for name, *_ in await _table_columns(db, table_name)}
    present = [c for c in error.columns if c in live and is_writable_feature_column(c)]
    if not present:
        return detail
    return (
        f"{detail}. {', '.join(present)} exists in the table but not in "
        "GeoLens's column list; refresh the dataset to pick it up."
    )


async def feature_table_exists(db: AsyncSession, table_name: str) -> bool:
    """Whether the tenant-schema data table currently exists.

    ``get_column_info`` returns [] both for zero attribute
    columns and a MISSING table — callers need to tell those apart, since a
    missing table is the same retryable 503 the feature query paths report.
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    schema = tenant_data_schema(current_tenant_var.get())
    result = await db.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = :tn "
            "AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            # information_schema.tables' own visibility rule: a relation the
            # role holds no privilege on counts as missing.
            "AND (pg_has_role(c.relowner, 'USAGE') "
            "OR has_table_privilege(c.oid, 'SELECT, INSERT, UPDATE, DELETE, "
            "TRUNCATE, REFERENCES, TRIGGER') "
            "OR has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE, REFERENCES')))"
        ).bindparams(schema=schema, tn=table_name)
    )
    return bool(result.scalar_one())


async def feature_table_in_snapshot(db: AsyncSession, table_name: str) -> bool:
    """Whether ``db``'s snapshot sees the relation the name resolves to now.

    False for a table created after the snapshot, as a replacement's is: a
    read finds it by name and sees none of its rows. Call after the
    transaction's first read of the table, whose lock keeps the name on that
    relation until the transaction ends.
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    # `schema` is the name the tenant statement hook reads; see
    # lock_if_feature_ids_unique.
    result = await db.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_class c WHERE c.oid = to_regclass("
            "format('%I.%I', CAST(:schema AS text), CAST(:table AS text))))"
        ),
        {"schema": tenant_data_schema(current_tenant_var.get()), "table": table_name},
    )
    return bool(result.scalar_one())


async def lock_if_feature_ids_unique(db: AsyncSession, table_name: str) -> bool | None:
    """Lock the data table for the transaction; whether it has one row per ``gid``.

    ACCESS SHARE, held to the transaction's end, blocks the DDL that could
    change the answer (dropping the index, a rename, a rewrite) once taken.

    Registration's rule for a table's ``gid`` (``GID_UNUSABLE_SQL``), on a
    plain or partitioned table; any other kind, such as a view or a
    materialized view, is False. None when the table doesn't exist, or when
    the name now resolves to a table created after the read's snapshot, whose
    catalog row and rows that snapshot can't see.
    """
    quoted = get_catalog_port().quote_table(table_name)
    try:
        # A refused lock rolls back to the savepoint, leaving the read usable.
        async with db.begin_nested():
            # codeql[py/sql-injection] table identifier from quote_table, which validates it
            await db.execute(text(f"LOCK TABLE {quoted} IN ACCESS SHARE MODE"))
    except DBAPIError as exc:
        code = sqlstate(exc)
        if code in TABLE_ABSENT:
            return None
        # LOCK TABLE refuses a materialized view or a foreign table.
        if code == WRONG_OBJECT_TYPE:
            return False
        raise
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    # The schema travels as `schema`, a name the tenant statement hook reads,
    # so the lookup runs as the tenant's reader: the login has no schema USAGE.
    result = await db.execute(
        text(
            # codeql[py/sql-injection] GID_UNUSABLE_SQL is a constant; names are bound
            f"SELECT COALESCE(c.relkind IN ('r', 'p') AND a.attnum IS NOT NULL "
            f"AND NOT {GID_UNUSABLE_SQL}, false) "
            "FROM pg_class c LEFT JOIN pg_attribute a "
            "ON a.attrelid = c.oid AND a.attname = 'gid' AND NOT a.attisdropped "
            "WHERE c.oid = to_regclass("
            "format('%I.%I', CAST(:schema AS text), CAST(:table AS text)))"
        ),
        {"schema": tenant_data_schema(current_tenant_var.get()), "table": table_name},
    )
    unique = result.scalar_one_or_none()
    return None if unique is None else bool(unique)


async def get_feature_queryable_columns(
    db: AsyncSession, table_name: str
) -> list[dict]:
    """Live column name/type rows for Part 3 queryables and CQL2 filtering.

    Same live-schema authority rule as ``live_property_columns`` —
    the filterable set must match the table the SQL runs against, not the
    stored ``Dataset.column_info`` snapshot. The catalog port resolves the
    tenant schema itself when none is passed.
    """
    return await get_catalog_port().get_column_info(db, table_name)


async def _projected_row_source(
    db: AsyncSession,
    table_name: str,
    *,
    with_geometry: bool,
    only: list[str] | None = None,
    where_sql: str = "",
) -> str:
    """Render the projected FROM source feature readers serialize from.

    See ``live_property_columns`` for why the row is projected before
    ``to_jsonb``, and for ``only``. ``geom_4326`` rides along when the table
    is spatial so the geometry select keeps working. ``where_sql`` filters the
    base table aliased ``t``, where columns keep their stored types; the
    planner flattens the subquery, so index use is unchanged.
    """
    prop_cols = await live_property_columns(db, table_name, only=only)
    prop_sel = f", {prop_cols}" if prop_cols else ""
    geom_sel = ", geom_4326" if with_geometry else ""
    return (
        f"(SELECT gid{geom_sel}{prop_sel} "
        f"FROM {get_catalog_port().quote_table(table_name)} t {where_sql})"
    )


async def _property_filter_predicates(
    db: AsyncSession,
    table_name: str,
    property_filters: dict,
    allowed_columns: set[str],
) -> tuple[list[str], dict, list]:
    """Compose the `"col" = :prop_col` predicates for the property filters.

    Returns (where_clauses, raw_string_binds, typed_binds). The
    live schema decides how each value is typed, costing one
    information_schema round trip only when a filter is present.
    """
    live_types = {
        col["name"]: col.get("type")
        for col in await get_feature_queryable_columns(db, table_name)
        if isinstance(col.get("name"), str)
    }
    clauses: list[str] = []
    raw_binds: dict = {}
    typed_binds: list = []
    for col, val in property_filters.items():
        if col not in allowed_columns or not _COLUMN_NAME_RE.match(col):
            continue
        param_name = f"prop_{col}"
        clauses.append(f'"{col}" = :{param_name}')
        bind = _property_filter_bind(param_name, col, live_types.get(col), val)
        if bind is None:
            raw_binds[param_name] = val
        else:
            typed_binds.append(bind)
    return clauses, raw_binds, typed_binds


# Counting inside a LIMIT caps filtered-count cost instead of
# scaling O(N) per page. Exact up to this cap (100 OGC max-size pages);
# past it the planner's estimate answers (X-GeoLens-Number-Matched header).
_FILTERED_COUNT_CAP = 20_000


class PageFilter(NamedTuple):
    """A page's predicate on the base table aliased ``t``, with its binds."""

    sql: str
    binds: dict
    typed_binds: list


class FeaturePage(NamedTuple):
    """One page of features plus what the caller needs to paginate it.

    ``has_more`` exists because ``total`` may be the planner's
    estimate — a `next` link decided from ``offset + limit < total`` could
    drop mid-result-set. Answered by over-fetching one row, never the count.
    ``where`` is the page's filter, without its keyset cursor, or None.
    """

    rows: list[dict]
    total: int
    total_is_estimate: bool
    has_more: bool
    where: PageFilter | None = None


NUMBER_MATCHED_HEADER = "X-GeoLens-Number-Matched"


def number_matched_headers(total_is_estimate: bool) -> dict[str, str]:
    """Response headers saying how ``numberMatched`` was produced.

    OGC API Features has no response member for "this count is approximate",
    so the distinction rides on a header (in the CORS expose list).
    """
    return {NUMBER_MATCHED_HEADER: "estimated"} if total_is_estimate else {}


async def planner_row_estimate(
    db: AsyncSession, quoted_table: str, where_sql: str, binds: dict, apply_binds
) -> int:
    """The planner's row estimate for the filtered predicate, or 0.

    EXPLAIN without ANALYZE plans but does not run the statement, so this
    costs planning time, not a scan. Deliberately not wrapped in try/except:
    it plans the same predicate the data query just ran successfully, so a
    failure here belongs to the routers' existing error classes.
    """
    result = await db.execute(
        apply_binds(
            text(
                f"EXPLAIN (FORMAT JSON) SELECT 1 FROM {quoted_table} t {where_sql}"
            ).bindparams(**binds)
        )
    )
    payload = result.scalar_one()
    if isinstance(payload, (str, bytes)):
        payload = json.loads(payload)
    return int(payload[0]["Plan"]["Plan Rows"])


async def _bounded_total(
    db: AsyncSession, table_name: str, where_sql: str, binds: dict, apply_binds
) -> tuple[int, bool]:
    """Count the filtered rows, exactly up to `_FILTERED_COUNT_CAP`.

    Returns (total, total_is_estimate).
    """
    quoted = get_catalog_port().quote_table(table_name)
    capped_result = await db.execute(
        apply_binds(
            text(
                f"SELECT COUNT(*) FROM (SELECT 1 FROM {quoted} t {where_sql} "
                f"LIMIT :count_cap) s"
            ).bindparams(**binds, count_cap=_FILTERED_COUNT_CAP + 1)
        )
    )
    counted = int(capped_result.scalar_one())
    if counted <= _FILTERED_COUNT_CAP:
        return counted, False
    estimate = await planner_row_estimate(db, quoted, where_sql, binds, apply_binds)
    return max(counted, estimate), True


def _floor_estimated_total(
    total: int,
    *,
    total_is_estimate: bool,
    served: int,
    offset: int,
    has_more: bool,
) -> int:
    """Raise an estimated total to the rows the page can prove exist.

    Only when the total started as an estimate, and only to
    rows proven to exist — an EXACT count is never raised, an empty page
    proves nothing (flooring by offset + len(rows) would invent matches out
    of the offset alone), and a keyset page passes offset=0 since the query
    ignores it when after_gid is set.
    """
    if not total_is_estimate or served == 0:
        return total
    floor = offset + served + (1 if has_more else 0)
    return max(total, floor)


async def get_features(
    db: AsyncSession,
    table_name: str,
    *,
    limit: int = 10,
    offset: int = 0,
    bbox: list[float] | None = None,
    property_filters: dict | None = None,
    has_geometry: bool = True,
    allowed_columns: set[str] | None = None,
    include_geometry: bool = True,
    cached_feature_count: int | None = None,
    after_gid: int | None = None,
    cql2_where: str | None = None,
    cql2_binds: Sequence | None = None,
    ids_only: bool = False,
    sort: Sequence[tuple[str, bool]] = (),
) -> FeaturePage:
    """Fetch paginated features from a data table as GeoJSON-ready dicts.

    ``total_is_estimate`` is True past ``_FILTERED_COUNT_CAP``,
    and ``has_more`` (not ``total``) must drive pagination links.
    With ``ids_only`` each row holds only ``gid`` and ``size``, an estimate of
    its serialized bytes, for a caller that streams the page in
    ``feature_batches`` read with ``read_features_json``.
    ``cql2_where``/``cql2_binds`` must come from
    ``app.standards.ogc.filtering``, the only sanctioned
    producer of typed CQL2 binds. ``sort`` orders the page by (column,
    descending) keys, NULLs last, then by ``gid``; it needs ``ids_only`` and
    pages by ``offset``. Raises ValueError (400) on a bad property
    filter or an out-of-int8 pagination integer.
    """
    if sort and (not ids_only or after_gid is not None):
        raise TypeError("sort needs ids_only and offset paging")
    # Pagination integers reach the driver untyped, and FastAPI's
    # `int` has no upper bound. A value outside int8 can't be encoded at all
    # — asyncpg raises a bare DBAPIError (SQLSTATE 22000) from its encode
    # path — so refuse it here, where the message can name the parameter.
    check_int8_range("limit", limit)
    check_int8_range("offset", offset)
    if after_gid is not None:
        check_int8_range("after_gid", after_gid)

    # Build SELECT columns over the projected row (see live_property_columns
    # for why geom must never reach to_jsonb).
    with_geometry = has_geometry and include_geometry
    if with_geometry:
        select_cols = (
            "gid, ST_AsGeoJSON(geom_4326, 6)::json AS geometry, "
            "to_jsonb(t.*) - 'gid' - 'geom_4326' AS properties"
        )
    else:
        select_cols = "gid, NULL::json AS geometry, to_jsonb(t.*) - 'gid' AS properties"

    where_clauses: list[str] = []
    bind_values: dict = {}

    if bbox is not None and has_geometry:
        if bbox[0] > bbox[2]:
            # Antimeridian-crossing: split into two envelopes. ST_Intersects supplies
            # the index condition itself; a separate && would count its selectivity twice.
            where_clauses.append(
                "(ST_Intersects(geom_4326, ST_MakeEnvelope(:minx, :miny, 180, :maxy, 4326))"
                " OR ST_Intersects(geom_4326, ST_MakeEnvelope(-180, :miny, :maxx, :maxy, 4326)))"
            )
        else:
            where_clauses.append(
                "ST_Intersects(geom_4326, ST_MakeEnvelope(:minx, :miny, :maxx, :maxy, 4326))"
            )
        bind_values["minx"] = bbox[0]
        bind_values["miny"] = bbox[1]
        bind_values["maxx"] = bbox[2]
        bind_values["maxy"] = bbox[3]

    typed_binds: list = []
    if property_filters and allowed_columns:
        prop_clauses, prop_raw_binds, typed_binds = await _property_filter_predicates(
            db, table_name, property_filters, allowed_columns
        )
        where_clauses.extend(prop_clauses)
        bind_values.update(prop_raw_binds)

    if cql2_where:
        where_clauses.append(cql2_where)

    # `gid > :after_gid` short-circuits the OFFSET cost path entirely, and
    # reuses the existing PRIMARY KEY index on `gid` — no new index needed.
    use_keyset = after_gid is not None
    if use_keyset:
        where_clauses.append("gid > :after_gid")
        bind_values["after_gid"] = after_gid

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)
    if ids_only:
        select_cols = "gid, size"
        size = await _estimated_row_size(db, table_name, with_geometry=with_geometry)
        sort_cols = "".join(
            f', {quote_ident_for_text(column)} AS "Sort{i}"'
            for i, (column, _) in enumerate(sort)
        )
        row_source = (
            f"(SELECT gid, {size} AS size{sort_cols} FROM "
            f"{get_catalog_port().quote_table(table_name)} t {where_sql})"
        )
    else:
        row_source = await _projected_row_source(
            db, table_name, with_geometry=with_geometry, where_sql=where_sql
        )

    # gid breaks ties, so offset pages over equal sort keys neither repeat
    # nor skip a feature.
    order_by = "".join(
        f'"Sort{i}" {"DESC" if descending else "ASC"} NULLS LAST, '
        for i, (_, descending) in enumerate(sort)
    )
    page_sql = f"FROM {row_source} t ORDER BY {order_by}gid LIMIT :limit"
    if not use_keyset:
        page_sql += " OFFSET :offset"
        bind_values["offset"] = offset
    # One row past the page, so `has_more` is a fact about the
    # rows rather than a comparison against a count that may be estimated.
    bind_values["limit"] = limit + 1
    data_sql = f"SELECT {select_cols} {page_sql}"

    # CQL2 and typed property binds are shared by the data and count queries.
    extra_binds = [*(cql2_binds or ()), *typed_binds]

    def _with_extra_binds(stmt):
        return stmt.bindparams(*extra_binds) if extra_binds else stmt

    result = await db.execute(
        _with_extra_binds(text(data_sql).bindparams(**bind_values))
    )
    rows = [dict(row._mapping) for row in result.all()]
    has_more = len(rows) > limit
    rows = rows[:limit]

    # The keyset cursor is excluded from the count (no LIMIT/OFFSET either),
    # so total reflects the full result set, not "rows remaining after cursor".
    count_where_clauses = [c for c in where_clauses if c != "gid > :after_gid"]
    count_where_sql = ""
    if count_where_clauses:
        count_where_sql = "WHERE " + " AND ".join(count_where_clauses)

    count_bind = {
        k: v
        for k, v in bind_values.items()
        if k not in ("limit", "offset", "after_gid")
    }
    if not count_where_clauses and cached_feature_count is not None:
        total, total_is_estimate = cached_feature_count, False
    else:
        total, total_is_estimate = await _bounded_total(
            db, table_name, count_where_sql, count_bind, _with_extra_binds
        )

    total = _floor_estimated_total(
        total,
        total_is_estimate=total_is_estimate,
        served=len(rows),
        offset=0 if use_keyset else offset,
        has_more=has_more,
    )
    where = PageFilter(" AND ".join(count_where_clauses), count_bind, extra_binds)
    return FeaturePage(
        rows, total, total_is_estimate, has_more, where if count_where_clauses else None
    )


def _stored_size(column: str, *, full: str) -> str:
    """SQL for a value's size; only a compressed value is read, to size it as *full*."""
    return (
        f"COALESCE(CASE WHEN pg_column_compression({column}) IS NULL "
        f"THEN pg_column_size({column}) ELSE {full} END, 0)"
    )


async def _estimated_row_size(
    db: AsyncSession, table_name: str, *, with_geometry: bool
) -> str:
    """SQL estimating a row's GeoJSON Feature text in bytes, from stored sizes.

    Text takes up to about twice a value's stored size, and each property
    also writes its quoted name. Numeric and JSON values, whose text can dwarf
    their storage, are measured as text.
    """
    terms = ["64"]
    for name, _, text_sized in await _table_columns(db, table_name):
        if name in ("gid", "geom", "geom_4326"):
            continue
        quoted = quote_ident_for_text(name)
        as_text = f"octet_length({quoted}::text)"
        size = (
            f"COALESCE({as_text}, 0)"
            if text_sized
            else _stored_size(quoted, full=as_text)
        )
        terms.append(f"{len(name.encode()) + 4} + 2 * {size}")
    if with_geometry:
        terms.append("2 * " + _stored_size("geom_4326", full="ST_MemSize(geom_4326)"))
    return " + ".join(terms)


# Estimated serialized bytes one streamed batch reads into memory at once.
STREAM_BATCH_BYTES = 8_000_000


def feature_batches(rows: Sequence[dict], budget: int) -> list[list[int]]:
    """Split ``ids_only`` rows, in order, into gid batches within *budget* bytes.

    A row larger than the budget is a batch of its own.
    """
    batches: list[list[int]] = []
    batch: list[int] = []
    used = 0
    for row in rows:
        size = int(row["size"])
        if batch and used + size > budget:
            batches.append(batch)
            batch, used = [], 0
        batch.append(row["gid"])
        used += size
    if batch:
        batches.append(batch)
    return batches


async def read_features_json(
    db: AsyncSession,
    table_name: str,
    gids: Sequence[int],
    *,
    has_geometry: bool = True,
    include_geometry: bool = True,
    in_given_order: bool = False,
    where: PageFilter | None = None,
) -> list[str]:
    """The features *gids* name, in gid order, each as GeoJSON Feature text.

    With ``in_given_order`` they come in the order of their gids' first place
    in *gids*. A view can repeat a gid, so every row of a gid is kept unless
    it fails *where*, the filter that chose *gids*; rows sharing a gid come
    together.

    *gids* come from the database, so they bind in the column's own type: a
    legacy table's numeric ``gid`` can lie beyond int8.

    Postgres serializes the geometry and properties, which are never parsed
    here. Read under the snapshot that chose *gids*, every row is still there.
    """
    if not gids:
        return []
    with_geometry = has_geometry and include_geometry
    geometry = "ST_AsGeoJSON(geom_4326, 6)" if with_geometry else "NULL::text"
    drop_geom = " - 'geom_4326'" if with_geometry else ""

    async def read(where_sql: str, binds: dict, typed_binds: list) -> list:
        row_source = await _projected_row_source(
            db, table_name, with_geometry=with_geometry, where_sql=where_sql
        )
        stmt = text(
            # codeql[py/sql-injection] table via quote_table; filter columns match _COLUMN_NAME_RE or come from the CQL2 compiler; values are bound
            f"SELECT gid, {geometry} AS geometry, "
            f"(to_jsonb(t.*) - 'gid'{drop_geom})::text AS properties "
            f"FROM {row_source} t ORDER BY gid"
        ).bindparams(gids=list(gids), **binds)
        result = await db.execute(
            stmt.bindparams(*typed_binds) if typed_binds else stmt
        )
        return result.all()

    rows = await read("WHERE gid = ANY(:gids)", {}, [])
    # More rows than non-NULL ids means a gid repeats, and a row sharing a
    # matching row's gid may fail the filter, so only then is the filter read
    # again. A NULL id reads no row, so counting it could hide an extra row.
    if where is not None and len(rows) > sum(gid is not None for gid in gids):
        rows = await read(
            f"WHERE ({where.sql}) AND gid = ANY(:gids)", where.binds, where.typed_binds
        )
    features = [
        (
            gid,
            f'{{"type":"Feature","id":{int(gid)},'
            f'"geometry":{geometry_json or "null"},"properties":{properties_json}}}',
        )
        for gid, geometry_json, properties_json in rows
    ]
    if not in_given_order:
        return [feature for _, feature in features]
    by_gid: dict = {gid: [] for gid in gids}
    for gid, feature in features:
        by_gid[gid].append(feature)
    return [feature for group in by_gid.values() for feature in group]


async def get_features_geojson_z(
    db: AsyncSession,
    table_name: str,
    *,
    cap: int = 5000,
    cached_feature_count: int | None = None,
    property_columns: list[str] | None = None,
) -> tuple[list[dict], bool, int]:
    """Fetch up to `cap` features with Z coordinates preserved.

    Returns (rows, truncated, total_count).

    Uses LIMIT cap+1 to detect truncation without a separate COUNT query.
    ST_AsGeoJSON natively preserves Z when the geometry has Z.
    total_count: actual row count when not truncated, COUNT(*) when truncated.
    cached_feature_count is ignored — always uses authoritative count.
    ``property_columns``, when given, limits ``properties`` to those columns.
    """
    # geom_4326 is forced 2D, so a row whose source geometry has Z is read from
    # the source column instead. The GeoJSON is built inside the subquery under
    # the geom_4326 name, which keeps the raw geometry (curves raise in
    # to_jsonb) out of the properties.
    geometry_json = "ST_AsGeoJSON(geom_4326, 6)"
    if await _source_geom_is_geometry(db, table_name):
        geometry_json = (
            "CASE WHEN ST_HasZ(geom) THEN ST_AsGeoJSON(ST_Transform(ST_CurveToLine("
            "CASE WHEN ST_SRID(geom) = 0 THEN ST_SetSRID(geom, 4326) ELSE geom END"
            "), 4326), 6) ELSE ST_AsGeoJSON(geom_4326, 6) END"
        )
    prop_cols = await live_property_columns(db, table_name, only=property_columns)
    prop_sel = f", {prop_cols}" if prop_cols else ""
    row_source = (
        f"(SELECT gid, {geometry_json}::json AS geom_4326{prop_sel} "
        f"FROM {get_catalog_port().quote_table(table_name)} t)"
    )
    data_sql = (
        "SELECT gid, geom_4326 AS geometry, "
        "to_jsonb(t.*) - 'gid' - 'geom_4326' AS properties "
        f"FROM {row_source} t ORDER BY gid LIMIT :limit"
    )
    result = await db.execute(text(data_sql).bindparams(limit=cap + 1))
    rows = [dict(row._mapping) for row in result.all()]

    truncated = len(rows) > cap
    if truncated:
        rows = rows[:cap]

    if not truncated:
        total_count = len(rows)
    elif cached_feature_count is not None:
        total_count = cached_feature_count
    else:
        count_sql = f"SELECT COUNT(*) FROM {get_catalog_port().quote_table(table_name)}"
        count_result = await db.execute(text(count_sql))
        total_count = count_result.scalar_one()

    return rows, truncated, total_count


async def get_feature_by_id(
    db: AsyncSession,
    table_name: str,
    gid: int,
    *,
    has_geometry: bool = True,
) -> dict | None:
    """Fetch a single feature by gid.

    Returns a dict with gid, geometry, and properties, or None if not found.
    """
    rows = await _features_by_ids(db, table_name, [gid], has_geometry=has_geometry)
    return rows[0] if rows else None


async def _features_by_ids(
    db: AsyncSession, table_name: str, gids: list[int], *, has_geometry: bool = True
) -> list[dict]:
    """The features with these gids, in the order the gids are given.

    A gid outside int8 cannot name a row, so it is dropped before the bind.
    """
    gids = [gid for gid in gids if INT8_MIN <= gid <= INT8_MAX]
    if not gids:
        return []
    if has_geometry:
        select_cols = (
            "gid, ST_AsGeoJSON(geom_4326, 6)::json AS geometry, "
            "to_jsonb(t.*) - 'gid' - 'geom_4326' AS properties"
        )
    else:
        select_cols = "gid, NULL::json AS geometry, to_jsonb(t.*) - 'gid' AS properties"

    row_source = await _projected_row_source(db, table_name, with_geometry=has_geometry)
    sql = f"SELECT {select_cols} FROM {row_source} t WHERE gid = ANY(CAST(:gids AS bigint[]))"
    result = await db.execute(text(sql).bindparams(gids=gids))
    by_gid = {row.gid: dict(row._mapping) for row in result}
    return [by_gid[gid] for gid in gids if gid in by_gid]


# ---------------------------------------------------------------------------
# Write operations
# ---------------------------------------------------------------------------


class FeatureWrite(NamedTuple):
    """The written feature plus the envelope of the version it overwrote.

    ``prior_bounds`` is None when the overwritten row carried no geometry.
    """

    feature: dict
    prior_bounds: "Bounds | None"


async def _geom_column_is_generic(session: AsyncSession, table_name: str) -> bool:
    """True when the table's geom column is generic geometry (no typmod).

    Authoritative signal from the PostGIS geometry_columns catalog view.
    source_format='created' alone is NOT sufficient: create_empty_dataset
    builds generic geometry(Geometry, 4326) columns, but the layers module
    (layers/service.py) also labels its datasets 'created' while building
    CONCRETELY typed columns that need typed validation + ST_Multi promotion.
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    schema = tenant_data_schema(current_tenant_var.get())
    result = await session.execute(
        text(
            "SELECT type FROM geometry_columns "
            "WHERE f_table_schema = :schema AND f_table_name = :t "
            "AND f_geometry_column = 'geom'"
        ).bindparams(schema=schema, t=table_name)
    )
    col_type = result.scalar_one_or_none()
    return col_type is not None and col_type.strip().upper() == "GEOMETRY"


_MEASURED_LAYER_EDIT_ERROR = (
    "This layer stores measure (M) values, which GeoJSON can't carry, so "
    "its geometry can't be edited here. Edit the source file and upload "
    "it again."
)


async def _geom_column_is_measured(session: AsyncSession, table_name: str) -> bool:
    """True when the table's geom column declares an M (measure) dimension.

    Reads the typmod via pg_attribute, not geometry_columns.type: that
    catalog view only adds the M suffix for XYM, so a ZM column reads
    plain there and would be missed.
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    schema = tenant_data_schema(current_tenant_var.get())
    result = await session.execute(
        text(
            "SELECT postgis_typmod_type(a.atttypmod) FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = :t "
            "AND a.attname = 'geom' AND NOT a.attisdropped"
        ).bindparams(schema=schema, t=table_name)
    )
    typmod_type = result.scalar_one_or_none()
    return typmod_type is not None and typmod_type.strip().upper().endswith("M")


async def _geom_4326_is_generated(session: AsyncSession, table_name: str) -> bool:
    """True when the table's geom_4326 is a stored generated column.

    Registration creates it that way, so it re-derives itself from geom
    and rejects a direct write; feature edits must write geom only and
    let the column follow. A plain column still takes the write pair.

    Every caller is about to write geom_4326 when this answers False, so
    a table with no geom_4326 column at all is refused here with the
    cause, instead of failing later on the database's undefined-column
    error.
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    schema = tenant_data_schema(current_tenant_var.get())
    rows = (
        await session.execute(
            text(
                "SELECT column_name, is_generated "
                "FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = :t "
                "AND column_name IN ('geom', 'geom_4326')"
            ).bindparams(schema=schema, t=table_name)
        )
    ).all()
    found = {row.column_name: row.is_generated for row in rows}
    if not found:
        # The table itself is missing, or it carries neither geometry
        # column: the caller's own missing-table handling owns that
        # failure, so answer False here rather than naming a column on
        # a table that is not there.
        return False
    value = found.get("geom_4326")
    if value is None:
        raise ValueError(
            f"Table '{table_name}' has no geom_4326 column, so a feature "
            "write cannot store its render geometry."
        )
    return value == "ALWAYS"


DryRunBlocker = Literal[
    "missing_table", "not_a_table", "insert_side_effects", "user_code"
]


def _trusted(oid: str, catalog: str) -> str:
    """SQL true when the object is built in or belongs to an installed extension."""
    return (
        f"{oid} < 16384 OR EXISTS (SELECT 1 FROM pg_depend e "
        f"WHERE e.classid = '{catalog}'::regclass AND e.objid = {oid} "
        "AND e.deptype = 'e')"
    )


# Each user column's type and, for an array, its element type.
_COLUMN_TYPES = (
    "SELECT ty.oid FROM pg_attribute a JOIN pg_type ty ON ty.oid = a.atttypid "
    "WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION SELECT ty.typelem FROM pg_attribute a "
    "JOIN pg_type ty ON ty.oid = a.atttypid "
    "WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "AND ty.typcategory = 'A'"
)

_UNTRUSTED_VOLATILE = f"p.provolatile = 'v' AND NOT ({_trusted('p.oid', 'pg_proc')})"

# The two generation expressions registration writes for geom_4326
# (processing/ingest/metadata_projection._geom_4326_expr), lowercased as
# PostgreSQL stores them: the 4326-source form and the projected-source
# form. The layering rule keeps app.processing out of catalog, so the two
# literals live here too; the registration suite pins them equal to the
# registration expressions. A geom_4326 generated with one of these runs
# only PostGIS functions on geom, so a dry-run insert cannot reach past
# the transaction through it; any other generated column still refuses
# the dry run. The text alone does not prove that: PostgreSQL prints a
# function without its schema when it is visible on the search path, so
# a user function shadowing a PostGIS name prints the same text. The
# exemption also requires every function the expression depends on to be
# built in or an extension's, checked through pg_depend on the pg_attrdef
# row.
_REGISTERED_GEOM_4326_EXPRESSIONS = (
    "st_force2d(st_curvetoline(st_setsrid(geom, 4326)))",
    "st_force2d(st_transform(st_curvetoline(geom), 4326))",
)
_REGISTERED_GEOM_4326_EXPR_SQL = ", ".join(
    f"'{expr}'" for expr in _REGISTERED_GEOM_4326_EXPRESSIONS
)

# Shapes whose insert or readback could run user code. Extension objects are
# trusted because PostGIS declares its GiST support functions VOLATILE, and
# element types are checked for JSON casts because the readback's to_jsonb
# recurses into arrays.
_USER_CODE = (
    "EXISTS (SELECT 1 FROM pg_constraint con "
    "WHERE con.contype IN ('c', 'f') AND con.conrelid = c.oid) "
    "OR c.relrowsecurity OR c.relispartition "
    "OR EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid "
    "AND (i.indexprs IS NOT NULL OR i.indpred IS NOT NULL)) "
    "OR NOT EXISTS (SELECT 1 FROM pg_am am "
    "WHERE am.oid = c.relam AND am.amname = 'heap' AND am.oid < 16384) "
    "OR EXISTS (SELECT 1 FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid "
    f"WHERE i.indrelid = c.oid AND NOT ({_trusted('ic.relam', 'pg_am')})) "
    "OR EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid "
    "AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated <> '' "
    "AND NOT (a.attname = 'geom_4326' AND EXISTS (SELECT 1 FROM pg_attrdef ad "
    "WHERE ad.adrelid = a.attrelid AND ad.adnum = a.attnum AND "
    f"lower(pg_get_expr(ad.adbin, ad.adrelid)) IN ({_REGISTERED_GEOM_4326_EXPR_SQL}) "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
    "WHERE d.classid = 'pg_attrdef'::regclass AND d.objid = ad.oid "
    "AND d.refclassid = 'pg_proc'::regclass "
    f"AND NOT ({_trusted('d.refobjid', 'pg_proc')}))))) "
    f"OR EXISTS (SELECT 1 FROM ({_COLUMN_TYPES}) col WHERE NOT ("
    f"{_trusted('col.oid', 'pg_type')})) "
    f"OR EXISTS (SELECT 1 FROM ({_COLUMN_TYPES}) col JOIN pg_cast ca "
    "ON ca.castsource = col.oid AND ca.casttarget IN "
    "('json'::regtype, 'jsonb'::regtype) AND ca.castfunc <> 0 "
    f"WHERE NOT ({_trusted('ca.castfunc', 'pg_proc')})) "
    "OR EXISTS (SELECT 1 FROM pg_index i, unnest(i.indclass::oid[]) oc(oid) "
    "JOIN pg_opclass opc ON opc.oid = oc.oid WHERE i.indrelid = c.oid AND ("
    "EXISTS (SELECT 1 FROM pg_amproc ap JOIN pg_proc p ON p.oid = ap.amproc "
    f"WHERE ap.amprocfamily = opc.opcfamily AND {_UNTRUSTED_VOLATILE}) "
    "OR EXISTS (SELECT 1 FROM pg_amop ao "
    "JOIN pg_operator o ON o.oid = ao.amopopr "
    "JOIN pg_proc p ON p.oid = o.oprcode::oid "
    f"WHERE ao.amopfamily = opc.opcfamily AND {_UNTRUSTED_VOLATILE})))"
)

_RELKIND = text(
    "SELECT c.relkind::text FROM pg_class c WHERE c.oid = to_regclass("
    "format('%I.%I', CAST(:schema AS text), CAST(:t AS text)))"
)

_DRY_RUN_PROBE = text(
    "SELECT c.relkind::text AS relkind, EXISTS (SELECT 1 FROM pg_trigger tg "
    "WHERE tg.tgrelid = c.oid AND NOT tg.tgisinternal "
    "AND tg.tgenabled IN ('O', 'A') AND (tg.tgtype::int & 4) <> 0) "
    "OR EXISTS (SELECT 1 FROM pg_rewrite rw "
    "WHERE rw.ev_class = c.oid AND rw.ev_type = '3' "
    "AND rw.ev_enabled IN ('O', 'A')) AS side_effects, "
    f"{_USER_CODE} AS user_code "
    "FROM pg_class c WHERE c.oid = to_regclass(format('%I.%I', "
    "CAST(:schema AS text), CAST(:t AS text)))"
)


async def dry_run_blocker(
    session: AsyncSession, table_name: str
) -> DryRunBlocker | None:
    """Why a dry-run insert into the table could leave effects behind, or None.

    Only an ordinary table qualifies, and only while it has no enabled user
    INSERT trigger or rule and none of the shapes in ``_USER_CODE``: each may
    run code that reaches past the transaction, where the rolled-back insert
    cannot undo it. The table is locked in ROW EXCLUSIVE mode, the insert's
    own lock, before the second look, so none of these can be added before
    the insert; the lock lasts until the transaction ends. A table that is
    missing at the first look is reported, never inserted into.
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var

    params = {"schema": tenant_data_schema(current_tenant_var.get()), "t": table_name}
    relkind = await session.scalar(_RELKIND, params)
    if relkind is None:
        return "missing_table"
    if relkind != "r":
        return "not_a_table"
    quoted = get_catalog_port().quote_table(table_name)
    # codeql[py/sql-injection] table identifier from quote_table, which validates it
    await session.execute(text(f"LOCK TABLE {quoted} IN ROW EXCLUSIVE MODE"))
    row = (await session.execute(_DRY_RUN_PROBE, params)).one()
    if row.relkind != "r":
        return "not_a_table"
    if row.side_effects:
        return "insert_side_effects"
    return "user_code" if row.user_code else None


async def effective_geometry_type(session: AsyncSession, dataset) -> str:
    """Geometry type for feature-write validation and insert SQL.

    Generic-column created datasets must accept ANY subtype
    forever, even after refresh_dataset_metadata derives a concrete DISPLAY
    type from the rows (so the builder renders the layer instead of an
    invisible fill). Validation keys on the actual column genericity, never
    on the derived type. Typed 'created' tables (layers module) keep typed
    validation.
    """
    if dataset.source_format == "created" and await _geom_column_is_generic(
        session, dataset.table_name
    ):
        return "GEOMETRY"
    return dataset.geometry_type


def _validate_geometry_structure(geometry: dict) -> BaseGeometry:
    """Reject malformed geometry with ValueError before it reaches PostGIS.

    Return the normalized Shapely geometry. Shapely closes unclosed rings but
    ST_GeomFromGeoJSON does not, so callers must write the returned geometry.
    """
    try:
        geom = shapely_shape(geometry)
    except (GEOSException, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"Invalid geometry: {exc}") from exc
    if geom.is_empty:
        raise ValueError("Invalid geometry: geometry is empty")
    if not geom.is_valid:
        raise ValueError(f"Invalid geometry: {explain_validity(geom)}")
    return geom


def _validate_geometry_type(geojson_type: str, dataset_geometry_type: str) -> None:
    """Check that a GeoJSON geometry type is compatible with the dataset's geometry type.

    The dataset stores geometry_type in UPPERCASE (e.g. "POINT", "MULTIPOLYGON").
    GeoJSON uses mixed case (e.g. "Point", "MultiPolygon"). Normalize both for
    comparison using the GEOJSON_TYPE_MAP.

    Raises ValueError if the types are incompatible.
    """
    # Normalize dataset type (stored UPPERCASE in DB) to GeoJSON mixed case.
    # str.title() fails for compound words: "LINESTRING" -> "Linestring" not "LineString".
    # Use a direct mapping instead.
    # A generic-typed dataset (GEOMETRY column) accepts any subtype;
    # only reject genuinely non-geometry GeoJSON.
    if dataset_geometry_type.strip().upper() == "GEOMETRY":
        if GEOJSON_TYPE_MAP.get(geojson_type.strip()) is None:
            raise ValueError(f"Unsupported geometry type: {geojson_type}")
        return
    _UPPER_TO_GEOJSON = {
        "POINT": "Point",
        "MULTIPOINT": "MultiPoint",
        "LINESTRING": "LineString",
        "MULTILINESTRING": "MultiLineString",
        "POLYGON": "Polygon",
        "MULTIPOLYGON": "MultiPolygon",
        # Without this entry a GEOMETRYCOLLECTION-typed dataset
        # normalizes to its raw uppercase name and never matches the
        # mixed-case compatibility set above.
        "GEOMETRYCOLLECTION": "GeometryCollection",
    }
    normalized_dataset = _UPPER_TO_GEOJSON.get(
        dataset_geometry_type.strip().upper(), dataset_geometry_type.strip()
    )
    normalized_geojson = geojson_type.strip()

    compatible = GEOJSON_TYPE_MAP.get(normalized_geojson)
    if compatible is None:
        raise ValueError(f"Unsupported geometry type: {geojson_type}")

    if normalized_dataset not in compatible:
        raise ValueError(
            f"Geometry type mismatch: cannot insert {geojson_type} "
            f"into a {dataset_geometry_type} layer"
        )


def _coerce_temporal_properties(properties: dict, column_info: list[dict]) -> dict:
    """Convert JSON temporal strings to the native values required by asyncpg."""
    values = dict(properties)
    for column in column_info:
        name = column["name"]
        pg_type = column.get("type")
        value = values.get(name)
        if isinstance(value, str) and pg_type in (
            "date",
            "timestamp without time zone",
            "timestamp with time zone",
        ):
            parsed = _property_filter_bind(f"prop_{name}", name, pg_type, value)
            if (
                pg_type == "timestamp with time zone"
                and parsed.value.utcoffset() is None
            ):
                raise ValueError(
                    f"Property {name!r} requires a timestamp with a timezone offset."
                )
            values[name] = parsed.value
    return values


async def insert_feature(
    db: AsyncSession,
    table_name: str,
    geometry: dict,
    properties: dict | None,
    column_info: list[dict],
    dataset_geometry_type: str,
    dataset_srid: int | None = None,
) -> dict:
    """Insert a GeoJSON feature into a PostGIS data table.

    Writes geom and, unless geom_4326 is a stored generated column that
    derives itself from geom, geom_4326. Only inserts property columns
    that exist in column_info. Returns the full inserted feature via
    get_feature_by_id.
    """
    if await _geom_column_is_measured(db, table_name):
        raise ValueError(_MEASURED_LAYER_EDIT_ERROR)
    gid = await _insert_row(
        db,
        table_name,
        geometry,
        properties,
        column_info,
        dataset_geometry_type,
        dataset_srid,
        generated_4326=await _geom_4326_is_generated(db, table_name),
    )
    row = await get_feature_by_id(db, table_name, gid)
    if row is None:
        raise RuntimeError(f"Feature {gid} not found immediately after insert")
    return row


class FeatureBatchError(Exception):
    """The feature at ``index`` of a batch insert failed with ``cause``."""

    def __init__(self, index: int, cause: Exception) -> None:
        super().__init__(str(cause))
        self.index = index
        self.cause = cause


async def insert_features(
    db: AsyncSession,
    table_name: str,
    features: Sequence[tuple[dict, dict | None]],
    column_info: list[dict],
    dataset_geometry_type: str,
    dataset_srid: int | None = None,
) -> list[dict]:
    """Insert (geometry, properties) pairs in order and return the stored rows.

    Each feature is validated as ``insert_feature`` validates one. The first
    failure raises ``FeatureBatchError``; earlier rows are still in the
    transaction, so the caller must roll it back.
    """
    if await _geom_column_is_measured(db, table_name):
        raise ValueError(_MEASURED_LAYER_EDIT_ERROR)
    generated_4326 = await _geom_4326_is_generated(db, table_name)
    gids: list[int] = []
    for index, (geometry, properties) in enumerate(features):
        try:
            gids.append(
                await _insert_row(
                    db,
                    table_name,
                    geometry,
                    properties,
                    column_info,
                    dataset_geometry_type,
                    dataset_srid,
                    generated_4326=generated_4326,
                )
            )
        except (ValueError, DBAPIError) as exc:
            raise FeatureBatchError(index, exc) from exc
    return await _features_by_ids(db, table_name, gids)


async def _insert_row(
    db: AsyncSession,
    table_name: str,
    geometry: dict,
    properties: dict | None,
    column_info: list[dict],
    dataset_geometry_type: str,
    dataset_srid: int | None,
    *,
    generated_4326: bool = False,
) -> int:
    _validate_geometry_type(geometry.get("type", ""), dataset_geometry_type)
    normalized_geom = _validate_geometry_structure(geometry)
    _reject_unknown_properties(properties, column_info)
    properties = _coerce_temporal_properties(properties or {}, column_info)

    geojson_str = to_geojson(normalized_geom)

    geom_expr, geom_4326_expr = _geom_write_exprs(dataset_geometry_type, dataset_srid)
    cols = ["geom"]
    vals = [geom_expr]
    if not generated_4326:
        # A stored generated geom_4326 derives itself from geom and
        # rejects a direct write; naming it here would fail the insert.
        cols.append("geom_4326")
        vals.append(geom_4326_expr)
    params: dict = {"geojson": geojson_str}

    if properties:
        allowed = {c["name"] for c in column_info}
        for key, value in properties.items():
            if key in allowed and _COLUMN_NAME_RE.match(key):
                param_name = f"prop_{key}"
                cols.append(f'"{key}"')
                vals.append(f":{param_name}")
                params[param_name] = value

    sql = (
        f"INSERT INTO {get_catalog_port().quote_table(table_name)} ({', '.join(cols)}) "
        f"VALUES ({', '.join(vals)}) RETURNING gid"
    )
    result = await db.execute(text(sql).bindparams(**params))
    return result.scalar_one()


async def replace_feature(
    db: AsyncSession,
    table_name: str,
    gid: int,
    geometry: dict,
    properties: dict,
    column_info: list[dict],
    dataset_geometry_type: str,
    dataset_srid: int | None = None,
) -> dict:
    """Full replacement of a feature (PUT semantics).

    Replaces geometry and sets ALL known attribute columns. Columns not
    present in properties are set to NULL. Raises ``FeatureNotFoundError``
    when no row has the gid and ``RepeatedFeatureIdError`` when more than one
    does, without writing either; the caller rolls back on either, since the
    request's transaction may hold other work.
    """
    if await _geom_column_is_measured(db, table_name):
        raise ValueError(_MEASURED_LAYER_EDIT_ERROR)
    _validate_geometry_type(geometry.get("type", ""), dataset_geometry_type)
    normalized_geom = _validate_geometry_structure(geometry)
    # Replace nulls every known column, so an unwritable one makes
    # the documented semantics unachievable even when the request omits it.
    _reject_unknown_properties(properties, column_info, replaces_all=True)
    properties = _coerce_temporal_properties(properties, column_info)

    geojson_str = to_geojson(normalized_geom)
    geom_expr, geom_4326_expr = _geom_write_exprs(dataset_geometry_type, dataset_srid)

    sets = [f"geom = {geom_expr}"]
    if not await _geom_4326_is_generated(db, table_name):
        # A stored generated geom_4326 derives itself from geom and
        # rejects a direct write; naming it here would fail the update.
        sets.append(f"geom_4326 = {geom_4326_expr}")
    params: dict = {"geojson": geojson_str, "gid": gid}

    allowed = {c["name"] for c in column_info}
    for col_name in allowed:
        if _COLUMN_NAME_RE.match(col_name):
            param = f"prop_{col_name}"
            sets.append(f'"{col_name}" = :{param}')
            params[param] = properties.get(col_name)

    sql = _update_capturing_prior_bounds(
        get_catalog_port().quote_table(table_name), sets
    )
    result = await db.execute(text(sql).bindparams(**params))
    prior = result.first()
    if prior is None:
        raise await _unwritten_gid_error(db, table_name, gid)

    row = await get_feature_by_id(db, table_name, gid)
    if row is None:
        raise RuntimeError(f"Feature {gid} not found immediately after replace")
    return FeatureWrite(row, _prior_bounds_from_row(prior))


async def update_feature(
    db: AsyncSession,
    table_name: str,
    gid: int,
    geometry: dict | None,
    properties: dict | None,
    column_info: list[dict],
    dataset_geometry_type: str,
    dataset_srid: int | None = None,
) -> dict:
    """Partial update of a feature (PATCH semantics).

    Only modifies fields that are provided. If geometry is given, geom is
    updated and geom_4326 with it, unless geom_4326 is a stored generated
    column that derives itself from geom. If properties is given, only the keys present
    in the dict (and in column_info) are updated. Raises
    ``FeatureNotFoundError`` when no row has the gid and
    ``RepeatedFeatureIdError`` when more than one does, without writing
    either; the caller rolls back on either.
    """
    sets: list[str] = []
    params: dict = {"gid": gid}

    if geometry is not None:
        if await _geom_column_is_measured(db, table_name):
            raise ValueError(_MEASURED_LAYER_EDIT_ERROR)
        _validate_geometry_type(geometry.get("type", ""), dataset_geometry_type)
        normalized_geom = _validate_geometry_structure(geometry)
        geojson_str = to_geojson(normalized_geom)
        geom_expr, geom_4326_expr = _geom_write_exprs(
            dataset_geometry_type, dataset_srid
        )
        sets.append(f"geom = {geom_expr}")
        if not await _geom_4326_is_generated(db, table_name):
            # A stored generated geom_4326 derives itself from geom and
            # rejects a direct write; naming it here would fail the update.
            sets.append(f"geom_4326 = {geom_4326_expr}")
        params["geojson"] = geojson_str

    if properties is not None:
        _reject_unknown_properties(properties, column_info)
        properties = _coerce_temporal_properties(properties, column_info)
        allowed = {c["name"] for c in column_info}
        for key, value in properties.items():
            if key in allowed and _COLUMN_NAME_RE.match(key):
                param = f"prop_{key}"
                sets.append(f'"{key}" = :{param}')
                params[param] = value

    if not sets:
        raise ValueError("Nothing to update")

    sql = _update_capturing_prior_bounds(
        get_catalog_port().quote_table(table_name), sets
    )
    # codeql[py/sql-injection] every assigned column is an existing column_info name matching _COLUMN_NAME_RE; values travel as bound params; table via quote_table
    result = await db.execute(text(sql).bindparams(**params))
    prior = result.first()
    if prior is None:
        raise await _unwritten_gid_error(db, table_name, gid)

    row = await get_feature_by_id(db, table_name, gid)
    if row is None:
        raise RuntimeError(f"Feature {gid} not found immediately after update")
    return FeatureWrite(row, _prior_bounds_from_row(prior))


async def delete_feature(
    db: AsyncSession,
    table_name: str,
    gid: int,
) -> Bounds | None:
    """Hard-delete a feature by gid, returning the envelope it removed.

    The envelope comes back from the DELETE itself, so it describes the row
    version this statement actually removed even if another transaction moved
    the feature first (see _PRIOR_BOUNDS_COLS). None when the deleted row had
    no geometry.

    Raises ``FeatureNotFoundError`` when no row has the gid and
    ``RepeatedFeatureIdError`` when more than one does, deleting nothing
    either way; the caller rolls back on either.
    """
    quoted = get_catalog_port().quote_table(table_name)
    result = await db.execute(
        text(
            f"DELETE FROM {quoted} WHERE gid = :gid "
            f"AND {_ONE_ROW_PER_GID.format(table=quoted)} "
            f"RETURNING {_PRIOR_BOUNDS_COLS}"
        ).bindparams(gid=gid)
    )
    row = result.first()
    if row is None:
        raise await _unwritten_gid_error(db, table_name, gid)
    return _prior_bounds_from_row(row)


async def _gid_counts(
    db: AsyncSession, table_name: str, gids: Sequence[int]
) -> dict[int, int]:
    """How many rows carry each of *gids*; a gid no row carries is left out."""
    result = await db.execute(
        text(
            f"SELECT gid, count(*) FROM {get_catalog_port().quote_table(table_name)} "
            "WHERE gid = ANY(CAST(:gids AS bigint[])) GROUP BY gid"
        ).bindparams(gids=list(gids))
    )
    return {gid: count for gid, count in result.all()}


async def _unwritten_gid_error(
    db: AsyncSession, table_name: str, gid: int
) -> Exception:
    """Why a single-row write by *gid* matched no row."""
    if (await _gid_counts(db, table_name, [gid])).get(gid, 0) > 1:
        return RepeatedFeatureIdError([gid])
    return FeatureNotFoundError("Feature not found")


class MissingFeaturesError(Exception):
    """A batch delete named features that do not exist."""

    def __init__(self, gids: list[int]) -> None:
        super().__init__(f"Features not found: {', '.join(map(str, gids))}")
        self.gids = gids


async def delete_features(
    db: AsyncSession, table_name: str, gids: Sequence[int]
) -> tuple[list[int], list[Bounds | None]]:
    """Hard-delete features by gid, returning the gids and envelopes removed.

    A gid sent twice is deleted once. Raises ``MissingFeaturesError`` naming
    every gid that does not exist; the rows that did are already deleted in
    the transaction, so the caller must roll it back. When every gid exists
    but one names more than one row, nothing is deleted and
    ``RepeatedFeatureIdError`` names those gids.
    """
    wanted = list(dict.fromkeys(gids))
    # A gid outside bigint can match no row, and binding it would fail. The
    # bigint array lets an int4 gid column report a larger gid as missing.
    bindable = [gid for gid in wanted if -(2**63) <= gid < 2**63]
    quoted = get_catalog_port().quote_table(table_name)
    result = await db.execute(
        text(
            f"DELETE FROM {quoted} "
            f"WHERE gid = ANY(CAST(:gids AS bigint[])) "
            f"AND NOT EXISTS (SELECT 1 FROM {quoted} "
            "WHERE gid = ANY(CAST(:gids AS bigint[])) "
            "GROUP BY gid HAVING count(*) > 1) "
            f"RETURNING gid, {_PRIOR_BOUNDS_COLS}"
        ).bindparams(gids=bindable)
    )
    removed = {row.gid: _prior_bounds_from_row(row) for row in result}
    missing = [gid for gid in wanted if gid not in removed]
    # A repeated gid makes the DELETE remove nothing, so only an empty result
    # can hide one, and the count then runs on unchanged rows. A missing gid
    # takes precedence over a repeated one.
    if missing and not removed:
        counts = await _gid_counts(db, table_name, bindable)
        repeated = [gid for gid in wanted if counts.get(gid, 0) > 1]
        if repeated:
            missing = [gid for gid in wanted if gid not in counts]
            if not missing:
                raise RepeatedFeatureIdError(repeated)
    if missing:
        raise MissingFeaturesError(missing)
    return wanted, [removed[gid] for gid in wanted]


async def _refresh_count_and_extent(
    session: AsyncSession, table_name: str
) -> tuple[int, str | None]:
    """Return (feature_count, extent_wkt) from one query, not the five that
    extract_metadata() runs.
    """
    # records.spatial_extent admits only POLYGON/MULTIPOLYGON, but
    # ST_Extent of a single point / axis-collinear points casts to POINT /
    # LINESTRING and would be rejected. ST_Expand always returns the
    # bounding-box POLYGON, so only the degenerate cases get padded;
    # genuine polygon extents come back byte-identical (no epsilon).
    quoted = get_catalog_port().quote_table(table_name)
    result = await session.execute(
        text(
            f"SELECT COUNT(*), "
            f"CASE "
            f"  WHEN ST_Extent(geom_4326) IS NULL THEN NULL "
            f"  WHEN GeometryType(ST_Extent(geom_4326)::geometry) = 'POLYGON' "
            f"    THEN ST_AsText(ST_SetSRID(ST_Extent(geom_4326)::geometry, 4326)) "
            f"  ELSE ST_AsText("
            f"    ST_Expand(ST_SetSRID(ST_Extent(geom_4326)::geometry, 4326), 1e-9)) "
            f"END, "
            f"ST_XMin(ST_Extent(geom_4326)), ST_XMax(ST_Extent(geom_4326)) "
            f"FROM {quoted}"
        )
    )
    row = result.one()
    count, extent_wkt, xmin, xmax = int(row[0]), row[1], row[2], row[3]
    # A table crossing ±180 must store the two-ring MULTIPOLYGON, not the
    # naive near-global fold. A crossing dataset's naive width always exceeds
    # 180 degrees, so the ordinary case skips the second aggregate.
    if xmin is not None and xmax is not None and float(xmax) - float(xmin) > 180.0:
        # Same tenant data schema as the quoted reference above.
        from app.core.db.tenant_schema import tenant_data_schema
        from app.core.db.tenant_session import current_tenant_var

        crossing = await seam_extent_wkt_for_table(
            session, table_name, schema=tenant_data_schema(current_tenant_var.get())
        )
        if crossing is not None:
            extent_wkt = crossing
    return count, extent_wkt


_CONCRETE_GEOMETRY_TYPES = {
    "POINT",
    "LINESTRING",
    "POLYGON",
    "MULTIPOINT",
    "MULTILINESTRING",
    "MULTIPOLYGON",
    "GEOMETRYCOLLECTION",
}


async def _derive_created_geometry_type(session: AsyncSession, table_name: str) -> str:
    """Concrete display geometry_type for a created (generic-column) dataset.

    The 'GEOMETRY' sentinel renders as an invisible fill layer in
    the builder (classifyGeometry -> 'other'). Derive from the rows:
    a homogeneous layer gets its real type, a single-family mix gets the
    MULTI variant, a cross-family mix (or anything unexpected) stays generic —
    the honest fallback, matching how GEOMETRYCOLLECTION datasets render.
    Every return value satisfies chk_datasets_geometry_type by construction.
    """
    result = await session.execute(
        text(
            f"SELECT DISTINCT GeometryType(geom_4326) "
            f"FROM {get_catalog_port().quote_table(table_name)} "
            f"WHERE geom_4326 IS NOT NULL"
        )
    )
    types = {str(row[0]).strip().upper() for row in result.all() if row[0]}
    if not types <= (_CONCRETE_GEOMETRY_TYPES | {"GEOMETRY"}):
        return "GEOMETRY"
    if not types:
        return "GEOMETRY"
    if len(types) == 1:
        (only,) = types
        return only if only in _CONCRETE_GEOMETRY_TYPES else "GEOMETRY"
    families = {t.removeprefix("MULTI") for t in types}
    if len(families) == 1:
        (family,) = families
        if family in ("POINT", "LINESTRING", "POLYGON"):
            return f"MULTI{family}"
    return "GEOMETRY"


Bounds = tuple[float, float, float, float]


def geojson_bounds(geometry: dict | None) -> Bounds | None:
    """The (minx, miny, maxx, maxy) envelope of a GeoJSON geometry, or None.

    GeoJSON is WGS84 by spec, so the result is directly comparable with the
    stored ``geom_4326`` extent even for a dataset whose ``geom`` column keeps
    a projected source CRS.
    """
    if not geometry:
        return None
    try:
        geom = shapely_shape(geometry)
    except (GEOSException, ValueError, TypeError, AttributeError):
        return None
    if geom.is_empty:
        return None
    minx, miny, maxx, maxy = geom.bounds
    return (float(minx), float(miny), float(maxx), float(maxy))


# The envelope of the row version a write is about to overwrite or remove,
# captured by the mutating statement itself. A separate unlocked SELECT could
# miss a concurrent edit that moves the feature out of the stored extent and
# commits in the gap, and the incremental fast path would leave the expanded
# extent behind.
_PRIOR_BOUNDS_COLS = (
    "ST_XMin(geom_4326) AS prior_minx, ST_YMin(geom_4326) AS prior_miny, "
    "ST_XMax(geom_4326) AS prior_maxx, ST_YMax(geom_4326) AS prior_maxy"
)


def _prior_bounds_from_row(row) -> Bounds | None:
    """Read the four prior-envelope columns off a RETURNING row."""
    values = (
        row.prior_minx,
        row.prior_miny,
        row.prior_maxx,
        row.prior_maxy,
    )
    if any(v is None for v in values):
        return None
    return (
        float(values[0]),
        float(values[1]),
        float(values[2]),
        float(values[3]),
    )


# A view's gid has no constraint, so a write by gid also requires, in its own
# snapshot, that exactly one row carries it: otherwise it matches no row, and
# no trigger on the relation fires for a write that is then refused.
_ONE_ROW_PER_GID = "(SELECT count(*) FROM {table} WHERE gid = :gid) = 1"


def _update_capturing_prior_bounds(quoted_table: str, sets: list[str]) -> str:
    """UPDATE that returns the envelope of the row version it overwrote.

    The CTE takes ``FOR UPDATE`` on the target row, so a concurrent writer is
    waited for and the envelope read is the latest committed version rather
    than whatever a separate earlier statement happened to see. The outer
    UPDATE joins the locked row by its primary key, and RETURNING reads the
    prior values out of the CTE, which the UPDATE itself has already
    overwritten. A gid that more than one row carries matches nothing.
    """
    return (
        f"WITH prior AS (SELECT gid, {_PRIOR_BOUNDS_COLS} "
        f"FROM {quoted_table} WHERE gid = :gid "
        f"AND {_ONE_ROW_PER_GID.format(table=quoted_table)} FOR UPDATE) "
        f"UPDATE {quoted_table} AS t SET {', '.join(sets)} "
        f"FROM prior WHERE t.gid = prior.gid "
        f"RETURNING prior.prior_minx, prior.prior_miny, "
        f"prior.prior_maxx, prior.prior_maxy"
    )


async def lock_catalog_rows_for_write(
    session: AsyncSession, dataset: Dataset, *, with_raster_asset: bool = False
) -> Bounds | None:
    """Take this dataset's catalog rows in the house order, then read its extent.

    The lock is `authorization.lock_dataset_rows_for_write`, which re-checks the
    writer a guard admitted; a path with no use for the extent calls it directly.
    Returns None unless the extent is a simple POLYGON: an antimeridian-crossing
    dataset stores a two-ring MULTIPOLYGON whose ST_XMin/ST_XMax are -180/180, so
    a longitude in the gap would test inside a box the geometry never occupies.
    The lock comes before either metadata path reads the extent, so interleaved
    read-decide-write cannot shrink it from a stale aggregate.
    """
    from app.modules.catalog.authorization import lock_dataset_rows_for_write
    from app.modules.catalog.datasets.domain.models import Record

    # Through the port: the layering test keeps `app.processing.*` out of catalog.
    raster_asset_cls = (
        get_catalog_port().raster_asset_orm_class() if with_raster_asset else None
    )
    await lock_dataset_rows_for_write(
        session, dataset, raster_asset_cls=raster_asset_cls
    )

    # Both rows are held now, so this is an ordinary read.
    result = await session.execute(
        select(
            func.GeometryType(Record.spatial_extent),
            func.ST_XMin(Record.spatial_extent),
            func.ST_YMin(Record.spatial_extent),
            func.ST_XMax(Record.spatial_extent),
            func.ST_YMax(Record.spatial_extent),
        ).where(Record.id == dataset.record_id)
    )
    row = result.first()
    if row is None or row[0] != "POLYGON" or any(v is None for v in row[1:]):
        return None
    return (float(row[1]), float(row[2]), float(row[3]), float(row[4]))


def _strictly_inside(inner: Bounds, outer: Bounds) -> bool:
    """True when `inner` sits strictly within `outer` on all four sides.

    Strict on purpose, and the same test for a row being added, removed or
    moved. A row that only touches the boundary may be the row that DEFINES
    that side, so removing or moving it can shrink the extent; a row strictly
    inside cannot change it whichever way it is written.
    """
    return (
        outer[0] < inner[0]
        and outer[1] < inner[1]
        and inner[2] < outer[2]
        and inner[3] < outer[3]
    )


def _merged_created_geometry_type(current: str | None, added: str | None) -> str | None:
    """The display geometry_type after ONE geometry of `added` type is inserted.

    Mirrors `_derive_created_geometry_type`'s rules without the DISTINCT
    scan; None sends the caller back to the scan. Insert only — a delete or
    moved geometry can NARROW the derived type, which no merge can see.
    """
    if not current or not added:
        return None
    current = current.strip().upper()
    added = added.strip().upper()
    if added not in _CONCRETE_GEOMETRY_TYPES:
        return None
    if current == "GEOMETRY":
        # Already the honest fallback for a cross-family mix; one more row
        # cannot make it narrower.
        return "GEOMETRY"
    if current not in _CONCRETE_GEOMETRY_TYPES:
        return None
    if current == added:
        return current
    if current.removeprefix("MULTI") == added.removeprefix("MULTI"):
        family = current.removeprefix("MULTI")
        return (
            f"MULTI{family}" if family in ("POINT", "LINESTRING", "POLYGON") else None
        )
    return "GEOMETRY"


async def _apply_incremental_metadata(
    session: AsyncSession,
    dataset: Dataset,
    *,
    count_delta: int,
    touched_bounds: Sequence[Bounds | None],
    added_geometry_type: str | None,
    stored_box: Bounds | None,
) -> bool:
    """Update feature_count alone when the write provably left the extent alone.

    Returns False when a full COUNT + ST_Extent recompute is needed.
    """
    from app.modules.catalog.datasets.domain.models import Dataset as DatasetModel

    if not isinstance(dataset.feature_count, int):
        return False
    new_count = dataset.feature_count + count_delta
    # A layer emptied by this write must have its extent nulled, and one whose
    # count was already wrong must be recounted rather than adjusted.
    if new_count < 1:
        return False
    if not touched_bounds or any(b is None for b in touched_bounds):
        return False

    is_created_generic = dataset.source_format == "created" and (
        await _geom_column_is_generic(session, dataset.table_name)
    )
    if is_created_generic:
        # Only an insert can be settled without the DISTINCT scan.
        if count_delta <= 0:
            return False
        if (
            _merged_created_geometry_type(dataset.geometry_type, added_geometry_type)
            != (dataset.geometry_type or "").strip().upper()
        ):
            return False

    if stored_box is None:
        return False
    if not all(
        _strictly_inside(b, stored_box) for b in touched_bounds if b is not None
    ):
        return False

    if count_delta:
        # SQL-side so two concurrent writes cannot both read N and write N+1.
        dataset.feature_count = DatasetModel.feature_count + count_delta
    await session.flush()
    return True


async def refresh_dataset_metadata(
    session: AsyncSession,
    dataset: Dataset,
    *,
    count_delta: int | None = None,
    touched_bounds: Sequence[Bounds | None] | None = None,
    added_geometry_type: str | None = None,
) -> None:
    """Refresh feature_count and extent on a Dataset after write operations.

    Uses one COUNT(*) + ST_Extent query instead of the 5-query
    extract_metadata pipeline. When every touched envelope is
    strictly inside the stored extent, it provably did not change and no
    scan runs at all; called with no keywords, the full recompute is
    unchanged.
    """
    # Taken before either branch reads the extent, so a skip decision cannot
    # be invalidated by a concurrent recompute.
    stored_box = await lock_catalog_rows_for_write(session, dataset)

    if count_delta is not None and await _apply_incremental_metadata(
        session,
        dataset,
        count_delta=count_delta,
        touched_bounds=touched_bounds or (),
        added_geometry_type=added_geometry_type,
        stored_box=stored_box,
    ):
        return

    # Inside the lock: a peer that measured before taking it cannot see this
    # transaction's uncommitted row and would write a count and extent computed
    # without it.
    feature_count, extent_wkt = await _refresh_count_and_extent(
        session, dataset.table_name
    )
    dataset.feature_count = feature_count

    # ST_Extent of one point is a POINT and of collinear points a LINESTRING;
    # store any non-null extent. None means no row has a geometry.
    if extent_wkt:
        dataset.record.spatial_extent = func.ST_GeomFromText(extent_wkt, 4326)
    else:
        dataset.record.spatial_extent = None

    # Keep a generic-column created dataset's display geometry_type in sync
    # with its rows (see _derive_created_geometry_type). Validation stays
    # generic via effective_geometry_type(). Typed 'created' tables (layers
    # module) are excluded by the genericity probe. Created layers are small,
    # so the DISTINCT scan costs about the same as the COUNT above.
    if dataset.source_format == "created" and await _geom_column_is_generic(
        session, dataset.table_name
    ):
        dataset.geometry_type = await _derive_created_geometry_type(
            session, dataset.table_name
        )

    await session.flush()
