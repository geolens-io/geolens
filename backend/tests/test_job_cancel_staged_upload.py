"""POST /jobs/{id}/cancel deletes the staged file of an upload nothing took.

A desktop client uploads a file only to check it, then cancels the upload.
The file goes when the cancel commits. A job that was committed, claimed or
shares its file keeps it for the paths that already own it.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.platform.jobs import ledger
from app.platform.jobs import router as jobs_router
from app.platform.jobs.models import IngestJob, commit_attempted_marker
from app.processing.ingest.manifest_reservation import claim_upload
from tests.factories import get_user_id

pytestmark = pytest.mark.anyio

_GEOJSON = (
    b'{"type":"FeatureCollection","features":[{"type":"Feature",'
    b'"geometry":{"type":"Point","coordinates":[1,2]},"properties":{"n":1}}]}'
)


async def _upload(client: AsyncClient, headers: dict) -> tuple[uuid.UUID, Path]:
    resp = await client.post(
        "/ingest/upload",
        files={"file": ("check.geojson", _GEOJSON, "application/geo+json")},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    job_id = uuid.UUID(resp.json()["job_id"])
    staged = next(Path(settings.upload_staging_dir).glob(f"{job_id}_*"))
    return job_id, staged


async def _staged_job(
    session, *, file_path: str = "", status: str = "pending"
) -> IngestJob:
    """A job row naming ``file_path``; empty names a bucket key under its own id."""
    job = ledger.create(
        session,
        created_by=await get_user_id(session, "admin"),
        source_filename="check.geojson",
        file_path=file_path,
    )
    job.status = status
    await session.flush()
    if not file_path:
        job.file_path = f"staging/{job.id}/frozen/check.geojson"
    await session.commit()
    await session.refresh(job)
    return job


async def _status(session, job_id: uuid.UUID) -> str:
    session.expire_all()
    return await session.scalar(select(IngestJob.status).where(IngestJob.id == job_id))


class _RecordingStorage:
    def __init__(self, error: Exception | None = None):
        self.deleted: list[str] = []
        self.error = error

    async def delete(self, key: str) -> None:
        if self.error is not None:
            raise self.error
        self.deleted.append(key)


async def test_cancelling_an_unclaimed_upload_deletes_its_staged_file(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    job_id, staged = await _upload(client, admin_auth_header)
    assert staged.exists()

    resp = await client.post(f"/jobs/{job_id}/cancel", headers=admin_auth_header)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"
    assert not staged.exists()

    again = await client.post(f"/jobs/{job_id}/cancel", headers=admin_auth_header)
    assert again.status_code == 200
    assert again.json()["already"] is True


async def test_cancelling_an_unclaimed_bucket_upload_deletes_its_staged_object(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    job = await _staged_job(test_db_session)
    storage = _RecordingStorage()
    monkeypatch.setattr("app.platform.storage.get_storage", lambda: storage)

    resp = await client.post(f"/jobs/{job.id}/cancel", headers=admin_auth_header)

    assert resp.status_code == 200, resp.text
    assert storage.deleted == [job.file_path]


async def test_a_storage_error_does_not_fail_the_cancel(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    job = await _staged_job(test_db_session)
    storage = _RecordingStorage(error=RuntimeError("bucket unreachable"))
    monkeypatch.setattr("app.platform.storage.get_storage", lambda: storage)

    resp = await client.post(f"/jobs/{job.id}/cancel", headers=admin_auth_header)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"
    assert await _status(test_db_session, job.id) == "cancelled"


async def test_a_stalled_storage_delete_does_not_hold_the_cancel(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    job = await _staged_job(test_db_session)

    class _Stalled:
        async def delete(self, key: str) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr("app.platform.storage.get_storage", lambda: _Stalled())
    monkeypatch.setattr(jobs_router, "_STAGED_DELETE_TIMEOUT_SECONDS", 0.01)

    resp = await client.post(f"/jobs/{job.id}/cancel", headers=admin_auth_header)

    assert resp.status_code == 200, resp.text
    assert await _status(test_db_session, job.id) == "cancelled"


async def test_a_stalled_local_unlink_does_not_hold_the_cancel(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    job_id, staged = await _upload(client, admin_auth_header)
    release = threading.Event()

    def stalled_unlink(file_path, owner_id):
        release.wait()

    monkeypatch.setattr(jobs_router, "_unlink_own_staged_upload", stalled_unlink)
    monkeypatch.setattr(jobs_router, "_STAGED_DELETE_TIMEOUT_SECONDS", 0.01)
    try:
        resp = await client.post(f"/jobs/{job_id}/cancel", headers=admin_auth_header)

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "cancelled"
        # The answer came while the unlink was still blocked.
        assert not release.is_set()
    finally:
        release.set()
        staged.unlink(missing_ok=True)


async def test_a_manifest_claim_that_wins_the_race_keeps_the_file(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    job_id, staged = await _upload(client, admin_auth_header)
    real_cancel = jobs_router.cancel

    async def claim_then_cancel(session, job, *, actor):
        # The manifest apply takes the upload after the cancel read the row
        # and before its fenced write.
        claimed = await claim_upload(
            test_db_session,
            job_id=job_id,
            attempt_id=job.attempt_id,
            file_path=str(staged),
            owner=job.created_by,
            metadata={"manifest_key": "roads"},
            dataset_id=None,
            source_layer=None,
        )
        assert claimed is not None
        await test_db_session.commit()
        return await real_cancel(session, job, actor=actor)

    monkeypatch.setattr(jobs_router, "cancel", claim_then_cancel)

    resp = await client.post(f"/jobs/{job_id}/cancel", headers=admin_auth_header)

    assert resp.status_code == 409, resp.text
    assert await _status(test_db_session, job_id) == "running"
    assert staged.exists()


async def test_cancelling_a_committed_upload_keeps_its_file_once_a_worker_claims_it(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    """A committed upload carries the dispatch stamp, so it is not unclaimed.

    The stamp is what keeps the file. The worker's claim, landing between the
    cancel's read and its write, shows the cancel still ends the running job.
    """
    job_id, staged = await _upload(client, admin_auth_header)
    job = await test_db_session.get(IngestJob, job_id)
    job.user_metadata = {**(job.user_metadata or {}), **commit_attempted_marker()}
    await test_db_session.commit()
    real_cancel = jobs_router.cancel

    async def worker_claims_then_cancel(session, read_job, *, actor):
        assert await ledger.claim(test_db_session, job_id, read_job.attempt_id)
        await test_db_session.commit()
        return await real_cancel(session, read_job, actor=actor)

    monkeypatch.setattr(jobs_router, "cancel", worker_claims_then_cancel)

    resp = await client.post(f"/jobs/{job_id}/cancel", headers=admin_auth_header)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"
    assert staged.exists()


async def test_a_file_another_job_still_needs_is_kept(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    job_id, staged = await _upload(client, admin_auth_header)
    # A failed job retries from the file its row names.
    await _staged_job(test_db_session, file_path=str(staged), status="failed")

    resp = await client.post(f"/jobs/{job_id}/cancel", headers=admin_auth_header)

    assert resp.status_code == 200, resp.text
    assert staged.exists()


async def test_a_staged_file_not_named_for_the_job_is_kept(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    seed = Path(settings.upload_staging_dir) / "operator-seed.geojson"
    seed.write_bytes(_GEOJSON)
    try:
        job = await _staged_job(test_db_session, file_path=str(seed))

        resp = await client.post(f"/jobs/{job.id}/cancel", headers=admin_auth_header)

        assert resp.status_code == 200, resp.text
        assert seed.exists()
    finally:
        seed.unlink(missing_ok=True)
