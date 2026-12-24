"""Catalog facts derived from a dataset's feature table.

``measure`` reads a table and writes nothing. ``project`` writes a measurement
onto the dataset and its record under catalog locks its caller already holds,
and returns the schema diff between the values it replaced and the measurement.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text, update

from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var
from app.core.record_types import capabilities
from app.platform.retention_column import (
    RETENTION_COLUMN_MISSING,
    RETENTION_COLUMN_NOT_TEMPORAL,
    RETENTION_REPLACEMENT_EXPIRED,
    TEMPORAL_TYPES,
    RetentionColumnIdentity,
    column_identity,
    cutoff_for,
    retention_cleared_event,
    retention_identity_loss,
    stored_identity,
)
from app.platform.sql_text import quote_ident_for_text
from app.platform.tile_columns import followed_tile_columns

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.processing.ingest.tasks_staging import StagingResult

# What PostGIS records in ``geometry_columns.type`` for an untyped column. A
# specific value describes what the column will accept; this one says only
# that the table is spatial.
_GENERIC_GEOMETRY_TYPE = "GEOMETRY"


class ProjectionRefused(Exception):
    """The dataset's record type has no feature table to project onto."""


@dataclass(frozen=True, slots=True)
class MeasuredRetention:
    """The active rule and its column while a refresh held the live table."""

    column: str
    confirmation_id: uuid.UUID | None
    identity: RetentionColumnIdentity | None


@dataclass(frozen=True, slots=True)
class Measurement:
    """What one read of a feature table establishes about its dataset."""

    # As extract_metadata returns it. Its geometry_type is the sampled one;
    # the field below is the type the catalog records.
    metadata: dict
    sample_values: dict
    # is_3d, n_dims, z_min and z_max, as detect_3d_metadata returns them; a
    # column with no geometry rows takes them from its declaration instead.
    three_d: dict
    # Measured from a row, else declared by the column, else the stored value.
    geometry_type: str | None
    # None until the table is scored; project refuses an unscored measurement.
    quality_detail: dict | None
    retention: MeasuredRetention | None = None


async def _measure_retention(
    session, dataset, table: str, schema: str
) -> MeasuredRetention | None:
    if table != getattr(dataset, "table_name", None):
        return None
    from app.platform.extensions import get_processing_port

    # The caller can have loaded the dataset before a concurrent save.
    Dataset = get_processing_port().get_dataset_orm_class()
    rule = (
        await session.execute(
            select(Dataset.retention_column, Dataset.retention_confirmation_id).where(
                Dataset.id == dataset.id, Dataset.retention_column.is_not(None)
            )
        )
    ).one_or_none()
    if rule is None:
        return None
    return MeasuredRetention(
        rule.retention_column,
        rule.retention_confirmation_id,
        await column_identity(
            session, schema=schema, table=table, column=rule.retention_column
        ),
    )


async def measure(
    session: AsyncSession,
    dataset: Any,
    *,
    table: str,
    schema: str,
    staged: StagingResult | None = None,
    score: bool = True,
    stored: Any = None,
) -> Measurement:
    """Measure ``table`` as ``dataset``'s feature table, writing nothing.

    ``staged`` supplies the metadata, samples and 3D facts the staging pipeline
    already read. Without it they are read here, and no ``elev`` column is added.
    ``score=False`` skips the quality scan for a caller that may not publish;
    :func:`scored` adds it later. ``stored`` gives the geometry type and 3D
    facts an empty or unconstrained column falls back to, the dataset's own
    by default.
    """
    stored = dataset if stored is None else stored
    from app.processing.ingest.metadata import (
        detect_3d_metadata,
        extract_metadata,
        get_sample_values,
    )

    if staged is not None:
        metadata = staged.metadata
        sample_values = staged.sample_values
        three_d = staged.three_d
    else:
        metadata = await extract_metadata(session, table, schema=schema)
        sample_values = await get_sample_values(
            session, table, metadata.get("column_info") or [], schema=schema
        )
        three_d = await detect_3d_metadata(session, table, schema=schema)

    declared = await _declared_geometry_type(session, schema=schema, table=table)
    measured = metadata.get("geometry_type")
    if declared is not None and measured is None:
        three_d = await _three_d_without_rows(
            session, stored, schema=schema, table=table
        )
    measurement = Measurement(
        metadata=metadata,
        sample_values=sample_values,
        three_d=three_d,
        geometry_type=_effective_geometry_type(
            measured=measured,
            declared=declared,
            stored=stored.geometry_type,
        ),
        quality_detail=None,
        retention=await _measure_retention(session, dataset, table, schema),
    )
    if not score:
        return measurement
    return await scored(session, dataset, measurement, table=table, schema=schema)


async def scored(
    session: AsyncSession,
    dataset: Any,
    measurement: Measurement,
    *,
    table: str,
    schema: str,
) -> Measurement:
    """``measurement`` with ``table``'s quality scored against what it measured."""
    from app.processing.ingest.metadata import score_quality

    quality_detail = await score_quality(
        session,
        table,
        measurement.metadata.get("column_info") or [],
        record=dataset.record,
        record_type=_record_type_for(
            dataset.record.record_type, measurement.geometry_type
        ),
        geometry_type=measurement.geometry_type,
        srid=measurement.metadata.get("srid"),
        schema=schema,
    )
    return replace(measurement, quality_detail=quality_detail)


def schema_diff(dataset: Any, measurement: Measurement) -> dict:
    """The dataset's stored columns and feature count against the measurement's."""
    from app.platform.extensions import get_processing_port

    return get_processing_port().compute_schema_diff(
        dataset.column_info or [],
        measurement.metadata.get("column_info") or [],
        dataset.feature_count,
        measurement.metadata.get("feature_count"),
    )


async def project(
    session: AsyncSession,
    dataset: Any,
    measurement: Measurement,
    *,
    field_labels: dict | None,
    outgoing_table: str | None = None,
    same_source: bool = False,
    job_id: uuid.UUID | None = None,
) -> dict:
    """Write ``measurement`` onto ``dataset`` and its record; return the schema diff.

    The caller holds the job row and the catalog rows, in the order
    ``lock_catalog_rows`` takes them. The diff compares the measurement with the
    stored values it replaces, read under that lock. ``field_labels`` is what
    the source publishes for the columns now (empty when it publishes none),
    and unedited code labels follow it; None leaves them as they are. A record type without a
    feature table, or an unscored measurement, is refused before anything is
    written. The tile column list loses every column the table no longer has,
    and a column that returns under a dropped name stays off it. A managed
    swap can transfer retention from the locked ``outgoing_table`` only
    if the original binding and the incoming name and base type match. The
    transferred rule is paused when the installed table holds rows it would
    delete now, unless ``same_source`` says the swap read the dataset's own
    source again. The job ``job_id`` then records that pause for its status.
    """
    current_type = dataset.record.record_type
    if not capabilities(current_type).feature_table:
        raise ProjectionRefused(
            f"A {current_type!r} dataset has no feature table to derive its "
            "catalog entry from."
        )
    if measurement.quality_detail is None:
        raise ValueError("project needs a measurement whose quality was scored.")

    from app.platform.extensions import get_processing_port
    from app.processing.ingest.metadata import refresh_attribute_metadata
    from app.processing.ingest.source_value_labels import refresh_source_value_labels

    await session.refresh(
        dataset,
        [
            "column_info",
            "feature_count",
            "geometry_type",
            "tile_columns",
            "retention_column",
            "retention_days",
            "retention_table_oid",
            "retention_column_attnum",
            "retention_column_type",
            "retention_confirmation_id",
            "paused_retention",
        ],
    )
    diff = schema_diff(dataset, measurement)
    # Read before the assignments below: a query after them would flush the
    # dataset row early and split its one UPDATE in two.
    retention_lost, retention_stamp = await _lost_retention(
        session,
        dataset,
        diff,
        measurement.retention,
        outgoing_table,
        same_source=same_source,
    )
    was_spatial = dataset.geometry_type is not None

    metadata = measurement.metadata
    geometry_type = measurement.geometry_type
    column_info = metadata.get("column_info") or []
    after = [c["name"] for c in column_info]
    tile_columns = followed_tile_columns(
        dataset.tile_columns,
        before=after
        if dataset.column_info is None
        else [c["name"] for c in dataset.column_info],
        after=after,
    )
    if tile_columns != dataset.tile_columns:
        dataset.tile_columns = tile_columns
        # Advance the metadata token on the record row the caller holds, so a
        # conditional metadata save holding the old list is refused.
        dataset.record.updated_at = func.now()
    if retention_lost is not None:
        # The setting and its stamp go together. The record carries the
        # dataset's modification time, as a retention save advances it, and
        # no user made this edit.
        dataset.paused_retention = {
            "column": dataset.retention_column,
            "days": dataset.retention_days,
        }
        dataset.retention_confirmation_id = None
        dataset.retention_table_oid = None
        dataset.retention_column = None
        dataset.retention_days = None
        dataset.retention_column_attnum = None
        dataset.retention_column_type = None
        dataset.record.updated_at = func.now()
        dataset.record.updated_by = None
    elif retention_stamp is not None:
        dataset.retention_table_oid = retention_stamp.table_oid
        dataset.retention_column_attnum = retention_stamp.attnum
        dataset.retention_column_type = retention_stamp.type_name
    extent_wkt = metadata.get("extent_wkt")
    dataset.srid = metadata.get("srid")
    dataset.geometry_type = geometry_type
    dataset.record.record_type = _record_type_for(current_type, geometry_type)
    dataset.feature_count = metadata.get("feature_count")
    dataset.record.spatial_extent = (
        None if extent_wkt is None else func.ST_GeomFromText(extent_wkt, 4326)
    )
    dataset.column_info = column_info
    dataset.sample_values = measurement.sample_values
    dataset.is_3d = measurement.three_d.get("is_3d")
    dataset.n_dims = measurement.three_d.get("n_dims")
    dataset.z_min = measurement.three_d.get("z_min")
    dataset.z_max = measurement.three_d.get("z_max")
    dataset.quality_detail = measurement.quality_detail

    await refresh_attribute_metadata(
        session,
        dataset.id,
        column_info,
        geometry_type=geometry_type,
        sample_values=measurement.sample_values,
    )
    await refresh_source_value_labels(session, dataset.id, field_labels)
    await _retire_geometry_attribute_row(
        session, dataset.id, geometry_type=geometry_type
    )
    # Reconciling also normalizes is_primary, so it runs on a modality flip only.
    if was_spatial != (geometry_type is not None):
        await get_processing_port().reconcile_distributions(
            session,
            dataset.id,
            dataset.record_id,
            dataset.table_name,
            geometry_type=geometry_type,
        )
    if retention_lost is not None:
        from app.platform.audit import audit_emit

        # Last, since emitting flushes: the dataset row's changes above go out
        # in one UPDATE. Fail-open: a clear rolled back with a failed audit row
        # would leave retention set on a column that may come back.
        await audit_emit(session, retention_cleared_event(dataset.id, **retention_lost))
        if retention_lost["reason"] == RETENTION_REPLACEMENT_EXPIRED and job_id:
            await _record_pause(session, job_id, retention_lost)
    return diff


async def _record_pause(session: AsyncSession, job_id: uuid.UUID, lost: dict) -> None:
    """Record a paused rule on the job, whose status reports it."""
    from app.platform.jobs.models import RETENTION_PAUSED_METADATA_KEY, IngestJob

    job = await session.get(IngestJob, job_id)
    if job is not None:
        job.user_metadata = {
            **(job.user_metadata or {}),
            RETENTION_PAUSED_METADATA_KEY: {
                "column": lost["column"],
                "days": lost["days"],
            },
        }


async def _lost_retention(
    session: AsyncSession,
    dataset: Any,
    diff: dict,
    measured: MeasuredRetention | None,
    outgoing_table: str | None,
    *,
    same_source: bool,
) -> tuple[dict | None, RetentionColumnIdentity | None]:
    """Return a loss to audit or the identity of the surviving policy."""
    column = dataset.retention_column
    if column is None:
        return None, None
    schema = tenant_data_schema(current_tenant_var.get())
    live = await column_identity(
        session, schema=schema, table=dataset.table_name, column=column
    )
    outgoing = None
    if outgoing_table is not None:
        # RENAME preserves the OID and holds ACCESS EXCLUSIVE through projection.
        outgoing = await column_identity(
            session, schema=schema, table=outgoing_table, column=column
        )
    stamp = stored_identity(dataset)
    reason = retention_identity_loss(stamp, live, outgoing=outgoing)
    # A column can change type twice without changing OID or attnum. Only
    # a later confirmation can supersede what a live refresh observed.
    if (
        reason is None
        and measured is not None
        and measured.column == column
        and measured.confirmation_id == dataset.retention_confirmation_id
    ):
        reason = retention_identity_loss(stamp, measured.identity)
    if reason is not None:
        if any(gone["name"] == column for gone in diff.get("columns_removed") or ()):
            reason = RETENTION_COLUMN_MISSING
        elif any(
            change["name"] == column and change["new_type"] not in TEMPORAL_TYPES
            for change in diff.get("type_changes") or ()
        ):
            reason = RETENTION_COLUMN_NOT_TEMPORAL
    elif not same_source and await _moves_onto_expired_rows(
        session, dataset, stamp, live, schema
    ):
        reason = RETENTION_REPLACEMENT_EXPIRED
    if reason is not None:
        return {
            "column": column,
            "days": dataset.retention_days,
            "reason": reason,
        }, None
    return None, live


async def _moves_onto_expired_rows(
    session: AsyncSession,
    dataset: Any,
    stamp: RetentionColumnIdentity | None,
    live: RetentionColumnIdentity | None,
    schema: str,
) -> bool:
    """Whether a rule kept across a table swap would delete incoming rows now.

    The rule was confirmed against the rows of the table it was stamped on,
    so it follows the column onto another table only while every row there
    is inside its window.
    """
    if stamp is None or live is None or live.table_oid == stamp.table_oid:
        return False
    if dataset.retention_days is None:
        return False
    from app.processing.ingest.metadata_sql import _qtable

    cutoff = cutoff_for(
        datetime.now(timezone.utc), dataset.retention_days, live.type_name
    )
    sql = (
        f"SELECT EXISTS (SELECT 1 FROM ONLY {_qtable(dataset.table_name, schema)} "
        f"WHERE {quote_ident_for_text(dataset.retention_column)} < :cutoff)"
    )
    # codeql[py/sql-injection] table validated by _qtable; the column exists in it and is quoted by quote_ident_for_text; cutoff is bound
    return bool(await session.scalar(text(sql), {"cutoff": cutoff}))


def _record_type_for(current: str | None, geometry_type: str | None) -> str | None:
    """``current``, or the type the geometry implies when ``current`` follows it."""
    if not capabilities(current).geometry_derived:
        return current
    return "table" if geometry_type is None else "vector_dataset"


async def _declared_geometry_type(
    session: AsyncSession, *, schema: str, table: str
) -> str | None:
    """The type the ``geom`` column is declared as; None when there is no column.

    Unlike a sampled row, the declaration still answers for an empty table.
    Normalized the same way as a sampled type, so a measured (XYM) or
    abstract declaration still satisfies chk_datasets_geometry_type.
    """
    from app.processing.ingest.metadata import _normalize_geometry_type

    declared = await session.scalar(
        text(
            "SELECT type FROM geometry_columns "
            "WHERE f_table_schema = :schema AND f_table_name = :table "
            "AND f_geometry_column = 'geom'"
        ),
        {"schema": schema, "table": table},
    )
    return _normalize_geometry_type(declared)


async def _three_d_without_rows(
    session: AsyncSession, dataset: Any, *, schema: str, table: str
) -> dict:
    """The 3D facts of a ``geom`` column that has no geometry rows to measure.

    The column's declared coordinate dimension decides them, and an
    unconstrained column keeps the stored ones. The z range is cleared, as the
    extent of an empty table is.
    """
    row = (
        await session.execute(
            text(
                "SELECT postgis_typmod_dims(a.atttypmod) AS dims, "
                "postgis_typmod_type(a.atttypmod) AS type FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = :table "
                "AND a.attname = 'geom' AND NOT a.attisdropped"
            ),
            {"schema": schema, "table": table},
        )
    ).one_or_none()
    if row is None or row.dims is None:
        is_3d, n_dims = dataset.is_3d, dataset.n_dims
    else:
        # postgis_typmod_type appends Z, M or ZM; a lone M means measured,
        # not elevated, so the dimension count alone can't decide is_3d.
        is_3d = row.type is not None and "Z" in row.type.upper()
        n_dims = row.dims
    return {"is_3d": is_3d, "n_dims": n_dims, "z_min": None, "z_max": None}


def _effective_geometry_type(
    *, measured: str | None, declared: str | None, stored: str | None
) -> str | None:
    """The geometry type the best evidence supports.

    A sampled row wins, then a specific declared type. An empty generic column
    keeps the stored type, or reports the generic type when none is stored, so
    a table with a geometry column always counts as spatial.
    """
    if measured is not None:
        return measured
    if declared is None:
        return None
    if declared != _GENERIC_GEOMETRY_TYPE:
        return declared
    return stored if stored is not None else _GENERIC_GEOMETRY_TYPE


async def _retire_geometry_attribute_row(
    session: AsyncSession, dataset_id: uuid.UUID, *, geometry_type: str | None
) -> None:
    """Mark the synthetic ``geom`` attribute row not current once geometry is gone.

    ``refresh_attribute_metadata`` skips that row without a geometry type, and
    its removed-column sweep excludes it by name.
    """
    if geometry_type is not None:
        return

    from app.platform.extensions import get_processing_port

    AttributeMetadata = get_processing_port().get_attribute_metadata_orm_class()
    await session.execute(
        update(AttributeMetadata)
        .where(
            AttributeMetadata.dataset_id == dataset_id,
            AttributeMetadata.field_name == "geom",
        )
        .values(is_current=False)
    )
