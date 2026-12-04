"""A year-0000 datetime is validated as a whole and reads as before every stored date."""

import uuid
from datetime import date

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.search.service import parse_ogc_datetime
from app.standards.ogc.utils import validate_rfc3339_datetime
from tests.factories import get_user_id
from tests.test_ogc_features import _cleanup_table, _create_test_table_and_dataset

pytestmark = pytest.mark.anyio

VALID_INSTANT = "0000-02-29T00:00:00Z"
OPEN_START = "../2021-01-01T00:00:00Z"
START_IN_ZERO = "0000-01-01T00:00:00Z/2021-01-01T00:00:00Z"
ENDS_IN_ZERO = [
    "../0000-06-01T00:00:00Z",
    "0000-01-01T00:00:00Z/0000-06-01T00:00:00Z",
]
INVALID = ["0000-02-30T00:00:00Z", "0000-13-01T00:00:00Z"]
REVERSED = "0000-03-01T00:00:00Z/0000-02-01T00:00:00Z"
# 0001-01-01T00:00+05:00 is 0000-12-31T19:00Z, before the end.
CROSSES_YEAR_ONE_IN_ORDER = "0001-01-01T00:00:00+05:00/0000-12-31T23:00:00Z"
# 0000-12-31T23:00-05:00 is 0001-01-01T04:00Z, after the end.
CROSSES_YEAR_ONE_REVERSED = "0000-12-31T23:00:00-05:00/0001-01-01T00:00:00Z"
MALFORMED_YEAR_ZERO = [
    "0000-01-01T25:00:00Z",
    "0000-01-01T00:60:00Z",
    "0000-01-01T00:00:00+24:00",
    "0000-01-01T00:00:00",
    "0000-01-01Tnoon",
    "0000-01-01x",
    "0000-01-01T25:00:00Z/2021-01-01T00:00:00Z",
    "0000-01-01/2020-01-01/2021-01-01",
    "0000-01-01/2021-13-01",
]
SURFACES = ["records", "stac_get", "stac_post"]


def _year_zero_reach(surface: str) -> set[str]:
    # A STAC item with an end-only record shows that end, not an open start, so
    # nothing in STAC lies at or before year 0000.
    return {"open_start"} if surface == "records" else set()


async def _raster(
    session: AsyncSession,
    created_by: uuid.UUID,
    name: str,
    temporal_start: date | None,
    temporal_end: date | None,
) -> Dataset:
    record = Record(
        title=name,
        summary=f"Year-zero datetime test: {name}",
        visibility="public",
        record_status="published",
        record_type="raster_dataset",
        created_by=created_by,
        temporal_start=temporal_start,
        temporal_end=temporal_end,
    )
    session.add(record)
    await session.flush()
    dataset = Dataset(
        record_id=record.id,
        table_name=f"ds_{uuid.uuid4().hex[:12]}",
        srid=4326,
        source_format="geotiff",
        source_filename="test.tif",
    )
    session.add(dataset)
    await session.commit()
    await session.refresh(dataset)
    return dataset


@pytest.fixture
async def rasters(test_db_session) -> dict[str, Dataset]:
    admin_id = await get_user_id(test_db_session, "admin")
    return {
        "closed": await _raster(
            test_db_session, admin_id, "Closed", date(2020, 1, 1), date(2022, 12, 31)
        ),
        "open_end": await _raster(
            test_db_session, admin_id, "Open end", date(2020, 1, 1), None
        ),
        "open_start": await _raster(
            test_db_session, admin_id, "Open start", None, date(2020, 6, 1)
        ),
        "undated": await _raster(test_db_session, admin_id, "Undated", None, None),
    }


@pytest.fixture
async def points(test_db_session):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _create_test_table_and_dataset(
        test_db_session, created_by=admin_id, with_features=3
    )
    yield dataset
    await _cleanup_table(test_db_session, dataset.table_name)


async def _request(client: AsyncClient, surface: str, value: str, rasters):
    ids = [str(ds.id) for ds in rasters.values()]
    if surface == "records":
        return await client.get(
            "/collections/datasets/items", params={"datetime": value, "limit": 100}
        )
    if surface == "stac_get":
        return await client.get(
            "/stac/search", params={"datetime": value, "ids": ",".join(ids)}
        )
    return await client.post("/stac/search", json={"datetime": value, "ids": ids})


async def _matches(client: AsyncClient, surface: str, value: str, rasters) -> set:
    resp = await _request(client, surface, value, rasters)
    assert resp.status_code == 200, (surface, value, resp.text)
    returned = {f["id"] for f in resp.json()["features"]}
    return {
        name
        for name, ds in rasters.items()
        if returned & {str(ds.id), str(ds.record_id)}
    }


@pytest.mark.parametrize("surface", SURFACES)
async def test_year_zero_instant_and_end_reach_only_what_lies_before_every_stored_date(
    client, rasters, surface
):
    reach = _year_zero_reach(surface)
    assert await _matches(client, surface, VALID_INSTANT, rasters) == reach
    for value in ENDS_IN_ZERO:
        assert await _matches(client, surface, value, rasters) == reach


async def test_records_year_zero_bare_date_reaches_only_open_start_records(
    client, rasters
):
    assert await _matches(client, "records", "0000-02-29", rasters) == {"open_start"}


async def test_year_zero_bare_date_error_quotes_the_value_sent(client):
    resp = await client.get(
        "/collections/datasets/items", params={"datetime": "0000-02-30"}
    )
    assert resp.status_code == 400
    assert "'0000-02-30'" in resp.text
    assert "T00:00:00Z" not in resp.text


@pytest.mark.parametrize("surface", SURFACES)
async def test_year_zero_start_is_an_open_start(client, rasters, surface):
    open_start = await _matches(client, surface, OPEN_START, rasters)
    assert open_start == {"closed", "open_end", "open_start"}
    assert await _matches(client, surface, START_IN_ZERO, rasters) == open_start


@pytest.mark.parametrize("surface", SURFACES)
async def test_interval_in_order_across_year_one_is_accepted(client, rasters, surface):
    assert await _matches(
        client, surface, CROSSES_YEAR_ONE_IN_ORDER, rasters
    ) == _year_zero_reach(surface)


async def test_features_items_accepts_year_zero(client, points):
    for value in (
        VALID_INSTANT,
        START_IN_ZERO,
        *ENDS_IN_ZERO,
        "0000-02-29",
        CROSSES_YEAR_ONE_IN_ORDER,
    ):
        resp = await client.get(
            f"/collections/{points.id}/items", params={"datetime": value}
        )
        assert resp.status_code == 200, (value, resp.text)


async def _assert_400_everywhere(client, points, rasters, value: str) -> None:
    resp = await client.get(
        f"/collections/{points.id}/items", params={"datetime": value}
    )
    assert resp.status_code == 400, ("features", value, resp.text)
    for surface in SURFACES:
        resp = await _request(client, surface, value, rasters)
        assert resp.status_code == 400, (surface, value, resp.text)


@pytest.mark.parametrize(
    "value",
    [*INVALID, REVERSED, CROSSES_YEAR_ONE_REVERSED, *MALFORMED_YEAR_ZERO],
)
async def test_invalid_year_zero_values_are_400_on_every_route(
    client, points, rasters, value
):
    await _assert_400_everywhere(client, points, rasters, value)


async def test_bare_open_marker_is_400_on_every_route(client, points, rasters):
    await _assert_400_everywhere(client, points, rasters, "..")
    resp = await client.get("/search/datasets/", params={"datetime": ".."})
    assert resp.status_code == 400, resp.text


def test_parse_translates_year_zero_bounds():
    from app.modules.catalog.search.service import YEAR_ZERO

    assert parse_ogc_datetime(START_IN_ZERO) == (None, date(2021, 1, 1))
    assert parse_ogc_datetime(VALID_INSTANT) == (None, YEAR_ZERO)
    assert parse_ogc_datetime("0000-02-29") == (None, YEAR_ZERO)
    assert parse_ogc_datetime("../0000-06-01T00:00:00Z") == (None, YEAR_ZERO)
    assert parse_ogc_datetime(CROSSES_YEAR_ONE_IN_ORDER) == (
        date(1, 1, 1),
        YEAR_ZERO,
    )


@pytest.mark.parametrize(
    "value", ["..", "garbage", "0000", "00000-01-01", *MALFORMED_YEAR_ZERO]
)
def test_parse_refuses_malformed_values(value):
    with pytest.raises(HTTPException) as exc:
        parse_ogc_datetime(value)
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "value",
    [
        "2020-01-01T00:00:00Z/2020-01-01T00:00:00Z",
        "2020-01-01T05:00:00+05:00/2020-01-01T00:00:00Z",
        "2020-06-30T23:59:59.5Z/2020-06-30T23:59:60Z",
        CROSSES_YEAR_ONE_IN_ORDER,
        "0000-12-31T23:59:60Z/0001-01-01T00:00:00Z",
    ],
)
def test_validator_accepts_ordered_intervals(value):
    assert validate_rfc3339_datetime(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "2020-01-01T00:00:01Z/2020-01-01T00:00:00Z",
        "2020-01-01T06:00:00+05:00/2020-01-01T00:00:00+01:00",
        "2020-06-30T23:59:60.5Z/2020-06-30T23:59:60.1Z",
        CROSSES_YEAR_ONE_REVERSED,
        "0001-01-01T00:00:00Z/0000-12-31T23:59:60Z",
    ],
)
def test_validator_refuses_reversed_intervals(value):
    with pytest.raises(HTTPException) as exc:
        validate_rfc3339_datetime(value)
    assert exc.value.status_code == 400
