"""One-off repair of registered tables a restore left bound as uploads.

Before 1.36 a restore of a registered table's version left the dataset bound
to the file that had replaced it, so OGC, aggregate, export and delete paths
took the operator's table for a GeoLens upload. ``scripts/repair_restored_bindings.py``
runs :func:`repair_restored_bindings` once.

It checks every dataset bound as an upload whose live version row records no
format, the mark a restore of a registered version leaves, and binds it as
registered when the version rows and the restore's audit entry agree: the
live version was restored, through any chain of restores, from a version
recorded while the dataset was registered. An analysis output, which GeoLens
made and registered as its own, and anything else is left as it is and
counted as skipped, by reason. Each repair records a ``dataset.binding_repair``
audit event with no user.
Each dataset is repaired in a transaction of its own, under the job and
catalog row locks a restore and a delete take, and is skipped when its
binding changed since it was listed or another change holds it. Running it
again changes nothing it already repaired.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.record_types import RECORD_TYPES, capabilities
from app.platform.catalog_locks import (
    CatalogLockConflict,
    lock_catalog_rows,
    lock_ingest_jobs,
)
from app.platform.dataset_origin import classify_origin
from app.platform.relations import relation_kind
from app.processing.ingest.previous_version import restores_a_registration

logger = structlog.get_logger(__name__)

BATCH_SIZE = 500

REPAIRED = "repaired"
# Skips a rerun can resolve.
TRANSIENT_SKIPS = frozenset({"changed", "locked"})
# A dataset whose repair raised; the exception is logged with its id.
ERROR = "error"
_FEATURE_TABLE_TYPES = [t for t in RECORD_TYPES if capabilities(t).feature_table]


@dataclass
class BindingRepairReport:
    """What :func:`repair_restored_bindings` did, by dataset id."""

    checked: int = 0
    repaired: list[uuid.UUID] = field(default_factory=list)
    skipped: dict[str, list[uuid.UUID]] = field(default_factory=dict)

    def format(self) -> str:
        reasons = Counter({reason: len(ids) for reason, ids in self.skipped.items()})
        skipped = sum(reasons.values())
        detail = ", ".join(f"{reason}: {n}" for reason, n in sorted(reasons.items()))
        return (
            f"{self.checked} dataset(s) checked, {len(self.repaired)} repaired, "
            f"{skipped} skipped" + (f" ({detail})" if detail else "")
        )


async def _candidates(
    session: AsyncSession, *, after: uuid.UUID, limit: int = BATCH_SIZE
) -> list[Any]:
    """The next datasets past ``after`` bound as anything but registered whose live version row records no format."""
    from app.platform.extensions import get_processing_port

    port = get_processing_port()
    Dataset = port.get_dataset_orm_class()
    Record = port.get_record_orm_class()
    DatasetVersion = port.get_dataset_version_orm_class()
    return list(
        (
            await session.execute(
                select(
                    Dataset.id,
                    Dataset.record_id,
                    Dataset.table_name,
                    Dataset.source_format,
                    Dataset.origin_ref,
                    Dataset.current_version,
                )
                .join(Record, Record.id == Dataset.record_id)
                .join(
                    DatasetVersion,
                    (DatasetVersion.dataset_id == Dataset.id)
                    & (DatasetVersion.version_number == Dataset.current_version),
                )
                .where(
                    Dataset.id > after,
                    Dataset.source_format.is_not(None),
                    DatasetVersion.source_format.is_(None),
                    Record.record_type.in_(_FEATURE_TABLE_TYPES),
                )
                .order_by(Dataset.id)
                .limit(limit)
            )
        ).all()
    )


async def _version(session: AsyncSession, dataset_id: uuid.UUID, number: int) -> Any:
    from app.platform.extensions import get_processing_port

    DatasetVersion = get_processing_port().get_dataset_version_orm_class()
    return await session.scalar(
        select(DatasetVersion).where(
            DatasetVersion.dataset_id == dataset_id,
            DatasetVersion.version_number == number,
        )
    )


async def _restore_audits(
    session: AsyncSession, dataset_id: uuid.UUID, version: int
) -> list[str | None]:
    """The version each restore audited as publishing ``version`` restored from."""
    rows = await session.execute(
        text(
            "SELECT details->>'restored_from_version' FROM catalog.audit_logs "
            "WHERE resource_type = 'dataset' AND resource_id = :id "
            "AND action = 'dataset.restore' "
            "AND details->>'version_number' = :version"
        ),
        {"id": dataset_id, "version": str(version)},
    )
    return list(rows.scalars())


async def _unproven(session: AsyncSession, dataset: Any, *, schema: str) -> str | None:
    """Why the evidence does not show a restored registered table, or None when it does."""
    if classify_origin(dataset.source_format) != "upload":
        return "binding_not_upload"
    # Only an analysis writes derived_from. Its output was registered as
    # GeoLens's own, which a version row can't record, so binding it as an
    # operator's table would leave it behind on delete.
    if await session.scalar(
        text("SELECT derived_from IS NOT NULL FROM catalog.records WHERE id = :id"),
        {"id": dataset.record_id},
    ):
        return "analysis_output"
    live = await _version(session, dataset.id, dataset.current_version)
    if live is None or live.source_format is not None:
        return "changed"
    if live.restored_from_version is None:
        return "not_restored"
    source = await _version(session, dataset.id, live.restored_from_version)
    if source is not None and source.source_format is not None:
        return "restored_version_not_registered"
    if not await restores_a_registration(
        session, dataset.id, live.restored_from_version
    ):
        return "restored_version_unrecorded"
    audited = await _restore_audits(session, dataset.id, dataset.current_version)
    if not audited:
        return "restore_audit_missing"
    if str(live.restored_from_version) not in audited:
        return "restore_audit_disagrees"
    if await relation_kind(session, schema, dataset.table_name) is None:
        return "relation_missing"
    return None


async def _repair_one(session: AsyncSession, candidate: Any, *, schema: str) -> str:
    """Bind one candidate as registered and commit, or roll back and say why not."""
    from app.platform.audit import AuditEvent, audit_emit
    from app.platform.extensions import get_processing_port
    from app.platform.jobs.models import IngestJob
    from app.processing.ingest.tasks_restore import bind_registered

    port = get_processing_port()
    Dataset = port.get_dataset_orm_class()
    try:
        await lock_ingest_jobs(session, job_cls=IngestJob, dataset_id=candidate.id)
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=port.get_record_orm_class(),
            dataset_id=candidate.id,
            record_id=candidate.record_id,
        )
    except CatalogLockConflict:
        return "locked"
    dataset = await session.get(Dataset, candidate.id, populate_existing=True)
    read = (
        candidate.table_name,
        candidate.source_format,
        candidate.origin_ref,
        candidate.current_version,
    )
    if dataset is None or read != (
        dataset.table_name,
        dataset.source_format,
        dataset.origin_ref,
        dataset.current_version,
    ):
        await session.rollback()
        return "changed"
    if reason := await _unproven(session, dataset, schema=schema):
        await session.rollback()
        return reason
    live = await _version(session, dataset.id, dataset.current_version)
    bind_registered(dataset, live)
    # The command runs on no one's behalf, so the event has no user.
    await audit_emit(
        session,
        AuditEvent(
            user_id=None,
            action="dataset.binding_repair",
            resource_type="dataset",
            resource_id=dataset.id,
            details={
                "relation": f"{schema}.{dataset.table_name}",
                "version_number": dataset.current_version,
                "restored_from_version": live.restored_from_version,
            },
        ),
    )
    await session.commit()
    logger.info("restored_binding_repaired", dataset_id=str(candidate.id))
    return REPAIRED


async def repair_restored_bindings(
    session: AsyncSession, *, schema: str, batch_size: int = BATCH_SIZE
) -> BindingRepairReport:
    """Bind as registered every restored registered table in ``schema`` still bound as an upload."""
    report = BindingRepairReport()
    after = uuid.UUID(int=0)
    while True:
        batch = await _candidates(session, after=after, limit=batch_size)
        await session.rollback()
        for candidate in batch:
            report.checked += 1
            try:
                outcome = await _repair_one(session, candidate, schema=schema)
            except Exception:  # broad: one dataset must not stop the rest
                await session.rollback()
                logger.exception(
                    "restored_binding_repair_failed", dataset_id=str(candidate.id)
                )
                outcome = ERROR
            if outcome == REPAIRED:
                report.repaired.append(candidate.id)
            else:
                report.skipped.setdefault(outcome, []).append(candidate.id)
        if len(batch) < batch_size:
            return report
        after = batch[-1].id


def exit_status(report: BindingRepairReport) -> int:
    """1 when a dataset was skipped for a change in progress or its repair raised, else 0."""
    return 1 if (TRANSIENT_SKIPS | {ERROR}) & report.skipped.keys() else 0
