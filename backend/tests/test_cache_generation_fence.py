"""A cached response or setting filled from data older than a committed write
is never served once the write's cache generation advance is visible, with
the in-memory store, Redis, or a store another process wrote."""

from __future__ import annotations

import json
import uuid
from datetime import date

import fakeredis.aioredis
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy
from sqlalchemy import event, text
from sqlalchemy.pool import NullPool

import app.core.db as db_module
import app.platform.cache.provider as provider_module
from app.core.config import settings
from app.core.persistent_config import ROLE_PERMISSIONS
from app.modules.auth.permissions import get_effective_permissions
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.platform.cache.memory import InMemoryCacheProvider
from app.platform.cache.tiles import invalidate_catalog_cache
from tests.factories import get_user_id
from tests.test_cross_worker_revocation_1778 import _worker

pytestmark = pytest.mark.anyio


@pytest.fixture
def writer():
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    yield engine
    engine.dispose()


@pytest.fixture(params=["memory", "redis", "two-processes"])
def stores(request, client, monkeypatch):
    """(the store requests read and fill, the store the writer invalidates)."""
    if request.param == "redis":
        shared = fakeredis.aioredis.FakeRedis(decode_responses=True)
        reader = _worker(shared)
        stores = (reader, reader)
    elif request.param == "memory":
        reader = InMemoryCacheProvider()
        stores = (reader, reader)
    else:
        stores = (InMemoryCacheProvider(), InMemoryCacheProvider())
    monkeypatch.setattr(provider_module, "_cache_provider", stores[0])
    # Lexical search reads in one snapshot; a semantic one left on by another
    # test would move to a new snapshot after its embedding wait.
    from app.core.persistent_config import SEMANTIC_SEARCH_ENABLED

    monkeypatch.setattr(SEMANTIC_SEARCH_ENABLED, "get", AsyncMock(return_value=False))
    filled: list[str] = []
    real_set = stores[0].set

    async def recording_set(key, value, *args, **kwargs):
        filled.append(key)
        return await real_set(key, value, *args, **kwargs)

    monkeypatch.setattr(stores[0], "set", recording_set)
    stores[0].filled = filled
    return stores


async def _invalidate_from(store, monkeypatch) -> None:
    """Run the writer's post-commit invalidation against ``store``."""
    with monkeypatch.context() as patched:
        patched.setattr(provider_module, "_cache_provider", store)
        assert await invalidate_catalog_cache() in (True, False)


async def _public_dataset(session, marker: str) -> Dataset:
    record = Record(
        title=f"Fenced {marker}",
        summary=f"Summary {marker}",
        record_type="raster_dataset",
        visibility="public",
        record_status="published",
        created_by=await get_user_id(session, "admin"),
        temporal_start=date(2020, 1, 1),
    )
    session.add(record)
    await session.flush()
    dataset = Dataset(
        record_id=record.id,
        table_name=f"ras_{uuid.uuid4().hex[:12]}",
        srid=4326,
        source_format="geotiff",
        source_filename=f"{marker}.tif",
    )
    session.add(dataset)
    await session.commit()
    return dataset


def _hide(writer, dataset: Dataset) -> None:
    with writer.begin() as conn:
        conn.execute(
            text("UPDATE catalog.records SET visibility = 'private' WHERE id = :id"),
            {"id": dataset.record_id},
        )


def _advance(writer, family: str) -> None:
    """Another process's post-commit advance; it deletes nothing here."""
    with writer.begin() as conn:
        conn.execute(
            text(
                "UPDATE catalog.cache_generations SET generation = generation + 1 "
                "WHERE name = :n"
            ),
            {"n": family},
        )


def _reads_generation(statement: str) -> bool:
    return (
        "catalog.cache_generations" in statement
        and statement.lstrip().upper().startswith("SELECT")
    )


async def _get_with_write_after_first_catalog_read(
    client, path: str, write, monkeypatch, *, after_release: bool
):
    """GET ``path``, committing ``write`` right after the request's first
    catalog read that follows its generation read, and, with
    ``after_release``, its release: that read has fixed the snapshot the
    response is built from."""
    from app.modules.catalog.datasets.api import feed_response

    state = {"seen": False, "released": not after_release, "fired": 0}
    release = feed_response.release_for_wait

    async def recording_release(session) -> None:
        await release(session)
        state["released"] = True

    def _hook(conn, cursor, statement, params, context, many):
        if _reads_generation(statement):
            state["seen"] = True
        elif (
            state["seen"]
            and state["released"]
            and not state["fired"]
            and "catalog.records" in statement
        ):
            state["fired"] = 1
            write()

    monkeypatch.setattr(feed_response, "release_for_wait", recording_release)
    engine = db_module.engine.sync_engine
    event.listen(engine, "after_cursor_execute", _hook)
    try:
        response = await client.get(path)
    finally:
        event.remove(engine, "after_cursor_execute", _hook)
    assert state["fired"] == 1
    return response


_PATHS = {
    "search": "/search/datasets/?q={marker}",
    "dcat-feed": "/datasets/dcat/?limit={limit}",
}


@pytest.mark.parametrize("surface", sorted(_PATHS))
async def test_a_fill_from_before_a_write_is_not_served_after_it(
    client, test_db_session, writer, stores, monkeypatch, surface
):
    marker = f"fence{uuid.uuid4().hex[:12]}"
    dataset = await _public_dataset(test_db_session, marker)
    path = _PATHS[surface].format(marker=marker, limit=9100 + uuid.uuid4().int % 800)

    def _hide_and_advance() -> None:
        _hide(writer, dataset)
        _advance(writer, "catalog")

    first = await _get_with_write_after_first_catalog_read(
        client,
        path,
        _hide_and_advance,
        monkeypatch,
        after_release=surface == "dcat-feed",
    )
    assert first.status_code == 200, first.text
    assert any(key.startswith("catalog:") for key in stores[0].filled)
    assert f"Fenced {marker}" in first.text

    second = await client.get(path)
    assert second.status_code == 200, second.text
    assert f"Fenced {marker}" not in second.text


@pytest.mark.parametrize("surface", sorted(_PATHS))
async def test_an_entry_filled_before_a_write_elsewhere_is_not_served_after_it(
    client, test_db_session, writer, stores, monkeypatch, surface
):
    marker = f"fence{uuid.uuid4().hex[:12]}"
    dataset = await _public_dataset(test_db_session, marker)
    path = _PATHS[surface].format(marker=marker, limit=9100 + uuid.uuid4().int % 800)

    first = await client.get(path)
    assert first.status_code == 200, first.text
    assert any(key.startswith("catalog:") for key in stores[0].filled)
    assert f"Fenced {marker}" in first.text
    _hide(writer, dataset)
    await _invalidate_from(stores[1], monkeypatch)

    second = await client.get(path)
    assert second.status_code == 200, second.text
    assert f"Fenced {marker}" not in second.text


async def test_a_stac_anonymous_entry_is_not_served_after_a_catalog_write(
    client, stores, monkeypatch
):
    first = await client.get("/stac/collections")
    assert first.status_code == 200, first.text
    reads: list[str] = []
    real_get = stores[0].get

    async def recording_get(key):
        value = await real_get(key)
        if "catalog:stac:collections" in key:
            reads.append("hit" if value is not None else "miss")
        return value

    await _invalidate_from(stores[1], monkeypatch)
    monkeypatch.setattr(stores[0], "get", recording_get)
    second = await client.get("/stac/collections")
    assert second.status_code == 200, second.text
    assert reads == ["miss"]


async def test_cached_collection_metadata_is_not_served_after_a_catalog_write(
    client, writer, monkeypatch
):
    from app.modules.catalog.search import cache as search_cache

    monkeypatch.setattr(search_cache, "_COLLECTION_META_CACHE", {})
    reads: list[str] = []
    real_get = search_cache.get_collection_metadata_cached

    def recording_get(key):
        value = real_get(key)
        reads.append("hit" if value is not None else "miss")
        return value

    monkeypatch.setattr(search_cache, "get_collection_metadata_cached", recording_get)
    for _ in range(2):
        assert (await client.get("/collections/datasets")).status_code == 200
    assert reads == ["miss", "hit"]

    _advance(writer, "catalog")

    assert (await client.get("/collections/datasets")).status_code == 200
    assert reads == ["miss", "hit", "miss"]


async def _viewer_may_export(session) -> bool:
    return (await get_effective_permissions(session))["viewer"]["export"]


def _revoke_viewer_export(writer) -> None:
    stored = {"viewer": {"export": False}}
    with writer.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO catalog.app_settings (key, value) VALUES (:k, CAST(:v AS jsonb)) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": ROLE_PERMISSIONS.key, "v": json.dumps(stored)},
        )
    _advance(writer, "settings")


@pytest.fixture
def restore_role_permissions(writer):
    yield
    with writer.begin() as conn:
        conn.execute(
            text("DELETE FROM catalog.app_settings WHERE key = :k"),
            {"k": ROLE_PERMISSIONS.key},
        )
    _advance(writer, "settings")


async def test_a_revoked_capability_is_not_served_from_a_cached_matrix(
    client, writer, stores, restore_role_permissions
):
    async with db_module.async_session() as session:
        assert await _viewer_may_export(session)
    _revoke_viewer_export(writer)
    async with db_module.async_session() as session:
        assert not await _viewer_may_export(session)


async def test_a_matrix_filled_from_before_a_revocation_is_not_served_after_it(
    client, writer, stores, restore_role_permissions
):
    fired = 0

    def _hook(conn, cursor, statement, params, context, many):
        nonlocal fired
        if not fired and "catalog.app_settings" in statement:
            fired = 1
            _revoke_viewer_export(writer)

    engine = db_module.engine.sync_engine
    async with db_module.async_session() as session:
        await session.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        event.listen(engine, "before_cursor_execute", _hook)
        try:
            assert await _viewer_may_export(session)
        finally:
            event.remove(engine, "before_cursor_execute", _hook)
    assert fired == 1
    async with db_module.async_session() as session:
        assert not await _viewer_may_export(session)


async def test_a_setting_saved_by_another_process_is_not_served_stale(
    client, stores, monkeypatch, restore_role_permissions
):
    async with db_module.async_session() as session:
        assert await _viewer_may_export(session)
    with monkeypatch.context() as writer_process:
        writer_process.setattr(provider_module, "_cache_provider", stores[1])
        async with db_module.async_session() as session:
            await ROLE_PERMISSIONS.set(session, {"viewer": {"export": False}})
    async with db_module.async_session() as session:
        assert not await _viewer_may_export(session)


async def test_a_setting_saved_while_the_advance_fails_is_not_served_stale(
    client, stores, monkeypatch
):
    from app.core import persistent_config
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY

    async with db_module.async_session() as session:
        before = await RESTRICT_PUBLIC_VISIBILITY.get(session)
    try:
        with monkeypatch.context() as failing:
            failing.setattr(
                persistent_config,
                "advance_cache_generation",
                AsyncMock(return_value=False),
            )
            async with db_module.async_session() as session:
                await RESTRICT_PUBLIC_VISIBILITY.set(session, not before)
        async with db_module.async_session() as session:
            assert await RESTRICT_PUBLIC_VISIBILITY.get(session) is (not before)
    finally:
        async with db_module.async_session() as session:
            await RESTRICT_PUBLIC_VISIBILITY.set(session, before)


async def test_a_failed_advance_reports_the_invalidation_unsettled(client, monkeypatch):
    class Unreachable:
        def begin(self):
            raise OSError("database unreachable")

    monkeypatch.setattr(db_module, "engine", Unreachable())
    assert await invalidate_catalog_cache() is False


async def test_a_missing_generation_row_skips_the_cache_and_comes_back(client, writer):
    from app.platform.cache.generation import cache_generation

    with writer.begin() as conn:
        conn.execute(
            text("DELETE FROM catalog.cache_generations WHERE name = 'settings'")
        )
    async with db_module.async_session() as session:
        assert await cache_generation(session, "settings") is None
    async with db_module.async_session() as session:
        assert await cache_generation(session, "settings") is not None


async def test_only_a_snapshot_session_keeps_its_first_generation(client, writer):
    from fastapi.routing import APIRoute
    from starlette.requests import Request

    from app.core.db.read_snapshot import request_session
    from app.platform.cache.generation import cache_generation

    async with db_module.async_session() as session:
        before = await cache_generation(session, "catalog")
        _advance(writer, "catalog")
        assert await cache_generation(session, "catalog") == before + 1

    route = APIRoute("/probe", lambda: None, methods=["GET"])
    request = Request({"type": "http", "method": "GET", "headers": [], "route": route})
    async with request_session(db_module.async_session, request) as session:
        before = await cache_generation(session, "catalog")
        _advance(writer, "catalog")
        assert await cache_generation(session, "catalog") == before


def test_storing_a_key_drops_ledger_entries_of_older_generations():
    from app.platform.cache.generation import prune_older_generations

    ledger = {
        "catalog:feed:a:g5:tenant:t1": 1.0,
        "catalog:feed:b:g6": 1.0,
        "catalog:feed:c:g7": 1.0,
        "catalog:feed:d": 1.0,
    }
    dropped = prune_older_generations(ledger, "catalog:feed:e:g7")
    assert set(ledger) == {"catalog:feed:c:g7", "catalog:feed:d"}
    assert dropped == ["catalog:feed:a:g5:tenant:t1", "catalog:feed:b:g6"]


@pytest.mark.usefixtures("_init_tile_pool_for_tests")
async def test_hot_reads_read_the_generation_only_where_the_fence_needs_it(
    client, test_db_session
):
    from app.platform.cache.tile_cache import InMemoryTileCacheProvider
    from app.processing.tiles import router as tile_router
    from tests.factories import create_dataset

    marker = f"hot{uuid.uuid4().hex[:10]}"
    table = f"hot_{uuid.uuid4().hex[:10]}"
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table} (gid SERIAL PRIMARY KEY, name text, "
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), "
            "geom_3857 geometry(Point, 3857))"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{table} (name, geom, geom_4326, geom_3857) VALUES "
            "('a', ST_SetSRID(ST_MakePoint(1, 1), 4326), "
            "ST_SetSRID(ST_MakePoint(1, 1), 4326), "
            "ST_Transform(ST_SetSRID(ST_MakePoint(1, 1), 4326), 3857))"
        )
    )
    await test_db_session.commit()
    dataset = await create_dataset(
        test_db_session,
        created_by=await get_user_id(test_db_session, "admin"),
        name=f"Hot {marker}",
        table_name=table,
        record_type="vector_dataset",
        geometry_type="Point",
        feature_count=1,
        column_info=[{"name": "name", "type": "text"}],
    )
    paths = {
        "tile": f"/tiles/data.{table}/0/0/0.pbf",
        "ogc-items": f"/collections/{dataset.id}/items?limit=5",
        "anonymous-search": f"/search/datasets/?q={marker}",
    }
    reads: list[str] = []

    def _record(conn, cursor, statement, params, context, many):
        if "catalog.cache_generations" in statement:
            reads.append(statement)

    counts = {}
    engine = db_module.engine.sync_engine
    try:
        with patch.object(
            tile_router, "get_tile_cache", return_value=InMemoryTileCacheProvider()
        ):
            for path in paths.values():
                assert (await client.get(path)).status_code == 200
            for name, path in paths.items():
                reads.clear()
                event.listen(engine, "before_cursor_execute", _record)
                try:
                    assert (await client.get(path)).status_code == 200
                finally:
                    event.remove(engine, "before_cursor_execute", _record)
                counts[name] = len(reads)
    finally:
        tile_router._evict_dataset_meta(table)
        await test_db_session.execute(text(f"DROP TABLE data.{table}"))
        await test_db_session.commit()
    # Only the anonymous search cache is fenced on these paths.
    assert counts == {"tile": 0, "ogc-items": 0, "anonymous-search": 1}


async def test_a_cached_setting_costs_no_statement_unless_it_decides_access(client):
    from app.core.persistent_config import OGC_ITEMS_MAX_PAGE_SIZE

    statements: list[str] = []

    def _record(conn, cursor, statement, params, context, many):
        statements.append(statement)

    engine = db_module.engine.sync_engine
    counts = {}
    for config in (OGC_ITEMS_MAX_PAGE_SIZE, ROLE_PERMISSIONS):
        async with db_module.async_session() as session:
            await config.get(session)
        async with db_module.async_session() as session:
            statements.clear()
            event.listen(engine, "before_cursor_execute", _record)
            try:
                await config.get(session)
            finally:
                event.remove(engine, "before_cursor_execute", _record)
            counts[config.key] = len(statements)
    # The second read of each is a cache hit; only the fenced one reads the
    # generation that keys it.
    assert counts == {OGC_ITEMS_MAX_PAGE_SIZE.key: 0, ROLE_PERMISSIONS.key: 1}


async def test_a_visibility_restriction_saved_elsewhere_is_not_served_stale(
    client, stores, monkeypatch
):
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY

    async with db_module.async_session() as session:
        before = await RESTRICT_PUBLIC_VISIBILITY.get(session)
    try:
        with monkeypatch.context() as writer_process:
            writer_process.setattr(provider_module, "_cache_provider", stores[1])
            async with db_module.async_session() as session:
                await RESTRICT_PUBLIC_VISIBILITY.set(session, not before)
        async with db_module.async_session() as session:
            assert await RESTRICT_PUBLIC_VISIBILITY.get(session) is (not before)
    finally:
        with monkeypatch.context() as writer_process:
            writer_process.setattr(provider_module, "_cache_provider", stores[1])
            async with db_module.async_session() as session:
                await RESTRICT_PUBLIC_VISIBILITY.set(session, before)
