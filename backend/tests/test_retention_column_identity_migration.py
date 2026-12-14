"""Migration of existing retention settings to paused policies."""

from __future__ import annotations

import uuid

import pytest

from tests.alembic_helpers import (
    enterprise_migrations_present,
    fresh_query,
    run_alembic,
)

pytestmark = pytest.mark.skipif(
    enterprise_migrations_present(),
    reason="OSS migration round-trip runs in the no-overlay migration job",
)

_PREVIOUS = "0113_users_case_insensitive_names"
_TITLE_PREFIX = "migration-0114-"


async def _columns() -> list[str]:
    rows = await fresh_query(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'catalog' AND table_name = 'datasets' "
        "AND (column_name LIKE 'retention_column_%' "
        "OR column_name IN ('retention_table_oid', 'retention_confirmation_id', "
        "'paused_retention')) ORDER BY column_name"
    )
    return [row[0] for row in rows]


async def _dataset() -> str:
    rows = await fresh_query(
        "INSERT INTO catalog.records (title, record_type, visibility, record_status) "
        "VALUES (:title, 'vector_dataset', 'private', 'draft') RETURNING id",
        {"title": f"{_TITLE_PREFIX}{uuid.uuid4().hex[:8]}"},
    )
    rows = await fresh_query(
        "INSERT INTO catalog.datasets (record_id, table_name, source_format) "
        "VALUES (:record_id, :table_name, 'geojson') RETURNING id",
        {"record_id": rows[0][0], "table_name": f"m0114_{uuid.uuid4().hex[:12]}"},
    )
    return str(rows[0][0])


async def _set(dataset_id: str, assignments: str) -> None:
    await fresh_query(
        f"UPDATE catalog.datasets SET {assignments} WHERE id = CAST(:id AS uuid)",
        {"id": dataset_id},
    )


async def test_migration_pauses_existing_policies_and_accepts_old_writers() -> None:
    dataset_id = await _dataset()
    try:
        down = run_alembic("downgrade", _PREVIOUS)
        assert down.returncode == 0, down.stderr
        assert await _columns() == []
        await _set(dataset_id, "retention_column = 'seen_at', retention_days = 30")
        up = run_alembic("upgrade", "heads")
        assert up.returncode == 0, up.stderr
        assert await _columns() == [
            "paused_retention",
            "retention_column_attnum",
            "retention_column_type",
            "retention_confirmation_id",
            "retention_table_oid",
        ]
        rows = await fresh_query(
            "SELECT retention_column, retention_days, paused_retention->>'column', "
            "paused_retention->>'days' FROM catalog.datasets WHERE id = CAST(:id AS uuid)",
            {"id": dataset_id},
        )
        assert tuple(rows[0]) == (None, None, "seen_at", "30")
        await _set(dataset_id, "retention_column = 'seen_at', retention_days = 7")
        await _set(dataset_id, "retention_column = NULL, retention_days = NULL")
    finally:
        await fresh_query(
            "DELETE FROM catalog.records WHERE title LIKE :p",
            {"p": f"{_TITLE_PREFIX}%"},
        )
        up = run_alembic("upgrade", "heads")
        assert up.returncode == 0, up.stderr
