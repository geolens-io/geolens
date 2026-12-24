"""Whether a dataset's row retention can still read its column in the live table."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import text

from app.platform.audit import AuditEvent

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

TEMPORAL_TYPES = frozenset(
    {"date", "timestamp with time zone", "timestamp without time zone"}
)

RETENTION_COLUMN_MISSING = "retention_column_missing"
RETENTION_COLUMN_NOT_TEMPORAL = "retention_column_not_temporal"
RETENTION_COLUMN_REPLACED = "retention_column_replaced"
RETENTION_COLUMN_RETYPED = "retention_column_retyped"
RETENTION_REPLACEMENT_EXPIRED = "retention_replacement_expired"

# A domain resolves to its base type through every level; a feature table's
# column info resolves one level and spells a domain over a domain USER-DEFINED.
# PostgreSQL gives a recreated column a new attnum within the same table.
# Only the table OID distinguishes a replacement with an identical layout.
_COLUMN_IDENTITY = text(
    "WITH RECURSIVE base(oid, typtype, typbasetype, attnum, table_oid) AS ("
    "SELECT t.oid, t.typtype, t.typbasetype, a.attnum, a.attrelid FROM pg_attribute a "
    "JOIN pg_type t ON t.oid = a.atttypid "
    "WHERE a.attrelid = to_regclass(format('%I.%I', "
    "CAST(:schema AS text), CAST(:table AS text))) "
    "AND a.attname = :column AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION ALL SELECT t.oid, t.typtype, t.typbasetype, b.attnum, b.table_oid FROM pg_type t "
    "JOIN base b ON t.oid = b.typbasetype WHERE b.typtype = 'd') "
    "SELECT table_oid, attnum, oid::regtype::text AS type_name "
    "FROM base WHERE typtype <> 'd'"
)


@dataclass(frozen=True)
class RetentionColumnIdentity:
    """Physical table, column number within it, and resolved base type."""

    table_oid: int
    attnum: int
    type_name: str


async def column_identity(
    session: AsyncSession, *, schema: str, table: str, column: str
) -> RetentionColumnIdentity | None:
    """The identity of ``column`` in ``schema.table`` as it stands, None when absent."""
    row = (
        await session.execute(
            _COLUMN_IDENTITY, {"schema": schema, "table": table, "column": column}
        )
    ).one_or_none()
    if row is None:
        return None
    return RetentionColumnIdentity(row.table_oid, row.attnum, row.type_name)


def retention_column_loss(type_name: str | None) -> str | None:
    """Why a column of the given base type cannot carry retention, if applicable."""
    if type_name is None:
        return RETENTION_COLUMN_MISSING
    if type_name not in TEMPORAL_TYPES:
        return RETENTION_COLUMN_NOT_TEMPORAL
    return None


def cutoff_for(now: datetime, days: int, type_name: str) -> datetime | date:
    """The value a row's column must be older than to be deleted."""
    instant = now.astimezone(timezone.utc) - timedelta(days=days)
    if type_name == "date":
        return instant.date()
    if type_name == "timestamp without time zone":
        return instant.replace(tzinfo=None)
    return instant


def retention_identity_loss(
    stored: RetentionColumnIdentity | None,
    live: RetentionColumnIdentity | None,
    *,
    outgoing: RetentionColumnIdentity | None = None,
) -> str | None:
    """Transfer a policy only from its verified outgoing column to the same base type."""
    loss = retention_column_loss(None if live is None else live.type_name)
    if loss is not None or live is None:
        return loss
    if stored is None:
        return "retention_column_unverified"
    if outgoing != stored:
        if live.table_oid != stored.table_oid:
            return "retention_table_replaced"
        if live.attnum != stored.attnum:
            return RETENTION_COLUMN_REPLACED
    if live.type_name != stored.type_name:
        return RETENTION_COLUMN_RETYPED
    return None


def stored_identity(dataset) -> RetentionColumnIdentity | None:
    """Return no identity for settings written without a complete binding."""
    oid = dataset.retention_table_oid
    attnum = dataset.retention_column_attnum
    type_name = dataset.retention_column_type
    if oid is None or attnum is None or type_name is None:
        return None
    return RetentionColumnIdentity(oid, attnum, type_name)


def paused_retention_values(column: str, days: int) -> dict:
    """Keep the previous policy for review with no active deletion window."""
    return {
        "retention_column": None,
        "retention_days": None,
        "retention_confirmation_id": None,
        "retention_table_oid": None,
        "retention_column_attnum": None,
        "retention_column_type": None,
        "paused_retention": {"column": column, "days": days},
    }


def retention_cleared_event(
    dataset_id: uuid.UUID, *, column: str, days: int | None, reason: str
) -> AuditEvent:
    """The ``metadata.edit`` audit event for retention turned off without a user.

    ``column`` and ``days`` are the setting that was cleared, ``reason`` one of
    the codes :func:`retention_identity_loss` returns or
    ``RETENTION_REPLACEMENT_EXPIRED``.
    """
    return AuditEvent(
        user_id=None,
        action="metadata.edit",
        resource_type="dataset",
        resource_id=dataset_id,
        details={
            "retention": None,
            "retention_cleared": {"column": column, "days": days, "reason": reason},
        },
    )
