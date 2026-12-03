"""A raster upload holding more than one image is refused before conversion."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import rasterio
import rasterio.shutil
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from sqlalchemy import select

from app.core.failure_reason import failure_code, redact_failure_reason
from app.platform.jobs.models import IngestJob
from app.processing.ingest.tasks_raster_common import inspect_source_raster

_SIZE = 256


def _write(path: Path, value: int, **options) -> str:
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=_SIZE,
        height=_SIZE,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_bounds(0, 0, 1, 1, _SIZE, _SIZE),
        **options,
    ) as dst:
        dst.write(np.full((1, _SIZE, _SIZE), value, dtype="uint8"))
    return str(path)


def _two_pages(path: Path) -> str:
    _write(path, 10)
    return _write(path, 200, APPEND_SUBDATASET="YES")


def _with_overviews(path: Path) -> str:
    _write(path, 10, tiled=True, blockxsize=64, blockysize=64)
    with rasterio.open(path, "r+") as dst:
        dst.build_overviews([2, 4], Resampling.average)
    return str(path)


def _with_mask_and_overviews(path: Path) -> str:
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True):
        _write(path, 10, tiled=True, blockxsize=64, blockysize=64)
        with rasterio.open(path, "r+") as dst:
            mask = np.full((_SIZE, _SIZE), 255, dtype="uint8")
            mask[:16] = 0
            dst.write_mask(mask)
            dst.build_overviews([2, 4], Resampling.nearest)
    return str(path)


def test_a_two_page_tiff_is_refused_with_its_page_count(tmp_path) -> None:
    source = _two_pages(tmp_path / "9f2c_scan.tif")

    with pytest.raises(ValueError) as exc_info:
        inspect_source_raster(source, original_filename="scan.tif")

    reason = redact_failure_reason(exc_info.value)
    assert failure_code(reason) == "raster_multiple_images"
    assert reason == (
        "The file holds 2 images (TIFF pages, a thumbnail page included, or "
        "subdatasets), so it was not imported: save each image you need as its "
        "own file and upload it on its own."
    )


def test_a_replacement_holding_several_images_reports_its_code_on_the_run(
    tmp_path,
) -> None:
    from app.processing.ingest.tasks_raster_replace import _raster_refresh_error_code

    source = _two_pages(tmp_path / "scan.tif")
    with pytest.raises(ValueError) as exc_info:
        inspect_source_raster(source, original_filename="scan.tif")

    assert _raster_refresh_error_code(exc_info.value) == "raster_multiple_images"


def test_a_thumbnail_page_counts_as_an_image(tmp_path) -> None:
    source = _write(tmp_path / "photo.tif", 10)
    with rasterio.open(
        source,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=1,
        dtype="uint8",
        APPEND_SUBDATASET="YES",
    ) as dst:
        dst.write(np.full((1, 16, 16), 99, dtype="uint8"))

    with pytest.raises(ValueError, match="holds 2 images"):
        inspect_source_raster(source, original_filename="photo.tif")


@pytest.mark.parametrize(
    "build",
    [
        lambda p: _write(p, 10),
        _with_overviews,
        _with_mask_and_overviews,
    ],
    ids=["ordinary", "overviews", "mask-and-overviews"],
)
def test_overview_and_mask_images_are_not_pages(tmp_path, build) -> None:
    source = build(tmp_path / "one.tif")

    inspection = inspect_source_raster(source, original_filename="one.tif")

    assert inspection["metadata"]["band_count"] == 1


def test_a_cog_with_a_mask_and_overviews_imports(tmp_path) -> None:
    scratch = _with_mask_and_overviews(tmp_path / "scratch.tif")
    cog = tmp_path / "cog.tif"
    with rasterio.open(scratch) as src:
        rasterio.shutil.copy(src, cog, driver="COG")

    inspection = inspect_source_raster(str(cog), original_filename="cog.tif")

    assert inspection["metadata"]["overview_levels"] == [2, 4]


@pytest.mark.anyio
async def test_the_ingest_fails_and_keeps_the_upload(test_db_session, tmp_path) -> None:
    from app.modules.auth.models import User
    from app.processing.ingest.tasks_raster import ingest_raster

    source = _two_pages(tmp_path / "scan.tif")
    admin = (
        await test_db_session.execute(select(User).where(User.username == "admin"))
    ).scalar_one()
    job = IngestJob(
        source_filename="scan.tif",
        file_path=source,
        created_by=admin.id,
        status="pending",
        user_metadata={"file_type": "raster"},
    )
    test_db_session.add(job)
    await test_db_session.commit()
    await test_db_session.refresh(job)

    with pytest.raises(ValueError):
        await ingest_raster.func(
            job_id=str(job.id),
            file_path=source,
            user_id=str(admin.id),
            attempt_id=str(job.attempt_id),
        )

    await test_db_session.refresh(job)
    assert job.status == "failed"
    assert job.dataset_id is None
    assert job.error_code == "raster_multiple_images"
    assert (job.error_message or "").startswith("The file holds 2 images")
    assert Path(source).exists()
