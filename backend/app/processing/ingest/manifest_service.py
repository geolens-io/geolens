"""Service entry point for applying manifest payloads."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.async_io import (
    run_in_thread_draining,
    run_in_thread_draining_capture_cancel,
)
from app.core.config import settings
from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var, defer_async_with_tenant
from app.core.failure_reason import prefixed_failure_reason
from app.core.geo import unknown_srid_refusal
from app.core.identity import Identity, IdentitySnapshot
from app.core.persistent_config import UPLOAD_MAX_SIZE_MB, get_allowed_extensions_list
from app.core.upload_errors import (
    REGISTERED_TABLE_REUPLOAD_MESSAGE,
    registered_table_reupload_refusal,
)
from app.platform.dataset_origin import classify_origin, operator_owns_live_relation
from app.platform.extensions import get_catalog_port, get_processing_port
from app.platform.extensions.entitlement import enforce_limit
from app.platform.jobs.defer_guard import (
    defer_with_orphan_guard,
    reset_session_for_settlement,
    settle_ingest_job_failed,
)
from app.platform.jobs.sweep import JOB_TIMEOUT_SECONDS
from app.core.db.sqlstate import is_lock_conflict
from app.platform.catalog_locks import CatalogLockConflict
from app.platform.refresh.service import DatasetBusyError, create_pending_run
from app.platform.request_credential import (
    refuse_publish_key,
)

from app.platform.jobs import ledger
from app.platform.jobs.models import (
    ADMITTED_RAW_SOURCE_METADATA_KEY,
    MANIFEST_UPLOAD_CREDIT_FIELD,
    IngestJob,
)
from app.processing.ingest.manifest_dataset_fields import (
    ManifestEntryFields,
    ManifestEntryRefused,
    attach_unchanged_entry,
    raster_not_replaced_message,
    note_more_visible,
    answer_as_the_job_ends,
    refuse_a_share_its_job_refuses,
    resolve_entry_groups,
    report_entry,
    resolve_entry_collection,
)
from app.processing.ingest.manifest_links import describe_results
from app.processing.ingest.manifest_maps import (
    OTHER_REFUSAL,
    maps_narrowed_first,
    note_maps_narrowed_first,
    run_manifest_maps,
)
from app.processing.ingest.manifest_publication import (
    decide_publication,
    is_version_2,
    entry_job_metadata,
    judge_update,
    in_flight_job_matches,
    refusing_a_gone_replacement,
    held_job_matches,
    settle_accepted_retry,
)
from app.processing.ingest.manifest_reservation import (
    RESERVATION_LOST_MESSAGE,
    ManifestQuotaReservation as _ManifestQuotaReservation,
    ReservedEntry as _ReservedEntry,
    active_replacement_dataset,
    latest_completed_manifest_job,
    bind_reservation_to_staged_source,
    downloading_stage_marker,
    expire_stale_manifest_reservations,
    held_entry,
    latest_in_flight_manifest_job,
    lock_manifest_key,
    release_manifest_reservation,
    staged_source_is_referenced,
    upload_credit,
)
from app.processing.ingest.publication import WriteAccessRevoked
from app.processing.ingest.manifest_settlement import (
    MANIFEST_KEY_NOT_OWNED as MANIFEST_KEY_NOT_OWNED,
    classify_entry,
    dataset_key_in_use,
    key_not_owned,
)
from app.processing.ingest.manifest_sharing_update import (
    DataChangedDuringPublish,
    needs_import,
    note_data_not_sent,
    restore_sharing,
    same_raster_for_publish_key,
    update_sharing,
)
from app.processing.ingest.manifest_schemas import (
    ManifestApplyEntryResult,
    ManifestApplyRequest,
    ManifestApplyResponse,
    ManifestDataset,
    ManifestMessage,
)
from app.processing.ingest.manifest_sources import (
    UPLOAD_SOURCE_UNAVAILABLE,
    ManifestPreparedSource,
    ManifestSourceError,
    claim_upload_source,
    intended_status,
    manifest_dataset_fingerprint,
    parse_manifest_crs,
    prepare_manifest_source,
    publication_to_catalog_fields,
    refuse_used_upload,
    skip_complete_message,
    _validate_existing_dataset_update,
)
from app.processing.ingest.pointcloud import require_pointcloud_file
from app.processing.ingest.service import queue_ingest_job, validate_file_extension

# Batch download writes so a 64 KiB httpx chunk doesn't cost one
# `asyncio.to_thread` handoff each; 4 MiB amortizes the hop across ~64 chunks.
_WRITE_BUFFER_BYTES = 4 * 1024 * 1024

# Total wall clock for staging one entry. Derived from the lease the
# reservation is judged by, so the budget and its judge cannot drift apart.
MANIFEST_STAGE_MAX_SECONDS = JOB_TIMEOUT_SECONDS // 2

# Total wall clock for admitting an already-staged entry against quota and
# binding its reservation. stage + admit < lease, with margin.
MANIFEST_ADMIT_MAX_SECONDS = JOB_TIMEOUT_SECONDS // 4

log = structlog.get_logger()


@dataclass(frozen=True)
class _StagedManifestSource:
    file_path: str
    incoming_bytes: int


async def _validate_prepared_source(
    db: AsyncSession, prepared: ManifestPreparedSource
) -> None:
    allowed = await get_allowed_extensions_list(db)
    validate_file_extension(prepared.source_filename, allowed)
    require_pointcloud_file(None, prepared.source_filename)


async def _authorize_prepared_source(
    db: AsyncSession,
    prepared: ManifestPreparedSource,
    user: Identity,
    *,
    names_upload: bool = False,
) -> None:
    """Restrict unowned raw seed paths to administrators.

    Local staging paths and same-bucket object keys carry no database
    ownership record; treating knowledge of a path as authorization would
    turn the ingest worker into a cross-user storage reader. They remain an
    admin-only operator-seed workflow, while ordinary users use HTTPS
    sources (shared SSRF validation and redirect hooks) or their own uploads.
    """
    if prepared.kind in ("http", "upload"):
        return

    from app.core.tenancy import is_multi_tenant

    if is_multi_tenant():
        raise ManifestSourceError(
            "Raw local and same-bucket manifest seed sources are disabled in "
            "multi-tenant mode because they have no tenant ownership metadata. "
            "Use an HTTPS source or the standard tenant-scoped upload workflow."
        )

    # Lazy import preserves the processing -> catalog layering boundary.
    from app.modules.catalog.authorization import get_user_roles

    if "admin" not in await get_user_roles(db, user):
        # Only version 2 manifests accept an ``upload:`` source.
        instead = (
            "Send the file through POST /api/ingest/upload and use the source "
            "`upload:<job_id>` with its `checksum`, or use an HTTPS source."
            if names_upload
            else "Use an HTTPS source or upload the file through the standard "
            "upload workflow."
        )
        raise ManifestSourceError(
            "Local staging and same-bucket manifest sources are admin-only "
            "operator seed inputs because they have no ownership metadata. " + instead
        )


async def _upload_max_size_bytes(db: AsyncSession) -> int:
    return (await UPLOAD_MAX_SIZE_MB.get(db)) * 1024 * 1024


def _owned_staging_path(job_id: uuid.UUID, prepared: ManifestPreparedSource) -> Path:
    """The staged copy a reservation writes, named for its committed job row.

    The local staging reconciler attributes a ``{job id}_`` file to that row,
    so a copy left before the reservation bound it is still reclaimable.
    """
    return Path(settings.upload_staging_dir) / f"{job_id}_{prepared.source_filename}"


async def _download_http_source(
    prepared: ManifestPreparedSource,
    *,
    job_id: uuid.UUID,
    max_size_bytes: int,
    quota_byte_limit: int | None = None,
) -> str:
    """Stream one manifest source to staging. Takes no database session.

    A session here would hold a pooled connection for the download's length;
    the caller reads the size ceiling before committing.
    """
    destination = _owned_staging_path(job_id, prepared)
    destination.parent.mkdir(parents=True, exist_ok=True)

    bytes_seen = 0
    # Rule 2 (AGENTS.md): make_safe_client revalidates SSRF on every redirect
    # hop of a manifest HTTP download and pins the address at connect time.
    from app.platform.security import make_safe_client

    try:
        async with make_safe_client(timeout=60.0) as client:
            async with client.stream("GET", prepared.source_uri) as response:
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_size = int(content_length)
                    except ValueError:
                        declared_size = None
                    if declared_size is not None and declared_size >= 0:
                        if declared_size > max_size_bytes:
                            raise ManifestSourceError(
                                "Manifest source exceeds configured upload size limit"
                            )
                        if (
                            quota_byte_limit is not None
                            and declared_size > quota_byte_limit
                        ):
                            raise ManifestSourceError(
                                "Manifest source exceeds the remaining storage quota"
                            )
                # Sync `Path.open()`/`write()` would stall the event loop
                # (and job heartbeats, cancellation, other requests) for a
                # multi-GB download, so writes go to a worker thread, batched
                # through the 4 MiB buffer. The completed open() handle is
                # kept even if cancellation arrives mid-open, and closed
                # before propagating; otherwise it's never assigned and the
                # finally block can't reach it.
                (
                    file_obj,
                    open_cancellation,
                ) = await run_in_thread_draining_capture_cancel(destination.open, "wb")
                if open_cancellation is not None:
                    try:
                        await run_in_thread_draining(file_obj.close)
                    finally:
                        destination.unlink(missing_ok=True)
                    raise open_cancellation

                # Each threaded write/close is drained on cancellation, so no
                # thread still owns the staged fd to race the unlink below.
                # `bytes(buffer)` snapshots before the thread reads it, so
                # the following `buffer.clear()` is safe.
                try:
                    buffer = bytearray()
                    async for chunk in response.aiter_bytes():
                        bytes_seen += len(chunk)
                        if bytes_seen > max_size_bytes:
                            raise ManifestSourceError(
                                "Manifest source exceeds configured upload size limit"
                            )
                        if (
                            quota_byte_limit is not None
                            and bytes_seen > quota_byte_limit
                        ):
                            raise ManifestSourceError(
                                "Manifest source exceeds the remaining storage quota"
                            )
                        buffer.extend(chunk)
                        if len(buffer) >= _WRITE_BUFFER_BYTES:
                            await run_in_thread_draining(file_obj.write, bytes(buffer))
                            buffer.clear()
                    if buffer:
                        await run_in_thread_draining(file_obj.write, bytes(buffer))
                finally:
                    await run_in_thread_draining(file_obj.close)
    except ManifestSourceError:
        destination.unlink(missing_ok=True)
        raise
    except Exception as exc:  # broad: HTTP client / I/O / decompress can throw varied types; map to ManifestSourceError
        destination.unlink(missing_ok=True)
        from app.core.url_redaction import redact_url_credentials

        raise ManifestSourceError(
            f"Failed to download manifest source: {redact_url_credentials(str(exc))}"
        ) from exc
    except BaseException:
        # Cancellation or shutdown. The `finally` above already drained the
        # close, so no thread owns the fd; drop the partial staged file.
        destination.unlink(missing_ok=True)
        raise

    return str(destination)


async def _stage_source_if_needed(
    prepared: ManifestPreparedSource,
    *,
    job_id: uuid.UUID,
    dry_run: bool,
    max_size_bytes: int,
    quota_byte_limit: int | None = None,
) -> str | None:
    """Put one manifest source where ingest can read it, under a total deadline.

    httpx's 60s clock is per read, so a trickling source has no bound of its
    own, and staging must finish inside the reservation's lease.
    """
    try:
        async with asyncio.timeout(MANIFEST_STAGE_MAX_SECONDS):
            return await _stage_source(
                prepared,
                job_id=job_id,
                dry_run=dry_run,
                max_size_bytes=max_size_bytes,
                quota_byte_limit=quota_byte_limit,
            )
    except TimeoutError as exc:
        raise ManifestSourceError(
            "Manifest source did not finish staging within "
            f"{MANIFEST_STAGE_MAX_SECONDS} seconds"
        ) from exc


async def _stage_source(
    prepared: ManifestPreparedSource,
    *,
    job_id: uuid.UUID,
    dry_run: bool,
    max_size_bytes: int,
    quota_byte_limit: int | None = None,
) -> str | None:
    if prepared.kind == "http":
        if dry_run:
            return None
        return await _download_http_source(
            prepared,
            job_id=job_id,
            max_size_bytes=max_size_bytes,
            quota_byte_limit=quota_byte_limit,
        )
    if prepared.kind == "local":
        if dry_run or prepared.file_path is None:
            return prepared.file_path
        import shutil

        source_path = Path(prepared.file_path)
        owned_copy = _owned_staging_path(job_id, prepared)
        try:
            await run_in_thread_draining(shutil.copyfile, source_path, owned_copy)
        except BaseException:
            owned_copy.unlink(missing_ok=True)
            raise
        return str(owned_copy)
    return prepared.file_path


async def _manifest_source_size_bytes(
    prepared: ManifestPreparedSource,
    file_path: str,
) -> int:
    """Return the authoritative byte size for a prepared manifest source."""
    try:
        if prepared.upload is not None:
            return prepared.upload.size_bytes
        if prepared.kind == "storage":
            from app.platform.storage import get_storage

            return await get_storage().size(file_path)

        candidate = Path(file_path)
        if prepared.kind == "local" and not candidate.is_absolute():
            staging_candidate = Path(settings.upload_staging_dir) / candidate
            if staging_candidate.exists() or not candidate.exists():
                candidate = staging_candidate
        stat_result = await run_in_thread_draining(candidate.stat)
        return stat_result.st_size
    except (OSError, RuntimeError) as exc:
        raise ManifestSourceError(
            f"Manifest source is not available for quota admission: {exc}"
        ) from exc


def _cleanup_downloaded_source(
    prepared: ManifestPreparedSource, file_path: str
) -> None:
    if prepared.kind == "http" or (
        prepared.kind == "local" and file_path != prepared.file_path
    ):
        Path(file_path).unlink(missing_ok=True)


async def _preflight_quota(
    db: AsyncSession,
    user: Identity,
    *,
    replaces: uuid.UUID | None,
    quota: _ManifestQuotaReservation,
    preview_bytes: int | None = None,
) -> int | None:
    """Check quota before claiming an upload or reserving a job.

    A create preview can weigh a verified upload now. Otherwise return the
    streaming budget including replacement credit, or None when uncapped.
    """
    from app.modules.quota.service import (
        check_dataset_count_quota,
        check_upload_quota,
        get_user_quota_usage,
        replacement_credit_bytes,
    )

    if replaces is None:
        await check_dataset_count_quota(
            db, user.id, None, admitted=quota.datasets_admitted
        )
        if preview_bytes is not None:
            incoming = quota.bytes_admitted + preview_bytes
            await check_upload_quota(db, user.id, incoming, None)
            return None
    usage = await get_user_quota_usage(db, user.id)
    if usage.storage_cap <= 0:
        return None
    credited = (
        0
        if replaces is None
        else await replacement_credit_bytes(db, replaces, owned_by=user.id)
    )
    remaining = usage.storage_cap - usage.bytes_used - quota.bytes_admitted
    return max(remaining + credited, 0)


async def _admit_staged_source(
    db: AsyncSession,
    prepared: ManifestPreparedSource,
    user: Identity,
    request: Request,
    *,
    file_path: str,
    replaces: uuid.UUID | None,
    quota: _ManifestQuotaReservation,
) -> _StagedManifestSource:
    """Size a staged manifest source and admit it against live quota.

    A replacement takes the re-upload doors' credit, while the caller still
    owns the dataset: ownership is rechecked under the row lock only after
    this, and a transfer during staging must not lend the caller its bytes.
    """
    # Lazy import preserves the processing -> modules layering boundary.
    from app.modules.quota.service import (
        check_dataset_count_quota,
        check_replacement_quota,
        check_upload_quota,
        get_user_quota_usage,
    )

    incoming_bytes = await _manifest_source_size_bytes(prepared, file_path)
    if replaces is not None:
        credited = await check_replacement_quota(
            db,
            user.id,
            incoming_bytes,
            request,
            dataset_id=replaces,
            admitted=quota.bytes_admitted,
            owned_by=user.id,
        )
        charged = quota.reserve_replacement(incoming_bytes, credited)
        return _StagedManifestSource(file_path=file_path, incoming_bytes=charged)

    fresh_usage = await get_user_quota_usage(db, user.id)
    projected_bytes = fresh_usage.bytes_used + quota.bytes_admitted + incoming_bytes
    if fresh_usage.storage_cap > 0 and projected_bytes > fresh_usage.storage_cap:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Storage quota exceeded: used "
                f"{fresh_usage.bytes_used + quota.bytes_admitted} of "
                f"{fresh_usage.storage_cap} bytes (adding {incoming_bytes} bytes)"
            ),
        )

    await check_upload_quota(db, user.id, incoming_bytes, request)
    # Asked again: staging can take as long as a download, and the
    # preflight's answer is that old.
    await check_dataset_count_quota(
        db, user.id, request, admitted=quota.datasets_admitted
    )
    await enforce_limit(request, "storage_bytes", projected_bytes)

    quota.reserve(incoming_bytes=incoming_bytes, creates_dataset=True)
    return _StagedManifestSource(file_path=file_path, incoming_bytes=incoming_bytes)


async def _admit_key_dataset(db: AsyncSession, dataset: Any, user: Identity) -> None:
    """Admit the caller to the dataset a manifest key already names.

    A tenant's users share its keys, so write access alone would let a key
    someone else created steer an admin's source into that person's dataset.
    Only the dataset's owner may update or reference it through its key.
    """
    # Lazy import: processing/ must not import app.modules.catalog.* at module
    # level (layering invariant).
    from app.modules.catalog.authorization import check_dataset_write_access

    # The row may have been loaded before a transfer or a delete committed.
    try:
        await db.refresh(dataset.record, attribute_names=["created_by"])
    except InvalidRequestError as exc:
        raise key_not_owned() from exc
    if dataset.record.created_by != user.id:
        raise key_not_owned()
    try:
        await check_dataset_write_access(db, dataset, dataset.id, user)
    except HTTPException as exc:
        raise key_not_owned() from exc


async def check_manifest_upload(
    db: AsyncSession,
    user: Identity,
    request: Request,
    key: str,
    size: int,
    *,
    expected_id: str | None = None,
) -> dict | None:
    """Return the binding for a credited upload, or None for ordinary admission.

    A hint grants no rights. A presigned completion already used credit, so
    it must still name the same writable raster, even with room for a create.

    A retry may upload while its first replacement is running. Only apply
    has the full entry to decide whether it matches the queued job.
    """
    from app.modules.quota.service import check_replacement_quota

    in_flight = await latest_in_flight_manifest_job(db, key)
    if in_flight is not None:
        dataset = await active_replacement_dataset(db, in_flight, user.id)
    else:
        completed = await latest_completed_manifest_job(db, key)
        dataset = completed[1] if completed else None
    try:
        if dataset is None or (
            expected_id is not None and str(dataset.id) != expected_id
        ):
            raise key_not_owned()
        await _admit_key_dataset(db, dataset, user)
        if dataset.record.record_type != "raster_dataset":
            raise key_not_owned()
        _refuse_publish_key_irreversible_replace(db, dataset)
    except (ManifestSourceError, HTTPException) as exc:
        if expected_id is not None:
            raise HTTPException(
                status_code=409, detail=UPLOAD_SOURCE_UNAVAILABLE
            ) from exc
        return None
    credit = await check_replacement_quota(
        db, user.id, size, request, dataset_id=dataset.id, owned_by=user.id
    )
    if not credit:
        return {}
    return {MANIFEST_UPLOAD_CREDIT_FIELD: upload_credit(key, dataset.id)}


def _skip_result_for_in_flight(
    dataset: ManifestDataset, job: IngestJob
) -> ManifestApplyEntryResult:
    return ManifestApplyEntryResult(
        dataset_key=dataset.key,
        action="skip",
        job_id=job.id,
        dataset_id=job.dataset_id,
        message="Manifest dataset apply is already queued or running.",
    )


async def _classify_dataset(
    db: AsyncSession,
    entry: ManifestDataset,
    user: Identity,
    *,
    dry_run: bool = False,
    fields: ManifestEntryFields | None = None,
) -> tuple[str, ManifestPreparedSource | None, IngestJob | None, object | None, str]:
    fingerprint = manifest_dataset_fingerprint(entry)
    if not entry.sources:
        raise ManifestSourceError("Manifest dataset has no sources")
    # A dry run must judge the workflow extension's statuses and CRS too.
    intended_status(entry)
    crs_refusal = await unknown_srid_refusal(
        db,
        parse_manifest_crs(entry.metadata.crs if entry.metadata else None),
        field="metadata.crs",
    )
    if crs_refusal:
        raise ManifestSourceError(crs_refusal)
    # Version 2 acts on a visibility refusal only for an entry that writes.
    # Version 1 gates the visibility implied by its intent.
    from app.modules.catalog.authorization import check_public_visibility_allowed

    requested = (
        publication_to_catalog_fields(entry.publication)[0]
        if fields is None
        else entry.visibility
    )
    try:
        await check_public_visibility_allowed(db, user, requested)
    except HTTPException as exc:
        if fields is None or exc.status_code != 403:
            raise
        fields.may_set_public = False
    prepared = await prepare_manifest_source(db, entry, user)
    await _validate_prepared_source(db, prepared)
    await _authorize_prepared_source(
        db, prepared, user, names_upload=fields is not None
    )

    # From here to the reservation commit is one locked critical section on
    # this key, and nothing inside it may touch the network. The SSRF
    # validation above is deliberately outside it.
    await lock_manifest_key(db, entry.key)
    if not dry_run and not entry.create_only:
        # Previews and create-only entries leave even an abandoned reservation
        # alone until the stale-job sweep settles it.
        await expire_stale_manifest_reservations(db, entry.key)

    in_flight = await latest_in_flight_manifest_job(db, entry.key)
    completed = (
        await latest_completed_manifest_job(db, entry.key)
        if in_flight is None
        else None
    )
    job, existing = completed if completed else (in_flight, None)
    if entry.create_only and job is not None:
        # Fetched datasets still require access checks. Refuse owners and
        # non-owners alike before any write so the response reveals only
        # that the key is in use.
        with suppress(ManifestEntryRefused):
            if existing is not None:
                await _admit_key_dataset(db, existing, user)
            elif job.created_by == user.id:
                await _admit_job_dataset(db, job, user)
        raise dataset_key_in_use()
    upload = prepared.upload
    if upload is not None and upload.credit is not None:
        if in_flight is not None:
            existing = await active_replacement_dataset(db, in_flight, user.id)
        if existing is None or upload.credit != upload_credit(entry.key, existing.id):
            raise ManifestSourceError(UPLOAD_SOURCE_UNAVAILABLE)
        await _admit_key_dataset(db, existing, user)
        _refuse_unreplaceable_update(db, entry, existing, prepared, fields)

    action, publication = classify_entry(
        entry, fingerprint, user, fields, job, in_flight=in_flight is not None
    )
    if (
        action == "update"
        and fields is not None
        and completed is not None
        and await same_raster_for_publish_key(db, entry, prepared, job, existing)
    ):
        action = "share"
    entry.publication = publication
    return action, prepared, job, existing, fingerprint


async def _admit_refresh_run(
    db: AsyncSession, job: IngestJob, dataset_id: uuid.UUID, user: Identity
) -> None:
    """Take the dataset's one active-run slot for this update, then its
    catalog rows, the order a re-upload commit takes them in.

    Raises ``DatasetBusyError`` while the dataset has another active run or
    another writer holds its catalog rows past the lock budget;
    ``WriteAccessRevoked`` when the caller has lost the dataset, or is no
    longer the admin a raw seed source needs; and ``ManifestSourceError``
    when the dataset has passed to another owner. ``trigger`` is ``api``.
    """
    from app.modules.catalog.authorization import lock_dataset_rows_for_write

    raw_source = bool((job.user_metadata or {}).get(ADMITTED_RAW_SOURCE_METADATA_KEY))
    dataset = await get_processing_port().get_dataset(db, dataset_id)
    if dataset is None:
        raise ManifestSourceError(
            "The dataset this entry updates was deleted while its source was "
            "being staged."
        )
    await create_pending_run(
        db,
        dataset_id=dataset_id,
        origin_kind="upload",
        trigger="api",
        triggered_by=user.id,
        ingest_job_id=job.id,
        feature_count_before=dataset.feature_count,
    )
    try:
        await lock_dataset_rows_for_write(db, dataset)
    except CatalogLockConflict as exc:
        raise DatasetBusyError(str(exc)) from exc
    except HTTPException as exc:
        raise WriteAccessRevoked from exc
    # Rechecked under the lock: the owner and the binding may have changed
    # while the source was being staged, and a key stays its owner's alone.
    await db.refresh(dataset, attribute_names=["source_format"])
    await db.refresh(dataset.record, attribute_names=["created_by"])
    if dataset.record.created_by != user.id:
        raise key_not_owned()
    try:
        _refuse_publish_key_irreversible_replace(db, dataset)
    except HTTPException as exc:
        raise ManifestSourceError(exc.detail["message"]) from exc
    if raw_source and "admin" not in await get_processing_port().get_user_roles(
        db, user
    ):
        raise WriteAccessRevoked


async def _lock_rows_to_share(db: AsyncSession, dataset: Any, user: Identity) -> None:
    """Take the dataset's catalog rows for a sharing update and judge the
    caller again under them, owner included, as ``_admit_refresh_run`` does."""
    from app.modules.catalog.authorization import lock_dataset_rows_for_write

    try:
        await lock_dataset_rows_for_write(db, dataset)
    except CatalogLockConflict as exc:
        raise DatasetBusyError(str(exc)) from exc
    except HTTPException as exc:
        raise WriteAccessRevoked from exc
    await db.refresh(dataset.record, attribute_names=["created_by"])
    if dataset.record.created_by != user.id:
        raise key_not_owned()


async def _fail_unqueued_job(job: IngestJob, exc: BaseException) -> None:
    """Fail a staged job the queue never took, and the run admitted with it.

    The job ledger fails the run only when the job write lands: a miss means
    a worker or a cancel owns both rows, and a run the worker claimed must
    stay its own.
    """
    await settle_ingest_job_failed(
        job, exc, message_prefix="Failed to queue manifest job"
    )


async def _queue_reupload_job(
    db: AsyncSession,
    job: IngestJob,
    dataset_id: uuid.UUID,
    user: Identity,
    prepared: ManifestPreparedSource,
) -> None:
    port = get_catalog_port()
    if prepared.file_type == "raster":
        # Under a name earlier workers lack: their raster replacement skips
        # the manifest's record fields.
        from app.processing.ingest.tasks import reupload_manifest_raster

        task = reupload_manifest_raster
    elif is_version_2(job.user_metadata or {}):
        task = port.manifest_v2_reupload_task()
    else:
        task = port.reupload_file_task()
    file_path = job.file_path
    if not file_path:
        raise ManifestSourceError("Manifest reupload job is missing file_path")

    async def _defer_reupload() -> None:
        await defer_async_with_tenant(
            task,
            job_id=str(job.id),
            attempt_id=str(job.attempt_id),
            dataset_id=str(dataset_id),
            file_path=file_path,
            user_id=str(user.id),
        )

    await defer_with_orphan_guard(
        _defer_reupload,
        rollback=lambda exc: _fail_unqueued_job(job, exc),
        db=db,
        job=job,
    )


def _refuse_publish_key_irreversible_replace(
    db: AsyncSession, existing_dataset
) -> None:
    # A replaced raster keeps no previous version. A vector update replaces the
    # source binding, and a restore can bring back only an upload's or a drawn
    # layer's.
    if existing_dataset.record.record_type == "raster_dataset":
        refuse_publish_key(db, "A publish key can't replace a raster dataset")
    origin = classify_origin(
        existing_dataset.source_format, existing_dataset.record.record_type
    )
    if origin not in ("upload", "created"):
        refuse_publish_key(
            db, "A publish key can't replace a dataset bound to a remote origin"
        )


def _refuse_unreplaceable_update(
    db: AsyncSession,
    dataset: ManifestDataset,
    existing_dataset,
    prepared: ManifestPreparedSource,
    fields: ManifestEntryFields | None,
) -> None:
    """Refuse an update whose source can't replace the dataset's data, or one
    a publish key may not make. A version 2 raster refusal is error A054."""
    _validate_existing_dataset_update(existing_dataset, prepared)
    try:
        _refuse_publish_key_irreversible_replace(db, existing_dataset)
    except HTTPException as exc:
        if fields is None or prepared.file_type != "raster":
            raise ManifestSourceError(exc.detail["message"]) from exc
        raise ManifestEntryRefused([raster_not_replaced_message(dataset)]) from exc


class _RegisteredTableRefused(ManifestSourceError):
    """An update over a table the operator registered, refused with the
    code the worker and the other doors refuse it with."""

    code = registered_table_reupload_refusal().code

    def __init__(self, *, coded: bool) -> None:
        super().__init__(REGISTERED_TABLE_REUPLOAD_MESSAGE)
        if coded:
            self.messages = [
                ManifestMessage(
                    code=OTHER_REFUSAL,
                    severity="error",
                    message=REGISTERED_TABLE_REUPLOAD_MESSAGE,
                )
            ]


async def _refuse_registered_table(
    db: AsyncSession, existing_dataset, fields: ManifestEntryFields | None
) -> None:
    """Refuse an update whose dataset reads a table the operator registered,
    which the worker would refuse once the source is fetched."""
    schema = tenant_data_schema(current_tenant_var.get())
    if await operator_owns_live_relation(db, existing_dataset, schema=schema):
        raise _RegisteredTableRefused(coded=fields is not None)


def _job_metadata(
    db: AsyncSession,
    dataset: ManifestDataset,
    prepared: ManifestPreparedSource,
    fingerprint: str,
    user: Identity,
    fields: ManifestEntryFields | None,
    dataset_id: uuid.UUID | None,
) -> dict[str, object]:
    from app.modules.catalog.authorization import admitted_public_visibility

    # What this entry's restricted-public gate decided, not a later read.
    admitted = admitted_public_visibility(db, user.id)
    return {
        **entry_job_metadata(
            db,
            dataset,
            prepared,
            fingerprint,
            fields,
            dataset_id,
            admitted_public=admitted,
        )
    }


async def _reserve_entry(
    db: AsyncSession,
    dataset: ManifestDataset,
    prepared: ManifestPreparedSource,
    fingerprint: str,
    user: Identity,
    *,
    dataset_id: uuid.UUID | None,
    quota: _ManifestQuotaReservation,
    fields: ManifestEntryFields | None = None,
) -> _ReservedEntry:
    """Commit this key's claim, and everything staging needs, in one transaction.

    The row goes in before the fetch, so a retry during the download
    sees `skip_in_flight`. The commit releases the key lock and the connection.
    """
    quota_byte_limit = await _preflight_quota(
        db, user, replaces=dataset_id, quota=quota
    )
    max_size_bytes = await _upload_max_size_bytes(db)

    metadata: dict[str, object] = {
        **_job_metadata(db, dataset, prepared, fingerprint, user, fields, dataset_id),
        **downloading_stage_marker(),
    }

    # `running`, not `pending`: a pending row with no file_path and no queue
    # task is reapable by four actors while its source downloads; the lease is
    # not. An upload's own row is the reservation, keeping its file attributed.
    if prepared.kind == "upload":
        job = await claim_upload_source(
            db, prepared, user, metadata, dataset_id=dataset_id
        )
    else:
        job = ledger.create(
            db,
            created_by=user.id,
            status="running",
            dataset_id=dataset_id,
            source_filename=prepared.source_filename,
            source_layer=prepared.source_layer,
            user_metadata=metadata,
        )
    try:
        await db.flush()
        await _commit_reservation(db)
    except BaseException as exc:
        # A cancellation is not a failure to recover from. The durable row is
        # reconciled either way, but staging must not run on through a
        # shutdown, so only an ordinary exception continues.
        adopted = await _adopt_committed_reservation(
            db, job, exc, adopt=isinstance(exc, Exception)
        )
        if adopted is None:
            raise
        job = adopted
    return _ReservedEntry(
        job=job,
        prepared=prepared,
        dataset_id=dataset_id,
        max_size_bytes=max_size_bytes,
        quota_byte_limit=quota_byte_limit,
    )


async def _adopt_committed_reservation(
    db: AsyncSession, job: IngestJob, exc: BaseException, *, adopt: bool = True
) -> IngestJob | None:
    """Reconcile a reservation whose write was durable but unacknowledged.

    Returns the row when this request may go on using it: running, at this
    claim's own attempt. None when the caller must re-raise; either way the key
    is not left held. ``adopt`` is False for a cancellation, which releases the
    landed row instead.
    """
    job_id, attempt_id = job.id, job.attempt_id
    adopted: IngestJob | None = None

    async def _read_back() -> None:
        nonlocal adopted
        row = await db.get(IngestJob, job_id, populate_existing=True)
        ours = row is not None and row.attempt_id == attempt_id
        adopted = row if ours and row.status == "running" else None

    await _settle_under_reset(db, job, _read_back, job_id=job_id, attempt_id=attempt_id)
    if adopted is not None and adopt:
        return adopted
    set_committed_value(job, "attempt_id", attempt_id)  # the read-back may not be ours
    await _fail_reservation(db, job, exc)
    return None


async def _commit_reservation(db: AsyncSession) -> None:
    """The commit that publishes the reservation, as a named seam.

    Named so a test can make it durable-but-raising, a shape a real session
    can't be asked for directly.
    """
    await db.commit()


async def _commit_staged_bind(db: AsyncSession) -> None:
    """The commit that publishes the staging bind, as a named seam.

    Named so a test can make it durable-but-raising. Production is exactly
    ``db.commit()``.
    """
    await db.commit()


async def _settle_under_reset(
    db: AsyncSession,
    job: IngestJob,
    body: Callable[[], Awaitable[None]],
    *,
    job_id: uuid.UUID,
    attempt_id: uuid.UUID | None = None,
) -> bool:
    """Run every statement of one settlement on a session that was just reset.

    Returns whether an attempt committed. The body is fenced so one
    reset-and-retry, needed because any statement can find the transaction
    unusable, lands nothing twice.
    """
    # Pinned once, never re-read. A retry can rotate the token between the two
    # attempts, and a reset reloads the new one, so the retry body would settle
    # a fresh attempt for the previous attempt's error.
    pinned_attempt = attempt_id or getattr(job, "attempt_id", None)
    for attempt in (1, 2):
        await reset_session_for_settlement(job, db=db)
        if sa_inspect(job, raiseerr=False) is not None:
            # The reset reloads the job, but a failed reload must not leave the
            # body reading an expired id.
            set_committed_value(job, "id", job_id)
            set_committed_value(job, "attempt_id", pinned_attempt)
        try:
            await body()
            await db.commit()
            return True
        except Exception:  # broad: any database error is a reset-and-retry
            if attempt == 2:
                log.exception("Could not settle a manifest job", job_id=str(job_id))
                await db.rollback()
    return False


async def _fail_reservation(
    db: AsyncSession, job: IngestJob, exc: BaseException
) -> None:
    """Settle a reservation that never staged its source, freeing its key."""
    # Read before the first reset: a log line must not be what raises.
    job_id = job.id

    async def _release() -> None:
        await release_manifest_reservation(
            db, job, prefixed_failure_reason("Failed to stage manifest source", exc)
        )

    await _settle_under_reset(db, job, _release, job_id=job_id)


async def _settled_failed(db: AsyncSession, job_id: uuid.UUID) -> bool:
    """Does the row for ``job_id`` read ``failed`` on this transaction?"""
    row = (
        await db.execute(select(IngestJob.status).where(IngestJob.id == job_id))
    ).one_or_none()
    return row is not None and row.status == "failed"


async def _settle_staged_entry(
    db: AsyncSession,
    job: IngestJob,
    exc: BaseException,
    ids: tuple[uuid.UUID, uuid.UUID | None],
    *,
    prepared: ManifestPreparedSource,
    file_path: str,
) -> None:
    """Settle an entry that failed after its source was staged, then reap the copy.

    ``ids`` are the job's id and attempt, read before the failure.

    The row decides, not the exception: the two settlements fence on
    disjoint states, and read and settlement share one body.
    """
    job_id, attempt_id = ids
    # The safe default if neither attempt can read: keep the bytes, because
    # orphaned ones are reclaimable and ones a durable row names are not.
    referenced = True
    failed = False

    async def _decide_and_settle() -> None:
        nonlocal referenced, failed
        referenced = await staged_source_is_referenced(db, job_id, file_path=file_path)
        if not await release_manifest_reservation(db, job, reason):
            await _fail_unqueued_job(job, exc)
        failed = await _settled_failed(db, job_id)

    # A refusal under the catalog rows reads as one; anything else is staging.
    reason = (
        str(exc)
        if isinstance(exc, WriteAccessRevoked)
        else prefixed_failure_reason("Failed to stage manifest source", exc)
    )
    committed = await _settle_under_reset(
        db, job, _decide_and_settle, job_id=job_id, attempt_id=attempt_id
    )
    # Outside the retry: the filesystem is not part of the transaction, and an
    # HTTP download is owned by this attempt while a raw operator seed is not.
    # Only a committed settlement may reap; a failed row has no retry.
    if committed and (failed or not referenced):
        try:
            _cleanup_downloaded_source(prepared, file_path)
        except OSError:
            log.warning("Could not reap a staged manifest source", job_id=str(job_id))


async def _finalize_reserved_entry(
    db: AsyncSession,
    reserved: _ReservedEntry,
    dataset: ManifestDataset,
    user: Identity,
    request: Request,
    quota: _ManifestQuotaReservation,
) -> ManifestApplyEntryResult:
    """Stage the reserved entry's source, admit it, and queue the job."""
    job = reserved.job
    # A failed admission rolls back, which expires ``job``.
    ids = (job.id, job.attempt_id)
    prepared = reserved.prepared
    try:
        file_path = await _stage_source_if_needed(
            prepared,
            job_id=job.id,
            dry_run=False,
            max_size_bytes=reserved.max_size_bytes,
            quota_byte_limit=reserved.quota_byte_limit,
        )
        if file_path is None:
            raise ManifestSourceError("Manifest source could not be staged")
    except BaseException as exc:
        await _fail_reservation(db, job, exc)
        raise

    admitted = False
    try:
        try:
            # Stage + admit must stay under the lease with margin, so a
            # heartbeat-less running row can't be reaped mid-admit.
            async with asyncio.timeout(MANIFEST_ADMIT_MAX_SECONDS):
                staged = await _admit_staged_source(
                    db,
                    prepared,
                    user,
                    request,
                    file_path=file_path,
                    replaces=reserved.dataset_id,
                    quota=quota,
                )
                admitted = True
                if not await bind_reservation_to_staged_source(
                    db, job, file_path=file_path
                ):
                    raise ManifestSourceError(RESERVATION_LOST_MESSAGE)
                # After the bind: the job row is locked before the run insert
                # reaches the dataset row, the order a dataset delete takes.
                if reserved.dataset_id is not None:
                    await _admit_refresh_run(db, job, reserved.dataset_id, user)
                await _commit_staged_bind(db)
        except TimeoutError as exc:
            raise ManifestSourceError(
                "Manifest source did not finish admission within "
                f"{MANIFEST_ADMIT_MAX_SECONDS} seconds"
            ) from exc
    except BaseException as exc:
        if admitted:
            quota.release(
                incoming_bytes=staged.incoming_bytes,
                creates_dataset=reserved.creates_dataset,
            )
        await _settle_staged_entry(
            db, job, exc, ids, prepared=prepared, file_path=file_path
        )
        raise

    try:
        if reserved.dataset_id is None:
            await queue_ingest_job(job, str(user.id), db=db)
        else:
            await _queue_reupload_job(db, job, reserved.dataset_id, user, prepared)
    except BaseException as exc:
        quota.release(
            incoming_bytes=staged.incoming_bytes,
            creates_dataset=reserved.creates_dataset,
        )
        await _settle_staged_entry(
            db, job, exc, ids, prepared=prepared, file_path=file_path
        )
        raise

    if reserved.dataset_id is None:
        return ManifestApplyEntryResult(
            dataset_key=dataset.key,
            action="create",
            job_id=job.id,
            message="Manifest dataset ingest queued.",
        )
    return ManifestApplyEntryResult(
        dataset_key=dataset.key,
        action="update",
        job_id=job.id,
        dataset_id=reserved.dataset_id,
        message="Manifest dataset reupload queued.",
    )


def _error_result(dataset: ManifestDataset, exc: Exception) -> ManifestApplyEntryResult:
    """An entry refused by ``exc``, naming the job it waits for when the
    refusal names one."""
    message = str(exc)
    return ManifestApplyEntryResult(
        dataset_key=dataset.key,
        action="error",
        job_id=getattr(exc, "job_id", None),
        message=message,
        errors=[exc.code if isinstance(exc, _RegisteredTableRefused) else message],
        messages=getattr(exc, "messages", None),
    )


class _InFlightBusy(DatasetBusyError):
    """The key's in-flight job ``job_id`` publishes otherwise than this entry."""

    def __init__(self, job_id: uuid.UUID) -> None:
        super().__init__("The key's in-flight apply publishes otherwise than this one.")
        self.job_id = job_id


def _dataset_busy_result(
    dataset: ManifestDataset, exc: Exception
) -> ManifestApplyEntryResult:
    """The other doors' 409 ``dataset_busy``, with the code in ``errors``,
    naming the job it waits for when that is the key's own."""
    return ManifestApplyEntryResult(
        dataset_key=dataset.key,
        action="error",
        job_id=getattr(exc, "job_id", None),
        message=str(exc)
        if isinstance(exc, DataChangedDuringPublish)
        else (
            "A refresh, replacement or restore is running for this dataset. "
            "Wait for it to finish, then publish again."
        ),
        errors=["dataset_busy"],
    )


async def _admit_job_dataset(db: AsyncSession, job: IngestJob, user: Identity) -> None:
    """Admit the caller to the dataset an in-flight ``job`` replaces: it may
    have passed to another owner since the job was queued, and only its
    owner is answered for it."""
    if job.dataset_id is not None:
        named = await get_processing_port().get_dataset(db, job.dataset_id)
        if named is not None:
            await _admit_key_dataset(db, named, user)


async def _answer_in_flight(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields | None,
    job: IngestJob,
    prepared: ManifestPreparedSource,
) -> ManifestApplyEntryResult:
    """Answer an unchanged entry for the job of its key still in flight."""
    async with refusing_a_gone_replacement(db, dataset, job, fields):
        # Before the match, which judges the owner's shared maps.
        await _admit_job_dataset(db, job, user)
        matches = await in_flight_job_matches(db, user, fields, dataset, job)
    if not matches:
        raise _InFlightBusy(job.id)
    answer_as_the_job_ends(fields, dry_run=request.dry_run)
    result = _skip_result_for_in_flight(dataset, job)
    if fields is not None and prepared.upload and prepared.upload.job_id != job.id:
        result.unused_upload_id = prepared.upload.job_id
    result.mark_pending(fields.visibility if fields else None)
    await db.commit()
    return result


async def _answer_accepted_retry(
    db: AsyncSession,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields | None,
    job: IngestJob,
) -> ManifestApplyEntryResult:
    """Answer a held run's submitter for the job that accepted it, with what
    that job publishes. The submitter must still own the dataset, as the
    job's creator must; publish permissions are not judged again."""
    async with refusing_a_gone_replacement(db, dataset, job, fields):
        await _admit_job_dataset(db, job, user)
        visibility = await settle_accepted_retry(db, fields, dataset, job)
    result = _skip_result_for_in_flight(dataset, job)
    result.mark_pending(visibility)
    await db.commit()
    return result


async def _answer_completed(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields | None,
    prepared: ManifestPreparedSource,
    fingerprint: str,
    completed_job: IngestJob,
    existing_dataset: Any,
    *,
    without_data: bool,
) -> ManifestApplyEntryResult | None:
    """Answer an entry whose data matches its key's last import: unchanged,
    with the sharing it names put back if GeoLens changed it since and
    message A053 if GeoLens changed the data, or with
    ``without_data`` its new sharing and details published without importing
    the data again. None when it must be queued as an update instead
    (``needs_import``), which an unchanged entry never is."""
    if existing_dataset is None:
        raise key_not_owned()
    await _admit_key_dataset(db, existing_dataset, user)
    if fields is not None:
        try:
            if without_data and await needs_import(
                db, dataset.key, completed_job, existing_dataset
            ):
                return None
            publish = update_sharing if without_data else restore_sharing
            answered = await publish(
                db,
                request,
                user,
                dataset,
                fields,
                prepared,
                completed_job,
                existing_dataset,
                job_metadata=lambda entry: _job_metadata(
                    db,
                    entry,
                    prepared,
                    fingerprint,
                    user,
                    fields,
                    existing_dataset.id,
                ),
                lock_rows=lambda: _lock_rows_to_share(db, existing_dataset, user),
            )
            if answered is None:
                await note_data_not_sent(
                    db, dataset, fields, completed_job, existing_dataset
                )
        except InvalidRequestError as exc:
            # Deleted since it was looked up, as ``_admit_key_dataset`` answers.
            raise key_not_owned() from exc
        if answered is not None:
            return answered
    await attach_unchanged_entry(
        db, user, fields, existing_dataset.id, dry_run=request.dry_run
    )
    result = ManifestApplyEntryResult(
        dataset_key=dataset.key,
        action="skip",
        job_id=completed_job.id,
        unused_upload_id=prepared.upload.job_id if prepared.upload else None,
        dataset_id=completed_job.dataset_id,
        message=skip_complete_message(prepared),
    )
    await db.commit()
    return result


async def _reserve_or_settle_entry(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset: ManifestDataset,
    quota: _ManifestQuotaReservation,
    http_request: Request,
    fields: ManifestEntryFields | None = None,
) -> ManifestApplyEntryResult | _ReservedEntry:
    """Answer or reserve one entry, committing to release its key lock."""
    classified = await _classify_dataset(
        db, dataset, user, dry_run=request.dry_run, fields=fields
    )
    classification, prepared, job, existing_dataset, fingerprint = classified
    if prepared is None:
        raise ManifestSourceError("Manifest source could not be prepared")

    if classification == "skip_in_flight" and job is not None:
        return await _answer_in_flight(
            db, request, user, dataset, fields, job, prepared
        )
    if classification == "skip_accepted" and job is not None:
        return await _answer_accepted_retry(db, user, dataset, fields, job)

    if classification in ("skip_complete", "share") and job is not None:
        answered = await _answer_completed(
            db,
            request,
            user,
            dataset,
            fields,
            prepared,
            fingerprint,
            job,
            existing_dataset,
            without_data=classification == "share",
        )
        if answered is not None:
            return answered
        classification = "update"

    update_dataset_id: uuid.UUID | None = None
    held: ManifestApplyEntryResult | None = None
    if classification == "update" and existing_dataset is not None:
        # Before the blocked and dry-run responses, which name the dataset.
        await _admit_key_dataset(db, existing_dataset, user)
        held = await held_entry(db, dataset, fingerprint, job, existing_dataset)
        if fields is None and await held_job_matches(
            db, held, None, {}, user=user, entry=dataset, existing=existing_dataset
        ):
            await db.commit()
            return held
        # Run after authorization (to avoid leaking another user's dataset
        # type) but before dry-run reporting, staging, or queue creation.
        _refuse_unreplaceable_update(db, dataset, existing_dataset, prepared, fields)
        await _refuse_registered_table(db, existing_dataset, fields)
        update_dataset_id = existing_dataset.id
        await judge_update(
            db,
            user,
            fields,
            dataset,
            job,
            existing_dataset,
            metadata=_job_metadata(
                db, dataset, prepared, fingerprint, user, fields, update_dataset_id
            ),
            dry_run=request.dry_run,
        )

    await decide_publication(db, fields, dataset, existing_dataset)
    await resolve_entry_collection(db, dataset, user, fields, dry_run=request.dry_run)
    await resolve_entry_groups(db, dataset, user, fields, existing_dataset)
    # Matched before the dry run's A057, which then judges the groups an
    # Accept leaves.
    held_matches = fields is not None and await held_job_matches(
        db,
        held,
        fields,
        _job_metadata(
            db, dataset, prepared, fingerprint, user, fields, update_dataset_id
        ),
        user=user,
        entry=dataset,
        existing=existing_dataset,
    )
    if held_matches:
        if request.dry_run:
            note_more_visible(dataset, fields, existing_dataset)
        else:
            fields.word_edits_as_held(dataset, existing_dataset)
        answer_as_the_job_ends(fields, dry_run=request.dry_run)
        # The held replacement publishes what this apply just decided.
        held.mark_pending(fields.visibility)
        await db.commit()
        return held
    refuse_used_upload(prepared)
    await refuse_a_share_its_job_refuses(
        db,
        user,
        dataset,
        fields,
        existing_dataset if update_dataset_id is not None else None,
        _job_metadata(
            db, dataset, prepared, fingerprint, user, fields, update_dataset_id
        ),
    )
    reserves_update = classification == "update" and update_dataset_id is not None
    if classification != "create" and not reserves_update:
        raise ManifestSourceError("Manifest dataset could not be classified")

    upload = prepared.upload
    credited = None
    if upload and reserves_update and (request.dry_run or upload.credit is not None):
        from app.modules.quota.service import check_replacement_quota

        credited = await check_replacement_quota(
            db,
            user.id,
            upload.size_bytes,
            http_request,
            dataset_id=update_dataset_id,
            owned_by=user.id,
            admitted=quota.bytes_admitted,
        )

    if request.dry_run:
        note_more_visible(dataset, fields, existing_dataset)
        if classification == "create":
            size = upload.size_bytes if upload else None
            await _preflight_quota(
                db, user, replaces=None, quota=quota, preview_bytes=size
            )
            await db.commit()
            quota.reserve(incoming_bytes=size or 0, creates_dataset=True)
            return ManifestApplyEntryResult(
                dataset_key=dataset.key,
                action="create",
                message="Manifest dataset would be created.",
            )
        await db.commit()
        if upload and credited is not None:
            quota.reserve_replacement(upload.size_bytes, credited)
        return ManifestApplyEntryResult(
            dataset_key=dataset.key,
            action="update",
            dataset_id=update_dataset_id,
            message="Manifest dataset would be updated.",
        )

    return await _reserve_entry(
        db,
        dataset,
        prepared,
        fingerprint,
        user,
        dataset_id=update_dataset_id,
        quota=quota,
        fields=fields,
    )


async def _run_entry(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset: ManifestDataset,
    http_request: Request,
    quota: _ManifestQuotaReservation,
) -> ManifestApplyEntryResult:
    fields = ManifestEntryFields.of(request, dataset)
    outcome = await _reserve_or_settle_entry(
        db, request, user, dataset, quota, http_request, fields
    )
    if not isinstance(outcome, ManifestApplyEntryResult):
        outcome = await _finalize_reserved_entry(
            db, outcome, dataset, user, http_request, quota
        )
    return report_entry(fields, outcome)


async def _run_entries(
    db: AsyncSession,
    request: ManifestApplyRequest,
    caller: Identity,
    http_request: Request,
) -> list[ManifestApplyEntryResult]:
    """One result per dataset entry; an entry's failure is its own."""
    results: list[ManifestApplyEntryResult] = []
    quota = _ManifestQuotaReservation()
    for dataset in request.datasets:
        try:
            results.append(
                await _run_entry(
                    db,
                    request,
                    caller,
                    dataset,
                    http_request,
                    quota,
                )
            )
        except (ManifestSourceError, ValueError, HTTPException) as exc:
            # Also the release of this key's advisory lock, for an entry that
            # raised while still holding it.
            await db.rollback()
            results.append(_error_result(dataset, exc))
        except DatasetBusyError as busy:
            await db.rollback()
            results.append(_dataset_busy_result(dataset, busy))
        except Exception as exc:  # broad: per-entry isolation — any unexpected failure is recorded as that entry's error
            await db.rollback()
            # A row lock that timed out or deadlocked: applying again works.
            answer = _error_result
            if is_lock_conflict(exc):
                log.warning("Manifest entry hit a lock conflict", key=dataset.key)
                answer = _dataset_busy_result
            results.append(answer(dataset, exc))
    return results


async def apply_manifest(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    http_request: Request,
) -> ManifestApplyResponse:
    """Apply a manifest payload through existing ingest/reupload queues."""
    # AsyncSession.rollback() expires ORM instances; a snapshot outside that
    # lifecycle keeps a rejected entry from triggering a synchronous lazy load
    # (MissingGreenlet) in the next entry's auth check.
    caller = IdentitySnapshot.of(user, session=True)

    async def publishable() -> set[str]:
        # Judging an entry settles its publication in place, and the apply has
        # to settle it again from what was sent.
        trial = request.model_copy(update={"dry_run": True}, deep=True)
        checked = await _run_entries(db, trial, caller, http_request)
        maps = await run_manifest_maps(db, trial, caller, checked, http_request)
        return {result.map_key for result in maps or () if result.action != "error"}

    async with maps_narrowed_first(
        db, request, caller, http_request, publishable
    ) as narrowed:
        results = await _run_entries(db, request, caller, http_request)
    for result in results:
        result.messages = (
            (result.messages or []) if request.manifest_version == "2" else None
        )
    maps = await run_manifest_maps(db, request, caller, results, http_request)
    note_maps_narrowed_first(maps, narrowed)
    if request.manifest_version == "2":
        await describe_results(db, request, caller, http_request, results, maps)
    return ManifestApplyResponse(
        accepted=any(r.action != "error" for r in [*results, *(maps or ())]),
        dry_run=request.dry_run,
        results=results,
        maps=maps,
    )
