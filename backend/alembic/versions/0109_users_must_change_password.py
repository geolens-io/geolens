"""Add the must-change-password flag to catalog.users.

Boot seeding sets it on the first admin when the installer generated that
admin's password, and changing the password clears it. While it is set the
user's session may only read the profile, change the password and sign out.

Not null with a false server default, so every existing row reads false and an
insert from the previous release during a rolling upgrade still succeeds.

Revision ID: 0109_users_must_change_password
Revises: 0108_procrastinate_fetch_job_null_lock
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0109_users_must_change_password"
down_revision: Union[str, None] = "0108_procrastinate_fetch_job_null_lock"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "must_change_password",
            sa.Boolean(),
            server_default="false",
            nullable=False,
        ),
        schema="catalog",
    )


def downgrade() -> None:
    op.drop_column("users", "must_change_password", schema="catalog")
