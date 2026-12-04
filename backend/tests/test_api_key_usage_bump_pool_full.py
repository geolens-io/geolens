"""A request whose API key use is due to be recorded still authenticates when
the connection pool has no free connection for the record."""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.core.db as db_module
from app.api.main import app
from app.core.config import settings
from app.core.dependencies import get_db
from app.modules.auth.models import ApiKey


async def test_a_stale_key_authenticates_with_the_pool_full(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    minted = await client.post(
        "/auth/api-keys/", json={"name": "pool full"}, headers=admin_auth_header
    )
    assert minted.status_code == 201, minted.text

    # The request's own session takes the only connection, so recording the
    # use has none to take.
    one_connection = create_async_engine(
        settings.test_database_url, pool_size=1, max_overflow=0, pool_timeout=10
    )
    sessions = async_sessionmaker(one_connection, expire_on_commit=False)

    async def get_db_on_one_connection():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(db_module, "async_session", sessions)
    monkeypatch.setitem(app.dependency_overrides, get_db, get_db_on_one_connection)
    try:
        resp = await client.get(
            "/auth/me/", headers={"X-Api-Key": minted.json()["key"]}
        )
    finally:
        await one_connection.dispose()

    assert resp.status_code == 200, resp.text
    await test_db_session.commit()
    assert (
        await test_db_session.scalar(
            select(ApiKey.last_used_at).where(ApiKey.id == minted.json()["id"])
        )
        is None
    )


async def test_a_stale_key_authenticates_when_the_record_gets_no_backend(
    client: AsyncClient, admin_auth_header: dict, monkeypatch
):
    """A pooler can hand out a connection whose first statement then waits
    for a free server; recording the use gives up on that wait too."""
    import asyncio

    from sqlalchemy import event
    from sqlalchemy.pool import NullPool
    from sqlalchemy.util import await_only

    minted = await client.post(
        "/auth/api-keys/", json={"name": "no backend"}, headers=admin_auth_header
    )
    assert minted.status_code == 201, minted.text

    release = asyncio.Event()
    pooled = create_async_engine(settings.test_database_url, poolclass=NullPool)

    def wait_for_a_server(*_args):
        if not release.is_set():
            await_only(release.wait())

    event.listen(pooled.sync_engine, "before_cursor_execute", wait_for_a_server)
    monkeypatch.setattr(
        db_module, "async_session", async_sessionmaker(pooled, expire_on_commit=False)
    )
    try:
        resp = await asyncio.wait_for(
            client.get("/auth/me/", headers={"X-Api-Key": minted.json()["key"]}),
            timeout=30,
        )
    finally:
        release.set()
        await pooled.dispose()

    assert resp.status_code == 200, resp.text
