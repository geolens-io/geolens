"""The settlement seam: one order for every replacement of a dataset's data.

``settle_replacement`` claims the job, has the strategy fetch and stage the
candidate, publishes it in one transaction and ends the job. A strategy
supplies only its own steps.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

import structlog
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import joinedload

from app.core.db.sqlstate import is_lock_conflict
from app.core.failure_reason import FixedReason
from app.platform.catalog_locks import (
    CatalogLockConflict,
    bump_tile_cache_version_on,
    lock_catalog_rows,
    lock_conflict_report,
    worker_lock_budget,
)
from app.platform.dataset_origin import BoundPointer, still_bound
from app.platform.jobs import heartbeat, ledger
from app.platform.jobs.heartbeat import (
    StaleIngestAttempt,
    arm_job_error_write_budget,
    attempt_scoped_staging_table,
    claim_job_attempt_and_start_heartbeat,
    log_job_error_write_failure,
    resolve_ingest_attempt_or_skip,
    stop_ingest_job_heartbeat,
)
from app.platform.jobs.ledger import hold
from app.platform.jobs.models import (
    ACTIVE_STATUSES,
    ADMITTED_CAPABILITY_METADATA_KEY,
    ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY,
    ADMITTED_PUBLISH_KEY_METADATA_KEY,
    ADMITTED_RAW_SOURCE_METADATA_KEY,
    MANIFEST_VERSION_METADATA_KEY,
    IngestJob,
)
from app.platform.record_audience import PUBLIC_VISIBILITY_DENIED
from app.platform.refresh.service import (
    claim_run_for_job,
    record_refresh_failure,
    record_refresh_success,
)
from app.processing.ingest.gid_uniqueness import store_feature_id_issue
from app.processing.ingest.manifest_dataset_fields import (
    as_publish_key,
    load_submitter,
    record_manifest_tile_cache_version,
    required_capabilities,
)
from app.processing.ingest.publish_followups import (
    owed_followups,
    run_publish_followups,
)
from app.processing.ingest.tasks_common import (
    _current_tenant_role,
    _current_tenant_schema,
    cleanup_step,
)
from app.processing.ingest.tasks_raster_common import (
    PublishObservation,
    absorb_cancellation,
    note_publishing_xid,
    observe_publish_commit,
    publishing_xid,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

# What settles the rows linked to a job when its end lands.
Linked = Callable[["AsyncSession"], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class Verdict:
    """What staging decided about the candidate.

    A verdict that holds the candidate back ends the job ``failed`` with
    ``reason``. Its ``settle``, which it must have, writes what the hold-back
    records, under the catalog rows and only when the job's end lands, and
    ``notify`` sends ``ingest_failed``. ``verify`` defers the decision to the
    verdict it returns, once the job row is held and before ``install``.
    """

    publish: bool = True
    reason: str = ""
    settle: Linked | None = None
    notify: bool = False
    verify: Callable[[AsyncSession, Any], Awaitable[Verdict]] | None = None

    def __post_init__(self) -> None:
        if not self.publish and self.settle is None:
            raise ValueError("A held-back verdict needs a settle step for its run")


PUBLISH = Verdict()


@dataclass(frozen=True, slots=True)
class Published:
    """What a strategy's catalog writes produced, for the run it completes."""

    dataset_version_id: uuid.UUID | None
    feature_count: int | None
    schema_diff: dict[str, Any] | None
    contacted_origin: bool
    verification: dict[str, Any] | None = None
    # Its cached tiles are purged after the commit.
    live_table: str | None = None
    # A feature table whose quicklook is drawn again after the commit.
    quicklook_table: str | None = None
    # Whether the write changed tile content, which bumps the tile version.
    tiles_changed: bool = True
    # Whether it changed what the dataset's search embedding is built from.
    reembed: bool = True
    # Further job columns the complete writes, in its one UPDATE of the job row.
    job_values: dict[str, Any] | None = None
    # The follow-ups delete the staged upload the publish consumed, after
    # archiving its original under this key when there is one.
    reaps_staged_upload: bool = False
    upload_archive_key: str | None = None
    # And the objects it superseded, as logical keys. The superseded COG is
    # apart, since it stays while a VRT may read it, charged these bytes.
    superseded_keys: tuple[str, ...] = ()
    superseded_cog: str | None = None
    superseded_cog_bytes: int = 0


@dataclass(frozen=True, slots=True)
class Failure:
    """How a failed attempt is recorded on its run."""

    error_code: str
    feature_count_after: int | None = None
    schema_diff: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    # The origin binding the attempt contacted, when it reached the origin.
    contacted: BoundPointer | None = None
    # What the contact established about the origin: (health, detail).
    health: tuple[str, str | None] | None = None
    # A refused input is recorded like any failure, but the task returns.
    refused: bool = False
    # A landed failure sends ingest_failed; a benign race need not.
    notify: bool = True
    # Stored in place of the exception's own text.
    reason: str | None = None
    # A refusal the task makes by design, logged without a traceback.
    expected: bool = False


class DatasetDeleted(Exception):
    """The attempt's dataset was deleted while the attempt ran."""


class DatasetDeletedBeforeStart(DatasetDeleted):
    """The attempt's dataset was deleted before the attempt claimed its job."""


# The owner ended the attempt, so the job says so and nothing is mailed. The
# run was deleted with the dataset, so its code is never stored.
_DATASET_DELETED = Failure(
    "dataset_deleted",
    notify=False,
    reason=FixedReason(
        "The dataset was deleted while this job was running.", code="dataset_deleted"
    ),
)


# Expected whenever a delete beats the worker, a redelivery included, so it
# is recorded without a traceback and the task returns.
_DATASET_DELETED_BEFORE_START = Failure(
    "dataset_deleted",
    notify=False,
    refused=True,
    expected=True,
    reason=FixedReason(
        "The dataset was deleted before this job started.", code="dataset_deleted"
    ),
)


class WriteAccessRevoked(Exception):
    """The account that started the attempt can no longer write its dataset."""

    def __init__(self) -> None:
        super().__init__(
            "The account that started this job can no longer modify this "
            "dataset, so its data was not replaced."
        )


class WideningRefused(WriteAccessRevoked):
    """The job would widen who reads its dataset past what its submitter may."""

    def __init__(self) -> None:
        Exception.__init__(
            self,
            "The account that started this job may not open this dataset to "
            "more readers, so its data was not replaced.",
        )


class PublicVisibilityRefused(WriteAccessRevoked):
    """The job would make its dataset public while public visibility is
    restricted to admins, and the account it publishes for is not one."""

    def __init__(self) -> None:
        Exception.__init__(
            self,
            FixedReason(PUBLIC_VISIBILITY_DENIED, code="public_visibility_restricted"),
        )


# Recorded on the job and its run without a notice: the account it would
# go to has lost access to the dataset.
_WRITE_ACCESS_REVOKED = Failure("write_access_revoked", notify=False, refused=True)
# The same, with the restriction's own code on the run, which the refresh
# history shows in the reader's language.
_PUBLIC_VISIBILITY_RESTRICTED = Failure(
    "public_visibility_restricted", notify=False, refused=True
)


class ReplacementStrategy(Protocol):
    """One kind of replacement's own steps; the seam decides their order."""

    task: str
    # Stages into this attempt's own copy of the dataset's table.
    staging: bool
    # The catalog rows include the dataset's raster row.
    raster_row: bool
    # The prefix of the catalog wait's log events.
    catalog_event: str

    def prepare(self, job: IngestJob, dataset: Any, staging_table: str) -> None:
        """Read what the attempt needs from its job and dataset; writes nothing."""

    async def fetch(self) -> None:
        """Bring the candidate in, holding no session."""

    async def stage(
        self, session: AsyncSession, job: IngestJob, dataset: Any
    ) -> Verdict:
        """Prepare and measure the candidate, and decide whether it publishes."""

    async def install(self, session: AsyncSession, dataset: Any) -> None:
        """Put the candidate in place, before the catalog rows are taken."""

    async def write(self, session: AsyncSession, dataset: Any) -> Published:
        """Write the catalog rows the seam holds, starting with any fence."""

    def classify(self, exc: BaseException) -> Failure:
        """How ``exc`` is recorded; may scrub it first."""

    async def release(
        self, *, publication: PublicationCommit | None, failed: bool
    ) -> None:
        """Keep or remove the files the strategy owns; must not raise."""


class PublicationCommit(StrEnum):
    """How a publishing commit is known to have landed."""

    ACKNOWLEDGED = "acknowledged"
    # The acknowledgement was lost; PostgreSQL reports the transaction committed.
    OBSERVED = "observed"
    # The acknowledgement was lost and the transaction is still in progress, or
    # its outcome can't be read: the old data may still be the live data.
    INDETERMINATE = "indeterminate"

    @property
    def confirmed(self) -> bool:
        """The commit certainly landed, so what it superseded is unreferenced."""
        return self is not PublicationCommit.INDETERMINATE


async def commit_publication(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    attempt_id: uuid.UUID,
    task: str,
    ended: str = "complete",
) -> PublicationCommit:
    """Commit the transaction that ends this attempt's job ``ended``.

    The transaction's job row was taken by ``hold_publishing_job``. When the
    acknowledgement is lost, PostgreSQL's record of the transaction decides: a
    commit it reports committed, still in progress, or cannot report is
    returned rather than raised, and a cancellation that lost the
    acknowledgement is absorbed so the caller goes on to its post-commit steps.
    Re-raises when the transaction aborted. Callers delete superseded data only
    when the result is ``confirmed``.
    """
    xid = publishing_xid(session)
    try:
        await session.commit()
    except (
        Exception,
        asyncio.CancelledError,
    ) as exc:  # broad: a lost acknowledgement can surface as any error
        observation = await observe_publish_commit(
            job_id,
            attempt_id,
            xid=xid,
            error=exc,
            job_id=str(job_id),
            task=task,
            ended=ended,
        )
        if observation is PublishObservation.NOT_LANDED:
            raise
        absorb_cancellation(exc)
        if observation is PublishObservation.LANDED:
            return PublicationCommit.OBSERVED
        return PublicationCommit.INDETERMINATE
    return PublicationCommit.ACKNOWLEDGED


async def hold_publishing_job(
    session: AsyncSession, job_id: uuid.UUID, attempt_id: uuid.UUID
) -> IngestJob:
    """Lock this attempt's running job row, the first row a publication takes.

    Notes the transaction's id first, while no row is locked, for
    ``commit_publication``'s probe. Waits at most ``WORKER_LOCK_TIMEOUT``, and
    raises ``CatalogLockConflict`` after a rollback when the wait fails. Raises
    ``StaleIngestAttempt``, having written nothing, when the attempt no longer
    owns a running job.
    """
    await note_publishing_xid(session)
    async with worker_lock_budget(session):
        job = await hold(session, job_id, expect="running", attempt_id=attempt_id)
    if job is None:
        raise StaleIngestAttempt(
            f"Ingest attempt {attempt_id} no longer owns job {job_id}"
        )
    return job


async def _complete(
    session: AsyncSession,
    job_id: uuid.UUID,
    attempt_id: uuid.UUID,
    *,
    linked: Linked,
    values: dict[str, Any] | None = None,
) -> None:
    """Move this attempt's job from running to complete, settling ``linked`` in the same SAVEPOINT.

    A miss raises ``StaleIngestAttempt`` and writes nothing. Does not commit.
    """
    await ledger.complete(session, job_id, attempt_id, values=values, linked=linked)


async def _fail(
    session: AsyncSession,
    job_id: uuid.UUID,
    attempt_id: uuid.UUID,
    *,
    reason: str | BaseException,
    linked: Linked,
    owes: str | None = None,
    **items: Any,
) -> bool:
    """Move this attempt's job from pending or running to failed, settling ``linked`` in the same SAVEPOINT.

    ``reason`` is stored redacted. ``owes`` names a task whose follow-ups the
    end owes, with any run-once ``items`` ``owed_followups`` takes, recorded
    in this same write. Returns whether the write landed; a miss writes
    nothing. Does not commit.
    """
    return await ledger.fail(
        session,
        job_id,
        attempt_id,
        reason=reason,
        expect=ACTIVE_STATUSES,
        values=None
        if owes is None
        else {"user_metadata": owed_followups(attempt_id, owes, **items)},
        linked=linked,
    )


@dataclass
class _Attempt:
    """One attempt's ids, and what the seam cleans up after it."""

    job_id: uuid.UUID
    attempt_id: uuid.UUID
    dataset_id: uuid.UUID
    heartbeat: asyncio.Task[None] | None = None
    staging_table: str = ""
    # Set as the publishing commit returns, before anything else can raise or
    # be cancelled, so cleanup never reaps what the commit published.
    publication: PublicationCommit | None = None


async def settle_replacement(
    strategy: ReplacementStrategy,
    *,
    job_id: str,
    dataset_id: str,
    attempt_id: str | None,
) -> None:
    """Run one replacement attempt through claim, fetch, publication and cleanup.

    The job row is held from after staging to the commit, and the catalog rows
    are taken after ``install``, job row first, then the raster row, datasets
    and records, under ``WORKER_LOCK_TIMEOUT``. Nothing is fetched or staged
    after that. The job and its run end in the catalog writes' transaction. A
    failure before the commit leaves live data as it was and is recorded once;
    a step after the commit only logs its failure.
    """
    resolved = await resolve_ingest_attempt_or_skip(
        job_id, attempt_id, task_label=strategy.task
    )
    if resolved is None:
        return
    attempt = _Attempt(*resolved, dataset_id=uuid.UUID(dataset_id))
    failed = False
    try:
        if not await _claim(strategy, attempt):
            return
        await strategy.fetch()
        failed = await _publish(strategy, attempt)
    except Exception as exc:  # broad: every failure before the commit is recorded once
        failed = True
        if isinstance(exc, DatasetDeletedBeforeStart):
            failure = _DATASET_DELETED_BEFORE_START
        elif isinstance(exc, DatasetDeleted):
            failure = _DATASET_DELETED
        elif isinstance(exc, PublicVisibilityRefused):
            failure = _PUBLIC_VISIBILITY_RESTRICTED
        elif isinstance(exc, WriteAccessRevoked):
            failure = _WRITE_ACCESS_REVOKED
        else:
            failure = strategy.classify(exc)
        if failure.expected:
            logger.warning(
                "Ingest task refused",
                job_id=job_id,
                task=strategy.task,
                error_code=failure.error_code,
            )
        else:
            logger.exception("Ingest task failed", job_id=job_id, task=strategy.task)
        await _record_failure(strategy.task, attempt, exc, failure)
        if failure.refused:
            return
        raise
    finally:
        async with cleanup_step(f"{strategy.task} heartbeat", job_id=job_id):
            await stop_ingest_job_heartbeat(attempt.heartbeat)
        async with cleanup_step(f"{strategy.task} staging table", job_id=job_id):
            await _drop_staging_table(attempt.staging_table)
        await strategy.release(publication=attempt.publication, failed=failed)

    # Follow-ups the release didn't run itself; a record the release already
    # ran is gone or waits out its retry delay.
    if attempt.publication is not None:
        async with cleanup_step(f"{strategy.task} follow-ups", job_id=job_id):
            await run_publish_followups(attempt.job_id, attempt_id=attempt.attempt_id)


async def _claim(strategy: ReplacementStrategy, attempt: _Attempt) -> bool:
    """Claim the job and its run and commit, before anything is fetched.

    False when the job or the claim is gone. Raises
    ``DatasetDeletedBeforeStart`` when the dataset is, which ends the job
    still pending.
    """
    from app.core.db import async_session
    from app.platform.extensions import get_processing_port

    Dataset = get_processing_port().get_dataset_orm_class()
    async with async_session() as session:
        job = await session.scalar(
            select(IngestJob).where(
                IngestJob.id == attempt.job_id,
                IngestJob.attempt_id == attempt.attempt_id,
            )
        )
        if job is None:
            logger.warning("Ingest job not found, skipping", job_id=str(attempt.job_id))
            return False
        dataset = await session.scalar(
            select(Dataset)
            .options(joinedload(Dataset.record))
            .where(Dataset.id == attempt.dataset_id)
        )
        if dataset is None:
            raise DatasetDeletedBeforeStart
        # Named before the claim: a redelivery that loses it still drops the
        # table its dead worker left.
        attempt.staging_table = (
            attempt_scoped_staging_table(dataset.table_name, attempt.attempt_id)
            if strategy.staging
            else ""
        )
        strategy.prepare(job, dataset, attempt.staging_table)
        attempt.heartbeat = await claim_job_attempt_and_start_heartbeat(
            session, attempt.job_id, attempt.attempt_id
        )
        if attempt.heartbeat is None:
            return False
        # The run row stays locked until this commit, and a cancel transitions
        # it under a 2 s lock_timeout, so it commits before the fetch.
        await claim_run_for_job(session, attempt.job_id)
        await session.commit()
        if attempt.staging_table:
            # A redelivery of this attempt may have left its table behind.
            await session.execute(
                text(
                    f"DROP TABLE IF EXISTS {_qualified(attempt.staging_table)} CASCADE"
                )
            )
            await session.commit()
    return True


async def _publish(strategy: ReplacementStrategy, attempt: _Attempt) -> bool:
    """Stage and verify the candidate, then publish it or hold it back.

    Records a publication's commit on ``attempt``. Returns whether a verdict
    held the candidate back.
    """
    from app.core.db import async_session
    from app.platform.extensions import get_processing_port

    Dataset = get_processing_port().get_dataset_orm_class()
    job_id, attempt_id = attempt.job_id, attempt.attempt_id
    async with async_session() as session:
        job = (
            await session.execute(
                select(IngestJob).where(
                    IngestJob.id == job_id, IngestJob.attempt_id == attempt_id
                )
            )
        ).scalar_one_or_none()
        if job is None:
            raise StaleIngestAttempt(
                f"Ingest attempt {attempt_id} no longer owns job {job_id}"
            )
        dataset = (
            await session.execute(
                select(Dataset)
                .options(joinedload(Dataset.record))
                .where(Dataset.id == attempt.dataset_id)
            )
        ).scalar_one_or_none()
        if dataset is None:
            raise DatasetDeleted
        verdict = await strategy.stage(session, job, dataset)
        await hold_publishing_job(session, job_id, attempt_id)
        # A delete takes the job rows first: one that beat the hold has removed
        # the dataset, and one that did not waits for this transaction.
        present = await session.scalar(
            select(Dataset.id).where(Dataset.id == dataset.id)
        )
        if present is None:
            raise DatasetDeleted
        if verdict.verify is not None:
            verdict = await verdict.verify(session, dataset)

        keeps_relation = getattr(strategy, "keeps_relation", False)
        if attempt.staging_table and (not verdict.publish or keeps_relation):
            # The staged reader grant must not survive a verdict that leaves
            # the live table in place. The digest cursor can keep the table
            # open until commit, and final cleanup runs in another transaction.
            table = _qualified(attempt.staging_table)
            reader = _current_tenant_role()
            await session.execute(
                # codeql[py/sql-injection]
                text(f"REVOKE SELECT ON {table} FROM {reader}")
            )

        if not verdict.publish:
            await _take_catalog_rows(session, strategy, dataset)
            landed = await _fail(
                session,
                job_id,
                attempt_id,
                reason=verdict.reason,
                linked=verdict.settle,
                owes=strategy.task,
                catalog_cache=True,
                notice="ingest_failed" if verdict.notify else None,
            )
            await commit_publication(
                session,
                job_id=job_id,
                attempt_id=attempt_id,
                task=strategy.task,
                ended="failed",
            )
            if landed:
                async with cleanup_step(
                    f"{strategy.task} follow-ups", job_id=str(job_id)
                ):
                    await run_publish_followups(job_id, attempt_id=attempt_id)
            return True

        await strategy.install(session, dataset)
        await _take_catalog_rows(session, strategy, dataset)
        await require_submitter_can_write(
            session,
            dataset,
            job,
            capability=(job.user_metadata or {}).get(ADMITTED_CAPABILITY_METADATA_KEY),
        )
        # The flag describes the relation being replaced. A strategy that
        # publishes the relation it already served keeps it, and one whose
        # relation can be a view stores its own check's verdict.
        if not keeps_relation:
            await store_feature_id_issue(session, dataset, None)
        published = await strategy.write(session, dataset)
        if published.tiles_changed:
            await bump_tile_cache_version_on(session, dataset)
        record_manifest_tile_cache_version(job, dataset)
        values = dict(published.job_values or {})
        values["user_metadata"] = owed_followups(
            attempt_id,
            strategy.task,
            reaps_staged_upload=published.reaps_staged_upload,
            archive_key=published.upload_archive_key,
            superseded_keys=published.superseded_keys,
            superseded_cog=published.superseded_cog,
            superseded_cog_bytes=published.superseded_cog_bytes,
            catalog_cache=True,
            tile_cache=published.live_table,
            quicklook=published.quicklook_table,
            embedding=published.reembed,
        )
        await _complete(
            session,
            job_id,
            attempt_id,
            values=values,
            linked=partial(
                record_refresh_success,
                ingest_job_id=job_id,
                dataset=dataset,
                dataset_version_id=published.dataset_version_id,
                feature_count_after=published.feature_count,
                schema_diff=published.schema_diff,
                verification=published.verification,
                contacted_origin=published.contacted_origin,
            ),
        )
        attempt.publication = await commit_publication(
            session, job_id=job_id, attempt_id=attempt_id, task=strategy.task
        )
    return False


async def require_submitter_can_write(
    session: AsyncSession, dataset: Any, job: IngestJob, *, capability: str | None
) -> None:
    """Raise ``WriteAccessRevoked`` unless the job's submitter may still write
    the dataset, as committed now, and their roles still grant ``capability``,
    the one the job's door admitted it under. With None, only the account and
    owner-or-admin are checked. A job a publish key queued or accepted is
    judged as that key's request is, which reaches only its owner's own
    datasets. A manifest job carrying attribute text also needs
    ``edit_metadata``, as the attribute edit does. A job only an admin could
    queue, for a raw seed source or public data under
    ``restrict_public_visibility``, also needs them to still be an admin.

    Call holding the catalog rows, which an ownership transfer also takes.
    """
    from fastapi import HTTPException

    from app.platform.extensions import get_permission_extension, get_processing_port

    submitter = await load_submitter(session, job.created_by)
    if submitter is None:
        raise WriteAccessRevoked
    await session.refresh(
        dataset.record, attribute_names=["created_by", "visibility", "record_status"]
    )
    metadata = job.user_metadata or {}
    key_marked = bool(metadata.get(ADMITTED_PUBLISH_KEY_METADATA_KEY))
    try:
        with as_publish_key(session, metadata):
            await get_processing_port().check_dataset_write_access(
                session,
                dataset,
                dataset.id,
                submitter,
                # The key's roles are resolved as its request's are.
                user_roles=None
                if key_marked
                else {role.name for role in submitter.roles},
            )
    except HTTPException:
        raise WriteAccessRevoked from None
    roles = {r.name for r in submitter.roles}
    for each in required_capabilities(job.user_metadata or {}, capability):
        if not await get_permission_extension().check_permission(
            session, submitter, each, user_roles=roles
        ):
            raise WriteAccessRevoked
    if await _no_longer_admin_to_publish(session, job, roles):
        raise WriteAccessRevoked


async def _no_longer_admin_to_publish(
    session: AsyncSession, job: IngestJob, roles: set[str]
) -> bool:
    """A job only an admin could queue, whose submitter is no longer one: it
    reads a raw seed source, or, for a version 1 job, makes data public while
    the restricted-public setting is still on. A version 2 job's publication
    is judged again where it is written, which can fall back to internal."""
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY

    metadata = job.user_metadata or {}
    if "admin" in roles:
        return False
    if metadata.get(ADMITTED_RAW_SOURCE_METADATA_KEY):
        return True
    if not metadata.get(ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY) or (
        metadata.get(MANIFEST_VERSION_METADATA_KEY) == "2"
    ):
        return False
    return bool(await RESTRICT_PUBLIC_VISIBILITY.get(session))


async def _take_catalog_rows(
    session: AsyncSession, strategy: ReplacementStrategy, dataset: Any
) -> None:
    """Lock the raster row when the strategy has one, then datasets and records."""
    from app.platform.catalog_locks import WORKER_LOCK_TIMEOUT
    from app.platform.extensions import get_processing_port

    raster_asset_cls = None
    if strategy.raster_row:
        from app.processing.raster.models import RasterAsset as raster_asset_cls

    port = get_processing_port()
    # Read before the wait: a failed acquisition rolls back and expires the row.
    dataset_id, table_name = str(dataset.id), dataset.table_name
    started = time.perf_counter()
    try:
        async with worker_lock_budget(session):
            await lock_catalog_rows(
                session,
                dataset_cls=port.get_dataset_orm_class(),
                record_cls=port.get_record_orm_class(),
                dataset_id=dataset.id,
                record_id=dataset.record_id,
                lock_timeout=None,
                raster_asset_cls=raster_asset_cls,
            )
    except CatalogLockConflict as conflict:
        event, hint, code = lock_conflict_report(
            conflict, event_prefix=strategy.catalog_event
        )
        logger.warning(
            event,
            dataset_id=dataset_id,
            table_name=table_name,
            waited_ms=round((time.perf_counter() - started) * 1000),
            budget=WORKER_LOCK_TIMEOUT,
            sqlstate=code,
            hint=hint,
        )
        raise
    logger.info(
        f"{strategy.catalog_event}_lock_acquired",
        dataset_id=dataset_id,
        table_name=table_name,
        waited_ms=round((time.perf_counter() - started) * 1000),
        budget=WORKER_LOCK_TIMEOUT,
    )


async def _record_failure(
    task: str,
    attempt: _Attempt,
    exc: BaseException,
    failure: Failure,
) -> None:
    """End the attempt's job and run as failed in one bounded transaction.

    Never raises: the task's own failure is what the caller re-raises. When
    the job's end lands it owes ``ingest_failed`` if ``failure.notify`` is
    set, and a catalog cache purge if the attempt contacted its origin, which
    may have stamped the dataset. Both run from the job's follow-up record
    once the end is visible, the purge first, so the notice never reads a
    stale origin stamp.
    """
    from app.core.db import async_session

    reason = failure.reason or exc
    stamps = failure.contacted is not None
    owes = failure.notify or stamps
    owes_followups = False
    # A record naming no item gets its notice at the claim; one naming the
    # purge names its notice too.
    notice = "ingest_failed" if failure.notify else None
    items = {"catalog_cache": True, "notice": notice} if stamps else {}

    async def _settle(session: AsyncSession) -> None:
        await record_refresh_failure(
            session,
            ingest_job_id=attempt.job_id,
            error_code=failure.error_code,
            error_message=reason,
            feature_count_after=failure.feature_count_after,
            schema_diff=failure.schema_diff,
            verification=failure.verification,
        )
        if failure.contacted is not None:
            await _stamp_contact(
                session, attempt.dataset_id, failure.contacted, failure.health
            )

    try:
        async with async_session() as session:
            # The pool checkout first, on its own deadline: `SET LOCAL` cannot
            # bound a wait for a connection.
            await asyncio.wait_for(
                session.connection(),
                timeout=heartbeat.JOB_ERROR_WRITE_TIMEOUT_MS / 1000,
            )
            await arm_job_error_write_budget(session)
            landed = await _fail(
                session,
                attempt.job_id,
                attempt.attempt_id,
                reason=reason,
                linked=_settle,
                owes=task if owes else None,
                **items,
            )
            owes_followups = landed and owes
            await session.commit()
    except Exception as write_failure:  # broad: must not replace the task's failure
        log_job_error_write_failure(
            write_failure, job_id=str(attempt.job_id), task=task
        )
        return
    finally:
        # Whatever the commit raised, since it may have landed: the follow-ups
        # run only an end that did.
        if owes_followups:
            async with cleanup_step(f"{task} follow-ups", job_id=str(attempt.job_id)):
                await run_publish_followups(
                    attempt.job_id, attempt_id=attempt.attempt_id
                )


# A keyed refresh whose attempt ran past its execution limit.
_TIMED_OUT = Failure(
    "scheduled_execution_timeout",
    reason=FixedReason(
        "The admitted refresh exceeded its execution time limit.",
        code="scheduled_execution_timeout",
    ),
)


async def settle_timed_out_execution(
    job_id: uuid.UUID, attempt_id: uuid.UUID, dataset_id: uuid.UUID, *, task: str
) -> None:
    """End a keyed refresh attempt that ran past its limit, and its run, as failed.

    The limit cancels the task before its own failure handling runs, so this is
    the attempt's failure write. Never raises.
    """
    await _record_failure(
        task,
        _Attempt(job_id, attempt_id, dataset_id=dataset_id),
        TimeoutError(),
        _TIMED_OUT,
    )


# How long a failure's origin verdict waits for a dataset row another
# transaction holds. An edit holds it for moments, and nothing else records
# the verdict.
_VERDICT_LOCK_TIMEOUT = "1s"


async def _stamp_contact(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    binding: BoundPointer,
    health: tuple[str, str | None] | None = None,
) -> bool:
    """Date a failed attempt's origin contact, only while the dataset is still bound as it read.

    ``health`` is written with it when the contact established one. A rebind
    that finished first stamped what is true now, so losing the race writes
    nothing. A bare contact skips a row another transaction holds, since the
    failure is often the wait on that row. A verdict waits for the row up to
    ``_VERDICT_LOCK_TIMEOUT`` and is skipped only when that wait runs out.
    """
    from app.platform.extensions import get_processing_port

    Dataset = get_processing_port().get_dataset_orm_class()
    values: dict[str, Any] = {"last_checked_at": datetime.now(timezone.utc)}
    if health is not None:
        values.update(source_health=health[0], source_health_detail=health[1])
    stamp = (
        update(Dataset)
        .where(still_bound(Dataset, dataset_id, binding))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if health is None:
        free = (
            select(Dataset.id)
            .where(Dataset.id == dataset_id)
            .with_for_update(key_share=True, skip_locked=True)
        )
        stamped = await session.execute(stamp.where(Dataset.id.in_(free)))
        return bool(stamped.rowcount)
    set_lock_timeout = text("SELECT set_config('lock_timeout', :value, true)")
    try:
        # A savepoint, so a wait that runs out keeps the job's and run's failure.
        async with session.begin_nested():
            budget = await session.scalar(
                text("SELECT current_setting('lock_timeout')")
            )
            await session.execute(set_lock_timeout, {"value": _VERDICT_LOCK_TIMEOUT})
            stamped = await session.execute(stamp)
            await session.execute(set_lock_timeout, {"value": budget})
    except DBAPIError as exc:
        if not is_lock_conflict(exc):
            raise
        return False
    return bool(stamped.rowcount)


def _qualified(staging_table: str) -> str:
    from app.processing.ingest.metadata import _qtable

    return _qtable(staging_table, schema=_current_tenant_schema())


async def _drop_staging_table(staging_table: str) -> None:
    """Drop this attempt's staging table; a failure is only logged."""
    if not staging_table:
        return
    from app.core.db import async_session

    try:
        async with async_session() as session:
            await session.execute(
                text(f"DROP TABLE IF EXISTS {_qualified(staging_table)} CASCADE")
            )
            await session.commit()
    except Exception:  # broad: cleanup must not mask the ingest result
        logger.warning(
            "attempt_staging_cleanup_failed", staging_table=staging_table, exc_info=True
        )
