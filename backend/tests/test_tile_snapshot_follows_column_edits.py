"""A tile request serves the dataset's current tile column list and columns once an edit commits, whatever the worker's snapshot held."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.cache import provider as cache_provider
from app.platform.cache.tile_cache import InMemoryTileCacheProvider, TileCacheProvider
from app.processing.tiles import router as tile_router

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("_init_tile_pool_for_tests"),
]


@pytest.fixture(autouse=True)
def _restore_dataset_cache():
    with tile_router._dataset_cache_lock:
        before = dict(tile_router._dataset_cache)
    yield
    with tile_router._dataset_cache_lock:
        tile_router._dataset_cache.clear()
        tile_router._dataset_cache.update(before)


@pytest.fixture
async def shared_tile_cache(request, monkeypatch):
    """The tile cache every worker shares: Redis unless the test asks for memory."""
    kind = getattr(request, "param", "redis")
    if kind == "redis":
        cache = TileCacheProvider.__new__(TileCacheProvider)
        cache._client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    else:
        cache = InMemoryTileCacheProvider()
    monkeypatch.setattr(cache_provider, "_tile_cache", cache)
    try:
        yield cache
    finally:
        if kind == "redis":
            await cache._client.aclose()


@pytest.fixture
async def layer(
    client: AsyncClient, admin_auth_header: dict, test_db_session, shared_tile_cache
):
    """A layer holding one point, with columns ``shown`` and ``hidden`` both listed."""
    created = await client.post(
        "/layers/",
        json={
            "title": f"Snapshot {uuid.uuid4().hex[:6]}",
            "geometry_type": "Point",
            "columns": [
                {"name": "shown", "type": "text"},
                {"name": "hidden", "type": "text"},
            ],
        },
        headers=admin_auth_header,
    )
    assert created.status_code == 201, created.text
    dataset_id = created.json()["id"]
    table_name = (
        await test_db_session.execute(
            text("SELECT table_name FROM catalog.datasets WHERE id = :id"),
            {"id": dataset_id},
        )
    ).scalar_one()
    await test_db_session.execute(
        text(
            f'INSERT INTO data."{table_name}" (shown, hidden, geom, geom_4326) '  # noqa: S608
            "VALUES ('alpha_value', 'bravo_value', "
            "ST_SetSRID(ST_MakePoint(10, 10), 4326), "
            "ST_SetSRID(ST_MakePoint(10, 10), 4326))"
        )
    )
    await test_db_session.commit()
    await _patch_tile_columns(
        client, admin_auth_header, dataset_id, ["shown", "hidden"]
    )
    return dataset_id, table_name


async def _patch_tile_columns(client, headers, dataset_id, columns):
    response = await client.patch(
        f"/datasets/{dataset_id}", json={"tile_columns": columns}, headers=headers
    )
    assert response.status_code == 200, response.text


def _cached_snapshot(table_name: str):
    with tile_router._dataset_cache_lock:
        entry = tile_router._dataset_cache.get(table_name)
    return None if entry is None else entry[1]


def _cached_tile_columns(table_name: str):
    snapshot = _cached_snapshot(table_name)
    return None if snapshot is None else snapshot.tile_columns


async def _dump_tiles(cache) -> dict:
    if isinstance(cache, InMemoryTileCacheProvider):
        return dict(cache._cache)
    keys = await cache._client.keys("tile:*")
    return {key: await cache._client.get(key) for key in keys}


async def _restore_tiles(cache, tiles: dict) -> None:
    if isinstance(cache, InMemoryTileCacheProvider):
        cache._cache.update(tiles)
        return
    for key, value in tiles.items():
        await cache._client.set(key, value)


async def _cached_tile_keys(cache) -> list[str]:
    if isinstance(cache, InMemoryTileCacheProvider):
        return list(cache._cache)
    return [key.decode() for key in await cache._client.keys("tile:*")]


@pytest.fixture(params=["bearer", "embed_token"])
async def tile_headers(request, admin_auth_header, embed_headers, layer):
    if request.param == "bearer":
        return admin_auth_header
    return await embed_headers(layer[0])


async def _tile(client: AsyncClient, table_name: str, headers: dict) -> bytes:
    response = await client.get(f"/tiles/data.{table_name}/0/0/0.pbf", headers=headers)
    assert response.status_code == 200, response.text
    return response.content


@pytest.mark.parametrize("shared_tile_cache", ["redis", "memory"], indirect=True)
async def test_bytes_rendered_across_an_edit_are_not_served_after_it(
    client: AsyncClient,
    admin_auth_header: dict,
    layer,
    shared_tile_cache,
    monkeypatch,
):
    """A tile built from the old list and stored after the edit's purge is never served."""
    dataset_id, table_name = layer
    render = tile_router.get_tile
    old_version: list[int] = []

    async def render_across_an_edit(*args, **kwargs):
        tile = await render(*args, **kwargs)
        if not old_version:
            old_version.append(_cached_snapshot(table_name).tile_cache_version)
            await _patch_tile_columns(client, admin_auth_header, dataset_id, ["shown"])
        return tile

    monkeypatch.setattr(tile_router, "get_tile", render_across_an_edit)

    in_flight = await _tile(client, table_name, admin_auth_header)
    assert b"bravo_value" in in_flight
    assert any(
        f":v{old_version[0]}:" in key
        for key in await _cached_tile_keys(shared_tile_cache)
    ), "the in-flight request should have stored its bytes after the purge"

    later = await _tile(client, table_name, admin_auth_header)
    assert b"alpha_value" in later
    assert b"bravo_value" not in later


async def test_a_column_taken_off_the_list_leaves_the_next_tile(
    client: AsyncClient, admin_auth_header: dict, layer, tile_headers: dict
):
    """Another worker's purge reaches this worker's snapshot through the shared cache."""
    dataset_id, table_name = layer
    assert b"bravo_value" in await _tile(client, table_name, tile_headers)

    await _patch_tile_columns(client, admin_auth_header, dataset_id, ["shown"])
    assert _cached_tile_columns(table_name) == ["shown", "hidden"], (
        "the edit evicted this process's snapshot, so the request below would "
        "not show what a worker that did not serve the edit does"
    )

    tile = await _tile(client, table_name, tile_headers)
    assert b"alpha_value" in tile
    assert b"bravo_value" not in tile
    assert _cached_tile_columns(table_name) == ["shown"]


async def test_a_column_put_on_the_list_reaches_the_next_tile(
    client: AsyncClient, admin_auth_header: dict, layer
):
    dataset_id, table_name = layer
    await _patch_tile_columns(client, admin_auth_header, dataset_id, ["shown"])
    assert b"bravo_value" not in await _tile(client, table_name, admin_auth_header)

    await _patch_tile_columns(
        client, admin_auth_header, dataset_id, ["shown", "hidden"]
    )
    assert _cached_tile_columns(table_name) == ["shown"]

    assert b"bravo_value" in await _tile(client, table_name, admin_auth_header)


async def test_a_cluster_tile_follows_the_list_too(
    client: AsyncClient, admin_auth_header: dict, layer
):
    """Points stay unclustered past ``cluster_max_zoom`` and carry the listed columns."""
    dataset_id, table_name = layer
    url = (
        f"/tiles/clusters/data.{table_name}/1/1/0.pbf"
        "?cluster_max_zoom=0&cols=shown,hidden"
    )

    first = await client.get(url, headers=admin_auth_header)
    assert first.status_code == 200, first.text
    assert b"bravo_value" in first.content

    await _patch_tile_columns(client, admin_auth_header, dataset_id, ["shown"])
    assert _cached_tile_columns(table_name) == ["shown", "hidden"]

    second = await client.get(url, headers=admin_auth_header)
    assert second.status_code == 200, second.text
    assert b"alpha_value" in second.content
    assert b"bravo_value" not in second.content


@pytest.mark.parametrize("operation", ["rename", "drop"])
async def test_a_column_edit_reaches_the_next_tile(
    client: AsyncClient,
    admin_auth_header: dict,
    layer,
    test_db_session: AsyncSession,
    operation: str,
):
    """A rename or drop changes the columns a cached snapshot would still name."""
    dataset_id, table_name = layer
    assert b"hidden" in await _tile(client, table_name, admin_auth_header)

    if operation == "rename":
        edited = await client.patch(
            f"/layers/{dataset_id}/columns/hidden/name",
            json={"new_name": "renamed"},
            headers=admin_auth_header,
        )
    else:
        edited = await client.delete(
            f"/layers/{dataset_id}/columns/hidden", headers=admin_auth_header
        )
    assert edited.status_code in (200, 204), edited.text
    assert _cached_tile_columns(table_name) == ["shown", "hidden"]

    tile = await _tile(client, table_name, admin_auth_header)
    assert b"hidden" not in tile
    assert (b"renamed" in tile) == (b"bravo_value" in tile) == (operation == "rename")
    assert _cached_tile_columns(table_name) == (
        ["shown", "renamed"] if operation == "rename" else ["shown"]
    )


@pytest.mark.parametrize("shared_tile_cache", ["redis", "memory"], indirect=True)
async def test_a_snapshot_read_across_an_edit_is_not_served_after_it(
    client: AsyncClient,
    admin_auth_header: dict,
    layer,
    shared_tile_cache,
    monkeypatch,
):
    """A snapshot whose row was read before an edit's commit and purge is retired by them.

    A render still running across the edit writes the old-list bytes back, so
    only the snapshot's purge generation keeps the next request off them.
    """
    dataset_id, table_name = layer
    assert b"bravo_value" in await _tile(client, table_name, admin_auth_header)
    old_tiles = await _dump_tiles(shared_tile_cache)
    tile_router._evict_dataset_meta(table_name)
    read_row = tile_router._read_dataset_meta
    edited: list[bool] = []

    async def read_row_across_an_edit(*args, **kwargs):
        meta = await read_row(*args, **kwargs)
        if not edited:
            edited.append(True)
            await _patch_tile_columns(client, admin_auth_header, dataset_id, ["shown"])
            await _restore_tiles(shared_tile_cache, old_tiles)
        return meta

    monkeypatch.setattr(tile_router, "_read_dataset_meta", read_row_across_an_edit)

    in_flight = await client.get(
        f"/tiles/data.{table_name}/0/0/0.pbf", headers=admin_auth_header
    )
    assert in_flight.status_code == 200, in_flight.text
    assert edited

    later = await _tile(client, table_name, admin_auth_header)
    assert b"alpha_value" in later
    assert b"bravo_value" not in later


async def test_a_miss_checks_the_catalog_when_the_generation_is_unreadable(
    client: AsyncClient,
    admin_auth_header: dict,
    layer,
    shared_tile_cache,
    monkeypatch,
):
    """With the purge generation unreadable, a miss still renders from the new list."""
    dataset_id, table_name = layer
    assert b"bravo_value" in await _tile(client, table_name, admin_auth_header)

    await _patch_tile_columns(client, admin_auth_header, dataset_id, ["shown"])
    monkeypatch.setattr(shared_tile_cache, "generation", AsyncMock(return_value=None))

    tile = await _tile(client, table_name, admin_auth_header)
    assert b"alpha_value" in tile
    assert b"bravo_value" not in tile
    assert _cached_tile_columns(table_name) == ["shown"]


async def test_a_miss_on_a_worker_the_purge_never_reached_uses_the_new_list(
    client: AsyncClient, admin_auth_header: dict, layer, monkeypatch
):
    """Without a shared cache, a tile another worker never cached is built from the new list."""
    dataset_id, table_name = layer
    worker_b_tiles = InMemoryTileCacheProvider()
    monkeypatch.setattr(tile_router, "get_tile_cache", lambda: worker_b_tiles)
    assert b"bravo_value" in await _tile(client, table_name, admin_auth_header)

    await _patch_tile_columns(client, admin_auth_header, dataset_id, ["shown"])
    assert await worker_b_tiles.generation(table_name) == ""

    # The point at 10, 10 lies in tile 1/1/0, which worker B has not cached.
    response = await client.get(
        f"/tiles/data.{table_name}/1/1/0.pbf", headers=admin_auth_header
    )
    assert response.status_code == 200, response.text
    assert b"alpha_value" in response.content
    assert b"bravo_value" not in response.content


async def test_a_snapshot_outdated_twice_answers_retry():
    """An edit landing between the re-read and its check refuses with 429, never serves."""
    calls: list[str | None] = []

    async def serve(seen_version):
        calls.append(seen_version)
        raise tile_router._SnapshotOutdated(len(calls) + 1)

    with pytest.raises(tile_router.HTTPException) as refused:
        await tile_router._serve_on_current_snapshot(serve)

    assert refused.value.status_code == 429
    assert calls == [None, "2"]


@pytest.mark.parametrize("bulk", [False, True])
async def test_a_delete_purges_again_once_the_row_is_gone(
    client: AsyncClient,
    admin_auth_header: dict,
    layer,
    shared_tile_cache,
    test_db_session: AsyncSession,
    monkeypatch,
    bulk: bool,
):
    """The delete's last purge runs after its commit, when no worker can still read the row."""
    dataset_id, table_name = layer
    title = (
        await test_db_session.execute(
            text(
                "SELECT r.title FROM catalog.records r "
                "JOIN catalog.datasets d ON d.record_id = r.id WHERE d.id = :id"
            ),
            {"id": dataset_id},
        )
    ).scalar_one()
    purge = shared_tile_cache.invalidate_table
    row_seen_at_purge: list[bool] = []

    async def recording_purge(table: str) -> bool:
        await test_db_session.rollback()
        row = await test_db_session.execute(
            text("SELECT 1 FROM catalog.datasets WHERE id = :id"), {"id": dataset_id}
        )
        row_seen_at_purge.append(row.scalar_one_or_none() is not None)
        return await purge(table)

    monkeypatch.setattr(shared_tile_cache, "invalidate_table", recording_purge)

    if bulk:
        response = await client.post(
            "/datasets/bulk-delete/",
            json={"datasets": [{"dataset_id": dataset_id, "confirm_title": title}]},
            headers=admin_auth_header,
        )
        assert response.status_code == 200, response.text
        assert response.json()["deleted"] == 1, response.text
    else:
        response = await client.request(
            "DELETE",
            f"/datasets/{dataset_id}",
            json={"confirm_title": title},
            headers=admin_auth_header,
        )
        assert response.status_code == 204, response.text

    assert row_seen_at_purge and row_seen_at_purge[-1] is False


async def test_feature_writes_alone_never_send_a_miss_back_for_a_retry(
    client: AsyncClient, admin_auth_header: dict, layer, monkeypatch
):
    """A miss renders on its snapshot when only feature writes rolled the version since."""
    dataset_id, table_name = layer
    tile_router._evict_dataset_meta(table_name)
    read_row = tile_router._read_dataset_meta
    reads: list[int] = []

    async def read_row_then_write_a_feature(*args, **kwargs):
        meta = await read_row(*args, **kwargs)
        reads.append(meta.tile_cache_version)
        written = await client.post(
            f"/datasets/{dataset_id}/features/",
            json={
                "geometry": {"type": "Point", "coordinates": [11, 11]},
                "properties": {"shown": f"written_{len(reads)}"},
            },
            headers=admin_auth_header,
        )
        assert written.status_code == 201, written.text
        assert written.json()["tile_cache_version"] > meta.tile_cache_version
        return meta

    monkeypatch.setattr(
        tile_router, "_read_dataset_meta", read_row_then_write_a_feature
    )

    response = await client.get(
        f"/tiles/data.{table_name}/0/0/0.pbf", headers=admin_auth_header
    )
    assert response.status_code == 200, response.text
    assert b"bravo_value" in response.content
    assert len(reads) == 1, "the miss re-read its snapshot for a feature write"


async def test_an_outdated_miss_keeps_a_snapshot_already_re_read_past_it():
    """Only entries older than the version the catalog reported are evicted."""
    table = f"evict_{uuid.uuid4().hex[:8]}"

    def meta(version: int):
        return tile_router._DatasetMeta(
            dataset_id=uuid.uuid4(),
            record_id=uuid.uuid4(),
            table_name=table,
            visibility="public",
            record_status="published",
            created_by=uuid.uuid4(),
            record_type="vector_dataset",
            geometry_type="Point",
            column_info=[],
            tile_cache_ttl=30,
            tile_columns=None,
            publication_version=0,
            tile_cache_version=version,
            updated_at=None,
        )

    with tile_router._dataset_cache_lock:
        tile_router._dataset_cache[table] = (0.0, meta(5))
    tile_router._evict_outdated_dataset_meta(table, 5, 0, None)
    assert _cached_snapshot(table) is not None

    tile_router._evict_outdated_dataset_meta(table, 5, 0, "other-columns")
    assert _cached_snapshot(table) is None

    with tile_router._dataset_cache_lock:
        tile_router._dataset_cache[table] = (0.0, meta(5))
    tile_router._evict_outdated_dataset_meta(table, 6, 0, None)
    assert _cached_snapshot(table) is None


async def test_columns_changed_without_a_version_roll_reach_the_next_miss(
    client: AsyncClient,
    admin_auth_header: dict,
    layer,
    test_db_session: AsyncSession,
    monkeypatch,
):
    """A writer that changes the column facts but not the version still reaches a miss, not a 429."""
    dataset_id, table_name = layer
    worker_tiles = InMemoryTileCacheProvider()
    monkeypatch.setattr(tile_router, "get_tile_cache", lambda: worker_tiles)
    assert b"bravo_value" in await _tile(client, table_name, admin_auth_header)
    version = _cached_snapshot(table_name).tile_cache_version

    await test_db_session.execute(
        text("UPDATE catalog.datasets SET tile_columns = '{shown}' WHERE id = :id"),
        {"id": dataset_id},
    )
    await test_db_session.commit()

    # The point at 10, 10 lies in tile 1/1/0, which this worker has not cached.
    response = await client.get(
        f"/tiles/data.{table_name}/1/1/0.pbf", headers=admin_auth_header
    )
    assert response.status_code == 200, response.text
    assert b"alpha_value" in response.content
    assert b"bravo_value" not in response.content
    snapshot = _cached_snapshot(table_name)
    assert snapshot.tile_cache_version == version
    assert snapshot.tile_columns == ["shown"]
