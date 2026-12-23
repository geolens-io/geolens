"""Index started workspace exports for transfer policy checks."""

import sqlalchemy as sa
from alembic import op

revision = "0121_workspace_export_history"
down_revision = "0120_workspace_transfers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_index(
        "ix_workspace_exports_started_at",
        "workspace_exports",
        ["started_at"],
        schema="catalog",
        postgresql_where=sa.text("started_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("ix_workspace_exports_started_at", schema="catalog")
