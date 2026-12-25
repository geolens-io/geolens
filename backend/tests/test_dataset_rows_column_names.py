"""The row browser shows, sorts and filters a column whatever its name.

Requires the Docker test database.
"""

import json
from urllib.parse import quote

import pytest
from httpx import AsyncClient

from app.modules.catalog.datasets.domain.column_stats import (
    get_column_null_cardinality,
)
from app.modules.catalog.datasets.domain.models import Dataset
from app.modules.catalog.datasets.domain.service_metadata import sample_example_values
from app.platform.sql_text import quote_ident
from tests.factories import (
    create_named_columns_dataset,
    drop_dataset_table,
    get_user_id,
)

pytestmark = pytest.mark.anyio

# Quoting, text() bind syntax, SQLAlchemy's own placeholders, PostgreSQL's
# length limit, and the names the page query itself uses.
NAMES = [
    "name",
    "Name",
    "Straßen Name",
    "Fläche (m²)",
    "with space",
    'dq"uote',
    '"quoted"',
    ":id",
    "co:lon",
    "a::b",
    "100%",
    "%(x)s",
    "%(f_0)s",
    "__[POSTCOMPILE_x]",
    "back\\slash",
    "back\\:slash",
    "n" * 63,
    "ü" * 31,
    "🏠",
    "123",
    "a.b",
    "a_b",
    "a]b",
    "it's",
    "; DROP TABLE x; --",
    "Anchor",
    "V",
    "v",
    "_anchor",
    "matched",
    "f_0",
    "after_gid",
    "limit",
    "GID",
]


@pytest.fixture
async def named_dataset(client: AsyncClient, test_db_session):
    dataset = await create_named_columns_dataset(
        test_db_session,
        {name: "text" for name in NAMES} | {"größe": "double precision"},
        created_by=await get_user_id(test_db_session, "admin"),
    )
    columns = ", ".join(quote_ident(name) for name in NAMES)
    connection = await test_db_session.connection()
    # Each value names its row and its column, so a mix-up shows.
    for row, size in (("b", 2), ("c", 3), ("a", 1)):
        values = ", ".join(f"'{row}{i}'" for i in range(len(NAMES)))
        await connection.exec_driver_sql(
            f'INSERT INTO data.{dataset.table_name} ({columns}, "größe") '
            f"VALUES ({values}, {size})"
        )
    await test_db_session.commit()
    yield dataset
    await drop_dataset_table(test_db_session, dataset)


async def _rows(client: AsyncClient, dataset: Dataset, **params) -> dict:
    resp = await client.get(f"/datasets/{dataset.id}/rows/", params=params)
    assert resp.status_code == 200, (params, resp.text)
    return resp.json()


async def test_every_column_is_in_the_rows_and_sortable(
    client: AsyncClient, named_dataset: Dataset
):
    body = await _rows(client, named_dataset)

    assert [c["name"] for c in body["columns"]] == [*NAMES, "größe"]
    assert set(body["sortable_columns"]) == {"gid", *NAMES, "größe"}
    assert body["rows"][0] == {
        "gid": 1,
        **{name: f"b{i}" for i, name in enumerate(NAMES)},
        "größe": 2,
    }


async def test_every_column_sorts_across_pages(
    client: AsyncClient, named_dataset: Dataset
):
    for i, name in enumerate(NAMES):
        for order, expected in (("asc", "abc"), ("desc", "cba")):
            seen, after = [], 0
            while after is not None:
                body = await _rows(
                    client, named_dataset, sort=name, order=order, limit=1, after=after
                )
                seen += [row[name] for row in body["rows"]]
                after = body["next_cursor"]
            assert seen == [f"{row}{i}" for row in expected], (name, order)


async def test_every_column_filters(client: AsyncClient, named_dataset: Dataset):
    for i, name in enumerate(NAMES):
        body = await _rows(client, named_dataset, **{f"filter[{name}]": f"C{i}"})
        assert [row["gid"] for row in body["rows"]] == [2], name
        assert (body["approximate_total"], body["total_kind"]) == (1, "exact"), name

    every = {f"filter[{name}]": f"a{i}" for i, name in enumerate(NAMES)}
    body = await _rows(client, named_dataset, **every)
    assert [row["gid"] for row in body["rows"]] == [3]


async def test_a_name_the_table_lacks_is_refused_or_ignored(
    client: AsyncClient, named_dataset: Dataset
):
    missing = 'x" OR 1=1 --'
    resp = await client.get(
        f"/datasets/{named_dataset.id}/rows/", params={"sort": missing}
    )
    assert resp.status_code == 400
    body = await _rows(client, named_dataset, **{f"filter[{missing}]": "a"})
    assert len(body["rows"]) == 3


async def test_a_cql2_filter_reads_the_table_on_a_sorted_later_page(
    client: AsyncClient, named_dataset: Dataset
):
    column = NAMES.index("V")
    cql2 = json.dumps({"op": ">", "args": [{"property": "V"}, f"a{column}"]})
    body = await _rows(client, named_dataset, filter=cql2, sort="V", limit=1, after=1)
    assert [row["V"] for row in body["rows"]] == [f"c{column}"]


@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_a_deleted_cursor_row_ends_a_sorted_read(
    client: AsyncClient, named_dataset: Dataset, test_db_session, order: str
):
    # Without its row the cursor's value reads as NULL, which the empty row 4 ties with.
    connection = await test_db_session.connection()
    table = f"data.{named_dataset.table_name}"
    await connection.exec_driver_sql(f"INSERT INTO {table} DEFAULT VALUES")
    await connection.exec_driver_sql(f"DELETE FROM {table} WHERE gid = 2")
    await test_db_session.commit()

    everything = await _rows(client, named_dataset, sort="with space", order=order)
    assert everything["rows"][-1]["gid"] == 4
    body = await _rows(client, named_dataset, sort="with space", order=order, after=2)
    assert body["rows"] == []


async def test_column_values_and_stats_read_every_column(
    client: AsyncClient, named_dataset: Dataset, admin_auth_header
):
    base = f"/datasets/{named_dataset.id}/columns"
    for i, name in enumerate(NAMES):
        resp = await client.get(
            f"{base}/{quote(name, safe='')}/values/", headers=admin_auth_header
        )
        assert resp.status_code == 200, (name, resp.text)
        assert resp.json()["values"] == [f"a{i}", f"b{i}", f"c{i}"], name

    resp = await client.get(
        f"{base}/{quote('größe')}/stats/", headers=admin_auth_header
    )
    assert (resp.json()["min"], resp.json()["max"]) == (1, 3), resp.text

    resp = await client.get(f"{base}/nosuch%20one/stats/", headers=admin_auth_header)
    assert resp.status_code == 400


async def test_the_feature_list_sorts_by_every_column(
    client: AsyncClient, named_dataset: Dataset, admin_auth_header
):
    for i, name in enumerate(NAMES):
        resp = await client.post(
            f"/datasets/{named_dataset.id}/aggregate/",
            json={"op": "rows", "columns": [name], "sort_column": name},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, (name, resp.text)
        assert f"a{i}" in resp.text, name


async def test_related_records_join_on_any_column(
    client: AsyncClient, named_dataset: Dataset, admin_auth_header
):
    base = f"/datasets/{named_dataset.id}"
    for name in ("Straßen Name", 'dq"uote', "%(x)s", "a::b"):
        resp = await client.post(
            f"{base}/relationships/",
            json={
                "target_dataset_id": str(named_dataset.id),
                "source_column": name,
                "target_column": name,
            },
            headers=admin_auth_header,
        )
        assert resp.status_code == 201, (name, resp.text)
        resp = await client.get(
            f"{base}/features/2/related/{resp.json()['id']}/",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, (name, resp.text)
        assert [row["gid"] for row in resp.json()["rows"]] == [2], name


async def test_a_repeated_gid_does_not_break_a_sorted_later_page(
    client: AsyncClient, named_dataset: Dataset, test_db_session
):
    table = f"data.{named_dataset.table_name}"
    connection = await test_db_session.connection()
    await connection.exec_driver_sql(
        f"ALTER TABLE {table} DROP CONSTRAINT {named_dataset.table_name}_pkey"
    )
    await connection.exec_driver_sql(
        f"INSERT INTO {table} (gid, name) VALUES (1, 'b9')"
    )
    await test_db_session.commit()

    for order in ("asc", "desc"):
        await _rows(client, named_dataset, sort="name", order=order, limit=1, after=1)


async def test_samples_and_counts_read_every_column(
    named_dataset: Dataset, test_db_session
):
    table = named_dataset.table_name
    counts = await get_column_null_cardinality(
        test_db_session, table, NAMES, max_columns=len(NAMES)
    )

    for i, name in enumerate(NAMES):
        assert counts[name]["distinct_count"] == 3, name
        samples = await sample_example_values(test_db_session, table, name, "text")
        assert sorted(samples or []) == [f"a{i}", f"b{i}", f"c{i}"], name
