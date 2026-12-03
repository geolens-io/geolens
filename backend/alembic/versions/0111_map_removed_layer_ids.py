"""Maps gain a nullable list of the layer ids a publish removed.

Existing rows keep none. Only the publish path writes it, and only a full map
update reads it, so the previous release neither reads nor writes it.

Revision ID: 0111_map_removed_layer_ids
Revises: 0109_users_must_change_password
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0111_map_removed_layer_ids"
down_revision: Union[str, None] = "0109_users_must_change_password"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    """Add the column."""
    op.execute(_LOCK_TIMEOUT)
    op.execute(
        "ALTER TABLE catalog.maps ADD COLUMN IF NOT EXISTS removed_layer_ids uuid[]"
    )


def downgrade() -> None:
    """Drop the column."""
    op.execute(_LOCK_TIMEOUT)
    op.drop_column("maps", "removed_layer_ids", schema="catalog")
