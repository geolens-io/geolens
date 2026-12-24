"""Work that waits for a session's transaction to commit."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import anyio
import structlog
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.util import await_only

logger = structlog.stdlib.get_logger(__name__)

# Public: a sender keeps its own timeout below this.
AFTER_COMMIT_WORK_SECONDS = 5
# How much longer the caller waits for timed-out work to clean up.
_CLEANUP_SECONDS = 1

_PENDING = "after_commit_pending"

# asyncio keeps only weak references to tasks, and a cancelled caller stops
# waiting for its own.
_running: set[asyncio.Task[None]] = set()


@dataclass
class _Pending:
    # The outermost transaction the waiting work belongs to. Compared rather
    # than cleared when it ends: a cancellation while it closes skips the event.
    transaction: SessionTransaction | None = None
    # Work not committed yet, each with the savepoint it was asked for under
    # (None outside any savepoint).
    waiting: list[tuple[SessionTransaction | None, Callable[[], Awaitable[None]]]] = (
        field(default_factory=list)
    )
    started: list[asyncio.Task[None]] = field(default_factory=list)


def run_after_commit(
    session: AsyncSession, work: Callable[[], Awaitable[None]]
) -> None:
    """Run ``work`` once ``session``'s outermost transaction has committed.

    ``work`` is dropped if that transaction, or a savepoint it was asked for
    under, rolls back or fails to commit. It belongs to the open transaction,
    or to the one this call begins, and never to a later one.

    ``session.commit()`` returns when the work ends or its time is up
    (``AFTER_COMMIT_WORK_SECONDS``). By then the session has given its
    connection back. A failure is logged by exception type and never raised
    to the caller.

    Keep a sender's own timeout below ``AFTER_COMMIT_WORK_SECONDS``. The limit
    can't stop work that runs in a thread, so with equal limits a send can be
    logged as failed after it arrived. All work of one transaction starts
    together and has the same few seconds: many events and a slow receiver can
    lose the last ones.

    ``work`` must not use ``session`` or anything that loads from it, nor call
    this again for it: read what it needs before this call. It sees the
    context variables of the commit, so capture tenant and request values
    before this call too.

    The work runs at most once. Once it has started, a disconnected client or
    a cancelled caller doesn't stop it. It is lost if the process stops before
    it ends. It is also lost if a cancellation or a lost connection interrupts
    the commit itself, although the database may have saved the change.
    """
    sync_session = session.sync_session
    if not sync_session.in_transaction():
        # Without a transaction to end, a rollback or close would leave the
        # work waiting for an unrelated commit.
        sync_session.begin()
    pending = sync_session.info.get(_PENDING)
    if pending is None:
        pending = sync_session.info[_PENDING] = _Pending()
        event.listen(sync_session, "after_commit", _start_committed)
        event.listen(sync_session, "after_transaction_end", _finish_ended)
    transaction = sync_session.get_transaction()
    if pending.transaction is not transaction:
        pending.transaction, pending.waiting = transaction, []
    pending.waiting.append((sync_session.get_nested_transaction(), work))


def _start_committed(session: Session) -> None:
    """Start the work of the transaction that just committed."""
    pending: _Pending = session.info[_PENDING]
    released = session.get_nested_transaction()
    if released is not None:
        # A savepoint release is not a commit: the transaction around it can
        # still roll back, so its work passes to that one.
        outer = released.parent
        while outer is not None and not outer.nested:
            outer = outer.parent
        pending.waiting = [
            (outer if owner is released else owner, work)
            for owner, work in pending.waiting
        ]
        return
    waiting, pending.waiting = pending.waiting, []
    if pending.transaction is not session.get_transaction():
        return
    # Started here and awaited once the transaction has closed: a cancellation
    # that lands while the connection is given back can't lose the work.
    for owner, work in waiting:
        if owner is not None:
            continue  # its savepoint was rolled back
        task = asyncio.create_task(_run(work))
        _running.add(task)
        task.add_done_callback(_running.discard)
        pending.started.append(task)


def _finish_ended(session: Session, transaction: SessionTransaction) -> None:
    """Wait for the committed work once the outermost transaction has closed."""
    if transaction.parent is not None:
        return
    pending: _Pending = session.info[_PENDING]
    started, pending.started = pending.started, []
    if started:
        await_only(_wait_for(started))


async def _wait_for(tasks: list[asyncio.Task[None]]) -> None:
    with anyio.CancelScope(shield=True):
        await asyncio.wait(tasks, timeout=AFTER_COMMIT_WORK_SECONDS + _CLEANUP_SECONDS)


async def _run(work: Callable[[], Awaitable[None]]) -> None:
    try:
        async with asyncio.timeout(AFTER_COMMIT_WORK_SECONDS):
            await work()
    except (Exception, asyncio.CancelledError) as exc:  # broad: already committed
        # The message may carry a payload, a URL or a credential.
        logger.error("after_commit_work_failed", error_type=type(exc).__name__)
