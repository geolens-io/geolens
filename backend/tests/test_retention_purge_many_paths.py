"""A retention purge of more staged paths than one statement can bind completes."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.core.config import settings
from app.platform.jobs.sweep import fail_stale_jobs

pytestmark = pytest.mark.anyio

_TAG = "purge-many-paths"
# asyncpg refuses more than 32,767 arguments in one statement.
_PURGEABLE = 33_000


async def test_purge_past_the_bind_limit_settles_stale_jobs(
    test_db_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "ingest_jobs_retention_days", 30)
    db = test_db_session
    await db.execute(
        text(
            """
            INSERT INTO catalog.ingest_jobs
                (id, status, source_filename, file_path, created_at, completed_at)
            SELECT gen_random_uuid(), 'failed', CAST(:tag AS varchar),
                   'staging/' || CAST(:tag AS varchar) || '/' || g || '.gpkg',
                   now() - interval '60 days', now() - interval '50 days'
            FROM generate_series(1, :n) AS g
            """
        ),
        {"tag": _TAG, "n": _PURGEABLE},
    )
    stale_id = (
        await db.execute(
            text(
                """
                INSERT INTO catalog.ingest_jobs
                    (id, status, source_filename, created_at, started_at, heartbeat_at)
                VALUES (gen_random_uuid(), 'running', CAST(:tag AS varchar),
                        now() - interval '2 days', now() - interval '2 days',
                        now() - interval '2 days')
                RETURNING id
                """
            ),
            {"tag": _TAG},
        )
    ).scalar_one()
    await db.commit()

    try:
        await fail_stale_jobs(db)

        remaining = (
            await db.execute(
                text(
                    "SELECT count(*) FROM catalog.ingest_jobs "
                    "WHERE source_filename = :tag AND file_path IS NOT NULL"
                ),
                {"tag": _TAG},
            )
        ).scalar_one()
        stale_status = (
            await db.execute(
                text("SELECT status FROM catalog.ingest_jobs WHERE id = :id"),
                {"id": stale_id},
            )
        ).scalar_one()
        assert remaining == 0
        assert stale_status == "failed"
    finally:
        await db.rollback()
        await db.execute(
            text("DELETE FROM catalog.ingest_jobs WHERE source_filename = :tag"),
            {"tag": _TAG},
        )
        await db.commit()
