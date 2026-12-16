"""Worker database naming, ownership and lifecycle."""

import os
import re
import uuid
from unittest.mock import MagicMock

import pytest
import sqlalchemy
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError

from app.core.config import settings
from tests import conftest
from tests.conftest import (
    _is_generated_test_database_name,
    _quote_database_identifier,
    _worker_test_database_name,
)


def test_worker_test_database_name_solo(monkeypatch):
    """Without PYTEST_XDIST_WORKER set, the DB name uses the 'master' token.

    This is the legacy / sequential pytest path (also covers `-x` and IDE
    runners that don't load pytest-xdist).
    """
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    name = _worker_test_database_name("geolens_test")
    assert re.fullmatch(r"geolens_test_master_[0-9a-f]{8}", name), (
        f"unexpected solo DB name: {name!r}"
    )


def test_worker_test_database_name_xdist(monkeypatch):
    """With PYTEST_XDIST_WORKER=gw3 set, the DB name embeds 'gw3'.

    This pins the per-worker isolation contract that makes `pytest -n auto`
    safe: each xdist worker gets a physically distinct database.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    name = _worker_test_database_name("geolens_test")
    assert re.fullmatch(r"geolens_test_gw3_[0-9a-f]{8}", name), (
        f"unexpected xdist DB name: {name!r}"
    )


def test_worker_test_database_name_truncates_to_63_chars(monkeypatch):
    """Keep the entire suffix when PostgreSQL's 63-byte limit cuts the base."""
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw15")  # longer worker id
    long_base = "a" * 65
    name = _worker_test_database_name(long_base)
    assert len(name) <= 63, f"identifier exceeds 63 chars: len={len(name)} {name!r}"
    # The worker_id + 8-hex suffix MUST still be present after truncation.
    assert "_gw15_" in name, f"worker_id missing after truncate: {name!r}"
    assert re.search(r"_[0-9a-f]{8}$", name), f"uuid suffix missing: {name!r}"


def test_multibyte_database_names_keep_distinct_suffixes(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    identifiers = iter([uuid.UUID("1" * 32), uuid.UUID("2" * 32)])
    monkeypatch.setattr(uuid, "uuid4", lambda: next(identifiers))
    base = "数" * 20
    names = [_worker_test_database_name(base) for _ in range(2)]
    assert names == ["数" * 15 + "_master_" + digit * 8 for digit in "12"]
    for name in names:
        assert len(name.encode()) <= 63
        assert _is_generated_test_database_name(name, base)


@pytest.mark.parametrize("failure", ["collision", "uncertain", "after_create"])
def test_only_confirmed_creations_are_cleaned_up(monkeypatch, failure):
    original = settings.postgres_db_test
    name = "fixture_master_01234567"
    monkeypatch.setattr(conftest, "_worker_test_database_name", lambda base: name)
    engine = MagicMock()
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *a, **kw: engine)
    error_type = ProgrammingError if failure == "collision" else OperationalError
    error = error_type("CREATE DATABASE", {}, Exception(failure))
    statements = []

    def execute(statement, *args):
        sql = str(statement)
        statements.append(sql)
        if sql.startswith("CREATE DATABASE") and failure != "after_create":
            raise error

    engine.connect.return_value.__enter__.return_value.execute.side_effect = execute
    monkeypatch.setattr(conftest, "_cluster_init_lock", MagicMock(side_effect=error))
    with pytest.raises(error_type, match=failure):
        with conftest._temporary_test_database("fixture"):
            pytest.fail("setup must fail")

    assert settings.postgres_db_test == os.environ["POSTGRES_DB_TEST"] == original
    assert statements[0] == f'CREATE DATABASE "{name}"'
    if failure == "after_create":
        assert "pg_terminate_backend" in statements[1]
        assert statements[2:] == [f'DROP DATABASE IF EXISTS "{name}"']
    else:
        assert len(statements) == 1


def test_orphan_sweep_recognises_truncated_long_base_names(monkeypatch):
    """A name cut to 63 bytes must still match the sweep that cleans it up."""
    long_base = "a" * 65
    for worker in ("master", "gw0", "gw15"):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
        name = _worker_test_database_name(long_base)
        assert _is_generated_test_database_name(name, long_base), name

    # Same truncated stem, but a suffix the generator never writes.
    stem = name.rsplit("_gw15_", 1)[0]
    assert not _is_generated_test_database_name(f"{stem}_gw15_nothex00", long_base)
    assert not _is_generated_test_database_name(f"{stem}_other_0123abcd", long_base)
    # A stem the generator would have cut shorter for this worker id.
    assert not _is_generated_test_database_name(
        f"{'a' * 60}_master_0123abcd", long_base
    )
    # A different base entirely.
    assert not _is_generated_test_database_name(
        "geolens_test_master_0123abcd", long_base
    )


def test_quote_database_identifier_escapes_doublequotes():
    """Embedded double-quotes in DB names MUST be doubled per PG quoting rules.

    Belt-and-braces — the helper is fed only generated names today, but the
    helper itself is the trust boundary for SQL identifier injection.
    """
    assert _quote_database_identifier("plain") == '"plain"'
    assert _quote_database_identifier('foo"bar') == '"foo""bar"'
    # Multiple embedded quotes
    assert _quote_database_identifier('a"b"c') == '"a""b""c"'


def test_test_db_exists_after_session_fixture_yields():
    """The autouse session fixture MUST have created a reachable test DB.

    This is the headline regression for the 1363 InvalidCatalogNameError
    errors: if `_test_db_lifecycle` setup ran AND the worker_id naming +
    teardown ordering work, then a fresh sync connection to
    settings.test_database_url_sync must complete `SELECT 1` cleanly.
    """
    engine = sqlalchemy.create_engine(settings.test_database_url_sync)
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT 1")).scalar()
            assert result == 1, f"SELECT 1 returned {result!r}"
    finally:
        engine.dispose()


def test_settings_postgres_db_test_is_mutated():
    """During the fixture's yield, settings.postgres_db_test MUST embed a worker_id.

    Protects against future refactors that bypass the fixture's mutation step.
    The pattern `_(master|gw\\d+)_` matches both the solo and xdist forms;
    we don't assert the specific worker_id because that varies across runs.
    """
    db_name = settings.postgres_db_test
    assert re.search(r"_(master|gw\d+)_[0-9a-f]{8}$", db_name), (
        f"settings.postgres_db_test not mutated to per-worker form: {db_name!r}"
    )
