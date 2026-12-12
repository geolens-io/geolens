"""Whether a dataset's row retention can still read its column in the live table."""

from __future__ import annotations

from dataclasses import dataclass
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

# A domain resolves to its base type through every level; a feature table's
# column info resolves one level and spells a domain over a domain USER-DEFINED.
# The attnum rides through the recursion unchanged: it names the column the
# type was read from, and PostgreSQL never reuses one within a table, so a
# column dropped and recreated under the same name carries a new one.
_COLUMN_IDENTITY = text(
    "WITH RECURSIVE base(oid, typtype, typbasetype, attnum) AS ("
    "SELECT t.oid, t.typtype, t.typbasetype, a.attnum FROM pg_attribute a "
    "JOIN pg_type t ON t.oid = a.atttypid "
    "WHERE a.attrelid = to_regclass(format('%I.%I', "
    "CAST(:schema AS text), CAST(:table AS text))) "
    "AND a.attname = :column AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION ALL SELECT t.oid, t.typtype, t.typbasetype, b.attnum FROM pg_type t "
    "JOIN base b ON t.oid = b.typbasetype WHERE b.typtype = 'd') "
    "SELECT attnum, oid::regtype::text AS type_name "
    "FROM base WHERE typtype <> 'd'"
)


@dataclass(frozen=True)
class RetentionColumnIdentity:
    """Which column a retention setting was saved on, within its table.

    ``attnum`` is the column's ``pg_attribute.attnum`` and ``type_name`` its
    resolved base type at save time. A later column under the same name with
    a different attnum is a different column; the same attnum with a
    different base type was retyped in place.
    """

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
    return RetentionColumnIdentity(attnum=row.attnum, type_name=row.type_name)


async def column_base_type(
    session: AsyncSession, *, schema: str, table: str, column: str
) -> str | None:
    """The base type of ``column`` in ``schema.table`` as it stands, None when absent."""
    identity = await column_identity(session, schema=schema, table=table, column=column)
    return None if identity is None else identity.type_name


def retention_column_loss(type_name: str | None) -> str | None:
    """Why a column of base type ``type_name`` can't carry retention, or None when it can.

    ``type_name`` is :func:`column_base_type`'s answer for the retention
    column. The reason is the refusal code a save of that setting would get.
    """
    if type_name is None:
        return RETENTION_COLUMN_MISSING
    if type_name not in TEMPORAL_TYPES:
        return RETENTION_COLUMN_NOT_TEMPORAL
    return None


def retention_identity_loss(
    stored: RetentionColumnIdentity | None,
    live: RetentionColumnIdentity | None,
) -> str | None:
    """Why the live column can't carry a setting stamped ``stored``, or None.

    ``live`` is :func:`column_identity`'s answer for the retention column.
    A setting with no stamp yet (``stored`` is None, saved before stamps
    existed) is judged on the live column alone; the caller stamps it from
    ``live`` when this returns None. A stamped setting also needs the live
    column to be the one that was stamped: a new attnum means the column
    was dropped and recreated under the name, and a new base type on the
    same attnum means it was retyped, to another temporal type included.
    """
    loss = retention_column_loss(None if live is None else live.type_name)
    if loss is not None or stored is None or live is None:
        return loss
    if live.attnum != stored.attnum:
        return RETENTION_COLUMN_REPLACED
    if live.type_name != stored.type_name:
        return RETENTION_COLUMN_RETYPED
    return None


def stored_identity(
    attnum: int | None, type_name: str | None
) -> RetentionColumnIdentity | None:
    """The stamp stored on a dataset, or None when it has none yet.

    The check constraint pairs the two columns, so one is None exactly when
    the other is; either being None reads as unstamped.
    """
    if attnum is None or type_name is None:
        return None
    return RetentionColumnIdentity(attnum=attnum, type_name=type_name)


def retention_cleared_event(
    dataset_id: uuid.UUID, *, column: str, days: int | None, reason: str
) -> AuditEvent:
    """The ``metadata.edit`` audit event for retention turned off without a user.

    ``column`` and ``days`` are the setting that was cleared, ``reason`` one of
    the codes :func:`retention_identity_loss` returns.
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
