"""A source column named gid keeps its values, as the row key or as src_gid."""

import json
import shutil
import uuid

import pytest
from sqlalchemy import text

from app.processing.ingest import ogr
from app.processing.ingest.metadata import rename_reserved_columns
from tests.test_reupload_geometry_columns import (  # noqa: F401 -- fixture
    _Harness,
    harness,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]

_MOVED = [
    ("text", ["A1", "PARCEL-0"]),
    ("real", [1.5, 2.5]),
    ("beyond_int4", [1, 5_000_000_000]),
    ("last_int4", [1, 2_147_483_647]),
    ("null", [7, None, 9]),
    ("minus_one", [-1, 4]),
    ("duplicate", [3, 3]),
]
_KEPT = [("unique", [20, 10]), ("zero", [0, 1]), ("negative", [-2, -3])]


def _geojson(path, values, name="gid"):
    features = [
        {
            "type": "Feature",
            "properties": {name: value, "n": n},
            "geometry": {"type": "Point", "coordinates": [n, n]},
        }
        for n, value in enumerate(values)
    ]
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    return path


def _csv(path, values, name="gid"):
    rows = [f"{'' if v is None else v},{n},{n},{n}" for n, v in enumerate(values)]
    path.write_text("\n".join([f"{name},n,lon,lat", *rows]) + "\n")
    return path


@pytest.fixture
async def table(test_db_session):
    name = f"gid_{uuid.uuid4().hex[:8]}"
    yield name
    await test_db_session.rollback()
    await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{name}"))
    await test_db_session.commit()


async def _load(path, table):
    await ogr.run_ogr2ogr(
        str(path), table, ogr.build_pg_conn_str(), geometry_type="Point", schema="data"
    )


async def _rows(session, table, *columns):
    result = await session.execute(
        text(f"SELECT {', '.join(columns)} FROM data.{table} ORDER BY n")  # noqa: S608
    )
    return [tuple(row) for row in result]


async def _next_key(session, table):
    """The key a row added after the import gets."""
    return await session.scalar(
        text(f"INSERT INTO data.{table} (n) VALUES (99) RETURNING gid")  # noqa: S608
    )


@pytest.mark.parametrize("write", [_geojson, _csv])
@pytest.mark.parametrize("values", [v for _, v in _MOVED], ids=[i for i, _ in _MOVED])
async def test_a_gid_that_cannot_be_the_key_is_kept_as_src_gid(
    test_db_session, tmp_path, table, write, values
):
    suffix = "csv" if write is _csv else "geojson"
    await _load(write(tmp_path / f"in.{suffix}", values), table)
    renames = await rename_reserved_columns(test_db_session, table)
    assert renames == [{"original": "gid", "renamed": "src_gid"}]
    rows = await _rows(test_db_session, table, "gid", "src_gid")
    assert rows == [(n + 1, value) for n, value in enumerate(values)]
    assert await _next_key(test_db_session, table) == len(values) + 1


@pytest.mark.parametrize("name", ["gid", "GID"])
@pytest.mark.parametrize("values", [v for _, v in _KEPT], ids=[i for i, _ in _KEPT])
async def test_a_unique_whole_number_gid_stays_the_row_key(
    test_db_session, tmp_path, table, values, name
):
    await _load(_geojson(tmp_path / "in.geojson", values, name), table)
    assert await rename_reserved_columns(test_db_session, table) == []
    assert await _rows(test_db_session, table, "gid") == [(v,) for v in values]
    columns = await test_db_session.execute(
        text(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'data' AND table_name = :t"
        ),
        {"t": table},
    )
    assert dict(columns.tuples().all())["gid"] == "integer"
    assert await _next_key(test_db_session, table) == max(*values, 1) + 1


async def test_a_table_without_a_gid_column_gets_a_running_key(
    test_db_session, tmp_path, table
):
    await _load(_geojson(tmp_path / "in.geojson", ["a", "b"], "code"), table)
    assert await rename_reserved_columns(test_db_session, table) == []
    assert await _rows(test_db_session, table, "gid", "code") == [(1, "a"), (2, "b")]


async def test_two_fields_that_both_become_gid_keep_their_values(
    test_db_session, tmp_path, table
):
    path = tmp_path / "in.geojson"
    feature = {
        "type": "Feature",
        "properties": {"GID": "x", "gid": "y", "n": 0},
        "geometry": {"type": "Point", "coordinates": [0, 0]},
    }
    path.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}))
    await _load(path, table)
    await rename_reserved_columns(test_db_session, table)
    row = await test_db_session.execute(text(f"SELECT * FROM data.{table}"))  # noqa: S608
    assert {"x", "y"} <= set(row.one())


@pytest.mark.parametrize("second", [[3, 4], [2, 5]], ids=["unique", "repeated"])
async def test_a_service_read_in_pages_decides_over_all_pages(
    test_db_session, tmp_path, table, second
):
    """A page that repeats an earlier page's gid is stored whole."""
    for page, values in enumerate(([1, 2], second)):
        layer = {
            "geometryType": "esriGeometryPoint",
            "spatialReference": {"wkid": 4326},
            "fields": [
                {"name": "gid", "type": "esriFieldTypeInteger"},
                {"name": "n", "type": "esriFieldTypeInteger"},
            ],
            "features": [
                {
                    "attributes": {"gid": value, "n": page * 2 + i},
                    "geometry": {"x": i, "y": i},
                }
                for i, value in enumerate(values)
            ],
        }
        path = tmp_path / f"page{page}.json"
        path.write_text(json.dumps(layer))
        await ogr.run_ogr2ogr_service(
            f"ESRIJSON:{path}",
            "",
            table,
            ogr.build_pg_conn_str(),
            "arcgis_featureserver",
            append=page > 0,
            schema="data",
        )
    renames = await rename_reserved_columns(test_db_session, table)
    column = "src_gid" if renames else "gid"
    assert bool(renames) is (second == [2, 5])
    assert await _rows(test_db_session, table, column) == [
        (v,) for v in [1, 2, *second]
    ]


async def test_replacing_with_a_unique_gid_keeps_the_feature_ids(
    harness: _Harness,  # noqa: F811
):
    dataset = await harness.first_import(
        _geojson(harness.tmp_path / "a.geojson", [30, 40])
    )
    await harness.replace(
        dataset, _geojson(harness.tmp_path / "b.geojson", [40, 50, 9])
    )
    dataset = await harness.reload(dataset.id)
    assert await _rows(harness.session, dataset.table_name, "gid") == [
        (40,),
        (50,),
        (9,),
    ]


async def test_a_gid_column_that_becomes_unique_keeps_its_name(
    harness: _Harness,  # noqa: F811
):
    """Maps and filters that use src_gid survive the replacement, in both directions."""
    dataset = await harness.first_import(
        _geojson(harness.tmp_path / "a.geojson", [3, 3])
    )
    for step, values in enumerate(([3, 4], [5, 5])):
        path = _geojson(harness.tmp_path / f"b{step}.geojson", values)
        job_id = await harness.upload_job(dataset, path)
        preview = (await harness.preview(dataset, job_id)).json()
        assert preview["schema_diff"]["columns_removed"] == []
        assert preview["review_reasons"] == []
        await harness.commit_and_run(dataset, job_id, {})
        assert (await harness.run_for(job_id)).status == "succeeded"
        dataset = await harness.reload(dataset.id)
        rows = await _rows(harness.session, dataset.table_name, "gid", "src_gid")
        assert rows == [(1, values[0]), (2, values[1])]


async def test_a_gid_key_that_repeats_later_moves_to_src_gid(
    harness: _Harness,  # noqa: F811
):
    dataset = await harness.first_import(
        _geojson(harness.tmp_path / "a.geojson", [3, 4])
    )
    await harness.replace(dataset, _geojson(harness.tmp_path / "b.geojson", [3, 3]))
    dataset = await harness.reload(dataset.id)
    rows = await _rows(harness.session, dataset.table_name, "gid", "src_gid")
    assert rows == [(1, 3), (2, 3)]


@pytest.mark.parametrize(
    ("live", "moved"),
    [
        ([], False),
        ([{"name": "src_gid"}], True),
        ([{"name": "src_gid", "source_name": "GID"}], True),
        ([{"name": "src_gid", "source_name": "src_gid"}], False),
    ],
    ids=["none", "unrecorded", "from-gid", "own-field"],
)
async def test_the_live_src_gid_decides_where_a_unique_gid_goes(
    test_db_session, tmp_path, table, live, moved
):
    await _load(_geojson(tmp_path / "in.geojson", [3, 4]), table)
    renames = await rename_reserved_columns(test_db_session, table, live_columns=live)
    assert bool(renames) is moved


async def test_replacing_a_dataset_that_lost_its_gid_column_brings_it_back(
    harness: _Harness,  # noqa: F811
):
    """The column is an addition, which a replacement doesn't have to have reviewed."""
    values = ["A1", "B2"]
    dataset = await harness.first_import(
        _geojson(harness.tmp_path / "a.geojson", values)
    )
    table = dataset.table_name
    await harness.session.execute(
        text(f"ALTER TABLE data.{table} DROP COLUMN src_gid")  # noqa: S608
    )
    dataset.column_info = [c for c in dataset.column_info if c["name"] != "src_gid"]
    await harness.session.commit()

    job_id = await harness.upload_job(
        dataset, _geojson(harness.tmp_path / "b.geojson", values)
    )
    preview = (await harness.preview(dataset, job_id)).json()
    assert [c["name"] for c in preview["schema_diff"]["columns_added"]] == ["src_gid"]
    assert preview["schema_diff"]["columns_removed"] == []
    assert preview["review_reasons"] == []
    await harness.commit_and_run(dataset, job_id, {})

    assert (await harness.run_for(job_id)).status == "succeeded"
    dataset = await harness.reload(dataset.id)
    assert "src_gid" in {c["name"] for c in dataset.column_info}
    rows = await _rows(harness.session, dataset.table_name, "src_gid")
    assert rows == [("A1",), ("B2",)]


async def test_a_moved_gid_keeps_its_name_beside_a_src_gid_of_the_source(
    test_db_session, tmp_path, table
):
    source = _geojson(tmp_path / "in.geojson", [3, 4])
    content = json.loads(source.read_text())
    for feature in content["features"]:
        feature["properties"]["src_gid"] = "own"
    source.write_text(json.dumps(content))
    await _load(source, table)

    renames = await rename_reserved_columns(
        test_db_session,
        table,
        live_columns=[
            {"name": "src_gid", "source_name": "src_gid"},
            {"name": "src_gid_2", "source_name": "gid"},
        ],
    )

    assert renames == [{"original": "gid", "renamed": "src_gid_2"}]
    rows = await _rows(test_db_session, table, "src_gid", "src_gid_2")
    assert rows == [("own", 3), ("own", 4)]
