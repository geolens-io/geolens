"""Whether a dataset's row retention can still read its column in the live table."""

from __future__ import annotations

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

# A domain resolves to its base type through every level; a feature table's
# column info resolves one level and spells a domain over a domain USER-DEFINED.
_COLUMN_TYPE = text(
    "WITH RECURSIVE base(oid, typtype, typbasetype) AS ("
    "SELECT t.oid, t.typtype, t.typbasetype FROM pg_attribute a "
    "JOIN pg_type t ON t.oid = a.atttypid "
    "WHERE a.attrelid = to_regclass(format('%I.%I', "
    "CAST(:schema AS text), CAST(:table AS text))) "
    "AND a.attname = :column AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION ALL SELECT t.oid, t.typtype, t.typbasetype FROM pg_type t "
    "JOIN base b ON t.oid = b.typbasetype WHERE b.typtype = 'd') "
    "SELECT oid::regtype::text FROM base WHERE typtype <> 'd'"
)


async def column_base_type(
    session: AsyncSession, *, schema: str, table: str, column: str
) -> str | None:
    """The base type of ``column`` in ``schema.table`` as it stands, None when absent."""
    return await session.scalar(
        _COLUMN_TYPE, {"schema": schema, "table": table, "column": column}
    )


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


def retention_cleared_event(
    dataset_id: uuid.UUID, *, column: str, days: int | None, reason: str
) -> AuditEvent:
    """The ``metadata.edit`` audit event for retention turned off without a user.

    ``column`` and ``days`` are the setting that was cleared, ``reason`` one of
    the codes :func:`retention_column_loss` returns.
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
