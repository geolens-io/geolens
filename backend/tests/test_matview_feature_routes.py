"""Feature routes serve a dataset whose relation is a materialized view as a table's."""

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.modules.catalog.datasets.domain.models import Dataset
from app.modules.catalog.features.service import feature_table_exists
from app.platform.extensions import get_catalog_port
from tests.factories import get_user_id
from tests.test_ogc_features_filter import (
    _cleanup_table,
    _create_typed_table_and_dataset,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def table_and_view(client: AsyncClient, test_db_session):
    """A typed table dataset, and a second dataset over a materialized view of it."""
    admin_id = await get_user_id(test_db_session, "admin")
    table_ds = await _create_typed_table_and_dataset(
        test_db_session, created_by=admin_id
    )
    view_name = f"{table_ds.table_name}_mv"
    table_name = table_ds.table_name
    domain = f"{table_name}_dom"
    await test_db_session.execute(text(f"CREATE DOMAIN data.{domain} AS text"))
    await test_db_session.execute(
        text(f"ALTER TABLE data.{table_ds.table_name} ADD COLUMN dom_col data.{domain}")
    )
    await test_db_session.execute(
        text(f"UPDATE data.{table_ds.table_name} SET dom_col = name")
    )
    await test_db_session.execute(
        text(f"CREATE DOMAIN data.{domain}_nn AS text NOT NULL")
    )
    await test_db_session.execute(
        text(
            f"ALTER TABLE data.{table_ds.table_name} "
            f"ADD COLUMN dom_nn data.{domain}_nn DEFAULT 'x'"
        )
    )
    await test_db_session.execute(
        text(
            f"CREATE MATERIALIZED VIEW data.{view_name} AS "
            f"SELECT * FROM data.{table_ds.table_name}"
        )
    )
    await test_db_session.execute(
        text(f"GRANT SELECT ON data.{view_name} TO geolens_reader")
    )
    view_ds = await _create_typed_table_and_dataset(
        test_db_session, created_by=admin_id
    )
    old_table = view_ds.table_name
    view_ds.table_name = view_name
    await test_db_session.commit()
    await _cleanup_table(test_db_session, old_table)
    yield table_ds, view_ds
    await test_db_session.execute(
        text(f"DROP MATERIALIZED VIEW IF EXISTS data.{view_name}")
    )
    await _cleanup_table(test_db_session, table_name)
    await test_db_session.execute(
        text(f"DROP DOMAIN IF EXISTS data.{domain}, data.{domain}_nn")
    )
    await test_db_session.commit()


def _names(resp) -> list:
    return sorted((f["properties"]["name"] or "") for f in resp.json()["features"])


async def test_a_cql2_filter_matches_the_table(
    client: AsyncClient, table_and_view: tuple[Dataset, Dataset]
):
    table_ds, view_ds = table_and_view
    params = {"filter": "dom_col = 'Beta'"}
    expected = await client.get(f"/collections/{table_ds.id}/items", params=params)
    resp = await client.get(f"/collections/{view_ds.id}/items", params=params)

    assert resp.status_code == expected.status_code == 200, resp.text
    assert _names(resp) == _names(expected) == ["Beta"]


async def test_a_matching_if_none_match_is_304(
    client: AsyncClient, table_and_view: tuple[Dataset, Dataset]
):
    _, view_ds = table_and_view
    url = f"/collections/{view_ds.id}/items"
    first = await client.get(url)
    assert first.status_code == 200, first.text

    resp = await client.get(url, headers={"If-None-Match": first.headers["etag"]})

    assert resp.status_code == 304, resp.text


async def test_queryables_match_the_table(
    client: AsyncClient, table_and_view: tuple[Dataset, Dataset]
):
    table_ds, view_ds = table_and_view
    expected = await client.get(f"/collections/{table_ds.id}/queryables")
    resp = await client.get(f"/collections/{view_ds.id}/queryables")

    assert resp.status_code == expected.status_code == 200, resp.text
    assert resp.json()["properties"] == expected.json()["properties"]
    assert resp.json()["properties"]["price"] == {"type": "number"}
    assert resp.json()["properties"]["dom_col"] == {"type": "string"}


async def test_aggregate_matches_the_table(
    client: AsyncClient, table_and_view: tuple[Dataset, Dataset]
):
    table_ds, view_ds = table_and_view
    body = {"op": "count", "filter": {"op": ">", "args": [{"property": "cat"}, 1]}}
    expected = await client.post(f"/datasets/{table_ds.id}/aggregate/", json=body)
    resp = await client.post(f"/datasets/{view_ds.id}/aggregate/", json=body)

    assert resp.status_code == expected.status_code == 200, resp.text
    assert resp.json()["result"] == expected.json()["result"] == {"count": 4}


async def test_column_types_match_the_table(
    test_db_session, table_and_view: tuple[Dataset, Dataset]
):
    """The live column list of a view reads exactly as its table's does."""
    table_ds, view_ds = table_and_view
    port = get_catalog_port()
    expected = await port.get_column_info(test_db_session, table_ds.table_name)
    got = await port.get_column_info(test_db_session, view_ds.table_name)

    assert got == expected
    assert got


@pytest.mark.parametrize("which", ["table", "view"])
async def test_a_relation_the_role_cannot_read_reads_as_missing(
    test_db_session, table_and_view, which: str
):
    """The existence check and column list apply information_schema's visibility rule."""
    table_ds, view_ds = table_and_view
    name = (table_ds if which == "table" else view_ds).table_name
    port = get_catalog_port()
    await test_db_session.execute(text("SET LOCAL ROLE geolens_reader"))
    assert await feature_table_exists(test_db_session, name)
    assert await port.get_column_info(test_db_session, name)
    await test_db_session.rollback()

    await test_db_session.execute(
        text(f"REVOKE ALL ON data.{name} FROM geolens_reader, PUBLIC")
    )
    await test_db_session.commit()
    await test_db_session.execute(text("SET LOCAL ROLE geolens_reader"))
    try:
        assert not await feature_table_exists(test_db_session, name)
        assert await port.get_column_info(test_db_session, name) == []
    finally:
        await test_db_session.rollback()
