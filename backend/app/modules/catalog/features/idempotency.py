"""Idempotent feature creates: one ``Idempotency-Key`` names one created row.

A create whose response was lost may already have committed. The client sends
the same key on every attempt, with an attempt number that grows by one each
time. The key row written beside the insert lets the route answer a repeat
with the feature that exists instead of inserting another, and the attempt
number orders the bodies: the highest one received is the one applied, whatever
order the requests arrive in. Keys are scoped to (dataset, user), so one
caller's key can neither reveal nor collide with another's. A
``dataset_append`` API key's keys are scoped to that key as well, and a repeat
through one answers with the feature's id alone and applies nothing.
"""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var
from app.modules.catalog.features.models import FeatureCreateKey
from app.platform.catalog_locks import bounded_row_lock
from app.platform.extensions import get_catalog_port
from app.platform.request_credential import api_key_credential

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
IDEMPOTENCY_KEY_MAX_LENGTH = 128
# The key is opaque: hashed into a lock name and compared as a bound value.
IDEMPOTENCY_KEY_PATTERN = r"^[!-~]+$"
# Starts the stored keys of append-only API keys. The space keeps them apart
# from every key a client can send, which IDEMPOTENCY_KEY_PATTERN refuses.
CREDENTIAL_KEY_PREFIX = "api-key "
IDEMPOTENCY_ATTEMPT_HEADER = "Idempotency-Attempt"
IDEMPOTENCY_ATTEMPT_MAX = 2_147_483_647

# A key stops matching after this long, whether or not its row was pruned yet.
KEY_RETENTION = timedelta(hours=24)

# Each keyed create adds one row and prunes up to this many, so the table
# stays bounded without a scheduler.
_PRUNE_BATCH = 100


class KeyedFeature(NamedTuple):
    """What a key row records: the feature, its table, and the newest attempt."""

    id: uuid.UUID
    gid: int
    table_oid: int
    attempt: int
    row_xmin: int


class CreatedRow(NamedTuple):
    """The feature a transaction just wrote, as its key row will record it."""

    gid: int
    table_oid: int
    row_xmin: int


def is_append_only(db: AsyncSession) -> bool:
    """Whether a ``dataset_append`` key authenticated this request."""
    credential = api_key_credential(db)
    return credential is not None and credential.scope == "dataset_append"


def credential_key(db: AsyncSession, key: str) -> str:
    """``key`` as stored for the credential that authenticated this request.

    A ``dataset_append`` key's keys never match another credential's, so its
    repeat can't stand in for a create it didn't make. Hashing keeps the
    stored form within the column's 128 characters.
    """
    credential = api_key_credential(db)
    if credential is None or credential.scope != "dataset_append":
        return key
    digest = hashlib.sha256(key.encode()).hexdigest()
    return f"{CREDENTIAL_KEY_PREFIX}{credential.id}:{digest}"


def _retention_cutoff() -> datetime:
    return datetime.now(tz=UTC) - KEY_RETENTION


async def current_table_oid(db: AsyncSession, table_name: str) -> int | None:
    """The oid of the physical table behind a dataset, which a drop changes.

    Read while the transaction holds the table (after a write to it, or a read
    of it), so a swap or overwrite cannot commit between that access and this.
    """
    return await db.scalar(
        text(
            "SELECT to_regclass(format('%I.%I', "
            "CAST(:schema AS text), CAST(:table AS text)))::oid"
        ),
        {"schema": tenant_data_schema(current_tenant_var.get()), "table": table_name},
    )


async def _relation_kind(db: AsyncSession, table_name: str) -> str | None:
    """The ``pg_class.relkind`` of a dataset's relation, None when it is missing."""
    return await db.scalar(
        text(
            "SELECT relkind::text FROM pg_class WHERE oid = to_regclass("
            "format('%I.%I', CAST(:schema AS text), CAST(:table AS text)))"
        ),
        {"schema": tenant_data_schema(current_tenant_var.get()), "table": table_name},
    )


async def held_table_oid(
    db: AsyncSession, table_name: str, *, bound_write: bool = False
) -> int | None:
    """The oid of the physical table behind a dataset, taking hold of it first.

    The ACCESS SHARE lock lasts until the transaction ends, so no swap or
    overwrite can replace the table between this and a later write in the
    transaction. With ``bound_write``, the request wait limit covers this lock
    and the feature rows locked later in the same transaction.
    """
    quoted = get_catalog_port().quote_table(table_name)
    # The planner proves a constant-false filter empty, so no scan of a foreign
    # child or foreign table is planned or started and its server is never
    # contacted, yet every relation the statement names is locked.
    # codeql[py/sql-injection] table identifier from quote_table, which validates it
    stmt = text(f"SELECT FROM {quoted} WHERE false")
    if bound_write:
        await bounded_row_lock(
            db,
            stmt,
            message="Another operation is changing this dataset's table.",
            reset=False,
        )
    else:
        await db.execute(stmt)
    return await current_table_oid(db, table_name)


async def row_version_expression(db: AsyncSession, table_name: str) -> str:
    """SQL for the version of a row of the relation aliased as t."""
    # A row's text form carries geometry as hex EWKB, so a change to any
    # coordinate, including Z or M, changes the hash. ROW(t.*), because a
    # bare t would name a view column called t before the row.
    content = "hashtextextended(ROW(t.*)::text, 0) | (-9223372036854775807 - 1)"
    if await _relation_kind(db, table_name) == "v":
        return content
    return f"CASE WHEN t.xmin::text = '0' THEN {content} ELSE t.xmin::text::bigint END"


async def current_row_version(
    db: AsyncSession, table_name: str, gid: int, *, lock: bool = False
) -> int | None:
    """A feature row's version, which changes when a transaction writes the row.

    On a row stored in the table it is the row's ``xmin``. A view has no
    ``xmin``, and a row read through a foreign table, whether the dataset's
    own relation or a foreign partition or child of its table, reads 0 there,
    which no stored row carries. Those rows are versioned by a hash of their
    content, with the sign bit set: such a version is negative and an
    ``xmin`` is not, so a version stored for one never equals one read from
    the other and reads as changed. Rewriting such a row with the values it
    already holds leaves its version alone, and nothing is lost by that.

    ``lock`` takes the row for update first, so a writer still in flight is
    waited out and what comes back is the version it left; the lock then keeps
    anyone else from changing the row before this transaction does. The ``xmin``
    id is 32 bits, so a freeze or wraparound of an untouched row also changes
    it, which reads as someone else's edit and is refused rather than
    overwritten.
    """
    quoted = get_catalog_port().quote_table(table_name)
    version = await row_version_expression(db, table_name)
    sql = f"SELECT {version} FROM {quoted} AS t WHERE t.gid = :gid"
    if lock:
        sql += " FOR UPDATE"
    return await db.scalar(text(sql), {"gid": gid})


async def find_live_key(
    db: AsyncSession, dataset_id: uuid.UUID, user_id: uuid.UUID, key: str
) -> KeyedFeature | None:
    """The live row for this user's key in this dataset, else None.

    Called under the key's advisory lock, so no other request on the key is
    writing the row, and what comes back is settled. The row itself is not
    locked: deleting the dataset cascades into these rows after it has taken
    the data table, so a request holding the row while it waits for the table
    would deadlock with the delete.
    """
    row = (
        await db.execute(
            select(
                FeatureCreateKey.id,
                FeatureCreateKey.gid,
                FeatureCreateKey.table_oid,
                FeatureCreateKey.attempt,
                FeatureCreateKey.row_xmin,
            ).where(
                FeatureCreateKey.dataset_id == dataset_id,
                FeatureCreateKey.user_id == user_id,
                FeatureCreateKey.key == key,
                FeatureCreateKey.created_at > _retention_cutoff(),
            )
        )
    ).first()
    return None if row is None else KeyedFeature(*row)


async def _prune_expired(db: AsyncSession, cutoff: datetime) -> None:
    """Delete at most ``_PRUNE_BATCH`` rows that expired at ``cutoff``."""
    # SKIP LOCKED keeps concurrent prunes from waiting on each other. MATERIALIZED
    # evaluates the batch once; a rescanned IN subquery picks a fresh 100 per row.
    expired = (
        select(FeatureCreateKey.id)
        .where(FeatureCreateKey.created_at <= cutoff)
        .order_by(FeatureCreateKey.created_at)
        .limit(_PRUNE_BATCH)
        .with_for_update(skip_locked=True)
        .cte("expired")
        .prefix_with("MATERIALIZED")
    )
    await db.execute(
        delete(FeatureCreateKey).where(FeatureCreateKey.id.in_(select(expired.c.id)))
    )


async def claim_create_key(
    db: AsyncSession,
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
    key: str,
    created: CreatedRow,
    attempt: int,
) -> bool:
    """Record ``key`` for the feature this transaction just inserted.

    ``created`` is the feature as just written. False means a live row already
    holds the key, which cannot happen while the caller holds the key's advisory
    lock and has found no live row under it; the caller treats it as a
    conflict. An expired row is taken over rather than refused.

    The caller takes the dataset's catalog rows first. The key row's foreign
    key takes a shared lock on the dataset row, and two creates that each hold
    it while asking for the exclusive lock the metadata refresh needs deadlock.
    """
    cutoff = _retention_cutoff()
    claimed = await db.scalar(
        pg_insert(FeatureCreateKey)
        .values(
            dataset_id=dataset_id,
            user_id=user_id,
            key=key,
            gid=created.gid,
            table_oid=created.table_oid,
            attempt=attempt,
            row_xmin=created.row_xmin,
        )
        .on_conflict_do_update(
            constraint="uq_feature_create_keys_key",
            set_={
                "gid": created.gid,
                "table_oid": created.table_oid,
                "attempt": attempt,
                "row_xmin": created.row_xmin,
                "created_at": func.now(),
            },
            where=FeatureCreateKey.created_at <= cutoff,
        )
        .returning(FeatureCreateKey.id)
    )
    if claimed is None:
        return False
    await _prune_expired(db, cutoff)
    return True


async def record_attempt(
    db: AsyncSession, key_id: uuid.UUID, attempt: int, row_xmin: int
) -> None:
    """Store the attempt whose body was just applied, and the row it left."""
    await db.execute(
        update(FeatureCreateKey)
        .where(FeatureCreateKey.id == key_id)
        .values(attempt=attempt, row_xmin=row_xmin)
    )
