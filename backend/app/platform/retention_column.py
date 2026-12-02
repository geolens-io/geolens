"""Whether a dataset's row retention can still read its column in the live table."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TEMPORAL_TYPES = frozenset(
    {"date", "timestamp with time zone", "timestamp without time zone"}
)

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
        return "retention_column_missing"
    if type_name not in TEMPORAL_TYPES:
        return "retention_column_not_temporal"
    return None
