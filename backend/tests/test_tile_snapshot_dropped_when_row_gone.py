"""A worker's cached tile metadata goes with the re-read that finds its dataset gone.

A delete evicts the snapshot only in the worker that served it. Every other
worker learns of it from the purge generation the tile cache shares, re-reads
the row and answers 404. These tests hold the snapshot a worker that did not
serve the delete still has, and install a tile cache in the test process so
the delete rolls the generation there.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.cache import provider as cache_provider
from app.platform.cache.tile_cache import TileCacheProvider
from app.processing.tiles import router as tile_router

from tests.factories import get_user_id
from tests.test_perf002_raster_meta_cache import _create_public_raster
from tests.test_tile_cache_content_key_2290 import (
    _HANG_GUARD,
    _RouterAsyncio,
    _VirtualClock,
)
from tests.test_tile_cached_authz_liveness_1451 import _delete_dataset

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("_init_tile_pool_for_tests"),
]

# Newer than any row reaches, so a raster request carrying it asks for a re-read.
_UNREACHED_VERSION = "9999999999"


@pytest.fixture(autouse=True)
def _restore_snapshot_caches():
    caches = (
        (tile_router._dataset_cache_lock, tile_router._dataset_cache),
        (tile_router._raster_meta_cache_lock, tile_router._raster_meta_cache),
    )
    before = []
    for lock, cache in caches:
        with lock:
            before.append(dict(cache))
    yield
    for (lock, cache), entries in zip(caches, before):
        with lock:
            cache.clear()
            cache.update(entries)


@pytest.fixture
async def shared_tile_cache(monkeypatch):
    """A Redis tile cache, the kind whose purge generation every worker reads."""
    cache = TileCacheProvider.__new__(TileCacheProvider)
    cache._client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    monkeypatch.setattr(cache_provider, "_tile_cache", cache)
    try:
        yield cache
    finally:
        await cache._client.aclose()


class _Clock(_VirtualClock):
    """The router's monotonic clock; every other ``time`` function stays real."""

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    """A clock only the router's own waits advance, so a wait shows as elapsed time."""
    clock = _Clock()
    monkeypatch.setattr(tile_router, "time", clock)
    monkeypatch.setattr(tile_router, "asyncio", _RouterAsyncio(clock))
    return clock


def _past_the_interval(clock: _Clock) -> None:
    clock.now += 5 * tile_router._FORCED_REREAD_INTERVAL


async def _layer(
    client: AsyncClient, headers: dict, session: AsyncSession
) -> tuple[uuid.UUID, str, str]:
    title = f"Dropped {uuid.uuid4().hex[:6]}"
    created = await client.post(
        "/layers/",
        json={
            "title": title,
            "geometry_type": "Point",
            "columns": [{"name": "label", "type": "text"}],
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    dataset_id = uuid.UUID(created.json()["id"])
    table_name = (
        await session.execute(
            text("SELECT table_name FROM catalog.datasets WHERE id = :id"),
            {"id": dataset_id},
        )
    ).scalar_one()
    await session.commit()
    return dataset_id, table_name, title


def _cached(table_name: str):
    with tile_router._dataset_cache_lock:
        entry = tile_router._dataset_cache.get(table_name)
    return None if entry is None else entry[1]


def _cached_raster(dataset_id: uuid.UUID):
    with tile_router._raster_meta_cache_lock:
        return tile_router._raster_meta_cache.get(str(dataset_id))


def _spy_on_row_reads(monkeypatch) -> AsyncMock:
    reads = AsyncMock(wraps=tile_router._read_dataset_meta)
    monkeypatch.setattr(tile_router, "_read_dataset_meta", reads)
    return reads


@pytest.fixture
async def live_table(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    shared_tile_cache,
    clock,
):
    """A layer this worker holds a snapshot of: its dataset id, table and title."""
    dataset_id, table_name, title = await _layer(
        client, admin_auth_header, test_db_session
    )
    await tile_router._resolve_dataset_meta(table_name, test_db_session)
    await test_db_session.commit()
    return dataset_id, table_name, title


@pytest.fixture
async def deleted_elsewhere(
    live_table, test_db_session: AsyncSession, shared_tile_cache, clock
) -> str:
    """The table of a dataset another worker deleted, still cached in this one."""
    dataset_id, table_name, title = live_table
    snapshot = _cached(table_name)
    await _delete_dataset(test_db_session, dataset_id, title)
    assert _cached(table_name) is snapshot, (
        "the delete evicted this process's snapshot, so the requests below "
        "would not show what a worker that did not serve the delete does"
    )
    assert await shared_tile_cache.generation(table_name) != snapshot.purge_generation
    _past_the_interval(clock)
    return table_name


async def _tile(client: AsyncClient, table_name: str, headers: dict):
    return await client.get(f"/tiles/data.{table_name}/0/0/0.pbf", headers=headers)


async def test_the_re_read_that_finds_the_row_gone_drops_the_entry(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    deleted_elsewhere: str,
    monkeypatch,
):
    """The first request after the delete re-reads, answers 404 and leaves no entry, and only that table's."""
    _, other_table, _ = await _layer(client, admin_auth_header, test_db_session)
    other = await tile_router._resolve_dataset_meta(other_table, test_db_session)
    await test_db_session.commit()
    reads = _spy_on_row_reads(monkeypatch)

    response = await _tile(client, deleted_elsewhere, admin_auth_header)

    assert response.status_code == 404, response.text
    assert reads.await_count == 1
    assert _cached(deleted_elsewhere) is None
    assert _cached(other_table) is other


async def test_the_request_after_it_answers_without_waiting_out_the_interval(
    client: AsyncClient,
    admin_auth_header: dict,
    deleted_elsewhere: str,
    clock: _Clock,
    monkeypatch,
):
    """A second request reads the row itself, at once, and answers 404 too."""
    reads = _spy_on_row_reads(monkeypatch)
    first = await _tile(client, deleted_elsewhere, admin_auth_header)
    assert first.status_code == 404, first.text
    arrived = clock.now

    second = await _tile(client, deleted_elsewhere, admin_auth_header)

    assert second.status_code == 404, second.text
    assert clock.now == arrived, "the request waited for the next interval's read"
    assert reads.await_count == 2


async def test_requests_waiting_on_that_re_read_get_its_404(
    deleted_elsewhere: str, monkeypatch
):
    """Requests that waited on the claimant's read are refused with it, not served the old entry."""
    import app.core.db as db_module

    read_row = tile_router._read_dataset_meta
    release_connection = tile_router.release_connection
    reading, finish = asyncio.Event(), asyncio.Event()
    reads: list[str] = []
    waiting: list[str] = []

    async def held_read(*args, **kwargs):
        reads.append("read")
        reading.set()
        await finish.wait()
        return await read_row(*args, **kwargs)

    # A waiter gives its connection back and then waits on the read, with no
    # suspension between the two.
    async def release_then_wait(db):
        await release_connection(db)
        waiting.append("waiter")

    monkeypatch.setattr(tile_router, "_read_dataset_meta", held_read)
    monkeypatch.setattr(tile_router, "release_connection", release_then_wait)

    async def request():
        async with db_module.async_session() as session:
            return await tile_router._resolve_dataset_meta(deleted_elsewhere, session)

    async def all_waiting():
        while len(waiting) < 3:
            # test-wait: poll interval until three requests are waiting
            await asyncio.sleep(0.01)

    claimant = asyncio.create_task(request())
    waiters: list[asyncio.Task] = []
    try:
        await asyncio.wait_for(reading.wait(), timeout=_HANG_GUARD)
        waiters = [asyncio.create_task(request()) for _ in range(3)]
        await asyncio.wait_for(all_waiting(), timeout=_HANG_GUARD)
    finally:
        finish.set()
        outcomes = await asyncio.wait_for(
            asyncio.gather(claimant, *waiters, return_exceptions=True),
            timeout=_HANG_GUARD,
        )

    assert [getattr(outcome, "status_code", outcome) for outcome in outcomes] == [
        404
    ] * 4
    assert reads == ["read"]
    assert _cached(deleted_elsewhere) is None


@pytest.mark.parametrize(
    "failure",
    [HTTPException(status_code=503), RuntimeError("database unavailable")],
    ids=["refused-with-503", "read-error"],
)
async def test_a_re_read_that_fails_another_way_keeps_the_entry(
    live_table,
    test_db_session: AsyncSession,
    shared_tile_cache,
    clock: _Clock,
    monkeypatch,
    failure: Exception,
):
    """Only a 404 says the row is gone; any other failure leaves the snapshot in place."""
    _, table_name, _ = live_table
    snapshot = _cached(table_name)
    assert await shared_tile_cache.invalidate_table(table_name)
    _past_the_interval(clock)
    monkeypatch.setattr(
        tile_router, "_read_dataset_meta", AsyncMock(side_effect=failure)
    )

    with pytest.raises(type(failure)) as raised:
        await tile_router._resolve_dataset_meta(table_name, test_db_session)

    assert raised.value is failure
    assert _cached(table_name) is snapshot


async def _raster_auth(
    client: AsyncClient, dataset_id: uuid.UUID, version: str | None = None
):
    params = {"dataset_id": str(dataset_id)}
    if version is not None:
        params["v"] = version
    return await client.get("/tiles/raster-auth-check/", params=params)


async def test_a_raster_re_read_that_finds_the_dataset_gone_drops_its_snapshot(
    client: AsyncClient, test_db_session: AsyncSession, clock: _Clock
):
    """Raster snapshots share the re-read: once it answers 404, so does a request naming no version."""
    dataset = await _create_public_raster(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )
    dataset_id = dataset.id
    title = (
        await test_db_session.execute(
            text(
                "SELECT r.title FROM catalog.records r "
                "JOIN catalog.datasets d ON d.record_id = r.id WHERE d.id = :id"
            ),
            {"id": dataset_id},
        )
    ).scalar_one()
    assert (await _raster_auth(client, dataset_id)).status_code == 200
    await _delete_dataset(test_db_session, dataset_id, title)
    assert _cached_raster(dataset_id) is not None
    _past_the_interval(clock)

    forced = await _raster_auth(client, dataset_id, _UNREACHED_VERSION)

    assert forced.status_code == 404, forced.text
    assert _cached_raster(dataset_id) is None
    assert (await _raster_auth(client, dataset_id)).status_code == 404
