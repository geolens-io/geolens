"""Whether a manifest key is busy or held, and the reservation that claims it.

The key lock, the in-flight and held reads, the staleness rule and the fenced
stage exits answer one question, so they live together rather than in step.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import and_, bindparam, desc, func, not_, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.db.tenant_session import current_tenant_var
from app.core.tenancy import is_multi_tenant
from app.platform.extensions import get_processing_port
from app.platform.jobs import ledger
from app.platform.jobs.models import (
    ACTIVE_STATUSES,
    MANIFEST_STAGE_METADATA_KEY,
    MANIFEST_UPLOAD_CREDIT_FIELD,
    IngestJob,
    commit_attempted_marker,
)
from app.platform.jobs.sweep import (
    settle_stale_jobs,
    stale_pending_clauses,
    unclaimed_upload,
)
from app.platform.refresh.job_runs import stored_review_reasons
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.refresh.verification import held_live_version
from app.processing.ingest.manifest_schemas import (
    ManifestApplyEntryResult,
    ManifestDataset,
)

if TYPE_CHECKING:
    from app.processing.ingest.manifest_sources import ManifestPreparedSource

log = structlog.get_logger()

MANIFEST_STAGE_DOWNLOADING = "downloading"

# Names no id: the row this attempt owned is terminal, and the row that
# replaced it belongs to a different request.
RESERVATION_LOST_MESSAGE = (
    "Manifest dataset apply lost its reservation while the source was being "
    "staged; re-apply the manifest."
)


@dataclass
class ManifestQuotaReservation:
    """Request-local admission ledger for jobs not yet visible in catalog usage."""

    bytes_admitted: int = 0
    datasets_admitted: int = 0

    def reserve(self, *, incoming_bytes: int, creates_dataset: bool) -> None:
        self.bytes_admitted += incoming_bytes
        if creates_dataset:
            self.datasets_admitted += 1

    def reserve_replacement(self, incoming_bytes: int, credited: int) -> int:
        """Charge only growth. A smaller file frees nothing until it publishes."""
        charged = max(0, incoming_bytes - credited)
        self.reserve(incoming_bytes=charged, creates_dataset=False)
        return charged

    def release(self, *, incoming_bytes: int, creates_dataset: bool) -> None:
        self.bytes_admitted = max(0, self.bytes_admitted - incoming_bytes)
        if creates_dataset:
            self.datasets_admitted = max(0, self.datasets_admitted - 1)


@dataclass(frozen=True)
class ReservedEntry:
    """A committed reservation plus everything staging it needs afterwards.

    Plain values beyond the job row itself: the session is free to serve
    another request between the reservation commit and the staging bind.
    """

    job: IngestJob
    prepared: ManifestPreparedSource
    dataset_id: uuid.UUID | None
    max_size_bytes: int
    quota_byte_limit: int | None

    @property
    def creates_dataset(self) -> bool:
        """An entry with no existing dataset to replace is creating one."""
        return self.dataset_id is None


async def latest_completed_manifest_job(
    db: AsyncSession, key: str
) -> tuple[IngestJob, object] | None:
    Dataset = get_processing_port().get_dataset_orm_class()
    result = await db.execute(
        select(IngestJob, Dataset)
        .options(joinedload(Dataset.record))
        .join(Dataset, IngestJob.dataset_id == Dataset.id)
        .where(
            IngestJob.status == "complete",
            IngestJob.user_metadata["manifest_key"].astext == key,
        )
        .order_by(desc(IngestJob.completed_at), desc(IngestJob.created_at))
        .limit(1)
    )
    row = result.one_or_none()
    if row is None:
        return None
    return row[0], row[1]


def downloading_stage_marker() -> dict[str, str]:
    """The metadata a reservation carries between its insert and its staging."""
    return {MANIFEST_STAGE_METADATA_KEY: MANIFEST_STAGE_DOWNLOADING}


async def lock_manifest_key(db: AsyncSession, key: str) -> None:
    """Serialize check-and-reserve for one of the tenant's manifest keys.

    Transaction-scoped and blocking. End the transaction before any network
    I/O and before the next entry, or two manifests deadlock on two keys.
    """
    tenant = current_tenant_var.get() if is_multi_tenant() else None
    scope = key if tenant is None else f"{tenant}:{key}"
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"manifest_apply:{scope}"},
    )


def upload_credit(key: str, dataset_id: uuid.UUID) -> dict[str, str]:
    """The manifest target a pending upload can replace."""
    return {"key": key, "dataset_id": str(dataset_id)}


async def claim_upload(
    db: AsyncSession,
    *,
    job_id: uuid.UUID,
    attempt_id: uuid.UUID | None,
    file_path: str,
    owner: uuid.UUID,
    metadata: dict[str, object],
    dataset_id: uuid.UUID | None,
    source_layer: str | None,
) -> IngestJob | None:
    """Make the caller's pending upload this entry's reservation. Does not commit.

    One fenced pending -> running write: the row must still be the owner's
    unclaimed upload, at the attempt and file the caller checked. None on a
    miss, which never says which condition failed.

    The claim also writes the dispatch stamp, which shuts the import commit
    door on this upload for good, and starts a fresh attempt: the upload keeps
    its job id, so only the attempt tells this claim from a later one.
    """
    credit = IngestJob.user_metadata[MANIFEST_UPLOAD_CREDIT_FIELD]
    eligible = credit.astext.is_(None)
    if dataset_id is not None:
        eligible |= credit == upload_credit(metadata["manifest_key"], dataset_id)
    metadata = {**metadata, **commit_attempted_marker()}
    values: dict[str, object] = {
        "user_metadata": func.coalesce(
            func.nullif(IngestJob.user_metadata, text("'null'::jsonb")),
            text("'{}'::jsonb"),
        ).op("||", return_type=JSONB)(
            bindparam("manifest_fields", value=metadata, type_=JSONB)
        ),
        "source_layer": source_layer,
    }
    if dataset_id is not None:
        values["dataset_id"] = dataset_id
    if not await ledger.claim(
        db,
        job_id,
        attempt_id,
        new_attempt=True,
        values=values,
        require=(
            IngestJob.created_by == owner,
            IngestJob.file_path == file_path,
            unclaimed_upload(),
            eligible,
            # Not one the stale sweep could settle now, which the read checked
            # before the hash and the key-lock wait.
            not_(
                and_(
                    *stale_pending_clauses(
                        datetime.now(timezone.utc),
                        completion_bound=file_path.startswith("staging/"),
                    )
                )
            ),
        ),
    ):
        return None
    return await db.get(IngestJob, job_id, populate_existing=True)


async def latest_in_flight_manifest_job(db: AsyncSession, key: str) -> IngestJob | None:
    """The newest queued, running, or reserved job for ``key``, if any."""
    result = await db.execute(
        select(IngestJob)
        .where(
            IngestJob.status.in_(ACTIVE_STATUSES),
            IngestJob.user_metadata["manifest_key"].astext == key,
        )
        .order_by(desc(IngestJob.created_at))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def active_replacement_dataset(
    db: AsyncSession, job: IngestJob, owner: uuid.UUID
) -> object | None:
    """Resolve the caller's active replacement. The dataset still needs an owner check."""
    if (
        job.created_by != owner
        or job.dataset_id is None
        or not (job.user_metadata or {}).get("reupload")
    ):
        return None
    return await get_processing_port().get_dataset(db, job.dataset_id)


async def held_entry(
    db: AsyncSession,
    entry: ManifestDataset,
    fingerprint: str,
    completed_job: IngestJob,
    dataset: object,
) -> ManifestApplyEntryResult | None:
    """The ``blocked`` result for an entry whose last apply is held for review.

    None unless applying the unchanged entry again would only repeat the hold:
    the key's newest held job must carry ``fingerprint``, have its run admitted
    after the last completed import finished (an upload's job is older than
    its apply), and still be acceptable: its acceptance unspent, the
    dataset's data at the version it was held against, and the copy apply
    staged still on disk. A raw seed is the entry's own source, so applying
    again could not restage it.
    """
    row = (
        await db.execute(
            select(IngestJob, DatasetRefreshRun)
            .join(DatasetRefreshRun, DatasetRefreshRun.ingest_job_id == IngestJob.id)
            .where(
                IngestJob.user_metadata["manifest_key"].astext == entry.key,
                DatasetRefreshRun.status == "blocked",
            )
            .order_by(desc(DatasetRefreshRun.created_at))
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    job, run = row
    verification = run.verification or {}
    # Local: manifest_sources imports this module.
    from app.processing.ingest.manifest_sources import repeated_entry

    if (
        repeated_entry(entry, fingerprint, job.user_metadata or {}) is None
        or job.dataset_id != getattr(dataset, "id", None)
        or run.created_at <= (completed_job.completed_at or completed_job.created_at)
        or "acceptance_consumed_by_run_id" in verification
        or held_live_version(verification) != getattr(dataset, "current_version", None)
        or not job.file_path
    ):
        return None
    staged = Path(job.file_path)
    if staged.name.startswith(f"{job.id}_") and not await asyncio.to_thread(
        staged.exists
    ):
        return None
    return ManifestApplyEntryResult(
        dataset_key=entry.key,
        action="blocked",
        job_id=job.id,
        dataset_id=run.dataset_id,
        run_id=run.id,
        review_reasons=stored_review_reasons(verification),
        message=(
            "Manifest dataset entry is unchanged since its last apply, which "
            f"is blocked for review, so nothing was queued. Accept run {run.id} "
            "to publish it, or change the entry."
        ),
    )


def _without_stage_marker():
    """The row's metadata with the downloading marker removed, as SQL.

    Written as a JSONB key removal rather than from the instance, because both
    callers may hold an expired one.
    """
    return IngestJob.user_metadata.op("-", return_type=JSONB)(
        MANIFEST_STAGE_METADATA_KEY
    )


def _still_downloading():
    """Whether the reservation is still downloading its source, as SQL."""
    return (
        IngestJob.user_metadata[MANIFEST_STAGE_METADATA_KEY].astext
        == MANIFEST_STAGE_DOWNLOADING
    )


async def expire_stale_manifest_reservations(
    db: AsyncSession, key: str, *, now: datetime | None = None
) -> int:
    """Settle reservations for ``key`` whose apply never came back. Returns the count.

    The stale-job pass, limited to this key's downloading reservations, so the
    expiry and the running sweep cannot disagree about which rows are live or
    what a settled one says. Does not commit.

    Settling rather than ignoring is what lets the staging bind's fence catch
    a slow attempt whose reservation was replaced.
    """
    reservations = (
        await db.execute(
            select(IngestJob.id).where(
                IngestJob.status == "running",
                IngestJob.user_metadata["manifest_key"].astext == key,
                _still_downloading(),
            )
        )
    ).scalars()
    job_ids = list(reservations)
    if not job_ids:
        return 0
    outcome = await settle_stale_jobs(
        db, now or datetime.now(timezone.utc), job_ids=job_ids
    )
    return outcome.running_failed


async def bind_reservation_to_staged_source(
    db: AsyncSession, job: IngestJob, *, file_path: str, now: datetime | None = None
) -> bool:
    """Fenced downloading -> staged transition. False means the row is not ours.

    ``staged_at`` is stamped here, so the pending sweep measures from staging
    rather than from a creation that predates the download.
    """
    now = now or datetime.now(timezone.utc)
    if not await ledger.stage(
        db,
        job.id,
        job.attempt_id,
        values={
            "file_path": file_path,
            "user_metadata": _without_stage_marker().op("||", return_type=JSONB)(
                func.jsonb_build_object("staged_at", now.isoformat())
            ),
        },
        require=(_still_downloading(),),
        mirror=job,
    ):
        # Distinguishes a sweep reaping the row from a cancel.
        observed = (
            await db.execute(select(IngestJob.status).where(IngestJob.id == job.id))
        ).scalar_one_or_none()
        log.warning(
            "Manifest reservation bind missed its CAS",
            job_id=str(job.id),
            observed_status=observed,
        )
        return False
    return True


async def release_manifest_reservation(
    db: AsyncSession, job: IngestJob, message: str
) -> bool:
    """Fenced running -> failed for a reservation that never staged its source.

    The shared settlement fences on ``pending``, so the lease needs its own
    exit. The ledger stores ``message`` redacted, since the manifest door
    composes it from an exception.
    """
    return await ledger.fail(
        db,
        job.id,
        job.attempt_id,
        reason=message,
        values={"user_metadata": _without_stage_marker()},
        require=(_still_downloading(),),
        mirror=job,
    )


async def staged_source_is_referenced(
    db: AsyncSession, job_id: uuid.UUID, *, file_path: str
) -> bool:
    """Does the committed row point at these staged bytes?

    Raises rather than guessing. The caller's settlement wrapper resets and
    retries, and keeps the bytes if neither attempt can read.
    """
    row = (
        await db.execute(select(IngestJob.file_path).where(IngestJob.id == job_id))
    ).one_or_none()
    return row is not None and row.file_path == file_path
