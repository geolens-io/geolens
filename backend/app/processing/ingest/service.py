"""Ingestion orchestration service.

Handles file saving, validation, table name generation, job creation,
and table registration for existing PostGIS tables.
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

import structlog
from fastapi import HTTPException, UploadFile, status
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.async_io import run_in_thread_draining
from app.core.identity import Identity
from app.core.config import settings
from app.core.upload_errors import CodedRefusal
from app.core.failure_reason import is_composed_exception, redact_failure_reason
from app.core.pointcloud import POINTCLOUD_FILE_TYPE
from app.core.tiles3d import TILESET_FILE_TYPE
from app.core.service_tokens import (
    ServiceCredential,
    header_token_rejection_reason,
    requires_header_token_policy,
)
from app.core.db.tenant_session import defer_async_with_tenant
from app.platform.request_credential import refuse_publish_key
from app.platform.dataset_origin import KEEP, SourceBinding, restamp
from app.platform.extensions import get_processing_port
from app.core.db.feature_ids import (
    FEATURE_IDS_REPEAT,
    TABLE_RELKINDS,
    VIEW_RELKIND_NAMES,
)
from app.processing.ingest.gid_uniqueness import feature_id_issue
from app.processing.ingest.metadata import (
    GID_UNUSABLE_SQL,
    add_4326_column,
    add_gid_column,
    linearize_existing_4326,
    extract_metadata,
    get_declared_srid,
    get_sample_values,
    get_table_srid,
    grant_reader_access,
    probe_gid,
    relation_column_names,
)
from app.processing.ingest.schemas import (
    ALREADY_REGISTERED_CODE,
    ANALYSIS_OUTPUT_TABLE_CODE,
    INVALID_TABLE_NAME_CODE,
    MISNAMED_GEOMETRY_CODE,
    MISSING_TABLE_CODE,
    PREVIOUS_VERSION_TABLE_CODE,
    REGISTER_STEP_FAILED_CODE,
    REPEATED_GID_CODE,
    RETIRED_TABLE_NAME_CODE,
    STAGING_TABLE_CODE,
    RegistrationRefusal,
    UNDECLARED_SRID_CODE,
    UNPOPULATED_MATVIEW_CODE,
    UNUSABLE_GID_CODE,
    VIEW_GID_UNUSABLE_CODE,
    VIEW_GEOM_4326_MISSING_CODE,
    VIEW_GID_MISSING_CODE,
    VIEW_SRID_UNDECLARED_CODE,
    DiscoveredTable,
    RegisterRequest,
    VrtCreateRequest,
)
from app.platform.jobs.defer_guard import (
    defer_with_orphan_guard,
    make_ingest_job_failed_rollback,
)
from app.platform.jobs.heartbeat import (
    ATTEMPT_STAGING_NAME_PATTERN,
    PREVIOUS_VERSION_NAME_PATTERN,
    RECORDED_ANALYSIS_OUTPUT_BINDS,
    RECORDED_ANALYSIS_OUTPUT_SQL,
    is_attempt_scoped_staging_table,
    is_previous_version_table,
    recorded_analysis_output,
)
from app.platform.jobs import ledger
from app.platform.jobs.models import (
    COMMIT_ATTEMPTED_METADATA_KEY,
    PUBLISHED_FOR_METADATA_KEY,
    DATABASE_SOURCE_METADATA_KEY,
    MANIFEST_VERSION_METADATA_KEY,
    IngestJob,
    commit_attempted_marker,
)
from app.platform.storage.titiler_url import resolve_current_storage_key
from app.platform.upload_filenames import safe_upload_basename

logger = structlog.get_logger(__name__)

# SpooledTemporaryFile buffers this many bytes in memory before spilling to
# disk, so large uploads don't consume hundreds of MB of heap per request.
_UPLOAD_SPOOL_MAX_BYTES: int = 16 * 1024 * 1024  # 16 MiB

# Lives here, not router.py, so CatalogPort (platform layer) can
# read it without importing the API edge (which registers routes on import).
PART_SIZE = 10 * 1024 * 1024  # 10MB per part

UNDECLARED_SRID_REASON = (
    "PostGIS reports no SRID for its geom column, so GeoLens cannot tell where "
    "its coordinates are. Give the column an SRID, for example with "
    "UpdateGeometrySRID on a plain geometry column, then register the table."
)

UNUSABLE_GID_REASON = (
    "GeoLens identifies features by a column named gid: an integer that is NOT "
    "NULL and unique, such as a primary key, in a table no other table "
    "inherits from. This table does not meet that. Add or fix the gid "
    "column, or rename one GeoLens can't use so it can add its own, then "
    "register the table."
)


# Registration can add a column to a table only; these say what the view,
# materialized view or foreign table must select instead. ``{kind}`` names it.
VIEW_GEOM_4326_REASON = (
    "GeoLens draws maps from a geom_4326 column and can add one only to a "
    "table. Have the {kind} select a geom_4326 column of linear 2D geometry in "
    "EPSG:4326, such as ST_Force2D(ST_Transform(ST_CurveToLine(geom), 4326)) "
    "AS geom_4326, then register it."
)

VIEW_SRID_REASON = (
    "PostGIS reports no SRID for its geom column, so GeoLens cannot tell where "
    "its coordinates are. Have the {kind} cast the column to a typed geometry, "
    "such as geom::geometry(Point, 4326), then register it."
)

VIEW_GID_UNUSABLE_REASON = (
    "GeoLens identifies features by a column named gid, which must be an "
    "integer. Have the {kind} select an integer gid that names one row each "
    "and does not change, such as the key of its base table, then register it."
)

VIEW_GID_REASON = (
    "GeoLens identifies features by a column named gid and can add one only to "
    "a table. Have the {kind} select an integer gid that names one row each "
    "and does not change, such as the key of its base table, then register it."
)

UNPOPULATED_MATVIEW_REASON = (
    "It is a materialized view that has not been populated, so it has no rows "
    "to read. Run REFRESH MATERIALIZED VIEW on it, then register it."
)


REPEATED_GID_REASON = (
    "Some of its rows share a gid or have none, and GeoLens identifies "
    "features by gid, so it would serve one feature in place of another. Give "
    "every row a gid of its own that does not change, such as the key of its "
    "base table or another persistent integer, then register it."
)


async def _await_provider_call_draining(awaitable: Any) -> Any:
    """Await provider I/O without abandoning its background SDK thread."""
    provider_task = asyncio.ensure_future(awaitable)
    cancelled: asyncio.CancelledError | None = None
    while not provider_task.done():
        try:
            # asyncio.wait doesn't propagate our cancellation into provider_task.
            await asyncio.wait({provider_task})
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc

    if cancelled is not None:
        if not provider_task.cancelled():
            provider_task.exception()  # retrieve provider failures before cancelling
        raise cancelled
    return provider_task.result()


async def discover_unregistered_tables(
    session: AsyncSession, limit: int = 1000
) -> list[DiscoveredTable]:
    """Find tables in the data schema not yet registered in catalog.datasets.

    Excludes staging tables, old tables, analysis outputs and
    spatial_ref_sys. Bounded by ``limit``. In multi_tenant, searches the
    per-tenant ``data_t_{tid}`` schema so cross-tenant tables are never
    returned.
    """
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var
    from app.core.tenancy import is_multi_tenant

    tid = current_tenant_var.get()
    schema = tenant_data_schema(tid)

    # In multi_tenant, bind the LEFT JOIN exclusion to the active tenant so a
    # table registered by tenant A doesn't suppress discovery for tenant B
    # sharing the same table_name. In single_tenant, tid is None and the
    # filter must not apply (catalog.datasets may lack a tenant_id column).
    if is_multi_tenant() and tid is not None:
        tenant_join_clause = "AND d.tenant_id = :tenant_id"
        retired_scope = "AND (rt.tenant_id IS NULL OR rt.tenant_id = :tenant_id)"
        bind_params = dict(schema=schema, limit=limit, tenant_id=tid)
    else:
        tenant_join_clause = ""
        retired_scope = "AND rt.tenant_id IS NULL"
        bind_params = dict(schema=schema, limit=limit)
    bind_params["attempt_staging_pattern"] = ATTEMPT_STAGING_NAME_PATTERN
    bind_params["previous_version_pattern"] = PREVIOUS_VERSION_NAME_PATTERN
    bind_params.update(RECORDED_ANALYSIS_OUTPUT_BINDS)

    result = await session.execute(
        text(
            f"""
            SELECT
                c.relname AS table_name,
                CASE c.relkind
                    WHEN 'v' THEN 'view'
                    WHEN 'm' THEN 'materialized_view'
                    WHEN 'f' THEN 'foreign_table'
                    ELSE 'table'
                END AS kind,
                gc.type AS geometry_type,
                gc.srid,
                c.relispopulated AS populated,
                EXISTS (
                    SELECT 1 FROM catalog.retired_table_names rt
                    WHERE rt.table_name = c.relname {retired_scope}
                ) AS retired,
                (
                    ag.attnum IS NULL
                    AND EXISTS (
                        SELECT 1 FROM geometry_columns gx
                        WHERE gx.f_table_schema = :schema
                            AND gx.f_table_name = c.relname
                    )
                ) AS geometry_misnamed,
                a.attnum IS NOT NULL AS has_gid,
                ag.attnum IS NOT NULL AS has_geom,
                a4.attnum IS NOT NULL AS has_geom_4326,
                CASE WHEN c.relkind <> 'v' AND c.reltuples >= 0
                    THEN c.reltuples::bigint END AS estimated_rows,
                {GID_UNUSABLE_SQL} AS gid_unusable
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN catalog.datasets d ON d.table_name = c.relname
                {tenant_join_clause}
            LEFT JOIN geometry_columns gc
                ON gc.f_table_schema = :schema
                AND gc.f_table_name = c.relname
                AND gc.f_geometry_column = 'geom'
            LEFT JOIN pg_catalog.pg_attribute a
                ON a.attrelid = c.oid
                AND a.attname = 'gid'
                AND NOT a.attisdropped
            LEFT JOIN pg_catalog.pg_attribute ag
                ON ag.attrelid = c.oid
                AND ag.attname = 'geom'
                AND NOT ag.attisdropped
            LEFT JOIN pg_catalog.pg_attribute a4
                ON a4.attrelid = c.oid
                AND a4.attname = 'geom_4326'
                AND NOT a4.attisdropped
            WHERE n.nspname = :schema
                -- information_schema.tables omits materialized views; its
                -- privilege test is the one registration applies.
                AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                AND (pg_has_role(c.relowner, 'USAGE')
                    OR has_table_privilege(c.oid,
                        'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                    OR has_any_column_privilege(c.oid,
                        'SELECT, INSERT, UPDATE, REFERENCES'))
                AND d.table_name IS NULL
                AND c.relname NOT LIKE '%\\_staging' ESCAPE '\\'
                AND c.relname NOT LIKE '%\\_old' ESCAPE '\\'
                -- The two patterns above are the swap's names.
                -- `attempt_scoped_staging_table` produces
                -- `<base>_staging_<32 hex>`, which ends in neither, so a
                -- staging table leaked by a worker that died mid-import would
                -- be listed here and permanently registerable. Same expression
                -- the registration refusal uses.
                AND c.relname !~ :attempt_staging_pattern
                AND c.relname !~ :previous_version_pattern
                AND NOT {RECORDED_ANALYSIS_OUTPUT_SQL}
                AND c.relname != 'spatial_ref_sys'
            ORDER BY c.relname
            LIMIT :limit
            """
        ).bindparams(**bind_params)
    )
    return [
        DiscoveredTable(
            table_name=row["table_name"],
            kind=row["kind"],
            geometry_type=row["geometry_type"],
            srid=row["srid"],
            estimated_rows=row["estimated_rows"],
            refusal_reason=_discovery_refusal(row),
        )
        for row in result.mappings().all()
    ]


def _discovery_refusal(row: Any) -> str | None:
    """The code registration would refuse a discovered table with, if any."""
    is_table = row["kind"] == "table"
    if row["kind"] == "materialized_view" and not row["populated"]:
        return UNPOPULATED_MATVIEW_CODE
    if row["retired"]:
        return RETIRED_TABLE_NAME_CODE
    if row["geometry_misnamed"]:
        return MISNAMED_GEOMETRY_CODE
    if row["srid"] == 0:
        return UNDECLARED_SRID_CODE if is_table else VIEW_SRID_UNDECLARED_CODE
    if not is_table:
        # Only a table can be given either column.
        if row["has_geom"] and not row["has_geom_4326"]:
            return VIEW_GEOM_4326_MISSING_CODE
        if not row["has_gid"]:
            return VIEW_GID_MISSING_CODE
    if row["gid_unusable"]:
        return UNUSABLE_GID_CODE if is_table else VIEW_GID_UNUSABLE_CODE
    return None


async def get_job_or_404(
    db: AsyncSession, job_id: uuid.UUID, user: Identity
) -> IngestJob:
    """Load an IngestJob, checking existence and ownership/admin role.

    Raises:
        HTTPException 404: Job not found.
        HTTPException 403: User is not the job creator and is not an admin, or
            the request uses a publish key and the job isn't its owner's.
    """
    result = await db.execute(select(IngestJob).where(IngestJob.id == job_id))
    job = result.scalar_one_or_none()

    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found",
        )

    if job.created_by != user.id:
        refuse_publish_key(db, "A publish key can use only its owner's jobs")
        port = get_processing_port()
        user_roles = await port.get_user_roles(db, user)
        if "admin" not in user_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to access this job",
            )

    return job


async def admit_import_commit(
    db: AsyncSession,
    job: IngestJob,
    attempt_id: uuid.UUID | None,
    file_path: str | None,
    commit_metadata: dict,
    publisher: uuid.UUID,
) -> None:
    """Commit an import commit's metadata onto its job, or raise 400 when another writer took it.

    ``file_path`` is the path the caller read, and sized any quota check
    from, before this lock. ``publisher`` is the committing account, which
    the dataset will belong to.

    The row lock orders concurrent commits of one upload, and the dispatch
    marker rides this commit, so a later one finds the job taken. It also
    refuses when a cancel or retry moved the status or attempt, and when the
    job has no file_path and no source_url yet, leaving it committable.
    """
    await db.refresh(job, with_for_update=True)
    if (
        job.status != "pending"
        or job.attempt_id != attempt_id
        or (job.user_metadata or {}).get(COMMIT_ATTEMPTED_METADATA_KEY)
    ):
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job already processed",
        )
    # A presigned upload has no file_path until its completion call. Marking
    # it committed now would leave nothing to dispatch and refuse every later
    # commit, and completion takes this same row lock to bind the path. A
    # path bound after the caller's read was never sized against the quota;
    # a retry reads and sizes it.
    if job.file_path != file_path or (not job.file_path and not job.source_url):
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job has no file_path and no source_url — complete the upload before committing",
        )
    # Service jobs already carry service_type and layer_id from preview.
    job.user_metadata = {
        **(job.user_metadata or {}),
        **commit_metadata,
        **commit_attempted_marker(),
        PUBLISHED_FOR_METADATA_KEY: str(publisher),
    }
    await db.commit()


async def record_preview_layers(
    db: AsyncSession, job_id: uuid.UUID, layers: list
) -> None:
    """Merge a preview's layer list into a pending upload's metadata, and commit.

    A merge into the row, not a write of the copy the preview read: a commit
    may have written its own metadata and dispatch marker since.
    """
    from sqlalchemy import bindparam, func, update
    from sqlalchemy.dialects.postgresql import JSONB

    await db.execute(
        update(IngestJob)
        .where(IngestJob.id == job_id, IngestJob.status == "pending")
        .values(
            user_metadata=func.coalesce(
                IngestJob.user_metadata, text("'{}'::jsonb")
            ).op("||")(
                bindparam("preview_layers", value={"all_layers": layers}, type_=JSONB)
            )
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def save_upload_file(
    file: UploadFile,
    job_id: str,
    max_size_bytes: int | None = None,
) -> Path | str:
    """Save an uploaded file to staging (local) or S3. Returns a Path or S3 key.

    In S3 mode with ``max_size_bytes`` set, streams chunks into a
    ``tempfile.SpooledTemporaryFile`` (spills to disk past
    ``_UPLOAD_SPOOL_MAX_BYTES``) and raises ``HTTPException(413)`` mid-stream
    once the cumulative size exceeds the limit — the presigned path instead
    checks ``file_size`` declaratively at request time and uses 422. Without
    ``max_size_bytes``, ``file.file`` streams directly to S3.

    In local mode, reads 64 KiB chunks and writes each through a drained
    worker thread; a partial file is removed on any failure.

    Callers MUST validate ``file.filename`` is non-empty before calling, so
    the error surfaces as the route handler's HTTP 400, not a TypeError.
    """
    if not file.filename:
        raise ValueError("Upload missing filename")

    if settings.storage_provider == "s3":
        from app.platform.storage import get_storage

        storage = get_storage()
        safe_name = safe_upload_basename(file.filename)  # strip path traversal
        s3_key = f"staging/{job_id}/{safe_name}"
        physical_s3_key = resolve_current_storage_key(s3_key)
        put_started = False
        try:
            if max_size_bytes is not None:
                # The per-chunk 413 check fires before the chunk is written, so
                # over-limit uploads are rejected mid-stream. The provider call
                # is drained before the spool closes, so a cancellation can't
                # make an SDK thread read a closed temporary file.
                total = 0
                spooled = tempfile.SpooledTemporaryFile(
                    max_size=_UPLOAD_SPOOL_MAX_BYTES
                )
                try:
                    while chunk := await file.read(65536):
                        total += len(chunk)
                        if total > max_size_bytes:
                            limit_mb = round(max_size_bytes / (1024 * 1024), 1)
                            raise HTTPException(
                                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                                detail={
                                    # Aborted mid-stream, so there's no true
                                    # size to report: a distinct code from
                                    # file_size_exceeded, whose key needs one.
                                    "code": "file_size_limit_exceeded",
                                    "message": (
                                        f"File size exceeds maximum allowed "
                                        f"({limit_mb} MB)."
                                    ),
                                    "limit_mb": limit_mb,
                                },
                            )
                        spooled.write(chunk)
                    spooled.seek(0)
                    put_started = True
                    await _await_provider_call_draining(
                        storage.put(physical_s3_key, spooled)
                    )
                finally:
                    spooled.close()
            else:
                put_started = True
                await _await_provider_call_draining(
                    storage.put(physical_s3_key, file.file)
                )
        except BaseException:
            if put_started:
                # A drained PUT may have completed just as the request was
                # cancelled; remove that now-ownerless object.
                try:
                    await _await_provider_call_draining(storage.delete(physical_s3_key))
                except BaseException:
                    pass
            raise
        return s3_key

    staging_dir = Path(settings.upload_staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    safe_name = safe_upload_basename(file.filename)  # strip path traversal
    dest = staging_dir / f"{job_id}_{safe_name}"

    total = 0
    # No cancellation point between acquiring the descriptor and assigning it
    # to ``f``, or a cancelled executor future could leave it unreachable.
    f = open(dest, "wb")
    try:
        try:
            while chunk := await file.read(65536):
                if max_size_bytes is not None:
                    total += len(chunk)
                    if total > max_size_bytes:
                        limit_mb = round(max_size_bytes / (1024 * 1024), 1)
                        raise HTTPException(
                            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                            detail={
                                "code": "file_size_limit_exceeded",
                                "message": (
                                    f"File size exceeds maximum allowed "
                                    f"({limit_mb} MB)."
                                ),
                                "limit_mb": limit_mb,
                            },
                        )
                # Drain the write before closing/unlinking, since a cancelled
                # request doesn't stop the worker thread.
                await run_in_thread_draining(f.write, chunk)
        finally:
            await run_in_thread_draining(f.close)
    except BaseException:
        # Covers cancellation/disconnect and I/O failures; the inner finally
        # has already drained and closed the descriptor.
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise

    return dest


async def _cleanup_saved_upload(
    saved_path: Path | str,
    job_id: str,
) -> None:
    """Delete a saved upload regardless of storage backend.

    Rolls back a failed upload so it doesn't orphan a file. Never raises —
    S3 failures are logged instead.
    """
    if isinstance(saved_path, Path):
        # codeql[py/path-injection] the Path branch only ever receives a staging-rooted path (save_upload_file, or job.file_path the server itself wrote). The URL-import flow reaches this helper with an S3 KEY STRING and so takes the branch below — it is that call which makes the taint visible here.
        saved_path.unlink(missing_ok=True)
        return
    from app.platform.storage import get_storage

    try:
        physical_saved_path = resolve_current_storage_key(saved_path)
        await _await_provider_call_draining(get_storage().delete(physical_saved_path))
    except (
        BaseException
    ):  # broad: cleanup is best-effort and must drain through request cancellation
        logger.warning(
            "S3 cleanup failed during validation error — file may be orphaned",
            s3_key=str(saved_path),
            job_id=job_id,
        )


async def _download_to_file_draining(storage: Any, key: str, dest: Path) -> None:
    """Download to ``dest`` without abandoning provider work on cancellation.

    Cancelling the wrapping coroutine doesn't stop a storage SDK's own
    thread, so this drains it before cleanup can safely unlink ``dest``.
    """
    await _await_provider_call_draining(storage.get_to_file(key, dest))


async def resolve_file_path(file_path: str, job_id: str | None = None) -> str:
    """Resolve a file path that may be an S3 key to a local file path.

    If the file exists locally, returns as-is. If not (presigned S3 upload),
    downloads from S3 to a local temp path and returns that path. The S3
    download retries up to 2 times on transient network failures with linear
    backoff so a single S3 blip mid-ingest doesn't force the user to reupload.
    """
    from app.core.tenancy import is_multi_tenant

    candidate = Path(file_path)
    if candidate.exists() and (candidate.is_absolute() or not is_multi_tenant()):
        return file_path

    # File was uploaded directly to S3 via presigned URL
    import asyncio

    from app.platform.storage import get_storage

    storage = get_storage()
    # Manifest storage sources are operator-owned physical keys, consumed as
    # declared. Only GeoLens `staging/` keys are logical identifiers that
    # cross the tenant resolver.
    physical_file_path = (
        resolve_current_storage_key(file_path)
        if file_path.startswith("staging/")
        else file_path
    )
    # A unique path per caller: a preview may overlap a worker or another
    # preview for the same job, and a shared path let one caller's finally
    # block unlink a file another GDAL process was using.
    safe_name = Path(file_path).name
    prefix = f"{job_id}_" if job_id else "download_"
    fd, unique_path = tempfile.mkstemp(
        prefix=prefix,
        suffix=f"_{safe_name}",
        dir=settings.upload_staging_dir,
    )
    os.close(fd)
    local_path = Path(unique_path)

    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            await _download_to_file_draining(storage, physical_file_path, local_path)
            return str(local_path)
        except (OSError, asyncio.TimeoutError, ConnectionError) as exc:
            # OSError is the transient bucket; permanent errors (NoSuchKey,
            # AccessDenied) surface as ClientError instead and aren't retried.
            last_exc = exc
            local_path.unlink(missing_ok=True)
            if attempt < 2:
                await asyncio.sleep(2**attempt)  # 1s, 2s
                # Some storage clients require the destination to exist.
                local_path.touch(mode=0o600, exist_ok=False)
                continue
            raise
        except (
            Exception
        ):  # broad: permanent storage providers expose backend-specific exception types
            # Not retried, but the partial file must not accumulate in staging.
            local_path.unlink(missing_ok=True)
            raise
        except BaseException:
            # Cancellation is delivered only after the provider download has
            # drained, so unlink cannot race a still-running SDK thread.
            local_path.unlink(missing_ok=True)
            raise
    if last_exc is not None:  # pragma: no cover - unreachable, satisfies type checker
        raise last_exc
    return str(local_path)


def validate_file_extension(
    filename: str, allowed_list: list[str] | None = None
) -> None:
    """Validate that the filename has an allowed extension.

    Raises ValueError otherwise. Falls back to settings.allowed_extensions_list
    when allowed_list is not given.
    """
    exts = (
        allowed_list if allowed_list is not None else settings.allowed_extensions_list
    )
    suffix = Path(filename).suffix.lower()
    if suffix not in exts:
        raise CodedRefusal(
            f"File extension {suffix!r} not allowed. Allowed: {exts}",
            code="disallowed_extension",
            values={"extension": suffix, "allowed": ", ".join(exts)},
        )


# PostgreSQL truncates any identifier past NAMEDATALEN-1 = 63 bytes, silently
# and with only a NOTICE. Slugs are ASCII-transliterated, so bytes == chars.
_MAX_IDENTIFIER_CHARS = 63

# The collision walk refuses past this rather than emit a name Postgres would
# truncate: a truncated `{base}_100` would address the same relation as
# `{base}_10` while the catalog keeps both untruncated strings, putting two
# logical names on one table. `_with_collision_suffix` keeps every candidate
# inside the limit, and this bound keeps the tag short enough that
# `_COLLISION_PROBE_CHARS` stays a prefix of all of them.
_MAX_COLLISION_SUFFIX = 9999
_COLLISION_PROBE_CHARS = _MAX_IDENTIFIER_CHARS - len(f"_{_MAX_COLLISION_SUFFIX}")


def _with_collision_suffix(base: str, suffix: int) -> str:
    """``base`` plus ``_N``, trimming the base so the whole name fits in 63."""
    tag = f"_{suffix}"
    return f"{base[: _MAX_IDENTIFIER_CHARS - len(tag)]}{tag}"


def _retired_tenant_scope(RetiredORM: Any, tenant_id: str | uuid.UUID | None) -> Any:
    """Which retired names bind for ``tenant_id``: its own, plus the NULL ones.

    ``current_tenant_var`` carries the id as a string against a
    ``UUID(as_uuid=True)`` column; coercion is explicit because a silent
    mismatch reads as "no name is retired" and hands one straight back.
    """
    scope = RetiredORM.tenant_id.is_(None)
    if tenant_id is not None:
        as_uuid = (
            tenant_id if isinstance(tenant_id, uuid.UUID) else uuid.UUID(str(tenant_id))
        )
        scope = or_(scope, RetiredORM.tenant_id == as_uuid)
    return scope


async def generate_table_name(
    name: str, session: AsyncSession
) -> tuple[str, str | None]:
    """Generate a human-readable PostGIS table name from a dataset name.

    Returns ``(table_name, collision_warning)``; the warning is None unless a
    ``_N`` suffix was applied. Lowercased, ASCII-transliterated, truncated to
    60 chars (PG limit is 63), digit-leading names get an underscore prefix.
    Collision handling trims the base further as the suffix grows, and
    raises ValueError once _MAX_COLLISION_SUFFIX is exhausted rather than
    return a name Postgres would silently truncate onto another relation.
    """
    from slugify import slugify as _slugify

    slug = _slugify(name, separator="_", max_length=60, lowercase=True)

    if not slug:
        slug = "dataset"

    if slug[0].isdigit():
        slug = f"_{slug}"
        slug = slug[:60]

    DatasetORM = get_processing_port().get_dataset_orm_class()

    base_slug = slug
    collision_warning: str | None = None
    # Probe on the base trimmed to _COLLISION_PROBE_CHARS, not the full base:
    # a candidate with a long suffix has a shorter base
    # (`_with_collision_suffix` trims to stay inside 63), so a full-base probe
    # would miss it. It over-matches for longer slugs; under-matching would
    # cost the collision guarantee.
    probe_prefix = base_slug[:_COLLISION_PROBE_CHARS]
    result = await session.execute(
        select(DatasetORM.table_name).where(
            DatasetORM.table_name.like(f"{probe_prefix}%")
        )
    )
    existing = {row[0] for row in result.all()}

    # Also collide against live relations. A worker killed between committing
    # an output table and registering it leaves a physical table with no
    # Dataset row, and a catalog-only probe would hand out that name forever.
    # The retry self-heals to a _N suffix; nothing is dropped here. pg_catalog,
    # not information_schema, which filters to relations the current role has
    # privileges on and can miss an orphan that never reached
    # grant_reader_access.
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var
    from app.core.tenancy import is_multi_tenant

    _tid = current_tenant_var.get() if is_multi_tenant() else None
    _schema = tenant_data_schema(_tid)
    info_result = await session.execute(
        text(
            "SELECT c.relname FROM pg_catalog.pg_class c"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = :schema AND c.relname LIKE :pattern"
        ).bindparams(schema=_schema, pattern=f"{probe_prefix}%")
    )
    existing |= {row[0] for row in info_result.all()}

    # Also collide against retired names. A delete clears both probes above,
    # so without this a deleted dataset's name would go straight to the next
    # one with that title, and the tile router's table_name -> dataset cache
    # could then authorize a caller against the deleted dataset's visibility
    # while querying the successor's table. A deleted `roads`'s successor
    # gets `roads_2`.
    #
    # Tenant-scoped, mirroring migration 0020's per-tenant uniqueness: names
    # are already per-tenant everywhere it matters, so retiring one globally
    # would only cost unrelated tenants suffixes (and could exhaust the
    # shared _MAX_COLLISION_SUFFIX budget). NULL-tenant rows count in every
    # scope: that's the single-tenant namespace and where pre-multi-tenant
    # retirements sit; over-collision there is the cheap direction.
    RetiredORM = get_processing_port().get_retired_table_name_orm_class()
    retired_result = await session.execute(
        select(RetiredORM.table_name).where(
            RetiredORM.table_name.like(f"{probe_prefix}%"),
            _retired_tenant_scope(RetiredORM, _tid),
        )
    )
    existing |= {row[0] for row in retired_result.all()}

    # Names GeoLens derives from another table's would let this dataset take
    # a table a swap later drops or renames; the `_N` suffix moves off them.
    reserved = is_previous_version_table(slug) or is_attempt_scoped_staging_table(slug)
    if slug in existing or reserved:
        suffix = 2
        while _with_collision_suffix(base_slug, suffix) in existing:
            suffix += 1
            if suffix > _MAX_COLLISION_SUFFIX:
                raise ValueError(
                    f"Exhausted table names for '{base_slug}': "
                    f"{_MAX_COLLISION_SUFFIX} variants are taken or retired. "
                    "Give this dataset a more distinctive title."
                )
        slug = _with_collision_suffix(base_slug, suffix)
        taken = "is reserved" if reserved else "already exists"
        collision_warning = f"Table name '{base_slug}' {taken}, using '{slug}'"

    return slug, collision_warning


def raster_stamped_metadata(
    user_metadata: dict | None, filename: str | None
) -> dict | None:
    """The ``user_metadata`` that should be persisted for ``filename``.

    The pure form of ``_stamp_raster_metadata`` in router.py, for the paths
    that persist via a guarded CAS ``UPDATE`` rather than dirtying the ORM
    object (which would flush a second, unguarded UPDATE and bypass the
    CAS). Lives here so the URL fetch task can reach it without importing an
    HTTP module.
    """
    if not (filename or "").lower().endswith((".tif", ".tiff", ".vrt")):
        return user_metadata

    return {**(user_metadata or {}), "file_type": "raster"}


async def create_ingest_job(
    session: AsyncSession,
    filename: str,
    file_path: str,
    user_id: uuid.UUID,
) -> IngestJob:
    """Create and persist an IngestJob record with status='pending'."""
    job = ledger.create(
        session, created_by=user_id, source_filename=filename, file_path=file_path
    )
    await session.flush()
    return job


def registration_failure(exc: Exception, table_name: str) -> dict[str, str | None]:
    """A failed bulk item's ``error`` (its refusal or a code) and ``refusal_code``."""
    if not is_composed_exception(exc):
        logger.error(
            "Unexpected error during bulk table registration",
            table_name=table_name,
            exc_info=exc,
        )
    return {
        "error": redact_failure_reason(exc),
        "refusal_code": exc.code if isinstance(exc, RegistrationRefusal) else None,
    }


def _step_refusal(message: str, exc: Exception) -> RegistrationRefusal:
    """``message``, ending with the cause only when this codebase wrote it.

    A driver's text can quote the statement or the table's rows, and this
    message reaches the response.
    """
    if is_composed_exception(exc):
        return RegistrationRefusal(
            f"{message}: {redact_failure_reason(exc)}", code=REGISTER_STEP_FAILED_CODE
        )
    logger.warning("register_table_step_failed", step=message, exc_info=exc)
    return RegistrationRefusal(f"{message}.", code=REGISTER_STEP_FAILED_CODE)


async def _ensure_keyable_gid(
    session: AsyncSession, table_name: str, *, schema: str, kind: str
) -> str | None:
    """Refuse a ``gid`` readers cannot key features on; add one to a table that has none.

    Returns the ``feature_id_issue`` a view's ``gid`` leaves on its dataset.
    """
    keyable = await probe_gid(session, table_name, schema=schema)
    if keyable is None and kind not in TABLE_RELKINDS:
        raise RegistrationRefusal(
            f"'{table_name}' cannot be registered. "
            + VIEW_GID_REASON.format(kind=VIEW_RELKIND_NAMES[kind]),
            code=VIEW_GID_MISSING_CODE,
        )
    if keyable is False and kind not in TABLE_RELKINDS:
        raise RegistrationRefusal(
            f"'{table_name}' cannot be registered. "
            + VIEW_GID_UNUSABLE_REASON.format(kind=VIEW_RELKIND_NAMES[kind]),
            code=VIEW_GID_UNUSABLE_CODE,
        )
    if keyable is False:
        raise RegistrationRefusal(
            f"Table '{table_name}' cannot be registered. {UNUSABLE_GID_REASON}",
            code=UNUSABLE_GID_CODE,
        )
    if keyable:
        issue = await feature_id_issue(session, table_name, schema=schema)
        if issue == FEATURE_IDS_REPEAT:
            raise RegistrationRefusal(
                f"'{table_name}' cannot be registered. {REPEATED_GID_REASON}",
                code=REPEATED_GID_CODE,
            )
        return issue
    if keyable is None:
        try:
            async with session.begin_nested():
                await add_gid_column(session, table_name, schema=schema)
        except Exception as exc:  # broad: ALTER TABLE inside savepoint can fail for schema/permission reasons
            raise _step_refusal(
                f"Failed to add a gid column to '{table_name}'", exc
            ) from exc
    return None


async def _registrable_kind(
    session: AsyncSession, table_name: str, *, schema: str
) -> str:
    """The relation's ``pg_class.relkind``; refuses a missing one or an unpopulated materialized view.

    pg_class rather than information_schema.tables, which omits materialized
    views; the privilege test is the one information_schema applies, so a
    relation the role cannot see still does not exist.
    """
    relation = (
        await session.execute(
            text(
                "SELECT c.relkind::text AS kind, c.relispopulated AS populated "
                "FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = :table_name "
                "AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
                "AND (pg_has_role(c.relowner, 'USAGE') "
                "OR has_table_privilege(c.oid, "
                "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') "
                "OR has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE, REFERENCES'))"
            ).bindparams(schema=schema, table_name=table_name)
        )
    ).first()
    if relation is None:
        raise RegistrationRefusal(
            f"Table '{schema}.{table_name}' does not exist.", code=MISSING_TABLE_CODE
        )
    # Any read of an unpopulated materialized view raises, starting with
    # registration's gid check.
    if not relation.populated:
        raise RegistrationRefusal(
            f"'{table_name}' cannot be registered. {UNPOPULATED_MATVIEW_REASON}",
            code=UNPOPULATED_MATVIEW_CODE,
        )
    return relation.kind


def _refuse_view_without_geom_4326(
    table_name: str, *, kind: str, has_geom: bool, has_4326: bool
) -> None:
    """Refuse a spatial view, materialized view or foreign table with no ``geom_4326``."""
    if has_geom and not has_4326 and kind not in TABLE_RELKINDS:
        raise RegistrationRefusal(
            f"'{table_name}' cannot be registered. "
            + VIEW_GEOM_4326_REASON.format(kind=VIEW_RELKIND_NAMES[kind]),
            code=VIEW_GEOM_4326_MISSING_CODE,
        )


async def _ensure_geom_4326(
    session: AsyncSession, table_name: str, *, schema: str, kind: str, has_4326: bool
) -> None:
    """Add a table's ``geom_4326``, or make sure the existing one is linear.

    A view, materialized view or foreign table must bring its own, and is only read.
    """
    if kind not in TABLE_RELKINDS:
        try:
            async with session.begin_nested():
                await linearize_existing_4326(
                    session,
                    table_name,
                    schema=schema,
                    view_kind=VIEW_RELKIND_NAMES[kind],
                )
        except Exception as exc:  # broad: the SELECT inside the savepoint can fail for schema/permission reasons
            if is_composed_exception(exc):
                raise
            raise _step_refusal(
                f"Failed to read geom_4326 on '{table_name}'", exc
            ) from exc
    elif not has_4326:
        srid = await get_table_srid(session, table_name, schema=schema)
        # Savepoint so a partial failure (column added, index creation
        # failed) rolls back cleanly instead of a half-indexed table.
        # A stored generated column: adding it costs one table rewrite
        # with no dead tuples instead of a full-table UPDATE, and later
        # out-of-band writes to geom stay visible without a refresh.
        try:
            async with session.begin_nested():
                await add_4326_column(
                    session,
                    table_name,
                    srid or 4326,
                    schema=schema,
                    generated=True,
                )
        except Exception as exc:  # broad: ALTER TABLE/CREATE INDEX inside savepoint can fail for schema/permission reasons
            raise _step_refusal(
                f"Failed to add geom_4326 column to '{table_name}'", exc
            ) from exc
    else:
        # A table registered after migration 0034 is invisible to its
        # backfill, and readers apply no per-read ST_CurveToLine, so a
        # pre-existing geom_4326 written by someone else could reach
        # readers curved. Linearity is enforced here, on the write
        # boundary.
        try:
            async with session.begin_nested():
                await linearize_existing_4326(session, table_name, schema=schema)
        except RegistrationRefusal:
            raise
        except Exception as exc:  # broad: UPDATE inside savepoint can fail for schema/permission reasons
            raise _step_refusal(
                f"Failed to linearize geom_4326 on '{table_name}'", exc
            ) from exc


async def register_existing_table(
    session: AsyncSession,
    request: RegisterRequest,
    user: Identity,
    *,
    managed: bool = False,
) -> "Any":
    """Register an existing data-schema table into the dataset catalog.

    Verifies the table exists, checks for duplicate registration,
    ensures the gid and geom_4326 columns and reader access, extracts
    metadata, and creates a Dataset record. A view, materialized view or
    foreign table must already have both columns, since only a table can be
    given one, and nothing is written to it.

    Registered-table linear-geometry contract: ``geom_4326`` on a registered
    table must stay linear (no CIRCULARSTRING, COMPOUNDCURVE, CURVEPOLYGON,
    MULTICURVE, MULTISURFACE). It is linearized once at registration
    (``linearize_existing_4326``) and not policed continuously, since
    registration serves from the live table the owner keeps writing to
    directly. A later curved row degrades tiles/reads/analysis for that
    dataset only. STORED GENERATED ``geom_4326`` columns fall under the same
    contract. Direct writes can also leave a plain ``geom_4326`` stale or
    NULL, invisible to every reader that filters on it; ``refresh_postgis``
    re-derives the column, and restores it plus its GiST index and the
    reader grant if the table was dropped and recreated without them.
    Registration now creates ``geom_4326`` as a stored generated column
    instead, which re-derives itself on every write, so it never goes
    stale; a plain column the owner already had keeps the old behaviour.

    ``managed`` declares the caller created the table, so deleting the
    dataset may drop it again. Defaults False since the two register
    endpoints take an operator-named table; only the analysis materialize
    path (CTAS's its own output) passes True. Getting this wrong in the True
    direction drops a table GeoLens doesn't own, so it is an explicit
    argument at the one call site that can answer it.
    """
    table_name = request.table_name

    # Validate table name to prevent SQL injection
    if not re.match(r"^[a-z0-9_]+$", table_name):
        raise RegistrationRefusal(
            f"Invalid table name: {table_name!r}. "
            "Must contain only lowercase letters, digits, and underscores.",
            code=INVALID_TABLE_NAME_CODE,
        )

    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var
    from app.core.tenancy import is_multi_tenant

    # Resolve the per-tenant schema so catalog queries target data_t_{tid}
    # in multi_tenant rather than the shared 'data' schema.
    _tid = current_tenant_var.get() if is_multi_tenant() else None
    _schema = tenant_data_schema(_tid)

    # Refused on the name alone, before the database is touched. Discovery
    # hides these but registration takes a name straight from the caller, so
    # hiding is not the same as refusing: a dataset bound to a staging table
    # is bound to storage the next import attempt will rename away. Only the
    # attempt-scoped shape is refused; `parcels_staging` and `parcels_old` are
    # names an ordinary title can produce.
    if is_attempt_scoped_staging_table(table_name):
        raise RegistrationRefusal(
            f"Table '{table_name}' is an import staging table. It belongs to a "
            "single import attempt and is dropped when that attempt ends, so a "
            "dataset registered against it would lose its rows. Rename the "
            "table if you mean to keep it.",
            code=STAGING_TABLE_CODE,
        )
    if is_previous_version_table(table_name):
        raise RegistrationRefusal(
            f"Table '{table_name}' is named as a dataset's kept previous version, "
            "a name GeoLens leaves on a registered table it stopped keeping. "
            "Rename the table to a new name, then register it again.",
            code=PREVIOUS_VERSION_TABLE_CODE,
        )
    kind = await _registrable_kind(session, table_name, schema=_schema)

    Dataset = get_processing_port().get_dataset_orm_class()

    existing = await session.execute(
        select(Dataset).where(Dataset.table_name == table_name)
    )
    if existing.scalar_one_or_none() is not None:
        raise RegistrationRefusal(
            f"Table '{table_name}' is already registered as a dataset.",
            code=ALREADY_REGISTERED_CODE,
        )
    # After the relation was found, so the job row that records it is seen too.
    if not managed and await recorded_analysis_output(session, table_name):
        raise RegistrationRefusal(
            f"Table '{table_name}' is an analysis output, which the analysis "
            "registers itself when it finishes.",
            code=ANALYSIS_OUTPUT_TABLE_CODE,
        )

    # Registration takes a table name straight from the caller instead of
    # generate_table_name, so the retirement probe has to repeat here or it's
    # bypassable: recreate a table under a deleted public dataset's name,
    # register it private, and a worker still holding the predecessor's
    # metadata authorizes anonymously against `public` while querying the
    # successor's rows. Refuse rather than rename, since registration serves
    # from the caller's own live table.
    RetiredORM = get_processing_port().get_retired_table_name_orm_class()
    retired = await session.execute(
        select(RetiredORM.id)
        .where(
            RetiredORM.table_name == table_name,
            _retired_tenant_scope(RetiredORM, _tid),
        )
        .limit(1)
    )
    if retired.scalar_one_or_none() is not None:
        raise RegistrationRefusal(
            f"Table '{table_name}' carries the name of a deleted dataset and "
            "cannot be registered. Rename the table and register it again.",
            code=RETIRED_TABLE_NAME_CODE,
        )

    columns = await relation_column_names(session, table_name, schema=_schema)
    has_geom = "geom" in columns
    has_4326 = "geom_4326" in columns

    # A spatial table whose geometry lives under any other name would
    # register silently as non-spatial, since extract_metadata reports
    # srid/geometry_type/extent as None for an unrecognized column. It must be
    # told apart from a non-spatial table, which truly has no geometry column.
    # `ogr2ogr -f PostgreSQL` names its column `wkb_geometry` by default, so
    # this is the ordinary case.
    if not has_geom:
        other_geom = await session.execute(
            text(
                "SELECT f_geometry_column FROM geometry_columns "
                "WHERE f_table_schema = :schema AND f_table_name = :table_name "
                "LIMIT 1"
            ).bindparams(schema=_schema, table_name=table_name)
        )
        found = other_geom.scalar_one_or_none()
        if found is not None:
            raise RegistrationRefusal(
                f"Table '{table_name}' stores geometry in a column named "
                f"'{found}'. GeoLens reads geometry from a column named "
                "'geom'. Rename the column, or re-export the table with "
                "`-lco GEOMETRY_NAME=geom`.",
                code=MISNAMED_GEOMETRY_CODE,
            )

    from app.processing.ingest.tasks_common import (
        _current_tenant_role,
    )

    # Per-tenant schema/role so published assets in multi_tenant land on the
    # correct reader role; no-op in single_tenant ('data'/'geolens_reader').
    _grant_role = _current_tenant_role()

    if has_geom and await get_declared_srid(session, table_name, schema=_schema) == 0:
        if kind in TABLE_RELKINDS:
            raise RegistrationRefusal(
                f"Table '{table_name}' cannot be registered. {UNDECLARED_SRID_REASON}",
                code=UNDECLARED_SRID_CODE,
            )
        raise RegistrationRefusal(
            f"'{table_name}' cannot be registered. "
            + VIEW_SRID_REASON.format(kind=VIEW_RELKIND_NAMES[kind]),
            code=VIEW_SRID_UNDECLARED_CODE,
        )

    # Ahead of the gid check, which reads every row: this needs only the columns.
    _refuse_view_without_geom_4326(
        table_name, kind=kind, has_geom=has_geom, has_4326=has_4326
    )

    gid_issue = await _ensure_keyable_gid(
        session, table_name, schema=_schema, kind=kind
    )

    if has_geom:
        await _ensure_geom_4326(
            session, table_name, schema=_schema, kind=kind, has_4326=has_4326
        )

    await grant_reader_access(session, table_name, schema=_schema, role=_grant_role)

    # One derivation for every registration, spatial or not, so a
    # non-spatial table is not registered with column_info and feature_count
    # NULL. extract_metadata reports srid/geometry_type/extent_wkt as None for
    # a table with no geom column.
    metadata = await extract_metadata(session, table_name, schema=_schema)

    col_info = metadata.get("column_info", [])
    sample_vals = (
        await get_sample_values(session, table_name, col_info, schema=_schema)
        if col_info
        else None
    )

    port = get_processing_port()
    ingestion = port.create_ingestion_result(
        **{**metadata, "column_info": col_info, "sample_values": sample_vals}
    )
    dataset = await port.create_dataset(
        session,
        table_name=table_name,
        title=request.title,
        created_by=user.id,
        summary=request.summary,
        visibility=request.visibility,
        ingestion=ingestion,
    )
    dataset.feature_id_issue = gid_issue

    # Registration serves from the live table, so the origin is that table:
    # schema-qualified name only, no host/port/DSN/credential.
    #
    # The schema is the _schema this function verified, granted and extracted
    # metadata in, not one read from dataset.tenant_id: the INSERT sends
    # tenant_id NULL and a trigger fills it in the database, so the ORM
    # attribute never sees the real value.
    restamp(
        dataset,
        SourceBinding.postgis(table_name, schema=_schema, managed=managed),
        contacted_at=None,
        refreshed_at=KEEP,
    )

    return dataset


async def create_vrt_job(
    db: AsyncSession,
    request: VrtCreateRequest,
    user: Identity,
) -> IngestJob:
    """Validate source raster datasets, then create + defer a VRT creation job.

    Raises:
        HTTPException 422: Fewer than 2 sources, a source was not found or
            is not a raster dataset, or source compatibility validation
            failed (mismatched CRS, band counts, etc.).
    """
    import json

    from app.processing.ingest.tasks import ingest_vrt
    from app.processing.raster.models import RasterAsset
    from app.processing.raster.validation import validate_sources_async

    _port = get_processing_port()
    Dataset = _port.get_dataset_orm_class()
    Record = _port.get_record_orm_class()

    if len(request.source_dataset_ids) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least 2 source datasets are required to create a VRT",
        )

    result = await db.execute(
        select(RasterAsset)
        .join(Dataset, RasterAsset.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(
            Dataset.id.in_(request.source_dataset_ids),
            Record.record_type == "raster_dataset",
        )
    )
    found_assets = result.scalars().all()

    found_dataset_ids = {asset.dataset_id for asset in found_assets}
    for sid in request.source_dataset_ids:
        if sid not in found_dataset_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Source dataset {sid} not found or not a raster dataset",
            )

    # Every source must be readable by the caller, checked before
    # validate_sources so an unreadable one gets a 404 rather than a 422 about
    # it, and by everyone the new VRT reaches once published.
    from app.modules.catalog.authorization import (
        check_datasets_access_bulk,
        check_vrt_within_member_audience,
        get_user_roles,
    )
    from app.platform.extensions import RecordAudienceQuery

    user_roles = await get_user_roles(db, user)
    await check_datasets_access_bulk(db, request.source_dataset_ids, user, user_roles)
    new_vrt = RecordAudienceQuery(
        dataset_id=None,
        record_id=None,
        owner_id=user.id,
        visibility=request.visibility,
        record_status="published",
    )
    await check_vrt_within_member_audience(db, request.source_dataset_ids, new_vrt)

    errors = await validate_sources_async(request.vrt_type, list(found_assets))
    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[e.model_dump(mode="json") for e in errors],
        )

    job = await create_ingest_job(db, f"vrt_{request.vrt_type}", "", user.id)
    job.user_metadata = {
        "vrt_type": request.vrt_type,
        "title": request.title,
        "summary": request.summary,
        "visibility": request.visibility,
    }
    await db.commit()

    # If Procrastinate is unreachable, the job row was already committed
    # as ``pending`` above — the orphan guard flips it to ``failed`` before
    # propagating so listings reflect reality instead of waiting out
    # PENDING_TIMEOUT.
    async def _defer_vrt() -> None:
        await defer_async_with_tenant(
            ingest_vrt,
            job_id=str(job.id),
            attempt_id=str(job.attempt_id),
            user_id=str(user.id),
            source_dataset_ids=json.dumps(
                [str(sid) for sid in request.source_dataset_ids]
            ),
            vrt_type=request.vrt_type,
            resolution_strategy=request.resolution_strategy,
        )

    await defer_with_orphan_guard(
        _defer_vrt,
        rollback=make_ingest_job_failed_rollback(
            job, message_prefix="Failed to queue VRT task"
        ),
        db=db,
        job=job,
    )

    return job


def _user_safe_error(exc: Exception) -> str:
    """Return a user-safe error string, stripped of absolute filesystem paths.

    Used so internal infrastructure isn't leaked in FanOutLayerResult.error.
    """
    import re

    msg = str(exc)
    msg = re.sub(r"/(?:[^/\s]+/)+[^/\s]*", "<path>", msg)  # Unix paths
    msg = re.sub(r"[A-Za-z]:\\[^\s]+", "<path>", msg)  # Windows paths
    return msg


async def create_fan_out_jobs(
    original_job: "IngestJob",
    layer: "Any",
    session: AsyncSession,
) -> "Any":
    """Clone an IngestJob for one layer and dispatch the ingest task.

    Called once per layer by the /ingest/commit-fan-out/{job_id} endpoint.
    Creates a new IngestJob pointing at the same file_path, sets
    layer_name + fan_out_parent_id in its user_metadata, then defers the
    standard ``ingest_file`` task. The Dataset row is created later by that
    task (not here), to preserve the full metadata extraction pipeline.

    Does NOT touch or remove original_job.file_path: fan-out jobs share the
    file on disk, and cleanup is keyed per fan-out job by
    ``_archive_original_file`` reading the cloned job's file_path.

    Returns FanOutLayerResult with status='queued', or status='failed' with
    an error sanitized by _user_safe_error() on exception.
    """
    from app.processing.ingest.schemas import FanOutLayerResult

    try:
        file_base = original_job.source_filename or "dataset"
        import re as _re

        file_base = _re.sub(r"\.[^.]+$", "", file_base)
        title = layer.title if layer.title else f"{file_base}: {layer.layer_name}"

        new_job = ledger.create(
            session,
            created_by=original_job.created_by,
            file_path=original_job.file_path,
            source_filename=original_job.source_filename,
            user_metadata={
                **(original_job.user_metadata or {}),
                "layer_name": layer.layer_name,
                "title": title,
                "fan_out_parent_id": str(original_job.id),
                # Each fan-out job creates its own dataset in _finalize_ingest.
                "dataset_id": None,
                # Stamped here, not by the guard below, so it rides the
                # commit that makes the row visible. A process death in the
                # gap would leave it unstamped, and the stale sweep would
                # settle it `cancelled`, taking away the only way to re-run
                # this layer: the layer selection lives nowhere but the
                # fan-out request body.
                **commit_attempted_marker(),
            },
        )
        await session.flush()  # assigns new_job.id
        # COMMIT before deferring: defer_async uses a separate DB connection,
        # so an uncommitted row makes the worker log "job not found" and the
        # job stays 'pending' forever. Orphan risk on defer failure is
        # handled by defer_with_orphan_guard below.
        await session.commit()

        from app.processing.ingest.tasks import ingest_file
        from app.platform.jobs.defer_guard import (
            defer_with_orphan_guard,
            make_ingest_job_failed_rollback,
        )

        file_path = new_job.file_path or ""

        async def _defer_fan_out_layer() -> None:
            await defer_async_with_tenant(
                ingest_file,
                job_id=str(new_job.id),
                attempt_id=str(new_job.attempt_id),
                file_path=file_path,
                user_id=str(new_job.created_by or ""),
            )

        await defer_with_orphan_guard(
            _defer_fan_out_layer,
            rollback=make_ingest_job_failed_rollback(new_job),
            db=session,
            job=new_job,
        )

        return FanOutLayerResult(
            layer_name=layer.layer_name,
            new_job_id=new_job.id,
            dataset_id=None,  # populated by the ingest task after completion
            status="queued",
        )

    except (
        Exception
    ) as exc:  # broad: any clone/defer failure returns per-layer error, not a 500
        logger.warning(
            "Fan-out layer dispatch failed",
            layer_name=layer.layer_name,
            original_job_id=str(original_job.id),
            error=str(exc),
        )
        # Reset the session before returning: a transactional failure in the
        # commit above leaves the session refusing every later statement, and
        # the caller loops over the remaining layers on this same session,
        # then runs `restore_fan_out_parent_pending`. Without the reset, one
        # layer's deadlock fails every sibling and strands the parent
        # `fanned_out`.
        #
        # The parent is reloaded with it, since the reset expires it: a
        # synchronous read of an expired attribute on an AsyncSession raises
        # MissingGreenlet, and both the next layer and
        # `restore_fan_out_parent_pending` read attributes off this instance.
        parent_job_id = str(original_job.id)
        try:
            await session.rollback()
            await session.refresh(original_job)
        except Exception:  # broad: a dead connection cannot be reset here
            logger.warning(
                "Fan-out layer session reset failed",
                layer_name=layer.layer_name,
                original_job_id=parent_job_id,
            )
        from app.processing.ingest.schemas import FanOutLayerResult

        return FanOutLayerResult(
            layer_name=layer.layer_name,
            new_job_id=None,
            dataset_id=None,
            status="failed",
            error=_user_safe_error(exc),
        )


async def claim_fan_out_parent(
    session: AsyncSession,
    job: IngestJob,
    *,
    parent_attempt_id: uuid.UUID | None,
) -> bool:
    """CAS the parent ``pending -> fanned_out`` BEFORE any child is dispatched.

    The CAS is the mutex for the whole dispatch: committed before the first
    child exists, it lets a cancel either land first (no child is ever created,
    the route 409s) or find the parent terminal and 409, leaving each child
    individually cancellable. A portal link the route merged into ``job`` rides
    the same fenced write; flushed ahead of it, the link would land on a row the
    fence refuses. Returns whether the claim landed, for the caller to report.
    """
    from sqlalchemy.orm.attributes import instance_state, set_committed_value

    merged = instance_state(job).attrs.user_metadata.history.added
    if merged:
        set_committed_value(job, "user_metadata", merged[0])
    values = {"user_metadata": merged[0]} if merged else None
    claimed = await ledger.fan_out(session, job.id, parent_attempt_id, values=values)
    await session.commit()
    return claimed


async def restore_fan_out_parent_pending(
    session: AsyncSession,
    job: IngestJob,
    *,
    parent_attempt_id: uuid.UUID | None,
) -> bool:
    """Undo the pre-dispatch claim when EVERY layer failed to queue.

    Retry contract: an all-failed dispatch (e.g. Procrastinate outage) keeps
    the parent ``pending`` so the user can commit again without
    re-uploading. The restore is itself a fenced CAS on the attempt id,
    undoing only the flip this request wrote; a blind write would resurrect
    a row the claim-first dispatch exists to keep terminal.

    A dispatch loop that outlives ``FAN_OUT_CHILDLESS_GRACE`` finds the
    childless-fanout sweep has already settled the same row ``failed`` with
    the interrupted marker, which ``_retry_capability`` refuses, forcing the
    re-upload this restore exists to spare the user. So the CAS also accepts
    that row and drops the marker as it restores. Same row, same attempt, and
    the sweep only reached it because this dispatch was still running; the
    attempt fence keeps another attempt's ``failed`` row out. Only that one
    key is cleared, off the row's own metadata.

    Returns whether the CAS matched, so the caller can report a lost undo.
    """
    restored = await ledger.restore(session, job.id, parent_attempt_id)
    await session.commit()
    return restored


def job_service_format(job: IngestJob) -> str | None:
    """The canonical service format this job's origin resolves to, or None.

    None for an unrecognized label: composes no header, so the credential
    degrades to the bare token the ArcGIS path takes, and the worker is left
    to report what it couldn't read.
    """
    from app.processing.ingest.ogr import IngestionError
    from app.processing.ingest.tasks import resolve_service_type

    try:
        _, source_format = resolve_service_type(
            str((job.user_metadata or {}).get("service_type") or "")
        )
    except IngestionError:
        return None
    return source_format


def _assert_header_token_dispatchable(job: IngestJob, token: str | None) -> None:
    """Refuse a header-auth token the worker is going to reject.

    A printable, whitespace-free token handed straight to
    ``resolve_dispatch_credential`` can still fail deterministically: a
    WFS/OGC API token containing ``+`` or ``/`` would get a 202, spend its
    single-use credential, then fail inside ogr2ogr's own charset check.
    This gives the same 422 and policy-only message the refresh door
    returns, since a response body must never echo part of a credential.

    ArcGIS is exempt (``requires_header_token_policy``'s call): its token is
    a urlencoded query parameter, never a header line, so the strict charset
    doesn't apply. Judges the bare token only, which is what
    ``ServiceCommitRequest`` carries; composition into a wire value happens
    in ``queue_ingest_job``.
    """
    if not token:
        return
    if not requires_header_token_policy(job_service_format(job)):
        return
    rejection = header_token_rejection_reason(token)
    if rejection is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "invalid_service_token", "message": rejection},
        )


def _assert_commit_credential_dispatchable(
    job: IngestJob, token: str | None, credential: ServiceCredential | None
) -> None:
    """Refuse a commit credential the worker would reject or could not receive."""
    from app.platform.refresh.credentials import refuse_without_credential_store

    _assert_header_token_dispatchable(job, token)
    if credential is not None:
        refuse_without_credential_store(door="import", operation="import")


def _local_file_size(file_path: str) -> int:
    """The size of a local staged file, or 0 for a storage key or an unreadable one."""
    if not file_path.startswith("/"):
        return 0
    try:
        return os.path.getsize(file_path) if Path(file_path).exists() else 0
    except OSError:
        return 0


async def queue_ingest_job(
    job: IngestJob,
    user_id: str,
    *,
    db: AsyncSession,
    token: str | None = None,
    credential: ServiceCredential | None = None,
) -> None:
    """Route a committed ingest job to the right Procrastinate task.

    Chooses between ``ingest_database`` (a ``database_source`` in the job's
    metadata), ``ingest_service`` (source_url set), ``ingest_raster``
    (file_type=raster), ``ingest_tileset`` (file_type=tiles3d),
    ``ingest_pointcloud`` (file_type=pointcloud) and ``ingest_file`` (default
    vector path), and sends small vector files to the priority queue.

    Each ``defer_async`` call is wrapped in ``defer_with_orphan_guard`` so a
    queue outage flips the committed pending job to ``failed`` and surfaces
    HTTP 503.

    Raises ``HTTPException 400`` when the job has no file_path and no
    source_url. Raises ``HTTPException 503`` when Procrastinate is
    unreachable, or when a service token cannot be staged because the
    credential store is not configured or cannot be reached (see
    ``resolve_dispatch_credential``).

    ``credential`` is the structured spelling of the same thing as
    ``token``, so a caller with no HTTP layer (e.g. an overlay scheduler
    holding a resolved stored credential) can queue an authenticated ingest
    without assembling a request body. It wins over ``token`` when both are
    set. A method the job's service can't carry is refused with 422
    ``unsupported_auth_method`` rather than dispatched unauthenticated; for
    ArcGIS that means only a username/password or a named API key, since
    that transport has room for a token and nothing else.
    """
    from app.platform.service_auth import (
        bearer_credential,
        wire_credential,
    )

    from app.platform.refresh.credentials import (
        CredentialStoreUnavailable,
        credential_store_refusal,
        discard_service_credential,
        resolve_dispatch_credential,
    )
    from app.processing.ingest.constants import PRIORITY_QUEUE_THRESHOLD_BYTES
    from app.processing.ingest.tasks import (
        ingest_database,
        ingest_file,
        ingest_manifest_v2_file,
        ingest_manifest_v2_raster,
        ingest_pointcloud,
        ingest_raster,
        ingest_service,
        ingest_tileset,
    )

    # A manifest version 2 create, under names earlier workers lack.
    manifest_v2 = (job.user_metadata or {}).get(MANIFEST_VERSION_METADATA_KEY) == "2"

    database_source = (job.user_metadata or {}).get(DATABASE_SOURCE_METADATA_KEY)
    if database_source is not None:

        async def _defer_database() -> None:
            await defer_async_with_tenant(
                ingest_database,
                job_id=str(job.id),
                attempt_id=str(job.attempt_id),
                user_id=user_id,
            )

        await defer_with_orphan_guard(
            _defer_database,
            rollback=make_ingest_job_failed_rollback(job),
            db=db,
            job=job,
        )
        return

    if job.source_url and not job.file_path:
        # Capture source_url into a local so mypy preserves the ``str``
        # narrowing inside the nested closure.
        source_url = job.source_url
        job_failed = make_ingest_job_failed_rollback(job)

        # Before the stash below, so a token the worker will refuse never
        # burns a single-use credential. Only when the flat token is the
        # credential actually sent: the structured `credential` wins over
        # `token` when both are given, so checking the losing one could refuse
        # an in-process caller for a stale token it already replaced.
        # `wire_credential` below applies the same rule to whichever spelling
        # is dispatched.
        if credential is None:
            _assert_header_token_dispatchable(job, token)

        # What is staged for the worker is one finished header line for the
        # two header-auth formats, or the bare token for ArcGIS, composed here
        # because the worker has no later site to compose it.
        service_format = job_service_format(job)
        token = wire_credential(
            credential if credential is not None else bearer_credential(token),
            service_format=service_format,
        )

        try:
            credential_ref = await resolve_dispatch_credential(token, door="import")
        except CredentialStoreUnavailable as exc:
            # The job row is already committed (commit_import commits before
            # dispatching), so a bare raise would strand it until the stale
            # sweep. Finalize it as the orphan guard would, then 503.
            await job_failed(exc)
            await db.commit()
            raise credential_store_refusal(exc, operation="import") from exc

        async def _defer_service() -> None:
            task = ingest_service
            await defer_async_with_tenant(
                task,
                job_id=str(job.id),
                attempt_id=str(job.attempt_id),
                source_url=source_url,
                source_layer=job.source_layer or "",
                user_id=user_id,
                # A worker from the previous release takes `credential_ref`
                # through `**kwargs`, ignores it, fetches unauthenticated and
                # fails the job blaming the origin. Accepted: a new task name
                # would be worse, since Procrastinate fails an unregistered
                # task without writing the ingest_jobs row, leaving it
                # `pending` until the stale-job sweep. The credential dies by
                # its TTL.
                credential_ref=credential_ref,
            )

        async def _rollback_service(defer_exc: BaseException) -> None:
            if not await job_failed(defer_exc):
                return
            # Only a landed job write means no worker will redeem it. After a
            # miss, the credential's TTL is the real guarantee.
            await discard_service_credential(credential_ref)

        await defer_with_orphan_guard(
            _defer_service,
            rollback=_rollback_service,
            db=db,
            job=job,
        )
        return

    if not job.file_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job has no file_path and no source_url — cannot queue ingest",
        )
    file_path = job.file_path

    whole_file_task = {
        "raster": ingest_manifest_v2_raster if manifest_v2 else ingest_raster,
        TILESET_FILE_TYPE: ingest_tileset,
        POINTCLOUD_FILE_TYPE: ingest_pointcloud,
    }.get((job.user_metadata or {}).get("file_type"))
    if whole_file_task is not None:

        async def _defer_whole_file() -> None:
            await defer_async_with_tenant(
                whole_file_task,
                job_id=str(job.id),
                attempt_id=str(job.attempt_id),
                file_path=file_path,
                user_id=user_id,
            )

        await defer_with_orphan_guard(
            _defer_whole_file,
            rollback=make_ingest_job_failed_rollback(job),
            db=db,
            job=job,
        )
        return

    # Vector file — route small files to the priority queue.
    use_priority = 0 < _local_file_size(file_path) <= PRIORITY_QUEUE_THRESHOLD_BYTES

    async def _defer_vector() -> None:
        task = ingest_manifest_v2_file if manifest_v2 else ingest_file
        if use_priority:
            task = task.configure(queue="priority")
        await defer_async_with_tenant(
            task,
            job_id=str(job.id),
            attempt_id=str(job.attempt_id),
            file_path=file_path,
            user_id=user_id,
        )

    await defer_with_orphan_guard(
        _defer_vector,
        rollback=make_ingest_job_failed_rollback(job),
        db=db,
        job=job,
    )
