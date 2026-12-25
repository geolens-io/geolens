"""Constructing a table's ``geom`` column, and laundering the names around it.

Three steps of one job: ``rename_reserved_columns`` moves any source
attribute out of the internal names (``geom``, ``geom_4326``, ``gid``,
``fid``, ...), leaving ``geom`` free for ``ensure_geom_column`` to rename
ogr2ogr's placeholder into; the ``construct_*`` pair builds ``geom`` from
x/y or WKT columns when the source carried none at all.

``detect_dbf_truncation_collisions`` is the other way source column names
go wrong — shapefile DBF truncates to 10 characters — and is reported to
the user rather than repaired.
"""

from collections.abc import Sequence

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import geometry_build_errors
from app.platform.column_names import (
    LOADED_ROW_KEY,
    RESERVED_COLUMN_NAMES,
    free_name,
    reserved_rename_base,
)
from app.platform.sql_text import quote_ident_for_text
from app.processing.ingest.metadata_sql import _qtable, _validate_table_name

logger = structlog.stdlib.get_logger(__name__)

_FLOAT8_SPECIAL_RE = r"^\s*[+-]?(nan|inf(inity)?)\s*$"
# SQLAlchemy's text() reads a bare ":" as a bind parameter, which POSIX's
# [[:space:]] class would trip; \s (also valid in Postgres's regex dialect)
# avoids it.
_FLOAT8_DECIMAL_RE = r"^\s*[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d{1,4})?\s*$"
_FLOAT8_MIN_POSITIVE = "4.9e-324"
_FLOAT8_MAX = "1.7976931348623157e308"
# With the 4-digit exponent cap, text this short keeps ::numeric within its
# 16383-digit scale limit; longer text is no coordinate.
_FLOAT8_MAX_TEXT_LENGTH = 2000


def _float8_predicate(col_expr: str) -> str:
    """SQL predicate: does col_expr's text cast to double precision without error?

    Replaces pg_input_is_valid (PG16+) with regex operators available on
    PG13. A shape match can still overflow double precision on cast (e.g.
    "1e400"), so it's also bounded via ::numeric. Capping the exponent at 4
    digits and the text's length keeps that cast itself from overflowing
    numeric's own range, so the predicate never raises.
    """
    return (
        f"CASE "
        f"WHEN length({col_expr}) > {_FLOAT8_MAX_TEXT_LENGTH} THEN false "
        f"WHEN {col_expr} ~* '{_FLOAT8_SPECIAL_RE}' THEN true "
        f"WHEN {col_expr} ~ '{_FLOAT8_DECIMAL_RE}' THEN ("
        f"abs({col_expr}::numeric) = 0 OR "
        f"abs({col_expr}::numeric) BETWEEN {_FLOAT8_MIN_POSITIVE} AND {_FLOAT8_MAX}"
        f") "
        f"ELSE false "
        f"END"
    )


def _validate_column_name(name: str) -> None:
    """Refuse a name no stored column can have.

    The name is quoted wherever it is used, so a laundered header such as
    ``lat deg`` is accepted as stored.
    """
    if not name or len(name) > 63 or "\x00" in name:
        raise ValueError("Invalid column name")


async def construct_point_geometry(
    session: AsyncSession,
    table_name: str,
    x_column: str,
    y_column: str,
    srid: int = 4326,
    *,
    schema: str = "data",
) -> int:
    """Build point geometry and, in WGS84, its render column from x/y columns.

    Returns count of rows with valid geometry.
    """
    _validate_table_name(table_name)
    _validate_column_name(x_column)
    _validate_column_name(y_column)

    tref = _qtable(table_name, schema=schema)
    x_col = quote_ident_for_text(x_column)
    y_col = quote_ident_for_text(y_column)
    finite_floor = "-1.7976931348623157e308"
    finite_ceiling = "1.7976931348623157e308"
    x_is_float8 = _float8_predicate(f"{x_col}::text")
    y_is_float8 = _float8_predicate(f"{y_col}::text")
    unparseable = await session.execute(
        text(
            f"SELECT COUNT(*) FROM {tref} "
            f"WHERE {x_col} IS NOT NULL AND {y_col} IS NOT NULL "
            f"AND (NOT ({x_is_float8}) OR NOT ({y_is_float8}))"
        ).execution_options(geolens_writer_read=True)
    )
    unparseable_count = int(unparseable.scalar_one())
    if unparseable_count:
        raise geometry_build_errors.xy_not_numeric(unparseable_count)
    if srid == 4326:
        valid_coordinates = (
            f"{x_col}::double precision BETWEEN -180 AND 180 AND "
            f"{y_col}::double precision BETWEEN -90 AND 90"
        )
    else:
        valid_coordinates = (
            f"{x_col}::double precision BETWEEN {finite_floor} AND {finite_ceiling} "
            f"AND {y_col}::double precision BETWEEN {finite_floor} AND {finite_ceiling}"
        )
    present = f"{x_col} IS NOT NULL AND {y_col} IS NOT NULL"
    count, invalid_count = (
        await session.execute(
            text(
                f"SELECT COUNT(*), COUNT(*) FILTER (WHERE NOT ({valid_coordinates})) "
                f"FROM {tref} WHERE {present}"
            ).execution_options(geolens_writer_read=True)
        )
    ).one()
    if invalid_count:
        raise geometry_build_errors.xy_out_of_range(invalid_count, wgs84=srid == 4326)

    # ALTER TYPE evaluates both USING expressions in one heap rewrite. The
    # columns stay plain so edits can move a point independently of its
    # imported attributes. A missing partner must guard even the other cast.
    point = (
        f"CASE WHEN {present} THEN ST_SetSRID("
        f"ST_MakePoint({x_col}::double precision, {y_col}::double precision), "
        f"{int(srid)}) END"
    )
    columns = "ADD COLUMN geom geometry"
    fill = f"ALTER COLUMN geom TYPE geometry(Point, {int(srid)}) USING {point}"
    if srid == 4326:
        columns += ", ADD COLUMN geom_4326 geometry"
        fill += f", ALTER COLUMN geom_4326 TYPE geometry(Geometry, 4326) USING {point}"
    await session.execute(text(f"ALTER TABLE {tref} {columns}"))
    await session.execute(text(f"ALTER TABLE {tref} {fill}"))
    await session.execute(
        text(f"CREATE INDEX idx_{table_name}_geom ON {tref} USING GIST (geom)")
    )
    return count


_ZM_SUFFIX = {1: "M", 2: "Z", 3: "ZM"}
_DIMENSIONS = {0: "XY", 1: "XYM", 2: "XYZ", 3: "XYZM"}
_MULTI_OF = {
    "POINT": "MULTIPOINT",
    "LINESTRING": "MULTILINESTRING",
    "POLYGON": "MULTIPOLYGON",
}


def _wkt_column_type(found: list[tuple[str, int]], parsed_geom: str) -> tuple[str, str]:
    """The ``geom`` typmod for the rows' (type, Z/M flag) pairs, and the SQL that stores one.

    One type is kept as it is. Single and multi of one family, or several
    families, are stored in multi form, as the GDAL load promotes them. Rows
    that disagree on Z or M are refused, since no one column holds them all.
    """
    # GeometryType spells M but not Z; the flag says which a row carries.
    types = {geometry_type.removesuffix("M") for geometry_type, _ in found}
    flags = {flag for _, flag in found}
    families = {_MULTI_OF.get(geometry_type, geometry_type) for geometry_type in types}
    stored = parsed_geom
    if len(types) <= 1:
        base = next(iter(types), "GEOMETRY")
    else:
        stored = f"ST_Multi({stored})"
        base = next(iter(families)) if len(families) == 1 else "GEOMETRY"
    if len(flags) > 1:
        raise geometry_build_errors.wkt_mixed_dimensions(
            [_DIMENSIONS[flag] for flag in sorted(flags)]
        )
    return base + _ZM_SUFFIX.get(next(iter(flags), 0), ""), stored


async def construct_wkt_geometry(
    session: AsyncSession,
    table_name: str,
    wkt_column: str,
    srid: int = 4326,
    *,
    schema: str = "data",
) -> int:
    """Add geometry column from a WKT text column.

    Returns count of rows with valid geometry.
    """
    _validate_table_name(table_name)
    _validate_column_name(wkt_column)

    tref = _qtable(table_name, schema=schema)
    wkt_col = quote_ident_for_text(wkt_column)
    parsed_geom = f"ST_GeomFromText({wkt_col}, {srid})"
    invalid_conditions = [
        f"lower({wkt_col}) ~ '(nan|inf)'",
        f"NOT ST_IsValid({parsed_geom})",
    ]
    if srid == 4326:
        invalid_conditions.extend(
            [
                f"ST_XMin(Box3D({parsed_geom})) < -180",
                f"ST_XMax(Box3D({parsed_geom})) > 180",
                f"ST_YMin(Box3D({parsed_geom})) < -90",
                f"ST_YMax(Box3D({parsed_geom})) > 90",
            ]
        )
    try:
        # PostGIS raises on syntactically malformed WKT. A SAVEPOINT keeps that
        # expected validation failure from aborting the caller's ingest
        # transaction, allowing it to report a stable ValueError and clean up.
        async with session.begin_nested():
            invalid = await session.execute(
                text(
                    f"SELECT COUNT(*) FROM {tref} WHERE {wkt_col} IS NOT NULL "
                    f"AND ({' OR '.join(invalid_conditions)})"
                ).execution_options(geolens_writer_read=True)
            )
            invalid_count = int(invalid.scalar_one())
            if invalid_count:
                raise geometry_build_errors.wkt_invalid(
                    invalid_count, wgs84=srid == 4326
                )

            # Every row's type, read while malformed input is still isolated
            # by the validation savepoint.
            found = await session.execute(
                text(
                    f"SELECT DISTINCT GeometryType({parsed_geom}), "
                    f"ST_Zmflag({parsed_geom}) FROM {tref} WHERE {wkt_col} IS NOT NULL"
                ).execution_options(geolens_writer_read=True)
            )
            geom_type, stored_geom = _wkt_column_type(found.all(), parsed_geom)
    except DBAPIError as exc:
        raise geometry_build_errors.wkt_malformed() from exc

    await session.execute(
        text(f"ALTER TABLE {tref} ADD COLUMN geom geometry({geom_type}, {srid})")
    )
    result = await session.execute(
        text(f"UPDATE {tref} SET geom = {stored_geom} WHERE {wkt_col} IS NOT NULL")
    )
    await session.execute(
        text(f"CREATE INDEX idx_{table_name}_geom ON {tref} USING GIST (geom)")
    )
    # Async Result's type stub doesn't narrow to CursorResult, which has rowcount.
    return result.rowcount  # type: ignore[attr-defined]


async def ensure_geom_column(
    session: AsyncSession, table_name: str, schema: str = "data"
) -> bool:
    """Rename the geometry column to 'geom' if ogr2ogr used a different name.

    Handles the happy path (the `_geolens_geom` placeholder from the
    GEOMETRY_NAME override in ogr.py) and legacy `wkb_geometry` cases. Must
    run AFTER `rename_reserved_columns` so any source `geom`/`geometry`
    column is already moved aside. ``schema`` defaults to ``"data"``;
    multi_tenant callers pass ``_current_tenant_schema()``.

    Returns True if the table has a geometry column, False for non-spatial tables.
    """
    _validate_table_name(table_name)
    _validate_table_name(schema)
    result = await session.execute(
        text(
            "SELECT f_geometry_column FROM geometry_columns "
            "WHERE f_table_schema = :schema AND f_table_name = :table_name "
            "ORDER BY (f_geometry_column = 'geom') DESC"
        ).execution_options(geolens_writer_read=True),
        {"schema": schema, "table_name": table_name},
    )
    row = result.first()
    if row is None:
        return False

    geom_col = row[0]
    if geom_col == "geom":
        return True

    logger.info(
        "Renaming geometry column",
        table=table_name,
        from_col=geom_col,
        to_col="geom",
    )
    _validate_table_name(geom_col)
    await session.execute(
        text(
            f"ALTER TABLE {_qtable(table_name, schema=schema)} "
            f"RENAME COLUMN {quote_ident_for_text(geom_col)} TO geom"
        )
    )
    # No internal commit: the caller (_finalize_ingest) owns the phase-2
    # commit boundary so a downstream failure rolls back this rename too.
    return True


async def _settle_row_key(
    session: AsyncSession, table_name: str, schema: str, rows: list
) -> bool:
    """Make the source's own ``gid`` the row key when it can be one.

    A source ``gid`` that names every row with a different whole number stays
    the key, so a replacement keeps the feature ids. Any other is left for
    ``rename_reserved_columns`` to move. Returns whether the source's was taken.
    """
    table = _qtable(table_name, schema=schema)
    types = {row[0]: row[1] for row in rows}
    if types.get("gid") in ("smallint", "integer", "bigint"):
        # -1 is GDAL's "no feature id", so an export would drop it as a key. The
        # largest integer would leave no key for a row added later.
        fits = await session.scalar(
            text(
                "SELECT count(*) = count(DISTINCT gid) FILTER (WHERE gid <> -1 "
                f"AND gid BETWEEN -2147483648 AND 2147483646) FROM {table}"  # noqa: S608
            ).execution_options(geolens_writer_read=True)
        )
        if fits:
            for clause in (
                f"DROP COLUMN {LOADED_ROW_KEY}",
                "ALTER COLUMN gid TYPE integer, ADD PRIMARY KEY (gid)",
                "ALTER COLUMN gid ADD GENERATED BY DEFAULT AS IDENTITY",
            ):
                await session.execute(text(f"ALTER TABLE {table} {clause}"))
            await session.execute(
                text(
                    "SELECT setval(pg_get_serial_sequence(:table, 'gid'), "
                    f"(SELECT greatest(max(gid), 1) FROM {table}))"  # noqa: S608
                ),
                {"table": table},
            )
            return True
    return False


def _moved_gid_before(live_columns: Sequence[dict], staged: set[str]) -> bool:
    """Whether the live table holds the source's ``gid`` under the name a move gives it.

    A column of that name that is the source's own field says nothing about its
    ``gid``.
    """
    moved = free_name("src_gid", staged)
    return any(
        column["name"] == moved
        and (column.get("source_name") or "gid").lower() == "gid"
        for column in live_columns
    )


async def rename_reserved_columns(
    session: AsyncSession,
    table_name: str,
    schema: str = "data",
    *,
    commit: bool = True,
    live_columns: Sequence[dict] | None = None,
) -> list[dict]:
    """Rename any source column colliding with a GeoLens-internal PostGIS
    column (gid, geom, geometry, geom_4326, fid, ogc_fid) to ``src_<name>``.
    Runs BEFORE add_4326_column so its ADD COLUMN geom_4326 cannot collide.

    Also renames ``:``-bearing columns (Socrata exports ship
    system columns like ``:id`` that survive OGR's laundering; a colon
    inside a double-quoted identifier is parsed as a bind parameter by
    SQLAlchemy ``text()``, breaking every downstream text()-built query).
    Laundered to letter-leading safe names (``:id`` -> ``id``).

    Only renames columns NOT created by the ingest pipeline itself:
    - ``gid``: pipeline's is a serial PRIMARY KEY (nextval default) or an
      identity column; a source-origin ``gid`` is neither, unless
      ``_settle_row_key`` makes it the key.
    - ``geom``/``geometry``: pipeline's has data_type='USER-DEFINED',
      udt_name='geometry'; any other type is source-origin.
    - ``geom_4326``: always renamed — this runs before add_4326_column.
    - ``fid``/``ogc_fid``: always renamed (ogr2ogr never creates these
      here).

    ``live_columns`` is the ``column_info`` of the dataset this table replaces.
    A ``gid`` that dataset holds as ``src_gid`` goes there again, whatever its
    values, so maps and filters that use the column keep working.

    Returns rename records (``{"original": ..., "renamed": ...}``) for
    ``job.user_metadata['warnings']``. Commits them unless ``commit`` is
    false, which leaves the renames to the caller's transaction.
    """
    _validate_table_name(table_name)
    _validate_table_name(schema)

    # Skips the full column list for a table with nothing to rename.
    reserved_check = await session.execute(
        text(
            "SELECT column_name "
            "FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :t "
            "AND (column_name = ANY(:names) OR strpos(column_name, ':') > 0)"
        )
        .execution_options(geolens_writer_read=True)
        .bindparams(
            schema=schema, t=table_name, names=[LOADED_ROW_KEY, *RESERVED_COLUMN_NAMES]
        )
    )
    if not reserved_check.first():
        return []

    result = await session.execute(
        text(
            "SELECT column_name, data_type, udt_name, column_default, is_identity "
            "FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :t "
            "ORDER BY ordinal_position"
        )
        .execution_options(geolens_writer_read=True)
        .bindparams(schema=schema, t=table_name)
    )
    rows = result.all()
    all_column_names = {r[0] for r in rows}

    # SAVEPOINT wraps the whole loop so a mid-loop ALTER failure rolls back
    # ALL previously-applied renames atomically, rather than leaving the
    # table with N-1 renames the caller has no way to recover from.
    renames: list[dict] = []
    try:
        async with session.begin_nested():
            source_key = (
                LOADED_ROW_KEY in all_column_names
                and not _moved_gid_before(live_columns or (), all_column_names)
                and await _settle_row_key(session, table_name, schema, rows)
            )
            for row in rows:
                col_name, data_type, udt_name, col_default, is_identity = row
                if col_name not in RESERVED_COLUMN_NAMES and ":" not in col_name:
                    continue

                if ":" not in col_name:
                    if col_name == "gid":
                        is_pipeline_gid = (
                            source_key
                            or (col_default is not None and "nextval" in col_default)
                            or is_identity == "YES"
                        )
                        if is_pipeline_gid:
                            continue

                    elif col_name in ("geom", "geometry"):
                        if data_type == "USER-DEFINED" and udt_name == "geometry":
                            continue

                base = reserved_rename_base(col_name)

                target = free_name(base, all_column_names)

                q_orig = quote_ident_for_text(col_name)
                q_target = quote_ident_for_text(target)
                await session.execute(
                    text(
                        f'ALTER TABLE "{schema}"."{table_name}" '
                        f"RENAME COLUMN {q_orig} TO {q_target}"
                    )
                )

                logger.warning(
                    "Renamed reserved or unsafe source column",
                    table=table_name,
                    original=col_name,
                    renamed=target,
                )
                renames.append({"original": col_name, "renamed": target})
                all_column_names.discard(col_name)
                all_column_names.add(target)
            if LOADED_ROW_KEY in all_column_names and not source_key:
                await session.execute(
                    text(
                        f"ALTER TABLE {_qtable(table_name, schema=schema)} "
                        f"RENAME COLUMN {LOADED_ROW_KEY} TO gid"
                    )
                )
    except (
        Exception
    ) as exc:  # broad: ALTER can fail on schema/permission; re-raise to fail the job
        # Savepoint already unwound any partial renames; re-raise so the
        # caller marks the ingest job failed with a clear error.
        logger.error(
            "Reserved-column rename failed; table left in pre-rename state",
            table=table_name,
            error=str(exc),
            renames_attempted=len(renames),
            exc_info=True,
        )
        raise

    if renames and commit:
        await session.commit()
    return renames


def detect_dbf_truncation_collisions(
    source_columns: list[dict],
) -> list[dict]:
    """Detect shapefile DBF 10-character field-name truncation collisions.

    Groups source_columns by the first 10 lowercase characters:
      [{"truncated": "population", "originals": ["population_2020", "population_2021"]}]

    Only returns groups with 2+ original names.
    """
    truncation_map: dict[str, list[str]] = {}
    for col in source_columns:
        name = col.get("name", "")
        truncated = name[:10].lower()
        truncation_map.setdefault(truncated, []).append(name)

    return [
        {"truncated": truncated, "originals": originals}
        for truncated, originals in truncation_map.items()
        if len(originals) >= 2
    ]
