"""Migration 0114 stamps a retention setting with its column's identity.

Two additive nullable columns and a wider retention check; existing
settings stay unstamped until a run or refresh stamps them.
"""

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

_PREVIOUS = "0113_users_case_insensitive_names"
_TITLE_PREFIX = "migration-0114-"


async def _columns() -> list[str]:
    rows = await fresh_query(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'catalog' AND table_name = 'datasets' "
        "AND column_name LIKE 'retention_column_%' ORDER BY column_name"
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


async def test_the_stamp_columns_and_check_round_trip() -> None:
    dataset_id = await _dataset()
    try:
        assert await _columns() == [
            "retention_column_attnum",
            "retention_column_type",
        ]
        # A setting saved before stamps existed, and one the previous
        # release cleared during a rolling upgrade, both keep working.
        await _set(dataset_id, "retention_column = 'seen_at', retention_days = 30")
        await _set(
            dataset_id,
            "retention_column_attnum = 7, "
            "retention_column_type = 'timestamp with time zone'",
        )
        await _set(dataset_id, "retention_column = NULL, retention_days = NULL")

        for assignments in (
            "retention_column_type = NULL",
            "retention_column_attnum = 0",
            "retention_column_attnum = 7, retention_column_type = 'text'",
        ):
            with pytest.raises(IntegrityError, match="chk_datasets_retention"):
                await _set(dataset_id, assignments)

        down = run_alembic("downgrade", _PREVIOUS)
        assert down.returncode == 0, down.stderr
        assert await _columns() == []
        # The old check is back: the setting itself still pairs its columns.
        await _set(dataset_id, "retention_column = 'seen_at', retention_days = 30")
    finally:
        await fresh_query(
            "DELETE FROM catalog.records WHERE title LIKE :p",
            {"p": f"{_TITLE_PREFIX}%"},
        )
        up = run_alembic("upgrade", "heads")
        assert up.returncode == 0, up.stderr
    assert await _columns() == ["retention_column_attnum", "retention_column_type"]
