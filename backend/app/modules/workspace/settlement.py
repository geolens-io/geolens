"""Frees a workspace transfer when its job ends without finishing it.

The jobs ledger calls this for an aborted, cancelled or stale job, in the
transaction that ends it. The job row is locked by then, so a worker that
writes both locks the job first. A worker that ends its own job settles the
transfer itself.

The stale sweep also ends an active transfer that no live job will settle: its
job completed or failed without settling it, was purged, or was created
without the metadata key.

A discard whose job ended stays ``discarding`` with no job, so that it can be
queued again. Until it is, the one-active-import index refuses every other
import, so whatever queues a discard has to accept one that has no job.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, exists, func, null, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failure_reason import FixedReason
from app.modules.workspace.models import (
    ACTIVE_EXPORT_STATUSES,
    ACTIVE_IMPORT_STATUSES,
    WorkspaceExport,
    WorkspaceImport,
)
from app.platform.audit import AuditEvent, audit_emit
from app.platform.jobs.ledger import JobEnd
from app.platform.jobs.models import (
    ACTIVE_STATUSES,
    WORKSPACE_TRANSFER_METADATA_KEY,
    IngestJob,
)

# A transfer gets its job in the transaction that creates it, and the job's
# owner settles it through ``linked`` in the transaction of ``ledger.complete``
# or ``ledger.fail``, so the sweep never sees one half of either. The grace
# covers a writer that splits them anyway, and only for this long after the
# transfer last changed.
STALE_TRANSFER_GRACE = timedelta(hours=1)

_ORPHANED = FixedReason(
    "The transfer's job ended without finishing it.", code="transfer_orphaned"
)


@dataclass(frozen=True, slots=True)
class _Ending:
    code: str
    reason: str
    at: datetime
    actor: uuid.UUID | None = None
    ip_address: str | None = None
    cancelled: bool = False


async def settle_for_ended_job(session: AsyncSession, end: JobEnd) -> uuid.UUID | None:
    """Settle the transfer ``end``'s job worked on and return its id, if any.

    Runs for every job that ends on the server, so one without the metadata
    key costs no query. The audit row is best effort: this shares a savepoint
    with the job's end, which a lost row must not undo. Does not commit.
    """
    metadata = end.user_metadata
    if (
        not isinstance(metadata, dict)
        or WORKSPACE_TRANSFER_METADATA_KEY not in metadata
    ):
        return None
    ending = _Ending(
        code=end.code,
        reason=end.reason,
        at=end.at,
        actor=end.actor,
        ip_address=end.ip_address,
        cancelled=end.transition == "cancel",
    )
    settled = await _end_exports(
        session, ending, WorkspaceExport.job_id == end.job_id
    ) or await _end_imports(session, ending, WorkspaceImport.job_id == end.job_id)
    return settled[0] if settled else None


async def settle_orphaned_transfers(
    session: AsyncSession,
    now: datetime,
    *,
    job_ids: Sequence[uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    """End each active transfer whose job is gone or no longer pending or running.

    Leaves ``discarding`` imports, which may wait without a job, and any
    transfer changed within ``STALE_TRANSFER_GRACE`` of ``now``. ``job_ids``
    limits it to the transfers of those jobs. Ends and audits each one as a
    stale job end would. Returns the ids it ended. Does not commit.
    """
    cutoff = now - STALE_TRANSFER_GRACE
    ending = _Ending(code=_ORPHANED.code, reason=_ORPHANED, at=now)
    # An export has no updated_at; it changes status when it starts.
    export_changed = func.coalesce(
        WorkspaceExport.started_at, WorkspaceExport.requested_at
    )
    exports = await _end_exports(
        session,
        ending,
        _without_live_job(WorkspaceExport.job_id, job_ids),
        export_changed < cutoff,
    )
    imports = await _end_imports(
        session,
        ending,
        _without_live_job(WorkspaceImport.job_id, job_ids),
        WorkspaceImport.status != "discarding",
        WorkspaceImport.updated_at < cutoff,
    )
    return exports + imports


def _without_live_job(job_id: Any, job_ids: Sequence[uuid.UUID] | None) -> Any:
    live = exists().where(IngestJob.id == job_id, IngestJob.status.in_(ACTIVE_STATUSES))
    if job_ids is not None:
        return job_id.in_(job_ids) & ~live
    return ~live


async def _end_exports(
    session: AsyncSession, ending: _Ending, *where: Any
) -> list[uuid.UUID]:
    ended = list(
        await session.scalars(
            update(WorkspaceExport)
            .where(*where, WorkspaceExport.status.in_(ACTIVE_EXPORT_STATUSES))
            .values(
                status="cancelled" if ending.cancelled else "failed",
                # An export cancelled while it waited never ran, so it has no end.
                failed_at=case(
                    (WorkspaceExport.started_at.is_(None), null()), else_=ending.at
                )
                if ending.cancelled
                else ending.at,
                error_code=ending.code,
                error_message=ending.reason,
            )
            .returning(WorkspaceExport.id)
        )
    )
    for export_id in ended:
        await audit_emit(
            session,
            AuditEvent(
                user_id=ending.actor,
                action="workspace_export.failed",
                resource_type="workspace_export",
                resource_id=export_id,
                details={"code": ending.code},
                ip_address=ending.ip_address,
            ),
        )
    return ended


async def _end_imports(
    session: AsyncSession, ending: _Ending, *where: Any
) -> list[uuid.UUID]:
    discarding = WorkspaceImport.status == "discarding"
    ended = (
        await session.execute(
            update(WorkspaceImport)
            .where(*where, WorkspaceImport.status.in_(ACTIVE_IMPORT_STATUSES))
            .values(
                status=case(
                    (WorkspaceImport.status == "planning", "uploading"),
                    (discarding, "discarding"),
                    else_="incomplete",
                ),
                job_id=case((discarding, null()), else_=WorkspaceImport.job_id),
                error_code=ending.code,
                error_message=ending.reason,
            )
            .returning(WorkspaceImport.id, WorkspaceImport.status)
        )
    ).all()
    for import_id, status in ended:
        if status == "incomplete":
            await audit_emit(
                session,
                AuditEvent(
                    user_id=ending.actor,
                    action="workspace_import.failed",
                    resource_type="workspace_import",
                    resource_id=import_id,
                    details={"code": ending.code},
                    ip_address=ending.ip_address,
                ),
            )
    return [import_id for import_id, _status in ended]
