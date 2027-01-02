"""The cluster tile route clusters only the points a CQL2 ``filter`` keeps."""

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select, text

from app.core.config import settings
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.processing.tiles import pool as pool_module
from app.processing.tiles import service
from app.processing.tiles.cluster_filter import validated_digest
from app.processing.tiles.router import _cluster_cache_table_key

from tests.factories import get_user_id
from tests.test_cql2_malformed_input import (  # noqa: F401
    _BAD_BBOXES,
    _BUDGET_S,
    _FRACTIONS,
    _at_the_limits,
    _bbox_filters,
    _fraction_stamps,
    cpu_budget,
)
from tests.test_tile_mixed_case_columns import _keys_and_strings

pytest_plugins = ["tests.test_tiles"]

pytestmark = pytest.mark.usefixtures("_init_tile_pool_for_tests")

# Every point sits at one spot, so at a low zoom they form a single cluster.
_ROWS = [
    ("a", 1.0, 2001),
    ("a", 2.0, 2002),
    ("a", 3.0, 2003),
    ("b", 4.0, 2004),
    ("b", 5.0, 2005),
]


@pytest.fixture
async def cluster_table(test_db_session):
    table_name = f"cluster_filter_{uuid.uuid4().hex[:8]}"
    user_id = await get_user_id(test_db_session, settings.geolens_admin_username)
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table_name} ("
            f"  gid SERIAL PRIMARY KEY, name TEXT, score DOUBLE PRECISION, yr INTEGER,"
            f'  flag BOOLEAN, seen DATE, ts TIMESTAMPTZ, uid UUID, r REAL, "Mixed" TEXT,'
            f"  geom_4326 GEOMETRY(Point, 4326))"
        )
    )
    for name, score, yr in _ROWS:
        await test_db_session.execute(
            text(
                f"INSERT INTO data.{table_name} "  # noqa: S608
                f'(name, score, yr, flag, seen, ts, uid, r, "Mixed", geom_4326) VALUES '
                f"(:name, :score, :yr, :flag, make_date(:yr, 1, 1), "
                f"make_timestamptz(:yr, 1, 1, 0, 0, 0, 'UTC'), :uid, :r, :name, "
                f"ST_SetSRID(ST_MakePoint(0.1, 0.1), 4326))"
            ),
            {
                "name": name,
                "score": score,
                "yr": yr,
                "flag": name == "a",
                "r": score,
                "uid": uuid.uuid5(uuid.NAMESPACE_DNS, str(yr)),
            },
        )
    record = Record(
        title="Cluster filter test",
        visibility="public",
        record_status="published",
        created_by=user_id,
    )
    test_db_session.add(record)
    await test_db_session.flush()
    test_db_session.add(
        Dataset(
            record_id=record.id,
            table_name=table_name,
            srid=4326,
            geometry_type="Point",
            feature_count=len(_ROWS),
            source_format="geojson",
            source_filename="test.geojson",
            column_info=[
                {"name": "gid", "type": "integer"},
                {"name": "name", "type": "text"},
                {"name": "score", "type": "double precision"},
                {"name": "yr", "type": "integer"},
                {"name": "geom_4326", "type": "geometry"},
            ],
        )
    )
    await test_db_session.commit()
    yield table_name
    await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table_name}"))
    await test_db_session.commit()


async def _cluster_count(
    client: AsyncClient, table: str, flt: dict | None
) -> str | None:
    """The cluster's point_count_abbreviated at z0, None when no cluster formed."""
    params = {"filter": json.dumps(flt)} if flt is not None else None
    resp = await client.get(f"/tiles/clusters/data.{table}/0/0/0.pbf", params=params)
    if resp.status_code == 204:
        return None
    assert resp.status_code == 200, resp.text
    keys, strings = _keys_and_strings(resp.content)
    return (
        next((s for s in strings if s.isdigit()), None)
        if "point_count" in keys
        else None
    )


def _cmp(op: str, prop: str, value) -> dict:
    return {"op": op, "args": [{"property": prop}, value]}


async def test_filter_narrows_the_clustered_points(client, cluster_table):
    assert await _cluster_count(client, cluster_table, None) == "5"
    assert await _cluster_count(client, cluster_table, _cmp("=", "name", "a")) == "3"
    assert await _cluster_count(client, cluster_table, _cmp(">=", "score", 4.0)) == "2"
    assert (
        await _cluster_count(
            client,
            cluster_table,
            {"op": "in", "args": [{"property": "yr"}, [2001, 2005]]},
        )
        == "2"
    )


async def test_nested_and_or_groups_narrow_the_clustered_points(client, cluster_table):
    # A saved filter and a dashboard pick of a value or no value, as the viewer nests them.
    nested = {
        "op": "and",
        "args": [
            {"op": "or", "args": [_cmp("=", "name", "b"), _cmp("=", "yr", 2001)]},
            {
                "op": "or",
                "args": [
                    _cmp(">=", "score", 4.5),
                    {"op": "isNull", "args": [{"property": "name"}]},
                    {
                        "op": "and",
                        "args": [_cmp("<", "score", 2.0), _cmp("=", "name", "a")],
                    },
                ],
            },
        ],
    }
    # yr 2001 (score 1.0, name a) and yr 2005 (score 5.0, name b).
    assert await _cluster_count(client, cluster_table, nested) == "2"


async def test_filter_leaving_one_point_forms_no_cluster(client, cluster_table):
    assert await _cluster_count(client, cluster_table, _cmp("=", "yr", 2004)) is None


async def test_filter_matching_nothing_yields_an_empty_tile(client, cluster_table):
    resp = await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf",
        params={"filter": json.dumps(_cmp("=", "name", "zzz"))},
    )
    assert resp.status_code == 204


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not json",
        json.dumps(_cmp("=", "seen", "2004-01-01junk")),
        json.dumps(_cmp("=", "no_such_column", "a")),
        json.dumps(
            {
                "op": "s_intersects",
                "args": [
                    {"property": "geometry"},
                    {"type": "Point", "coordinates": [0, 0]},
                ],
            }
        ),
        json.dumps({"op": "bogus", "args": []}),
    ],
)
async def test_invalid_filter_is_a_400(client, cluster_table, bad):
    resp = await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf", params={"filter": bad}
    )
    assert resp.status_code == 400


async def test_values_are_binds_not_sql(client, cluster_table):
    hostile = _cmp("=", "name", "a' OR '1'='1")
    assert await _cluster_count(client, cluster_table, hostile) is None


async def test_the_filter_is_part_of_the_cache_key():
    kwargs = dict(
        dataset_id=uuid.uuid4(),
        publication_version=1,
        tile_cache_version=1,
        cluster_radius=48,
        cluster_max_zoom=14,
    )
    one = validated_digest(json.dumps(_cmp("=", "name", "a")))
    two = validated_digest(json.dumps(_cmp("=", "name", "b")))
    reordered = validated_digest(
        json.dumps({"args": [{"property": "name"}, "a"], "op": "="})
    )
    keys = {
        _cluster_cache_table_key("t", filter_digest=digest, **kwargs)
        for digest in (None, one, two)
    }
    assert len(keys) == 3
    assert one == reordered


_TYPED = [
    ({"op": "=", "args": [{"property": "flag"}, True]}, "3"),
    ({"op": ">=", "args": [{"property": "seen"}, {"date": "2004-01-01"}]}, "2"),
    (
        {
            "op": "<",
            "args": [{"property": "ts"}, {"timestamp": "2003-06-01T00:00:00Z"}],
        },
        "3",
    ),
    (
        {
            "op": "=",
            "args": [{"property": "uid"}, str(uuid.uuid5(uuid.NAMESPACE_DNS, "2001"))],
        },
        None,
    ),
    ({"op": ">", "args": [{"property": "r"}, 3.5]}, "2"),
    ({"op": "=", "args": [{"property": "Mixed"}, "a"]}, "3"),
]


@pytest.mark.parametrize(("flt", "expected"), _TYPED)
async def test_filter_on_each_column_type(client, cluster_table, flt, expected):
    assert await _cluster_count(client, cluster_table, flt) == expected


async def test_incomparable_columns_are_a_400_not_a_503(client, cluster_table):
    flt = {"op": "=", "args": [{"property": "name"}, {"property": "yr"}]}
    resp = await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf",
        params={"filter": json.dumps(flt)},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize(
    "bad", [json.dumps(_cmp("=", "no_such_column", "a")), "not json"]
)
async def test_an_invalid_filter_does_not_reveal_a_private_dataset(
    client, cluster_table, test_db_session, bad
):
    dataset = (
        await test_db_session.execute(
            select(Dataset).where(Dataset.table_name == cluster_table)
        )
    ).scalar_one()
    record = await test_db_session.get(Record, dataset.record_id)
    record.visibility = "private"
    await test_db_session.commit()

    resp = await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf",
        params={"filter": bad},
    )

    assert resp.status_code in (401, 403, 404)


@pytest.mark.parametrize(
    ("tile_columns", "column", "expected_status"),
    [(["name"], "name", 200), (["name"], "score", 400), ([], "name", 400)],
)
async def test_filter_reads_only_the_columns_the_dataset_exposes(
    client, cluster_table, test_db_session, tile_columns, column, expected_status
):
    dataset = (
        await test_db_session.execute(
            select(Dataset).where(Dataset.table_name == cluster_table)
        )
    ).scalar_one()
    dataset.tile_columns = tile_columns
    await test_db_session.commit()
    value = "a" if column == "name" else 1.0

    resp = await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf",
        params={"filter": json.dumps(_cmp("=", column, value))},
    )

    assert resp.status_code == expected_status


class _RecordingCache:
    def __init__(self):
        self.keys = []

    async def get(self, key, *args, **kwargs):
        self.keys.append(key)

    async def set(self, key, *args, **kwargs):
        pass

    async def generation(self, table):
        return ""


async def test_the_route_keys_filtered_tiles_apart_from_unfiltered(
    client, cluster_table, monkeypatch
):
    cache = _RecordingCache()
    monkeypatch.setattr("app.processing.tiles.router.get_tile_cache", lambda: cache)
    flt = json.dumps(_cmp("=", "name", "a"))

    await client.get(f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf")
    await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf", params={"filter": flt}
    )

    plain, plain_retry, filtered, filtered_retry = cache.keys
    assert (plain, filtered) == (plain_retry, filtered_retry)
    assert ":f" not in plain.rsplit(":cluster:", 1)[1]
    assert filtered.endswith(f":f{validated_digest(flt)}")


@pytest.mark.parametrize(
    ("flt", "expected"),
    [
        (_cmp(">=", "seen", "2004-01-01"), "2"),
        (_cmp("<", "ts", "2003-06-01"), "3"),
        (_cmp("<", "ts", "2003-06-01T00:00:00Z"), "3"),
        (_cmp("<", "ts", "2001-01-01 06:30:00"), None),
        (_cmp("<", "ts", "2003-06-01t00:00:00z"), "3"),
        (_cmp("<=", "ts", "2003-01-01T02:00:00+02:00"), "3"),
        (_cmp("<=", "ts", "2003-01-01T02:00:00 +02:00"), "3"),
        (_cmp("<=", "ts", "2003-01-01 02:00:00 +0300"), "2"),
        (_cmp("<=", "ts", "2003-01-01 00:00:00 Z"), "3"),
        (
            {
                "op": "<",
                "args": [{"property": "seen"}, {"timestamp": "2004-01-01T12:00:00Z"}],
            },
            "4",
        ),
        (
            {
                "op": "<",
                "args": [{"timestamp": "2004-01-01T12:00:00Z"}, {"property": "seen"}],
            },
            None,
        ),
        ({"op": "<", "args": ["2003-01-01", {"property": "seen"}]}, "2"),
        (_cmp(">", "ts", "2001-01-01 06:30:00"), "4"),
        (
            {"op": "in", "args": [{"property": "seen"}, ["2001-01-01", "2005-01-01"]]},
            "2",
        ),
        (
            {
                "op": "between",
                "args": [{"property": "seen"}, "2002-01-01", "2004-01-01"],
            },
            "3",
        ),
    ],
)
async def test_plain_string_dates_are_typed_by_the_server(
    client, cluster_table, flt, expected
):
    assert await _cluster_count(client, cluster_table, flt) == expected


@pytest.mark.parametrize("fraction", _FRACTIONS)
async def test_a_fraction_before_the_offset_reads_as_the_same_instant(
    client, cluster_table, test_db_session, fraction
):
    await test_db_session.execute(
        text(f"UPDATE data.{cluster_table} SET ts = :instant WHERE name = 'a'"),
        {"instant": datetime(2021, 6, 15, 12, 34, 56, _FRACTIONS[fraction], UTC)},
    )
    await test_db_session.commit()

    for stamp in _fraction_stamps(fraction):
        for literal in (stamp, {"timestamp": stamp}):
            flt = _cmp("=", "ts", literal)
            assert await _cluster_count(client, cluster_table, flt) == "3", literal


# The cluster route takes CQL2 JSON of at most 4,096 characters.
_JSON_AT_THE_LIMITS = {
    name: expr
    for name, (lang, expr) in _at_the_limits(4_096).items()
    if lang == "cql2-json"
}


@pytest.mark.parametrize("name", _JSON_AT_THE_LIMITS)
async def test_a_filter_at_the_limits_is_answered_promptly(
    client,
    cluster_table,
    cpu_budget,  # noqa: F811
    name,
):
    started = time.process_time()
    resp = await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf",
        params={"filter": _JSON_AT_THE_LIMITS[name]},
    )

    assert resp.status_code == 400, resp.text
    assert time.process_time() - started < _BUDGET_S


@pytest.mark.parametrize("bbox", _BAD_BBOXES)
async def test_a_bbox_that_isnt_finite_numbers_is_a_400(client, cluster_table, bbox):
    for expr in _bbox_filters(_BAD_BBOXES[bbox]).values():
        resp = await client.get(
            f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf", params={"filter": expr}
        )
        assert resp.status_code == 400, resp.text
        assert "a bbox takes four or six finite numbers" in resp.text


@pytest.mark.parametrize(
    "flt",
    [
        '{"op":"=","args":[{"property":[1]},"a"]}',
        '{"op":"=","args":["a",{"property":{"a":1}}]}',
        '{"op":"=","args":[{"property":{"a":1}},1]}',
        '{"op":"=","args":[{"property":[]},1]}',
        '{"op":"in","args":[{"property":{"a":1}},[1]]}',
        '{"op":"in","args":[{"property":[]},[1]]}',
        '{"op":"isNull","args":[{"property":{"a":1}}]}',
        '{"op":"isNull","args":[{"property":[]}]}',
        '{"op":"s_intersects","args":[{"property":"name"},{"type":"Point","coordinates":'
        + "[" * 1_900
        + "]" * 1_900
        + "}]}",
    ],
)
async def test_a_filter_the_walks_cant_read_is_a_400(client, cluster_table, flt):
    resp = await client.get(
        f"/tiles/clusters/data.{cluster_table}/0/0/0.pbf", params={"filter": flt}
    )

    assert resp.status_code == 400, resp.text


@asynccontextmanager
async def _one_connection_pool(monkeypatch, **options):
    """A tile pool whose every request runs on the same connection."""
    dsn = settings.test_database_url.replace("postgresql+asyncpg://", "postgresql://")
    options = {"command_timeout": 10, **options}
    async with asyncpg.create_pool(dsn=dsn, min_size=1, max_size=1, **options) as pool:
        monkeypatch.setattr(pool_module, "_tile_pool", pool)
        monkeypatch.setattr(
            service, "TILE_POOL_COMMAND_TIMEOUT_SECONDS", options["command_timeout"]
        )
        monkeypatch.setattr("app.processing.tiles.router.get_tile_cache", lambda: None)
        yield pool


async def _prepared_tiles(executor) -> list[str]:
    rows = await executor.fetch("SELECT statement FROM pg_prepared_statements")
    return [sql for (sql,) in rows if "ST_AsMVT" in sql]


async def test_a_filtered_tile_stays_prepared_on_no_connection(
    client, cluster_table, monkeypatch
):
    async with _one_connection_pool(monkeypatch) as pool:
        for terms in range(1, 5):
            is_null = {"op": "isNull", "args": [{"property": "name"}]}
            expr = {"op": "or", "args": [_cmp("=", "name", "a"), *[is_null] * terms]}
            assert await _cluster_count(client, cluster_table, expr) == "3"
            assert await _prepared_tiles(pool) == []

        for _ in range(2):
            assert await _cluster_count(client, cluster_table, None) == "5"
        assert len(await _prepared_tiles(pool)) == 1


@pytest.mark.parametrize(
    ("filter_sql", "limit", "raised"),
    [
        ("name = yr", None, HTTPException),
        ("1 / (yr - yr) = 1", None, HTTPException),
        ("pg_sleep(30) IS NOT NULL", "command_timeout", TimeoutError),
        ("pg_sleep(30) IS NOT NULL", "cancel", asyncio.CancelledError),
    ],
)
async def test_a_filtered_tile_that_fails_leaves_the_connection_clean(
    client, cluster_table, monkeypatch, filter_sql, limit, raised
):
    options = {"command_timeout": 1} if limit == "command_timeout" else {}
    async with _one_connection_pool(monkeypatch, **options) as pool:
        backend = await pool.fetchval("SELECT pg_backend_pid()")

        started = time.monotonic()
        request = asyncio.create_task(
            service.get_cluster_tile(
                pool, cluster_table, 0, 0, 0, filter_sql=filter_sql
            )
        )
        # test-wait: the query has to be running on the server when it is cancelled
        await asyncio.wait([request], timeout=1 if limit == "cancel" else None)
        request.cancel()
        with pytest.raises(raised):
            await request
        assert time.monotonic() - started < 10

        assert pool.get_idle_size() == 1
        assert await pool.fetchval("SELECT pg_backend_pid()") == backend
        assert await _prepared_tiles(pool) == []
        assert await _cluster_count(client, cluster_table, _cmp("=", "name", "a"))


async def test_a_filtered_tile_has_one_time_limit(client, cluster_table, monkeypatch):
    """A second's wait for a lock leaves the query half a second of its 1.5."""
    async with _one_connection_pool(monkeypatch, command_timeout=1.5) as pool:
        dsn = settings.test_database_url.replace("+asyncpg", "")
        blocker = await asyncpg.connect(dsn)
        try:
            transaction = blocker.transaction()
            await transaction.start()
            await blocker.execute(
                f"LOCK TABLE data.{cluster_table} IN ACCESS EXCLUSIVE MODE"
            )
            request = asyncio.create_task(
                service.get_cluster_tile(
                    pool,
                    cluster_table,
                    0,
                    0,
                    0,
                    filter_sql="(SELECT pg_sleep(1)) IS NOT NULL",
                )
            )
            # test-wait: the lock has to hold up the prepare for part of the limit
            await asyncio.sleep(1)
            await transaction.rollback()
            with pytest.raises(TimeoutError):
                await request
        finally:
            await blocker.close()


async def test_a_filtered_tile_runs_in_the_callers_transaction_and_role(
    client, cluster_table, monkeypatch
):
    async with _one_connection_pool(monkeypatch) as pool, pool.acquire() as conn:
        login = await conn.fetchval("SELECT current_user")
        async with conn.transaction():
            await pool_module.set_tenant_role_for_tile_request(conn, None)
            transaction = await conn.fetchval("SELECT pg_current_xact_id()::text")
            tile = await service.get_cluster_tile(
                pool,
                cluster_table,
                0,
                0,
                0,
                filter_sql="current_user = $7 AND pg_current_xact_id()::text = $8",
                filter_params=("geolens_reader", transaction),
                conn=conn,
            )
            assert tile is not None
            assert await conn.fetchval("SELECT current_user") == "geolens_reader"
        assert await conn.fetchval("SELECT current_user") == login


async def test_an_external_pooler_leaves_a_filtered_tile_to_fetchrow(monkeypatch):
    monkeypatch.setattr(settings, "db_use_external_pooler", True)
    conn = AsyncMock()
    conn.fetchrow.return_value = (b"\x1a", False)

    await service.get_cluster_tile(
        None, "places", 0, 0, 0, filter_sql="yr = $7", filter_params=(1,), conn=conn
    )

    conn.fetchrow.assert_awaited_once()
    conn.prepare.assert_not_called()
