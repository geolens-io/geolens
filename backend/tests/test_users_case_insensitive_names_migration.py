"""Migration 0113 makes user names and emails unique in any letter case, and
refuses to run while accounts that differ only in case exist."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from tests.alembic_helpers import (
    enterprise_migrations_present,
    fresh_query,
    run_alembic,
)

pytestmark = pytest.mark.skipif(
    enterprise_migrations_present(),
    reason="OSS migration round-trip runs in the no-overlay migration job",
)

_PREVIOUS = "0112_cache_generations"
_INDEXES = [
    "uq_users_email_lower_global",
    "uq_users_email_lower_tenant",
    "uq_users_username_lower_global",
    "uq_users_username_lower_tenant",
]


async def _indexes() -> list[str]:
    rows = await fresh_query(
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'catalog' "
        "AND tablename = 'users' AND indexname LIKE 'uq_users_%_lower_%' "
        "ORDER BY indexname"
    )
    return [row[0] for row in rows]


async def _insert(username: str, email: str | None = None, tenant=None) -> str:
    rows = await fresh_query(
        "INSERT INTO catalog.users (username, email, tenant_id) "
        "VALUES (:username, :email, :tenant) RETURNING id::text",
        {"username": username, "email": email, "tenant": tenant},
    )
    return rows[0][0]


async def _delete(ids: list[str]) -> None:
    if ids:
        await fresh_query(
            "DELETE FROM catalog.users WHERE id = ANY(CAST(:ids AS uuid[]))",
            {"ids": ids},
        )


async def test_an_account_differing_only_in_case_is_refused() -> None:
    tag = uuid.uuid4().hex[:10]
    tenant = uuid.uuid4()
    other_tenant = uuid.uuid4()
    ids = [
        await _insert(f"Case-{tag}", f"Case-{tag}@example.com"),
        await _insert(f"Scoped-{tag}", f"Scoped-{tag}@example.com", tenant),
    ]
    try:
        refused = [
            (f"case-{tag}", None, None),
            (f"other-{tag}", f"CASE-{tag}@EXAMPLE.COM", None),
            (f"SCOPED-{tag}", None, tenant),
            (f"other-{tag}", f"scoped-{tag}@example.com", tenant),
        ]
        for username, email, tenant_id in refused:
            with pytest.raises(IntegrityError, match="_lower_"):
                ids.append(await _insert(username, email, tenant_id))

        # The global and per-tenant scopes stay separate, as the exact-case
        # indexes keep them.
        ids.append(await _insert(f"scoped-{tag}", f"scoped-{tag}@example.com"))
        ids.append(
            await _insert(f"case-{tag}", f"case-{tag}@example.com", other_tenant)
        )
    finally:
        await _delete(ids)


async def test_refusal_lists_duplicates_and_leaves_accounts_unchanged() -> None:
    tag = uuid.uuid4().hex[:10]
    tenant = uuid.uuid4()
    assert await _indexes() == _INDEXES
    ids: list[str] = []
    try:
        down = run_alembic("downgrade", _PREVIOUS)
        assert down.returncode == 0, down.stderr
        assert await _indexes() == []

        ids = [
            await _insert(f"Dup-{tag}"),
            await _insert(f"dup-{tag}"),
            await _insert(f"mail-a-{tag}", f"Mail-{tag}@example.com", tenant),
            await _insert(f"mail-b-{tag}", f"mail-{tag}@example.com", tenant),
            # Same name in another scope: not a duplicate.
            await _insert(f"DUP-{tag}", None, uuid.uuid4()),
        ]

        refused = run_alembic("upgrade", "heads")
        assert refused.returncode != 0
        output = refused.stdout + refused.stderr
        assert "differ only in letter case" in output
        assert "Earlier migrations may have committed" in output
        assert "the previous release still runs" not in output
        for user_id in ids[:4]:
            assert user_id in output
        assert ids[4] not in output
        for spelling in (
            f"'Dup-{tag}'",
            f"'dup-{tag}'",
            f"'Mail-{tag}@example.com'",
            f"'mail-{tag}@example.com'",
        ):
            assert spelling in output
        assert f"tenant {tenant}" in output
        # Accounts without an email aren't duplicates of each other.
        assert "as None" not in output
        assert await _indexes() == []
        version = await fresh_query("SELECT version_num FROM catalog.alembic_version")
        assert [row[0] for row in version] == [_PREVIOUS]
        names = await fresh_query(
            "SELECT username FROM catalog.users WHERE id = ANY(CAST(:ids AS uuid[])) "
            "ORDER BY username",
            {"ids": ids},
        )
        assert sorted(row[0] for row in names) == sorted(
            [f"Dup-{tag}", f"dup-{tag}", f"mail-a-{tag}", f"mail-b-{tag}", f"DUP-{tag}"]
        )

        await _delete(ids)
        ids = []
    finally:
        await _delete(ids)
        up = run_alembic("upgrade", "heads")
        assert up.returncode == 0, up.stderr
    assert await _indexes() == _INDEXES
