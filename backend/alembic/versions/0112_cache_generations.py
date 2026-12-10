"""Cache generations that read-through cache keys carry.

One row per cache family (``catalog``, ``settings``). Writers advance a row
after their data commits; readers read it in their own transaction and put it
in the cache key, so an entry filled from data older than a write is never
read once the write's advance is visible. Additive: a release that doesn't
know the table never reads it.

Outside the RLS boundary like the revocation generation table: every
worker has to agree on one number, and a row holds nothing but a counter.

Revision ID: 0112_cache_generations
Revises: 0111_map_removed_layer_ids
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0112_cache_generations"
down_revision: Union[str, None] = "0111_map_removed_layer_ids"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "cache_generations",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        schema="catalog",
    )
    # Random 62-bit seeds, as for the revocation generation, so a reseeded
    # row can't repeat a value an earlier entry was stamped with.
    op.execute(
        "INSERT INTO catalog.cache_generations (name, generation) VALUES "
        "('catalog', (floor(random() * 4611686018427387904))::bigint), "
        "('settings', (floor(random() * 4611686018427387904))::bigint) "
        "ON CONFLICT (name) DO NOTHING"
    )


def downgrade() -> None:
    op.drop_table("cache_generations", schema="catalog")
