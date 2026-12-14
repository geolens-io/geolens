"""The soft budget must not turn each new selection into a full prefix scan."""

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.platform.storage.provider import StoredObject
from app.platform.storage.s3 import S3StorageProvider
from app.processing.export import artifact_cache as cache


def _entry(i: int) -> StoredObject:
    return StoredObject(
        f"export-cache/{int(time.time())}-128-abc-{i}.bin", datetime.now(UTC)
    )


@pytest.mark.anyio
async def test_small_exports_share_a_short_lived_count_and_byte_budget(monkeypatch):
    calls = 0
    now = 100.0

    async def listing(prefix):
        nonlocal calls
        calls += 1
        yield [_entry(0)]

    storage = SimpleNamespace(iter_object_pages=listing)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    monkeypatch.setattr(cache, "_BUDGET_BYTES", 384)
    monkeypatch.setattr(
        cache, "time", SimpleNamespace(time=time.time, monotonic=lambda: now)
    )
    assert await cache._fits_in_budget(128)
    assert await cache._fits_in_budget(128)
    assert not await cache._fits_in_budget(1)
    assert calls == 1
    now += 60
    assert await cache._fits_in_budget(128)
    assert calls == 2


@pytest.mark.anyio
@pytest.mark.parametrize("page_size", [1000, 1])
async def test_inventory_caps_objects_and_remote_pages(monkeypatch, page_size):
    pages = 0

    def list_objects_v2(**params):
        nonlocal pages
        pages += 1
        return {
            "Contents": [
                {"Key": obj.key, "LastModified": obj.last_modified}
                for obj in (_entry(pages * page_size + i) for i in range(page_size))
            ],
            "NextContinuationToken": str(pages),
            "IsTruncated": pages < 20,
        }

    storage = S3StorageProvider.__new__(S3StorageProvider)
    storage.bucket = "test"
    storage.client = SimpleNamespace(list_objects_v2=list_objects_v2)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    assert not await cache._fits_in_budget(128)
    assert not await cache._fits_in_budget(128)
    assert pages == (1 if page_size == 1000 else 8)


@pytest.mark.anyio
async def test_partial_listing_cannot_be_reused_as_free_space(monkeypatch):
    calls = 0

    async def listing(prefix):
        nonlocal calls
        calls += 1
        yield [_entry(0)]
        if calls == 1:
            raise OSError("lost continuation")

    storage = SimpleNamespace(iter_object_pages=listing)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    assert not await cache._fits_in_budget(128)
    assert await cache._fits_in_budget(128)
    assert calls == 2
