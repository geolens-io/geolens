"""/collections/{dataset_id}/items serves only matching rows when a view's ``gid`` repeats.

Requires the Docker test database.
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text

import app.core.db as db_module
from app.modules.catalog.datasets.domain.models import Dataset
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


async def _base_table(session) -> str:
    """A table holding ``_ROWS`` under a unique ``gid`` of its own, 1 to 6."""
    table_name = f"test_repeat_{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            f"CREATE TABLE data.{table_name} (gid INTEGER PRIMARY KEY, "
            "shared_gid INTEGER, geom geometry(Point, 4326), "
            "geom_4326 geometry(Point, 4326), name TEXT, cat INTEGER)"
        )
    )
    values = ", ".join(
        f"({i}, {gid}, ST_SetSRID(ST_MakePoint({x}, {x}), 4326), '{name}', {cat})"
        for i, (gid, name, cat, x) in enumerate(_ROWS, start=1)
    )
    await session.execute(
        text(
            f"INSERT INTO data.{table_name} (gid, shared_gid, geom, name, cat) "  # noqa: S608
            f"VALUES {values}"
        )
    )
    await session.execute(text(f"UPDATE data.{table_name} SET geom_4326 = geom"))  # noqa: S608
    return table_name


@pytest.fixture(params=["VIEW", "MATERIALIZED VIEW"])
async def repeated(request, client: AsyncClient, test_db_session):
    """A dataset over a view, or a materialized view, that repeats gids 1 and 3."""
    base = await _base_table(test_db_session)
    view = f"{base}_v"
    await test_db_session.execute(
        text(
            f"CREATE {request.param} data.{view} AS "  # noqa: S608
            f"SELECT shared_gid AS gid, geom, geom_4326, name, cat FROM data.{base}"
        )
    )
    yield await _cataloged(test_db_session, view, _COLUMNS, len(_ROWS))
    await test_db_session.execute(text(f"DROP {request.param} IF EXISTS data.{view}"))
    await _cleanup_table(test_db_session, base)


@pytest.fixture
async def unique(client: AsyncClient, test_db_session):
    """A dataset over the table itself, whose ``gid`` is its primary key."""
    base = await _base_table(test_db_session)
    await test_db_session.execute(
        text(f"ALTER TABLE data.{base} DROP COLUMN shared_gid")
    )
    yield await _cataloged(test_db_session, base, _COLUMNS, len(_ROWS))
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
