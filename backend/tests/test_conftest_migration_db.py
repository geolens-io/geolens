"""Migration modules get a disposable database within the worker session."""

import os

import pytest
import sqlalchemy
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from app.core.config import settings
from tests import conftest
from tests.alembic_helpers import run_alembic as _run_alembic


@pytest.fixture(scope="session")
def worker_database(_test_db_lifecycle):
    if conftest._db_unavailable_reason is not None:
        pytest.skip(f"Postgres unreachable: {conftest._db_unavailable_reason}")
    original = settings.postgres_db_test
    disposable = []
    yield original, disposable

    assert settings.postgres_db_test == os.environ["POSTGRES_DB_TEST"] == original
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT current_database()")) == original
        for name in disposable:
            assert not conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
            )


def test_migration_database_is_separate_from_the_worker(worker_database):
    original, disposable = worker_database
    name = settings.postgres_db_test
    assert name != original
    disposable.append(name)
    assert os.environ["POSTGRES_DB_TEST"] == name
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT current_database()")) == name
        revision = conn.scalar(text("SELECT version_num FROM catalog.alembic_version"))
    current = _run_alembic("current")
    assert current.returncode == 0, current.stderr
    assert revision in current.stdout
