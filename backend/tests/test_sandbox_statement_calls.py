"""Everything in the text PostgreSQL runs is something the validator examined."""

import re

import pytest
import sqlglot
from sqlalchemy import text
from sqlglot import exp

from app.platform.sandbox import SandboxError, statement_calls, validator
from app.platform.sandbox.statement_calls import (
    GRAMMAR_WORDS,
    KEYWORDS,
    UNPLACED_FUNCTIONS,
    reject_unexamined_calls,
    reject_unreadable_notations,
)
from app.platform.sandbox.validator import validate_sql
from app.processing.ai.query_router import _QUERY_BLOCKED_FUNCTIONS


def _refusal(sql: str, **options) -> str:
    with pytest.raises(SandboxError) as exc_info:
        validate_sql(sql, **options)
    assert exc_info.value.category == "invalid_query"
    return exc_info.value.user_message


_REPLACED_ARGUMENTS = [
    "make_interval(months => length({call}), years := 1)",
    "make_interval(months := length({call}), years => 1)",
    "make_interval(months => 1, weeks := 2, days => length({call}), hours := 3)",
    'pg_catalog."make_interval"(months => length({call}), years := 1)',
]


@pytest.mark.parametrize(
    "value",
    [
        *_REPLACED_ARGUMENTS,
        "make_interval(days := 5)",
        "make_interval(days/* */:=5)",
        "lower(a := {call})",
    ],
)
def test_a_named_argument_is_written_with_an_arrow(value):
    sql = f"SELECT {value.format(call='version()')} AS x FROM data.roads"
    assert _refusal(sql) == "Write a named argument as name => value, not :="


@pytest.mark.parametrize(
    "value",
    [
        "make_interval(days => 5)",
        "make_interval(1, 2, days => gid)",
        "make_interval(secs => 1.5, years => gid)",
        "':='",
        "a[1:2]",
    ],
)
def test_a_named_argument_with_an_arrow_is_kept(value):
    validate_sql(f"SELECT {value} AS x FROM data.roads")


@pytest.mark.parametrize("call", ["version()", 'pg_catalog."version" ()', "lo_get(1)"])
@pytest.mark.parametrize("value", _REPLACED_ARGUMENTS)
def test_a_call_the_tree_does_not_show_is_refused(monkeypatch, value, call):
    monkeypatch.setattr(validator, "reject_unreadable_notations", lambda sql: None)
    sql = f"SELECT {value.format(call=call)} AS x FROM data.roads"
    assert _refusal(sql).startswith("Query uses a disallowed function")


@pytest.mark.parametrize(
    "value",
    [
        "JSON_VALUE(a, '$' RETURNING regclass)",
        "json_value(a, '$.b')",
        "glob(a, b)",
        "if(a, b, c)",
    ],
)
def test_a_call_that_is_no_function_in_the_tree_is_refused(value):
    name = value.split("(")[0].lower()
    assert _refusal(f"SELECT {value} AS x FROM data.roads") == (
        f"Query uses a disallowed function: {name}"
    )


@pytest.mark.parametrize("word", ["offset", "limit"])
@pytest.mark.parametrize("call", ["version(a)", '"version" (a)'])
def test_a_call_the_tree_takes_for_an_alias_is_refused(word, call):
    sql = (
        f'WITH "{word}" AS (SELECT 1) '
        f"SELECT a FROM data.roads straight_join {word} {call}"
    )
    assert _refusal(sql).startswith("Query uses a disallowed function")


@pytest.mark.parametrize(
    "argument",
    [
        "('SELECT 1'::text).ts_stat",
        "r.ts_stat",
        "r.gid",
        "current_user",
        "session_user",
        "'pg_class'::regclass",
        "CAST('10' AS regrole)",
        "regclass 'pg_class'",
        "(TABLE hidden)",
        "(SELECT 1 FROM data.hidden)",
        "(gid).date",
        'CAST(gid AS "regclass")',
        "(SELECT 1 FROM date)",
        "(SELECT 1 FROM day)",
        "(TABLE date)",
        "EXISTS(SELECT 1 FROM date)",
        "(SELECT (secret) FROM (SELECT 2) day, hidden, (SELECT 3) date)",
        "'a' ~ 'b'",
        "'a' || 'b'",
        '"gid" + 1',
    ],
)
@pytest.mark.parametrize(
    "value",
    [
        "make_interval(months => {}, years := 1)",
        "make_interval(months := {}, years => 1)",
        "make_interval(months => 1, weeks := 2, days => {}, hours := 3)",
    ],
)
def test_nothing_in_an_argument_the_tree_leaves_out_is_kept(
    monkeypatch, value, argument
):
    monkeypatch.setattr(validator, "reject_unreadable_notations", lambda sql: None)
    _refusal(f"SELECT {value.format(argument)} AS x FROM data.roads r")


def test_a_values_list_does_not_make_up_for_a_missing_query(monkeypatch):
    monkeypatch.setattr(validator, "reject_unreadable_notations", lambda sql: None)
    _refusal(
        "WITH v AS (VALUES (1)) SELECT make_interval("
        "months => (SELECT 1 FROM date), years := 1) AS x FROM data.roads"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "WITH v AS (VALUES (1)) SELECT gid FROM data.roads",
        "VALUES (1) UNION SELECT gid FROM data.roads",
        "SELECT * FROM (VALUES (1)) AS _values(a)",
        "TABLE data.roads",
        "SELECT gid FROM (TABLE data.roads) t UNION ALL (SELECT gid FROM data.roads)",
        'SELECT r.table, gid AS "select", gid AS table FROM data.roads r',
        "SELECT gid FROM data.roads WHERE gid IN (SELECT 1) AND EXISTS (SELECT 1)",
    ],
)
def test_every_kind_of_query_is_counted(sql):
    validate_sql(sql)


@pytest.mark.parametrize(
    "value",
    [
        "a BETWEEN pg_catalog.regtype 'x' AND 2",
        "a BETWEEN nosuch 'x' AND 2",
        "a BETWEEN tiger.text 'x' AND 'z'",
        "a BETWEEN nosuch.text 'x' AND 'z'",
        "a BETWEEN \"RegType\" 'x' AND 2",
    ],
)
def test_a_name_before_a_text_is_a_type(value):
    assert _refusal(f"SELECT {value} AS x FROM data.roads").startswith(
        "Query uses an expression that can't be checked"
    )


@pytest.mark.parametrize("word", ["user", "CURRENT_USER", "session_user"])
@pytest.mark.parametrize("value", ["date_trunc({}, a)", "extract({} FROM a)"])
def test_an_identity_keyword_is_refused_where_the_tree_reads_a_unit(value, word):
    _refusal(f"SELECT {value.format(word)} AS x FROM data.roads")


@pytest.mark.parametrize(
    "value",
    [
        "interval '1 day' + interval '1' day + interval '1-2' year to month",
        "date_trunc('month', a)::date",
        "date_trunc(unit, a)",
        "to_char(a, 'YYYY-MM-DD HH24:MI:SS')",
        "to_date('2024', 'YYYY')",
        'extract(isodow FROM a) + extract("year" FROM a)',
        "a->'b'->0->>'c'",
        "json_extract_path_text(a, 'b', 'c')",
        "tags[1] || tags[-1]",
        "'a'\n'b'",
        'a::pg_catalog.text || a::"text" || CAST(a AS "text")',
        "a BETWEEN pg_catalog.text 'x' AND 'z'",
        "a BETWEEN public.geometry 'x' AND 'z'",
        "a = U&'!0041' UESCAPE '!'",
        "a::timestamp(3) without time zone",
        "a::double precision[]",
        "regexp_replace(a, 'x', 'y', 'gi')",
        "substring(a FROM 2 FOR 3)",
        "a IS NOT NULL AND b IS TRUE OR c ISNULL",
        "a AT TIME ZONE 'utc'",
        "lag(a, 1) OVER (ORDER BY b DESC NULLS LAST)",
        "sum(a) OVER (ORDER BY b ROWS BETWEEN 2 PRECEDING AND CURRENT ROW EXCLUDE TIES)",
        "sum(a) OVER (ORDER BY b RANGE UNBOUNDED PRECEDING)",
        "current_date - 7",
        "jsonb '{}' ->> 'a'",
        'r.user || r.order || r.type || r."Größe"',
        'gid AS user, gid AS order, name type, name "Name"',
    ],
)
def test_ordinary_words_and_texts_are_kept(value):
    last = "" if " AS user" in value else " AS x"
    validate_sql(f"SELECT {value}{last} FROM data.roads r")


def test_no_exempt_word_names_the_user_or_the_database():
    assert KEYWORDS.isdisjoint(validator._BLOCKED_NILADIC_KEYWORDS)
    assert KEYWORDS.isdisjoint(validator._OID_ALIAS_TYPES)
    assert validator._PARSED_TYPES.isdisjoint(validator._BLOCKED_NILADIC_KEYWORDS)


def test_a_blocked_name_is_refused_even_where_the_tree_shows_it():
    sql = "SELECT lower(a) FROM data.roads"
    tree = sqlglot.parse_one(sql, dialect="postgres")
    reject_unexamined_calls(sql, tree, frozenset())
    with pytest.raises(SandboxError):
        reject_unexamined_calls(sql, tree, frozenset({"lower"}))


@pytest.mark.parametrize(
    "value",
    [
        "a OPERATOR(pg_catalog.||) a",
        "a OPERATOR (pg_catalog.~) 'x'",
        "a operator(nosuch.+) 1",
    ],
)
def test_an_operator_is_written_by_itself(value):
    assert _refusal(f"SELECT {value} AS x FROM data.roads") == (
        "Write an operator by itself, not as OPERATOR(...)"
    )


@pytest.mark.parametrize(
    "value",
    [
        "r.operator",
        "a::numeric(10,2)",
        "a::character varying(20)",
        "a::timestamptz(3)",
        "a::varbit(3)",
        "CAST(a AS varchar(20))",
        "CAST(a AS public.geometry(Point, 4326))",
        "a::geography(Point,4326)",
        "a::vector(3)",
        "numeric(10,2) '1.5'",
        "timestamp(0) '2024-01-01'",
        "a IN (1, 2)",
        "a = ANY (SELECT 1)",
        "a BETWEEN (1) AND (2)",
        "a NOT LIKE ('x')",
        "a SIMILAR TO ('x')",
        "a IS DISTINCT FROM (b)",
        "(a, b) OVERLAPS (a, b)",
        "a AT TIME ZONE ('utc')",
        "CASE WHEN (a) THEN (b) ELSE (a) END",
        "sum(a) FILTER (WHERE (a > 1)) OVER (PARTITION BY (b) ORDER BY (a))",
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY (a))",
        "count(DISTINCT (a))",
        "extract(epoch FROM (a))",
        "date_part('year', a)",
        "trim(BOTH 'x' FROM (a))",
        "substring(a FROM (1) FOR (2))",
        "position('a' IN (b))",
        "ceil(a) + floor(a) + mod(a, 2)",
        "initcap(a) || chr(65)",
        "coalesce(a, nullif(b, 1), greatest(a, b))",
        "format('%s', VARIADIC (a))",
        "current_timestamp(3)",
        "pg_catalog.substring(a, 1, 2)",
        'public.st_area(a) + "st_area"(b)',
        "LOWER /* */ (a)",
    ],
)
def test_a_parenthesis_that_follows_no_refused_call_is_kept(value):
    validate_sql(f"SELECT {value} AS x FROM data.roads r")


@pytest.mark.parametrize(
    "sql",
    [
        "WITH c (a, b) AS (SELECT 1, 2) SELECT c.a FROM c, data.roads",
        "WITH c AS NOT MATERIALIZED (SELECT 1 AS a) SELECT c.a FROM c, data.roads",
        'SELECT "V".a FROM data.roads, (VALUES (1, 2)) "V"(a, b)',
        "SELECT x.n FROM data.roads r CROSS JOIN LATERAL (SELECT r.gid) x(n)",
        "SELECT t.a FROM data.time t (a), data.offset AS o (b), data.filter f (c)",
        "SELECT r.a FROM data.roads r JOIN (SELECT 1 AS b) y ON (r.a = y.b)",
        "SELECT gid FROM data.roads TABLESAMPLE SYSTEM (10) REPEATABLE (1)",
        "SELECT a FROM data.roads GROUP BY (a), ROLLUP (b), CUBE (c)",
        "SELECT a FROM data.roads GROUP BY GROUPING SETS ((a), ())",
        "SELECT DISTINCT ON (a) lower(a) FROM data.roads LIMIT (5) OFFSET (1)",
        "SELECT a FROM data.roads FETCH FIRST (5) ROWS ONLY",
        "SELECT a FROM data.roads UNION ALL (SELECT 1) EXCEPT (SELECT 2)",
        "SELECT sum(a) OVER w FROM data.roads WINDOW w AS (PARTITION BY b)",
    ],
)
def test_a_list_or_a_clause_in_parentheses_is_kept(sql):
    validate_sql(sql)


def test_a_function_without_a_place_in_the_tree_is_harmless_to_every_caller():
    blocked = validator._BLOCKED_FUNCTIONS | _QUERY_BLOCKED_FUNCTIONS
    assert UNPLACED_FUNCTIONS & blocked == set()


async def test_no_function_has_the_name_of_a_grammar_word(test_db_session):
    """LIKE and OVERLAPS do what their operators do."""
    found = await test_db_session.scalars(
        text(
            "SELECT DISTINCT p.proname FROM pg_proc p "
            "LEFT JOIN pg_get_keywords() k ON k.word = p.proname "
            "WHERE p.proname = ANY(:words) "
            # A call by one of these two kinds of keyword is a syntax error.
            "AND coalesce(k.catcode, 'U') NOT IN ('R', 'C')"
        ),
        {"words": sorted({phrase.split()[-1] for phrase in GRAMMAR_WORDS})},
    )
    assert set(found) == {"like", "overlaps"}


def _argument_forms(names: list[str] | None, markers: list[str]):
    """One call's arguments by position, by name, both ways, and beside a literal."""
    yield markers
    for i, marker in enumerate(markers):
        for literal in ("'x'", "1"):
            yield markers[:i] + [literal] + markers[i + 1 :]
            others = [literal] * len(markers)
            yield others[:i] + [marker] + others[i + 1 :]
    if names is None:
        return
    for first_named in range(len(markers)):
        for spellings in (("=>", "=>"), ("=>", ":="), (":=", "=>")):
            named = [
                f'"{name}" {spellings[i % 2]} {marker}'
                for i, (name, marker) in enumerate(zip(names, markers))
            ][first_named:]
            yield markers[:first_named] + named
            yield markers[:first_named] + named[::-1]


async def test_no_allowed_function_loses_an_argument_to_the_parser(test_db_session):
    """Each argument PostgreSQL accepts is in the tree, or its notation is refused."""
    signatures = (
        await test_db_session.execute(
            text(
                "SELECT DISTINCT proname, pronargs - pronargdefaults, "
                "pronargs + CASE WHEN provariadic = 0 THEN 0 ELSE 5 END, "
                "proargnames::text[] FROM pg_proc "
                "WHERE pronargs > 0 AND prokind IN ('f', 'a', 'w') "
                "AND NOT 'internal'::regtype = ANY(proargtypes) ORDER BY 1, 2, 3"
            )
        )
    ).all()
    checked, lost = set(), set()
    for name, least, most, names in signatures:
        for size in range(max(least, 1), most + 1):
            markers = [f"lower(marker_{i})" for i in range(size)]
            named = names if names and all(names) and len(names) >= size else None
            for arguments in _argument_forms(named, markers):
                sql = f"SELECT {name}({', '.join(arguments)}) AS x FROM data.roads"
                try:
                    reject_unreadable_notations(sql)
                    tree = sqlglot.parse_one(sql, dialect="postgres")
                    validator._check_function_allowlist(tree, sql, set())
                except (SandboxError, sqlglot.errors.SqlglotError):
                    continue
                checked.add(name)
                columns = {column.name for column in tree.find_all(exp.Column)}
                if not columns.issuperset(re.findall(r"marker_\d+", sql)):
                    lost.add(sql)
    assert lost == set()
    assert {"make_interval", "date_trunc", "regexp_replace", "st_buffer"} <= checked


def test_a_word_of_another_kind_before_a_parenthesis_is_not_a_call():
    sql = "SELECT a || ('x') || (b) FROM data.roads WHERE (a) = (b)"
    tree = sqlglot.parse_one(sql, dialect="postgres")
    statement_calls.reject_unexamined_calls(sql, tree, frozenset())


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a FROM data.double precision",
        "SELECT a FROM data.character  varying",
        "SELECT a FROM data.char varying",
        "SELECT a FROM data.foreign key",
        'WITH "double precision" AS (SELECT 1 AS a) '
        "SELECT precision.a FROM double precision, data.roads",
    ],
)
def test_a_table_name_of_two_words_needs_quotes(sql):
    assert _refusal(sql) == "Put a table name of two words in double quotes"


def test_a_quoted_table_name_of_two_words_is_kept():
    query = validate_sql('SELECT a::double precision FROM data."double precision"')
    assert query.tables == {("data", "double precision")}
