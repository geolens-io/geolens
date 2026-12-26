"""preview_vector_file maps preview refusals to the same 422s for the import and re-upload previews."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path
from unittest import mock

import pytest
from fastapi import HTTPException

from app.core.upload_errors import IngestCeilingError, UnsafeUploadError
from app.platform.archive_contents import left_out_formats
from app.platform.vector_preview import preview_vector_file

pytestmark = pytest.mark.anyio

_CEILING = IngestCeilingError(
    "This file has 9 layers; the limit is 5.",
    code="too_many_layers",
    values={"limit": 5},
)


def test_published_sdk_preview_keeps_layers_and_detected_columns(monkeypatch):
    sdk = Path(__file__).resolve().parents[2] / "sdks" / "python"
    if not (sdk / "geolens").is_dir():
        pytest.skip("The API container mounts only the backend.")
    monkeypatch.syspath_prepend(str(sdk))
    from geolens.models.layer_preview import LayerPreview
    from geolens.models.preview_response import PreviewResponse
    from geolens.models.preview_response_detected_geometry_columns_type_0 import (
        PreviewResponseDetectedGeometryColumnsType0,
    )

    columns = {"lat": "latitude", "lon": "longitude"}
    preview = PreviewResponse(
        uuid.uuid4(),
        "samples.xlsx",
        [],
        4326,
        None,
        5,
        [],
        "stations",
        False,
        [LayerPreview("stations")],
        PreviewResponseDetectedGeometryColumnsType0.from_dict(columns),
    ).to_dict()
    assert preview["layers"] == [{"name": "stations"}]
    assert preview["detected_geometry_columns"] == columns


async def _run(preview, downloaded=None):
    return await preview_vector_file(
        preview,
        "/staged/file.gpkg",
        "roads",
        job_id=uuid.uuid4(),
        downloaded=downloaded,
    )


async def test_returns_the_preview_and_passes_the_layer(tmp_path):
    """A preview that succeeds is returned as read, with the caller's layer name."""
    preview = mock.AsyncMock(return_value={"columns": []})
    assert (await _run(preview))["columns"] == []
    preview.assert_awaited_once_with("/staged/file.gpkg", layer_name="roads")


@pytest.mark.parametrize(
    ("raised", "detail"),
    [
        (
            _CEILING,
            {
                "code": "too_many_layers",
                "message": "This file has 9 layers; the limit is 5.",
                "limit": 5,
            },
        ),
        (
            UnsafeUploadError("VRT files are not accepted.", code="vrt_refused"),
            {"code": "vrt_refused", "message": "VRT files are not accepted."},
        ),
        (
            RuntimeError("ogrinfo crashed"),
            {
                "code": "preview_failed",
                "message": "Unable to preview file. The file may be malformed or unsupported.",
            },
        ),
    ],
)
async def test_refusals_answer_422_with_their_detail(tmp_path, raised, detail):
    """A ceiling or content refusal keeps its coded detail; anything else is preview_failed; the local copy is removed."""
    downloaded = tmp_path / "copy.gpkg"
    downloaded.write_bytes(b"x")
    with pytest.raises(HTTPException) as caught:
        await _run(mock.AsyncMock(side_effect=raised), downloaded)
    assert caught.value.status_code == 422
    assert caught.value.detail == detail
    assert not downloaded.exists()


async def test_removes_the_local_copy_after_success(tmp_path):
    """The downloaded copy is removed once the preview has read it."""
    downloaded = tmp_path / "copy.gpkg"
    downloaded.write_bytes(b"x")
    await _run(mock.AsyncMock(return_value={}), downloaded)
    assert not downloaded.exists()


def _zip(path, *names):
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, "x")
    return str(path)


_INF = float("inf")
_SHP = ("secret-zones.shp", "secret-zones.shx", "secret-zones.dbf")


@pytest.mark.parametrize("missing", [".shx", ".dbf"])
async def test_incomplete_shapefile_refused_before_preview_and_import(
    tmp_path, missing
):
    from app.core.failure_reason import failure_code, redact_failure_reason
    from app.core.persistent_config import UPLOAD_MAX_SIZE_MB
    from app.processing.ingest.ogr import run_ogrinfo_preview
    from app.processing.ingest.tasks_staging import _validate_upload_file_safety

    path = _zip(
        tmp_path / "up.zip",
        *_SHP,
        "area/roads.shp",
        "area/roads.DBF" if missing == ".shx" else "area/roads.SHX",
        f"other/roads{missing}",
    )

    async def unexpected_read(*args, **kwargs):
        pytest.fail("Preview started GDAL for an incomplete Shapefile")

    with mock.patch("asyncio.create_subprocess_exec", unexpected_read):
        with pytest.raises(HTTPException) as caught:
            await preview_vector_file(
                run_ogrinfo_preview, path, None, job_id=uuid.uuid4(), downloaded=None
            )
    assert caught.value.status_code == 422
    detail = caught.value.detail
    assert detail == {
        "code": "archive_missing_shapefile_part",
        "message": f"This ZIP holds roads.shp without roads{missing}. Add the missing file and upload the ZIP again.",
        "shapefile": "roads.shp",
        "missing": "roads" + missing,
    }

    with mock.patch.object(UPLOAD_MAX_SIZE_MB, "get", mock.AsyncMock(return_value=1)):
        with pytest.raises(UnsafeUploadError) as refused:
            await _validate_upload_file_safety(
                None, file_path=path, source_filename="upload.ZIP"
            )
    reason = redact_failure_reason(refused.value)
    assert reason == detail["message"]
    assert failure_code(reason) == detail["code"]


def test_shapefile_refusal_shows_only_the_clean_basename(tmp_path):
    from app.processing.ingest.validation import validate_content_directives

    path = _zip(tmp_path / "up.zip", "private/road\ns\u202e.shp")
    with pytest.raises(UnsafeUploadError) as caught:
        validate_content_directives(path)
    assert caught.value.values == {
        "shapefile": "road s\ufffd.shp",
        "missing": "road s\ufffd.shx",
    }
    assert "private" not in str(caught.value)


@pytest.mark.parametrize(
    ("suffix", "names"),
    [
        (".zip", ("./a/b.SHP", "a/b.SHX", "a\\b.dbf", "x.shp.xml", "lookup.dbf")),
        (".zip", ("__MACOSX/._roads.shp", "._more.shp", "x.gdb/other.shp", "a.csv")),
        (".kmz", ("doc.kml", "other.shp")),
        (".xlsx", ("sheet.shp",)),
    ],
)
def test_only_zip_shapefiles_need_matching_parts(tmp_path, suffix, names):
    from app.processing.ingest.validation import validate_content_directives

    validate_content_directives(_zip(tmp_path / ("up" + suffix), *names))


@pytest.mark.parametrize(
    ("names", "code", "formats"),
    [
        (("a.geojson", "b.gpkg"), "archive_mixed_content", "GeoJSON, GeoPackage"),
        (("a.geojson", "b.geojson"), "archive_mixed_content", "GeoJSON"),
        (("a.geojson", "readme.txt"), "archive_mixed_content", "GeoJSON"),
        (
            ("a.kml", "b.tif", "c.csv", "sub/x.gdb/a01.gdbtable", *_SHP),
            "archive_mixed_content",
            "CSV, File geodatabase, GeoTIFF, KML, Shapefile",
        ),
        (("in/secret.tif", "b.tiff"), "archive_holds_rasters", None),
        (("notes.txt", "scan.pdf"), "archive_no_data", None),
        ((), "archive_no_data", None),
        (("city/tileset.json", "city/0.b3dm"), "archive_holds_tileset", None),
        (("secret.3tz",), "archive_mixed_content", "3D Tiles"),
        (("sub/secret.3TZ", "a.csv"), "archive_mixed_content", "3D Tiles, CSV"),
        (("only.geojson",), "preview_failed", None),
        (("roads.csv", "roads.csvt"), "preview_failed", None),
        (("in/ROADS.v2.CsVt", "in/roads.v2.CSV"), "preview_failed", None),
        (("in/roads.csv", "out/roads.csvt"), "archive_mixed_content", "CSV"),
        (("roads.csv", "paths.csvt"), "archive_mixed_content", "CSV"),
        (("roads.csv", "roads.csvt", "notes.txt"), "archive_mixed_content", "CSV"),
        (("__MACOSX/._a.geojson", ".DS_Store", "a.geojson"), "preview_failed", None),
        ((*_SHP, "secret-zones.shp.xml"), "preview_failed", None),
    ],
)
async def test_an_unreadable_zip_is_refused_by_what_it_holds(
    tmp_path, names, code, formats
):
    """The refusal names the formats in the ZIP, never a member, folder or GDAL text."""
    path = _zip(tmp_path / "up.zip", *names)
    failure = RuntimeError("ogrinfo failed: /vsizip/staged/secret")
    with pytest.raises(HTTPException) as caught:
        await preview_vector_file(
            mock.AsyncMock(side_effect=failure),
            path,
            None,
            job_id=uuid.uuid4(),
            downloaded=None,
        )
    detail = caught.value.detail
    assert detail["code"] == code
    assert detail.get("formats") == formats
    if any(name.lower().endswith(".3tz") for name in names):
        assert "unpack" in detail["message"].lower()
        assert ".3tz" in detail["message"]
    assert "secret" not in detail["message"] and "/vsizip" not in detail["message"]


async def test_a_zip_of_a_newer_version_is_not_an_internal_error(tmp_path):
    """A ZIP that zipfile can't read stays preview_failed and has nothing to list."""
    path = Path(_zip(tmp_path / "new.zip", "a.shp", "b.geojson"))
    data = bytearray(path.read_bytes())
    entry = data.index(b"PK\x01\x02")
    data[entry + 6 : entry + 8] = (90).to_bytes(2, "little")
    path.write_bytes(data)
    with pytest.raises(HTTPException) as caught:
        await preview_vector_file(
            mock.AsyncMock(side_effect=RuntimeError("no driver")),
            str(path),
            None,
            job_id=uuid.uuid4(),
            downloaded=None,
        )
    assert caught.value.detail["code"] == "preview_failed"
    assert left_out_formats(str(path), driver="ESRI Shapefile", layers=["a"]) == []


async def test_undecodable_zip_names_keep_the_original_preview_failure(tmp_path):
    path = Path(_zip(tmp_path / "names.zip", "café.shp"))
    path.write_bytes(path.read_bytes().replace("é".encode(), b"\xff\xff"))

    with pytest.raises(HTTPException) as caught:
        await preview_vector_file(
            mock.AsyncMock(side_effect=RuntimeError("no driver")),
            str(path),
            None,
            job_id=uuid.uuid4(),
            downloaded=path,
        )
    assert caught.value.status_code == 422
    assert caught.value.detail["code"] == "preview_failed"
    assert not path.exists()


async def test_a_file_that_is_not_a_zip_stays_preview_failed(tmp_path):
    """A truncated archive has no readable contents to name."""
    path = tmp_path / "cut.zip"
    path.write_bytes(b"PK\x03\x04 cut")
    with pytest.raises(HTTPException) as caught:
        await preview_vector_file(
            mock.AsyncMock(side_effect=RuntimeError("x")),
            str(path),
            None,
            job_id=uuid.uuid4(),
            downloaded=None,
        )
    assert caught.value.detail["code"] == "preview_failed"


@pytest.mark.parametrize(
    ("names", "driver", "layers", "layer_name", "left_out"),
    [
        ((*_SHP, "a.geojson", "b.tif"), "ESRI Shapefile", ["secret-zones"], None, ["GeoJSON", "GeoTIFF"]),
        ((*_SHP, "city.3tz"), "ESRI Shapefile", ["secret-zones"], None, ["3D Tiles"]),
        ((*_SHP, "sub/other.shp"), "ESRI Shapefile", ["secret-zones"], None, ["Shapefile"]),
        ((*_SHP, "lookup.dbf", "sub/other.shp"), "ESRI Shapefile", ["secret-zones", "lookup"], None, ["Shapefile"]),
        ((*_SHP, "lookup.dbf", "sub/secret-zones.shp"), "ESRI Shapefile", ["secret-zones", "lookup"], None, ["Shapefile"]),
        ((*_SHP, "sub/secret-zones.dbf"), "ESRI Shapefile", ["secret-zones"], None, ["DBF"]),
        (("lookup.dbf", "sub/lookup.shp"), "ESRI Shapefile", ["lookup"], None, ["Shapefile"]),
        (("folder/a.DBF", "folder/a.shp"), "ESRI Shapefile", ["a"], None, []),
        (("tables/lookup.dbf",), "ESRI Shapefile", ["lookup"], None, []),
        ((*_SHP, "other.shp"), "ESRI Shapefile", ["secret-zones", "other"], None, []),
        (("caf\u00e9.shp", "sub/caf\u00e9.shp"), "ESRI Shapefile", ["caf\u251c\u00ae"], None, ["Shapefile"]),
        (("caf\u00e9.shp",), "ESRI Shapefile", ["caf\u251c\u00ae"], None, []),
        ((*_SHP, "other.shp"), "ESRI Shapefile", ["other"], "other", []),
        ((*_SHP, "readme.txt"), "ESRI Shapefile", ["secret-zones"], None, []),
        (("a.gdb/a.gdbtable", "b.csv"), "OpenFileGDB", ["zones"], None, ["CSV"]),
        (("a.gdb/a.gdbtable", "b.ODS", "Thumbs.db"), "OpenFileGDB", ["zones"], None, ["ODS"]),
        (("a.gdb/a.gdbtable", "zones.shz", "zones.dbf"), "OpenFileGDB", ["zones"], None, ["DBF", "Shapefile"]),
        (("a.gdb/a.gdbtable", "b.xlsm", "c.psv", "d.sqlite3"), "OpenFileGDB", ["zones"], None, ["CSV", "Excel", "SQLite"]),
        (("a.gdb/a.gdbtable", "b.gmt", "c.dgn", "d.mvt", "e.pmtiles"), "OpenFileGDB", ["zones"], None, ["DGN", "GMT", "MVT", "PMTiles"]),
        (("a.ods", "b.csv"), "ODS", ["Sheet1"], None, ["CSV"]),
        (("a.gpx", "b.csv"), "GPX", ["tracks"], None, ["CSV"]),
        (("a.tab", "a.dat", "a.map", "a.id", "b.csv"), "MapInfo File", ["a"], None, ["CSV"]),
        (("a.sqlite", "b.csv"), "SQLite", ["a"], None, ["CSV"]),
        (("a.dxf", "b.csv"), "DXF", ["entities"], None, ["CSV"]),
        (("a.dgn", "b.csv"), "DGN", ["elements"], None, ["CSV"]),
        (("a.gmt", "b.csv"), "OGR_GMT", ["a"], None, ["CSV"]),
        (("a.pmtiles", "b.csv"), "PMTiles", ["zones"], None, ["CSV"]),
        (("0/0/0.mvt", "metadata.json", "b.csv"), "MVT", ["zones"], None, ["CSV"]),
        (("a.csv", "b.csv"), "CSV", ["a", "b"], None, []),
        ((*_SHP, "a.geojson"), None, ["a"], None, []),
    ],
)  # fmt: skip
async def test_a_partly_read_zip_reports_the_formats_left_out(
    tmp_path, names, driver, layers, layer_name, left_out
):
    """A ZIP that GDAL reads in part lists the data formats the import leaves out."""
    info = {
        "driver": driver,
        "layer_name": layers[0],
        "all_layers": [{"name": n} for n in layers] if len(layers) > 1 else None,
    }
    result = await preview_vector_file(
        mock.AsyncMock(return_value=info),
        _zip(tmp_path / "up.zip", *names),
        layer_name,
        job_id=uuid.uuid4(),
        downloaded=None,
    )
    assert result["left_out_formats"] == left_out


@pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="ogr2ogr not available")
@pytest.mark.parametrize(
    ("table", "expected_layers", "left_out"),
    [
        ("tables/lookup.dbf", {"roads"}, ["DBF"]),
        ("lookup.dbf", {"roads", "lookup"}, []),
    ],
)
async def test_zip_preview_warns_only_for_an_unread_dbf(
    tmp_path, table, expected_layers, left_out
):
    from app.platform.gdal_env import gdal_vector_safe_env
    from app.processing.ingest.gdal_drivers import local_input_driver_args
    from app.processing.ingest.ogr import run_ogrinfo_preview

    source = tmp_path / "source.geojson"
    source.write_text(
        '{"type":"Feature","properties":{"id":1},'
        '"geometry":{"type":"Point","coordinates":[7,47]}}'
    )
    shp = tmp_path / "roads.shp"
    subprocess.run(
        [
            "ogr2ogr",
            *local_input_driver_args(str(source)),
            "-f",
            "ESRI Shapefile",
            shp,
            source,
        ],
        env=gdal_vector_safe_env(),
        check=True,
    )
    path = tmp_path / "roads.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for suffix in (".shp", ".shx", ".dbf"):
            archive.write(shp.with_suffix(suffix), f"roads{suffix}")
        archive.write(shp.with_suffix(".dbf"), table)

    result = await preview_vector_file(
        run_ogrinfo_preview, str(path), None, job_id=uuid.uuid4(), downloaded=None
    )
    layers = result["all_layers"] or [{"name": result["layer_name"]}]
    assert {layer["name"] for layer in layers} == expected_layers
    assert result["left_out_formats"] == left_out


@pytest.mark.parametrize(
    ("path", "info", "crs_required", "outside"),
    [
        ("a.zip", {"driver": "ESRI Shapefile", "srid": None}, True, False),
        ("a.zip", {"driver": "ESRI Shapefile", "srid": 2056}, False, False),
        ("a.zip", {"driver": "CSV", "srid": None, "geometry_type": None}, False, False),
        ("a.geojson", {"driver": "GeoJSON", "srid": 4326}, False, True),
        ("a.geojson", {"driver": "GeoJSON", "srid": None}, False, True),
        ("a.geojson", {"driver": "GeoJSON", "srid": None, "crs_unresolved": True}, True, False),
        ("a.geojson", {"driver": "GeoJSON", "srid": 4326, "extent": [0, -90, 360, 90]}, False, False),
        ("a.geojson", {"driver": "GeoJSON", "srid": 4326, "extent": [-181, 0, 1, 1]}, False, True),
        ("a.geojson", {"srid": 4326, "geometry_type": "LineString", "feature_count": 1, "extent": [170, 0, 200, 1]}, False, True),
        ("a.geojson", {"driver": "GeoJSON", "srid": 4326, "extent": None}, False, False),
        ("a.geojson", {"driver": "GeoJSON", "srid": 4326, "extent": [-_INF, -_INF, _INF, _INF]}, False, False),
        ("a.geojson", {"driver": "GeoJSON", "srid": 4326, "extent": [None] * 4}, False, False),
        ("a.csv", {"driver": "CSV", "srid": None, "extent": [7, 46, 8, 47]}, False, False),
    ],
)  # fmt: skip
async def test_the_preview_says_when_the_crs_needs_the_user(
    path, info, crs_required, outside
):
    """crs_required marks an import that fails without a CRS; projected coordinates read as degrees are reported."""
    preview = mock.AsyncMock(
        return_value={
            "geometry_type": "Point",
            "extent": [2600000.0, 1200000.0, 2603600.0, 1202800.0],
            **info,
        }
    )
    result = await preview_vector_file(
        preview, path, None, job_id=uuid.uuid4(), downloaded=None
    )
    assert result["crs_required"] is crs_required
    assert result["coordinates_outside_lonlat"] is outside


@pytest.mark.parametrize("extent", [None, [7, 47, 7, 47]])
async def test_ogr_preview_samples_points_only_when_bounds_are_missing(extent):
    from app.processing.ingest import ogr

    field = {
        "type": "Point",
        "coordinateSystem": {"projjson": {"id": {"authority": "EPSG", "code": 4326}}},
    }
    if extent is not None:
        field["extent"] = extent
    point = {"type": "Point", "coordinates": [700 if extent is None else 7, 47]}
    layer = {
        "name": "places",
        "geometryFields": [field],
        "features": [{"geometry": point, "properties": {"id": 1}}],
    }
    report = {"driverShortName": "FlatGeobuf", "layers": [layer]}
    proc = mock.AsyncMock(returncode=0)
    proc.communicate.return_value = (json.dumps(report).encode(), b"")
    with (
        mock.patch("asyncio.create_subprocess_exec", return_value=proc),
        mock.patch.object(
            ogr, "geojson_sample_extents", wraps=ogr.geojson_sample_extents
        ) as sample,
    ):
        result = await preview_vector_file(
            ogr.run_ogrinfo_preview,
            "places.fgb",
            None,
            job_id=uuid.uuid4(),
            downloaded=None,
        )
    assert result["coordinates_outside_lonlat"] is (extent is None)
    if extent is not None:
        sample.assert_not_called()


@pytest.mark.parametrize("format", ["geojson", "parquet"])
@pytest.mark.parametrize(
    ("wkts", "outside"),
    [
        (["POINT (2600000 1200000)"], True),
        (["POINT (170 0)", "POINT (200 1)"], False),
        (["LINESTRING (170 0, 200 1)"], True),
        (["LINESTRING (100 0, 170 1)", "LINESTRING (180 0, 200 1)"], False),
        (["LINESTRING (100 0, 170 1)", "LINESTRING (179 0, 200 1)"], True),
    ],
)
async def test_preview_checks_longitude_shifts_per_feature(
    tmp_path, format, wkts, outside
):
    import pyarrow.parquet as pq
    from shapely import from_wkt
    from shapely.geometry import mapping

    from app.processing.export.parquet import build_geoparquet_table
    from app.processing.ingest.ogr import run_ogrinfo_preview

    path = tmp_path / f"sample.{format}"
    geometries = [from_wkt(wkt) for wkt in wkts]
    if format == "parquet":
        pq.write_table(
            build_geoparquet_table([g.wkb for g in geometries], {}, []), path
        )
    else:
        if not shutil.which("ogrinfo"):
            pytest.skip("ogrinfo not available")
        features = [
            {"type": "Feature", "properties": {}, "geometry": mapping(g)}
            for g in geometries
        ]
        path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    result = await preview_vector_file(
        run_ogrinfo_preview, str(path), None, job_id=uuid.uuid4(), downloaded=None
    )
    assert result["coordinates_outside_lonlat"] is outside


@pytest.mark.skipif(shutil.which("ogrinfo") is None, reason="ogrinfo not available")
async def test_geojson_preview_skips_an_oversized_crossing_line(tmp_path):
    from app.processing.ingest.ogr import run_ogrinfo_preview

    path = tmp_path / "lines.geojson"
    lines = [
        [[170 + i / 1000, 0] for i in range(20_000)],
        [[185, 1], [186, 1]],
    ]
    features = [
        {
            "type": "Feature",
            "properties": {"id": i},
            "geometry": {"type": "LineString", "coordinates": line},
        }
        for i, line in enumerate(lines)
    ]
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    result = await preview_vector_file(
        run_ogrinfo_preview, str(path), None, job_id=uuid.uuid4(), downloaded=None
    )
    assert result["sample_rows"] == [{"id": 0}, {"id": 1}]
    assert result["geometry_type"] in ("Line String", "LineString")
    assert not result["coordinates_outside_lonlat"]


@pytest.mark.parametrize(
    ("vertices", "bbox", "outside"),
    [
        (2, None, True),
        (2, [170, 0, 200, 1], True),
        (10_000, None, False),
        (100_000, None, False),
        (100_000, [170, 0, 200, 1], False),
    ],
)
async def test_geoparquet_preview_bounds_optional_geometry_reads(
    tmp_path, vertices, bbox, outside
):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from shapely.geometry import LineString

    from app.processing.ingest.ogr import run_ogrinfo_preview

    path = tmp_path / "lines.parquet"
    line = LineString([(170 + 30 * i / (vertices - 1), 0) for i in range(vertices)])
    other = LineString([(185, 1), (186, 1)])
    column = {"encoding": "WKB", "geometry_types": ["LineString"]}
    if bbox is not None:
        column["bbox"] = bbox
    geo = {
        "version": "1.1.0",
        "primary_column": "geometry",
        "columns": {"geometry": column},
    }
    table = pa.table({"geometry": [line.wkb, other.wkb], "id": [0, 1]})
    pq.write_table(
        table.replace_schema_metadata({b"geo": json.dumps(geo).encode()}), path
    )
    with mock.patch.object(
        pq.ParquetFile,
        "iter_batches",
        autospec=True,
        side_effect=pq.ParquetFile.iter_batches,
    ) as read:
        result = await preview_vector_file(
            run_ogrinfo_preview, str(path), None, job_id=uuid.uuid4(), downloaded=None
        )
    if vertices == 100_000:
        assert all(
            "geometry" not in call.kwargs["columns"] for call in read.call_args_list
        )
    assert result["sample_rows"] == [{"id": 0}, {"id": 1}]
    assert result["geometry_type"] == "LineString"
    assert result["coordinates_outside_lonlat"] is outside


@pytest.mark.parametrize("bbox", [[1, 2, 3, 120], [1, 2, -10, 3, 120, 20]])
async def test_geoparquet_preview_checks_the_declared_extent_beyond_the_sample(
    tmp_path, bbox
):
    import pyarrow.parquet as pq
    from shapely.geometry import Point

    from app.processing.export.parquet import build_geoparquet_table
    from app.processing.ingest.ogr import run_ogrinfo_preview

    path = tmp_path / "points.parquet"
    rows = [Point(1, 2).wkb] * 5 + [Point(3, 120).wkb]
    table = build_geoparquet_table(rows, {}, [])
    geo = json.loads(table.schema.metadata[b"geo"])
    geo["columns"]["geometry"].update(geometry_types=["Point"], bbox=bbox)
    pq.write_table(
        table.replace_schema_metadata({b"geo": json.dumps(geo).encode()}), path
    )
    with mock.patch.object(pq.ParquetFile, "iter_batches", autospec=True) as read:
        result = await preview_vector_file(
            run_ogrinfo_preview, str(path), None, job_id=uuid.uuid4(), downloaded=None
        )
    assert result["coordinates_outside_lonlat"]
    read.assert_not_called()


async def test_import_preview_passes_any_ceiling_refusal_through(
    client, admin_auth_header, test_db_session, tmp_path, monkeypatch
):
    """The import preview answers a ceiling refusal with its own code, as the re-upload preview does."""
    from app.platform.jobs.models import IngestJob
    from app.processing.ingest import router
    from tests.factories import get_user_id

    p = tmp_path / "layers.geojson"
    p.write_text('{"type":"FeatureCollection","features":[]}')
    job = IngestJob(
        source_filename="layers.geojson",
        file_path=str(p),
        created_by=await get_user_id(test_db_session, "admin"),
        status="pending",
        user_metadata={"file_type": "vector"},
    )
    test_db_session.add(job)
    await test_db_session.commit()
    monkeypatch.setattr(
        router, "run_ogrinfo_preview", mock.AsyncMock(side_effect=_CEILING)
    )

    response = await client.post(f"/ingest/preview/{job.id}", headers=admin_auth_header)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "too_many_layers"


@pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="ogr2ogr not available")
@pytest.mark.parametrize(
    ("name", "driver", "coordinates", "facts"),
    [
        ("lv95.geojson", "GeoJSON", [[2600000, 1200000]], (False, True, [])),
        ("one-bad.geojson", "GeoJSON", [[7, 47], [8, 46], [700, 47]], (False, True, [])),
        ("mixed.geojson", "GeoJSON", [[-10, 0], [200, 1]], (False, True, [])),
        ("shift.geojson", "GeoJSON", [[0, 0], [200, 1]], (False, False, [])),
        ("lonlat.geojson", "GeoJSON", [[7, 47]], (False, False, [])),
        ("empty.geojson", "GeoJSON", [], (False, False, [])),
        ("nullgeom.geojson", "GeoJSON", [None], (False, False, [])),
        ("noprj.zip", "ESRI Shapefile", [[2600000, 1200000]], (True, False, ["GeoJSON"])),
        ("lonlat.csv", None, None, (False, False, [])),
        ("plain.csv", None, None, (False, False, [])),
    ],
)  # fmt: skip
async def test_the_import_preview_answers_with_the_review_facts(
    client, admin_auth_header, test_db_session, tmp_path, name, driver, coordinates, facts
):  # fmt: skip
    """The preview route reads the CRS and archive facts from a real file, and never refuses it for them."""
    from app.platform.jobs.models import IngestJob
    from tests.factories import get_user_id

    path = tmp_path / name
    if coordinates is None:
        header = "name,longitude,latitude" if name == "lonlat.csv" else "name,a,b"
        path.write_text(f"{header}\nx,7.1,47.1\n")
    else:
        features = [
            {
                "type": "Feature",
                "properties": {"a": 1},
                "geometry": c and {"type": "Point", "coordinates": c},
            }
            for c in coordinates
        ]
        source = tmp_path / "source.geojson"
        source.write_text(
            json.dumps({"type": "FeatureCollection", "features": features})
        )
        if driver == "GeoJSON":
            source.rename(path)
        else:
            shp = tmp_path / "points.shp"
            subprocess.run(["ogr2ogr", "-f", driver, shp, source], check=True)
            with zipfile.ZipFile(path, "w") as archive:
                for part in (".shp", ".shx", ".dbf"):
                    archive.write(shp.with_suffix(part), f"points{part}")
                archive.write(source, "source.geojson")

    job = IngestJob(
        source_filename=name,
        file_path=str(path),
        created_by=await get_user_id(test_db_session, "admin"),
        status="pending",
        user_metadata={"file_type": "vector"},
    )
    test_db_session.add(job)
    await test_db_session.commit()

    response = await client.post(f"/ingest/preview/{job.id}", headers=admin_auth_header)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (
        body["crs_required"],
        body["coordinates_outside_lonlat"],
        body["left_out_formats"],
    ) == facts
