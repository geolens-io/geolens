"""Remember the layers and terrain shown to each map editor.

Only map editors need a row, and only their current revision matters.
Like map_layers, access to this child table goes through the parent map.
Older releases can keep writing maps without populating it.

Revision ID: 0117_map_layer_reads
Revises: 0116_dataset_storage_cleanup
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision = "0117_map_layer_reads"
down_revision = "0116_dataset_storage_cleanup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "map_layer_reads",
        sa.Column(
            "map_id",
            UUID(),
            sa.ForeignKey("catalog.maps.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("editor_id", UUID(), primary_key=True),
        sa.Column("map_version", sa.DateTime(timezone=True), nullable=False),
        sa.Column("layer_ids", ARRAY(UUID()), nullable=False),
        sa.Column("saw_dem", sa.Boolean(), nullable=False),
        sa.Column("partial", sa.Boolean(), nullable=False),
        schema="catalog",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("map_layer_reads", schema="catalog")
