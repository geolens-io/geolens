"""An analysis job's input probes run under its statement timeout."""

import asyncio
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as core_db
from app.core.config import settings
from app.platform.jobs.models import IngestJob
from app.processing.analysis.tasks import _materialize

from tests.factories import get_user_id
from tests.test_analysis_preview import _create_polygon_dataset


async def test_a_locked_source_fails_the_job_on_the_timeout(
    test_db_session: AsyncSession, monkeypatch
):
    monkeypatch.setattr(settings, "analysis_materialize_timeout_seconds", 1)
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_polygon_dataset(test_db_session, created_by=admin_id)
    job = IngestJob(
        source_filename="analysis-test", created_by=admin_id, status="pending"
    )
    test_db_session.add(job)
    await test_db_session.commit()
    await test_db_session.refresh(job)

    async with core_db.async_session() as holder:
        # What a replace or an ALTER on the source holds while it runs.
        await holder.execute(
            text(f'LOCK TABLE data."{ds.table_name}" IN ACCESS EXCLUSIVE MODE')
        )
        try:
            await asyncio.wait_for(
                _materialize(
                    job_id=str(job.id),
                    dataset_id=str(ds.id),
                    user_id=str(admin_id),
                    # Buffer re-counts its source before building.
                    operation="buffer",
                    title=f"Locked {uuid.uuid4().hex[:6]}",
                    distance_meters=10,
                ),
                timeout=20,
            )
        finally:
            await holder.rollback()

    await test_db_session.refresh(job)
    assert job.status == "failed"
    assert "exceeded its 1s processing time limit" in (job.error_message or "")
