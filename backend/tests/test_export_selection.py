"""Unit tests for the export selection, cap, artifact-choice and range-policy functions."""

from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app.processing.export import selection
from app.processing.export.artifact_cache import ExportArtifact, strong_etag
from app.processing.export.schemas import ExportFormat

_DATASET_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_KEY = "url/version"


def _artifact(*, digest: str = "abc", size: int = 1000, contested: bool = False):
    return ExportArtifact(
        key="k",
        digest=digest,
        size=size,
        built_at=0.0,
        filename="f.geojson",
        media_type="application/geo+json",
        contested=contested,
    )


def _dataset(**overrides):
    fields = {
        "feature_count": 10,
        "table_name": "t_points",
        "column_info": [{"name": "pop", "type": "integer"}],
        "geometry_type": "Point",
        "source_format": "geojson",
        "record": SimpleNamespace(record_type="vector_dataset"),
        "origin_ref": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


class _RecordingDb:
    """Captures the statement a count runs and answers it with ``count``."""

    def __init__(self, count: int = 0) -> None:
        self.count = count
        self.statements: list = []

    async def execute(self, statement, execution_options=None):
        self.statements.append(statement)
        return SimpleNamespace(scalar_one=lambda: self.count)


@pytest.mark.parametrize(
    ("xy", "format", "geometry_type", "columns", "expected"),
    [
        (True, ExportFormat.csv, "Point", [], True),
        (True, ExportFormat.csv, "multipoint", None, True),
        (False, ExportFormat.csv, "Point", [], False),
        (True, ExportFormat.geojson, "Point", [], False),
        (True, ExportFormat.csv, "Polygon", [], False),
        (True, ExportFormat.csv, None, [], False),
        (True, ExportFormat.csv, "Point", [{"name": "Longitude"}], False),
        (True, ExportFormat.csv, "Point", ["latitude", {"name": "pop"}], True),
    ],
)
def test_wants_xy(xy, format, geometry_type, columns, expected):
    """Coordinate columns only for CSV of a point layer that has neither column."""
    assert selection.wants_xy(xy, format, geometry_type, columns) is expected


@pytest.mark.parametrize(
    ("range_header", "if_range", "expected"),
    [
        ("bytes=0-99", None, (0, 99)),
        ("bytes=100-", None, (100, 999)),
        ("bytes=0-99", '"abc"', None),
        ("bytes=0-1,5-9", None, None),
        ("items=0-1", None, None),
        (None, None, None),
    ],
)
def test_bare_satisfiable_range(range_header, if_range, expected):
    """Only a single satisfiable Range with no If-Range resolves to a slice."""
    assert selection.bare_satisfiable_range(range_header, if_range, 1000) == expected


def test_built_etag_prefers_the_published_artifact():
    """The published artifact's validator wins, then the local digest, else none."""
    assert selection.built_etag(_artifact(digest="pub"), "local") == strong_etag("pub")
    assert selection.built_etag(None, "local") == strong_etag("local")
    assert selection.built_etag(None, None) is None


@pytest.mark.anyio
async def test_cached_range_allowed(monkeypatch):
    """A hit slices unless contested or the URL answered other bytes recently."""
    calls: list[str] = []
    answered_other = {"value": False}

    async def _other(dataset_id, key, digest):
        calls.append(digest)
        return answered_other["value"]

    monkeypatch.setattr(
        selection.artifact_cache, "url_answered_other_bytes_recently", _other
    )
    kwargs = {"dataset_id": _DATASET_ID, "selection": _KEY, "if_range": None}

    assert not await selection.cached_range_allowed(
        _artifact(contested=True), range_header="bytes=0-9", **kwargs
    )
    assert await selection.cached_range_allowed(
        _artifact(), range_header=None, **kwargs
    )
    assert calls == [], "no URL-history read without a bare satisfiable Range"

    assert await selection.cached_range_allowed(
        _artifact(), range_header="bytes=0-9", **kwargs
    )
    answered_other["value"] = True
    assert not await selection.cached_range_allowed(
        _artifact(), range_header="bytes=0-9", **kwargs
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("contested", "range_header", "follow_key", "held", "only_these", "other", "want"),
    [
        (True, "bytes=0-9", True, True, True, False, (False, False)),
        (False, None, True, True, True, False, (False, False)),
        (False, "bytes=10-19", True, True, True, False, (True, False)),
        (False, "bytes=10-19", False, True, True, False, (False, False)),
        (False, "bytes=10-19", True, False, True, False, (False, False)),
        (False, "bytes=10-19", True, True, False, False, (False, False)),
        (False, "bytes=0-9", False, True, True, False, (False, True)),
        (False, "bytes=0-9", False, True, True, True, (False, False)),
    ],
)
async def test_built_range_policy(
    monkeypatch, contested, range_header, follow_key, held, only_these, other, want
):
    """A fresh build slices only bytes the key pins, or byte 0 on a quiet URL."""

    async def _only_these(dataset_id, key, digest):
        return only_these

    async def _other(dataset_id, key, digest):
        return other

    monkeypatch.setattr(
        selection.artifact_cache, "url_held_only_these_bytes", _only_these
    )
    monkeypatch.setattr(
        selection.artifact_cache, "url_answered_other_bytes_recently", _other
    )
    stored = _artifact(digest="d1", contested=contested)
    got = await selection.built_range_policy(
        stored,
        dataset_id=_DATASET_ID,
        selection=_KEY,
        bytes_follow_key=follow_key,
        held_before_build={"d1"} if held else set(),
        range_header=range_header,
        if_range=None,
    )
    assert got == want


@pytest.mark.anyio
async def test_count_escapes_colons_and_binds_an_ordinary_bbox(monkeypatch):
    """The count splices the canonical filter with colons escaped and binds the envelope."""
    monkeypatch.setattr(selection, "_MAX_EXPORT_FEATURES", 7)
    db = _RecordingDb(count=3)
    got = await selection._count_selected_features(
        db,
        table_name="t_points",
        where="ts = '2024-01-01T00:00:00'",
        column_info=[{"name": "ts", "type": "text"}],
        bbox=[0.0, 1.0, 2.0, 3.0],
        has_geometry=True,
        schema="data",
    )
    assert got == 3
    pin, statement = db.statements
    assert pin.text == "SET LOCAL standard_conforming_strings = on"
    sql = statement.text
    # The server's render, never the caller's spelling.
    assert """WHERE (("ts" = '2024-01-01T00\\:00\\:00')) AND geom_4326 &&""" in sql
    assert "geom_4326 && ST_MakeEnvelope(:minx, :miny, :maxx, :maxy, 4326)" in sql
    assert sql.endswith("LIMIT :limit) sub")
    bound = {k: v.value for k, v in statement._bindparams.items()}
    assert bound == {"limit": 8, "minx": 0.0, "miny": 1.0, "maxx": 2.0, "maxy": 3.0}


@pytest.mark.anyio
async def test_count_ignores_bbox_without_geometry_and_rejects_a_bad_filter():
    """No geometry means no spatial clause; an unknown column is a ValueError."""
    db = _RecordingDb()
    await selection._count_selected_features(
        db,
        table_name="t_rows",
        where=None,
        column_info=None,
        bbox=[0.0, 0.0, 1.0, 1.0],
        has_geometry=False,
        schema="data",
    )
    (statement,) = db.statements
    assert "WHERE TRUE LIMIT" in statement.text

    with pytest.raises(ValueError):
        await selection._count_selected_features(
            _RecordingDb(),
            table_name="t_rows",
            where="nope > 1",
            column_info=[{"name": "pop", "type": "integer"}],
            bbox=None,
            has_geometry=False,
            schema="data",
        )


@pytest.mark.anyio
async def test_check_selection_enforces_the_cap(monkeypatch):
    """Over the cap: unfiltered is refused outright, filtered is refused on its count."""
    monkeypatch.setattr(selection, "_MAX_EXPORT_FEATURES", 5)
    counted: list[int] = []
    count_result = {"value": 5}

    async def _count(db, **kwargs):
        counted.append(1)
        return count_result["value"]

    monkeypatch.setattr(selection, "_count_selected_features", _count)

    async def _no_probe(*args, **kwargs):
        return None

    monkeypatch.setattr(selection, "reject_ill_typed_filter", _no_probe)
    common = {"format": ExportFormat.geojson, "schema": "data"}

    assert await selection.check_selection(
        None, _dataset(feature_count=5), bbox=None, where=None, **common
    ) == (None, None)
    assert counted == [], "a dataset at or under the cap is not counted"

    with pytest.raises(selection.SelectionTooLargeError, match="unfiltered-export"):
        await selection.check_selection(
            None, _dataset(feature_count=6), bbox=None, where=None, **common
        )
    assert counted == []

    plan, filter_columns = await selection.check_selection(
        _TableDb("pop"), _dataset(feature_count=6), bbox=None, where="pop > 1", **common
    )
    assert plan is None
    assert [c["name"] for c in filter_columns] == ["pop"]
    count_result["value"] = 6
    with pytest.raises(selection.SelectionTooLargeError, match="still selects more"):
        await selection.check_selection(
            None, _dataset(feature_count=6), bbox=[0, 0, 1, 1], where=None, **common
        )
    assert len(counted) == 2


@pytest.mark.anyio
async def test_check_selection_validates_the_filter_for_ogr_formats():
    """An ogr2ogr export's filter is checked against the table before HEAD answers."""
    with pytest.raises(ValueError):
        await selection.check_selection(
            _TableDb("pop"),
            _dataset(),
            format=ExportFormat.csv,
            bbox=None,
            where="missing = 1",
            schema="data",
        )


@pytest.mark.anyio
async def test_check_selection_maps_the_parquet_cap(monkeypatch):
    """The parquet planner's over-cap error surfaces as SelectionTooLargeError, untouched."""
    from app.processing.export import parquet

    async def _plan(db, table_name, **kwargs):
        raise parquet.ExportTooLargeError("too many rows")

    async def _never(*args, **kwargs):
        raise AssertionError("parquet owns its count")

    monkeypatch.setattr(parquet, "plan_parquet_export", _plan)
    monkeypatch.setattr(selection, "_count_selected_features", _never)
    with pytest.raises(selection.SelectionTooLargeError, match="^too many rows$"):
        await selection.check_selection(
            None,
            _dataset(feature_count=10**9),
            format=ExportFormat.parquet,
            bbox=None,
            where=None,
            schema="data",
        )


@pytest.mark.parametrize(
    ("where", "has_gid", "plan", "source_format", "expected"),
    [
        (None, True, True, "geojson", True),
        ("pop > 1", True, True, "geojson", False),
        (None, False, True, "geojson", False),
        (None, True, False, "geojson", False),
        (None, True, True, None, False),
    ],
)
def test_bytes_follow_key(where, has_gid, plan, source_format, expected):
    """Only an unfiltered parquet export of a GeoLens-owned table with gid is key-pinned."""
    dataset = SimpleNamespace(
        source_format=source_format,
        record=SimpleNamespace(record_type="vector_dataset"),
        origin_ref=None,
    )
    parquet_plan = SimpleNamespace(has_gid=has_gid) if plan else None
    assert (
        selection.bytes_follow_key(dataset, where=where, parquet_plan=parquet_plan)
        is expected
    )


_OGR_FORMATS = [f for f in ExportFormat if f != ExportFormat.parquet]


class _TableDb(_RecordingDb):
    """A table of ``schema`` with live ``columns``; keeps the other statements apart.

    Columns are integers unless ``types`` says otherwise.
    """

    def __init__(self, *columns: str, schema: str = "data", **types: str) -> None:
        super().__init__()
        self.columns = columns
        self.schema = schema
        self.types = types
        self.column_reads = 0

    async def execute(self, statement, execution_options=None):
        if "information_schema.columns" in str(statement):
            self.column_reads += 1
            found = statement.compile().params["schema"] == self.schema
            rows = [
                (name, self.types.get(name, "integer"), "", i, True)
                for i, name in enumerate(self.columns if found else (), 1)
            ]
            return SimpleNamespace(all=lambda: rows)
        return await super().execute(statement)

    async def rollback(self) -> None:
        pass

    async def commit(self) -> None:
        pass


async def _refusal(awaitable) -> str | None:
    """The message of the ValueError ``awaitable`` raises, or None."""
    try:
        await awaitable
    except ValueError as exc:
        return str(exc)
    return None


# (name the stored metadata has, the table's live columns, filter on the name).
# PostgreSQL would read the last four as a system column or a whole row.
_MISSING_NAMES = [
    pytest.param("gone", ["pop"], "gone = 1", id="dropped"),
    pytest.param("Pop", ["pop"], '"Pop" = 1', id="stored-in-other-case"),
    pytest.param("pop", ["Pop"], "pop = 1", id="live-in-other-case"),
    pytest.param("ctid", ["pop"], "ctid IS NOT NULL", id="ctid"),
    pytest.param("xmin", ["pop"], "pop = 1 OR xmin IS NOT NULL", id="xmin"),
    pytest.param("t_points", ["pop"], "t_points IS NOT NULL", id="table-name"),
    pytest.param("t", ["pop"], "t IS NOT NULL", id="query-alias"),
]


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
@pytest.mark.parametrize(("stored", "live", "where"), _MISSING_NAMES)
async def test_check_selection_refuses_a_name_the_table_lacks(
    format, stored, live, where
):
    """Stored metadata naming it doesn't help, and no SQL carries the filter."""
    db = _TableDb(*live)
    dataset = _dataset(
        feature_count=None,
        column_info=[{"name": "pop"}, {"name": stored}],
    )
    refusal = await _refusal(
        selection.check_selection(
            db, dataset, format=format, bbox=None, where=where, schema="data"
        )
    )
    assert refusal == f"Unknown column: {stored}"
    assert db.statements == []


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
@pytest.mark.parametrize("name", ["gid", "geom", "geom_4326"])
async def test_check_selection_refuses_an_internal_column(format, name):
    """The table has it and the stored metadata names it, but no filter may."""
    db = _TableDb("gid", "pop", "geom", "geom_4326")
    refusal = await _refusal(
        selection.check_selection(
            db,
            _dataset(feature_count=None, column_info=[{"name": name}]),
            format=format,
            bbox=None,
            where=f"{name} IS NOT NULL",
            schema="data",
        )
    )
    assert refusal == f"Unknown column: {name}"
    assert db.statements == []


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
@pytest.mark.parametrize("stored", [None, [], [{"name": "gone"}]])
async def test_check_selection_accepts_a_name_only_the_table_has(format, stored):
    """The plan and the bounded count both run the filter; the metadata has no say."""
    db = _TableDb("pop")
    dataset = _dataset(feature_count=None, column_info=stored)
    refusal = await _refusal(
        selection.check_selection(
            db, dataset, format=format, bbox=None, where="pop > 1", schema="data"
        )
    )
    assert refusal is None
    filtered = [s.text for s in db.statements if '("pop" > 1)' in s.text]
    assert [sql.split()[0] for sql in filtered] == ["EXPLAIN", "SELECT"]
    assert db.column_reads == 1


@pytest.mark.anyio
async def test_check_selection_reads_the_columns_of_the_requests_schema():
    refusal = await _refusal(
        selection.check_selection(
            _TableDb("pop", schema="tenant_a"),
            _dataset(),
            format=ExportFormat.geojson,
            bbox=None,
            where="pop > 1",
            schema="tenant_a",
        )
    )
    assert refusal is None


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["pop", "ctid"])
async def test_check_selection_refuses_a_filter_on_a_table_with_no_columns(name):
    """The stored metadata doesn't stand in for an empty live list."""
    db = _TableDb()
    refusal = await _refusal(
        selection.check_selection(
            db,
            _dataset(feature_count=None, column_info=[{"name": name}]),
            format=ExportFormat.geojson,
            bbox=None,
            where=f"{name} IS NOT NULL",
            schema="data",
        )
    )
    assert refusal == "Cannot filter: no column info available"
    assert db.statements == []


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
@pytest.mark.parametrize("bbox", [None, [0.0, 0.0, 1.0, 1.0]])
async def test_only_a_csv_reads_the_columns_without_a_filter(format, bbox):
    db = _TableDb("pop")
    _plan, live_columns = await selection.check_selection(
        db,
        _dataset(feature_count=None, column_info=[{"name": "gone"}]),
        format=format,
        bbox=bbox,
        where=None,
        schema="data",
    )
    names = live_columns and [c["name"] for c in live_columns]
    assert names == (["pop"] if format == ExportFormat.csv else None)
    assert db.column_reads == (format == ExportFormat.csv)


class _Processes(list):
    """The arguments of every ogr2ogr started; each writes ``output`` to its file."""

    output = ""


@pytest.fixture
def processes(monkeypatch, tmp_path):
    from app.processing.export import ogr, service

    started = _Processes()

    async def _spawn(*args, **kwargs):
        started.append(args)
        _ogr2ogr, _f, _driver, output_path, *_ = args
        with open(output_path, "w") as out:
            out.write(started.output)
        return SimpleNamespace(returncode=0)

    async def _communicate(*args, **kwargs):
        return b"", b""

    monkeypatch.setattr(ogr.asyncio, "create_subprocess_exec", _spawn)
    monkeypatch.setattr(ogr, "_communicate_with_timeout", _communicate)
    monkeypatch.setattr(service, "normalize_kmz_archive", lambda path: None)
    monkeypatch.setattr(service.settings, "upload_staging_dir", str(tmp_path))
    return started


def _convert(db, format, *, where, **fields):
    source = selection.ExportSource(
        title="Points",
        table_name="t_points",
        has_geometry=True,
        spatial_extent=None,
        **fields,
    )
    return selection.convert(
        db,
        source,
        format,
        schema="data",
        target_crs=None,
        bbox=None,
        where=where,
        parquet_plan=None,
        ordered=False,
        xy=False,
        deadline=time.monotonic() + 300,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
@pytest.mark.parametrize(("stored", "live", "where"), _MISSING_NAMES)
async def test_the_conversion_refuses_a_name_the_table_lacks(
    processes, format, stored, live, where
):
    """Neither the KML repair check nor ogr2ogr runs the filter."""
    db = _TableDb(*live)
    refusal = await _refusal(
        _convert(
            db,
            format,
            where=where,
            column_info=[{"name": name} for name in live],
        )
    )
    assert refusal == f"Unknown column: {stored}"
    assert processes == []
    assert db.statements == []


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
async def test_the_conversion_runs_a_filter_on_the_tables_columns(processes, format):
    db = _TableDb("pop")
    refusal = await _refusal(
        _convert(
            db,
            format,
            where="pop > 1",
            column_info=[{"name": "pop"}],
        )
    )
    assert refusal is None
    (argv,) = processes
    assert argv[argv.index("-where") + 1] == '("pop" > 1)'
    checks = [s.text for s in db.statements if '("pop" > 1)' in s.text]
    assert len(checks) == (format in (ExportFormat.kml, ExportFormat.kmz))


@pytest.fixture
def route_status(monkeypatch, processes):
    """The status of an export, with access, artifact storage and audit stubbed.

    Each cache lookup is added to ``lookups`` as the key and the column reads
    made before it; ``hit`` makes it find an artifact.
    """
    # Importing the router before the app closes an import cycle.
    import app.api.main  # noqa: F401
    from app.modules.catalog import authorization
    from app.processing.export import router

    def _answer(value):
        async def _stub(*args, **kwargs):
            return value

        return _stub

    monkeypatch.setattr(
        authorization, "check_dataset_access_or_anonymous", _answer(set())
    )
    monkeypatch.setattr(authorization, "can_export_dataset", _answer(True))
    monkeypatch.setattr(
        router, "_answer_from_artifact", _answer((Response(status_code=200), False))
    )
    monkeypatch.setattr(router, "_vet_after_build", _answer(None))
    monkeypatch.setattr(router, "_publish_conversion", _answer((None, None)))
    monkeypatch.setattr(router, "_emit_export_audit", _answer(None))

    # The fake sessions have no roles to switch between, so ``as_reader`` is the
    # answer the check gives, and ``switches`` the one each block was given.
    @asynccontextmanager
    async def _export_reader(
        db, table_name, *, schema, as_reader=None, temporary_views=False
    ):
        _status.switches.append(as_reader)
        _status.temporary_views |= temporary_views
        yield _status.as_reader if as_reader is None else as_reader

    for module in (router, selection):
        monkeypatch.setattr(module, "export_reader", _export_reader)

    async def _status(
        db, dataset, *, format, where, xy=False, method="GET", hit=False
    ) -> int:
        async def _lookup(dataset_id, key, **kwargs):
            _status.lookups.append((key, db.column_reads))
            return _artifact() if hit else None

        monkeypatch.setattr(router.artifact_cache, "lookup", _lookup)
        port = SimpleNamespace(get_dataset=_answer(dataset))
        monkeypatch.setattr(router, "get_processing_port", lambda: port)
        request = Request(
            {
                "type": "http",
                "method": method,
                "headers": [],
                "app": SimpleNamespace(version="1"),
            }
        )
        try:
            response = await router.export_dataset_endpoint(
                _DATASET_ID,
                request,
                format=format,
                target_crs=None,
                bbox=None,
                where=where,
                xy=xy,
                user=None,
                db=db,
            )
        except HTTPException as exc:
            return exc.status_code
        return response.status_code

    _status.lookups = []
    _status.as_reader = False
    _status.switches = []
    _status.temporary_views = False
    return _status


def _route_dataset(*stored: str, **types: str):
    """A dataset whose stored metadata names ``stored``, integers unless in ``types``."""
    return _dataset(
        column_info=[
            {"name": name, "type": types.get(name, "integer")} for name in stored
        ],
        tile_cache_version=1,
        record=SimpleNamespace(
            title="Points", record_type="vector_dataset", spatial_extent=None
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("format", "xy"), [(ExportFormat.geojson, False), (ExportFormat.csv, True)]
)
async def test_a_denied_caller_is_refused_before_the_filter_is_checked(
    route_status, monkeypatch, format, xy
):
    from app.modules.catalog import authorization

    async def _denied(*args, **kwargs):
        raise HTTPException(status_code=404)

    monkeypatch.setattr(authorization, "check_dataset_access_or_anonymous", _denied)
    db = _TableDb("pop")
    status = await route_status(
        db, _route_dataset("gone"), format=format, where="gone = 1", xy=xy
    )
    assert status == 404
    assert db.column_reads == 0


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(
    ("format", "xy", "repaired"),
    [
        *((format, False, False) for format in ExportFormat),
        (ExportFormat.csv, True, False),
        (ExportFormat.kml, False, True),
        (ExportFormat.kmz, False, True),
    ],
)
async def test_a_request_renders_its_filter_once(
    route_status, processes, monkeypatch, tmp_path, format, xy, repaired, method
):
    """The count, the checks and every ogr2ogr run share one render and its self-check."""
    from app.processing.export import ogr, parquet, where_validator

    async def _communicate(proc, *args, **kwargs):
        if format == ExportFormat.fgb and "SPATIAL_INDEX=NO" not in processes[-1]:
            proc.returncode = 1
            return b"", ogr._FGB_NULL_GEOMETRY_REFUSAL.encode()
        return b"", b""

    async def _fid_column(*args, **kwargs):
        return "gid"

    async def _column_types(*args, **kwargs):
        return {}

    async def _export_parquet(*args, **kwargs):
        path = tmp_path / "export.parquet"
        path.write_text("")
        return str(path), "Points.parquet", "application/vnd.apache.parquet"

    monkeypatch.setattr(ogr, "_communicate_with_timeout", _communicate)
    monkeypatch.setattr(selection, "_gdal_fid_column", _fid_column)
    monkeypatch.setattr(parquet, "relation_column_types", _column_types)
    monkeypatch.setattr(parquet, "export_parquet", _export_parquet)

    real, renders = where_validator.render_filter, []

    def _render(where, columns=None):
        renders.append((where, columns))
        return real(where, columns)

    monkeypatch.setattr(where_validator, "render_filter", _render)
    where_validator._check_render.cache_clear()

    db = _TableDb("pop")
    # The KML check reads this as "a row needs repair", the cap as no rows.
    db.count = repaired
    dataset = _route_dataset("pop")
    dataset.feature_count = None
    status = await route_status(
        db, dataset, format=format, where="pop>1", xy=xy, method=method
    )
    assert status == 200
    runs = {ExportFormat.parquet: 0, ExportFormat.fgb: 2}.get(format, 1)
    assert len(processes) == (runs if method == "GET" else 0)
    assert renders == [("pop>1", ["pop"]), ('("pop" > 1)', None)]


@pytest.mark.anyio
@pytest.mark.parametrize("as_reader", [True, False])
@pytest.mark.parametrize(
    ("format", "repaired"),
    [
        *((format, False) for format in ExportFormat),
        (ExportFormat.kml, True),
        (ExportFormat.kmz, True),
    ],
)
async def test_one_answer_decides_the_role_of_every_read(
    route_status, processes, monkeypatch, tmp_path, format, repaired, as_reader
):
    """The reader is checked once. ogr2ogr sets it and the timeout in one transaction."""
    from app.processing.export import ogr, parquet

    async def _communicate(proc, *args, **kwargs):
        if format == ExportFormat.fgb and "SPATIAL_INDEX=NO" not in processes[-1]:
            proc.returncode = 1
            return b"", ogr._FGB_NULL_GEOMETRY_REFUSAL.encode()
        return b"", b""

    async def _fid_column(*args, **kwargs):
        return "gid"

    async def _export_parquet(*args, as_reader=None, **kwargs):
        route_status.switches.append(as_reader)
        path = tmp_path / "export.parquet"
        path.write_text("")
        return str(path), "Points.parquet", "application/vnd.apache.parquet"

    async def _plan(*args, **kwargs):
        return parquet.ParquetExportPlan([], "TRUE", {})

    monkeypatch.setattr(ogr, "_communicate_with_timeout", _communicate)
    monkeypatch.setattr(selection, "_gdal_fid_column", _fid_column)
    monkeypatch.setattr(parquet, "export_parquet", _export_parquet)
    monkeypatch.setattr(parquet, "plan_parquet_export", _plan)
    route_status.as_reader = as_reader
    db = _TableDb("pop")
    db.count = repaired
    assert (
        await route_status(db, _route_dataset("pop"), format=format, where=None) == 200
    )

    runs = {ExportFormat.parquet: 0, ExportFormat.fgb: 2}.get(format, 1)
    assert len(processes) == runs
    for argv in processes:
        preludes = [a for a in argv if a.startswith("PRELUDE_STATEMENTS=")]
        assert len(preludes) == 1
        statements = preludes[0].removeprefix("PRELUDE_STATEMENTS=").split("; ")
        assert statements[0] == "BEGIN"
        assert statements[1].startswith("SET LOCAL statement_timeout = ")
        assert statements.count("BEGIN") == 1
        role = [i for i, s in enumerate(statements) if s.startswith("SET LOCAL ROLE")]
        assert [statements[i] for i in role] == (
            ["SET LOCAL ROLE geolens_reader"] if as_reader else []
        )
        assert ("SET LOCAL row_security = off" in statements) is as_reader
        views = [i for i, s in enumerate(statements) if "CREATE TEMP VIEW" in s]
        assert bool(views) is repaired
        assert not role or not views or role[0] < views[0]
        assert argv.count("CLOSING_STATEMENTS=ROLLBACK") == 1
    kml = format in (ExportFormat.kml, ExportFormat.kmz)
    # Asked with the other checks, before it is known whether a row needs repair.
    assert route_status.temporary_views is kml
    second_read = kml or format == ExportFormat.parquet
    assert route_status.switches == [None] + [as_reader] * second_read


class _UntouchedDb:
    def __getattr__(self, name):
        raise AssertionError(f"the session was used: {name}")


@pytest.mark.anyio
@pytest.mark.parametrize("as_reader", [None, True])
async def test_a_tenant_export_never_tries_the_shared_reader(monkeypatch, as_reader):
    """Tenants have reader roles of their own, which the shared one can't stand in for."""
    from app.processing.export.reader import export_reader

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    async with export_reader(
        _UntouchedDb(), "t_points", schema="tenant_a", as_reader=as_reader
    ) as switched:
        assert switched is False


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
@pytest.mark.parametrize("column", ["pop", "Pop"])
async def test_the_route_filters_by_the_tables_columns_up_to_the_conversion(
    route_status, processes, format, column
):
    dataset = _route_dataset("gone")
    db = _TableDb(column)
    where = f'"{column}" > 1'
    assert await route_status(db, dataset, format=format, where="gone = 1") == 400
    assert processes == []
    assert await route_status(db, dataset, format=format, where=where) == 200
    (argv,) = processes
    assert argv[argv.index("-where") + 1] == f"({where})"


def _xy_key(dataset, where: str | None, *, xy: bool, xy_requested: bool = True) -> str:
    """The cache key of a CSV whose coordinate columns are added or not."""
    return selection.artifact_selection(
        dataset,
        dataset_id=_DATASET_ID,
        format=ExportFormat.csv,
        target_crs=None,
        bbox=None,
        where=where,
        exporter_version="1",
        xy=xy,
        xy_requested=xy_requested,
    ).key


@pytest.mark.anyio
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("xy", [False, True])
@pytest.mark.parametrize("name", ["longitude", "latitude", "Longitude", "LATITUDE"])
async def test_a_csv_keeps_a_coordinate_column_the_metadata_missed(
    route_status, processes, name, xy, filtered
):
    """Neither column is generated, the key says so, and the value is unchanged."""
    where = f'"{name}" < 0' if filtered else None
    stale, right = _route_dataset("pop"), _route_dataset("pop", name)
    processes.output = f"pop,{name}\n5,-122.4\n"
    for dataset in (stale, right):
        for method in ("GET", "HEAD"):
            db = _TableDb("pop", name)
            status = await route_status(
                db,
                dataset,
                format=ExportFormat.csv,
                where=where,
                xy=xy,
                method=method,
            )
            assert status == 200
    for argv in processes:
        assert "-sql" not in argv
        assert "data.t_points" in argv
        assert ("-where" in argv) is filtered
        if filtered:
            assert argv[argv.index("-where") + 1] == f"({where})"
        with open(argv[3]) as out:
            assert out.read() == processes.output
    assert len(processes) == 2
    keys = {key for key, _reads in route_status.lookups}
    assert keys == {_xy_key(stale, where, xy=False, xy_requested=xy)}
    assert keys != {_xy_key(stale, where, xy=True)}


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("where", [None, "pop > 1"])
@pytest.mark.parametrize("xy", [False, True])
@pytest.mark.parametrize("name", ["longitude", "Latitude"])
async def test_a_csv_adds_coordinates_the_table_no_longer_has(
    route_status, processes, name, xy, where, method
):
    """Only when asked to, as for a table that never had the column."""
    dataset = _route_dataset("pop", name)
    status = await route_status(
        _TableDb("pop"),
        dataset,
        format=ExportFormat.csv,
        where=where,
        xy=xy,
        method=method,
    )
    assert status == 200
    assert [key for key, _reads in route_status.lookups] == [
        _xy_key(dataset, where, xy=xy, xy_requested=xy)
    ]
    assert len(processes) == (method == "GET")
    for argv in processes:
        assert any(" AS longitude, " in arg for arg in argv) is xy


@pytest.mark.anyio
async def test_the_coordinate_decision_reads_the_requests_schema():
    with_xy, live_columns = await selection.decide_xy(
        _TableDb("longitude", schema="tenant_a"),
        _dataset(),
        xy=True,
        format=ExportFormat.csv,
        schema="tenant_a",
    )
    assert with_xy is False
    assert [c["name"] for c in live_columns] == ["longitude"]


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("hit", [False, True])
@pytest.mark.parametrize("where", [None, "pop > 1"])
@pytest.mark.parametrize(
    ("format", "xy", "geometry_type", "before_lookup"),
    [
        (ExportFormat.csv, True, "Point", 1),
        (ExportFormat.csv, False, "Point", 0),
        (ExportFormat.csv, True, "Polygon", 0),
        (ExportFormat.csv, True, None, 0),
        (ExportFormat.geojson, True, "Point", 0),
    ],
)
async def test_the_route_reads_the_columns_at_most_once(
    route_status, format, where, xy, geometry_type, before_lookup, hit, method
):
    """Before the cache lookup only for a CSV of points asking for coordinates."""
    db = _TableDb("pop")
    dataset = _route_dataset("pop")
    dataset.geometry_type = geometry_type
    status = await route_status(
        db, dataset, format=format, where=where, xy=xy, method=method, hit=hit
    )
    assert status == 200
    assert [reads for _key, reads in route_status.lookups] == [before_lookup]
    built = where is not None or format == ExportFormat.csv
    assert db.column_reads == (before_lookup if hit else built)


@pytest.mark.anyio
@pytest.mark.parametrize("xy", [False, True])
@pytest.mark.parametrize("where", [None, "code < 0"])
async def test_a_csv_takes_its_numeric_columns_from_the_table(
    route_status, processes, where, xy
):
    """A signed number is left unescaped only in a column whose type is numeric."""
    processes.output = "pop,code,depth,note\n-5,-7,-2.5,=1+1\n"
    status = await route_status(
        _TableDb("pop", "code", "depth", "note", pop="text", note="text"),
        _route_dataset("pop", "code", "gone", code="text"),
        format=ExportFormat.csv,
        where=where,
        xy=xy,
    )
    assert status == 200
    (argv,) = processes
    with open(argv[3]) as out:
        assert out.read() == "pop,code,depth,note\n\t-5,-7,-2.5,\t=1+1\n"


@pytest.mark.anyio
async def test_a_csv_of_a_table_with_no_columns_ignores_the_stored_ones(
    route_status, processes
):
    """An empty live list is the answer, not a reason to read again or fall back."""
    db = _TableDb()
    dataset = _route_dataset("longitude")
    status = await route_status(
        db, dataset, format=ExportFormat.csv, where=None, xy=True
    )
    assert status == 200
    assert route_status.lookups == [(_xy_key(dataset, None, xy=True), 1)]
    assert db.column_reads == 1


@pytest.mark.anyio
async def test_a_csv_of_a_table_with_no_columns_has_no_numeric_ones(
    route_status, processes
):
    processes.output = "pop\n-5\n"
    status = await route_status(
        _TableDb(), _route_dataset("pop"), format=ExportFormat.csv, where=None
    )
    assert status == 200
    (argv,) = processes
    with open(argv[3]) as out:
        assert out.read() == "pop\n\t-5\n"
