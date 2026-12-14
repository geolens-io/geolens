"""Vector and cluster misses share a briefly queued budget; cache hits bypass it."""

import asyncio
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.platform.cache.tile_cache import tile_cache_misses
from app.processing.tiles import admission
from app.processing.tiles import router as tiles
from tests.test_tile_cache_generation_key_1429 import PROVIDER_KINDS, _hits, _provider

# Time bounds here are hang guards: CI load can stretch any wait severalfold.
_HANG_GUARD = 30  # seconds
_SHORT_WAIT = 0.3  # seconds; only ever asserted as a lower bound


@pytest.fixture
async def serving(monkeypatch):
    meta = tiles._DatasetMeta(
        dataset_id=uuid.uuid4(),
        record_id=uuid.uuid4(),
        table_name="roads",
        visibility="public",
        record_status="published",
        created_by=uuid.uuid4(),
        record_type="vector_dataset",
        geometry_type="Point",
        column_info=[],
        tile_cache_ttl=60,
        tile_columns=None,
        publication_version=1,
        tile_cache_version=1,
        updated_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(admission, "_vector_renders", admission._RenderBudget(1))
    monkeypatch.setattr(admission, "_SLOT_WAIT_SECONDS", _HANG_GUARD)
    monkeypatch.setattr(
        tiles, "_resolve_dataset_meta_for_serving", AsyncMock(return_value=meta)
    )
    monkeypatch.setattr(
        tiles, "_authorize_vector_tile_request", AsyncMock(return_value="public")
    )
    monkeypatch.setattr(tiles, "_get_tile_serving_controls", lambda _: (None, None))
    monkeypatch.setattr(tiles, "_require_tile_tenant_context", lambda: None)
    monkeypatch.setattr(tiles, "_check_cold_rehydrate", AsyncMock(return_value=None))
    probe = AsyncMock()
    monkeypatch.setattr(tiles, "_assert_dataset_still_registered", probe)
    cache = AsyncMock()
    cache.get.return_value = None
    monkeypatch.setattr(tiles, "get_tile_cache", lambda: cache)
    app = FastAPI()
    app.include_router(tiles.router)
    app.dependency_overrides[tiles.get_db] = lambda: AsyncMock()
    app.dependency_overrides[tiles.get_optional_user_fail_open] = lambda: None
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, probe, cache


@pytest.fixture
def held_slot(serving, monkeypatch):
    """Renders block until ``release`` is set; ``rolled_back`` counts requests at admission."""
    client, _, _ = serving
    entered, release = asyncio.Event(), asyncio.Event()
    rolled_back: list[asyncio.Event] = []
    resolve_meta = tiles._resolve_dataset_meta_for_serving

    async def resolve(request, table_name, db, user, *seen):
        reached = asyncio.Event()
        rolled_back.append(reached)
        db.rollback.side_effect = reached.set
        return await resolve_meta(request, table_name, db, user, *seen)

    async def render(**kwargs):
        entered.set()
        await release.wait()
        return b""

    monkeypatch.setattr(tiles, "_resolve_dataset_meta_for_serving", resolve)
    monkeypatch.setattr(tiles, "_render_tile", render)

    async def start(path: str) -> asyncio.Task:
        """Send a miss and return once it has reached admission."""
        sent = len(rolled_back)
        task = asyncio.create_task(client.get(path))
        async with asyncio.timeout(_HANG_GUARD):
            while len(rolled_back) == sent:
                await asyncio.sleep(0)
            await rolled_back[sent].wait()
        return task

    return start, entered, release


async def _first_render_holds_the_slot(start, entered, path):
    task = await start(path)
    await asyncio.wait_for(entered.wait(), _HANG_GUARD)
    return task


async def _queued(start, path):
    """Send a miss and return once it waits in the queue, or has been answered."""
    budget = admission._vector_renders
    waiting = budget.waiters
    task = await start(path)
    async with asyncio.timeout(_HANG_GUARD):
        while budget.waiters == waiting and not task.done():
            await asyncio.sleep(0)
    return task


@pytest.mark.parametrize("first,second", [("", "clusters/"), ("clusters/", "")])
async def test_a_miss_waits_for_a_free_slot_without_holding_an_api_connection(
    serving, held_slot, monkeypatch, first, second
):
    _, probe, _ = serving
    start, entered, release = held_slot
    api_connections = asyncio.Semaphore(1)
    resolve = tiles._resolve_dataset_meta_for_serving

    async def resolve_holding_a_connection(request, table_name, db, user, *seen):
        await api_connections.acquire()
        meta = await resolve(request, table_name, db, user, *seen)
        marked_reached = db.rollback.side_effect

        def give_back():
            api_connections.release()
            marked_reached()

        db.rollback.side_effect = give_back
        return meta

    monkeypatch.setattr(
        tiles, "_resolve_dataset_meta_for_serving", resolve_holding_a_connection
    )
    holder = await _first_render_holds_the_slot(
        start, entered, f"/tiles/{first}data.roads/0/0/0.pbf"
    )
    waiter = await _queued(start, f"/tiles/{second}data.roads/0/0/0.pbf")
    try:
        assert not waiter.done()
        assert not api_connections.locked()
        assert probe.await_count == 1
    finally:
        release.set()
    assert (await asyncio.wait_for(holder, _HANG_GUARD)).status_code == 204
    assert (await asyncio.wait_for(waiter, _HANG_GUARD)).status_code == 204
    assert probe.await_count == 2


@pytest.mark.parametrize("first,second", [("", "clusters/"), ("clusters/", "")])
async def test_a_miss_that_outwaits_the_queue_sheds_before_catalog_probe(
    serving, held_slot, monkeypatch, first, second
):
    client, probe, cache = serving
    start, entered, release = held_slot
    monkeypatch.setattr(admission, "_SLOT_WAIT_SECONDS", _SHORT_WAIT)
    holder = await _first_render_holds_the_slot(
        start, entered, f"/tiles/{first}data.roads/0/0/0.pbf"
    )
    try:
        began = time.monotonic()
        response = await asyncio.wait_for(
            client.get(
                f"/tiles/{second}data.roads/0/0/0.pbf",
                headers={"Origin": "https://viewer.example"},
            ),
            _HANG_GUARD,
        )
        assert time.monotonic() - began >= _SHORT_WAIT * 0.9
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "2"
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert response.headers["Access-Control-Expose-Headers"] == "Retry-After"
        assert response.headers["Cache-Control"] == "no-store"
        assert probe.await_count == 1
        cache.get.return_value = b""
        assert (
            await client.get(f"/tiles/{second}data.roads/0/0/0.pbf")
        ).status_code == 204
        assert probe.await_count == 1
    finally:
        release.set()
        await holder
    cache.get.return_value = None
    assert (await client.get(f"/tiles/{second}data.roads/0/0/0.pbf")).status_code == 204


@pytest.mark.parametrize("tile", ["1/0/0", "0/0/0"], ids=["distinct", "follower"])
async def test_misses_beyond_the_waiter_cap_shed_at_once(
    serving, held_slot, monkeypatch, tile
):
    client, _, _ = serving
    start, entered, release = held_slot
    monkeypatch.setattr(admission._vector_renders, "max_waiters", 1)
    holder = await _first_render_holds_the_slot(
        start, entered, "/tiles/data.roads/0/0/0.pbf"
    )
    waiter = await _queued(start, "/tiles/clusters/data.roads/0/0/0.pbf")
    try:
        assert not waiter.done()
        response = await asyncio.wait_for(
            client.get(f"/tiles/data.roads/{tile}.pbf"), _HANG_GUARD
        )
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "2"
        assert not waiter.done()
    finally:
        release.set()
    assert (await asyncio.wait_for(holder, _HANG_GUARD)).status_code == 204
    assert (await asyncio.wait_for(waiter, _HANG_GUARD)).status_code == 204


async def test_a_cancelled_waiter_returns_only_what_it_took(
    serving, held_slot, monkeypatch
):
    client, _, _ = serving
    start, entered, release = held_slot
    quota = asyncio.Semaphore(2)
    monkeypatch.setattr(tiles, "is_multi_tenant", lambda: True)
    monkeypatch.setattr(tiles, "_get_tile_serving_controls", lambda _: (quota, None))
    monkeypatch.setattr(admission._vector_renders, "max_waiters", 1)
    holder = await _first_render_holds_the_slot(
        start, entered, "/tiles/data.roads/0/0/0.pbf"
    )
    waiter = await _queued(start, "/tiles/clusters/data.roads/0/0/0.pbf")
    try:
        assert not waiter.done()
        assert quota.locked()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        # The waiter's tenant permit and queue place come back; the holder's
        # render slot does not, so the next miss queues and then sheds.
        assert not quota.locked()
        monkeypatch.setattr(admission, "_SLOT_WAIT_SECONDS", _SHORT_WAIT)
        began = time.monotonic()
        replacement = await _queued(start, "/tiles/data.roads/1/0/0.pbf")
        assert not replacement.done()
        assert quota.locked()
        response = await asyncio.wait_for(replacement, _HANG_GUARD)
        assert time.monotonic() - began >= _SHORT_WAIT * 0.9
        assert response.status_code == 429
    finally:
        release.set()
    assert (await asyncio.wait_for(holder, _HANG_GUARD)).status_code == 204
    assert (await client.get("/tiles/data.roads/0/0/0.pbf")).status_code == 204
    assert not admission._vector_renders.slots.locked()
    assert not quota.locked()


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_render_slot_is_released_when_work_fails(serving, monkeypatch, failure):
    client, probe, _ = serving
    quota = asyncio.Semaphore(1)
    monkeypatch.setattr(tiles, "is_multi_tenant", lambda: True)
    monkeypatch.setattr(tiles, "_get_tile_serving_controls", lambda _: (quota, None))
    probe.side_effect = failure
    with pytest.raises(failure):
        await client.get("/tiles/data.roads/0/0/0.pbf")
    assert not quota.locked()
    probe.side_effect = None
    monkeypatch.setattr(
        tiles,
        "_render_tile",
        AsyncMock(return_value=b""),
    )
    assert (await client.get("/tiles/clusters/data.roads/0/0/0.pbf")).status_code == 204


@pytest.mark.parametrize(
    "waiting_prefix,other_prefix", [("", "clusters/"), ("clusters/", "")]
)
async def test_waiting_tenant_does_not_reserve_another_tenants_capacity(
    serving, monkeypatch, waiting_prefix, other_prefix
):
    from contextvars import ContextVar
    from types import SimpleNamespace

    client, probe, _ = serving
    waiting_tenant, other_tenant = str(uuid.uuid4()), str(uuid.uuid4())
    request_tenant = ContextVar("request_tenant")
    waiting_quota = asyncio.Semaphore(0)
    other_quota = asyncio.Semaphore(1)
    waiting = asyncio.Event()
    api_connections = asyncio.Semaphore(1)
    resolve_meta = tiles._resolve_dataset_meta_for_serving

    async def acquire_waiting_quota():
        waiting.set()
        return await waiting_quota.acquire()

    async def resolve(request, table_name, db, user, *seen):
        request_tenant.set(request.headers["X-Test-Tenant"])
        await api_connections.acquire()
        released = False

        async def release_connection():
            nonlocal released
            if not released:
                api_connections.release()
                released = True

        db.rollback.side_effect = release_connection
        return await resolve_meta(request, table_name, db, user, *seen)

    waiting_limiter = SimpleNamespace(
        acquire=acquire_waiting_quota, release=waiting_quota.release
    )
    monkeypatch.setattr(tiles, "_resolve_dataset_meta_for_serving", resolve)
    monkeypatch.setattr(tiles, "_require_tile_tenant_context", request_tenant.get)
    monkeypatch.setattr(tiles, "is_multi_tenant", lambda: True)
    monkeypatch.setattr(
        tiles,
        "_get_tile_serving_controls",
        lambda tenant: (
            waiting_limiter if tenant == waiting_tenant else other_quota,
            None,
        ),
    )
    monkeypatch.setattr(
        tiles,
        "_render_tile",
        AsyncMock(return_value=b""),
    )
    task = asyncio.create_task(
        client.get(
            f"/tiles/{waiting_prefix}data.roads/0/0/0.pbf",
            headers={"X-Test-Tenant": waiting_tenant},
        )
    )
    await asyncio.wait_for(waiting.wait(), _HANG_GUARD)
    try:
        assert not api_connections.locked()
        response = await asyncio.wait_for(
            client.get(
                f"/tiles/{other_prefix}data.roads/0/0/0.pbf",
                headers={"X-Test-Tenant": other_tenant},
            ),
            _HANG_GUARD,
        )
        assert response.status_code == 204
        assert probe.await_count == 1
        assert not other_quota.locked()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert waiting_quota.locked()
    waiting_quota.release()
    assert (
        await asyncio.wait_for(
            client.get(
                f"/tiles/{waiting_prefix}data.roads/0/0/0.pbf",
                headers={"X-Test-Tenant": waiting_tenant},
            ),
            _HANG_GUARD,
        )
    ).status_code == 204
    assert not waiting_quota.locked()


@pytest.mark.parametrize("max_waiters", [0, 1])
async def test_shared_capacity_rejection_returns_the_tenant_permit(
    monkeypatch, max_waiters
):
    quota = asyncio.Semaphore(1)
    budget = admission._RenderBudget(1)
    budget.max_waiters = max_waiters
    await budget.slots.acquire()
    monkeypatch.setattr(admission, "_vector_renders", budget)
    monkeypatch.setattr(admission, "_SLOT_WAIT_SECONDS", 0.01)
    with pytest.raises(tiles.HTTPException) as raised:
        async with admission.tile_render_slot(quota):
            pytest.fail("render entered a full budget")
    assert raised.value.status_code == 429
    assert not quota.locked()
    assert budget.waiters == 0
    budget.slots.release()


@pytest.fixture
def blocked_query(serving, monkeypatch):
    from unittest.mock import MagicMock
    from app.processing.tiles.service import RenderedTile

    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = MagicMock()
    monkeypatch.setattr(tiles, "get_tile_pool", lambda: pool)
    monkeypatch.setattr(tiles, "set_tenant_role_for_tile_request", AsyncMock())
    monkeypatch.setattr(admission, "_vector_renders", admission._RenderBudget(4))
    monkeypatch.setattr(admission, "_MAX_FOLLOWERS", 24)
    entered, release = asyncio.Event(), asyncio.Event()

    async def query(*args, **kwargs):
        entered.set()
        await release.wait()
        if render.return_value is None:
            raise TimeoutError
        return RenderedTile(b"sample", True)

    render = AsyncMock(side_effect=query)
    monkeypatch.setattr(tiles, "get_tile", render)
    monkeypatch.setattr(tiles, "get_cluster_tile", render)
    return render, entered, release


@pytest.mark.parametrize("prefix", ["", "clusters/"])
@pytest.mark.parametrize("clients", [10, 20])
async def test_identical_misses_share_only_rendered_bytes(
    serving, blocked_query, prefix, clients
):
    client, probe, cache = serving
    render, entered, release = blocked_query
    url = f"/tiles/{prefix}data.roads/0/0/0.pbf"
    leader = asyncio.create_task(client.get(url))
    await asyncio.wait_for(entered.wait(), _HANG_GUARD)
    followers = [
        asyncio.create_task(
            client.get(url, headers={"If-None-Match": "*"} if i == 0 else {})
        )
        for i in range(clients - 1)
    ]
    try:
        async with asyncio.timeout(_HANG_GUARD):
            while tiles._authorize_vector_tile_request.await_count < clients:
                # test-wait: let every caller finish its own authorization
                await asyncio.sleep(0)
        assert probe.await_count == 1
    finally:
        release.set()
        responses = await asyncio.gather(leader, *followers)
    assert render.await_count == 1
    assert probe.await_count == clients
    cache.set.assert_awaited_once()
    assert responses[1].status_code == 304
    for response in responses:
        assert response.headers["etag"] == responses[0].headers["etag"]
        assert response.headers["X-GeoLens-Tile-Sampled"] == "true"
        if response is not responses[1]:
            assert response.status_code == 200
            assert response.content == b"sample"


@pytest.mark.parametrize("prefix", ["", "clusters/"])
async def test_cache_filled_during_admission_skips_render(
    serving, blocked_query, prefix
):
    client, probe, cache = serving
    render, _, release = blocked_query
    release.set()
    cache.get.side_effect = [None, b""]
    response = await client.get(f"/tiles/{prefix}data.roads/0/0/0.pbf")
    assert response.status_code == 204
    assert "content-encoding" not in response.headers
    probe.assert_awaited_once()
    render.assert_not_awaited()
    cache.set.assert_not_awaited()


async def _waiting_for_bytes(client, url):
    task = asyncio.create_task(client.get(url))
    async with asyncio.timeout(_HANG_GUARD):
        while admission._followers == 0 and not task.done():
            # test-wait: let the follower join the pending render
            await asyncio.sleep(0)
    assert not task.done()
    return task


@pytest.mark.parametrize("prefix", ["", "clusters/"])
async def test_follower_outwaits_slot_admission_for_a_slow_render(
    serving, blocked_query, monkeypatch, prefix
):
    client, probe, _ = serving
    render, entered, release = blocked_query
    monkeypatch.setattr(admission, "_vector_renders", admission._RenderBudget(1))
    monkeypatch.setattr(admission, "_SLOT_WAIT_SECONDS", 0.05)
    url = f"/tiles/{prefix}data.roads/0/0/0.pbf"
    leader = asyncio.create_task(client.get(url))
    await asyncio.wait_for(entered.wait(), _HANG_GUARD)
    follower = await _waiting_for_bytes(client, url)
    try:
        # A distinct miss must exhaust its slot wait while the render is in flight.
        other = await asyncio.wait_for(
            client.get(f"/tiles/{prefix}data.roads/1/0/0.pbf"), _HANG_GUARD
        )
        assert other.status_code == 429
        assert other.headers["Retry-After"] == "2"
    finally:
        release.set()
        responses = await asyncio.gather(leader, follower)
    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].content == responses[1].content == b"sample"
    render.assert_awaited_once()
    assert probe.await_count == 2


async def test_follower_times_out_without_cancelling_the_render(
    serving, blocked_query, monkeypatch
):
    from app.processing.tiles import pool

    client, _, _ = serving
    render, entered, release = blocked_query
    quota = asyncio.Semaphore(1)
    monkeypatch.setattr(tiles, "is_multi_tenant", lambda: True)
    monkeypatch.setattr(tiles, "_get_tile_serving_controls", lambda _: (quota, None))
    # Divide the test budget between tenant, slot, pool and command waits.
    monkeypatch.setattr(admission, "_SLOT_WAIT_SECONDS", _SHORT_WAIT / 4)
    monkeypatch.setattr(pool, "TILE_POOL_ACQUIRE_TIMEOUT_SECONDS", _SHORT_WAIT / 4)
    monkeypatch.setattr(pool, "TILE_POOL_COMMAND_TIMEOUT_SECONDS", _SHORT_WAIT / 4)
    url = "/tiles/data.roads/0/0/0.pbf"
    leader = asyncio.create_task(client.get(url))
    await asyncio.wait_for(entered.wait(), _HANG_GUARD)
    try:
        began = time.monotonic()
        response = await asyncio.wait_for(client.get(url), _HANG_GUARD)
        assert time.monotonic() - began >= _SHORT_WAIT * 0.9
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "2"
        assert quota.locked()
        assert admission._followers == 0
    finally:
        release.set()
        result = await leader
    assert result.status_code == 200
    assert not quota.locked()
    render.assert_awaited_once()


async def test_follower_cap_cancellation_and_registration(
    serving, blocked_query, monkeypatch
):
    client, probe, _ = serving
    render, entered, release = blocked_query
    monkeypatch.setattr(admission, "_MAX_FOLLOWERS", 1)
    url = "/tiles/data.roads/0/0/0.pbf"
    leader = asyncio.create_task(client.get(url))
    await asyncio.wait_for(entered.wait(), _HANG_GUARD)
    try:
        follower = await _waiting_for_bytes(client, url)
        refused = await client.get(url)
        assert refused.status_code == 429
        follower.cancel()
        with pytest.raises(asyncio.CancelledError):
            await follower
        retry = await _waiting_for_bytes(client, url)
        probe.side_effect = tiles.HTTPException(status_code=404)
    finally:
        release.set()
    assert (await leader).status_code == 200
    assert (await retry).status_code == 404
    render.assert_awaited_once()


@pytest.mark.parametrize("cancel", [True, False])
async def test_failed_renderer_does_not_poison_retry(serving, blocked_query, cancel):
    client, _, _ = serving
    render, entered, release = blocked_query
    url = "/tiles/clusters/data.roads/0/0/0.pbf"
    leader = asyncio.create_task(client.get(url))
    await asyncio.wait_for(entered.wait(), _HANG_GUARD)
    follower = await _waiting_for_bytes(client, url)
    if cancel:
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
    else:
        render.return_value = None
        release.set()
        assert (await leader).status_code == 503
    assert (await follower).status_code == 429
    render.side_effect = None
    render.return_value = None
    assert (await client.get(url)).status_code == 204
    assert render.await_count == 2


@pytest.mark.parametrize(
    "variant",
    ["columns", "publication", "content", "scope", "radius", "tenant", "coordinate"],
)
async def test_distinct_misses_render_independently(
    serving, blocked_query, variant, monkeypatch
):
    client, _, _ = serving
    render, entered, release = blocked_query
    resolve = tiles._resolve_dataset_meta_for_serving
    resolve.return_value = resolve.return_value._replace(
        column_info=[{"name": "cost", "type": "integer"}]
    )
    url = "/tiles/clusters/data.roads/0/0/0.pbf"
    leader = asyncio.create_task(client.get(url))
    await asyncio.wait_for(entered.wait(), _HANG_GUARD)
    try:
        if variant == "publication":
            resolve.return_value = resolve.return_value._replace(publication_version=2)
        if variant == "content":
            resolve.return_value = resolve.return_value._replace(tile_cache_version=2)
        if variant == "scope":
            tiles._authorize_vector_tile_request.return_value = "private"
        if variant == "tenant":
            monkeypatch.setattr(
                tiles, "_require_tile_tenant_context", lambda: str(uuid.uuid4())
            )
        if variant == "coordinate":
            url = "/tiles/clusters/data.roads/1/0/0.pbf"
        url += {"columns": "?cols=cost", "radius": "?cluster_radius=8"}.get(variant, "")
        second = asyncio.create_task(client.get(url))
        async with asyncio.timeout(_HANG_GUARD):
            while (
                render.await_count < 2
                and admission._followers == 0
                and not second.done()
            ):
                # test-wait: let the second request reach admission
                await asyncio.sleep(0)
    finally:
        release.set()
        responses = await asyncio.gather(leader, second)
    assert [r.status_code for r in responses] == [200, 200]
    assert render.await_count == 2


@pytest.mark.parametrize("kind", PROVIDER_KINDS)
@pytest.mark.parametrize("fill", [True, False])
async def test_internal_recheck_does_not_count_as_a_second_lookup(
    serving, monkeypatch, kind, fill
):
    client, probe, _ = serving
    path = "/tiles/data.roads/0/0/0.pbf"
    misses = tile_cache_misses.labels(table_name="roads")
    before = misses._value.get()
    hits = _hits("roads")
    async with _provider(kind) as cache:
        monkeypatch.setattr(tiles, "get_tile_cache", lambda: cache)
        monkeypatch.setattr(tiles, "_render_tile", AsyncMock(return_value=b""))

        async def populate_during_admission(*args, **kwargs):
            meta = kwargs["snapshot"]
            key = tiles.tile_cache_key("roads", meta.dataset_id, 1, 1, None)
            await cache.set(key, 0, 0, 0, b"", ttl=60)

        if fill:
            probe.side_effect = populate_during_admission
        assert (await client.get(path)).status_code == 204
        assert misses._value.get() == before + 1
        assert _hits("roads") == hits
        assert (await client.get(path)).status_code == 204
        assert misses._value.get() == before + 1
        assert _hits("roads") == hits + 1


@pytest.mark.parametrize("prefix", ["", "clusters/"])
async def test_retry_rechecks_a_snapshot_repopulated_with_old_bytes(serving, prefix):
    client, probe, cache = serving
    probe.side_effect = tiles._SnapshotOutdated(1)
    cache.get.side_effect = [None, b""]
    response = await client.get(f"/tiles/{prefix}data.roads/0/0/0.pbf")
    assert response.status_code == 429
    assert probe.await_count == 2
