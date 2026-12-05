"""Materialize a PostGIS analysis result into a new dataset.

The worker builds the output table with server-rendered SQL (shared
expression templates in ``app.platform.analysis_sql``), normalizes it to the
geom/geom_4326 convention, and registers it through the standard ingest
registration path (``register_existing_table``) so metadata extraction,
reader grants, and the atomic dataset-slot quota all apply.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from types import SimpleNamespace
from typing import Any, Literal

import structlog
from prometheus_client import Counter
from sqlalchemy import select, text
from sqlalchemy.exc import (
    DataError,
    InternalError,
    ProgrammingError,
    SQLAlchemyError,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var, tenant_task
from app.core.tenancy import is_multi_tenant
from app.platform.jobs.models import ANALYSIS_OUTPUT_TABLE_FIELD
from app.platform.analysis_sql import (
    INTERNAL_ALIAS_PREFIX,
    INTERSECT_OUTPUT_COLUMNS,
    MAX_MASK_LAYER_FEATURES,
    MAX_SOURCE_FEATURES,
    MEASURE_OUTPUT_COLUMNS,
    NON_GROUPABLE_COLUMN_TYPES,
    NOT_EMPTY_PREDICATE,
    binds_referenced_by,
    render_clip_layer_join,
    render_geometry_expr,
    render_intersect_pairs,
    render_measure_columns,
    render_select_by_location_where,
    render_spatial_join,
    spatial_join_output_columns,
)
from app.processing.analysis.layer_filter import narrow_analysis_inputs
from app.processing.analysis.provenance import apply_analysis_provenance
from app.core.failure_reason import FixedReason
from app.platform.catalog_locks import bounded_row_lock
from app.platform.jobs import ledger
from app.platform.sql_text import quote_ident_for_text
from app.platform.jobs.heartbeat import (
    StaleIngestAttempt,
    maintain_ingest_job_heartbeat,
    resolve_ingest_job_attempt,
    stop_ingest_job_heartbeat,
    write_job_failure_for_attempt,
)
from app.processing.ingest.publish_followups import (
    owed_followups,
    run_publish_followups,
)
from app.processing.ingest.tasks import task_app
from app.processing.ingest.tasks_common import cleanup_step

logger = structlog.stdlib.get_logger(__name__)

_SAFE_IDENT = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SAFE_TABLE = re.compile(r"^[a-z0-9_]+$")
# Mirrors _POLYGONAL_TYPES in router_analysis: a mask layer must be polygonal.
_POLYGONAL = {"POLYGON", "MULTIPOLYGON"}
# The operations whose second input can be a DRAWN polygon rather than a layer,
# mirroring MASK_OPERATIONS in catalog/datasets/domain/schemas.py: processing/
# must not import app.modules.catalog. intersect takes a layer only.
_DRAWN_MASK_OPERATIONS = ("clip", "select_by_location")


# The CTAS is the only unbounded statement a user can queue; its budget is an
# operator setting, read through a function so no import-time snapshot freezes it.
def materialize_timeout() -> str:
    """The CTAS statement_timeout, as a PostgreSQL interval literal."""
    from app.core.config import settings

    return f"{settings.analysis_materialize_timeout_seconds}s"


# The mid-task commit ends the transaction carrying the CTAS budget, so
# registration's full-scan metadata extraction needs its own. Larger by
# default, but never unbounded.
def registration_timeout() -> str:
    """The post-commit registration statement_timeout, as an interval literal."""
    from app.core.config import settings

    return f"{settings.analysis_registration_timeout_seconds}s"


# Per-statement work_mem for the materialize CTAS is an operator setting: the
# database's memory ceiling and worker replica count are invisible here. 0
# skips the SET LOCAL; config.py carries the arithmetic.


async def _apply_materialize_work_mem(session: AsyncSession) -> None:
    """Raise work_mem for the CTAS transaction, unless the operator opted out.

    SET LOCAL, so it reverts with the transaction and every other connection
    keeps the cluster default.
    """
    work_mem = _materialize_work_mem()
    if work_mem is None:
        return
    # Cap parallelism first: work_mem is granted to the leader AND to every
    # parallel worker, so config.py's budget holds only at one worker. LEAST,
    # never a plain assignment: an operator who set 0 disabled parallel query.
    await session.execute(
        text(
            "SELECT set_config('max_parallel_workers_per_gather', "
            "LEAST(current_setting('max_parallel_workers_per_gather')::int, 1)"
            "::text, true)"
        )
    )
    await session.execute(text(f"SET LOCAL work_mem = '{work_mem}'"))


def _materialize_work_mem() -> str | None:
    """Per-slot work_mem for the CTAS, or None to leave the cluster's alone."""
    from app.core.config import settings

    budget_kb = settings.analysis_materialize_work_mem_mb * 1024
    if budget_kb <= 0:
        return None
    # A share below PostgreSQL's 64kB minimum cannot happen: config.py's
    # validate_materialize_work_mem_budget refuses to boot on it.
    per_slot_kb = budget_kb // max(1, settings.worker_concurrency)
    if per_slot_kb % 1024 == 0:
        return f"{per_slot_kb // 1024}MB"
    return f"{per_slot_kb}kB"


# Post-CTAS backstop on the built output's on-disk size. The enqueue gates read
# a cached feature_count snapshot that can be stale; this cannot be. Buffer
# motivates it: the one amplifying operation, and vectors have no quota.
MAX_OUTPUT_BYTES = 2 * 1024**3

# Served by the worker's :8001 /metrics; analysis-only for now.
ANALYSIS_JOBS = Counter(
    "geolens_analysis_jobs_total",
    "Materialize-analysis job outcomes",
    ["operation", "status"],
)


# How long a graceful shutdown waits for the cancel bookkeeping, and how much
# of that the lock release may take.
CANCEL_CLEANUP_SECONDS = 15
CANCEL_ROLLBACK_SECONDS = 5

# Derived from the two above. The failure write spends its budget twice, on the
# pool checkout and again on the UPDATE, and a second is left for scheduling, so
# the write reports why it gave up instead of being cancelled by the shield.
CANCEL_WRITE_BUDGET_MS = int(
    (CANCEL_CLEANUP_SECONDS - CANCEL_ROLLBACK_SECONDS - 1) / 2 * 1000
)


def _user_error_message(exc: Exception, *, registered: bool = False) -> str | Exception:
    """The reason to store for a failure: a sentence for a database error, else the error.

    SQLAlchemy stringifies DB errors with the full statement appended
    (``[SQL: CREATE TABLE "data"."…" AS …]``), which would hand internal schema
    and table names to the client. Mirrors the sandbox's
    ``_handle_execution_error`` categories; raw text stays in server logs. Any
    other failure is returned as it is, for the ledger's redaction to judge by
    where it came from.
    """
    if isinstance(exc, SQLAlchemyError):
        exc_text = str(exc).lower()
        if "querycancelederror" in exc_text or "statement timeout" in exc_text:
            # Name the budget that fired: the CTAS transaction carries the
            # materialize one, and the commit that ends it re-arms registration
            # with its own.
            budget = registration_timeout() if registered else materialize_timeout()
            return (
                f"The analysis exceeded its {budget} processing "
                "time limit. Try a smaller dataset or area."
            )
        if isinstance(exc, (DataError, InternalError)):
            return "The analysis failed while processing this data"
        # Only the SQLSTATEs meaning "this column/type combination can't do
        # this operation" (42883, 42803, 42804), not the whole class 42: 42501,
        # 42P01 and 42601 are server or configuration faults.
        if isinstance(exc, ProgrammingError) and str(
            getattr(exc.orig, "sqlstate", "") or ""
        ) in ("42883", "42803", "42804"):
            return (
                "A column in this dataset can't be used for this "
                "operation. Try a different column."
            )
        return "The analysis failed due to a database error"
    return exc


async def _fail_cancelled_job(
    working_session: AsyncSession,
    *,
    job_id: str,
    attempt_id: uuid.UUID,
    schema: str,
    out_table: str | None,
    operation: str,
) -> None:
    """Bookkeeping for a materialize cancelled mid-run, on a fresh session.

    Fenced on the attempt token FIRST, so a terminal state another actor set
    is never overwritten. Either way the table is dropped only when the
    adoption probe proves no dataset registered it.
    """
    from app.core.db import async_session

    # Release `working_session`'s job-row lock first, time-bounded so a
    # wedged connection cannot eat the shield window, or the fenced update below
    # waits on our own lock and the row strands in 'running'.
    try:
        await asyncio.wait_for(
            working_session.rollback(), timeout=CANCEL_ROLLBACK_SECONDS
        )
    except Exception:  # broad: cleanup must reach the fenced update regardless
        logger.warning("analysis.cancel_rollback_failed", job_id=job_id)

    async with async_session() as session:
        # The clamped budget, not the shared one: this write is under the
        # caller's shield, and the shared 10s twice over plus the rollback above
        # does not fit inside it.
        fenced = await write_job_failure_for_attempt(
            session,
            uuid.UUID(job_id),
            attempt_id,
            reason=FixedReason(
                "The worker shut down before this analysis finished. Run it again.",
                code="analysis_worker_shutdown",
            ),
            task_name="analysis_cancelled",
            budget_ms=CANCEL_WRITE_BUDGET_MS,
        )
        # An expiry proves nothing about who owns the row, so the table is left
        # for the sweep rather than probed: leak over loss.
        if fenced is None:
            return
        # Probed whether or not the fence held: an operator can register the
        # committed table before this attempt does. A probe that errors leaks
        # the table.
        await drop_unadopted_analysis_output(
            session,
            out_table=out_table,
            schema=schema,
            job_id=job_id,
            owner_job_uuid=uuid.UUID(job_id),
        )
        if not fenced:
            return
    ANALYSIS_JOBS.labels(operation=operation, status="failed").inc()


async def _count_features_bounded(
    session: AsyncSession, table_ref: str, cap: int, binds: list[Any]
) -> int:
    """Live row count, stopping at ``cap + 1`` so the probe stays bounded."""
    sql = f"SELECT count(*) FROM (SELECT 1 FROM {table_ref} AS _t LIMIT :lim) AS _n"  # noqa: S608
    result = await session.execute(
        text(sql).bindparams(*binds_referenced_by(sql, binds), lim=cap + 1)
    )
    return int(result.scalar_one())


def _generated_columns(
    operation: str, join_fields: list[str] | None
) -> tuple[str, ...]:
    """Columns an operation adds to the output beside the carried source ones."""
    if operation == "measure":
        return MEASURE_OUTPUT_COLUMNS
    if operation == "spatial_join":
        return tuple(spatial_join_output_columns(join_fields))
    if operation == "intersect":
        return INTERSECT_OUTPUT_COLUMNS
    return ()


def _reject_output_column_collision(
    carry_cols: list[str], generated: tuple[str, ...]
) -> None:
    """Worker-side half of the router's enqueue guard.

    The router validates against ``column_info``, a catalog snapshot, and the
    queue wait sits between that and the live column list held here — so the
    check runs again against the real columns. Without it the CTAS fails on an
    opaque "column specified more than once" after the whole wait.
    """
    clashes = sorted(set(carry_cols) & set(generated))
    if clashes:
        raise ValueError(
            "The source dataset already has a column named "
            f"{clashes[0]!r}, which this operation would overwrite. "
            "Rename it, or choose a different operation."
        )


async def _resolve_and_validate_columns(
    session: AsyncSession,
    *,
    schema: str,
    operation: str,
    src_table_name: str,
    mask_table_name: str | None,
    join_table_name: str | None,
    join_fields: list[str] | None,
) -> tuple[list[str], list[str]]:
    """The live-schema rechecks, run together after the queue wait.

    Each guard has an enqueue-time twin in the router that reads
    ``column_info``, a catalog snapshot; a re-upload can replace either layer
    during the queue wait, so each runs again against the real columns.
    Returns the carried column lists the CTAS is built from.
    """
    carry_cols = (
        await _list_carry_columns(session, schema, src_table_name)
        if operation != "dissolve"
        else []
    )
    _reject_output_column_collision(
        carry_cols, _generated_columns(operation, join_fields)
    )
    if operation == "intersect":
        _reject_reserved_alias_columns(carry_cols)
    if operation == "spatial_join" and join_table_name is not None:
        await _reject_missing_join_fields(session, schema, join_table_name, join_fields)
    # An overlay carries columns from both inputs.
    mask_carry_cols: list[str] = []
    if operation == "intersect" and mask_table_name is not None:
        mask_carry_cols = await _list_carry_columns(session, schema, mask_table_name)
        _reject_output_column_collision(
            carry_cols, (*mask_carry_cols, *INTERSECT_OUTPUT_COLUMNS)
        )
        _reject_output_column_collision(mask_carry_cols, INTERSECT_OUTPUT_COLUMNS)
        _reject_reserved_alias_columns(mask_carry_cols)
    return carry_cols, mask_carry_cols


def _reject_reserved_alias_columns(carry_cols: list[str]) -> None:
    """Worker-side half of the reserved-alias guard.

    The router checked a catalog snapshot; a re-upload can introduce a column
    in the alias namespace before the job runs.
    """
    reserved = sorted(c for c in carry_cols if c.startswith(INTERNAL_ALIAS_PREFIX))
    if reserved:
        raise ValueError(
            f"Column {reserved[0]!r} uses the {INTERNAL_ALIAS_PREFIX!r} prefix, "
            "which this operation reserves for its own internal columns. "
            "Rename it, or choose a different layer."
        )


async def _reject_missing_join_fields(
    session: AsyncSession, schema: str, table_name: str, join_fields: list[str] | None
) -> None:
    """The transferred fields must still exist on the join layer.

    The router validated them against ``column_info`` at enqueue. A re-upload
    that drops or renames a requested field would otherwise leave
    ``render_spatial_join`` referencing a column that is no longer there, so
    the CTAS fails after the whole queue wait, naming a column the user
    legitimately selected when they asked.
    """
    if not join_fields:
        return
    live = set(
        (
            await session.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = :table_name"
                ).bindparams(schema=schema, table_name=table_name)
            )
        )
        .scalars()
        .all()
    )
    missing = sorted(set(join_fields) - live)
    if missing:
        raise ValueError(
            f"The join layer no longer has a column named {missing[0]!r}. It "
            "may have been re-uploaded since this analysis was queued. Choose "
            "the fields again."
        )


def _ungroupable_type_name(data_type: str | None, udt_name: str | None) -> str | None:
    """The display name of a non-groupable column type, or None if groupable.

    information_schema reports EVERY array column's data_type as 'ARRAY'; the
    element type only surfaces in udt_name, with a leading underscore ('_json'
    for json[]). Elements, not arrays: int[]/text[] have equality and group
    fine, so rejecting 'ARRAY' wholesale would refuse layers that work.
    """
    dt = str(data_type or "").lower()
    if dt in NON_GROUPABLE_COLUMN_TYPES:
        return dt
    udt = str(udt_name or "").lower()
    if udt.startswith("_") and udt[1:] in NON_GROUPABLE_COLUMN_TYPES:
        return f"{udt[1:]}[]"
    return None


async def _reject_ungroupable_by_field(
    session: AsyncSession, schema: str, table_name: str, by_field: str
) -> None:
    """Dissolve's GROUP BY column must be groupable on the LIVE schema.

    The router checked ``by_field`` against the catalog snapshot, which cannot
    see a json[] element type. One query answers both failure modes: a column
    the re-upload dropped, and one whose live type has no equality operator.
    Dissolve is the only caller — intersect joins its overlay attributes back
    outside the aggregate.
    """
    row = (
        await session.execute(
            text(
                "SELECT data_type, udt_name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = :table_name "
                "AND column_name = :column_name"
            ).bindparams(schema=schema, table_name=table_name, column_name=by_field)
        )
    ).first()
    if row is None:
        raise ValueError(
            f"Column {by_field!r} no longer exists on the source layer. It "
            "may have been re-uploaded since this analysis was queued."
        )
    bad = _ungroupable_type_name(row[0], row[1])
    if bad is not None:
        raise ValueError(
            f"Column {by_field!r} has type {bad!r} and can't be used to "
            "group features. Choose a column with comparable values."
        )


async def _resolve_layer_table_ref(
    session: AsyncSession,
    dataset_cls: Any,
    dataset_id: str,
    schema: str,
    *,
    label: str,
    require_geometry: str | None = None,
) -> tuple[str, str]:
    """Re-resolve a secondary layer at run time: ``(table_ref, table_name)``.

    Access was checked at enqueue by the router; the table name is re-matched
    against ``_SAFE_TABLE`` here because the queue wait sits between the two.
    The bare name is returned beside the quoted ref for the
    ``information_schema`` lookups.

    ``dataset_cls`` comes from ``ProcessingPort.get_dataset_orm_class()``
    because ``processing/`` must not import from ``app.modules.catalog.*``.
    """
    result = await session.execute(
        select(dataset_cls).where(dataset_cls.id == uuid.UUID(dataset_id))
    )
    layer = result.scalar_one_or_none()
    if layer is None or not layer.table_name:
        raise ValueError(f"{label.capitalize()} dataset not found")
    if not _SAFE_TABLE.match(layer.table_name):
        raise ValueError(f"Invalid {label} table name")
    # Re-applied here because a re-upload changes `Dataset.geometry_type`
    # while the job waits. Polygonal for the mask; "any" for the join layer,
    # where only absence is fatal.
    geometry_type = (layer.geometry_type or "").upper()
    if require_geometry == "polygonal" and geometry_type not in _POLYGONAL:
        raise ValueError(
            f"The {label} layer is no longer a polygon layer. It may have been "
            "re-uploaded since this analysis was queued."
        )
    if require_geometry == "any" and not geometry_type:
        raise ValueError(
            f"The {label} layer no longer has geometry. It may have been "
            "re-uploaded since this analysis was queued."
        )
    return f'"{schema}"."{layer.table_name}"', layer.table_name


async def _recheck_size_caps(
    session: AsyncSession,
    *,
    operation: str,
    src_ref: str,
    mask_table_ref: str | None,
    binds: list[Any],
) -> None:
    """Re-validate the enqueue-time size gates against the live tables.

    The queue wait can be long enough for a source or mask dataset to be
    re-uploaded past its cap, and the post-CTAS output check is too late to
    protect the dissolve/mask union itself from OOM — so the bounded counts run
    again here, immediately before the SQL is built. Both refs carry their
    layer filters, so only the features those keep are counted.
    """
    cap = MAX_SOURCE_FEATURES.get(operation)
    if (
        cap is not None
        and await _count_features_bounded(session, src_ref, cap, binds) > cap
    ):
        raise ValueError(
            f"This dataset is too large for {operation} (the limit is "
            f"{cap:,} features). Filter it to a smaller dataset first."
        )
    if (
        mask_table_ref is not None
        and await _count_features_bounded(
            session, mask_table_ref, MAX_MASK_LAYER_FEATURES, binds
        )
        > MAX_MASK_LAYER_FEATURES
    ):
        raise ValueError(
            "The mask layer has too many features to clip with (limit "
            f"{MAX_MASK_LAYER_FEATURES:,}). Choose a smaller mask layer or "
            "draw the mask on the map."
        )


async def _enforce_output_size(
    session: AsyncSession, schema: str, table_name: str, *, operation: str
) -> None:
    """Fail the build when the output relation is over MAX_OUTPUT_BYTES.

    ``pg_total_relation_size`` counts heap, TOAST, and indexes, so the
    post-rewrite call measures what the registered dataset will actually
    occupy. Resolved via pg_class with the ``:schema`` bind rather than a
    ``regclass`` cast: the tenant statement hook only recognizes schema
    references in SQL text or schema-named binds, and it masks string literals,
    so a schema hidden inside a generic bind would skip the tenant role setup
    and fail the lookup in multi-tenant.
    """
    result = await session.execute(
        text(
            "SELECT pg_total_relation_size(c.oid) FROM pg_catalog.pg_class c"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = :schema AND c.relname = :table_name"
        ).bindparams(schema=schema, table_name=table_name)
    )
    size_bytes = result.scalar_one_or_none()
    if size_bytes is not None and size_bytes > MAX_OUTPUT_BYTES:
        # Only buffer has a distance to reduce.
        advice = (
            "Reduce the buffer distance or run it on a smaller dataset."
            if operation == "buffer"
            else "Run it on a smaller dataset or area."
        )
        raise ValueError(
            f"The analysis output exceeded the "
            f"{MAX_OUTPUT_BYTES // 1024**3} GB size limit. {advice}"
        )


async def _complete_job_for_attempt(
    session: AsyncSession,
    *,
    job_id: str,
    attempt_id: uuid.UUID,
    dataset_id: uuid.UUID,
    schema: str,
    out_table: str,
    operation: str,
) -> None:
    """Commit registration together with the fenced terminal 'complete' write.

    The terminal write is fenced on the attempt token, like the claim and
    ``_fail_cancelled_job``: a plain ``job.status = "complete"`` would overwrite
    a row the stale-job sweep already failed and hand the user a dataset for a
    job they were told failed. The fence shares the registration transaction,
    so a miss rolls the Dataset row back with it.
    """
    try:
        await ledger.complete(
            session,
            uuid.UUID(job_id),
            attempt_id,
            values={
                "dataset_id": dataset_id,
                "user_metadata": owed_followups(
                    attempt_id, "analysis", quicklook=out_table
                ),
            },
        )
    except StaleIngestAttempt:
        await session.rollback()
    else:
        await session.commit()
        ANALYSIS_JOBS.labels(operation=operation, status="complete").inc()
        async with cleanup_step("analysis follow-ups", job_id=job_id):
            await run_publish_followups(uuid.UUID(job_id), attempt_id=attempt_id)
        return
    logger.warning("analysis.complete_write_superseded", job_id=job_id)
    # The output table is durable from the build commit and this attempt's
    # registration is rolled back, so the drop is gated on adoption.
    await drop_unadopted_analysis_output(
        session,
        out_table=out_table,
        schema=schema,
        job_id=job_id,
        owner_job_uuid=uuid.UUID(job_id),
    )


async def _output_table_adopted(session: AsyncSession, out_table: str) -> bool:
    """Whether a dataset row has adopted ``out_table``, or a detach released it.

    A detach deletes the dataset row of a table GeoLens does not own and keeps
    the table, recording it in ``catalog.detached_relations``; that table is
    the operator's, so it counts as adopted.

    Index-backed: ``catalog.datasets`` carries two partial unique indexes on
    ``table_name`` (global and per-tenant), and ``detached_relations`` one.
    Tenant-scoped in multi_tenant, the same way the ingest discover query is,
    because an unscoped probe could match another tenant's row of the same
    name and skip a legitimate drop. With no tenant context in multi_tenant it
    raises, so the cleanup keeps the table and leaves the name for a retry
    rather than settling a question it cannot answer.

    Runs under the cleanup's lock bound, kept for the rest of the transaction,
    so a lock on either catalog table fails the cleanup instead of holding it.
    """
    tid = current_tenant_var.get() if is_multi_tenant() else None
    if is_multi_tenant() and tid is None:
        raise RuntimeError("no tenant context for the adoption probe")
    scope = " AND tenant_id = :tenant_id" if tid is not None else ""
    stmt = text(
        f"SELECT 1 FROM catalog.datasets WHERE table_name = :out{scope}"
        f" UNION ALL SELECT 1 FROM catalog.detached_relations"
        f" WHERE table_name = :out{scope} LIMIT 1"
    ).bindparams(out=out_table)
    if tid is not None:
        stmt = stmt.bindparams(tenant_id=tid)
    result = await bounded_row_lock(
        session,
        stmt,
        message="The analysis output's catalog rows are in use.",
        lock_timeout=CLEANUP_LOCK_TIMEOUT,
        reset=False,
    )
    return result.first() is not None


def recorded_analysis_output_tables(user_metadata: object) -> tuple[str, ...]:
    """Every output table name a job row records, in the order recorded.

    The field is a LIST that each attempt appends to. A plain string is read as
    a one-element list, and anything else yields nothing rather than raising,
    because this reads a schemaless JSONB blob.
    """
    if not isinstance(user_metadata, dict):
        return ()
    recorded = user_metadata.get(ANALYSIS_OUTPUT_TABLE_FIELD)
    if isinstance(recorded, str):
        return (recorded,) if recorded else ()
    if not isinstance(recorded, list):
        return ()
    return tuple(name for name in recorded if isinstance(name, str) and name)


def append_analysis_output_record(user_metadata: "dict | None", out_table: str) -> dict:
    """Add ``out_table`` to the record without dropping what is already there.

    ``/jobs/{id}/retry`` preserves ``user_metadata``, so overwriting the field
    would strand the previous attempt's table with nothing naming it. Every
    reaper iterates the whole list.
    """
    names = list(recorded_analysis_output_tables(user_metadata))
    if out_table not in names:
        names.append(out_table)
    return {**(user_metadata or {}), ANALYSIS_OUTPUT_TABLE_FIELD: names}


# The scope an analysis output table carries: 8 hex characters of the job and 8
# of the attempt. A retry keeps `IngestJob.id` and changes only `attempt_id`, so
# the job half alone does not name one owner.
_ANALYSIS_SCOPE_CHARS = 8
_ANALYSIS_TABLE_MAX_CHARS = 63


def analysis_output_scope(job_uuid: uuid.UUID, attempt_uuid: uuid.UUID) -> str:
    """The suffix that says which attempt of which job owns a table."""
    return (
        f"_{job_uuid.hex[:_ANALYSIS_SCOPE_CHARS]}"
        f"{attempt_uuid.hex[:_ANALYSIS_SCOPE_CHARS]}"
    )


def analysis_output_table_name(
    base: str,
    job_uuid: uuid.UUID,
    attempt_uuid: uuid.UUID,
    *,
    collision_suffix: int | None = None,
) -> str:
    """The physical name one attempt of one job may write its output to.

    Scoped by job and attempt: ``/jobs/{id}/retry`` keeps the id and mints a
    new attempt token, so without the attempt half a stale sweep holding
    attempt 1's name could drop the table while attempt 2 is creating that
    same name, and the ownership check would pass.

    ``collision_suffix`` is the ``_N`` tag ``resolve_analysis_output_table``
    walks. It is applied here, on the original ``base``, which is trimmed to
    leave room for the scope and the tag together on every call; trimming an
    already-trimmed string would truncate the characters that make one
    candidate differ from the next.
    """
    scope = analysis_output_scope(job_uuid, attempt_uuid)
    tag = f"_{collision_suffix}" if collision_suffix is not None else ""
    limit = _ANALYSIS_TABLE_MAX_CHARS - len(scope) - len(tag)
    return f"{base[:limit]}{tag}{scope}"


def analysis_output_table_belongs_to(out_table: str, job_uuid: uuid.UUID) -> bool:
    """Whether ``out_table`` carries ``job_uuid``'s scope.

    The ownership check every reaper makes before it drops anything. The name
    embeds its owner, so this needs no catalog read and no lock. The attempt
    half must be PRESENT but is not compared, because the reaper reads the name
    off the row that recorded it; what this refuses is a name belonging to a
    different job, or one with no scope at all.
    """
    return (
        re.search(
            rf"_{re.escape(job_uuid.hex[:_ANALYSIS_SCOPE_CHARS])}"
            rf"[0-9a-f]{{{_ANALYSIS_SCOPE_CHARS}}}$",
            out_table,
        )
        is not None
    )


# How many `_N` walks the scoped-name probe makes before giving up, and how much
# of the base it probes on: the probe prefix must stay a prefix of every
# candidate the walk emits.
_MAX_SCOPED_COLLISION_SUFFIX = 20
_SCOPED_PROBE_CHARS = 20


async def resolve_analysis_output_table(
    session: AsyncSession,
    *,
    base: str,
    job_uuid: uuid.UUID,
    attempt_uuid: uuid.UUID,
    schema: str,
) -> str:
    """The scoped output name, collision-checked as scoped.

    ``generate_table_name`` walks its ``_N`` suffixes against the unscoped base
    while the relation on disk carries the scope, so its candidates never
    match existing names. The walk happens here instead, on the name that will
    be created, with every candidate derived from the same original ``base``.

    One prefix probe answers every candidate. It reads pg_class because
    information_schema only lists relations the current role has privileges
    on, and an orphan this role never granted itself is exactly what this has
    to see.
    """
    probe_prefix = base[:_SCOPED_PROBE_CHARS]
    taken = {
        row[0]
        for row in (
            await session.execute(
                text(
                    "SELECT c.relname FROM pg_catalog.pg_class c"
                    " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
                    " WHERE n.nspname = :schema AND c.relname LIKE :pattern"
                ).bindparams(schema=schema, pattern=f"{probe_prefix}%")
            )
        ).all()
    }
    candidate = analysis_output_table_name(base, job_uuid, attempt_uuid)
    if candidate not in taken:
        return candidate
    for suffix in range(2, _MAX_SCOPED_COLLISION_SUFFIX + 1):
        candidate = analysis_output_table_name(
            base, job_uuid, attempt_uuid, collision_suffix=suffix
        )
        if candidate not in taken:
            return candidate
    raise ValueError(
        "Could not find a free analysis output table name for this attempt."
    )


# A generated analysis table name, as `generate_table_name` produces them. The
# name reaches the sweeps through a schemaless JSONB blob and is interpolated
# into DDL, so it is re-checked at every use rather than trusted once.
_ANALYSIS_TABLE_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


# How long the cleanup waits for its table lock before leaving the table to the
# next sweep.
CLEANUP_LOCK_TIMEOUT = "5s"

# Answers from `drop_unadopted_analysis_output` that can never change. A caller
# may forget the table's name only on one of these, because that name is the
# last durable pointer to it; "failed" is retryable.
ANALYSIS_OUTPUT_FINAL_OUTCOMES = frozenset({"adopted", "dropped", "invalid", "skipped"})

AnalysisOutputOutcome = Literal["skipped", "invalid", "adopted", "dropped", "failed"]


async def drop_unadopted_analysis_output(
    session: AsyncSession,
    *,
    out_table: str | None,
    schema: str,
    job_id: str,
    owner_job_uuid: uuid.UUID,
) -> AnalysisOutputOutcome:
    """Drop an analysis output table no dataset row has adopted.

    ``owner_job_uuid`` is the job whose record is being reaped; a name that is
    not that job's is refused. It has no default because the caller that most
    needs the check is a sweep acting on a name read off a row that may be
    older than the table now standing at it. The name is re-validated because
    the sweeps read it from ``user_metadata``, a schemaless JSONB blob, and it
    is interpolated into DDL, which takes no bind parameters.

    Returns which of ``skipped``/``invalid``/``adopted``/``dropped``/``failed``
    it established; a table already gone is ``dropped``. The sweeps clear the
    recorded name on that answer, and the name is the last durable pointer to
    the table, so a probe that raises is "failed", not "adopted": leaking is
    right for whether to DROP, but wrong for whether the question is settled.
    A session that arrives inside a transaction is "failed" too, since its
    isolation level is already fixed.
    """
    if out_table is None:
        return "skipped"
    if not _ANALYSIS_TABLE_NAME_RE.match(out_table):
        logger.warning("analysis.output_table_name_rejected", job_id=job_id)
        return "invalid"
    # A sweep reaping a job's record may only drop the table THAT job named.
    # "invalid" rather than "failed": a name that is not this job's can never become
    # this job's, so retrying would pin the row.
    if not analysis_output_table_belongs_to(out_table, owner_job_uuid):
        logger.warning("analysis.output_table_not_owned", job_id=job_id)
        return "invalid"
    out_ref = f'"{schema}"."{out_table}"'
    if session.in_transaction():
        # The isolation level below only applies to a new connection; an open
        # one would keep its own and only draw a warning.
        logger.warning("analysis.cleanup_session_in_transaction", job_id=job_id)
        return "failed"
    try:
        # Set on BEGIN, not inherited: under a REPEATABLE READ default the probe
        # after the lock wait would reuse the first probe's snapshot and miss a
        # registration that committed during the wait.
        await session.connection(
            execution_options={"isolation_level": "READ COMMITTED"}
        )
        # Unlocked first, so a live dataset's readers never queue behind this.
        if await _output_table_adopted(session, out_table):
            await session.rollback()
            return "adopted"
        # Schema and name as separate binds: the tenant hook routes a statement
        # by its schema-named binds, and the login role cannot see a tenant
        # schema.
        exists = await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c"
                " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = :schema AND c.relname = :table_name)"
            ).bindparams(schema=schema, table_name=out_table)
        )
        if not exists:
            await session.rollback()
            return "dropped"
        # A registration in flight holds a lock on the table from its first
        # read until it commits, so the second probe runs only once this lock
        # is held. A reader that keeps it longer fails this pass and leaves the
        # name for the next sweep.
        await bounded_row_lock(
            session,
            text(f"LOCK TABLE {out_ref} IN ACCESS EXCLUSIVE MODE"),
            message="The analysis output table is in use.",
            lock_timeout=CLEANUP_LOCK_TIMEOUT,
            reset=False,
        )
        adopted = await _output_table_adopted(session, out_table)
    except Exception:  # broad: prefer leak over loss
        logger.warning("analysis.adoption_probe_failed", job_id=job_id)
        await session.rollback()
        return "failed"
    if adopted:
        await session.rollback()
        return "adopted"
    try:
        await session.execute(text(f"DROP TABLE IF EXISTS {out_ref}"))
        await session.commit()
    except Exception:  # broad: best-effort cleanup of the orphan
        await session.rollback()
        return "failed"
    return "dropped"


async def _mark_job_failed(
    session: AsyncSession,
    *,
    job_id: str,
    attempt_id: uuid.UUID,
    exc: Exception,
    schema: str,
    out_table: str | None,
    operation: str,
    registered: bool = False,
) -> None:
    """Roll back, record the failure, and drop this job's own partial table.

    Fenced on the attempt token FIRST, mirroring ``_fail_cancelled_job``: a
    plain ORM write could overwrite a terminal state some other actor already
    set. Whether or not the fence holds, the table is dropped only when the
    adoption probe proves no dataset registered it.
    """
    await session.rollback()
    # Armed after that rollback: `SET LOCAL` dies with the transaction it ends.
    fenced = await write_job_failure_for_attempt(
        session,
        uuid.UUID(job_id),
        attempt_id,
        # Raw DB errors embed the generated SQL.
        reason=_user_error_message(exc, registered=registered),
        task_name="analysis_materialize",
    )
    # An expiry proves nothing about who owns the row, so the table is left for
    # the sweep rather than probed: leak over loss.
    if fenced is None:
        return
    if not fenced:
        logger.warning("analysis.failed_write_superseded", job_id=job_id)
    # Probed on both branches: a won fence says this attempt registered
    # nothing, not that nobody else did, and the committed table can be
    # registered by an operator before this attempt's own registration fails.
    await drop_unadopted_analysis_output(
        session,
        out_table=out_table,
        schema=schema,
        job_id=job_id,
        owner_job_uuid=uuid.UUID(job_id),
    )
    if fenced:
        ANALYSIS_JOBS.labels(operation=operation, status="failed").inc()


async def _list_carry_columns(
    session: AsyncSession, schema: str, table_name: str
) -> list[str]:
    """Attribute columns to carry into 1:1 op output (skip system/geom cols).

    Every name is carried — GDAL launders only case/`-`/`#`, so ingested
    tables legitimately hold columns like ``Área`` or ``2020_pop``. Rendering
    quotes via ``quote_ident_for_text``, so ``text()`` reads a Socrata-style
    ``:id`` or a ``%(name)s`` column as written.
    """
    rows = await session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :table_name "
            "AND column_name NOT IN ('gid', 'geom', 'geom_4326') "
            "ORDER BY ordinal_position"
        ).bindparams(schema=schema, table_name=table_name)
    )
    return [row[0] for row in rows]


def _wrap_not_empty(select_sql: str) -> str:
    """Exclude NULL/EMPTY-geometry rows inside the CTAS itself.

    ``_enforce_output_size`` probes ``pg_total_relation_size`` right after the
    CTAS, and the post-CTAS DELETE cannot shrink what it measures — dead tuples
    keep their pages until a rewrite — so rows the cleanup removes would count
    toward the output ceiling. ``OFFSET 0`` fences subquery pull-up so the
    geometry expression (``ST_Buffer`` at worst) is evaluated once per row
    rather than re-evaluated inside the outer WHERE.
    """
    return (
        f"SELECT * FROM ({select_sql} OFFSET 0) AS _rows"
        f" WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom)"
    )


def _build_materialize_select(
    src_ref: str,
    operation: str,
    *,
    distance_meters: float | None,
    mask: dict[str, Any] | None,
    by_field: str | None,
    carry_cols: list[str],
    mask_table_ref: str | None = None,
    join_table_ref: str | None = None,
    join_fields: list[str] | None = None,
    mask_carry_cols: list[str] | None = None,
) -> str:
    if operation == "intersect" and mask_table_ref is not None:
        # The only branch whose output rows are not 1:1 with
        # source rows, so it generates its own gid — ADD PRIMARY KEY (gid)
        # below would die on duplicates. Empty geometries filtered in-renderer.
        return render_intersect_pairs(
            src_ref,
            mask_table_ref,
            src_columns=[quote_ident_for_text(c) for c in carry_cols],
            mask_columns=[quote_ident_for_text(c) for c in (mask_carry_cols or [])],
        )
    if operation == "measure":
        # The preview's renderer, so a saved measurement equals the approved one.
        measure_cols, measure_join = render_measure_columns(src="_src")
        cols = "".join(f"_src.{quote_ident_for_text(c)}, " for c in carry_cols)
        return _wrap_not_empty(
            f"SELECT _src.gid, {cols}_src.geom_4326 AS geom,"
            f" {measure_cols}"
            f" FROM {src_ref} AS _src{measure_join}"
        )
    if operation == "spatial_join" and join_table_ref is not None:
        # The preview's laterals, so the saved dataset and the approved preview
        # agree row for row, including the tie-break, without which the CTAS
        # dies on ADD PRIMARY KEY below.
        join_cols, joins = render_spatial_join(
            join_table_ref, src="_src", join_fields=join_fields
        )
        cols = "".join(f"_src.{quote_ident_for_text(c)}, " for c in carry_cols)
        return _wrap_not_empty(
            f"SELECT _src.gid, {cols}_src.geom_4326 AS geom,"
            f" {join_cols}"
            f" FROM {src_ref} AS _src{joins}"
        )
    if operation == "dissolve":
        # ST_MakeValid: one invalid ring would abort the whole union.
        # ST_CollectionExtract: a union over mixed geometry types returns a
        # GEOMETRYCOLLECTION, which the MVT tile path can't render.
        union_expr = "ST_Multi(ST_CollectionExtract(ST_Union(ST_MakeValid(geom_4326))))"
        if by_field:
            col = quote_ident_for_text(by_field)
            return _wrap_not_empty(
                f"SELECT (row_number() OVER ())::integer AS gid, {col}, "
                f"COUNT(*)::integer AS source_count, "
                f"{union_expr} AS geom "
                f"FROM {src_ref} AS _src GROUP BY {col}"
            )
        return _wrap_not_empty(
            f"SELECT 1 AS gid, COUNT(*)::integer AS source_count, "
            f"{union_expr} AS geom FROM {src_ref} AS _src"
        )
    if operation == "select_by_location" and mask_table_ref is not None:
        # Whole source rows, filtered, so _wrap_not_empty applies to the source
        # geometry directly. A drawn mask needs no branch here.
        where = render_select_by_location_where(mask_table_ref, src="_src")
        cols = "".join(f"_src.{quote_ident_for_text(c)}, " for c in carry_cols)
        return _wrap_not_empty(
            f"SELECT _src.gid, {cols}_src.geom_4326 AS geom"
            f" FROM {src_ref} AS _src{where}"
        )
    if operation == "clip" and mask_table_ref is not None:
        # The preview's subdivided-mask join. The empty-result filter applies
        # here so _enforce_output_size doesn't measure bounding-box overlaps
        # that yield NULL.
        cte, lateral, where = render_clip_layer_join(mask_table_ref, src="_src")
        cols = "".join(f"_src.{quote_ident_for_text(c)}, " for c in carry_cols)
        return (
            f"{cte} SELECT _src.gid, {cols}_op.geom_out AS geom"
            f" FROM {src_ref} AS _src"
            f" CROSS JOIN LATERAL {lateral} AS _op"
            f"{where} AND {NOT_EMPTY_PREDICATE}"
        )
    expr, where = render_geometry_expr(
        operation,
        distance_meters=distance_meters,
        mask=mask,
    )
    cols = "".join(f"{quote_ident_for_text(c)}, " for c in carry_cols)
    return _wrap_not_empty(
        f"SELECT gid, {cols}{expr} AS geom FROM {src_ref} AS _src{where}"
    )


async def _materialize(
    *,
    job_id: str,
    dataset_id: str,
    user_id: str,
    operation: str,
    title: str,
    distance_meters: float | None = None,
    mask: dict[str, Any] | None = None,
    mask_dataset_id: str | None = None,
    by_field: str | None = None,
    join_dataset_id: str | None = None,
    join_fields: list[str] | None = None,
    source_filter: dict[str, Any] | None = None,
    mask_filter: dict[str, Any] | None = None,
    join_filter: dict[str, Any] | None = None,
) -> None:
    """Core materialize logic; separated from the task wrapper for tests."""
    from app.core.db import async_session
    from app.platform.extensions import get_processing_port
    from app.platform.jobs.models import IngestJob
    from app.processing.ingest.metadata import add_4326_column
    from app.processing.ingest.schemas import RegisterRequest
    from app.processing.ingest.service import (
        generate_table_name,
        register_existing_table,
    )

    async with async_session() as session:
        job = await session.get(IngestJob, uuid.UUID(job_id))
        if job is None:
            logger.warning("analysis.job_not_found", job_id=job_id)
            return
        # Fenced claim: pending -> running at most once per attempt token,
        # stamping the liveness signals the sweep and the lease need. Without
        # it a row another actor already made terminal is resurrected.
        attempt_id = job.attempt_id or await resolve_ingest_job_attempt(job.id, None)
        if attempt_id is None or not await ledger.claim(session, job.id, attempt_id):
            await session.rollback()
            logger.warning("analysis.attempt_not_claimed", job_id=job_id)
            return
        # No numeric progress: one CTAS has no intra-statement telemetry, and
        # a parked bar reads as "stuck".
        job.current_step = "analyzing"
        await session.commit()

        _schema = tenant_data_schema(
            current_tenant_var.get() if is_multi_tenant() else None
        )
        out_table: str | None = None
        # Only drop the output table on failure if THIS job created it: when
        # CREATE TABLE loses a race for the same generated name, an
        # unconditional cleanup would destroy the winner's table.
        out_table_created = False
        # Flipped once registration re-arms its own statement_timeout, so a
        # later failure quotes the budget that fired.
        registration_started = False
        # Created inside the try so the finally below always reaps it: a
        # heartbeat left running renews a lease for a job nobody is executing,
        # and the sweep can never fail a row with a fresh lease.
        heartbeat: asyncio.Task[None] | None = None
        try:
            # Renews on its own session, so it never contends with the work
            # below, and returns by itself once the row leaves 'running'.
            heartbeat = asyncio.create_task(
                maintain_ingest_job_heartbeat(job.id, attempt_id)
            )
            # Armed before the first probe: a source held by a replace or an
            # ALTER would otherwise park this job at its first read with the
            # heartbeat keeping the lease, and its slot, alive. It lasts until
            # the commit after ANALYZE, CTAS included.
            await session.execute(
                text(f"SET LOCAL statement_timeout = '{materialize_timeout()}'")
            )
            port = get_processing_port()
            Dataset = port.get_dataset_orm_class()
            result = await session.execute(
                select(Dataset).where(Dataset.id == uuid.UUID(dataset_id))
            )
            src = result.scalar_one_or_none()
            if src is None or not src.table_name:
                raise ValueError("Source dataset not found")
            if not _SAFE_TABLE.match(src.table_name):
                raise ValueError("Invalid source table name")
            if by_field is not None:
                if not _SAFE_IDENT.match(by_field):
                    raise ValueError("Invalid dissolve column name")
                await _reject_ungroupable_by_field(
                    session, _schema, src.table_name, by_field
                )
            src_ref = f'"{_schema}"."{src.table_name}"'

            # Layer-sourced clip mask: re-resolved at run time, same trust
            # model as the source dataset (access checked at enqueue).
            mask_table_ref: str | None = None
            mask_table_name: str | None = None
            if mask_dataset_id is not None:
                mask_table_ref, mask_table_name = await _resolve_layer_table_ref(
                    session,
                    Dataset,
                    mask_dataset_id,
                    _schema,
                    label="mask",
                    require_geometry="polygonal",
                )
            join_table_ref: str | None = None
            # The plain name is kept for the live-column recheck, which
            # information_schema takes rather than a quoted ref.
            join_table_name: str | None = None
            if join_dataset_id is not None:
                join_table_ref, join_table_name = await _resolve_layer_table_ref(
                    session,
                    Dataset,
                    join_dataset_id,
                    _schema,
                    label="join",
                    require_geometry="any",
                )
            (
                src_ref,
                mask_table_ref,
                join_table_ref,
                filter_binds,
            ) = await narrow_analysis_inputs(
                session,
                _schema,
                source=(src_ref, src.table_name, bool(src.geometry_type)),
                mask=(mask_table_ref, mask_table_name),
                join=(join_table_ref, join_table_name),
                filters=(source_filter, mask_filter, join_filter),
            )

            await _recheck_size_caps(
                session,
                operation=operation,
                src_ref=src_ref,
                mask_table_ref=mask_table_ref,
                binds=filter_binds,
            )

            _base_table, collision_warning = await generate_table_name(title, session)
            # `generate_table_name` chooses the readable half; the `_N` walk
            # that matters for the relation is the scoped one here.
            out_table = await resolve_analysis_output_table(
                session,
                base=_base_table,
                job_uuid=uuid.UUID(job_id),
                attempt_uuid=attempt_id,
                schema=_schema,
            )
            # Recorded on the durable row in the transaction that creates the
            # table (the commit after ANALYZE), as a list each attempt appends
            # to; retry preserves `user_metadata`.
            job.user_metadata = append_analysis_output_record(
                job.user_metadata, out_table
            )
            if collision_warning:
                # The job-status endpoint surfaces
                # user_metadata['collision_warning'] as warning_message.
                job.user_metadata = {
                    **(job.user_metadata or {}),
                    "collision_warning": collision_warning,
                }
            # INVARIANT: every statement from the assignments above to the
            # commit after ANALYZE stays text(). One ORM select() would autoflush
            # the dirty job row, taking its lock across the whole CTAS.
            out_ref = f'"{_schema}"."{out_table}"'

            carry_cols, mask_carry_cols = await _resolve_and_validate_columns(
                session,
                schema=_schema,
                operation=operation,
                src_table_name=src.table_name,
                mask_table_name=mask_table_name,
                join_table_name=join_table_name,
                join_fields=join_fields,
            )
            select_sql = _build_materialize_select(
                src_ref,
                operation,
                distance_meters=distance_meters,
                mask=mask,
                by_field=by_field,
                carry_cols=carry_cols,
                mask_table_ref=mask_table_ref,
                join_table_ref=join_table_ref,
                join_fields=join_fields,
                mask_carry_cols=mask_carry_cols,
            )
            await _apply_materialize_work_mem(session)
            if operation == "dissolve":
                # Hash aggregation holds every group's union state in memory
                # and can OOM-kill the shared db container; sorted aggregation
                # holds one group at a time.
                await session.execute(text("SET LOCAL enable_hashagg = off"))
            await session.execute(
                text(f"CREATE TABLE {out_ref} AS {select_sql}").bindparams(
                    *binds_referenced_by(select_sql, filter_binds)
                )
            )
            out_table_created = True
            # Early exit only — a table already over the ceiling must not hold
            # the single worker slot through the rewrite phases. The
            # authoritative check runs after add_4326_column below.
            await _enforce_output_size(session, _schema, out_table, operation=operation)
            # _wrap_not_empty already excludes these inside the CTAS; this
            # DELETE is the backstop for a query shape that misses it.
            await session.execute(
                text(f"DELETE FROM {out_ref} WHERE geom IS NULL OR ST_IsEmpty(geom)")
            )
            has_features = await session.scalar(
                text(f"SELECT EXISTS (SELECT 1 FROM {out_ref})")
            )
            if not has_features:
                # e.g. a clip matching nothing, or dissolving an empty dataset
                # (whose no-GROUP-BY aggregate yields one NULL-geometry row).
                raise ValueError("Analysis produced no features to save")
            # CTAS yields an untyped geometry column (typmod srid=0), which
            # metadata extraction reports as SRID 0 — stamp the 4326 typmod.
            await session.execute(
                text(
                    f"ALTER TABLE {out_ref} ALTER COLUMN geom "
                    f"TYPE geometry(Geometry, 4326) USING ST_SetSRID(geom, 4326)"
                )
            )
            await session.execute(text(f"ALTER TABLE {out_ref} ADD PRIMARY KEY (gid)"))
            await add_4326_column(session, out_table, 4326, schema=_schema)
            # The 4326 rewrite roughly doubles the geometry payload and adds the
            # GIST index, so the post-CTAS probe undercounts the final footprint.
            await _enforce_output_size(session, _schema, out_table, operation=operation)
            # The table becomes visible to autovacuum only at the commit below,
            # and the first tile queries land before its pass with no `&&`
            # selectivity for the GIST index.
            await session.execute(text(f"ANALYZE {out_ref}"))
            job.current_step = "registering"
            await session.commit()
            registration_started = True

            # The commit above ended the SET LOCAL. Set here rather than inside
            # register_existing_table, which the upload path shares.
            await session.execute(
                text(f"SET LOCAL statement_timeout = '{registration_timeout()}'")
            )
            # Identity is a structural Protocol; registration only reads .id.
            requester = SimpleNamespace(id=uuid.UUID(user_id))
            dataset = await register_existing_table(
                session,
                RegisterRequest(
                    table_name=out_table, title=title, visibility="private"
                ),
                requester,
                # The CTAS created this table, so it is GeoLens's to drop when
                # the dataset is deleted; otherwise the detach that protects an
                # operator-registered table leaks one per delete.
                managed=True,
            )
            # Before the completing commit, so a registered output is never
            # visible without its lineage.
            await apply_analysis_provenance(
                session,
                new_record_id=dataset.record_id,
                source_dataset_id=dataset_id,
                user_id=user_id,
                operation=operation,
                source_filter=source_filter,
                params={
                    "distance_meters": distance_meters,
                    "by_field": by_field,
                    # The drawn geometry is excluded from provenance, so this is
                    # the only trace an area shaped the output.
                    "mask_source": (
                        ("layer" if mask_dataset_id else "drawn")
                        if operation in _DRAWN_MASK_OPERATIONS
                        else None
                    ),
                    "mask_dataset_id": mask_dataset_id,
                    "join_dataset_id": join_dataset_id,
                    "join_fields": join_fields or None,
                    "mask_filter": mask_filter,
                    "join_filter": join_filter,
                },
            )
            await _complete_job_for_attempt(
                session,
                job_id=job_id,
                attempt_id=attempt_id,
                dataset_id=dataset.id,
                schema=_schema,
                out_table=out_table,
                operation=operation,
            )
        except asyncio.CancelledError:
            # A graceful shutdown cancels this task and `except Exception`
            # cannot catch it, so without this branch the row strands in
            # 'running'. Shielded, so the cleanup is not cancelled too.
            try:
                await asyncio.shield(
                    asyncio.wait_for(
                        _fail_cancelled_job(
                            session,
                            job_id=job_id,
                            attempt_id=attempt_id,
                            schema=_schema,
                            out_table=out_table if out_table_created else None,
                            operation=operation,
                        ),
                        timeout=CANCEL_CLEANUP_SECONDS,
                    )
                )
            except BaseException:  # broad: cleanup only; raise below keeps the abort
                logger.warning("analysis.cancel_cleanup_failed", job_id=job_id)
            raise
        except Exception as exc:  # broad: must mark job failed, not raise to the queue
            logger.warning(
                "analysis.materialize_failed",
                job_id=job_id,
                error=str(exc),
                exc_info=True,
            )
            await _mark_job_failed(
                session,
                job_id=job_id,
                attempt_id=attempt_id,
                exc=exc,
                schema=_schema,
                out_table=out_table if out_table_created else None,
                operation=operation,
                # True only once the CTAS transaction has committed, which is
                # exactly when the registration budget is the one in force.
                registered=registration_started,
            )
        finally:
            # Stop (cancel + await, the ingest convention) so the task neither
            # outlives the work by a heartbeat interval nor leaks a pending
            # task through worker shutdown.
            await stop_ingest_job_heartbeat(heartbeat)


@task_app.task(
    queue="ingest", retry=0, aliases=["app.analysis.tasks.materialize_analysis"]
)
@tenant_task
async def materialize_analysis(
    job_id: str,
    dataset_id: str,
    user_id: str,
    operation: str,
    title: str,
    distance_meters: float | None = None,
    mask: dict[str, Any] | None = None,
    mask_dataset_id: str | None = None,
    by_field: str | None = None,
    join_dataset_id: str | None = None,
    join_fields: list[str] | None = None,
    source_filter: dict[str, Any] | None = None,
    mask_filter: dict[str, Any] | None = None,
    join_filter: dict[str, Any] | None = None,
) -> None:
    """Procrastinate entry point for async analysis materialization."""
    await _materialize(
        job_id=job_id,
        dataset_id=dataset_id,
        user_id=user_id,
        operation=operation,
        title=title,
        distance_meters=distance_meters,
        mask=mask,
        mask_dataset_id=mask_dataset_id,
        by_field=by_field,
        join_dataset_id=join_dataset_id,
        join_fields=join_fields,
        source_filter=source_filter,
        mask_filter=mask_filter,
        join_filter=join_filter,
    )
