"""Write guards checked again once the write holds the rows it waits on.

A write guard runs when a request starts, and the row locks come later, just
before the write. An ownership transfer, a role change, a deactivation, a
revoked key or a visibility change can land in between. A guard records what
it admitted on the session. A lock helper re-checks the writer of the row it
took, which also holds off a transfer until the write commits, and
``recheck_after_locks`` judges everything the transaction's guards admitted
once the last lock is held, as a new request would be judged.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from weakref import ReferenceType, WeakKeyDictionary, ref

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import is_snapshot_session
from app.core.identity import Identity, IdentityRole, IdentitySnapshot
from app.modules.auth.permissions import (
    account_key_share,
    admitted_capabilities,
    caller_live,
    caller_revoked,
    caller_roles_now,
    get_effective_permissions,
    request_roles,
    user_standing_columns,
)
from app.platform.write_fence import (
    CallerAdmission,
    Standing as Standing,
    UncheckedWrite as UncheckedWrite,
    WriteScope,
    caller_admission,
    system_write as system_write,
    write_scope as write_scope,
)
from app.platform.catalog_locks import (
    REQUEST_LOCK_TIMEOUT,
    CatalogLockConflict,
    bounded_row_lock,
    lock_row_in_savepoint,
)
from app.platform.extensions import get_permission_extension
from app.platform.record_audience import (
    PUBLIC_VISIBILITY_DENIED as PUBLIC_VISIBILITY_DENIED,
    may_set_public,
    publish_key_widening,
)
from app.platform.request_credential import api_key_scope_refusal, is_publish_key


@dataclass
class _AdmittedWriter:
    user: Identity
    # Read at admission: a rollback since then expires an ORM caller, and an
    # attribute read would then load lazily, which an async session refuses.
    user_id: uuid.UUID
    admission: CallerAdmission | None
    # The transaction that last re-checked this writer under the row lock. A
    # weak reference: a transaction refers to its session, which would then
    # never leave the registry below.
    rechecked_in: ReferenceType[Any] | None = None

    def rechecked_by(self, transaction: Any) -> bool:
        return self.rechecked_in is not None and self.rechecked_in() is transaction


# Per session, so an entry ends with the session that holds it.
_ADMITTED: WeakKeyDictionary[Any, dict[tuple[str, uuid.UUID], _AdmittedWriter]] = (
    WeakKeyDictionary()
)


def admit_writer(db: AsyncSession, key: tuple[str, uuid.UUID], user: Identity) -> None:
    """Record that a write guard admitted ``user`` to the object ``key`` names.

    Kept for the session, so a later transaction's lock re-checks it too.
    """
    admitted = _ADMITTED.setdefault(db.sync_session, {})
    if key not in admitted or admitted[key].user_id != user.id:
        admitted[key] = _AdmittedWriter(user, user.id, caller_admission(user))


async def recheck_admitted_writer(
    db: AsyncSession,
    key: tuple[str, uuid.UUID],
    columns: Sequence[Any],
    where: Any,
    enforce: Callable[[Identity, Any], Awaitable[None]],
) -> None:
    """Re-check the writer a guard admitted to ``key``. Call holding the row lock.

    One query reads ``columns`` of the row ``where`` names, the writer's role
    names as ``roles``, whether the account is active as ``active`` and the
    rest of its identity, all as committed now. A writer whose account,
    session or API key ended gets 401. ``enforce(user, row)`` then gets that
    identity and raises to refuse; ``row`` is None when the row is gone.
    Then each capability ``require_permission`` admitted the writer under must
    still be granted to those roles, and a writer admitted to make something
    public under ``restrict_public_visibility`` must still be an admin, or
    403. Runs once per transaction or savepoint, since the lock holds the row
    until that ends, and does nothing when no guard admitted a writer to
    ``key`` in this session.
    """
    sync_session = db.sync_session
    admitted = _ADMITTED.get(sync_session, {}).get(key)
    if admitted is None:
        return
    # A savepoint's rollback releases the row locks taken inside it.
    transaction = (
        sync_session.get_nested_transaction() or sync_session.get_transaction()
    )
    if admitted.rechecked_by(transaction):
        return
    statement = select(
        *columns,
        *user_standing_columns(admitted.user_id),
        caller_live(db, admitted.user_id, admitted.admission),
    ).where(where)
    # A flush here would write ahead of the caller's lock order.
    with db.no_autoflush:
        row = (await db.execute(statement)).one_or_none()
    if row is not None and not row.live:
        raise caller_revoked()
    judged = row
    if row is not None and is_publish_key(db):
        # A publish key acts only on its owner's own objects, as the guard
        # judged it; the admitted capabilities below keep the real roles.
        judged = _Committed(row, roles=[r for r in row.roles if r != "admin"])
    # Not the caller object: its loaded roles predate any change since the guard.
    admitted.user = _committed_identity(admitted.user_id, judged)
    await enforce(admitted.user, judged)
    await _recheck_capabilities(db, admitted, set(row.roles))
    if not await public_visibility_still_allowed(
        db, admitted_public_visibility(db, admitted.user_id), set(row.roles)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=PUBLIC_VISIBILITY_DENIED
        )
    admitted.rechecked_in = ref(transaction)


def _committed_identity(user_id: uuid.UUID, row: Any) -> IdentitySnapshot:
    return IdentitySnapshot(
        id=user_id,
        username=getattr(row, "username", None),
        email=getattr(row, "email", None),
        is_active=bool(getattr(row, "active", False)),
        roles=tuple(IdentityRole(name) for name in getattr(row, "roles", ())),
        created_at=getattr(row, "created_at", None),
    )


async def _recheck_capabilities(
    db: AsyncSession, admitted: _AdmittedWriter, roles: set[str]
) -> None:
    # Against the matrix the request was admitted with: re-reading it would
    # cost a query, and a role change is what this re-check is for.
    capabilities, matrix = admitted_capabilities(db, admitted.user_id)
    for capability in sorted(capabilities):
        if not await get_permission_extension().check_permission(
            db, admitted.user, capability, user_roles=roles, permission_matrix=matrix
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing permission: {capability}",
            )


_ADMITTED_PUBLIC_VISIBILITY = "admitted_public_visibility"


def admit_public_visibility(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Record that the restricted-public gate let ``user_id`` make something
    public in this session, as an admin."""
    db.info.setdefault(_ADMITTED_PUBLIC_VISIBILITY, set()).add(user_id)


def admitted_public_visibility(db: AsyncSession, user_id: uuid.UUID) -> bool:
    return user_id in db.info.get(_ADMITTED_PUBLIC_VISIBILITY, set())


def forget_public_visibility(db: AsyncSession, user_id: uuid.UUID) -> None:
    db.info.get(_ADMITTED_PUBLIC_VISIBILITY, set()).discard(user_id)
    write_scope(db).public = False


async def public_visibility_still_allowed(
    db: AsyncSession, admitted: bool, roles: set[str]
) -> bool:
    """Whether a write admitted to make something public may still do so.

    Only a write the restricted-public gate admitted is re-checked, and only
    while the restriction is still on: such a writer must still be an admin.
    """
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY

    if not admitted or "admin" in roles:
        return True
    return not await RESTRICT_PUBLIC_VISIBILITY.get(db)


class _Committed:
    """``base`` with some attributes replaced by their committed values."""

    def __init__(self, base: Any, **values: Any) -> None:
        self.__dict__.update(values)
        self._base = base

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


async def recheck_dataset_write_access(db: AsyncSession, dataset: Any) -> None:
    """Re-run ``check_dataset_write_access`` for the writer it admitted, under
    the dataset's catalog row lock, with the same 404 or 403, or the 401 of
    an account, session or API key that ended since.

    The guard reads the record's owner, visibility and status and the
    writer's roles as committed now. Columns this request has changed but not
    flushed are not consulted.
    """
    from app.modules.catalog.authorization import check_dataset_write_access
    from app.modules.catalog.datasets.domain.models import Record

    async def enforce(user: Identity, row: Any) -> None:
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )
        record = _Committed(
            dataset.record,
            created_by=row.created_by,
            visibility=row.visibility,
            record_status=row.record_status,
        )
        await check_dataset_write_access(
            db,
            _Committed(dataset, record=record),
            dataset.id,
            user,
            user_roles=set(row.roles),
        )

    await recheck_admitted_writer(
        db,
        ("dataset", dataset.id),
        (Record.created_by, Record.visibility, Record.record_status),
        Record.id == dataset.record_id,
        enforce,
    )


RECORD_WRITE_DENIED = "Not authorized to modify this record"


async def recheck_record_write_access(db: AsyncSession, record_id: uuid.UUID) -> None:
    """Re-run the record write guard for the writer it admitted, against the
    record's owner and the writer's roles as committed now. Call holding the
    record row."""
    from app.modules.catalog.datasets.domain.models import Record

    async def enforce(user: Identity, row: Any) -> None:
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Record not found"
            )
        if row.created_by != user.id and "admin" not in row.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=RECORD_WRITE_DENIED
            )

    await recheck_admitted_writer(
        db, ("record", record_id), (Record.created_by,), Record.id == record_id, enforce
    )


async def refuse_publish_key_widening(
    db: AsyncSession,
    record_id: uuid.UUID,
    *,
    visibility: str | None,
    record_status: str | None,
) -> None:
    """Refuse a publish key a metadata change that widens a record's visibility
    or opens it to anonymous readers, as ``publish_key_widening`` judges it.

    Call holding the record row, so the values compared are the committed ones.
    """
    if not is_publish_key(db):
        return
    from app.modules.catalog.datasets.domain.models import Record

    with db.no_autoflush:
        now = (
            await db.execute(
                select(Record.visibility, Record.record_status).where(
                    Record.id == record_id
                )
            )
        ).one()
    refusal = publish_key_widening(
        now.visibility,
        now.record_status,
        visibility=visibility,
        record_status=record_status,
    )
    if refusal is not None:
        raise api_key_scope_refusal(refusal)


def refuse_stale_write(updated_at: datetime, expected: datetime | None) -> None:
    """409 ``stale_write`` when *updated_at*, read under the row lock, isn't
    the *expected* value the caller read; nothing when *expected* is None."""
    if expected is not None and updated_at != expected:
        raise stale_write_error()


def stale_write_error() -> HTTPException:
    """The 409 ``stale_write`` refusal for a write whose subject changed."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "stale_write",
            "message": (
                "This changed after it was read, so nothing was written. "
                "Read it again and retry."
            ),
        },
    )


def expect_map_edit(db: AsyncSession, user: Identity, map_id: uuid.UUID) -> None:
    """Record that ``user`` was admitted to change the map."""
    scope = write_scope(db)
    scope.act_as(user)
    if map_id not in scope.map_edits:
        scope.map_edits.add(map_id)
        scope.revision += 1


def expect_map_read(db: AsyncSession, user: Identity, map_id: uuid.UUID) -> None:
    """Record that a write by ``user`` copies from a map they were admitted
    to read."""
    scope = write_scope(db)
    scope.act_as(user)
    if map_id not in scope.map_reads:
        scope.map_reads.add(map_id)
        scope.revision += 1


def _cannot_access(dataset_ids: set[uuid.UUID]) -> Exception:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "message": "Cannot access one or more layer datasets",
            "datasets": sorted(str(dataset_id) for dataset_id in dataset_ids),
        },
    )


def dataset_gone(dataset_ids: set[uuid.UUID]) -> Exception:
    """What a withdrawn read answers on a route whose own check answers 404."""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
    )


def expect_dataset_read(
    db: AsyncSession,
    user: Identity,
    dataset_ids: Iterable[uuid.UUID],
    refusal: Callable[[set[uuid.UUID]], Exception] | None = None,
) -> None:
    """Record that a write by ``user`` relies on ``dataset_ids``, which they
    were admitted to read. ``refusal`` builds what the write raises for the
    ones they can no longer read, by default the 403 a map layer on them
    gets; a dataset recorded already keeps its first."""
    scope = write_scope(db)
    scope.act_as(user)
    for dataset_id in dataset_ids:
        if dataset_id not in scope.dataset_reads:
            scope.dataset_reads[dataset_id] = refusal or _cannot_access
            scope.revision += 1


def expect_dataset_write(db: AsyncSession, user: Identity, dataset: Any) -> None:
    """Record that ``user`` was admitted to change ``dataset``."""
    scope = write_scope(db)
    scope.act_as(user)
    if dataset.id not in scope.dataset_writes:
        scope.dataset_writes[dataset.id] = dataset
        scope.revision += 1


def expect_groups_joined(
    db: AsyncSession,
    user: Identity,
    group_ids: Iterable[uuid.UUID],
    refusal: Callable[[], Exception],
) -> None:
    """Record that ``user`` shares something with ``group_ids``, which only
    a member or an admin may. ``refusal`` builds what the share raises once
    they are neither; a group recorded already keeps its first."""
    scope = write_scope(db)
    scope.act_as(user)
    for group_id in group_ids:
        if group_id not in scope.groups:
            scope.groups[group_id] = refusal
            scope.revision += 1


def expect_public(db: AsyncSession, user: Identity) -> None:
    """Record that ``user`` was admitted to make something public."""
    scope = write_scope(db)
    scope.act_as(user)
    if not scope.public:
        scope.public = True
        scope.revision += 1


def expect_caller_row(db: AsyncSession, user: Identity) -> None:
    """Record that the write inserts a row that references ``user``, whose
    foreign key waits on a change to the account."""
    scope = write_scope(db)
    scope.act_as(user)
    if not scope.caller_row:
        scope.caller_row = True
        scope.revision += 1


ACCOUNT_BUSY = "This account is being changed. Retry shortly."

# How many times a write that already holds other rows asks for its caller's
# account. A sign-in or a session refresh holds the row for an instant, which
# a second look outlasts; an account change that waits for this write's rows
# still holds it at the last.
_ACCOUNT_TRIES = 3


async def _between_account_tries() -> None:
    """Pause before asking again for an account row that was not free. The
    write waits on no lock meanwhile, so nothing it blocks can wait on it in
    a circle."""
    await asyncio.sleep(0.1)


async def hold_caller_row(db: AsyncSession, user: Identity) -> None:
    """Take ``user``'s account row ``FOR KEY SHARE``, the lock a row that
    references the account takes anyway, so a change to the account waits for
    this write or this write for it. A lost wait answers 409, and an account,
    session or key that ended by then 401.

    A dataset share calls it before any other lock: an account change holds
    the account, then the datasets shared with its groups, and the share
    would otherwise hold a dataset while it waits for the account. A write
    that reaches the account inside a savepoint holds rows already, as a
    publish does once it holds its dataset, and an account change holds the
    account while it waits for the datasets its groups reach. Any wait there,
    however short, could leave the two waiting on each other until PostgreSQL
    ends one of them, so the row is taken only when it is free: the write asks
    ``_ACCOUNT_TRIES`` times, and an account still held at the last raises
    ``CatalogLockConflict`` and rolls back nothing around the savepoint. A
    write that holds rows outside a savepoint waits as a request does.
    """
    scope = write_scope(db)
    scope.act_as(user)
    if scope.caller_row_held:
        return
    with db.no_autoflush:
        if db.in_nested_transaction():
            row = account_key_share(user.id, wait=False)
            for tries_left in reversed(range(_ACCOUNT_TRIES)):
                if await lock_row_in_savepoint(
                    db, row, lock_timeout=REQUEST_LOCK_TIMEOUT
                ):
                    break
                if not tries_left:
                    raise CatalogLockConflict(ACCOUNT_BUSY)
                await _between_account_tries()
        else:
            await bounded_row_lock(
                db,
                account_key_share(user.id),
                message=ACCOUNT_BUSY,
                lock_timeout=REQUEST_LOCK_TIMEOUT,
            )
        scope.caller_row_held = True
        # The account can't change while the row is held, so one that ended
        # before the lock is refused here, ahead of any other check.
        await _roles_now(db, scope)


async def hold_account_row(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Take the account row of ``user_id``, who is not the caller, ``FOR KEY
    SHARE``, for a row the write inserts that references it. A lost wait
    answers 409. Call outside a savepoint and before ``recheck_after_locks``,
    which takes the caller's own row and judges the write after both."""
    # A flush here would write ahead of the judgement.
    with db.no_autoflush:
        await bounded_row_lock(
            db,
            account_key_share(user_id),
            message=ACCOUNT_BUSY,
            lock_timeout=REQUEST_LOCK_TIMEOUT,
        )


async def _before_recheck() -> None:
    """Runs first in ``recheck_after_locks``: the point where every lock is
    held and nothing has been read. A test puts a concurrent change here."""


async def recheck_after_locks(db: AsyncSession) -> Standing:
    """Judge the transaction's write again, as a new request would be, now
    that it holds every row it waits on, and return the caller's standing as
    committed now.

    Call after the last lock and before the first write that follows it. It
    reads the caller's account, session, API key and roles, the permission
    matrix and the public-visibility setting, and each map, dataset and group
    the transaction's guards recorded, and raises what a new request would
    get: 401 when the account, session or key ended, 403 or 404 for a
    capability, map, dataset, group or public-visibility refusal. With a
    recorded reference to the caller's account it first takes that row
    ``FOR KEY SHARE``. It writes nothing. A call that follows no new lock and
    no new requirement returns the standing it last read.

    Raises ``RuntimeError`` on a read request's snapshot session, which would
    read the state from before the wait, and ``UncheckedWrite`` when no guard
    recorded a caller and the session is not in ``system_write``.
    """
    await _before_recheck()
    if is_snapshot_session(db):
        raise RuntimeError("A snapshot session can't judge a write after its locks.")
    scope = write_scope(db)
    if scope.system:
        return Standing(None)
    if scope.caller is None:
        if not scope.fenced:
            return Standing(None)
        raise UncheckedWrite("No write guard recorded a caller to judge.")
    if scope.is_current() and scope.standing is not None:
        return scope.standing
    # A flush here would write ahead of the judgement.
    with db.no_autoflush:
        if scope.caller_row and not scope.caller_row_held:
            await hold_caller_row(db, scope.caller)
        standing = await _judge(db, scope)
    scope.judged_now(standing)
    return standing


async def _judge(db: AsyncSession, scope: WriteScope) -> Standing:
    caller = scope.caller
    assert caller is not None and scope.caller_id is not None
    held = await _roles_now(db, scope)
    roles = request_roles(db, set(held))
    loaded = getattr(caller, "__dict__", {})
    identity = IdentitySnapshot(
        id=scope.caller_id,
        username=loaded.get("username") or getattr(caller, "username", ""),
        email=loaded.get("email"),
        is_active=True,
        roles=tuple(IdentityRole(name) for name in sorted(roles)),
        created_at=loaded.get("created_at") or getattr(caller, "created_at", None),
    )
    await _judge_capabilities(db, identity, held)
    if scope.public and not may_set_public(
        is_key=is_publish_key(db),
        is_admin="admin" in roles,
        restricted=await _public_restricted(db),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=PUBLIC_VISIBILITY_DENIED
        )
    await _judge_maps(db, scope, identity, roles)
    await _judge_dataset_reads(db, scope, identity, roles)
    await _judge_dataset_writes(db, scope, identity, roles)
    await _judge_groups(db, scope, identity, roles)
    return Standing(identity, frozenset(roles), "admin" in roles)


async def _roles_now(db: AsyncSession, scope: WriteScope) -> set[str]:
    """The caller's roles as committed, or 401 once their account, session or
    API key ended."""
    assert scope.caller is not None
    return await caller_roles_now(db, scope.caller, session_token=scope.admission)


async def _public_restricted(db: AsyncSession) -> bool:
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY

    return bool(await RESTRICT_PUBLIC_VISIBILITY.get_uncached(db))


async def _judge_capabilities(
    db: AsyncSession, identity: Identity, held_roles: set[str]
) -> None:
    capabilities, _ = admitted_capabilities(db, identity.id)
    if not capabilities:
        return
    matrix = await get_effective_permissions(db, uncached=True)
    for capability in sorted(capabilities):
        if not await get_permission_extension().check_permission(
            db, identity, capability, user_roles=held_roles, permission_matrix=matrix
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing permission: {capability}",
            )


async def _judge_maps(
    db: AsyncSession, scope: WriteScope, identity: Identity, roles: set[str]
) -> None:
    if not (scope.map_edits or scope.map_reads):
        return
    from app.modules.catalog.authorization import check_map_access
    from app.modules.catalog.maps.models import Map
    from app.modules.catalog.maps.service import refuse_map_edit

    rows = await db.execute(
        select(Map.id, Map.created_by, Map.created_by_api_key_id, Map.visibility).where(
            Map.id.in_(scope.map_edits | scope.map_reads)
        )
    )
    stored = {row.id: row for row in rows.all()}
    for map_id in sorted(scope.map_edits):
        refuse_map_edit(db, identity.id, roles, stored.get(map_id))
    for map_id in sorted(scope.map_reads - scope.map_edits):
        row = stored.get(map_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Map not found"
            )
        await check_map_access(db, row, identity)


async def _judge_dataset_reads(
    db: AsyncSession, scope: WriteScope, identity: Identity, roles: set[str]
) -> None:
    if not scope.dataset_reads:
        return
    from app.modules.catalog.maps.service import bulk_check_dataset_access

    readable = await bulk_check_dataset_access(
        db, sorted(scope.dataset_reads), identity, roles
    )
    lost = set(scope.dataset_reads) - readable
    if lost:
        refusal = scope.dataset_reads[min(lost)]
        raise refusal({i for i in lost if scope.dataset_reads[i] is refusal})


async def _judge_dataset_writes(
    db: AsyncSession, scope: WriteScope, identity: Identity, roles: set[str]
) -> None:
    if not scope.dataset_writes:
        return
    from app.modules.catalog.authorization import check_dataset_write_access
    from app.modules.catalog.datasets.domain.models import Dataset, Record

    rows = await db.execute(
        select(Dataset.id, Record.created_by, Record.visibility, Record.record_status)
        .join(Record, Record.id == Dataset.record_id)
        .where(Dataset.id.in_(scope.dataset_writes))
    )
    stored = {row.id: row for row in rows.all()}
    for dataset_id in sorted(scope.dataset_writes):
        row = stored.get(dataset_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )
        dataset = scope.dataset_writes[dataset_id]
        record = _Committed(
            dataset.record,
            created_by=row.created_by,
            visibility=row.visibility,
            record_status=row.record_status,
        )
        await check_dataset_write_access(
            db,
            _Committed(dataset, record=record),
            dataset_id,
            identity,
            user_roles=set(roles),
        )


async def _judge_groups(
    db: AsyncSession, scope: WriteScope, identity: Identity, roles: set[str]
) -> None:
    if not scope.groups or "admin" in roles:
        return
    from app.modules.catalog.group_sharing import joined_groups

    left = set(scope.groups) - await joined_groups(db, identity, scope.groups)
    if left:
        raise scope.groups[min(left)]()
