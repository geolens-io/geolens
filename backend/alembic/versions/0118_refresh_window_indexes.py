"""Index the trailing hour of refresh claims and completions.

The previous release can still insert and finish runs throughout each build.
"""

from alembic import op
import sqlalchemy as sa

revision = "0118_refresh_window_indexes"
down_revision = "0117_map_layer_reads"
branch_labels = None
depends_on = None

_COLUMNS = ("claimed_at", "finished_at")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for column in _COLUMNS:
            name = f"ix_dataset_refresh_runs_{column}"
            usable = op.get_bind().scalar(
                sa.text("""
                    SELECT indisvalid AND indisready
                    FROM pg_catalog.pg_index
                    WHERE indexrelid = to_regclass(:name)
                      AND indrelid = 'catalog.dataset_refresh_runs'::regclass
                """),
                {"name": f"catalog.{name}"},
            )
            if usable:
                continue
            # An interrupted concurrent build can leave an invalid index
            # that CREATE INDEX IF NOT EXISTS would silently skip on retry.
            if usable is False:
                op.execute(f"DROP INDEX CONCURRENTLY catalog.{name}")
            op.execute(
                f"CREATE INDEX CONCURRENTLY {name} ON catalog.dataset_refresh_runs "
                f"({column}) WHERE {column} IS NOT NULL"
            )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for column in _COLUMNS:
        op.drop_index(f"ix_dataset_refresh_runs_{column}", schema="catalog")
