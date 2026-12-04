"""The capacity benchmark report names the connected database and never a DSN."""

from __future__ import annotations

import argparse
import importlib.util
import sys
import types

from tests.repo_paths import repo_root

# The report formatter needs no driver; the backend environment ships none.
for _name in ("psycopg2", "psycopg2.extras"):
    sys.modules.setdefault(_name, types.ModuleType(_name))

spec = importlib.util.spec_from_file_location(
    "benchmark_shard_capacity",
    repo_root(__file__) / "scripts" / "benchmark-shard-capacity.py",
)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

INFLECTION = {"ceiling_tables": 100, "signal": "none", "notes": "n/a"}


def _report(tmp_path, dsn, db_name="scratch") -> str:
    out = tmp_path / "report.md"
    args = argparse.Namespace(dsn=dsn, max_tables=50, step=50)
    bench._write_findings(str(out), [], INFLECTION, args, "now", db_name)
    return out.read_text()


def test_report_omits_the_password_of_a_uri_dsn(tmp_path):
    text = _report(tmp_path, "postgresql://bench:S3cretPW@db.example.com:5432/scratch")

    assert "S3cretPW" not in text
    assert "`scratch`" in text


def test_report_is_written_when_no_dsn_was_given(tmp_path):
    assert "`scratch`" in _report(tmp_path, None)
