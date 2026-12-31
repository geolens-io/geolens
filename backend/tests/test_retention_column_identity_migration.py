"""Migration of existing retention settings to paused policies."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.runtime.migration import MigrationStep
from alembic.script import ScriptDirectory

from app.core.config import settings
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
_TARGET = "0119_lineage_drop_account_name"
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


async def _dataset(tenant: uuid.UUID | None = None) -> str:
    rows = await fresh_query(
        "INSERT INTO catalog.records (title, record_type, visibility, record_status, tenant_id) "
        "VALUES (:title, 'vector_dataset', 'private', 'draft', :tenant) RETURNING id",
        {"title": f"{_TITLE_PREFIX}{uuid.uuid4().hex[:8]}", "tenant": tenant},
    )
    rows = await fresh_query(
        "INSERT INTO catalog.datasets (record_id, table_name, source_format, tenant_id) "
        "VALUES (:record_id, :table_name, 'geojson', :tenant) RETURNING id",
        {
            "record_id": rows[0][0],
            "table_name": f"m0114_{uuid.uuid4().hex[:12]}",
            "tenant": tenant,
        },
    )
    return str(rows[0][0])


async def _set(dataset_id: str, assignments: str) -> None:
    await fresh_query(
        f"UPDATE catalog.datasets SET {assignments} WHERE id = CAST(:id AS uuid)",
        {"id": dataset_id},
    )


async def _dataset_with_active_retention() -> str:
    dataset_id = await _dataset()
    await _set(dataset_id, "retention_column = 'seen_at', retention_days = 30")
    return dataset_id


@pytest.fixture
async def previous_revision():
    try:
        down = run_alembic("downgrade", _PREVIOUS)
        assert down.returncode == 0, down.stderr
        assert await _columns() == []
        yield
    finally:
        await fresh_query(
            "DELETE FROM catalog.records WHERE title LIKE :p",
            {"p": f"{_TITLE_PREFIX}%"},
        )
        up = run_alembic("upgrade", "heads")
        assert up.returncode == 0, up.stderr


async def test_migration_pauses_existing_policies_and_accepts_old_writers(
    previous_revision,
) -> None:
    dataset_id = await _dataset_with_active_retention()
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


def _expect_lock_timeout(lock: str) -> None:
    engine = sa.create_engine(
        settings.test_database_url_sync, poolclass=sa.pool.NullPool
    )
    with engine.connect() as holder:
        # Release the blocker even if a migration loses its own lock timeout.
        holder.exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '40s'")
        holder.exec_driver_sql(lock)
        failed = run_alembic("upgrade", _TARGET)
    assert failed.returncode != 0
    assert "lock timeout" in failed.stderr


async def _assert_revision(revision: str) -> None:
    assert await fresh_query("SELECT version_num FROM catalog.alembic_version") == [
        (revision,)
    ]


async def _assert_paused_upgrade(dataset_id: str, revision: str, lineage: str) -> None:
    await _assert_revision(revision)
    rows = await fresh_query(
        "SELECT d.retention_column, d.retention_days, d.paused_retention, r.lineage_summary "
        "FROM catalog.datasets d JOIN catalog.records r ON r.id = d.record_id "
        "WHERE d.id = CAST(:id AS uuid)",
        {"id": dataset_id},
    )
    assert rows == [(None, None, {"column": "seen_at", "days": 30}, lineage)]
    usable = await fresh_query(
        "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relnamespace = 'catalog'::regnamespace AND i.indisready AND i.indisvalid"
    )
    assert {
        "ix_record_keywords_search_vector",
        "ix_record_contacts_search_vector",
        "ix_record_contacts_trgm",
        "ix_dataset_refresh_runs_claimed_at",
        "ix_dataset_refresh_runs_finished_at",
    } <= {name for (name,) in usable}


async def test_interrupted_upgrade_preserves_the_pause_and_retries_unstamped_indexes(
    previous_revision,
) -> None:
    dataset_id = await _dataset_with_active_retention()
    original = 'Centroids computed from "Roads", created by editor on 2026-12-01.'
    await fresh_query(
        "UPDATE catalog.records SET lineage_summary = :lineage, "
        "derived_from = jsonb_build_object('operation', 'centroid', 'created_at', '2026-12-01') "
        "WHERE id = (SELECT record_id FROM catalog.datasets WHERE id = CAST(:id AS uuid))",
        {"id": dataset_id, "lineage": original},
    )

    _expect_lock_timeout("LOCK TABLE catalog.datasets IN ACCESS EXCLUSIVE MODE NOWAIT")
    await _assert_revision(_PREVIOUS)
    assert await _columns() == []
    active = await fresh_query(
        "SELECT retention_column, retention_days FROM catalog.datasets WHERE id = CAST(:id AS uuid)",
        {"id": dataset_id},
    )
    assert active == [("seen_at", 30)]

    _expect_lock_timeout("LOCK TABLE catalog.records IN ACCESS EXCLUSIVE MODE NOWAIT")
    await _assert_paused_upgrade(dataset_id, "0117_map_layer_reads", original)

    retry = run_alembic("upgrade", _TARGET)
    assert retry.returncode == 0, retry.stderr
    await _assert_paused_upgrade(
        dataset_id, _TARGET, 'Centroids computed from "Roads", created on 2026-12-01.'
    )


@pytest.mark.rls
async def test_filtered_owner_cannot_stamp_a_partial_pause(previous_revision) -> None:
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    first = await _dataset(tenant_a)
    second = await _dataset(tenant_b)
    untouched = await _dataset(tenant_b)
    await _set(first, "retention_column = 'seen_at', retention_days = 30")
    await _set(second, "retention_column = 'updated_at', retention_days = 7")

    scripts = ScriptDirectory("alembic")
    revision = scripts.get_revision("0114")
    step = MigrationStep.upgrade_from_script(scripts.revision_map, revision)
    role = f"m0114_{uuid.uuid4().hex}"
    # Keep the role, ownership changes and forced policies inside one rollback.
    engine = sa.create_engine(
        settings.test_database_url_sync, poolclass=sa.pool.NullPool
    )
    with engine.connect() as conn:
        sql = conn.exec_driver_sql
        sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        sql(f"GRANT USAGE ON SCHEMA catalog TO {role}")
        sql(f"ALTER TABLE catalog.datasets OWNER TO {role}")
        sql(f"ALTER TABLE catalog.alembic_version OWNER TO {role}")
        sql("ALTER TABLE catalog.datasets ENABLE ROW LEVEL SECURITY")
        sql("ALTER TABLE catalog.datasets FORCE ROW LEVEL SECURITY")
        sql(f"SET LOCAL app.current_tenant = '{tenant_a}'")
        sql(f"SET LOCAL ROLE {role}")
        assert sql("SELECT id::text FROM catalog.datasets").scalars().all() == [first]

        context = MigrationContext.configure(
            conn, opts={"version_table_schema": "catalog", "fn": lambda *_: [step]}
        )
        with Operations.context(context):
            with pytest.raises(sa.exc.ProgrammingError, match="row-level security"):
                with conn.begin_nested():
                    context.run_migrations()
            assert context.get_current_revision() == _PREVIOUS
            sql("RESET ROLE")
            context.run_migrations()
            assert context.get_current_revision() == revision.revision

        rows = conn.execute(
            sa.text(
                "SELECT id::text, retention_column, retention_days, paused_retention "
                "FROM catalog.datasets WHERE id::text IN (:a, :b, :other)"
            ),
            {"a": first, "b": second, "other": untouched},
        )
        assert {key: tuple(values) for key, *values in rows} == {
            first: (None, None, {"column": "seen_at", "days": 30}),
            second: (None, None, {"column": "updated_at", "days": 7}),
            untouched: (None, None, None),
        }
        sql(f"SET LOCAL ROLE {role}")
        assert sql("SELECT row_security_active('catalog.datasets')").scalar_one()
