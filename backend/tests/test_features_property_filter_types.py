"""Property filters on non-text columns must work, and must not 503.

`get_features` must not bind every property-filter value as the raw
query-string string: SQLAlchemy would type the bind VARCHAR and PostgreSQL has
no `bigint = character varying` operator, so every non-text property filter
would fail with 42883, and the OGC items handler would classify that as
`503 Dataset table is temporarily unavailable` because its caller-fault branch
is gated on a CQL2 `filter=` being present. Clients would retry forever against
what is a query-shape bug, and the Part 3 queryables document advertises those
columns as integer/number/boolean/date, so a conformant client is led
straight into it.

Requires the Docker test database.
"""

import uuid
from datetime import date, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.modules.catalog.datasets.domain.models import Dataset, Record

from tests.factories import get_user_id

pytestmark = pytest.mark.anyio


async def _create_typed_dataset(session, *, created_by: uuid.UUID) -> Dataset:
    """A table with one column per advertised queryable family, plus a uuid.

    ``ref`` (uuid) is deliberately outside the mapped set: it exercises the
    fallback, where the raw string bind still reaches the database and the
    router has to classify the resulting sqlstate.
    """
    table_name = f"test_pf_{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            f"CREATE TABLE data.{table_name} ("
            "gid SERIAL PRIMARY KEY, "
            "geom geometry(Point, 4326), "
            "geom_4326 geometry(Point, 4326), "
            "era TEXT, "
            "construction_year INTEGER, "
            "height_roof DOUBLE PRECISION, "
            "ratio REAL, "
            "price NUMERIC(12, 2), "
            "landmark BOOLEAN, "
            "surveyed DATE, "
            "built TIMESTAMP, "
            "ref UUID)"
        )
    )
    await session.execute(text(f"GRANT SELECT ON data.{table_name} TO geolens_reader"))

    rows = [
        ("Art Deco", 1931, 100.0, 0.5, 19.99, True, "1931-05-01", 40.70),
        ("Art Deco", 1931, 100.0, 0.5, 19.99, True, "1931-05-01", 40.71),
        ("Brutalist", 1968, 42.5, 0.1, 20.00, False, "1968-02-02", 40.72),
    ]
    for era, year, height, ratio, price, landmark, surveyed, lat in rows:
        await session.execute(
            text(
                f"INSERT INTO data.{table_name} "
                "(geom, geom_4326, era, construction_year, height_roof, ratio, "
                "price, landmark, surveyed, built, ref) VALUES ("
                "ST_SetSRID(ST_MakePoint(-74.0, :lat), 4326), "
                "ST_SetSRID(ST_MakePoint(-74.0, :lat), 4326), "
                ":era, :year, :height, :ratio, :price, :landmark, :surveyed, "
                ":built, gen_random_uuid())"
            ).bindparams(
                lat=lat,
                era=era,
                year=year,
                height=height,
                ratio=ratio,
                price=price,
                landmark=landmark,
                surveyed=date.fromisoformat(surveyed),
                built=datetime.fromisoformat(f"{surveyed}T09:30:00"),
            )
        )

    record = Record(
        title=f"Property filter types {table_name}",
        summary="Typed property filters",
        theme_category=["test"],
        visibility="public",
        record_status="published",
        created_by=created_by,
    )
    session.add(record)
    await session.flush()
    dataset = Dataset(
        record_id=record.id,
        table_name=table_name,
        srid=4326,
        geometry_type="POINT",
        feature_count=len(rows),
        column_info=[
            {"name": "era", "type": "text"},
            {"name": "construction_year", "type": "integer"},
            {"name": "height_roof", "type": "double precision"},
            {"name": "ratio", "type": "real"},
            {"name": "price", "type": "numeric"},
            {"name": "landmark", "type": "boolean"},
            {"name": "surveyed", "type": "date"},
            {"name": "built", "type": "timestamp without time zone"},
            {"name": "ref", "type": "uuid"},
        ],
        source_format="created",
    )
    session.add(dataset)
    await session.commit()
    await session.refresh(dataset)
    return dataset


@pytest.fixture
async def typed_dataset(client: AsyncClient, test_db_session):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _create_typed_dataset(test_db_session, created_by=admin_id)
    yield dataset
    await test_db_session.execute(
        text(f"DROP TABLE IF EXISTS data.{dataset.table_name}")
    )
    await test_db_session.commit()


def _items_url(dataset: Dataset) -> str:
    return f"/collections/{dataset.id}/items"


@pytest.mark.parametrize(
    ("param", "value", "expected"),
    [
        ("era", "Art Deco", 2),
        ("construction_year", "1931", 2),
        ("height_roof", "100", 2),
        ("ratio", "0.5", 2),
        # 0.1 has no exact float4 form: the bind must compare as real, not
        # float8, or the stored value never matches.
        ("ratio", "0.1", 1),
        ("price", "19.99", 2),
        ("landmark", "true", 2),
        ("surveyed", "1968-02-02", 1),
        ("built", "1968-02-02T09:30:00", 1),
    ],
)
async def test_ogc_property_filter_matches_on_every_queryable_type(
    client: AsyncClient, typed_dataset: Dataset, param, value, expected
):
    """Each type the queryables document advertises is actually filterable."""
    resp = await client.get(_items_url(typed_dataset), params={param: value})

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["numberMatched"] == expected
    assert data["numberReturned"] == expected


async def test_ogc_property_filter_rejects_an_unparseable_value(
    client: AsyncClient, typed_dataset: Dataset
):
    """A value that is not an integer is the caller's 400, naming the property."""
    resp = await client.get(
        _items_url(typed_dataset), params={"construction_year": "not-a-year"}
    )

    assert resp.status_code == 400
    assert "construction_year" in resp.json()["detail"]


async def test_ogc_property_filter_on_unmapped_type_is_a_400_not_a_503(
    client: AsyncClient, typed_dataset: Dataset
):
    """A uuid column keeps the raw bind; the type-shaped failure is not an outage."""
    resp = await client.get(_items_url(typed_dataset), params={"ref": "1931"})

    assert resp.status_code == 400
    assert "Property filter" in resp.json()["detail"]


async def test_native_features_property_filter_matches_an_integer(
    client: AsyncClient, typed_dataset: Dataset, admin_auth_header
):
    """The native /datasets/{id}/features/ path binds the same way."""
    resp = await client.get(
        f"/datasets/{typed_dataset.id}/features/",
        params={"construction_year": "1931"},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["numberMatched"] == 2


async def test_native_features_property_filter_matches_a_real_value(
    client: AsyncClient, typed_dataset: Dataset, admin_auth_header
):
    """A real value with no exact binary form still matches on the native path."""
    resp = await client.get(
        f"/datasets/{typed_dataset.id}/features/",
        params={"ratio": "0.1"},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["numberMatched"] == 1


async def test_native_features_property_filter_rejects_an_unparseable_value(
    client: AsyncClient, typed_dataset: Dataset, admin_auth_header
):
    resp = await client.get(
        f"/datasets/{typed_dataset.id}/features/",
        params={"construction_year": "not-a-year"},
        headers=admin_auth_header,
    )

    assert resp.status_code == 400
    assert "construction_year" in resp.json()["detail"]


async def test_cql2_filter_fault_message_is_unchanged(
    client: AsyncClient, typed_dataset: Dataset
):
    """Widening the caller-fault gate must not re-label the CQL2 message."""
    resp = await client.get(
        _items_url(typed_dataset),
        params={"filter": "ref = 'not-a-uuid'"},
    )

    assert resp.status_code == 400
    assert "CQL2 filter" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# A value the driver cannot encode for the bound type.
# ---------------------------------------------------------------------------

OUT_OF_RANGE = [
    ("ratio", "1e100", "3.40282e+38"),
    ("construction_year", "2147483648", "2147483647"),
]
OUT_OF_RANGE_IDS = ["real-overflows-float4", "integer-overflows-int4"]


@pytest.mark.parametrize(
    ("param", "value", "expected_in_detail"), OUT_OF_RANGE, ids=OUT_OF_RANGE_IDS
)
async def test_ogc_out_of_range_property_value_is_a_400(
    client: AsyncClient, typed_dataset: Dataset, param, value, expected_in_detail
):
    """Out of range for the COLUMN, not merely for Python."""
    resp = await client.get(_items_url(typed_dataset), params={param: value})

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert param in detail
    assert expected_in_detail in detail


@pytest.mark.parametrize(
    ("param", "value", "expected_in_detail"), OUT_OF_RANGE, ids=OUT_OF_RANGE_IDS
)
async def test_native_out_of_range_property_value_is_a_400(
    client: AsyncClient,
    typed_dataset: Dataset,
    admin_auth_header,
    param,
    value,
    expected_in_detail,
):
    resp = await client.get(
        f"/datasets/{typed_dataset.id}/features/",
        params={param: value},
        headers=admin_auth_header,
    )

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert param in detail
    assert expected_in_detail in detail


@pytest.mark.parametrize(
    ("param", "value"),
    [("ratio", "0.5"), ("construction_year", "1931"), ("price", "19.99")],
)
async def test_in_range_values_still_match(
    client: AsyncClient, typed_dataset: Dataset, param, value
):
    """The vacuity guard: the range checks must not reject ordinary values."""
    resp = await client.get(_items_url(typed_dataset), params={param: value})

    assert resp.status_code == 200, resp.text
    assert resp.json()["numberMatched"] == 2


# ---------------------------------------------------------------------------
# The rest of the enumeration: every typed bind built from a caller value.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("param", ["offset", "after_gid"])
async def test_ogc_pagination_integer_outside_int8_is_a_400(
    client: AsyncClient, typed_dataset: Dataset, param
):
    """asyncpg cannot encode it, and used to raise past both routers as a 500.

    FastAPI's `int` has no upper bound, so these arrive as ordinary Python
    integers and fail inside the driver's encode path with a bare
    sqlalchemy.exc.DBAPIError carrying SQLSTATE 22000 -- not a DataError, which
    is why catching that alone did not help.
    """
    resp = await client.get(
        _items_url(typed_dataset), params={param: "100000000000000000000000"}
    )

    assert resp.status_code == 400, resp.text
    assert param in resp.json()["detail"]


async def test_native_offset_outside_int8_is_a_400(
    client: AsyncClient, typed_dataset: Dataset, admin_auth_header
):
    resp = await client.get(
        f"/datasets/{typed_dataset.id}/features/",
        params={"offset": "100000000000000000000000"},
        headers=admin_auth_header,
    )

    assert resp.status_code == 400, resp.text
    assert "offset" in resp.json()["detail"]


async def test_a_large_but_encodable_offset_still_answers(
    client: AsyncClient, typed_dataset: Dataset, admin_auth_header
):
    """The vacuity guard: the bound is int8, not something smaller."""
    resp = await client.get(
        f"/datasets/{typed_dataset.id}/features/",
        params={"offset": str(2**63 - 1)},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["numberReturned"] == 0


@pytest.mark.parametrize(
    ("expression", "expected_in_detail"),
    [
        ("construction_year = 2147483648", "2147483647"),
        ("ratio = 1e100", "3.40282e+38"),
    ],
    ids=["integer-overflows-int4", "real-overflows-float4"],
)
async def test_cql2_out_of_range_literal_is_a_400(
    client: AsyncClient, typed_dataset: Dataset, expression, expected_in_detail
):
    """The CQL2 comparison path reads the same range table."""
    resp = await client.get(_items_url(typed_dataset), params={"filter": expression})

    assert resp.status_code == 400, resp.text
    assert expected_in_detail in resp.json()["detail"]


async def test_cql2_in_range_literal_still_matches(
    client: AsyncClient, typed_dataset: Dataset
):
    resp = await client.get(
        _items_url(typed_dataset), params={"filter": "construction_year = 1931"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["numberMatched"] == 2


async def test_a_bbox_of_finite_but_huge_floats_is_not_a_500(
    client: AsyncClient, typed_dataset: Dataset
):
    """bbox binds float8, which has no narrowing step to overflow.

    Included because it is part of the same enumeration: the bbox floats are
    caller values that reach the driver, and parse_bbox already refuses the
    non-finite ones, so there is nothing further to bound here.
    """
    resp = await client.get(
        _items_url(typed_dataset), params={"bbox": "-1e30,-89,1e30,89"}
    )

    assert resp.status_code == 200, resp.text


_PAST_INT8 = "100000000000000000000000"


@pytest.mark.parametrize("big", ["3000000000", _PAST_INT8])
async def test_ogc_single_feature_id_beyond_int4_is_a_404(
    client: AsyncClient, typed_dataset: Dataset, big
):
    """The gid bind is int8, so an id past int4 reaches the table and misses."""
    resp = await client.get(f"{_items_url(typed_dataset)}/{big}")

    assert resp.status_code == 404, resp.text


async def test_ogc_items_list_a_numeric_gid_beyond_int8(
    client: AsyncClient, test_db_session, admin_auth_header
):
    """The listed ids come from the table, so they bind as the column's type."""
    admin_id = await get_user_id(test_db_session, "admin")
    table_name = f"test_numgid_{uuid.uuid4().hex[:8]}"
    big = 10**23
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table_name} ("
            "gid NUMERIC PRIMARY KEY, geom_4326 geometry(Point, 4326))"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{table_name} (gid, geom_4326) "
            f"VALUES ({big}, ST_SetSRID(ST_MakePoint(1, 2), 4326))"
        )
    )
    await test_db_session.execute(
        text(f"GRANT SELECT ON data.{table_name} TO geolens_reader")
    )
    record = Record(
        title=f"Numeric gid {table_name}",
        summary="Numeric gid",
        theme_category=["test"],
        visibility="public",
        record_status="published",
        created_by=admin_id,
    )
    test_db_session.add(record)
    await test_db_session.flush()
    dataset = Dataset(
        record_id=record.id,
        table_name=table_name,
        srid=4326,
        geometry_type="POINT",
        feature_count=1,
        column_info=[],
        source_format="created",
    )
    test_db_session.add(dataset)
    await test_db_session.commit()
    await test_db_session.refresh(dataset)
    try:
        resp = await client.get(_items_url(dataset), headers=admin_auth_header)
    finally:
        await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table_name}"))
        await test_db_session.commit()

    assert resp.status_code == 200, resp.text
    assert resp.json()["numberReturned"] == 1
