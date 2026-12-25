"""A file with several layers imports only the layer the commit names."""

import json
import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.config import settings
from app.platform.jobs.models import IngestJob
from app.processing.ingest import ogr
from app.processing.ingest.tasks_vector import ingest_file
from tests.test_geodatabase_attachments_omitted import (  # noqa: F401 -- fixture
    _geodatabase,
    failing,
)
from tests.test_reupload_geometry_columns import (  # noqa: F401 -- fixture
    _Harness,
    harness,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]


def _geojson(path: Path, count: int) -> Path:
    features = [
        {
            "type": "Feature",
            "properties": {"name": f"{path.stem}{i}"},
            "geometry": {"type": "Point", "coordinates": [i, i]},
        }
        for i in range(count)
    ]
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    return path


def _gpkg(tmp: Path, *, attributes: bool = False, single: bool = False) -> Path:
    """``places`` (3 points), then ``stops`` (2 points or 2 plain rows) unless single."""
    target = tmp / f"layers-{uuid.uuid4().hex[:6]}.gpkg"
    second = _geojson(tmp / "stops.geojson", 2)
    if attributes:
        second = tmp / "stops.csv"
        second.write_text("name\nstops0\nstops1\n")
    sources = [("places", _geojson(tmp / "places.geojson", 3))]
    if not single:
        sources.append(("stops", second))
    for position, (name, source) in enumerate(sources):
        update = ["-update"] if position else []
        subprocess.run(
            ["ogr2ogr", "-f", "GPKG", *update, target, source, "-nln", name],
            check=True,
            capture_output=True,
        )
    return target


def _shapefile_zip(tmp: Path, *names: str) -> Path:
    folder = tmp / f"shp-{uuid.uuid4().hex[:6]}"
    folder.mkdir()
    for name in names:
        subprocess.run(
            [
                "ogr2ogr",
                "-f",
                "ESRI Shapefile",
                folder / f"{name}.shp",
                _geojson(tmp / f"{name}.geojson", 3),
            ],
            check=True,
            capture_output=True,
        )
    target = tmp / f"{folder.name}.zip"
    with zipfile.ZipFile(target, "w") as archive:
        for member in folder.iterdir():
            archive.write(member, member.name)
    return target


async def _pending_job(harness: _Harness, path: Path) -> uuid.UUID:  # noqa: F811
    job = IngestJob(
        source_filename=path.name,
        file_path=str(path),
        created_by=harness.admin_id,
        status="pending",
    )
    harness.session.add(job)
    await harness.session.commit()
    return job.id


@pytest.mark.parametrize("attributes", [False, True], ids=["spatial", "attributes"])
async def test_a_commit_without_a_layer_is_refused_and_stays_committable(
    harness: _Harness,  # noqa: F811
    attributes: bool,
):
    """The refusal names every layer, and the same job then commits with one."""
    job_id = await _pending_job(harness, _gpkg(harness.tmp_path, attributes=attributes))
    preview = await harness.client.post(
        f"/ingest/preview/{job_id}", headers=harness.headers
    )
    assert preview.status_code == 200, preview.text

    with patch(
        "app.processing.ingest.router.queue_ingest_job", new_callable=AsyncMock
    ) as queue:
        for body in ({"title": "Two"}, {"title": "Two", "layer_name": ""}):
            refused = await harness.client.post(
                f"/ingest/commit/{job_id}", json=body, headers=harness.headers
            )
            assert refused.status_code == 422, refused.text
            detail = refused.json()["detail"]
            assert detail["code"] == "layer_required"
            assert detail["available_layers"] == ["places", "stops"]
            assert "places, stops" in detail["message"]
        queue.assert_not_awaited()

        accepted = await harness.client.post(
            f"/ingest/commit/{job_id}",
            json={"title": "Two", "layer_name": "places"},
            headers=harness.headers,
        )
    assert accepted.status_code == 202, accepted.text
    queue.assert_awaited_once()


@pytest.mark.parametrize("attributes", [False, True], ids=["spatial", "attributes"])
async def test_the_worker_refuses_layers_no_preview_listed(
    harness: _Harness,  # noqa: F811
    attributes: bool,
):
    """A commit that skipped the preview fails its job instead of keeping one layer."""
    job = await harness.failed_import(_gpkg(harness.tmp_path, attributes=attributes))

    assert job.error_code == "layer_required"
    assert "2 layers" in job.error_message
    assert job.dataset_id is None


async def test_the_worker_refuses_geodatabase_layers_beside_attachment_tables(
    harness: _Harness,  # noqa: F811
):
    path = _geodatabase(harness.tmp_path, "sites", "roads", "sites__ATTACH")

    job = await harness.failed_import(Path(path))

    assert job.error_code == "layer_required"


async def test_a_replacement_without_a_layer_leaves_the_dataset_alone(
    harness: _Harness,  # noqa: F811
):
    dataset = await harness.first_import(_gpkg(harness.tmp_path, single=True))
    version = dataset.current_version
    job_id = await harness.upload_job(dataset, _gpkg(harness.tmp_path))

    with pytest.raises(ogr.LayerRequiredError):
        await harness.commit_and_run(dataset, job_id, {})

    run = await harness.run_for(job_id)
    assert (run.status, run.error_code) == ("failed", "layer_required")
    dataset = await harness.reload(dataset.id)
    assert (dataset.feature_count, dataset.current_version) == (3, version)


async def test_a_named_layer_imports_that_layer(harness: _Harness):  # noqa: F811
    dataset = await harness.first_import(_gpkg(harness.tmp_path), layer_name="places")

    assert dataset.feature_count == 3


@pytest.mark.parametrize("kind", ["gpkg", "csv", "shapefile"])
async def test_a_file_with_one_layer_needs_no_layer_name(
    harness: _Harness,  # noqa: F811
    kind: str,
):
    if kind == "gpkg":
        path = _gpkg(harness.tmp_path, single=True)
    elif kind == "csv":
        path = harness.tmp_path / "rows.csv"
        path.write_text("name\na\nb\nc\n")
    else:
        path = _shapefile_zip(harness.tmp_path, "parcels")

    dataset = await harness.first_import(path)

    assert dataset.feature_count == 3


async def test_the_worker_refuses_a_zip_of_several_shapefiles(
    harness: _Harness,  # noqa: F811
):
    job = await harness.failed_import(
        _shapefile_zip(harness.tmp_path, "parcels", "roads")
    )

    assert job.error_code == "layer_required"


@pytest.mark.parametrize("single", [False, True])
async def test_the_text_report_lists_the_layers_too(
    tmp_path,
    failing,  # noqa: F811
    single: bool,
):
    """The fallback for an unreadable JSON report still shows a choice is needed."""
    failing("-json")

    info = await ogr.run_ogrinfo(str(_gpkg(tmp_path, single=single)))

    names = [layer["name"] for layer in info["all_layers"] or []]
    assert names == ([] if single else ["places", "stops"])


@pytest.mark.parametrize("single", [False, True], ids=["two layers", "one layer"])
async def test_a_manifest_source_without_a_layer(
    harness: _Harness,  # noqa: F811
    monkeypatch,
    single: bool,
):
    """Several layers fail with words a manifest author can act on; one layer imports."""
    path = _gpkg(harness.tmp_path, single=single)
    monkeypatch.setattr(settings, "upload_staging_dir", str(harness.tmp_path))
    key = f"layers-{uuid.uuid4().hex[:8]}"
    manifest = {
        "manifest_version": "2",
        "client": {"id": "geolens-qgis", "version": "0.2.0"},
        "catalog": {"title": "Layers"},
        "datasets": [
            {
                "key": key,
                "title": key,
                "sources": [{"type": "vector", "uri": path.name}],
                "metadata": {"crs": "EPSG:4326"},
                "publication": {"intent": "draft"},
            }
        ],
    }
    with patch(
        "app.processing.ingest.manifest_service.queue_ingest_job", new=AsyncMock()
    ):
        applied = await harness.client.post(
            "/ingest/manifest/apply", json=manifest, headers=harness.headers
        )
    assert applied.is_success, applied.text
    [result] = applied.json()["results"]
    assert result["action"] == "create", result
    job = await harness.session.get(IngestJob, uuid.UUID(result["job_id"]))
    run = {
        "job_id": str(job.id),
        "file_path": job.file_path,
        "user_id": str(harness.admin_id),
        "attempt_id": str(job.attempt_id),
    }
    with patch(
        "app.processing.ingest.service.resolve_file_path",
        AsyncMock(return_value=str(path)),
    ):
        if single:
            await ingest_file.func(**run)
        else:
            with pytest.raises(ogr.LayerRequiredError):
                await ingest_file.func(**run)

    shown = await harness.client.get(f"/jobs/{run['job_id']}", headers=harness.headers)
    body = shown.json()
    if single:
        assert body["status"] == "complete", body
        assert (await harness.reload(uuid.UUID(body["dataset_id"]))).feature_count == 3
    else:
        assert body["status"] == "failed"
        assert "2 layers" in body["error_message"]
        assert "In a publish manifest, set the source's layer." in body["error_message"]
