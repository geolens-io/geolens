"""A CQL2-JSON filter that decodes and parses but is malformed answers 400, never 500."""

import json
import random
import signal
import sys
import time
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import InternalError

from app.core.db.pg_ranges import INT8_MAX, INT8_MIN
from app.modules.catalog.datasets.domain.models import Dataset
from app.standards.ogc.filtering import (
    MAX_COLLECTION_DEPTH,
    MAX_FILTER_DEPTH,
    MAX_GEOMETRY_TESTS,
)

from tests.test_ogc_features_filter import (  # noqa: F401  (pytest fixture)
    _items_url,
    filter_dataset,
)

_PAST_INT_STR_LIMIT = "1" + "0" * 4400

REGRESSIONS = {
    "in-member-list-not-a-list": '{"op":"in","args":[{"property":"name"},1]}',
    "property-name-not-a-string": '{"op":"=","args":[{"property":[]},"x"]}',
    "integer-literal-past-the-digit-limit": (
        '{"op":"=","args":[{"property":"cat"},' + _PAST_INT_STR_LIMIT + "]}"
    ),
    "timestamp-in-member-list-not-a-list": (
        '{"op":"in","args":[{"property":"created"},1]}'
    ),
}

_OPS = [
    "=", "<>", "<", ">=", "in", "between", "like", "isNull", "not", "and", "or",
    "s_intersects", "t_after", "a_contains", "casei", "nope", 7, None, [],
]  # fmt: skip
_PROPS = ["name", "created", "updated", "geometry", "cat", "", [], {}, 1, None, True]
_LITERALS = [
    1, -1.5, "x", "", True, None, [], {}, [1], [[]], {"x": 1}, {"timestamp": 5},
    {"bbox": [1, 2]}, {"type": "Point"}, {"date": "nope"}, {"interval": [1]},
    {"function": 1}, 10**30, 1e308,
]  # fmt: skip


def _generated_expressions() -> list[str]:
    rng = random.Random(4172)
    out: list[str] = []
    for _ in range(90):
        op = rng.choice(_OPS)
        args: object
        shape = rng.randrange(5)
        if shape == 0:
            args = rng.choice(_LITERALS)
        elif shape == 1:
            args = []
        else:
            args = [
                {"property": rng.choice(_PROPS)}
                if rng.random() < 0.6
                else rng.choice(_LITERALS)
                for _ in range(rng.randrange(1, 4))
            ]
            if rng.random() < 0.4:
                args.append(rng.choice(_LITERALS))
        node: dict = {"op": op, "args": args}
        if rng.random() < 0.25:
            node = {"op": rng.choice(["and", "or", "not"]), "args": [node, node]}
        out.append(json.dumps(node))
    # Nesting well inside the depth limit, with a malformed leaf.
    leaf = {"op": "in", "args": [{"property": "name"}, 1]}
    for _ in range(40):
        leaf = {"op": "not", "args": [leaf]}
    out.append(json.dumps(leaf))
    return out


def _routes(dataset: Dataset) -> dict[str, str]:
    return {
        "search": "/search/datasets/",
        "records": "/collections/datasets/items",
        "features": _items_url(dataset),
    }


@pytest.mark.anyio
@pytest.mark.parametrize("name", REGRESSIONS)
@pytest.mark.parametrize("route", ["search", "records", "features"])
async def test_malformed_filter_is_a_400(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    route: str,
    name: str,
):
    resp = await client.get(
        _routes(filter_dataset)[route],
        params={"filter-lang": "cql2-json", "filter": REGRESSIONS[name]},
    )

    assert resp.status_code == 400, resp.text
    assert "detail" in resp.json()


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["search", "records", "features"])
async def test_generated_malformed_filters_never_answer_500(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    route: str,
):
    url = _routes(filter_dataset)[route]
    failures = []
    for expr in _generated_expressions():
        try:
            resp = await client.get(
                url, params={"filter-lang": "cql2-json", "filter": expr}
            )
        except Exception as e:  # broad: the test client re-raises an unhandled 500
            failures.append((type(e).__name__, expr[:120]))
            continue
        if resp.status_code >= 500:
            failures.append((resp.status_code, expr[:120]))

    assert not failures


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["search", "records"])
@pytest.mark.parametrize(
    "expr",
    [
        '{"op":"and","args":[true,{"op":"=","args":[{"property":"title"},"x"]}]}',
        '{"op":"or","args":[{"op":"not","args":[false]},{"op":"=","args":[{"property":"title"},"x"]}]}',
    ],
)
async def test_a_boolean_literal_operand_is_still_accepted(
    client: AsyncClient, route: str, expr: str
):
    url = {"search": "/search/datasets/", "records": "/collections/datasets/items"}[
        route
    ]
    resp = await client.get(url, params={"filter-lang": "cql2-json", "filter": expr})

    assert resp.status_code == 200, resp.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stamp", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"]
)
async def test_a_timestamp_past_the_supported_years_in_utc_is_a_400(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    stamp: str,
):
    expr = json.dumps(
        {"op": "=", "args": [{"property": "built"}, {"timestamp": stamp}]}
    )
    resp = await client.get(
        _items_url(filter_dataset),
        params={"filter-lang": "cql2-json", "filter": expr},
    )

    assert resp.status_code == 400, resp.text


_SEARCH_AND_RECORDS = {
    "search": "/search/datasets/",
    "records": "/collections/datasets/items",
}


@pytest.mark.anyio
@pytest.mark.parametrize("route", _SEARCH_AND_RECORDS)
@pytest.mark.parametrize(
    "expr",
    [
        '{"op":"=","args":[{"property":"title"},5]}',
        '{"op":"<","args":[{"property":"title"},5]}',
        '{"op":"like","args":[{"property":"title"},5]}',
        '{"op":"=","args":[{"property":"title"},[]]}',
        '{"op":"in","args":[{"property":"title"},[1,2]]}',
        '{"op":"=","args":[{"property":"updated"},"x"]}',
        '{"op":"between","args":[{"property":"srid"},"a","b"]}',
        '{"op":"t_before","args":[{"property":"updated"},5]}',
        '{"op":"t_after","args":[{"property":"updated"},"x"]}',
        '{"op":"t_before","args":[{"property":"srid"},{"date":"2020-01-01"}]}',
        '{"op":"between","args":[5,{"property":"title"},10]}',
        '{"op":"between","args":[5,-1,{"property":"title"}]}',
        '{"op":"like","args":[{"property":"title"},{"date":"2020-01-01"}]}',
        '{"op":"=","args":[{"property":"title"},{"interval":["2020-01-01","2020-01-02"]}]}',
    ],
)
async def test_a_literal_of_the_wrong_type_is_a_400(
    client: AsyncClient, route: str, expr: str
):
    resp = await client.get(
        _SEARCH_AND_RECORDS[route],
        params={"filter-lang": "cql2-json", "filter": expr},
    )

    assert resp.status_code == 400, resp.text
    assert "detail" in resp.json()


@pytest.mark.anyio
@pytest.mark.parametrize("route", _SEARCH_AND_RECORDS)
@pytest.mark.parametrize("lang", ["cql2-text", "cql2-json"])
@pytest.mark.parametrize(
    ("number", "status_code"),
    [(INT8_MIN, 200), (INT8_MIN - 1, 400), (INT8_MAX, 200), (INT8_MAX + 1, 400)],
)
async def test_arithmetic_takes_exactly_the_bigint_range(
    client: AsyncClient, route: str, lang: str, number: int, status_code: int
):
    # A property takes a number in its column's own range, so this adds two numbers.
    offset = -INT8_MAX if number > 0 else INT8_MAX
    total = {"op": "+", "args": [number, offset]}
    expr = {
        "cql2-text": f"srid > {number} + {offset}",
        "cql2-json": json.dumps({"op": ">", "args": [{"property": "srid"}, total]}),
    }[lang]
    resp = await client.get(
        _SEARCH_AND_RECORDS[route], params={"filter-lang": lang, "filter": expr}
    )

    assert resp.status_code == status_code, resp.text
    if status_code == 400:
        assert "out of range" in resp.json()["detail"]


_BAD_POLYGON = '{"type":"Polygon","coordinates":[[[0,0],[1,1]]]}'


@pytest.mark.anyio
@pytest.mark.parametrize("route", _SEARCH_AND_RECORDS)
@pytest.mark.parametrize(
    ("lang", "expr", "fragment"),
    [
        ("cql2-text", "ENVELOPE(1 2 3 4) - srid = 1", "arithmetic takes numbers"),
        ("cql2-text", "'a' * 2 = 'aa'", "arithmetic takes numbers"),
        ("cql2-text", f"srid = {'9' * 4_000} * {'9' * 4_000}", "out of range"),
        ("cql2-text", "foo * 2 = 1", "unknown property 'foo' in arithmetic"),
        ("cql2-text", "srid + 1 = 2 - foo", "unknown property 'foo' in arithmetic"),
        ("cql2-text", "SRID=4326;POINT(1 2) LIKE title", "must be a string"),
        ("cql2-text", "title * 2 = 1", "not evaluable"),
        ("cql2-text", "srid = title", "not evaluable"),
        ("cql2-text", "srid = 99999999999", "not evaluable"),
        ("cql2-text", "S_INTERSECTS(POINT(1 2), title)", "apply to the geometry"),
        (
            "cql2-json",
            '{"op":"s_intersects","args":[{"property":"geometry"},'
            + _BAD_POLYGON
            + "]}",
            "Invalid spatial filter geometry",
        ),
        (
            "cql2-json",
            '{"op":"=","args":[{"op":"=","args":[{"property":"srid"},1]},1]}',
            "can't be used as a value",
        ),
        (
            "cql2-json",
            '{"op":"between","args":[{"op":"between","args":[{"property":"srid"},1,2]},1,2]}',
            "can't be used as a value",
        ),
        (
            "cql2-json",
            '{"op":"=","args":[{"op":"*","args":[{"interval":["..","P1D"]},2]},1]}',
            "arithmetic takes numbers",
        ),
        (
            "cql2-json",
            '{"op":"t_during","args":[{"property":"updated"},{"interval":"2020-01-01"}]}',
            "an interval takes two ends",
        ),
        (
            "cql2-json",
            '{"op":"t_after","args":[{"property":"updated"},{"timestamp":"2 days ago"}]}',
            "a full date, or a date and time",
        ),
        (
            "cql2-json",
            '{"op":"t_after","args":[{"property":"updated"},'
            '{"type":0,"coordinates":0,"filter":{"timestamp":"2 days ago"}}]}',
            "is not a date or timestamp",
        ),
        (
            "cql2-json",
            '{"op":"t_after","args":[{"property":"updated"},{"timestamp":"1601010100000"}]}',
            "a full date, or a date and time",
        ),
        (
            "cql2-json",
            '{"op":"t_after","args":[{"property":"updated"},{"timestamp":"2020-01-01-05:00"}]}',
            "a full date, or a date and time",
        ),
        (
            "cql2-json",
            '{"op":"t_during","args":[{"property":"updated"},{"interval":["2020-01-01-05:00","2021-01-01"]}]}',
            "a full date, or a date and time",
        ),
        (
            "cql2-json",
            '{"op":"t_during","args":[{"property":"updated"},{"interval":["..","P999999999999D"]}]}',
            "too large",
        ),
        (
            "cql2-text",
            "updated = TIMESTAMP('2020-13-01T00:00:00Z')",
            "month must be in 1..12",
        ),
        (
            "cql2-json",
            '{"op":"t_after","args":[{"property":"updated"},{"timestamp":"2020-01-01T00:00:00.5  +02:00"}]}',
            "a full date, or a date and time",
        ),
        (
            "cql2-json",
            '{"op":"t_after","args":[{"property":"updated"},{"timestamp":"2020-01-01 +02:00"}]}',
            "a full date, or a date and time",
        ),
        (
            "cql2-text",
            "updated = TIMESTAMP('2020-01-01T00:00:00+25:00')",
            "offset must be under 24 hours",
        ),
        (
            "cql2-json",
            '{"op":"t_after","args":[{"property":"updated"},{"timestamp":"2020-01-01T00:00:00+25:00"}]}',
            "offset must be under 24 hours",
        ),
        (
            "cql2-json",
            '{"op":"s_intersects","args":[{"property":"geometry"},{"type":"GeometryCollection",'
            '"geometries":[{"type":"Point","coordinates":[1,1]}]}]}',
            "a geometry collection can only be written in CQL2 text",
        ),
        ("cql2-json", '{"op":"not","args":[{"property":"srid"}]}', "take predicates"),
        (
            "cql2-json",
            '{"op":"and","args":[{"op":"=","args":[{"property":"srid"},1]},5]}',
            "logical operators take predicates",
        ),
        ("cql2-text", "S_INTERSECTS(geometry,'\u202e')", "need a geometry literal"),
        ("cql2-text", "S_INTERSECTS(title,POINT(1 2))", "apply to the geometry"),
        ("cql2-text", "S_INTERSECTS(geometry,foo)", "apply to the geometry"),
        ("cql2-text", "RELATE(geometry,POINT(1 2),'\u202e')", "RELATE pattern"),
        ("cql2-text", "BBOX(geometry,1,2,3,4,'0=\u202e')", "BBOX crs"),
        (
            "cql2-text",
            " OR ".join(["geometry IS NULL"] * (MAX_GEOMETRY_TESTS + 1)),
            "at most 20 times",
        ),
    ],
)
async def test_a_filter_the_database_would_refuse_is_a_400(
    client: AsyncClient, route: str, lang: str, expr: str, fragment: str
):
    resp = await client.get(
        _SEARCH_AND_RECORDS[route], params={"filter-lang": lang, "filter": expr}
    )

    assert resp.status_code == 400, resp.text
    assert fragment in resp.json()["detail"]


def _at_the_limits(length: int = 10_000) -> dict[str, tuple[str, str]]:
    """Filters that fill the nesting and length limits in different ways."""
    srid, updated = {"property": "srid"}, {"property": "updated"}
    year = {"interval": ["2020-01-01", "2021-01-01"]}
    room = length - 250
    # The most Python converts to a number without an error.
    digits = "1" * min(room, sys.get_int_max_str_digits())

    def as_json(expr: dict) -> tuple[str, str]:
        return "cql2-json", json.dumps(expr, separators=(",", ":"))

    def nested(wrap, expr) -> tuple[str, str]:
        for _ in range(MAX_FILTER_DEPTH - 1):
            expr = wrap(expr)
        return as_json(expr)

    def run(term: str) -> tuple[str, str]:
        return "cql2-text", " OR ".join([term] * (length // (len(term) + 4)))

    def compared(literal: dict) -> tuple[str, str]:
        return as_json({"op": "=", "args": [updated, literal]})

    def wrapped(**members) -> dict:
        return {"type": 0, "coordinates": 0, **members}

    lower = wrapped(name="lower", arguments=[{"timestamp": digits}])
    return {
        "between": nested(lambda e: {"op": "between", "args": [e, srid, srid]}, srid),
        "column_last": nested(lambda e: {"op": "=", "args": [e, srid]}, 1),
        "during": nested(lambda e: {"op": "t_during", "args": [e, year]}, updated),
        "timestamp": compared({"timestamp": "1 " * (room // 2)}),
        "digits": compared({"timestamp": digits}),
        "fraction": compared({"timestamp": "2020-01-01T00:00:00." + digits}),
        "interval": as_json(
            {"op": "t_during", "args": [updated, {"interval": [digits, ".."]}]}
        ),
        "interval_words": as_json(
            {
                "op": "t_during",
                "args": [updated, {"interval": ["1 " * (room // 2), ".."]}],
            }
        ),
        "wrapped_timestamp": compared(wrapped(filter={"timestamp": digits})),
        "wrapped_interval": compared(wrapped(filter={"interval": [digits, ".."]})),
        "function_timestamp": as_json({"op": "=", "args": [{"function": lower}, 1]}),
        "unknown_arithmetic": run("foo * 100000000 = 1"),
        "geometry": run("geometry IS NULL"),
        "text_timestamps": run("updated = TIMESTAMP('2020-01-01T00:00:00Z')"),
    }


_BUDGET_S = 3


@pytest.fixture
def cpu_budget():
    """Interrupt the test past ``_BUDGET_S`` of processor time.

    Without it an unbounded filter would hang the run. Processor time, so a busy
    machine doesn't count; an answer takes under 0.1 s.
    """

    def expire(*_):
        raise TimeoutError("the filter used up its processor time")

    previous = signal.signal(signal.SIGVTALRM, expire)
    # Repeats, in case a handler swallows the first interrupt.
    signal.setitimer(signal.ITIMER_VIRTUAL, _BUDGET_S, 1)
    yield
    signal.setitimer(signal.ITIMER_VIRTUAL, 0)
    signal.signal(signal.SIGVTALRM, previous)


@pytest.mark.anyio
@pytest.mark.parametrize("name", _at_the_limits())
async def test_a_filter_at_the_limits_is_answered_promptly(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    cpu_budget,
    name: str,
):
    lang, expr = _at_the_limits()[name]
    # A handler may turn the interrupt into an ordinary response.
    started = time.process_time()
    for url in _routes(filter_dataset).values():
        resp = await client.get(url, params={"filter-lang": lang, "filter": expr})
        assert resp.status_code in (200, 400), resp.text[:200]
    assert time.process_time() - started < _BUDGET_S


@pytest.mark.anyio
async def test_an_unusable_geometry_on_the_items_route_is_a_400(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
):
    for literal in ("POLYGON((0 0,1 1))", "SRID=3857;POINT(1 2)"):
        resp = await client.get(
            _items_url(filter_dataset),
            params={"filter": f"S_INTERSECTS(geometry, {literal})"},
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == "Invalid spatial filter geometry"


def _collections(levels: int, *, text: bool) -> str:
    if text:
        opened = "GEOMETRYCOLLECTION(" * levels
        return f"S_INTERSECTS(geometry,{opened}POINT(1 1){')' * levels})"
    geometry: dict = {"type": "Point", "coordinates": [1, 1]}
    for _ in range(levels):
        geometry = {
            "type": "GeometryCollection",
            "coordinates": [],
            "geometries": [geometry],
        }
    return json.dumps(
        {"op": "s_intersects", "args": [{"property": "geometry"}, geometry]}
    )


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["search", "records", "features"])
@pytest.mark.parametrize("text", [True, False])
async def test_geometry_collections_nest_up_to_a_limit(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    route: str,
    text: bool,
):
    url = _routes(filter_dataset)[route]
    lang = "cql2-text" if text else "cql2-json"

    for levels, status in (
        (MAX_COLLECTION_DEPTH, 200),
        (MAX_COLLECTION_DEPTH + 1, 400),
    ):
        expr = _collections(levels, text=text)
        resp = await client.get(url, params={"filter-lang": lang, "filter": expr})
        assert resp.status_code == status, resp.text
    assert "can nest at most 5 levels" in resp.json()["detail"]


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["search", "records", "features"])
async def test_a_geometry_crs_is_an_epsg_code(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    route: str,
):
    """PostGIS quotes other text back cut inside a character, which can't be decoded."""
    for name, status in (("urn:ogc:def:crs:EPSG::4326", 200), ("x::0=\u202e", 400)):
        geometry = {
            "type": "Point",
            "coordinates": [1, 2],
            "crs": {"type": "name", "properties": {"name": name}},
        }
        expr = {"op": "s_intersects", "args": [{"property": "geometry"}, geometry]}
        resp = await client.get(
            _routes(filter_dataset)[route],
            params={"filter-lang": "cql2-json", "filter": json.dumps(expr)},
        )
        assert resp.status_code == status, resp.text
    assert "EPSG" in resp.json()["detail"]


# The fraction a caller sends, and the microseconds it means.
_FRACTIONS = {
    "5": 500_000,
    "123": 123_000,
    "12345": 123_450,
    "123456": 123_456,
    "987654321": 987_654,
}


def _fraction_stamps(fraction: str) -> list[str]:
    """12:34:56 UTC with *fraction*, with and without a space before the offset."""
    return [
        f"2021-06-15 {hour}:34:56.{fraction}{gap}{offset}"
        for hour, offset in (("14", "+02:00"), ("12", "+0000"), ("12", "Z"))
        for gap in ("", " ")
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("fraction", _FRACTIONS)
async def test_a_fraction_before_the_offset_reads_as_the_same_instant(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    test_db_session,
    fraction: str,
):
    instant = datetime(2021, 6, 15, 12, 34, 56, _FRACTIONS[fraction], UTC)
    table = f"data.{filter_dataset.table_name}"
    for statement, value in (
        # ``built`` has no time zone and holds UTC.
        (
            f"UPDATE {table} SET built = :value WHERE name = 'Beta'",
            instant.replace(tzinfo=None),
        ),
        (
            f"UPDATE catalog.records SET created_at = :value "
            f"WHERE id = '{filter_dataset.record_id}'",
            instant,
        ),
    ):
        await test_db_session.execute(text(statement), {"value": value})
    await test_db_session.commit()

    for stamp in _fraction_stamps(fraction):
        for route, url in _routes(filter_dataset).items():
            name = "built" if route == "features" else "created"
            expr = {"op": "=", "args": [{"property": name}, {"timestamp": stamp}]}
            resp = await client.get(
                url, params={"filter-lang": "cql2-json", "filter": json.dumps(expr)}
            )
            assert resp.status_code == 200, (route, stamp, resp.text)
            assert resp.json()["numberMatched"] == 1, (route, stamp)


_BAD_BBOXES = {
    "undecodable": '["\u202e",2,3,4]',
    "strings": '["1","2","3","4"]',
    "boolean": "[true,2,3,4]",
    "null": "[null,2,3,4]",
    "nan": "[NaN,2,3,4]",
    "infinity": "[1,2,Infinity,4]",
    "too_large": f"[{'9' * 400},2,3,4]",
    "height": '[1,2,"a",3,4,5]',
    "three": "[1,2,3]",
    "not_a_list": '"1,2,3,4"',
}


def _bbox_filters(bbox: str) -> dict[str, str]:
    """A bbox everywhere a CQL2 JSON filter can hold one."""
    point, box = '{"property":"geometry"}', f'{{"bbox":{bbox}}}'
    call = f'{{"function":{{"name":"lower","arguments":[{box}]}}}}'
    return {
        "operand": f'{{"op":"s_intersects","args":[{point},{box}]}}',
        "argument": f'{{"op":"=","args":[{call},1]}}',
        "list": f'{{"op":"in","args":[{point},[{box}]]}}',
    }


@pytest.mark.anyio
@pytest.mark.parametrize("bbox", _BAD_BBOXES)
async def test_a_bbox_that_isnt_finite_numbers_is_a_400(
    client: AsyncClient,
    admin_auth_header: dict,
    filter_dataset: Dataset,  # noqa: F811
    bbox: str,
):
    dataset = f"/datasets/{filter_dataset.id}"
    world = {"bbox": [-1, -1, 1, 1]}
    buffer = {"operation": "buffer", "distance_meters": 10}
    for expr in _bbox_filters(_BAD_BBOXES[bbox]).values():
        answers = []
        for url, values in (
            ("/search/datasets/", {}),
            ("/search/datasets/", {"q": "points"}),
            ("/collections/datasets/items", {}),
            (_items_url(filter_dataset), {}),
        ):
            params = {**values, "filter-lang": "cql2-json", "filter": expr}
            answers.append(await client.get(url, params=params))
        answers.append(await client.get(f"{dataset}/rows/", params={"filter": expr}))
        for url, body in (
            (f"{dataset}/aggregate/", {"op": "count"}),
            (f"{dataset}/aggregate/", {"op": "count", **world}),
            (f"{dataset}/analysis/preview/", buffer),
        ):
            content = json.dumps(body)[:-1] + f', "filter": {expr}}}'
            answers.append(
                await client.post(
                    url,
                    content=content,
                    headers={**admin_auth_header, "content-type": "application/json"},
                )
            )
        for resp in answers:
            assert resp.status_code in (400, 422), (resp.url, resp.text)
            assert "a bbox takes four or six finite numbers" in resp.text, resp.url


@pytest.mark.anyio
@pytest.mark.parametrize("gap", ["", " "])
@pytest.mark.parametrize(
    ("offset", "names"), [("+0000", ["Alpha", "Beta"]), ("+02:00", ["Alpha"])]
)
async def test_a_space_before_the_offset_selects_the_same_rows(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    gap: str,
    offset: str,
    names: list[str],
):
    """Ruby and ``strftime`` write one. Beta was built at 12:00 that day."""
    stamp = f"2021-06-15 13:00:00{gap}{offset}"
    expr = {"op": "<", "args": [{"property": "built"}, {"timestamp": stamp}]}
    resp = await client.get(
        _items_url(filter_dataset),
        params={"filter-lang": "cql2-json", "filter": json.dumps(expr)},
    )

    assert resp.status_code == 200, resp.text
    found = [f["properties"]["name"] for f in resp.json()["features"]]
    assert sorted(found) == names


class _TableSwapped(Exception):
    sqlstate = "XX000"


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["search", "records", "features"])
@pytest.mark.parametrize("lang", ["cql2-text", "cql2-json"])
async def test_an_internal_database_error_blames_only_a_spatial_filter(
    client: AsyncClient,
    filter_dataset: Dataset,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    lang: str,
):
    """PostGIS and PostgreSQL's own faults share one SQLSTATE."""

    async def fail(*args, **kwargs):
        raise InternalError(
            "SELECT", {}, _TableSwapped("could not open relation with OID 12345")
        )

    monkeypatch.setattr("app.modules.catalog.search.router.search_dataset_page", fail)
    monkeypatch.setattr("app.standards.ogc.router.get_features", fail)
    name = "cat" if route == "features" else "srid"
    plain, spatial = {
        "cql2-text": (
            f"{name} = 1 OR NOT {name} IN (2, 3)",
            f"{name} = 1 OR NOT S_INTERSECTS(geometry, POINT(1 2))",
        ),
        "cql2-json": (
            json.dumps({"op": "=", "args": [{"property": name}, 1]}),
            json.dumps(
                {
                    "op": "s_intersects",
                    "args": [
                        {"property": "geometry"},
                        {"type": "Point", "coordinates": [1, 2]},
                    ],
                }
            ),
        ),
    }[lang]
    url = _routes(filter_dataset)[route]

    resp = await client.get(url, params={"filter": spatial, "filter-lang": lang})
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Invalid spatial filter geometry"
    with pytest.raises(InternalError):
        await client.get(url, params={"filter": plain, "filter-lang": lang})


@pytest.mark.anyio
@pytest.mark.parametrize("route", _SEARCH_AND_RECORDS)
@pytest.mark.parametrize(
    "expr",
    [
        '{"op":"=","args":[{"property":"title"},"x"]}',
        '{"op":"like","args":[{"property":"title"},"x%"]}',
        '{"op":"in","args":[{"property":"title"},["a","b"]]}',
        '{"op":">=","args":[{"property":"updated"},{"timestamp":"2020-01-01T00:00:00Z"}]}',
        '{"op":"=","args":[{"property":"srid"},4326]}',
        '{"op":"isNull","args":[{"op":"=","args":[{"property":"srid"},1]}]}',
        json.dumps(
            {
                "op": "or",
                "args": [{"op": "isNull", "args": [{"property": "geometry"}]}]
                * MAX_GEOMETRY_TESTS,
            }
        ),
        '{"op":"=","args":[{"property":"updated"},{"timestamp":"2020-01-01 00:00:00"}]}',
        '{"op":"=","args":[{"property":"updated"},{"timestamp":"2020-01-01t00:00:00z"}]}',
        '{"op":"=","args":[{"property":"updated"},{"timestamp":"2020-01-01 00:00:00 +0000"}]}',
        '{"op":"t_during","args":[{"property":"updated"},{"interval":["2020-01-01t00:00z","P1D"]}]}',
        '{"op":"t_during","args":[{"property":"updated"},{"interval":["2020-01-01 00:00:00 Z","2021-01-01T00:00 +01"]}]}',
        '{"op":"=","args":[{"property":"updated"},{"timestamp":"2020-01-01T00:00:00.5+02:00"}]}',
    ],
)
async def test_a_literal_of_the_right_type_is_still_accepted(
    client: AsyncClient, route: str, expr: str
):
    resp = await client.get(
        _SEARCH_AND_RECORDS[route],
        params={"filter-lang": "cql2-json", "filter": expr},
    )

    assert resp.status_code == 200, resp.text


@pytest.mark.anyio
@pytest.mark.parametrize("route", _SEARCH_AND_RECORDS)
@pytest.mark.parametrize(
    ("lang", "expr"),
    [
        ("cql2-text", "CASEI(title) = CASEI('alpha')"),
        ("cql2-text", "CASEI(title) IN ('alpha','beta')"),
        ("cql2-text", "srid + 1 = 4327"),
        ("cql2-text", "updated BETWEEN created AND updated"),
        ("cql2-text", "srid = 4326.0"),
        ("cql2-text", "srid BETWEEN 4000.5 AND 5000.5"),
        (
            "cql2-json",
            '{"op":"=","args":[{"op":"casei","args":[{"property":"title"}]},{"op":"casei","args":["alpha"]}]}',
        ),
        ("cql2-json", '{"op":"=","args":[{"property":"srid"},4326.0]}'),
        ("cql2-text", "title LIKE CASEI('Al%')"),
        (
            "cql2-json",
            '{"op":"like","args":[{"property":"title"},{"op":"casei","args":["Al%"]}]}',
        ),
        (
            "cql2-json",
            '{"op":"t_during","args":[{"property":"updated"},'
            '{"interval":["2020-01-01T00:00:00Z","P1D"]}]}',
        ),
    ],
)
async def test_an_expression_beyond_a_bare_queryable_is_left_alone(
    client: AsyncClient, route: str, lang: str, expr: str
):
    resp = await client.get(
        _SEARCH_AND_RECORDS[route], params={"filter-lang": lang, "filter": expr}
    )

    assert resp.status_code == 200, resp.text
