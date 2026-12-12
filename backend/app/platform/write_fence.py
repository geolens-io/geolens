"""What a write was admitted on, and the fence that refuses one judged too early.

A write to a map, its layers, its links or a sharing grant is checked when the
request starts and again once it holds every row it waits on. Guards record
what they checked on the session's ``WriteScope``;
``write_recheck.recheck_after_locks`` judges all of it again. The session
events here count the locking statements a transaction runs and refuse a
guarded write that follows a lock nothing was judged after, or that no caller
was recorded for. Code that writes these tables for no caller says so with
``system_write``.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import TextClause, event, inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from app.core.identity import Identity

# Tables whose every insert, update and delete is fenced.
GUARDED_TABLES = frozenset(
    {
        "maps",
        "map_layers",
        "map_group_grants",
        "dataset_group_grants",
        "map_share_tokens",
        "embed_tokens",
    }
)
# Tables fenced only when an update changes one of these columns.
GUARDED_COLUMNS = {"records": frozenset({"visibility"})}

_SCOPE = "write_scope"

_LOCKING_TEXT = re.compile(
    r"pg_(try_)?advisory_xact_lock"
    r"|\bFOR\s+(NO\s+KEY\s+)?UPDATE\b"
    r"|\bFOR\s+(KEY\s+)?SHARE\b",
    re.IGNORECASE,
)

# The parent a new guarded row references, by column, and the held set its
# id must be in.
_PARENT_COLUMNS = {"map_id": "maps", "dataset_id": "datasets", "group_id": "groups"}


class UncheckedWrite(RuntimeError):
    """A map or sharing write ran without being judged after its last lock."""


class CallerAdmission(NamedTuple):
    """The session-token facts a stored account was admitted with."""

    token_version: int | None
    sessions_revoked_at: datetime | None


@dataclass(frozen=True)
class Standing:
    """The caller as committed when the write was last judged. ``roles`` are
    the ones the request is judged by, without admin for a publish or
    map_author key."""

    identity: Identity | None
    roles: frozenset[str] = frozenset()
    is_admin: bool = False


@dataclass
class WriteScope:
    """What one transaction's guards admitted, and which rows it holds."""

    caller: Identity | None = None
    caller_id: uuid.UUID | None = None
    # None for a caller that is not a stored account, whose session token
    # the identity extension judges.
    admission: CallerAdmission | None = None
    map_edits: set[uuid.UUID] = field(default_factory=set)
    map_reads: set[uuid.UUID] = field(default_factory=set)
    dataset_reads: dict[uuid.UUID, Callable[[set[uuid.UUID]], Exception]] = field(
        default_factory=dict
    )
    dataset_writes: dict[uuid.UUID, Any] = field(default_factory=dict)
    groups: dict[uuid.UUID, Callable[[], Exception]] = field(default_factory=dict)
    public: bool = False
    caller_row: bool = False
    # Bumped by each new requirement, so a judgement made before it is stale.
    revision: int = 0
    locks: int = 0
    judged: tuple[int, int] | None = None
    standing: Standing | None = None
    caller_row_held: bool = False
    # ``datasets`` are held against deletion; ``dataset_shares`` are the
    # datasets whose catalog rows a share took for writing.
    held: dict[str, set[uuid.UUID]] = field(
        default_factory=lambda: {
            "maps": set(),
            "datasets": set(),
            "groups": set(),
            "dataset_shares": set(),
        }
    )
    # Maps this transaction inserted, which a rollback takes back.
    created_maps: set[uuid.UUID] = field(default_factory=set)
    system: list[str] = field(default_factory=list)
    # False for a session whose owner writes rows directly and answers for
    # them itself, as a test does with its fixtures.
    fenced: bool = True
    _savepoints: dict[
        int, tuple[int, dict[str, set[uuid.UUID]], bool, set[uuid.UUID]]
    ] = field(default_factory=dict)

    def act_as(self, user: Identity) -> None:
        """Make ``user`` the caller the requirements belong to. Another
        caller's requirements are dropped, as a guard's latest check wins."""
        if self.caller_id == user.id:
            return
        self._forget_requirements()
        self.caller = user
        self.caller_id = user.id
        self.admission = caller_admission(user)
        self.revision += 1

    def is_current(self) -> bool:
        """Whether the last judgement covers every lock and requirement."""
        return self.judged == (self.locks, self.revision)

    def judged_now(self, standing: Standing) -> None:
        self.standing = standing
        self.judged = (self.locks, self.revision)

    def settle(self) -> None:
        """Close the judgement of what was written so far, for a transaction
        that goes on to take rows those writes never touch. A later guarded
        write is judged afresh."""
        self.judged = self.standing = None

    def hold(self, kind: str, ids: Iterable[uuid.UUID]) -> None:
        """Record rows of ``kind`` (maps, datasets, groups) this transaction
        locked, so a new row that references one waits on nothing."""
        self.held[kind].update(ids)

    def holds(self, kind: str, ids: Iterable[uuid.UUID]) -> bool:
        return set(ids) <= self.held[kind]

    def _forget_requirements(self, *, caller: bool = True) -> None:
        if caller:
            self.caller = self.caller_id = self.admission = None
        self.map_edits.clear()
        self.map_reads.clear()
        self.dataset_reads.clear()
        self.dataset_writes.clear()
        self.groups.clear()
        self.public = self.caller_row = False

    def _forget_maps(self, map_ids: set[uuid.UUID]) -> None:
        """Drop what was recorded about maps a rolled-back savepoint made."""
        self.map_edits -= map_ids
        self.map_reads -= map_ids
        self.created_maps -= map_ids

    def _transaction_ended(self, *, committed: bool) -> None:
        # A rollback keeps the caller: the account it was admitted as is
        # expired by then, and its admission facts can't be read again. What
        # the transaction asked of the caller goes with it either way, so
        # the next one on this session is judged for its own writes only.
        self._forget_requirements(caller=committed)
        self.created_maps.clear()
        self.locks = 0
        self.judged = self.standing = None
        self.caller_row_held = False
        for ids in self.held.values():
            ids.clear()
        self._savepoints.clear()


def caller_admission(user: Identity) -> CallerAdmission | None:
    """What ``user``'s session was admitted with, or None for a caller that
    carries none."""
    state = inspect(user, raiseerr=False)
    if state is None:
        # A snapshot of a signed-in account carries its own.
        version = getattr(user, "token_version", None)
        if version is None:
            return None
        return CallerAdmission(version, getattr(user, "sessions_revoked_at", None))
    # Only a stored account is a mapped instance that carries a token version.
    if not hasattr(type(user), "token_version"):
        return None
    # Read off the instance as loaded: an attribute a rollback expired would
    # load lazily, which an async session refuses.
    loaded = state.dict
    return CallerAdmission(
        loaded.get("token_version"), loaded.get("sessions_revoked_at")
    )


def write_scope(session: AsyncSession | Session) -> WriteScope:
    """The scope of ``session``'s current transaction, created on first use.
    A stand-in that keeps no ``info`` gets a scope of its own each time,
    unfenced, since it runs no statements to fence."""
    info = session.info
    if not isinstance(info, dict):
        return WriteScope(fenced=False)
    scope = info.get(_SCOPE)
    if scope is None:
        scope = info[_SCOPE] = WriteScope()
    return scope


@contextmanager
def system_write(session: AsyncSession | Session, reason: str) -> Iterator[None]:
    """Let the block write fenced tables for no caller: a sweep, a seed, a
    cascade the database would otherwise run. ``reason`` says why nobody is
    there to judge."""
    scope = write_scope(session)
    scope.system.append(reason)
    try:
        yield
    finally:
        scope.system.pop()


def _table_name(statement: Any) -> str | None:
    table = getattr(statement, "table", None)
    return getattr(table, "name", None)


def _column_names(values: Any) -> set[str]:
    return {getattr(key, "key", key) for key in values or ()}


def _written_rows(statement: Any) -> list[dict[str, Any]]:
    """The literal rows an INSERT construct carries, by column name."""
    rows: list[Any] = []
    if getattr(statement, "_values", None):
        rows.append(statement._values)
    for batch in getattr(statement, "_multi_values", None) or ():
        rows.extend(batch)
    return [
        {getattr(key, "key", key): value for key, value in row.items()}
        for row in rows
        if isinstance(row, dict)
    ]


def _refuse_unjudged(scope: WriteScope | None, what: str) -> WriteScope | None:
    """Raise unless a write to ``what`` is allowed now; None when it is a
    system write, which nothing more is asked of."""
    if scope is not None and (scope.system or not scope.fenced):
        return None
    if scope is None or scope.caller_id is None:
        raise UncheckedWrite(
            f"A write to {what} has no caller to judge. Run the write guards "
            "and recheck_after_locks first, or wrap it in system_write."
        )
    if not scope.is_current():
        raise UncheckedWrite(
            f"A write to {what} follows a lock or a guard that "
            "recheck_after_locks has not judged."
        )
    return scope


def _refuse_unheld_parents(scope: WriteScope, what: str, row: dict[str, Any]) -> None:
    for column, kind in _PARENT_COLUMNS.items():
        parent = row.get(column)
        if isinstance(parent, uuid.UUID) and parent not in scope.held[kind]:
            raise UncheckedWrite(
                f"A new row in {what} references {column} {parent}, which this "
                "transaction has not locked, so its foreign key could wait "
                "after the write was judged."
            )


@event.listens_for(Session, "do_orm_execute")
def _watch_statement(state: ORMExecuteState) -> None:
    statement = state.statement
    if isinstance(statement, TextClause):
        if _LOCKING_TEXT.search(statement.text):
            write_scope(state.session).locks += 1
        return
    if state.is_select:
        if getattr(statement, "_for_update_arg", None) is not None:
            write_scope(state.session).locks += 1
        return
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    table = _table_name(statement)
    if table in GUARDED_TABLES:
        scope = _refuse_unjudged(state.session.info.get(_SCOPE), table)
        if scope is not None and state.is_insert:
            for row in _written_rows(statement):
                _refuse_unheld_parents(scope, table, row)
    elif state.is_update and table in GUARDED_COLUMNS:
        changed = _column_names(getattr(statement, "_values", None))
        if changed & GUARDED_COLUMNS[table]:
            _refuse_unjudged(state.session.info.get(_SCOPE), table)


def _flushed_guarded(session: Session) -> Iterator[tuple[str, Any, bool]]:
    """Each pending instance the fence covers, as (table, instance, is new)."""
    for instance in session.new:
        table = getattr(instance, "__tablename__", None)
        if table in GUARDED_TABLES:
            yield table, instance, True
    for instance in session.deleted:
        table = getattr(instance, "__tablename__", None)
        if table in GUARDED_TABLES:
            yield table, instance, False
    for instance in session.dirty:
        table = getattr(instance, "__tablename__", None)
        if table in GUARDED_TABLES:
            if session.is_modified(instance):
                yield table, instance, False
        elif table in GUARDED_COLUMNS:
            attributes = inspect(instance).attrs
            if any(
                attributes[column].history.has_changes()
                for column in GUARDED_COLUMNS[table]
            ):
                yield table, instance, False


@event.listens_for(Session, "before_flush")
def _watch_flush(session: Session, flush_context: Any, instances: Any) -> None:
    for table, instance, is_new in _flushed_guarded(session):
        scope = _refuse_unjudged(session.info.get(_SCOPE), table)
        if scope is None or not is_new or table == "maps":
            continue
        _refuse_unheld_parents(
            scope,
            table,
            {column: getattr(instance, column, None) for column in _PARENT_COLUMNS},
        )


@event.listens_for(Session, "after_flush")
def _hold_new_maps(session: Session, flush_context: Any) -> None:
    # A map this transaction inserted is its own until it commits.
    created = [
        instance.id
        for instance in session.new
        if getattr(instance, "__tablename__", None) == "maps"
    ]
    if created:
        scope = write_scope(session)
        scope.hold("maps", created)
        scope.created_maps.update(created)


@event.listens_for(Session, "before_commit")
def _watch_commit(session: Session) -> None:
    scope = session.info.get(_SCOPE)
    if scope is None or session.in_nested_transaction():
        return
    # A lock taken after the last judgement, with nothing written since,
    # leaves the transaction unjudged at its end.
    if not scope.fenced or scope.system:
        return
    if scope.judged is not None and not scope.is_current():
        raise UncheckedWrite(
            "The transaction took a lock or admitted a requirement after "
            "recheck_after_locks last judged it."
        )


@event.listens_for(Session, "after_commit")
def _commit_ends_scope(session: Session) -> None:
    scope = session.info.get(_SCOPE)
    if scope is not None and not session.in_nested_transaction():
        scope._transaction_ended(committed=True)


@event.listens_for(Session, "after_transaction_create")
def _savepoint_begins(session: Session, transaction: Any) -> None:
    scope = session.info.get(_SCOPE)
    if scope is not None and transaction.nested:
        scope._savepoints[id(transaction)] = (
            scope.locks,
            {kind: set(ids) for kind, ids in scope.held.items()},
            scope.caller_row_held,
            set(scope.created_maps),
        )


@event.listens_for(Session, "after_soft_rollback")
def _rollback_releases(session: Session, previous_transaction: Any) -> None:
    scope = session.info.get(_SCOPE)
    if scope is None:
        return
    if not previous_transaction.nested:
        scope._transaction_ended(committed=False)
        return
    saved = scope._savepoints.pop(id(previous_transaction), None)
    if saved is None:
        return
    # The rows the savepoint locked are free again. The lock count stays: a
    # wait is a wait, and whatever was judged inside it is judged again.
    locks, held, caller_row_held, created_maps = saved
    scope.held = held
    scope.caller_row_held = caller_row_held
    scope._forget_maps(scope.created_maps - created_maps)
    if scope.judged is not None and scope.judged[0] > locks:
        scope.judged = scope.standing = None
