"""Add the feature id flag to catalog.datasets.

A registered view or materialized view has no index proving its ``gid``
unique. ``feature_id_issue`` records that a check found a repeated ``gid``
(``feature_ids_repeat``) or ran out of time (``feature_ids_unverified``);
NULL means neither.

Nullable with no default, so every existing row reads NULL and an insert from
the previous release during a rolling upgrade still succeeds. NULL means no
check has recorded a problem, which includes a view not checked since the
upgrade.

Revision ID: 0110_dataset_feature_id_issue
Revises: 0109_users_must_change_password
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0110_dataset_feature_id_issue"
down_revision: Union[str, None] = "0109_users_must_change_password"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

_CHECK = (
    "feature_id_issue IS NULL OR feature_id_issue IN "
    "('feature_ids_repeat', 'feature_ids_unverified')"
)


def upgrade() -> None:
    # The previous release keeps reading catalog.datasets, so each step waits
    # at most 5 s for its lock, and every step can be repeated after an
    # interrupted run.
    op.execute(_LOCK_TIMEOUT)
    op.execute(
        "ALTER TABLE catalog.datasets "
        "ADD COLUMN IF NOT EXISTS feature_id_issue varchar(32)"
    )
    # NOT VALID skips the scan under ACCESS EXCLUSIVE.
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                "DO $$ BEGIN PERFORM set_config('lock_timeout', '5s', true); "
                "ALTER TABLE catalog.datasets "
                "DROP CONSTRAINT IF EXISTS chk_datasets_feature_id_issue, "
                f"ADD CONSTRAINT chk_datasets_feature_id_issue CHECK ({_CHECK}) "
                "NOT VALID; END $$;"
            )
        )
    # VALIDATE takes SHARE UPDATE EXCLUSIVE, so reads and writes continue.
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                "DO $$ BEGIN PERFORM set_config('lock_timeout', '5s', true); "
                "ALTER TABLE catalog.datasets "
                "VALIDATE CONSTRAINT chk_datasets_feature_id_issue; END $$;"
            )
        )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.drop_constraint(
        "chk_datasets_feature_id_issue", "datasets", schema="catalog", type_="check"
    )
    op.drop_column("datasets", "feature_id_issue", schema="catalog")
