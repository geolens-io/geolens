"""Stale-job recovery and sweep handlers.

Stale predicates for ``IngestJob`` and VRT ``RasterAsset``/``VrtGeneration``,
their reconciliation SQL, and the staged-artifact reapers, shared by the
lifespan sweeper, worker startup recovery, and the admin cleanup endpoint in
``router.py``, which re-exports these names.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, overload

import structlog
from sqlalchemy import (
    DateTime,
    Select,
    String,
    and_,
    any_,
    bindparam,
    delete,
    func,
    literal,
    not_,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import MAX_PRESIGNED_URL_LIFETIME_SECONDS, settings
from app.core.failure_reason import FixedReason
from app.core.pointcloud import is_pointcloud_attempt_key
from app.core.tiles3d import (
    UNPUBLISHED_TILESET_ATTEMPTS_FIELD,
    is_tileset_attempt_prefix,
    tileset_attempt_dataset,
)
from app.observability.metrics.refresh import refresh_sweep_reconciled_total
from app.platform.jobs import attempt_tables
from app.platform.jobs.heartbeat import ANALYSIS_MATERIALIZE_LEASE_SECONDS
from app.platform.jobs.models import (
    ACTIVE_STATUSES,
    ANALYSIS_OUTPUT_TABLE_FIELD,
    COMMIT_ATTEMPTED_METADATA_KEY,
    EMBEDDING_BACKFILL_METADATA_KEY,
    FAN_OUT_INTERRUPTED_METADATA_KEY,
    PUBLISH_FOLLOWUPS_FIELD,
    STAGING_REAPED_FINAL_MARKER,
    STAGING_REAPED_MARKER,
    SUPERSEDED_COG_ITEM,
    UNPUBLISHED_STORAGE_KEYS_FIELD,
    UNREAPED_ARTIFACT_FIELDS,
    IngestJob,
    carries_unreaped,
    dispatch_attempted,
    holds_unarchived_original,
    needs_staged_input,
    owned_presigned_staging_key,
    published_more_than_sharing,
)
from app.platform.jobs.ledger import Outcome, end_stale, run_stale_passes
from app.platform.jobs.originals_reconcile import reconcile_orphaned_originals
from app.platform.jobs.quicklook_reconcile import reconcile_orphaned_quicklooks
from app.platform.jobs.staging_reconcile import reconcile_orphaned_staging_objects
from app.platform.source_copies import EXISTING_DATASET_MARKERS
from app.platform.storage.titiler_url import resolve_current_storage_key

log = structlog.get_logger()

# Worker LEASE on a running job, not the presigned-upload lifetime below —
# they share a number today by coincidence; never derive one from the other.
JOB_TIMEOUT_SECONDS = 3600  # 60 minutes (accommodates remote service imports)

# Grace before a childless `fanned_out` parent counts as a crashed
# dispatch; the flip->first-child gap is sub-second, so one cadence is generous.
FAN_OUT_CHILDLESS_GRACE_SECONDS = 300

# Never advertise retry here. Generic retry re-queues the parent
# as ONE default-layer import and is refused on the marker; re-upload is the path.
FAN_OUT_DISPATCH_INTERRUPTED_MESSAGE = FixedReason(
    "Fan-out dispatch was interrupted before any layer was queued. "
    "Re-upload the file to import its layers.",
    code="dispatch_interrupted",
)


# Margin between the last legitimate PUT and a finished completion
# commit, added on top of the upload lifetime wherever a timer must sit beyond it.
_COMMIT_HEADROOM_SECONDS = 3600


def stale_pending_cutoff_seconds(*, completion_bound: bool) -> int:
    """Age at which each half of the pending sweep may fail a job.

    Read at CALL time, not cached — the bound half must stay
    beyond the upload lifetime, which a module-level copy could drift from.
    """
    if completion_bound:
        return max(
            86400,  # 24h floor
            settings.pending_job_timeout_seconds + _COMMIT_HEADROOM_SECONDS,
        )
    return settings.pending_job_timeout_seconds


# No hour in the message; the timeout is configurable.
STALE_PENDING_UNBOUND_MESSAGE = FixedReason(
    "Stale: pending too long (never queued)", code="stale_never_queued"
)
STALE_PENDING_BOUND_MESSAGE = FixedReason(
    "Stale: upload completed but never committed", code="stale_never_committed"
)


# Any of these on a row means a dataset or a manifest entry already holds it.
_HELD_UPLOAD_KEYS = (*EXISTING_DATASET_MARKERS, "manifest_key")


def unclaimed_upload():
    """Predicate: a finished upload for a new dataset that nothing has taken.

    Its file is staged, and no import commit, manifest entry or dataset holds
    the row, so nothing waits on it while it stays pending. A row with no
    file, a service import (a row with a source URL), a replacement of an
    existing dataset and a dispatched job are all excluded. A URL import that
    finished downloading carries no source URL, so it counts.
    """
    return and_(
        func.coalesce(IngestJob.file_path, "") != "",
        IngestJob.source_url.is_(None),
        IngestJob.dataset_id.is_(None),
        *(IngestJob.user_metadata[key].astext.is_(None) for key in _HELD_UPLOAD_KEYS),
        ~dispatch_attempted(),
    )


def _metadata(job: IngestJob) -> dict:
    return job.user_metadata if isinstance(job.user_metadata, dict) else {}


def _is_dispatched(job: IngestJob) -> bool:
    """``dispatch_attempted`` for a loaded job."""
    return _metadata(job).get(COMMIT_ATTEMPTED_METADATA_KEY) not in (None, "")


def _is_unclaimed_upload(job: IngestJob) -> bool:
    """``unclaimed_upload`` for a loaded job."""
    metadata = _metadata(job)
    return (
        bool(job.file_path)
        and job.source_url is None
        and job.dataset_id is None
        and all(metadata.get(key) is None for key in _HELD_UPLOAD_KEYS)
        and not _is_dispatched(job)
    )


def _waits_the_longer_cutoff(job: IngestJob) -> bool:
    """Which cutoff ``stale_pending_clauses`` holds a loaded pending job to."""
    if _is_dispatched(job):
        return False
    return (job.file_path or "").startswith("staging/") or _is_unclaimed_upload(job)


def stale_pending_clauses(now: datetime, *, completion_bound: bool) -> tuple:
    """Every predicate required to fail a timed-out pending job.

    The one boundary shared by all four sites that flip
    pending -> failed on a timeout, so none can skip the bound/unbound split
    or the live-queue check.

    ``completion_bound`` selects the half by the ``staging/`` PREFIX of
    ``file_path`` (a bucket upload), not truthiness, which would also catch
    direct uploads (absolute local paths). A row ages from
    ``coalesce(staged_at, created_at)`` against one of two cutoffs: the
    pending timeout, or the longer wait of
    ``stale_pending_cutoff_seconds(completion_bound=True)``.

    A dispatched row gets the pending timeout in either half. Its queue entry
    keeps it pending until a worker claims it, and the dispatch stamp
    restarts ``staged_at``, so only a dispatch that never reached the queue
    ages out. A row nobody dispatched gets the longer wait in the bound half,
    a backstop the retention purge would otherwise never reach, and in the
    unbound half only as an ``unclaimed_upload``: a client uploads every file
    of a publish manifest before the apply claims any of them. Every other
    unbound row gets the pending timeout.
    """
    # coalesce, not a bare LIKE: NOT (NULL LIKE ...) is NULL, so a bare negation
    # would drop every NULL file_path row — the case that most needs the 1h policy.
    completion_key = func.coalesce(IngestJob.file_path, "").like("staging/%")
    cutoff_seconds = stale_pending_cutoff_seconds(completion_bound=completion_bound)
    # Age from `staged_at`, falling back to created_at; every writer of that
    # key restarts the pending window where the row re-entered it. A dispatch
    # stamp counts too: a release before the dispatch restarted `staged_at`
    # wrote only the stamp, and GREATEST skips its NULL on an undispatched row.
    # Only `commit_attempted_marker` writes the stamp, always an ISO timestamp.
    age_basis = func.greatest(
        func.coalesce(
            IngestJob.user_metadata.op("->>")("staged_at").cast(
                DateTime(timezone=True)
            ),
            IngestJob.created_at,
        ),
        func.nullif(
            IngestJob.user_metadata.op("->>")(COMMIT_ATTEMPTED_METADATA_KEY), ""
        ).cast(DateTime(timezone=True)),
    )
    aged = age_basis < now - timedelta(seconds=cutoff_seconds)
    if completion_bound:
        pending_seconds = stale_pending_cutoff_seconds(completion_bound=False)
        aged = or_(
            aged,
            and_(
                dispatch_attempted(),
                age_basis < now - timedelta(seconds=pending_seconds),
            ),
        )
    else:
        bound_seconds = stale_pending_cutoff_seconds(completion_bound=True)
        aged = and_(
            aged,
            or_(
                not_(unclaimed_upload()),
                age_basis < now - timedelta(seconds=bound_seconds),
            ),
        )
    return (
        IngestJob.status == "pending",
        aged,
        completion_key if completion_bound else not_(completion_key),
        no_live_procrastinate_job(),
    )


# An upload nobody ever committed settles `cancelled`, not `failed`.
# `cancelled` is already in the status CHECK, the admin literal and openapi.json.
ABANDONED_UPLOAD_MESSAGE = FixedReason(
    "Abandoned: upload was never completed", code="upload_abandoned"
)


def abandoned_upload():
    """Predicate: nothing was ever dispatched for this row.

    ``defer_with_orphan_guard`` stamps and commits
    ``commit_attempted_at`` before every ``defer_async``, so an unbound
    pending row with no stamp was never handed to the queue.

    Known gaps: a death between a door's commit and dispatch settles
    ``cancelled`` (one statement wide); pre-stamp rows reclassify the same
    way; a bound S3 direct upload still settles ``failed`` after the 24h
    backstop.
    """
    return ~dispatch_attempted()


def no_unclaimed_queue_entry():
    """Predicate: no worker is still waiting to pick this row's task up.

    The URL import commits its row 'running' at the door, so the
    UI can show a download before a worker exists, but the worker LEASE only
    starts when the task adopts it. A queue backlog longer than
    JOB_TIMEOUT_SECONDS would otherwise fail a job nothing has touched, and
    the eventual worker would find the row already settled.

    `doing` is deliberately NOT exempt: a SIGKILLed worker leaves that state
    behind forever, and reaping its row is exactly what the lease is for.
    """
    return text(
        "NOT EXISTS (SELECT 1 FROM catalog.procrastinate_jobs pj"
        " WHERE pj.args->>'job_id' = ingest_jobs.id::text"
        " AND pj.status = 'todo')"
    )


def no_live_procrastinate_job():
    """Predicate: this ``ingest_jobs`` row has no queued or running task.

    Age alone can't tell a starved-but-queued job (analysis can wait at
    priority -10 indefinitely) from a true orphan. Correlates on
    args->>'job_id'; both pending auto-fail paths must use this.
    """
    return text(
        "NOT EXISTS (SELECT 1 FROM catalog.procrastinate_jobs pj"
        " WHERE pj.args->>'job_id' = ingest_jobs.id::text"
        " AND pj.status IN ('todo', 'doing'))"
    )


@dataclass(frozen=True)
class StaleCleanupOutcome:
    """Complete result of one stale-job and retained-staging cleanup pass."""

    pending_failed: int
    running_failed: int
    vrt_assets_recovered: int
    vrt_generations_failed: int
    terminal_jobs_purged: int
    staged_paths_considered: int
    local_files_reaped: int
    storage_objects_reaped: int
    staged_paths_skipped: int
    staged_cleanup_failures: int
    # Cancelled uploads are counted apart from `pending_failed`
    # (a failure count). Defaulted only because dataclasses require it last.
    pending_cancelled: int = 0
    _staged_paths: tuple[str, ...] = field(default=(), repr=False, compare=False)
    # Presigned staging keys of the purged rows, kept
    # apart from _staged_paths — namespaced by the job, so no survivor query.
    _staged_presigned_keys: tuple[str, ...] = field(
        default=(), repr=False, compare=False
    )
    # Refresh runs the sweep finalized, published only after the
    # commit lands. Private and absent from as_dict(), like the fields above.
    _refresh_runs_reconciled: int = field(default=0, repr=False, compare=False)
    # A dead VRT attempt's generation-scoped keys, resolved by
    # sweep_stale_vrt_assets but deleted only after the commit, like _staged_paths.
    _stale_generation_storage_keys: tuple[str, ...] = field(
        default=(), repr=False, compare=False
    )
    # Logical (not tenant-resolved) object keys a raster ingest named
    # on its job row before writing them; reaped after the commit, same rule.
    _unpublished_storage_keys: tuple[str, ...] = field(
        default=(), repr=False, compare=False
    )
    # Analysis output tables named on the job rows this pass
    # settled, dropped after the settling commit under the same rule.
    _unadopted_analysis_tables: tuple[tuple[uuid.UUID, str], ...] = field(
        default=(), repr=False, compare=False
    )
    # The unpack prefixes tileset attempts named before their first put, reaped
    # after the commit like the raster keys.
    _unpublished_tileset_attempts: tuple[str, ...] = field(
        default=(), repr=False, compare=False
    )
    # The job rows this pass settled, for a caller that logs each one.
    _settled_running_ids: tuple[uuid.UUID, ...] = field(
        default=(), repr=False, compare=False
    )
    _settled_pending: tuple[tuple[uuid.UUID, str], ...] = field(
        default=(), repr=False, compare=False
    )

    @property
    def total_cleaned(self) -> int:
        """Legacy count: ingest jobs transitioned from active to failed.

        Cancellations are absent; the published identity stays
        `pending_failed + running_failed`.
        """
        return self.pending_failed + self.running_failed

    @property
    def total_affected(self) -> int:
        """Rows and staged objects mutated by the cleanup pass.

        Cancellations DO belong here; this counts work done.
        """
        return (
            self.total_cleaned
            + self.pending_cancelled
            + self.vrt_assets_recovered
            + self.vrt_generations_failed
            + self.terminal_jobs_purged
            + self.local_files_reaped
            + self.storage_objects_reaped
        )

    def as_dict(self) -> dict[str, int]:
        """Return the stable API and audit detail shape.

        `pending_cancelled` reaches the audit event and fleet
        totals but not the HTTP response — pydantic drops the extra key.
        """
        return {
            "pending_failed": self.pending_failed,
            "pending_cancelled": self.pending_cancelled,
            "running_failed": self.running_failed,
            "total_cleaned": self.total_cleaned,
            "vrt_assets_recovered": self.vrt_assets_recovered,
            "vrt_generations_failed": self.vrt_generations_failed,
            "terminal_jobs_purged": self.terminal_jobs_purged,
            "staged_paths_considered": self.staged_paths_considered,
            "local_files_reaped": self.local_files_reaped,
            "storage_objects_reaped": self.storage_objects_reaped,
            "staged_paths_skipped": self.staged_paths_skipped,
            "staged_cleanup_failures": self.staged_cleanup_failures,
            "total_affected": self.total_affected,
        }


_POST_EXPIRY_SWEEP_MARGIN_SECONDS = 900


def post_expiry_sweep_after_seconds() -> int:
    """Job age past which no PUT URL for it can recreate the staging object.

    Computed from the setting, since a URL expires at
    `created_at + pending_job_timeout_seconds`. Part URLs
    can't recreate an object (CompleteMultipartUpload consumes the upload
    id); only the single-part object-key URL is a recreation vector.
    """
    return settings.pending_job_timeout_seconds + _POST_EXPIRY_SWEEP_MARGIN_SECONDS


# Set on the post-expiry sweep's first pass; not permanent on its own.
_STAGING_REAPED_MARKER = STAGING_REAPED_MARKER

# Set once the RE-CHECK pass has run past
# MAX_PRESIGNED_URL_LIFETIME_SECONDS + the transfer margin; only rows
# carrying it are excluded from every future pass.
_STAGING_REAPED_FINAL_MARKER = STAGING_REAPED_FINAL_MARKER

# SigV4 bounds when a URL may be SIGNED, not when an accepted
# PUT finishes transferring, so the re-check waits out S3's single-PUT
# ceiling at a slow rate; `expected_size` is never enforced.
_MIN_ASSUMED_UPLOAD_KBPS = 32  # ~256kbit/s: slow, but a still-progressing PUT
_S3_SINGLE_PUT_MAX_BYTES = 5 * 1024 * 1024 * 1024  # AWS hard limit, 5GiB
_RECHECK_TRANSFER_MARGIN_SECONDS = max(
    3600, (_S3_SINGLE_PUT_MAX_BYTES // 1024) // _MIN_ASSUMED_UPLOAD_KBPS
)


async def _sweep_expired_presigned_staging(
    db: AsyncSession, outcome: StaleCleanupOutcome, *, now: datetime | None = None
) -> StaleCleanupOutcome:
    """Sweep staging objects a now-dead PUT URL may have recreated.

    The two event-triggered sweeps close a URL's past; this closes its
    future. Runs at most twice per job: an ordinary pass reaps and sets
    ``_STAGING_REAPED_MARKER``; the re-check pass runs once the row is older
    than ``MAX_PRESIGNED_URL_LIFETIME_SECONDS`` and sets the FINAL marker
    only after ``_RECHECK_TRANSFER_MARGIN_SECONDS`` has also elapsed, since
    SigV4 expiry stops new requests but not an accepted transfer.

    Delete first, mark second — marking a failed delete as done would leak
    the object permanently.
    """
    now = now or datetime.now(timezone.utc)
    first_pass_cutoff = now - timedelta(seconds=post_expiry_sweep_after_seconds())
    recheck_cutoff = now - timedelta(seconds=MAX_PRESIGNED_URL_LIFETIME_SECONDS)
    recheck_final_cutoff = recheck_cutoff - timedelta(
        seconds=_RECHECK_TRANSFER_MARGIN_SECONDS
    )
    not_yet_reaped = IngestJob.user_metadata[_STAGING_REAPED_MARKER].astext.is_(None)
    candidates = (
        await db.execute(
            select(
                IngestJob.id,
                IngestJob.file_path,
                IngestJob.user_metadata,
                IngestJob.created_at,
            ).where(
                IngestJob.status.not_in(ACTIVE_STATUSES),
                IngestJob.user_metadata["s3_key"].astext.is_not(None),
                IngestJob.user_metadata[_STAGING_REAPED_FINAL_MARKER].astext.is_(None),
                # With no file_path the key may hold the job's original alone.
                not_(
                    and_(
                        func.coalesce(IngestJob.file_path, "") == "",
                        holds_unarchived_original(),
                    )
                ),
                or_(
                    and_(not_yet_reaped, IngestJob.created_at < first_pass_cutoff),
                    and_(
                        not_(not_yet_reaped),
                        IngestJob.created_at < recheck_cutoff,
                    ),
                ),
            )
        )
    ).all()

    reaped = 0
    failures = 0
    for job_row_id, file_path, metadata, created_at in candidates:
        staging_key = owned_presigned_staging_key(job_row_id, metadata, file_path)
        if staging_key is None:
            # Not this job's key: a fan-out child inheriting the parent's
            # s3_key lands here too, same rule as everywhere.
            continue
        is_recheck_pass = (metadata or {}).get(_STAGING_REAPED_MARKER) is not None
        try:
            from app.platform.storage import get_storage

            await get_storage().delete(resolve_current_storage_key(staging_key))
        except Exception:  # broad: best-effort staging cleanup
            failures += 1
            log.warning(
                "Failed to reap expired presigned staging object",
                storage_key=staging_key,
                recheck_pass=is_recheck_pass,
            )
            continue
        # Merged into the stored metadata, so a key another writer changed
        # since the select above is not written back over.
        markers = {_STAGING_REAPED_MARKER: True}
        if is_recheck_pass and created_at < recheck_final_cutoff:
            markers[_STAGING_REAPED_FINAL_MARKER] = True
        await db.execute(
            update(IngestJob)
            .where(IngestJob.id == job_row_id)
            .values(
                user_metadata=func.coalesce(
                    IngestJob.user_metadata, text("'{}'::jsonb")
                ).op("||")(literal(markers, JSONB))
            )
        )
        reaped += 1

    if reaped:
        await db.commit()

    if not (reaped or failures):
        return outcome
    return replace(
        outcome,
        storage_objects_reaped=outcome.storage_objects_reaped + reaped,
        staged_cleanup_failures=outcome.staged_cleanup_failures + failures,
    )


async def _reap_committed_staged_paths(
    outcome: StaleCleanupOutcome,
    *,
    reap_attempt_tables: bool = True,
) -> StaleCleanupOutcome:
    """Delete staging artifacts only after their job-row purge is durable.

    ``reap_attempt_tables=False`` skips the staging tables of settled
    attempts, whose pass covers jobs ``outcome`` never touched.
    """
    from app.core.tenancy import is_multi_tenant

    local_files_reaped = 0
    storage_objects_reaped = 0
    staged_paths_skipped = 0
    staged_cleanup_failures = 0
    staging_root = Path(settings.upload_staging_dir).resolve()

    for file_path in outcome._staged_paths:
        try:
            if is_multi_tenant() and file_path.startswith("staging/"):
                # Hosted jobs store logical keys; resolve the tenant's
                # provider namespace before deleting.
                from app.platform.storage import get_storage

                await get_storage().delete(resolve_current_storage_key(file_path))
                storage_objects_reaped += 1
                continue

            local = Path(file_path).resolve()
            if local.exists():
                if local.is_relative_to(staging_root):
                    local.unlink(missing_ok=True)
                    local_files_reaped += 1
                else:
                    staged_paths_skipped += 1
            elif file_path.startswith("staging/"):
                # Only presigned-upload staging keys ("staging/{job_id}/…")
                # may be deleted — manifest sources can reference arbitrary
                # same-bucket keys through this column.
                from app.platform.storage import get_storage

                await get_storage().delete(resolve_current_storage_key(file_path))
                storage_objects_reaped += 1
            else:
                staged_paths_skipped += 1
        except Exception:  # broad: best-effort staging cleanup
            staged_cleanup_failures += 1
            log.warning(
                "Failed to reap staged file for purged jobs",
                file_path=file_path,
            )

    # A completed job's `file_path` is a frozen copy, so the
    # loop above never reaches this key; namespaced by its own job, so no
    # survivor query.
    for staging_key in outcome._staged_presigned_keys:
        try:
            from app.platform.storage import get_storage

            await get_storage().delete(resolve_current_storage_key(staging_key))
            storage_objects_reaped += 1
        except Exception:  # broad: best-effort staging cleanup
            staged_cleanup_failures += 1
            log.warning(
                "Failed to reap presigned staging object for purged jobs",
                storage_key=staging_key,
            )

    # A dead VRT attempt's generation-scoped objects, withheld until
    # the caller's commit landed. Already tenant-resolved at capture time.
    for stale_key in outcome._stale_generation_storage_keys:
        try:
            from app.platform.storage import get_storage

            await get_storage().delete(stale_key)
            storage_objects_reaped += 1
        except Exception:  # broad: best-effort staging cleanup
            staged_cleanup_failures += 1
            log.warning(
                "Failed to reap stale VRT generation object",
                storage_key=stale_key,
            )

    # A killed raster ingest/replace's own pre-commit objects,
    # named on the job row before the puts; withheld for the same reason as
    # the VRT keys above.
    reaped, skipped, failures = await reap_unpublished_storage_keys(
        outcome._unpublished_storage_keys
    )
    storage_objects_reaped += reaped
    staged_paths_skipped += skipped
    staged_cleanup_failures += failures

    reaped, skipped, failures = await reap_unpublished_tileset_attempts(
        outcome._unpublished_tileset_attempts
    )
    storage_objects_reaped += reaped
    staged_paths_skipped += skipped
    staged_cleanup_failures += failures

    # Tables go only once the row that stopped owning them is durable.
    await _reap_unadopted_analysis_outputs(outcome._unadopted_analysis_tables)
    if reap_attempt_tables:
        await attempt_tables.reap_settled_attempt_tables()

    return replace(
        outcome,
        local_files_reaped=local_files_reaped,
        storage_objects_reaped=storage_objects_reaped,
        staged_paths_skipped=staged_paths_skipped,
        staged_cleanup_failures=staged_cleanup_failures,
    )


def unpublished_storage_keys_from_metadata(
    user_metadata: object,
) -> tuple[str, ...]:
    """Read the object keys a killed raster or point cloud tail named on its job row.

    Tails write their keys to ``user_metadata`` before the puts, so a SIGKILL
    between the puts and the terminal ``finally`` still leaves an owner. The
    key shape check is the only guard against a hand-edited row licensing an
    arbitrary delete.
    """
    if not isinstance(user_metadata, dict):
        return ()
    raw = user_metadata.get(UNPUBLISHED_STORAGE_KEYS_FIELD)
    if not isinstance(raw, list):
        return ()
    return tuple(
        key
        for key in raw
        if isinstance(key, str)
        and (
            (key.startswith(("rasters/", "originals/")) and ".." not in key)
            or is_pointcloud_attempt_key(key)
        )
    )


def unpublished_tileset_attempts_from_metadata(
    user_metadata: object,
) -> tuple[str, ...]:
    """Read the unpack prefixes tileset attempts named on their job row.

    Only the exact shape of one attempt's prefix is read back: the value comes
    from a schemaless JSONB blob and licenses deleting everything under it.
    """
    if not isinstance(user_metadata, dict):
        return ()
    raw = user_metadata.get(UNPUBLISHED_TILESET_ATTEMPTS_FIELD)
    if not isinstance(raw, list):
        return ()
    return tuple(prefix for prefix in raw if is_tileset_attempt_prefix(prefix))


def unadopted_analysis_tables_from_metadata(user_metadata: object) -> tuple[str, ...]:
    """Read EVERY output table an analysis job named on its own job row.

    All of them — the record accumulates across attempts.
    Delegates to the writer's own normaliser so the two cannot disagree;
    the drop re-validates the identifier before DDL.
    """
    from app.processing.analysis.tasks import recorded_analysis_output_tables

    return recorded_analysis_output_tables(user_metadata)


_OVERVIEW_KEY_RE = r"\.ovr[0-9]*\.tif$"


async def _live_referenced_storage_keys(
    keys: tuple[str, ...], *, owed_cogs: bool = False
) -> set[str]:
    """Which of ``keys`` a live catalog row still points at.

    Catalog rows hold LOGICAL keys, same form as the job row, so this is a
    plain match across the four schema columns naming an object under
    `rasters/`, `originals/` or `pointclouds/`. With ``owed_cogs`` it also
    counts a superseded COG a landed replacement's follow-ups still owe,
    which a VRT may be reading.
    """
    from sqlalchemy import Text, any_, bindparam, union_all
    from sqlalchemy.dialects.postgresql import ARRAY

    from app.core.db import async_session
    from app.platform.extensions import get_catalog_port
    from app.processing.raster.models import RasterAsset

    DatasetAsset = get_catalog_port().dataset_asset_orm_class()
    # One array param for every arm: an IN clause per arm would cross
    # asyncpg's 32767-arg ceiling at ~8192 keys, and a failed query skips
    # every delete.
    keys_param = bindparam("reap_keys", value=list(keys), type_=ARRAY(Text))
    overview_key = func.unnest(keys_param).column_valued("overview_key")
    arms = [
        select(RasterAsset.asset_uri.label("key")).where(
            RasterAsset.asset_uri == any_(keys_param)
        ),
        select(RasterAsset.quicklook_256_uri.label("key")).where(
            RasterAsset.quicklook_256_uri == any_(keys_param)
        ),
        select(RasterAsset.quicklook_512_uri.label("key")).where(
            RasterAsset.quicklook_512_uri == any_(keys_param)
        ),
        select(DatasetAsset.href.label("key")).where(
            DatasetAsset.href == any_(keys_param)
        ),
        # A VRT's overview files have no column of their own: they sit beside
        # the VRT and share its lifetime.
        select(overview_key.label("key")).where(
            overview_key.op("~")(_OVERVIEW_KEY_RE),
            RasterAsset.asset_uri
            == func.regexp_replace(overview_key, _OVERVIEW_KEY_RE, ".vrt"),
        ),
    ]
    if owed_cogs:
        owed = IngestJob.user_metadata[PUBLISH_FOLLOWUPS_FIELD][SUPERSEDED_COG_ITEM]
        arms.append(
            select(owed["key"].astext.label("key")).where(
                owed["key"].astext == any_(keys_param)
            )
        )
    async with async_session() as session:
        stmt = union_all(*arms)
        return {row[0] for row in (await session.execute(stmt)).all() if row[0]}


# Outcomes that license forgetting a storage key. "refused" is
# final (a key a live row names is answered); only "failed" keeps the record.
STORAGE_KEY_FINAL_OUTCOMES = frozenset({"deleted", "refused"})


# Rows one pass collects; what it leaves, the next pass takes.
_ARTIFACT_REAP_BATCH = 500


# Settled keys come off one by one, in SQL so two rows
# can't race; the STRING arm clears a legacy pre-list value. `?` isn't a bind
# marker (hence jsonb_exists_any), and `jsonb - $1` is ambiguous untyped.
_CLEAR_SETTLED_LIST_SQL = """
UPDATE catalog.ingest_jobs SET user_metadata =
  CASE
    WHEN jsonb_typeof(user_metadata -> (:field)::text) = 'array' THEN
      CASE WHEN (
             SELECT coalesce(jsonb_agg(k), '[]'::jsonb)
             FROM jsonb_array_elements_text(user_metadata -> (:field)::text) AS k
             WHERE NOT (k = ANY((:settled)::text[]))
           ) = '[]'::jsonb
           THEN user_metadata - (:field)::text
           ELSE jsonb_set(
                  user_metadata,
                  ARRAY[(:field)::text],
                  (
                    SELECT coalesce(jsonb_agg(k), '[]'::jsonb)
                    FROM jsonb_array_elements_text(user_metadata -> (:field)::text) AS k
                    WHERE NOT (k = ANY((:settled)::text[]))
                  )
                )
      END
    ELSE user_metadata - (:field)::text
  END
WHERE (
        jsonb_typeof(user_metadata -> (:field)::text) = 'array'
        AND jsonb_exists_any(user_metadata -> (:field)::text, (:settled)::text[])
      )
   OR (
        jsonb_typeof(user_metadata -> (:field)::text) = 'string'
        AND (user_metadata ->> (:field)::text) = ANY((:settled)::text[])
      )
"""


async def _clear_settled_artifact_records(
    *,
    storage_keys: set[str] = frozenset(),  # type: ignore[assignment]
    analysis_tables: set[str] = frozenset(),  # type: ignore[assignment]
    tileset_attempts: set[str] = frozenset(),  # type: ignore[assignment]
) -> None:
    """Drop the job-row record of artifacts that are now accounted for.

    The row is the durable pending-reap record (the retention
    purge refuses a row still naming an unreaped artifact), so this is what
    lets a purge terminate. "Accounted for" is deleted OR refused; only an
    error keeps the record. Best effort — failing costs one more sweep.
    """
    from sqlalchemy import Text, bindparam
    from sqlalchemy.dialects.postgresql import ARRAY

    from app.core.db import async_session

    if not storage_keys and not analysis_tables and not tileset_attempts:
        return
    try:
        async with async_session() as session:
            if storage_keys:
                # Remove the settled KEYS, not the whole field;
                # the record accumulates across attempts.
                await session.execute(
                    text(_CLEAR_SETTLED_LIST_SQL).bindparams(
                        bindparam("field", value=UNPUBLISHED_STORAGE_KEYS_FIELD),
                        bindparam(
                            "settled", value=sorted(storage_keys), type_=ARRAY(Text)
                        ),
                    )
                )
            if analysis_tables:
                # By VALUE, through the same statement; a name
                # carries the attempt that made it, so it is a safe key.
                await session.execute(
                    text(_CLEAR_SETTLED_LIST_SQL).bindparams(
                        bindparam("field", value=ANALYSIS_OUTPUT_TABLE_FIELD),
                        bindparam(
                            "settled", value=sorted(analysis_tables), type_=ARRAY(Text)
                        ),
                    )
                )
            if tileset_attempts:
                await session.execute(
                    text(_CLEAR_SETTLED_LIST_SQL).bindparams(
                        bindparam("field", value=UNPUBLISHED_TILESET_ATTEMPTS_FIELD),
                        bindparam(
                            "settled", value=sorted(tileset_attempts), type_=ARRAY(Text)
                        ),
                    )
                )
            await session.commit()
    except Exception:  # broad: costs one more sweep, never correctness
        log.warning(
            "Failed to clear settled artifact records",
            key_count=len(storage_keys),
            table_count=len(analysis_tables),
            prefix_count=len(tileset_attempts),
        )


async def reap_unpublished_storage_keys(
    keys: tuple[str, ...],
) -> tuple[int, int, int]:
    """Delete a dead attempt's pre-commit objects, but never a live one.

    Returns ``(reaped, skipped, failures)``.

    The survivor check lives HERE, the only function that
    deletes these keys. A failed survivor query deletes NOTHING — leaving
    objects behind is recoverable, deleting a live raster is not.
    """
    # Deduplicated once so the counts mean distinct objects.
    keys = tuple(dict.fromkeys(keys))
    if not keys:
        return (0, 0, 0)

    try:
        # A replacement's follow-ups decide its superseded COG, which a VRT
        # may still read.
        live = await _live_referenced_storage_keys(keys, owed_cogs=True)
    except Exception:  # broad: an unreadable catalog must not license a delete
        log.warning(
            "Skipped unpublished raster reap, survivor query failed",
            key_count=len(keys),
        )
        return (0, len(keys), 0)

    reaped = 0
    skipped = 0
    failures = 0
    # Keys this pass reached a FINAL answer about, keyed
    # off the outcome name; a delete that raised stays on the row for retry.
    settled: set[str] = set()
    for key in keys:
        if key in live:
            skipped += 1
            outcome = "refused"
            log.warning(
                "Refused to reap a raster object a live row still names",
                storage_key=key,
            )
        else:
            try:
                from app.platform.storage import get_storage

                await get_storage().delete(resolve_current_storage_key(key))
            except Exception:  # broad: best-effort staging cleanup
                failures += 1
                outcome = "failed"
                log.warning(
                    "Failed to reap unpublished raster object for stale job",
                    storage_key=key,
                )
            else:
                reaped += 1
                outcome = "deleted"
        if outcome in STORAGE_KEY_FINAL_OUTCOMES:
            settled.add(key)
    await _clear_settled_artifact_records(storage_keys=settled)
    return (reaped, skipped, failures)


async def reap_unpublished_tileset_attempts(
    prefixes: tuple[str, ...],
) -> tuple[int, int, int]:
    """Delete what killed tileset attempts unpacked, but never a live attempt.

    Returns ``(objects reaped, prefixes refused, prefixes failed)``. A prefix
    a live pointer names is refused, and a failed survivor query deletes
    nothing. A refused or emptied prefix comes off the job-row record; a
    failed one stays on it for the next pass.
    """
    from app.core.db import async_session
    from app.core.db.tenant_session import current_tenant_var
    from app.core.tenancy import is_multi_tenant
    from app.modules.catalog.datasets.domain.service import get_tileset_href
    from app.platform.storage.reap import delete_prefix

    prefixes = tuple(dict.fromkeys(prefixes))
    if not prefixes:
        return (0, 0, 0)
    live: set[str] = set()
    try:
        async with async_session() as session:
            for prefix in prefixes:
                # Only its dataset's pointer is served from under a prefix, and
                # that pointer names its own attempt's tileset.json.
                href = await get_tileset_href(session, tileset_attempt_dataset(prefix))
                if href is not None and href.startswith(prefix):
                    live.add(prefix)
    except Exception:  # broad: an unreadable catalog must not license a delete
        log.warning(
            "Skipped tileset attempt reap, survivor query failed",
            prefix_count=len(prefixes),
        )
        return (0, len(prefixes), 0)

    tenant_id = current_tenant_var.get() if is_multi_tenant() else None
    reaped = refused = failed = 0
    settled: set[str] = set()
    for prefix in prefixes:
        if prefix in live:
            refused += 1
            outcome = "refused"
            log.warning(
                "Refused to reap a tileset attempt a live pointer names",
                storage_prefix=prefix,
            )
        else:
            try:
                reaped += await delete_prefix(prefix, tenant_id=tenant_id)
            except Exception:  # broad: the record stays for the next pass
                failed += 1
                outcome = "failed"
                log.warning(
                    "Failed to reap an unpublished tileset attempt",
                    storage_prefix=prefix,
                )
            else:
                outcome = "deleted"
        if outcome in STORAGE_KEY_FINAL_OUTCOMES:
            settled.add(prefix)
    await _clear_settled_artifact_records(tileset_attempts=settled)
    return (reaped, refused, failed)


async def _reap_unadopted_analysis_outputs(
    out_tables: tuple[tuple[uuid.UUID, str], ...],
) -> None:
    """Drop the analysis outputs of jobs this pass just settled.

    Its own session, opened after the settling commit, so a DROP
    can't block on a dead worker's lock or destroy an output a rolled-back
    reconciliation still owns. Tenant context is the caller's.
    """
    if not out_tables:
        return
    from app.core.db import async_session
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var
    from app.core.tenancy import is_multi_tenant
    from app.processing.analysis.tasks import (
        ANALYSIS_OUTPUT_FINAL_OUTCOMES,
        drop_unadopted_analysis_output,
    )

    schema = tenant_data_schema(current_tenant_var.get() if is_multi_tenant() else None)
    # Settle by what the call REPORTS, never by "it
    # didn't raise" — the callee catches its own DROP failures. A name is a
    # safe key; the drop re-derives ownership.
    settled: set[str] = set()
    async with async_session() as session:
        for job_uuid, out_table in set(out_tables):
            try:
                outcome = await drop_unadopted_analysis_output(
                    session,
                    out_table=out_table,
                    schema=schema,
                    job_id=str(job_uuid),
                    owner_job_uuid=job_uuid,
                )
            except Exception:  # broad: best-effort cleanup of one orphan
                log.warning("Failed to reap unadopted analysis output")
                continue
            if outcome in ANALYSIS_OUTPUT_FINAL_OUTCOMES:
                settled.add(out_table)
            else:
                log.warning(
                    "Analysis output reap did not settle, retrying next sweep",
                    outcome=outcome,
                )
    await _clear_settled_artifact_records(analysis_tables=settled)


def _stale_generation_storage_keys(
    stale_generations: list[tuple[uuid.UUID, uuid.UUID]],
) -> tuple[str, ...]:
    """Resolve (never delete) a dead attempt's immutable object keys.

    ``regenerate_vrt`` writes an immutable per-generation key
    BEFORE its phase-2 transaction, so a worker killed in between leaves
    objects only this sweep can name; the caller reaps them after its own
    commit. A missing tenant context resolves no keys rather than raising.
    """
    from app.core.db.tenant_session import current_tenant_var
    from app.core.tenancy import is_multi_tenant
    from app.platform.storage.titiler_url import resolve_storage_key

    from app.processing.raster.vrt import overview_keys_for

    overview_names = overview_keys_for("source.vrt")
    tenant_id = current_tenant_var.get()
    if is_multi_tenant() and tenant_id is None:
        return ()

    return tuple(
        resolve_storage_key(
            f"rasters/{vrt_dataset_id}/generations/{generation_id}/{suffix}",
            tenant_id=tenant_id,
        )
        for generation_id, vrt_dataset_id in stale_generations
        for suffix in (
            "source.vrt",
            *overview_names,
            "quicklook_256.png",
            "quicklook_512.png",
        )
    )


# Does the PUBLISHED member set (built_from) still
# match the CATALOG's (vrt_source_links)? Count-match + subset proves it.
# `jsonb_typeof = 'object'`, not IS NOT NULL — a JSON `null` scalar raises.
_COMPOSITION_PRESERVED_SQL = """
    jsonb_typeof(built_from) = 'object'
    AND (SELECT COUNT(*) FROM jsonb_object_keys(built_from)) = (
        SELECT COUNT(*) FROM catalog.vrt_source_links vsl
        WHERE vsl.vrt_dataset_id = dataset_id
    )
    AND NOT EXISTS (
        SELECT 1 FROM jsonb_object_keys(built_from) AS built_from_key
        WHERE NOT EXISTS (
            SELECT 1 FROM catalog.vrt_source_links vsl2
            WHERE vsl2.vrt_dataset_id = dataset_id
              AND vsl2.source_dataset_id::text = built_from_key
        )
    )
"""

# A retry of an already-'failed' asset that dies again
# must stay 'failed'; `heartbeat_at IS NOT NULL` skips enqueue-rollback rows
# no worker ever ran.
_PRIOR_ATTEMPT_WAS_READY_SQL = """
    (
        SELECT g.status FROM catalog.vrt_generations g
        WHERE g.vrt_dataset_id = dataset_id
          AND g.id <> current_generation_id
          AND g.heartbeat_at IS NOT NULL
        ORDER BY g.started_at DESC
        LIMIT 1
    ) IS DISTINCT FROM 'failed'
"""

_READY_WORTHY_SQL = (
    f"({_COMPOSITION_PRESERVED_SQL}) AND ({_PRIOR_ATTEMPT_WAS_READY_SQL})"
)

# Proof a 'pending' VrtGeneration is dead, keyed on
# `generation_id`; the legacy arm correlates a pre-upgrade row (no
# generation_id) by dataset plus current ownership. Ambiguity blocks the sweep.
_NO_LIVE_GENERATION_JOB_SQL = """
    NOT EXISTS (
        SELECT 1 FROM catalog.procrastinate_jobs pj
        WHERE pj.status IN ('todo', 'doing')
          AND (
            pj.args->>'generation_id' = vrt_generations.id::text
            OR (
                pj.args->>'generation_id' IS NULL
                AND pj.args->>'vrt_dataset_id' = vrt_generations.vrt_dataset_id::text
                AND EXISTS (
                    SELECT 1 FROM catalog.raster_assets ra
                    WHERE ra.dataset_id = vrt_generations.vrt_dataset_id
                      AND ra.current_generation_id = vrt_generations.id
                )
            )
          )
    )
"""


async def sweep_stale_vrt_assets(
    db: AsyncSession,
    stale_cutoff: datetime,
    *,
    dataset_ids=None,
) -> tuple[int, int, tuple[str, ...]]:
    """Reconcile RasterAsset rows stuck in status='regenerating' past ``stale_cutoff``.

    A worker crash mid-regeneration otherwise leaves
    the asset 'regenerating' forever and every link/regenerate call 409s.
    Staleness is ``VrtGeneration.heartbeat_at`` (falling back to
    ``started_at``), renewed by a live worker every 30s.

    Recovery is ``'ready'`` only when ``_READY_WORTHY_SQL`` holds (published
    member set still matches the catalog AND the asset was provably ready
    when the attempt started); ``'failed'`` otherwise, with
    ``current_generation_id`` cleared either way. The dead generation row is
    marked ``'failed'``.

    Resolves the dead attempt's generation-scoped storage keys but deletes
    nothing; the caller must not either until its own commit lands.

    Args:
        db: Active async session; must NOT be committed before returning.
        stale_cutoff: Generations started before this are stale.
        dataset_ids: When given (ids, or a select of them), only these VRT
            datasets' generations are considered.

    Returns:
        ``(assets_recovered, gens_failed, storage_keys)``; assets_recovered
        counts both branches, and storage_keys are resolved, not deleted.
    """
    from app.processing.raster.models import RasterAsset, VrtGeneration

    now = datetime.now(timezone.utc)

    generation_scope = []
    asset_scope = []
    from app.core.tenancy import is_multi_tenant

    if is_multi_tenant():
        # Function-local import preserves the platform/catalog module boundary.
        # The subqueries are RLS-visible and fail closed without a tenant GUC.
        from app.modules.catalog.datasets.domain.models import Dataset

        generation_scope.append(VrtGeneration.vrt_dataset_id.in_(select(Dataset.id)))
        asset_scope.append(RasterAsset.dataset_id.in_(select(Dataset.id)))
    if dataset_ids is not None:
        generation_scope.append(VrtGeneration.vrt_dataset_id.in_(dataset_ids))

    # 'running' trusts its own stale heartbeat (procrastinate
    # may still read 'doing'); 'pending' also needs proof of no live queue row.
    # RETURNING vrt_dataset_id: the asset UPDATE below needs it to null the FK.
    stale_gen_result = await db.execute(
        update(VrtGeneration)
        .where(
            *generation_scope,
            or_(
                and_(
                    VrtGeneration.status == "running",
                    func.coalesce(VrtGeneration.heartbeat_at, VrtGeneration.started_at)
                    < stale_cutoff,
                ),
                and_(
                    VrtGeneration.status == "pending",
                    VrtGeneration.started_at < stale_cutoff,
                    text(_NO_LIVE_GENERATION_JOB_SQL),
                ),
            ),
        )
        .values(
            status="failed",
            completed_at=now,
            error_message=(
                f"Stale: regeneration running for over {JOB_TIMEOUT_SECONDS // 60} minutes"
            ),
        )
        .returning(VrtGeneration.id, VrtGeneration.vrt_dataset_id)
    )
    # Tuple-unpack Row objects directly, not attribute access, so a
    # lightweight test double can stand in with plain tuples.
    stale_generations = [
        (generation_id, vrt_dataset_id)
        for generation_id, vrt_dataset_id in stale_gen_result.all()
    ]
    stale_generation_ids = [generation_id for generation_id, _ in stale_generations]

    # Restore only if the asset still points at the just-failed generation; a
    # newer regeneration is fenced. NULL built_from falls to the conservative
    # branch.
    _asset_composition = (
        *asset_scope,
        RasterAsset.status == "regenerating",
        RasterAsset.current_generation_id.in_(stale_generation_ids),
    )
    ready_result = await db.execute(
        update(RasterAsset)
        .where(*_asset_composition, text(_READY_WORTHY_SQL))
        .values(status="ready", current_generation_id=None)
        .returning(RasterAsset.dataset_id)
    )
    ready_ids = list(ready_result.scalars())
    for dataset_id in ready_ids:
        log.warning(
            "Reconciled abandoned VRT regeneration, restored to ready",
            dataset_id=str(dataset_id),
            stale_cutoff=str(stale_cutoff),
        )

    degraded_result = await db.execute(
        update(RasterAsset)
        .where(*_asset_composition, text(f"NOT ({_READY_WORTHY_SQL})"))
        .values(status="failed", current_generation_id=None)
        .returning(RasterAsset.dataset_id)
    )
    degraded_ids = list(degraded_result.scalars())
    for dataset_id in degraded_ids:
        log.warning(
            "Reconciled abandoned VRT regeneration, kept failed — "
            "composition changed since the published build, or the "
            "asset was not provably ready when this attempt started",
            dataset_id=str(dataset_id),
            stale_cutoff=str(stale_cutoff),
        )

    stale_asset_ids = ready_ids + degraded_ids

    storage_keys = (
        _stale_generation_storage_keys(stale_generations) if stale_generations else ()
    )

    return len(stale_asset_ids), len(stale_generation_ids), storage_keys


def publish_refresh_reconciliation(outcome: StaleCleanupOutcome) -> None:
    """Publish the sweep's reconciliation counter, AFTER its commit landed.

    A counter incremented inside the transaction survives a rollback, and the
    overcount is permanent. Every commit site calls this.
    """
    if outcome._refresh_runs_reconciled:
        refresh_sweep_reconciled_total.inc(outcome._refresh_runs_reconciled)


# One literal statement per key rather than a built string, so no
# caller can reach this with an identifier of its own.
_PURGE_JOB_ARGS_BY_ID_SQL = {
    "token": (
        "UPDATE catalog.procrastinate_jobs SET args = args - 'token' "
        "WHERE id = ANY(:job_ids)"
    ),
    "url": (
        "UPDATE catalog.procrastinate_jobs SET args = args - 'url' "
        "WHERE id = ANY(:job_ids)"
    ),
}


async def purge_queue_row_args(
    db: AsyncSession, job_ids: Sequence[int], *, arg_key: str = "token"
) -> None:
    """Drop one credential-bearing key from the named queue rows.

    The one statement every immediate purge site uses —
    a task that fails on its own (``purge_token_on_failure``) and the
    stalled sweep, which is the first moment a crashed worker's token is
    provably dead weight. Every dispatching task is ``retry=0``, so nothing
    re-runs from these args.

    ``arg_key`` because the URL import purges its submitted URL
    the same way, on adoption rather than on failure.
    """
    if not job_ids:
        return
    await db.execute(
        text(_PURGE_JOB_ARGS_BY_ID_SQL[arg_key]), {"job_ids": list(job_ids)}
    )
    await db.commit()


async def purge_terminal_job_tokens(db: AsyncSession) -> None:
    """Backstop the credential purge the tasks run on their own failure.

    Drops the raw service token, and the submitted file URL, from terminal
    queue rows that never reached their own purge. Not part of
    ``fail_stale_jobs`` (runs once per TENANT) — the queue table is shared, so
    ``sweep_stale_jobs_once`` calls this once per pass. Deliberately
    unindexed: a sequential scan beats a write-amplifying index here.

    ``url`` is purged too: a URL import cancelled while its row is still
    ``todo``, or whose worker died between claim and task adoption,
    never reaches the purge in ``fetch_url``; ``cancel_job_by_id_async``
    converts the row to ``cancelled`` rather than deleting it, so a presigned
    or SAS link would otherwise sit here until the 30-day terminal purge.
    """
    await db.execute(
        text(
            "UPDATE catalog.procrastinate_jobs "
            "SET args = args - 'token' - 'url' "
            "WHERE status NOT IN ('todo', 'doing') "
            "AND (args ? 'token' OR args ? 'url')"
        )
    )
    await db.commit()


def _stale_running_message(lease_seconds: float) -> FixedReason:
    return FixedReason(
        f"Stale: running for over {int(lease_seconds) // 60} minutes",
        code="worker_lost",
    )


def _childless_fan_out_parent():
    """Predicate: no job names this row as its fan-out parent."""
    return text(
        "NOT EXISTS (SELECT 1 FROM catalog.ingest_jobs c"
        " WHERE c.user_metadata->>'fan_out_parent_id' = ingest_jobs.id::text)"
    )


def _aware_stamp(job: IngestJob, key: str) -> datetime | None:
    """The timezone-aware ISO timestamp ``user_metadata[key]``, else None."""
    try:
        stamp = datetime.fromisoformat(_metadata(job)[key])
    except (KeyError, TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def _pending_age_basis(job: IngestJob) -> datetime | None:
    """What the pass ages a pending job from.

    ``staged_at``, else ``created_at``, or the dispatch stamp when that is
    later. An unreadable or naive stamp is skipped, which can only make a job
    look older.
    """
    basis = _aware_stamp(job, "staged_at") or job.created_at
    dispatched_at = _aware_stamp(job, COMMIT_ATTEMPTED_METADATA_KEY)
    if basis is None or dispatched_at is None:
        return basis or dispatched_at
    return max(basis, dispatched_at)


def may_be_stale(job: IngestJob, now: datetime) -> bool:
    """Whether ``settle_stale_jobs`` could settle this loaded job at ``now``.

    A free precheck for a caller that settles one job: a job it rejects is one
    the pass would leave alone, and the pass re-checks everything it accepts.
    ``is_held_back`` covers the queue and child rows this cannot see.
    """
    if job.status == "running":
        liveness = job.heartbeat_at or job.started_at
        lease = (
            ANALYSIS_MATERIALIZE_LEASE_SECONDS
            if "analysis" in (job.user_metadata or {})
            else JOB_TIMEOUT_SECONDS
        )
        return liveness is not None and (now - liveness).total_seconds() > lease
    if job.status == "pending":
        basis = _pending_age_basis(job)
        cutoff = stale_pending_cutoff_seconds(
            completion_bound=_waits_the_longer_cutoff(job)
        )
        return basis is not None and (now - basis).total_seconds() > cutoff
    if job.status == "fanned_out":
        return (
            job.completed_at is not None
            and (now - job.completed_at).total_seconds()
            > FAN_OUT_CHILDLESS_GRACE_SECONDS
        )
    return False


async def is_held_back(db: AsyncSession, job: IngestJob) -> bool:
    """Whether the row that makes the pass leave this job alone still exists.

    One read of the pass's own predicate for the job's status: a live queue
    row for a pending job, an unclaimed one for a running job, and a child for
    a fan-out parent. Meant for a job ``may_be_stale`` accepted.
    """
    if job.status == "pending":
        free = no_live_procrastinate_job()
    elif job.status == "running":
        free = no_unclaimed_queue_entry()
    else:
        free = _childless_fan_out_parent()
    return not await db.scalar(select(free).where(IngestJob.id == job.id))


async def settle_stale_jobs(
    db: AsyncSession, now: datetime, *, job_ids: Sequence[uuid.UUID] | None = None
) -> StaleCleanupOutcome:
    """Settle stale jobs, VRT regenerations and refresh runs, without committing.

    The one settlement pass the lifespan sweep, worker startup recovery, the
    job status poll and manifest reservation expiry share. Stale rules:
      - pending: older than ``stale_pending_cutoff_seconds`` AND no live
        Procrastinate job (a true orphan, never queued)
      - running: heartbeat_at/started_at older than the job's lease:
        ANALYSIS_MATERIALIZE_LEASE_SECONDS for an analysis job, else
        JOB_TIMEOUT_SECONDS
      - fanned_out: still childless past ``FAN_OUT_CHILDLESS_GRACE_SECONDS``

    Each stale job ends through the job ledger in its own SAVEPOINT, fenced on
    the status and attempt read here, with its class's rule checked again
    under the row lock. Running candidates are locked when read and skip rows
    a task holds; the others are taken in creation order, so two concurrent
    passes wait on each other rather than deadlock, and each row ends once. A
    hook that raises rolls back its row's end and stops the pass. Each
    owner's stale pass then runs once: VRT RasterAsset rows stuck
    'regenerating' use JOB_TIMEOUT_SECONDS. ``job_ids`` limits all of it to
    those jobs. The outcome carries no purge or reap counts.
    """
    scope = () if job_ids is None else (IngestJob.id.in_(job_ids),)
    pending: list[tuple[uuid.UUID, str]] = []

    # The 1h policy applies only to rows that never bound bytes.
    # The guard is FALSY, not IS NULL — every creator writes "" for file_path.
    unbound = stale_pending_clauses(now, completion_bound=False)
    never_dispatched = abandoned_upload()
    for job_id, attempt_id, abandoned in await _stale_candidates(
        db, select(IngestJob.id, IngestJob.attempt_id, never_dispatched), unbound, scope
    ):
        # An upload nobody ever committed is cancelled, not failed.
        status = "cancelled" if abandoned else "failed"
        ended = await end_stale(
            db,
            job_id,
            attempt_id,
            expect="pending",
            still_stale=(
                *unbound,
                never_dispatched if abandoned else not_(never_dispatched),
            ),
            status=status,
            code="never_started",
            reason=ABANDONED_UPLOAD_MESSAGE
            if abandoned
            else STALE_PENDING_UNBOUND_MESSAGE,
        )
        if ended.outcome is Outcome.LANDED:
            pending.append((job_id, status))

    # The bound half. The purge only takes terminal rows, so without this
    # backstop a bucket upload nobody committed would stay pending forever. A
    # dispatched row here was committed, so it reports that it never queued.
    bound = stale_pending_clauses(now, completion_bound=True)
    dispatched = dispatch_attempted()
    for job_id, attempt_id, was_dispatched in await _stale_candidates(
        db, select(IngestJob.id, IngestJob.attempt_id, dispatched), bound, scope
    ):
        ended = await end_stale(
            db,
            job_id,
            attempt_id,
            expect="pending",
            still_stale=(*bound, dispatched if was_dispatched else not_(dispatched)),
            status="failed",
            code="never_started",
            reason=STALE_PENDING_UNBOUND_MESSAGE
            if was_dispatched
            else STALE_PENDING_BOUND_MESSAGE,
        )
        if ended.outcome is Outcome.LANDED:
            pending.append((job_id, "failed"))

    is_analysis = IngestJob.user_metadata.has_key("analysis")
    liveness = func.coalesce(IngestJob.heartbeat_at, IngestJob.started_at)
    expired = (
        IngestJob.status == "running",
        or_(
            liveness < now - timedelta(seconds=JOB_TIMEOUT_SECONDS),
            and_(
                is_analysis,
                liveness < now - timedelta(seconds=ANALYSIS_MATERIALIZE_LEASE_SECONDS),
            ),
        ),
        no_unclaimed_queue_entry(),
    )
    running: list[uuid.UUID] = []
    # Candidates are locked `FOR UPDATE SKIP LOCKED` as they are
    # read — a phase-2 write holds `FOR NO KEY UPDATE`, and waiting on it
    # would stall the whole pass behind one task's swap.
    for job_id, attempt_id, analysis in await _stale_candidates(
        db,
        select(IngestJob.id, IngestJob.attempt_id, is_analysis),
        expired,
        scope,
        skip_locked=True,
    ):
        lease = ANALYSIS_MATERIALIZE_LEASE_SECONDS if analysis else JOB_TIMEOUT_SECONDS
        ended = await end_stale(
            db,
            job_id,
            attempt_id,
            expect="running",
            still_stale=expired,
            status="failed",
            code="worker_lost",
            reason=_stale_running_message(lease),
        )
        if ended.outcome is Outcome.LANDED:
            running.append(job_id)

    # A childless `fanned_out` parent past the grace, inside the
    # retention horizon, is the signature of a dispatch interrupted pre-commit.
    # A dispatch still looping reclaims this row on its way out.
    childless = [
        IngestJob.status == "fanned_out",
        IngestJob.completed_at.is_not(None),
        IngestJob.completed_at
        < now - timedelta(seconds=FAN_OUT_CHILDLESS_GRACE_SECONDS),
        _childless_fan_out_parent(),
    ]
    if settings.ingest_jobs_retention_days > 0:
        childless.append(
            IngestJob.completed_at
            >= now - timedelta(days=settings.ingest_jobs_retention_days)
        )
    childless_fanout_ids: list[uuid.UUID] = []
    for job_id, attempt_id in await _stale_candidates(
        db, select(IngestJob.id, IngestJob.attempt_id), childless, scope
    ):
        ended = await end_stale(
            db,
            job_id,
            attempt_id,
            expect="fanned_out",
            still_stale=childless,
            status="failed",
            code="dispatch_interrupted",
            reason=FAN_OUT_DISPATCH_INTERRUPTED_MESSAGE,
            # The marker _retry_capability refuses on; a generic
            # retry would import ONE default layer of a multi-layer file.
            values={
                "user_metadata": func.coalesce(
                    IngestJob.user_metadata, text("'{}'::jsonb")
                ).op("||")(
                    text(f"'{{\"{FAN_OUT_INTERRUPTED_METADATA_KEY}\": true}}'::jsonb")
                )
            },
        )
        if ended.outcome is Outcome.LANDED:
            childless_fanout_ids.append(job_id)
    if childless_fanout_ids:
        log.warning(
            "childless_fanned_out_parents_failed",
            job_ids=[str(job_id_) for job_id_ in childless_fanout_ids],
        )

    # After the job ends, which supply one of the facts the run pass requires.
    # The VRT pass resolves a dead generation's keys, and the caller
    # reaps them only after its commit, like _staged_paths.
    linked = await run_stale_passes(db, now, job_ids=job_ids)
    if linked.refresh_runs_cancelled:
        log.info(
            "abandoned_refresh_runs_cancelled", count=linked.refresh_runs_cancelled
        )

    pending_cancelled = sum(1 for _job_id, status in pending if status == "cancelled")
    return StaleCleanupOutcome(
        pending_failed=len(pending) - pending_cancelled,
        pending_cancelled=pending_cancelled,
        running_failed=len(running),
        vrt_assets_recovered=linked.vrt_assets_recovered,
        vrt_generations_failed=linked.vrt_generations_failed,
        terminal_jobs_purged=0,
        staged_paths_considered=0,
        local_files_reaped=0,
        storage_objects_reaped=0,
        staged_paths_skipped=0,
        staged_cleanup_failures=0,
        _refresh_runs_reconciled=linked.refresh_runs_cancelled,
        _stale_generation_storage_keys=linked.storage_keys,
        _settled_running_ids=tuple(running),
        _settled_pending=tuple(pending),
    )


async def _stale_candidates(
    db: AsyncSession,
    columns: Select,
    rule: Sequence,
    scope: Sequence,
    *,
    skip_locked: bool = False,
) -> list:
    """The rows one stale class's rule matches, oldest first."""
    statement = columns.where(*rule, *scope).order_by(
        IngestJob.created_at, IngestJob.id
    )
    if skip_locked:
        statement = statement.with_for_update(skip_locked=True)
    return list((await db.execute(statement)).all())


@overload
async def fail_stale_jobs(
    db: AsyncSession,
    *,
    commit: bool = True,
    detailed: Literal[False] = False,
) -> tuple[int, int]: ...


@overload
async def fail_stale_jobs(
    db: AsyncSession,
    *,
    commit: bool = True,
    detailed: Literal[True],
) -> StaleCleanupOutcome: ...


async def fail_stale_jobs(
    db: AsyncSession,
    *,
    commit: bool = True,
    detailed: bool = False,
) -> tuple[int, int] | StaleCleanupOutcome:
    """Settle stale jobs, purge terminal jobs past retention, and reap artifacts.

    The default two-item tuple preserves the background-sweeper contract.
    ``detailed=True`` returns the complete operational outcome for the admin
    endpoint and its audit event. ``settle_stale_jobs`` holds the stale rules.
    """
    from app.processing.ingest.publish_followups import run_owed_publish_followups
    from app.processing.raster.vrt_members import reclaim_retained_cogs

    now = datetime.now(timezone.utc)
    settled = await settle_stale_jobs(db, now)

    terminal_jobs_purged = 0
    staged_paths_considered = 0
    deleted_paths: set[str] = set()
    deleted_presigned_keys: set[str] = set()

    # Purge terminal jobs past retention, cut on finished-at so
    # the sweep's own completed_at=now survives. 0 = keep forever; each
    # dataset's latest complete job is exempt, by the predicate
    # /jobs/by-dataset/{id} reads it with.
    if settings.ingest_jobs_retention_days > 0:
        retention_cutoff = now - timedelta(days=settings.ingest_jobs_retention_days)
        latest_complete_ids = (
            select(IngestJob.id)
            .where(
                IngestJob.status == "complete",
                IngestJob.dataset_id.is_not(None),
                published_more_than_sharing(),
            )
            .distinct(IngestJob.dataset_id)
            .order_by(IngestJob.dataset_id, IngestJob.created_at.desc())
        )
        # Manifest apply looks up the newest complete job per manifest_key, so
        # that row is exempt too or the next apply duplicates.
        manifest_key = IngestJob.user_metadata["manifest_key"].astext
        latest_manifest_ids = (
            select(IngestJob.id)
            .where(
                IngestJob.status == "complete",
                manifest_key.is_not(None),
                # The mirrored lookup joins Dataset, so a job whose
                # dataset was deleted cannot influence reapply.
                IngestJob.dataset_id.is_not(None),
            )
            .distinct(manifest_key)
            .order_by(
                manifest_key,
                IngestJob.completed_at.desc(),
                IngestJob.created_at.desc(),
            )
        )
        # A presigned job's ROW carries the post-expiry
        # sweep's markers. Owned = key prefix matches the ROW'S OWN id
        # (fan-out children clone s3_key).
        presigned_url_may_still_be_live = and_(
            IngestJob.user_metadata["s3_key"].astext.is_not(None),
            IngestJob.user_metadata["s3_key"].astext.like(
                func.concat("staging/", IngestJob.id, "/%")
            ),
            IngestJob.created_at
            >= now
            - timedelta(
                seconds=MAX_PRESIGNED_URL_LIFETIME_SECONDS
                + _RECHECK_TRANSFER_MARGIN_SECONDS
            ),
        )
        purge_clauses = [
            IngestJob.status.not_in(ACTIVE_STATUSES),
            func.coalesce(IngestJob.completed_at, IngestJob.created_at)
            < retention_cutoff,
            IngestJob.id.not_in(latest_complete_ids),
            IngestJob.id.not_in(latest_manifest_ids),
            not_(presigned_url_may_still_be_live),
            not_(holds_unarchived_original()),
            attempt_tables.owns_no_staging_table(),
        ]
        # A row still naming an unreaped artifact is the pending-reap record,
        # so it stays. One statement, so a retry can't flip a candidate
        # mid-way; a row someone holds, such as a blocked job whose upload an
        # acceptance is reusing, is skipped until a later pass.
        purgeable = (
            select(IngestJob.id)
            .where(*purge_clauses, not_(_carries_unreaped_artifacts()))
            .with_for_update(skip_locked=True)
        )
        deleted = await db.execute(
            delete(IngestJob)
            .where(IngestJob.id.in_(purgeable))
            .returning(IngestJob.id, IngestJob.file_path, IngestJob.user_metadata)
        )
        deleted_rows = deleted.all()
        terminal_jobs_purged = len(deleted_rows)
        deleted_paths = {fp for (_id, fp, _um) in deleted_rows if fp}
        # A purged presigned job's staging key is the one
        # reference left to an object the client's PUT URL can still recreate.
        deleted_presigned_keys = {
            key
            for (job_row_id, fp, um) in deleted_rows
            if (key := owned_presigned_staging_key(job_row_id, um, fp))
        }
        if deleted_rows:
            log.info(
                "Purged ingest jobs past retention",
                purged=len(deleted_rows),
                retention_days=settings.ingest_jobs_retention_days,
            )

        # This purge is the retention policy for staged files: a path goes
        # only once no surviving row still needs it.
        if deleted_paths:
            survivors = await db.execute(
                select(IngestJob.file_path).where(
                    # One array bind: a bind per path breaks past asyncpg's
                    # 32767-argument ceiling on a large backlog.
                    IngestJob.file_path
                    == any_(
                        bindparam(
                            "deleted_paths",
                            value=sorted(deleted_paths),
                            type_=ARRAY(String),
                        )
                    ),
                    needs_staged_input(),
                )
            )
            deleted_paths -= set(survivors.scalars())
        staged_paths_considered = len(deleted_paths)

    outcome = await collect_unreaped_artifacts(
        db,
        replace(
            settled,
            terminal_jobs_purged=terminal_jobs_purged,
            staged_paths_considered=staged_paths_considered,
            _staged_paths=tuple(sorted(deleted_paths)),
            _staged_presigned_keys=tuple(sorted(deleted_presigned_keys)),
        ),
    )
    if commit:
        # Never remove an external artifact before a DELETE that may still
        # roll back — a crash after commit can leak an object but can't
        # un-delete a row.
        await db.commit()
        publish_refresh_reconciliation(outcome)
        outcome = await _reap_committed_staged_paths(outcome)
        outcome = await _sweep_expired_presigned_staging(db, outcome, now=now)
        # Starting from the objects is the only way to find one no row references.
        await reconcile_orphaned_staging_objects(db, now=now)
        await reconcile_orphaned_originals(db, now=now)
        await reconcile_orphaned_quicklooks(db, now=now)
        await run_owed_publish_followups()
        await reclaim_retained_cogs()
    if detailed:
        return outcome
    return outcome.pending_failed, outcome.running_failed


_REAPED_ARTIFACT_FIELDS = (
    UNPUBLISHED_STORAGE_KEYS_FIELD,
    ANALYSIS_OUTPUT_TABLE_FIELD,
    UNPUBLISHED_TILESET_ATTEMPTS_FIELD,
)


def _carries_unreaped_artifacts(fields=UNREAPED_ARTIFACT_FIELDS):
    """Predicate: the row still names one of ``fields`` nothing has settled.

    By default that is any artifact or follow-ups, which makes the row the
    pending record the retention purge keeps. A string test on the JSONB blob,
    never a throwing cast.
    """
    return or_(*(carries_unreaped(field) for field in fields))


async def collect_unreaped_artifacts(
    db: AsyncSession, outcome: StaleCleanupOutcome
) -> StaleCleanupOutcome:
    """Add the artifacts terminal job rows still name, for the post-commit reap.

    Every terminal row naming an artifact counts, whatever its age or
    exemption; bounded so a pass can't hold its session open. Rows that owe
    only follow-ups are left out, so they can't fill the batch.
    """
    artifact_rows = await db.execute(
        select(IngestJob.id, IngestJob.user_metadata)
        .where(
            IngestJob.status.not_in(ACTIVE_STATUSES),
            _carries_unreaped_artifacts(_REAPED_ARTIFACT_FIELDS),
        )
        .limit(_ARTIFACT_REAP_BATCH)
    )
    unpublished_storage_keys: list[str] = []
    # The row id rides along so the drop can refuse a name that isn't this
    # job's, without a second read to re-derive ownership.
    unadopted_analysis_tables: list[tuple[uuid.UUID, str]] = []
    unpublished_tileset_attempts: list[str] = []
    for artifact_id, artifact_metadata in artifact_rows.all():
        unpublished_storage_keys.extend(
            unpublished_storage_keys_from_metadata(artifact_metadata)
        )
        unadopted_analysis_tables.extend(
            (artifact_id, name)
            for name in unadopted_analysis_tables_from_metadata(artifact_metadata)
        )
        unpublished_tileset_attempts.extend(
            unpublished_tileset_attempts_from_metadata(artifact_metadata)
        )
    return replace(
        outcome,
        _unpublished_storage_keys=tuple(sorted(set(unpublished_storage_keys))),
        _unadopted_analysis_tables=tuple(sorted(set(unadopted_analysis_tables))),
        _unpublished_tileset_attempts=tuple(sorted(set(unpublished_tileset_attempts))),
    )


async def audit_settled_embedding_backfill(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    user_metadata: dict | None,
    created_by: uuid.UUID | None,
    error_code: str,
    settled_by: uuid.UUID | None = None,
    ip_address: str | None = None,
) -> None:
    """Close an embedding backfill's audit trail when a sweeper settles its row.

    The job row and audit trail are written together by
    whichever actor settles the job — after a hard kill, that's the sweeper.
    Emitted on the caller's session so both commit or roll back as one. A
    no-op for any other kind of job. ``ip_address`` is the request behind the
    settlement; a sweep has none.
    """
    marker = (user_metadata or {}).get(EMBEDDING_BACKFILL_METADATA_KEY)
    if not marker:
        return
    # The DATABASE decides which actor's terminal entry wins
    # (`uq_audit_logs_terminal_embedding_backfill`); SAVEPOINT so losing the
    # race rolls back only this insert. Actor = settler.
    actor = settled_by if settled_by is not None else created_by
    try:
        async with session.begin_nested():
            await _emit_terminal_backfill_event(
                session, marker, job_id, actor, error_code, ip_address
            )
    except IntegrityError:
        log.info(
            "embedding_backfill_terminal_audit_already_recorded",
            job_id=str(job_id),
            skipped_error_code=error_code,
        )


async def _emit_terminal_backfill_event(
    session: AsyncSession,
    marker: dict,
    job_id: uuid.UUID,
    actor: uuid.UUID | None,
    error_code: str,
    ip_address: str | None,
) -> None:
    """Write the one terminal entry; ``actor`` is whoever settled the run."""
    # Deferred by design to preserve the platform -> modules layer boundary.
    from app.modules.audit.service import AuditEvent, audit_emit

    await audit_emit(
        session,
        AuditEvent(
            user_id=actor,
            # Literal, not the constant: test_audit_action_registry checks
            # every emit site statically and cannot resolve a name. The
            # other writer of this action is the admin backfill task.
            action="embedding.backfill",
            resource_type="record_embedding",
            details={
                "force": bool(marker.get("force")),
                "operation_id": marker.get("operation_id"),
                "job_id": str(job_id),
                "outcome": "failed",
                "error_code": error_code,
            },
            # None for a sweep: no request is behind it, and inventing one
            # would be a fiction in a record whose purpose is attribution.
            ip_address=ip_address,
        ),
    )
