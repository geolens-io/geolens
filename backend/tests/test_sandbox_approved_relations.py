"""PostgreSQL itself decides which relations a caller's statement reads."""

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import app.core.db as db_module
import app.platform.sandbox as sandbox
from app.core.config import settings
from app.platform.sandbox import SandboxError
from app.platform.sandbox.executor import execute_safe
from app.platform.sandbox.schemas import ValidatedQuery
from tests.factories import create_dataset

_REFUSED = ("table_not_accessible", "Table not accessible")


@pytest.fixture
async def tables(client, test_db_session):
    """Names in ``data``: ``hidden`` is the one nobody approved."""
    tag = uuid.uuid4().hex[:8]
    names = {
        key: f"{key}_{tag}"
        for key in ("mine", "hidden", "parts", "empty", "view", "outer", "missing")
    }
    for statement in (
        "CREATE TABLE data.{mine} (gid int PRIMARY KEY, a int)",
        "INSERT INTO data.{mine} VALUES (1, 10), (2, 20)",
        "CREATE TABLE data.{hidden} (gid int PRIMARY KEY, ssn int)",
        "INSERT INTO data.{hidden} VALUES (1, 987654)",
        "CREATE TABLE data.{parts} (gid int) PARTITION BY RANGE (gid)",
        "CREATE TABLE data.{parts}_1 PARTITION OF data.{parts} "
        "FOR VALUES FROM (0) TO (10)",
        "INSERT INTO data.{parts} VALUES (1)",
        "CREATE TABLE data.{empty} (gid int)",
        "CREATE VIEW data.{view} AS SELECT gid, ssn AS n FROM data.{hidden}",
        "CREATE VIEW data.{outer} AS SELECT v.n, (SELECT max(a) FROM data.{mine}) "
        "AS a FROM data.{view} AS v",
    ):
        await test_db_session.execute(text(statement.format(**names)))
    await test_db_session.commit()
    return names


@pytest.fixture
async def one_connection(client, monkeypatch):
    """The sandbox on a pool of one connection that has run nothing yet."""
    engine = create_async_engine(
        settings.test_database_url, pool_size=1, max_overflow=0, pool_timeout=5
    )
    monkeypatch.setattr(db_module, "engine", engine)
    yield engine
    await engine.dispose()


async def _run(session, sql: str, names: dict, *approved: str, **options):
    """The executor alone: nothing has looked at the text."""
    return await execute_safe(
        session,
        sql.format(**names),
        as_written=True,
        approved_tables=[names[key] for key in approved],
        **options,
    )


async def _refusal(session, sql: str, names: dict, *approved: str) -> tuple[str, str]:
    with pytest.raises(SandboxError) as exc_info:
        await _run(session, sql, names, *approved)
    return exc_info.value.category, exc_info.value.user_message


@pytest.mark.parametrize("relation", ["hidden", "missing"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 FROM data.{x}",
        "SELECT 1 FROM {x}",
        'SELECT 1 FROM data.{mine}, "data"."{x}"',
        'SELECT 1 FROM data.{mine}, U&"\\0064ata".{x}',
        "SELECT 1 FROM data.{mine} WHERE EXISTS (SELECT 1 FROM data.{x})",
        "SELECT 1 FROM data.{mine} UNION SELECT 1 FROM data.{x}",
        "SELECT (SELECT count(*) FROM data.{x}) FROM data.{mine}",
        "SELECT 1 FROM data.{mine}, LATERAL (SELECT 1 FROM data.{x}) AS l",
        'WITH "values" AS (SELECT 1) SELECT 1 FROM data.{mine}, values, data.{x}',
        'WITH "sort" AS (SELECT 1) SELECT 1 FROM data.{mine}, sort by, data.{x}',
        'WITH "cluster" AS (SELECT 1) SELECT 1 FROM data.{mine}, cluster by, data.{x}',
        'WITH "distribute" AS (SELECT 1) '
        "SELECT 1 FROM data.{mine}, distribute by, data.{x}",
        "WITH mi\u212ae AS (SELECT 1) SELECT 1 FROM data.{mine}, data.{x}",
        "SELECT 1 FROM data.{mine} /* /* */ */ , data.{x} -- */",
        # The planner drops these.
        "SELECT m.a FROM data.{mine} m LEFT JOIN data.{x} x ON x.gid = m.gid",
        "SELECT 1 FROM data.{mine} WHERE false AND EXISTS (SELECT 1 FROM data.{x})",
        "WITH unused AS (SELECT * FROM data.{x}) SELECT 1 FROM data.{mine}",
        # These close the wrapper and open it again.
        "SELECT 1 FROM data.{mine}) AS a, (SELECT * FROM data.{x}",
        "SELECT 1 FROM data.{mine}) AS a UNION SELECT 1 FROM (SELECT * FROM data.{x}",
    ],
    ids=lambda _: "case",
)
async def test_a_relation_nobody_approved_answers_like_a_missing_one(
    test_db_session, tables, sql, relation
):
    names = {**tables, "x": tables[relation]}
    assert await _refusal(test_db_session, sql, names, "mine") == _REFUSED


@pytest.mark.parametrize(
    "relation",
    [
        "pg_class",
        "pg_catalog.pg_stats",
        "pg_locks",
        "pg_nosuchtable",
        "information_schema.tables",
        "public.geometry_columns",
        "public.spatial_ref_sys",
    ],
)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 FROM data.{mine}, {x}",
        'WITH "sort" AS (SELECT 1) SELECT 1 FROM data.{mine}, sort by, {x}',
        "SELECT 1 FROM {x}",
    ],
    ids=lambda _: "case",
)
async def test_a_system_relation_is_never_approved(
    test_db_session, tables, sql, relation
):
    names = {**tables, "x": relation}
    assert await _refusal(test_db_session, sql, names, "mine") == _REFUSED


async def test_a_statement_that_reads_no_relation_is_refused(test_db_session, tables):
    assert await _refusal(test_db_session, "SELECT 1", tables, "mine") == _REFUSED
    assert await _refusal(test_db_session, "SELECT 1 FROM data.{mine}", tables) == (
        _REFUSED
    )


async def test_a_second_statement_never_runs(test_db_session, tables):
    sql = "SELECT 1 FROM data.{mine}) AS a; SELECT * FROM (SELECT 1 FROM data.{mine}"
    category, _ = await _refusal(test_db_session, sql, tables, "mine")
    assert category == "invalid_query"


@pytest.mark.parametrize(
    ("sql", "approved", "rows"),
    [
        ("SELECT gid FROM data.{mine} ORDER BY 1", ["mine"], [[1], [2]]),
        (
            "WITH c AS (SELECT gid, a FROM data.{mine}) SELECT c.a FROM c "
            "JOIN data.{mine} m USING (gid) WHERE c.gid IN (SELECT 2)",
            ["mine"],
            [[20]],
        ),
        ("SELECT gid FROM data.{parts}", ["parts"], [[1]]),
        ("SELECT gid FROM data.{empty}", ["empty"], []),
        ("SELECT n FROM data.{view}", ["view"], [[987654]]),
        ("SELECT n, a FROM data.{outer}", ["outer"], [[987654, 20]]),
        ("SELECT o.n FROM data.{outer} o, data.{empty}", ["outer", "empty"], []),
        (
            "SELECT array_agg(gid ORDER BY gid) AS g, "
            "'POINT(1 2)'::geometry IS NULL AS p FROM data.{mine}",
            ["mine"],
            [[[1, 2], False]],
        ),
    ],
    ids=lambda _: "case",
)
@pytest.mark.parametrize("max_result_bytes", [None, 100_000])
async def test_an_approved_relation_is_read(
    test_db_session, tables, sql, approved, rows, max_result_bytes
):
    for _ in range(2):  # The second run may reuse the pooled connection.
        result = await _run(
            test_db_session,
            sql,
            tables,
            *approved,
            max_result_bytes=max_result_bytes,
        )
        assert result.rows == rows


async def test_the_timeout_covers_the_check(test_db_session, tables):
    await test_db_session.execute(
        text(f"LOCK TABLE data.{tables['mine']} IN ACCESS EXCLUSIVE MODE")
    )
    with pytest.raises(SandboxError) as exc_info:
        await _run(
            test_db_session,
            "SELECT gid FROM data.{mine}",
            tables,
            "mine",
            timeout_ms=200,
        )
    await test_db_session.rollback()
    assert exc_info.value.category == "query_timeout"


async def test_the_answer_is_the_same_with_the_text_check_off(
    client, editor_auth_header, test_db_session, tables, monkeypatch
):
    me = (await client.get("/auth/me/", headers=editor_auth_header)).json()["id"]
    await create_dataset(
        test_db_session, created_by=uuid.UUID(me), table_name=tables["mine"]
    )
    monkeypatch.setattr(
        sandbox,
        "validate_sql",
        lambda sql, **_: ValidatedQuery(sql=sql, tables={("data", tables["mine"])}),
    )
    answers = {}
    for key in ("mine", "hidden", "missing"):
        resp = await client.post(
            "/query/",
            json={
                "sql": f"SELECT m.gid FROM data.{tables['mine']} m "
                f"LEFT JOIN data.{tables[key]} x ON x.gid = m.gid ORDER BY 1",
                "restrict_tables": [tables["mine"]],
            },
            headers=editor_auth_header,
        )
        answers[key] = (resp.status_code, resp.json().get("detail"))
    assert answers["mine"][0] == 200
    assert answers["hidden"] == answers["missing"] == (404, "Table not accessible")


_NAD83 = "'SRID=4269;POINT(1 1)'::geography"


@pytest.mark.parametrize(
    "value",
    [
        f"{_NAD83} IS NOT NULL",
        "'SRID=4269;POINT(1 1)'::geography(Point,4269) IS NOT NULL",
        f"ST_DWithin({_NAD83}, {_NAD83}, 10)",
    ],
    ids=lambda _: "case",
)
async def test_the_first_geography_on_a_connection_is_read(
    one_connection, test_db_session, tables, value
):
    for _ in range(2):
        result = await _run(
            test_db_session,
            f"SELECT {value} AS v FROM data.{{mine}} LIMIT 1",
            tables,
            "mine",
            max_result_bytes=100_000,
        )
        assert result.rows == [[True]]


@pytest.mark.parametrize("relation", ["data.{hidden}", "public.spatial_ref_sys"])
async def test_a_geography_does_not_let_another_relation_in(
    one_connection, test_db_session, tables, relation
):
    sql = f"SELECT {_NAD83} IS NULL FROM data.{{mine}}, {relation}"
    for _ in range(2):
        assert await _refusal(test_db_session, sql, tables, "mine") == _REFUSED


async def _is_clean(engine) -> None:
    """Nothing of the last query is left on the pool's only connection."""
    assert engine.pool.checkedout() == 0
    async with engine.connect() as conn:
        left = (
            await conn.execute(
                text(
                    "SELECT current_user = session_user, "
                    "current_setting('statement_timeout') = reset_val, "
                    "current_setting('transaction_read_only'), "
                    "(SELECT count(*) FROM pg_prepared_statements "
                    "WHERE name LIKE '\\_geolens%') "
                    "FROM pg_settings WHERE name = 'statement_timeout'"
                )
            )
        ).one()
    assert tuple(left) == (True, True, "off", 0)


@pytest.mark.parametrize(
    ("sql", "category"),
    [
        ("SELECT gid FROM data.{hidden}", "table_not_accessible"),
        ("SELECT nope FROM data.{mine}", "invalid_query"),
        ("SELECT gid / 0 FROM data.{mine}", "query_data_error"),
    ],
)
async def test_a_failed_query_leaves_its_connection_clean(
    one_connection, test_db_session, tables, sql, category
):
    assert (await _refusal(test_db_session, sql, tables, "mine"))[0] == category
    await _is_clean(one_connection)
    result = await _run(test_db_session, "SELECT 1 FROM data.{mine}", tables, "mine")
    assert result.rows == [[1], [1]]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_check_cut_short_leaves_its_connection_clean(
    one_connection, test_db_session, tables, cancelled
):
    await test_db_session.execute(
        text(f"LOCK TABLE data.{tables['mine']} IN ACCESS EXCLUSIVE MODE")
    )
    query = asyncio.create_task(
        _run(
            test_db_session,
            "SELECT 1 FROM data.{mine}",
            tables,
            "mine",
            timeout_ms=10_000 if cancelled else 300,
        )
    )
    if cancelled:
        async with asyncio.timeout(5):
            while not (
                await test_db_session.execute(
                    text(
                        "SELECT count(*) FROM pg_locks WHERE NOT granted "
                        "AND relation = to_regclass(:name)"
                    ),
                    {"name": f"data.{tables['mine']}"},
                )
            ).scalar_one():
                # test-wait: the check has to be waiting for the lock first
                await asyncio.sleep(0.02)
        query.cancel()
        with pytest.raises(asyncio.CancelledError):
            await query
    else:
        with pytest.raises(SandboxError) as exc_info:
            await query
        assert exc_info.value.category == "query_timeout"
    await test_db_session.rollback()
    await _is_clean(one_connection)
    result = await _run(test_db_session, "SELECT 1 FROM data.{mine}", tables, "mine")
    assert result.rows == [[1], [1]]


@pytest.mark.parametrize(
    "shape",
    ["SELECT 1 FROM data.{{mine}}, {}.maps", "SELECT {}.lower('A') FROM data.{{mine}}"],
)
async def test_a_schema_the_reader_cannot_use_answers_like_a_missing_one(
    test_db_session, tables, shape
):
    for schema in ("catalog", "nosuch"):
        sql = shape.format(schema)
        assert await _refusal(test_db_session, sql, tables, "mine") == _REFUSED


async def test_a_wrong_column_is_reported_before_the_relations_are_compared(
    test_db_session, tables
):
    sql = "SELECT nope FROM data.{hidden}"
    assert await _refusal(test_db_session, sql, tables, "mine") == (
        "invalid_query",
        "Column nope does not exist",
    )
