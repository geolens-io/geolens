"""A column name or a sandbox literal holding ``%(name)s`` text reads as written."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.anyio

LABEL = "%(label)s"
# Shares its name with binds the statements add, so a rewrite would read one.
LIMIT = "%(limit)s"


async def _driver_sql(session: AsyncSession, sql: str) -> None:
    # text() would rewrite the names this fixture creates.
    await (await session.connection()).exec_driver_sql(sql)


@pytest.fixture
async def percent_dataset(client, test_db_session):
    admin_id = await get_user_id(test_db_session, "admin")
    table = f"pct_{uuid.uuid4().hex[:10]}"
    await _driver_sql(
        test_db_session,
        f'CREATE TABLE data.{table} (gid SERIAL PRIMARY KEY, kind TEXT, "{LABEL}"'
        f' TEXT, "{LIMIT}" INTEGER, geom geometry(Point, 4326),'
        " geom_4326 geometry(Point, 4326))",
    )
    await _driver_sql(
        test_db_session, f"GRANT SELECT ON data.{table} TO geolens_reader"
    )
    await _driver_sql(
        test_db_session,
        f'INSERT INTO data.{table} (kind, "{LABEL}", "{LIMIT}", geom, geom_4326)'  # noqa: S608
        " SELECT 'k', 'row-' || i, i * 7, ST_SetSRID(ST_MakePoint(i, 0), 4326),"
        " ST_SetSRID(ST_MakePoint(i, 0), 4326) FROM generate_series(1, 2) AS i",
    )
    await test_db_session.commit()
    dataset = await create_dataset(
        test_db_session,
        created_by=admin_id,
        table_name=table,
        visibility="public",
        geometry_type="POINT",
        feature_count=2,
        column_info=[
            {"name": "kind", "type": "text"},
            {"name": LABEL, "type": "text"},
            {"name": LIMIT, "type": "integer"},
        ],
    )
    yield dataset
    await _driver_sql(test_db_session, f"DROP TABLE data.{table}")
    await test_db_session.commit()


async def test_feature_items_carry_each_percent_column_under_its_name(
    client: AsyncClient, percent_dataset
):
    resp = await client.get(f"/collections/{percent_dataset.id}/items")
    assert resp.status_code == 200, resp.text
    props = sorted(
        (f["properties"][LABEL], f["properties"][LIMIT])
        for f in resp.json()["features"]
    )
    assert props == [("row-1", 7), ("row-2", 14)]


async def test_aggregate_reads_the_named_percent_column(
    client: AsyncClient, admin_auth_header, percent_dataset
):
    stats = await client.post(
        f"/datasets/{percent_dataset.id}/aggregate/",
        json={"op": "stats", "column": LIMIT, "stats": ["count", "sum", "max"]},
        headers=admin_auth_header,
    )
    assert stats.status_code == 200, stats.text
    result = stats.json()["result"]
    assert (result["count"], result["sum"], result["max"]) == (2, 21.0, 14.0)

    counts = await client.post(
        f"/datasets/{percent_dataset.id}/aggregate/",
        json={"op": "value_counts", "column": LABEL, "limit": 5},
        headers=admin_auth_header,
    )
    assert counts.status_code == 200, counts.text
    assert sorted(v["value"] for v in counts.json()["result"]["values"]) == [
        "row-1",
        "row-2",
    ]


async def test_sandbox_query_returns_a_percent_literal_as_written(
    client: AsyncClient, admin_auth_header, percent_dataset
):
    table = percent_dataset.table_name
    resp = await client.post(
        "/query/",
        json={
            "sql": (
                f"SELECT '%(x)s' AS a, ' :x' AS b, \"{LIMIT}\" AS c"  # noqa: S608
                f" FROM data.{table} ORDER BY gid LIMIT 1"
            ),
            "restrict_tables": [table],
        },
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == [["%(x)s", " :x", 7]]
