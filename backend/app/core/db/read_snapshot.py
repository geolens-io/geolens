"""Read requests run on one read-only database snapshot.

Every GET and HEAD request, and every route marked with ``snapshot_read``,
gets a session whose transactions are REPEATABLE READ and READ ONLY, chosen
when the session is created, so authentication and the handler read the
same snapshot. Routes marked with ``read_committed_session`` keep a writable
READ COMMITTED session.

Two guards keep the snapshot whole. A snapshot session never commits. A
snapshot session may end its transaction to release its pooled connection
(``release_for_wait``), but it can't begin another one until the caller's
standing has been re-read there (``admit_next_snapshot`` is called by the
auth module's ``refresh_caller``), since state read in the first snapshot
would otherwise judge data read in the second. Transaction control on
the snapshot connection itself, a COMMIT statement or a connection-level
commit, is refused the same way.

A snapshot request never waits for a second pooled connection while it
holds its first. A side write the response doesn't need runs after the
session closes (``run_when_released``); a side read or write it does need
releases first. ``side_session`` refuses to open while the request's
snapshot session still holds its connection.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

import anyio
import structlog
from fastapi import Request
from sqlalchemy import Connection, event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

_SNAPSHOT = "read_snapshot"
_BEGINS = "read_snapshot_begins"
_ADMITTED = "read_snapshot_admitted"
_DEFERRED = "read_snapshot_deferred"

logger = structlog.stdlib.get_logger(__name__)

# The snapshot session of the request running in this context, if any.
_current_snapshot: ContextVar[AsyncSession | None] = ContextVar(
    "current_snapshot_session", default=None
)

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_QUOTED = re.compile(r'"((?:[^"]|"")*)"')
_ENDS_TRANSACTION = frozenset({"COMMIT", "END", "ABORT", "BEGIN"})
# SET [LOCAL | SESSION] followed by one of these changes the transaction's
# isolation or read-only mode, which PostgreSQL allows as its first statement.
_SETS_TRANSACTION = frozenset(
    {
        "TRANSACTION",
        "CHARACTERISTICS",
        "TRANSACTION_ISOLATION",
        "TRANSACTION_READ_ONLY",
        "TRANSACTION_DEFERRABLE",
    }
)
# Set on a snapshot connection whose transaction was rolled back while still
# checked out; a session's own rollback returns the connection, which clears it.
_ENDED = "read_snapshot_ended"

# Room for a few short writes; the export routes bound their shielded
# outcome writes the same way.
DEFERRED_WORK_SECONDS = 5

_READ_METHODS = frozenset({"GET", "HEAD"})

_BIND_ATTR = "_geolens_read_snapshot_bind"


class SnapshotSessionError(RuntimeError):
    """A snapshot session was asked to commit, or to read on in a new
    snapshot before the caller's standing was re-read."""


def snapshot_read() -> None:
    """Route marker: this non-GET route only reads, so it runs on one
    read-only snapshot like a GET."""


def read_committed_session() -> None:
    """Route marker: this GET or HEAD route keeps a writable READ COMMITTED
    session, because it writes or reads on after releasing its connection."""


def _route_marked(request: Request, marker: Callable[[], None]) -> bool:
    route = request.scope.get("route")
    return any(
        getattr(dependency, "dependency", None) is marker
        for dependency in getattr(route, "dependencies", ())
    )


def wants_snapshot(request: Request) -> bool:
    """Whether ``request`` reads on one read-only snapshot."""
    if request.method in _READ_METHODS:
        return not _route_marked(request, read_committed_session)
    return _route_marked(request, snapshot_read)


def _snapshot_bind(bind: AsyncEngine) -> AsyncEngine:
    # Kept on the engine itself: the option engine refers back to it, so a
    # weak-keyed cache would hold every engine a test run creates.
    engine = bind.sync_engine
    snapshot = getattr(engine, _BIND_ATTR, None)
    if snapshot is None:
        snapshot = bind.execution_options(
            isolation_level="REPEATABLE READ",
            postgresql_readonly=True,
            **{_SNAPSHOT: True},
        )
        event.listen(snapshot.sync_engine, "commit", _refuse_connection_commit)
        event.listen(snapshot.sync_engine, "rollback", _mark_snapshot_ended)
        event.listen(snapshot.sync_engine.pool, "checkin", _clear_snapshot_ended)
        event.listen(
            snapshot.sync_engine, "before_cursor_execute", _refuse_transaction_control
        )
        setattr(engine, _BIND_ATTR, snapshot)
    return snapshot


def _refuse_connection_commit(conn: Any) -> None:
    raise SnapshotSessionError("A read request's snapshot connection can't commit.")


def _mark_snapshot_ended(conn: Any) -> None:
    conn.info[_ENDED] = True


def _clear_snapshot_ended(dbapi_connection: Any, connection_record: Any) -> None:
    if connection_record is not None:
        connection_record.info.pop(_ENDED, None)


def _refuse_transaction_control(conn, cursor, statement, parameters, context, many):
    if conn.info.get(_ENDED):
        raise SnapshotSessionError(
            "A read request read on after its snapshot connection rolled back."
        )
    if _is_transaction_control(statement):
        raise SnapshotSessionError(
            "A read request's snapshot connection can't run transaction control."
        )


def _leading_words(statement: str, limit: int = 3) -> list[str]:
    """The first ``limit`` words of ``statement``, upper-cased, read past
    whitespace and comments as PostgreSQL reads them. Stops at the first
    token that isn't a word or an identifier, so literals are never read."""
    words: list[str] = []
    i, n = 0, len(statement)
    while i < n and len(words) < limit:
        if statement[i].isspace():
            i += 1
        elif statement.startswith("--", i):
            # PostgreSQL ends a line comment at a carriage return too.
            while i < n and statement[i] not in "\r\n":
                i += 1
        elif statement.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if statement.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif statement.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        elif match := _WORD.match(statement, i):
            words.append(match.group().upper())
            i = match.end()
        elif match := _QUOTED.match(statement, i):
            words.append(match.group(1).replace('""', '"').upper())
            i = match.end()
        else:
            break
    return words


def _is_transaction_control(statement: str) -> bool:
    """Whether ``statement`` ends, opens or reconfigures the transaction.
    Savepoint statements (SAVEPOINT, RELEASE, ROLLBACK TO) leave the
    snapshot whole, and SQLAlchemy issues them, so they stay allowed."""
    words = _leading_words(statement)
    if not words:
        return False
    first, rest = words[0], words[1:]
    if first in _ENDS_TRANSACTION:
        return True
    if first == "ROLLBACK":
        if rest[:1] in (["WORK"], ["TRANSACTION"]):
            rest = rest[1:]
        return rest[:1] != ["TO"]
    if first in ("START", "PREPARE"):
        return rest[:1] == ["TRANSACTION"]
    if first == "SET":
        if rest[:1] in (["LOCAL"], ["SESSION"]):
            rest = rest[1:]
        return bool(rest) and rest[0] in _SETS_TRANSACTION
    return False


def request_session(
    factory: async_sessionmaker[AsyncSession], request: Request | None
) -> AsyncSession:
    """A new session from ``factory`` in the mode ``request`` calls for."""
    if request is None or not wants_snapshot(request):
        return factory()
    session = factory(
        bind=_snapshot_bind(factory.kw["bind"]), info={_SNAPSHOT: True, _BEGINS: 0}
    )
    _current_snapshot.set(session)
    return session


def is_snapshot_session(session: AsyncSession | Session) -> bool:
    """Whether ``session`` reads on a request's read-only snapshot."""
    return session.info.get(_SNAPSHOT) is True


def is_snapshot_connection(conn: Connection) -> bool:
    """Whether ``conn`` was checked out by a snapshot session."""
    return conn.get_execution_options().get(_SNAPSHOT) is True


async def release_for_wait(session: AsyncSession) -> None:
    """End ``session``'s transaction so it holds no pooled connection while
    the request waits on something else.

    Loaded instances are detached first so they stay readable: a rollback
    would expire them. On a snapshot session the next transaction is refused
    until the caller's standing is re-read in it.
    """
    session.expunge_all()
    await session.rollback()


async def run_when_released(
    session: AsyncSession, work: Callable[[], Awaitable[None]]
) -> None:
    """Run ``work``, a side write the response doesn't need: now, unless
    ``session`` is a snapshot session still holding its pooled connection,
    in which case after the request closes it (see ``run_deferred``)."""
    if is_snapshot_session(session) and session.in_transaction():
        session.info.setdefault(_DEFERRED, []).append(work)
        return
    await work()


async def run_deferred(session: AsyncSession) -> None:
    """Run the work ``run_when_released`` put off, once ``session`` is closed.

    The run is shielded from cancel scopes, so a client that disconnects
    doesn't lose it, and bounded by ``DEFERRED_WORK_SECONDS`` in all, so
    shutdown can't wait on it. Work still pending at the bound, or when the
    task itself is cancelled, is dropped and logged with its count. A
    failure is logged and doesn't stop the rest.
    """
    pending = deque(session.info.pop(_DEFERRED, []))
    try:
        with anyio.move_on_after(DEFERRED_WORK_SECONDS, shield=True):
            while pending:
                try:
                    await pending[0]()
                except Exception as exc:  # broad: continue after response
                    # A deferred audit commit error can include unredacted SQL parameters.
                    logger.error(
                        "read_request_deferred_work_failed",
                        error_type=type(exc).__name__,
                    )
                pending.popleft()
    finally:
        if pending:
            logger.error("read_request_deferred_work_dropped", dropped=len(pending))


def _refuse_while_held(holding: AsyncSession | None) -> None:
    current = _current_snapshot.get()
    for held in (current, holding):
        if held is not None and held.in_transaction():
            raise SnapshotSessionError(
                "A second session was opened while the first still holds a connection."
            )


@asynccontextmanager
async def side_session(
    *, holding: AsyncSession | None = None
) -> AsyncIterator[AsyncSession]:
    """A session of its own, for a side read or write during a request.

    Refused while the request's snapshot session, or ``holding``, holds its
    pooled connection: waiting on a second connection while holding the first
    can exhaust the pool. Release it first, or put the work off with
    ``run_when_released``.
    """
    _refuse_while_held(holding)
    from app.core.db import async_session

    async with async_session() as session:
        yield session


@asynccontextmanager
async def snapshot_session(
    *, holding: AsyncSession | None = None
) -> AsyncIterator[AsyncSession]:
    """A read-only snapshot session of its own, under the same guards as a
    read request's, for reads made outside one. Refused like ``side_session``
    while ``holding`` holds a connection. Work it put off runs when it closes."""
    _refuse_while_held(holding)
    from app.core.db import async_session

    session = async_session(
        bind=_snapshot_bind(async_session.kw["bind"]),
        info={_SNAPSHOT: True, _BEGINS: 0},
    )
    try:
        async with session:
            yield session
    finally:
        await run_deferred(session)


def admit_next_snapshot(session: AsyncSession) -> None:
    """Let a snapshot session begin its next transaction. Only for code that
    re-reads the caller's standing as that transaction's first statement, or
    that reads nothing there the caller's standing would judge."""
    if is_snapshot_session(session) and not session.in_transaction():
        session.info[_ADMITTED] = session.info.get(_BEGINS, 0) + 1


@event.listens_for(Session, "before_commit")
def _refuse_commit(session: Session) -> None:
    # A savepoint release fires this too, and leaves the snapshot whole.
    if session.info.get(_SNAPSHOT) and not session.in_nested_transaction():
        raise SnapshotSessionError("A read request's snapshot session can't commit.")


@event.listens_for(Session, "after_begin")
def _refuse_unvetted_snapshot(session: Session, transaction: Any, connection: Any):
    info = session.info
    if not info.get(_SNAPSHOT) or transaction.nested:
        return
    begins = info.get(_BEGINS, 0) + 1
    info[_BEGINS] = begins
    if begins > 1 and info.get(_ADMITTED) != begins:
        raise SnapshotSessionError(
            "A read request's session began a new snapshot without re-reading "
            "the caller's standing."
        )
