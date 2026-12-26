"""Retry or release the archive of a published job held for review.

A job whose original GeoLens could neither archive nor owe again keeps its
archive flags, and so its staged upload, with an ``archive_review`` reason.
Retry owes the archive again, as the stale-job sweep owes one, and runs it at
once. Release accepts that the original may be lost: it takes the flags and
the reason off, so nothing keeps the upload for the job any more, and deletes
nothing itself. An upload storage can still read is released only when the
caller sends back the token naming the files it was shown.

Both take the job's row, then the dataset's catalog rows, the order a dataset
delete takes them, and judge the caller, the hold and the title again holding
them. Storage is read holding the job's row alone.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from fastapi import HTTPException, status
from sqlalchemy import Text, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.core.url_redaction import redact_url_credentials
from app.platform.catalog_locks import bounded_row_lock
from app.platform.jobs.models import (
    ARCHIVE_OWED_KEY_METADATA_KEY,
    ARCHIVE_PENDING_METADATA_KEY,
    ARCHIVE_RELEASED_METADATA_KEY,
    ARCHIVE_REVIEW_METADATA_KEY,
    IngestJob,
    owned_presigned_staging_key,
)
from app.platform.jobs.schemas import ArchiveHoldResponse

log = structlog.get_logger()

_HOLD_KEYS = (
    "archive_failed",
    "archive_error",
    ARCHIVE_PENDING_METADATA_KEY,
    ARCHIVE_REVIEW_METADATA_KEY,
    ARCHIVE_OWED_KEY_METADATA_KEY,
)


def _refusal(status_code: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(
        status_code, detail={"code": code, "message": message, **extra}
    )


def _held(job: IngestJob) -> bool:
    """Whether the row holds an unarchived original, as ``holds_unarchived_original`` reads it."""
    metadata = job.user_metadata or {}
    return (
        job.status == "complete"
        and job.dataset_id is not None
        and (
            metadata.get("archive_failed") is not None
            or metadata.get(ARCHIVE_PENDING_METADATA_KEY) is not None
        )
    )


def held_upload_path(job: IngestJob) -> str | None:
    """Where a job held for review records its upload, for an administrator to
    put the original back; None for any other job."""
    review = (job.user_metadata or {}).get(ARCHIVE_REVIEW_METADATA_KEY)
    if not _held(job) or review is None or not job.file_path:
        return None
    return redact_url_credentials(job.file_path)


def _answer(job: IngestJob, *, already: bool) -> ArchiveHoldResponse:
    metadata = job.user_metadata or {}
    upload_readable = False
    if _held(job):
        reason = metadata.get(ARCHIVE_REVIEW_METADATA_KEY)
        state = "owed" if reason is None else "held"
    elif isinstance(released := metadata.get(ARCHIVE_RELEASED_METADATA_KEY), dict):
        state, reason = "released", released.get("reason")
        upload_readable = released.get("upload_readable") is True
    else:
        state, reason = "not_held", None
    return ArchiveHoldResponse(
        id=job.id,
        state=state,
        reason=reason,
        upload_readable=upload_readable,
        already=already,
    )


async def admitted_job(
    db: AsyncSession, job_id: uuid.UUID, user: Identity
) -> tuple[IngestJob, Any]:
    """The completed job and its dataset, once ``user`` may write the dataset.

    404 when either is missing, 409 ``job_not_published`` for a job that
    never completed.
    """
    from app.modules.catalog.authorization import check_dataset_write_access
    from app.modules.catalog.datasets.domain.service import get_dataset

    job = await db.scalar(select(IngestJob).where(IngestJob.id == job_id))
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Job not found")
    dataset = None
    if job.dataset_id is not None:
        dataset = await get_dataset(db, job.dataset_id)
    if dataset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    await check_dataset_write_access(db, dataset, dataset.id, user)
    if job.status != "complete":
        raise _refusal(
            status.HTTP_409_CONFLICT,
            "job_not_published",
            "Only a completed job has an archive to retry or release.",
        )
    return job, dataset


async def _lock_job(db: AsyncSession, job: IngestJob, dataset: Any) -> IngestJob:
    """The job's row, locked and read as committed now; 404 once its dataset is gone."""
    locked = (
        await bounded_row_lock(
            db,
            select(IngestJob)
            .where(IngestJob.id == job.id)
            .with_for_update()
            .execution_options(populate_existing=True),
            message="Another request holds this job's row.",
        )
    ).scalar_one_or_none()
    if locked is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Job not found")
    if locked.dataset_id != dataset.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    return locked


async def _lock_catalog(db: AsyncSession, dataset: Any) -> str | None:
    """Take the dataset's catalog rows, judge the caller again, and read the title as committed now."""
    from app.modules.catalog.authorization import lock_dataset_rows_for_write
    from app.modules.catalog.datasets.domain.models import Record

    await lock_dataset_rows_for_write(db, dataset)
    return await db.scalar(select(Record.title).where(Record.id == dataset.record_id))


@dataclass(frozen=True)
class _Readable:
    """A copy of the upload that can still be read, and whether the cleanup sweeps delete it once released."""

    location: str
    size: int
    version: str
    swept: bool


def _local_upload(job: IngestJob) -> _Readable | None:
    """The local file the job's ``file_path`` names, or None when there is none; raises when it can't tell."""
    from app.core.tenancy import is_multi_tenant
    from app.processing.ingest.publish_followups import (
        _in_staging_dir,
        staged_file_stat,
    )

    if not job.file_path:
        return None
    path = Path(job.file_path)
    if not (path.is_absolute() or not is_multi_tenant()):
        return None
    info = staged_file_stat(path)
    if info is None:
        return None
    # The retention purge deletes any staged file once the job's row goes.
    swept = _in_staging_dir(job.file_path)
    return _Readable(job.file_path, info.st_size, str(info.st_mtime_ns), swept)


async def _object_version(physical: str) -> str:
    """When storage last wrote the object at ``physical``; raises when it isn't listed."""
    from app.platform.storage import get_storage

    async for page in get_storage().iter_object_pages(physical):
        for entry in page:
            if entry.key == physical:
                return entry.last_modified.isoformat()
    raise FileNotFoundError(physical)


async def _uploads_in_storage(job: IngestJob) -> list[_Readable]:
    """The job's staged upload and the presigned object it owns, as far as storage holds them; raises when it can't tell."""
    from app.platform.storage.titiler_url import resolve_current_storage_key
    from app.processing.ingest.publish_followups import _stored_size

    presigned = owned_presigned_staging_key(job.id, job.user_metadata, job.file_path)
    keys = {presigned}
    if job.file_path and not Path(job.file_path).is_absolute():
        keys.add(job.file_path)
    found = []
    for key in sorted(k for k in keys if k):
        try:
            physical = resolve_current_storage_key(key)
        except ValueError:
            continue
        size = await _stored_size(key)
        if size is not None:
            swept = key == presigned or key.startswith("staging/")
            version = await _object_version(physical)
            found.append(_Readable(physical, size, version, swept))
    return found


def _archive_key(job: IngestJob) -> str | None:
    """The archive key the job's row establishes, as the stale-job sweep reads it."""
    from app.processing.ingest.publish_followups import _established_archive_key

    return _established_archive_key(job) if job.attempt_id else None


@dataclass(frozen=True)
class _Found:
    """What storage holds for a held job; see :func:`_storage_check`."""

    key: str | None
    archived: bool
    upload: bool
    copies: tuple[_Readable, ...]

    @property
    def readable(self) -> bool:
        """Whether any copy of the upload can still be read."""
        return bool(self.copies)

    @property
    def token(self) -> str:
        """Names every readable copy as it is now, so a release confirms the files its caller was shown."""
        seen = sorted((c.location, c.size, c.version) for c in self.copies)
        return hashlib.sha256(json.dumps(seen).encode()).hexdigest()

    @property
    def retryable(self) -> bool:
        """Whether a retry would archive the upload: it owes one when the row names the key and the upload is where ``file_path`` says."""
        return self.key is not None and self.upload and not self.archived


async def _storage_check(job: IngestJob) -> _Found:
    """The job's archive key, whether a whole archive is under it, and whether the upload can be read.

    An object at the key counts as whole when it is as large as the local
    upload, or, with no local upload, when no archive attempt has failed, the
    rule the follow-ups confirm an archive by. The upload can be read when
    its local file is there, or storage holds its staging key or the
    presigned object it owns. Only a place that says the file isn't there
    counts as its absence: raises when the filesystem or storage can't tell.
    """
    from app.processing.ingest.publish_followups import _stored_size, _upload_missing

    key = _archive_key(job)
    local = _local_upload(job)
    size = local.size if local is not None else None
    copies = ([local] if local is not None else []) + await _uploads_in_storage(job)
    stored = await _stored_size(key) if key is not None else None
    if stored is None:
        archived = False
    elif size is not None:
        archived = stored == size
    else:
        archived = (job.user_metadata or {}).get("archive_failed") is None
    upload = key is not None and not await _upload_missing(job.file_path)
    return _Found(key, archived, upload, tuple(copies))


async def _storage_unavailable(
    db: AsyncSession, job_id: uuid.UUID, exc: Exception
) -> HTTPException:
    await db.rollback()
    # The class alone: a provider's message can carry an endpoint or a key.
    log.warning(
        "archive_hold_storage_unreadable",
        job_id=str(job_id),
        error_type=type(exc).__name__,
    )
    return _refusal(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "archive_storage_unavailable",
        "Storage could not say whether the archive or the upload exists. Try again later.",
    )


def _audit_details(job: IngestJob, dataset: Any, reason: str, outcome: str) -> dict:
    name = job.source_filename
    return {
        "job_id": str(job.id),
        "dataset_id": str(dataset.id),
        "archive_review": reason,
        "source_filename": redact_url_credentials(name) if name else None,
        "outcome": outcome,
    }


def _without_hold(*, released: dict | None = None):
    """The stored metadata without the hold's flags, with the release marked as ``released`` when given."""
    metadata = IngestJob.user_metadata
    for key in _HOLD_KEYS:
        metadata = metadata.op("-")(literal(key, Text))
    if released is not None:
        marker = {ARCHIVE_RELEASED_METADATA_KEY: released}
        metadata = metadata.op("||")(literal(marker, JSONB))
    return metadata


async def retry_held_archive(
    db: AsyncSession, job: IngestJob, dataset: Any, user: Identity, ip: str | None
) -> ArchiveHoldResponse:
    """Owe the held job's archive again and run it now, when its row and storage show it can be made.

    It can when the row names the archive key and its upload is still there,
    or a whole archive already is, as the stale-job sweep decides. Otherwise
    nothing changes and the job stays held with its reason. A job not held
    for review answers its state. Once the archive has run, the job answers
    ``archived`` or ``owed``, or 404 when its row or dataset went meanwhile.
    """
    from app.modules.audit.service import AuditEvent, audit_emit_required
    from app.processing.ingest.publish_followups import (
        _review_reason,
        owed_archive_again,
        run_publish_followups,
    )

    job = await _lock_job(db, job, dataset)
    metadata = job.user_metadata or {}
    reason = metadata.get(ARCHIVE_REVIEW_METADATA_KEY)
    if not _held(job) or reason is None:
        answer = _answer(job, already=True)
        await db.rollback()
        return answer
    key = _archive_key(job)
    try:
        found = await _review_reason(job, key) if key is not None else reason
    except Exception as exc:  # broad: a store that can't answer decides nothing
        raise await _storage_unavailable(db, job.id, exc) from None
    if found is not None:
        answer = _answer(job, already=True)
        await db.rollback()
        return answer
    await _lock_catalog(db, dataset)
    owed = owed_archive_again(job.attempt_id, metadata, key)
    await db.execute(
        update(IngestJob)
        .where(IngestJob.id == job.id)
        .values(user_metadata=owed.op("-")(literal(ARCHIVE_REVIEW_METADATA_KEY, Text)))
        .execution_options(synchronize_session=False)
    )
    # In the owe's own transaction, so neither lands without the other.
    await audit_emit_required(
        db,
        AuditEvent(
            user_id=user.id,
            action="job.archive_retry",
            resource_type="ingest_job",
            resource_id=job.id,
            details=_audit_details(job, dataset, reason, "owed"),
            ip_address=ip,
        ),
    )
    await db.commit()
    try:
        await run_publish_followups(job.id)
    except Exception as exc:  # broad: the archive stays owed and the sweep retries it
        log.warning(
            "archive_retry_not_run", job_id=str(job.id), error_type=type(exc).__name__
        )
    job = await db.scalar(
        select(IngestJob)
        .where(IngestJob.id == job.id)
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job.dataset_id != dataset.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    answer = _answer(job, already=False)
    # Only the confirmed archive takes the flags off a job whose dataset stays.
    if answer.state == "not_held":
        answer.state = "archived"
    return answer


async def release_held_archive(
    db: AsyncSession,
    job: IngestJob,
    dataset: Any,
    user: Identity,
    confirm_title: str,
    ip: str | None,
    *,
    readable_upload_token: str | None = None,
) -> ArchiveHoldResponse:
    """Release the hold of a job held for review once ``confirm_title`` is what :func:`_confirmation` asks for.

    Storage is checked first. A whole archive under the job's key is
    confirmed instead. An upload a retry could archive refuses the release
    with 409 ``original_readable``. Any other upload storage can still read
    refuses it with 409 ``upload_readable``, listing every readable copy and
    a token naming them as they are, until ``readable_upload_token`` is that
    token as storage shows it now, read holding the job's row. A job
    not held for review answers its state, or 409 ``archive_owed`` while its
    archive is owed.
    """
    from app.modules.audit.service import AuditEvent, audit_emit_required

    if _confirmation(dataset.record.title, dataset) != confirm_title:
        raise _title_mismatch()
    job = await _lock_job(db, job, dataset)
    reason = (job.user_metadata or {}).get(ARCHIVE_REVIEW_METADATA_KEY)
    if not _held(job) or reason is None:
        answer = _answer(job, already=True)
        await db.rollback()
        if answer.state == "owed":
            raise _refusal(
                status.HTTP_409_CONFLICT,
                "archive_owed",
                "This job's archive is owed and retried automatically; only a "
                "job held for review can be released.",
            )
        return answer
    try:
        found = await _storage_check(job)
    except Exception as exc:  # broad: a store that can't answer releases nothing
        raise await _storage_unavailable(db, job.id, exc) from None
    if found.retryable:
        await db.rollback()
        raise _refusal(
            status.HTTP_409_CONFLICT,
            "original_readable",
            "The upload can still be read. Retry the archive instead.",
        )
    if found.readable and not found.archived and readable_upload_token != found.token:
        await db.rollback()
        raise _refusal(
            status.HTTP_409_CONFLICT,
            "upload_readable",
            "The upload can still be read. Confirm the files listed to release it.",
            locations=[
                {
                    "location": redact_url_credentials(copy.location),
                    "deleted_by_cleanup": copy.swept,
                }
                for copy in found.copies
            ],
            token=found.token,
        )
    title = await _lock_catalog(db, dataset)
    if _confirmation(title, dataset) != confirm_title:
        await db.rollback()
        raise _title_mismatch()
    archived = found.archived
    outcome = "archived" if archived else "released"
    readable = found.readable and not archived
    marker = None if archived else {"reason": reason, "upload_readable": readable}
    await db.execute(
        update(IngestJob)
        .where(IngestJob.id == job.id)
        .values(user_metadata=_without_hold(released=marker))
        .execution_options(synchronize_session=False)
    )
    details = _audit_details(job, dataset, reason, outcome)
    details["upload_readable"] = readable
    # In the release's own transaction, so neither lands without the other.
    await audit_emit_required(
        db,
        AuditEvent(
            user_id=user.id,
            action="job.archive_release",
            resource_type="ingest_job",
            resource_id=job.id,
            details=details,
            ip_address=ip,
        ),
    )
    await db.commit()
    log.info(
        "archive_hold_released" if outcome == "released" else "archive_hold_confirmed",
        job_id=str(job.id),
        dataset_id=str(dataset.id),
        reason=reason,
    )
    return ArchiveHoldResponse(
        id=job.id,
        state=outcome,
        reason=None if archived else reason,
        upload_readable=readable,
    )


def _confirmation(title: str | None, dataset: Any) -> str:
    """What the caller types to release: the title, or the dataset's id when the title is blank or has a line break, which a text field drops."""
    if not title or "\n" in title or "\r" in title:
        return str(dataset.id)
    return title


def _title_mismatch() -> HTTPException:
    return _refusal(
        status.HTTP_400_BAD_REQUEST,
        "title_mismatch",
        "The title does not match the dataset's title.",
    )
