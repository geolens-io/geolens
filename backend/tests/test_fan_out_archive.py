"""S3 fan-out archives copy the bytes each child read under its own dataset."""

import asyncio
import hashlib
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from moto import mock_aws

from app.platform.storage.s3 import S3StorageProvider
from app.processing.ingest.tasks_staging import _archive_original_file

pytestmark = pytest.mark.anyio


@pytest.fixture
def storage(monkeypatch):
    with mock_aws():
        provider = S3StorageProvider(bucket="test-bucket")
        provider.client.create_bucket(Bucket=provider.bucket)
        provider.client.put_bucket_versioning(
            Bucket=provider.bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        monkeypatch.setattr(
            "app.processing.ingest.tasks_staging.get_storage", lambda: provider
        )
        yield provider


def _child():
    parent = str(uuid.uuid4())
    key = f"staging/{parent}/data.gpkg"
    return SimpleNamespace(
        file_path=f"staging/{parent}/frozen/data.gpkg",
        user_metadata={"fan_out_parent_id": parent, "s3_key": key},
    )


async def test_twenty_layers_keep_independent_verified_archives(storage, tmp_path):
    job = _child()
    source = b"source data" * 128
    await storage.put(job.file_path, source)
    keys = []
    with (
        patch.object(storage.client, "copy", wraps=storage.client.copy) as copies,
        patch.object(
            storage.client, "upload_fileobj", wraps=storage.client.upload_fileobj
        ) as puts,
        patch.object(
            storage.client, "download_file", wraps=storage.client.download_file
        ) as gets,
    ):
        for layer in range(20):
            path = await storage.get_to_file(job.file_path, tmp_path / f"{layer}.gpkg")
            dataset = uuid.uuid4()
            assert await _archive_original_file(
                None, job=job, dataset_id=dataset, file_path=str(path)
            )
            keys.append(f"originals/{dataset}/{path.name}")
    assert [f.call_count * len(source) for f in (gets, puts, copies)] == [
        20 * len(source),
        0,
        20 * len(source),
    ]
    for call in copies.call_args_list:
        assert call.kwargs["CopySource"]["VersionId"]
        assert call.kwargs["ExtraArgs"]["CopySourceIfMatch"]
    for key in keys:
        assert (
            hashlib.sha256(await storage.get(key)).digest()
            == hashlib.sha256(source).digest()
        )
    await storage.delete(keys[0])
    assert not await storage.exists(keys[0])
    for key in keys[1:]:
        assert await storage.exists(key)
    assert await storage.get(job.file_path) == source


@pytest.mark.parametrize("case", ["changed", "mutable", "unsupported"])
async def test_copy_falls_back_to_bytes_the_layer_read(storage, tmp_path, case):
    job = _child()
    if case == "mutable":
        job.file_path = job.user_metadata["s3_key"]
    await storage.put(job.file_path, b"local")
    path = await storage.get_to_file(job.file_path, tmp_path / "test.gpkg")
    if case == "changed":
        await storage.put(job.file_path, b"other")
    dataset = uuid.uuid4()
    with patch.object(
        storage.client, "copy", side_effect=OSError("copy failed")
    ) as copies:
        assert await _archive_original_file(
            None, job=job, dataset_id=dataset, file_path=str(path)
        )
    assert copies.call_count == int(case == "unsupported")
    assert await storage.get(f"originals/{dataset}/{path.name}") == b"local"


async def test_direct_multipart_upload_can_be_archived_without_another_put(
    storage, tmp_path
):
    job = _child()
    job.file_path = job.user_metadata.pop("s3_key")
    path = tmp_path / "direct.gpkg"
    path.write_bytes(b"x" * (9 * 1024 * 1024))
    with path.open("rb") as source:
        await storage.put(job.file_path, source)
    dataset = uuid.uuid4()
    with patch.object(
        storage.client, "upload_fileobj", wraps=storage.client.upload_fileobj
    ) as put:
        assert await _archive_original_file(
            None, job=job, dataset_id=dataset, file_path=str(path)
        )
    put.assert_not_called()
    assert await storage.get(f"originals/{dataset}/{path.name}") == path.read_bytes()


async def test_cancelled_copy_finishes_before_the_job_lock_can_be_released(
    storage, tmp_path
):
    job = _child()
    source = b"one shared upload"
    await storage.put(job.file_path, source)
    path = await storage.get_to_file(job.file_path, tmp_path / "cancel.gpkg")
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    copy = storage.client.copy
    dataset = uuid.uuid4()

    def copying(**kwargs):
        loop.call_soon_threadsafe(started.set)
        # test-wait: hold the SDK copy until cancellation reaches the worker
        assert release.wait(timeout=10)
        copy(**kwargs)

    with patch.object(storage.client, "copy", side_effect=copying):
        task = asyncio.create_task(
            _archive_original_file(
                None, job=job, dataset_id=dataset, file_path=str(path)
            )
        )
        try:
            # test-wait: wait for the SDK thread to own the source
            await asyncio.wait_for(started.wait(), timeout=10)
            task.cancel()
            # test-wait: give cancellation one turn before releasing the SDK thread
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await storage.get(f"originals/{dataset}/{path.name}") == source
    assert await storage.get(job.file_path) == source


async def test_copy_uses_verified_version_even_if_replaced_after_head(
    storage, tmp_path
):
    job = _child()
    storage.client.put_object(
        Bucket=storage.bucket,
        Key=job.file_path,
        Body=b"first",
        ChecksumAlgorithm="SHA256",
    )
    path = await storage.get_to_file(job.file_path, tmp_path / "points.gpkg")
    dataset = uuid.uuid4()
    copy = storage.client.copy

    def replace_then_copy(**kwargs):
        storage.client.put_object(
            Bucket=storage.bucket, Key=job.file_path, Body=b"later"
        )
        copy(**kwargs)

    with (
        patch.object(storage.client, "copy", side_effect=replace_then_copy),
        patch.object(
            storage.client, "upload_fileobj", wraps=storage.client.upload_fileobj
        ) as put,
    ):
        assert await _archive_original_file(
            None, job=job, dataset_id=dataset, file_path=str(path)
        )
    put.assert_not_called()
    assert await storage.get(job.file_path) == b"later"
    assert await storage.get(f"originals/{dataset}/{path.name}") == b"first"
