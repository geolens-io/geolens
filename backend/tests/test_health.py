"""Tests for health service and infrastructure schemas."""

import asyncio
from unittest.mock import patch

import pytest

from app.observability.health.service import _probe, check_health
from app.modules.admin.schemas import (
    InfrastructureConfig,
    InfrastructureResponse,
    ProviderHealth,
)


@pytest.mark.asyncio
async def test_probe_success():
    """Successful probe returns ok status with latency."""

    async def ok_coro():
        pass

    result = await _probe("test", ok_coro())
    assert result["status"] == "ok"
    assert "latency_ms" in result
    assert isinstance(result["latency_ms"], float)
    assert "error" not in result


@pytest.mark.asyncio
async def test_probe_failure():
    """Failed probe reports error status; detail gated by the error flag.

    _probe omits the raw exception by default (so the unauthenticated
    /health response never leaks it) and only embeds it when
    _include_probe_errors is set (the authenticated admin path).
    """
    from app.observability.health.service import _include_probe_errors

    async def fail_coro():
        raise ConnectionError("Connection refused")

    # Default: error status, latency present, NO raw exception string.
    result = await _probe("test", fail_coro())
    assert result["status"] == "error"
    assert "latency_ms" in result
    assert "error" not in result

    # Opt-in (admin path): the detail is included.
    token = _include_probe_errors.set(True)
    try:
        result = await _probe("test", fail_coro())
    finally:
        _include_probe_errors.reset(token)
    assert "Connection refused" in result["error"]


@pytest.mark.asyncio
async def test_probe_timeout():
    """Slow probe is aborted by timeout."""

    async def slow_coro():
        # test-wait: stands in for a hung probe; the health timeout cuts it
        await asyncio.sleep(60)

    with patch("app.observability.health.service.HEALTH_TIMEOUT", 0.1):
        result = await _probe("test", slow_coro())
    assert result["status"] == "error"
    assert result["latency_ms"] >= 0


@pytest.mark.asyncio
async def test_check_health_all_healthy():
    """All providers healthy returns status=healthy."""

    async def noop():
        pass

    with (
        patch("app.observability.health.service._check_database", new=noop),
        patch("app.observability.health.service._check_storage", new=noop),
        patch("app.observability.health.service._check_cache", new=noop),
    ):
        result = await check_health()

    assert result["status"] == "healthy"
    assert result["providers"]["database"]["status"] == "ok"
    assert result["providers"]["storage"]["status"] == "ok"
    assert result["providers"]["cache"]["status"] == "ok"


@pytest.mark.asyncio
async def test_check_health_degraded():
    """One failing provider returns status=degraded."""

    async def noop():
        pass

    async def fail():
        raise RuntimeError("db down")

    with (
        patch("app.observability.health.service._check_database", new=fail),
        patch("app.observability.health.service._check_storage", new=noop),
        patch("app.observability.health.service._check_cache", new=noop),
    ):
        result = await check_health()

    assert result["status"] == "degraded"
    assert result["providers"]["database"]["status"] == "error"
    assert result["providers"]["storage"]["status"] == "ok"
    assert result["providers"]["cache"]["status"] == "ok"


@pytest.mark.asyncio
async def test_check_health_default_omits_provider_error():
    """Default check_health() must NOT embed the raw exception string.

    The unauthenticated /health endpoint calls check_health() with the default
    include_errors=False, so a failing provider returns only status/latency —
    never the provider exception text (which can leak hostnames, ports, bucket
    names, library internals).
    """
    secret = "asyncpg: could not connect to host db-internal-1.prod:5432 user=svc"

    async def noop():
        pass

    async def leak():
        raise RuntimeError(secret)

    with (
        patch("app.observability.health.service._check_database", new=leak),
        patch("app.observability.health.service._check_storage", new=noop),
        patch("app.observability.health.service._check_cache", new=noop),
    ):
        result = await check_health()

    db = result["providers"]["database"]
    assert db["status"] == "error"
    assert "error" not in db, (
        "Unauthenticated check_health() must not expose the raw provider "
        f"exception; got {db!r}"
    )
    # Defense in depth: the secret must not appear anywhere in the payload.
    assert secret not in str(result)


@pytest.mark.asyncio
async def test_check_health_include_errors_keeps_provider_error():
    """Admin path (include_errors=True) keeps the error detail."""
    secret = "asyncpg: could not connect to host db-internal-1.prod:5432"

    async def noop():
        pass

    async def leak():
        raise RuntimeError(secret)

    with (
        patch("app.observability.health.service._check_database", new=leak),
        patch("app.observability.health.service._check_storage", new=noop),
        patch("app.observability.health.service._check_cache", new=noop),
    ):
        result = await check_health(include_errors=True)

    db = result["providers"]["database"]
    assert db["status"] == "error"
    assert db["error"] == secret, (
        "Authenticated admin view must still expose the provider error detail."
    )


@pytest.mark.anyio
async def test_health_endpoint_does_not_leak_provider_error(client):
    """The /health HTTP response omits raw provider exception text."""
    secret = "boto3 endpoint s3://internal-secret-bucket.prod creds=AKIAXXXX"

    async def noop():
        pass

    async def leak():
        raise RuntimeError(secret)

    with (
        patch("app.observability.health.service._check_database", new=noop),
        patch("app.observability.health.service._check_storage", new=leak),
        patch("app.observability.health.service._check_cache", new=noop),
    ):
        resp = await client.get("/health")

    assert resp.status_code == 503  # degraded
    body = resp.text
    assert secret not in body, (
        "The unauthenticated /health response leaked raw provider exception "
        f"text: {body}"
    )
    payload = resp.json()
    assert payload["providers"]["storage"]["status"] == "error"
    assert "error" not in payload["providers"]["storage"]


@pytest.mark.anyio
async def test_health_endpoint_reports_version_and_build(client, monkeypatch):
    """/health carries the running version and the build commit.

    Production disables /docs, so /health is the surface an operator can use
    to verify what a deployment runs. `build` comes from the GEOLENS_BUILD_SHA
    env stamped into release images; it is null everywhere else.
    """
    from app.api.main import app

    async def noop():
        pass

    monkeypatch.delenv("GEOLENS_BUILD_SHA", raising=False)
    with (
        patch("app.observability.health.service._check_database", new=noop),
        patch("app.observability.health.service._check_storage", new=noop),
        patch("app.observability.health.service._check_cache", new=noop),
    ):
        resp = await client.get("/health")
        payload = resp.json()
        assert payload["version"] == app.version
        assert payload["build"] is None

        monkeypatch.setenv("GEOLENS_BUILD_SHA", "abc123def456")
        resp = await client.get("/health")
        assert resp.json()["build"] == "abc123def456"


def test_health_endpoint_is_rate_limited():
    """/health carries an explicit rate limit and is not exempt.

    Before the fix the route was @limiter.exempt (in _exempt_routes, absent
    from _route_limits). After the fix it has its own generous @limiter.limit,
    so it appears in _route_limits and not in _exempt_routes.
    """
    from app.platform.ratelimit import limiter

    assert "app.api.main.health" in limiter._route_limits, (
        "/health must carry an explicit @limiter.limit (GAP-016)."
    )
    assert limiter._route_limits["app.api.main.health"], (
        "/health route limit list must be non-empty."
    )
    assert "app.api.main.health" not in limiter._exempt_routes, (
        "/health must no longer be @limiter.exempt."
    )


@pytest.mark.anyio
async def test_infrastructure_reports_uncached_ttl_after_oidc_query_failure(
    client, admin_auth_header, test_db_session
):
    from sqlalchemy import text

    from app.core.persistent_config import TILE_CACHE_TTL
    from app.platform.cache.memory import InMemoryCacheProvider

    async def fail_enumeration(db, enabled_only):
        # A Python exception alone would leave the request transaction usable.
        await db.execute(text("SELECT 1 / 0"))

    await TILE_CACHE_TTL.set(test_db_session, 17)
    try:
        with (
            patch(
                "app.core.persistent_config._get_cache_safe",
                return_value=InMemoryCacheProvider(),
            ),
            patch(
                "app.modules.auth.oauth.service.list_providers",
                side_effect=fail_enumeration,
            ) as providers,
        ):
            response = await client.get(
                "/admin/infrastructure/", headers=admin_auth_header
            )
        providers.assert_awaited_once()
        assert response.status_code == 200
        assert response.json()["oidc_providers"] == {}
        assert response.json()["config"]["tile_cache_ttl"] == 17
    finally:
        await TILE_CACHE_TTL.reset(test_db_session)


@pytest.mark.anyio
async def test_infrastructure_reports_whether_a_worker_runs(
    client, admin_auth_header, test_db_session
):
    from sqlalchemy import text

    async def worker_status(age: str | None) -> dict:
        await test_db_session.execute(text("DELETE FROM catalog.procrastinate_workers"))
        if age is not None:
            await test_db_session.execute(
                text(
                    "INSERT INTO catalog.procrastinate_workers (last_heartbeat)"
                    " VALUES (now() - CAST(:age AS text)::interval)"
                ),
                {"age": age},
            )
        await test_db_session.commit()
        response = await client.get("/admin/infrastructure/", headers=admin_auth_header)
        assert response.status_code == 200
        return response.json()["health"]["worker"]

    try:
        assert (await worker_status("5 seconds"))["status"] == "ok"
        assert (await worker_status("5 minutes"))["status"] == "stopped"
        assert (await worker_status(None))["status"] == "stopped"
        assert "worker" not in (await client.get("/health")).json().get("providers", {})
    finally:
        await test_db_session.execute(text("DELETE FROM catalog.procrastinate_workers"))
        await test_db_session.commit()


@pytest.mark.anyio
async def test_a_worker_probe_that_fails_does_not_say_stopped():
    from app.observability.health.service import check_worker_health

    async def unreachable():
        raise ConnectionError("no answer")

    with patch("app.observability.health.service._worker_reported", unreachable):
        assert (await check_worker_health())["status"] == "error"


def test_infrastructure_response_schema():
    """InfrastructureResponse validates correctly."""
    resp = InfrastructureResponse(
        config=InfrastructureConfig(
            storage_provider="local",
            cache_provider="memory",
            database_type="docker-compose",
            database_pooler="internal",
            tile_cache="cdn",
            tile_cache_ttl=300,
            cdn_configured=False,
        ),
        health={
            "database": ProviderHealth(status="ok", latency_ms=1.5),
            "storage": ProviderHealth(status="ok", latency_ms=0.3),
            "cache": ProviderHealth(status="error", latency_ms=5000.0, error="timeout"),
        },
    )
    assert resp.config.storage_provider == "local"
    assert resp.health["cache"].error == "timeout"
