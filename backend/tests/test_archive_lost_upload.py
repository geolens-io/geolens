"""An owed archive whose upload has been gone for a day is marked for review, where an administrator can release it."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import structlog
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from botocore.exceptions import ClientError, EndpointConnectionError
from sqlalchemy import text

import app.core.db as db_module
import app.processing.ingest.publish_followups as publish_followups
from app.core.config import settings
from app.platform.jobs.models import (
    ARCHIVE_OWED_KEY_METADATA_KEY,
    ARCHIVE_RELEASED_METADATA_KEY,
    ARCHIVE_REVIEW_METADATA_KEY,
    IngestJob,
)
from app.platform.storage.azure import AzureBlobStorageProvider
from app.platform.storage.s3 import S3StorageProvider
from app.processing.ingest.publish_followups import (
    PUBLISH_FOLLOWUPS_FIELD,
    _established_archive_key,
    _unarchivable_reason,
    run_owed_publish_followups,
)
from tests.test_archive_flag_repair import (
    _drop,
    _held,
    _owing_archive,
    _review_logs,
    _set_path,
)
from tests.test_archive_flag_repair import staging as staging
from tests.test_archive_hold_actions import (
    _HOLD,
    _TITLE,
    _audit,
    _readable,
    _release,
    _release_readable,
    _retry,
)
from tests.test_publish_followups import _make_due, _stored_metadata
from tests.test_publish_followups import followups as followups
from tests.test_raster_replace_1221 import raster_storage as raster_storage

pytestmark = pytest.mark.anyio


class _Lost:
    """A published job owing the archive, and the staged upload's delete, of an upload that isn't there."""

    def __init__(self, storage, staging: Path, where: str) -> None:
        self.storage, self.staging, self.where = storage, staging, where

    async def owe(self, session, **kwargs) -> _Lost:
        self.job, self.dataset, self.record, self.key = await _owing_archive(
            session, file_path=None, **kwargs
        )
        name = f"{self.job}_roads.gpkg"
        self.path = (
            str(self.staging / name)
            if self.where == "local"
            else f"staging/{self.job}/frozen/{name}"
        )
        await _set_path(self.job, self.path)
        async with db_module.async_session() as writer:
            job = await writer.get(IngestJob, self.job)
            record = job.user_metadata[PUBLISH_FOLLOWUPS_FIELD]
            job.user_metadata = {
                **job.user_metadata,
                PUBLISH_FOLLOWUPS_FIELD: {**record, "reaps_staged_upload": True},
            }
            await writer.commit()
        return self

    async def put_back(self) -> None:
        if self.where == "local":
            Path(self.path).write_bytes(b"original")
        else:
            await self.storage.put(self.path, b"original")

    async def take_away(self) -> None:
        if self.where == "local":
            Path(self.path).unlink()
        else:
            await self.storage.delete(self.path)

    async def is_back(self) -> bool:
        if self.where == "local":
            return Path(self.path).exists()
        return await self.storage.exists(self.path)

    async def sweep(self) -> dict:
        """The job's metadata after a sweep that finds its record due."""
        if PUBLISH_FOLLOWUPS_FIELD in await _stored_metadata(self.job):
            await _make_due(self.job)
        await run_owed_publish_followups()
        return await _stored_metadata(self.job)

    async def noted(self, ago: str) -> None:
        """Move the time an attempt first found the upload gone to ``ago``."""
        async with db_module.async_session() as session:
            await session.execute(
                text(
                    "UPDATE catalog.ingest_jobs SET user_metadata = jsonb_set("
                    "user_metadata, '{publish_followups,unarchivable_since}', "
                    "to_jsonb(now() - CAST(CAST(:ago AS text) AS interval))) "
                    "WHERE id = :id"
                ),
                {"ago": ago, "id": self.job},
            )
            await session.commit()

    async def sweep_a_day_later(self) -> dict:
        """Two sweeps that find the upload gone, a little over a day apart."""
        first = await self.sweep()
        assert first[PUBLISH_FOLLOWUPS_FIELD]["unarchivable_since"]
        await self.noted("25 hours")
        return await self.sweep()

    async def drop(self, session) -> None:
        await _drop(session, self.job, self.record)


def _still_owed(metadata: dict) -> bool:
    return (
        "archive_key" in metadata.get(PUBLISH_FOLLOWUPS_FIELD, {})
        and ARCHIVE_REVIEW_METADATA_KEY not in metadata
    )


@pytest.mark.parametrize("where", ["local", "storage"])
async def test_an_upload_gone_for_a_day_can_be_released(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    where,
) -> None:
    lost = await _Lost(raster_storage, staging, where).owe(test_db_session)
    try:
        with structlog.testing.capture_logs() as logs:
            metadata = await lost.sweep_a_day_later()
            await run_owed_publish_followups()

        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "original_missing"
        assert PUBLISH_FOLLOWUPS_FIELD not in metadata
        assert await _held(lost.job)
        reviewed = [e for e in _review_logs(logs) if e["job_id"] == str(lost.job)]
        assert [e["reason"] for e in reviewed] == ["original_missing"]

        retried = await client.post(_retry(lost.job), headers=admin_auth_header)
        body = retried.json()
        assert (body["state"], body["reason"]) == ("held", "original_missing")
        released = await client.post(
            _release(lost.job),
            json={"confirm_title": _TITLE},
            headers=admin_auth_header,
        )

        assert released.status_code == 200, released.text
        assert released.json()["state"] == "released"
        assert len(await _audit(lost.job, "job.archive_release")) == 1
        for _ in range(2):
            await run_owed_publish_followups()
        metadata = await _stored_metadata(lost.job)
        assert metadata[ARCHIVE_RELEASED_METADATA_KEY]["reason"] == "original_missing"
        assert not metadata.keys() & {
            *_HOLD,
            ARCHIVE_REVIEW_METADATA_KEY,
            ARCHIVE_OWED_KEY_METADATA_KEY,
            PUBLISH_FOLLOWUPS_FIELD,
        }
        assert not await _held(lost.job)
    finally:
        await lost.drop(test_db_session)


async def test_an_upload_gone_for_less_than_a_day_stays_owed_and_is_archived_once_back(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
) -> None:
    """However many attempts the outage cost, the job's own age included, the archive is still made."""
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        for _ in range(3):
            assert _still_owed(await lost.sweep())
        await lost.noted("23 hours")
        assert _still_owed(await lost.sweep())
        refused = await client.post(
            _release(lost.job),
            json={"confirm_title": _TITLE},
            headers=admin_auth_header,
        )
        assert refused.json()["detail"]["code"] == "archive_owed"

        await lost.put_back()
        metadata = await lost.sweep()

        assert await raster_storage.get(lost.key) == b"original"
        assert not (_HOLD | {PUBLISH_FOLLOWUPS_FIELD}) & metadata.keys()
    finally:
        await lost.drop(test_db_session)


async def test_an_upload_seen_again_starts_the_day_over(
    test_db_session, raster_storage, followups, staging, monkeypatch
) -> None:
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        await lost.sweep()
        await lost.noted("25 hours")
        await lost.put_back()
        real_put = raster_storage.put

        async def _refused(key, data):
            raise OSError("the store refused the write")

        monkeypatch.setattr(raster_storage, "put", _refused)
        metadata = await lost.sweep()
        assert _still_owed(metadata)
        assert "unarchivable_since" not in metadata[PUBLISH_FOLLOWUPS_FIELD]

        monkeypatch.setattr(raster_storage, "put", real_put)
        Path(lost.path).unlink()
        assert _still_owed(await lost.sweep())
    finally:
        await lost.drop(test_db_session)


@pytest.mark.parametrize("where", ["local", "storage"])
async def test_an_upload_read_before_storage_went_down_starts_the_day_over(
    test_db_session, raster_storage, followups, staging, monkeypatch, where
) -> None:
    """The upload was there, though storage could no longer say so when the write had failed."""
    lost = await _Lost(raster_storage, staging, where).owe(test_db_session)
    try:
        await lost.sweep()
        await lost.noted("25 hours")
        await lost.put_back()
        down: list[bool] = []

        def _failing_once_down(real):
            async def _call(*args):
                if down:
                    raise OSError("the object store is down")
                return await real(*args)

            return _call

        async def _goes_down(key, data):
            down.append(True)
            raise OSError("the object store is down")

        with monkeypatch.context() as outage:
            for name in ("size", "exists", "health_check"):
                real = getattr(raster_storage, name)
                outage.setattr(raster_storage, name, _failing_once_down(real))
            outage.setattr(raster_storage, "put", _goes_down)
            assert _still_owed(await lost.sweep())
        assert down

        await lost.take_away()
        metadata = await lost.sweep()

        assert _still_owed(metadata)
        async with db_module.async_session() as session:
            noted_now = await session.scalar(
                text(
                    "SELECT CAST(user_metadata #>> "
                    "'{publish_followups,unarchivable_since}' AS timestamptz) "
                    "> now() - interval '1 hour' "
                    "FROM catalog.ingest_jobs WHERE id = :id"
                ),
                {"id": lost.job},
            )
        assert noted_now is True
    finally:
        await lost.drop(test_db_session)


async def test_a_directory_where_the_upload_was_counts_as_gone(
    test_db_session, raster_storage, followups, staging
) -> None:
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        Path(lost.path).mkdir()
        metadata = await lost.sweep_a_day_later()

        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "original_missing"
        assert PUBLISH_FOLLOWUPS_FIELD not in metadata
    finally:
        await lost.drop(test_db_session)


@pytest.mark.parametrize(
    "outage",
    ["upload", "archive", "bucket", "staging-directory-absent", "staging-unreadable"],
)
async def test_a_place_that_cannot_answer_leaves_the_archive_owed(
    test_db_session, raster_storage, followups, staging, monkeypatch, outage
) -> None:
    """Only a definite "not found" counts, however long the upload has been unreadable."""
    where = "storage" if outage in ("upload", "archive", "bucket") else "local"
    lost = await _Lost(raster_storage, staging, where).owe(test_db_session)
    try:
        await lost.sweep()
        await lost.noted("25 hours")
        real_size = raster_storage.size

        async def _size(key):
            if key == (lost.path if outage == "upload" else lost.key):
                raise RuntimeError("the object store timed out")
            return await real_size(key)

        async def _no_bucket():
            raise RuntimeError("the bucket does not exist")

        with monkeypatch.context() as broken:
            if outage in ("upload", "archive"):
                broken.setattr(raster_storage, "size", _size)
            elif outage == "bucket":
                broken.setattr(raster_storage, "health_check", _no_bucket)
            elif outage == "staging-directory-absent":
                broken.setattr(
                    settings, "upload_staging_dir", str(staging / "unmounted")
                )
            else:
                real_stat = Path.stat

                def _denied(path, **kwargs):
                    if str(path) == lost.path:
                        raise PermissionError("the volume refused the read")
                    return real_stat(path, **kwargs)

                broken.setattr(Path, "stat", _denied)
            assert _still_owed(await lost.sweep())

        metadata = await lost.sweep()
        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "original_missing"
    finally:
        await lost.drop(test_db_session)


@pytest.mark.parametrize("failed", [False, True], ids=["pending", "failed"])
async def test_an_archive_in_place_settles_a_lost_upload_as_archived_only_if_none_failed(
    test_db_session, raster_storage, followups, staging, failed
) -> None:
    """A failed write may have left the object truncated, so it is marked unverified, not missing."""
    lost = await _Lost(raster_storage, staging, "local").owe(
        test_db_session, failed=failed
    )
    try:
        await raster_storage.put(lost.key, b"orig" if failed else b"original")
        if failed:
            metadata = await lost.sweep_a_day_later()
            assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "archive_unverified"
            assert await _held(lost.job)
        else:
            await lost.noted("25 hours")
            metadata = await lost.sweep()
            assert not metadata.keys() & {
                *_HOLD,
                ARCHIVE_REVIEW_METADATA_KEY,
                PUBLISH_FOLLOWUPS_FIELD,
            }
        assert await raster_storage.exists(lost.key)
    finally:
        await lost.drop(test_db_session)


@pytest.mark.parametrize("where", ["local", "storage"])
async def test_an_upload_back_after_the_mark_is_kept_until_a_retry_archives_it(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    where,
) -> None:
    lost = await _Lost(raster_storage, staging, where).owe(test_db_session)
    try:
        await lost.sweep_a_day_later()
        await lost.put_back()
        for _ in range(2):
            await run_owed_publish_followups()
        assert await lost.is_back(), "the only copy of the original was deleted"

        refused = await client.post(
            _release(lost.job),
            json={"confirm_title": _TITLE},
            headers=admin_auth_header,
        )
        assert refused.json()["detail"]["code"] == "original_readable"
        retried = await client.post(_retry(lost.job), headers=admin_auth_header)

        assert retried.json()["state"] == "archived", retried.text
        assert await raster_storage.get(lost.key) == b"original"
        metadata = await _stored_metadata(lost.job)
        assert not metadata.keys() & {
            *_HOLD,
            ARCHIVE_REVIEW_METADATA_KEY,
            ARCHIVE_OWED_KEY_METADATA_KEY,
        }
    finally:
        await lost.drop(test_db_session)


async def test_an_upload_back_while_it_is_marked_is_not_deleted(
    test_db_session, raster_storage, followups, staging, monkeypatch
) -> None:
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        await lost.sweep()
        await lost.noted("25 hours")
        real_mark = publish_followups._mark_for_review

        async def _back_meanwhile(*args, **kwargs):
            marked = await real_mark(*args, **kwargs)
            await lost.put_back()
            return marked

        monkeypatch.setattr(publish_followups, "_mark_for_review", _back_meanwhile)
        metadata = await lost.sweep()

        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "original_missing"
        assert await lost.is_back()
    finally:
        await lost.drop(test_db_session)


async def test_an_upload_outside_the_staging_dir_for_a_day_can_be_released(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    tmp_path,
) -> None:
    """GeoLens never archives a file there, so no retry would settle it, and never deletes it."""
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        outside = tmp_path / f"{lost.job}_roads.gpkg"
        outside.write_bytes(b"original")
        await _set_path(lost.job, str(outside))
        metadata = await lost.sweep_a_day_later()

        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "archive_unknown"
        assert PUBLISH_FOLLOWUPS_FIELD not in metadata
        shown = await _readable(client, admin_auth_header, lost.job)
        assert [c["deleted_by_cleanup"] for c in shown["locations"]] == [False]
        released = await _release_readable(client, admin_auth_header, lost.job)
        assert released.json()["state"] == "released", released.text
        await run_owed_publish_followups()
        assert outside.read_bytes() == b"original"
        assert not await raster_storage.exists(lost.key)
    finally:
        await lost.drop(test_db_session)


async def test_an_upload_outside_the_staging_dir_back_after_the_mark_can_be_released(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    tmp_path,
) -> None:
    """No retry can archive it from there, so its mark must not promise one."""
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        outside = tmp_path / f"{lost.job}_roads.gpkg"
        await _set_path(lost.job, str(outside))
        metadata = await lost.sweep_a_day_later()
        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "original_missing"

        outside.write_bytes(b"original")
        retried = await client.post(_retry(lost.job), headers=admin_auth_header)
        assert retried.json()["state"] == "held", retried.text
        released = await _release_readable(client, admin_auth_header, lost.job)

        assert released.json()["state"] == "released", released.text
        assert outside.read_bytes() == b"original"
    finally:
        await lost.drop(test_db_session)


async def test_a_staging_dir_moved_after_the_mark_does_not_block_the_release(
    client,
    admin_auth_header,
    test_db_session,
    raster_storage,
    followups,
    staging,
    tmp_path,
    monkeypatch,
) -> None:
    """The mark that finds the upload outside the new directory drops the key the first one kept."""
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        await lost.sweep_a_day_later()
        await lost.put_back()
        moved = tmp_path / "moved"
        moved.mkdir()
        monkeypatch.setattr(settings, "upload_staging_dir", str(moved))
        retried = await client.post(_retry(lost.job), headers=admin_auth_header)
        assert retried.json()["state"] == "owed", retried.text
        await lost.noted("25 hours")
        metadata = await lost.sweep()

        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "archive_unknown"
        assert ARCHIVE_OWED_KEY_METADATA_KEY not in metadata
        released = await _release_readable(client, admin_auth_header, lost.job)
        assert released.json()["state"] == "released", released.text
    finally:
        await lost.drop(test_db_session)


async def test_a_relative_path_outside_the_staging_dir_is_marked_too(
    test_db_session, raster_storage, followups, staging, tmp_path, monkeypatch
) -> None:
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        monkeypatch.chdir(tmp_path)
        outside = Path(f"{lost.job}_roads.gpkg")
        outside.write_bytes(b"original")
        await _set_path(lost.job, str(outside))
        metadata = await lost.sweep_a_day_later()

        assert metadata[ARCHIVE_REVIEW_METADATA_KEY] == "archive_unknown"
        assert ARCHIVE_OWED_KEY_METADATA_KEY not in metadata
        assert outside.read_bytes() == b"original"
    finally:
        await lost.drop(test_db_session)


@pytest.mark.parametrize(
    "key", ["originals/another-dataset/roads.gpkg", 7, "originals/{dataset}/../x"]
)
async def test_a_kept_key_that_is_not_the_datasets_own_is_not_used(
    test_db_session, raster_storage, followups, staging, key
) -> None:
    lost = await _Lost(raster_storage, staging, "storage").owe(test_db_session)
    try:
        if isinstance(key, str):
            key = key.format(dataset=lost.dataset)
        async with db_module.async_session() as session:
            job = await session.get(IngestJob, lost.job)
            kept = dict(job.user_metadata)
            job.user_metadata = {**kept, ARCHIVE_OWED_KEY_METADATA_KEY: lost.key}
            assert _established_archive_key(job) == lost.key
            job.user_metadata = {**kept, ARCHIVE_OWED_KEY_METADATA_KEY: key}
            assert _established_archive_key(job) is None
    finally:
        await lost.drop(test_db_session)


async def test_a_malformed_note_never_marks_the_job_or_stops_its_retries(
    test_db_session, raster_storage, followups, staging
) -> None:
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        attempts = (await lost.sweep())[PUBLISH_FOLLOWUPS_FIELD]["attempts"]
        async with db_module.async_session() as session:
            await session.execute(
                text(
                    "UPDATE catalog.ingest_jobs SET user_metadata = jsonb_set("
                    "user_metadata, '{publish_followups,unarchivable_since}', "
                    "to_jsonb(CAST('long ago' AS text))) WHERE id = :id"
                ),
                {"id": lost.job},
            )
            await session.commit()
        metadata = await lost.sweep()

        assert _still_owed(metadata)
        assert metadata[PUBLISH_FOLLOWUPS_FIELD]["attempts"] == attempts + 1
    finally:
        await lost.drop(test_db_session)


async def test_a_confirmed_archive_takes_the_review_reason_with_it(
    test_db_session, raster_storage, followups, staging
) -> None:
    lost = await _Lost(raster_storage, staging, "local").owe(
        test_db_session, failed=False
    )
    try:
        async with db_module.async_session() as session:
            job = await session.get(IngestJob, lost.job)
            job.user_metadata = {
                **job.user_metadata,
                ARCHIVE_REVIEW_METADATA_KEY: "original_missing",
            }
            await session.commit()
        await raster_storage.put(lost.key, b"original")

        assert ARCHIVE_REVIEW_METADATA_KEY not in await lost.sweep()
        assert not await _held(lost.job)
    finally:
        await lost.drop(test_db_session)


@pytest.mark.parametrize("meanwhile", ["archive written", "dataset deleted"])
async def test_a_mark_overtaken_by_another_run_does_not_land(
    test_db_session, raster_storage, followups, staging, monkeypatch, meanwhile
) -> None:
    lost = await _Lost(raster_storage, staging, "local").owe(test_db_session)
    try:
        await lost.sweep()
        await lost.noted("25 hours")
        real_reason = publish_followups._unarchivable_reason

        async def _overtaken(*args):
            reason = await real_reason(*args)
            async with db_module.async_session() as session:
                job = await session.get(IngestJob, lost.job)
                if meanwhile == "dataset deleted":
                    job.dataset_id = None
                else:
                    record = job.user_metadata[PUBLISH_FOLLOWUPS_FIELD]
                    job.user_metadata = {
                        **job.user_metadata,
                        PUBLISH_FOLLOWUPS_FIELD: {
                            **record,
                            "archive_writer": str(uuid.uuid4()),
                        },
                    }
                await session.commit()
            return reason

        monkeypatch.setattr(publish_followups, "_unarchivable_reason", _overtaken)
        assert _still_owed(await lost.sweep())
    finally:
        await lost.drop(test_db_session)


# --- What counts as "not found" on each object store --------------------------


def _client_error(code: str, operation: str = "HeadObject") -> ClientError:
    return ClientError({"Error": {"Code": code}}, operation)


class _S3Client:
    def __init__(self, head_object: Exception, head_bucket: Exception | None) -> None:
        self._object, self._bucket = head_object, head_bucket

    def head_object(self, **kwargs):
        raise self._object

    def head_bucket(self, **kwargs):
        if self._bucket is not None:
            raise self._bucket


class _AzureClient:
    def __init__(self, blob: Exception, container: Exception | None) -> None:
        self._blob, self._container = blob, container

    def get_blob_client(self, **kwargs):
        return self

    def get_blob_properties(self):
        raise self._blob

    def get_container_client(self, container):
        return self

    def get_container_properties(self):
        if self._container is not None:
            raise self._container


_GONE = {"s3": _client_error("404"), "azure": ResourceNotFoundError("BlobNotFound")}


@pytest.mark.parametrize(
    ("provider", "answer", "bucket", "reason"),
    [
        ("s3", _GONE["s3"], None, "original_missing"),
        ("s3", _client_error("403"), None, None),
        ("s3", EndpointConnectionError(endpoint_url="http://s3"), None, None),
        ("s3", _GONE["s3"], _client_error("404", "HeadBucket"), None),
        ("azure", _GONE["azure"], None, "original_missing"),
        ("azure", HttpResponseError("AuthorizationFailure"), None, None),
        ("azure", _GONE["azure"], ResourceNotFoundError("ContainerNotFound"), None),
    ],
    ids=[
        "s3-gone",
        "s3-denied",
        "s3-unreachable",
        "s3-no-bucket",
        "azure-gone",
        "azure-denied",
        "azure-no-container",
    ],
)
async def test_only_a_missing_object_in_a_bucket_that_is_there_counts_as_gone(
    staging, monkeypatch, provider, answer, bucket, reason
) -> None:
    if provider == "s3":
        storage = S3StorageProvider.__new__(S3StorageProvider)
        storage.client, storage.bucket = _S3Client(answer, bucket), "geolens"
    else:
        storage = AzureBlobStorageProvider.__new__(AzureBlobStorageProvider)
        storage._client = _AzureClient(answer, bucket)
        storage.container = "geolens"
    monkeypatch.setattr("app.platform.storage.get_storage", lambda: storage)
    paths = ("staging/job/roads.gpkg", "originals/dataset/roads.gpkg")

    if reason is not None:
        assert await _unarchivable_reason(*paths) == reason
        return
    with pytest.raises(type(bucket or answer)):
        await _unarchivable_reason(*paths)
