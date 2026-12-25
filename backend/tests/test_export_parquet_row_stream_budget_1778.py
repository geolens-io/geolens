"""GeoParquet's row stream has a wall clock too.

Every ogr2ogr export format is bounded by what is left of the edge
proxy's read-timeout window (``export_subprocess_timeout_seconds`` in
``export/ogr.py``): a kill-on-timeout for the subprocess plus a matching libpq
``statement_timeout`` on its own connection. GeoParquet (``export/parquet.py``)
has no subprocess — it streams SELECT rows straight into the file writer — so
it needs its own bound: an unindexed table or a wide selection could otherwise
stream well past the edge's window with nothing to stop it, holding the request
open (and its pooled connection with it) long after nginx had already answered
the client with a 504.

The bound reuses ``export_subprocess_timeout_seconds`` rather than deriving a
second bound, and wraps the row stream and its encoding in ``asyncio.wait_for``
on that budget, raising the SAME ``ExportError`` the ogr2ogr timeout raises — so
the router's ``except ExportError`` handling (one 500, not a hang past the
proxy's own timeout) is identical for every export format.

Mirrors ``test_export_request_budget.py::TestExportSubprocessBudget::
test_the_deadline_terminates_the_child``, the equivalent test for the ogr2ogr
formats, but with a fake row source instead of a real subprocess — there is no
child process here to reap.
"""

import asyncio
from contextlib import asynccontextmanager
import os
import shutil
import time

import pytest

from app.processing.export import parquet as export_parquet_module
from app.processing.export import selection
from app.processing.export.ogr import ExportError
from app.processing.export.parquet import ParquetExportPlan, export_parquet
from app.processing.export.schemas import ExportFormat


class _Db:
    """Answers the lock and column-type reads; rows come from the patched stream."""

    async def execute(self, statement):
        return self

    @asynccontextmanager
    async def begin_nested(self):
        yield

    def all(self) -> list:
        return []


class _Savepoint:
    """A savepoint that can't be rolled back, because of ``error``."""

    is_active = True

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def __await__(self):
        yield from ()
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        pass

    async def rollback(self) -> None:
        raise self.error


class _FailingRollbackDb(_Db):
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def begin_nested(self):
        return _Savepoint(self.error)


def _plan() -> ParquetExportPlan:
    return ParquetExportPlan(attr_names=["name"], where_sql="TRUE", params={})


class TestParquetRowStreamBudget:
    @pytest.mark.anyio
    async def test_a_slow_row_source_past_the_deadline_raises_export_error(
        self, monkeypatch, tmp_path
    ):
        """A row source that outlives its budget stops the same way the
        ogr2ogr formats do: ``ExportError``, not a hang past the edge proxy's
        own read timeout. The scratch directory the writer opened is removed."""
        monkeypatch.setattr(
            export_parquet_module,
            "export_subprocess_timeout_seconds",
            lambda deadline: 0.05,
        )
        monkeypatch.setattr(
            export_parquet_module.settings, "upload_staging_dir", str(tmp_path)
        )

        async def _slow_stream_batches(db, sql, params, attr_names, geom_idx):
            # test-wait: stands in for a row source that never finishes; the budget cuts it
            await asyncio.sleep(30)
            raise AssertionError(
                "the row source ran to completion instead of being bounded"
            )
            yield  # pragma: no cover - makes this an async generator

        monkeypatch.setattr(
            export_parquet_module, "_stream_batches", _slow_stream_batches
        )

        with pytest.raises(ExportError) as exc:
            await export_parquet(
                db=_Db(),
                table_name="roads",
                dataset_name="Roads",
                schema="data",
                plan=_plan(),
            )

        assert "timed out" in str(exc.value)
        assert os.listdir(tmp_path / "exports") == []

    @pytest.mark.anyio
    async def test_a_fast_row_source_is_unaffected(self, monkeypatch, tmp_path):
        """Counterfactual: a row source that finishes inside the budget must
        not be treated as timed out, and still produces a real file."""
        monkeypatch.setattr(
            export_parquet_module,
            "export_subprocess_timeout_seconds",
            lambda deadline: 30,
        )
        monkeypatch.setattr(
            export_parquet_module.settings, "upload_staging_dir", str(tmp_path)
        )

        async def _fast_stream_batches(db, sql, params, attr_names, geom_idx):
            yield [b"\x01\x02"], {"name": ["a"]}

        monkeypatch.setattr(
            export_parquet_module, "_stream_batches", _fast_stream_batches
        )

        file_path, filename, media_type = await export_parquet(
            db=_Db(),
            table_name="roads",
            dataset_name="Roads",
            schema="data",
            plan=_plan(),
        )
        try:
            assert os.path.exists(file_path)
            assert filename.endswith(".parquet")
        finally:
            shutil.rmtree(os.path.dirname(file_path), ignore_errors=True)

    @pytest.mark.anyio
    async def test_no_deadline_reuses_the_ogr2ogr_helper_not_a_second_one(
        self, monkeypatch, tmp_path
    ):
        """The budget must come from ``export_subprocess_timeout_seconds``
        (the ogr2ogr formats' helper) rather than a parquet-specific reimplementation —
        a second bound could drift from the edge window the first one tracks."""
        calls: list[float | None] = []
        real = export_parquet_module.export_subprocess_timeout_seconds

        def _spy(deadline):
            calls.append(deadline)
            return real(deadline)

        monkeypatch.setattr(
            export_parquet_module, "export_subprocess_timeout_seconds", _spy
        )
        monkeypatch.setattr(
            export_parquet_module.settings, "upload_staging_dir", str(tmp_path)
        )

        async def _fast_stream_batches(db, sql, params, attr_names, geom_idx):
            yield [b"\x01"], {"name": ["a"]}

        monkeypatch.setattr(
            export_parquet_module, "_stream_batches", _fast_stream_batches
        )

        file_path, _filename, _media_type = await export_parquet(
            db=_Db(),
            table_name="roads",
            dataset_name="Roads",
            schema="data",
            plan=_plan(),
            deadline=None,
        )
        try:
            assert calls == [None]
        finally:
            shutil.rmtree(os.path.dirname(file_path), ignore_errors=True)

    @pytest.mark.anyio
    @pytest.mark.parametrize("error", [ConnectionResetError, asyncio.CancelledError])
    async def test_a_failed_switch_back_to_the_login_removes_the_written_file(
        self, monkeypatch, tmp_path, error
    ):
        """The path never reached the caller, so nothing else would remove it."""
        monkeypatch.setattr(
            export_parquet_module.settings, "upload_staging_dir", str(tmp_path)
        )

        async def _fast_stream_batches(db, sql, params, attr_names, geom_idx):
            yield [b"\x01"], {"name": ["a"]}

        monkeypatch.setattr(
            export_parquet_module, "_stream_batches", _fast_stream_batches
        )
        source = selection.ExportSource(
            title="Roads",
            table_name="roads",
            column_info=None,
            has_geometry=True,
            spatial_extent=None,
        )

        with pytest.raises(error):
            await selection.convert(
                _FailingRollbackDb(error()),
                source,
                ExportFormat.parquet,
                schema="data",
                target_crs=None,
                bbox=None,
                where=None,
                parquet_plan=_plan(),
                ordered=False,
                xy=False,
                deadline=time.monotonic() + 300,
                as_reader=True,
            )

        assert os.listdir(tmp_path / "exports") == []
