"""/collections/{dataset_id}/items serves only matching rows when a view's ``gid`` repeats.

Requires the Docker test database.
"""

import json
import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as db_module
from app.modules.catalog.datasets.domain.models import Dataset
from app.modules.catalog.features.service import get_features, read_features_json
from app.standards.ogc import router as ogc_router
from tests.test_ogc_features_filter import _cleanup_table
from tests.test_ogc_features_sortby import _cataloged

pytestmark = pytest.mark.anyio

# (gid, name, cat, x) in the view. Alpha and Beta share gid 1 and Delta,
# Epsilon and Zeta gid 3; each point lies at (x, x).
_ROWS = [
    (1, "Alpha", 1, 0),
    (1, "Beta", 2, 10),
    (2, "Gamma", 2, 20),
    (3, "Delta", 1, 30),
    (3, "Epsilon", 1, 30),
    (3, "Zeta", 2, 40),
]
_COLUMNS = [{"name": "name", "type": "text"}, {"name": "cat", "type": "integer"}]
_ALL = [name for _, name, _, _ in _ROWS]
_CAT_1 = ["Alpha", "Delta", "Epsilon"]
_IN_BOX = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon"]  # bbox -1,-1,31,31


async def _base_table(session, rows=_ROWS) -> str:
    """A table holding *rows* under a unique ``gid`` of its own, from 1."""
    table_name = f"test_repeat_{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            f"CREATE TABLE data.{table_name} (gid INTEGER PRIMARY KEY, "
            "shared_gid INTEGER, geom geometry(Point, 4326), "
            "geom_4326 geometry(Point, 4326), name TEXT, cat INTEGER)"
        )
    )
    values = ", ".join(
        f"({i}, {'NULL' if gid is None else gid}, "
        f"ST_SetSRID(ST_MakePoint({x}, {x}), 4326), '{name}', {cat})"
        for i, (gid, name, cat, x) in enumerate(rows, start=1)
    )
    await session.execute(
        text(
            f"INSERT INTO data.{table_name} (gid, shared_gid, geom, name, cat) "  # noqa: S608
            f"VALUES {values}"
        )
    )
    await session.execute(text(f"UPDATE data.{table_name} SET geom_4326 = geom"))  # noqa: S608
    return table_name


async def _uncatalog(session, record_id) -> None:
    """Delete a dataset's record, which cascades to the dataset."""
    await session.execute(
        text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
    )
    await session.commit()


async def _shared_gid_view(session, kind: str, rows, *, repeats=0, volatile=False):
    """A dataset over a *kind* of view whose ``gid`` is each row's shared gid."""
    base = await _base_table(session, rows)
    view = f"{base}_v"
    extra = f", repeat(name, {repeats}) AS details" if repeats else ""
    # Successive pairs receive ranks (0, 1), (1, 0), (0, 1), ... within
    # one transaction, so rereading a sorted view reverses the siblings.
    rank = (
        "set_config('geolens.view_call', (coalesce(nullif(current_setting("
        "'geolens.view_call', true), ''), '0')::int + 1)::text, true)::int "
        "% 4 / 2 AS rank, "
        if volatile
        else ""
    )
    await session.execute(
        text(
            f"CREATE {kind} data.{view} AS "  # noqa: S608
            f"SELECT shared_gid AS gid, {rank}geom, geom_4326, name, cat{extra} FROM data.{base}"
        )
    )
    dataset = await _cataloged(session, view, _COLUMNS, len(rows))
    record_id = dataset.record_id
    yield dataset
    await _uncatalog(session, record_id)
    await session.execute(text(f"DROP {kind} IF EXISTS data.{view}"))
    await _cleanup_table(session, base)


@pytest.fixture(params=["VIEW", "MATERIALIZED VIEW"])
async def repeated(request, client: AsyncClient, test_db_session):
    """A dataset over a view, or a materialized view, that repeats gids 1 and 3."""
    async for dataset in _shared_gid_view(test_db_session, request.param, _ROWS):
        yield dataset


# Gamma's gid is NULL and Alpha and Beta share gid 7.
_NULL_GID_ROWS = [(7, "Alpha", 1, 0), (7, "Beta", 2, 10), (None, "Gamma", 1, 20)]


@pytest.fixture(params=["VIEW", "MATERIALIZED VIEW"])
async def null_gid(request, client: AsyncClient, test_db_session):
    """A dataset over a view, or a materialized view, with a NULL gid."""
    async for dataset in _shared_gid_view(
        test_db_session, request.param, _NULL_GID_ROWS
    ):
        yield dataset


@pytest.fixture
async def unique(client: AsyncClient, test_db_session):
    """A dataset over the table itself, whose ``gid`` is its primary key."""
    base = await _base_table(test_db_session)
    await test_db_session.execute(
        text(f"ALTER TABLE data.{base} DROP COLUMN shared_gid")
    )
    dataset = await _cataloged(test_db_session, base, _COLUMNS, len(_ROWS))
    record_id = dataset.record_id
    yield dataset
    await _uncatalog(test_db_session, record_id)
    await _cleanup_table(test_db_session, base)


async def _items(client: AsyncClient, dataset: Dataset, **params) -> dict:
    resp = await client.get(f"/collections/{dataset.id}/items", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _names(data: dict) -> list[str]:
    return [feature["properties"]["name"] for feature in data["features"]]


def _next(data: dict) -> str | None:
    return next((ln["href"] for ln in data["links"] if ln["rel"] == "next"), None)


@pytest.mark.parametrize(
    "params",
    [
        {"filter": "name = 'Alpha'"},
        {"name": "Alpha"},
        {"bbox": "-1,-1,1,1"},
        {"bbox": "-1,-1,1,1", "datetime": "2020-01-01T00:00:00Z"},
        {"filter": "name = 'Alpha'", "after_gid": 0},
        {"filter": "name = 'Alpha'", "offset": 0, "limit": 1},
    ],
    ids=["cql2", "property", "bbox", "bbox-datetime", "cql2-keyset", "cql2-offset"],
)
async def test_a_row_sharing_a_matching_gid_is_left_out(
    client: AsyncClient, repeated: Dataset, params: dict
):
    """Beta shares Alpha's gid and fails every one of these filters."""
    data = await _items(client, repeated, **params)

    assert _names(data) == ["Alpha"]
    assert data["numberReturned"] == data["numberMatched"] == 1
    assert _next(data) is None


@pytest.mark.parametrize(
    "params", [{"cat": "1"}, {"filter": "cat = 1"}], ids=["property", "cql2"]
)
async def test_a_null_gid_on_the_page_does_not_let_an_excluded_row_through(
    client: AsyncClient, null_gid: Dataset, params: dict
):
    """The page's ids are 7 and NULL; Beta shares gid 7 and fails the filter."""
    data = await _items(client, null_gid, **params)

    assert _names(data) == ["Alpha"]
    assert data["numberMatched"] == data["numberReturned"] == 1


async def test_rows_sharing_a_gid_that_all_match_are_each_served_once(
    client: AsyncClient, repeated: Dataset
):
    data = await _items(client, repeated, filter="cat = 1")

    assert [feature["id"] for feature in data["features"]] == [1, 3, 3]
    assert sorted(_names(data)) == sorted(_CAT_1)
    assert data["numberReturned"] == data["numberMatched"] == 3


_FILTERS = pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, _ALL),
        ({"filter": "cat = 1"}, _CAT_1),
        ({"cat": "1"}, _CAT_1),
        ({"bbox": "-1,-1,31,31"}, _IN_BOX),
        ({"filter": "cat = 1", "include_geometry": "false"}, _CAT_1),
    ],
    ids=["unfiltered", "cql2", "property", "bbox", "no-geometry"],
)


@_FILTERS
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_next_links_serve_every_match_once(
    client: AsyncClient, repeated: Dataset, limit: int, params: dict, expected: list
):
    data = await _items(client, repeated, limit=limit, **params)
    pages = [data]
    while href := _next(data):
        assert len(pages) <= len(_ROWS), "the next links don't end"
        resp = await client.get(href.replace("http://test/api", ""))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        pages.append(data)

    served = [name for page in pages for name in _names(page)]
    assert all(page["numberReturned"] == len(_names(page)) <= limit for page in pages)
    assert sorted(served) == sorted(expected)
    assert {page["numberMatched"] for page in pages} == {len(expected)}


@_FILTERS
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_offset_pages_hold_only_matches(
    client: AsyncClient, repeated: Dataset, limit: int, params: dict, expected: list
):
    served = []
    for offset in range(len(expected)):
        data = await _items(client, repeated, limit=limit, offset=offset, **params)
        assert set(_names(data)) <= set(expected), offset
        served += _names(data)

    assert set(served) == set(expected)


async def test_a_shared_gid_is_filtered_in_every_batch(
    client: AsyncClient, repeated: Dataset, monkeypatch
):
    """A one-byte budget reads each gid in a batch of its own."""
    monkeypatch.setattr(ogc_router, "STREAM_BATCH_BYTES", 1)
    batches: list[list[int]] = []
    real_read = ogc_router.read_features_json

    async def recording_read(db, table_name, gids, **kwargs):
        batches.append(list(gids))
        return await real_read(db, table_name, gids, **kwargs)

    monkeypatch.setattr(ogc_router, "read_features_json", recording_read)

    data = await _items(client, repeated, filter="name IN ('Alpha', 'Delta')")

    assert batches == [[1], [3]]
    assert _names(data) == ["Alpha", "Delta"]
    assert data["numberReturned"] == 2


async def test_a_table_with_unique_ids_is_read_by_id_alone(
    client: AsyncClient, unique: Dataset
):
    """Its page costs one read by id, without the filter, and its bytes are unchanged."""
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = await client.get(
            f"/collections/{unique.id}/items", params={"filter": "cat = 1", "limit": 2}
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert resp.status_code == 200, resp.text
    reads = [s for s in statements if "to_jsonb(t.*)" in s]
    assert len(reads) == 1
    assert "cat" not in reads[0].split("WHERE")[1]
    assert resp.text[resp.text.index('"features"') :] == (
        '"features":['
        '{"type":"Feature","id":1,"geometry":{"type":"Point","coordinates":[0,0]},'
        '"properties":{"cat": 1, "name": "Alpha"}},'
        '{"type":"Feature","id":4,"geometry":{"type":"Point","coordinates":[30,30]},'
        '"properties":{"cat": 1, "name": "Delta"}}],"numberReturned":2}'
    )


async def test_repeated_feature_pages_respect_limit_and_cover_each_row_once(
    client: AsyncClient, repeated
) -> None:
    seen = []
    for offset in (0, 1):
        data = await _items(
            client, repeated, limit=1, offset=offset, filter="name IN ('Alpha','Beta')"
        )
        assert data["numberMatched"] == 2
        assert data["numberReturned"] == len(_names(data)) == 1
        seen.extend(_names(data))
    assert sorted(seen) == ["Alpha", "Beta"]


@pytest.mark.parametrize("ids", [(1, 3_000_000_000), (3_000_000_000, 1)])
async def test_cursor_reuse_across_gid_types(test_db_session, ids):
    """Two requests can reuse a pooled connection and its prepared FETCH statements."""
    views = [f"test_gid_{uuid.uuid4().hex[:8]}" for _ in ids]
    for view, gid in zip(views, ids, strict=True):
        await test_db_session.execute(
            text(f"CREATE VIEW data.{view} AS SELECT {gid} AS gid")
        )
    await test_db_session.commit()
    try:
        async with (
            db_module.engine.connect() as connection,
            AsyncSession(connection) as db,
        ):
            for view, gid in zip(views, ids, strict=True):
                async with db.begin():
                    page = await get_features(
                        db, view, has_geometry=False, unique_ids=False, ids_only=True
                    )
                    assert [row["gid"] for row in page.rows] == [gid]
                    features = await read_features_json(
                        db, view, [gid], use_cursor=True
                    )
                    assert [json.loads(feature)["id"] for feature in features] == [gid]
    finally:
        for view in views:
            await test_db_session.execute(text(f"DROP VIEW data.{view}"))
        await test_db_session.commit()


@pytest.mark.parametrize("kind", ["VIEW", "MATERIALIZED VIEW"])
async def test_repeated_wide_features_cross_the_batch_budget_once(
    client: AsyncClient, test_db_session, kind
):
    async for dataset in _shared_gid_view(
        test_db_session, kind, _ROWS[:2], repeats=1_000_000
    ):
        response = await client.get(
            f"/collections/{dataset.id}/items", params={"limit": 2}
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert data["numberReturned"] == data["numberMatched"] == 2
        assert sorted(_names(data)) == ["Alpha", "Beta"]
        for feature in data["features"]:
            props = feature["properties"]
            assert props["details"] == props["name"] * 1_000_000


async def test_follow_after_gid_across_repeated_ids(
    client: AsyncClient, repeated: Dataset
):
    data = await _items(client, repeated, limit=1, after_gid=2)
    seen = _names(data)
    while href := _next(data):
        assert len(seen) < 3
        data = (await client.get(href.replace("http://test/api", ""))).json()
        seen.extend(_names(data))
    assert sorted(seen) == ["Delta", "Epsilon", "Zeta"]
    assert data["numberMatched"] == len(_ROWS)


async def test_rest_feature_links_preserve_filters_and_geometry(
    client: AsyncClient, admin_auth_header, unique: Dataset
):
    response = await client.get(
        f"/datasets/{unique.id}/features/",
        params={
            "limit": 1,
            "offset": 1,
            "cat": 2,
            "bbox": "9,9,41,41",
            "include_geometry": "false",
        },
        headers=admin_auth_header,
    )
    assert response.status_code == 200
    links = {link["rel"]: link["href"] for link in response.json()["links"]}
    for rel, name in [("self", "Gamma"), ("next", "Zeta"), ("prev", "Beta")]:
        assert parse_qs(urlparse(links[rel]).query)["bbox"] == ["9,9,41,41"]
        page = await client.get(
            links[rel].replace("http://test/api", ""), headers=admin_auth_header
        )
        assert page.status_code == 200
        data = page.json()
        assert _names(data) == [name]
        assert data["numberMatched"] == 3
        assert data["features"][0]["geometry"] is None


async def test_volatile_siblings_are_read_once_across_stream_batches(
    client: AsyncClient, test_db_session
):
    async for dataset in _shared_gid_view(
        test_db_session, "VIEW", _ROWS[:2], repeats=1_000_000, volatile=True
    ):
        scans = []

        def record(conn, cursor, statement, parameters, context, executemany):
            if dataset.table_name in statement and "ORDER BY" in statement:
                scans.append(statement)

        engine = db_module.engine.sync_engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            response = await client.get(
                f"/collections/{dataset.id}/items",
                params={"limit": 2, "include_geometry": "false"},
            )
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert response.status_code == 200
        data = response.json()
        assert sorted(_names(data)) == ["Alpha", "Beta"]
        assert response.headers["cache-control"] == "no-store"
        assert data["numberReturned"] == data["numberMatched"] == 2
        assert all(f["geometry"] is None for f in data["features"])
        assert len(scans) == 1


async def test_rest_view_links_match_ogc_for_repeated_and_null_ids(
    client: AsyncClient, admin_auth_header, null_gid: Dataset
):
    ogc = await _items(client, null_gid)
    path = f"/datasets/{null_gid.id}/features/"
    complete = await client.get(path, headers=admin_auth_header)
    assert complete.status_code == 200
    assert complete.json()["features"] == ogc["features"]
    response = await client.get(
        path,
        params={"limit": 1},
        headers=admin_auth_header,
    )
    seen = []
    for _ in range(2):
        assert response.status_code == 200
        page = response.json()
        assert page["numberReturned"] == len(_names(page)) == 1
        assert page["numberMatched"] == ogc["numberMatched"] == 2
        links = {
            link["rel"]: link["href"].replace("http://test/api", "")
            for link in page["links"]
        }
        replay = await client.get(links["self"], headers=admin_auth_header)
        assert replay.json()["features"] == page["features"]
        seen.extend(_names(page))
        if "next" not in links:
            break
        response = await client.get(links["next"], headers=admin_auth_header)
    assert _next(page) is None
    assert sorted(seen) == sorted(_names(ogc)) == ["Alpha", "Beta"]


@pytest.mark.parametrize("paging", [{"offset": 3}, {"after_gid": 1}])
async def test_only_page_gids_evaluate_view_properties(test_db_session, paging):
    """An unrelated gid's invalid expression must not run to break page ties."""
    view = f"test_gid_{uuid.uuid4().hex[:8]}"
    await test_db_session.execute(
        text(
            f"CREATE VIEW data.{view} AS "  # noqa: S608
            "SELECT (i + 1) / 2 AS gid, i AS sibling, "
            "10 / (((i + 1) / 2) - 3) AS ratio FROM generate_series(1, 1000) i"
        )
    )
    page = await get_features(
        test_db_session, view, limit=1, has_geometry=False, unique_ids=False, **paging
    )
    assert page.total == 1000
    assert page.rows[0]["gid"] == 2
    assert page.rows[0]["properties"]["sibling"] == (4 if "offset" in paging else 3)


async def test_count_and_page_share_one_volatile_view_scan(test_db_session):
    async for dataset in _shared_gid_view(
        test_db_session, "VIEW", _ROWS, volatile=True
    ):
        await test_db_session.execute(text("SET LOCAL geolens.view_call = '0'"))
        page = await get_features(
            test_db_session, dataset.table_name, limit=1, offset=1, unique_ids=False
        )
        calls = await test_db_session.scalar(
            text("SELECT current_setting('geolens.view_call')::int")
        )
        assert calls == page.total == len(_ROWS)
        assert len(page.rows) == 1
