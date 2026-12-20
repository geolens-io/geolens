"""Unit tests for the export selection, cap, artifact-choice and range-policy functions."""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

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

    async def execute(self, statement):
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
    """A table of ``schema`` with live ``columns``; keeps the other statements apart."""

    def __init__(self, *columns: str, schema: str = "data") -> None:
        super().__init__()
        self.columns = columns
        self.schema = schema
        self.column_reads = 0

    async def execute(self, statement):
        if "information_schema.columns" in str(statement):
            self.column_reads += 1
            found = statement.compile().params["schema"] == self.schema
            rows = [
                (name, "integer", "int4", i, True)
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
@pytest.mark.parametrize("bbox", [None, [0.0, 0.0, 1.0, 1.0]])
async def test_an_unfiltered_selection_reads_no_columns(bbox):
    db = _TableDb("pop")
    await selection.check_selection(
        db,
        _dataset(feature_count=None),
        format=ExportFormat.geojson,
        bbox=bbox,
        where=None,
        schema="data",
    )
    assert db.column_reads == 0


@pytest.fixture
def processes(monkeypatch, tmp_path):
    """The arguments of every ogr2ogr started; each only creates its output file."""
    from app.processing.export import ogr, service

    started: list[tuple[str, ...]] = []

    async def _spawn(*args, **kwargs):
        started.append(args)
        _ogr2ogr, _f, _driver, output_path, *_ = args
        with open(output_path, "w"):
            pass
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
async def test_the_conversion_does_not_check_a_filter_against_stored_metadata(
    processes, format
):
    db = _TableDb("pop")
    refusal = await _refusal(
        _convert(db, format, where="gone = 1", column_info=[{"name": "gone"}])
    )
    assert refusal is not None
    assert processes == []
    assert db.statements == []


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
            column_info=[{"name": stored}],
            filter_columns=[{"name": name} for name in live],
        )
    )
    assert refusal == f"Unknown column: {stored}"
    assert processes == []
    assert db.statements == []


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
async def test_the_conversion_accepts_a_name_only_the_table_has(processes, format):
    db = _TableDb("pop")
    refusal = await _refusal(
        _convert(
            db,
            format,
            where="pop > 1",
            column_info=None,
            filter_columns=[{"name": "pop"}],
        )
    )
    assert refusal is None
    (argv,) = processes
    assert argv[argv.index("-where") + 1] == '("pop" > 1)'
    checks = [s.text for s in db.statements if '("pop" > 1)' in s.text]
    assert len(checks) == (format in (ExportFormat.kml, ExportFormat.kmz))


@pytest.mark.anyio
async def test_a_filtered_csv_takes_its_numeric_columns_from_stored_metadata(
    processes, monkeypatch
):
    """A signed number keeps its sign unescaped only where the metadata says numeric."""
    from app.processing.export import ogr

    async def _write_rows(*args, **kwargs):
        with open(args[3], "w") as out:
            out.write("pop,code\n-5,-7\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ogr.asyncio, "create_subprocess_exec", _write_rows)
    path, *_ = await _convert(
        _TableDb(),
        ExportFormat.csv,
        where="pop < 0",
        column_info=[
            {"name": "pop", "type": "integer"},
            {"name": "code", "type": "text"},
        ],
        filter_columns=[
            {"name": "pop", "type": "text"},
            {"name": "code", "type": "integer"},
        ],
    )
    with open(path) as out:
        assert out.read() == "pop,code\n-5,\t-7\n"


@pytest.fixture
def route_status(monkeypatch, processes):
    """The status of a GET export, with access, artifact storage and audit stubbed."""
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
    monkeypatch.setattr(router.artifact_cache, "lookup", _answer(None))
    monkeypatch.setattr(router, "_vet_after_build", _answer(None))
    monkeypatch.setattr(router, "_publish_conversion", _answer((None, None)))
    monkeypatch.setattr(router, "_emit_export_audit", _answer(None))

    async def _get(db, dataset, *, format, where) -> int:
        port = SimpleNamespace(get_dataset=_answer(dataset))
        monkeypatch.setattr(router, "get_processing_port", lambda: port)
        request = Request(
            {
                "type": "http",
                "method": "GET",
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
                xy=False,
                user=None,
                db=db,
            )
        except HTTPException as exc:
            return exc.status_code
        return response.status_code

    return _get


def _route_dataset():
    return _dataset(
        column_info=[{"name": "gone"}],
        tile_cache_version=1,
        record=SimpleNamespace(
            title="Points", record_type="vector_dataset", spatial_extent=None
        ),
    )


@pytest.mark.anyio
async def test_a_denied_caller_is_refused_before_the_filter_is_checked(
    route_status, monkeypatch
):
    from app.modules.catalog import authorization

    async def _denied(*args, **kwargs):
        raise HTTPException(status_code=404)

    monkeypatch.setattr(authorization, "check_dataset_access_or_anonymous", _denied)
    db = _TableDb("pop")
    status = await route_status(
        db, _route_dataset(), format=ExportFormat.geojson, where="gone = 1"
    )
    assert status == 404
    assert db.column_reads == 0


@pytest.mark.anyio
@pytest.mark.parametrize("format", _OGR_FORMATS)
@pytest.mark.parametrize("column", ["pop", "Pop"])
async def test_the_route_filters_by_the_tables_columns_up_to_the_conversion(
    route_status, processes, format, column
):
    dataset = _route_dataset()
    db = _TableDb(column)
    where = f'"{column}" > 1'
    assert await route_status(db, dataset, format=format, where="gone = 1") == 400
    assert processes == []
    assert await route_status(db, dataset, format=format, where=where) == 200
    (argv,) = processes
    assert argv[argv.index("-where") + 1] == f"({where})"
