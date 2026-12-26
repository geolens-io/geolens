"""A preview that names one layer of a multi-layer source still lists them all."""

import shutil
import uuid
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.processing.ingest import ogr
from tests.test_file_replacement_review import _gpkg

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


@pytest.mark.parametrize("missing", ["a", "b"])
async def test_preview_identifies_the_layer_without_a_prj(
    tmp_path, monkeypatch, missing
):
    from app.platform.jobs.models import IngestJob
    from app.processing.ingest import router

    path = tmp_path / "survey.zip"
    fixture = Path(__file__).parent / "fixtures" / "ingest" / "dbf_collision.zip"
    with zipfile.ZipFile(fixture) as source, zipfile.ZipFile(path, "w") as archive:
        for name in ("a", "b"):
            for part in source.namelist():
                suffix = Path(part).suffix
                if name != missing or suffix != ".prj":
                    archive.writestr(name + suffix, source.read(part))

    job = IngestJob(
        id=uuid.uuid4(),
        source_filename=path.name,
        file_path=str(path),
        status="pending",
    )
    monkeypatch.setattr(router, "get_job_or_404", AsyncMock(return_value=job))
    monkeypatch.setattr(router, "release_connection", AsyncMock())
    monkeypatch.setattr(router, "record_preview_layers", AsyncMock())
    for selected in (None, "a", "b"):
        preview = await router.preview_file(job.id, layer_name=selected)
        if selected:
            assert preview.layer_name == selected
        assert all(layer.feature_count > 0 for layer in preview.layers)
        assert preview.crs_required is (preview.layer_name == missing)
        assert {layer.name: layer.crs_required for layer in preview.layers} == {
            "a": missing == "a",
            "b": missing == "b",
        }
