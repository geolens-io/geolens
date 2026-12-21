"""Bind row retention to the saved table and column.

An existing name alone cannot identify the column the owner selected.
Preserve the setting for review and leave both active fields NULL so a
previous worker also sees retention as off. Older writers can still set
or clear those fields without supplying an identity.

Revision ID: 0114_retention_column_identity
Revises: 0113_users_case_insensitive_names
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0114_retention_column_identity"
down_revision: Union[str, None] = "0113_users_case_insensitive_names"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(
        "ALTER TABLE catalog.datasets "
        "ADD COLUMN retention_confirmation_id uuid, "
        "ADD COLUMN retention_table_oid bigint, "
        "ADD COLUMN retention_column_attnum integer, "
        "ADD COLUMN retention_column_type varchar(63), "
        "ADD COLUMN paused_retention jsonb"
    )
    # Refuse a filtered UPDATE before Alembic can stamp a partial pause.
    # PostgreSQL still enforces the policies and raises if they apply.
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "UPDATE catalog.datasets SET paused_retention = "
        "jsonb_build_object('column', retention_column, 'days', retention_days), "
        "retention_column = NULL, retention_days = NULL "
        "WHERE retention_column IS NOT NULL"
    )


def downgrade() -> None:
    # An older worker cannot validate identities. Never reactivate a paused rule.
    op.execute(_LOCK_TIMEOUT)
    op.drop_column("datasets", "paused_retention", schema="catalog")
    op.drop_column("datasets", "retention_column_type", schema="catalog")
    op.drop_column("datasets", "retention_column_attnum", schema="catalog")
    op.drop_column("datasets", "retention_table_oid", schema="catalog")
    op.drop_column("datasets", "retention_confirmation_id", schema="catalog")
