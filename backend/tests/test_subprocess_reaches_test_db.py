"""Test subprocess helpers reach the test database despite a URL override or role."""

from __future__ import annotations

import pytest

from tests.alembic_helpers import run_alembic

_UNREACHABLE = "postgresql+asyncpg://nobody:nopw@127.0.0.1:1/nowhere"


def test_run_alembic_ignores_database_url_override(monkeypatch):
    from tests.conftest import _db_unavailable_reason

    if _db_unavailable_reason is not None:
        pytest.skip(f"Postgres unreachable: {_db_unavailable_reason}")
    monkeypatch.setenv("DATABASE_URL_OVERRIDE", _UNREACHABLE)
    monkeypatch.setenv("TILE_DATABASE_URL_OVERRIDE", _UNREACHABLE)
    monkeypatch.setenv("GEOLENS_RUNTIME_DB_ROLE", "geolens_runtime_elsewhere")
    monkeypatch.setenv("GEOLENS_MIGRATION_DB_ROLE", "geolens_migrator_elsewhere")

    result = run_alembic("current")

    assert result.returncode == 0, result.stderr
