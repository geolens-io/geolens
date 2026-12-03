"""A nodata or CRS override keeps every overview level, built nodata-aware."""

from __future__ import annotations

import shutil

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_bounds

from app.processing.raster.cog import convert_to_cog

pytestmark = pytest.mark.skipif(
    shutil.which("gdal_translate") is None or shutil.which("gdaladdo") is None,
    reason="needs the real gdal_translate and gdaladdo (present in the worker image)",
)

_SIZE = 1024
_FILL = -9999.0


def _striped_source(path) -> str:
    """Every other column is fill; the source declares no nodata."""
    data = np.full((1, _SIZE, _SIZE), 100.0, dtype="float32")
    data[:, :, ::2] = _FILL
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=_SIZE,
        height=_SIZE,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_bounds(0, 0, 1, 1, _SIZE, _SIZE),
    ) as dst:
        dst.write(data)
    return str(path)


def _convert(tmp_path, **override) -> str:
    out = tmp_path / "out.tif"
    convert_to_cog(
        _striped_source(tmp_path / "src.tif"),
        str(out),
        "float32",
        has_internal_overviews=False,
        predictor_supported=True,
        **override,
    )
    return str(out)


def test_overviews_under_a_nodata_override_leave_the_fill_out(tmp_path) -> None:
    out = _convert(tmp_path, nodata=_FILL)

    with rasterio.open(out) as src:
        assert src.nodata == _FILL
        assert src.overviews(1) == [2, 4, 8, 16, 32]
    with rasterio.open(out, overview_level=0) as level:
        assert np.unique(level.read(1)).tolist() == [100.0]


def test_a_crs_override_keeps_every_overview_level(tmp_path) -> None:
    out = _convert(tmp_path, assign_crs=3857)

    with rasterio.open(out) as src:
        assert src.crs.to_epsg() == 3857
        assert src.overviews(1) == [2, 4, 8, 16, 32]


def test_the_scratch_copy_leaves_no_mask_sidecar(tmp_path, monkeypatch) -> None:
    from app.processing.raster import cog as cog_module

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(cog_module, "_scratch_dir", lambda: str(scratch))
    monkeypatch.setenv("GDAL_TIFF_INTERNAL_MASK", "NO")
    source = tmp_path / "masked.tif"
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True):
        with rasterio.open(
            source,
            "w",
            driver="GTiff",
            width=256,
            height=256,
            count=1,
            dtype="float32",
            crs="EPSG:4326",
            transform=from_bounds(0, 0, 1, 1, 256, 256),
        ) as dst:
            dst.write(np.full((1, 256, 256), 100.0, dtype="float32"))
            mask = np.full((256, 256), 255, dtype="uint8")
            mask[:16] = 0
            dst.write_mask(mask)

    convert_to_cog(
        str(source),
        str(tmp_path / "out.tif"),
        "float32",
        nodata=_FILL,
        has_internal_overviews=False,
        predictor_supported=True,
    )

    assert list(scratch.iterdir()) == []
