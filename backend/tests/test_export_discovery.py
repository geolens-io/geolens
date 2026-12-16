"""Download metadata must describe the representation the link serves."""

import shutil
import uuid

import pytest
from sqlalchemy import text

from app.api.main import app
from app.modules.catalog.records.service import generate_distributions
from app.processing.export import service
from tests.factories import create_dataset, get_user_id
from tests.test_export_text_formats import _drop_table, _make_table


@pytest.mark.anyio
@pytest.mark.requires_ogr2ogr
@pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="ogr2ogr not available")
@pytest.mark.parametrize("spatial", [True, False])
async def test_discovered_downloads_match_the_files(
    client, test_db_session, tmp_path, monkeypatch, spatial
):
    monkeypatch.setattr(service.settings, "upload_staging_dir", str(tmp_path))
    session = test_db_session
    if spatial:
        table = await _make_table(session, "Point", 4326, [("alpha", "POINT (1 2)")])
    else:
        table = f"exp_tbl_{uuid.uuid4().hex[:12]}"
        await session.execute(
            text(f"CREATE TABLE data.{table} (gid serial PRIMARY KEY, name varchar)")
        )
        await session.execute(text(f"INSERT INTO data.{table} (name) VALUES ('alpha')"))
    try:
        ds = await create_dataset(
            session,
            created_by=await get_user_id(session, "admin"),
            name="Downloads",
            table_name=table,
            visibility="public",
            record_type="vector_dataset" if spatial else "table",
            geometry_type="Point" if spatial else None,
            feature_count=1,
            column_info=[
                {"name": "gid", "type": "integer"},
                {"name": "name", "type": "varchar"},
            ],
        )
        rows = await generate_distributions(
            session, ds.id, ds.record_id, table, ds.geometry_type
        )
        await session.commit()
        distributions = {
            row.format: row for row in rows if row.distribution_type == "download"
        }
        record = (await client.get(f"/collections/datasets/items/{ds.id}")).json()
        assets = {
            key.removeprefix("download_"): asset
            for key, asset in record["assets"].items()
            if key.startswith("download_")
        }
        public_enum = app.openapi()["components"]["schemas"]["ExportFormat"]["enum"]
        assert (
            set(assets)
            == set(distributions)
            == (set(public_enum) if spatial else {"csv"})
        )
        assert set(record["properties"]["formats"]) == {
            a["type"] for a in assets.values()
        }
        for fmt, row in distributions.items():
            assert assets[fmt]["href"].endswith(row.url)
            response = await client.get(row.url)
            assert response.status_code == 200, fmt
            assert response.content
            assert (
                response.headers["content-type"].split(";")[0]
                == assets[fmt]["type"]
                == row.media_type
            ), fmt

        features = next(row for row in rows if row.distribution_type == "ogc_features")
        items = await client.get(features.url)
        assert items.status_code == 200
        assert items.headers["content-type"].split(";")[0] == "application/geo+json"
        assert items.json()["features"][0]["properties"]["name"] == "alpha"
    finally:
        await _drop_table(session, table)
