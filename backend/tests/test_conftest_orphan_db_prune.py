"""Session start drops the test databases that killed runs left behind."""

import uuid

import pytest
import sqlalchemy
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.core.config import settings
import tests.conftest as conftest
from tests.conftest import _prune_orphaned_test_databases, _quote_database_identifier


@pytest.fixture
def maintenance():
    if conftest._db_unavailable_reason is not None:
        pytest.skip(f"Postgres unreachable: {conftest._db_unavailable_reason}")
    engine = sqlalchemy.create_engine(
        settings.database_url_sync, isolation_level="AUTOCOMMIT"
    )
    created: list[str] = []
    try:
        with engine.connect() as conn:

            def create(name: str) -> str:
                conn.execute(
                    text(f"CREATE DATABASE {_quote_database_identifier(name)}")
                )
                created.append(name)
                return name

            yield conn, create
            for name in created:
                conn.execute(
                    text(
                        "DROP DATABASE IF EXISTS "
                        f"{_quote_database_identifier(name)} WITH (FORCE)"
                    )
                )
    finally:
        engine.dispose()


def _existing(conn, names: list[str]) -> set[str]:
    rows = conn.execute(
        text("SELECT datname FROM pg_database WHERE datname = ANY(:names)"),
        {"names": names},
    )
    return set(rows.scalars())


def test_prune_drops_only_idle_old_per_session_databases(maintenance):
    conn, create = maintenance
    # A prefix of this test's own keeps the prune away from live workers' databases.
    prefix = f"geolens_test_prune{uuid.uuid4().hex[:6]}"
    idle = create(f"{prefix}_gw3_{uuid.uuid4().hex[:8]}")
    in_use = create(f"{prefix}_master_{uuid.uuid4().hex[:8]}")
    other_name = create(f"{prefix}_scratch")
    names = [idle, in_use, other_name]

    holder = sqlalchemy.create_engine(
        make_url(settings.database_url_sync).set(database=in_use)
    )
    try:
        with holder.connect():
            assert _prune_orphaned_test_databases(conn, base_name=prefix) == []
            assert _existing(conn, names) == set(names)

            dropped = _prune_orphaned_test_databases(
                conn, base_name=prefix, min_age_seconds=0
            )

            assert dropped == [idle]
            assert _existing(conn, names) == {in_use, other_name}
    finally:
        holder.dispose()
