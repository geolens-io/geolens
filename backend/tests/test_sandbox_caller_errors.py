"""A mistake in a caller's SQL answers 4xx and names only what the caller wrote."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.platform.sandbox import SandboxError
from app.platform.sandbox.caller_errors import raise_if_caller_mistake
from app.platform.sandbox.executor import execute_safe
from app.platform.sandbox.validator import _WHOLE_ROW_FUNCTIONS, _is_system_name
from tests.factories import create_dataset


async def _user_id(client: AsyncClient, headers: dict) -> uuid.UUID:
    return uuid.UUID((await client.get("/auth/me/", headers=headers)).json()["id"])


async def _make_table(
    session, owner: uuid.UUID, columns: str, *, physical: bool = True, **dataset
) -> str:
    table = f"cerr_{uuid.uuid4().hex[:10]}"
    if physical:
        await session.execute(text(f"CREATE TABLE data.{table} ({columns})"))
        await session.execute(text(f"INSERT INTO data.{table} DEFAULT VALUES"))
        await session.execute(text(f"INSERT INTO data.{table} DEFAULT VALUES"))
    await session.commit()
    await create_dataset(session, created_by=owner, table_name=table, **dataset)
    return table


async def _query(client: AsyncClient, headers: dict, sql: str, *tables: str):
    return await client.post(
        "/query/",
        json={"sql": sql, "restrict_tables": list(tables)},
        headers=headers,
    )


@pytest.fixture
async def mine(client: AsyncClient, editor_auth_header, test_db_session) -> str:
    owner = await _user_id(client, editor_auth_header)
    return await _make_table(
        test_db_session, owner, "gid int DEFAULT 1, label text, d float8"
    )


@pytest.mark.parametrize(
    ("sql", "detail"),
    [
        ("SELECT nope FROM data.{t}", "Column nope does not exist"),
        ("SELECT 'é中' AS x, m.nope FROM data.{t} m", "Column m.nope does not exist"),
        ('SELECT "No Pe" FROM data.{t}', 'Column "No Pe" does not exist'),
        ("SELECT data.{t}.nope FROM data.{t}", "Column {t}.nope does not exist"),
        (
            "SELECT (m).nope FROM data.{t} m",
            "A field can only be read from a table or its alias",
        ),
        (
            "SELECT a.gid FROM data.{t} a JOIN data.{t} b USING (nope)",
            "Query uses a column that does not exist",
        ),
        (
            "SELECT gid FROM data.{t} a JOIN data.{t} b ON a.d = b.d",
            "Column gid is ambiguous; add its table name or alias",
        ),
        (
            "SELECT q.gid FROM data.{t} m",
            "Table or alias q is not in the FROM clause; "
            "use a table's alias if it has one",
        ),
        (
            "SELECT data.{t}.gid FROM data.{t} m",
            "Table or alias {t} is not in the FROM clause; "
            "use a table's alias if it has one",
        ),
        (
            "SELECT count(q.*) FROM data.{t} m",
            "Table or alias q is not in the FROM clause; "
            "use a table's alias if it has one",
        ),
        (
            "SELECT round(d, 1) FROM data.{t}",
            "Function or operator round does not exist for these argument types",
        ),
        (
            "SELECT label + 1 FROM data.{t}",
            "Query uses a function or operator that does not exist for these "
            "argument types",
        ),
        (
            "SELECT gid::nosuch FROM data.{t}",
            "Query uses a disallowed type cast: nosuch",
        ),
        (
            "SELECT gid::public.nosuch FROM data.{t}",
            "Query uses a disallowed type cast: nosuch",
        ),
        (
            'SELECT gid::"no such" FROM data.{t}',
            "Query uses a disallowed type cast",
        ),
        (
            "SELECT rank() OVER w FROM data.{t}",
            "Type or window w does not exist",
        ),
        ("SELECT gid, FROM data.{t}", "Invalid SQL syntax"),
        (
            "SELECT label, count(*) FROM data.{t}",
            "Query mixes grouped and ungrouped columns, or uses an aggregate where "
            "one is not allowed",
        ),
        (
            "SELECT gid FROM data.{t} WHERE gid",
            "Query uses a value of the wrong type",
        ),
        (
            "SELECT gid FROM data.{t}, data.{t}",
            "Query uses the same table name or alias more than once",
        ),
        (
            "SELECT DISTINCT gid FROM data.{t} ORDER BY label",
            "ORDER BY or DISTINCT refers to a column that is not selected",
        ),
        (
            "SELECT (SELECT gid FROM data.{t}) AS x FROM data.{t}",
            "A subquery used as a value returned more than one row",
        ),
        (
            "SELECT gid / 0 AS x FROM data.{t}",
            "The query failed while processing this data",
        ),
        (
            'SELECT nope AS "read only" FROM data.{t}',
            "Column nope does not exist",
        ),
    ],
)
async def test_a_mistake_says_what_is_wrong(
    client: AsyncClient, editor_auth_header, mine, sql, detail
):
    resp = await _query(client, editor_auth_header, sql.format(t=mine), mine)
    assert (resp.status_code, resp.json()["detail"]) == (422, detail.format(t=mine))


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT ssn FROM data.{other}",
        "SELECT nope FROM data.{other}",
        "SELECT {other}.ssn FROM data.{mine}",
        "SELECT data.{other}.ssn FROM data.{mine}",
        "SELECT m.gid FROM data.{mine} m JOIN data.{mine} n ON {other}.ssn = n.gid",
        "SELECT NULL::data.{other} AS x FROM data.{mine}",
        'SELECT NULL::"data"."{other}" AS x FROM data.{mine}',
        "SELECT NULL::data.{other}[] AS x FROM data.{mine}",
        "SELECT NULL::data._{other} AS x FROM data.{mine}",
        "SELECT CAST(NULL AS postgres.data.{other}) AS x FROM data.{mine}",
        'WITH "values" AS (SELECT 1 AS a) SELECT 1 FROM data.{mine}, values, data.{other}',
        "SELECT (NULL::data.{other}).ssn AS x FROM data.{mine}",
        "SELECT (NULL::data.{other}).nope AS x FROM data.{mine}",
        "SELECT NULL::{other} AS x FROM data.{mine}",
        "SELECT NULL::{other}[] AS x FROM data.{mine}",
        "SELECT '{{data.{other}}}'::pg_catalog._regclass AS x FROM data.{mine}",
        "SELECT '{{data.{other}}}'::_regclass AS x FROM data.{mine}",
        "SELECT '{{data.{other}}}'::pg_catalog._regtype AS x FROM data.{mine}",
        "SELECT NULL::pg_catalog.{other} AS x FROM data.{mine}",
        "SELECT NULL::public.{other} AS x FROM data.{mine}",
        "SELECT NULL::catalog.{other} AS x FROM data.{mine}",
        "SELECT NULL::pg_temp.{other} AS x FROM data.{mine}",
        'SELECT NULL::U&"\\0064ata".{other} AS x FROM data.{mine}',
        "SELECT ROW(1)::data.{other} AS x FROM data.{mine}",
        "SELECT (ROW(1)::data.{other}).ssn AS x FROM data.{mine}",
        "SELECT x.a FROM data.{mine} m, LATERAL (SELECT NULL::data.{other}) AS x(a)",
        "SELECT gid FROM data.{mine} WHERE NULL::data.{other} IS NULL",
        "SELECT 'data.{other}'::regclass AS x FROM data.{mine}",
        "SELECT regclass 'data.{other}' AS x FROM data.{mine}",
        "SELECT 'data.{other}'::text::regclass::text AS x FROM data.{mine}",
        "SELECT to_regclass('data.{other}') AS x FROM data.{mine}",
        "SELECT to_char(gid, 'x', 'data.{other}'::regclass) AS x FROM data.{mine}",
        "SELECT mod(gid, 2, 'data.{other}'::regclass) AS x FROM data.{mine}",
        "SELECT gid BETWEEN pg_catalog.regclass 'data.{other}' AND 2 AS x "
        "FROM data.{mine}",
        "SELECT pg_catalog.to_regclass('data.{other}') AS x FROM data.{mine}",
        "SELECT {other}(gid) AS x FROM data.{mine}",
        "SELECT data.{other}(m) AS x FROM data.{mine} m",
        "SELECT (data.{other}(m)).ssn AS x FROM data.{mine} m",
        "SELECT x FROM data.{mine} m, data.{other}(m) AS x",
        "SELECT m.{other} FROM data.{mine} m",
        "SELECT data.{other} FROM data.{mine}",
        "SELECT count(data.{other}.*) FROM data.{mine}",
        "SELECT count({other}.*) FROM data.{mine}",
    ],
    ids=lambda _: "case",
)
async def test_a_hidden_table_answers_like_a_missing_one(
    client: AsyncClient,
    admin_auth_header,
    editor_auth_header,
    test_db_session,
    mine,
    sql,
):
    admin = await _user_id(client, admin_auth_header)
    hidden = await _make_table(test_db_session, admin, "ssn int", visibility="private")
    missing = f"cerr_{uuid.uuid4().hex[:10]}"

    answers = []
    for other in (hidden, missing):
        resp = await _query(
            client,
            editor_auth_header,
            sql.format(mine=mine, other=other),
            mine,
            other,
        )
        assert resp.status_code in (404, 422)
        answers.append((resp.status_code, resp.text.replace(other, "<other>")))
    assert answers[0] == answers[1]


async def test_a_column_of_a_hidden_table_answers_like_a_missing_one(
    client: AsyncClient, admin_auth_header, editor_auth_header, test_db_session, mine
):
    admin = await _user_id(client, admin_auth_header)
    hidden = await _make_table(test_db_session, admin, "ssn int", visibility="private")
    for shape in (
        "SELECT {column} FROM data.{hidden}",
        "SELECT {hidden}.{column} FROM data.{mine}",
        "SELECT data.{hidden}.{column} FROM data.{mine}",
        "SELECT (NULL::data.{hidden}).{column} FROM data.{mine}",
    ):
        answers = set()
        for column in ("ssn", "nope"):
            sql = shape.format(column=column, hidden=hidden, mine=mine)
            resp = await _query(client, editor_auth_header, sql, mine)
            assert resp.status_code in (404, 422)
            answers.add((resp.status_code, resp.text.replace(column, "<column>")))
        assert len(answers) == 1, shape


@pytest.mark.parametrize("name", ["length", "lower", "st_area"])
@pytest.mark.parametrize(
    "shape",
    [
        "SELECT data.{name}(label) AS x FROM data.{mine}",
        "SELECT x FROM data.{mine} m, data.{name}(m.label) AS x",
        "SELECT data.{name}(label) FILTER (WHERE true) AS x FROM data.{mine}",
        "SELECT data.{name}() WITHIN GROUP (ORDER BY label) AS x FROM data.{mine}",
        "SELECT data.{name}(label) IGNORE NULLS OVER () AS x FROM data.{mine}",
    ],
    ids=lambda _: "case",
)
async def test_a_function_name_in_the_data_schema_is_refused(
    client: AsyncClient, editor_auth_header, mine, name, shape
):
    """A table named like an allowed function answers as if it did not exist."""
    sql = shape.format(name=name, mine=mine)
    resp = await _query(client, editor_auth_header, sql, mine)
    assert (resp.status_code, resp.json()["detail"]) == (
        422,
        "Query uses a disallowed function",
    )


@pytest.mark.parametrize(
    "shape",
    [
        "SELECT {schema}.lower(label) FROM data.{mine}",
        "SELECT {schema}.maps.id FROM data.{mine}",
        "SELECT count({schema}.maps.*) FROM data.{mine}",
        "SELECT gid FROM data.{mine} ORDER BY {schema}.maps.id",
        "SELECT postgres.{schema}.maps.id FROM data.{mine}",
    ],
    ids=lambda _: "case",
)
async def test_a_schema_the_reader_cannot_use_answers_like_a_missing_one(
    client: AsyncClient, editor_auth_header, mine, shape
):
    answers = {
        (resp.status_code, resp.text)
        for schema in ("catalog", "nosuch")
        for resp in [
            await _query(
                client,
                editor_auth_header,
                shape.format(schema=schema, mine=mine),
                mine,
            )
        ]
    }
    assert len(answers) == 1
    assert answers.pop()[0] == 422


@pytest.mark.parametrize(
    "shape",
    [
        "SELECT {f}(gid) AS x FROM data.{t}",
        "SELECT (gid::bigint).{f} AS x FROM data.{t}",
        "SELECT (gid::bigint).{f}::text AS x FROM data.{t}",
        "SELECT (ARRAY[gid::bigint])[1].{f} AS x FROM data.{t}",
        "SELECT gid FROM data.{t} WHERE (gid::bigint).{f} = '1 bytes'",
        "SELECT gid FROM data.{t} ORDER BY (gid::bigint).{f}",
        "SELECT v.{f} AS x FROM data.{t} m, abs(1::bigint) AS v",
        "SELECT abs.{f} AS x FROM data.{t} m, abs(1::bigint)",
        "SELECT v.{f} AS x FROM data.{t} m, LATERAL abs(m.gid::bigint) AS v",
        "SELECT v.{f} AS x FROM data.{t} m LEFT JOIN LATERAL abs(m.gid::bigint) v ON true",
        "SELECT v.{f} AS x FROM data.{t} m, ROWS FROM (abs(1::bigint)) AS v",
        "SELECT v.{f} AS x FROM data.{t} m, CAST(1 AS bigint) AS v",
        "SELECT v.{f} AS x FROM data.{t} m, coalesce(1::bigint, 2) AS v",
    ],
    ids=lambda _: "case",
)
@pytest.mark.parametrize("quoted", [False, True])
async def test_a_function_off_the_allowlist_is_refused_in_every_notation(
    client: AsyncClient, editor_auth_header, mine, shape, quoted
):
    name = '"pg_size_pretty"' if quoted else "pg_size_pretty"
    resp = await _query(client, editor_auth_header, shape.format(f=name, t=mine), mine)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"].startswith(
        (
            "Query uses a disallowed function",
            "A field can only be read from a table or its alias",
            "A function can't be used in FROM",
        )
    )


@pytest.mark.parametrize("name", ["json_agg", "array_agg", "to_jsonb", "pg_typeof"])
@pytest.mark.parametrize("call", ["{f}(m)", "m.{f}", 'm."{f}"', "data.{t}.{f}"])
async def test_a_refused_function_of_a_row_is_refused_as_a_column_too(
    client: AsyncClient, editor_auth_header, mine, call, name
):
    source = "data.{t}" if call.startswith("data") else "data.{t} m"
    sql = f"SELECT {call} AS x FROM {source}".format(f=name, t=mine)
    resp = await _query(client, editor_auth_header, sql, mine)
    assert resp.status_code == 422, resp.text


async def test_a_column_named_like_a_function_can_be_read(
    client: AsyncClient, editor_auth_header, test_db_session
):
    owner = await _user_id(client, editor_auth_header)
    table = await _make_table(
        test_db_session,
        owner,
        "count int DEFAULT 1, name int DEFAULT 2, length int DEFAULT 3, "
        "area int DEFAULT 4, json_agg int DEFAULT 5",
    )
    resp = await _query(
        client,
        editor_auth_header,
        f"SELECT m.count, m.name, m.length, m.area, json_agg FROM data.{table} m LIMIT 1",
        table,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == [[1, 2, 3, 4, 5]]


@pytest.mark.parametrize("clause", ["sort", "cluster", "distribute"])
@pytest.mark.parametrize("view", ["pg_stats", "public.geometry_columns"])
async def test_a_system_view_behind_a_foreign_clause_is_refused(
    client: AsyncClient, editor_auth_header, mine, clause, view
):
    sql = (
        f'WITH "{clause}" AS (SELECT 1 AS a) '
        f"SELECT 1 AS x FROM data.{mine}, {clause} by, {view}"
    )
    resp = await _query(client, editor_auth_header, sql, mine)
    assert resp.status_code == 422, resp.text


async def test_the_reader_role_opens_only_datasets_and_system_names(
    client, test_db_session
):
    rows = await test_db_session.execute(
        text(
            """
            SELECT n.nspname, c.relname
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND n.nspname <> 'data' AND n.nspname NOT LIKE 'data\\_t\\_%'
              AND has_schema_privilege('geolens_reader', n.oid, 'USAGE')
              AND has_table_privilege('geolens_reader', c.oid, 'SELECT')
            """
        )
    )
    found = {(schema, name) for schema, name in rows}
    assert ("pg_catalog", "pg_stats") in found
    assert {
        (schema, name)
        for schema, name in found
        if not (_is_system_name(schema) or _is_system_name(name))
    } == set()


async def test_every_function_of_a_whole_row_is_listed(client, test_db_session):
    rows = await test_db_session.execute(
        text(
            """
            SELECT DISTINCT p.proname
            FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname IN ('pg_catalog', 'public')
              AND p.pronargs >= 1 AND p.pronargs - p.pronargdefaults <= 1
              AND p.proargtypes[0] = ANY (ARRAY[
                'record', '"any"', 'anyelement', 'anynonarray',
                'anycompatible', 'anycompatiblenonarray'
              ]::regtype[])
            """
        )
    )
    found = set(rows.scalars())
    assert {"json_agg", "st_asmvt"} <= found
    assert found - _WHOLE_ROW_FUNCTIONS == set()


async def test_a_dataset_whose_table_is_gone_is_not_accessible(
    client: AsyncClient, editor_auth_header, test_db_session
):
    owner = await _user_id(client, editor_auth_header)
    gone = await _make_table(test_db_session, owner, "", physical=False)
    resp = await _query(
        client, editor_auth_header, f"SELECT gid FROM data.{gone}", gone
    )
    assert (resp.status_code, resp.json()["detail"]) == (404, "Table not accessible")


async def test_server_built_sql_never_blames_the_caller(client, test_db_session, mine):
    with pytest.raises(SandboxError) as exc_info:
        await execute_safe(test_db_session, f"SELECT nope FROM data.{mine}")
    assert exc_info.value.category == "query_failed"
    assert exc_info.value.user_message == "Query failed"


@pytest.mark.parametrize(
    ("code", "written", "at", "message"),
    [
        (
            "42703",
            "SELECT data.roads.nope FROM data.roads",
            '"data_t1".roads.nope',
            "Column roads.nope does not exist",
        ),
        (
            "42P01",
            "SELECT data./**/q.gid FROM data.roads",
            '"data_t1"./**/q.gid',
            "A table or alias is not in the FROM clause; "
            "use a table's alias if it has one",
        ),
        (
            "42703",
            "SELECT data./**/roads.nope FROM data.roads",
            '"data_t1"./**/roads.nope',
            "Query uses a column that does not exist",
        ),
    ],
)
def test_a_tenant_schema_is_never_named(code, written, at, message):
    class _AsyncpgError(Exception):
        position: str
        server_source_function: str

    class _AdapterError(Exception):
        sqlstate = code

    sql = written.replace("data.", '"data_t1".')
    statement = f"SELECT * FROM (\n{sql}\n) AS _q LIMIT 2"
    driver_error = _AsyncpgError('missing "data_t1" DETAIL hidden')
    driver_error.position = str(statement.index(at) + 1)
    driver_error.server_source_function = "errorMissingRTE"
    adapter_error = _AdapterError("wrapped")
    adapter_error.__cause__ = driver_error

    with pytest.raises(SandboxError) as exc_info:
        raise_if_caller_mistake(
            ProgrammingError(statement, None, adapter_error), sql, written
        )
    assert exc_info.value.category == "invalid_query"
    assert exc_info.value.user_message == message
