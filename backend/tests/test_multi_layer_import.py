"""A file with several layers imports only the layer the commit names."""

import hashlib
import json
import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy import select, text, update

from app.core.config import settings
from app.modules.catalog.datasets.domain.models import Dataset
from app.platform.jobs.models import IngestJob
from app.platform.jobs.router import get_retry_capability
from app.processing.ingest import ogr
from app.processing.ingest.gdal_drivers import only_layer_with_features
from app.platform.extensions.defaults_catalog_port import DefaultCatalogPort
from app.processing.ingest.tasks import reupload_file
from app.processing.ingest.tasks_staging import record_source_layer, replacement_layer
from app.processing.ingest.tasks_vector import ingest_file
from app.processing.ingest.warnings import first_names, source_parts_skipped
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


def _gpkg_with_empty(tmp: Path, *order: str) -> Path:
    """The layers in ``order``: ``places`` holds 3 points, any other none."""
    target = tmp / f"empty-{uuid.uuid4().hex[:6]}.gpkg"
    for position, name in enumerate(order):
        source = _geojson(tmp / f"{name}.geojson", 3 if name == "places" else 0)
        update = ["-update"] if position else []
        subprocess.run(
            ["ogr2ogr", "-f", "GPKG", *update, target, source, "-nln", name],
            check=True,
            capture_output=True,
        )
    return target


async def _left_out(harness: _Harness, dataset_id: uuid.UUID) -> dict | None:  # noqa: F811
    """What the dataset's newest job says it left out, read as a client does."""
    job_id = await harness.session.scalar(
        select(IngestJob.id)
        .where(IngestJob.dataset_id == dataset_id)
        .order_by(IngestJob.created_at.desc())
        .limit(1)
    )
    shown = await harness.client.get(f"/jobs/{job_id}", headers=harness.headers)
    batch = await harness.client.post(
        "/jobs/status/", json={"job_ids": [str(job_id)]}, headers=harness.headers
    )
    # Released clients refuse a kind they don't know.
    assert shown.json()["warnings"] == []
    [entry] = batch.json()["jobs"]
    assert entry["source_parts_skipped"] == shown.json()["source_parts_skipped"]
    return entry["source_parts_skipped"]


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


async def _import_without_record(harness: _Harness) -> Dataset:  # noqa: F811
    """A dataset of 3 points whose import recorded no layer, as releases before 1.38."""
    dataset = await harness.first_import(_gpkg(harness.tmp_path, single=True))
    await harness.session.execute(
        update(IngestJob)
        .where(IngestJob.dataset_id == dataset.id)
        .values(source_layer=None)
    )
    await harness.session.commit()
    return await harness.reload(dataset.id)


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
    assert "Layers: places, stops." in job.error_message
    can_retry, reason = await get_retry_capability(job)
    assert can_retry is False
    assert "choose one" in reason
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
    dataset = await _import_without_record(harness)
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


def _add_table(target: Path, name: str, header: str) -> None:
    source = target.with_name(f"{name}-{uuid.uuid4().hex[:6]}.csv")
    source.write_text(f"{header}\n{','.join('x' for _ in header.split(','))}\n")
    subprocess.run(
        ["ogr2ogr", "-update", target, source, "-nln", name],
        check=True,
        capture_output=True,
    )


_QGIS_STYLES = "f_table_name,styleName,styleQML,styleSLD"


async def test_the_qgis_style_table_is_no_second_layer(
    harness: _Harness,  # noqa: F811
):
    """One real layer imports and is replaced without a name, and is what gets loaded."""
    path = _gpkg(harness.tmp_path, single=True)
    _add_table(path, "layer_styles", _QGIS_STYLES)
    job_id = await _pending_job(harness, path)
    preview = await harness.client.post(
        f"/ingest/preview/{job_id}", headers=harness.headers
    )
    assert preview.json()["layers"] is None
    assert preview.json()["attachments_omitted"] is False
    with patch("app.processing.ingest.router.queue_ingest_job", new_callable=AsyncMock):
        accepted = await harness.client.post(
            f"/ingest/commit/{job_id}", json={"title": "One"}, headers=harness.headers
        )
    assert accepted.status_code == 202, accepted.text

    replacement = path.with_name("again.gpkg")
    shutil.copy(path, replacement)
    dataset = await harness.first_import(path)
    assert dataset.feature_count == 3
    await harness.replace(dataset, replacement)
    assert (await harness.reload(dataset.id)).feature_count == 3


async def test_the_refusal_does_not_list_the_qgis_style_table(
    harness: _Harness,  # noqa: F811
):
    path = _gpkg(harness.tmp_path)
    _add_table(path, "layer_styles", _QGIS_STYLES)
    job_id = await _pending_job(harness, path)
    await harness.client.post(f"/ingest/preview/{job_id}", headers=harness.headers)

    refused = await harness.client.post(
        f"/ingest/commit/{job_id}", json={"title": "Two"}, headers=harness.headers
    )

    assert refused.status_code == 422
    assert refused.json()["detail"]["available_layers"] == ["places", "stops"]
    assert "layer_styles" not in refused.text


@pytest.mark.parametrize(
    ("name", "header"),
    [("layer_styles", "layer,color"), ("Layer_styles2", _QGIS_STYLES)],
    ids=["own-columns", "own-name"],
)
async def test_a_table_of_the_users_own_stays_offered(tmp_path, name, header):
    path = _gpkg(tmp_path, single=True)
    _add_table(path, name, header)

    info = await ogr.run_ogrinfo(str(path))

    assert [layer["name"] for layer in info["all_layers"]] == ["places", name]


async def test_a_file_with_only_the_style_table_stays_offered(tmp_path):
    source = tmp_path / "s.csv"
    source.write_text(f"{_QGIS_STYLES}\na,b,c,d\n")
    path = tmp_path / "styles.gpkg"
    subprocess.run(
        ["ogr2ogr", "-f", "GPKG", path, source, "-nln", "layer_styles"],
        check=True,
        capture_output=True,
    )

    info = await ogr.run_ogrinfo(str(path))

    assert (info["layer_name"], info["layers_omitted"]) == ("layer_styles", False)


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


async def test_a_version_2_manifest_names_the_layer_of_its_upload(
    harness: _Harness,  # noqa: F811
):
    path = _gpkg(harness.tmp_path)
    job_id = await _pending_job(harness, path)
    key = f"layers-{uuid.uuid4().hex[:8]}"
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    source = {
        "type": "vector",
        "uri": f"upload:{job_id}",
        "checksum": f"sha256:{checksum}",
        "layer": "stops",
    }
    manifest = {
        "manifest_version": "2",
        "client": {"id": "geolens-cli", "version": "1.38.0"},
        "catalog": {"title": "Layers"},
        "datasets": [
            {
                "key": key,
                "title": key,
                "sources": [source],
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
    [result] = applied.json()["results"]
    assert (result["action"], result["job_id"]) == ("create", str(job_id)), result
    job = await harness.session.get(IngestJob, job_id)
    await harness.session.refresh(job)

    await ingest_file.func(
        job_id=str(job.id),
        file_path=job.file_path,
        user_id=str(harness.admin_id),
        attempt_id=str(job.attempt_id),
    )

    await harness.session.refresh(job)
    assert (job.status, job.source_layer) == ("complete", "stops"), job.error_message
    assert (await harness.reload(job.dataset_id)).feature_count == 2


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ([("a", 0), ("b", 3)], "b"),
        ([("a", 3), ("b", 0), ("c", 0)], "a"),
        ([("a", 3), ("b", 2)], None),
        ([("a", 0), ("b", 0)], None),
        ([("a", None), ("b", None)], None),
        ([("a", 3), ("b", None)], None),
        ([("a", 3), ("b", -1)], None),
        ([("a", 0), ("a", 3)], None),
        ([], None),
    ],
)
def test_only_one_layer_with_features_needs_no_choice(counts, expected):
    layers = [{"name": name, "feature_count": count} for name, count in counts]
    assert only_layer_with_features(layers) == expected


@pytest.mark.parametrize(
    "order", [("empty", "places"), ("places", "empty")], ids=["first", "last"]
)
async def test_the_one_layer_with_features_is_previewed_and_imported(
    harness: _Harness,  # noqa: F811
    order: tuple[str, ...],
):
    path = _gpkg_with_empty(harness.tmp_path, *order)
    replacement = path.with_name("again.gpkg")
    shutil.copy(path, replacement)
    job_id = await _pending_job(harness, path)
    preview = await harness.client.post(
        f"/ingest/preview/{job_id}", headers=harness.headers
    )
    assert (preview.json()["layer_name"], preview.json()["feature_count"]) == (
        "places",
        3,
    )
    assert {layer["name"] for layer in preview.json()["layers"]} == {*order}
    with patch("app.processing.ingest.router.queue_ingest_job", new_callable=AsyncMock):
        accepted = await harness.client.post(
            f"/ingest/commit/{job_id}", json={"title": "One"}, headers=harness.headers
        )
    assert accepted.status_code == 202, accepted.text

    left_out = {
        "empty_layers": ["empty"],
        "ignored_files": [],
        "attributes_at_risk": False,
    }
    dataset = await harness.first_import(path)
    assert dataset.feature_count == 3
    assert await _left_out(harness, dataset.id) == left_out
    await harness.replace(dataset, replacement)
    assert (await harness.reload(dataset.id)).feature_count == 3
    assert await _left_out(harness, dataset.id) == left_out


@pytest.mark.parametrize(
    ("counts", "worker", "preview"),
    [
        ([("parent", 0), ("a", 3), ("b", 2)], 0, 1),
        ([("parent", 0), ("a", 0)], 0, 0),
        ([("a", None), ("b", None)], 0, 0),
        ([("parent", 0), ("a", None), ("b", 2)], 0, 1),
        ([("parent", 0), ("a", -1)], 0, 1),
        ([("parent", 0), ("a", 3)], 1, 1),
        ([("a", 0), ("a", 3), ("b", 2)], 0, 2),
    ],
    ids=[
        "two-filled",
        "all-empty",
        "all-unknown",
        "one-unknown",
        "not-counted",
        "one-filled",
        "repeated-name",
    ],
)
def test_only_the_preview_answers_with_the_first_filled_layer(counts, worker, preview):
    data = {"layers": [{"name": name, "featureCount": n} for name, n in counts]}

    read, _ = ogr._extract_common_layer_metadata(data, None)
    shown, _ = ogr._extract_common_layer_metadata(data, None, for_preview=True)

    assert read is data["layers"][worker]
    assert shown is data["layers"][preview]


async def test_an_empty_layer_before_several_filled_ones_is_not_previewed(
    harness: _Harness,  # noqa: F811
):
    """The preview shows a filled layer, and a commit still has to name one."""
    path = _workbook(harness.tmp_path, Parent=0, Wells=3, Roads=2)
    job_id = await _pending_job(harness, path)

    shown = await harness.client.post(
        f"/ingest/preview/{job_id}", headers=harness.headers
    )
    assert (shown.json()["layer_name"], shown.json()["feature_count"]) == ("Wells", 3)

    refused = await harness.client.post(
        f"/ingest/commit/{job_id}", json={"title": "One"}, headers=harness.headers
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "layer_required"

    job = await harness.failed_import(path)
    assert job.error_code == "layer_required"


async def test_a_requested_layer_gives_no_warning_about_the_empty_one(
    harness: _Harness,  # noqa: F811
):
    path = _gpkg_with_empty(harness.tmp_path, "empty", "places")
    dataset = await harness.first_import(path, layer_name="places")
    assert await _left_out(harness, dataset.id) is None


async def test_unknown_counts_are_refused(
    harness: _Harness,  # noqa: F811
    failing,  # noqa: F811
):
    """The text report names the layers without their counts."""
    failing("-json")

    job = await harness.failed_import(
        _gpkg_with_empty(harness.tmp_path, "empty", "places")
    )

    assert job.error_code == "layer_required"


def _workbook(tmp: Path, **sheets: int) -> Path:
    """A workbook of sheets with ``sheets`` rows, and their name in each row."""
    target = tmp / f"book-{uuid.uuid4().hex[:6]}.xlsx"
    for position, (name, count) in enumerate(sheets.items()):
        source = tmp / f"{name}.csv"
        rows = "".join(f"{name},{row}\n" for row in range(count))
        source.write_text(f"sheet,number\n{rows}")
        update = ["-update"] if position else []
        # Typed columns, or a sheet without rows would read its header as one.
        subprocess.run(
            ["ogr2ogr", "-f", "XLSX", *update, target, source]
            + ["-oo", "AUTODETECT_TYPE=YES", "-nln", name],
            check=True,
            capture_output=True,
        )
    return target


async def _sheet(harness: _Harness, dataset) -> tuple[str, int]:  # noqa: F811
    rows = await harness.session.execute(
        text(f'SELECT sheet, count(*) FROM data."{dataset.table_name}" GROUP BY sheet')
    )
    [row] = rows
    return tuple(row)


async def test_a_replacement_stays_on_the_layer_the_data_came_from(
    harness: _Harness,  # noqa: F811
):
    """Also when that layer isn't the only one with rows, or the first."""
    dataset = await harness.first_import(
        _workbook(harness.tmp_path, Archive=0, Current=2)
    )
    replacement = _workbook(harness.tmp_path, Archive=4, Current=3)
    job_id = await harness.upload_job(dataset, replacement)
    preview = (await harness.preview(dataset, job_id)).json()
    assert (preview["layer_name"], preview["previous_source_layer"]) == (
        "Current",
        "Current",
    )
    await harness.commit_and_run(dataset, job_id, {})
    assert await _sheet(harness, await harness.reload(dataset.id)) == ("Current", 3)
    # The replacement recorded its layer in turn.
    await harness.replace(dataset, _workbook(harness.tmp_path, Archive=4, Current=5))
    assert await _sheet(harness, await harness.reload(dataset.id)) == ("Current", 5)


@pytest.mark.parametrize(
    "sheets", [{"Current": 0}, {"Other": 0}], ids=["empty", "gone"]
)
async def test_a_replacement_never_switches_layers_unasked(
    harness: _Harness,  # noqa: F811
    sheets: dict[str, int],
):
    dataset = await harness.first_import(
        _workbook(harness.tmp_path, Current=2, Archive=0)
    )
    replacement = _workbook(harness.tmp_path, **sheets, Archive=4)
    job_id = await harness.upload_job(dataset, replacement)

    with pytest.raises(ogr.LayerRequiredError):
        await harness.commit_and_run(dataset, job_id, {})

    run = await harness.run_for(job_id)
    assert run.error_code == "replacement_layer_missing"
    shown = await harness.client.get(f"/jobs/{job_id}", headers=harness.headers)
    message = shown.json()["error_message"]
    assert "came from layer Current" in message and "Archive" in message
    assert shown.json()["can_retry"] is False
    assert await _sheet(harness, await harness.reload(dataset.id)) == ("Current", 2)

    # Naming the other layer is the way on.
    again = replacement.with_name("again.xlsx")
    shutil.copy(replacement, again)
    await harness.replace(dataset, again, {"layer_name": "Archive"})
    assert await _sheet(harness, await harness.reload(dataset.id)) == ("Archive", 4)


async def test_a_replacement_without_a_recorded_layer_asks_for_one(
    harness: _Harness,  # noqa: F811
):
    """Even when only one layer has features."""
    dataset = await _import_without_record(harness)
    job_id = await harness.upload_job(
        dataset, _gpkg_with_empty(harness.tmp_path, "empty", "places")
    )

    with pytest.raises(ogr.LayerRequiredError):
        await harness.commit_and_run(dataset, job_id, {})

    assert (await harness.run_for(job_id)).error_code == "layer_required"


async def test_a_layer_that_was_the_only_one_is_used_beside_a_new_empty_one(
    harness: _Harness,  # noqa: F811
):
    dataset = await harness.first_import(_gpkg(harness.tmp_path, single=True))

    await harness.replace(
        dataset, _gpkg_with_empty(harness.tmp_path, "empty", "places")
    )

    assert (await harness.reload(dataset.id)).feature_count == 3


async def test_the_only_layer_of_a_replacement_can_have_any_name(
    harness: _Harness,  # noqa: F811
):
    """Yearly files often name their layer after the file."""
    dataset = await harness.first_import(_workbook(harness.tmp_path, parcels_2024=2))

    await harness.replace(dataset, _workbook(harness.tmp_path, parcels_2025=3))

    replaced = await harness.reload(dataset.id)
    assert await _sheet(harness, replaced) == ("parcels_2025", 3)


async def test_a_layer_named_in_another_case_is_recorded_as_the_file_spells_it(
    harness: _Harness,  # noqa: F811
):
    dataset = await harness.first_import(_gpkg(harness.tmp_path), layer_name="places")
    job_id = await harness.upload_job(dataset, _gpkg(harness.tmp_path))
    await harness.commit_and_run(dataset, job_id, {"layer_name": "PLACES"})
    assert (await harness.run_for(job_id)).status == "succeeded"

    await harness.replace(dataset, _gpkg(harness.tmp_path))

    assert (await harness.reload(dataset.id)).feature_count == 3


@pytest.mark.parametrize("named", [False, True], ids=["unnamed", "named"])
async def test_a_file_of_qgis_projects_is_refused(
    harness: _Harness,  # noqa: F811
    named: bool,
):
    """A saved project can hold the passwords of its data sources."""
    path = _gpkg(harness.tmp_path, single=True)
    _add_table(path, "qgis_projects", "name,metadata,content")
    if not named:
        source = harness.tmp_path / "p.csv"
        source.write_text("name,metadata,content\na,b,c\n")
        path = harness.tmp_path / "projects.gpkg"
        subprocess.run(
            ["ogr2ogr", "-f", "GPKG", path, source, "-nln", "qgis_projects"],
            check=True,
            capture_output=True,
        )
    job_id = await _pending_job(harness, path)
    body = {"layer_name": "qgis_projects"} if named else {}
    refused = await harness.client.post(
        f"/ingest/preview/{job_id}", params=body, headers=harness.headers
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "qgis_project_table"

    job = await harness.failed_import(path, **body)
    assert job.error_code == "qgis_project_table"


async def test_the_qgis_project_table_beside_an_empty_layer_is_never_picked(
    harness: _Harness,  # noqa: F811
):
    path = _gpkg_with_empty(harness.tmp_path, "empty")
    _add_table(path, "qgis_projects", "name,metadata,content")

    info = await ogr.run_ogrinfo(str(path))

    assert (info["layer_name"], info["all_layers"]) == ("empty", None)
    dataset = await harness.first_import(path)
    assert dataset.feature_count == 0


async def test_a_manifest_update_never_switches_layers_unasked(
    harness: _Harness,  # noqa: F811
):
    path = harness.tmp_path / "source.xlsx"
    shutil.copy(_workbook(harness.tmp_path, Current=2, Archive=0), path)
    key = f"switch-{uuid.uuid4().hex[:8]}"
    entry = {
        "key": key,
        "title": key,
        "sources": [{"type": "vector", "uri": path.name}],
        "publication": {"intent": "draft"},
    }
    manifest = {
        "manifest_version": "2",
        "client": {"id": "geolens-qgis", "version": "0.2.0"},
        "catalog": {"title": "Layers"},
        "datasets": [entry],
    }

    async def apply() -> dict:
        applied = await harness.client.post(
            "/ingest/manifest/apply", json=manifest, headers=harness.headers
        )
        assert applied.is_success, applied.text
        [result] = applied.json()["results"]
        return result

    with patch(
        "app.processing.ingest.manifest_service.queue_ingest_job", new=AsyncMock()
    ):
        created = await apply()
    assert created["action"] == "create", created
    job = await harness.session.get(IngestJob, uuid.UUID(created["job_id"]))
    with patch(
        "app.processing.ingest.service.resolve_file_path",
        AsyncMock(side_effect=lambda path, job_id: path),
    ):
        await ingest_file.func(
            job_id=str(job.id),
            file_path=job.file_path,
            user_id=str(harness.admin_id),
            attempt_id=str(job.attempt_id),
        )
    await harness.session.refresh(job)
    assert job.status == "complete", job.error_message
    dataset = await harness.reload(job.dataset_id)

    shutil.copy(_workbook(harness.tmp_path, Current=0, Archive=4), path)
    # Another title, so that the entry differs from the one applied.
    entry["title"] = f"{key} again"
    with patch.object(
        DefaultCatalogPort, "manifest_v2_reupload_task", return_value=harness.task
    ):
        updated = await apply()
    assert updated["action"] == "update", updated
    with (
        patch(
            "app.processing.ingest.service.resolve_file_path",
            AsyncMock(side_effect=lambda path, job_id: path),
        ),
        pytest.raises(ogr.LayerRequiredError),
    ):
        await reupload_file(**harness.task.defer_async.await_args.kwargs)

    shown = await harness.client.get(
        f"/jobs/{updated['job_id']}", headers=harness.headers
    )
    assert shown.json()["error_code"] == "replacement_layer_missing"
    assert await _sheet(harness, await harness.reload(dataset.id)) == ("Current", 2)


@pytest.mark.parametrize(
    ("rows", "counted", "body", "outcome"),
    [
        (0, True, {}, "replacement_layer_missing"),
        (3, True, {}, ("Current", 3)),
        (3, False, {}, ("Current", 3)),
        (0, True, {"layer_name": "Current"}, "blocked"),
    ],
    ids=["empty", "filled", "unknown", "empty-but-chosen"],
)
async def test_a_layer_listing_without_counts_never_hides_an_empty_layer(
    harness: _Harness,  # noqa: F811
    monkeypatch,
    rows: int,
    counted: bool,
    body: dict,
    outcome,
):
    """ogrinfo's text report lists the layers alone; reading one gives its count."""
    dataset = await harness.first_import(
        _workbook(harness.tmp_path, Current=2, Archive=0)
    )
    replacement = _workbook(harness.tmp_path, Current=rows, Archive=4)
    job_id = await harness.upload_job(dataset, replacement)
    parse = ogr._parse_text_ogrinfo
    monkeypatch.setattr(
        ogr,
        "_extract_common_layer_metadata",
        Mock(side_effect=json.JSONDecodeError("no JSON", "", 0)),
    )
    if not counted:
        monkeypatch.setattr(
            ogr,
            "_parse_text_ogrinfo",
            lambda out: {**parse(out), "feature_count": None},
        )

    if outcome == "replacement_layer_missing":
        with pytest.raises(ogr.LayerRequiredError, match="Current, Archive"):
            await harness.commit_and_run(dataset, job_id, body)
    else:
        await harness.commit_and_run(dataset, job_id, body)

    run = await harness.run_for(job_id)
    shown = await _sheet(harness, await harness.reload(dataset.id))
    if isinstance(outcome, tuple):
        assert (run.status, shown) == ("succeeded", outcome), run.error_code
    else:
        assert outcome in (run.status, run.error_code)
        assert shown == ("Current", 2)


async def test_a_restore_leaves_no_layer_on_record(harness: _Harness):  # noqa: F811
    dataset = await harness.first_import(
        _workbook(harness.tmp_path, Current=2, Archive=0)
    )
    both = _workbook(harness.tmp_path, Current=3, Archive=4)
    again = both.with_name("again.xlsx")
    shutil.copy(both, again)
    await harness.replace(dataset, both, {"layer_name": "Archive"})
    await harness.restore(await harness.reload(dataset.id), 1)
    job_id = await harness.upload_job(await harness.reload(dataset.id), again)

    with pytest.raises(ogr.LayerRequiredError):
        await harness.commit_and_run(dataset, job_id, {})

    assert (await harness.run_for(job_id)).error_code == "layer_required"
    assert await _sheet(harness, await harness.reload(dataset.id)) == ("Current", 2)


@pytest.mark.parametrize(
    ("layer", "path", "recorded"),
    [
        ("roads", "/staging/roads.gpkg", "roads"),
        ("roads", "/staging/0c1f_roads.gpkg", "roads"),
        ("0c1f_roads", "/staging/0c1f_roads.kml", None),
        ("-roads", "/staging/0c1f_roads.zip", None),
    ],
    ids=["file-kept-its-name", "staged", "staged-file-name", "dash"],
)
@pytest.mark.parametrize("several", [False, True])
def test_only_a_name_that_opens_the_layer_again_is_recorded(
    layer, path, recorded, several
):
    job = IngestJob(source_filename=f"roads{Path(path).suffix}")
    layers = [{"name": layer}, {"name": "notes"}] if several else None

    record_source_layer(job, {"layer_name": layer, "all_layers": layers}, path)

    assert job.source_layer == recorded


def test_names_from_a_source_are_cut_and_cleaned():
    whole = ["地図 – Straße.kml", "خانه\u200cها", "क्\u200dष"]
    crafted = ["n" * 2000, "n" * 2001, "a\x1b[31m\nb\u202ec", " ", *whole]

    shown = first_names(crafted + ["x"] * 30)

    assert len(shown) == 21
    assert shown[:4] == [
        "n" * 200 + "\u2026",
        "\u2026",
        "a\ufffd[31m b\ufffdc",
        "\u2026",
    ]
    assert shown[4:7] == whole


@pytest.mark.parametrize("before", [0, 150])
def test_a_password_that_reaches_past_the_cut_is_not_shown(before):
    secret = "Zq7" * 80
    name = f"{'n' * before} postgresql://bob:{secret}@h/db"

    for shown in (
        first_names([name])[0],
        source_parts_skipped(empty_layers=[name])["empty_layers"][0],
        _refusal([name, "roads"]),
        _refusal(["roads"], recorded=name),
    ):
        assert "Zq7" not in shown
        assert "postgresql://redacted@h/db" in shown


def _refusal(names: list[str], recorded: str | None = None) -> str:
    layers = [{"name": name, "feature_count": 1} for name in names]
    with pytest.raises(ogr.LayerRequiredError) as refused:
        replacement_layer(layers, recorded)
    return str(refused.value)
