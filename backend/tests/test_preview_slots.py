"""An account runs at most two previews at once, on every preview route."""

import asyncio
import contextlib
import threading
import time
import uuid
from types import SimpleNamespace

import anyio
import fakeredis
import pytest
import redis
from fastapi import HTTPException
from httpx import AsyncClient

from app.platform import preview_slots
from app.platform.preview_slots import (
    PREVIEWS_PER_ACCOUNT,
    SLOT_LEASE_SECONDS,
    LocalPreviewSlots,
    SharedPreviewSlots,
    Take,
    preview_slot,
)


class _YieldingRedis(fakeredis.FakeAsyncRedis):
    """A store whose calls give the event loop a turn, as a network call does."""

    async def zrem(self, *args, **kwargs):
        await asyncio.sleep(0)
        return await super().zrem(*args, **kwargs)


def _shared() -> SharedPreviewSlots:
    return SharedPreviewSlots(_YieldingRedis(decode_responses=True))


@pytest.fixture(params=["local", "shared"])
def slots(request, monkeypatch):
    store = LocalPreviewSlots() if request.param == "local" else _shared()
    monkeypatch.setattr(preview_slots, "_slots", store)
    return store


async def _hold(stack: contextlib.AsyncExitStack, account: object, count: int):
    for _ in range(count):
        await stack.enter_async_context(preview_slot(account))


async def _assert_busy(account: object) -> None:
    with pytest.raises(HTTPException) as refused:
        async with preview_slot(account):
            pass
    assert refused.value.status_code == 429
    assert refused.value.headers["Retry-After"] == str(
        preview_slots.RETRY_AFTER_SECONDS
    )


async def _assert_full_count_free(account: object) -> None:
    """Every slot is free again: the cap admits exactly PREVIEWS_PER_ACCOUNT."""
    async with contextlib.AsyncExitStack() as stack:
        await _hold(stack, account, PREVIEWS_PER_ACCOUNT)
        await _assert_busy(account)


async def test_two_previews_run_and_a_third_gets_429(slots):
    account = uuid.uuid4()
    assert PREVIEWS_PER_ACCOUNT == 2
    await _assert_full_count_free(account)


@pytest.mark.parametrize("outcome", ["success", "error", "timeout"])
async def test_a_slot_frees_on_every_exit(slots, outcome):
    account = uuid.uuid4()
    with contextlib.suppress(RuntimeError, TimeoutError):
        async with preview_slot(account):
            if outcome == "error":
                raise RuntimeError("preview failed")
            if outcome == "timeout":
                async with asyncio.timeout(0):
                    await asyncio.Event().wait()
    await _assert_full_count_free(account)


async def test_a_cancelled_task_frees_its_slot(slots):
    account = uuid.uuid4()
    entered = asyncio.Event()

    async def hold_forever() -> None:
        async with preview_slot(account):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(hold_forever())
    await entered.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await _assert_full_count_free(account)


async def test_a_cancelled_scope_frees_its_slot(slots):
    account = uuid.uuid4()
    with anyio.CancelScope() as scope:
        async with preview_slot(account):
            scope.cancel()
            await anyio.sleep_forever()
    await _assert_full_count_free(account)


async def test_accounts_do_not_share_a_count(slots):
    first, second = uuid.uuid4(), uuid.uuid4()
    async with contextlib.AsyncExitStack() as stack:
        await _hold(stack, first, PREVIEWS_PER_ACCOUNT)
        await _assert_busy(first)
        await _hold(stack, second, PREVIEWS_PER_ACCOUNT)
        await _assert_busy(second)


async def test_an_unreachable_store_admits_every_preview(monkeypatch):
    server = fakeredis.FakeServer()
    server.connected = False
    store = SharedPreviewSlots(fakeredis.FakeAsyncRedis(server=server))
    monkeypatch.setattr(preview_slots, "_slots", store)
    account = uuid.uuid4()
    async with contextlib.AsyncExitStack() as stack:
        await _hold(stack, account, PREVIEWS_PER_ACCOUNT + 3)


async def test_an_expired_slot_frees_while_a_later_one_keeps_counting(monkeypatch):
    store = _shared()
    monkeypatch.setattr(preview_slots, "_slots", store)
    account = str(uuid.uuid4())
    start = time.time()
    clock = {"now": start}
    monkeypatch.setattr(preview_slots.time, "time", lambda: clock["now"])
    assert await store.take(account, "first") is Take.HELD
    clock["now"] = start + SLOT_LEASE_SECONDS / 2
    assert await store.take(account, "second") is Take.HELD
    assert await store.take(account, "third") is Take.BUSY
    clock["now"] = start + SLOT_LEASE_SECONDS + 1
    assert await store.take(account, "third") is Take.HELD
    assert await store.take(account, "fourth") is Take.BUSY


class _LostReplyRedis(_YieldingRedis):
    """Runs the take script, then loses its reply, once."""

    lose_next_reply = True

    async def evalsha(self, *args, **kwargs):
        result = await super().evalsha(*args, **kwargs)
        if self.lose_next_reply:
            self.lose_next_reply = False
            raise redis.exceptions.TimeoutError("reply lost")
        return result


async def test_a_slot_whose_take_reply_was_lost_is_returned(monkeypatch):
    """The failed take starts the cooldown, and the token is still removed inside it."""
    client = _LostReplyRedis(decode_responses=True)
    monkeypatch.setattr(preview_slots, "_slots", SharedPreviewSlots(client))
    account = uuid.uuid4()
    async with preview_slot(account):
        pass
    assert await client.zcard(f"geolens:preview-slots:{account}") == 0
    monkeypatch.setattr(preview_slots, "_slots", SharedPreviewSlots(client))
    await _assert_full_count_free(account)


class _GatedRedis(_YieldingRedis):
    """Pauses inside the take, after its script ran, or before the return."""

    def __init__(self, *args, gate: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = gate
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    async def _pause(self) -> None:
        self.reached.set()
        await self.go.wait()

    async def evalsha(self, *args, **kwargs):
        result = await super().evalsha(*args, **kwargs)
        if self.gate == "take":
            await self._pause()
        return result

    async def zrem(self, *args, **kwargs):
        if self.gate == "give_back":
            await self._pause()
        return await super().zrem(*args, **kwargs)


@pytest.mark.parametrize("gate", ["take", "give_back"])
async def test_a_native_cancel_mid_store_call_leaves_no_slot_taken(monkeypatch, gate):
    client = _GatedRedis(decode_responses=True, gate=gate)
    monkeypatch.setattr(preview_slots, "_slots", SharedPreviewSlots(client))
    account = uuid.uuid4()

    async def preview() -> None:
        async with preview_slot(account):
            pass

    task = asyncio.create_task(preview())
    await client.reached.wait()
    task.cancel()
    client.go.set()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    client.gate = ""
    await _assert_full_count_free(account)


def _raster_preview():
    from app.processing.ingest.router import _preview_raster

    job = SimpleNamespace(id=uuid.uuid4(), source_filename="scene.tif")
    return _preview_raster(job, "scene.tif", None)


def _parquet_preview():
    from app.processing.ingest.parquet import parquet_info

    return parquet_info("table.parquet", sample_limit=5)


@pytest.mark.parametrize(
    ("target", "attribute", "start"),
    [
        ("app.processing.raster.probe", "inspect_raster", _raster_preview),
        ("app.processing.ingest.parquet", "_open_and_inspect", _parquet_preview),
    ],
    ids=["raster", "parquet"],
)
async def test_a_cancelled_preview_keeps_its_slot_until_its_thread_stops(
    monkeypatch, target, attribute, start
):
    monkeypatch.setattr(preview_slots, "_slots", LocalPreviewSlots())
    started, release = threading.Event(), threading.Event()

    def inspect(*args, **kwargs):
        started.set()
        release.wait()
        raise RuntimeError("stopped")

    monkeypatch.setattr(f"{target}.{attribute}", inspect)
    account = uuid.uuid4()

    async def preview() -> None:
        async with preview_slot(account):
            await start()

    async with contextlib.AsyncExitStack() as stack:
        await _hold(stack, account, PREVIEWS_PER_ACCOUNT - 1)
        task = asyncio.create_task(preview())
        await asyncio.to_thread(started.wait)
        task.cancel()
        try:
            for _ in range(20):
                await asyncio.sleep(0)
            await _assert_busy(account)
        finally:
            release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await _assert_full_count_free(account)


_ROUTES = [
    ("ingest upload preview", "/ingest/preview/{job}", None),
    ("service preview", "/services/preview/", {}),
    ("service preview, unslashed", "/services/preview", {}),
    ("re-upload preview", "/datasets/{dataset}/reupload/{job}/preview", None),
    ("re-upload service preview", "/datasets/{dataset}/reupload/service/preview", {}),
]


@pytest.mark.parametrize(("name", "path", "body"), _ROUTES, ids=[r[0] for r in _ROUTES])
async def test_every_preview_route_is_capped(
    client: AsyncClient, admin_auth_header, monkeypatch, name, path, body
):
    """With both slots held a route answers 429; with one held it runs and returns it."""
    local = LocalPreviewSlots()
    monkeypatch.setattr(preview_slots, "_slots", local)
    me = await client.get("/auth/me/", headers=admin_auth_header)
    admin_id = me.json()["id"]
    url = path.format(job=uuid.uuid4(), dataset=uuid.uuid4())

    async with contextlib.AsyncExitStack() as stack:
        await _hold(stack, admin_id, PREVIEWS_PER_ACCOUNT - 1)
        admitted = await client.post(url, headers=admin_auth_header, json=body)
        assert admitted.status_code != 429, admitted.text

        await _hold(stack, admin_id, 1)
        refused = await client.post(url, headers=admin_auth_header, json=body)
        assert refused.status_code == 429, refused.text
        assert refused.headers["Retry-After"] == str(preview_slots.RETRY_AFTER_SECONDS)
        assert refused.headers["content-type"].startswith("application/problem+json")

    await _assert_full_count_free(admin_id)
