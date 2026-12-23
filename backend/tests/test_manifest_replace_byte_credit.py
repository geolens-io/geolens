"""A manifest replacement is charged net of the bytes it supersedes, as the re-upload door is."""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, update

from app.core.config import settings
from app.modules.auth.models import Role, User, UserRole
from app.modules.catalog.datasets.domain.models import Record
from app.modules.quota.schemas import UserQuotaUsage
from app.platform.jobs.models import IngestJob
from app.processing.ingest import manifest_service
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import MANIFEST_KEY_NOT_OWNED
from tests.test_manifest_raster_replace import (
    _admin,
    _apply,
    _cleanup,
    _delete_job,
    _entry,
    _http_request,
    _jobs_for_key,
    _pending_upload,
    _published,
    _request,
    _resurveyed,
)
from tests.test_manifest_upload_source import _manifest, _row
from tests.test_raster_replace_1221 import (
    _drop_owner,
    _make_live_raster,
    _make_owner,
    _purge,
    _set_counted_data_bytes as _counted,
)
from tests.test_raster_replace_1221 import raster_storage as raster_storage

pytestmark = pytest.mark.anyio

_CAP = 1_000_000


@contextmanager
def _at_the_cap(*, free=0):
    """Leave only the specified number of bytes available without credit."""
    usage = UserQuotaUsage(
        bytes_used=_CAP - free, dataset_count=0, storage_cap=_CAP, count_cap=0
    )
    with patch(
        "app.modules.quota.service.get_user_quota_usage",
        new=AsyncMock(return_value=usage),
    ):
        yield


async def _source(session, published, user: User, version: str) -> str:
    """The entry's source: a staged path in version 1, the caller's upload in 2."""
    if version == "1":
        return published.uri
    return f"upload:{await _pending_upload(session, user.id, published.staged)}"


async def _drop_upload(session, source: str) -> None:
    if source.startswith("upload:"):
        await _delete_job(session, uuid.UUID(source.removeprefix("upload:")))


@pytest.fixture
async def published_raster(client, test_db_session, raster_storage):
    owner = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, owner)
    await _counted(
        test_db_session, published.dataset_id, published.staged.stat().st_size
    )
    try:
        yield published
    finally:
        await _cleanup(test_db_session, published)


def _use_presigned(monkeypatch, storage):
    monkeypatch.setattr(settings, "storage_provider", "s3")
    monkeypatch.setattr("app.processing.ingest.router.get_storage", lambda: storage)
    monkeypatch.setattr(
        storage, "generate_presigned_put_url", lambda *args: "https://s3.invalid/put"
    )
    return storage


async def _upload(client, headers, published, *, storage=None, key=None):
    content = published.staged.read_bytes()
    params = {"manifest_dataset_key": key} if key is not None else {}
    if storage is None:
        return await client.post(
            "/ingest/upload",
            headers=headers,
            params=params,
            files={"file": ("dem.tif", content, "image/tiff")},
        )
    response = await client.post(
        "/ingest/upload/presigned",
        headers=headers,
        params=params,
        json={
            "filename": "dem.tif",
            "file_size": len(content),
            "content_type": "image/tiff",
        },
    )
    if response.status_code == 201:
        await storage.put(response.json()["s3_key"], content)
    return response


async def _credited_upload(client, headers, published, storage=None):
    with _at_the_cap():
        response = await _upload(
            client, headers, published, storage=storage, key=published.key
        )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["job_id"])


async def _complete(client, headers, job_id):
    return await client.post(
        f"/ingest/upload/presigned/{job_id}/complete", headers=headers, json={}
    )


async def _apply_upload(session, published, job_id, *, key=None, dry_run=False):
    entry = _entry(key or published.key, f"upload:{job_id}", _resurveyed(published))
    return await _apply(
        session, _request(entry, version="2", dry_run=dry_run), await _admin(session)
    )


@pytest.mark.parametrize("presigned", [False, True])
async def test_upload_and_apply_replace_at_the_cap(
    client,
    admin_auth_header,
    test_db_session,
    published_raster,
    raster_storage,
    monkeypatch,
    presigned,
):
    storage = _use_presigned(monkeypatch, raster_storage) if presigned else None
    with _at_the_cap():
        for key in (None, f"new-{published_raster.key}"):
            refused = await _upload(
                client, admin_auth_header, published_raster, storage=storage, key=key
            )
            assert refused.status_code == 413
        job_id = await _credited_upload(
            client, admin_auth_header, published_raster, storage
        )
        if presigned:
            completed = await _complete(client, admin_auth_header, job_id)
            assert completed.status_code == 200, completed.text
        preview, defer = await _apply_upload(
            test_db_session, published_raster, job_id, dry_run=True
        )
        assert preview.action == "update", preview
        defer.assert_not_awaited()
        result, defer = await _apply_upload(test_db_session, published_raster, job_id)
        assert (result.action, result.dataset_id, result.job_id) == (
            "update",
            published_raster.dataset_id,
            job_id,
        ), result
        defer.assert_awaited_once()


@pytest.mark.parametrize("presigned", [False, True])
async def test_credited_upload_rechecks_bytes_before_accepting_the_file(
    client,
    admin_auth_header,
    test_db_session,
    published_raster,
    raster_storage,
    monkeypatch,
    presigned,
):
    storage = _use_presigned(monkeypatch, raster_storage) if presigned else None
    job_id = await _credited_upload(
        client, admin_auth_header, published_raster, storage
    )
    try:
        size = published_raster.staged.stat().st_size
        await _counted(test_db_session, published_raster.dataset_id, size - 1)
        with _at_the_cap():
            if presigned:
                complete = await _complete(client, admin_auth_header, job_id)
                assert complete.status_code == 413
            else:
                for dry_run in (True, False):
                    result, defer = await _apply_upload(
                        test_db_session, published_raster, job_id, dry_run=dry_run
                    )
                    assert result.action == "error", result
                    assert "Storage quota exceeded" in result.message
                    defer.assert_not_awaited()
        job = await test_db_session.get(IngestJob, job_id, populate_existing=True)
        assert job.status == "pending" and job.dataset_id is None
    finally:
        await _delete_job(test_db_session, job_id)


async def test_presigned_credit_requires_the_owner_even_for_an_admin(
    client,
    admin_auth_header,
    test_db_session,
    published_raster,
    raster_storage,
    monkeypatch,
):
    storage = _use_presigned(monkeypatch, raster_storage)
    job_id = await _credited_upload(
        client, admin_auth_header, published_raster, storage
    )
    other_id = await _make_owner(test_db_session)
    try:
        await test_db_session.execute(
            update(Record)
            .where(Record.id == published_raster.record_id)
            .values(created_by=other_id)
        )
        await test_db_session.commit()
        with _at_the_cap():
            refused = await _upload(
                client, admin_auth_header, published_raster, key=published_raster.key
            )
            assert refused.status_code == 413
        complete = await _complete(client, admin_auth_header, job_id)
        assert complete.status_code == 409
        job = await test_db_session.get(IngestJob, job_id)
        assert not await storage.exists(job.user_metadata["s3_key"])
    finally:
        await _delete_job(test_db_session, job_id)
        await _drop_owner(test_db_session, other_id)


async def test_credited_upload_is_bound_but_can_be_cancelled(
    client, admin_auth_header, test_db_session, published_raster, raster_storage
):
    job_id = await _credited_upload(client, admin_auth_header, published_raster)
    for path, body in (
        ("commit", {"title": "New"}),
        ("commit-fan-out", {"layers": [{"layer_name": "elevation"}]}),
    ):
        response = await client.post(
            f"/ingest/{path}/{job_id}", headers=admin_auth_header, json=body
        )
        assert response.status_code == 400
    other = await _published(
        test_db_session, raster_storage, await _admin(test_db_session)
    )
    try:
        # First another key for the same dataset, then this key on another dataset.
        for key, target in (
            (other.key, published_raster.dataset_id),
            (published_raster.key, other.dataset_id),
        ):
            await test_db_session.execute(
                update(IngestJob)
                .where(IngestJob.user_metadata["manifest_key"].astext == key)
                .values(dataset_id=target)
            )
            await test_db_session.commit()
            for dry_run in (True, False):
                result, defer = await _apply_upload(
                    test_db_session, published_raster, job_id, key=key, dry_run=dry_run
                )
                assert result.action == "error", result
                defer.assert_not_awaited()
        cancelled = await client.post(
            f"/jobs/{job_id}/cancel-upload", headers=admin_auth_header
        )
        assert cancelled.status_code == 200, cancelled.text
    finally:
        await _cleanup(test_db_session, other)
        await _delete_job(test_db_session, job_id)


async def test_failed_credited_upload_cannot_retry_as_a_create(
    client, admin_auth_header, test_db_session, published_raster
):
    job_id = await _credited_upload(client, admin_auth_header, published_raster)
    try:
        await test_db_session.execute(
            update(IngestJob).where(IngestJob.id == job_id).values(status="failed")
        )
        await test_db_session.commit()
        status = await client.get(f"/jobs/{job_id}", headers=admin_auth_header)
        assert status.status_code == 200
        assert status.json()["can_retry"] is False
        assert status.json()["retry_reason"] is None
        with patch(
            "app.platform.jobs.router.queue_ingest_job", new=AsyncMock()
        ) as queue:
            retry = await client.post(
                f"/jobs/{job_id}/retry", headers=admin_auth_header
            )
        assert retry.status_code == 400
        queue.assert_not_awaited()
    finally:
        await _delete_job(test_db_session, job_id)


@pytest.mark.parametrize("presigned", [False, True])
async def test_an_upload_finished_after_the_same_replacement_queues_at_capacity(
    client,
    admin_auth_header,
    test_db_session,
    published_raster,
    raster_storage,
    monkeypatch,
    presigned,
):
    storage = _use_presigned(monkeypatch, raster_storage) if presigned else None
    first = await _credited_upload(client, admin_auth_header, published_raster, storage)
    again = None
    try:
        with _at_the_cap():
            if presigned:
                again = await _credited_upload(
                    client, admin_auth_header, published_raster, storage
                )
                completed = await _complete(client, admin_auth_header, first)
                assert completed.status_code == 200, completed.text
            queued, defer = await _apply_upload(
                test_db_session, published_raster, first
            )
            assert queued.action == "update", queued
            assert "unused_upload_id" not in queued.model_dump()
            defer.assert_awaited_once()

            ordinary = await _upload(
                client, admin_auth_header, published_raster, storage=storage
            )
            assert ordinary.status_code == 413
            if presigned:
                completed = await _complete(client, admin_auth_header, again)
                assert completed.status_code == 200, completed.text
            else:
                again = await _credited_upload(
                    client, admin_auth_header, published_raster
                )
            spare = await _row(test_db_session, again)
            untouched = (spare.attempt_id, dict(spare.user_metadata))
            result, defer = await _apply_upload(
                test_db_session, published_raster, again
            )
            assert (result.action, result.job_id, result.dataset_id) == (
                "skip",
                first,
                published_raster.dataset_id,
            ), result
            assert result.job_pending is True
            assert result.model_dump(mode="json")["unused_upload_id"] == str(again)
            defer.assert_not_awaited()
            spare = await _row(test_db_session, again)
            assert (spare.status, spare.dataset_id) == ("pending", None)
            assert (spare.attempt_id, spare.user_metadata) == untouched

            cancelled = await client.post(
                f"/jobs/{result.unused_upload_id}/cancel-upload",
                headers=admin_auth_header,
            )
            assert cancelled.status_code == 200, cancelled.text
            assert (await _row(test_db_session, again)).status == "cancelled"
            replay, defer = await _apply_upload(
                test_db_session, published_raster, first
            )
            assert (replay.action, replay.job_id, replay.job_pending) == (
                "skip",
                first,
                True,
            )
            assert "unused_upload_id" not in replay.model_dump()
            defer.assert_not_awaited()
    finally:
        if again is not None:
            await _delete_job(test_db_session, again)


async def test_an_identical_credited_upload_skips_only_its_owners_active_replacement(
    client, admin_auth_header, test_db_session, published_raster, raster_storage
):
    session = test_db_session
    first = await _credited_upload(client, admin_auth_header, published_raster)
    again = await _credited_upload(client, admin_auth_header, published_raster)
    other = await _published(session, raster_storage, await _admin(session))
    other_owner = await _make_owner(session)
    try:
        before = await _row(session, again)
        untouched = (before.attempt_id, dict(before.user_metadata))
        queued, defer = await _apply_upload(session, published_raster, first)
        assert queued.action == "update", queued
        defer.assert_awaited_once()
        for dry_run in (True, False):
            result, defer = await _apply_upload(
                session, published_raster, again, dry_run=dry_run
            )
            assert (result.action, result.job_id, result.dataset_id) == (
                "skip",
                first,
                published_raster.dataset_id,
            ), result
            defer.assert_not_awaited()
        changed = _entry(
            published_raster.key,
            f"upload:{again}",
            _resurveyed(published_raster),
            title="Revised elevation",
        )
        conflict, defer = await _apply(
            session, _request(changed, version="2"), await _admin(session)
        )
        assert conflict.action == "error"
        assert conflict.unused_upload_id is None
        defer.assert_not_awaited()
        await session.execute(
            update(IngestJob)
            .where(IngestJob.id == first)
            .values(dataset_id=other.dataset_id)
        )
        await session.commit()
        rebound, defer = await _apply_upload(session, published_raster, again)
        assert rebound.action == "error" and rebound.job_id is None
        assert rebound.unused_upload_id is None
        defer.assert_not_awaited()
        await session.execute(
            update(IngestJob)
            .where(IngestJob.id == first)
            .values(dataset_id=published_raster.dataset_id)
        )
        await session.execute(
            update(Record)
            .where(Record.id == published_raster.record_id)
            .values(created_by=other_owner)
        )
        await session.commit()
        transferred, defer = await _apply_upload(session, published_raster, again)
        assert (transferred.action, transferred.message) == (
            "error",
            MANIFEST_KEY_NOT_OWNED,
        )
        assert transferred.unused_upload_id is None
        defer.assert_not_awaited()
        with _at_the_cap():
            refused = await _upload(
                client, admin_auth_header, published_raster, key=published_raster.key
            )
            assert refused.status_code == 413
        job = await _row(session, again)
        assert (job.status, job.dataset_id) == ("pending", None)
        assert (job.attempt_id, job.user_metadata) == untouched
    finally:
        await _delete_job(session, again)
        await _cleanup(session, other)
        await _drop_owner(session, other_owner)


@pytest.mark.parametrize("action", ["create", "update"])
async def test_failed_preview_commit_leaves_quota_for_the_next_entry(
    client, admin_auth_header, test_db_session, published_raster, raster_storage, action
):
    session = test_db_session
    owner = await _admin(session)
    other = await _published(session, raster_storage, owner)
    free = published_raster.staged.stat().st_size if action == "create" else 10
    usage = AsyncMock(
        return_value=UserQuotaUsage(
            bytes_used=_CAP - free, storage_cap=_CAP, dataset_count=0, count_cap=1
        )
    )
    commit = session.commit
    failed = False

    async def fail_first_preview_commit():
        nonlocal failed
        # Upload verification may release a connection before admission.
        if usage.await_count and not failed:
            failed = True
            raise RuntimeError("Preview commit failed")
        await commit()

    entries, uploads = [], []
    try:
        for published in (published_raster, other):
            if action == "create":
                job_id = await _pending_upload(session, owner.id, published.staged)
                key = f"new-{published.key}"
            else:
                size = published.staged.stat().st_size
                await _counted(session, published.dataset_id, size)
                job_id = await _credited_upload(client, admin_auth_header, published)
                key = published.key
                await _counted(session, published.dataset_id, size - 6)
            uploads.append(job_id)
            entries.append(_entry(key, f"upload:{job_id}", _resurveyed(published)))
        if action == "create":
            entries.append(
                _entry(
                    f"third-{published_raster.key}",
                    published_raster.uri,
                    _resurveyed(published_raster),
                )
            )
        request = ManifestApplyRequest.model_validate(_manifest(*entries, dry_run=True))
        with (
            patch("app.modules.quota.service.get_user_quota_usage", new=usage),
            patch.object(session, "commit", new=fail_first_preview_commit),
        ):
            response = await manifest_service.apply_manifest(
                session, request, owner, _http_request()
            )
        first, second = response.results[:2]
        assert (first.action, first.message) == ("error", "Preview commit failed")
        assert second.action == action, second
        if action == "create":
            assert response.results[2].action == "error"
            assert "Dataset quota exceeded" in response.results[2].message
        for job_id in uploads:
            job = await _row(session, job_id)
            assert (job.status, job.dataset_id) == ("pending", None)
    finally:
        for job_id in uploads:
            await _delete_job(session, job_id)
        await _cleanup(session, other)


@pytest.mark.parametrize("credited", [False, True])
@pytest.mark.parametrize("create_first", [True, False])
@pytest.mark.parametrize("growth", [5, 6])
async def test_preview_and_apply_share_the_budget_for_uploads_and_replacement_growth(
    client,
    admin_auth_header,
    test_db_session,
    published_raster,
    create_first,
    growth,
    credited,
):
    session = test_db_session
    published = published_raster
    size = published.staged.stat().st_size
    checksum = _resurveyed(published)
    owner = await _admin(session)
    create_id = await _pending_upload(session, owner.id, published.staged)
    uploads = [create_id]
    try:
        if credited:
            update_id = await _credited_upload(client, admin_auth_header, published)
        else:
            update_id = await _pending_upload(session, owner.id, published.staged)
        uploads.append(update_id)
        await _counted(session, published.dataset_id, size - growth)
        entries = [
            _entry(f"new-{published.key}", f"upload:{create_id}", checksum),
            _entry(published.key, f"upload:{update_id}", checksum),
        ]
        expected = ["create", "update"]
        if not create_first:
            entries.reverse()
            expected.reverse()
        if growth > 5:
            expected[1] = "error"

        for dry_run in (True, False):
            with (
                _at_the_cap(free=size + 5),
                patch.object(
                    manifest_service, "queue_ingest_job", new=AsyncMock()
                ) as create,
                patch.object(
                    manifest_service, "defer_async_with_tenant", new=AsyncMock()
                ) as update,
            ):
                response = await client.post(
                    "/ingest/manifest/apply",
                    json=_manifest(*entries, dry_run=dry_run),
                    headers=admin_auth_header,
                )
            assert response.status_code == 200, response.text
            results = response.json()["results"]
            assert [result["action"] for result in results] == expected, results
            if expected[1] == "error":
                assert "Storage quota exceeded" in results[1]["message"]
            if dry_run:
                create.assert_not_awaited()
                update.assert_not_awaited()
                for job_id in uploads:
                    job = await _row(session, job_id)
                    assert (job.status, job.dataset_id) == ("pending", None)
            else:
                assert create.await_count == expected.count("create")
                assert update.await_count == expected.count("update")
    finally:
        for job_id in uploads:
            await _delete_job(session, job_id)


@pytest.mark.parametrize(
    ("first_growth", "second_growth", "second_action"),
    [(6, 6, "error"), (6, 4, "update"), (-2, 11, "error")],
)
async def test_preview_and_apply_charge_only_positive_replacement_growth(
    client,
    admin_auth_header,
    test_db_session,
    published_raster,
    raster_storage,
    first_growth,
    second_growth,
    second_action,
):
    session = test_db_session
    other = await _published(session, raster_storage, await _admin(session))
    await _counted(session, other.dataset_id, other.staged.stat().st_size)
    entries, uploads = [], []
    try:
        for published, growth in (
            (published_raster, first_growth),
            (other, second_growth),
        ):
            job_id = await _credited_upload(client, admin_auth_header, published)
            uploads.append(job_id)
            entries.append(
                _entry(published.key, f"upload:{job_id}", _resurveyed(published))
            )
            await _counted(
                session, published.dataset_id, published.staged.stat().st_size - growth
            )
        for dry_run in (True, False):
            with (
                _at_the_cap(free=10),
                patch.object(
                    manifest_service, "defer_async_with_tenant", new=AsyncMock()
                ) as defer,
            ):
                response = await client.post(
                    "/ingest/manifest/apply",
                    json=_manifest(*entries, dry_run=dry_run),
                    headers=admin_auth_header,
                )
            assert response.status_code == 200, response.text
            first, second = response.json()["results"]
            assert (first["action"], second["action"]) == ("update", second_action)
            if second_action == "error":
                assert "Storage quota exceeded" in second["message"]
                refused = await _row(session, uploads[1])
                assert (refused.status, refused.dataset_id) == ("pending", None)
            if dry_run:
                defer.assert_not_awaited()
                for job_id in uploads:
                    job = await _row(session, job_id)
                    assert job.status == "pending" and job.dataset_id is None
                    assert "manifest_key" not in job.user_metadata
            else:
                assert defer.await_count == (2 if second_action == "update" else 1)
    finally:
        for job_id in uploads:
            await _delete_job(session, job_id)
        await _cleanup(session, other)


@pytest.mark.parametrize("version", ["1", "2"])
async def test_a_replacement_no_larger_than_the_old_file_is_admitted_at_the_cap(
    test_db_session, raster_storage, version
):
    user = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, user)
    await _counted(
        test_db_session, published.dataset_id, published.staged.stat().st_size
    )
    source = await _source(test_db_session, published, user, version)
    try:
        with _at_the_cap():
            result, defer = await _apply(
                test_db_session,
                _request(
                    _entry(published.key, source, _resurveyed(published)),
                    version=version,
                ),
                user,
            )
        assert (result.action, result.dataset_id) == (
            "update",
            published.dataset_id,
        ), result
        defer.assert_awaited_once()
    finally:
        await _drop_upload(test_db_session, source)
        await _cleanup(test_db_session, published)


@pytest.mark.parametrize("version", ["1", "2"])
async def test_a_replacement_larger_than_the_room_it_frees_is_refused(
    test_db_session, raster_storage, version
):
    user = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, user)
    await _counted(
        test_db_session, published.dataset_id, published.staged.stat().st_size - 1
    )
    source = await _source(test_db_session, published, user, version)
    try:
        before = {job.id for job in await _jobs_for_key(test_db_session, published.key)}
        with _at_the_cap():
            result, defer = await _apply(
                test_db_session,
                _request(
                    _entry(published.key, source, _resurveyed(published)),
                    version=version,
                ),
                user,
            )
        assert result.action == "error", result
        assert "Storage quota exceeded" in result.message
        defer.assert_not_awaited()
        jobs = await _jobs_for_key(test_db_session, published.key)
        # The query has no order, so pick out the new jobs by id.
        assert [job.status for job in jobs if job.id not in before] in ([], ["failed"])
    finally:
        await _drop_upload(test_db_session, source)
        await _cleanup(test_db_session, published)


async def test_a_create_at_the_cap_is_still_refused(test_db_session, raster_storage):
    """The caller's other datasets free nothing for an entry that creates one."""
    user = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, user)
    await _counted(test_db_session, published.dataset_id, _CAP)
    new_key = f"dem-new-{uuid.uuid4().hex[:8]}"
    try:
        with _at_the_cap():
            result, defer = await _apply(
                test_db_session,
                _request(_entry(new_key, published.uri, _resurveyed(published))),
                user,
            )
        assert result.action == "error", result
        assert "Storage quota exceeded" in result.message
        defer.assert_not_awaited()
    finally:
        await _cleanup(test_db_session, published)


async def test_only_the_replaced_dataset_is_credited(test_db_session, raster_storage):
    """A larger neighbour's bytes do not pay for a replacement of a smaller one."""
    user = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, user)
    size = published.staged.stat().st_size
    await _counted(test_db_session, published.dataset_id, size - 1)
    neighbour = await _make_live_raster(
        test_db_session, raster_storage, created_by=user.id
    )
    neighbour_ids = (neighbour.dataset.id, neighbour.dataset.record_id)
    await _counted(test_db_session, neighbour_ids[0], size * 10)
    try:
        with _at_the_cap():
            result, defer = await _apply(
                test_db_session,
                _request(_entry(published.key, published.uri, _resurveyed(published))),
                user,
            )
        assert result.action == "error", result
        assert "Storage quota exceeded" in result.message
        defer.assert_not_awaited()
    finally:
        await _purge(
            test_db_session, dataset_id=neighbour_ids[0], record_id=neighbour_ids[1]
        )
        await _cleanup(test_db_session, published)


@pytest.mark.parametrize("role", ["admin", None])
async def test_another_owners_dataset_earns_the_caller_no_credit(
    test_db_session, raster_storage, role
):
    """A caller at the cap naming someone else's key is refused before any
    quota is weighed, an admin who may write the dataset included, so its
    bytes are never credited to them."""
    owner = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, owner)
    await _counted(test_db_session, published.dataset_id, _CAP)
    suffix = uuid.uuid4().hex[:8]
    other = User(
        username=f"credit_other_{suffix}",
        email=f"credit_other_{suffix}@example.invalid",
        password_hash="x",
    )
    test_db_session.add(other)
    await test_db_session.flush()
    if role is not None:
        role_id = await test_db_session.scalar(select(Role.id).where(Role.name == role))
        test_db_session.add(UserRole(user_id=other.id, role_id=role_id))
    await test_db_session.commit()
    other_id = other.id
    upload_id = await _pending_upload(test_db_session, other_id, published.staged)
    try:
        with (
            _at_the_cap(),
            patch(
                "app.modules.quota.service.check_replacement_quota",
                new=AsyncMock(),
            ) as replacement_quota,
        ):
            result, defer = await _apply(
                test_db_session,
                _request(
                    _entry(
                        published.key, f"upload:{upload_id}", _resurveyed(published)
                    ),
                    version="2",
                ),
                (
                    await test_db_session.execute(
                        select(User)
                        .where(User.id == other_id)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one(),
            )
        assert (result.action, result.message) == ("error", MANIFEST_KEY_NOT_OWNED)
        replacement_quota.assert_not_awaited()
        defer.assert_not_awaited()
    finally:
        await _delete_job(test_db_session, upload_id)
        await _cleanup(test_db_session, published)
        await test_db_session.execute(
            delete(UserRole).where(UserRole.user_id == other_id)
        )
        await test_db_session.execute(delete(User).where(User.id == other_id))
        await test_db_session.commit()


async def test_an_http_replacement_streams_against_the_room_it_frees(
    test_db_session, raster_storage
):
    """The download budget counts the credit, so a same-size HTTPS source is
    not cut off at the cap before admission can weigh it."""
    user = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, user)
    size = published.staged.stat().st_size
    await _counted(test_db_session, published.dataset_id, size)
    budgets: list[int | None] = []

    async def _download(prepared, *, job_id, max_size_bytes, quota_byte_limit=None):
        budgets.append(quota_byte_limit)
        return str(published.staged)

    try:
        with (
            _at_the_cap(),
            patch("app.platform.security.validate_url_for_ssrf", new=AsyncMock()),
            patch(
                "app.processing.ingest.manifest_service._download_http_source",
                new=_download,
            ),
        ):
            result, defer = await _apply(
                test_db_session,
                _request(
                    _entry(
                        published.key,
                        f"https://data.example.test/{published.uri}",
                        _resurveyed(published),
                    )
                ),
                user,
            )
        assert budgets == [size]
        assert result.action == "update", result
        defer.assert_awaited_once()
    finally:
        await _cleanup(test_db_session, published)


@pytest.mark.parametrize("old_minus_new", [1, -1000])
async def test_a_dataset_transferred_while_its_source_stages_earns_no_credit(
    test_db_session, raster_storage, old_minus_new
):
    """Once the caller has lost the dataset, its bytes neither pay for the
    replacement nor appear in the refusal, whether the old credit would
    have refused it (1 byte short) or admitted it."""
    user = await _admin(test_db_session)
    published = await _published(test_db_session, raster_storage, user)
    old_size = published.staged.stat().st_size - old_minus_new
    await _counted(test_db_session, published.dataset_id, old_size)
    suffix = uuid.uuid4().hex[:8]
    new_owner = User(
        username=f"credit_new_owner_{suffix}",
        email=f"credit_new_owner_{suffix}@example.invalid",
        password_hash="x",
    )
    test_db_session.add(new_owner)
    await test_db_session.commit()
    new_owner_id = new_owner.id
    real_stage = manifest_service._stage_source_if_needed

    async def _stage_then_transfer(*args, **kwargs):
        staged = await real_stage(*args, **kwargs)
        await test_db_session.execute(
            update(Record)
            .where(Record.id == published.record_id)
            .values(created_by=new_owner_id)
        )
        await test_db_session.commit()
        return staged

    try:
        with (
            _at_the_cap(),
            patch.object(
                manifest_service, "_stage_source_if_needed", new=_stage_then_transfer
            ),
        ):
            result, defer = await _apply(
                test_db_session,
                _request(_entry(published.key, published.uri, _resurveyed(published))),
                user,
            )
        assert result.action == "error", result
        assert "replacing 0 bytes" in result.message
        assert not re.search(rf"\b{old_size}\b", result.model_dump_json())
        defer.assert_not_awaited()
    finally:
        await _cleanup(test_db_session, published)
        await test_db_session.execute(delete(User).where(User.id == new_owner_id))
        await test_db_session.commit()
