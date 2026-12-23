"""One database snapshot shared between transactions, and the table check.

A coordinator exports the snapshot and stays open, reading nothing, so it
holds no lock on any table. The catalog transaction and one reader per
feature table adopt it. MVCC doesn't cover a truncate, a rewrite or a
replaced column: inside the snapshot the catalog still shows the old file and
columns. So the facts each reader relies on are read again by OID on an
ordinary connection while the reader holds its lock.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.sql_text import quote_ident_for_text

_SNAPSHOT_ID = re.compile(r"[0-9A-F-]+")
_READ_ONLY = {"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
_FIRST_USER_OID = 16384
# How often a reader starts again when its table's name moved under it.
NAME_RETRIES = 3


class SnapshotGone(Exception):
    """The coordinator's snapshot can't be adopted any more."""


class TableChanged(Exception):
    """A table, or one under it, differs from the snapshot; ``missing`` when gone.

    ``oid`` is the checked table's, when known.
    """

    def __init__(self, *, missing: bool = False, oid: int | None = None):
        super().__init__("the table changed after the snapshot")
        self.missing = missing
        self.oid = oid


@dataclass(frozen=True)
class RelationFacts:
    """What a reader's rows depend on: each relation's OID, kind, file, live
    columns and view definition, including descendants and nested views.

    ``unresolved`` is set for a view that calls a function of its own, whose
    tables can't be found, and ``foreign`` when a foreign table is among them.
    """

    relations: tuple[tuple[int, str, int, tuple[tuple[int, str, int, int], ...]], ...]
    view_rules: tuple[tuple[int, bytes], ...]
    unresolved: bool
    foreign: bool


@asynccontextmanager
async def coordinator() -> AsyncIterator[tuple[str, datetime]]:
    """Export a snapshot and hold it until the block ends; yields its id and time."""
    from app.core.db import async_session

    async with async_session() as session:
        connection = await session.connection(execution_options=_READ_ONLY)
        # An operator's idle or transaction limit would end the snapshot while
        # the export is still adopting it.
        await session.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))
        if (connection.dialect.server_version_info or (0,)) >= (17,):
            await session.execute(text("SET LOCAL transaction_timeout = 0"))
        row = (await session.execute(text("SELECT pg_export_snapshot(), now()"))).one()
        try:
            yield row[0], row[1]
        finally:
            await session.rollback()


async def adopt(session: AsyncSession, snapshot_id: str) -> None:
    """Start ``session``'s transaction on the exported snapshot, read only.

    Must come before anything else in the transaction.
    """
    if not _SNAPSHOT_ID.fullmatch(snapshot_id):
        raise ValueError("not a snapshot id")
    await session.connection(execution_options=_READ_ONLY)
    try:
        await session.execute(text(f"SET TRANSACTION SNAPSHOT '{snapshot_id}'"))
    except DBAPIError:
        await session.rollback()
        raise SnapshotGone from None


async def relation_oid(session: AsyncSession, schema: str, name: str) -> int | None:
    """The OID ``schema.name`` has in ``session``'s snapshot.

    A plain catalog query, because ``to_regclass`` reads the current catalog.
    """
    return await session.scalar(
        text(
            "SELECT c.oid FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = :name"
        ),
        {"schema": schema, "name": name},
    )


async def current_name(session: AsyncSession, oid: int) -> tuple[str, str] | None:
    """``oid``'s schema and name as ``session`` sees them, or None when gone."""
    row = (
        await session.execute(
            text(
                "SELECT n.nspname, c.relname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = :oid"
            ),
            {"oid": oid},
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1])


_NEXT = text("""
    SELECT inhrelid FROM pg_inherits WHERE inhparent = ANY(:oids)
    UNION
    SELECT d.refobjid FROM pg_rewrite rw
    JOIN pg_class v ON v.oid = rw.ev_class AND v.relkind = 'v'
    JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = rw.oid
        AND d.refclassid = 'pg_class'::regclass AND d.refobjid <> rw.ev_class
    WHERE rw.ev_class = ANY(:oids)
""")
_CALLS_OWN_FUNCTION = text("""
    SELECT EXISTS (
        SELECT 1 FROM pg_rewrite rw
        JOIN pg_class v ON v.oid = rw.ev_class AND v.relkind = 'v'
        JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = rw.oid
            AND d.refclassid = 'pg_proc'::regclass AND d.refobjid >= :first
        WHERE rw.ev_class = ANY(:oids)
        -- An extension's functions, such as PostGIS's, aren't the database's own.
        AND NOT EXISTS (
            SELECT 1 FROM pg_depend e
            WHERE e.classid = 'pg_proc'::regclass AND e.objid = d.refobjid
                AND e.deptype = 'e'
        )
    )
""")
# A predicate can change without changing the view's columns or dependencies.
# Hash the stored rule visible to this snapshot, even before the reader locks it.
_RELATIONS = text("""
    SELECT c.oid::bigint, c.relkind::text, c.relfilenode::bigint,
           sha256(convert_to(rw.ev_action::text, 'UTF8'))
    FROM pg_class c
    LEFT JOIN pg_rewrite rw ON c.relkind = 'v' AND rw.ev_class = c.oid
        AND rw.rulename = '_RETURN'
    WHERE c.oid = ANY(:oids) ORDER BY c.oid
""")
_COLUMNS = text(
    "SELECT attrelid::bigint, attnum, attname, atttypid::bigint, atttypmod "
    "FROM pg_attribute WHERE attrelid = ANY(:oids) AND attnum > 0 "
    "AND NOT attisdropped ORDER BY attrelid, attnum"
)


async def relation_facts(session: AsyncSession, oid: int) -> RelationFacts | None:
    """The facts of ``oid`` and everything under it, as ``session`` sees them.

    Plain catalog queries, never ``pg_relation_filenode()``, which shows the
    current file inside any snapshot. None when ``oid`` is gone.
    """
    found = [oid]
    frontier = [oid]
    while frontier:
        rows = await session.execute(_NEXT, {"oids": frontier})
        frontier = [row[0] for row in rows if row[0] not in found]
        found += frontier
    relations = (await session.execute(_RELATIONS, {"oids": found})).all()
    if not any(row[0] == oid for row in relations):
        return None
    columns: dict[int, list[tuple[int, str, int, int]]] = {}
    for rel, num, name, type_oid, typmod in await session.execute(
        _COLUMNS, {"oids": found}
    ):
        columns.setdefault(rel, []).append((num, name, type_oid, typmod))
    unresolved = bool(
        await session.scalar(
            _CALLS_OWN_FUNCTION, {"oids": found, "first": _FIRST_USER_OID}
        )
    )
    return RelationFacts(
        relations=tuple(
            (rel, kind, filenode, tuple(columns.get(rel, ())))
            for rel, kind, filenode, _rule in relations
        ),
        view_rules=tuple(
            (rel, rule) for rel, _kind, _node, rule in relations if rule is not None
        ),
        unresolved=unresolved,
        foreign=any(kind == "f" for _rel, kind, _node, _rule in relations),
    )


async def lock_and_check(
    reader: AsyncSession,
    checker: AsyncSession,
    tables: Sequence[tuple[int, RelationFacts]],
) -> list[tuple[str, str]]:
    """Lock each table in ``reader`` and check it on ``checker``; return their names.

    The lock goes on each table's current name, and holds until ``reader``'s
    transaction ends. Check inheritance again after reading, since a parent
    can still gain a child under an access share lock.
    Raises ``NameMoved`` when a name moved between the lookup and the lock,
    and ``TableChanged`` when the facts differ or the table is gone.
    """
    names = []
    for oid, facts in tables:
        try:
            names.append(await _lock_and_check_one(reader, checker, oid, facts))
        except TableChanged as exc:
            exc.oid = oid
            raise
    return names


async def _lock_and_check_one(
    reader: AsyncSession,
    checker: AsyncSession,
    oid: int,
    facts: RelationFacts,
) -> tuple[str, str]:
    name = await _checked_name(checker, oid)
    kind = next(k for rel, k, _n, _c in facts.relations if rel == oid)
    qualified = qualified_name(*name)
    if kind in ("m", "f"):
        # LOCK TABLE refuses these; the first read takes the same lock.
        await reader.execute(text(f"SELECT 1 FROM {qualified} LIMIT 0"))
    else:
        await reader.execute(text(f"LOCK TABLE {qualified} IN ACCESS SHARE MODE"))
    if await _checked_name(checker, oid) != name:
        raise NameMoved
    if await relation_facts(checker, oid) != facts:
        await checker.rollback()
        raise TableChanged
    await checker.rollback()
    return name


_INHERITANCE = text(
    "SELECT inhparent, inhrelid, inhdetachpending FROM pg_inherits "
    "WHERE inhparent = ANY(:oids) ORDER BY inhparent, inhrelid"
)


async def check_inheritance(
    reader: AsyncSession, checker: AsyncSession, oid: int, facts: RelationFacts
) -> None:
    """Reject changes to inheritance after the last read, before releasing locks.

    ATTACH can commit under ACCESS SHARE. Planning can then include a child
    whose rows predate the snapshot. A child used by the read stays locked
    until rollback, so its attachment is still visible to the checker.
    """
    params = {"oids": [rel for rel, *_ in facts.relations]}
    expected = (await reader.execute(_INHERITANCE, params)).all()
    current = (await checker.execute(_INHERITANCE, params)).all()
    await checker.rollback()
    if current != expected:
        raise TableChanged(oid=oid)


class NameMoved(Exception):
    """A table's name moved between the lookup and the lock; start it again."""


async def _checked_name(checker: AsyncSession, oid: int) -> tuple[str, str]:
    name = await current_name(checker, oid)
    await checker.rollback()
    if name is None:
        raise TableChanged(missing=True)
    return name


def qualified_name(schema: str, name: str) -> str:
    """``schema.name`` quoted for ``text()``."""
    return f"{quote_ident_for_text(schema)}.{quote_ident_for_text(name)}"
