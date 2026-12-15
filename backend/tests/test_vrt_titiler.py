"""Authorize a stored VRT and render it through the TiTiler proxy.

Only the render test needs the shared Compose volume, gdalbuildvrt and TiTiler.
"""

import shutil
from pathlib import Path
from urllib.request import urlopen

import numpy as np
import pytest
import rasterio
import rasterio.shutil
from rasterio.transform import from_origin
from sqlalchemy import delete

from app.core.config import settings
from app.modules.catalog.datasets.domain.models import Record
from app.platform.storage.provider import init_storage
from app.processing.raster.models import RasterAsset
from app.processing.raster.vrt import build_vrt, gdal_safe_open_env

from tests.factories import create_raster_dataset, get_user_id


@pytest.fixture(autouse=True)
def local_storage(monkeypatch):
    monkeypatch.setattr(settings, "storage_provider", "local")


@pytest.fixture
def shared_staging(client):
    """Point both the API's storage provider and TiTiler at the Compose volume."""
    try:
        with urlopen("http://titiler:8000/healthz", timeout=3) as resp:
            if resp.status != 200:
                pytest.skip("TiTiler is unavailable")
    except OSError:
        pytest.skip("TiTiler not reachable at http://titiler:8000")

    # The client fixture restores the staging directory and provider at teardown.
    settings.upload_staging_dir = "/app/staging"
    init_storage()


def _create_test_cog(cog_path: Path) -> None:
    """Create a minimal 64x64 3-band GeoTIFF using rasterio."""
    cog_path.parent.mkdir(parents=True, exist_ok=True)
    data = np.full((3, 64, 64), 128, dtype="uint8")
    with (
        gdal_safe_open_env(),
        rasterio.open(
            cog_path,
            "w",
            driver="GTiff",
            width=64,
            height=64,
            count=3,
            dtype="uint8",
            crs="EPSG:4326",
            transform=from_origin(-10, 10, 20 / 64, 20 / 64),
            tiled=True,
        ) as dataset,
    ):
        dataset.write(data)


@pytest.fixture
async def vrt_asset(test_db_session):
    """Without a build record, tile authorization must inspect the stored VRT."""
    dataset = await create_raster_dataset(
        test_db_session,
        created_by=await get_user_id(test_db_session, "admin"),
        record_type="vrt_dataset",
        source_filename="source.vrt",
    )
    asset = RasterAsset(
        dataset_id=dataset.id,
        asset_uri=f"rasters/{dataset.id}/abc123/source.vrt",
        storage_backend="local",
        band_count=3,
        dtype="uint8",
        vrt_type="mosaic",
    )
    test_db_session.add(asset)
    await test_db_session.commit()
    await test_db_session.refresh(asset)
    try:
        yield asset
    finally:
        await test_db_session.execute(
            delete(Record).where(Record.id == dataset.record_id)
        )
        await test_db_session.commit()


async def _assert_vrt_access(client, asset: RasterAsset, vrt_path: Path) -> None:
    resp = await client.get(
        "/tiles/raster-auth-check/",
        params={"dataset_id": str(asset.dataset_id)},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-geolens-asset-openpath"] == str(vrt_path)


class TestVrtTitilerProxy:
    async def test_vrt_served_via_tile_proxy(self, client, shared_staging, vrt_asset):
        """The world tile intersects this mosaic, so it must contain a PNG."""
        vrt_path = Path(settings.upload_staging_dir) / vrt_asset.asset_uri
        cog_path = vrt_path.with_name("source.cog.tif")
        try:
            _create_test_cog(cog_path)
            build_vrt("mosaic", [str(cog_path)], str(vrt_path), "finest")
            await _assert_vrt_access(client, vrt_asset, vrt_path)

            tile = await client.get(
                f"/tiles/raster-proxy/{vrt_asset.dataset_id}/0/0/0.png"
            )
            assert tile.status_code == 200, tile.text
            assert tile.content.startswith(b"\x89PNG\r\n\x1a\n")
        finally:
            shared_dir = (
                Path(settings.upload_staging_dir)
                / "rasters"
                / str(vrt_asset.dataset_id)
            )
            shutil.rmtree(shared_dir, ignore_errors=True)

    async def test_auth_check_recognizes_vrt_dataset(self, client, vrt_asset):
        """Authorization can inspect a local mosaic without a running tile server."""
        vrt_path = Path(settings.upload_staging_dir) / vrt_asset.asset_uri
        cog_path = vrt_path.with_name("source.cog.tif")
        _create_test_cog(cog_path)
        with gdal_safe_open_env():
            rasterio.shutil.copy(str(cog_path), str(vrt_path), driver="VRT")

        await _assert_vrt_access(client, vrt_asset, vrt_path)
