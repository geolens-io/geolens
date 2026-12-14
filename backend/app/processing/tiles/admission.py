"""Bound uncached tile renders in each API process."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from app.core.config import settings
from app.processing.tiles import pool
from app.processing.tiles.responses import tile_busy_error

# A cold map view requests dozens of tiles at once. A short queue absorbs that
# burst; the waiter cap rejects a larger flood instead of parking it.
_SLOT_WAIT_SECONDS = 2.0


class _RenderBudget:
    """Concurrent render slots behind a short, capped queue."""

    def __init__(self, size: int) -> None:
        self.slots = asyncio.BoundedSemaphore(size)
        self.max_waiters = 2 * size
        self.waiters = 0

    async def acquire(self) -> None:
        """Take a slot, or raise the 429 once the queue is full or times out."""
        if not self.slots.locked():
            await self.slots.acquire()
            return
        if self.waiters >= self.max_waiters:
            raise tile_busy_error()
        self.waiters += 1
        try:
            await asyncio.wait_for(self.slots.acquire(), _SLOT_WAIT_SECONDS)
        except TimeoutError:
            raise tile_busy_error()
        finally:
            self.waiters -= 1

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Hold one slot for the body; release on every exit."""
        await self.acquire()
        try:
            yield
        finally:
            self.slots.release()


_vector_renders = _RenderBudget(settings.tile_render_limit)
# Raster renders load Titiler rather than the tile pool, so neither kind can
# starve the other. No setting describes Titiler's capacity; the vector size
# already fits a cold map view's burst.
_raster_renders = _RenderBudget(settings.tile_render_limit)


@asynccontextmanager
async def tile_render_slot(tenant_sem: Any = None) -> AsyncIterator[None]:
    """Admit tenant work before reserving shared capacity; release on every exit.

    A full budget queues the request briefly, then answers 429.
    """
    if tenant_sem is not None:
        try:
            acquired = await asyncio.wait_for(
                tenant_sem.acquire(), timeout=_SLOT_WAIT_SECONDS
            )
            if not acquired:
                raise TimeoutError
        except TimeoutError:
            raise tile_busy_error(
                "Tile concurrency limit reached for tenant, please retry"
            )
    try:
        async with _vector_renders.slot():
            yield
    finally:
        if tenant_sem is not None:
            tenant_sem.release()


_grace_releases: set[asyncio.Task[None]] = set()


async def _release_later(budget: _RenderBudget, delay: float) -> None:
    await asyncio.sleep(delay)
    budget.slots.release()


@asynccontextmanager
async def raster_render_slot() -> AsyncIterator[None]:
    """Hold one raster render slot; a full budget queues briefly, then answers 429.

    When the proxy gives up on Titiler, the render keeps running there, so the
    slot is released after ``raster_timeout_slot_grace_seconds`` instead of at
    once. The grace is a bounded estimate of that leftover work, not a wait for
    Titiler, and the caller's error is raised without delay. A connect or pool
    timeout never reached Titiler, so it frees the slot at once for the retry.
    """
    await _raster_renders.acquire()
    try:
        yield
    except httpx.TimeoutException as exc:
        if isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout)):
            _raster_renders.slots.release()
            raise
        task = asyncio.create_task(
            _release_later(_raster_renders, settings.raster_timeout_slot_grace_seconds)
        )
        _grace_releases.add(task)
        task.add_done_callback(_grace_releases.discard)
        raise
    except BaseException:
        _raster_renders.slots.release()
        raise
    else:
        _raster_renders.slots.release()


# A single API event loop owns these futures. Only the leader occupies a render
# slot. Each follower still needs a catalog probe after waiting.
_pending: dict[tuple, asyncio.Future[bytes | None]] = {}
_followers = 0
_MAX_FOLLOWERS = 6 * settings.tile_render_limit


@asynccontextmanager
async def tile_miss(
    key: tuple, tenant_sem: Any
) -> AsyncIterator[asyncio.Future[bytes | None]]:
    """Yield a pending future to the renderer and a completed one to each follower.

    A failed or cancelled leader publishes no bytes. Its followers get a
    retryable refusal, never another caller's exception or response.
    """
    global _followers
    result = _pending.get(key)
    if result is not None:
        if (
            _followers >= _MAX_FOLLOWERS
            or _vector_renders.waiters >= _vector_renders.max_waiters
        ):
            raise tile_busy_error()
        # The leader registers before tenant and shared admission. Allow
        # those waits plus a pool checkout and one tile query.
        wait_seconds = (
            _SLOT_WAIT_SECONDS
            + pool.TILE_POOL_ACQUIRE_TIMEOUT_SECONDS
            + pool.TILE_POOL_COMMAND_TIMEOUT_SECONDS
        )
        if tenant_sem is not None:
            wait_seconds += _SLOT_WAIT_SECONDS
        _followers += 1
        try:
            try:
                entry = await asyncio.wait_for(asyncio.shield(result), wait_seconds)
            except TimeoutError:
                raise tile_busy_error() from None
            if entry is None:
                raise tile_busy_error()
            yield result
        finally:
            _followers -= 1
        return

    # Bound leaders even before they acquire a tenant permit. Leave room
    # for other tenants when one exhausts its own quota.
    limit = 3 * settings.tile_render_limit
    if len(_pending) >= 2 * limit or (
        tenant_sem is not None and sum(k[0] == key[0] for k in _pending) >= limit
    ):
        raise tile_busy_error()
    result = _pending[key] = asyncio.get_running_loop().create_future()
    try:
        async with tile_render_slot(tenant_sem):
            yield result
    finally:
        del _pending[key]
        if not result.done():
            result.set_result(None)
