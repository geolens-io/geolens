"""A preview that names one layer of a multi-layer source still lists them all."""

import shutil
import uuid
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.processing.ingest import ogr
from tests.test_file_replacement_review import _gpkg
from tests.test_geodatabase_attachments_omitted import failing  # noqa: F401 -- fixture
from tests.test_geojson_link_crs import _collection, _geojson, _name

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
]


async def test_a_targeted_preview_describes_its_layer_and_lists_every_layer(
    tmp_path,
):
    path = _gpkg(tmp_path, "two_layers.gpkg", {"name": "n", "lanes": 2})

    info = await ogr.run_ogrinfo_preview(str(path), layer_name="other")

    assert info["layer_name"] == "other"
    assert info["feature_count"] == 3
    assert [c["name"] for c in info["columns"]] == ["other"]
    assert [row["other"] for row in info["sample_rows"]] == ["o0", "o1", "o2"]
    assert sorted(info["all_layers"], key=lambda lyr: lyr["name"]) == [
        {"name": "other", "feature_count": 3, "field_count": 1},
        {"name": "roads", "feature_count": 3, "field_count": 2},
    ]


async def test_a_targeted_preview_of_a_missing_layer_still_fails(tmp_path):
    path = _gpkg(tmp_path, "two_layers.gpkg", {"name": "n"})

    with pytest.raises(ogr.IngestionError):
        await ogr.run_ogrinfo_preview(str(path), layer_name="parcels")


def _mixed_zip(tmp_path, missing):
    path = tmp_path / "survey.zip"
    fixture = Path(__file__).parent / "fixtures" / "ingest" / "dbf_collision.zip"
    with zipfile.ZipFile(fixture) as source, zipfile.ZipFile(path, "w") as archive:
        for name in ("a", "b"):
            for part in source.namelist():
                suffix = Path(part).suffix
                if name != missing or suffix != ".prj":
                    archive.writestr(name + suffix, source.read(part))

    return path


async def _preview(monkeypatch, path, selected=None):
    from app.platform.jobs.models import IngestJob
    from app.processing.ingest import router

    job = IngestJob(
        id=uuid.uuid4(),
        source_filename=path.name,
        file_path=str(path),
        status="pending",
    )
    monkeypatch.setattr(router, "get_job_or_404", AsyncMock(return_value=job))
    monkeypatch.setattr(router, "release_connection", AsyncMock())
    monkeypatch.setattr(router, "record_preview_layers", AsyncMock())
    return await router.preview_file(job.id, layer_name=selected)


@pytest.mark.parametrize("missing", ["a", "b"])
async def test_preview_identifies_the_layer_without_a_prj(
    tmp_path, monkeypatch, missing
):
    path = _mixed_zip(tmp_path, missing)
    for selected in (None, "a", "b"):
        preview = await _preview(monkeypatch, path, selected)
        if selected:
            assert preview.layer_name == selected
        assert all(layer.feature_count > 0 for layer in preview.layers)
        assert preview.crs_required is (preview.layer_name == missing)
        assert {layer.name: layer.crs_required for layer in preview.layers} == {
            "a": missing == "a",
            "b": missing == "b",
        }


async def test_text_only_preview_leaves_the_layer_checks_open(
    tmp_path,
    monkeypatch,
    failing,  # noqa: F811
):
    failing("-json")
    preview = await _preview(monkeypatch, _mixed_zip(tmp_path, "a"))
    assert {layer.name: layer.crs_required for layer in preview.layers} == {
        "a": None,
        "b": None,
    }


@pytest.mark.parametrize("name", ["ESRI:102100", "NAD83 / UTM zone 18N"])
async def test_geojson_collection_needs_a_crs_whichever_layer_is_selected(
    tmp_path, monkeypatch, name
):
    wrap = _collection(before=f'"crs":{_name(name)},')
    path = _geojson(tmp_path, b'{"wrap":%s,"x":%s}' % (wrap, _collection()))
    for selected in ("wrap", "x"):
        preview = await _preview(monkeypatch, path, selected)
        assert preview.crs_required is (selected == "wrap")
        assert {layer.name: layer.crs_required for layer in preview.layers} == {
            "wrap": True,
            "x": False,
        }


async def test_geojson_preview_bounds_sibling_scans(tmp_path, monkeypatch):
    from app.processing.ingest import geojson_crs

    scans = []
    read = geojson_crs.declares_other_crs

    def record(path, deadline, layer_name):
        scans.append((layer_name, deadline))
        return read(path, deadline, layer_name)

    monkeypatch.setattr(geojson_crs, "declares_other_crs", record)
    members = [b'"layer%d":%s' % (i, _collection()) for i in range(12)]
    path = _geojson(tmp_path, b"{" + b",".join(members) + b"}")
    preview = await _preview(monkeypatch, path, "layer4")
    checked = {layer.name for layer in preview.layers if layer.crs_required is False}
    assert "layer4" in checked
    assert len(checked) == len(scans) == 2
    assert {name for name, _ in scans} == checked
    assert scans[1][1] <= scans[0][1]
    assert sum(layer.crs_required is None for layer in preview.layers) == 10


async def test_sibling_timeout_leaves_the_selected_collection_usable(
    tmp_path, monkeypatch
):
    from app.processing.ingest import geojson_crs

    def scan(path, deadline, layer_name):
        if layer_name == "other":
            raise geojson_crs.CrsScanTimedOut
        return False

    monkeypatch.setattr(geojson_crs, "declares_other_crs", scan)
    path = _geojson(
        tmp_path, b'{"here":%s,"other":%s}' % (_collection(), _collection())
    )
    preview = await _preview(monkeypatch, path, "here")
    assert preview.crs_required is False
    assert {layer.name: layer.crs_required for layer in preview.layers} == {
        "here": False,
        "other": None,
    }
