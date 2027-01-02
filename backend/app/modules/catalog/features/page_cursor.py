"""Read a feature page from a source where a gid can name several rows."""

from __future__ import annotations

import json
from typing import NamedTuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.compiled_cache import UNCACHED
from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var
from app.platform.sql_text import quote_ident_for_text


class PageFilter(NamedTuple):
    """A page's predicate on the base table aliased ``t``, with its binds."""

    sql: str
    binds: dict
    typed_binds: list

    def bind(self, stmt, **params):
        return self.with_types(stmt.bindparams(**self.binds, **params))

    @property
    def execution_options(self) -> dict:
        return UNCACHED if self.sql else {}

    def with_types(self, stmt):
        return stmt.bindparams(*self.typed_binds) if self.typed_binds else stmt


class FeaturePage(NamedTuple):
    """One page of features and its navigation state.

    A native REST total can be an estimate, so links follow ``has_more``.
    A streamed page with ``row_offset`` reads its batches from the request's
    open cursor. Other pages can read each feature by id.
    """

    rows: list[dict]
    total: int
    total_is_estimate: bool
    has_more: bool
    row_offset: int | None = None


def _cursor_name() -> str:
    # FETCH must bind the same tenant reader as DECLARE. The statement hook
    # recognizes the validated physical schema in the quoted cursor name.
    return quote_ident_for_text(
        f"features.{tenant_data_schema(current_tenant_var.get())}"
    )


async def fetch_batch(db: AsyncSession, count: int) -> list:
    """Fetch exactly one batch, avoiding the driver's 50-row stream prefetch."""
    # FETCH accepts a literal count only. It comes from the batch length.
    sql = f"FETCH FORWARD {int(count)} FROM {_cursor_name()}"
    # codeql[py/sql-injection]
    result = await db.execute(text(sql))
    return [(row.gid, row.geometry, row.properties) for row in result]


async def read_page(
    db: AsyncSession,
    projection: str,
    where: PageFilter,
    *,
    limit: int,
    offset: int,
    after_gid: int | None,
    with_geometry: bool,
    stream: bool,
) -> FeaturePage:
    """Count and order matching rows, evaluating volatile views only once.

    The first row carries the byte sizes needed to batch the remaining rows.
    PostgreSQL holds the cursor until the request transaction ends, including
    when the client disconnects before the last batch.
    """
    geometry = "ST_AsGeoJSON(geom_4326, 6)" if with_geometry else "NULL::text"
    drop_geom = " - 'geom_4326'" if with_geometry else ""
    if after_gid is None:
        skipped = "CAST(:offset AS bigint)"
        params = {"offset": offset}
        seek = ""
    else:
        skipped = "count(*) FILTER (WHERE gid <= :after_gid)"
        params = {"after_gid": after_gid}
        seek = "WHERE gid > :after_gid"

    # Rejoining a page's IDs restores all siblings of its first gid. Its
    # rank is the one-based position where that group started.
    rank = id_offset = sibling_offset = ""
    if after_gid is None and offset:
        rank = ", rank() OVER (ORDER BY gid) AS first_position"
        id_offset = "OFFSET :offset"
        sibling_offset = (
            "OFFSET (SELECT :offset - min(first_position) + 1 FROM page_ids)"
        )

    # Pooled connections reuse each FETCH statement's binary decoders across
    # views. Keep gid numeric on the wire even for IDs beyond bigint range.
    result_gid = "gid::numeric" if stream else "gid"

    # PostgreSQL ignores NOT MATERIALIZED for volatile queries. Otherwise
    # the count and ID window can omit geometry and property expressions.
    sql = f"""
        WITH matches AS NOT MATERIALIZED {projection},
        totals AS (
            SELECT count(*) AS total, {skipped} AS skipped FROM matches
        ),
        page_ids AS (
            SELECT gid{rank} FROM matches {seek}
            ORDER BY gid LIMIT :limit {id_offset}
        ),
        page AS MATERIALIZED (
            SELECT row_number() OVER () AS position, gid, {geometry} AS geometry,
                   (to_jsonb(t.*) - 'gid'{drop_geom})::text AS properties
            FROM (
                SELECT * FROM matches t
                WHERE gid IN (SELECT gid FROM page_ids)
                ORDER BY gid, (t.*)::text COLLATE "C"
                LIMIT :limit {sibling_offset}
            ) t
        )
        SELECT 0 AS position, NULL AS gid, NULL AS geometry, NULL AS properties,
               total, skipped, (
                   SELECT json_agg(json_build_object(
                       'gid', gid, 'size', 64 + octet_length(gid::text)
                              + coalesce(octet_length(geometry), 4)
                              + octet_length(properties)
                   ) ORDER BY position) FROM page
               ) AS sizes
        FROM totals
        UNION ALL
        SELECT position, {result_gid}, geometry, properties, NULL, NULL, NULL FROM page
        ORDER BY position
    """
    if stream:
        sql = f"DECLARE {_cursor_name()} NO SCROLL CURSOR FOR {sql}"
    # The feature service quotes the projection identifiers and binds filters.
    # codeql[py/sql-injection]
    result = await db.execute(
        where.bind(text(sql), limit=limit, **params),
        execution_options=where.execution_options,
    )
    if stream:
        # codeql[py/sql-injection]
        result = await db.execute(text(f"FETCH NEXT FROM {_cursor_name()}"))
    header = result.fetchone()
    rows = header.sizes or []
    if not stream:
        rows = [
            {
                "gid": row.gid,
                "geometry": json.loads(row.geometry) if row.geometry else None,
                "properties": json.loads(row.properties),
            }
            for row in result
        ]
    has_more = header.skipped + len(rows) < header.total
    return FeaturePage(rows, header.total, False, has_more, header.skipped)
