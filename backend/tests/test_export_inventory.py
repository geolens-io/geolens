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


@pytest.mark.anyio
@pytest.mark.parametrize("count,page_size", [(1000, 1000), (5000, 1000), (8, 1)])
async def test_sweep_supplies_bounded_room_past_inventory_limit(
    monkeypatch, count, page_size
):
    pages = 0
    now = 0.0

    async def listing(prefix):
        nonlocal pages
        for start in range(0, count, page_size):
            pages += 1
            yield [_entry(i) for i in range(start, start + page_size)]

    storage = SimpleNamespace(iter_object_pages=listing)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    monkeypatch.setattr(
        cache, "time", SimpleNamespace(time=time.time, monotonic=lambda: now)
    )
    await cache.sweep()
    assert pages == count // page_size
    pages = 0
    assert await cache._fits_in_budget(128)
    now += 61
    assert await cache._fits_in_budget(16 * 1024 * 1024 - 128)
    assert not await cache._fits_in_budget(1)
    assert pages <= 2 * (1 if page_size == 1000 else 8)


@pytest.mark.anyio
@pytest.mark.parametrize("page_size,limit", [(500, 2), (50, 8)])
async def test_expiry_in_capped_inventory_does_not_renew_sweep_allowance(
    monkeypatch, page_size, limit
):
    pages = 0
    now = 0
    start = 1_800_000_000
    cutoff = start - cache._SWEEP_AGE_SECONDS
    entries = [
        StoredObject(
            f"export-cache/{stamp}-128-abc-test.bin", datetime.fromtimestamp(stamp, UTC)
        )
        for stamp in range(cutoff + 1, cutoff + 5001)
    ]
    deleted = []

    async def listing(prefix):
        nonlocal pages
        for offset in range(0, len(entries), page_size):
            pages += 1
            yield entries[offset : offset + page_size]

    async def delete(key):
        deleted.append(key)

    storage = SimpleNamespace(iter_object_pages=listing, delete=delete)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    monkeypatch.setattr(cache, "_BUDGET_BYTES", len(entries) * 128 + 256)
    monkeypatch.setattr(
        cache, "time", SimpleNamespace(time=lambda: start + now, monotonic=lambda: now)
    )
    await cache.sweep()
    assert pages == len(entries) // page_size
    for expected in (True, True, False):
        now += 31
        pages = 0
        assert await cache._fits_in_budget(128) is expected
        assert pages == limit
        assert not deleted


@pytest.mark.anyio
@pytest.mark.parametrize(
    "count,built_offset,modified_offset,admitted",
    [
        (1, -1, -1, True),
        (20, -1, -1, False),
        (1, -601, 3600, True),
        (1, 3600, -601, True),
        (1, -600, 3600, False),
        (1, 3600, -600, False),
    ],
)
async def test_byte_exhaustion_reclaims_only_a_small_expired_listing(
    monkeypatch, count, built_offset, modified_offset, admitted
):
    now = 1_800_000_000
    monkeypatch.setattr(
        cache, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
    )
    cutoff = now - cache._SWEEP_AGE_SECONDS
    built_at = cutoff + built_offset
    modified = datetime.fromtimestamp(cutoff + modified_offset, UTC)
    entries = {
        f"export-cache/{built_at}-128-abc-{i}.bin": modified for i in range(count)
    }
    pages = 0

    async def listing(prefix):
        nonlocal pages
        for key, stamp in list(entries.items()):
            pages += 1
            yield [StoredObject(key, stamp)]

    async def delete(key):
        del entries[key]

    storage = SimpleNamespace(iter_object_pages=listing, delete=delete)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    monkeypatch.setattr(cache, "_BUDGET_BYTES", 128)
    assert await cache._fits_in_budget(128) is admitted
    assert pages <= 8
    assert len(entries) == (0 if admitted else count)


@pytest.mark.anyio
async def test_sweep_accounts_for_unseen_tail_and_failed_deletes(monkeypatch):
    async def listing(prefix):
        yield [_entry(i) for i in range(1000)]
        yield [
            StoredObject(
                "export-cache/1-128-abc-old.bin", datetime.fromtimestamp(1, UTC)
            )
        ]

    async def delete(key):
        raise OSError("busy")

    storage = SimpleNamespace(iter_object_pages=listing, delete=delete)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    monkeypatch.setattr(cache, "_BUDGET_BYTES", 1001 * 128 + 1)
    assert await cache.sweep() == 0
    assert await cache._fits_in_budget(1)
    assert not await cache._fits_in_budget(1)


@pytest.mark.anyio
async def test_partial_listings_cannot_spend_a_sweep_reservation(monkeypatch):
    broken = False

    async def listing(prefix):
        yield [_entry(0)]
        if broken:
            raise OSError("lost continuation")
        yield [_entry(i) for i in range(1, 1000)]

    storage = SimpleNamespace(iter_object_pages=listing)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    await cache.sweep()
    broken = True
    assert not await cache._fits_in_budget(1)
    broken = False
    assert await cache._fits_in_budget(1)
    broken = True
    await cache.sweep()
    broken = False
    assert not await cache._fits_in_budget(1)


@pytest.mark.anyio
async def test_ordinary_publications_count_toward_later_sweep_reservations(monkeypatch):
    count = 999
    now = 0.0

    async def listing(prefix):
        yield [_entry(i) for i in range(count)]

    storage = SimpleNamespace(iter_object_pages=listing)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    monkeypatch.setattr(cache, "_BUDGET_BYTES", count * 128 + 257)
    monkeypatch.setattr(
        cache, "time", SimpleNamespace(time=time.time, monotonic=lambda: now)
    )
    await cache.sweep()
    assert await cache._fits_in_budget(256)
    # Another worker crosses the limit before our own upload is visible.
    now += 31
    count += 1
    assert not await cache._fits_in_budget(2)
    assert await cache._fits_in_budget(1)
    await cache.sweep()
    now += 901
    assert not await cache._fits_in_budget(1)


@pytest.mark.anyio
async def test_sweep_reservation_limits_even_zero_byte_objects(monkeypatch):
    async def listing(prefix):
        yield [_entry(i) for i in range(1000)]

    storage = SimpleNamespace(iter_object_pages=listing)
    monkeypatch.setattr(cache, "get_storage", lambda: storage)
    await cache.sweep()
    for _ in range(1000):
        assert await cache._fits_in_budget(0)
    assert not await cache._fits_in_budget(0)
