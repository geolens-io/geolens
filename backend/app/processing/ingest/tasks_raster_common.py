"""Shared building blocks for the raster ingest and raster replace tasks."""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from collections.abc import Iterable
from enum import StrEnum
from typing import Any

import structlog
from sqlalchemy import select, text

from app.core.geo import crs_columns
from app.platform.dataset_origin import KEEP, SourceBinding, restamp
from app.platform.jobs.models import UNPUBLISHED_STORAGE_KEYS_FIELD
from app.processing.raster.probe import RasterProbeError, inspect_raster
from app.platform.storage.titiler_url import resolve_current_storage_key


# Human-readable label per uploaded extension, used only to phrase the
# friendly "could not open" message below.
_RASTER_FORMAT_LABELS: dict[str, str] = {
    ".tif": "GeoTIFF (.tif)",
    ".tiff": "GeoTIFF (.tiff)",
    ".vrt": "VRT (.vrt)",
}


def _friendly_raster_open_failure_message(original_filename: "str | None") -> str:
    """User-facing text for a raster source ``rasterio.open`` open-time failure.

    Built from ``original_filename`` alone, never the staging path or the raw
    rasterio message, so it can't leak the `/app/staging/<uuid>_...` path
    rasterio/GDAL echoes back on any open-time failure. Every such failure
    (unrecognized format, truncated IFD, missing file, permission error)
    reads the same to the uploader.
    """
    name = os.path.basename(original_filename) if original_filename else None
    suffix = os.path.splitext(name)[1].lower() if name else ""
    format_label = _RASTER_FORMAT_LABELS.get(suffix, "raster")
    if name:
        return (
            f"Could not open '{name}' as a raster dataset — the file may be "
            f"corrupt, incomplete, or not a valid {format_label} file."
        )
    return (
        "Could not open the uploaded file as a raster dataset — it may be "
        "corrupt, incomplete, or not a valid raster file."
    )


def inspect_source_raster(
    file_path: str,
    *,
    original_filename: "str | None" = None,
    expected_compression: str | None = None,
) -> dict:
    """``inspect_raster`` on a staged upload, refusing with a message of ours.

    Refuses a file that holds more than one image. The refusal lands in
    ``IngestJob.error_message``, so it names the upload by
    ``original_filename`` alone: never the staging path, and nothing the
    probe read.
    """
    try:
        inspection = inspect_raster(
            file_path, expected_compression=expected_compression
        )
    except RasterProbeError as exc:
        structlog.get_logger().warning(
            "raster source probe failed",
            kind=exc.kind,
            original_filename=original_filename,
        )
        if exc.kind == "open":
            raise ValueError(
                _friendly_raster_open_failure_message(original_filename)
            ) from None
        raise ValueError(str(exc)) from None
    # GDAL opens only the first image, and a lossless conversion lets the
    # upload be deleted, so importing would silently drop the rest.
    images = inspection["metadata"].get("subdataset_count", 0)
    if images > 1:
        name = os.path.basename(original_filename) if original_filename else None
        subject = f"'{name}'" if name else "The uploaded file"
        raise ValueError(
            f"{subject} holds {images} images (TIFF pages, a thumbnail page "
            "included, or subdatasets), so it was not imported: save each image "
            "you need as its own file and upload it on its own."
        )
    return inspection


def _is_manifest_vrt_job(job: Any) -> bool:
    """Return true when a raster queue job represents a manifest VRT source."""
    metadata = job.user_metadata or {}
    source_filename = (job.source_filename or "").lower()
    return metadata.get("manifest_source_type") == "vrt" or source_filename.endswith(
        ".vrt"
    )


def _reject_raw_vrt_job(source_filename: str | None) -> None:
    """Worker-side backstop for jobs created outside current HTTP routes."""
    if (source_filename or "").lower().endswith(".vrt"):
        raise ValueError(
            "Standalone VRT ingest is not supported; managed VRTs must be "
            "created from catalog-tracked raster sources"
        )


def _enforce_strict_cog(
    inspection: dict,
    *,
    is_manifest_vrt: bool,
    strict_cog: bool,
) -> None:
    """Strict-mode COG gate.

    When the user opted in via ``RasterCommitRequest.strict_cog=True``,
    rejects non-COG TIFFs instead of silently converting them via
    ``check_and_prepare_cog``. Manifest-VRT jobs are excluded: a VRT is XML,
    so the compliance check would fail for unrelated reasons.
    ``inspection`` was checked against the requested compression. Raises
    ``ValueError`` with the compliance reason.
    """
    if not strict_cog or is_manifest_vrt:
        return

    if not inspection["compliant"]:
        raise ValueError(
            f"Strict-COG mode rejected upload: {inspection['compliance_reason']}. "
            "Disable strict_cog or upload a COG-compliant TIFF."
        )


async def create_raster_dataset(
    session,
    *,
    meta: dict,
    source_sha256: str,
    asset_sha256: str,
    cog_status: str,
    cog_size: int,
    source_filename: str | None,
    created_by: uuid.UUID,
    title: str,
    summary: str | None,
    visibility: str,
    record_status: str = "published",
    original_srid: int | None = None,
    dataset_id: uuid.UUID | None = None,
) -> tuple:
    """Create Record + Dataset + RasterAsset records for a raster ingest.

    ``meta`` describes the converted COG, the file this dataset will serve.
    ``original_srid`` is the one value that must describe the upload
    instead, so the caller reads it off the source and passes it in.

    ``dataset_id`` lets the caller decide the id before this transaction
    opens: the object keys the tail is about to write embed it, and naming
    them on the durable job row needs the id while that row is still
    writable. None leaves the id to the database.

    Returns (record, dataset, raster_asset).
    """
    from sqlalchemy import func

    from app.platform.extensions import get_processing_port
    from app.processing.raster.models import RasterAsset

    _port = get_processing_port()
    Dataset = _port.get_dataset_orm_class()
    Record = _port.get_record_orm_class()

    # The authoritative count and byte caps, checked in the transaction that
    # inserts the Record (the upload-time pre-check is not atomic) and
    # recounted under the per-user advisory lock, so concurrent raster
    # uploads can't overshoot max_storage_bytes_per_user.
    from app.modules.quota.service import (
        reserve_dataset_slot,
        reserve_storage_bytes,
    )

    await reserve_dataset_slot(session, created_by)
    await reserve_storage_bytes(session, created_by, cog_size)

    # Like the vector ingest path (`create_dataset` in
    # datasets/domain/service_create.py), a raster commits to `published` by
    # default: a `draft` raster fails the anonymous public tile-access check
    # (`_resolve_raster_access` in tiles/router.py) on every tile fetch.
    record = Record(
        title=title,
        summary=summary,
        record_type="raster_dataset",
        visibility=visibility,
        record_status=record_status,
        # Without created_by a raster record is invisible to the per-user
        # quota count and owner checks.
        created_by=created_by,
        updated_by=created_by,
    )
    if meta.get("bbox_wkt"):
        record.spatial_extent = func.ST_GeomFromText(meta["bbox_wkt"], 4326)
    session.add(record)
    await session.flush()

    table_name = f"raster_{record.id.hex[:16]}"
    dataset = Dataset(
        **({"id": dataset_id} if dataset_id is not None else {}),
        record_id=record.id,
        table_name=table_name,
        source_filename=source_filename,
        srid=meta.get("epsg"),
        # The SRID the uploaded file declared, which under a `srid_override`
        # is not the one the COG carries; the replace tail draws the same line.
        original_srid=original_srid,
        # Every creation path stamps this (see create_dataset), or new rows
        # would report null where backfilled ones don't. A Python value, not
        # func.now(): a SQL expression leaves the attribute expired and the
        # next read lazy-loads.
        last_refreshed_at=datetime.now(timezone.utc),
    )
    # A raster dataset is the COG; the pre-conversion upload is transient, so
    # the origin is the uploaded file with no remote URI. file_hash is the
    # caller's source_sha256, as in the replace tail's call in
    # tasks_raster_swap.py.
    restamp(
        dataset,
        SourceBinding.upload(
            "geotiff", filename=source_filename, file_hash=source_sha256
        ),
        contacted_at=None,
        refreshed_at=KEEP,
    )
    session.add(dataset)
    await session.flush()

    nodata_val = meta.get("nodata")
    nodata_str = str(nodata_val) if nodata_val is not None else None

    raster_asset = RasterAsset(
        dataset_id=dataset.id,
        asset_uri="",  # updated after storage put
        sha256=asset_sha256,
        size_bytes=cog_size,
        driver=meta.get("driver"),
        storage_backend="local",
        ingested_at=datetime.now(timezone.utc),
        **crs_columns(meta),
        epsg=meta.get("epsg"),
        band_count=meta.get("band_count"),
        dtype=meta.get("dtype"),
        nodata=nodata_str,
        res_x=meta.get("res_x"),
        res_y=meta.get("res_y"),
        width=meta.get("width"),
        height=meta.get("height"),
        compression=meta.get("compression"),
        source_sha256=source_sha256,
        cog_status=cog_status,
        band_info=meta.get("band_info"),
        is_rotated=meta.get("is_rotated", False),
        is_dem=meta.get("is_dem_candidate", False),
    )
    session.add(raster_asset)
    await session.flush()

    return record, dataset, raster_asset


# Media types for the STAC-aligned dataset_assets rows.
_COG_MEDIA_TYPE = "image/tiff; application=geotiff; profile=cloud-optimized"
_VRT_MEDIA_TYPE = "application/x-vrt+xml"
_PNG_MEDIA_TYPE = "image/png"


def _build_dataset_asset_rows(
    *,
    dataset_id: uuid.UUID,
    cog_key: str,
    ql256_key: str,
    ql512_key: str,
    cog_size: int | None,
    is_manifest_vrt: bool,
) -> list[dict]:
    """Build STAC-aligned ``dataset_assets`` rows for a freshly ingested raster.

    ``dataset_assets`` feeds the search/STAC/OGC asset output, so these rows
    are what advertises a raster's STAC item assets. They use
    ``DatasetAsset``'s stable keys:

      - ``data`` / ``vrt``: the primary COG (or VRT) source
      - ``thumbnail``: 256px quicklook
      - ``overview``: 512px quicklook

    hrefs are storage-relative keys; ``resolve_asset_url`` turns them into
    presigned/public URLs at read time (or omits them on local storage).
    """
    primary_key = "vrt" if is_manifest_vrt else "data"
    primary_media = _VRT_MEDIA_TYPE if is_manifest_vrt else _COG_MEDIA_TYPE
    primary_title = (
        "GDAL Virtual Raster" if is_manifest_vrt else "Cloud-Optimized GeoTIFF"
    )

    rows: list[dict] = [
        {
            "dataset_id": dataset_id,
            "key": primary_key,
            "href": cog_key,
            "media_type": primary_media,
            "title": primary_title,
            "roles": ["data"],
            "size_bytes": cog_size,
        },
        {
            "dataset_id": dataset_id,
            "key": "thumbnail",
            "href": ql256_key,
            "media_type": _PNG_MEDIA_TYPE,
            "title": "Quicklook (256px)",
            "roles": ["thumbnail"],
        },
        {
            "dataset_id": dataset_id,
            "key": "overview",
            "href": ql512_key,
            "media_type": _PNG_MEDIA_TYPE,
            "title": "Quicklook (512px)",
            "roles": ["overview"],
        },
    ]
    return rows


def _resolve_managed_raster_storage_keys(
    cog_key: str,
    quicklook_256_key: str,
    quicklook_512_key: str,
) -> tuple[str, str, str]:
    """Resolve logical raster asset keys for the active tenant.

    The returned keys are provider-facing. Catalog ``asset_uri`` fields retain
    the logical inputs. Hosted workers fail closed when their tenant context
    is absent; single-tenant workers receive each input byte-for-byte.
    """
    return (
        resolve_current_storage_key(cog_key),
        resolve_current_storage_key(quicklook_256_key),
        resolve_current_storage_key(quicklook_512_key),
    )


async def _cleanup_orphaned_storage_keys(keys: list[str], *, job_id: str) -> list[str]:
    """Best-effort delete storage keys written before a failed/rolled-back commit.

    Raster ingest puts COG and quicklook bytes to storage before the
    terminal DB commit. If the commit (or a later step) fails, the dataset
    row rolls back and ``delete_dataset`` never runs, orphaning the bytes;
    this reaps exactly the keys that were written. Failures are swallowed so
    cleanup never masks the original ingest error. Returns the keys it could
    not delete.
    """
    from app.platform.storage import get_storage

    try:
        storage = get_storage()
    except Exception:  # broad: storage may be unavailable; nothing to clean then
        return list(keys)
    failed: list[str] = []
    for key in keys:
        try:
            await storage.delete(key)
        except Exception:  # broad: best-effort per-key cleanup, keep going
            failed.append(key)
            structlog.get_logger().warning(
                "Failed to clean up orphaned raster asset",
                job_id=job_id,
                storage_key=key,
            )
    return failed


async def publish_commit_landed(
    job_uuid: uuid.UUID,
    attempt_uuid: uuid.UUID,
    *,
    xid: str | None,
    error: BaseException,
    job_id: str,
    task: str,
) -> bool:
    """Whether a publishing commit that raised ``error`` may have landed.

    A commit whose acknowledgement is lost, to a dropped connection or a
    cancellation, may still have been applied, and reaping the objects it
    published would leave the dataset naming bytes that no longer exist. So
    only a probe that reads the transaction aborted returns False. A commit it
    reads as landed or still in progress, or cannot read at all, returns True:
    an object kept by mistake can still be removed, a deleted one can't be
    restored.

    A caller that gets True stands down, returning instead of re-raising into a
    failure handler that would write about a job that may have succeeded. It
    must not read True as success for anything that deletes, such as the
    uploader's staged original.
    """
    observation = await observe_publish_commit(
        job_uuid, attempt_uuid, xid=xid, error=error, job_id=job_id, task=task
    )
    return observation is not PublishObservation.NOT_LANDED


class PublishObservation(StrEnum):
    """What the probe says about a commit whose acknowledgement was lost."""

    LANDED = "landed"
    NOT_LANDED = "not_landed"
    # Still committing, not known, or the probe failed: the commit may land yet.
    UNKNOWN = "unknown"


# A publishing transaction's id, noted with the transaction it belongs to.
_PUBLISHING_XID = "publishing_xid"

_XACT_STATUS = text("SELECT pg_xact_status(CAST(:xid AS text)::xid8)")

# How long the probe waits out a transaction that reads in progress. A commit
# still flushing its WAL or waiting on a standby usually settles well inside it.
PUBLISH_PROBE_RETRIES = 20
PUBLISH_PROBE_RETRY_INTERVAL = 0.05


async def note_publishing_xid(session) -> None:
    """Note the id of ``session``'s transaction for the probe after its commit.

    Costs a round trip, so callers run it before the transaction's first row lock.
    """
    xid = await session.scalar(text("SELECT pg_current_xact_id()::text"))
    session.info[_PUBLISHING_XID] = (session.sync_session.get_transaction(), xid)


def publishing_xid(session) -> str | None:
    """The id noted for ``session``'s current transaction, or None."""
    noted = session.info.get(_PUBLISHING_XID)
    if noted is None or noted[0] is not session.sync_session.get_transaction():
        return None
    return noted[1]


async def observe_publish_commit(
    job_uuid: uuid.UUID,
    attempt_uuid: uuid.UUID,
    *,
    xid: str | None,
    error: BaseException,
    job_id: str,
    task: str,
    ended: str = "complete",
) -> PublishObservation:
    """Ask PostgreSQL, on a fresh session, whether transaction ``xid`` committed.

    ``pg_xact_status`` reads a transaction that is still committing, while its
    WAL flushes or it waits on a synchronous standby, as in progress, where a
    snapshot of the job row would read it as not landed. The probe asks again
    while it reads in progress, up to ``PUBLISH_PROBE_RETRIES`` times. Aborted
    is ``NOT_LANDED``. Committed is ``LANDED`` only while this attempt's job
    reads ``ended``: a failover can lose a commit and reissue its id, so a
    committed id whose job disagrees is not this commit's. Anything else, and a
    probe that fails, is ``UNKNOWN``. ``error`` is what the commit raised.
    """
    # Late bind so tests' engine patching is honored.
    import app.core.db as db_module

    from app.platform.jobs.models import IngestJob

    log = structlog.get_logger().bind(
        job_id=job_id, task=task, error=type(error).__name__
    )
    if xid is None:
        log.warning("publish_commit_probe_without_xid")
        return PublishObservation.UNKNOWN
    status = None
    try:
        async with db_module.async_session() as probe:
            outcome = await probe.scalar(_XACT_STATUS, {"xid": xid})
            for _ in range(PUBLISH_PROBE_RETRIES):
                if outcome != "in progress":
                    break
                await asyncio.sleep(PUBLISH_PROBE_RETRY_INTERVAL)
                outcome = await probe.scalar(_XACT_STATUS, {"xid": xid})
            if outcome == "committed":
                status = await probe.scalar(
                    select(IngestJob.status).where(
                        IngestJob.id == job_uuid,
                        IngestJob.attempt_id == attempt_uuid,
                    )
                )
    except BaseException:
        log.warning("publish_commit_probe_failed")
        return PublishObservation.UNKNOWN
    if outcome == "aborted":
        return PublishObservation.NOT_LANDED
    if outcome == "committed" and status == ended:
        log.warning("publish_commit_ack_lost_but_landed")
        return PublishObservation.LANDED
    log.warning("publish_commit_outcome_unknown", outcome=outcome)
    return PublishObservation.UNKNOWN


def absorb_cancellation(exc: BaseException) -> None:
    """Clear the pending cancellation a stand-down is about to stop honouring.

    A tail that observes its publish landed returns normally instead of
    re-raising, so on the cancel path it swallows the
    ``asyncio.CancelledError`` a cancel's ``abort=True`` delivers.
    Suppressing a cancellation without saying so leaves
    ``Task.cancelling()`` above zero, which a structured-concurrency parent
    reads to decide whether its own body was cancelled. Every other
    exception type is left alone; a call outside a running task is a no-op.
    """
    if not isinstance(exc, asyncio.CancelledError):
        return
    task = asyncio.current_task()
    if task is not None:
        task.uncancel()


def attempt_scoped_raster_base_key(
    dataset_id: uuid.UUID,
    attempt_id: uuid.UUID,
    asset_sha256: str,
) -> str:
    """The object prefix one replace attempt may write under.

    Keying on dataset id plus content hash alone would be deterministic
    across attempts: re-running the same upload derives the same three
    keys. ``fail_stale_jobs``'s commit both settles the dead attempt and
    releases the dataset's active-run reservation, so a replacement can be
    admitted while post-commit cleanup is still running; it would then write
    the keys the reaper is about to delete, and its own commit would land a
    ``RasterAsset`` pointing at bytes that are gone.

    Attempt fencing closes that structurally rather than by ordering: no two
    attempts can name the same object. The VRT publish path does the same
    with ``rasters/{id}/generations/{generation_id}/``, and
    ``attempt_scoped_staging_table`` with the vector tails' staging tables.

    The content hash stays in the key, so a replacement cannot overwrite the
    live asset in place.

    The first-ingest tail needs no equivalent: its keys sit under a dataset
    id generated inside the task, so a retry produces a different one.
    """
    return f"rasters/{dataset_id}/attempts/{attempt_id}/{asset_sha256}"


async def record_unpublished_storage_keys(
    job_uuid: uuid.UUID,
    attempt_uuid: uuid.UUID,
    *,
    keys: list[str],
    already_published: "Iterable[str]",
    attempt_scope: str,
    job_id: str,
    task: str,
    field: str = UNPUBLISHED_STORAGE_KEYS_FIELD,
) -> bool:
    """Persist the object keys this attempt is about to write, best effort.

    Returns whether the caller may write those objects. ``False`` means this
    attempt is definitively fenced out: the ``(job_uuid, attempt_uuid)``
    pair matched no row, because the stale sweep failed the row on a
    heartbeat timeout while this worker was merely paused (GC pause, slow
    syscall) and a retry has since minted a new attempt on the same job.
    Objects written then would be named by no durable row. An unreachable
    database or other transient failure still returns ``True``: nothing
    there proves this attempt is gone, and refusing the ingest over it would
    trade a possible leak for a certain failure.

    One JSONB write, committed on its own session before the publishing
    transaction opens, so the keys are nameable after the process is gone.
    A caller's local list of written keys dies with a SIGKILL or OOM, and
    the objects sit under a dataset id that rolls back with the transaction,
    so no row, ``delete_dataset`` reap or staging reconciler (``staging/``
    only) could name them again; the job sweep reaps what this records.
    Logical keys (never tenant-resolved), so the sweep resolves them in its
    own tenant context, as it does for ``_staged_presigned_keys``.

    ``already_published``, what the live asset names, is subtracted here
    rather than at either call site. A replace whose conversion reproduces
    the published COG byte for byte derives the same ``asset_sha256``, so
    the keys this attempt intends are the ones currently serving, and a
    crash after this write would let the stale-job reaper delete the live
    COG and both quicklooks. The reaper carries the other half: it refuses
    to delete a key a live row still references, whatever the job row says.

    ``attempt_scope`` is a token unique to this attempt, and a key that
    doesn't contain it is dropped rather than recorded. The reaper deletes
    on "the attempt that wrote this is gone", so a key two attempts can both
    name is one it could delete out from under the live one; this is the
    single point where keys become durable. The replace tail's token is its
    attempt id, carried through ``attempt_scoped_raster_base_key``; the
    first-ingest tail's is the dataset id it generates per attempt.

    This must run before the phase-2 session takes the ``ingest_jobs`` row
    lock (phase 2's first statements dirty ``current_step``/``progress``),
    or this session would block on phase 2 while phase 2 waits on this call.

    A JSONB merge rather than assignment, so it can't clobber a field a
    later write adds, fenced on ``attempt_id`` so a retry's keys never land
    on another attempt's row. ``field`` names the job-row list the keys
    join; the tileset task keeps its attempt prefixes in a list of its own.
    """
    from sqlalchemy import bindparam, case, func, text, update
    from sqlalchemy.dialects.postgresql import JSONB

    import app.core.db as db_module

    from app.platform.jobs.models import IngestJob

    published = set(already_published)
    candidates = [key for key in keys if key not in published]
    unpublished = [key for key in candidates if attempt_scope in key]
    if len(unpublished) < len(candidates):
        structlog.get_logger().warning(
            "unpublished_storage_key_not_attempt_scoped", job_id=job_id, task=task
        )
    if not unpublished:
        return True
    # Append to what the row already names, never replace it:
    # `/jobs/{id}/retry` preserves `user_metadata`, so a retried ingest
    # reaches this with the previous attempt's keys still on the row, and
    # dropping them would orphan that attempt's objects if its own
    # best-effort delete had also failed. A flat list, since a reader only
    # asks whether a key is still owed a reap, not which attempt wrote it.
    #
    # The CASE keeps it total: `jsonb || jsonb` concatenates two arrays but
    # would fold an array into a non-array, so anything that isn't an array
    # is replaced rather than appended to.
    _existing_keys = func.coalesce(
        IngestJob.user_metadata[field],
        text("'[]'::jsonb"),
    )
    _new_keys = bindparam("unpublished_patch", value=unpublished, type_=JSONB)
    _accumulated_keys = case(
        (
            func.jsonb_typeof(_existing_keys) == "array",
            _existing_keys.op("||")(_new_keys),
        ),
        else_=_new_keys,
    )
    try:
        async with db_module.async_session() as session:
            result = await session.execute(
                update(IngestJob)
                .where(
                    IngestJob.id == job_uuid,
                    IngestJob.attempt_id == attempt_uuid,
                )
                .values(
                    user_metadata=func.coalesce(
                        IngestJob.user_metadata, text("'{}'::jsonb")
                    ).op("||")(func.jsonb_build_object(field, _accumulated_keys))
                )
            )
            await session.commit()
    except Exception:  # broad: reclaimability is best effort, the ingest is not
        structlog.get_logger().warning(
            "unpublished_storage_keys_not_recorded", job_id=job_id, task=task
        )
        # An error here says nothing about the fence, so it does not license
        # an abort. See the docstring: only a confirmed zero-row match does.
        return True
    if not result.rowcount:  # type: ignore[attr-defined]
        # A confirmed miss: this attempt no longer owns the row, so the
        # objects it is about to write would have nothing durable naming them.
        structlog.get_logger().warning(
            "unpublished_storage_keys_fence_missed", job_id=job_id, task=task
        )
        return False
    return True
