"""A relation's columns with their ``information_schema`` type names.

``information_schema.columns`` omits materialized views, so a second arm reads
``pg_attribute`` for them and spells the types the way the first arm does.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_COLUMNS_SQL = text(
    "SELECT column_name, data_type, udt_name, ordinal_position, "
    "       is_nullable FROM ("
    "SELECT column_name, data_type, udt_name, ordinal_position, "
    "       (is_nullable = 'YES') AS is_nullable "
    "FROM information_schema.columns "
    "WHERE table_schema = :schema AND table_name = :table_name "
    "UNION ALL "
    "SELECT a.attname, "
    "       CASE WHEN t.typtype = 'd' THEN "
    "         CASE WHEN bt.typelem <> 0 AND bt.typlen = -1 THEN 'ARRAY' "
    "              WHEN bt.typnamespace = 'pg_catalog'::regnamespace "
    "                   THEN format_type(t.typbasetype, NULL) "
    "              ELSE 'USER-DEFINED' END "
    "       ELSE "
    "         CASE WHEN t.typelem <> 0 AND t.typlen = -1 THEN 'ARRAY' "
    "              WHEN t.typnamespace = 'pg_catalog'::regnamespace "
    "                   THEN format_type(a.atttypid, NULL) "
    "              ELSE 'USER-DEFINED' END END, "
    "       CASE WHEN t.typtype = 'd' THEN bt.typname ELSE t.typname END, "
    "       a.attnum, NOT (a.attnotnull OR (t.typtype = 'd' AND t.typnotnull)) "
    "FROM pg_attribute a "
    "JOIN pg_class c ON c.oid = a.attrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_type t ON t.oid = a.atttypid "
    "LEFT JOIN pg_type bt ON bt.oid = t.typbasetype "
    "WHERE n.nspname = :schema AND c.relname = :table_name "
    "AND c.relkind = 'm' AND a.attnum > 0 AND NOT a.attisdropped "
    "AND (pg_has_role(c.relowner, 'USAGE') OR has_column_privilege("
    "c.oid, a.attnum, 'SELECT, INSERT, UPDATE, REFERENCES'))"
    ") cols ORDER BY ordinal_position"
)


async def relation_columns(
    session: AsyncSession, schema: str, table_name: str
) -> list[tuple[str, str, str, int, bool]]:
    """Each column as ``(name, data_type, udt_name, ordinal_position, is_nullable)``."""
    rows = await session.execute(
        _COLUMNS_SQL.bindparams(schema=schema, table_name=table_name)
    )
    return [tuple(row) for row in rows.all()]


async def relation_column_types(
    session: AsyncSession, schema: str, table_name: str
) -> dict[str, tuple[str, str]]:
    """Map each column name to its ``(data_type, udt_name)``, any relation kind."""
    return {
        name: (data_type, udt)
        for name, data_type, udt, _, _ in await relation_columns(
            session, schema, table_name
        )
    }
