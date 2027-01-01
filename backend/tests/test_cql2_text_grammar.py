"""CQL2 text precedence, negation and quoting, on every route that takes a filter.

AND binds tighter than OR, NOT tighter than both, and a quote inside a string is
written ``''`` or ``\\'``. Each text filter has to return the same rows as its
CQL2 JSON form, which states the grouping outright.
"""

import importlib.metadata
import json
import uuid

import pytest
from httpx import AsyncClient
from lark.exceptions import LarkError
from pygeofilter.parsers.cql2_text import parse as installed_parse
from sqlalchemy import text

from app.modules.catalog.datasets.domain.models import Dataset
from app.standards.ogc.cql2_text import parse
from app.standards.ogc.filtering import compile_feature_cql2

from tests.factories import create_dataset, get_user_id
from tests.test_ogc_features_filter import (  # noqa: F401 -- fixture
    _items_url,
    filter_dataset,
)

QUOTED = "O'Brien AND Sons OR Co"


def _op(op: str, *args) -> dict:
    return {"op": op, "args": list(args)}


def _eq(name: str, value) -> dict:
    return _op("=", {"property": name}, value)


_NAME = {"property": "name"}
_HEIGHT = {"property": "height"}

# gid: name, height, cat (x is null only for 6)
# 1: Alpha, 1.5, 1    2: Beta, 2.5, 2    3: Gamma, 3.5, 2
# 4: Delta, 10, 3     5: null, 20, 3     6: QUOTED, 30, 4
CASES = {
    "a_or_b_and_c": (
        "cat = 1 OR cat = 2 AND name = 'Beta'",
        _op("or", _eq("cat", 1), _op("and", _eq("cat", 2), _eq("name", "Beta"))),
        {1, 2},
    ),
    "a_and_b_or_c": (
        "cat = 3 AND name = 'Delta' OR cat = 1",
        _op("or", _op("and", _eq("cat", 3), _eq("name", "Delta")), _eq("cat", 1)),
        {1, 4},
    ),
    "a_or_b_or_c_and_d": (
        "cat = 1 OR cat = 2 OR cat = 3 AND name = 'Delta'",
        _op(
            "or",
            _eq("cat", 1),
            _eq("cat", 2),
            _op("and", _eq("cat", 3), _eq("name", "Delta")),
        ),
        {1, 2, 3, 4},
    ),
    "not_a_or_b": (
        "NOT cat = 1 OR cat = 1",
        _op("or", _op("not", _eq("cat", 1)), _eq("cat", 1)),
        {1, 2, 3, 4, 5, 6},
    ),
    "not_a_and_b": (
        "NOT cat = 1 AND cat = 1",
        _op("and", _op("not", _eq("cat", 1)), _eq("cat", 1)),
        set(),
    ),
    "not_group": (
        "NOT (cat = 1 OR cat = 2)",
        _op("not", _op("or", _eq("cat", 1), _eq("cat", 2))),
        {4, 5, 6},
    ),
    "not_nested_group": (
        "NOT (NOT (cat = 1)) OR NOT ((cat = 2 AND name = 'Beta')) AND cat = 2",
        _op(
            "or",
            _op("not", _op("not", _eq("cat", 1))),
            _op(
                "and",
                _op("not", _op("and", _eq("cat", 2), _eq("name", "Beta"))),
                _eq("cat", 2),
            ),
        ),
        {1, 3},
    ),
    "nested_parentheses": (
        "(cat = 1 OR cat = 2) AND "
        "(name = 'Beta' OR (name = 'Gamma' OR name = 'Alpha') AND height > 3)",
        _op(
            "and",
            _op("or", _eq("cat", 1), _eq("cat", 2)),
            _op(
                "or",
                _eq("name", "Beta"),
                _op(
                    "and",
                    _op("or", _eq("name", "Gamma"), _eq("name", "Alpha")),
                    _op(">", _HEIGHT, 3),
                ),
            ),
        ),
        {2, 3},
    ),
    "in_and_like": (
        "cat IN (1, 3) OR name LIKE 'G%' AND height < 1",
        _op(
            "or",
            _op("in", {"property": "cat"}, [1, 3]),
            _op("and", _op("like", _NAME, "G%"), _op("<", _HEIGHT, 1)),
        ),
        {1, 4, 5},
    ),
    "between": (
        "height BETWEEN 2 AND 4 OR cat = 4 AND name LIKE 'A%'",
        _op(
            "or",
            _op("between", _HEIGHT, 2, 4),
            _op("and", _eq("cat", 4), _op("like", _NAME, "A%")),
        ),
        {2, 3},
    ),
    "is_null": (
        "name IS NULL OR cat = 2 AND name = 'Beta'",
        _op(
            "or",
            _op("isNull", _NAME),
            _op("and", _eq("cat", 2), _eq("name", "Beta")),
        ),
        {2, 5},
    ),
    "doubled_quote": (
        "name = 'O''Brien AND Sons OR Co'",
        _eq("name", QUOTED),
        {6},
    ),
    "doubled_quote_mixed": (
        "cat = 1 OR name = 'O''Brien AND Sons OR Co' AND height > 100",
        _op("or", _eq("cat", 1), _op("and", _eq("name", QUOTED), _op(">", _HEIGHT, 100))),
        {1},
    ),
    # A lone letter after an escaped quote: inside the string it is text, outside
    # it is a column.
    "backslash_quote": (
        r"name = 'O\'Brien AND Sons OR Co' AND x IS NULL OR name = 'it\'s x'",
        _op(
            "or",
            _op("and", _eq("name", QUOTED), _op("isNull", {"property": "x"})),
            _eq("name", "it's x"),
        ),
        {6},
    ),
}  # fmt: skip


@pytest.fixture
async def rows(client: AsyncClient, filter_dataset: Dataset, test_db_session):  # noqa: F811
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{filter_dataset.table_name} "
            "(geom, geom_4326, name, height, cat) VALUES ("
            "ST_SetSRID(ST_MakePoint(-73.95, 40.75), 4326), "
            "ST_SetSRID(ST_MakePoint(-73.95, 40.75), 4326), :name, 30, 4)"
        ).bindparams(name=QUOTED)
    )
    await test_db_session.commit()
    return filter_dataset


async def _ids(client: AsyncClient, dataset: Dataset, expr: str, lang: str) -> set[int]:
    resp = await client.get(
        _items_url(dataset), params={"filter": expr, "filter-lang": lang}
    )
    assert resp.status_code == 200, resp.text
    return {int(feature["id"]) for feature in resp.json()["features"]}


@pytest.mark.anyio
@pytest.mark.parametrize("case", CASES)
async def test_text_filter_returns_the_rows_of_its_json_form(
    client: AsyncClient, rows: Dataset, case: str
):
    text_expr, json_expr, expected = CASES[case]

    assert await _ids(client, rows, text_expr, "cql2-text") == expected
    assert await _ids(client, rows, json.dumps(json_expr), "cql2-json") == expected


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["/collections/datasets/items", "/search/datasets/"])
async def test_catalog_search_groups_and_before_or(
    client: AsyncClient, test_db_session, route: str
):
    admin_id = await get_user_id(test_db_session, "admin")
    tag = uuid.uuid4().hex[:8]
    titles = {"a": f"{tag} a", "b": f"{tag} b", "quoted": f"{tag} O'Brien"}
    for title in titles.values():
        await create_dataset(
            test_db_session,
            created_by=admin_id,
            name=title,
            visibility="public",
            srid=4326,
        )

    async def matched(expr: str) -> set[str]:
        resp = await client.get(route, params={"filter": expr, "limit": 50})
        assert resp.status_code == 200, resp.text
        return {title for title in titles.values() if json.dumps(title) in resp.text}

    a, b, quoted = titles["a"], titles["b"], titles["quoted"]
    escaped = quoted.replace("'", "''")
    assert await matched(f"title = '{a}' OR title = '{b}' AND srid = 2263") == {a}
    assert await matched(
        f"NOT (title = '{a}' OR title = '{b}') AND title LIKE '{tag}%'"
    ) == {quoted}
    assert await matched(f"title = '{escaped}'") == {quoted}


REFUSED = {
    "unknown_property": ("cat = 1 OR bogus = 1 AND cat = 2", "bogus"),
    "unknown_property_negated": ("NOT (cat = 1 OR bogus = 1)", "bogus"),
    "hidden_column": ("NOT (cat = 1 OR gid = 1)", "gid"),
    "type_mismatch_negated": ("NOT (cat = 1 OR name > 5)", "'text'"),
    "like_on_integer_negated": ("NOT (cat LIKE 'x%' OR cat = 1)", "LIKE"),
    "function": ("NOT (lower(name) = 'alpha' OR cat = 1)", "Unsupported CQL2"),
    "sleep": ("cat = 1 OR pg_sleep(5) = 1 AND cat = 2", "Unsupported CQL2"),
    "subquery": ("cat IN (SELECT gid FROM catalog.users)", "Invalid CQL2"),
    "line_comment": ("cat = 1 -- OR cat = 2", "Invalid CQL2"),
    "block_comment": ("cat = 1 /* x */ OR cat = 2", "Invalid CQL2"),
    "stacked_statement": ("cat = 1; DROP TABLE data.x", "Invalid CQL2"),
    "quote_breakout": ("name = '' OR ''1''=''1'", "Invalid CQL2"),
    "unterminated_string": ("name = 'O''Brien", "Invalid CQL2"),
    "escaped_closing_quote": (r"name = 'x\'", "Invalid CQL2"),
    "bare_literal": ("NOT (cat = 1 OR 'x')", "Invalid CQL2"),
    "double_not": ("NOT NOT cat = 1", "Invalid CQL2"),
}


@pytest.mark.anyio
@pytest.mark.parametrize("case", REFUSED)
async def test_refused_constructs_stay_refused(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    case: str,
):
    expr, fragment = REFUSED[case]
    resp = await client.get(_items_url(filter_dataset), params={"filter": expr})

    assert resp.status_code == 400, resp.text
    assert fragment in resp.json()["detail"]


@pytest.mark.parametrize(
    ("literal", "value"),
    [
        ("'x'' OR 1=1 --'", "x' OR 1=1 --"),
        (r"'x\' OR 1=1 --'", "x' OR 1=1 --"),
        ("''", ""),
        ("''''", "'"),
        (r"'100\%'", r"100\%"),
        (r"'a\\''b'", r"a\\'b"),
    ],
)
def test_an_unescaped_string_is_only_ever_a_bind(literal: str, value: str):
    sql, binds = compile_feature_cql2(
        f"name = {literal}", "cql2-text", {"name": "text"}
    )

    assert sql == "(name = :cql2_0)"
    assert [bind.value for bind in binds] == [value]


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["features", "records", "search"])
async def test_deeply_nested_not_never_answers_500(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    route: str,
):
    url, predicate = {
        "features": (_items_url(filter_dataset), "cat = 1"),
        "records": ("/collections/datasets/items", "srid = 1"),
        "search": ("/search/datasets/", "srid = 1"),
    }[route]
    for depth in (20, 400, 1_500):
        expr = "NOT (" * depth + predicate + ")" * depth
        resp = await client.get(url, params={"filter": expr})
        assert resp.status_code in (200, 400), (depth, resp.text[:200])


# What the carried rules correct, with a filter that names the intended grouping
# (or the unescaped value) in a form the installed grammar already reads.
CARRIED_FOR = [
    ("n1 = 1 OR n1 = 2 AND n2 = 3", "n1 = 1 OR (n1 = 2 AND n2 = 3)"),
    ("NOT (n1 = 1 OR n1 = 2)", None),
    ("n1 = 'O''Brien'", None),
    (r"n1 = 'O\'Brien'", None),
]


def _installed_still_misreads() -> list[str]:
    misread = []
    for expr, grouped in CARRIED_FOR:
        try:
            correct = installed_parse(expr) == (
                installed_parse(grouped) if grouped else parse(expr)
            )
        except LarkError:
            correct = False
        if not correct:
            misread.append(expr)
    return misread


def test_the_installed_pygeofilter_still_needs_the_carried_rules():
    assert _installed_still_misreads(), (
        f"pygeofilter {importlib.metadata.version('pygeofilter')} parses these "
        "filters correctly by itself. Delete app/standards/ogc/cql2_text.py and "
        "its NOTICE entry, call pygeofilter.parsers.cql2_text.parse from "
        "filtering.py again, and remove this test."
    )
