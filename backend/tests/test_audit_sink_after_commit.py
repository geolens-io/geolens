"""An audit sink that sends events elsewhere sends only committed changes."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager, contextmanager

import anyio
import pytest
from httpx import AsyncClient
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from structlog.testing import capture_logs

import app.core.db as db_module
from app.platform import after_commit
from app.platform.after_commit import run_after_commit
from app.platform.audit import AuditEvent, audit_emit
from app.platform.extensions.defaults import DefaultAuditSink
from tests.factories import create_dataset
from tests.test_audit_savepoint_isolation_1491 import _count_rows, audit_sinks
from tests.test_embed_denial_after_commit import _CommitLost, _lost_commits
from tests.test_map_group_sharing import layered, owned  # noqa: F401

pytestmark = pytest.mark.anyio


class ForwardingSink:
    """Sends each event once its transaction has committed."""

    def __init__(self) -> None:
        self.sent: list[AuditEvent] = []

    async def emit(self, session, event) -> None:
        async def send() -> None:
            self.sent.append(event)

        run_after_commit(session, send)

    @property
    def actions(self) -> list[str]:
        return [event.action for event in self.sent]


@pytest.fixture
def sink():
    forwarding = ForwardingSink()
    with audit_sinks(DefaultAuditSink(), forwarding):
        yield forwarding


@asynccontextmanager
async def _single_connection_session(session):
    """A session on a pool of one connection to ``session``'s database, and
    the pool."""
    pooled = create_async_engine(
        session.bind.sync_engine.url, pool_size=1, max_overflow=0
    )
    try:
        async with async_sessionmaker(pooled, expire_on_commit=False)() as own:
            yield own, pooled.sync_engine.pool
    finally:
        await pooled.dispose()


@contextmanager
def _cancelled_while_closing(session):
    """Expect a cancellation that lands as ``session`` gives its connection
    back, before SQLAlchemy reports the end of the transaction."""
    pool = session.bind.sync_engine.pool

    def cancel(dbapi_connection, record) -> None:
        dbapi_connection.driver_connection.terminate()
        raise asyncio.CancelledError

    sa_event.listen(pool, "checkin", cancel)
    try:
        with pytest.raises(asyncio.CancelledError):
            yield
    finally:
        sa_event.remove(pool, "checkin", cancel)


def _event(action: str = "after_commit.test") -> AuditEvent:
    return AuditEvent(user_id=None, action=action, resource_type="audit_test")


async def _commit_something_else(session) -> None:
    await session.execute(text("SELECT 1"))
    await session.commit()


async def test_a_commit_sends_once(test_db_session, sink):
    action = f"after_commit.{uuid.uuid4().hex[:8]}"

    await audit_emit(test_db_session, _event(action))
    assert sink.sent == [], "the event was sent before the commit"
    await test_db_session.commit()

    assert sink.actions == [action]
    assert await _count_rows(test_db_session, action) == 1

    # The session lives on: later transactions owe this event nothing.
    await test_db_session.commit()
    await audit_emit(test_db_session, _event("after_commit.second"))
    await test_db_session.commit()

    assert sink.actions == [action, "after_commit.second"]


async def test_a_rollback_sends_nothing(test_db_session, sink):
    await audit_emit(test_db_session, _event())
    await test_db_session.rollback()
    await _commit_something_else(test_db_session)

    assert sink.sent == []


async def test_a_closed_session_sends_nothing(test_db_session, sink):
    async with db_module.async_session() as abandoned:
        await audit_emit(abandoned, _event())
    await _commit_something_else(abandoned)
    await abandoned.close()

    assert sink.sent == []


async def test_a_failed_commit_sends_nothing(test_db_session, sink):
    await audit_emit(test_db_session, _event())
    with _lost_commits(test_db_session) as lose_next_commit:
        await lose_next_commit(test_db_session)
        with pytest.raises(_CommitLost):
            await test_db_session.commit()
    await test_db_session.rollback()
    await _commit_something_else(test_db_session)

    assert sink.sent == []


@pytest.mark.parametrize("released_inner", [False, True])
async def test_a_rolled_back_savepoint_sends_nothing(
    test_db_session, sink, released_inner
):
    await audit_emit(test_db_session, _event("after_commit.outside"))
    savepoint = await test_db_session.begin_nested()
    if released_inner:
        async with test_db_session.begin_nested():
            await audit_emit(test_db_session, _event("after_commit.inside"))
    else:
        await audit_emit(test_db_session, _event("after_commit.inside"))
    await savepoint.rollback()
    await test_db_session.commit()

    assert sink.actions == ["after_commit.outside"]


async def test_a_released_savepoint_sends_at_the_outer_commit(test_db_session, sink):
    async with test_db_session.begin_nested():
        await audit_emit(test_db_session, _event())
    assert sink.sent == [], "the event was sent at the savepoint's release"
    await test_db_session.commit()

    assert len(sink.sent) == 1


@pytest.mark.parametrize("ending", ["rollback", "close"])
async def test_work_asked_for_before_any_statement_belongs_to_that_transaction(
    test_db_session, ending
):
    ran = []

    async def work() -> None:
        ran.append(ending)

    async with db_module.async_session() as session:
        run_after_commit(session, work)
        await getattr(session, ending)()
        await _commit_something_else(session)
        assert ran == []

        run_after_commit(session, work)
        await session.commit()
        assert ran == [ending]


async def test_failing_work_is_logged_by_type_and_stops_nothing_else(test_db_session):
    ran = []

    async def fails() -> None:
        raise RuntimeError("payload-and-credential")

    async def cancels_itself() -> None:
        raise asyncio.CancelledError("payload-and-credential")

    async def works() -> None:
        ran.append("works")

    for work in (fails, cancels_itself, works):
        run_after_commit(test_db_session, work)
    with capture_logs() as logs:
        await test_db_session.commit()

    assert ran == ["works"]
    failures = [log for log in logs if log["event"] == "after_commit_work_failed"]
    assert failures == [
        {
            "event": "after_commit_work_failed",
            "log_level": "error",
            "error_type": error_type,
        }
        for error_type in ("RuntimeError", "CancelledError")
    ]


@pytest.mark.parametrize("ignores_cancellation", [False, True])
async def test_slow_work_does_not_hang_the_commit(
    test_db_session, monkeypatch, ignores_cancellation
):
    monkeypatch.setattr(after_commit, "AFTER_COMMIT_WORK_SECONDS", 0.05)
    monkeypatch.setattr(after_commit, "_CLEANUP_SECONDS", 0.05)
    release = asyncio.Event()
    ran = []

    async def slow() -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                if not ignores_cancellation:
                    raise

    async def quick() -> None:
        ran.append("quick")

    run_after_commit(test_db_session, slow)
    run_after_commit(test_db_session, quick)
    try:
        with capture_logs() as logs:
            async with asyncio.timeout(5):
                await test_db_session.commit()
    finally:
        release.set()

    assert ran == ["quick"]
    if not ignores_cancellation:
        assert [log["error_type"] for log in logs] == ["TimeoutError"]


async def test_the_connection_is_returned_before_the_work_ends(test_db_session):
    held = []

    async with _single_connection_session(test_db_session) as (session, pool):
        returned = asyncio.Event()

        async def work() -> None:
            async with asyncio.timeout(2):
                while pool.checkedout():
                    # test-wait: polls the pool, which has no event to wait on
                    await asyncio.sleep(0.01)
            held.append(pool.checkedout())
            returned.set()

        await session.execute(text("SELECT 1"))
        assert pool.checkedout() == 1
        run_after_commit(session, work)
        await session.commit()

    assert returned.is_set()
    assert held == [0]


async def test_a_client_disconnect_does_not_stop_the_work(test_db_session):
    """A disconnect cancels the request's scope while the commit waits for the
    work, which is once the connection has closed."""
    closed = asyncio.Event()
    finished = []
    committed_with = None

    def on_end(session, transaction) -> None:
        if transaction.parent is None:
            closed.set()

    # Registered before the helper's own listener, so it runs first: the helper
    # is waiting by the time the event wakes the work.
    sa_event.listen(test_db_session.sync_session, "after_transaction_end", on_end)

    with anyio.CancelScope() as request:

        async def work() -> None:
            await closed.wait()
            request.cancel()
            # test-wait: lets the cancellation reach the request
            await asyncio.sleep(0.05)
            finished.append("sent")

        run_after_commit(test_db_session, work)
        await test_db_session.commit()
        committed_with = list(finished)

    assert request.cancel_called
    assert committed_with == ["sent"], "the commit returned before the work ended"


async def test_a_cancellation_while_the_commit_closes_does_not_lose_the_work(
    test_db_session,
):
    finished = asyncio.Event()

    async def work() -> None:
        finished.set()

    async with db_module.async_session() as session:
        await session.execute(text("SELECT 1"))
        run_after_commit(session, work)
        with _cancelled_while_closing(session):
            await session.commit()

    await asyncio.wait_for(finished.wait(), 5)


@pytest.mark.parametrize("asks_again", [False, True])
async def test_a_rollback_cancelled_while_closing_sends_nothing(
    test_db_session, sink, asks_again
):
    """The session lives on and commits something else."""
    async with db_module.async_session() as session:
        await audit_emit(session, _event("after_commit.rolled_back"))
        with _cancelled_while_closing(session):
            await session.rollback()
        if asks_again:
            await audit_emit(session, _event("after_commit.committed"))
        await _commit_something_else(session)

    assert sink.actions == (["after_commit.committed"] if asks_again else [])


async def test_a_cancelled_caller_does_not_stop_the_work(test_db_session):
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work() -> None:
        started.set()
        await release.wait()
        finished.set()

    async def commit() -> None:
        async with db_module.async_session() as session:
            run_after_commit(session, work)
            await session.commit()

    caller = asyncio.create_task(commit())
    try:
        await asyncio.wait_for(started.wait(), 5)
        caller.cancel()
        await asyncio.wait({caller}, timeout=2)
        assert caller.cancelled(), "the cancelled caller still waits for the work"
    finally:
        release.set()
    await asyncio.wait_for(finished.wait(), 5)


async def test_a_refused_map_update_sends_nothing(
    client: AsyncClient,
    layered,  # noqa: F811
    test_db_session,
    sink,
):
    url, owner = f"/maps/{layered['map']}", layered["owner"]
    published = await client.put(url, json={"visibility": "public"}, headers=owner)
    assert published.status_code == 200, published.text
    assert sink.actions.count("map.update") == 1
    private = await create_dataset(
        test_db_session,
        created_by=uuid.UUID(layered["owner_id"]),
        visibility="private",
    )
    await test_db_session.commit()
    sink.sent.clear()

    refused = await client.put(
        url, json={"layers": [{"dataset_id": str(private.id)}]}, headers=owner
    )

    assert refused.status_code == 400, refused.text
    assert "non-public datasets" in refused.text
    assert "map.update" not in sink.actions
