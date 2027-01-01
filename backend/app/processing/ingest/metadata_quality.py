"""Dataset quality scoring.

Four weighted dimensions over a landed table and its record. A dimension whose
query times out is left out of the score, and on any other error it degrades to
a passing one: the score is descriptive, and a failure to compute it must never
fail the ingest that produced the data.
"""

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.sqlstate import is_query_canceled
from app.core.record_types import is_table_or_raster_backed
from app.platform.sql_text import quote_ident_for_text
from app.processing.ingest.metadata_sql import _qtable, _validate_table_name

if TYPE_CHECKING:
    from app.core.processing_port import Dataset, Record

_WEIGHTS = {
    "metadata_completeness": 30,
    "geometry_validity": 30,
    "attribute_completeness": 25,
    "crs_defined": 15,
}


def _weighted_overall(scores: dict[str, float | None]) -> int:
    """The weighted mean; a missing dimension's weight goes to the others."""
    present = {name: score for name, score in scores.items() if score is not None}
    total = sum(_WEIGHTS[name] for name in present)
    overall = 0.0
    for name, score in present.items():
        overall += score * (_WEIGHTS[name] / total)
    return round(overall)


async def _score_metadata_completeness(
    session: AsyncSession,
    record: "Record",
) -> float:
    """Percentage of optional metadata fields that are populated (0-100)."""
    from app.platform.extensions import get_processing_port

    port = get_processing_port()
    kw_count = await port.get_record_keyword_count(session, record.id)
    has_keywords = True if kw_count and kw_count > 0 else None

    optional_fields = [
        record.summary,
        has_keywords,
        record.license,
        record.source_organization,
        record.temporal_start,
        record.lineage_summary,
        record.update_frequency,
        record.usage_constraints,
        record.access_constraints,
        record.theme_category if record.theme_category else None,
    ]
    filled = sum(1 for f in optional_fields if f is not None)
    return round(filled / len(optional_fields) * 100, 1)


def _score_crs(srid: int | None, geometry_type: str | None) -> float:
    """100 if SRID is defined or dataset has no geometry, else 0."""
    return 100.0 if (srid is not None or geometry_type is None) else 0.0


async def _score_geometry_validity(
    session: AsyncSession,
    table_name: str,
    has_geometry: bool,
    max_rows: int,
    *,
    schema: str = "data",
) -> float | None:
    """Percentage of valid geometries (0-100). None when the query times out;
    degrades to 100 on any other error."""
    if not has_geometry:
        return 100.0
    try:
        async with session.begin_nested():
            result = await session.execute(
                text(
                    f"SELECT COUNT(*) FILTER (WHERE ST_IsValid(geom)) * 100.0 / NULLIF(COUNT(*), 0) "
                    f"FROM (SELECT geom FROM "
                    f"{_qtable(table_name, schema=schema)} LIMIT :max_rows) sub"
                ).bindparams(max_rows=max_rows)
            )
            val = result.scalar_one_or_none()
            if val is not None:
                return round(float(val), 1)
    except Exception as exc:  # broad: ST_IsValid quality score is non-fatal; degrade to 100.0 on any other DB error
        if is_query_canceled(exc):
            return None
    return 100.0


async def _score_attribute_completeness(
    session: AsyncSession,
    table_name: str,
    column_info: list[dict],
    *,
    schema: str = "data",
) -> float | None:
    """Average non-null percentage across non-geometry columns (0-100). None
    when the query times out; degrades to 100 on any other error."""
    non_geom_cols = [
        c
        for c in column_info
        if "geometry" not in c.get("type", "").lower() and c.get("name")
    ]
    if not non_geom_cols:
        return 100.0
    col_exprs = ", ".join(
        f"COUNT({quote_ident_for_text(col['name'])}) "
        f'* 100.0 / NULLIF(COUNT(*), 0) AS "s_{i}"'
        for i, col in enumerate(non_geom_cols)
    )
    try:
        async with session.begin_nested():
            result = await session.execute(
                text(f"SELECT {col_exprs} FROM {_qtable(table_name, schema=schema)}")
            )
            row = result.one_or_none()
            if row is not None:
                col_scores: list[float] = [float(v) for v in row if v is not None]
                if col_scores:
                    return round(sum(col_scores) / len(col_scores), 1)
    except Exception as exc:  # broad: attribute completeness score is non-fatal; degrade to 100.0 on any other DB error
        if is_query_canceled(exc):
            return None
    return 100.0


async def compute_quality_score(
    session: AsyncSession,
    table_name: str,
    column_info: list[dict],
    dataset: "Dataset",
    max_validity_rows: int = 10000,
    *,
    schema: str = "data",
) -> dict:
    """:func:`score_quality` for ``dataset`` as it is stored."""
    return await score_quality(
        session,
        table_name,
        column_info,
        record=dataset.record,
        record_type=getattr(dataset.record, "record_type", None),
        geometry_type=dataset.geometry_type,
        srid=dataset.srid,
        max_validity_rows=max_validity_rows,
        schema=schema,
    )


async def score_quality(
    session: AsyncSession,
    table_name: str,
    column_info: list[dict],
    *,
    record: "Record",
    record_type: str | None,
    geometry_type: str | None,
    srid: int | None,
    max_validity_rows: int = 10000,
    schema: str = "data",
) -> dict:
    """Compute a weighted quality score for a table and the record describing it.

    Dimensions:
    - Metadata completeness (30%): non-empty optional fields on the record
    - Geometry validity (30%): percentage of valid geometries
    - Attribute completeness (25%): average non-null percentage across columns
    - CRS defined (15%): 100 if srid is set, else 0

    ``record_type``, ``geometry_type`` and ``srid`` are arguments so a
    measurement can be scored before it is written. Returns a dict with the
    overall score and the per-dimension scores. A dimension that a table record
    lacks, or whose query timed out, is None, and its weight goes to the others.
    A dataset that neither a feature table nor a raster asset backs (a tileset,
    a point cloud) is scored on its metadata alone: its ``table_name`` names no
    table.
    """
    _validate_table_name(table_name)
    has_geometry = geometry_type is not None

    metadata_score = await _score_metadata_completeness(session, record)
    # A record not yet flushed has no record_type and is scored as vector data.
    if record_type is not None and not is_table_or_raster_backed(record_type):
        return {
            "overall": round(metadata_score),
            "metadata_completeness": metadata_score,
            "geometry_validity": None,
            "attribute_completeness": None,
            "crs_defined": None,
            "computed_at": datetime.now(timezone.utc).isoformat(),
        }
    crs_score = _score_crs(srid, geometry_type)
    geometry_score = await _score_geometry_validity(
        session,
        table_name,
        has_geometry,
        max_validity_rows,
        schema=schema,
    )
    attribute_score = await _score_attribute_completeness(
        session,
        table_name,
        column_info,
        schema=schema,
    )

    is_table = record_type == "table"
    scores = {
        "metadata_completeness": metadata_score,
        "geometry_validity": None if is_table else geometry_score,
        "attribute_completeness": attribute_score,
        "crs_defined": None if is_table else crs_score,
    }
    return {
        "overall": _weighted_overall(scores),
        **scores,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }
