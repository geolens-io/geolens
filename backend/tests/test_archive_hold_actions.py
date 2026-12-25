"""An administrator retries or releases the archive of a published job held for review."""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select, text, update

import app.core.db as db_module
import app.platform.jobs.archive_hold as archive_hold
import app.processing.ingest.publish_followups as publish_followups
from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import Record
from app.platform.jobs.local_staging_reconcile import reconcile_orphaned_local_uploads
from app.platform.jobs.models import (
    ARCHIVE_PENDING_METADATA_KEY,
    ARCHIVE_RELEASED_METADATA_KEY,
    ARCHIVE_REVIEW_METADATA_KEY,
    PUBLISH_OBLIGATIONS_FIELD,
    IngestJob,
)
from app.processing.ingest.publish_followups import (
    PUBLISH_FOLLOWUPS_FIELD,
    run_owed_publish_followups,
    run_publish_followups,
)
from tests.factories import create_user
from tests.test_archive_flag_repair import (
    _delete_as_the_api_does,
    _drop,
    _flagged_job,
    _held,
    _place,
    _set_path,
    _stage,
    _touched,
)
from tests.test_archive_flag_repair import staging as staging
from tests.test_publish_followups import (
    _make_due,
    _owe_archive_of_a_presigned_upload,
    _owed_job,
    _stored_metadata,
)
from tests.test_publish_followups import followups as followups
from tests.test_raster_replace_1221 import _storage_calls
from tests.test_raster_replace_1221 import raster_storage as raster_storage

pytestmark = pytest.mark.anyio

_HOLD = {"archive_failed", "archive_error", ARCHIVE_PENDING_METADATA_KEY}
_TITLE = "Test Dataset"


def _retry(job_id) -> str:
    return f"/admin/jobs/{job_id}/archive/retry"


def _release(job_id) -> str:
    return f"/admin/jobs/{job_id}/archive/release"


async def _readable(client, headers, job_id) -> dict:
    """The 409 ``upload_readable`` detail a release without a token gets."""
    refused = await client.post(
        _release(job_id), json={"confirm_title": _TITLE}, headers=headers
    )
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "upload_readable"
    return detail


async def _release_readable(client, headers, job_id):
    """Release an upload storage can still read, sending back the token it was shown."""
    token = (await _readable(client, headers, job_id))["token"]
    return await client.post(
        _release(job_id),
        json={"confirm_title": _TITLE, "readable_upload_token": token},
        headers=headers,
    )


async def _set_source_filename(job_id) -> None:
    async with db_module.async_session() as session:
        await session.execute(
            update(IngestJob)
            .where(IngestJob.id == job_id)
            .values(source_filename="roads.gpkg")
        )
        await session.commit()


async def _audit(job_id, action: str) -> list[dict]:
    async with db_module.async_session() as session:
        return list(
            await session.scalars(
                select(AuditLog.details).where(
                    AuditLog.action == action, AuditLog.resource_id == job_id
                )
            )
        )


async def _arrange(case: str, staging: Path, storage, job_id, dataset_id) -> None:
    """Leave the upload and the archive of a held job as ``case`` describes."""
    upload = staging / f"{job_id}_roads.gpkg"
    await _set_path(job_id, str(upload))
    if case == "archive_unverified":
        await storage.put(f"originals/{dataset_id}/{upload.name}", b"orig")
    elif case == "archive_unknown":
        await _set_path(job_id, str(staging / "survey_roads.gpkg"))


async def _flagged_with_reason(session, staging, storage, reason: str):
    job_id, dataset_id, record_id = await _flagged_job(session, archive_review=reason)
    await _set_source_filename(job_id)
    await _arrange(reason, staging, storage, job_id, dataset_id)
    return job_id, dataset_id, record_id


_REASONS = ["archive_unknown", "original_missing", "archive_unverified"]


# --- Retry -----------------------------------------------------------------


async def test_a_retry_archives_an_upload_put_back_and_ends_the_hold(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        upload = _stage(staging, job_id)

        response = await client.post(_retry(job_id), headers=admin_auth_header)

        assert response.status_code == 200, response.text
        assert response.json() | {"id": None} == {
            "id": None,
            "state": "archived",
            "reason": None,
            "upload_readable": False,
            "already": False,
        }
        key = f"originals/{dataset_id}/{upload.name}"
        assert await raster_storage.get(key) == b"original"
        metadata = await _stored_metadata(job_id)
        assert not (_HOLD | {ARCHIVE_REVIEW_METADATA_KEY}) & metadata.keys()
        assert not await _held(job_id)
        [details] = await _audit(job_id, "job.archive_retry")
        assert details["archive_review"] == "original_missing"
        assert details["dataset_id"] == str(dataset_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


@pytest.mark.parametrize("reason", _REASONS)
async def test_a_retry_that_can_archive_nothing_leaves_the_job_held(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    reason,
) -> None:
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, reason
    )
    try:
        if reason == "archive_unknown":
            _stage(staging, "survey")
        before = await _stored_metadata(job_id)

        with _storage_calls(raster_storage) as calls:
            response = await client.post(_retry(job_id), headers=admin_auth_header)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["state"], body["reason"], body["already"]) == (
            "held",
            reason,
            True,
        )
        assert await _stored_metadata(job_id) == before
        assert _touched(calls, job_id, dataset_id) == []
        assert await _held(job_id)
        assert await _audit(job_id, "job.archive_retry") == []
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_retry_whose_store_cannot_answer_changes_nothing(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        before = await _stored_metadata(job_id)

        async def _unreadable(key):
            raise RuntimeError("https://minio.internal/bucket?X-Amz-Signature=secret")

        monkeypatch.setattr(raster_storage, "exists", _unreadable)
        monkeypatch.setattr(raster_storage, "size", _unreadable)
        response = await client.post(_retry(job_id), headers=admin_auth_header)

        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "archive_storage_unavailable"
        assert "secret" not in response.text
        assert await _stored_metadata(job_id) == before
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_retry_whose_archive_fails_leaves_it_owed_and_unreleasable(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    """The archive joins the sweep's retry schedule, so it is no longer for review."""
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        _stage(staging, job_id)

        async def _refused(key, data):
            raise OSError("the store refused the write")

        monkeypatch.setattr(raster_storage, "put", _refused)
        response = await client.post(_retry(job_id), headers=admin_auth_header)

        assert response.status_code == 200, response.text
        assert response.json()["state"] == "owed"
        metadata = await _stored_metadata(job_id)
        assert ARCHIVE_REVIEW_METADATA_KEY not in metadata
        assert metadata[PUBLISH_FOLLOWUPS_FIELD]["archive_key"]
        assert await _held(job_id)

        refused = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "archive_owed"
    finally:
        await _drop(test_db_session, job_id, record_id)


async def _owe_a_quicklook_later(job_id) -> dict:
    """Leave the job's attempt owing a quicklook retried an hour from now; returns that obligations record."""
    async with db_module.async_session() as session:
        await session.execute(
            text(
                "UPDATE catalog.ingest_jobs SET user_metadata = user_metadata || "
                "jsonb_build_object(CAST(:field AS text), jsonb_build_object("
                "'task', 'ingest_file', 'attempt_id', attempt_id::text, "
                "'quicklook', 'roads', 'claimed', true, 'attempts', 1, "
                "'next_attempt_at', now() + interval '1 hour')) WHERE id = :id"
            ),
            {"field": PUBLISH_OBLIGATIONS_FIELD, "id": job_id},
        )
        await session.commit()
    return (await _stored_metadata(job_id))[PUBLISH_OBLIGATIONS_FIELD]


async def _clear_review(job_id) -> None:
    """Leave the job flagged as before any review, so the sweep owes its archive again."""
    async with db_module.async_session() as session:
        await session.execute(
            text(
                "UPDATE catalog.ingest_jobs SET user_metadata = "
                "user_metadata - CAST(:key AS text) WHERE id = :id"
            ),
            {"key": ARCHIVE_REVIEW_METADATA_KEY, "id": job_id},
        )
        await session.commit()


@pytest.mark.parametrize("owed_by", ["retry", "sweep"])
async def test_an_archive_owed_again_keeps_the_run_once_items_still_owed(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    owed_by,
) -> None:
    """An archive owed again leaves the obligations record the job still holds as it was."""
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        upload = _stage(staging, job_id)
        pending = await _owe_a_quicklook_later(job_id)
        if owed_by == "retry":
            response = await client.post(_retry(job_id), headers=admin_auth_header)
            assert response.json()["state"] == "archived", response.text
        else:
            await _clear_review(job_id)
            await run_owed_publish_followups()
            await run_publish_followups(job_id)

        key = f"originals/{dataset_id}/{upload.name}"
        assert await raster_storage.get(key) == b"original"
        assert (await _stored_metadata(job_id))[PUBLISH_OBLIGATIONS_FIELD] == pending
    finally:
        await _drop(test_db_session, job_id, record_id)


# --- Release ---------------------------------------------------------------


@pytest.mark.parametrize("reason", _REASONS)
async def test_a_release_lets_go_of_the_hold_and_deletes_nothing(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    reason,
) -> None:
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, reason
    )
    try:
        with _storage_calls(raster_storage) as calls:
            response = await client.post(
                _release(job_id),
                json={"confirm_title": _TITLE},
                headers=admin_auth_header,
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["state"], body["reason"], body["already"]) == (
            "released",
            reason,
            False,
        )
        assert body["upload_readable"] is False
        metadata = await _stored_metadata(job_id)
        assert not (_HOLD | {ARCHIVE_REVIEW_METADATA_KEY}) & metadata.keys()
        assert metadata[ARCHIVE_RELEASED_METADATA_KEY] == {
            "reason": reason,
            "upload_readable": False,
        }
        assert not await _held(job_id)
        assert calls == {"put": [], "delete": []}
        if reason == "archive_unverified":
            assert await raster_storage.exists(
                f"originals/{dataset_id}/{job_id}_roads.gpkg"
            )
        [details] = await _audit(job_id, "job.archive_release")
        assert details == {
            "job_id": str(job_id),
            "dataset_id": str(dataset_id),
            "archive_review": reason,
            "source_filename": "roads.gpkg",
            "outcome": "released",
            "upload_readable": False,
        }
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_repeated_release_says_the_job_was_already_released(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        bodies = []
        for _ in range(2):
            response = await client.post(
                _release(job_id),
                json={"confirm_title": _TITLE},
                headers=admin_auth_header,
            )
            assert response.status_code == 200, response.text
            bodies.append(response.json())

        assert [(b["state"], b["reason"], b["already"]) for b in bodies] == [
            ("released", "original_missing", False),
            ("released", "original_missing", True),
        ]
        assert len(await _audit(job_id, "job.archive_release")) == 1
        retried = await client.post(_retry(job_id), headers=admin_auth_header)
        assert (retried.json()["state"], retried.json()["already"]) == (
            "released",
            True,
        )
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_release_with_the_wrong_title_changes_nothing(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        before = await _stored_metadata(job_id)

        response = await client.post(
            _release(job_id),
            json={"confirm_title": _TITLE.lower()},
            headers=admin_auth_header,
        )

        assert response.status_code == 400, response.text
        assert response.json()["detail"]["code"] == "title_mismatch"
        assert await _stored_metadata(job_id) == before
        assert await _audit(job_id, "job.archive_release") == []
    finally:
        await _drop(test_db_session, job_id, record_id)


@pytest.mark.parametrize("role", ["editor", "viewer"])
async def test_a_caller_without_admin_rights_can_neither_retry_nor_release(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    role,
) -> None:
    """Even the dataset's owner, since the hold is the operator's to settle."""
    headers, user_id = await create_user(client, admin_auth_header, role)
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        await test_db_session.execute(
            update(Record)
            .where(Record.id == record_id)
            .values(created_by=uuid.UUID(user_id))
        )
        await test_db_session.commit()
        before = await _stored_metadata(job_id)

        release = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=headers
        )
        retry = await client.post(_retry(job_id), headers=headers)

        assert (release.status_code, retry.status_code) == (403, 403)
        assert await _stored_metadata(job_id) == before
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_release_is_refused_while_a_retry_can_archive_the_upload(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        _stage(staging, job_id)
        before = await _stored_metadata(job_id)

        response = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "original_readable"
        accepted = await client.post(
            _release(job_id),
            json={"confirm_title": _TITLE, "readable_upload_token": "0" * 64},
            headers=admin_auth_header,
        )
        assert accepted.json()["detail"]["code"] == "original_readable"
        assert await _stored_metadata(job_id) == before

        retried = await client.post(_retry(job_id), headers=admin_auth_header)
        assert retried.json()["state"] == "archived"
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_release_confirms_a_whole_archive_instead(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        upload = _stage(staging, job_id)
        await raster_storage.put(f"originals/{dataset_id}/{upload.name}", b"original")

        response = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        assert response.status_code == 200, response.text
        assert (response.json()["state"], response.json()["reason"]) == (
            "archived",
            None,
        )
        metadata = await _stored_metadata(job_id)
        assert (
            not (_HOLD | {ARCHIVE_REVIEW_METADATA_KEY, ARCHIVE_RELEASED_METADATA_KEY})
            & metadata.keys()
        )
        [details] = await _audit(job_id, "job.archive_release")
        assert details["outcome"] == "archived"
    finally:
        await _drop(test_db_session, job_id, record_id)


@pytest.mark.parametrize(
    "case", ["staging-key", "unprefixed", "no-attempt", "outside-staging"]
)
async def test_an_upload_nothing_can_archive_is_released_and_reported_readable(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    tmp_path,
    case,
) -> None:
    """A retry can't name where the archive belongs; the caller must accept its deletion."""
    job_id, _, record_id = await _flagged_job(
        test_db_session, archive_review="archive_unknown"
    )
    try:
        await _place(case, staging, tmp_path, raster_storage, job_id)
        before = await _stored_metadata(job_id)
        async with db_module.async_session() as session:
            path = await session.scalar(
                select(IngestJob.file_path).where(IngestJob.id == job_id)
            )

        detail = await _readable(client, admin_auth_header, job_id)

        [copy] = detail["locations"]
        assert copy["location"].endswith(path)
        # The retention purge deletes any file in staging, whatever its name.
        assert copy["deleted_by_cleanup"] is (case != "outside-staging")
        assert await _stored_metadata(job_id) == before

        bodies = []
        for _ in range(2):
            response = await client.post(
                _release(job_id),
                json={
                    "confirm_title": _TITLE,
                    "readable_upload_token": detail["token"],
                },
                headers=admin_auth_header,
            )
            assert response.status_code == 200, response.text
            bodies.append(response.json())

        assert [(b["state"], b["upload_readable"], b["already"]) for b in bodies] == [
            ("released", True, False),
            ("released", True, True),
        ]
        [details] = await _audit(job_id, "job.archive_release")
        assert details["upload_readable"] is True
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_release_whose_store_cannot_answer_changes_nothing(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        before = await _stored_metadata(job_id)

        async def _unreadable(key):
            raise RuntimeError("the object store timed out")

        monkeypatch.setattr(raster_storage, "size", _unreadable)
        monkeypatch.setattr(raster_storage, "exists", _unreadable)
        response = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "archive_storage_unavailable"
        assert await _stored_metadata(job_id) == before
        assert await _audit(job_id, "job.archive_release") == []
    finally:
        await _drop(test_db_session, job_id, record_id)


# --- Races -----------------------------------------------------------------


async def test_a_dataset_deleted_before_the_job_is_taken_answers_not_found(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        real_lock = archive_hold.bounded_row_lock

        async def _deleted_first(db, stmt, **kwargs):
            await _delete_as_the_api_does(dataset_id, record_id, raster_storage)
            return await real_lock(db, stmt, **kwargs)

        monkeypatch.setattr(archive_hold, "bounded_row_lock", _deleted_first)
        response = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        assert response.status_code == 404, response.text
        assert await _audit(job_id, "job.archive_release") == []
        assert ARCHIVE_RELEASED_METADATA_KEY not in await _stored_metadata(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


@pytest.mark.parametrize("title", ["", "North\nSouth", "North\r\nSouth"])
async def test_a_title_no_text_field_can_hold_is_released_by_the_dataset_id(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    title,
) -> None:
    """A blank title, or one with a line break, is confirmed by the dataset's id instead."""
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        async with db_module.async_session() as session:
            await session.execute(
                update(Record).where(Record.id == record_id).values(title=title)
            )
            await session.commit()

        for wrong in dict.fromkeys(("", _TITLE, title)):
            refused = await client.post(
                _release(job_id),
                json={"confirm_title": wrong},
                headers=admin_auth_header,
            )
            assert refused.status_code == 400, refused.text
            assert refused.json()["detail"]["code"] == "title_mismatch"
        assert await _held(job_id)

        response = await client.post(
            _release(job_id),
            json={"confirm_title": str(dataset_id)},
            headers=admin_auth_header,
        )

        assert response.status_code == 200, response.text
        assert response.json()["state"] == "released"
        assert not await _held(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


def test_a_local_upload_is_read_with_one_stat(tmp_path, monkeypatch) -> None:
    """A file removed between two stat calls would otherwise raise out of the size check."""
    upload = tmp_path / "upload.bin"
    upload.write_bytes(b"abc")
    real_stat = Path.stat
    calls = []

    def _stat_once(self, *args, **kwargs):
        if self == upload:
            calls.append(self)
            if len(calls) > 1:
                raise FileNotFoundError(str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat_once)
    monkeypatch.setattr(publish_followups, "_in_staging_dir", lambda path: False)
    job = IngestJob(id=uuid.uuid4(), file_path=str(upload))

    readable = archive_hold._local_upload(job)

    assert readable is not None and readable.size == 3
    assert len(calls) == 1


async def test_a_title_changed_while_storage_is_read_refuses_the_release(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    """The title is read again once the catalog rows are held."""
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        real_check = archive_hold._storage_check

        async def _renamed_meanwhile(job):
            async with db_module.async_session() as session:
                await session.execute(
                    update(Record).where(Record.id == record_id).values(title="Roads")
                )
                await session.commit()
            return await real_check(job)

        monkeypatch.setattr(archive_hold, "_storage_check", _renamed_meanwhile)
        response = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        assert response.status_code == 400, response.text
        assert response.json()["detail"]["code"] == "title_mismatch"
        assert await _held(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_an_admin_demoted_while_storage_is_read_releases_nothing(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    """The caller is judged again once the catalog rows are held."""
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        real_check = archive_hold._storage_check

        async def _demoted_meanwhile(job):
            demoted = await client.patch(
                f"/admin/users/{user_id}",
                json={"role": "viewer"},
                headers=admin_auth_header,
            )
            assert demoted.status_code == 200, demoted.text
            return await real_check(job)

        monkeypatch.setattr(archive_hold, "_storage_check", _demoted_meanwhile)
        response = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=headers
        )

        assert response.status_code in (401, 403), response.text
        assert await _held(job_id)
        assert await _audit(job_id, "job.archive_release") == []
    finally:
        await _drop(test_db_session, job_id, record_id)


def _paused(monkeypatch, target, name: str):
    """Hold the first call of ``target.name`` until the returned event is set; returns (entered, go)."""
    real = getattr(target, name)
    entered, go = asyncio.Event(), asyncio.Event()

    async def _held_open(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await go.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(target, name, _held_open)
    return entered, go


def _second_past_the_job_lock(monkeypatch) -> asyncio.Event:
    """An event set once a second request holds the job's row; it can't while the first does."""
    real = archive_hold._lock_job
    past, calls = asyncio.Event(), []

    async def _counted(db, job, dataset):
        calls.append(job.id)
        locked = await real(db, job, dataset)
        if len(calls) == 2:
            past.set()
        return locked

    monkeypatch.setattr(archive_hold, "_lock_job", _counted)
    return past


async def _let_the_second_reach_the_lock(past: asyncio.Event) -> None:
    """Give the second request time to queue on the job's row, under its 2 s lock budget."""
    with contextlib.suppress(TimeoutError):
        # test-wait: the second request can pass the row lock only if nothing holds it
        await asyncio.wait_for(past.wait(), 0.5)


async def test_two_releases_end_with_one_release(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        entered, go = _paused(monkeypatch, archive_hold, "_storage_check")
        past = _second_past_the_job_lock(monkeypatch)

        def _release_once():
            return client.post(
                _release(job_id),
                json={"confirm_title": _TITLE},
                headers=admin_auth_header,
            )

        first = asyncio.ensure_future(_release_once())
        await entered.wait()
        second = asyncio.ensure_future(_release_once())
        await _let_the_second_reach_the_lock(past)
        go.set()
        responses = await asyncio.gather(first, second)

        assert [r.status_code for r in responses] == [200, 200]
        assert [r.json()["already"] for r in responses] == [False, True]
        assert len(await _audit(job_id, "job.archive_release")) == 1
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_retry_after_a_release_it_waited_on_finds_the_job_released(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        entered, go = _paused(monkeypatch, archive_hold, "_storage_check")
        past = _second_past_the_job_lock(monkeypatch)

        release = asyncio.ensure_future(
            client.post(
                _release(job_id),
                json={"confirm_title": _TITLE},
                headers=admin_auth_header,
            )
        )
        await entered.wait()
        retry = asyncio.ensure_future(
            client.post(_retry(job_id), headers=admin_auth_header)
        )
        await _let_the_second_reach_the_lock(past)
        go.set()
        released, retried = await asyncio.gather(release, retry)

        assert (released.json()["state"], released.json()["already"]) == (
            "released",
            False,
        )
        assert (retried.json()["state"], retried.json()["already"]) == (
            "released",
            True,
        )
        assert await _audit(job_id, "job.archive_retry") == []
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_release_waiting_on_a_retry_never_releases_what_the_retry_owes(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    """A release queued behind a retry is refused while the archive is owed, and finds nothing held once it is made."""
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        upload = _stage(staging, job_id)
        entered, go = _paused(monkeypatch, publish_followups, "_review_reason")
        owing, archive = _paused(
            monkeypatch, publish_followups, "run_publish_followups"
        )
        past = _second_past_the_job_lock(monkeypatch)

        def _release_once():
            return client.post(
                _release(job_id),
                json={"confirm_title": _TITLE},
                headers=admin_auth_header,
            )

        retry = asyncio.ensure_future(
            client.post(_retry(job_id), headers=admin_auth_header)
        )
        await entered.wait()
        release = asyncio.ensure_future(_release_once())
        await _let_the_second_reach_the_lock(past)
        go.set()
        await owing.wait()
        released = await release

        body = released.json()
        assert released.status_code == 409, released.text
        # A loaded runner can hold the retry's transaction past the 2 s lock budget.
        code = body.get("code") or body["detail"]["code"]
        assert code in ("archive_owed", "catalog_lock_conflict"), released.text
        archive.set()
        retried = await retry
        assert retried.json()["state"] == "archived", retried.text

        again = await _release_once()
        assert again.status_code == 200, again.text
        assert (again.json()["state"], again.json()["already"]) == ("not_held", True)
        assert ARCHIVE_RELEASED_METADATA_KEY not in await _stored_metadata(job_id)
        assert await _audit(job_id, "job.archive_release") == []
        key = f"originals/{dataset_id}/{upload.name}"
        assert await raster_storage.get(key) == b"original"
    finally:
        await _drop(test_db_session, job_id, record_id)


# --- What the sweeps do after a release -------------------------------------


async def test_the_owed_delete_takes_a_released_presigned_upload_on_its_next_pass(
    client, admin_auth_header, test_db_session, raster_storage, followups
) -> None:
    """A job naming no upload keeps the client's object until its release."""
    job_id, dataset_id, record_id = await _owed_job(
        test_db_session, task="ingest_file", reaps_staged_upload=True
    )
    try:
        client_key, _ = await _owe_archive_of_a_presigned_upload(
            job_id, dataset_id, None, raster_storage
        )
        await run_publish_followups(job_id)
        await _make_due(job_id)
        await run_publish_followups(job_id)
        assert (await _stored_metadata(job_id))[ARCHIVE_REVIEW_METADATA_KEY] == (
            "original_missing"
        )
        assert await raster_storage.exists(client_key)

        response = await _release_readable(client, admin_auth_header, job_id)
        assert response.status_code == 200, response.text
        assert response.json()["upload_readable"] is True
        assert await raster_storage.exists(client_key), "the request deletes nothing"

        await _make_due(job_id)
        await run_publish_followups(job_id)

        assert not await raster_storage.exists(client_key)
        assert PUBLISH_FOLLOWUPS_FIELD not in await _stored_metadata(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_the_local_staging_sweep_takes_a_released_upload_on_its_next_pass(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    tmp_path,
) -> None:
    job_id, _, record_id = await _flagged_job(
        test_db_session, archive_review="archive_unknown"
    )
    try:
        await _place("no-attempt", staging, tmp_path, raster_storage, job_id)
        upload = staging / f"{job_id}_roads.gpkg"
        later = datetime.now(timezone.utc) + timedelta(days=2)

        async with db_module.async_session() as session:
            await reconcile_orphaned_local_uploads(session, now=later)
        assert upload.exists(), "a held upload stays"

        response = await _release_readable(client, admin_auth_header, job_id)
        assert response.status_code == 200, response.text
        assert upload.exists(), "the request deletes nothing"

        async with db_module.async_session() as session:
            await reconcile_orphaned_local_uploads(session, now=later)
        assert not upload.exists()
    finally:
        await _drop(test_db_session, job_id, record_id)


# --- Guards ----------------------------------------------------------------


@contextlib.contextmanager
def _unreadable(directory: Path):
    """``directory`` with no permissions, so a stat inside it fails rather than finds nothing."""
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    directory.chmod(0)
    try:
        yield
    finally:
        directory.chmod(0o755)


async def test_an_unreadable_staging_directory_is_not_a_missing_upload(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    """Retry and release answer 503, and the sweep marks no review."""
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    legacy_id, _, legacy_record = await _flagged_job(test_db_session)
    try:
        upload = _stage(staging, job_id)
        await _set_path(legacy_id, str(_stage(staging, legacy_id)))
        before = await _stored_metadata(job_id)

        with _unreadable(staging):
            release = await client.post(
                _release(job_id),
                json={"confirm_title": _TITLE},
                headers=admin_auth_header,
            )
            retry = await client.post(_retry(job_id), headers=admin_auth_header)
            await publish_followups._owe_unowed_archives(1000)

        assert (release.status_code, retry.status_code) == (503, 503)
        assert release.json()["detail"]["code"] == "archive_storage_unavailable"
        assert await _stored_metadata(job_id) == before
        assert upload.exists()
        legacy = await _stored_metadata(legacy_id)
        assert ARCHIVE_REVIEW_METADATA_KEY not in legacy
        assert PUBLISH_FOLLOWUPS_FIELD not in legacy
    finally:
        await _drop(test_db_session, job_id, record_id)
        await _drop(test_db_session, legacy_id, legacy_record)


async def test_a_truncated_archive_is_not_taken_for_a_whole_one(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    """An archive shorter than the upload leaves the upload for a retry to archive."""
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        upload = _stage(staging, job_id)
        await raster_storage.put(f"originals/{dataset_id}/{upload.name}", b"orig")

        response = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "original_readable"
        assert await _held(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


@pytest.mark.parametrize("action", ["retry", "release"])
async def test_an_audit_that_cannot_be_written_undoes_the_action(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
    action,
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        if action == "retry":
            _stage(staging, job_id)
        before = await _stored_metadata(job_id)

        async def _refused(*args, **kwargs):
            raise RuntimeError("the audit table refused the row")

        monkeypatch.setattr("app.modules.audit.service.audit_emit_required", _refused)
        with contextlib.suppress(RuntimeError):
            if action == "retry":
                await client.post(_retry(job_id), headers=admin_auth_header)
            else:
                await client.post(
                    _release(job_id),
                    json={"confirm_title": _TITLE},
                    headers=admin_auth_header,
                )

        assert await _stored_metadata(job_id) == before
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_an_admin_demoted_while_a_retry_reads_storage_owes_nothing(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    """The caller is judged again once the catalog rows are held."""
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        _stage(staging, job_id)
        before = await _stored_metadata(job_id)
        real_reason = publish_followups._review_reason

        async def _demoted_meanwhile(row, key):
            demoted = await client.patch(
                f"/admin/users/{user_id}",
                json={"role": "viewer"},
                headers=admin_auth_header,
            )
            assert demoted.status_code == 200, demoted.text
            return await real_reason(row, key)

        monkeypatch.setattr(publish_followups, "_review_reason", _demoted_meanwhile)
        response = await client.post(_retry(job_id), headers=headers)

        assert response.status_code in (401, 403), response.text
        assert await _stored_metadata(job_id) == before
        assert await _audit(job_id, "job.archive_retry") == []
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_job_that_never_completed_has_nothing_to_retry_or_release(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        async with db_module.async_session() as session:
            await session.execute(
                update(IngestJob).where(IngestJob.id == job_id).values(status="failed")
            )
            await session.commit()

        retry = await client.post(_retry(job_id), headers=admin_auth_header)
        release = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        for response in (retry, release):
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["code"] == "job_not_published"
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_job_that_holds_nothing_answers_not_held(
    client, admin_auth_header, test_db_session, raster_storage, followups, staging
) -> None:
    job_id, _, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        async with db_module.async_session() as session:
            await session.execute(
                update(IngestJob).where(IngestJob.id == job_id).values(user_metadata={})
            )
            await session.commit()

        retry = await client.post(_retry(job_id), headers=admin_auth_header)
        release = await client.post(
            _release(job_id), json={"confirm_title": _TITLE}, headers=admin_auth_header
        )

        for response in (retry, release):
            assert response.status_code == 200, response.text
            assert (response.json()["state"], response.json()["already"]) == (
                "not_held",
                True,
            )
    finally:
        await _drop(test_db_session, job_id, record_id)


@pytest.mark.parametrize("gone", ["dataset", "job"])
async def test_a_retry_whose_job_or_dataset_goes_while_it_runs_answers_not_found(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
    gone,
) -> None:
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        _stage(staging, job_id)

        async def _gone_meanwhile(job_uuid, **kwargs):
            if gone == "dataset":
                await _delete_as_the_api_does(dataset_id, record_id, raster_storage)
            else:
                async with db_module.async_session() as session:
                    await _drop(session, job_id, record_id)
            return False

        monkeypatch.setattr(publish_followups, "run_publish_followups", _gone_meanwhile)
        response = await client.post(_retry(job_id), headers=admin_auth_header)

        assert response.status_code == 404, response.text
    finally:
        await _drop(test_db_session, job_id, record_id)


# --- An owed archive whose upload is gone -------------------------------------


async def _owed_after_a_failed_retry(
    client, admin_auth_header, session, staging, storage, monkeypatch
):
    """A job whose retried archive failed to write, so it is owed: (job, dataset, record, upload)."""
    job_id, dataset_id, record_id = await _flagged_with_reason(
        session, staging, storage, "original_missing"
    )
    upload = _stage(staging, job_id)
    real_put = storage.put

    async def _refused(key, data):
        raise OSError("the store refused the write")

    monkeypatch.setattr(storage, "put", _refused)
    response = await client.post(_retry(job_id), headers=admin_auth_header)
    assert response.json()["state"] == "owed", response.text
    monkeypatch.setattr(storage, "put", real_put)
    return job_id, dataset_id, record_id, upload


async def _pass(job_id) -> dict:
    await _make_due(job_id)
    await run_publish_followups(job_id)
    return await _stored_metadata(job_id)


async def test_an_owed_archive_whose_upload_is_missing_stays_owed_until_it_is_back(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
) -> None:
    """A missing upload has a day to come back, however many attempts that takes; the archive is made once it does."""
    job_id, dataset_id, record_id, upload = await _owed_after_a_failed_retry(
        client, admin_auth_header, test_db_session, staging, raster_storage, monkeypatch
    )
    try:
        upload.unlink()
        for _ in range(4):
            metadata = await _pass(job_id)
            assert ARCHIVE_REVIEW_METADATA_KEY not in metadata
            assert metadata[PUBLISH_FOLLOWUPS_FIELD]["archive_key"]

        _stage(staging, job_id)
        await _pass(job_id)

        key = f"originals/{dataset_id}/{upload.name}"
        assert await raster_storage.get(key) == b"original"
        assert not await _held(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


@pytest.mark.parametrize("discard", ["deleted", "refused"])
async def test_an_upload_changed_while_it_is_archived_is_archived_again(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
    discard,
) -> None:
    """A copy read while the upload was being written is replaced, even one of the same size whose delete fails."""
    job_id, dataset_id, record_id = await _flagged_with_reason(
        test_db_session, staging, raster_storage, "original_missing"
    )
    try:
        upload = _stage(staging, job_id)
        key = f"originals/{dataset_id}/{upload.name}"
        real_copy = publish_followups._archive_original_file

        async def _copy_still_landing(*args, **kwargs):
            archived = await real_copy(*args, **kwargs)
            upload.write_bytes(b"ORIGINAL")
            stamp = upload.stat().st_mtime_ns + 1_000_000_000
            os.utime(upload, ns=(stamp, stamp))
            return archived

        monkeypatch.setattr(
            publish_followups, "_archive_original_file", _copy_still_landing
        )
        real_delete = raster_storage.delete

        async def _refused(*_args, **_kwargs):
            raise OSError("delete refused")

        if discard == "refused":
            monkeypatch.setattr(raster_storage, "delete", _refused)
        response = await client.post(_retry(job_id), headers=admin_auth_header)

        assert response.json()["state"] == "owed", response.text
        assert "changed" in (await _stored_metadata(job_id))["archive_error"]
        assert await raster_storage.exists(key) is (discard == "refused")

        monkeypatch.setattr(publish_followups, "_archive_original_file", real_copy)
        monkeypatch.setattr(raster_storage, "delete", real_delete)
        await _pass(job_id)
        assert await raster_storage.get(key) == b"ORIGINAL"
        assert not await _held(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


async def _name_no_writer(job_id) -> None:
    """Leave the owed archive as a fresh owe has it, naming no writer."""
    async with db_module.async_session() as session:
        await session.execute(
            text(
                "UPDATE catalog.ingest_jobs SET user_metadata = user_metadata "
                "#- CAST(:path AS text[]) WHERE id = :id"
            ),
            {"path": [PUBLISH_FOLLOWUPS_FIELD, "archive_writer"], "id": job_id},
        )
        await session.commit()


@pytest.mark.parametrize(
    ("first", "landed", "kept"),
    [
        ("changed", b"ORIGINAL", False),
        ("changed", b"ORIGINAL, final", True),
        ("stable", b"ORIGINAL", False),
        ("unnamed", b"ORIGINAL", False),
    ],
    ids=[
        "changed-first-same-size",
        "changed-first-new-size",
        "stable-first",
        "stable-took-it-before-any-copy-was-named",
    ],
)
async def test_two_runners_of_one_archive_never_lose_it_between_them(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    monkeypatch,
    first,
    landed,
    kept,
) -> None:
    """A runner that saw the upload change deletes only its own copy, and a runner confirms only the copy it checked."""
    job_id, dataset_id, record_id, upload = await _owed_after_a_failed_retry(
        client, admin_auth_header, test_db_session, staging, raster_storage, monkeypatch
    )
    try:
        key = f"originals/{dataset_id}/{upload.name}"
        real_copy = publish_followups._archive_original_file
        armed = []

        async def _copy(*args, **kwargs):
            archived = await real_copy(*args, **kwargs)
            if armed:
                armed.clear()
                upload.write_bytes(landed)
                stamp = upload.stat().st_mtime_ns + 1_000_000_000
                os.utime(upload, ns=(stamp, stamp))
            return archived

        monkeypatch.setattr(publish_followups, "_archive_original_file", _copy)
        cleaning, clean = _paused(monkeypatch, publish_followups, "_delete_own_copy")
        confirming, confirm = _paused(
            monkeypatch, publish_followups, "_confirm_archive"
        )
        await _make_due(job_id)

        if first == "changed":
            armed.append(True)
            changed = asyncio.ensure_future(run_publish_followups(job_id))
            await cleaning.wait()
            stable = asyncio.ensure_future(run_publish_followups(job_id))
            await confirming.wait()
            clean.set()
            await changed
        elif first == "unnamed":
            await _name_no_writer(job_id)
            taking, take = _paused(monkeypatch, publish_followups, "_archive_upload")
            stable = asyncio.ensure_future(run_publish_followups(job_id))
            await taking.wait()
            armed.append(True)
            changed = asyncio.ensure_future(run_publish_followups(job_id))
            await cleaning.wait()
            take.set()
            await confirming.wait()
            clean.set()
            await changed
        else:
            stable = asyncio.ensure_future(run_publish_followups(job_id))
            await confirming.wait()
            # A new size, so the second runner copies rather than trusting the first's.
            upload.write_bytes(b"ORIGINAL, final")
            armed.append(True)
            clean.set()
            await run_publish_followups(job_id)
        confirm.set()
        await stable

        # Only a copy another runner wrote after the change stands; any other is written again.
        assert await _held(job_id) is not kept
        await _pass(job_id)
        assert await raster_storage.get(key) == landed
        assert not await _held(job_id)
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_release_token_names_the_files_as_they_were_shown(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    tmp_path,
) -> None:
    """A file changed since the 409, or no token at all, gets the current files again."""
    job_id, _, record_id = await _flagged_job(
        test_db_session, archive_review="archive_unknown"
    )
    try:
        await _place("unprefixed", staging, tmp_path, raster_storage, job_id)
        shown = await _readable(client, admin_auth_header, job_id)
        upload = staging / "survey_roads.gpkg"
        upload.write_bytes(b"ORIGINAL")
        stamp = upload.stat().st_mtime_ns + 1_000_000_000
        os.utime(upload, ns=(stamp, stamp))
        before = await _stored_metadata(job_id)

        stale = await client.post(
            _release(job_id),
            json={"confirm_title": _TITLE, "readable_upload_token": shown["token"]},
            headers=admin_auth_header,
        )

        assert stale.status_code == 409, stale.text
        current = stale.json()["detail"]
        assert current["code"] == "upload_readable"
        assert current["token"] != shown["token"]
        assert await _stored_metadata(job_id) == before
        accepted = await client.post(
            _release(job_id),
            json={"confirm_title": _TITLE, "readable_upload_token": current["token"]},
            headers=admin_auth_header,
        )
        assert accepted.status_code == 200, accepted.text
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_a_release_lists_every_copy_storage_can_read(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    tmp_path,
) -> None:
    """The frozen copy and the client's presigned object are both shown."""
    job_id, _, record_id = await _flagged_job(
        test_db_session, archive_review="archive_unknown"
    )
    try:
        await _place("staging-key", staging, tmp_path, raster_storage, job_id)
        client_key = f"staging/{job_id}/client/roads.gpkg"
        await raster_storage.put(client_key, b"original")
        async with db_module.async_session() as session:
            job = await session.get(IngestJob, job_id)
            job.user_metadata = {**job.user_metadata, "s3_key": client_key}
            await session.commit()

        detail = await _readable(client, admin_auth_header, job_id)

        locations = sorted(c["location"] for c in detail["locations"])
        assert [loc.rsplit(f"{job_id}/", 1)[-1] for loc in locations] == [
            "client/roads.gpkg",
            "frozen/roads.gpkg",
        ]
        assert all(c["deleted_by_cleanup"] for c in detail["locations"])
    finally:
        await _drop(test_db_session, job_id, record_id)


async def test_the_job_list_finds_the_jobs_whose_archive_is_held(
    client, admin_auth_header, test_db_session
) -> None:
    held, _, held_record = await _flagged_job(
        test_db_session,
        archive_review="archive_unknown",
        file_path="staging/roads.gpkg",
    )
    owed, _, owed_record = await _flagged_job(
        test_db_session, file_path="staging/owed.gpkg"
    )
    released, _, released_record = await _flagged_job(
        test_db_session,
        failed=False,
        file_path="staging/released.gpkg",
        archive_released={"reason": "archive_unknown"},
    )
    try:
        listed = await client.get(
            "/admin/jobs/",
            params={"status": "archive_held", "limit": 200},
            headers=admin_auth_header,
        )
        assert listed.status_code == 200, listed.text
        ids = {job["id"] for job in listed.json()["jobs"]}
        assert str(held) in ids
        row = next(j for j in listed.json()["jobs"] if j["id"] == str(held))
        assert row["archive_upload_path"] == "staging/roads.gpkg"
        everything = await client.get(
            "/admin/jobs/", params={"limit": 200}, headers=admin_auth_header
        )
        paths = {
            job["id"]: job["archive_upload_path"] for job in everything.json()["jobs"]
        }
        assert paths[str(owed)] is None
        assert paths[str(released)] is None
        assert not {str(owed), str(released)} & ids
    finally:
        await _drop(test_db_session, held, held_record)
        await _drop(test_db_session, owed, owed_record)
        await _drop(test_db_session, released, released_record)
