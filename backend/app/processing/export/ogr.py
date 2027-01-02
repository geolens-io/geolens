"""Async ogr2ogr export subprocess wrapper for PostGIS-to-file conversion."""

import asyncio
import contextlib
import csv
import math
import os
import time
import uuid
from dataclasses import dataclass

import structlog

from app.core.async_io import run_in_thread_draining
from app.core.config import settings
from app.platform.export_formats import ExportFormat
from app.processing.raster.vrt import gdal_vector_safe_env
from app.core.csv_safety import escape_csv_formula
from app.processing.export.reader import READER_SETTINGS
from app.processing.export.where_validator import canonical_where

# build_pg_conn_str is imported at call scope: a module-scope import snapshots
# it past the test fixture's patch, which would send a test export at the dev
# database.
from app.processing.ingest.ogr import (
    IngestionError,
    _communicate_with_timeout,
    _tenant_reader_subprocess_env,
    scrub_pg_destination_echo,
)
from app.processing.ingest.url_fetch import EDGE_PROXY_READ_TIMEOUT_SECONDS

logger = structlog.get_logger(__name__)


class ExportError(Exception):
    """Raised when an ogr2ogr export subprocess fails."""


# This conversion runs inside the request, so its deadline is the edge proxy's
# read timeout (frontend/nginx.conf's `proxy_read_timeout` on `location
# /api/`), not the offline worker's. It is measured against the request's own
# monotonic clock rather than a fixed allowance, so a slow pre-conversion step
# can't overrun the edge and a fast one hands its unused time to the conversion.

# Reserved for post-subprocess work: format finish (zip/gpkg normalize),
# hash+publish, audit commit. A reservation, not a measurement, sized for a
# multi-GB artifact on same-network storage — a slow step can still overrun.
EXPORT_POST_WORK_MARGIN_SECONDS = 120


def export_post_work_reserve_seconds() -> int:
    """Everything the request still owes after the subprocess exits.

    The margin above plus one ``db_pool_timeout`` (the audit row's checkout
    hasn't happened yet, and an exhausted pool can block the full timeout).
    Reads the live setting so the arithmetic follows it when raised.
    """
    return EXPORT_POST_WORK_MARGIN_SECONDS + settings.db_pool_timeout


# A conversion can't be given zero or negative time. When pre-conversion work
# already ate the window, the request fails through the ordinary timeout path.
EXPORT_BUDGET_FLOOR_SECONDS = 1

_export_reserve_warned = False


def export_subprocess_timeout_seconds(deadline: float | None) -> float:
    """Seconds this conversion may run, measured from the request's clock.

        deadline - time.monotonic() - export_post_work_reserve_seconds()

    floored at ``EXPORT_BUDGET_FLOOR_SECONDS``. ``deadline`` is a
    ``time.monotonic()`` stamp from ``RequestLoggingMiddleware``, offset by
    ``EDGE_PROXY_READ_TIMEOUT_SECONDS``; None means no request context.
    Anchored at the middleware, not the route body, so a slow
    ``Depends(get_optional_user)`` pool checkout is inside the clock.
    """
    global _export_reserve_warned

    reserve = export_post_work_reserve_seconds()
    if reserve >= EDGE_PROXY_READ_TIMEOUT_SECONDS and not _export_reserve_warned:
        # A configuration problem: no export can get time on this deployment.
        _export_reserve_warned = True
        logger.warning(
            "export_post_work_reserve_exceeds_edge_timeout",
            db_pool_timeout=settings.db_pool_timeout,
            edge_proxy_read_timeout=EDGE_PROXY_READ_TIMEOUT_SECONDS,
            reserve=reserve,
            detail=(
                "DB_POOL_TIMEOUT leaves no room for a synchronous export "
                "inside the edge proxy's read timeout; exports will time "
                "out. Lower DB_POOL_TIMEOUT or raise the proxy's "
                "proxy_read_timeout."
            ),
        )

    if deadline is None:
        deadline = time.monotonic() + EDGE_PROXY_READ_TIMEOUT_SECONDS
    remaining = deadline - time.monotonic() - reserve
    return max(remaining, float(EXPORT_BUDGET_FLOOR_SECONDS))


# Defined here, not in `parquet.py` (which imports pyarrow at module scope), so
# the format table can be read without pulling pyarrow in.
PARQUET_MEDIA_TYPE = ExportFormat.parquet.media_type

# Ceiling for full-table exports (by feature count): an unbounded ogr2ogr
# writes an arbitrarily large temp file and holds a worker for the duration. A
# tautological filter (where=1=1) cannot bypass the cap, since oversized
# datasets get a bounded COUNT with the caller's filters applied. The
# subprocess timeout bounds runtime regardless. Parquet never reaches that
# check, so its path enforces the same bound itself.
MAX_EXPORT_FEATURES = 5_000_000

# Formats whose output is the same with or without the source layer's GDAL
# metadata. GeoPackage and FlatGeobuf copy its items and GeoJSON replays stored
# native data, so those keep the lookup.
_NO_LAYER_METADATA_FORMATS = frozenset({"csv", "kml", "kmz", "pmtiles", "shp"})

# The driver writes a .shp before packaging. LIBKML chooses KMZ by extension.
_DRIVERS = {
    ExportFormat.gpkg: "GPKG",
    ExportFormat.geojson: "GeoJSON",
    ExportFormat.shp: "ESRI Shapefile",
    ExportFormat.csv: "CSV",
    ExportFormat.fgb: "FlatGeobuf",
    ExportFormat.pmtiles: "PMTiles",
    ExportFormat.kml: "LIBKML",
    ExportFormat.kmz: "LIBKML",
}
FORMAT_MAP: dict[str, dict[str, str]] = {
    fmt.value: {"driver": driver, "ext": f".{fmt}", "media": fmt.media_type}
    for fmt, driver in _DRIVERS.items()
}

KML_FORMATS = frozenset({"kml", "kmz"})

# LIBKML's column-to-element mappings (GDAL 3.13), all but name and description.
# Pointed at a name no column can have, those columns stay ExtendedData attributes.
_KML_CONTROL_OPTIONS = (
    "ID", "TIMESTAMP", "BEGIN", "END", "ALTITUDEMODE", "TESSELLATE", "EXTRUDE",
    "VISIBILITY", "ICON", "DRAWORDER", "SNIPPET", "HEADING", "TILT", "ROLL",
    "MODEL", "SCALE_X", "SCALE_Y", "SCALE_Z", "NETWORKLINK",
    "NETWORKLINK_REFRESHVISIBILITY", "NETWORKLINK_FLYTOVIEW",
    "NETWORKLINK_REFRESHMODE", "NETWORKLINK_REFRESHINTERVAL",
    "NETWORKLINK_VIEWREFRESHMODE", "NETWORKLINK_VIEWREFRESHTIME",
    "NETWORKLINK_VIEWBOUNDSCALE", "NETWORKLINK_VIEWFORMAT",
    "NETWORKLINK_HTTPQUERY", "CAMERA_LONGITUDE", "CAMERA_LATITUDE",
    "CAMERA_ALTITUDE", "CAMERA_ALTITUDEMODE", "PHOTOOVERLAY", "LEFTFOV",
    "RIGHTFOV", "BOTTOMFOV", "TOPFOV", "NEARFOV", "PHOTOOVERLAY_SHAPE",
)  # fmt: skip
_KML_IMAGEPYRAMID_OPTIONS = ("TILESIZE", "MAXWIDTH", "MAXHEIGHT", "GRIDORIGIN")

# A PostgreSQL identifier is at most 63 bytes, so no column has this name.
_KML_NO_SUCH_FIELD = "x" * 64


def _format_specific_args(format_key: str) -> list[str]:
    """Extra ogr2ogr arguments a format needs; empty for some."""
    args: list[str] = []
    if format_key in _NO_LAYER_METADATA_FORMATS:
        # GDAL's PostgreSQL driver reads layer metadata from ogr_system_tables
        # when that schema exists, and warns when the runtime role has no
        # USAGE on it. These formats write none of it, so the lookup is off.
        args += ["--config", "OGR_PG_ENABLE_METADATA", "NO"]
    if format_key == "shp":
        # The driver's default is Latin-1, which writes other letters as "?" and
        # refuses a column named with them. This also writes the .cpg that tells
        # a reader the encoding.
        args += ["-lco", "ENCODING=UTF-8"]
    if format_key not in KML_FORMATS:
        return args
    options = [f"LIBKML_{name}_FIELD" for name in _KML_CONTROL_OPTIONS]
    options += [f"LIBKML_IMAGEPYRAMID_{name}" for name in _KML_IMAGEPYRAMID_OPTIONS]
    args += [a for key in options for a in ("--config", key, _KML_NO_SUCH_FIELD)]
    # An array written as an int SimpleField reads back as 0; a string field
    # keeps its text.
    return args + [
        "-mapFieldType",
        "IntegerList=String,Integer64List=String,RealList=String,StringList=String",
    ]


# PMTiles' MAXZOOM defaults to 5, too coarse for anything but a world
# overview; MINZOOM is fixed at 0, MAXZOOM capped per export by extent (see
# pmtiles_maxzoom_for_extent). Ceiling of 14 matches the vector-tile
# pyramid's own top zoom (catalog/records/service.py, map builder default).
_PMTILES_MINZOOM = "0"
_PMTILES_MAXZOOM_CEILING = 14
# Unlike the live tile endpoint, the PMTiles writer materializes every tile in
# MINZOOM..MAXZOOM intersecting the data: a wide-extent polygon at fixed z14
# could demand up to 4**14 tiles, exhausting staging disk in a way the
# feature-count cap can't see. So the deepest zoom's tile count is budgeted:
# 4**8 caps a world layer at z8, while a city layer still reaches z14.
_PMTILES_TILE_BUDGET = 65_536


def _mercator_y(lat: float) -> float:
    """Normalized Web-Mercator y in [0, 1] (0 at the north clamp)."""
    lat = max(min(lat, 85.05112878), -85.05112878)
    s = math.sin(math.radians(lat))
    y = 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)
    return min(max(y, 0.0), 1.0)


def pmtiles_maxzoom_for_extent(
    extent: tuple[float, float, float, float] | None,
) -> int:
    """Deepest zoom whose materialized tile count stays within budget.

    ``extent`` is a WGS84 (minx, miny, maxx, maxy) bounds tuple. ``None`` —
    an unknown extent — assumes the whole world, the conservative direction.
    An antimeridian-crossing extent read via shapely ``bounds`` reports the
    long way around, which over-caps but never under-caps.
    """
    if extent is None:
        xspan, yspan = 1.0, 1.0
    else:
        minx, miny, maxx, maxy = extent
        xspan = min(max((maxx - minx) / 360.0, 0.0), 1.0)
        yspan = min(max(_mercator_y(miny) - _mercator_y(maxy), 0.0), 1.0)

    for z in range(_PMTILES_MAXZOOM_CEILING, 0, -1):
        cols = max(1, math.ceil(xspan * (1 << z)))
        rows = max(1, math.ceil(yspan * (1 << z)))
        if cols * rows <= _PMTILES_TILE_BUDGET:
            return z
    return 0


def bbox_where_sql(bbox: list[float], *, literal: bool = False) -> str:
    """Build the ``geom_4326`` bbox predicate for a raw-SQL WHERE fragment.

    A west>east bbox crosses the antimeridian and is emitted as
    ``[minx..180] OR [-180..maxx]`` — one predicate, so a seam-straddling
    feature matches once. Shared with the GeoParquet writer so the two
    export paths can't drift.

    ``literal=True`` renders float literals for the ogr2ogr ``-where`` argv
    element, which can't carry binds.
    """
    if literal:
        minx, miny, maxx, maxy = (repr(float(v)) for v in bbox)
    else:
        minx, miny, maxx, maxy = ":minx", ":miny", ":maxx", ":maxy"

    def envelope(west: str, east: str) -> str:
        env = f"ST_MakeEnvelope({west}, {miny}, {east}, {maxy}, 4326)"
        return f"(geom_4326 && {env} AND ST_Intersects(geom_4326, {env}))"

    if bbox[0] > bbox[2]:
        return f"({envelope(minx, '180')} OR {envelope('-180', maxx)})"
    return envelope(minx, maxx)


# ogr2ogr writes CSV cells verbatim, and the anonymous-reachable export route
# would let an editor's formula cell execute for any visitor who opens it. A
# post-pass escapes them, since ogr2ogr has no layer-creation option for this.
_CSV_FIELD_SIZE_LIMIT = 2**31 - 1

# How often the pass checks the clock: 512 rows honors a deadline within
# milliseconds while staying noise next to the csv parse.
_CSV_DEADLINE_CHECK_ROWS = 512


def _harden_csv_formulas(
    output_path: str,
    hard_deadline: float,
    numeric_columns: frozenset[str] = frozenset(),
    drop_columns: frozenset[str] = frozenset(),
) -> None:
    """Rewrite a just-written CSV with every formula-triggering cell escaped.

    Blocking — call via ``run_in_thread_draining``. Row at a time, so
    memory is bounded by the widest row. ``hard_deadline`` shares the
    request's budget: an export past the edge proxy's window raises
    ``ExportError`` instead of spending the bytes. ``numeric_columns``
    exempts only columns whose declared SQL type is numeric, so a text
    column's digits stay escaped; an unmatched name (WKT, a rename) fails
    toward escaping. Field-size limit is raised and never lowered
    (process-global state). ``drop_columns`` removes columns by header name.
    """
    if csv.field_size_limit() < _CSV_FIELD_SIZE_LIMIT:
        csv.field_size_limit(_CSV_FIELD_SIZE_LIMIT)

    # Preserve GDAL's line ending rather than csv's CRLF default — a client
    # may diff or checksum this file.
    with open(output_path, "rb") as probe:
        head = probe.read(8192)
    terminator = "\r\n" if b"\r\n" in head else "\n"

    hardened_path = output_path + ".hardened"
    try:
        with (
            open(output_path, newline="", encoding="utf-8") as src,
            open(hardened_path, "w", newline="", encoding="utf-8") as dst,
        ):
            writer = csv.writer(dst, lineterminator=terminator)
            numeric_at: frozenset[int] = frozenset()
            kept: list[int] | None = None
            for index, row in enumerate(csv.reader(src)):
                if (
                    index % _CSV_DEADLINE_CHECK_ROWS == 0
                    and time.monotonic() >= hard_deadline
                ):
                    raise ExportError(
                        "CSV export exceeded the request budget while applying "
                        "spreadsheet-formula hardening"
                    )
                if index == 0:
                    # Header names the columns; escape strictly and place the
                    # exemption by position for every row after.
                    numeric_at = frozenset(
                        position
                        for position, name in enumerate(row)
                        if name in numeric_columns
                    )
                    kept = [
                        position
                        for position, name in enumerate(row)
                        if name not in drop_columns
                    ]
                    writer.writerow([escape_csv_formula(row[i]) for i in kept])
                    continue
                assert kept is not None  # the header row always comes first
                writer.writerow(
                    [
                        escape_csv_formula(row[i], allow_numeric=i in numeric_at)
                        for i in kept
                    ]
                )
    except BaseException:
        # Never leave a half-rewritten sibling: the temp dir sweeps by age,
        # so a partial file here would outlive the request.
        with contextlib.suppress(OSError):
            os.unlink(hardened_path)
        raise
    os.replace(hardened_path, output_path)


_XY_COLUMNS = frozenset({"longitude", "latitude"})

# geom_4326 is the WGS 84 copy GeoLens maintains next to every geometry, so the
# coordinates are right whatever CRS the table or the target uses.
_XY_AXIS_SQL = (
    "CASE WHEN ST_GeometryType(t.geom_4326) = 'ST_Point' THEN ST_{axis}(t.geom_4326) "
    "WHEN ST_GeometryType(t.geom_4326) = 'ST_MultiPoint' "
    "AND ST_NumGeometries(t.geom_4326) = 1 "
    "THEN ST_{axis}(ST_GeometryN(t.geom_4326, 1)) END"
)


def _xy_select_sql(schema: str, table_name: str, where: str | None) -> str:
    """The SELECT behind a CSV export with longitude and latitude columns.

    Both names were validated by the caller. ``where`` is the same fragment
    ``-where`` would push down: a validated condition's re-render and the bbox.
    """
    lon = _XY_AXIS_SQL.format(axis="X")
    lat = _XY_AXIS_SQL.format(axis="Y")
    sql = f'SELECT {lon} AS longitude, {lat} AS latitude, t.* FROM "{schema}"."{table_name}" AS t'
    return f"{sql} WHERE {where}" if where else sql


# LIBKML fails a whole file on an invalid polygon or an empty geometry, so
# invalid polygon members are repaired and empty ones dropped. Repairing lines
# would collapse a vertical 3D line to a point; curves are linearized first.
_KML_INVALID_POLYGON_SQL = (
    "(ST_GeometryType(d.geom) = 'ST_Polygon' AND NOT (ST_IsValidDetail(d.geom)).valid)"
)
# ST_Dump yields no row for an empty collection inside a GeometryCollection, so
# that case is read from the structure summary, and only for a collection.
_KML_EMPTY_COLLECTION_SQL = (
    "(CASE WHEN ST_GeometryType(l.g) = 'ST_GeometryCollection' "
    "THEN ST_Summary(l.g) LIKE '% with 0 elements%' ELSE false END)"
)
# KML holds no M, and ST_MakeValid drops it, so it goes first or ST_Collect
# refuses a repaired part beside a kept one. Each OFFSET 0 keeps a subquery from
# being inlined, so a row is projected once.
_KML_PROJECTED_SQL = (
    "(SELECT CASE ST_Zmflag(p.g) WHEN 3 THEN ST_Force3DZ(p.g) "
    "WHEN 1 THEN ST_Force2D(p.g) ELSE p.g END AS g "
    "FROM (SELECT ST_Transform(ST_CurveToLine(t.geom), 4326) AS g OFFSET 0) AS p "
    "OFFSET 0) AS l"
)
# The check reads the stored 2D WGS 84 geometry instead of projecting each row:
# validity and emptiness are 2D, and it is linear already.
_KML_STORED_SQL = "(SELECT t.geom_4326 AS g) AS l"
# True exactly when the repaired geometry differs from l.g.
_KML_NEEDS_REPAIR_SQL = (
    "(l.g IS NOT NULL AND (ST_IsEmpty(l.g) "
    f"OR {_KML_EMPTY_COLLECTION_SQL} "
    "OR EXISTS (SELECT 1 FROM ST_Dump(l.g) AS d "
    f"WHERE ST_IsEmpty(d.geom) OR {_KML_INVALID_POLYGON_SQL})))"
)
# A geometry with nothing to repair passes through; all empty becomes NULL, a
# placemark without a location.
_KML_GEOMETRY_SQL = (
    f"SELECT CASE WHEN NOT {_KML_NEEDS_REPAIR_SQL} THEN l.g "
    "WHEN ST_IsEmpty(l.g) THEN NULL "
    "ELSE (SELECT ST_Collect(r.geom ORDER BY d.path, r.path) "
    "FROM ST_Dump(l.g) AS d CROSS JOIN LATERAL ST_Dump("
    f"CASE WHEN {_KML_INVALID_POLYGON_SQL} THEN ST_MakeValid(d.geom) "
    "ELSE d.geom END) AS r WHERE NOT ST_IsEmpty(r.geom)) END AS g "
    f"FROM {_KML_PROJECTED_SQL}"
)


def kml_needs_repair_sql(table_ref: str, where: str) -> str:
    """``SELECT EXISTS``: does any row ``where`` selects need the KML repair?

    ``table_ref`` is a validated, quoted table and ``where`` a validated
    condition on its columns.
    """
    return (
        f"SELECT EXISTS (SELECT 1 FROM (SELECT geom_4326 FROM {table_ref} "
        f"WHERE {where}) AS t CROSS JOIN LATERAL {_KML_STORED_SQL} "
        f"WHERE {_KML_NEEDS_REPAIR_SQL})"
    )


@dataclass(frozen=True)
class KmlRepair:
    """A KML export reads repaired geometry; the caller found a row that needs it.

    ``fid_column`` is the column GDAL takes as the feature id when it reads the
    table: its primary key when that is one integer column, else None.
    """

    fid_column: str | None


def _kml_repaired_args(
    schema: str, table_name: str, where: str | None, repair: KmlRepair
) -> tuple[list[str], str]:
    """Source arguments that read the selected rows with repaired geometry, and
    the statements to run before them.

    ogr2ogr's own connection reads a temporary view, created in the transaction
    ``_transaction_args`` rolls back at the end, so no other session can see it
    and nothing is left however the export ends. The view lists the table's
    columns in order with their types; only ``geom`` differs, holding the
    repaired WGS 84 geometry. A view has no primary key, so ``PGSQL_OGR_FID``
    names the column GDAL takes as the feature id when reading the table. The
    layer takes the table's name, so the file matches a read of the table. Names
    are validated by the caller; ``where`` is the same validated fragment
    ``-where`` would push down.
    """
    token = uuid.uuid4().hex
    rows, repaired = f"kml_rows_{token}", f"kml_repaired_{token}"
    selected = f'SELECT * FROM "{schema}"."{table_name}"' + (
        f" WHERE {where}" if where else ""
    )
    # The filter stays outside the DO body, so no caller text sits inside a
    # dollar quote. pg_temp listed first makes current_schema(), which GDAL
    # looks a layer up in, the session's temporary schema.
    build = (
        "DO $kml$ DECLARE cols text; BEGIN "
        "SELECT string_agg(CASE WHEN attname = 'geom' THEN 'k.g AS geom' "
        "ELSE 't.' || quote_ident(attname) END, ', ' ORDER BY attnum) INTO cols "
        f"FROM pg_attribute WHERE attrelid = 'pg_temp.{rows}'::regclass "
        "AND attnum > 0 AND NOT attisdropped; "
        f"EXECUTE 'CREATE TEMP VIEW {repaired} AS SELECT ' || cols "
        f"|| ' FROM pg_temp.{rows} AS t CROSS JOIN LATERAL (' "
        f"|| $g${_KML_GEOMETRY_SQL}$g$ || ') AS k'; "
        "PERFORM set_config('search_path', "
        "'pg_temp, ' || current_setting('search_path'), true); END $kml$"
    )
    args: list[str] = []
    if repair.fid_column is not None:
        args += ["--config", "PGSQL_OGR_FID", repair.fid_column]
    args += [repaired, "-nln", f"{schema}.{table_name}"]
    return args, f"CREATE TEMP VIEW {rows} AS {selected}; {build}"


# GDAL drops the schema from the name of a layer in current_schema(). A
# search_path of catalog, data makes that data for the reader, which can't use
# catalog, so pg_catalog, always searched first anyway, is named first.
_KEEP_LAYER_NAME_SQL = (
    "SELECT set_config('search_path', "
    "'pg_catalog, ' || current_setting('search_path'), true)"
)


def _transaction_args(
    timeout_seconds: float, *, as_reader: bool, setup: str | None
) -> list[str]:
    """Open options that run every read in one transaction, rolled back at the end.

    GDAL sends no BEGIN or COMMIT of its own after a prelude that starts with
    BEGIN, so the role and timeout hold for the whole export. A pooler refuses
    or drops them as connection options. ``setup`` runs under both.
    """
    statements = [
        "BEGIN",
        f"SET LOCAL statement_timeout = {int(timeout_seconds * 1000)}",
    ]
    if as_reader:
        statements += [_KEEP_LAYER_NAME_SQL, *READER_SETTINGS]
    if setup is not None:
        statements.append(setup)
    return [
        "-oo",
        f"PRELUDE_STATEMENTS={'; '.join(statements)}",
        "-oo",
        "CLOSING_STATEMENTS=ROLLBACK",
    ]


def _source_args(
    schema: str,
    table_name: str,
    where: str | None,
    bbox: list[float] | None,
    *,
    filter_columns: list[dict] | None,
    use_xy: bool,
    kml: bool,
    kml_repair: KmlRepair | None,
) -> tuple[list[str], str | None]:
    """How ogr2ogr reads the selected rows: the table, a SELECT or repaired rows.

    Also returns the statements the last of these runs first, else None.

    Raises:
        ValueError: ``where`` fails validation or comes without ``filter_columns``.
    """
    args: list[str] = []
    row_filter = None
    if where is not None:
        if not filter_columns:
            raise ValueError("Cannot filter: no column info available")
        # Both -where and -sql hand the text to PostgreSQL, so only the validated
        # condition, re-rendered from its parse, goes in.
        row_filter = canonical_where(where, [str(c["name"]) for c in filter_columns])
    if bbox and (bbox[0] > bbox[2] or use_xy or kml):
        # -spat takes one rectangle, so a crossing box would become the
        # complement band, and -spat_srs is refused alongside -sql. KML reads
        # the predicate its repair check read, whichever way it then reads.
        spatial_where = bbox_where_sql(bbox, literal=True)
        row_filter = (
            f"{spatial_where} AND ({row_filter})" if row_filter else spatial_where
        )
    elif bbox:
        args += ["-spat", *(str(v) for v in bbox[:4]), "-spat_srs", "EPSG:4326"]

    if use_xy:
        return args + ["-sql", _xy_select_sql(schema, table_name, row_filter)], None
    if kml and kml_repair is not None:
        repaired, setup = _kml_repaired_args(schema, table_name, row_filter, kml_repair)
        return args + repaired, setup
    args.append(f"{schema}.{table_name}")
    return args + (["-where", row_filter] if row_filter else []), None


_FGB_NULL_GEOMETRY_REFUSAL = "NULL geometry not supported with spatial index"


async def run_ogr2ogr_export(
    table_name: str,
    output_path: str,
    driver: str,
    *,
    schema: str,
    target_srs: str | None = None,
    bbox: list[float] | None = None,
    where: str | None = None,
    filter_columns: list[dict] | None = None,
    format_key: str = "",
    pmtiles_maxzoom: int | None = None,
    deadline: float | None = None,
    numeric_columns: frozenset[str] = frozenset(),
    spatial_index: bool = True,
    layer_name: str | None = None,
    xy: bool = False,
    tileset_name: str | None = None,
    kml_repair: KmlRepair | None = None,
    as_reader: bool = False,
) -> None:
    """Run ogr2ogr to export a PostGIS table to a file.

    Args:
        table_name: Source table name (without schema prefix).
        output_path: Destination file path.
        driver: OGR driver name (e.g. "GPKG", "GeoJSON").
        schema: Source PostgreSQL schema; required so exports can't
            silently read a same-named table from the shared ``data`` schema.
        target_srs: Optional target CRS (e.g. "EPSG:3857").
        bbox: [minx, miny, maxx, maxy] in WGS84; a west>east box crosses
            the antimeridian and only applies to spatial layers.
        where: Optional SQL WHERE clause for attribute filtering.
        filter_columns: The table's live columns, as ``get_column_info`` reads
            them. Required with ``where``, whose every name must be one of them.
        format_key: Format key from FORMAT_MAP for format-specific options.
        deadline: ``time.monotonic()`` stamp for the whole request; None
            outside a request (see ``export_subprocess_timeout_seconds``).
        numeric_columns: Numeric-type columns; CSV only, decides which
            cells keep a leading sign unescaped.
        spatial_index: FlatGeobuf only. GDAL refuses null or empty geometries
            while writing the packed index; on that refusal the export reruns
            once with False so those rows are kept.
        tileset_name: PMTiles only; the tileset's embedded ``name``.
        layer_name: GeoJSON only; the collection's top-level ``name``, which
            GDAL reads as the layer name.
        xy: CSV only; adds WGS 84 ``longitude`` and ``latitude`` columns after
            the geometry, filled for a point or a one-point multipoint. The
            caller has checked the layer holds points and has no such columns.
        kml_repair: KML and KMZ only; read the selected rows with repaired
            geometry (``_kml_repaired_args``) instead of the table.
        as_reader: Read as ``geolens_reader``; only when ``export_reader``
            found it can.

    Raises:
        ValueError: If ``where`` fails validation, before any process starts.
        ExportError: If ogr2ogr exits with non-zero code.
    """
    from app.processing.ingest.metadata import _validate_table_name
    from app.processing.ingest.ogr import build_pg_conn_str

    _validate_table_name(table_name)
    _validate_table_name(schema)
    pg_conn = build_pg_conn_str()

    cmd = [
        "ogr2ogr",
        "-f",
        driver,
        output_path,
        pg_conn,
    ]
    cmd.extend(_format_specific_args(format_key))
    use_xy = xy and format_key == "csv"
    kml = format_key in KML_FORMATS
    kml_repair = kml_repair if kml else None

    if kml_repair is not None:
        # The repaired geometry is already WGS 84, and GDAL finds no SRID in an
        # untyped view column whose selected rows are all NULL.
        cmd.extend(["-a_srs", "EPSG:4326"])
    elif target_srs:
        cmd.extend(["-t_srs", target_srs])

    source_args, setup = _source_args(
        schema,
        table_name,
        where,
        bbox,
        filter_columns=filter_columns,
        use_xy=use_xy,
        kml=kml,
        kml_repair=kml_repair,
    )
    cmd.extend(source_args)

    if format_key == "gpkg":
        # GeoPackage reserves the "gpkg" prefix and SQLite "sqlite_", so such a
        # table name is rejected as a layer name.
        reserved = table_name.lower().startswith(("gpkg", "sqlite_"))
        layer_name = f"export_{table_name}" if reserved else table_name
        # Without -nln the file keeps the "schema.table" source name, a table
        # name with a dot that ArcGIS Pro cannot open.
        cmd.extend(["-nln", layer_name])

    if format_key == "geojson" and layer_name:
        # Without -nln the collection is named "schema.table", the internal
        # reference GDAL then reports as the layer name.
        cmd.extend(["-nln", layer_name])

    if format_key == "csv":
        cmd.extend(["-lco", "GEOMETRY=AS_WKT"])

    if format_key == "fgb" and not spatial_index:
        cmd.extend(["-lco", "SPATIAL_INDEX=NO"])

    if format_key == "pmtiles":
        # Driver defaults MAXZOOM to 5; every column and the default layer
        # name pass through. No computed cap falls back to world-extent,
        # the conservative direction.
        maxzoom = (
            pmtiles_maxzoom
            if pmtiles_maxzoom is not None
            else pmtiles_maxzoom_for_extent(None)
        )
        cmd.extend(
            [
                "-dsco",
                f"MINZOOM={_PMTILES_MINZOOM}",
                "-dsco",
                f"MAXZOOM={min(max(maxzoom, 0), _PMTILES_MAXZOOM_CEILING)}",
            ]
        )
        # The driver names the tileset after the output file, which carries a
        # fixed name rather than the dataset's.
        cmd.extend(["-dsco", f"NAME={tileset_name}"] if tileset_name else [])

    # Kill-on-timeout bounds the subprocess wall-clock; statement_timeout
    # caps the query so it stops when the child is killed. The bound is the
    # request's, read once as late as possible. `_communicate_with_timeout`
    # kills on cancellation, but nothing cancels a GET handler on client
    # disconnect, so this deadline bounds an orphan.
    export_timeout = export_subprocess_timeout_seconds(deadline)
    cmd.extend(_transaction_args(export_timeout, as_reader=as_reader, setup=setup))
    # The input is a PG connection, not a caller document, but it is clamped
    # anyway so the structural gate has no exception site.
    export_env = gdal_vector_safe_env()
    # GDAL sets these two only after the prelude, whose KML filter literals must
    # be read as validated, so they are set at connect.
    export_env["PGOPTIONS"] = "-c standard_conforming_strings=on"
    export_env["PGCLIENTENCODING"] = "UTF8"
    env = _tenant_reader_subprocess_env(schema, base_env=export_env)
    assert env is not None  # base_env is always returned in single-tenant mode
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await _communicate_with_timeout(
            proc, export_timeout, tool_name="ogr2ogr export"
        )
    except IngestionError as exc:
        raise ExportError(str(exc)) from exc

    # GDAL can quote a column name it cut inside a character.
    messages = stderr.decode(errors="replace").strip()
    if (
        proc.returncode != 0
        and format_key == "fgb"
        and spatial_index
        and _FGB_NULL_GEOMETRY_REFUSAL in messages
    ):
        with contextlib.suppress(OSError):
            os.unlink(output_path)
        await run_ogr2ogr_export(
            table_name,
            output_path,
            driver,
            schema=schema,
            target_srs=target_srs,
            bbox=bbox,
            where=where,
            filter_columns=filter_columns,
            format_key=format_key,
            deadline=deadline,
            spatial_index=False,
            as_reader=as_reader,
        )
        return

    if proc.returncode != 0:
        # The source is the PG: connection string, which GDAL echoes when it
        # can't open it, masking only the first word of a quoted password.
        detail = scrub_pg_destination_echo(messages)
        # The log keeps one line, and GDAL prints its warnings before the error.
        # A warning can quote a cell's text over several lines.
        detail = detail[max(f"\n{detail}".find("\nERROR "), 0) :]
        raise ExportError(f"ogr2ogr export failed (exit {proc.returncode}): {detail}")

    # Only after a clean exit, off the event loop, under the request's clock;
    # the budget is re-read so it gets what the subprocess left.
    if format_key == "csv":
        await run_in_thread_draining(
            _harden_csv_formulas,
            output_path,
            time.monotonic() + export_subprocess_timeout_seconds(deadline),
            # Signed coordinates must not be escaped as formulas.
            numeric_columns | _XY_COLUMNS if use_xy else numeric_columns,
            # The SQL result lists the key column, which the table read hides.
            frozenset({"gid"}) if use_xy else frozenset(),
        )
