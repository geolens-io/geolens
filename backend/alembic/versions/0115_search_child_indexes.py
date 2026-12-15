"""Index the combined keyword and contact vectors and contact substrings.

Build the replacements before retiring the English-only indexes. Earlier
servers use the same combined expressions and can run throughout the build.

Revision ID: 0115_search_child_indexes
Revises: 0114_retention_column_identity
"""

import sqlalchemy as sa
from alembic import op

revision = "0115_search_child_indexes"
down_revision = "0114_retention_column_identity"
branch_labels = None
depends_on = None

_CONTACT = "coalesce(name, '') || ' ' || coalesce(organization, '')"
_OLD = {
    "ix_record_keywords_fts": ("record_keywords", "to_tsvector('english', keyword)"),
    "ix_record_contacts_fts": (
        "record_contacts",
        f"to_tsvector('english', {_CONTACT})",
    ),
}
_NEW = {
    "ix_record_keywords_search_vector": (
        "record_keywords",
        "(to_tsvector('english', keyword) || to_tsvector('simple', keyword))",
    ),
    "ix_record_contacts_search_vector": (
        "record_contacts",
        f"(to_tsvector('english', {_CONTACT}) || to_tsvector('simple', {_CONTACT}))",
    ),
    "ix_record_contacts_trgm": (
        "record_contacts",
        f"lower(catalog.immutable_unaccent({_CONTACT})) gin_trgm_ops",
    ),
}


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, (table, expression) in _NEW.items():
            # An interrupted concurrent build can leave an unusable index.
            ready = op.get_bind().scalar(
                sa.text(
                    "SELECT indisvalid AND indisready FROM pg_catalog.pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": f"catalog.{name}"},
            )
            if ready:
                continue
            if ready is False:
                op.execute(f"DROP INDEX CONCURRENTLY catalog.{name}")
            op.execute(
                f"CREATE INDEX CONCURRENTLY {name} ON catalog.{table} USING gin ({expression})"
            )
        for name in _OLD:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS catalog.{name}")


def downgrade() -> None:
    # Keep the version stamp and restored indexes in the same transaction.
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name, (table, expression) in _OLD.items():
        op.execute(f"CREATE INDEX {name} ON catalog.{table} USING gin ({expression})")
    for name in _NEW:
        op.execute(f"DROP INDEX catalog.{name}")
