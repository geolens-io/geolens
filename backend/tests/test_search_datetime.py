"""Tests for OGC datetime parsing and temporal overlap filtering on search."""

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from app.modules.catalog.datasets.domain.models import Dataset, Record, RecordKeyword
from app.modules.catalog.search.service import parse_ogc_datetime

from tests.factories import get_user_id


# ---------------------------------------------------------------------------
# Helpers (duplicated from test_search.py for isolation)
# ---------------------------------------------------------------------------


async def _create_search_dataset(
    session,
    *,
    created_by: uuid.UUID,
    name: str,
    keywords: list[str] | None = None,
    geometry_type: str = "MultiPolygon",
    srid: int = 4326,
    visibility: str = "public",
    data_vintage_start: date | None = None,
    data_vintage_end: date | None = None,
    description: str | None = None,
) -> Dataset:
    """Insert a Record + Dataset pair with optional temporal extent."""
    table_name = f"ds_{uuid.uuid4().hex[:12]}"
    record = Record(
        title=name,
        summary=description or f"Description for {name}",
        visibility=visibility,
        record_status="published",
        created_by=created_by,
        temporal_start=data_vintage_start,
        temporal_end=data_vintage_end,
    )
    session.add(record)
    await session.flush()

    for kw in keywords or []:
        session.add(
            RecordKeyword(record_id=record.id, keyword=kw, keyword_type="theme")
        )

    dataset = Dataset(
        record_id=record.id,
        table_name=table_name,
        srid=srid,
        geometry_type=geometry_type,
        feature_count=100,
        source_format="geojson",
        source_filename="test.geojson",
    )
    session.add(dataset)
    await session.flush()
    await session.commit()
    await session.refresh(dataset)
    return dataset


# ---------------------------------------------------------------------------
# Unit tests for parse_ogc_datetime
# ---------------------------------------------------------------------------


def test_parse_single_instant():
    result = parse_ogc_datetime("2024-01-15")
    assert result == (date(2024, 1, 15), date(2024, 1, 15))


def test_parse_bounded_interval():
    result = parse_ogc_datetime("2024-01-01/2024-12-31")
    assert result == (date(2024, 1, 1), date(2024, 12, 31))


def test_parse_open_start():
    result = parse_ogc_datetime("../2024-12-31")
    assert result == (None, date(2024, 12, 31))


def test_parse_open_end():
    result = parse_ogc_datetime("2024-01-01/..")
    assert result == (date(2024, 1, 1), None)


def test_parse_full_datetime():
    result = parse_ogc_datetime("2024-01-15T00:00:00Z")
    assert result == (date(2024, 1, 15), date(2024, 1, 15))


def test_parse_garbage_raises_http_400():
    """A malformed datetime raises HTTPException(400), not a generic ValueError/500."""
    with pytest.raises(HTTPException) as exc_info:
        parse_ogc_datetime("garbage")
    assert exc_info.value.status_code == 400


def test_parse_garbage_interval_raises_http_400():
    """A malformed datetime inside an interval also raises HTTPException(400)."""
    with pytest.raises(HTTPException) as exc_info:
        parse_ogc_datetime("garbage/2024-12-31")
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def datetime_datasets(test_db_session):
    """Create datasets with different temporal extents for datetime tests."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")

    # Dataset spanning 2020-2022
    ds_2020 = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Historical Survey 2020-2022",
        data_vintage_start=date(2020, 1, 1),
        data_vintage_end=date(2022, 12, 31),
        description="Historical dataset spanning 2020 to 2022",
    )

    # Dataset spanning 2023-2025
    ds_2023 = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Current Survey 2023-2025",
        data_vintage_start=date(2023, 1, 1),
        data_vintage_end=date(2025, 12, 31),
        description="Current dataset spanning 2023 to 2025",
    )

    # Dataset with no temporal extent
    ds_none = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Timeless Reference Data",
        description="Reference dataset without temporal bounds",
    )

    return {"ds_2020": ds_2020, "ds_2023": ds_2023, "ds_none": ds_none}


# ---------------------------------------------------------------------------
# Integration tests for datetime filter on search
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_datetime_overlap_filter(
    client: AsyncClient,
    admin_auth_header: dict,
    datetime_datasets: dict,
):
    """Datetime interval 2021-01-01/2021-12-31 returns 2020-2022 dataset, not 2023-2025."""
    resp = await client.get(
        "/search/datasets/",
        params={"datetime": "2021-01-01/2021-12-31", "limit": 100},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    data = resp.json()
    ids = [f["id"] for f in data["features"]]
    assert str(datetime_datasets["ds_2020"].id) in ids
    assert str(datetime_datasets["ds_2023"].id) not in ids


@pytest.mark.anyio
async def test_datetime_open_end(
    client: AsyncClient,
    admin_auth_header: dict,
    datetime_datasets: dict,
):
    """Datetime 2024-01-01/.. returns dataset 2023-2025."""
    resp = await client.get(
        "/search/datasets/",
        params={"datetime": "2024-01-01/..", "limit": 100},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    data = resp.json()
    ids = [f["id"] for f in data["features"]]
    assert str(datetime_datasets["ds_2023"].id) in ids


@pytest.mark.anyio
async def test_datetime_single_instant(
    client: AsyncClient,
    admin_auth_header: dict,
    datetime_datasets: dict,
):
    """Datetime 2024-06-15 (instant) returns 2023-2025 but not 2020-2022."""
    resp = await client.get(
        "/search/datasets/",
        params={"datetime": "2024-06-15", "limit": 100},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    data = resp.json()
    ids = [f["id"] for f in data["features"]]
    assert str(datetime_datasets["ds_2023"].id) in ids
    assert str(datetime_datasets["ds_2020"].id) not in ids


@pytest.mark.anyio
async def test_datetime_no_filter_returns_all(
    client: AsyncClient,
    admin_auth_header: dict,
    datetime_datasets: dict,
):
    """Search without datetime returns all datasets including temporal and non-temporal."""
    resp = await client.get(
        "/search/datasets/",
        params={"limit": 100},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    data = resp.json()
    ids = [f["id"] for f in data["features"]]
    assert str(datetime_datasets["ds_2020"].id) in ids
    assert str(datetime_datasets["ds_2023"].id) in ids
    assert str(datetime_datasets["ds_none"].id) in ids


# ---------------------------------------------------------------------------
# A null-temporal record (no temporal_start/temporal_end) matched
# ANY datetime filter unconditionally via the bare `.is_(None)` OR-arm in
# _apply_common_filters (service_filters.py) -- datetime=1900-01-01 matched a
# record actually created in 2026. dataset_to_ogc_record advertises
# datetime=created_at for these records, so compare that same fallback
# instant instead, mirroring the already-fixed STAC peer
# (stac/router.py _apply_datetime_filter).
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_datetime_1900_excludes_null_temporal_record_via_ogc_items(
    client: AsyncClient,
    admin_auth_header: dict,
    datetime_datasets: dict,
):
    """GET /collections/datasets/items?datetime=1900-01-01 must not match a
    null-temporal record created now."""
    resp = await client.get(
        "/collections/datasets/items",
        params={"datetime": "1900-01-01", "limit": 100},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["features"]]
    assert str(datetime_datasets["ds_none"].id) not in ids


@pytest.mark.anyio
async def test_datetime_1900_excludes_null_temporal_record_via_search(
    client: AsyncClient,
    admin_auth_header: dict,
    datetime_datasets: dict,
):
    """Same fix, same shared filter, via /search/datasets/ directly."""
    resp = await client.get(
        "/search/datasets/",
        params={"datetime": "1900-01-01", "limit": 100},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["features"]]
    assert str(datetime_datasets["ds_none"].id) not in ids


@pytest.mark.anyio
async def test_datetime_own_day_still_matches_null_temporal_record(
    client: AsyncClient,
    admin_auth_header: dict,
    datetime_datasets: dict,
    test_db_session,
):
    """Intent preserved: the record's own advertised fallback instant
    (created_at) still matches -- the fix narrows the match, it does not
    remove the fallback."""
    record = await test_db_session.get(Record, datetime_datasets["ds_none"].record_id)
    own_day = record.created_at.date().isoformat()
    resp = await client.get(
        "/collections/datasets/items",
        params={"datetime": own_day, "limit": 100},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["features"]]
    assert str(datetime_datasets["ds_none"].id) in ids


# ---------------------------------------------------------------------------
# Malformed datetime -> 400 (not 500) on every datetime chokepoint
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_collection_items_garbage_datetime_returns_400(
    client: AsyncClient,
    admin_auth_header: dict,
):
    """GET /collections/datasets/items?datetime=garbage returns 400 (was 500)."""
    resp = await client.get(
        "/collections/datasets/items",
        params={"datetime": "garbage"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 400


@pytest.mark.anyio
async def test_search_datasets_garbage_datetime_returns_400(
    client: AsyncClient,
    admin_auth_header: dict,
):
    """GET /search/datasets/?datetime=garbage returns 400 (was 500)."""
    resp = await client.get(
        "/search/datasets/",
        params={"datetime": "garbage"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 400


@pytest.mark.anyio
async def test_facets_garbage_datetime_returns_400(
    client: AsyncClient,
    admin_auth_header: dict,
):
    """GET /search/facets/?datetime=garbage returns 400 (was 500)."""
    resp = await client.get(
        "/search/facets/",
        params={"datetime": "garbage"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 400


def test_parse_applies_the_offset_to_the_day():
    assert parse_ogc_datetime("2026-06-10T23:00:00-05:00") == (
        date(2026, 6, 11),
        date(2026, 6, 11),
    )


def test_parse_keeps_the_day_when_the_offset_leaves_the_calendar():
    day = date(9999, 12, 31)
    assert parse_ogc_datetime("9999-12-31T23:59:59-05:00") == (day, day)


@pytest.mark.anyio
async def test_records_datetime_compares_created_at_as_an_instant(
    client: AsyncClient, test_db_session
):
    """23:00-05:00 on 10 June is 04:00 UTC on 11 June."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_search_dataset(
        test_db_session, created_by=admin_id, name="Records instant"
    )
    record = await test_db_session.get(Record, ds.record_id)

    async def listed(created: datetime, value: str) -> bool:
        record.created_at = created
        await test_db_session.commit()
        resp = await client.get(
            "/collections/datasets/items", params={"datetime": value, "ids": str(ds.id)}
        )
        assert resp.status_code == 200, resp.text
        return str(ds.id) in {f["id"] for f in resp.json()["features"]}

    # Distinct values, since anonymous responses are cached per request.
    assert not await listed(
        datetime(2026, 6, 11, 2, tzinfo=timezone.utc), "2026-06-10T23:00:00-05:00/.."
    )
    assert await listed(
        datetime(2026, 6, 11, 5, tzinfo=timezone.utc),
        "2026-06-10T23:00:00-05:00/2099-01-01",
    )
    assert await listed(datetime(2026, 6, 11, 2, tzinfo=timezone.utc), "2026-06-11")
    assert not await listed(datetime(2026, 6, 11, 2, tzinfo=timezone.utc), "2026-06-10")


@pytest.mark.parametrize("value", ["2026-06-10T25:00:00Z", "2026-06-10T10:00:00"])
def test_parse_refuses_a_time_that_is_not_rfc3339(value: str):
    with pytest.raises(HTTPException) as exc:
        parse_ogc_datetime(value)
    assert exc.value.status_code == 400


def test_a_leap_second_stays_on_its_day():
    from app.modules.catalog.search.temporal_bounds import parse_ogc_timestamps

    low, high = parse_ogc_timestamps("2026-06-30T23:59:60Z")
    assert low.date() == date(2026, 6, 30)
    assert high.date() == date(2026, 7, 1) and high.hour == 0


def test_an_interval_may_end_on_the_day_of_its_start_instant():
    from app.standards.ogc.utils import validate_rfc3339_datetime

    value = "2026-06-11T05:00:00Z/2026-06-11"
    assert validate_rfc3339_datetime(value, allow_date=True) == value


def test_timestamps_read_the_stripped_value():
    from app.modules.catalog.search.temporal_bounds import parse_ogc_timestamps

    low, high = parse_ogc_timestamps("2026-06-11T04:00:00Z ")
    assert high - low == timedelta(microseconds=1)
    assert parse_ogc_timestamps("2026-06-11/.. ")[1] is None


def test_a_lower_bound_between_two_microseconds_starts_at_the_next():
    from app.modules.catalog.search.temporal_bounds import parse_ogc_timestamps

    low, _ = parse_ogc_timestamps("2026-06-11T04:00:00.123456789Z/..")
    assert low == datetime(2026, 6, 11, 4, 0, 0, 123457, tzinfo=timezone.utc)
    low, high = parse_ogc_timestamps("2026-06-11T04:00:00.123456000Z")
    assert (high - low) == timedelta(microseconds=1)


def test_a_date_end_follows_a_leap_second_but_not_the_next_midnight():
    from app.standards.ogc.utils import validate_rfc3339_datetime

    leap = "2016-12-31T23:59:60Z/2016-12-31"
    assert validate_rfc3339_datetime(leap, allow_date=True) == leap
    with pytest.raises(HTTPException):
        validate_rfc3339_datetime("2017-01-01T00:00:00Z/2016-12-31", allow_date=True)
