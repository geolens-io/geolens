"""A raster swap replaces the managed GeoTIFF distribution and keeps manual ones."""

from sqlalchemy import select

from app.modules.catalog.datasets.domain.models import RecordDistribution
from app.processing.ingest.tasks_raster_swap import _upsert_managed_asset_rows

from tests.factories import create_dataset, get_user_id


async def test_swap_keeps_a_manual_geotiff_distribution(test_db_session) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(test_db_session, created_by=admin_id)
    mirror = "https://mirror.example.org/dem.tif"
    test_db_session.add_all(
        [
            RecordDistribution(
                record_id=dataset.record_id,
                distribution_type="download",
                format="geotiff",
                url="rasters/old/data.tif",
            ),
            RecordDistribution(
                record_id=dataset.record_id,
                distribution_type="download",
                format="geotiff",
                url=mirror,
            ),
        ]
    )
    await test_db_session.commit()

    await _upsert_managed_asset_rows(
        test_db_session,
        dataset_id=dataset.id,
        record_id=dataset.record_id,
        cog_key="rasters/new/data.tif",
        ql256_key="rasters/new/ql256.png",
        ql512_key="rasters/new/ql512.png",
        cog_size=10,
    )
    await test_db_session.commit()

    urls = (
        await test_db_session.scalars(
            select(RecordDistribution.url).where(
                RecordDistribution.record_id == dataset.record_id,
                RecordDistribution.format == "geotiff",
            )
        )
    ).all()
    assert sorted(urls) == sorted([mirror, "rasters/new/data.tif"])
