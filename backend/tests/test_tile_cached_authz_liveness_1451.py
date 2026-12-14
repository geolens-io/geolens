"""A cached authorization must still match the catalog before a render.

Metadata eviction is process-local. A different worker can still hold a
public snapshot for a deleted dataset. A relation created under the same
name by direct DDL can inherit SELECT for geolens_reader, even though the
catalog never registered it.

The registration probe follows admission and precedes cold storage work.
Release the API connection before waiting for admission and again before
asking the tile pool for a connection.
"""

import gzip
import uuid
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.processing.tiles import router as tile_router
from app.processing.tiles.service import RenderedTile
from tests.factories import get_user_id


pytestmark = pytest.mark.usefixtures("_init_tile_pool_for_tests")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _restore_dataset_cache():
    """The meta cache is a process global — hand it back exactly as found.

    These tests deliberately leave warm entries pointing at deleted datasets;
    leaking one into the rest of the session would decide another test's
    authorization.
    """
    with tile_router._dataset_cache_lock:
        before = dict(tile_router._dataset_cache)
    yield
    with tile_router._dataset_cache_lock:
        tile_router._dataset_cache.clear()
        tile_router._dataset_cache.update(before)


@pytest.fixture
async def drop_tables(test_db_session: AsyncSession):
    """Drop relations the test created out-of-band.

    A recreated relation is by definition unregistered, so no delete path will
    ever reap it.
    """
    created: list[str] = []

    def _register(table_name: str) -> str:
        created.append(table_name)
        return table_name

    yield _register

    for table_name in created:
        await test_db_session.execute(text(f'DROP TABLE IF EXISTS data."{table_name}"'))
    await test_db_session.commit()


async def _create_point_relation(session: AsyncSession, table_name: str, label: str):
    """The shape ``column_info`` describes, holding one point inside tile 0/0/0.

    Column compatibility is a precondition of the disclosure — a restore from
    backup satisfies it, and without it the cached ``column_info`` would make the
    tile query fail on its own rather than return the recreated rows.
    """
    await session.execute(
        text(
            f'CREATE TABLE data."{table_name}" ('
            "  gid SERIAL PRIMARY KEY,"
            "  name TEXT,"
            "  value INTEGER,"
            "  geom GEOMETRY(Point, 3857),"
            "  geom_4326 GEOMETRY(Point, 4326)"
            ")"
        )
    )
    await session.execute(
        text(
            f'INSERT INTO data."{table_name}" (name, value, geom, geom_4326) VALUES ('
            "  :label, 42,"
            "  ST_Transform(ST_SetSRID(ST_MakePoint(0, 0), 4326), 3857),"
            "  ST_SetSRID(ST_MakePoint(0, 0), 4326)"
            ")"
        ),
        {"label": label},
    )
    await session.commit()


async def _make_public_dataset(session: AsyncSession, table_name: str, title: str):
    """A published public dataset over ``table_name`` — anonymously tileable."""
    from tests.factories import create_dataset

    admin_id = await get_user_id(session, "admin")
    return await create_dataset(
        session,
        created_by=admin_id,
        name=title,
        table_name=table_name,
        record_type="vector_dataset",
        visibility="public",
        record_status="published",
        geometry_type="Point",
        column_info=[
            {"name": "gid", "type": "integer"},
            {"name": "name", "type": "text"},
            {"name": "value", "type": "integer"},
            {"name": "geom", "type": "geometry"},
            {"name": "geom_4326", "type": "geometry"},
        ],
    )


async def _delete_dataset(session: AsyncSession, dataset_id: uuid.UUID, title: str):
    """Delete through the real service, then commit — and evict nothing.

    #1441 moved the meta eviction out of ``delete_dataset`` and into the two
    delete ENDPOINTS, after their commit. Driving the service directly therefore
    reproduces a real worker's state rather than simulating it: the row is gone,
    the table is dropped, the name is retired, and this process's metadata map is
    untouched — exactly what every worker that did not serve the delete holds.
    """
    from app.modules.catalog.datasets.domain.service import delete_dataset

    class _NoStagedObjects:
        async def list(self, prefix: str) -> list[str]:
            return []

        async def delete(self, key: str) -> None:  # pragma: no cover - none listed
            raise AssertionError("no keys were listed")

    with patch(
        "app.platform.storage.provider.get_storage", return_value=_NoStagedObjects()
    ):
        await delete_dataset(session, dataset_id, title)
    await session.commit()


def _fake_meta(table_name: str):
    """A published public meta, as a warm cache entry would hand one back."""
    return tile_router._DatasetMeta(
        dataset_id=uuid.uuid4(),
        record_id=uuid.uuid4(),
        table_name=table_name,
        visibility="public",
        record_status="published",
        created_by=uuid.uuid4(),
        record_type="vector_dataset",
        geometry_type="Point",
        column_info=[],
        tile_cache_ttl=30,
        tile_columns=None,
        publication_version=0,
        tile_cache_version=1,
        updated_at=datetime.now(timezone.utc),
    )


def _cached_meta(table_name: str):
    with tile_router._dataset_cache_lock:
        entry = tile_router._dataset_cache.get(table_name)
    return None if entry is None else entry[1]


# ---------------------------------------------------------------------------
# The scenario the issue describes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url_template",
    [
        "/tiles/data.{table}/0/0/0.pbf",
        "/tiles/clusters/data.{table}/0/0/0.pbf",
    ],
    ids=["vector", "cluster"],
)
async def test_recreated_relation_is_not_served_under_a_deleted_datasets_authorization(
    client: AsyncClient,
    test_db_session: AsyncSession,
    drop_tables,
    url_template: str,
):
    """The four steps from GH-1451, end to end, on both tile endpoints.

    Both endpoints reach the physical relation through ``_render_tile``,
    so both are the same call site — but only one of them was exercised when the
    check was written, and a future third endpoint that skips the funnel would
    pass a vector-only test.
    """
    table_name = f"roads_{uuid.uuid4().hex[:12]}"
    title = f"Roads {uuid.uuid4().hex[:6]}"
    drop_tables(table_name)

    # 1. Public dataset A occupies `roads`. A tile worker caches meta(A).
    dataset_a = await _make_public_dataset(test_db_session, table_name, title)
    await _create_point_relation(test_db_session, table_name, "public_row")
    await tile_router._resolve_dataset_meta(table_name, test_db_session)
    assert _cached_meta(table_name).visibility == "public"

    # 2. A is deleted. The table is dropped and the name retired; this process
    #    never hears about it.
    await _delete_dataset(test_db_session, dataset_a.id, title)

    # 3. Someone with a database session recreates `roads` and does NOT register
    #    it. Nothing in the product can do this — that is the point.
    await _create_point_relation(test_db_session, table_name, "unregistered_row")

    assert _cached_meta(table_name) is not None, (
        "the warm entry is the whole premise: without it this request would "
        "404 in _resolve_dataset_meta and prove nothing"
    )

    # 4. An anonymous tile request inside the TTL.
    response = await client.get(url_template.format(table=table_name))

    assert response.status_code == 404, (
        "an unregistered relation was served under a deleted dataset's cached "
        f"authorization (got {response.status_code})"
    )
    # An MVT names its source layer `data.{table}`; a 404 body cannot.
    assert f"data.{table_name}".encode() not in response.content


async def test_refusal_evicts_the_stale_entry_it_refused(
    client: AsyncClient,
    test_db_session: AsyncSession,
    drop_tables,
):
    """One refusal, not a refusal per request for the rest of the TTL.

    Leaving the entry in place would keep every later request paying the probe to
    reach the same answer, and would leave a metadata map that disagrees with the
    catalog for a minute after the disagreement was detected.
    """
    table_name = f"trails_{uuid.uuid4().hex[:12]}"
    title = f"Trails {uuid.uuid4().hex[:6]}"
    drop_tables(table_name)

    dataset = await _make_public_dataset(test_db_session, table_name, title)
    await _create_point_relation(test_db_session, table_name, "public_row")
    await tile_router._resolve_dataset_meta(table_name, test_db_session)

    await _delete_dataset(test_db_session, dataset.id, title)
    await _create_point_relation(test_db_session, table_name, "unregistered_row")

    assert (await client.get(f"/tiles/data.{table_name}/0/0/0.pbf")).status_code == 404
    assert _cached_meta(table_name) is None, (
        "the entry that authorized the refused request survived it"
    )


async def test_a_live_dataset_still_serves_its_own_tiles(
    client: AsyncClient,
    test_db_session: AsyncSession,
    drop_tables,
):
    """The control: the probe must not turn normal serving into a 404.

    A liveness check that fails closed on live datasets is worse than the leak it
    prevents, and this is the case a mocked probe would never catch.
    """
    table_name = f"parks_{uuid.uuid4().hex[:12]}"
    title = f"Parks {uuid.uuid4().hex[:6]}"
    drop_tables(table_name)

    await _make_public_dataset(test_db_session, table_name, title)
    await _create_point_relation(test_db_session, table_name, "public_row")
    await tile_router._resolve_dataset_meta(table_name, test_db_session)

    response = await client.get(f"/tiles/data.{table_name}/0/0/0.pbf")

    # httpx decodes Content-Encoding: gzip, so .content is the MVT itself. The
    # tile carries no `name` property — columns are opt-in — so the layer name
    # is what identifies the relation the tile was built from.
    assert response.status_code == 200, response.text
    assert f"data.{table_name}".encode() in response.content


# ---------------------------------------------------------------------------
# The cost bound the check has to respect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tile_kind", ["vector", "cluster"])
async def test_a_cached_tile_with_a_dataset_ttl_skips_the_database(tile_kind: str):
    """A byte hit skips the registration probe. Only an inherited TTL needs settings."""
    from fastapi import FastAPI

    from app.core.dependencies import get_db
    from app.modules.auth.dependencies import get_optional_user

    table_name = f"cached_{tile_kind}"
    meta = _fake_meta(table_name)
    db = AsyncMock()
    cache = SimpleNamespace(
        get=AsyncMock(return_value=gzip.compress(b"cached-mvt")),
        set=AsyncMock(),
    )

    app = FastAPI()
    app.include_router(tile_router.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_optional_user] = lambda: None

    path = (
        f"/tiles/data.{table_name}/0/0/0.pbf"
        if tile_kind == "vector"
        else f"/tiles/clusters/data.{table_name}/0/0/0.pbf"
    )

    with (
        patch.object(
            tile_router, "_resolve_dataset_meta", AsyncMock(return_value=meta)
        ),
        patch.object(tile_router, "get_tile_cache", lambda: cache),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            response = await c.get(path)

    assert response.status_code == 200
    db.execute.assert_not_awaited()


class _RecordingSession:
    """A session that logs when it is queried and when it lets its connection go."""

    def __init__(self, events: list[str], *, registered: bool = True) -> None:
        self._events = events
        self._registered = registered

    async def execute(self, _stmt):
        self._events.append("db.execute")
        row = (1, 0, None) if self._registered else None
        return SimpleNamespace(one_or_none=lambda: row)

    async def rollback(self) -> None:
        self._events.append("db.rollback")


class _RecordingTileConnection:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    def transaction(self):
        return _null_async_context(self._events, "txn")


class _RecordingTilePool:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.acquired = 0
        self.connection = _RecordingTileConnection(events)

    def acquire(self, *, timeout: float | None = None):
        self.acquired += 1
        return _null_async_context(self._events, "pool.acquire", self.connection)


@asynccontextmanager
async def _null_async_context(events: list[str], label: str, value=None):
    events.append(label)
    yield value


@pytest.mark.parametrize("tile_kind", ["vector", "cluster"])
async def test_the_catalog_is_asked_before_anything_acts_on_the_cached_meta(
    tile_kind: str,
):
    """Release the probe connection before any restore or tile query."""
    from fastapi import FastAPI

    from app.core.dependencies import get_db
    from app.modules.auth.dependencies import get_optional_user

    events: list[str] = []
    table_name = f"ordered_{tile_kind}"
    meta = _fake_meta(table_name)
    pool = _RecordingTilePool(events)
    session = _RecordingSession(events)

    async def _query(*_args, **_kwargs):
        events.append("tile_query")
        return RenderedTile(b"mvt", sampled=False)

    async def _record_cold_seam(*_args, **_kwargs):
        events.append("cold_seam")
        return None

    async def _record_role_bind(_conn, _tid):
        events.append("set_role")

    app = FastAPI()
    app.include_router(tile_router.router)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_optional_user] = lambda: None

    path = (
        f"/tiles/data.{table_name}/0/0/0.pbf"
        if tile_kind == "vector"
        else f"/tiles/clusters/data.{table_name}/0/0/0.pbf"
    )

    with (
        patch.object(
            tile_router, "_resolve_dataset_meta", AsyncMock(return_value=meta)
        ),
        patch.object(tile_router, "get_tile_cache", lambda: None),
        patch.object(tile_router, "get_tile_pool", lambda: pool),
        patch.object(tile_router, "_check_cold_rehydrate", _record_cold_seam),
        patch.object(
            tile_router, "set_tenant_role_for_tile_request", _record_role_bind
        ),
        patch.object(tile_router, "get_tile", _query),
        patch.object(tile_router, "get_cluster_tile", _query),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            response = await c.get(path)

    assert response.status_code == 200, response.text
    assert events == [
        "db.rollback",
        "db.execute",
        "db.rollback",
        "cold_seam",
        "pool.acquire",
        "txn",
        "set_role",
        "tile_query",
    ], events


async def test_both_tile_endpoints_ask_before_they_act():
    """Both routes authorize before admission, and every miss probes after waiting."""
    import ast
    import inspect
    import textwrap

    def calls(endpoint):
        tree = ast.parse(textwrap.dedent(inspect.getsource(endpoint)))
        return {
            node.func.id: node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }

    for endpoint in (tile_router._serve_vector_tile, tile_router._serve_cluster_tile):
        route = calls(endpoint)
        assert route["_authorize_vector_tile_request"] < route["_serve_authorized_tile"]
        assert "_render_tile" not in route and "_check_cold_rehydrate" not in route

    shared = calls(tile_router._serve_authorized_tile)
    probe = shared["_assert_dataset_still_registered"]
    assert shared["tile_miss"] < probe < shared["_check_cold_rehydrate"]
    assert probe < shared["_render_tile"]


@pytest.mark.parametrize("tile_kind", ["vector", "cluster"])
async def test_a_refusal_skips_the_tile_pool_and_storage(tile_kind: str):
    """A deleted dataset must never enqueue a cold storage restore."""
    from fastapi import FastAPI

    from app.core.dependencies import get_db
    from app.modules.auth.dependencies import get_optional_user

    events: list[str] = []
    table_name = f"refused_{tile_kind}"
    pool = _RecordingTilePool(events)

    async def _query(*_args, **_kwargs):  # pragma: no cover - must never run
        raise AssertionError("the relation was read after the catalog refused")

    async def _cold_seam(*_args, **_kwargs):  # pragma: no cover - must never run
        raise AssertionError("cold rehydrate ran for a dataset that was deleted")

    app = FastAPI()
    app.include_router(tile_router.router)
    app.dependency_overrides[get_db] = lambda: _RecordingSession(
        events, registered=False
    )
    app.dependency_overrides[get_optional_user] = lambda: None

    path = (
        f"/tiles/data.{table_name}/0/0/0.pbf"
        if tile_kind == "vector"
        else f"/tiles/clusters/data.{table_name}/0/0/0.pbf"
    )

    with (
        patch.object(
            tile_router,
            "_resolve_dataset_meta",
            AsyncMock(return_value=_fake_meta(table_name)),
        ),
        patch.object(tile_router, "get_tile_cache", lambda: None),
        patch.object(tile_router, "get_tile_pool", lambda: pool),
        patch.object(tile_router, "_check_cold_rehydrate", _cold_seam),
        patch.object(tile_router, "set_tenant_role_for_tile_request", AsyncMock()),
        patch.object(tile_router, "get_tile", _query),
        patch.object(tile_router, "get_cluster_tile", _query),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            response = await c.get(path)

    assert response.status_code == 404
    assert events == ["db.rollback", "db.execute", "db.rollback"], events
    assert pool.acquired == 0
