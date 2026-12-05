"""STAC datetime filter — null-temporal records use the created_at fallback.

Records with no temporal_start/temporal_end advertise
``properties.datetime = created_at`` (see test_stac_record_output.py), so the
search filter must compare that same fallback instant — NOT admit every
null-temporal record unconditionally (pre-fix, ``datetime=1900-01-01/...``
matched a record created in 2026).
"""

import uuid
from datetime import date, datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain.models import Dataset, Record

from tests.factories import get_user_id


async def _create_null_temporal_raster(
    session: AsyncSession, *, created_by: uuid.UUID, name: str
) -> Dataset:
    """Public+published raster Record with NO temporal bounds (created_at = now)."""
    record = Record(
        title=name,
        summary=f"Null-temporal STAC datetime test: {name}",
        visibility="public",
        record_status="published",
        record_type="raster_dataset",
        created_by=created_by,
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


async def _create_open_ended_raster(
    session: AsyncSession, *, created_by: uuid.UUID, name: str, temporal_start: date
) -> Dataset:
    """Public+published raster Record with temporal_start SET and
    temporal_end NULL -- an open-ended/ongoing temporal extent."""
    record = Record(
        title=name,
        summary=f"Open-ended STAC datetime test: {name}",
        visibility="public",
        record_status="published",
        record_type="raster_dataset",
        created_by=created_by,
        temporal_start=temporal_start,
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


async def _search_ids(
    client: AsyncClient, datetime_str: str, ids: str | None = None
) -> set[str]:
    # Scope the search to a specific item id when given. Under
    # `pytest -n`, sibling tests on the same per-worker DB seed records with
    # today's created_at that crowd the bounded result window and push the
    # target out — filtering to the record under test keeps the datetime
    # assertion hermetic while still exercising the created_at fallback filter.
    params = {"datetime": datetime_str}
    if ids is not None:
        params["ids"] = ids
    resp = await client.get("/stac/search", params=params)
    assert resp.status_code == 200, resp.text
    return {f["id"] for f in resp.json()["features"]}


@pytest.mark.anyio
async def test_past_interval_excludes_null_temporal_record(
    client: AsyncClient, test_db_session: AsyncSession
):
    """A 1900 interval must not match a record created now (created_at fallback)."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_null_temporal_raster(
        test_db_session, created_by=admin_id, name="Null Temporal Past"
    )
    ids = await _search_ids(
        client, "1900-01-01T00:00:00Z/1900-12-31T23:59:59Z", ids=str(ds.id)
    )
    assert str(ds.id) not in ids


@pytest.mark.anyio
async def test_interval_spanning_created_at_includes_null_temporal_record(
    client: AsyncClient, test_db_session: AsyncSession
):
    """Intent preserved: an interval containing created_at still matches."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_null_temporal_raster(
        test_db_session, created_by=admin_id, name="Null Temporal Spanning"
    )
    ids = await _search_ids(
        client, "2000-01-01T00:00:00Z/2100-01-01T00:00:00Z", ids=str(ds.id)
    )
    assert str(ds.id) in ids


@pytest.mark.anyio
async def test_past_instant_excludes_null_temporal_record(
    client: AsyncClient, test_db_session: AsyncSession
):
    """A single past instant must not match a null-temporal record created now."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_null_temporal_raster(
        test_db_session, created_by=admin_id, name="Null Temporal Instant"
    )
    ids = await _search_ids(client, "1900-06-01T00:00:00Z", ids=str(ds.id))
    assert str(ds.id) not in ids


@pytest.mark.anyio
async def test_advertised_fallback_instant_matches_null_temporal_record(
    client: AsyncClient, test_db_session: AsyncSession
):
    """Searching by the record's OWN advertised datetime (created_at) matches."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_null_temporal_raster(
        test_db_session, created_by=admin_id, name="Null Temporal Own Day"
    )
    record = await test_db_session.get(Record, ds.record_id)
    created = record.created_at.astimezone(timezone.utc)
    own_instant = created.isoformat().replace("+00:00", "Z")
    assert str(ds.id) in await _search_ids(client, own_instant, ids=str(ds.id))


@pytest.mark.anyio
async def test_datetime_filter_uses_the_instant_and_its_utc_offset(
    client: AsyncClient, test_db_session: AsyncSession
):
    """created_at is compared as an instant: 23:00-05:00 on 10 June is 04:00 UTC
    on 11 June."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_null_temporal_raster(
        test_db_session, created_by=admin_id, name="Null Temporal Offset"
    )
    record = await test_db_session.get(Record, ds.record_id)

    async def matches(created: datetime, value: str) -> bool:
        record.created_at = created
        await test_db_session.commit()
        return str(ds.id) in await _search_ids(client, value, ids=str(ds.id))

    start = "2026-06-10T23:00:00-05:00/.."
    assert not await matches(datetime(2026, 6, 11, 2, tzinfo=timezone.utc), start)
    assert await matches(datetime(2026, 6, 11, 5, tzinfo=timezone.utc), start)

    instant = "2026-06-10T23:00:00-05:00"
    assert await matches(datetime(2026, 6, 11, 4, tzinfo=timezone.utc), instant)
    assert not await matches(
        datetime(2026, 6, 11, 4, 0, 1, tzinfo=timezone.utc), instant
    )


# ---------------------------------------------------------------------------
# STAC has no open interval: start_datetime and end_datetime come together, so
# a record with one bound is an item at that instant and a search matches it
# on that day only. OGC Records still reads a start-only record as ongoing.
# ---------------------------------------------------------------------------


async def _set_temporal(
    session: AsyncSession, ds: Dataset, *, start: date | None, end: date | None
) -> None:
    ds.record.temporal_start = start
    ds.record.temporal_end = end
    await session.commit()


@pytest.mark.anyio
async def test_start_only_record_matches_its_start_day_not_later(
    client: AsyncClient, test_db_session: AsyncSession
):
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="Start Only Instant",
        temporal_start=date(2015, 6, 1),
    )
    one = str(ds.id)
    assert one in await _search_ids(client, "2015-06-01T12:00:00Z", ids=one)
    assert one in await _search_ids(
        client, "2015-05-31T00:00:00Z/2015-06-01T00:00:00Z", ids=one
    )
    assert one in await _search_ids(client, "2015-06-01T00:00:00Z/..", ids=one)
    assert one not in await _search_ids(client, "2021-06-15T00:00:00Z", ids=one)
    assert one not in await _search_ids(
        client, "2021-06-15T00:00:00Z/2021-06-16T00:00:00Z", ids=one
    )
    assert one not in await _search_ids(client, "2021-06-15T00:00:00Z/..", ids=one)


@pytest.mark.anyio
async def test_end_only_record_is_an_item_at_its_end_day(
    client: AsyncClient, test_db_session: AsyncSession
):
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="End Only Instant",
        temporal_start=date(2015, 6, 1),
    )
    await _set_temporal(test_db_session, ds, start=None, end=date(2018, 3, 4))
    one = str(ds.id)

    resp = await client.get("/stac/search", params={"ids": one})
    assert resp.status_code == 200, resp.text
    props = resp.json()["features"][0]["properties"]
    assert props["datetime"] == "2018-03-04T00:00:00Z"
    assert "start_datetime" not in props

    assert one in await _search_ids(client, "2018-03-04T09:00:00Z", ids=one)
    assert one in await _search_ids(
        client, "2018-03-04T00:00:00Z/2018-03-05T00:00:00Z", ids=one
    )
    assert one not in await _search_ids(client, "2018-03-01T00:00:00Z", ids=one)
    assert one not in await _search_ids(
        client, "2018-01-01T00:00:00Z/2018-03-03T00:00:00Z", ids=one
    )
    assert one not in await _search_ids(client, "../2018-03-03T00:00:00Z", ids=one)


@pytest.mark.anyio
async def test_both_bounds_record_still_spans_its_range(
    client: AsyncClient, test_db_session: AsyncSession
):
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="Both Bounds",
        temporal_start=date(2015, 6, 1),
    )
    await _set_temporal(
        test_db_session, ds, start=date(2015, 6, 1), end=date(2015, 9, 1)
    )
    one = str(ds.id)
    assert one in await _search_ids(client, "2015-07-15T00:00:00Z", ids=one)
    assert one not in await _search_ids(client, "2015-10-01T00:00:00Z", ids=one)


@pytest.mark.anyio
async def test_ogc_records_still_reads_a_start_only_record_as_ongoing(
    client: AsyncClient, test_db_session: AsyncSession
):
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="Start Only Ongoing",
        temporal_start=date(2015, 6, 1),
    )
    resp = await client.get(
        "/collections/datasets/items",
        params={"datetime": "2021-06-15T00:00:00Z/2021-06-16T00:00:00Z", "limit": 100},
    )
    assert resp.status_code == 200, resp.text
    returned = {f["id"] for f in resp.json()["features"]}
    assert returned & {str(ds.id), str(ds.record_id)}


@pytest.mark.anyio
async def test_interval_excludes_open_ended_record_starting_after_the_interval(
    client: AsyncClient, test_db_session: AsyncSession
):
    """Counterexample guard: the open-end fix must not over-match -- a
    record whose temporal_start is entirely after the interval's end still
    has no overlap and must stay excluded."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="Open Ended Future Start",
        temporal_start=date(2030, 1, 1),
    )
    ids = await _search_ids(
        client, "2021-06-15T00:00:00Z/2021-06-16T00:00:00Z", ids=str(ds.id)
    )
    assert str(ds.id) not in ids


@pytest.mark.anyio
async def test_date_typed_end_is_published_as_the_last_instant_of_its_day(
    client: AsyncClient, test_db_session: AsyncSession
):
    """A search starting at the published end_datetime matches the item, and one
    starting after it does not."""
    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="Date Typed End",
        temporal_start=date(2026, 6, 11),
    )
    ds.record.temporal_end = date(2026, 6, 11)
    await test_db_session.commit()

    resp = await client.get("/stac/search", params={"ids": str(ds.id)})
    assert resp.status_code == 200, resp.text
    props = resp.json()["features"][0]["properties"]
    assert props["end_datetime"] == "2026-06-11T23:59:59Z"

    at_end = await _search_ids(
        client, f"{props['end_datetime']}/2026-07-01T00:00:00Z", ids=str(ds.id)
    )
    after_end = await _search_ids(
        client, "2026-06-12T00:00:00Z/2026-07-01T00:00:00Z", ids=str(ds.id)
    )
    assert str(ds.id) in at_end
    assert str(ds.id) not in after_end


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("start", "end"),
    [(date(2015, 6, 1), None), (None, date(2018, 3, 4))],
    ids=["start-only", "end-only"],
)
async def test_collection_extent_is_the_day_of_a_one_bound_item(
    client: AsyncClient,
    test_db_session: AsyncSession,
    start: date | None,
    end: date | None,
):
    from app.modules.catalog.collections.models import Collection, CollectionDataset

    admin_id = await get_user_id(test_db_session, "admin")
    ds = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="Extent One Bound",
        temporal_start=date(2015, 6, 1),
    )
    await _set_temporal(test_db_session, ds, start=start, end=end)
    coll = Collection(name=f"Extent {uuid.uuid4().hex[:8]}", description="extent")
    test_db_session.add(coll)
    await test_db_session.flush()
    test_db_session.add(CollectionDataset(collection_id=coll.id, dataset_id=ds.id))
    await test_db_session.commit()

    day = (start or end).isoformat()
    expected = [[f"{day}T00:00:00Z", f"{day}T23:59:59Z"]]

    resp = await client.get(f"/stac/collections/{coll.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["extent"]["temporal"]["interval"] == expected

    resp = await client.get("/stac/collections", params={"limit": 1000})
    assert resp.status_code == 200, resp.text
    listed = next(c for c in resp.json()["collections"] if c["id"] == str(coll.id))
    assert listed["extent"]["temporal"]["interval"] == expected


@pytest.mark.anyio
async def test_collection_extent_reaches_an_item_with_no_bounds(
    client: AsyncClient, test_db_session: AsyncSession
):
    """A start-only item must not close the extent before an undated item's
    datetime (its created_at)."""
    from app.modules.catalog.collections.models import Collection, CollectionDataset

    admin_id = await get_user_id(test_db_session, "admin")
    dated = await _create_open_ended_raster(
        test_db_session,
        created_by=admin_id,
        name="Extent Mixed Dated",
        temporal_start=date(2015, 6, 1),
    )
    undated = await _create_null_temporal_raster(
        test_db_session, created_by=admin_id, name="Extent Mixed Undated"
    )
    coll = Collection(name=f"Extent {uuid.uuid4().hex[:8]}", description="extent")
    test_db_session.add(coll)
    await test_db_session.flush()
    for ds in (dated, undated):
        test_db_session.add(CollectionDataset(collection_id=coll.id, dataset_id=ds.id))
    await test_db_session.commit()

    item = await client.get("/stac/search", params={"ids": str(undated.id)})
    item_datetime = item.json()["features"][0]["properties"]["datetime"]

    resp = await client.get(f"/stac/collections/{coll.id}")
    assert resp.status_code == 200, resp.text
    single = resp.json()["extent"]["temporal"]["interval"][0]
    resp = await client.get("/stac/collections", params={"limit": 1000})
    listed = next(c for c in resp.json()["collections"] if c["id"] == str(coll.id))
    for start, end in (single, listed["extent"]["temporal"]["interval"][0]):
        assert start == "2015-06-01T00:00:00Z"
        assert end >= item_datetime
