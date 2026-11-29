"""A tile request serves the dataset's current tile column list and columns once an edit commits, whatever the worker's snapshot held."""

from __future__ import annotations

import uuid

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
