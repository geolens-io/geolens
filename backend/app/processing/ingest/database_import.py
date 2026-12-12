"""Copy one table from an operator-configured SQL Server into PostGIS.

The connection is read from settings by name on every run, so a job or a
dataset row never holds a host or a login. The table reaches GDAL as a layer
argument after ``importable_identifier`` accepts both parts, and nothing from
a request reaches the connection string.
"""

from __future__ import annotations

import asyncio
import os

import structlog

from app.platform.database_sources import (
    DatabaseReadTimeoutError,
    DatabaseSourceError,
    DatabaseTableError,
    TableDimensions,
    classify_gdal_failure,
    database_gdal_source,
    freetds_workdir,
    get_database_connection,
    importable_identifier,
    probe_table_dimensions,
    safe_gdal_stderr,
)
from app.platform.gdal_env import gdal_database_safe_env
from app.processing.ingest.ogr import (
    OGR2OGR_FILE_TIMEOUT_SECONDS,
    IngestionError,
    _communicate_with_timeout,
    _tenant_writer_subprocess_env,
    scrub_pg_destination_echo,
)

logger = structlog.stdlib.get_logger(__name__)

# Indexed by ST_Zmflag: 0 2D, 1 M, 2 Z, 3 ZM.
_POINT_TYPES = ("Point", "PointM", "PointZ", "PointZM")

# GDAL's line for a table that is missing or that the login can't read.
_MISSING_LAYER = "Couldn't fetch requested layer"


class DatabaseImportError(IngestionError):
    """A database read failed; the message names the connection only."""

    health_detail: str | None = None

    @classmethod
    def from_source(cls, error: DatabaseSourceError) -> "DatabaseImportError":
        """The same failure, keeping what it says about the source."""
        failure = cls(str(error))
        failure.health_detail = error.health_detail
        return failure


def require_importable_table(
    connection: str, schema_name: str, table_name: str
) -> None:
    """Refuse a stored identifier GDAL could read as another layer."""
    if not all(
        isinstance(part, str) and importable_identifier(part)
        for part in (schema_name, table_name)
    ):
        raise DatabaseImportError(
            f"The table recorded for the database connection {connection!r} "
            "has a name GeoLens can't import."
        )


async def copy_database_table(
    connection_name: str,
    *,
    schema_name: str,
    table_name: str,
    column: str,
    target_schema: str,
    target_table: str,
    srid: int,
) -> int:
    """Load ``schema_name.table_name`` into ``target_schema.target_table``.

    ``srid`` is stamped on every geometry: GDAL reports none for a table that
    ``geometry_columns`` doesn't list. The table's primary key stays an
    ordinary column, and ``gid`` is numbered by PostGIS. A copy whose
    geometries are all single points is stored as ``Point``.

    GDAL writes every value in the dimensions the copy is told, filling a
    missing Z or M with 0, so the values of ``column`` are counted before and
    after it. Z and M are kept only when every value had them both times and
    GDAL carries them through; otherwise the copy is stored 2D. M is also
    dropped, keeping any Z, when the staging pipeline would refuse it at the
    Web Mercator limit. Returns how many values lost a Z or M: the larger of
    the two counts, since the copy read the table between them.

    Raises ``DatabaseImportError`` with a message safe to show.
    """
    from app.processing.ingest.metadata import _validate_table_name
    from app.processing.ingest.ogr import build_pg_conn_str

    _validate_table_name(target_table)
    _validate_table_name(target_schema)
    require_importable_table(connection_name, schema_name, table_name)
    try:
        connection = get_database_connection(connection_name)
    except DatabaseSourceError as exc:
        raise DatabaseImportError.from_source(exc) from None
    before = await _dimensions(connection_name, schema_name, table_name, column)
    dim = before.shared_dimension()

    with freetds_workdir(connection) as workdir:
        env = gdal_database_safe_env(
            os.path.join(workdir, "freetds.conf"),
            connection.username,
            connection.password.get_secret_value(),
        )
        cmd = [
            "ogr2ogr",
            "-if",
            "MSSQLSpatial",
            "-f",
            "PostgreSQL",
            build_pg_conn_str(),
            database_gdal_source(connection),
            "-overwrite",
            "-nln",
            f"{target_schema}.{target_table}",
            "-lco",
            "FID=gid",
            # The same column typing and write path as a file import.
            "-lco",
            "PRECISION=NO",
            "--config",
            "PG_USE_COPY",
            "YES",
            "--config",
            "OGR_PG_ENABLE_METADATA",
            "NO",
            # Otherwise an integer primary key becomes the feature id and is
            # dropped from the attributes.
            "--config",
            "MSSQLSPATIAL_SHOW_FID_COLUMN",
            "YES",
            # SQL Server stores curves, which the linear column type refuses.
            "-nlt",
            "CONVERT_TO_LINEAR",
            "-nlt",
            "PROMOTE_TO_MULTI",
            "-lco",
            "GEOMETRY_NAME=_geolens_geom",
            "-lco",
            "SPATIAL_INDEX=NONE",
            "-a_srs",
            f"EPSG:{int(srid)}",
            *(("-dim", dim) if dim else ()),
            f"{schema_name}.{table_name}",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_tenant_writer_subprocess_env(target_schema, base_env=env),
        )
        try:
            _, stderr = await _communicate_with_timeout(
                proc, OGR2OGR_FILE_TIMEOUT_SECONDS, tool_name="ogr2ogr"
            )
        except IngestionError:
            raise DatabaseImportError.from_source(
                DatabaseReadTimeoutError(connection_name, OGR2OGR_FILE_TIMEOUT_SECONDS)
            ) from None

    if proc.returncode != 0:
        # GDAL masks only the first word of a quoted PostGIS password when it
        # echoes a destination it can't open.
        safe_stderr = scrub_pg_destination_echo(safe_gdal_stderr(stderr, connection))
        logger.warning(
            "database import failed",
            connection=connection_name,
            returncode=proc.returncode,
            stderr=safe_stderr,
        )
        error = classify_gdal_failure(connection_name, safe_stderr)
        if isinstance(error, DatabaseTableError) and _MISSING_LAYER not in safe_stderr:
            raise DatabaseImportError(
                "Copying the table from the database connection "
                f"{connection_name!r} failed."
            )
        raise DatabaseImportError.from_source(error)
    after = await _dimensions(connection_name, schema_name, table_name, column)
    await _grant_reader(target_schema, target_table)
    kept = dim is not None and after.shared_dimension() == dim
    if dim is not None and not kept:
        await _store_2d(target_schema, target_table, srid)
    elif dim in ("XYM", "XYZM") and await _mercator_refuses_m(
        target_schema, target_table
    ):
        await _store_2d(target_schema, target_table, srid, keep_z=dim == "XYZM")
        kept = False
    await _store_single_points_as_point(target_schema, target_table)
    return 0 if kept else max(before.with_z_or_m, after.with_z_or_m)


async def _dimensions(
    connection_name: str, schema_name: str, table_name: str, column: str
) -> TableDimensions:
    try:
        return await probe_table_dimensions(
            connection_name,
            schema_name,
            table_name,
            column,
            timeout=OGR2OGR_FILE_TIMEOUT_SECONDS,
        )
    except DatabaseSourceError as exc:
        raise DatabaseImportError.from_source(exc) from None


async def _grant_reader(target_schema: str, target_table: str) -> None:
    """Let the reader role read the copy, as the reads of it that follow do
    in multi_tenant mode, where a tenant schema grants its reader nothing."""
    from app.core.db import async_session
    from app.processing.ingest.metadata import grant_reader_access
    from app.processing.ingest.tasks_common import _current_tenant_role

    async with async_session() as session:
        await grant_reader_access(
            session, target_table, schema=target_schema, role=_current_tenant_role()
        )
        await session.commit()


async def _store_2d(
    target_schema: str, target_table: str, srid: int, *, keep_z: bool = False
) -> None:
    """Drop every M, and every Z unless ``keep_z``, filled-in zeros among them."""
    from sqlalchemy import text

    from app.core.db import async_session
    from app.processing.ingest.metadata import _qtable

    table = _qtable(target_table, schema=target_schema)
    column_type, force = (
        ("GeometryZ", "ST_Force3DZ") if keep_z else ("Geometry", "ST_Force2D")
    )
    async with async_session() as session:
        await session.execute(
            text(
                # codeql[py/sql-injection] table via _qtable (metadata_sql.py); type and function fixed literals, srid an int()
                f"ALTER TABLE {table} ALTER COLUMN _geolens_geom TYPE "
                f"geometry({column_type}, {int(srid)}) USING {force}(_geolens_geom)"
            )
        )
        await session.commit()


async def _mercator_refuses_m(target_schema: str, target_table: str) -> bool:
    """Whether the staging pipeline would refuse the copy's M values.

    Runs the pipeline's own first steps and Mercator check on the copy, then
    rolls them back.
    """
    from app.core.db import async_session
    from app.processing.ingest.metadata import (
        clip_to_mercator_bounds,
        ensure_geom_column,
        rename_reserved_columns,
    )
    from app.processing.ingest.metadata_mercator import MeasuredLayerCrossesMercator

    async with async_session() as session:
        try:
            await rename_reserved_columns(
                session, target_table, schema=target_schema, commit=False
            )
            await ensure_geom_column(session, target_table, schema=target_schema)
            await clip_to_mercator_bounds(session, target_table, schema=target_schema)
        except MeasuredLayerCrossesMercator:
            return True
        finally:
            await session.rollback()
    return False


async def _store_single_points_as_point(target_schema: str, target_table: str) -> None:
    """Narrow the copy's column to a point type when every geometry is one point.

    The copy promotes each point to a one-part MultiPoint, because SQL Server
    declares no geometry type, and clients such as ArcGIS Online cluster only
    a Point layer. Any other content, or no geometry at all, stays as copied.
    """
    from sqlalchemy import text

    from app.core.db import async_session
    from app.processing.ingest.metadata import _qtable

    table = _qtable(target_table, schema=target_schema)
    async with async_session() as session:
        row = (
            await session.execute(
                text(
                    # codeql[py/sql-injection] identifiers validated by _qtable (metadata_sql.py)
                    "SELECT bool_and(ST_GeometryType(_geolens_geom) = 'ST_MultiPoint' "
                    "AND ST_NumGeometries(_geolens_geom) = 1) AS single, "
                    "min(ST_Zmflag(_geolens_geom)) AS zm, "
                    "max(ST_Zmflag(_geolens_geom)) AS max_zm, "
                    "max(ST_SRID(_geolens_geom)) AS srid "
                    f"FROM {table} WHERE _geolens_geom IS NOT NULL"  # noqa: S608
                )
            )
        ).one()
        if row.single and row.zm == row.max_zm:
            await session.execute(
                text(
                    # codeql[py/sql-injection] table via _qtable (metadata_sql.py); the type is a fixed literal, srid an int()
                    f"ALTER TABLE {table} ALTER COLUMN _geolens_geom TYPE "
                    f"geometry({_POINT_TYPES[row.zm]}, {int(row.srid)}) "
                    "USING ST_GeometryN(_geolens_geom, 1)"
                )
            )
        await session.commit()
