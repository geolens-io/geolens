"""Shared helpers for stale-job settlement tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession


def isolate_mock_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise job settlement, retention and cleanup of artifacts named by jobs.

    Stub what a scripted mock session does not model: the workspace transfer
    stale pass, whose queries test_workspace_settlement.py runs against a real
    database, and independent post-commit scans that open their own database
    sessions even when the caller passes a mock session to fail_stale_jobs.
    """
    monkeypatch.setattr(
        "app.modules.workspace.settlement.settle_orphaned_transfers",
        AsyncMock(return_value=[]),
    )
    for target in (
        "app.platform.jobs.attempt_tables.reap_settled_attempt_tables",
        "app.platform.jobs.sweep.reconcile_orphaned_staging_objects",
        "app.platform.jobs.sweep.reconcile_orphaned_originals",
        "app.platform.jobs.sweep.reconcile_orphaned_quicklooks",
        "app.processing.ingest.publish_followups.run_owed_publish_followups",
        "app.processing.raster.vrt_members.reclaim_retained_cogs",
    ):
        monkeypatch.setattr(target, AsyncMock())


async def _lifespan_sweep(session: AsyncSession, *_jobs) -> None:
    from app.platform.jobs.sweep import fail_stale_jobs

    await fail_stale_jobs(session)
    session.expire_all()


async def _startup_recovery(session: AsyncSession, *_jobs) -> None:
    from app.platform.jobs.worker import recover_stale_jobs

    await recover_stale_jobs()
    session.expire_all()


async def _job_status_poll(session: AsyncSession, *jobs) -> None:
    from app.platform.jobs.router import get_job_status

    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    for job in jobs:
        # The owner, so the handler's access check passes without a policy read.
        owner = SimpleNamespace(id=job.created_by)
        await get_job_status(job.id, request, owner, session)
    session.expire_all()


async def _manifest_reservation_expiry(session: AsyncSession, *jobs) -> None:
    from app.processing.ingest.manifest_reservation import (
        expire_stale_manifest_reservations,
    )

    for key in dict.fromkeys(job.user_metadata["manifest_key"] for job in jobs):
        await expire_stale_manifest_reservations(session, key)
    await session.commit()
    session.expire_all()


# Gives a test a `settle(session)` argument, run once per caller.
STALE_SETTLERS = pytest.mark.parametrize(
    "settle", [_lifespan_sweep, _startup_recovery], ids=["sweep", "recovery"]
)

# Gives a test a `settle(session, *jobs)` argument; the poll reads each job.
EVERY_SETTLER = pytest.mark.parametrize(
    "settle",
    [_lifespan_sweep, _startup_recovery, _job_status_poll],
    ids=["sweep", "recovery", "poll"],
)

# EVERY_SETTLER plus manifest reservation expiry, which settles only the
# downloading reservations of the keys its jobs carry.
RESERVATION_SETTLERS = pytest.mark.parametrize(
    "settle",
    [
        _lifespan_sweep,
        _startup_recovery,
        _job_status_poll,
        _manifest_reservation_expiry,
    ],
    ids=["sweep", "recovery", "poll", "manifest"],
)
