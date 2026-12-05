"""A raster whose declared uncompressed size is over MAX_RASTER_UNCOMPRESSED_MB is refused before conversion."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import rasterio
from rasterio.transform import from_bounds
from sqlalchemy import select

from app.core.config import settings
from app.core.failure_reason import failure_code, redact_failure_reason
from app.core.upload_errors import CodedRefusal
from app.platform.jobs.models import IngestJob
from app.processing.ingest.tasks_raster_common import inspect_source_raster
from tests.factories import get_user_id
from tests.test_raster_replace_1221 import raster_storage as raster_storage

pytestmark = pytest.mark.anyio

_HUGE = 200_000
# 200,000 x 200,000 x 3 bytes, rounded up to whole MB.
_HUGE_MB = 114_441


def _sparse(
    path: Path, *, width: int, height: int, count: int = 1, dtype: str = "uint8"
) -> str:
    """A tiled GeoTIFF with no tile written: a few MB whatever grid it declares."""
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=width,
        height=height,
        count=count,
        dtype=dtype,
        crs="EPSG:4326",
        transform=from_bounds(0, 0, 1, 1, width, height),
        tiled=True,
        blockxsize=512,
        blockysize=512,
        SPARSE_OK=True,
        # A classic TIFF, the kind the upload content check recognises. GDAL
        # writes one over a 4 GB grid only when compression leaves the size
        # unknown.
        compress="deflate",
        BIGTIFF="NO",
    ):
        pass
    return str(path)


async def _pending_job(session, source: str, filename: str) -> IngestJob:
    job = IngestJob(
        source_filename=filename,
        file_path=source,
        created_by=await get_user_id(session, "admin"),
        status="pending",
        user_metadata={"file_type": "raster", "title": filename},
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def test_the_preview_refuses_a_huge_sparse_raster_with_its_code(
    client, admin_auth_header, test_db_session, tmp_path
) -> None:
    source = _sparse(tmp_path / "huge.tif", width=_HUGE, height=_HUGE, count=3)
    assert Path(source).stat().st_size < 16 * 1024 * 1024
    job = await _pending_job(test_db_session, source, "huge.tif")

    resp = await client.post(f"/ingest/preview/{job.id}", headers=admin_auth_header)

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == {
        "code": "raster_too_large",
        "message": (
            f"The raster is {_HUGE_MB} MB uncompressed, from its declared width, "
            "height, bands and data type, which is more than the 20480 MB this "
            "server accepts, so it was not imported."
        ),
        "size_mb": _HUGE_MB,
        "limit_mb": 20480,
    }


async def test_the_worker_refuses_it_before_any_conversion(
    test_db_session, tmp_path
) -> None:
    from app.processing.ingest.tasks_raster import ingest_raster

    source = _sparse(tmp_path / "huge.tif", width=_HUGE, height=_HUGE, count=3)
    job = await _pending_job(test_db_session, source, "huge.tif")
    convert = MagicMock(side_effect=AssertionError("conversion started"))

    with (
        patch("app.processing.ingest.tasks_raster.check_and_prepare_cog", convert),
        pytest.raises(CodedRefusal),
    ):
        await ingest_raster.func(
            job_id=str(job.id),
            file_path=source,
            user_id=str(job.created_by),
            attempt_id=str(job.attempt_id),
        )

    convert.assert_not_called()
    await test_db_session.refresh(job)
    assert job.status == "failed"
    assert job.dataset_id is None
    assert job.error_code == "raster_too_large"
    assert (job.error_message or "").startswith(f"The raster is {_HUGE_MB} MB")


def test_a_replacement_reports_the_code_on_its_run(tmp_path) -> None:
    from app.processing.ingest.tasks_raster_replace import _raster_refresh_error_code

    source = _sparse(tmp_path / "huge.tif", width=_HUGE, height=_HUGE, count=3)

    with pytest.raises(CodedRefusal) as exc_info:
        inspect_source_raster(source, original_filename="huge.tif")

    assert _raster_refresh_error_code(exc_info.value) == "raster_too_large"
    assert failure_code(redact_failure_reason(exc_info.value)) == "raster_too_large"


async def test_a_small_raster_still_ingests(
    test_db_session, raster_storage, tmp_path
) -> None:
    from app.processing.ingest.tasks_raster import ingest_raster

    source = _sparse(tmp_path / "small.tif", width=256, height=256, count=3)
    job = await _pending_job(test_db_session, source, "small.tif")
    job_id = job.id

    with patch("app.processing.embeddings.helpers.defer_embedding", new=AsyncMock()):
        await ingest_raster.func(
            job_id=str(job.id),
            file_path=source,
            user_id=str(job.created_by),
            attempt_id=str(job.attempt_id),
        )

    test_db_session.expire_all()
    status, dataset_id = (
        await test_db_session.execute(
            select(IngestJob.status, IngestJob.dataset_id).where(IngestJob.id == job_id)
        )
    ).one()
    assert status == "complete"
    assert dataset_id is not None


# 1 MB is 131,072 pixels of two float32 bands.
@pytest.mark.parametrize(
    ("height", "count", "dtype", "refused"),
    [
        (256, 2, "float32", False),
        (257, 2, "float32", True),
        (256, 3, "float32", True),
        (256, 2, "float64", True),
        (256, 4, "uint16", False),
        (512, 1, "complex_int16", False),
        (513, 1, "complex_int16", True),
    ],
    ids=[
        "at-the-limit",
        "one-row-over",
        "a-third-band",
        "wider-samples",
        "more-narrower-bands",
        "complex-at-the-limit",
        "complex-over",
    ],
)
def test_the_limit_counts_bands_and_sample_width(
    monkeypatch, tmp_path, height, count, dtype, refused
) -> None:
    monkeypatch.setattr(settings, "max_raster_uncompressed_mb", 1)
    source = _sparse(
        tmp_path / "r.tif", width=512, height=height, count=count, dtype=dtype
    )

    if refused:
        with pytest.raises(CodedRefusal) as exc_info:
            inspect_source_raster(source, original_filename="r.tif")
        assert exc_info.value.code == "raster_too_large"
        assert exc_info.value.values["limit_mb"] == 1
        assert exc_info.value.values["size_mb"] == 2
    else:
        inspection = inspect_source_raster(source, original_filename="r.tif")
        assert inspection["metadata"]["band_count"] == count
