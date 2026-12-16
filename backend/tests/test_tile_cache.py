"""Tests for TileCacheProvider and pool settings externalization."""

import gzip
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import fakeredis.aioredis
import pytest

from app.platform.cache.tile_cache import TileCacheProvider


# --- Fixtures ---


@pytest.fixture
async def tile_cache():
    """Create TileCacheProvider backed by fakeredis (binary mode).

    Closes the fake client's connection pool afterwards. Leaving
    one open per test leaked event-loop resources into the rest of the
    session under `-n 4`.
    """
    provider = TileCacheProvider.__new__(TileCacheProvider)
    provider._client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    from app.platform.cache.tile_cache import tile_cache_hits, tile_cache_misses

    for counter in (tile_cache_hits, tile_cache_misses):
        counter.labels(provider="redis").reset()
    try:
        yield provider
    finally:
        await provider._client.aclose()


# --- TileCacheProvider get/set tests ---


async def test_tile_cache_get_miss(tile_cache):
    """Cache miss returns None and increments miss counter."""
    from app.platform.cache.tile_cache import tile_cache_misses

    result = await tile_cache.get("test_table", 5, 10, 15)
    assert result is None
    assert tile_cache_misses.labels(provider="redis")._value.get() == 1


async def test_tile_cache_set_and_get(tile_cache):
    """Binary round-trip: set stores bytes, get returns exact bytes."""
    from app.platform.cache.tile_cache import tile_cache_hits

    raw = b"\x00\x01\x02\x03binary tile data"
    compressed = gzip.compress(raw)
    await tile_cache.set("test_table", 5, 10, 15, compressed, ttl=60)
    result = await tile_cache.get("test_table", 5, 10, 15)
    assert result == compressed
    assert tile_cache_hits.labels(provider="redis")._value.get() == 1


async def test_tile_cache_hit_increments_counter(tile_cache):
    """Successive hits increment the hit counter."""
    from app.platform.cache.tile_cache import tile_cache_hits

    data = gzip.compress(b"tile")
    await tile_cache.set("t", 1, 2, 3, data, ttl=60)
    await tile_cache.get("t", 1, 2, 3)
    await tile_cache.get("t", 1, 2, 3)
    assert tile_cache_hits.labels(provider="redis")._value.get() == 2


async def test_tile_cache_miss_increments_counter(tile_cache):
    """Successive misses increment the miss counter."""
    from app.platform.cache.tile_cache import tile_cache_misses

    await tile_cache.get("t", 1, 2, 3)
    await tile_cache.get("t", 4, 5, 6)
    assert tile_cache_misses.labels(provider="redis")._value.get() == 2


# --- Graceful degradation tests ---


async def test_redis_failure_logs_omit_keys_and_exception_details(monkeypatch):
    from app.core.db.tenant_session import current_tenant_var

    logger = Mock()
    monkeypatch.setattr("app.platform.cache.tile_cache.logger", logger)
    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    tenant = str(uuid.uuid4())
    composite = f"{tenant}:roads:{uuid.uuid4()}"
    provider = TileCacheProvider.__new__(TileCacheProvider)
    provider._client = AsyncMock()
    for operation in (
        provider._client.get,
        provider._client.set,
        provider._client.scan,
    ):
        operation.side_effect = TimeoutError(f"timeout on tile:{composite}:1:2:3")

    token = current_tenant_var.set(tenant)
    try:
        assert await provider.get(composite, 1, 2, 3) is None
        await provider.set(composite, 1, 2, 3, b"tile")
        assert await provider.generation("roads") is None
        assert await provider.invalidate_table("roads") is False
        current_tenant_var.set("invalid-tenant")
        assert await provider.invalidate_table("roads") is False
    finally:
        current_tenant_var.reset(token)

    assert logger.mock_calls == [
        call.warning("tile_cache_get_failed", error_type="TimeoutError"),
        call.warning("tile_cache_set_failed", error_type="TimeoutError"),
        call.warning("tile_cache_generation_get_failed", error_type="TimeoutError"),
        call.warning("tile_cache_generation_set_failed", error_type="TimeoutError"),
        call.warning("tile_cache_invalidate_failed", error_type="TimeoutError"),
        call.warning("tile_cache_invalidate_failed", error_type="ValueError"),
    ]


async def test_tile_cache_get_returns_none_on_redis_failure():
    """Redis failure on get returns None (graceful degradation)."""
    from app.platform.cache.tile_cache import tile_cache_misses

    tile_cache_misses.labels(provider="redis").reset()

    provider = TileCacheProvider.__new__(TileCacheProvider)
    mock_client = AsyncMock()
    mock_client.get.side_effect = ConnectionError("Redis unavailable")
    provider._client = mock_client

    result = await provider.get("t", 1, 2, 3)
    assert result is None
    assert tile_cache_misses.labels(provider="redis")._value.get() == 1


async def test_tile_cache_set_silent_on_redis_failure():
    """Redis failure on set is silent (no exception)."""
    provider = TileCacheProvider.__new__(TileCacheProvider)
    mock_client = AsyncMock()
    mock_client.set.side_effect = ConnectionError("Redis unavailable")
    provider._client = mock_client

    # Should not raise
    await provider.set("t", 1, 2, 3, b"data", ttl=60)


# --- invalidate_table tests ---


async def test_invalidate_table_removes_all_tiles_for_table(tile_cache):
    """invalidate_table removes all cached tiles for the specified table."""
    data = gzip.compress(b"tile")
    # Cache tiles for two tables
    await tile_cache.set("target", 1, 0, 0, data, ttl=60)
    await tile_cache.set("target", 2, 1, 1, data, ttl=60)
    await tile_cache.set("target", 3, 2, 2, data, ttl=60)
    await tile_cache.set("other", 1, 0, 0, data, ttl=60)

    await tile_cache.invalidate_table("target")

    # All target tiles should be gone
    assert await tile_cache.get("target", 1, 0, 0) is None
    assert await tile_cache.get("target", 2, 1, 1) is None
    assert await tile_cache.get("target", 3, 2, 2) is None
    # Other table's tiles should remain
    assert await tile_cache.get("other", 1, 0, 0) == data


async def test_invalidate_table_noop_when_no_tiles(tile_cache):
    """invalidate_table is a no-op when the table has no cached tiles."""
    # Should not raise
    await tile_cache.invalidate_table("nonexistent")


async def test_invalidate_table_silent_on_redis_failure():
    """Redis failure on invalidate_table is silent (graceful degradation)."""
    provider = TileCacheProvider.__new__(TileCacheProvider)
    mock_client = AsyncMock()
    mock_client.scan.side_effect = ConnectionError("Redis unavailable")
    provider._client = mock_client

    # Should not raise
    await provider.invalidate_table("test_table")


# --- get_tile_cache singleton tests ---


def test_get_tile_cache_returns_in_memory_provider_when_redis_not_set():
    """get_tile_cache() returns InMemoryTileCacheProvider fallback.

    Previously, an unset REDIS_URL meant ``get_tile_cache()``
    returned ``None`` and the tile router silently bypassed caching.
    Wires a bounded LRU fallback so smaller deployments still
    benefit from caching without Redis.
    """
    from unittest.mock import patch

    from app.platform.cache import provider as cache_provider
    from app.platform.cache.tile_cache import InMemoryTileCacheProvider

    old = cache_provider._tile_cache
    try:
        cache_provider._tile_cache = None
        with patch("app.core.config.settings") as mock_settings:
            mock_settings.redis_url = None
            cache_provider.init_tile_cache()
            result = cache_provider.get_tile_cache()
            assert isinstance(result, InMemoryTileCacheProvider)
    finally:
        cache_provider._tile_cache = old


def test_get_tile_cache_returns_provider_when_redis_set():
    """get_tile_cache() returns TileCacheProvider when redis_url is configured."""
    from unittest.mock import patch

    from app.platform.cache import provider as cache_provider

    old = cache_provider._tile_cache
    try:
        cache_provider._tile_cache = None
        with patch("app.core.config.settings") as mock_settings:
            mock_settings.redis_url = "redis://localhost:6379"
            cache_provider.init_tile_cache()
            result = cache_provider.get_tile_cache()
            assert isinstance(result, TileCacheProvider)
    finally:
        cache_provider._tile_cache = old


# --- Pool settings tests ---


def test_settings_db_pool_size_default():
    """Settings.db_pool_size defaults to 10."""
    from app.core.config import settings

    assert settings.db_pool_size == 10


def test_settings_tile_pool_max_size_default():
    """Four slots per process keep the default pair of APIs at eight renders."""
    from app.core.config import settings

    assert settings.tile_render_limit == 4


def test_settings_db_pool_size_env_override(monkeypatch):
    """DB_POOL_SIZE env var overrides db_pool_size default."""
    monkeypatch.setenv("DB_POOL_SIZE", "25")
    # Re-create settings to pick up env var
    from app.core.config import Settings

    s = Settings(
        postgres_password="test",
        jwt_secret_key="test-jwt-secret-padding-to-32-chars",
        geolens_admin_username="admin",
        geolens_admin_password="admin",
    )
    assert s.db_pool_size == 25


def test_settings_tile_pool_max_size_env_override(monkeypatch):
    """TILE_POOL_MAX_SIZE env var overrides tile_pool_max_size default."""
    monkeypatch.setenv("TILE_POOL_MAX_SIZE", "20")
    from app.core.config import Settings

    s = Settings(
        postgres_password="test",
        jwt_secret_key="test-jwt-secret-padding-to-32-chars",
        geolens_admin_username="admin",
        geolens_admin_password="admin",
    )
    assert s.tile_pool_max_size == 20


# --- tile pool drops privileges to geolens_reader ---


def test_parse_dsn_uses_dedicated_tile_url(monkeypatch):
    from app.processing.tiles import pool as pool_module

    monkeypatch.setattr(
        pool_module,
        "settings",
        SimpleNamespace(
            tile_database_url="postgresql+asyncpg://tile:secret@db/geolens"
        ),
    )

    assert pool_module._parse_dsn() == "postgresql://tile:secret@db/geolens"


def test_multi_tenant_tile_pool_requires_explicit_override(monkeypatch):
    from app.processing.tiles import pool as pool_module

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    monkeypatch.setattr(
        pool_module,
        "settings",
        SimpleNamespace(
            tile_database_url_override=None,
            tile_database_url="postgresql+asyncpg://app:secret@db/geolens",
            database_url="postgresql+asyncpg://app:secret@db/geolens",
        ),
    )

    with pytest.raises(RuntimeError, match="TILE_DATABASE_URL_OVERRIDE is required"):
        pool_module._validate_tile_database_isolation()


def test_multi_tenant_tile_pool_rejects_runtime_login_reuse(monkeypatch):
    from app.processing.tiles import pool as pool_module

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    monkeypatch.setattr(
        pool_module,
        "settings",
        SimpleNamespace(
            tile_database_url_override="postgresql://app:other@db/geolens",
            tile_database_url="postgresql+asyncpg://app:other@db/geolens",
            database_url="postgresql+asyncpg://app:secret@db/geolens",
        ),
    )

    with pytest.raises(RuntimeError, match="dedicated Postgres login"):
        pool_module._validate_tile_database_isolation()


def test_multi_tenant_tile_pool_accepts_distinct_login(monkeypatch):
    from app.processing.tiles import pool as pool_module

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    monkeypatch.setattr(
        pool_module,
        "settings",
        SimpleNamespace(
            tile_database_url_override="postgresql://tile:secret@db/geolens",
            tile_database_url="postgresql+asyncpg://tile:secret@db/geolens",
            database_url="postgresql+asyncpg://app:secret@db/geolens",
        ),
    )

    pool_module._validate_tile_database_isolation()


async def test_init_tile_pool_sets_no_session_state_on_acquire(monkeypatch):
    """init_tile_pool validates new connections but sets no per-acquire session state."""
    from app.processing.tiles import pool as pool_module

    captured_kwargs: dict = {}

    async def _fake_create_pool(**kwargs):
        captured_kwargs.update(kwargs)
        # Return a sentinel; caller stores it in _tile_pool but we'll
        # tear it down at the end of the test.
        return AsyncMock()

    monkeypatch.setattr(pool_module.asyncpg, "create_pool", _fake_create_pool)

    try:
        await pool_module.init_tile_pool()
    finally:
        # Ensure module-level state is reset so other tests don't see a fake.
        pool_module._tile_pool = None

    assert "setup" not in captured_kwargs
    assert captured_kwargs.get("init") is pool_module._init_tile_connection


def _tile_role_row(**overrides):
    row = {
        "login_name": "geolens_tile",
        "effective_name": "geolens_tile",
        "is_superuser": False,
        "bypasses_rls": False,
        "creates_roles": False,
        "creates_databases": False,
        "replicates": False,
        "can_assume_powerful_role": False,
        "has_forbidden_membership": False,
        "can_assume_catalog_table_owner": False,
        "can_assume_tenant_schema_owner": False,
        "can_create_in_protected_schema": False,
        "has_tile_gateway": True,
    }
    row.update(overrides)
    return row


async def test_live_tile_role_guard_accepts_only_gateway_member(monkeypatch):
    from app.processing.tiles.pool import _assert_multi_tenant_tile_role

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    conn = AsyncMock()
    conn.fetchrow.return_value = _tile_role_row()
    await _assert_multi_tenant_tile_role(conn)


@pytest.mark.parametrize(
    "unsafe_field",
    [
        "is_superuser",
        "bypasses_rls",
        "creates_roles",
        "creates_databases",
        "replicates",
        "can_assume_powerful_role",
        "has_forbidden_membership",
        "can_assume_catalog_table_owner",
        "can_assume_tenant_schema_owner",
        "can_create_in_protected_schema",
    ],
)
async def test_tile_role_guard_rejects_each_privilege_path(monkeypatch, unsafe_field):
    from app.processing.tiles.pool import _assert_multi_tenant_tile_role

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    conn = AsyncMock()
    conn.fetchrow.return_value = _tile_role_row(**{unsafe_field: True})
    with pytest.raises(RuntimeError, match="least-privilege LOGIN"):
        await _assert_multi_tenant_tile_role(conn)


async def test_tile_role_guard_rejects_missing_tile_gateway(monkeypatch):
    from app.processing.tiles.pool import _assert_multi_tenant_tile_role

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    conn = AsyncMock()
    conn.fetchrow.return_value = _tile_role_row(has_tile_gateway=False)
    with pytest.raises(RuntimeError, match="geolens_tile_gateway"):
        await _assert_multi_tenant_tile_role(conn)


async def test_tile_role_guard_rejects_live_superuser_session(monkeypatch):
    """A renamed/distinct superuser cannot pass the live DSN validation."""
    import asyncpg

    from app.core.config import settings
    from app.processing.tiles.pool import _assert_multi_tenant_tile_role

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    dsn = settings.test_database_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        if not await conn.fetchval(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
        ):
            pytest.skip("Live negative requires the test database superuser")
        with pytest.raises(RuntimeError, match="least-privilege LOGIN"):
            await _assert_multi_tenant_tile_role(conn)
    finally:
        await conn.close()


async def test_tile_role_guard_rejects_live_tenant_schema_owner(monkeypatch):
    """Gateway membership cannot make a tile login safe if it owns data."""
    import asyncpg
    from sqlalchemy.engine import make_url

    from app.core.config import settings
    from app.processing.tiles.pool import _assert_multi_tenant_tile_role

    suffix = uuid.uuid4().hex
    login = f"oc_tile_owner_{suffix[:12]}"
    password = f"OcTileOwner{suffix}"
    schema = f"data_t_{uuid.uuid4().hex[:8]}_0000_0000_0000_000000000000"
    gateway = "geolens_tile_gateway"
    admin_dsn = settings.test_database_url.replace(
        "postgresql+asyncpg://", "postgresql://"
    )
    admin = await asyncpg.connect(admin_dsn)
    tile_conn = None
    gateway_created = False
    try:
        if not await admin.fetchval(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
        ):
            pytest.skip("Live ownership regression requires the test DB superuser")
        if not await admin.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = $1)", gateway
        ):
            await admin.execute(
                f"CREATE ROLE {gateway} NOLOGIN NOSUPERUSER NOCREATEDB "
                "NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"
            )
            gateway_created = True
        await admin.execute(
            f"CREATE ROLE {login} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
            f"NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD '{password}'"
        )
        await admin.execute(f"GRANT {gateway} TO {login} WITH INHERIT FALSE, SET TRUE")
        await admin.execute(f"CREATE SCHEMA {schema} AUTHORIZATION {login}")

        login_dsn = (
            make_url(settings.test_database_url)
            .set(username=login, password=password, drivername="postgresql")
            .render_as_string(hide_password=False)
        )
        tile_conn = await asyncpg.connect(login_dsn)
        monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
        with pytest.raises(RuntimeError, match="protected-object ownership"):
            await _assert_multi_tenant_tile_role(tile_conn)
    finally:
        if tile_conn is not None:
            await tile_conn.close()
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.execute(f"DROP ROLE IF EXISTS {login}")
        if gateway_created:
            await admin.execute(f"DROP ROLE IF EXISTS {gateway}")
        await admin.close()


async def test_invalidate_table_purges_only_active_tenant_keys(tile_cache, monkeypatch):
    """A tenant mutation must not evict a peer's same-named tile cache."""
    from app.core.config import settings
    from app.core.db.tenant_session import current_tenant_var

    tenant_a = "11111111-2222-3333-4444-555555555555"
    tenant_b = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(settings, "geolens_tenancy_mode", "multi_tenant")
    data = gzip.compress(b"tile")
    await tile_cache.set("target", 1, 0, 0, data, ttl=60)
    await tile_cache.set(f"{tenant_a}:target", 1, 0, 0, data, ttl=60)
    await tile_cache.set(f"{tenant_b}:target", 1, 0, 0, data, ttl=60)
    await tile_cache.set("other", 1, 0, 0, data, ttl=60)

    token = current_tenant_var.set(tenant_a)
    try:
        await tile_cache.invalidate_table("target")
    finally:
        current_tenant_var.reset(token)

    assert await tile_cache.get(f"{tenant_a}:target", 1, 0, 0) is None
    assert await tile_cache.get(f"{tenant_b}:target", 1, 0, 0) == data
    assert await tile_cache.get("target", 1, 0, 0) == data
    assert await tile_cache.get("other", 1, 0, 0) == data


async def test_in_memory_invalidate_table_is_tenant_scoped(monkeypatch):
    """The in-memory fallback applies the same active-tenant boundary."""
    from app.core.config import settings
    from app.core.db.tenant_session import current_tenant_var
    from app.platform.cache.tile_cache import InMemoryTileCacheProvider

    tenant_a = "11111111-2222-3333-4444-555555555555"
    tenant_b = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(settings, "geolens_tenancy_mode", "multi_tenant")
    cache = InMemoryTileCacheProvider()
    await cache.set("target", 1, 0, 0, b"a", ttl=60)
    await cache.set(f"{tenant_a}:target", 1, 0, 0, b"b", ttl=60)
    await cache.set(f"{tenant_b}:target", 1, 0, 0, b"d", ttl=60)
    await cache.set("other", 1, 0, 0, b"c", ttl=60)

    token = current_tenant_var.set(tenant_a)
    try:
        await cache.invalidate_table("target")
    finally:
        current_tenant_var.reset(token)

    assert await cache.get(f"{tenant_a}:target", 1, 0, 0) is None
    assert await cache.get(f"{tenant_b}:target", 1, 0, 0) == b"d"
    assert await cache.get("target", 1, 0, 0) == b"a"
    assert await cache.get("other", 1, 0, 0) == b"c"


# --- purge generation tests ---


@pytest.fixture(params=["redis", "memory"])
async def any_tile_cache(request, tile_cache):
    if request.param == "redis":
        return tile_cache
    from app.platform.cache.tile_cache import InMemoryTileCacheProvider

    return InMemoryTileCacheProvider()


async def test_invalidation_logs_only_the_provider(any_tile_cache, monkeypatch):
    logger = Mock()
    monkeypatch.setattr("app.platform.cache.tile_cache.logger", logger)
    assert await any_tile_cache.invalidate_table("private_table")
    kind = "redis" if isinstance(any_tile_cache, TileCacheProvider) else "in_memory"
    assert logger.mock_calls == [call.info("tile_cache_invalidated", provider=kind)]


async def test_each_purge_leaves_a_new_generation(any_tile_cache):
    """A table reads ``""`` until purged, then a token that every later purge replaces."""
    assert await any_tile_cache.generation("target") == ""

    await any_tile_cache.invalidate_table("target")
    first = await any_tile_cache.generation("target")
    await any_tile_cache.invalidate_table("target")
    second = await any_tile_cache.generation("target")

    assert first and second and first != second
    assert await any_tile_cache.generation("other") == ""


async def test_a_purge_generation_is_tenant_scoped(any_tile_cache, monkeypatch):
    """One tenant's purge leaves a same-named table's generation in another tenant alone."""
    from app.core.config import settings
    from app.core.db.tenant_session import current_tenant_var

    tenant_a = "11111111-2222-3333-4444-555555555555"
    tenant_b = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(settings, "geolens_tenancy_mode", "multi_tenant")

    token = current_tenant_var.set(tenant_a)
    try:
        await any_tile_cache.invalidate_table("target")
        assert await any_tile_cache.generation("target") != ""
    finally:
        current_tenant_var.reset(token)

    token = current_tenant_var.set(tenant_b)
    try:
        assert await any_tile_cache.generation("target") == ""
    finally:
        current_tenant_var.reset(token)


async def test_an_unreadable_generation_is_none():
    """A Redis failure reading the generation answers None, never raises."""
    provider = TileCacheProvider.__new__(TileCacheProvider)
    mock_client = AsyncMock()
    mock_client.get.side_effect = ConnectionError("Redis unavailable")
    provider._client = mock_client

    assert await provider.generation("t") is None


async def test_a_purge_rolls_the_generation_before_deleting():
    """A purge whose deletes fail still leaves a new generation behind."""
    provider = TileCacheProvider.__new__(TileCacheProvider)
    mock_client = AsyncMock()
    mock_client.scan.side_effect = ConnectionError("Redis unavailable")
    provider._client = mock_client

    assert await provider.invalidate_table("t") is False
    mock_client.set.assert_awaited_once()
    assert mock_client.set.await_args.args[0] == "tilegen:t"


async def test_a_purge_deletes_the_tiles_when_the_generation_write_fails(
    tile_cache, monkeypatch
):
    """A refused generation write still deletes the bytes, and the purge reports failure."""
    await tile_cache.set("target", 1, 0, 0, gzip.compress(b"tile"), ttl=60)
    monkeypatch.setattr(
        tile_cache._client, "set", AsyncMock(side_effect=ConnectionError("OOM"))
    )

    assert await tile_cache.invalidate_table("target") is False
    assert await tile_cache.get("target", 1, 0, 0) is None


async def test_a_purge_token_expires_long_after_any_snapshot(tile_cache):
    """The token a purge writes carries a TTL far longer than a 60 s snapshot."""
    await tile_cache.invalidate_table("target")

    ttl = await tile_cache._client.ttl("tilegen:target")
    assert 60 * 60 < ttl <= 7 * 24 * 3600


async def test_an_in_memory_token_lapses_and_is_reclaimed(monkeypatch):
    """A lapsed in-memory token reads as unpurged and leaves the map at the next purge."""
    from app.platform.cache import tile_cache as tile_cache_module
    from app.platform.cache.tile_cache import InMemoryTileCacheProvider

    now = [1000.0]
    monkeypatch.setattr(
        tile_cache_module, "time", SimpleNamespace(monotonic=lambda: now[0])
    )
    cache = InMemoryTileCacheProvider()
    await cache.invalidate_table("gone")
    token = await cache.generation("gone")
    assert token

    now[0] += 3600
    assert await cache.generation("gone") == token

    now[0] += 7 * 24 * 3600
    assert await cache.generation("gone") == ""
    await cache.invalidate_table("other")
    assert len(cache._generations) == 1
