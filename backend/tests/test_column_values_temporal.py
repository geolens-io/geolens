"""Distinct column values serialize for every column type.

Requires the test database with migrations applied.
"""

import datetime
import uuid

import pytest
from sqlalchemy import text

from app.modules.catalog.datasets.domain.column_stats import (
    get_column_null_cardinality,
    get_column_stats,
    get_distinct_values,
)
from app.modules.catalog.datasets.domain.schemas import ColumnValuesResponse

TABLE = f"test_colvals_{uuid.uuid4().hex[:8]}"


@pytest.fixture
async def mixed_table(test_db_session):
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{TABLE} (gid serial PRIMARY KEY, tz timestamptz, "
            "ts timestamp, d date, t time, b boolean, u uuid, n numeric, big numeric, "
            "iv interval)"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{TABLE} (tz, ts, d, t, b, u, n, big, iv) VALUES "
            "('2024-03-01 12:00:00-05', '2024-03-01 17:00:00', '2024-03-01', "
            "'17:30:00', true, '11111111-1111-1111-1111-111111111111', 1.5, 1e309, "
            "'1 day')"
        )
    )
    await test_db_session.commit()
    yield TABLE
    await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{TABLE}"))
    await test_db_session.commit()


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        ("tz", "2024-03-01T17:00:00+00:00"),
        ("ts", "2024-03-01 17:00:00"),
        ("d", "2024-03-01"),
        ("t", "17:30:00"),
        ("b", True),
        ("u", "11111111-1111-1111-1111-111111111111"),
        ("n", 1.5),
        ("big", "1.0E+309"),
        ("iv", "1 day"),
    ],
)
async def test_values_serialize_in_tile_form(
    test_db_session, mixed_table, column, expected
):
    values = await get_distinct_values(test_db_session, mixed_table, column)

    assert values == [expected]
    assert type(values[0]) is type(expected)
    dumped = ColumnValuesResponse(values=values, count=1).model_dump()["values"]
    assert dumped == [expected]
    assert type(dumped[0]) is type(expected)


def test_datetime_would_not_serialize():
    with pytest.raises(ValueError):
        ColumnValuesResponse(values=[datetime.datetime.now()], count=1)


@pytest.fixture
async def table_and_matview(test_db_session, mixed_table):
    mv = f"{mixed_table}_mv"
    await test_db_session.execute(
        text(f"CREATE MATERIALIZED VIEW data.{mv} AS SELECT * FROM data.{mixed_table}")
    )
    await test_db_session.commit()
    yield mixed_table, mv
    await test_db_session.execute(text(f"DROP MATERIALIZED VIEW IF EXISTS data.{mv}"))
    await test_db_session.commit()


async def test_matview_distinct_values_match_the_table(
    test_db_session, table_and_matview
):
    table, mv = table_and_matview
    for column in ("tz", "ts", "n"):
        assert await get_distinct_values(
            test_db_session, mv, column
        ) == await get_distinct_values(test_db_session, table, column)
    assert await get_distinct_values(test_db_session, mv, "tz") == [
        "2024-03-01T17:00:00+00:00"
    ]


async def test_matview_column_stats_match_the_table(test_db_session, table_and_matview):
    table, mv = table_and_matview
    for column in ("n", "tz"):
        assert await get_column_stats(
            test_db_session, mv, column
        ) == await get_column_stats(test_db_session, table, column)
    with pytest.raises(ValueError, match="Column not found"):
        await get_column_stats(test_db_session, mv, "nope")


async def test_matview_null_cardinality_is_not_skipped(
    test_db_session, table_and_matview
):
    table, mv = table_and_matview
    on_table = await get_column_null_cardinality(test_db_session, table, ["tz", "n"])
    assert set(on_table) == {"tz", "n"}
    assert (
        await get_column_null_cardinality(test_db_session, mv, ["tz", "n"]) == on_table
    )


@pytest.fixture
async def json_table_and_matview(test_db_session):
    table = f"test_coljson_{uuid.uuid4().hex[:8]}"
    mv = f"{table}_mv"
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table} (gid serial PRIMARY KEY, j json, ja json[], "
            "jb jsonb, n numeric)"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{table} (j, ja, jb, n) VALUES "
            "('{\"a\": 1}', ARRAY['{\"a\": 1}']::json[], '{\"a\": 1}', 1), "
            "('{\"a\": 1}', ARRAY['{\"a\": 1}']::json[], '{\"a\": 1}', 2), "
            "('{\"a\": 2}', NULL, '{\"a\": 2}', NULL)"
        )
    )
    await test_db_session.execute(
        text(f"CREATE MATERIALIZED VIEW data.{mv} AS SELECT * FROM data.{table}")
    )
    await test_db_session.commit()
    yield table, mv
    await test_db_session.execute(text(f"DROP MATERIALIZED VIEW IF EXISTS data.{mv}"))
    await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table}"))
    await test_db_session.commit()


@pytest.mark.parametrize("relation", [0, 1], ids=["table", "matview"])
async def test_json_columns_count_distinct_values(
    test_db_session, json_table_and_matview, relation
):
    name = json_table_and_matview[relation]
    counts = await get_column_null_cardinality(
        test_db_session, name, ["j", "ja", "jb", "n"]
    )

    assert {k: v["distinct_count"] for k, v in counts.items()} == {
        "j": 2,
        "ja": 1,
        "jb": 2,
        "n": 2,
    }
    assert (await test_db_session.execute(text("SELECT 1"))).scalar_one() == 1
    for column in ("j", "ja"):
        stats = await get_column_stats(test_db_session, name, column)
        assert stats["data_type"] == "categorical"
        assert stats["distinct_count"] == counts[column]["distinct_count"]


@pytest.mark.parametrize("as_view", [False, True], ids=["table", "matview"])
async def test_xml_and_geometric_columns_count_distinct_values(
    test_db_session, as_view
):
    table = f"test_colxml_{uuid.uuid4().hex[:8]}"
    mv = f"{table}_mv"
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table} (gid serial PRIMARY KEY, x xml, p point, "
            "pa point[], n integer)"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{table} (x, p, pa, n) VALUES "
            "('<a/>', '(1,1)', ARRAY['(1,1)']::point[], 1), "
            "('<a/>', '(2,2)', ARRAY['(1,1)']::point[], 2)"
        )
    )
    await test_db_session.execute(
        text(f"CREATE MATERIALIZED VIEW data.{mv} AS SELECT * FROM data.{table}")
    )
    await test_db_session.commit()
    try:
        name = mv if as_view else table
        counts = await get_column_null_cardinality(
            test_db_session, name, ["x", "p", "pa", "n"]
        )
        assert {k: v["distinct_count"] for k, v in counts.items()} == {
            "x": 1,
            "p": 2,
            "pa": 1,
            "n": 2,
        }
        stats = await get_column_stats(test_db_session, name, "x")
        assert stats["data_type"] == "categorical"
        assert stats["distinct_count"] == 1
    finally:
        await test_db_session.execute(
            text(f"DROP MATERIALIZED VIEW IF EXISTS data.{mv}")
        )
        await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table}"))
        await test_db_session.commit()
