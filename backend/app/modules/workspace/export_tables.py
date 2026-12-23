"""A dataset's feature table as one Parquet file, and its relationships' counts.

The schema comes from the table's declared types, never from its values. A
type that Arrow or the driver would change travels as PostgreSQL's own text,
which the importer casts back by the type the dataset JSON names.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

import pyarrow as pa
import structlog
from sqlalchemy import RowMapping, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.feature_ids import FEATURE_IDS_REPEAT, FEATURE_IDS_UNVERIFIED
from app.core.db.sqlstate import sqlstate
from app.modules.workspace.column_types import ColumnType, parse_column_type
from app.modules.workspace.export_snapshot import (
    NAME_RETRIES,
    NameMoved,
    RelationFacts,
    TableChanged,
    adopt,
    check_inheritance,
    lock_and_check,
    qualified_name,
    relation_facts,
    relation_oid,
)
from app.platform.sql_text import quote_ident_for_text
from app.processing.export.parquet_rows import write_rows
from app.processing.ingest.gid_uniqueness import feature_id_issue

logger = structlog.stdlib.get_logger(__name__)

# PostgreSQL spells text values by these, and an operator can change them for
# the whole database. The importer sets the same ones before it casts back.
TEXT_SETTINGS: tuple[tuple[str, str], ...] = (
    ("DateStyle", "ISO, YMD"),
    ("IntervalStyle", "postgres"),
    ("TimeZone", "UTC"),
    ("extra_float_digits", "1"),
    ("bytea_output", "hex"),
)
_OWN_COLUMNS = ("gid", "geom", "geom_4326")
_ARROW_DECIMAL_DIGITS = 76
_INTEGER_ARROW = {"smallint": pa.int16(), "integer": pa.int32(), "bigint": pa.int64()}
_PLAIN_ARROW = {
    **_INTEGER_ARROW,
    "real": pa.float32(),
    "double precision": pa.float64(),
    "boolean": pa.bool_(),
    "text": pa.string(),
    "character varying": pa.string(),
    "character": pa.string(),
    "bytea": pa.binary(),
}


class MixedSrid(Exception):
    """The stored SRIDs disagree with one another or with the dataset."""


@dataclass
class ColumnPlan:
    name: str
    declared: str
    nullable: bool
    parsed: ColumnType | None
    # Set from the snapshot's facts; widened to text after the odd-value scan.
    arrow: pa.DataType | None
    check: str | None  # "date" or "nan": a value that makes it travel as text

    def entry(self) -> dict[str, Any]:
        if self.parsed is None:
            return {
                "name": self.name,
                "type": "text",
                "nullable": self.nullable,
                "source_type": self.declared[:200],
            }
        return {"name": self.name, "type": self.parsed.sql, "nullable": self.nullable}


@dataclass
class TablePlan:
    """What the catalog transaction knows of one dataset's table."""

    dataset_id: uuid.UUID
    title: str
    oid: int
    facts: RelationFacts
    relkind: str
    columns: list[ColumnPlan]
    has_gid: bool
    gid_type: str | None
    geometry: str | None  # the geometry column's declared type, when there is one
    srid: int | None
    geometry_type: str | None
    declared_srid: int | None


@dataclass
class TableResult:
    table: dict[str, Any]
    rows: int
    report: list[dict[str, Any]] = field(default_factory=list)


def _arrow(parsed: ColumnType | None) -> tuple[pa.DataType | None, str | None]:
    """The Arrow type a column has, or None to travel as text, and what to check."""
    if parsed is None or parsed.array:
        return None, None
    if parsed.name in _PLAIN_ARROW:
        return _PLAIN_ARROW[parsed.name], None
    if parsed.name == "date":
        return pa.date32(), "date"
    if parsed.name == "timestamp":
        return pa.timestamp("us", tz="UTC" if parsed.time_zone else None), "date"
    if parsed.name == "numeric" and parsed.args:
        precision, scale = parsed.args
        if not 0 <= scale <= precision <= _ARROW_DECIMAL_DIGITS:
            return None, None
        decimal = pa.decimal128 if precision <= 38 else pa.decimal256
        return decimal(precision, scale), "nan"
    # uuid, json, jsonb, interval, time and numeric without a precision.
    return None, None


_COLUMN_TYPES = text("""
    WITH RECURSIVE chain(attnum, typid, typmod, depth) AS (
        SELECT a.attnum, a.atttypid, a.atttypmod, 0 FROM pg_attribute a
        WHERE a.attrelid = :oid AND a.attnum > 0 AND NOT a.attisdropped
        UNION ALL
        SELECT c.attnum, t.typbasetype, t.typtypmod, c.depth + 1
        FROM chain c JOIN pg_type t ON t.oid = c.typid WHERE t.typtype = 'd'
    )
    SELECT a.attname, a.attnotnull, base.declared,
           CASE WHEN a.attname = 'geom' THEN postgis_typmod_type(base.typmod) END,
           CASE WHEN a.attname = 'geom' THEN postgis_typmod_srid(base.typmod) END
    FROM pg_attribute a
    JOIN (
        SELECT DISTINCT ON (attnum) attnum, typmod, format_type(typid, typmod) AS declared
        FROM chain ORDER BY attnum, depth DESC
    ) base ON base.attnum = a.attnum
    WHERE a.attrelid = :oid
    ORDER BY a.attnum
""")


async def plan_table(
    session: AsyncSession,
    *,
    schema: str,
    dataset_id: uuid.UUID,
    title: str,
    table_name: str,
    srid: int | None,
    geometry_type: str | None,
) -> TablePlan | None:
    """The table's facts in the catalog transaction's snapshot; None when it has none."""
    oid = await relation_oid(session, schema, table_name)
    facts = None if oid is None else await relation_facts(session, oid)
    if oid is None or facts is None:
        return None
    relkind = next(kind for rel, kind, _n, _c in facts.relations if rel == oid)
    columns: list[ColumnPlan] = []
    gid_type = geometry = None
    declared_srid = None
    has_gid = False
    result = await session.execute(_COLUMN_TYPES, {"oid": oid})
    for name, not_null, declared, kind, code in result:
        if name == "gid":
            has_gid, gid_type = True, declared
            continue
        if name == "geom":
            geometry = kind.upper()
            declared_srid = code if code > 0 else None
            continue
        if name in _OWN_COLUMNS:
            continue
        parsed = parse_column_type(declared)
        arrow, check = _arrow(parsed)
        columns.append(ColumnPlan(name, declared, not not_null, parsed, arrow, check))
    return TablePlan(
        dataset_id=dataset_id,
        title=title,
        oid=oid,
        facts=facts,
        relkind=relkind,
        columns=columns,
        has_gid=has_gid,
        gid_type=gid_type,
        geometry=geometry,
        srid=srid,
        geometry_type=geometry_type,
        declared_srid=declared_srid,
    )


async def _crs(reader: AsyncSession, srid: int) -> dict | None:
    epsg = await reader.scalar(
        text(
            "SELECT auth_srid FROM spatial_ref_sys WHERE srid = :srid "
            "AND upper(auth_name) = 'EPSG'"
        ),
        {"srid": srid},
    )
    return _projjson(epsg)


def _projjson(epsg: object) -> dict | None:
    """The EPSG code's CRS as PROJJSON, from the PROJ database alone.

    Only an integer code is looked up: the row's own CRS text may name files
    PROJ would open, and that text is parsed only in the raster probe child.
    """
    if not isinstance(epsg, int) or isinstance(epsg, bool) or epsg <= 0:
        return None
    from rasterio.crs import CRS
    from rasterio.errors import CRSError

    try:
        return CRS.from_epsg(epsg).to_dict(projjson=True)
    except CRSError:
        return None


async def export_table(
    snapshot_id: str, plan: TablePlan, checker: AsyncSession, path: Path | BinaryIO
) -> TableResult:
    """Write ``plan``'s rows as they were at the snapshot to a path or open binary stream.

    Raises ``TableChanged`` when the table differs from the snapshot or is
    gone, ``MixedSrid`` and ``ValueChanged`` for values the package can't
    carry, and ``SnapshotGone``.
    """
    from app.core.db import async_session

    for _attempt in range(NAME_RETRIES):
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            await set_text_settings(reader)
            try:
                [(schema, name)] = await lock_and_check(
                    reader, checker, [(plan.oid, plan.facts)]
                )
            except NameMoved:
                await reader.rollback()
                continue
            try:
                result = await _read(reader, plan, schema, name, path)
                await check_inheritance(reader, checker, plan.oid, plan.facts)
                return result
            finally:
                await reader.rollback()
    raise TableChanged


async def set_text_settings(session: AsyncSession) -> None:
    """``SET LOCAL`` each of ``TEXT_SETTINGS`` in ``session``'s transaction."""
    for name, value in TEXT_SETTINGS:
        await session.execute(text(f"SET LOCAL {name} = '{value}'"))


# GeoParquet 1.1 permits only simple features. ST_Dump flattens a MultiCurve
# of straight lines into LineStrings, hiding the unsupported container.
_GEOPARQUET_TYPES = [
    "POINT",
    "LINESTRING",
    "POLYGON",
    "MULTIPOINT",
    "MULTILINESTRING",
    "MULTIPOLYGON",
    "GEOMETRYCOLLECTION",
]
_GEOMETRY_CHECKS = """
    min(ST_SRID(geom)) AS min_srid, max(ST_SRID(geom)) AS max_srid,
    bit_or(1 << ST_Zmflag(geom)) AS zm,
    bool_or(CASE WHEN GeometryType(geom) = 'GEOMETRYCOLLECTION' THEN EXISTS (
        WITH RECURSIVE parts(g) AS (
            SELECT ST_GeometryN(src.geom, i)
            FROM generate_series(1, ST_NumGeometries(src.geom)) i
            UNION ALL
            SELECT ST_GeometryN(g, i) FROM parts
            CROSS JOIN LATERAL generate_series(1, ST_NumGeometries(g)) i
            WHERE GeometryType(g) = 'GEOMETRYCOLLECTION'
        )
        SELECT FROM parts WHERE GeometryType(g) <> ALL(:basic)
    ) ELSE GeometryType(geom) <> ALL(:basic) END) AS non_basic
"""


@dataclass(frozen=True)
class _Geometry:
    srid: int | None
    dimensions: str
    plain_wkb: bool
    mixed_dimensions: bool


def _geometry(plan: TablePlan, row: RowMapping) -> _Geometry:
    observed = row["min_srid"]
    if observed != row["max_srid"]:
        raise MixedSrid
    stored = plan.declared_srid if observed is None else observed
    if plan.srid is not None and stored is not None and plan.srid != stored:
        raise MixedSrid
    srid = plan.srid or stored or None
    zm = row["zm"]
    if zm is None:
        # The typmod is the only evidence for empty and all-NULL columns.
        assert plan.geometry is not None
        kind = plan.geometry.rstrip("ZM")
        has_z = plan.geometry.endswith(("Z", "ZM"))
        has_m = plan.geometry.endswith("M")
        non_basic = kind != "GEOMETRY" and kind not in _GEOPARQUET_TYPES
    else:
        has_z, has_m = bool(zm & 0b1100), bool(zm & 0b1010)
        non_basic = row["non_basic"]
    dimensions = "XY" + ("Z" if has_z else "") + ("M" if has_m else "")
    return _Geometry(
        srid,
        dimensions,
        plain_wkb=has_m or non_basic,
        mixed_dimensions=(zm or 0).bit_count() > 1,
    )


async def _odd_values(
    reader: AsyncSession, plan: TablePlan, table: str
) -> tuple[set[str], _Geometry | None]:
    """The columns that must travel as text and the geometry's storage facts."""
    checks: list[str] = []
    for index, column in enumerate(plan.columns):
        name = quote_ident_for_text(column.name)
        if column.check == "date":
            checks.append(
                f"bool_or(NOT isfinite({name}) OR {name} < '0001-01-01' "
                f"OR {name} >= '9999-12-31') AS c{index}"
            )
        elif column.check == "nan":
            checks.append(f"bool_or({name} = 'NaN') AS c{index}")
    if plan.geometry is not None:
        checks.append(_GEOMETRY_CHECKS)
    if not checks:
        return set(), None
    row = (
        (
            await reader.execute(
                text(f"SELECT {', '.join(checks)} FROM {table} AS src"),
                {"basic": _GEOPARQUET_TYPES} if plan.geometry is not None else {},
            )
        )
        .one()
        ._mapping
    )
    odd = {
        column.name
        for index, column in enumerate(plan.columns)
        if row.get(f"c{index}") is True
    }
    return odd, _geometry(plan, row) if plan.geometry is not None else None


async def _sequence(
    reader: AsyncSession, schema: str, name: str
) -> tuple[int | None, bool]:
    """The last value of the sequence ``gid``'s default uses, and whether it was readable.

    Without the privilege PostgreSQL shows null, which looks like "never used",
    so the privilege is asked first. Replacing a serial default leaves the old
    sequence owned by the column. Prefer the default's dependency and fall back
    to ownership for identity columns.
    """
    row = (
        await reader.execute(
            text(
                "WITH t AS (SELECT to_regclass(format('%I.%I', "
                "CAST(:schema AS text), CAST(:name AS text))) AS oid) "
                "SELECT s.oid::regclass::text AS name, "
                "has_sequence_privilege(s.oid, 'SELECT') AS readable "
                "FROM pg_class s, t WHERE s.oid = COALESCE("
                "(SELECT d.refobjid FROM pg_attrdef ad "
                "JOIN pg_attribute a ON a.attrelid = ad.adrelid AND a.attnum = ad.adnum "
                "JOIN pg_depend d ON d.classid = 'pg_attrdef'::regclass "
                "AND d.objid = ad.oid AND d.refclassid = 'pg_class'::regclass "
                "JOIN pg_class q ON q.oid = d.refobjid AND q.relkind = 'S' "
                "WHERE ad.adrelid = t.oid AND a.attname = 'gid' LIMIT 1), "
                "to_regclass(pg_get_serial_sequence(t.oid::text, 'gid')))"
            ),
            {"schema": schema, "name": name},
        )
    ).one_or_none()
    if row is None:
        return None, True
    if not row.readable:
        return None, False
    value = await reader.scalar(
        text("SELECT pg_sequence_last_value(to_regclass(:name))"), {"name": row.name}
    )
    return value, True


async def _view_needs_renumbering(reader: AsyncSession, schema: str, name: str) -> bool:
    issue = await feature_id_issue(reader, name, schema=schema)
    if issue != FEATURE_IDS_UNVERIFIED:
        return issue == FEATURE_IDS_REPEAT
    # The registration timeout proves nothing about the IDs. Finish
    # in this snapshot under the export's normal statement timeout.
    table = qualified_name(schema, name)
    result = await reader.execute(
        text(f"SELECT count(*) <> count(DISTINCT gid) FROM {table}")
    )
    return result.scalar_one()


async def _read(
    reader: AsyncSession, plan: TablePlan, schema: str, name: str, path: Path | BinaryIO
) -> TableResult:
    table = qualified_name(schema, name)
    report: list[dict[str, Any]] = []

    def note(code: str, field: str | None = None) -> None:
        report.append(
            {
                "kind": "dataset",
                "id": str(plan.dataset_id),
                "name": plan.title,
                "field": field,
                "code": code,
                "count": None,
            }
        )

    if plan.facts.unresolved:
        note("unchecked_relation")
    if plan.facts.foreign:
        note("foreign_table")
    odd, geometry = await _odd_values(reader, plan, table)
    crs = None
    metadata = None
    if geometry:
        crs = await _crs(reader, geometry.srid) if geometry.srid else None
        if crs is None:
            note("crs_not_epsg" if geometry.srid else "crs_unknown", "srid")
        if geometry.mixed_dimensions:
            note("mixed_dimensions", "geom")
        if geometry.plain_wkb:
            note("geometry_as_wkb", "geom")
            wkb = {"encoding": "WKB", "crs": crs}
            metadata = {b"geolens:geometry": json.dumps(wkb).encode()}
        else:
            metadata = {b"geo": json.dumps(_geo(crs)).encode()}
    renumber = not plan.has_gid or plan.gid_type not in _INTEGER_ARROW
    if not renumber and plan.relkind in ("v", "m", "f"):
        renumber = await _view_needs_renumbering(reader, schema, name)
    sequence: int | None = None
    if renumber:
        note("rows_renumbered")
    else:
        sequence, readable = await _sequence(reader, schema, name)
        if not readable:
            note("sequence_unreadable")

    selects = [
        (
            "row_number() OVER (ORDER BY gid NULLS LAST)"
            if plan.has_gid
            else "row_number() OVER ()"
        )
        if renumber
        else "gid"
    ]
    # The package's narrowest feature key is integer, even for a smallint source.
    key_type = "bigint" if renumber or plan.gid_type == "bigint" else "integer"
    fields = [pa.field("gid", _INTEGER_ARROW[key_type])]
    for column in plan.columns:
        quoted = quote_ident_for_text(column.name)
        if column.arrow is None or column.name in odd:
            selects.append(f"{quoted}::text")
            fields.append(pa.field(column.name, pa.string()))
            if column.parsed is None:
                note("type_as_text", column.name)
        else:
            selects.append(quoted)
            fields.append(pa.field(column.name, column.arrow))
    if geometry:
        selects.append("ST_AsBinary(geom)")
        fields.append(pa.field("geom", pa.binary()))
    else:
        selects.append("NULL::bytea")
    order = "ORDER BY 1" if renumber else "ORDER BY gid"
    rows = await write_rows(
        reader,
        f"SELECT {', '.join(selects)} FROM {table} {order}",
        pa.schema(fields, metadata=metadata),
        path,
        geometry="geom" if plan.geometry is not None else None,
    )
    return TableResult(
        table={
            "srid": geometry.srid if geometry else None,
            **_table_epsg(crs),
            "geometry_type": plan.geometry_type if plan.geometry is not None else None,
            "dimensions": geometry.dimensions if geometry else None,
            "key": None if renumber else "gid",
            "key_type": key_type,
            "sequence": sequence,
            "columns": [column.entry() for column in plan.columns],
            "rows": rows,
        },
        rows=rows,
        report=report,
    )


def _table_epsg(crs: dict | None) -> dict[str, int]:
    """Use the identifier in the file's PROJJSON. A local SRID can differ."""
    match crs:
        case {"id": {"authority": "EPSG", "code": code}} if (
            type(code) is int and code > 0
        ):
            return {"epsg": code}
    return {}


def _geo(crs: dict | None) -> dict[str, Any]:
    # A reader assumes longitude and latitude when crs is missing, so an
    # unknown one is written as null.
    return {
        "version": "1.1.0",
        "primary_column": "geom",
        "columns": {"geom": {"encoding": "WKB", "geometry_types": [], "crs": crs}},
    }


# undefined_function (no = operator) and datatype_mismatch
_NO_COMPARISON = frozenset({"42883", "42804"})


@dataclass(frozen=True)
class RelationshipEnd:
    oid: int
    facts: RelationFacts
    column: str


async def relationship_counts(
    snapshot_id: str,
    checker: AsyncSession,
    source: RelationshipEnd,
    target: RelationshipEnd,
) -> tuple[int, int] | None:
    """Source rows whose value has a match in the target column, and those
    without; nulls count as neither. None when the types don't compare.

    Both tables are locked and checked in one transaction on the snapshot.
    """
    from app.core.db import async_session

    for _attempt in range(NAME_RETRIES):
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            try:
                names = await lock_and_check(
                    reader,
                    checker,
                    [(source.oid, source.facts), (target.oid, target.facts)],
                )
            except NameMoved:
                await reader.rollback()
                continue
            src, tgt = (qualified_name(*name) for name in names)
            sc, tc = (quote_ident_for_text(end.column) for end in (source, target))
            try:
                async with reader.begin_nested():
                    # Distinct targets can compare equal after type coercion.
                    # A semijoin counts each source row once. Materialize only
                    # the keys so the total doesn't reread an expensive view.
                    matched, total = (
                        await reader.execute(
                            text(
                                "WITH source_keys AS MATERIALIZED ("
                                f"SELECT {sc} AS v FROM {src} WHERE {sc} IS NOT NULL) "
                                "SELECT count(*), (SELECT count(*) FROM source_keys) "
                                "FROM source_keys s WHERE EXISTS ("
                                f"SELECT 1 FROM {tgt} t WHERE t.{tc} = s.v)"
                            )
                        )
                    ).one()
                for end in (source, target):
                    await check_inheritance(reader, checker, end.oid, end.facts)
            except DBAPIError as exc:
                if sqlstate(exc) in _NO_COMPARISON:
                    return None
                raise
            finally:
                await reader.rollback()
            return matched, total - matched
    raise TableChanged


async def non_null_rows(
    snapshot_id: str, checker: AsyncSession, end: RelationshipEnd
) -> int:
    """The rows whose ``end.column`` isn't null, or every row without that column."""
    from app.core.db import async_session

    for _attempt in range(NAME_RETRIES):
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            try:
                [name] = await lock_and_check(reader, checker, [(end.oid, end.facts)])
            except NameMoved:
                await reader.rollback()
                continue
            columns = {c[1] for _r, _k, _n, cols in end.facts.relations for c in cols}
            where = (
                f"WHERE {quote_ident_for_text(end.column)} IS NOT NULL"
                if end.column in columns
                else ""
            )
            try:
                count = int(
                    await reader.scalar(
                        text(f"SELECT count(*) FROM {qualified_name(*name)} {where}")
                    )
                )
                await check_inheritance(reader, checker, end.oid, end.facts)
                return count
            finally:
                await reader.rollback()
    raise TableChanged
