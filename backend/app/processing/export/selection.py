"""What an export request selects, the artifact that answers it, and the conversion that builds one."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.sqlstate import is_query_canceled
from app.platform.dataset_origin import geolens_owns_table
from app.platform.http.ranges import parse_byte_range
from app.processing.export import artifact_cache
from app.processing.export.artifact_cache import ExportArtifact
from app.processing.export.ogr import (
    MAX_EXPORT_FEATURES as _MAX_EXPORT_FEATURES,
    ExportError,
    KmlRepair,
    bbox_where_sql,
    export_subprocess_timeout_seconds,
    kml_needs_repair_sql,
    pmtiles_maxzoom_for_extent,
)
from app.processing.export.reader import export_reader, reader_can_create_views
from app.processing.export.schemas import ExportFormat
from app.processing.export.service import (
    export_dataset,
    export_descriptor,
    read_filter_strings_as_rendered,
    reject_ill_typed_filter,
    validate_where_clause,
)
from app.platform.sql_text import sql_for_text
from app.processing.ingest.metadata import _qtable, get_column_info

if TYPE_CHECKING:
    from app.processing.export.parquet import ParquetExportPlan


class SelectionTooLargeError(Exception):
    """The selection is over the export cap; the message is the response detail."""


@dataclass(frozen=True)
class ArtifactSelection:
    """The cache key of the requested bytes and the file they download as."""

    key: str
    filename: str
    media_type: str


@dataclass(frozen=True)
class ExportSource:
    """What a conversion reads, copied before the session is released.

    ``column_info`` holds the table's live columns for a CSV or a filtered
    ogr2ogr export, so stored metadata never decides either, else the stored
    metadata.
    """

    title: str
    table_name: str
    column_info: list[dict] | None
    has_geometry: bool
    spatial_extent: Any

    @classmethod
    def of(cls, dataset: Any, live_columns: list[dict] | None) -> ExportSource:
        return cls(
            title=dataset.record.title,
            table_name=dataset.table_name,
            column_info=dataset.column_info if live_columns is None else live_columns,
            has_geometry=dataset.geometry_type is not None,
            spatial_extent=dataset.record.spatial_extent,
        )


def wants_xy(
    xy: bool,
    format: ExportFormat,
    geometry_type: str | None,
    column_info: list[dict] | None,
) -> bool:
    """Whether a CSV export adds longitude and latitude columns.

    Only for a point or multipoint layer that has neither column already.
    """
    column_names = {
        str(col.get("name", "")).lower()
        for col in column_info or []
        if isinstance(col, dict)
    }
    return bool(
        xy
        and format == ExportFormat.csv
        and (geometry_type or "").upper() in ("POINT", "MULTIPOINT")
        and not column_names & {"longitude", "latitude"}
    )


async def decide_xy(
    db: AsyncSession,
    dataset: Any,
    *,
    xy: bool,
    format: ExportFormat,
    schema: str,
) -> tuple[bool, list[dict] | None]:
    """``wants_xy`` for this request, and the live columns if it read them.

    The answer is part of the cache key, so this runs before the cache lookup.
    Only a CSV of points asking for ``xy`` reads the live columns here; others
    leave that to ``check_selection``, which a range slice of a cached file
    never reaches.
    """
    if not wants_xy(xy, format, dataset.geometry_type, None):
        return False, None
    live_columns = await get_column_info(db, dataset.table_name, schema=schema)
    return wants_xy(xy, format, dataset.geometry_type, live_columns), live_columns


def artifact_selection(
    dataset: Any,
    *,
    dataset_id: uuid.UUID,
    format: ExportFormat,
    target_crs: str | None,
    bbox: str | None,
    where: str | None,
    exporter_version: str,
    xy: bool,
    xy_requested: bool,
) -> ArtifactSelection:
    """The cache key for this request and its download name, without touching the DB.

    ``xy`` is whether the coordinate columns are added; ``xy_requested`` is the
    request's flag, which only a CSV export reads.
    """
    key = artifact_cache.selection_key(
        dataset_id=dataset_id,
        table_name=dataset.table_name,
        dataset_title=dataset.record.title,
        tile_cache_version=dataset.tile_cache_version,
        format_key=str(format),
        target_crs=target_crs,
        bbox=bbox,
        where=where,
        exporter_version=exporter_version,
        xy=xy,
        xy_requested=xy_requested and format == ExportFormat.csv,
    )
    filename, media_type = export_descriptor(dataset.record.title, str(format))
    return ArtifactSelection(key=key, filename=filename, media_type=media_type)


def _selection_filter(
    *,
    where: str | None,
    column_info: list[dict] | None,
    bbox: list[float] | None,
    has_geometry: bool,
    exact_bbox: bool = False,
) -> tuple[str, dict]:
    """The ``text()`` condition and binds for the rows an export's filters select.

    ``exact_bbox`` reads an ordinary bbox with the predicate a KML export
    runs; otherwise it is an envelope test, a superset of what any export keeps.

    Raises:
        ValueError: the filter fails validation.
    """
    clauses: list[str] = []
    params: dict = {}
    if where is not None:
        # The canonical AST re-render, never the caller's raw bytes.
        safe_where = sql_for_text(validate_where_clause(where, column_info))
        clauses.append(f"({safe_where})")
    if bbox is not None and has_geometry:
        if bbox[0] > bbox[2] or exact_bbox:
            clauses.append(bbox_where_sql(bbox))
        else:
            clauses.append(
                "geom_4326 && ST_MakeEnvelope(:minx, :miny, :maxx, :maxy, 4326)"
            )
        params.update(minx=bbox[0], miny=bbox[1], maxx=bbox[2], maxy=bbox[3])
    return (" AND ".join(clauses) if clauses else "TRUE"), params


async def _count_selected_features(
    db: AsyncSession,
    *,
    table_name: str,
    where: str | None,
    column_info: list[dict] | None,
    bbox: list[float] | None,
    has_geometry: bool,
    schema: str,
) -> int:
    """Bounded COUNT of the rows an export's filters select, stopping at cap+1.

    Raises:
        ValueError: the filter fails validation.
    """
    where_sql, params = _selection_filter(
        where=where, column_info=column_info, bbox=bbox, has_geometry=has_geometry
    )
    sql = (
        f"SELECT COUNT(*) FROM (SELECT 1 FROM "
        f"{_qtable(table_name, schema=schema)} "
        f"WHERE {where_sql} LIMIT :limit) sub"
    )
    if where is not None:
        await read_filter_strings_as_rendered(db)
    result = await db.execute(
        text(sql).bindparams(limit=_MAX_EXPORT_FEATURES + 1, **params)
    )
    return result.scalar_one()


async def _kml_needs_repair(
    db: AsyncSession,
    source: ExportSource,
    *,
    schema: str,
    bbox: list[float] | None,
    where: str | None,
) -> bool:
    """Whether a row the export selects holds a geometry LIBKML refuses or misdraws.

    Raises:
        ValueError: the filter fails validation.
    """
    where_sql, params = _selection_filter(
        where=where,
        column_info=source.column_info,
        bbox=bbox,
        has_geometry=True,
        exact_bbox=True,
    )
    if where is not None:
        await read_filter_strings_as_rendered(db)
    sql = kml_needs_repair_sql(_qtable(source.table_name, schema=schema), where_sql)
    try:
        result = await db.execute(
            # codeql[py/sql-injection]
            text(sql).bindparams(**params)
        )
    except DBAPIError as exc:
        if is_query_canceled(exc):
            # A timeout of the conversion's own work, answered as one.
            raise ExportError("KML repair check timed out") from exc
        raise
    return bool(result.scalar_one())


async def _gdal_fid_column(
    db: AsyncSession, table_name: str, *, schema: str
) -> str | None:
    """The column GDAL takes as the feature id when it reads the table by name.

    Its primary key when that is one integer column, as GDAL's PostgreSQL
    driver decides it; otherwise None, and GDAL falls back to ``ogc_fid``.
    """
    rows = (
        await db.execute(
            text(
                "SELECT a.attname, t.typname IN ('int2', 'int4', 'int8') "
                "FROM pg_attribute AS a JOIN pg_type AS t ON t.oid = a.atttypid "
                "JOIN pg_index AS i ON i.indrelid = a.attrelid "
                "WHERE a.attnum > 0 AND a.attrelid = CAST(:rel AS regclass) "
                "AND i.indisprimary AND t.typname !~ '^geom' "
                "AND a.attnum = ANY(i.indkey) ORDER BY a.attnum"
            ).bindparams(rel=_qtable(table_name, schema=schema))
        )
    ).all()
    if len(rows) == 1 and rows[0][1]:
        return rows[0][0]
    return None


async def _kml_repair(
    db: AsyncSession,
    source: ExportSource,
    *,
    schema: str,
    bbox: list[float] | None,
    where: str | None,
    deadline: float,
) -> KmlRepair | None:
    """How a KML export reads repaired rows, or None when no selected row needs it.

    Bounded by what the request leaves the conversion, as ogr2ogr is, since a
    statement timeout of 0 would let a lock hold the conversion slot.

    Raises:
        ValueError: the filter fails validation.
        ExportError: the check timed out.
    """

    async def _check() -> KmlRepair | None:
        if not await _kml_needs_repair(
            db, source, schema=schema, bbox=bbox, where=where
        ):
            return None
        return KmlRepair(
            fid_column=await _gdal_fid_column(db, source.table_name, schema=schema)
        )

    budget = export_subprocess_timeout_seconds(deadline)
    try:
        return await asyncio.wait_for(_check(), timeout=budget)
    except asyncio.TimeoutError:
        raise ExportError(f"KML repair check timed out after {int(budget)}s") from None


async def _enforce_feature_cap(
    db: AsyncSession,
    dataset: Any,
    *,
    bbox: list[float] | None,
    where: str | None,
    live_columns: list[dict] | None,
    schema: str,
) -> None:
    """Refuse an ogr2ogr export whose selection is over the cap.

    A recorded count decides alone only on a table GeoLens owns. A NULL count,
    or a registered table that may have grown since it was counted, is counted
    live and bounded, filtered or not.
    """
    recorded = dataset.feature_count
    # Registration counts the operator's table once, and the operator keeps
    # writing to it directly.
    trusted = recorded is not None and geolens_owns_table(
        dataset.source_format, dataset.record.record_type, dataset.origin_ref
    )
    if trusted and recorded <= _MAX_EXPORT_FEATURES:
        return
    unfiltered = bbox is None and where is None
    if trusted and unfiltered:
        raise SelectionTooLargeError(
            f"Dataset has {recorded} features, exceeding the "
            f"{_MAX_EXPORT_FEATURES} unfiltered-export limit; narrow the "
            "export with a bbox or attribute filter."
        )
    selected = await _count_selected_features(
        db,
        table_name=dataset.table_name,
        where=where,
        column_info=live_columns,
        bbox=bbox,
        has_geometry=dataset.geometry_type is not None,
        schema=schema,
    )
    if selected > _MAX_EXPORT_FEATURES and unfiltered:
        raise SelectionTooLargeError(
            f"Dataset has more than {_MAX_EXPORT_FEATURES} features, exceeding "
            "the unfiltered-export limit; narrow the export with a bbox or "
            "attribute filter."
        )
    if selected > _MAX_EXPORT_FEATURES:
        raise SelectionTooLargeError(
            f"Export filter still selects more than "
            f"{_MAX_EXPORT_FEATURES} features; narrow the export with a "
            "more selective bbox or attribute filter."
        )


async def check_selection(
    db: AsyncSession,
    dataset: Any,
    *,
    format: ExportFormat,
    bbox: list[float] | None,
    where: str | None,
    schema: str,
    live_columns: list[dict] | None = None,
) -> tuple[ParquetExportPlan | None, list[dict] | None]:
    """Every status-deciding check on what the request selects, producing no file.

    Returns the parquet plan for a parquet export, else None, and the live
    columns for a CSV or a filtered ogr2ogr export, else None. The conversion
    checks the filter and picks a CSV's numeric columns by the same columns.
    ``live_columns`` are those columns when the caller has already read them.

    Raises:
        ValueError: the filter fails validation.
        SelectionTooLargeError: the selection is over the export cap.
    """
    if format != ExportFormat.parquet:
        if live_columns is None and (where is not None or format == ExportFormat.csv):
            live_columns = await get_column_info(db, dataset.table_name, schema=schema)
        if where is not None:
            # The check export_dataset runs, early enough for HEAD to see it.
            # Names are checked against the LIVE columns: one that only the
            # stored dataset.column_info has can still mean something to
            # PostgreSQL, such as a system column.
            await reject_ill_typed_filter(
                db,
                table_name=dataset.table_name,
                schema=schema,
                where=where,
                safe_where=validate_where_clause(where, live_columns),
            )
        await _enforce_feature_cap(
            db,
            dataset,
            bbox=bbox,
            where=where,
            live_columns=live_columns,
            schema=schema,
        )
        return None, live_columns
    # Parquet reads the live columns itself, and owns its own bounded count.
    from app.processing.export.parquet import (
        ExportTooLargeError,
        plan_parquet_export,
    )

    try:
        plan = await plan_parquet_export(
            db, dataset.table_name, schema=schema, bbox=bbox, where=where
        )
    except ExportTooLargeError as e:
        raise SelectionTooLargeError(str(e)) from e
    return plan, None


def bytes_follow_key(
    dataset: Any, *, where: str | None, parquet_plan: ParquetExportPlan | None
) -> bool:
    """Whether the selection key alone pins the exported bytes.

    Every in-app write to a table GeoLens owns rolls a keyed field; a registered
    table can change by direct SQL and a filter can read the clock. Parquet only:
    ogr2ogr reads a PostGIS layer in heap order, which an UPDATE moves.
    """
    return (
        where is None
        and parquet_plan is not None
        and parquet_plan.has_gid
        and geolens_owns_table(
            dataset.source_format, dataset.record.record_type, dataset.origin_ref
        )
    )


def with_row_order(
    chosen: ArtifactSelection, parquet_plan: ParquetExportPlan | None
) -> ArtifactSelection:
    """``chosen`` stored one folder deeper per parquet row order.

    The plan picks spatial order from table statistics, which no keyed field
    follows, so unchanged rows can export in either order. A build publishes
    in its order's folder and an expired artifact is vouched for only from
    the current order's folder. A lookup by ``chosen.key`` still lists both.
    """
    if parquet_plan is None:
        return chosen
    order = "spatial" if parquet_plan.spatial_order else "plain"
    return replace(chosen, key=f"{chosen.key}/{order}")


def bare_satisfiable_range(
    range_header: str | None, if_range: str | None, size: int
) -> tuple[int, int] | None:
    """The resolved slice a bare Range (no If-Range) asks for, if it could be a 206.

    Parsed with the function ``read_response`` uses, so a malformed,
    multi-range or unsatisfiable header never costs the URL-history listing.
    """
    if if_range is not None:
        return None
    resolved = parse_byte_range(range_header, size)
    return resolved if isinstance(resolved, tuple) else None


async def cached_range_allowed(
    artifact: ExportArtifact,
    *,
    dataset_id: uuid.UUID,
    selection: str,
    range_header: str | None,
    if_range: str | None,
) -> bool:
    """Whether a cache hit may answer a Range with a slice.

    Not while the selection is contested, nor for a bare Range inside the first
    TTL after this URL's bytes changed, which closes the resume-splice window.
    """
    if artifact.contested:
        return False
    if not bare_satisfiable_range(range_header, if_range, artifact.size):
        return True
    return not await artifact_cache.url_answered_other_bytes_recently(
        dataset_id, selection, artifact.digest
    )


async def built_range_policy(
    stored: ExportArtifact,
    *,
    dataset_id: uuid.UUID,
    selection: str,
    bytes_follow_key: bool,
    held_before_build: set[str],
    range_header: str | None,
    if_range: str | None,
) -> tuple[bool, bool]:
    """``(may_serve_range, leading_slice_ok)`` for an artifact this request built.

    A bare Range is sliced only when the selection held these bytes before the
    build, the URL holds nothing else and the key pins the bytes. Otherwise
    whole, except a byte-0 Range while the URL answered no other bytes recently.
    """
    resolved = (
        None
        if stored.contested
        else bare_satisfiable_range(range_header, if_range, stored.size)
    )
    if resolved is None:
        return False, False
    may_serve_range = (
        bytes_follow_key
        and stored.digest in held_before_build
        and await artifact_cache.url_held_only_these_bytes(
            dataset_id, selection, stored.digest
        )
    )
    if may_serve_range or resolved[0] != 0:
        return may_serve_range, False
    leading_slice_ok = not await artifact_cache.url_answered_other_bytes_recently(
        dataset_id, selection, stored.digest
    )
    return False, leading_slice_ok


def built_etag(stored: ExportArtifact | None, digest: str | None) -> str | None:
    """The validator for a conversion: the published artifact's, else its own digest's.

    ``store`` recomputes the digest when handed None, so the published one wins.
    """
    if stored is not None:
        return stored.etag
    if digest is not None:
        return artifact_cache.strong_etag(digest)
    return None


async def convert(
    db: AsyncSession,
    source: ExportSource,
    format: ExportFormat,
    *,
    schema: str,
    target_crs: str | None,
    bbox: list[float] | None,
    where: str | None,
    parquet_plan: ParquetExportPlan | None,
    ordered: bool,
    xy: bool,
    deadline: float,
    as_reader: bool = False,
) -> tuple[str, str, str]:
    """Write the export file; returns ``(file_path, filename, media_type)``.

    GeoParquet uses the pyarrow writer (Debian's GDAL has no Arrow driver);
    every other format uses ogr2ogr. ``as_reader`` is what ``export_reader``
    answered when the selection was checked.

    Raises:
        ValueError: the request is invalid for the converter.
        ExportError: the conversion failed.
        OSError: staging is unavailable.
    """
    if format == ExportFormat.parquet:
        from app.processing.export.parquet import export_parquet

        assert parquet_plan is not None  # set by check_selection
        async with export_reader(
            db, source.table_name, schema=schema, as_reader=as_reader
        ):
            return await export_parquet(
                db,
                source.table_name,
                source.title,
                schema=schema,
                plan=parquet_plan,
                ordered=ordered,
                deadline=deadline,
            )
    pmtiles_maxzoom = None
    if format == ExportFormat.pmtiles:
        # Budgeted from the dataset extent, not the request bbox, since -spat
        # selects whole features without clipping.
        from geoalchemy2.shape import to_shape

        bounds: tuple[float, float, float, float] | None = None
        if source.spatial_extent is not None:
            bounds = to_shape(source.spatial_extent).bounds
        pmtiles_maxzoom = pmtiles_maxzoom_for_extent(bounds)

    kml_repair = None
    if format in (ExportFormat.kml, ExportFormat.kmz) and source.has_geometry:
        # One more read of the selected rows on every KML export, so an export
        # with nothing LIBKML would refuse reads the table exactly as before.
        try:
            async with export_reader(
                db, source.table_name, schema=schema, as_reader=as_reader
            ):
                kml_repair = await _kml_repair(
                    db, source, schema=schema, bbox=bbox, where=where, deadline=deadline
                )
                if as_reader and kml_repair is not None:
                    as_reader = await reader_can_create_views(db)
        finally:
            # ogr2ogr opens its own connection, so the request's goes back to
            # the pool for the conversion, as the route left it.
            await db.rollback()
    return await export_dataset(
        source.table_name,
        source.title,
        format,
        schema=schema,
        target_srs=target_crs,
        # -spat is a no-op on csv, the one ogr format a non-spatial table reaches.
        bbox=bbox if source.has_geometry else None,
        where=where,
        column_info=source.column_info,
        pmtiles_maxzoom=pmtiles_maxzoom,
        deadline=deadline,
        **({"xy": True} if xy else {}),
        **({"kml_repair": kml_repair} if kml_repair is not None else {}),
        **({"as_reader": True} if as_reader else {}),
    )
