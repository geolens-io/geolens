"""GeoParquet export writer (pyarrow).

The Debian GDAL build has no Arrow/Parquet driver, so ogr2ogr can't emit
Parquet; this module writes GeoParquet 1.1 directly from PostGIS via
pyarrow instead, WKB-encoding geometry and attaching the ``geo`` metadata
key DuckDB/GeoPandas/QGIS read.

The file is laid out for readers that fetch byte ranges (DuckDB, GDAL over
HTTP): rows are in spatial order (for selections within
``_SPATIAL_ORDER_MAX_ROWS`` and ``_SPATIAL_ORDER_MAX_BYTES``), each row
carries a ``bbox`` covering struct whose per-row-group min/max statistics let
a reader skip row groups outside its window, row groups hold at most
``_BATCH_MAX_ROWS`` rows, and pages are zstd-compressed.

Output is always EPSG:4326 (OGC:CRS84); the router rejects a non-4326
``target_crs`` for parquet, so no reprojection is needed here.
"""

import asyncio
import json
import math
import os
import shutil
import sys
import threading
import uuid
from collections.abc import AsyncIterator, Callable
from typing import NamedTuple

import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.async_io import run_in_thread_draining
from app.core.config import settings
from app.core.db.compiled_cache import UNCACHED
from app.core.db.sqlstate import WRONG_OBJECT_TYPE, sqlstate
from app.core.runtime.staging import ensure_staging_ready
from app.processing.export.ogr import (
    MAX_EXPORT_FEATURES as _MAX_EXPORT_FEATURES,
    PARQUET_MEDIA_TYPE,
    ExportError,
    bbox_where_sql,
    export_subprocess_timeout_seconds,
)
from app.processing.export.reader import export_reader
from app.processing.export.service import (
    export_descriptor,
    read_filter_strings_as_rendered,
    reject_ill_typed_filter,
    validate_where_clause,
)
from app.platform.relation_columns import relation_column_types
from app.platform.sql_text import quote_ident_for_text, sql_for_text
from app.processing.ingest.metadata import _qtable, get_column_info, probe_geom_4326

# Rows, or approximate bytes of Python values, held before a batch is encoded
# and appended to the file. Whichever bound trips first flushes, so memory
# follows these rather than the size of the selection.
_BATCH_MAX_ROWS = 100_000
_BATCH_MAX_BYTES = 32 * 1024 * 1024

# Rows asked of the cursor at a time. They are held before any of them is
# measured, so a fixed small window bounds prefetch by the widest rows.
# SQLAlchemy's asyncpg cursor reads 50 per round trip whatever is asked.
_FETCH_ROWS = 50

# V1 data pages: Snowflake and older pyarrow and polars releases can't read V2.
_WRITER_OPTIONS = {"compression": "zstd", "data_page_version": "1.0"}

# Bounds on a selection sorted into spatial order. The sort runs inside the
# first fetch, under one statement timeout, and spills about as many bytes of
# temp disk on the database server as the selected rows occupy in the table
# (420 MB for a million small polygons). Wide rows can reach that size well
# before the row limit, so the table's size per row bounds it too.
_SPATIAL_ORDER_MAX_ROWS = 1_000_000
_SPATIAL_ORDER_MAX_BYTES = 1024 * 1024 * 1024

# Batch keys for the covering's four values. PostgreSQL identifiers can't hold
# NUL, so no attribute column can share one.
_BBOX_FIELDS = ("xmin", "ymin", "xmax", "ymax")
_BBOX_KEYS = tuple(f"\0bbox.{field}" for field in _BBOX_FIELDS)
_BBOX_TYPE = pa.struct([(field, pa.float64()) for field in _BBOX_FIELDS])


# geom_4326 is always 2D (it backs rendering), so a Z or M source is read from
# ``geom`` and reprojected. A table with no geometry ``geom``, or one without
# a usable SRID, keeps the render geometry.
_RENDER_GEOM_SQL = "t.geom_4326"
_SOURCE_GEOM_SQL = (
    "CASE WHEN ST_Zmflag(t.geom) > 0 AND ST_SRID(t.geom) > 0 "
    "THEN ST_Transform(ST_CurveToLine(t.geom), 4326) "
    f"ELSE {_RENDER_GEOM_SQL} END"
)
# The covering and the WKB read the one geometry the file holds, which for a Z
# source is ``geom`` and can differ from a registered table's geom_4326 until
# its next refresh. OFFSET 0 keeps PostgreSQL from inlining the subquery and
# evaluating the transform once per reference. The output is named ``geom``
# because no filter can name that column (get_column_info leaves it out), so
# an unqualified name in the WHERE clause can't become ambiguous.
_OUT_GEOM_JOIN = "CROSS JOIN LATERAL (SELECT {} AS geom OFFSET 0) o"
_OUT_SQL = (
    "ST_XMin(o.geom)",
    "ST_YMin(o.geom)",
    "ST_XMax(o.geom)",
    "ST_YMax(o.geom)",
    "ST_AsBinary(o.geom)",
)


class ExportTooLargeError(Exception):
    """Raised when a parquet export's selection exceeds _MAX_EXPORT_FEATURES."""


def _geo_metadata(primary_column: str, bbox_column: str | None = None) -> dict:
    """GeoParquet 1.1 file-level metadata for a given geometry column name.

    crs omitted => defaults to OGC:CRS84, which is exactly how PostGIS stores
    geom_4326 (x=lon, y=lat). ``bbox_column`` is declared as the geometry's
    bbox covering.
    """
    column: dict = {
        "encoding": "WKB",
        # Empty list = "geometry types not advertised" per the spec;
        # avoids a second pass to collect distinct types.
        "geometry_types": [],
    }
    if bbox_column is not None:
        column["covering"] = {
            "bbox": {field: [bbox_column, field] for field in _BBOX_FIELDS}
        }
    return {
        "version": "1.1.0",
        "primary_column": primary_column,
        "columns": {primary_column: column},
    }


def _attr_names(column_info: list[dict] | None) -> list[str]:
    """Attribute column names in declared order, minus internal geometry cols.

    Only the true internal columns (gid + the two geometry columns) are dropped;
    a user attribute literally named ``geometry`` is a real column and is kept
    (the WKB output column is renamed to avoid the collision — see
    build_geoparquet_table).
    """
    skip = {"gid", "geom", "geom_4326"}
    return [
        c["name"]
        for c in (column_info or [])
        if c.get("name") and c["name"] not in skip
    ]


def _geometry_column_name(attr_names: list[str]) -> str:
    """Pick the WKB output column name, avoiding a collision with a user column
    that is itself named ``geometry`` (e.g. a CSV/WKT import's original column)."""
    if "geometry" not in attr_names:
        return "geometry"
    candidate = "geom_wkb"
    i = 1
    while candidate in attr_names:
        candidate = f"geom_wkb_{i}"
        i += 1
    return candidate


def _bbox_column_name(attr_names: list[str]) -> str:
    """Pick the covering column name, avoiding a user column named ``bbox``.

    Compared without case, since DuckDB and OGR match names that way.
    """
    taken = {name.casefold() for name in attr_names}
    if "bbox" not in taken:
        return "bbox"
    candidate = "geom_bbox"
    i = 1
    while candidate in taken:
        candidate = f"geom_bbox_{i}"
        i += 1
    return candidate


def _bbox_array(geom: "pa.Array", cols: dict[str, list]) -> "pa.Array":
    """The covering struct from a batch's four bbox lists.

    GeoParquet 1.1 gives a row a box if and only if it has a geometry, so an
    empty geometry, which PostGIS gives no bounds, gets NaN bounds.
    """
    values = [
        pa.array(cols[key], type=pa.float64()).fill_null(float("nan"))
        for key in _BBOX_KEYS
    ]
    return pa.StructArray.from_arrays(
        values, fields=list(_BBOX_TYPE), mask=geom.is_null()
    )


def _as_text(value: object) -> str:
    """An array as JSON, so readers can parse it; anything else as str()."""
    if isinstance(value, list):
        return json.dumps(value, default=str, ensure_ascii=False)
    return str(value)


def _text(values: list) -> "pa.Array":
    return pa.array(
        [None if v is None else _as_text(v) for v in values], type=pa.string()
    )


_SCALAR_TYPES: dict[str, pa.DataType] = {
    "int2": pa.int16(),
    "int4": pa.int32(),
    "int8": pa.int64(),
    "float4": pa.float32(),
    "float8": pa.float64(),
    "bool": pa.bool_(),
    "date": pa.date32(),
    "timestamp": pa.timestamp("us"),
    "timestamptz": pa.timestamp("us", tz="UTC"),
    "bytea": pa.binary(),
}

_COLUMN_TYPES_SQL = """
    WITH RECURSIVE chain AS (
        SELECT a.attname, t.typname, t.typtype::text AS typtype,
               t.typcategory::text AS typcategory, t.typnamespace, t.typbasetype,
               t.typtypmod, a.atttypmod AS typmod
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_type t ON t.oid = a.atttypid
        WHERE n.nspname = :schema AND c.relname = :table_name
          AND a.attnum > 0 AND NOT a.attisdropped
        UNION ALL
        SELECT ch.attname, t.typname, t.typtype::text, t.typcategory::text,
               t.typnamespace, t.typbasetype, t.typtypmod,
               CASE WHEN ch.typmod = -1 THEN ch.typtypmod ELSE ch.typmod END
        FROM chain ch
        JOIN pg_type t ON t.oid = ch.typbasetype
        WHERE ch.typtype = 'd'
    )
    SELECT attname, typname, typcategory, typmod FROM chain
    WHERE typtype <> 'd' AND typnamespace = 'pg_catalog'::regnamespace
"""


def _arrow_type(typname: str, typmod: int) -> pa.DataType | None:
    """The Arrow type for a Postgres base type, or None when none fits.

    ``numeric`` is declared only with a precision and a scale Arrow can hold.
    Postgres also allows a negative scale or one above the precision.
    """
    if typname == "numeric" and typmod >= 4:
        precision, scale = ((typmod - 4) >> 16) & 0xFFFF, (typmod - 4) & 0x7FF
        if scale >= 1024:
            scale -= 2048
        if 0 <= scale <= precision <= 38:
            return pa.decimal128(precision, scale)
        if 0 <= scale <= precision <= 76:
            return pa.decimal256(precision, scale)
        return None
    return _SCALAR_TYPES.get(typname)


async def _declared_column_types(
    db: AsyncSession,
    table_name: str,
    schema: str,
    attr_names: list[str],
    json_columns: frozenset[str],
) -> dict[str, pa.DataType]:
    """Arrow types for ``attr_names`` taken from the table's column types.

    A column whose type has no clean Arrow equivalent is left out, so its
    type is inferred from its values.

    Fixing them before the first row is read keeps a column's type the same
    in every batch, however its values happen to look.
    """
    rows = (
        await db.execute(
            text(_COLUMN_TYPES_SQL).bindparams(schema=schema, table_name=table_name)
        )
    ).all()
    declared: dict[str, pa.DataType] = {}
    for name, typname, category, typmod in rows:
        if name not in attr_names:
            continue
        if name in json_columns:
            declared[name] = pa.string()
            continue
        # Array columns carry no dimensionality, so their nesting is inferred.
        arrow = None if category == "A" else _arrow_type(typname, typmod)
        if arrow is not None:
            declared[name] = arrow
    return declared


def build_geoparquet_table(
    geom: list[bytes | None],
    cols: dict[str, list],
    attr_names: list[str],
    geom_col: str = "geometry",
    column_types: dict[str, pa.DataType] | None = None,
) -> "pa.Table":
    """Build a GeoParquet-annotated Arrow table from columnar Python values.

    WKB geometry lives in ``geom_col`` (renamed off "geometry" only when a
    user attribute claims that name). When ``cols`` carries the four
    ``_BBOX_KEYS`` lists, they become a ``bbox`` struct column (renamed the
    same way) declared as the geometry's covering. A column listed in
    ``column_types`` is built as that type; the others are inferred from their
    values. A column pyarrow can't build falls back to string so the export
    still succeeds.
    Pure/DB-free, unit-testable.
    """
    arrays: dict[str, "pa.Array"] = {}
    for name in attr_names:
        declared = (column_types or {}).get(name)
        if declared is not None and pa.types.is_string(declared):
            arrays[name] = _text(cols[name])
            continue
        try:
            array = pa.array(cols[name])
            # A safe cast raises on a value the declared type would alter, such
            # as 1.75 into an integer; pa.array(type=) would truncate it.
            arrays[name] = array if declared is None else array.cast(declared)
        except (
            pa.ArrowInvalid,
            pa.ArrowTypeError,
            pa.ArrowNotImplementedError,
            OverflowError,
        ):
            arrays[name] = _text(cols[name])
    arrays[geom_col] = pa.array(geom, type=pa.binary())
    bbox_col = None
    if all(key in cols for key in _BBOX_KEYS):
        bbox_col = _bbox_column_name(attr_names)
        arrays[bbox_col] = _bbox_array(arrays[geom_col], cols)

    table = pa.table(arrays)
    return table.replace_schema_metadata(
        {b"geo": json.dumps(_geo_metadata(geom_col, bbox_col)).encode("utf-8")}
    )


def _common_type(current: pa.DataType, incoming: pa.DataType) -> pa.DataType | None:
    """The type holding the values of both, or None when none does.

    Arrow's promotion widens null, struct and numeric types and the element of
    a list. It takes the larger precision and the larger scale of two decimals
    separately, which can drop integer digits, so decimals are widened here by
    digit counts instead.
    """
    if current.equals(incoming):
        return current
    if pa.types.is_list(current) and pa.types.is_list(incoming):
        element = _common_type(current.value_type, incoming.value_type)
        return None if element is None else pa.list_(element)
    if pa.types.is_decimal(current) and pa.types.is_decimal(incoming):
        scale = max(current.scale, incoming.scale)
        precision = scale + max(
            current.precision - current.scale, incoming.precision - incoming.scale
        )
        if precision <= 38:
            return pa.decimal128(precision, scale)
        return pa.decimal256(precision, scale) if precision <= 76 else None
    try:
        unified = pa.unify_schemas(
            [pa.schema([("c", current)]), pa.schema([("c", incoming)])],
            promote_options="permissive",
        )
    except pa.ArrowTypeError:
        return None
    return unified.field("c").type


def _wider_type(current: pa.DataType, incoming: pa.DataType) -> pa.DataType:
    """The type holding the values of both, or string when none does.

    A conflict inside a list, such as arrays of different depth, makes the
    whole column string, as it does within one batch.
    """
    common = _common_type(current, incoming)
    return pa.string() if common is None else common


def _conform(table: pa.Table, schema: pa.Schema) -> pa.Table:
    """Cast ``table`` to ``schema``.

    A column that has to become string is stringified the way
    build_geoparquet_table's fallback does, because Arrow cannot cast nested
    values to string.
    """
    columns = []
    for field, column in zip(schema, table.columns):
        if pa.types.is_string(field.type) and not pa.types.is_string(column.type):
            column = _text(column.to_pylist())
        else:
            column = column.cast(field.type)
        columns.append(column)
    return pa.table(columns, schema=schema)


class _ExportStopped(Exception):
    """Raised in the writer thread when the export was cancelled or timed out."""


class _GeoParquetWriter:
    """Appends batches to one GeoParquet file under a single file schema.

    Each batch infers its own Arrow types, so a column that is all NULL in an
    early batch, or whose later decimals have more digits, does not fit the
    schema the first batch fixed. Such a batch starts a new segment file under
    the wider schema, and ``close`` copies the segments into the output file
    in one pass. A selection whose types hold steady is one segment, renamed.

    Blocking; call ``write`` and ``close`` via _run_in_thread so they don't
    stall the event loop and stop between row groups when cancelled.
    """

    def __init__(
        self,
        output_path: str,
        attr_names: list[str],
        geom_col: str,
        column_types: dict[str, pa.DataType] | None = None,
    ) -> None:
        self._path = output_path
        self._attr_names = attr_names
        self._geom_col = geom_col
        self._column_types = column_types
        self._writer: pq.ParquetWriter | None = None
        self._segments: list[str] = []
        self._stopping = threading.Event()

    def stop(self) -> None:
        self._stopping.set()

    def declare(self, column_types: dict[str, pa.DataType]) -> None:
        """Set the column types, before the first ``write``."""
        self._column_types = column_types

    def write(self, geom: list[bytes | None], cols: dict[str, list]) -> None:
        table = build_geoparquet_table(
            geom, cols, self._attr_names, self._geom_col, self._column_types
        )
        if self._writer is None:
            self._start_segment(table.schema)
        target = pa.schema(
            [
                field.with_type(_wider_type(field.type, incoming.type))
                for field, incoming in zip(self._writer.schema, table.schema)
            ],
            metadata=self._writer.schema.metadata,
        )
        if not target.equals(self._writer.schema):
            self._writer.close()
            self._start_segment(target)
        self._writer.write_table(
            _conform(table, target), row_group_size=_BATCH_MAX_ROWS
        )

    def _start_segment(self, schema: pa.Schema) -> None:
        path = f"{self._path}.{len(self._segments)}.part"
        self._segments.append(path)
        self._writer = pq.ParquetWriter(path, schema, **_WRITER_OPTIONS)

    def close(self) -> None:
        if self._writer is None:
            # An empty selection still yields a valid file carrying the geo metadata.
            empty = build_geoparquet_table(
                [],
                {name: [] for name in [*self._attr_names, *_BBOX_KEYS]},
                self._attr_names,
                self._geom_col,
                self._column_types,
            )
            pq.write_table(empty, self._path, **_WRITER_OPTIONS)
            return
        self._writer.close()
        schema = self._writer.schema
        if len(self._segments) == 1:
            os.replace(self._segments[0], self._path)
            return
        # The last segment's schema holds every earlier one.
        with pq.ParquetWriter(self._path, schema, **_WRITER_OPTIONS) as output:
            for segment in self._segments:
                with pq.ParquetFile(segment) as source:
                    for i in range(source.num_row_groups):
                        if self._stopping.is_set():
                            raise _ExportStopped
                        output.write_table(_conform(source.read_row_group(i), schema))
                os.remove(segment)

    def abort(self) -> None:
        """Release the file handle of an export that is being discarded."""
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                writer.close()
            except Exception:  # broad: best-effort close of a file about to be deleted
                pass


class ParquetExportPlan(NamedTuple):
    """The validated selection a parquet export will read. No bytes produced."""

    attr_names: list[str]
    where_sql: str
    params: dict
    json_columns: frozenset[str] = frozenset()
    has_gid: bool = False
    # Whether where_sql holds a caller's filter, whose string literals need
    # read_filter_strings_as_rendered in each transaction that runs it.
    filtered: bool = False
    # Whether the rows are small enough in number and size to sort spatially.
    spatial_order: bool = False


async def plan_parquet_export(
    db: AsyncSession,
    table_name: str,
    *,
    schema: str,
    bbox: list[float] | None = None,
    where: str | None = None,
) -> ParquetExportPlan:
    """Everything that decides a parquet export's status, producing no file.

    Split out so the route can run this before answering a HEAD:
    introspection, filter validation and the bounded count are reads a HEAD
    can afford, and a HEAD must not answer 200 for a GET that fails 400/413.

    Raises:
        ValueError: bad filter (unknown column, malformed clause) -> 400.
        ExportTooLargeError: selection over the cap -> 413.
    """
    # Introspect the live table once for both column selection and filter
    # validation: dataset.column_info is nullable, and trusting it could
    # silently export geometry only or reject a valid filter.
    live_columns = await get_column_info(db, table_name, schema=schema)
    attr_names = _attr_names(live_columns)
    # The driver decodes json into Python objects, and Arrow would give every
    # row a struct slot for every key in the column, so Postgres writes these
    # as JSON text. udt_name is a domain's base type, and _json(b) for arrays.
    # The same read says whether gid, which live_columns omits, exists.
    udt_names = {
        name: udt
        for name, (_, udt) in (
            await relation_column_types(db, schema, table_name)
        ).items()
    }
    json_columns = frozenset(
        name
        for name, udt in udt_names.items()
        if udt in ("json", "jsonb", "_json", "_jsonb")
    )

    if where is not None:
        # Same trust boundary as the ogr2ogr -where path: AST allowlist + column
        # check (against the live columns), then interpolate the canonical
        # re-render, never the raw bytes.
        safe_where = validate_where_clause(where, live_columns)
        await reject_ill_typed_filter(
            db,
            table_name=table_name,
            schema=schema,
            where=where,
            safe_where=safe_where,
        )
    else:
        safe_where = None

    # No blanket geom_4326 IS NOT NULL: a full export keeps null-geometry
    # rows (like the feature read path and other formats). A bbox filter
    # still drops them naturally — null neither && nor ST_Intersects.
    clauses: list[str] = []
    params: dict = {}
    if bbox is not None:
        # Mirrors the features query bbox semantics (features/service.py): an
        # && prefilter plus exact ST_Intersects, split at the antimeridian when
        # minx > maxx. The shared builder in export/ogr.py makes the ogr2ogr
        # path split identically.
        clauses.append(bbox_where_sql(bbox))
        params.update(minx=bbox[0], miny=bbox[1], maxx=bbox[2], maxy=bbox[3])
    if safe_where is not None:
        clauses.append(f"({sql_for_text(safe_where)})")
    where_sql = " AND ".join(clauses) if clauses else "TRUE"

    # Parquet skips the ogr2ogr cap check, so count the actual selection here
    # (LIMIT stops the scan at cap+1) before streaming it.
    count_sql = (
        f"SELECT COUNT(*) FROM (SELECT 1 FROM "
        f"{_qtable(table_name, schema=schema)} t "
        f"WHERE {where_sql} LIMIT :__cap) sub"
    )
    if where is not None:
        await read_filter_strings_as_rendered(db)
    count = (
        await db.execute(
            text(count_sql).bindparams(**params, __cap=_MAX_EXPORT_FEATURES + 1),
            execution_options=UNCACHED,
        )
    ).scalar_one()
    if count > _MAX_EXPORT_FEATURES:
        raise ExportTooLargeError(
            f"Export selects more than {_MAX_EXPORT_FEATURES} features; narrow it "
            "with a bbox or attribute filter."
        )

    return ParquetExportPlan(
        attr_names,
        where_sql,
        params,
        json_columns,
        "gid" in udt_names,
        filtered=where is not None,
        spatial_order=0 < count <= _SPATIAL_ORDER_MAX_ROWS
        and await _estimated_bytes(db, table_name, schema, count)
        <= _SPATIAL_ORDER_MAX_BYTES,
    )


async def _estimated_bytes(
    db: AsyncSession, table_name: str, schema: str, rows: int
) -> float:
    """The table bytes ``rows`` of its rows occupy, from the size per row.

    Catalog reads only; a partitioned table is sized by its leaf partitions.
    Infinite when the size is unknown: a view or a foreign table (also as a
    partition) stores nothing PostgreSQL can measure. Statistics older than
    the table's growth overstate the size per row, the safe way.
    """
    size, reltuples, measurable = (
        await db.execute(
            text(
                "SELECT sum(pg_table_size(s.oid))::float8, "
                "sum(greatest(s.reltuples, 0))::float8, "
                "bool_and(s.relkind IN ('r', 'm')) "
                "FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "CROSS JOIN LATERAL ("
                "  SELECT c.oid AS relid WHERE c.relkind <> 'p' "
                "  UNION SELECT relid FROM pg_partition_tree(c.oid) WHERE isleaf"
                ") m "
                "JOIN pg_class s ON s.oid = m.relid "
                "WHERE n.nspname = :schema AND c.relname = :table"
            ).bindparams(schema=schema, table=table_name)
        )
    ).one()
    if not measurable or not size:
        return math.inf
    return size * rows / max(reltuples, rows, 1)


def _approx_bytes(value: object) -> int:
    """Python memory held by one cell, counting the elements of an array value."""
    if isinstance(value, (list, tuple)):
        return sys.getsizeof(value) + sum(_approx_bytes(v) for v in value)
    return sys.getsizeof(value)


async def _stream_batches(
    db: AsyncSession,
    sql: str,
    params: dict,
    attr_names: list[str],
    geom_idx: int,
) -> AsyncIterator[tuple[list[bytes | None], dict[str, list]]]:
    """Yield the planned selection as columnar batches of bounded size.

    A batch ends at ``_BATCH_MAX_ROWS`` rows or ``_BATCH_MAX_BYTES`` of
    accumulated values, whichever comes first, so a few very wide rows flush
    early instead of growing a batch without limit.
    """
    geom: list[bytes | None] = []
    cols: dict[str, list] = {name: [] for name in attr_names}
    held = 0

    result = await db.stream(text(sql).bindparams(**params), execution_options=UNCACHED)
    while rows := await result.fetchmany(_FETCH_ROWS):
        for row in rows:
            for i, name in enumerate(attr_names):
                cols[name].append(row[i])
                held += _approx_bytes(row[i])
            wkb = row[geom_idx]
            geom.append(bytes(wkb) if wkb is not None else None)
            held += _approx_bytes(wkb)

            if len(geom) >= _BATCH_MAX_ROWS or held >= _BATCH_MAX_BYTES:
                yield geom, cols
                geom = []
                cols = {name: [] for name in attr_names}
                held = 0

    if geom:
        yield geom, cols


async def _run_in_thread(
    sink: _GeoParquetWriter, fn: Callable[..., None], *args
) -> None:
    """``run_in_thread_draining``, but a cancellation first tells ``sink`` to stop.

    The sink checks between row groups, so draining it after a timeout or a
    cancellation waits for one more row group rather than a whole pass.
    """
    drained = asyncio.ensure_future(run_in_thread_draining(fn, *args))
    try:
        await asyncio.wait({drained})
    except asyncio.CancelledError:
        sink.stop()
        while not drained.done():
            try:
                await asyncio.wait({drained})
            except asyncio.CancelledError:
                pass
        if not drained.cancelled():
            drained.exception()  # retrieved; the cancellation is what propagates
        raise
    drained.result()


async def _write_batches(
    sink: _GeoParquetWriter,
    db: AsyncSession,
    sql: str,
    params: dict,
    attr_names: list[str],
    geom_idx: int,
) -> None:
    """Append each batch of the row stream to ``sink``, then close it.

    Split out of ``export_parquet`` so ``asyncio.wait_for`` there bounds
    exactly this, the row source, its encoding and the final copy of the
    segments, rather than the query construction and file setup around it.
    """
    async for geom, cols in _stream_batches(db, sql, params, attr_names, geom_idx):
        # CPU-bound Arrow encode+write can block the loop for a large batch;
        # threaded and drained (mirrors export/service.py's shapefile zip) so a
        # disconnect can't rmtree temp_dir mid-write.
        await _run_in_thread(sink, sink.write, geom, cols)
        # The generator starts the next batch only after this loop resumes, so
        # drop ours first or two batches are live at once.
        del geom, cols
    await _run_in_thread(sink, sink.close)


async def _set_local_statement_timeout(db: AsyncSession, value: str) -> str:
    """Set ``statement_timeout`` until the transaction ends; return the old value."""
    previous = (
        await db.execute(text("SELECT current_setting('statement_timeout')"))
    ).scalar_one()
    await db.execute(
        text("SELECT set_config('statement_timeout', :value, true)").bindparams(
            value=value
        )
    )
    return previous


async def export_parquet(
    db: AsyncSession,
    table_name: str,
    dataset_name: str,
    *,
    schema: str,
    plan: ParquetExportPlan,
    deadline: float | None = None,
    ordered: bool = False,
    as_reader: bool = False,
) -> tuple[str, str, str]:
    """Write the planned selection to a GeoParquet file.

    Takes the plan from ``plan_parquet_export`` rather than deriving it, so
    the route can decide the response status before committing to bytes.

    Returns (file_path, download_filename, media_type). The caller owns the
    returned file's parent directory (FileResponse background cleanup).
    Rows are written in bounded batches, so memory does not grow with the
    selection.

    ordered: order by ``gid`` (the plan must have one), after the spatial
        order when the plan chose it, so a heap scan's order, or the order a
        sort meets equal geometries in, can't move the bytes with an UPDATE
        or a synchronized scan. Unchanged data writes the same bytes unless
        the plan's choice flips: it reads the table's size statistics, which
        VACUUM and ANALYZE change, and the PostGIS version sets the order.
    deadline: ``time.monotonic()`` stamp for the whole request. Reuses
        ``export_subprocess_timeout_seconds`` since an unindexed table can
        stream past the edge-proxy window with nothing else to stop it. None
        outside a request.
    as_reader: read as ``geolens_reader``, as ``export_reader`` answered for
        this request.
    """
    attr_names, where_sql, params, json_columns = plan[:4]

    # Attribute columns are selected directly (not via to_jsonb) so the async
    # driver returns native Python values and Arrow infers real types; json
    # columns come back as their JSON text. The covering's four values and
    # then the geometry follow the attributes and are read positionally, so a
    # user column sharing an alias can't shadow them.
    select_parts = []
    for name in attr_names:
        ident = f"t.{quote_ident_for_text(name)}"
        select_parts.append(
            f"to_json({ident})::text" if name in json_columns else ident
        )
    select_parts.extend(_OUT_SQL)
    geom_idx = len(select_parts) - 1
    order_by = ["t.gid"] if ordered else []
    if plan.spatial_order:
        # PostGIS orders geometry along a Hilbert curve, so nearby features
        # land in the same row groups and the covering's statistics stay tight.
        order_by.insert(0, "o.geom NULLS LAST")
    order_sql = f" ORDER BY {', '.join(order_by)}" if order_by else ""

    exports_root = ensure_staging_ready(
        os.path.join(settings.upload_staging_dir, "exports")
    )
    temp_dir = str(exports_root / uuid.uuid4().hex)
    os.mkdir(temp_dir)
    filename, _ = export_descriptor(dataset_name, "parquet")
    output_path = os.path.join(temp_dir, "export.parquet")
    sink = _GeoParquetWriter(output_path, attr_names, _geometry_column_name(attr_names))

    async def _declare_and_write() -> None:
        # Types are read under a lock held until the stream ends, because the
        # route releases its connection after planning and a reupload that swaps
        # the table needs ACCESS EXCLUSIVE. The wait for the lock is bounded by
        # the same budget as the stream.
        if plan.filtered:
            await read_filter_strings_as_rendered(db)
        quoted = _qtable(table_name, schema=schema)
        try:
            async with db.begin_nested():
                await db.execute(text(f"LOCK TABLE {quoted} IN ACCESS SHARE MODE"))
        except DBAPIError as exc:
            if sqlstate(exc) != WRONG_OBJECT_TYPE:
                raise
            # LOCK TABLE refuses a materialized view or a foreign table. A
            # statement that plans against the relation takes the same lock
            # until the transaction ends, and a false filter reads no rows.
            await db.execute(text(f"SELECT 1 FROM {quoted} WHERE false"))
        state = await probe_geom_4326(db, table_name, schema=schema)
        geom_sql = _SOURCE_GEOM_SQL if state.source_is_geometry else _RENDER_GEOM_SQL
        sql = (
            f"SELECT {', '.join(select_parts)} FROM {quoted} t "
            f"{_OUT_GEOM_JOIN.format(geom_sql)} WHERE {where_sql}{order_sql}"
        )
        sink.declare(
            await _declared_column_types(
                db, table_name, schema, attr_names, json_columns
            )
        )
        previous_timeout = None
        if plan.spatial_order:
            # The sort finishes inside the first fetch, so the per-statement
            # timeout, which a streamed read meets once per fetch, would bound
            # the whole read. The wait_for below bounds it instead.
            previous_timeout = await _set_local_statement_timeout(
                db, f"{int(row_stream_timeout * 1000)}ms"
            )
        await _write_batches(
            sink, db, sql, params, [*attr_names, *_BBOX_KEYS], geom_idx
        )
        if previous_timeout is not None:
            # A failure leaves it to the transaction, which the caller ends.
            await _set_local_statement_timeout(db, previous_timeout)

    row_stream_timeout = export_subprocess_timeout_seconds(deadline)
    try:
        async with export_reader(db, table_name, schema=schema, as_reader=as_reader):
            try:
                await asyncio.wait_for(
                    _declare_and_write(),
                    timeout=row_stream_timeout,
                )
            except asyncio.TimeoutError:
                raise ExportError(
                    f"GeoParquet export timed out after {int(row_stream_timeout)}s "
                    "— the row source or the write is too slow"
                )
    except BaseException:
        sink.abort()
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    return output_path, filename, PARQUET_MEDIA_TYPE
