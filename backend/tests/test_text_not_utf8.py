"""A file whose text isn't UTF-8 fails with a reason that says so."""

import contextlib
import json
import shutil
import subprocess
import zipfile

import pytest

from app.platform.jobs.models import IngestJob
from app.processing.ingest.ogr import IngestionError
from tests.test_reupload_geometry_columns import (  # noqa: F401 -- fixture
    _Harness,
    harness,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]


@pytest.mark.parametrize(
    "content",
    ["name,lon,lat\nCafé,1,2\n", "größe,lon,lat\n4,1,2\n"],
    ids=["value", "header"],
)
async def test_a_windows_1252_csv_names_the_encoding(
    harness: _Harness,  # noqa: F811
    content: str,
):
    path = harness.tmp_path / "in.csv"
    path.write_bytes(content.encode("cp1252"))
    job = await harness.failed_import(path)
    assert job.error_code == "text_not_utf8"
    assert "UTF-8" in job.error_message

    path.write_bytes(content.encode("utf-8"))
    assert (await harness.first_import(path)).feature_count == 1


async def test_a_shapefile_with_an_unknown_encoding_name_says_so(
    harness: _Harness,  # noqa: F811
):
    source = harness.tmp_path / "in.geojson"
    feature = {
        "type": "Feature",
        "properties": {"name": "Łódź"},
        "geometry": {"type": "Point", "coordinates": [1, 2]},
    }
    source.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}))
    folder = harness.tmp_path / "shp"
    folder.mkdir()
    subprocess.run(
        ["ogr2ogr", folder / "in.shp", source, "-lco", "ENCODING=CP1250"],
        check=True,
        capture_output=True,
    )
    (folder / "in.cpg").write_text("ANSI 1250")
    path = harness.tmp_path / "in.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for member in folder.iterdir():
            archive.write(member, member.name)

    job = await harness.failed_import(path)

    assert job.error_code == "text_not_utf8"


async def test_a_replacement_says_so_and_keeps_the_live_rows(
    harness: _Harness,  # noqa: F811
):
    path = harness.tmp_path / "in.csv"
    path.write_text("name,lon,lat\nCafé,1,2\n", encoding="utf-8")
    dataset = await harness.first_import(path)
    path.write_bytes("name,lon,lat\nCafé,1,2\nÉcole,3,4\n".encode("cp1252"))
    job_id = await harness.upload_job(dataset, path)

    with contextlib.suppress(IngestionError):
        await harness.commit_and_run(dataset, job_id, {})

    job = await harness.session.get(IngestJob, job_id, populate_existing=True)
    assert (job.status, job.error_code) == ("failed", "text_not_utf8")
    assert (await harness.reload(dataset.id)).feature_count == 1
