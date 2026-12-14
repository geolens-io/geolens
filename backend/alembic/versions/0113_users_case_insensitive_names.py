"""Make user names and emails unique regardless of letter case.

Sign-in, SSO and email verification find an account by ``lower(username)`` or
``lower(email)`` and expect at most one row. Every write path has refused a
case-only duplicate since the first release, but without a lock until 1.36,
so two near-simultaneous sign-ups could store ``Alice`` and ``alice``; both
then fail to sign in. These four partial unique indexes mirror the exact-case
ones from ``0005_dormant_tenancy``: global when ``tenant_id IS NULL``,
per tenant otherwise. The exact-case indexes stay.

When case-only duplicates already exist the upgrade stops and lists them.
Which account keeps a name is the operator's call (UPGRADING.md has the
steps), so nothing here merges, changes or deletes an account. Earlier migrations
can commit before this revision runs, even if this check refuses the upgrade.

``catalog.users`` holds one row per account, so the indexes are built inside
the transaction. A five-second ``lock_timeout`` bounds only the wait for the
SHARE lock, so a busy deployment fails cleanly instead of queueing account
writes behind a waiting lock. Once the lock is held, account writes wait until
the migration commits, through the duplicate check and the four index builds.
1.36 already refuses every write these indexes refuse.

Revision ID: 0113_users_case_insensitive_names
Revises: 0112_cache_generations
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0113_users_case_insensitive_names"
down_revision: Union[str, None] = "0112_cache_generations"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
_FIELDS = ("username", "email")

# name -> (columns, predicate)
_INDEXES = {
    f"uq_users_{field}_lower_{scope}": (columns, predicate)
    for field in _FIELDS
    for scope, columns, predicate in (
        ("global", f"lower({field})", "tenant_id IS NULL"),
        ("tenant", f"tenant_id, lower({field})", "tenant_id IS NOT NULL"),
    )
}

# GROUP BY puts every NULL tenant_id in one group, which matches the global
# index; each non-null tenant groups on its own, which matches the tenant one.
_DUPLICATES = """
SELECT tenant_id,
       array_agg(id::text ORDER BY created_at, id) AS ids,
       array_agg({field} ORDER BY created_at, id) AS spellings,
       array_agg(created_at::text ORDER BY created_at, id) AS created
FROM catalog.users
WHERE {field} IS NOT NULL
GROUP BY tenant_id, lower({field})
HAVING count(*) > 1
ORDER BY tenant_id NULLS FIRST, min(lower({field}))
"""


def _duplicate_report(conn) -> list[str]:
    lines: list[str] = []
    for field in _FIELDS:
        for row in conn.execute(sa.text(_DUPLICATES.format(field=field))):
            scope = "no tenant" if row.tenant_id is None else f"tenant {row.tenant_id}"
            accounts = "; ".join(
                f"id {user_id} as {spelling!r} created {created}"
                for user_id, spelling, created in zip(
                    row.ids, row.spellings, row.created
                )
            )
            lines.append(f"  {field}, {scope}: {accounts}")
    return lines


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text(_LOCK_TIMEOUT))
    # The SHARE lock CREATE INDEX takes anyway, taken first so no account
    # changes between the check and the build.
    conn.execute(sa.text("LOCK TABLE catalog.users IN SHARE MODE"))
    duplicates = _duplicate_report(conn)
    if duplicates:
        raise RuntimeError(
            "Cannot upgrade: these accounts have user names or emails that "
            "differ only in letter case, and none of them can sign in. Give "
            "every account but one in each set a different user name or email, "
            "following 'Accounts whose names differ only in case' in "
            "UPGRADING.md, then run the upgrade again. This check changed no "
            "accounts. Earlier migrations may have committed. See RUNBOOK.md "
            "section 10 before restarting the previous release.\n"
            + "\n".join(duplicates)
        )
    for name, (columns, predicate) in _INDEXES.items():
        op.execute(
            f"CREATE UNIQUE INDEX {name} ON catalog.users ({columns}) WHERE {predicate}"
        )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for name in reversed(_INDEXES):
        op.drop_index(name, table_name="users", schema="catalog")
