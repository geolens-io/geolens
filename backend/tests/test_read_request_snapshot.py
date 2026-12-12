"""A read request's session is one REPEATABLE READ, READ ONLY snapshot that
never commits and never reads on in a new snapshot before the caller's
standing is re-read."""

from __future__ import annotations

import uuid

import anyio
import pytest
import sqlalchemy
import structlog.testing
from fastapi import Depends, HTTPException
from fastapi.routing import APIRoute
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool
from starlette.requests import Request

import app.core.db as db_module
from app.core.config import settings
from app.core.db.read_snapshot import (
    SnapshotSessionError,
    is_snapshot_session,
    read_committed_session,
    release_for_wait,
    request_session,
    snapshot_read,
)
from app.modules.auth.models import User
from app.modules.auth.permissions import refresh_caller
from app.platform.audit import AuditEvent, audit_emit
from app.platform.request_credential import ApiKeyCredential, record_api_key

pytestmark = pytest.mark.anyio


def _endpoint() -> None:
    return None


def _request(method: str, *, marker=None) -> Request:
    dependencies = [Depends(marker)] if marker is not None else None
    route = APIRoute("/probe", _endpoint, methods=[method], dependencies=dependencies)
    return Request({"type": "http", "method": method, "headers": [], "route": route})


@pytest.fixture
def writer():
    """A second connection, committing outside the request's transaction."""
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    yield engine
    engine.dispose()


async def _mode(session) -> tuple[str, str]:
    isolation = (await session.execute(text("SHOW transaction_isolation"))).scalar()
    read_only = (await session.execute(text("SHOW transaction_read_only"))).scalar()
    return isolation, read_only


@pytest.mark.parametrize(
    ("method", "marker", "expected"),
    [
        ("GET", None, ("repeatable read", "on")),
        ("HEAD", None, ("repeatable read", "on")),
        ("POST", None, ("read committed", "off")),
        ("POST", snapshot_read, ("repeatable read", "on")),
        ("GET", read_committed_session, ("read committed", "off")),
    ],
    ids=["get", "head", "post", "post-snapshot-read", "get-read-committed"],
)
async def test_the_request_method_and_route_marker_choose_the_session_mode(
    client, method, marker, expected
):
    async with request_session(
        db_module.async_session, _request(method, marker=marker)
    ) as session:
        assert await _mode(session) == expected
        assert is_snapshot_session(session) is (expected[1] == "on")


async def test_a_snapshot_session_refuses_to_commit(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SELECT 1"))
        with pytest.raises(SnapshotSessionError):
            await session.commit()


async def test_a_snapshot_session_refuses_a_flushed_write(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        user = (await session.execute(select(User).limit(1))).scalar_one()
        user.email = f"{uuid.uuid4().hex}@example.com"
        with pytest.raises(DBAPIError, match="read-only transaction"):
            await session.flush()


async def test_a_snapshot_session_reads_one_snapshot(client, writer):
    marker = f"snap-{uuid.uuid4().hex[:12]}"
    async with request_session(db_module.async_session, _request("GET")) as session:
        before = (
            await session.execute(text("SELECT count(*) FROM catalog.roles"))
        ).scalar()
        with writer.begin() as conn:
            conn.execute(
                text("INSERT INTO catalog.roles (name) VALUES (:n)"), {"n": marker}
            )
        try:
            after = (
                await session.execute(text("SELECT count(*) FROM catalog.roles"))
            ).scalar()
        finally:
            with writer.begin() as conn:
                conn.execute(
                    text("DELETE FROM catalog.roles WHERE name = :n"), {"n": marker}
                )
    assert after == before


async def test_a_new_snapshot_is_refused_until_the_caller_is_re_read(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        user = (
            await session.execute(select(User).where(User.username == "admin"))
        ).scalar_one()
        await release_for_wait(session)
        with pytest.raises(SnapshotSessionError):
            await session.execute(text("SELECT 1"))
        await session.rollback()
        roles = await refresh_caller(session, user)
        assert isinstance(roles, set)
        assert (await session.execute(text("SELECT 1"))).scalar() == 1


async def test_a_connection_level_statement_is_refused_after_a_release(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SELECT 1"))
        await release_for_wait(session)
        with pytest.raises(SnapshotSessionError):
            await session.connection()


async def test_a_released_read_committed_session_reads_on(client):
    async with request_session(db_module.async_session, _request("POST")) as session:
        await session.execute(text("SELECT 1"))
        await release_for_wait(session)
        assert (await session.execute(text("SELECT 1"))).scalar() == 1


async def test_a_caller_deactivated_during_a_wait_gets_401(
    client, admin_auth_header, writer
):
    from tests.factories import create_user

    _headers, user_id = await create_user(client, admin_auth_header, "viewer")
    async with request_session(db_module.async_session, _request("GET")) as session:
        user = await session.get(User, uuid.UUID(user_id))
        await release_for_wait(session)
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET is_active = false, status = 'suspended' WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )
        with pytest.raises(HTTPException) as refused:
            await refresh_caller(session, user)
    assert refused.value.status_code == 401


async def test_a_session_token_revoked_during_a_wait_gets_401(
    client, admin_auth_header, writer
):
    from tests.factories import create_user

    _headers, user_id = await create_user(client, admin_auth_header, "viewer")
    async with request_session(db_module.async_session, _request("GET")) as session:
        user = await session.get(User, uuid.UUID(user_id))
        await release_for_wait(session)
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET token_version = token_version + 1 "
                    "WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )
        with pytest.raises(HTTPException) as refused:
            await refresh_caller(session, user)
    assert refused.value.status_code == 401


async def test_an_api_key_revoked_during_a_wait_gets_401(
    client, admin_auth_header, writer
):
    from tests.factories import create_user

    headers, user_id = await create_user(client, admin_auth_header, "viewer")
    created = await client.post(
        "/auth/api-keys/", json={"name": "snapshot"}, headers=headers
    )
    assert created.status_code == 201, created.text
    key_id = uuid.UUID(created.json()["id"])
    async with request_session(db_module.async_session, _request("GET")) as session:
        user = await session.get(User, uuid.UUID(user_id))
        record_api_key(
            session,
            ApiKeyCredential(id=key_id, scope=created.json()["scope"], dataset_id=None),
        )
        await release_for_wait(session)
        assert await refresh_caller(session, user) == {"viewer"}
        await release_for_wait(session)
        with writer.begin() as conn:
            conn.execute(
                text("UPDATE catalog.api_keys SET is_active = false WHERE id = :id"),
                {"id": key_id},
            )
        with pytest.raises(HTTPException) as refused:
            await refresh_caller(session, user)
    _delete_key(writer, key_id)
    assert refused.value.status_code == 401


async def test_roles_changed_during_a_wait_are_re_read(
    client, admin_auth_header, writer
):
    from tests.factories import create_user

    _headers, user_id = await create_user(client, admin_auth_header, "viewer")
    async with request_session(db_module.async_session, _request("GET")) as session:
        user = await session.get(User, uuid.UUID(user_id))
        await release_for_wait(session)
        with writer.begin() as conn:
            conn.execute(
                text("DELETE FROM catalog.user_roles WHERE user_id = :id"),
                {"id": uuid.UUID(user_id)},
            )
        assert await refresh_caller(session, user) == set()


async def test_an_audit_event_on_a_snapshot_session_is_committed(client):
    resource_id = uuid.uuid4()
    async with request_session(db_module.async_session, _request("GET")) as session:
        await audit_emit(
            session,
            AuditEvent(
                user_id=None,
                action="dataset.view",
                resource_type="dataset",
                resource_id=resource_id,
            ),
        )
    async with db_module.async_session() as check:
        found = (
            await check.execute(
                text("SELECT count(*) FROM catalog.audit_logs WHERE resource_id = :r"),
                {"r": resource_id},
            )
        ).scalar()
    assert found == 1


async def test_get_requests_run_on_the_snapshot_and_posts_do_not(
    client, admin_auth_header, monkeypatch
):
    from app.api.middleware import body_limit

    # The middleware re-reads the upload limit on a session of its own once its
    # cache expires, which is no part of the request's snapshot.
    monkeypatch.setattr(body_limit, "_LIMIT_CACHE_TTL", float("inf"))
    seen: list[dict] = []

    def _record(conn, cursor, statement, params, context, many):
        options = conn.get_execution_options()
        seen.append(
            {
                "isolation": options.get("isolation_level"),
                "read_only": options.get("postgresql_readonly", False),
                "statement": statement,
            }
        )

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        response = await client.get("/datasets/", headers=admin_auth_header)
        get_modes = list(seen)
        seen.clear()
        posted = await client.post(
            "/search/saved/",
            json={"name": f"snap {uuid.uuid4().hex[:8]}", "params": {}},
            headers=admin_auth_header,
        )
        post_modes = list(seen)
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    assert response.status_code == 200, response.text
    assert get_modes
    off_snapshot = [
        m
        for m in get_modes
        if (m["isolation"], m["read_only"]) != ("REPEATABLE READ", True)
    ]
    assert off_snapshot == []
    assert posted.status_code < 500, posted.text
    assert post_modes
    assert [m for m in post_modes if m["read_only"]] == []


async def test_a_savepoint_on_a_snapshot_session_keeps_the_snapshot(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        async with session.begin_nested():
            await session.execute(text("SELECT 1"))
        assert (await session.execute(text("SELECT 1"))).scalar() == 1


async def test_a_feed_reader_deactivated_during_the_render_wait_gets_401(
    client, admin_auth_header, writer, monkeypatch
):
    from app.modules.catalog.datasets.api import feed_response
    from tests.factories import create_user

    headers, user_id = await create_user(client, admin_auth_header, "viewer")
    release = feed_response.release_for_wait

    async def release_then_deactivate(session) -> None:
        await release(session)
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET is_active = false, status = 'suspended' "
                    "WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )

    monkeypatch.setattr(feed_response, "release_for_wait", release_then_deactivate)
    response = await client.get("/datasets/dcat/?limit=9401", headers=headers)
    assert response.status_code == 401, response.text


async def test_release_connection_keeps_a_snapshot_sessions_transaction(client):
    from app.core.db import release_connection

    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SELECT 1"))
        await release_connection(session)
        assert session.in_transaction()
        assert (await session.execute(text("SELECT 1"))).scalar() == 1


async def test_a_connection_level_commit_is_refused(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SELECT 1"))
        connection = await session.connection()
        with pytest.raises(SnapshotSessionError):
            await connection.commit()


@pytest.mark.parametrize(
    "statement", ["COMMIT", "END", "ROLLBACK", "BEGIN", "SET TRANSACTION READ WRITE"]
)
async def test_transaction_control_on_the_snapshot_connection_is_refused(
    client, statement
):
    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SELECT 1"))
        with pytest.raises(SnapshotSessionError):
            await session.execute(text(statement))


async def test_a_side_session_is_refused_while_the_snapshot_holds_its_connection(
    client,
):
    from app.core.db.read_snapshot import side_session

    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SELECT 1"))
        with pytest.raises(SnapshotSessionError):
            async with side_session():
                pass
        await release_for_wait(session)
        async with side_session() as side:
            assert (await side.execute(text("SELECT 1"))).scalar() == 1


async def test_an_audit_event_lands_when_the_pool_has_one_connection(
    client, monkeypatch
):
    import time

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.db.read_snapshot import run_deferred

    engine = create_async_engine(
        settings.test_database_url, pool_size=1, max_overflow=0, pool_timeout=2
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "async_session", factory)
    resource_id = uuid.uuid4()
    started = time.monotonic()
    try:
        session = request_session(factory, _request("GET"))
        async with session:
            await session.execute(text("SELECT 1"))
            await audit_emit(
                session,
                AuditEvent(
                    user_id=None,
                    action="dataset.view",
                    resource_type="dataset",
                    resource_id=resource_id,
                ),
            )
        await run_deferred(session)
        elapsed = time.monotonic() - started
        async with factory() as check:
            found = (
                await check.execute(
                    text(
                        "SELECT count(*) FROM catalog.audit_logs WHERE resource_id = :r"
                    ),
                    {"r": resource_id},
                )
            ).scalar()
    finally:
        await engine.dispose()
    assert found == 1
    assert elapsed < 2


async def test_concurrent_audited_reads_finish_on_a_one_connection_pool(
    client, admin_auth_header, test_db_session, monkeypatch
):
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import tests.conftest as conftest
    from tests.factories import create_dataset, create_user, get_user_id

    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )
    callers = [
        (await create_user(client, admin_auth_header, "viewer"))[0] for _ in range(3)
    ]
    engine = create_async_engine(
        settings.test_database_url, pool_size=1, max_overflow=0, pool_timeout=5
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "async_session", factory)
    monkeypatch.setattr(conftest, "_client_session_factory", factory)
    try:
        responses = await asyncio.wait_for(
            asyncio.gather(
                *(client.get(f"/datasets/{dataset.id}", headers=h) for h in callers)
            ),
            timeout=20,
        )
        async with factory() as check:
            found = (
                await check.execute(
                    text(
                        "SELECT count(*) FROM catalog.audit_logs "
                        "WHERE resource_id = :r AND action = 'dataset.view'"
                    ),
                    {"r": dataset.id},
                )
            ).scalar()
    finally:
        await engine.dispose()
    assert [r.status_code for r in responses] == [200, 200, 200]
    assert found == 3


async def test_an_api_key_expired_during_a_wait_gets_401(
    client, admin_auth_header, writer
):
    from tests.factories import create_user

    headers, user_id = await create_user(client, admin_auth_header, "viewer")
    created = await client.post(
        "/auth/api-keys/", json={"name": "expiring"}, headers=headers
    )
    assert created.status_code == 201, created.text
    key_id = uuid.UUID(created.json()["id"])
    try:
        async with request_session(db_module.async_session, _request("GET")) as session:
            user = await session.get(User, uuid.UUID(user_id))
            record_api_key(
                session, ApiKeyCredential(id=key_id, scope="read_only", dataset_id=None)
            )
            await release_for_wait(session)
            with writer.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE catalog.api_keys "
                        "SET expires_at = now() - interval '1 second' WHERE id = :id"
                    ),
                    {"id": key_id},
                )
            with pytest.raises(HTTPException) as refused:
                await refresh_caller(session, user)
    finally:
        _delete_key(writer, key_id)
    assert refused.value.status_code == 401


async def test_get_db_runs_put_off_work_after_closing_the_session(client):
    from app.core.db.read_snapshot import run_when_released
    from app.core.dependencies import get_db

    held_when_run: list[bool] = []

    async def work() -> None:
        held_when_run.append(session.in_transaction())

    sessions = get_db(_request("GET"))
    session = await sessions.__anext__()
    await session.execute(text("SELECT 1"))
    await run_when_released(session, work)
    assert held_when_run == []
    with pytest.raises(StopAsyncIteration):
        await sessions.__anext__()
    assert held_when_run == [False]


async def test_a_connection_level_rollback_ends_reading_on_the_snapshot(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SELECT 1"))
        connection = await session.connection()
        await connection.rollback()
        with pytest.raises(SnapshotSessionError):
            await session.execute(text("SELECT 1"))


@pytest.mark.parametrize(
    "statement",
    [
        "/* x */ COMMIT",
        "-- x\rCOMMIT",
        "-- x\rEND",
        "/* a /* nested */ b */ ABORT",
        "START/**/TRANSACTION",
        "SET LOCAL TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE",
        "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE",
        "SET/**/TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE",
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE",
        "SET LOCAL transaction_read_only = off",
        "SET \"transaction_isolation\" = 'read committed'",
    ],
)
async def test_transaction_control_hidden_by_comments_or_set_forms_is_refused(
    client, statement
):
    async with request_session(db_module.async_session, _request("GET")) as session:
        with pytest.raises(SnapshotSessionError):
            await session.execute(text(statement))
        assert await _mode(session) == ("repeatable read", "on")


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT 'COMMIT'",
        "-- COMMIT\nSELECT 1",
        "/* SET TRANSACTION */ SELECT 1",
        "SET LOCAL statement_timeout = 1000",
    ],
)
async def test_reads_that_mention_transaction_control_run(client, statement):
    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text(statement))
        assert await _mode(session) == ("repeatable read", "on")


async def test_savepoint_statements_on_the_snapshot_connection_run(client):
    async with request_session(db_module.async_session, _request("GET")) as session:
        await session.execute(text("SAVEPOINT a"))
        await session.execute(text("ROLLBACK TO SAVEPOINT a"))
        await session.execute(text("ROLLBACK WORK TO a"))
        await session.execute(text("RELEASE SAVEPOINT a"))
        assert await _mode(session) == ("repeatable read", "on")


async def test_get_db_runs_put_off_work_when_its_exit_is_cancelled(client):
    from app.core.db.read_snapshot import run_when_released, side_session
    from app.core.dependencies import get_db

    ran: list[object] = []

    async def work() -> None:
        # test-wait: the put-off work must still be running when the cancelled exit reaches it
        await anyio.sleep(0.05)
        async with side_session() as side:
            ran.append((await side.execute(text("SELECT 7"))).scalar())

    sessions = get_db(_request("GET"))
    session = await sessions.__anext__()
    await session.execute(text("SELECT 1"))
    await run_when_released(session, work)
    with anyio.CancelScope() as scope:
        scope.cancel()
        with pytest.raises(StopAsyncIteration):
            await sessions.__anext__()
    assert ran == [7]


async def test_put_off_work_past_the_bound_is_dropped_and_logged(client, monkeypatch):
    from app.core.db import read_snapshot
    from app.core.dependencies import get_db

    monkeypatch.setattr(read_snapshot, "DEFERRED_WORK_SECONDS", 0.1)
    ran: list[str] = []

    async def stuck() -> None:
        # test-wait: stands for work that outlasts the patched 0.1 s bound, which cancels it
        await anyio.sleep(30)
        ran.append("stuck")

    async def after() -> None:
        ran.append("after")

    sessions = get_db(_request("GET"))
    session = await sessions.__anext__()
    await session.execute(text("SELECT 1"))
    await read_snapshot.run_when_released(session, stuck)
    await read_snapshot.run_when_released(session, after)
    with structlog.testing.capture_logs() as captured:
        with pytest.raises(StopAsyncIteration):
            await sessions.__anext__()
    assert ran == []
    dropped = [
        e for e in captured if e["event"] == "read_request_deferred_work_dropped"
    ]
    assert [e["dropped"] for e in dropped] == [2]


async def test_a_write_put_off_on_a_snapshot_session_lands_when_it_closes(client):
    from app.core.db.read_snapshot import snapshot_session

    resource_id = uuid.uuid4()
    async with snapshot_session() as session:
        await session.execute(text("SELECT 1"))
        await audit_emit(
            session,
            AuditEvent(
                user_id=None,
                action="dataset.view",
                resource_type="dataset",
                resource_id=resource_id,
            ),
        )
    async with db_module.async_session() as check:
        found = (
            await check.execute(
                text("SELECT count(*) FROM catalog.audit_logs WHERE resource_id = :r"),
                {"r": resource_id},
            )
        ).scalar()
    assert found == 1


def _delete_key(writer, key_id) -> None:
    """A leftover key would block a schema downgrade later in the run."""
    with writer.begin() as conn:
        conn.execute(
            text("DELETE FROM catalog.api_keys WHERE id = :id"), {"id": key_id}
        )
