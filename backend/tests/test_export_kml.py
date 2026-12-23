"""KML and KMZ exports written by LIBKML, read back with OGR."""

import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid

import pytest
from sqlalchemy import text

from tests.test_export_text_formats import _drop_table, _make_table

pytestmark = [
    pytest.mark.requires_ogr2ogr,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="ogr2ogr not available"),
]

_ROWS = [
    ("alpha", "POINT (-74.5 41.25)"),
    ("beta", "POINT (10 -20)"),
]


def _read_back(path, tmp_path) -> list[dict]:
    out = tmp_path / "readback.geojson"
    subprocess.run(
        ["ogr2ogr", "-f", "GeoJSON", str(out), str(path)],
        check=True,
        capture_output=True,
    )
    return json.loads(out.read_text())["features"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fmt", "media"),
    [
        ("kml", "application/vnd.google-earth.kml+xml"),
        ("kmz", "application/vnd.google-earth.kmz"),
    ],
)
@pytest.mark.parametrize("srid", [4326, 3857])
async def test_round_trip_keeps_features_and_lands_in_wgs84(
    test_db_session, monkeypatch, tmp_path, fmt, media, srid
):
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(test_db_session, "Point", srid, _ROWS)
    await test_db_session.execute(
        text(f"ALTER TABLE data.{table} ADD COLUMN pop integer")
    )
    await test_db_session.execute(
        text(f"UPDATE data.{table} SET pop = CASE name WHEN 'alpha' THEN 7 ELSE 9 END")
    )
    await test_db_session.commit()
    try:
        path, filename, got_media = await export_service.export_dataset(
            table, "Seeds", fmt, schema="data"
        )
        assert filename == f"Seeds.{fmt}"
        assert got_media == media
        features = _read_back(path, tmp_path)
    finally:
        await _drop_table(test_db_session, table)

    by_name = {f["properties"]["Name"]: f for f in features}
    assert set(by_name) == {"alpha", "beta"}
    assert by_name["alpha"]["properties"]["pop"] == 7
    assert by_name["beta"]["properties"]["pop"] == 9
    assert by_name["alpha"]["geometry"]["coordinates"][:2] == pytest.approx(
        [-74.5, 41.25], abs=1e-6
    )
    assert by_name["beta"]["geometry"]["coordinates"][:2] == pytest.approx(
        [10, -20], abs=1e-6
    )


@pytest.mark.anyio
async def test_target_srs_is_overridden_to_wgs84(
    test_db_session, monkeypatch, tmp_path
):
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(test_db_session, "Point", 3857, _ROWS[:1])
    try:
        path, _name, _media = await export_service.export_dataset(
            table, "Seeds", "kml", schema="data", target_srs="EPSG:3857"
        )
        features = _read_back(path, tmp_path)
    finally:
        await _drop_table(test_db_session, table)
    assert features[0]["geometry"]["coordinates"][:2] == pytest.approx(
        [-74.5, 41.25], abs=1e-6
    )


# GDAL's default LIBKML column names for the elements GeoLens leaves unmapped.
_CONTROL_COLUMNS = (
    "id timestamp begin end altitudeMode tessellate extrude visibility icon "
    "drawOrder snippet heading tilt roll model scale_x scale_y scale_z "
    "networklink networklink_refreshvisibility networklink_flytoview "
    "networklink_refreshmode networklink_refreshinterval "
    "networklink_viewrefreshmode networklink_viewrefreshtime "
    "networklink_viewboundscale networklink_viewformat networklink_httpquery "
    "camera_longitude camera_latitude camera_altitude camera_altitudemode "
    "photooverlay leftfov rightfov bottomfov topfov near shape "
    "imagepyramid_tilesize imagepyramid_maxwidth imagepyramid_maxheight "
    "imagepyramid_gridorigin"
).split()


def _simple_data(path) -> tuple[dict[str, str], dict[str, str | None], dict[str, str]]:
    """SimpleData values and the placemark's own name/description, from raw XML."""
    import xml.etree.ElementTree as ET
    import zipfile

    raw = path.read_bytes()
    if str(path).endswith(".kmz"):
        with zipfile.ZipFile(path) as archive:
            layer = next(
                n
                for n in archive.namelist()
                if n.startswith("layers/") and n.endswith(".kml")
            )
            raw = archive.read(layer)
    root = ET.fromstring(raw)
    ns = {"k": "http://www.opengis.net/kml/2.2"}
    placemark = root.find(".//k:Placemark", ns)
    data = {el.get("name"): el.text for el in placemark.findall(".//k:SimpleData", ns)}
    own = {
        tag: (
            placemark.find(f"k:{tag}", ns).text
            if placemark.find(f"k:{tag}", ns) is not None
            else None
        )
        for tag in ("name", "description")
    }
    types = {
        el.get("name"): el.get("type") for el in root.findall(".//k:SimpleField", ns)
    }
    return data, own, types


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_columns_named_like_kml_elements_stay_attributes(
    test_db_session, monkeypatch, tmp_path, fmt
):
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(test_db_session, "Point", 4326, [("pm", "POINT (1 2)")])
    columns = ", ".join(f'ADD COLUMN "{c}" text' for c in _CONTROL_COLUMNS)
    await test_db_session.execute(
        text(
            f"ALTER TABLE data.{table} {columns}, ADD COLUMN description text, "
            "ADD COLUMN ints integer[], ADD COLUMN reals double precision[], "
            "ADD COLUMN words text[]"
        )
    )
    values = {c: f"v-{c}" for c in _CONTROL_COLUMNS}
    values["visibility"] = "7"
    values["altitudeMode"] = "land"
    sets = ", ".join(f'"{c}" = :{i}' for i, c in enumerate(values))
    await test_db_session.execute(
        text(
            f"UPDATE data.{table} SET {sets}, description = 'a note', "
            "ints = '{1,2,3}', reals = '{1.5,2.5}', words = '{x,y}'"
        ),
        {str(i): v for i, v in enumerate(values.values())},
    )
    await test_db_session.commit()
    try:
        path, _name, _media = await export_service.export_dataset(
            table, "Seeds", fmt, schema="data"
        )
        data, own, schema_types = _simple_data(Path(path))
    finally:
        await _drop_table(test_db_session, table)

    assert own == {"name": "pm", "description": "a note"}
    for column, value in values.items():
        assert data[column] == value, column
    # A list under an int or float SimpleField reads back as 0, so each must be
    # declared a string. The value is OGR's list notation: (count:item,item).
    assert schema_types["ints"] == schema_types["reals"] == "string"
    assert schema_types["words"] == "string"
    assert data["ints"] == "(3:1,2,3)"
    assert data["reals"] == "(2:1.5,2.5)"
    assert data["words"] == "(2:x,y)"


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["geojson", "shp"])
async def test_export_of_a_very_long_title_still_writes_and_keeps_the_download_name(
    test_db_session, monkeypatch, tmp_path, fmt
):
    from app.platform.http.content_disposition import safe_content_disposition
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(test_db_session, "Point", 4326, _ROWS)
    title = "東京都の公園と緑地の分布データ" * 6
    try:
        path, filename, _media = await export_service.export_dataset(
            table, title, fmt, schema="data"
        )
    finally:
        await _drop_table(test_db_session, table)

    assert len(os.path.basename(path).encode()) <= 255
    assert os.path.getsize(path) > 0
    assert filename.startswith("東京都")
    assert len(safe_content_disposition(filename)) < 1024


@pytest.mark.anyio
async def test_pmtiles_export_names_the_tileset_after_the_dataset(
    test_db_session, monkeypatch, tmp_path
):
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(test_db_session, "Point", 3857, _ROWS)
    try:
        path, filename, _media = await export_service.export_dataset(
            table, "Seeds", "pmtiles", schema="data"
        )
    finally:
        await _drop_table(test_db_session, table)

    assert filename == "Seeds.pmtiles"
    info = subprocess.run(
        ["ogrinfo", "-so", "-al", path], check=True, capture_output=True, text=True
    ).stdout
    assert "name=Seeds" in info


@pytest.mark.parametrize("fmt", ["geojson", "shp", "parquet", "pmtiles"])
def test_download_header_stays_small_for_a_500_character_cjk_title(fmt):
    from app.platform.http.content_disposition import safe_content_disposition
    from app.processing.export.service import export_descriptor

    filename, _media = export_descriptor("東" * 500, fmt)

    assert len(safe_content_disposition(filename)) < 1024
    assert filename.startswith("東")
    assert filename.endswith((".geojson", ".zip", ".parquet", ".pmtiles"))


async def _export_kml(session, table, fmt, **kwargs):
    """Export ``data.<table>`` as KML or KMZ the way the route converts it."""
    import time

    from app.processing.export.schemas import ExportFormat
    from app.processing.export.selection import ExportSource, convert

    source = ExportSource(
        title="Seeds",
        table_name=table,
        column_info=kwargs.pop("column_info", None),
        has_geometry=True,
        spatial_extent=None,
    )
    return await convert(
        session,
        source,
        ExportFormat(fmt),
        schema="data",
        target_crs=None,
        bbox=kwargs.pop("bbox", None),
        where=kwargs.pop("where", None),
        parquet_plan=None,
        ordered=False,
        xy=False,
        deadline=time.monotonic() + 300,
        **kwargs,
    )


@pytest.fixture
def ogr_spawns(monkeypatch):
    """Argv of every ogr2ogr the export spawns, less its connection string."""
    import asyncio

    from app.processing.export import ogr as export_ogr

    real = asyncio.create_subprocess_exec
    spawned: list[tuple[str, ...]] = []

    async def _spy(*args, **kwargs):
        # The connection string holds the password; keep it out of reports.
        spawned.append(tuple(a for a in args if not a.startswith("PG:")))
        return await real(*args, **kwargs)

    monkeypatch.setattr(export_ogr.asyncio, "create_subprocess_exec", _spy)
    return spawned


def _reads_a_copy(argv: tuple[str, ...]) -> bool:
    return any(a.startswith("PRELUDE_STATEMENTS=") for a in argv)


_BOWTIE = "MULTIPOLYGON (((0 0, 1 1, 1 0, 0 1, 0 0)))"
# A row that needs repair, so the export reads the repaired copy.
_EMPTY_ROW = ("pad", "POLYGON EMPTY")


async def _export_rows(
    session, monkeypatch, tmp_path, rows, *, fmt="kml", srid=4326, **kwargs
) -> dict:
    """Export a Geometry-typed table of ``rows`` (name, WGS 84 WKT); features by name."""
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(session, "Geometry", srid, rows)
    try:
        path, _name, _media = await _export_kml(session, table, fmt, **kwargs)
        features = _read_back(path, tmp_path)
    finally:
        await _drop_table(session, table)
    return {f["properties"]["Name"]: f for f in features}


def _vertices(geometry: dict, dims: int = 2) -> set[tuple[float, ...]]:
    """Every coordinate in a GeoJSON geometry, cut to ``dims`` and rounded."""

    def walk(node):
        if isinstance(node[0], (int, float)):
            yield tuple(round(v, 6) for v in node[:dims])
        else:
            for child in node:
                yield from walk(child)

    if geometry["type"] == "GeometryCollection":
        return set().union(*(_vertices(g, dims) for g in geometry["geometries"]))
    return set(walk(geometry["coordinates"]))


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_invalid_polygon_does_not_fail_the_export(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, fmt
):
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        [
            (
                "ok",
                "MULTIPOLYGON (((10 10, 11 10, 11 11, 10 10)), "
                "((20 20, 21 20, 21 21, 20 20)))",
            ),
            ("bowtie", _BOWTIE),
        ],
        fmt=fmt,
    )
    assert got["ok"]["geometry"]["type"] == "MultiPolygon"
    assert _vertices(got["ok"]["geometry"]) == {
        (10, 10),
        (11, 10),
        (11, 11),
        (20, 20),
        (21, 20),
        (21, 21),
    }
    bowtie = got["bowtie"]["geometry"]
    assert bowtie["type"] == "MultiPolygon"
    assert len(bowtie["coordinates"]) == 2
    assert _vertices(bowtie) == {(0, 0), (1, 1), (1, 0), (0, 1), (0.5, 0.5)}
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv)


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
@pytest.mark.parametrize("srid", [4326, 3857])
async def test_empty_and_null_geometries_become_placemarks_without_a_location(
    test_db_session, monkeypatch, tmp_path, fmt, srid
):
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        [
            ("alpha", "POINT (-74.5 41.25)"),
            ("empty", "POINT Z EMPTY"),
            ("epoly", "POLYGON EMPTY"),
            ("eline", "LINESTRING EMPTY"),
            ("nogeom", None),
        ],
        fmt=fmt,
        srid=srid,
    )
    assert set(got) == {"alpha", "empty", "epoly", "eline", "nogeom"}
    for name in ("empty", "epoly", "eline", "nogeom"):
        assert got[name]["geometry"] is None, name
    assert got["alpha"]["geometry"]["type"] == "Point"
    assert got["alpha"]["geometry"]["coordinates"][:2] == pytest.approx(
        [-74.5, 41.25], abs=1e-6
    )


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_projected_selection_of_only_locationless_rows_still_exports(
    test_db_session, monkeypatch, tmp_path, fmt
):
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        [("alpha", "POINT (-74.5 41.25)"), ("empty", "POINT EMPTY"), ("nogeom", None)],
        fmt=fmt,
        srid=3857,
        where="name IN ('empty', 'nogeom')",
        column_info=[{"name": "name", "type": "text"}],
    )
    assert set(got) == {"empty", "nogeom"}
    assert got["empty"]["geometry"] is None
    assert got["nogeom"]["geometry"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
@pytest.mark.parametrize("geom_4326", ["generated", "plain"])
async def test_a_repaired_export_keeps_every_rows_altitudes(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, fmt, geom_4326
):
    """geom_4326 is stored 2D, so the altitudes written come from geom."""
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(
        test_db_session,
        "Geometry",
        3857,
        [
            ("line", "LINESTRING Z (-74.5 41.25 12, -74 41 30)"),
            ("vline", "LINESTRING Z (-74 41 10, -74 41 50)"),
            ("zbowtie", "POLYGON Z ((0 0 5, 1 1 5, 1 0 5, 0 1 5, 0 0 5))"),
            _EMPTY_ROW,
        ],
    )
    if geom_4326 == "plain":
        # Registration and staging keep geom_4326 as a plain column.
        await test_db_session.execute(
            text(f"ALTER TABLE data.{table} ALTER COLUMN geom_4326 DROP EXPRESSION")
        )
        await test_db_session.commit()
    try:
        path, _name, _media = await _export_kml(test_db_session, table, fmt)
        got = {f["properties"]["Name"]: f for f in _read_back(path, tmp_path)}
    finally:
        await _drop_table(test_db_session, table)
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv)
    line = got["line"]["geometry"]
    assert line["type"] == "LineString"
    assert line["coordinates"] == [
        pytest.approx([-74.5, 41.25, 12], abs=1e-6),
        pytest.approx([-74, 41, 30], abs=1e-6),
    ]
    # A vertical line is invalid but written as stored.
    vline = got["vline"]["geometry"]
    assert vline["type"] == "LineString"
    assert vline["coordinates"] == [
        pytest.approx([-74, 41, 10], abs=1e-6),
        pytest.approx([-74, 41, 50], abs=1e-6),
    ]
    zbowtie = got["zbowtie"]["geometry"]
    assert zbowtie["type"] == "MultiPolygon"
    assert {round(c[2], 6) for c in _vertices(zbowtie, dims=3)} == {5}


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_only_broken_members_are_repaired_or_dropped(
    test_db_session, monkeypatch, tmp_path, fmt
):
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        [
            ("pt", "POINT (3 4)"),
            (
                "vline_coll",
                "GEOMETRYCOLLECTION Z (POINT Z (1 1 1), LINESTRING Z (1 2 10, 1 2 50))",
            ),
            ("mls_empty", "MULTILINESTRING ((1 1, 2 2), EMPTY)"),
            (
                "line_bowtie",
                "GEOMETRYCOLLECTION Z (LINESTRING Z (1 2 10, 1 2 50), "
                "POLYGON Z ((0 0 5, 1 1 5, 1 0 5, 0 1 5, 0 0 5)))",
            ),
        ],
        fmt=fmt,
    )
    geoms = {name: feature["geometry"] for name, feature in got.items()}
    assert geoms["pt"]["type"] == "Point"
    assert geoms["pt"]["coordinates"][:2] == [3, 4]

    assert geoms["vline_coll"]["type"] == "GeometryCollection"
    assert [g["type"] for g in geoms["vline_coll"]["geometries"]] == [
        "Point",
        "LineString",
    ]
    assert geoms["vline_coll"]["geometries"][1]["coordinates"] == [
        [1, 2, 10],
        [1, 2, 50],
    ]

    # LIBKML writes a one-member multi as the member itself.
    assert geoms["mls_empty"]["type"] == "LineString"
    assert [p[:2] for p in geoms["mls_empty"]["coordinates"]] == [[1, 1], [2, 2]]

    members = geoms["line_bowtie"]["geometries"]
    assert [g["type"] for g in members] == ["LineString", "Polygon", "Polygon"]
    assert members[0]["coordinates"] == [[1, 2, 10], [1, 2, 50]]
    polygons = {"type": "GeometryCollection", "geometries": members[1:]}
    assert _vertices(polygons, dims=3) == {
        (0, 0, 5),
        (1, 1, 5),
        (1, 0, 5),
        (0, 1, 5),
        (0.5, 0.5, 5),
    }


_CROSSED_CURVE = (
    "CURVEPOLYGON (COMPOUNDCURVE (CIRCULARSTRING (0 0, 0.5 -0.2, 1 0), "
    "(1 0, 0 1, 1 1, 0 0)))"
)


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_curved_ring_that_crosses_itself_is_repaired(
    test_db_session, monkeypatch, tmp_path, fmt
):
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        [("curve", _CROSSED_CURVE), ("msurf", f"MULTISURFACE ({_CROSSED_CURVE})")],
        fmt=fmt,
    )
    for name in ("curve", "msurf"):
        geometry = got[name]["geometry"]
        assert geometry["type"] == "MultiPolygon", name
        assert len(geometry["coordinates"]) == 2, name
        vertices = _vertices(geometry)
        assert {(0.5, 0.5), (0, 1), (1, 1), (0, 0), (1, 0)} <= vertices, name
        assert all(-0.01 <= x <= 1.01 and -0.3 <= y <= 1 for x, y in vertices), name


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_an_empty_collection_member_is_left_out(
    test_db_session, monkeypatch, tmp_path, fmt
):
    import re
    import zipfile

    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(
        test_db_session,
        "Geometry",
        4326,
        [
            ("gc", "GEOMETRYCOLLECTION (POINT (4 2), MULTIPOLYGON EMPTY)"),
            (
                "nested",
                "GEOMETRYCOLLECTION (GEOMETRYCOLLECTION (POINT (1 1), "
                "GEOMETRYCOLLECTION EMPTY), LINESTRING (0 0, 1 1))",
            ),
        ],
    )
    try:
        path, _name, _media = await _export_kml(test_db_session, table, fmt)
        if fmt == "kmz":
            with zipfile.ZipFile(path) as archive:
                raw = "".join(archive.read(n).decode() for n in archive.namelist())
        else:
            raw = Path(path).read_text()
        features = _read_back(path, tmp_path)
    finally:
        await _drop_table(test_db_session, table)
    assert not re.search(r"<MultiGeometry\s*/>|<MultiGeometry>\s*</MultiGeometry>", raw)
    geoms = {f["properties"]["Name"]: f["geometry"] for f in features}
    assert geoms["gc"]["type"] == "Point"
    assert geoms["gc"]["coordinates"][:2] == [4, 2]
    nested = geoms["nested"]
    assert nested["type"] == "GeometryCollection"
    assert [g["type"] for g in nested["geometries"]] == ["Point", "LineString"]
    assert nested["geometries"][0]["coordinates"][:2] == [1, 1]
    assert [p[:2] for p in nested["geometries"][1]["coordinates"]] == [[0, 0], [1, 1]]


@pytest.mark.anyio
async def test_the_kml_geometry_is_projected_once_per_row(test_db_session):
    from app.processing.export.ogr import _KML_GEOMETRY_SQL

    table = await _make_table(test_db_session, "Point", 3857, _ROWS)
    try:
        sql = (
            f"SELECT k.g FROM data.{table} AS t "
            f"CROSS JOIN LATERAL ({_KML_GEOMETRY_SQL}) AS k"
        )
        plan = (
            await test_db_session.execute(text(f"EXPLAIN (VERBOSE, FORMAT JSON) {sql}"))
        ).scalar_one()
    finally:
        await _drop_table(test_db_session, table)

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    # Each copy of the call in the plan's outputs is one evaluation per row.
    calls = sum(
        out.count("st_transform(")
        for n in nodes(plan[0]["Plan"])
        for out in n.get("Output", [])
    )
    assert calls == 1


# How each table is keyed. GDAL takes a one-column integer key as the feature
# id; with no such key it takes a column named ogc_fid.
_KEYS = {
    "gid": "id integer, gid integer PRIMARY KEY",
    "id": "id integer PRIMARY KEY, gid integer",
    "bigint": "id bigint PRIMARY KEY, gid integer",
    "composite": "id integer, gid integer, PRIMARY KEY (id, gid)",
    "text": "id text PRIMARY KEY, gid integer",
    "none": "id integer, gid integer",
}


async def _make_keyed_table(session, key: str) -> str:
    """A table keyed as ``_KEYS[key]`` with a 64-bit numeric and an ``ogc_fid``."""
    from app.processing.ingest.metadata_projection import _geom_4326_expr

    table = f"exp_gl_{uuid.uuid4().hex[:12]}"
    await session.execute(
        text(
            f"CREATE TABLE data.{table} ({_KEYS[key]}, name varchar, "
            "big numeric(10, 0), ogc_fid integer, geom geometry(Geometry, 3857), "
            "geom_4326 geometry(Geometry, 4326) "
            f"GENERATED ALWAYS AS ({_geom_4326_expr(3857)}) STORED)"
        )
    )
    for n, (name, wkt) in enumerate(
        (
            ("alpha", "POINT (-74.5 41.25)"),
            ("beta", "POINT (10 -20)"),
            ("bowtie", _BOWTIE),
        )
    ):
        await session.execute(
            text(
                f"INSERT INTO data.{table} (id, gid, name, big, ogc_fid, geom) "
                "VALUES (CAST(:id AS text)::"
                f"{'text' if key == 'text' else 'integer'}, :gid, :name, :big, "
                ":ogc_fid, ST_Transform(ST_GeomFromText(:wkt, 4326), 3857))"
            ),
            {
                "id": str(11 + n),
                "gid": 101 + n,
                "name": name,
                "big": 3_000_000_101 + n,
                "ogc_fid": 7101 + n,
                "wkt": wkt,
            },
        )
    await session.commit()
    return table


def _placemarks(path) -> tuple[dict[str, str], dict[str, dict]]:
    """SimpleField types, and each placemark's id and SimpleData by name."""
    import xml.etree.ElementTree as ET
    import zipfile

    raw = Path(path).read_bytes()
    if str(path).endswith(".kmz"):
        with zipfile.ZipFile(path) as archive:
            layer = next(
                n
                for n in archive.namelist()
                if n.startswith("layers/") and n.endswith(".kml")
            )
            raw = archive.read(layer)
    root = ET.fromstring(raw)
    ns = {"k": "http://www.opengis.net/kml/2.2"}
    types = {
        el.get("name"): el.get("type") for el in root.findall(".//k:SimpleField", ns)
    }
    placemarks = {
        pm.find("k:name", ns).text: {
            "id": pm.get("id"),
            "data": {
                el.get("name"): el.text for el in pm.findall(".//k:SimpleData", ns)
            },
        }
        for pm in root.findall(".//k:Placemark", ns)
    }
    return types, placemarks


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
@pytest.mark.parametrize("key", list(_KEYS))
async def test_a_repaired_export_writes_attributes_and_ids_as_a_table_read_does(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, fmt, key
):
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_keyed_table(test_db_session, key)
    column_info = [{"name": "name", "type": "text"}]
    try:
        plain_path, *_ = await _export_kml(
            test_db_session,
            table,
            fmt,
            where="name <> 'bowtie'",
            column_info=column_info,
        )
        plain = _placemarks(plain_path)
        repaired_path, *_ = await _export_kml(test_db_session, table, fmt)
        repaired = _placemarks(repaired_path)
    finally:
        await _drop_table(test_db_session, table)

    plain_argv, repaired_argv = ogr_spawns
    assert not _reads_a_copy(plain_argv)
    assert _reads_a_copy(repaired_argv)
    assert repaired[0] == plain[0]
    for name in ("alpha", "beta"):
        assert repaired[1][name] == plain[1][name], name
    alpha = repaired[1]["alpha"]
    assert alpha["data"]["big"] == "3000000101"
    # The feature id column is the only one not written as an attribute.
    fid = {"gid": "gid", "id": "id", "bigint": "id"}.get(key, "ogc_fid")
    for column, value in (("id", "11"), ("gid", "101"), ("ogc_fid", "7101")):
        assert alpha["data"].get(column) == (None if column == fid else value)
    assert alpha["id"] == f"data.{table}.1"
    assert set(repaired[1]) == {"alpha", "beta", "bowtie"}


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_an_export_with_nothing_to_repair_reads_the_table_by_name(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, fmt
):
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(test_db_session, "Point", 3857, _ROWS)
    try:
        await _export_kml(test_db_session, table, fmt)
        leftovers = await _committed_copies(test_db_session)
    finally:
        await _drop_table(test_db_session, table)

    (argv,) = ogr_spawns
    assert not _reads_a_copy(argv)
    assert "-sql" not in argv
    assert f"data.{table}" in argv
    assert argv[argv.index("-t_srs") + 1] == "EPSG:4326"
    assert leftovers == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kwargs", "expected", "repaired"),
    [
        (
            {
                "where": "name = 'ok'",
                "column_info": [{"name": "name", "type": "text"}],
            },
            {"ok"},
            False,
        ),
        ({"bbox": [-80, 30, -70, 50]}, {"ok"}, False),
        ({"bbox": [100, -90, -10, 90]}, {"ok"}, False),
        (
            {
                "where": "name = 'bowtie'",
                "column_info": [{"name": "name", "type": "text"}],
            },
            {"bowtie"},
            True,
        ),
        ({"bbox": [-1, -1, 2, 2]}, {"bowtie"}, True),
        ({"bbox": [-1, -90, -179, 90]}, {"bowtie"}, True),
    ],
)
async def test_only_a_selection_holding_a_broken_geometry_is_repaired(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, kwargs, expected, repaired
):
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        [("ok", "POINT (-74.5 41.25)"), ("bowtie", _BOWTIE)],
        **kwargs,
    )
    assert set(got) == expected
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv) is repaired


@pytest.mark.anyio
async def test_a_column_named_like_the_copy_query_aliases_stays_an_attribute(
    test_db_session, monkeypatch, tmp_path
):
    from app.processing.export import service as export_service

    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(test_db_session, "Geometry", 4326, [("bowtie", _BOWTIE)])
    aliases = ("t", "k", "g", "l", "d", "r", "cols", "pk", "Mixed Case")
    await test_db_session.execute(
        text(
            f"ALTER TABLE data.{table} "
            + ", ".join(f"ADD COLUMN \"{a}\" text DEFAULT 'v-{a}'" for a in aliases)
        )
    )
    await test_db_session.commit()
    try:
        path, _name, _media = await _export_kml(test_db_session, table, "kml")
        features = _read_back(path, tmp_path)
    finally:
        await _drop_table(test_db_session, table)
    for alias in aliases:
        assert features[0]["properties"][alias] == f"v-{alias}", alias
    assert features[0]["geometry"]["type"] == "MultiPolygon"


# A role default the repaired read's filter must not be parsed under, the
# filter that would read differently under it, and the rows it selects.
_ROLE_DEFAULTS = {
    "none": (None, None, {"bowtie", "pad", "café"}),
    # Read with backslash escapes, this is one comparison matching no row.
    "legacy_strings": (
        "standard_conforming_strings = off",
        r"name = '\' OR name <> '\'",
        {"bowtie", "pad", "café"},
    ),
    # Read as LATIN1, the UTF-8 bytes of é are two other characters.
    "latin1": (
        "client_encoding = 'LATIN1'",
        "name IN ('café', 'bowtie')",
        {"bowtie", "café"},
    ),
}


@pytest.mark.anyio
@pytest.mark.parametrize("role_default", list(_ROLE_DEFAULTS))
async def test_a_reader_with_only_select_exports_the_rows_the_check_read(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, role_default
):
    import re

    from app.processing.export import service as export_service
    from app.processing.ingest import ogr as ingest_ogr

    setting, where, expected = _ROLE_DEFAULTS[role_default]
    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = await _make_table(
        test_db_session,
        "Geometry",
        4326,
        [("bowtie", _BOWTIE), _EMPTY_ROW, ("café", "POINT (1 2)")],
    )
    role = f"exp_reader_{uuid.uuid4().hex[:10]}"
    password = uuid.uuid4().hex
    db_name = (
        await test_db_session.execute(text("SELECT current_database()"))
    ).scalar_one()
    # The test role is a superuser and ignores privileges, so ogr2ogr
    # connects as a role that can read this table and nothing else.
    statements = [
        f"CREATE ROLE {role} LOGIN PASSWORD '{password}'",
        f'GRANT CONNECT ON DATABASE "{db_name}" TO {role}',
        f"GRANT USAGE ON SCHEMA data TO {role}",
        f"GRANT SELECT ON data.{table} TO {role}",
    ]
    if setting is not None:
        statements.append(f"ALTER ROLE {role} SET {setting}")
    for statement in statements:
        await test_db_session.execute(text(statement))
    await test_db_session.commit()
    conn = ingest_ogr.build_pg_conn_str()
    conn = re.sub(r"user=\S+", f"user={role}", conn)
    conn = re.sub(r"password=\S+", f"password={password}", conn)
    monkeypatch.setattr(ingest_ogr, "build_pg_conn_str", lambda: conn)
    try:
        path, _name, _media = await _export_kml(
            test_db_session,
            table,
            "kml",
            where=where,
            column_info=[{"name": "name", "type": "text"}],
        )
        features = _read_back(path, tmp_path)
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text(f"DROP OWNED BY {role}"))
        await test_db_session.execute(text(f"DROP ROLE {role}"))
        await test_db_session.commit()
        await _drop_table(test_db_session, table)
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv)
    assert {f["properties"]["Name"] for f in features} == expected


# Around a UTM zone 18N box: a polygon just north of its top edge, inside the
# envelope of the box reprojected, and a line whose envelope overlaps the box
# but which never meets it. Neither is in the box.
_NEAR_BOX = [
    (
        "corner",
        "MULTIPOLYGON (((-77.502 41.003, -77.498 41.007, -77.498 41.003, "
        "-77.502 41.007, -77.502 41.003)))",
    ),
    ("diagonal", "LINESTRING (-77.95 41.5, -78.5 40.95)"),
]


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
@pytest.mark.parametrize("repaired", [False, True])
async def test_a_projected_bbox_selects_the_same_rows_with_or_without_repair(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, fmt, repaired
):
    rows = [("inside", "POINT (-77.5 40.5)"), *_NEAR_BOX]
    if repaired:
        rows.append(
            (
                "bowtie",
                "POLYGON ((-77.6 40.4, -77.4 40.6, -77.4 40.4, "
                "-77.6 40.6, -77.6 40.4))",
            )
        )
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        rows,
        fmt=fmt,
        srid=32618,
        bbox=[-78, 40, -77, 41],
    )
    assert set(got) == ({"inside", "bowtie"} if repaired else {"inside"})
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv) is repaired


async def _committed_copies(session) -> int:
    """Relations named like a repaired copy that another session can see."""
    await session.rollback()
    return (
        await session.execute(
            text(
                "SELECT count(*) FROM pg_class "
                "WHERE relname ~ '^kml_(rows|repaired)_[0-9a-f]{32}'"
            )
        )
    ).scalar_one()


async def _ogr_backends(session) -> list[str]:
    """States of this database's other backends that ran the KML copy's reader."""
    await session.rollback()
    rows = await session.execute(
        text(
            "SELECT state FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND query ~ '(OGRPG|kml_rows_|kml_repaired_)'"
        )
    )
    return list(rows.scalars())


async def _until(probe, done, *, attempts: int = 600):
    """Poll ``probe`` every 0.1 s until ``done`` holds for its result."""
    import asyncio

    for _ in range(attempts):
        value = await probe()
        if done(value):
            return value
        # test-wait: poll interval until the probe's result satisfies the condition
        await asyncio.sleep(0.1)
    raise AssertionError(f"never reached: last value {value!r}")


@pytest.mark.anyio
async def test_no_copy_outlives_a_successful_export(
    test_db_session, monkeypatch, tmp_path, ogr_spawns
):
    got = await _export_rows(
        test_db_session, monkeypatch, tmp_path, [("bowtie", _BOWTIE), _EMPTY_ROW]
    )
    assert set(got) == {"bowtie", "pad"}
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv)
    assert await _committed_copies(test_db_session) == 0
    await _until(lambda: _ogr_backends(test_db_session), lambda v: v == [])


@pytest.mark.anyio
async def test_no_copy_outlives_a_failed_export(test_db_session, ogr_spawns, tmp_path):
    from app.processing.export import ogr as export_ogr
    from app.processing.export.ogr import ExportError, run_ogr2ogr_export

    table = await _make_table(test_db_session, "Geometry", 4326, [("bowtie", _BOWTIE)])
    try:
        with pytest.raises(ExportError):
            await run_ogr2ogr_export(
                table,
                str(tmp_path / "missing" / "export.kml"),
                "LIBKML",
                schema="data",
                format_key="kml",
                kml_repair=export_ogr.KmlRepair(fid_column="gid"),
            )
        await _until(lambda: _ogr_backends(test_db_session), lambda v: v == [])
        leftovers = await _committed_copies(test_db_session)
    finally:
        await _drop_table(test_db_session, table)
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv)
    assert leftovers == 0


@pytest.mark.anyio
@pytest.mark.parametrize("end", ["timeout", "cancel"])
async def test_a_killed_export_leaves_no_copy(
    test_db_session, monkeypatch, tmp_path, ogr_spawns, end
):
    """The copy is never visible to another session, and is gone after a kill."""
    import asyncio

    from app.processing.export import ogr as export_ogr

    # LIBKML opens a FIFO output only after reading every row, and blocks there
    # with the copy still open until ogr2ogr is killed.
    output = tmp_path / "export.kml"
    os.mkfifo(output)
    seconds = 3 if end == "timeout" else 300
    monkeypatch.setattr(
        export_ogr, "export_subprocess_timeout_seconds", lambda _d: seconds
    )
    table = await _make_table(test_db_session, "Geometry", 4326, [("bowtie", _BOWTIE)])
    export = None
    try:
        export = asyncio.ensure_future(
            export_ogr.run_ogr2ogr_export(
                table,
                str(output),
                "LIBKML",
                schema="data",
                format_key="kml",
                kml_repair=export_ogr.KmlRepair(fid_column="gid"),
            )
        )
        if end == "cancel":
            await _until(
                lambda: _ogr_backends(test_db_session),
                lambda v: v == ["idle in transaction"],
            )
            assert await _committed_copies(test_db_session) == 0
            export.cancel()
            with pytest.raises(asyncio.CancelledError):
                await export
        else:
            with pytest.raises(export_ogr.ExportError, match="timed out"):
                await export
        await _until(lambda: _ogr_backends(test_db_session), lambda v: v == [])
        leftovers = await _committed_copies(test_db_session)
    finally:
        if export is not None and not export.done():
            # Its open read would hold the drop for the whole export timeout.
            export.cancel()
            with contextlib.suppress(BaseException):
                await export
        await _drop_table(test_db_session, table)
    (argv,) = ogr_spawns
    assert _reads_a_copy(argv)
    assert leftovers == 0


@pytest.mark.anyio
async def test_a_repair_check_that_times_out_fails_as_the_export_does(
    test_db_session, monkeypatch, tmp_path
):
    from app.processing.export import selection
    from app.processing.export.ogr import ExportError

    monkeypatch.setattr(
        selection,
        "kml_needs_repair_sql",
        lambda _table, _where: "SELECT pg_sleep(5) IS NULL",
    )
    table = await _make_table(test_db_session, "Geometry", 4326, [("bowtie", _BOWTIE)])
    try:
        await test_db_session.execute(text("SET LOCAL statement_timeout = '50ms'"))
        with pytest.raises(ExportError, match="timed out"):
            await _export_kml(test_db_session, table, "kml")
    finally:
        await _drop_table(test_db_session, table)


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_a_measured_collection_with_an_invalid_polygon_is_repaired(
    test_db_session, monkeypatch, tmp_path, fmt
):
    """M is dropped before repair, so the repaired and kept parts collect."""
    got = await _export_rows(
        test_db_session,
        monkeypatch,
        tmp_path,
        [
            (
                "zm",
                "GEOMETRYCOLLECTION ZM (POLYGON ZM ((0 0 5 1, 1 1 5 2, 1 0 5 3, "
                "0 1 5 4, 0 0 5 1)), LINESTRING ZM (2 2 1 1, 3 3 2 2))",
            ),
            (
                "m",
                "GEOMETRYCOLLECTION M (POLYGON M ((0 0 1, 1 1 2, 1 0 3, 0 1 4, "
                "0 0 1)), LINESTRING M (2 2 1, 3 3 2))",
            ),
        ],
        fmt=fmt,
    )
    zm = got["zm"]["geometry"]["geometries"]
    assert [g["type"] for g in zm] == ["Polygon", "Polygon", "LineString"]
    assert zm[2]["coordinates"] == [[2, 2, 1], [3, 3, 2]]
    m = got["m"]["geometry"]["geometries"]
    assert [g["type"] for g in m] == ["Polygon", "Polygon", "LineString"]
    assert [p[:2] for p in m[2]["coordinates"]] == [[2, 2], [3, 3]]


@pytest.mark.anyio
async def test_a_repair_check_waiting_on_a_lock_stops_at_the_export_budget(
    test_db_session, monkeypatch
):
    import asyncio

    import app.core.db as db_module
    from app.processing.export import selection
    from app.processing.export.ogr import ExportError

    monkeypatch.setattr(
        selection, "export_subprocess_timeout_seconds", lambda _deadline: 0.5
    )
    table = await _make_table(test_db_session, "Geometry", 4326, [("bowtie", _BOWTIE)])
    try:
        async with db_module.async_session() as holder:
            try:
                await holder.execute(
                    text(f"LOCK TABLE data.{table} IN ACCESS EXCLUSIVE MODE")
                )
                with pytest.raises(ExportError, match="timed out"):
                    # Only a check the budget fails to stop reaches this limit.
                    await asyncio.wait_for(
                        _export_kml(test_db_session, table, "kml"), 60
                    )
            finally:
                await holder.rollback()
    finally:
        await _drop_table(test_db_session, table)


@pytest.mark.anyio
@pytest.mark.parametrize("rows", [[("ok", "POINT (1 2)")], [("bowtie", _BOWTIE)]])
async def test_the_request_connection_is_released_before_conversion(
    test_db_session, monkeypatch, tmp_path, rows
):
    from app.processing.export import selection

    held: list[bool] = []

    async def _fake_export(*args, **kwargs):
        held.append(test_db_session.in_transaction())
        path = tmp_path / "export.kml"
        path.write_bytes(b"<kml/>")
        return str(path), "Seeds.kml", "application/vnd.google-earth.kml+xml"

    monkeypatch.setattr(selection, "export_dataset", _fake_export)
    table = await _make_table(test_db_session, "Geometry", 4326, rows)
    try:
        await _export_kml(test_db_session, table, "kml")
    finally:
        await _drop_table(test_db_session, table)
    assert held == [False]
