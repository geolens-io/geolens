"""API-side statement deadline: `SET LOCAL statement_timeout` on every
transaction the API engine opens.

Bound at the engine's `begin` event, not in `get_db` or a session
default, because >20 modules open request-scoped sessions directly via
`async_session()` and would otherwise run unbounded. Engine-scoped rather than
via `database_connect_args`, since that module is shared with the worker
engine, which legitimately runs long single statements (index builds, extent
derivation) that must stay unbounded. `SET LOCAL` (not asyncpg
`server_settings`) because a startup-packet deadline breaks PgBouncer's
`DB_USE_EXTERNAL_POOLER=true` topology, and a session-level `SET` would leak
across clients under transaction-mode pooling. A later `SET LOCAL` in the
same transaction still wins, which is how routes that need longer keep
working. Never add `statement_timeout` to PgBouncer's
`ignore_startup_parameters`: the deadline is then dropped in silence. The
plain `SET LOCAL` form matters for `tasks_postgis_refresh.py`, which sets
REPEATABLE READ after begin; a `SELECT set_config(...)` would take the
snapshot first and Postgres would refuse it (25001).

Deliberately not set: `idle_in_transaction_session_timeout`. The ingest job
route holds a transaction open across a ~300s `ogrinfo` subprocess, so any
value here would kill that working transaction along with an abandoned one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextvars import ContextVar

import structlog
from fastapi import Request
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import is_snapshot_connection, is_snapshot_session
from app.core.db.sqlstate import is_query_canceled

logger = structlog.get_logger(__name__)

_INSTALLED_ATTR = "_geolens_api_statement_timeout_installed"
_TIMED_OUT_READ_ATTR = "_geolens_timed_out_read"

# Read by the engine `begin` listener, so every transaction the request opens,
# on any session and after any commit, starts under the anonymous deadline.
_anonymous_read: ContextVar[bool] = ContextVar("anonymous_read", default=False)


def statement_timeout_ms() -> int:
    """The API-side deadline in milliseconds; 0 means no deadline."""
    from app.core.config import settings

    return max(0, int(settings.db_statement_timeout_seconds)) * 1000


def current_deadline_ms(*, snapshot: bool = False) -> int:
    """The deadline a transaction begun now would get, in milliseconds: the
    shortest of the limits that apply to it. 0 means none.

    The read limit applies only to a transaction on a read request's
    ``snapshot`` session.
    """
    from app.core.config import settings

    limits = [settings.db_statement_timeout_seconds]
    if snapshot:
        limits.append(settings.db_read_timeout_seconds)
    if _anonymous_read.get():
        limits.append(settings.db_anonymous_read_timeout_seconds)
    return min((int(limit) for limit in limits if limit > 0), default=0) * 1000


async def hold_to_anonymous_read_deadline(db: AsyncSession) -> None:
    """Hold the rest of the current request to the anonymous read deadline:
    *db*'s open transaction now, and every transaction begun after it."""
    _anonymous_read.set(True)
    if not db.in_transaction():
        return
    timeout_ms = current_deadline_ms(snapshot=is_snapshot_session(db))
    if timeout_ms:
        await db.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))


async def lift_read_deadline(db: AsyncSession) -> None:
    """Give the rest of *db*'s open snapshot transaction the API-wide deadline,
    or with none the connection's own, which the database role can set.
    Only for work an owner or admin asked for, after the access check."""
    timeout_ms = statement_timeout_ms()
    if current_deadline_ms(snapshot=True) != timeout_ms:
        await db.execute(
            text(f"SET LOCAL statement_timeout = {timeout_ms or 'DEFAULT'}")
        )


def is_timed_out_read(exc: DBAPIError) -> bool:
    """Whether *exc* is a statement timeout on a read request's snapshot session."""
    return getattr(exc, _TIMED_OUT_READ_ATTR, False)


def release_anonymous_read_deadline() -> None:
    """End the anonymous read deadline for transactions begun from here on."""
    _anonymous_read.set(False)


_BOUND_STATE = "anonymous_reads_bound"


async def bound_anonymous_reads(request: Request) -> AsyncIterator[None]:
    """Router dependency: a caller ``get_optional_user`` resolves to no one reads
    under the anonymous statement deadline for the rest of the request. Embed
    and share links read anonymously."""
    setattr(request.state, _BOUND_STATE, True)
    try:
        yield
    finally:
        release_anonymous_read_deadline()


async def bound_every_read() -> AsyncIterator[None]:
    """Route dependency for a read that resolves no caller: every transaction the
    request begins runs under the anonymous statement deadline."""
    _anonymous_read.set(True)
    try:
        yield
    finally:
        release_anonymous_read_deadline()


async def hold_if_anonymous_reads_bound(request: Request, db: AsyncSession) -> None:
    """Called once a request has resolved to no caller."""
    if getattr(request.state, _BOUND_STATE, False):
        await hold_to_anonymous_read_deadline(db)


def install_api_statement_timeout(engine) -> None:
    """Give every transaction *engine* opens the API's statement deadline.

    Idempotent via a sentinel on the sync engine, so repeated calls don't
    stack listeners. Call only from the API process. A transaction no limit
    applies to gets no statement.
    """
    sync_engine = engine.sync_engine
    # `is True`, not truthiness: the sentinel is one this function sets, and an
    # object that answers every attribute would otherwise report itself already
    # installed and silently leave the engine unbounded.
    if getattr(sync_engine, _INSTALLED_ATTR, False) is True:
        return

    @event.listens_for(sync_engine, "begin")
    def _apply_statement_timeout(conn) -> None:
        # `begin` also fires on AUTOCOMMIT connections (startup DDL and role
        # checks), where SET LOCAL has no transaction to live in and only warns.
        if conn.get_execution_options().get("isolation_level") == "AUTOCOMMIT":
            return
        # Plain `SET LOCAL`, not `SELECT set_config(...)` (see the module docstring).
        # `SET` takes no bind parameter, so the int is interpolated.
        timeout_ms = current_deadline_ms(snapshot=is_snapshot_connection(conn))
        if timeout_ms:
            conn.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))

    @event.listens_for(sync_engine, "handle_error")
    def _mark_timed_out_read(context) -> None:
        # The error handler sees only the exception, not the session it came from.
        exc = context.sqlalchemy_exception
        if (
            context.connection is not None
            and is_snapshot_connection(context.connection)
            and is_query_canceled(exc)
        ):
            setattr(exc, _TIMED_OUT_READ_ATTR, True)

    setattr(sync_engine, _INSTALLED_ATTR, True)
    logger.debug("api_statement_timeout_installed", timeout_ms=statement_timeout_ms())
