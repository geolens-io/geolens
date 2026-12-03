"""SQL deciding whether a data table's ``gid`` can identify its features."""

# Readers page, fetch, edit and tile by gid, so it must name one row of all a
# query on the table returns, inheriting tables' rows included. PostgreSQL adds
# no gid to a partitioned, partition or typed table; views and foreign tables
# have no index to check. ``c`` is pg_class, ``a`` the gid pg_attribute.
GID_UNUSABLE_SQL = """(
    (c.relkind = 'r' AND EXISTS (SELECT 1 FROM pg_inherits h WHERE h.inhparent = c.oid))
    OR (
        a.attnum IS NULL
        AND (c.relkind = 'p' OR c.relispartition OR c.reloftype <> 0)
    )
    OR (
        a.attnum IS NOT NULL
        AND NOT (
            COALESCE((
                WITH RECURSIVE base(oid, typtype, typbasetype) AS (
                    SELECT t.oid, t.typtype, t.typbasetype
                    FROM pg_type t WHERE t.oid = a.atttypid
                    UNION ALL
                    SELECT t.oid, t.typtype, t.typbasetype
                    FROM pg_type t JOIN base b ON t.oid = b.typbasetype
                    WHERE b.typtype = 'd'
                )
                SELECT oid FROM base WHERE typtype <> 'd'
            ) IN ('int2'::regtype, 'int4'::regtype, 'int8'::regtype), false)
            AND (
                c.relkind NOT IN ('r', 'p')
                OR (
                    a.attnotnull
                    AND NOT EXISTS (
                        SELECT 1 FROM pg_constraint nn
                        WHERE nn.conrelid = c.oid AND nn.contype = 'n'
                          AND NOT nn.convalidated AND nn.conkey = ARRAY[a.attnum]
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_index i
                        WHERE i.indrelid = c.oid AND i.indisunique AND i.indisvalid
                          AND i.indpred IS NULL AND i.indnkeyatts = 1
                          AND i.indkey[0] = a.attnum
                    )
                )
            )
        )
    )
)"""

# ``datasets.feature_id_issue`` values, for a view or materialized view whose
# ``gid`` has no unique index to prove it unique. NULL means it was checked and
# found unique, or the relation is a table whose index already proves it.
FEATURE_IDS_REPEAT = "feature_ids_repeat"
FEATURE_IDS_UNVERIFIED = "feature_ids_unverified"
