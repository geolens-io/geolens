"""Migration 0122 adds a column to the jobs table while the previous release fetches from it."""

from __future__ import annotations

import importlib.util
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

from app.core.config import settings
from tests.alembic_helpers import enterprise_migrations_present, run_alembic

_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "0122_procrastinate_lock_mode.py"
)
_SPEC = importlib.util.spec_from_file_location("migration_0122", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)

# The fetch query of procrastinate 3.11, which the previous release runs.
_PREVIOUS_FETCH_JOB = """
SELECT id, status, task_name, priority, lock, queueing_lock, args, scheduled_at, queue_name, attempts, worker_id
    FROM procrastinate_fetch_job_v2(%(queues)s::varchar[], %(worker_id)s);
"""


def _connect() -> psycopg.Connection:
    conn = psycopg.connect(settings.procrastinate_conninfo, autocommit=True)
    # Not lock_timeout: that raises the error the interim function catches.
    conn.execute("SET statement_timeout = '5s'")
    return conn


def _fetch(conn: psycopg.Connection, queue: str) -> int | psycopg.Error | None:
    """The id of the job fetched, or the error that would end the worker."""
    try:
        with conn.transaction():
            row = conn.execute(
                _PREVIOUS_FETCH_JOB,
                {"queues": [queue], "worker_id": None},
                prepare=True,
            ).fetchone()
    except psycopg.Error as exc:
        return exc
    assert row is not None
    return row[0]


@pytest.mark.skipif(
    enterprise_migrations_present(),
    reason="OSS migration test; runs in the no-overlay migration job",
)
async def test_a_prepared_fetch_neither_waits_for_nor_fails_on_the_new_column(
    test_db_session, monkeypatch
):
    # Nothing is restored: this module's database is dropped after it.
    down = run_alembic("downgrade", migration.down_revision)
    assert down.returncode == 0, down.stderr
    monkeypatch.setattr(settings, "postgres_db", settings.postgres_db_test)
    monkeypatch.setattr(settings, "database_url_override", None)
    queue = f"fetch-{uuid.uuid4().hex}"

    with _connect() as migrating, _connect() as worker:
        migrating.execute(migration._FETCH_JOB_INTERIM)
        first, second = (
            migrating.execute(
                "INSERT INTO procrastinate_jobs (queue_name, task_name) "
                "VALUES (%s, 'fetch_test') RETURNING id",
                [queue],
            ).fetchone()[0]
            for _ in range(2)
        )
        assert _fetch(worker, queue) == first

        with migrating.transaction():
            migrating.execute(
                "CREATE TYPE procrastinate_lock_mode AS ENUM ('ordered', 'mutex')"
            )
            migrating.execute(
                "ALTER TABLE procrastinate_jobs ADD COLUMN lock_mode "
                "procrastinate_lock_mode DEFAULT 'ordered' NOT NULL"
            )
            assert _fetch(worker, queue) is None

        assert _fetch(worker, queue) is None

        migrating.execute(migration._FETCH_JOB_WITH_LOCK_MODE)
        assert _fetch(worker, queue) == second


@pytest.mark.parametrize(
    ("index_usable", "index_statements"),
    [(None, ["CREATE"]), (False, ["DROP", "CREATE"]), (True, [])],
)
def test_the_interim_fetch_is_installed_before_the_index_and_the_column(
    monkeypatch, index_usable, index_statements
):
    executed: list[str] = []

    class Context:
        @contextmanager
        def autocommit_block(self):
            yield
            executed.append("end of autocommit block")

    class Bind:
        def scalar(self, _statement):
            executed.append("index check")
            return index_usable

    monkeypatch.setattr(migration.op, "get_context", Context)
    monkeypatch.setattr(migration.op, "get_bind", Bind)
    monkeypatch.setattr(migration.op, "execute", executed.append)

    migration.upgrade()

    def position(fragment: str) -> int:
        [found] = [i for i, sql in enumerate(executed) if fragment in sql]
        return found

    assert (
        position(migration._FETCH_JOB_INTERIM)
        < position("index check")
        < position("end of autocommit block")
        < position("ADD COLUMN lock_mode")
        < position(migration._FETCH_JOB_WITH_LOCK_MODE)
    )

    statements = [
        sql.split()[0]
        for sql in executed
        if "procrastinate_jobs_todo_doing_lock_idx_v1" in sql
    ]
    assert statements == index_statements
