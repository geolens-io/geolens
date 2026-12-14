"""Only an attempt that commits the failure can announce it."""

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import User
from app.platform.jobs import ledger
from app.platform.jobs.models import IngestJob
from app.platform.notifications import events
from app.processing.ingest import service, tasks_raster
from app.processing.ingest.tasks_pointcloud import ingest_pointcloud
from app.processing.ingest.tasks_staging import _cleanup_staging_on_failure
from app.processing.ingest.tasks_tileset import ingest_tileset


@pytest.mark.parametrize(
    "handler", ["pointcloud", "tileset", "raster", "raster_validation", "staging"]
)
@pytest.mark.parametrize(
    "outcome", ["cancelled", "superseded", "commit_error", "failed"]
)
async def test_only_a_committed_failure_emits_a_notice(
    test_db_session, tmp_path, monkeypatch, handler, outcome
):
    db = test_db_session
    owner = await db.scalar(select(User.id).where(User.username == "admin"))
    path = str(tmp_path / "upload")
    job = ledger.create(db, created_by=owner, file_path=path, source_filename="upload")
    await db.commit()
    job_id, attempt_id = job.id, job.attempt_id
    emitted = AsyncMock()
    monkeypatch.setattr(events, "emit_event_safe", emitted)

    async def reject_commit(session):
        raise DBAPIError(None, None, TimeoutError("commit failed"))

    async def race():
        if outcome == "cancelled":
            await db.refresh(job)
            await ledger.cancel(db, job, actor=owner)
            await db.commit()
        elif outcome == "superseded":
            await db.execute(
                update(IngestJob)
                .where(IngestJob.id == job_id)
                .values(attempt_id=uuid.uuid4())
            )
            await db.commit()
        elif outcome == "commit_error":
            scoped.setattr(AsyncSession, "commit", reject_commit)

    async def fail_upload(*args, **kwargs):
        await race()
        raise ValueError("unreadable upload")

    try:
        with monkeypatch.context() as scoped:
            if handler == "staging":
                assert await ledger.claim(db, job_id, attempt_id)
                await db.commit()
                await race()
                await _cleanup_staging_on_failure(
                    db,
                    staging_table="",
                    job=job,
                    exc=ValueError("unreadable upload"),
                    task_name="ingest_file",
                    attempt_id=attempt_id,
                )
            else:
                if handler == "raster_validation":
                    scoped.setattr(
                        service, "resolve_file_path", AsyncMock(return_value=path)
                    )
                    scoped.setattr(
                        tasks_raster, "_validate_upload_file_safety", fail_upload
                    )
                else:
                    scoped.setattr(service, "resolve_file_path", fail_upload)
                worker = {
                    "pointcloud": ingest_pointcloud,
                    "tileset": ingest_tileset,
                }.get(handler, tasks_raster.ingest_raster)
                call = worker.func(
                    job_id=str(job_id),
                    attempt_id=str(attempt_id),
                    user_id=str(owner),
                    file_path=path,
                )
                if handler == "raster_validation" and outcome != "commit_error":
                    await call
                else:
                    error = DBAPIError if handler == "raster_validation" else ValueError
                    with pytest.raises(error):
                        await call

        await db.refresh(job)
        assert job.status == (
            outcome if outcome in {"cancelled", "failed"} else "running"
        )
        if outcome == "failed":
            emitted.assert_awaited_once()
            assert emitted.await_args.kwargs["event_key"] == "ingest_failed"
        else:
            emitted.assert_not_awaited()
    finally:
        await db.rollback()
        await db.execute(delete(IngestJob).where(IngestJob.id == job_id))
        await db.commit()
