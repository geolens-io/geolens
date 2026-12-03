"""Refresh runs as the job status surfaces report them."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.jobs.models import ACCEPTED_FROM_JOB_METADATA_KEY, IngestJob
from app.platform.refresh.models import DatasetRefreshRun


def stored_review_reasons(verification: dict[str, Any] | None) -> list[str]:
    """Why a held run needs review, from its stored verification."""
    return [str(r) for r in (verification or {}).get("review_reasons") or ()]


async def latest_runs_for_jobs(
    session: AsyncSession, job_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, Row[Any]]:
    """The newest refresh run (id, status, verification) bound to each job."""
    rows = await session.execute(
        select(
            DatasetRefreshRun.ingest_job_id,
            DatasetRefreshRun.id,
            DatasetRefreshRun.status,
            DatasetRefreshRun.verification,
        )
        .where(DatasetRefreshRun.ingest_job_id.in_(job_ids))
        .distinct(DatasetRefreshRun.ingest_job_id)
        .order_by(DatasetRefreshRun.ingest_job_id, DatasetRefreshRun.created_at.desc())
    )
    return {row.ingest_job_id: row for row in rows}


async def accepting_jobs(
    session: AsyncSession, jobs: Sequence[IngestJob]
) -> dict[uuid.UUID, IngestJob]:
    """The newest job that accepted each held file replacement among
    ``jobs``, keyed by the held job's id. A held job whose dataset was
    deleted names none: the lookup goes through the dataset's jobs."""
    held = [
        job
        for job in jobs
        if job.error_code == "review_required" and job.dataset_id is not None
    ]
    if not held:
        return {}
    accepted_from = IngestJob.user_metadata[ACCEPTED_FROM_JOB_METADATA_KEY].astext
    rows = await session.execute(
        select(accepted_from, IngestJob)
        .where(
            IngestJob.dataset_id.in_({job.dataset_id for job in held}),
            accepted_from.in_([str(job.id) for job in held]),
        )
        .order_by(IngestJob.created_at, IngestJob.id)
    )
    return {uuid.UUID(source): job for source, job in rows}
