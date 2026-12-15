"""Restoring a catalog must isolate its Redis entries even if every counter repeats."""

import uuid

import fakeredis.aioredis
import pytest
from sqlalchemy import text

from app.core.config import settings
from app.platform.cache import provider
from app.processing.tiles import router as tile_router
from tests.test_tile_cache_content_key_2290 import TILE_ROUTES, _drop_table, _seed


@pytest.fixture
async def retained_store(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis()
    monkeypatch.setattr(settings, "redis_url", "redis://cache.invalid")
    monkeypatch.setattr(provider, "_cache_provider", None)
    monkeypatch.setattr(provider, "_cache_prefix", "")
    monkeypatch.setattr(provider, "_tile_cache", None)
    monkeypatch.setattr("redis.asyncio.from_url", lambda *args, **kwargs: redis)
    try:
        yield redis
    finally:
        await redis.aclose()


async def _boot():
    prefix = await provider.shared_cache_prefix()
    provider.init_cache(prefix=prefix)
    provider.init_tile_cache(prefix=prefix)
    return provider.get_cache(), provider.get_tile_cache()


async def _rotate(session):
    await session.execute(
        text("""
        UPDATE catalog.cache_generations
        SET generation = (floor(random() * 4611686018427387904))::bigint
        WHERE name = 'deployment'
    """)
    )
    await session.commit()


@pytest.mark.usefixtures("_init_tile_pool_for_tests")
@pytest.mark.parametrize("route", TILE_ROUTES)
async def test_restored_tiles_match_fresh_render_at_same_version(
    client, test_db_session, tmp_path, retained_store, route
):
    db = test_db_session
    _, dataset, _ = await _seed(db, tmp_path)
    table = dataset.table_name
    url = route.format(table=table)

    async def edit(x):
        await db.execute(
            text(
                f'UPDATE "data"."{table}" SET geom = ST_SetSRID(ST_MakePoint(:x, 40), 4326), geom_4326 = ST_SetSRID(ST_MakePoint(:x, 40), 4326)'
            ),
            {"x": x},
        )
        await db.execute(
            text(
                "UPDATE catalog.datasets SET tile_cache_version = tile_cache_version + 1 WHERE id = :id"
            ),
            {"id": dataset.id},
        )
        await db.commit()
        tile_router._evict_dataset_meta(table)

    async def render():
        response = await client.get(url)
        assert response.status_code == 200
        return response.content

    try:
        await _boot()
        await edit(-70)
        first = await render()
        assert await retained_store.keys("*tile:*")
        await db.execute(
            text("UPDATE catalog.datasets SET tile_cache_version = 1 WHERE id = :id"),
            {"id": dataset.id},
        )
        await _rotate(db)
        await _boot()
        await edit(45)
        restored = await render()
        provider._tile_cache = None
        tile_router._evict_dataset_meta(table)
        fresh = await render()
        assert first != fresh
        assert restored == fresh
    finally:
        tile_router._evict_dataset_meta(table)
        await _drop_table(db, table)


async def test_restore_isolates_reads_and_invalidations(
    test_db_session, retained_store
):
    await retained_store.set("other", "keep")
    old, old_tiles = await _boot()
    await old.set("catalog:x:g1", "old")
    await old.set_if_absent("auth", True, security=True)
    table = uuid.uuid4().hex
    await old_tiles.set(table, 0, 0, 0, b"old", ttl=60)
    await _rotate(test_db_session)
    new, new_tiles = await _boot()
    assert await new.get("catalog:x:g1") is None
    assert await new.get("auth", security=True) is None
    await new.set_authoritative("auth", False)
    await new.set("catalog:x:g1", "new")
    assert await new.get("catalog:x:g1") == "new"
    assert await new.compare_and_set("catalog:x:g1", "new", "changed")
    assert await new.compare_and_delete("catalog:x:g1", "changed")
    await new.set("catalog:x:g1", "again")
    assert await new.delete_pattern("catalog:*")
    assert await new.get("catalog:x:g1") is None
    assert await new_tiles.invalidate_table(table)
    assert await new_tiles.generation(table) != await old_tiles.generation(table)
    assert await old.get("catalog:x:g1") == "old"
    assert await old.get("auth", security=True) is True
    assert await old_tiles.get(table, 0, 0, 0) == b"old"
    assert await retained_store.get("other") == b"keep"


async def test_cached_exports_keep_range_history_but_cannot_reuse_restored_bytes(
    test_db_session, monkeypatch
):
    from app.processing.export.artifact_cache import selection_key

    monkeypatch.setattr(provider, "_cache_prefix", "")
    monkeypatch.setattr(provider, "_cache_provider", None)
    monkeypatch.setattr(settings, "redis_url", None)
    dataset_id = uuid.uuid4()

    async def selection():
        provider.init_cache(prefix=await provider.shared_cache_prefix())
        return selection_key(
            dataset_id=dataset_id,
            table_name="roads",
            dataset_title="Roads",
            tile_cache_version=2,
            format_key="csv",
            target_crs=None,
            bbox=None,
            where=None,
            exporter_version="1",
        )

    before = await selection()
    assert await selection() == before
    await _rotate(test_db_session)
    after = await selection()
    assert before.split("/")[0] == after.split("/")[0]
    assert before != after
