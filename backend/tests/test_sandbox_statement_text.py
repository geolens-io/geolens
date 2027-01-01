"""The statement PostgreSQL runs is the one the validator checked."""

import sys
import uuid

import pytest
import sqlglot
from httpx import AsyncClient
from sqlalchemy import text

from app.platform.sandbox import (
    SandboxError,
    statement_text,
    validate_and_execute,
    validator,
)
from app.platform.sandbox.statement_text import canonical_statement
from app.platform.sandbox.validator import check_table_access, validate_sql
from tests.factories import create_dataset

_NBSP = "\u00a0"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT gid FROM data.roads",
        "SELECT 'a'\n'b' AS x,\t\"No Pe\" FROM data.roads r",
        "SELECT ';', '-- no', '/* no */', $$ -- no $$, E'it\\'s' FROM data.roads",
        "SELECT a->>'b', a<=>b, a||b, x::text, arr[1:2], 1.5e3 FROM data.roads",
        f"SELECT 'x{_NBSP}y' AS \"größe{_NBSP}\" FROM data.roads",
    ],
    ids=lambda _: "case",
)
def test_an_ordinary_statement_is_kept_as_written(sql):
    assert canonical_statement(sql) == sql


@pytest.mark.parametrize(
    ("sql", "canonical"),
    [
        ("SELECT a -- one\n, b /* two */ FROM t --;", "SELECT a\n, b\nFROM t"),
        ("SELECT a FROM t /*/* */ -- */ , u", "SELECT a FROM t"),
        ("SELECT a FROM t /* /*/* */ */ -- */ , u", "SELECT a FROM t"),
        ("SELECT a /*/**/*--*/ , u", "SELECT a\n*"),
        (f"SELECT{_NBSP}a\u3000FROM\u0085t", "SELECT\na\nFROM\nt"),
        (f"SELECT a FROM t ORDER{_NBSP}BY a", "SELECT a FROM t ORDER BY a"),
        ("SELECT a FROM t GROUP \n BY a", "SELECT a FROM t GROUP \n BY a"),
        ("SELECT Größe FROM t", 'SELECT "größe" FROM t'),
        ("SELECT a FROM pg_loc\u212as", 'SELECT a FROM "pg_loc\u212as"'),
        ("SELECT a FROM t cro\u00df", 'SELECT a FROM t "cro\u00df"'),
        ("SELECT 1é", 'SELECT 1 "é"'),
        ('SELECT U&"\\0064ata"', 'SELECT "data"'),
        ("SELECT U&\"d!0061\" UESCAPE '!' FROM t", 'SELECT "da" FROM t'),
        ("SELECT E'a'\n'b'", "SELECT E'a' 'b'"),
        ("SELECT 1 |/*2", "SELECT 1 |/ *2"),
        ("SELECT u&größe FROM t", 'SELECT u& "größe" FROM t'),
        ("SELECT a FROM t ; ;", "SELECT a FROM t"),
    ],
    ids=lambda _: "case",
)
def test_text_the_two_parsers_read_differently_is_respelled(sql, canonical):
    assert canonical_statement(sql) == canonical
    assert canonical_statement(canonical) == canonical


def test_a_nul_character_is_refused():
    with pytest.raises(sqlglot.errors.SqlglotError):
        canonical_statement("SELECT a\0")
    with pytest.raises(SandboxError) as exc_info:
        validate_sql("SELECT a\0 FROM data.roads")
    assert exc_info.value.category == "invalid_query"


def test_a_cte_hides_only_the_table_of_its_own_name():
    validated = validate_sql(
        "WITH loc\u212as AS (SELECT 1 AS a) SELECT 1 FROM data.roads, locks"
    )
    assert validated.tables == {("data", "roads"), ("", "locks")}
    with pytest.raises(SandboxError):
        check_table_access(validated.tables, {"roads"}, cte_names=set())


@pytest.mark.parametrize(
    "sql",
    [
        'WITH "values" AS (SELECT 1 AS a) SELECT 1 FROM {word}, data.roads r',
        'WITH "values" AS (SELECT 1 AS a) SELECT 1 FROM {word} CROSS JOIN data.roads',
        'WITH "values" AS (SELECT 1 AS a) SELECT 1 FROM {word} AS v, data.roads',
        "SELECT r.{word} FROM data.roads r WHERE {word} > 1",
    ],
    ids=lambda _: "case",
)
def test_values_without_a_parenthesis_is_a_name(sql):
    for word in ("values", "VALUES", '"values"'):
        validated = validate_sql(sql.format(word=word))
        assert validated.sql == sql.format(word='"values"')
        assert validated.tables == {("data", "roads")}


def test_values_before_a_parenthesis_is_a_row_list():
    sql = "SELECT v.a FROM (VALUES (1), (2)) AS v (a), data.roads"
    assert validate_sql(sql).sql == sql


@pytest.mark.parametrize(
    "spelling",
    ["data.lots", 'DATA . "lots"', '"data".LOTS'],
    ids=lambda _: "case",
)
def test_a_table_the_tree_does_not_show_is_refused(monkeypatch, spelling):
    """The words of the statement decide, whatever sqlglot made of them."""
    sql = f"SELECT 1 FROM data.roads, {spelling}"
    assert validate_sql(sql).tables == {("data", "roads"), ("data", "lots")}

    parse = sqlglot.parse

    def _parse_without_the_second_table(text, **kwargs):
        statements = parse(text, **kwargs)
        statements[0].args["joins"] = []
        return statements

    monkeypatch.setattr(sqlglot, "parse", _parse_without_the_second_table)
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql)
    assert exc_info.value.category == "invalid_query"


@pytest.mark.parametrize("clause", ["sort", "cluster", "distribute"])
@pytest.mark.parametrize("view", ["pg_stats", "pg_catalog.pg_stats", "lots"])
def test_a_clause_of_another_database_is_refused(clause, view):
    """PostgreSQL reads a CTE and its alias there, and the view as a table."""
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(
            f'WITH "{clause}" AS (SELECT 1 AS a) '
            f"SELECT 1 FROM data.roads, {clause} by, {view}"
        )
    assert exc_info.value.user_message == "Query uses a clause PostgreSQL doesn't have"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT gid FROM data.roads ORDER BY gid FETCH FIRST 5 ROWS ONLY",
        "SELECT gid FROM data.roads ORDER BY gid FETCH FIRST 5 ROWS WITH TIES",
        "SELECT gid FROM data.roads ORDER BY gid OFFSET 5 ROWS FETCH NEXT 5 ROWS ONLY",
        "SELECT gid FROM data.roads WHERE gid > 1 LIMIT 5 OFFSET 5",
        "SELECT gid FROM ONLY data.roads TABLESAMPLE SYSTEM (10) REPEATABLE (3)",
        "SELECT x.gid FROM data.roads AS x TABLESAMPLE BERNOULLI (10)",
        "SELECT x.a1 FROM data.roads AS x (a1, a2)",
        "SELECT sum(gid) OVER w FROM data.roads WINDOW w AS (PARTITION BY a ORDER BY gid)",
        "SELECT sum(gid) OVER (ORDER BY gid ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM data.roads",
        "SELECT a, count(*) FROM data.roads GROUP BY GROUPING SETS ((a), ()) HAVING count(*) > 1",
        "SELECT a, b, count(*) FROM data.roads GROUP BY ROLLUP (a, b)",
        "SELECT a, b, count(*) FROM data.roads GROUP BY a, CUBE (b)",
        "SELECT DISTINCT ON (a) a, b FROM data.roads ORDER BY a, b DESC NULLS LAST",
        "SELECT r.gid, x.n FROM data.roads r, LATERAL (SELECT r.gid + 1 AS n) x",
        "SELECT r.gid FROM data.roads r LEFT JOIN LATERAL (SELECT r.gid LIMIT 1) x ON true",
        "SELECT gid FROM data.roads NATURAL LEFT JOIN data.roads s",
        "SELECT gid FROM data.roads JOIN data.roads s USING (gid) FULL OUTER JOIN data.roads t USING (gid)",
        "SELECT r.gid FROM (data.roads r JOIN data.roads s USING (gid)) JOIN data.roads t ON t.gid = r.gid",
        "SELECT x.gid FROM (data.roads JOIN data.roads s USING (gid)) AS x",
        "SELECT x.gid FROM (SELECT gid FROM data.roads) AS x TABLESAMPLE SYSTEM (10)",
        "SELECT v.a FROM data.roads, (VALUES (1, 'x'), (2, 'y')) AS v (a, b)",
        "WITH v (a) AS (VALUES (1), (2)) SELECT v.a FROM v, data.roads",
        "SELECT gid FROM data.roads WHERE (gid, a) IN (VALUES (1, 2), (3, 4))",
        "SELECT count(*) FILTER (WHERE a > 1) FROM data.roads",
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY gid) FROM data.roads",
        "SELECT gid FROM data.roads UNION SELECT gid FROM data.roads ORDER BY gid",
        "SELECT gid FROM data.roads UNION ALL SELECT gid FROM data.roads ORDER BY 1 LIMIT 5 OFFSET 2",
        "SELECT gid FROM data.roads INTERSECT ALL SELECT gid FROM data.roads ORDER BY gid",
        "SELECT gid FROM data.roads EXCEPT SELECT gid FROM data.roads ORDER BY gid FETCH FIRST 3 ROWS ONLY",
        "(SELECT gid FROM data.roads ORDER BY gid LIMIT 1) UNION (SELECT gid FROM data.roads OFFSET 1) ORDER BY 1",
        "WITH c AS MATERIALIZED (SELECT gid FROM data.roads) SELECT gid FROM c UNION SELECT gid FROM data.roads",
        "SELECT gid FROM (TABLE data.roads) t",
        "SELECT x.gid FROM ((SELECT gid FROM data.roads) ORDER BY gid LIMIT 2 OFFSET 1) x",
        "SELECT gid FROM ((SELECT gid FROM data.roads) x JOIN data.roads r USING (gid))",
        "SELECT x.gid FROM (WITH c AS (SELECT gid FROM data.roads) (SELECT gid FROM c)) x",
    ],
    ids=lambda _: "case",
)
def test_the_clauses_of_postgresql_are_kept(sql):
    assert validate_sql(sql).tables == {("data", "roads")}


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("SELECT gid FROM data.roads FOR UPDATE", "A query can't lock rows"),
        ("SELECT gid FROM data.roads r FOR SHARE OF r NOWAIT", "can't lock rows"),
        (
            "SELECT x.gid FROM (SELECT gid FROM data.roads FOR KEY SHARE) x",
            "can't lock rows",
        ),
        ("SELECT gid FROM data.roads WHERE gid = $1", "uses a parameter"),
        ("SELECT $1::int FROM data.roads", "uses a parameter"),
        ("SELECT gid FROM data.roads LIMIT $2", "uses a parameter"),
    ],
    ids=lambda _: "case",
)
def test_a_row_lock_or_a_parameter_is_the_callers_mistake(sql, message):
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql)
    assert exc_info.value.category == "invalid_query"
    assert message in exc_info.value.user_message


def test_a_dollar_sign_in_a_name_or_a_text_is_not_a_parameter():
    sql = "SELECT a$1, '$1' AS t, $x$ $1 $x$ AS u FROM data.roads"
    assert validate_sql(sql).tables == {("data", "roads")}


@pytest.mark.parametrize(
    "spelling",
    [
        "pg_stats",
        "pg_catalog.pg_stats",
        'PG_CATALOG . "pg_stats"',
        "information_schema.tables",
        "public.geometry_columns",
        "postgres.pg_catalog.pg_stats",
        "postgres.information_schema.tables",
        "spatial_ref_sys",
    ],
    ids=lambda _: "case",
)
def test_a_system_table_the_tree_does_not_show_is_refused(monkeypatch, spelling):
    sql = f"SELECT 1 FROM data.roads, {spelling}"
    with pytest.raises(SandboxError):
        check_table_access(validate_sql(sql).tables, {"roads"}, cte_names=set())

    parse = sqlglot.parse

    def _parse_without_the_second_table(text, **kwargs):
        statements = parse(text, **kwargs)
        statements[0].args["joins"] = []
        return statements

    monkeypatch.setattr(sqlglot, "parse", _parse_without_the_second_table)
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql)
    assert "belongs to PostgreSQL or PostGIS" in exc_info.value.user_message


@pytest.mark.parametrize(
    "sql",
    [
        "WITH pg_class AS (SELECT gid FROM data.roads) SELECT gid FROM pg_class",
        "SELECT pg_note FROM data.roads",
        "SELECT gid AS pg_note FROM data.roads",
    ],
    ids=lambda _: "case",
)
def test_a_system_name_is_refused_where_it_could_be_a_table(sql):
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql)
    assert "belongs to PostgreSQL or PostGIS" in exc_info.value.user_message


def test_a_system_name_can_be_a_column_a_text_or_the_schema_of_a_function():
    sql = (
        "SELECT r.pg_note, data.roads.pg_id, 'pg_class' AS a, "
        "pg_catalog.sum(r.gid), r.gid::pg_catalog.text "
        "FROM data.roads r, data.roads"
    )
    assert validate_sql(sql).tables == {("data", "roads")}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT data.gid FROM data.roads AS data",
        "SELECT data.* FROM data.roads AS data",
        "SELECT data.data.gid FROM data.data",
        "WITH data AS (SELECT gid FROM data.roads) SELECT data.gid FROM data",
        "WITH lots AS (SELECT 1 AS a) SELECT data.lots.a FROM data.roads, lots",
    ],
    ids=lambda _: "case",
)
def test_the_schema_name_qualifies_only_tables_of_the_query(sql):
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql)
    assert exc_info.value.category == "invalid_query"
    assert "Give an alias or CTE called data another name" in (
        exc_info.value.user_message
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT data.roads.gid FROM data.roads",
        "SELECT r.gid FROM Data.Roads r",
        "SELECT r.data, 'data.lots' AS x FROM data.roads r -- data.lots",
        "WITH data AS (SELECT gid FROM data.roads) SELECT d.gid FROM data d",
    ],
    ids=lambda _: "case",
)
def test_a_name_that_is_not_a_reference_into_the_schema_is_kept(sql):
    assert validate_sql(sql).tables == {("data", "roads")}


@pytest.mark.parametrize(
    "word",
    [
        "current_catalog",
        "current_date",
        "current_role",
        "current_schema",
        "current_time",
        "current_timestamp",
        "current_user",
        "localtime",
        "localtimestamp",
        "session_user",
        "system_user",
        "user",
    ],
)
def test_a_word_postgresql_runs_as_a_function_names_a_cte_only_when_quoted(word):
    statement = (
        f'WITH "{word}" AS (SELECT 1 AS a) SELECT x.a FROM data.roads, {{}} AS x'
    )
    assert validate_sql(statement.format(f'"{word}"')).tables == {("data", "roads")}
    for spelling in (word, word.upper()):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql(statement.format(spelling))
        assert exc_info.value.category == "invalid_query"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT overlaps (gid, gid) FROM data.roads",
        "SELECT 1 FROM data.roads, overlaps (gid, gid)",
        "SELECT 1 FROM data.roads CROSS JOIN overlaps(gid, gid)",
    ],
    ids=lambda _: "case",
)
def test_a_keyword_before_a_list_of_names_is_a_call(sql):
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql)
    assert exc_info.value.user_message == "Query uses a disallowed function"


@pytest.mark.parametrize("name", ["json_agg", "TO_JSON", '"st_asmvt"'])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT r.{} FROM data.roads r",
        "SELECT data.roads.{} FROM data.roads",
        "SELECT x.{} FROM (SELECT gid FROM data.roads) x",
        "WITH x AS (SELECT gid FROM data.roads) SELECT gid FROM x ORDER BY x.{}",
    ],
    ids=lambda _: "case",
)
def test_a_function_of_a_whole_row_cannot_be_written_as_its_column(sql, name):
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql.format(name))
    assert "write it without its table or alias" in exc_info.value.user_message


def test_a_function_only_one_caller_blocks_is_refused_for_that_caller():
    sql = "SELECT r.concat FROM data.roads r"
    validate_sql(sql)
    with pytest.raises(SandboxError):
        validate_sql(sql, extra_blocked_functions=frozenset({"concat"}))


@pytest.mark.parametrize("name", ["count", "name", "length", "area", "max", "mode"])
def test_an_ordinary_column_name_keeps_its_alias(name):
    validate_sql(f"SELECT r.{name}, data.roads.{name} FROM data.roads r, data.roads")


def test_a_bare_column_can_have_the_name_of_a_refused_function():
    validate_sql("SELECT json_agg FROM data.roads")


def test_an_alias_can_name_its_columns():
    sql = "SELECT x.a, v.b FROM data.roads AS x (a), (VALUES (1)) v (b)"
    assert validate_sql(sql).sql == sql


def test_an_allowed_function_is_still_refused_in_from(monkeypatch):
    monkeypatch.setattr(
        validator,
        "_ALLOWED_FUNCTIONS",
        validator._ALLOWED_FUNCTIONS | {"unnest", "explode"},
    )
    validate_sql("SELECT unnest(x.tags) FROM data.roads x")
    for source in ("unnest(x.tags) y", "data.roads x CROSS JOIN unnest(x.tags) y"):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql(f"SELECT 1 FROM {source}")
        assert exc_info.value.user_message == "A function can't be used in FROM"


def test_a_column_cannot_be_written_with_a_database_name():
    with pytest.raises(SandboxError) as exc_info:
        validate_sql("SELECT postgres.data.roads.gid FROM data.roads")
    assert exc_info.value.user_message.startswith("A column can only be qualified")


@pytest.mark.parametrize("database", ["postgres", "nosuch", '"data"'])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT gid FROM {}.data.roads",
        "SELECT r.gid FROM data.roads JOIN {}.data.roads r USING (gid)",
        "SELECT gid FROM data.roads WHERE EXISTS (SELECT 1 FROM {}.data.roads)",
    ],
    ids=lambda _: "case",
)
def test_a_table_cannot_be_written_with_a_database_name(sql, database):
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql.format(database))
    assert exc_info.value.user_message == (
        "Write a table as data and its name, without the database"
    )


def test_text_that_reads_differently_the_second_time_is_refused(monkeypatch):
    monkeypatch.setattr(statement_text, "_separator", lambda *_: "")
    with pytest.raises(sqlglot.errors.SqlglotError):
        canonical_statement("SELECT - -1")


@pytest.mark.parametrize("word", ["explain select 1", "SHOW x"])
def test_a_command_before_a_blank_is_refused_as_not_a_select(word):
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(f"{word} ")
    assert exc_info.value.user_message == "Only SELECT queries are allowed"


async def test_a_long_chain_of_ctes_is_refused_as_too_deep():
    ctes = ["c0 AS (SELECT gid FROM data.roads)"]
    ctes += [f"c{i} AS (SELECT gid FROM c{i - 1})" for i in range(1, 900)]
    with pytest.raises(SandboxError) as exc_info:
        await validate_and_execute(
            f"WITH {', '.join(ctes)} SELECT gid FROM c899", user=None, db=None
        )
    assert exc_info.value.category == "invalid_query"
    assert exc_info.value.user_message == "Query is nested too deeply"


def _qualifier_steps(sql: str) -> int:
    """Lines run while looking for what qualifies each function."""
    steps = 0

    def _count(frame, event, _arg):
        nonlocal steps
        if frame.f_code is not validator._function_qualifier.__code__:
            return None
        steps += event == "line"
        return _count

    before = sys.gettrace()
    sys.settrace(_count)
    try:
        validate_sql(sql)
    finally:
        sys.settrace(before)
    return steps


@pytest.mark.parametrize(
    "chain",
    [
        lambda n: " AND ".join(["gid > 0"] * n),
        lambda n: " OR ".join(["gid > 0"] * n),
        lambda n: "gid" + "::text::int" * n + " > 0",
    ],
    ids=["and", "or", "cast"],
)
def test_the_name_check_grows_with_the_length_of_a_chain(chain):
    short, long = (
        _qualifier_steps(f"SELECT gid FROM data.roads WHERE {chain(n)}")
        for n in (50, 200)
    )
    assert 0 < long < 5 * short


async def _user_id(client: AsyncClient, headers: dict) -> uuid.UUID:
    return uuid.UUID((await client.get("/auth/me/", headers=headers)).json()["id"])


async def _make_table(session, owner: uuid.UUID, value: int, **dataset) -> str:
    table = f"stmt_{uuid.uuid4().hex[:10]}"
    await session.execute(text(f"CREATE TABLE data.{table} (gid int)"))
    await session.execute(
        text(f"INSERT INTO data.{table} VALUES (:value)").bindparams(value=value)
    )
    await session.commit()
    await create_dataset(session, created_by=owner, table_name=table, **dataset)
    return table


@pytest.mark.parametrize(
    ("sql", "plain"),
    [
        (
            "SELECT gid FROM data.{mine} /*/* */ -- */ "
            "UNION SELECT gid FROM data.{other}",
            "SELECT gid FROM data.{mine}",
        ),
        (
            "SELECT gid FROM data.{mine} /* /*/* */ */ -- */ "
            "UNION SELECT gid FROM data.{other}",
            "SELECT gid FROM data.{mine}",
        ),
        (
            f"WITH lookup{_NBSP}AS (SELECT 1 AS a) "
            "SELECT c.a FROM data.{mine}, lookup c",
            "WITH lookup AS (SELECT 1 AS a) SELECT c.a FROM data.{mine}, lookup c",
        ),
        (
            f"SELECT gid FROM data.{{mine}} ORDER{_NBSP}BY gid",
            "SELECT gid FROM data.{mine} ORDER BY gid",
        ),
        (
            'WITH "user" AS (SELECT 1 AS a) SELECT x.a FROM data.{mine}, "user" AS x',
            "WITH u AS (SELECT 1 AS a) SELECT x.a FROM data.{mine}, u AS x",
        ),
        (
            "SELECT gid /* a /* nested */ comment */ FROM data.{mine}",
            "SELECT gid FROM data.{mine}",
        ),
    ],
    ids=lambda _: "case",
)
async def test_a_statement_answers_like_its_plain_spelling(
    client: AsyncClient,
    admin_auth_header,
    editor_auth_header,
    test_db_session,
    sql,
    plain,
):
    mine = await _make_table(
        test_db_session, await _user_id(client, editor_auth_header), 1
    )
    other = await _make_table(
        test_db_session,
        await _user_id(client, admin_auth_header),
        987654,
        visibility="private",
    )

    answers = []
    for statement in (sql, plain):
        resp = await client.post(
            "/query/",
            json={
                "sql": statement.format(mine=mine, other=other),
                "restrict_tables": [mine],
            },
            headers=editor_auth_header,
        )
        body = resp.json()
        answers.append((resp.status_code, body.get("rows"), body.get("detail")))
    assert answers[1][:2] == (200, [[1]])
    assert "987654" not in str(answers[0])
    assert answers[0] == answers[1]
