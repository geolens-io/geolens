"""A version 2 republish whose entry changes only its dataset's sharing.

The dataset keeps its data, which must still be what its key's last publish
left; otherwise the entry is queued as an update. The apply decides the
entry's visibility and groups as an update's does, then publishes them itself,
in one transaction, through the step a replacement's worker ends with
(``apply_manifest_replacement``) and the checks that worker makes before it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.platform.audit import AuditEvent, audit_emit
from app.platform.cache.tiles import invalidate_catalog_cache
from app.platform.jobs import ledger
from app.platform.jobs.models import ADMITTED_CAPABILITY_METADATA_KEY, IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.refresh.service import ACTIVE_RUN_STATUSES, DatasetBusyError
from app.processing.embeddings.helpers import defer_embedding
from app.processing.ingest.manifest_dataset_fields import (
    ManifestEntryFields,
    changed_since_publish,
    check_job_capabilities,
    granted_now,
    note_more_visible,
    note_raced_warnings,
    refuse_a_share_its_job_refuses,
    resolve_entry_collection,
    resolve_entry_groups,
)
from app.processing.ingest.manifest_publication import decide_publication
from app.processing.ingest.manifest_schemas import (
    ManifestApplyEntryResult,
    ManifestApplyRequest,
    ManifestDataset,
)
from app.processing.ingest.manifest_sources import ManifestPreparedSource
from app.processing.ingest.publication import require_submitter_can_write

SHARING_WOULD_CHANGE = (
    "Manifest dataset sharing would be updated. Its data is unchanged and "
    "would not be imported again."
)
SHARING_CHANGED = (
    "Manifest dataset sharing was updated. Its data is unchanged and was not "
    "imported again."
)


class DataChangedDuringPublish(DatasetBusyError):
    """The dataset's data changed after its sharing was planned. No run is
    left to wait for, so applying again is enough."""

    def __init__(self) -> None:
        super().__init__(
            "The dataset's data changed while its sharing was being published. "
            "Apply the manifest again."
        )


async def needs_import(
    db: AsyncSession, key: str, completed_job: IngestJob, existing: Any
) -> bool:
    """Whether an entry that changes only sharing must import its data too,
    because the dataset isn't known to hold what ``completed_job``, the last
    publish of ``key``, left, or a run of the key is held for review.

    The new sharing was chosen for the entry's data, and what replaced that
    data, such as a restored version, can hold more than the entry shares."""
    if await changed_since_publish(db, completed_job, existing) is not False:
        return True
    return await _held_run_waits(db, key, completed_job)


async def _held_run_waits(db: AsyncSession, key: str, completed_job: IngestJob) -> bool:
    """Whether ``key`` has a run held for review since its last completed
    import. Accepting it later would publish the sharing it was held with,
    so an entry that changes only sharing is queued as a changed entry is."""
    newest = await db.scalar(
        select(DatasetRefreshRun.created_at)
        .join(IngestJob, DatasetRefreshRun.ingest_job_id == IngestJob.id)
        .where(
            IngestJob.user_metadata["manifest_key"].astext == key,
            DatasetRefreshRun.status == "blocked",
        )
        .order_by(desc(DatasetRefreshRun.created_at))
        .limit(1)
    )
    return newest is not None and newest > (
        completed_job.completed_at or completed_job.created_at
    )


async def _refuse_while_data_is_replaced(
    db: AsyncSession, completed_job: IngestJob, existing: Any
) -> None:
    """Raise ``DataChangedDuringPublish`` when the dataset's data changed since
    ``completed_job``, and ``DatasetBusyError`` when a run that may replace it
    is pending or running: that data would land under sharing chosen for other
    data.

    Call holding the dataset's row ``FOR UPDATE``. Inserting a run takes a key
    share of that row for its foreign key, so every run admitted before the
    lock has committed and is read here, and a later one waits for this
    publish to end.
    """
    if await changed_since_publish(db, completed_job, existing) is not False:
        raise DataChangedDuringPublish
    active = await db.scalar(
        select(DatasetRefreshRun.id)
        .where(
            DatasetRefreshRun.dataset_id == existing.id,
            DatasetRefreshRun.status.in_(ACTIVE_RUN_STATUSES),
        )
        .limit(1)
    )
    if active is not None:
        raise DatasetBusyError(
            "A refresh, replacement or restore is running for this dataset."
        )


async def update_sharing(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields,
    prepared: ManifestPreparedSource,
    completed_job: IngestJob,
    existing: Any,
    *,
    job_metadata: Callable[[], dict],
    lock_rows: Callable[[], Awaitable[None]],
) -> ManifestApplyEntryResult:
    """Publish the visibility and groups of an entry whose data matches
    ``completed_job``, the last publish of its key, without importing it
    again.

    The caller has admitted the key's owner and found that the entry needs no
    import (``needs_import``). Raises ``DatasetBusyError`` when the dataset's
    data changed before its rows were locked, or a run that may replace it is
    pending or running; applying again once that ends imports changed data. A
    dry run doesn't look for a run, as an update's doesn't.
    ``job_metadata`` builds what an update's job would store as the entry
    stands, and ``lock_rows`` takes the dataset's catalog rows and judges the
    caller again under them. The job is created and completed in the
    transaction that publishes the sharing, so a refusal or failure leaves
    neither. A dry run writes nothing. Commits.
    """
    await check_job_capabilities(db, user, job_metadata())
    await decide_publication(db, fields, dataset, existing)
    await resolve_entry_collection(db, dataset, user, fields, dry_run=request.dry_run)
    await resolve_entry_groups(db, dataset, user, fields, existing)
    metadata = job_metadata()
    await refuse_a_share_its_job_refuses(db, user, dataset, fields, existing, metadata)
    if request.dry_run:
        note_more_visible(dataset, fields, existing)
        result = ManifestApplyEntryResult(
            dataset_key=dataset.key,
            action="update",
            dataset_id=existing.id,
            message=SHARING_WOULD_CHANGE,
        )
        await db.commit()
        return result

    # Before the job is written: its foreign key takes the dataset's row too,
    # and would wait for a busy one with no lock timeout.
    await lock_rows()
    # Refused, not queued as an update, which takes its run slot before these
    # rows and could deadlock with a job that holds the slot and waits for them.
    await _refuse_while_data_is_replaced(db, completed_job, existing)
    # The record of this publish, which the next apply of the key compares
    # against, as it does a replacement's.
    job = ledger.create(
        db,
        created_by=user.id,
        status="running",
        dataset_id=existing.id,
        source_filename=prepared.source_filename,
        source_layer=prepared.source_layer,
        user_metadata=metadata,
    )
    await db.flush()
    # The checks a replacement's worker makes under the same rows, and its
    # refusals, which fail the entry and roll back everything above.
    await require_submitter_can_write(
        db, existing, job, capability=metadata.get(ADMITTED_CAPABILITY_METADATA_KEY)
    )
    # Local: the task module imports the ingest pipeline.
    from app.processing.ingest.tasks_common import apply_manifest_replacement

    await apply_manifest_replacement(
        db, existing, job_id=str(job.id), user_id=str(user.id), user_metadata=metadata
    )
    note_raced_warnings(fields, dataset, job)
    details: dict[str, object] = {"visibility": existing.record.visibility}
    if fields.groups is not None:
        details["group_ids"] = sorted(map(str, await granted_now(db, existing.id)))
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="metadata.edit",
            resource_type="dataset",
            resource_id=existing.id,
            details=details,
        ),
    )
    await db.flush()
    await ledger.complete(db, job.id, job.attempt_id, mirror=job)
    message = SHARING_CHANGED
    if prepared.kind == "upload" and prepared.upload is not None:
        message += " Cancel the unused upload."
    result = ManifestApplyEntryResult(
        dataset_key=dataset.key,
        action="update",
        job_id=job.id,
        unused_upload_id=prepared.upload.job_id if prepared.upload else None,
        dataset_id=existing.id,
        message=message,
    )
    result.mark_settled()
    await db.commit()
    await invalidate_catalog_cache()
    # The publish wrote the entry's title and summary, which the embedding is
    # built from; its task skips text that did not change.
    await defer_embedding(existing)
    return result
