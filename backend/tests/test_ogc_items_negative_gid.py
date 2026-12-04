"""OGC items paging follows next links to the end on a table with negative feature ids.

Requires the Docker test database.
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from tests.test_ogc_features_filter import _cleanup_table
from tests.test_ogc_features_sortby import _cataloged
from tests.test_ogc_items_repeated_gid import _uncatalog

pytestmark = pytest.mark.anyio


async def test_next_links_page_a_table_with_negative_ids_to_the_end(
    client: AsyncClient, test_db_session
):
    table = f"test_neg_{uuid.uuid4().hex[:8]}"
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table} (gid INTEGER PRIMARY KEY, "
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), name TEXT)"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{table} (gid, geom, geom_4326, name) "  # noqa: S608
            "SELECT g, ST_SetSRID(ST_MakePoint(0, 0), 4326), "
            "ST_SetSRID(ST_MakePoint(0, 0), 4326), 'n' || g "
            "FROM generate_series(-5, 4) AS g"
        )
    )
    dataset = await _cataloged(
        test_db_session, table, [{"name": "name", "type": "text"}], 10
    )
    record_id = dataset.record_id
    try:
        seen: list[str] = []
        url = f"/collections/{dataset.id}/items?limit=3"
        while url:
            resp = await client.get(url)
            assert resp.status_code == 200, resp.text
            data = resp.json()
            seen += [f["properties"]["name"] for f in data["features"]]
            url = next(
                (ln["href"] for ln in data["links"] if ln["rel"] == "next"), None
            )
            if url:
                url = url.replace("http://test/api", "")
        assert sorted(seen) == sorted(f"n{g}" for g in range(-5, 5))
    finally:
        await _uncatalog(test_db_session, record_id)
        await _cleanup_table(test_db_session, table)
