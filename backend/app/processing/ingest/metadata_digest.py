"""Deterministic content digests for staged vector tables."""

import hashlib

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.sql_text import quote_ident_for_text
from app.processing.ingest.metadata_sql import _qtable


async def _attribute_columns(
    session: AsyncSession, table_name: str, *, schema: str
) -> str:
    """Select list of ``staged``'s columns other than the row ID and geometries."""
    names = await session.scalars(
        text(
            "SELECT attname FROM pg_attribute WHERE attrelid = "
            "to_regclass(quote_ident(:schema) || '.' || quote_ident(:table)) "
            "AND attnum > 0 AND NOT attisdropped "
            "AND attname NOT IN ('gid', 'geom', 'geom_4326') ORDER BY attnum"
        ),
        {"schema": schema, "table": table_name},
    )
    return ", ".join(f"staged.{quote_ident_for_text(name)}" for name in names)


async def compute_table_content_digest(
    session: AsyncSession,
    table_name: str,
    *,
    schema: str,
    has_geometry: bool,
    lock: bool = True,
) -> str:
    """Hash feature contents without depending on row order or generated IDs.

    ``lock`` holds the table until the caller's transaction ends. Without it
    the caller needs its own proof that nothing wrote the table since.
    """
    table = _qtable(table_name, schema=schema)

    await session.execute(
        text(
            """
            SELECT
                set_config('TimeZone', 'UTC', true),
                set_config('DateStyle', 'ISO, YMD', true),
                set_config('IntervalStyle', 'iso_8601', true),
                set_config('bytea_output', 'hex', true),
                set_config('extra_float_digits', '3', true)
            """
        )
    )

    if lock:
        # Keep the staged rows unchanged between the digest and publication.
        # codeql[py/sql-injection]
        await session.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))

    geometry_values = (
        ", encode(ST_AsEWKB(staged.geom, 'XDR'), 'hex'), "
        "encode(ST_AsEWKB(staged.geom_4326, 'XDR'), 'hex')"
        if has_geometry
        else ""
    )
    # PostGIS raises when it converts a curve to JSON, so the geometry columns
    # are left out before to_jsonb instead of removed from its result.
    columns = await _attribute_columns(session, table_name, schema=schema)
    payload = f"jsonb_build_array(to_jsonb(attributes.*){geometry_values})"

    # ``gid`` is assigned during ingest. Fixed-endian EWKB preserves the complete
    # geometry while allowing otherwise identical rows to arrive in any order.
    statement = text(
        # codeql[py/sql-injection]
        f"""
        SELECT sha256(convert_to(({payload})::text, 'UTF8')) AS row_digest
        FROM {table} AS staged
        CROSS JOIN LATERAL (SELECT {columns}) AS attributes
        ORDER BY row_digest
        """
    )

    digest = hashlib.sha256()
    digest.update(b"geolens-staged-content-v1\0")
    digest.update(b"spatial\0" if has_geometry else b"nonspatial\0")
    result = await session.stream(statement)
    try:
        async for batch in result.scalars().partitions(1000):
            for row_digest in batch:
                digest.update(bytes(row_digest))
    finally:
        await result.close()
    return digest.hexdigest()
