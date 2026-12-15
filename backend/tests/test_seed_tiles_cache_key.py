"""A tile the seeder caches is the entry the tile route reads, and goes stale with it."""

import sys
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.platform.cache.tile_cache import InMemoryTileCacheProvider
from app.processing.tiles import pool as pool_module
from app.processing.tiles import router as tile_router
from app.processing.tiles import service as tile_service
from app.processing.tiles.cache_key import tile_cache_key
from app.processing.tiles.service import RenderedTile, get_tile
from scripts import seed_tiles
from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.usefixtures("_init_tile_pool_for_tests")

_COLUMNS = [{"name": "name", "type": "character varying"}]


async def _public_point_dataset(session):
    table = f"seedkey_{uuid.uuid4().hex[:10]}"
    dataset = await create_dataset(
        session,
        created_by=await get_user_id(session, "admin"),
        table_name=table,
        record_type="vector_dataset",
        geometry_type="Point",
        feature_count=1,
        column_info=_COLUMNS,
        spatial_extent_wkt="POLYGON((-75 40, -73 40, -73 41, -75 41, -75 40))",
    )
    await session.execute(
        text(
            f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, '
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), name text)"
        )
    )
    await session.execute(
        text(
            f'INSERT INTO "data"."{table}" (geom, geom_4326, name) VALUES '
            "(ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), "
            "ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), 'New York')"
        )
    )
    await session.commit()
    return dataset


async def _run_seeder(monkeypatch, cache, table: str) -> None:
    monkeypatch.setattr(settings, "redis_url", "redis://seeder.invalid:6379/0")
    monkeypatch.setattr(
        pool_module,
        "init_tile_pool",
        AsyncMock(return_value=pool_module.get_tile_pool()),
    )
    monkeypatch.setattr(pool_module, "close_tile_pool", AsyncMock())
    monkeypatch.setattr(
        "app.platform.cache.tile_cache.TileCacheProvider", lambda url, prefix: cache
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["seed_tiles.py", "--dataset", table, "--min-zoom", "0", "--max-zoom", "0"],
    )
    await seed_tiles.main()


async def _drop_table(session, table: str) -> None:
    await session.execute(text(f'DROP TABLE IF EXISTS "data"."{table}"'))
    await session.commit()


async def test_a_seeded_tile_is_served_without_rendering(
    client: AsyncClient, test_db_session, monkeypatch
):
    dataset = await _public_point_dataset(test_db_session)
    table = dataset.table_name
    cache = InMemoryTileCacheProvider()
    renderer = AsyncMock(side_effect=AssertionError("the tile route rendered"))
    try:
        await _run_seeder(monkeypatch, cache, table)
        rendered = await get_tile(pool_module.get_tile_pool(), table, 0, 0, 0, _COLUMNS)
        assert rendered is not None

        with (
            patch.object(tile_router, "get_tile_cache", return_value=cache),
            patch.object(tile_router, "get_tile", renderer),
        ):
            served = await client.get(f"/tiles/data.{table}/0/0/0.pbf")

        assert served.status_code == 200, served.text
        assert served.content == rendered.mvt
        renderer.assert_not_awaited()
    finally:
        tile_router._evict_dataset_meta(table)
        await _drop_table(test_db_session, table)


async def test_a_seeded_sampled_tile_is_served_as_sampled(
    client: AsyncClient, test_db_session, monkeypatch
):
    dataset = await _public_point_dataset(test_db_session)
    table = dataset.table_name
    await test_db_session.execute(
        text(
            f'INSERT INTO "data"."{table}" (geom_4326) '
            "SELECT ST_SetSRID(ST_MakePoint(-74.0 + g / 10.0, 40.7), 4326) "
            "FROM generate_series(1, 3) AS g"
        )
    )
    await test_db_session.commit()
    monkeypatch.setattr(tile_service, "_TILE_FEATURE_LIMIT", 1)
    cache = InMemoryTileCacheProvider()
    renderer = AsyncMock(side_effect=AssertionError("the tile route rendered"))
    try:
        await _run_seeder(monkeypatch, cache, table)
        with (
            patch.object(tile_router, "get_tile_cache", return_value=cache),
            patch.object(tile_router, "get_tile", renderer),
        ):
            served = await client.get(f"/tiles/data.{table}/0/0/0.pbf")

        assert served.status_code == 200, served.text
        assert served.headers.get("X-GeoLens-Tile-Sampled") == "true"
    finally:
        tile_router._evict_dataset_meta(table)
        await _drop_table(test_db_session, table)


async def test_a_seeded_tile_is_not_served_after_the_publication_changes(
    client: AsyncClient, test_db_session, monkeypatch
):
    dataset = await _public_point_dataset(test_db_session)
    table = dataset.table_name
    cache = InMemoryTileCacheProvider()
    renderer = AsyncMock(
        return_value=RenderedTile(b"rendered after the transition", sampled=False)
    )
    try:
        await _run_seeder(monkeypatch, cache, table)
        await test_db_session.execute(
            text(
                "UPDATE catalog.datasets SET publication_version = "
                "publication_version + 1 WHERE id = :id"
            ),
            {"id": dataset.id},
        )
        await test_db_session.commit()
        tile_router._evict_dataset_meta(table)

        with (
            patch.object(tile_router, "get_tile_cache", return_value=cache),
            patch.object(tile_router, "get_tile", renderer),
        ):
            served = await client.get(f"/tiles/data.{table}/0/0/0.pbf")

        assert served.status_code == 200, served.text
        assert served.content == b"rendered after the transition"
        renderer.assert_awaited_once()
    finally:
        tile_router._evict_dataset_meta(table)
        await _drop_table(test_db_session, table)


async def _seed_tiles(cache, dataset, tiles):
    return await seed_tiles._seed_dataset(
        pool=pool_module.get_tile_pool(),
        cache=cache,
        dataset_id=dataset.id,
        table_name=dataset.table_name,
        publication_version=0,
        tile_cache_version=1,
        columns=_COLUMNS,
        tile_columns=None,
        cache_ttl=60,
        all_tiles=tiles,
        concurrency=1,
        dry_run=False,
    )


async def test_a_dataset_deleted_during_seeding_gets_no_cache_entry(
    test_db_session,
):
    dataset = await _public_point_dataset(test_db_session)
    table = dataset.table_name
    cache = InMemoryTileCacheProvider()
    key = tile_cache_key(table, dataset.id, 0, 1, None)
    try:
        await test_db_session.execute(
            text("DELETE FROM catalog.datasets WHERE id = :id"), {"id": dataset.id}
        )
        await test_db_session.commit()

        seeded, errors = await _seed_tiles(cache, dataset, [(0, 0, 0)])

        assert (seeded, errors) == (0, 1)
        assert await cache.get(key, 0, 0, 0) is None
    finally:
        await _drop_table(test_db_session, table)


@pytest.mark.parametrize("column", ["tile_cache_version", "publication_version"])
async def test_seeding_stops_when_the_dataset_changes_generation(
    test_db_session, capsys, column
):
    dataset = await _public_point_dataset(test_db_session)
    table = dataset.table_name
    key = tile_cache_key(table, dataset.id, 0, 1, None)
    tiles = [(1, 0, 0), (1, 1, 0), (1, 0, 1), (1, 1, 1), (0, 0, 0)]

    class _ChangesTheDatasetAfterTwoWrites(InMemoryTileCacheProvider):
        writes = 0

        async def set(self, *args, **kwargs):
            await super().set(*args, **kwargs)
            self.writes += 1
            if self.writes == 2:
                await test_db_session.execute(
                    text(
                        f"UPDATE catalog.datasets SET {column} = {column} + 1 "
                        "WHERE id = :id"
                    ),
                    {"id": dataset.id},
                )
                await test_db_session.commit()

    cache = _ChangesTheDatasetAfterTwoWrites()
    try:
        seeded, errors = await _seed_tiles(cache, dataset, tiles)

        assert (seeded, errors) == (2, 3)
        assert cache.writes == 2
        for z, x, y in tiles[2:]:
            assert await cache.get(key, z, x, y) is None
        assert "Stopped" in capsys.readouterr().out
    finally:
        await _drop_table(test_db_session, table)


async def test_a_dataset_replaced_while_its_tile_renders_is_not_cached(
    test_db_session, monkeypatch
):
    dataset = await _public_point_dataset(test_db_session)
    table = dataset.table_name
    cache = InMemoryTileCacheProvider()
    key = tile_cache_key(table, dataset.id, 0, 1, None)
    render_tile = tile_service.get_tile

    async def render_after_the_dataset_is_deleted(*args, **kwargs):
        await test_db_session.execute(
            text("DELETE FROM catalog.datasets WHERE id = :id"), {"id": dataset.id}
        )
        await test_db_session.commit()
        return await render_tile(*args, **kwargs)

    monkeypatch.setattr(tile_service, "get_tile", render_after_the_dataset_is_deleted)
    try:
        seeded, errors = await _seed_tiles(cache, dataset, [(0, 0, 0)])

        assert (seeded, errors) == (0, 1)
        assert await cache.get(key, 0, 0, 0) is None
    finally:
        await _drop_table(test_db_session, table)


async def test_a_seeded_tile_renders_as_the_tile_reader_role(
    test_db_session, monkeypatch
):
    dataset = await _public_point_dataset(test_db_session)
    cache = InMemoryTileCacheProvider()
    render_tile = tile_service.get_tile
    render_roles: list[str] = []

    async def render_and_record_role(pool, *args, **kwargs):
        executor = kwargs.get("conn") or pool
        render_roles.append(await executor.fetchval("SELECT current_user"))
        return await render_tile(pool, *args, **kwargs)

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: False)
    monkeypatch.setattr(tile_service, "get_tile", render_and_record_role)
    try:
        seeded, errors = await _seed_tiles(cache, dataset, [(0, 0, 0)])

        assert (seeded, errors) == (1, 0)
        assert render_roles == ["geolens_reader"]
    finally:
        await _drop_table(test_db_session, dataset.table_name)


@pytest.mark.parametrize("prefix", ["", "clusters/"])
@pytest.mark.parametrize("fail_advance", [False, True])
async def test_zero_lifetime_bypasses_warm_and_cold_tiles(
    client, admin_auth_header, test_db_session, monkeypatch, prefix, fail_advance
):
    from app.core.persistent_config import TILE_CACHE_TTL
    from app.platform.cache import fenced_cache_key
    from app.platform.cache.memory import InMemoryCacheProvider

    tile_worker = InMemoryCacheProvider()

    async def get_from_other_worker(url):
        with patch(
            "app.core.persistent_config._get_cache_safe", return_value=tile_worker
        ):
            return await client.get(url)

    dataset = await _public_point_dataset(test_db_session)
    table = dataset.table_name
    cache = InMemoryTileCacheProvider()
    monkeypatch.setattr(tile_router, "get_tile_cache", lambda: cache)
    monkeypatch.setattr(cache, "get", AsyncMock(wraps=cache.get))
    monkeypatch.setattr(cache, "set", AsyncMock(wraps=cache.set))
    path = f"/tiles/{prefix}data.{table}/0/0/0.pbf"

    async def set_ttl(value):
        updated = await client.put(
            "/settings/",
            json={"settings": {"tile_cache_ttl": value}},
            headers=admin_auth_header,
        )
        assert updated.status_code == 200, updated.text

    try:
        await set_ttl(17)
        assert (await get_from_other_worker(path)).status_code == 200
        assert cache.set.await_args.kwargs["ttl"] == 17
        if fail_advance:
            # The writer's fallback eviction cannot reach a different worker's memory.
            key = await fenced_cache_key(
                test_db_session,
                "settings",
                "config:tile_cache_ttl",
                tenant_scoped=False,
            )
            assert key is not None
            await tile_worker.set(key, 17, ttl=60)
            with patch(
                "app.core.persistent_config.advance_cache_generation",
                return_value=False,
            ) as advance:
                await set_ttl(0)
            advance.assert_awaited_once_with("settings")
        else:
            await set_ttl(0)
        cache.get.reset_mock()
        cache.set.reset_mock()
        for url in [path, f"/tiles/{prefix}data.{table}/12/0/0.pbf"]:
            response = await get_from_other_worker(url)
            assert response.status_code in (200, 204)
            assert response.headers["cache-control"] == "no-store"
        if not prefix:
            await _run_seeder(monkeypatch, cache, table)
        cache.get.assert_not_awaited()
        cache.set.assert_not_awaited()
        state = await client.get("/admin/infrastructure/", headers=admin_auth_header)
        assert state.json()["config"]["tile_cache_ttl"] == 0
    finally:
        await TILE_CACHE_TTL.reset(test_db_session)
        tile_router._evict_dataset_meta(table)
        await _drop_table(test_db_session, table)


@pytest.mark.parametrize("prefix", ["", "clusters/"])
@pytest.mark.parametrize("ttl", [0, 13])
async def test_dataset_lifetime_precedes_global(
    client, test_db_session, monkeypatch, prefix, ttl
):
    dataset = await _public_point_dataset(test_db_session)
    dataset.tile_cache_ttl = ttl
    await test_db_session.commit()
    table = dataset.table_name
    cache = InMemoryTileCacheProvider()
    monkeypatch.setattr(tile_router, "get_tile_cache", lambda: cache)
    monkeypatch.setattr(cache, "get", AsyncMock(wraps=cache.get))
    monkeypatch.setattr(cache, "set", AsyncMock(wraps=cache.set))
    try:
        response = await client.get(f"/tiles/{prefix}data.{table}/0/0/0.pbf")
        assert response.status_code == 200
        if ttl:
            assert cache.set.await_args.kwargs["ttl"] == ttl
            assert f"max-age={ttl}" in response.headers["cache-control"]
        else:
            assert response.headers["cache-control"] == "no-store"
            cache.get.assert_not_awaited()
            cache.set.assert_not_awaited()
    finally:
        tile_router._evict_dataset_meta(table)
        await _drop_table(test_db_session, table)
