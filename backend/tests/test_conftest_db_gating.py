"""Only offline development may skip DB-backed tests when Postgres is unreachable.

`_test_db_lifecycle` must not call `pytest.skip()` from session-scoped autouse
setup: that skips every collected item, so `pytest -q tests/test_layering.py`
would exit 0 having executed nothing and the architecture gates could not fail.
"""

from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

import tests.conftest as conftest


def _run_gate(fixturenames: set[str]) -> None:
    """Invoke the body of the `_skip_if_db_unavailable` fixture directly."""
    request = SimpleNamespace(fixturenames=fixturenames)
    conftest._skip_if_db_unavailable.__wrapped__(request)


def test_pure_test_runs_when_db_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "_db_unavailable_reason", "connection refused")
    _run_gate({"tmp_path", "monkeypatch"})  # no pytest.Skipped raised


def test_db_test_skips_when_db_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "_db_unavailable_reason", "connection refused")
    with pytest.raises(pytest.skip.Exception, match="Postgres unreachable"):
        _run_gate({"client", "tmp_path"})


def test_db_test_runs_when_db_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "_db_unavailable_reason", None)
    _run_gate({"client"})


def test_transitive_db_fixtures_are_covered() -> None:
    """Every fixture that reaches Postgres during setup must be in the gate set."""
    assert "client" in conftest._DB_FIXTURE_NAMES
    assert "test_db_session" in conftest._DB_FIXTURE_NAMES


@pytest.mark.parametrize("required", [True, False], ids=["integration", "offline"])
def test_worker_cannot_create_database(monkeypatch, required):
    def refused(*args):
        raise OperationalError("CREATE DATABASE", {}, ConnectionRefusedError("refused"))

    monkeypatch.setattr(conftest, "_create_test_db_with_retry", refused)
    monkeypatch.setattr(conftest, "_db_unavailable_reason", None)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    if required:
        monkeypatch.setenv("GEOLENS_REQUIRE_TEST_DB", "1")
    else:
        monkeypatch.delenv("GEOLENS_REQUIRE_TEST_DB", raising=False)

    setup = conftest._test_db_lifecycle.__wrapped__()
    try:
        if required:
            with pytest.raises(OperationalError, match="refused"):
                next(setup)
        else:
            next(setup)
            _run_gate({"tmp_path"})
            with pytest.raises(pytest.skip.Exception, match="refused"):
                _run_gate({"client"})
    finally:
        setup.close()
