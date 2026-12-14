"""Persist pending dataset storage cleanup and seed the shared cache namespace."""

import sqlalchemy as sa
from alembic import op

revision = "0116_dataset_storage_cleanup"
down_revision = "0115_search_child_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "dataset_storage_cleanup",
        sa.Column("dataset_id", sa.UUID(), primary_key=True),
        sa.Column("tenant_id", sa.UUID(), nullable=True),
        sa.Column("record_type", sa.Text(), nullable=False),
        sa.Column("estimated_bytes", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "retry_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        schema="catalog",
    )
    op.create_index(
        "ix_dataset_storage_cleanup_due",
        "dataset_storage_cleanup",
        ["tenant_id", "retry_at"],
        schema="catalog",
    )
    op.execute(
        "CREATE POLICY tenant_isolation_dataset_storage_cleanup "
        "ON catalog.dataset_storage_cleanup "
        "USING (tenant_id = current_setting('app.current_tenant')::uuid) "
        "WITH CHECK (tenant_id = current_setting('app.current_tenant')::uuid)"
    )
    op.execute(
        "CREATE TRIGGER trg_stamp_current_tenant_on_insert "
        "BEFORE INSERT ON catalog.dataset_storage_cleanup "
        "FOR EACH ROW EXECUTE FUNCTION catalog.stamp_current_tenant_on_insert()"
    )
    op.execute(
        "INSERT INTO catalog.cache_generations (name, generation) "
        "VALUES ('deployment', (floor(random() * 4611686018427387904))::bigint) "
        "ON CONFLICT (name) DO NOTHING"
    )


def downgrade() -> None:
    op.drop_table("dataset_storage_cleanup", schema="catalog")
    op.execute("DELETE FROM catalog.cache_generations WHERE name = 'deployment'")
