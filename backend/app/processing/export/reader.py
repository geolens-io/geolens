"""Exports read their table as ``geolens_reader``, the role that can only read ``data``."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.sqlstate import sqlstate
from app.processing.ingest.metadata import _qtable

logger = structlog.stdlib.get_logger(__name__)

_SET_ROLE = "SET LOCAL ROLE geolens_reader"
# A policy enabled after the checks then fails the read instead of leaving rows
# out of the file.
_REFUSE_POLICIES = "SET LOCAL row_security = off"

# Run in this order on both connections an export reads through.
READER_SETTINGS = (_SET_ROLE, _REFUSE_POLICIES)

# No such role (invalid_parameter_value), or not allowed (insufficient_privilege).
_REFUSED = frozenset({"22023", "42501"})

_RELATION_SQL = text(
    "SELECT c.relkind = 'v' AS is_view, "
    "has_table_privilege(c.oid, 'SELECT') AS may_select, "
    "row_security_active(c.oid) AS policies_apply "
    "FROM pg_class AS c WHERE c.oid = to_regclass(CAST(:rel AS text))"
)


def _warn(check: str, **details: str) -> None:
    logger.warning(
        "export_reader_unavailable",
        check=check,
        detail="exporting as the database login",
        **details,
    )


async def _switch_if_allowed(db: AsyncSession, relation: str) -> bool:
    """Switch to the reader and check it there; False, with a warning, if it can't.

    A refused statement leaves the transaction to the caller's savepoint. A
    missing table is no failed check: the export then fails as the login.
    """
    # The table-level functions don't look below a view, whose own tables can
    # refuse the reader or filter its rows, so a view is planned instead. That
    # waits for a lock on them, as counting a registered view does.
    plan_view = text(f"SELECT 1 FROM {relation} WHERE false")
    check, error = "role", "refused"
    try:
        await db.execute(text(_SET_ROLE))
        check = "select"
        found = (await db.execute(_RELATION_SQL.bindparams(rel=relation))).one_or_none()
        if found is None:
            return False
        if found.may_select:
            if found.is_view:
                await db.execute(plan_view)
            check = "row_security"
            await db.execute(text(_REFUSE_POLICIES))
            if found.is_view:
                await db.execute(plan_view)
            if not found.policies_apply:
                return True
    except DBAPIError as exc:
        if sqlstate(exc) not in _REFUSED:
            raise
        error = str(exc.orig)
    _warn(check, relation=relation, error=error)
    return False


@asynccontextmanager
async def export_reader(
    db: AsyncSession,
    table_name: str,
    *,
    schema: str = "data",
    as_reader: bool | None = None,
) -> AsyncIterator[bool]:
    """Run the block's reads as ``geolens_reader``; yields whether they do.

    Without ``as_reader`` the reader is checked first: the login can assume it,
    it can SELECT from the table, and no row-level security applies to it
    there. A failed check logs a warning and the block runs as the login. Pass
    the yielded answer back to switch again, unchecked, in the same request's
    next transaction. Multi-tenant mode binds its own reader roles, so it never
    switches here.

    The block only reads. Leaving it rolls back to a savepoint, which restores
    the login and every other ``SET LOCAL`` even after a failed statement.
    """
    from app.core.tenancy import is_multi_tenant

    if as_reader is False or is_multi_tenant():
        yield False
        return
    savepoint = await db.begin_nested()
    try:
        if as_reader:
            for statement in READER_SETTINGS:
                await db.execute(text(statement))
        elif not await _switch_if_allowed(db, _qtable(table_name, schema=schema)):
            await savepoint.rollback()
        yield savepoint.is_active
    finally:
        if savepoint.is_active:
            await savepoint.rollback()


async def reader_can_create_views(db: AsyncSession) -> bool:
    """Whether the current role may create a temporary view; warns if not.

    PostgreSQL grants that to every role until an operator revokes it.
    """
    allowed = (
        await db.execute(
            text("SELECT has_database_privilege(current_database(), 'TEMPORARY')")
        )
    ).scalar_one()
    if not allowed:
        _warn("temporary")
    return allowed
