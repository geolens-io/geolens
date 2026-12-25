"""``sortby`` on /collections/{dataset_id}/items. Requires the Docker test database.

The sortable properties are ``id`` and the collection's queryables other than
geometry; anything else, and any value outside the parameter's syntax, is a 400.
"""

import hashlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

import app.core.db as db_module
from app.core.config import settings
from app.core.db.sqlstate import sqlstate
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.standards.ogc import router as ogc_router
from tests.factories import get_user_id, set_tile_columns
from tests.test_dataset_aggregate import _dropped
from tests.test_ogc_features_filter import (
    _cleanup_table,
    _create_typed_table_and_dataset,
)

pytestmark = pytest.mark.anyio

# Rows of the typed table, in gid order:
# (name, height, cat) = (Alpha, 1.5, 1), (Beta, 2.5, 2), (Gamma, 3.5, 2),
# (Delta, 10.0, 3), (None, 20.0, 3).


@pytest.fixture
async def dataset(client: AsyncClient, test_db_session):
    admin_id = await get_user_id(test_db_session, "admin")
    created = await _create_typed_table_and_dataset(
        test_db_session, created_by=admin_id
    )
    yield created
    await _cleanup_table(test_db_session, created.table_name)


async def _items(client: AsyncClient, dataset: Dataset, **params):
    return await client.get(f"/collections/{dataset.id}/items", params=params)


def _names(resp) -> list[str | None]:
    return [f["properties"]["name"] for f in resp.json()["features"]]


@pytest.mark.parametrize(
    ("sortby", "names"),
    [
        ("height", ["Alpha", "Beta", "Gamma", "Delta", None]),
        ("+height", ["Alpha", "Beta", "Gamma", "Delta", None]),
        ("-height", [None, "Delta", "Gamma", "Beta", "Alpha"]),
        # NULLs last in both directions.
        ("name", ["Alpha", "Beta", "Delta", "Gamma", None]),
        ("-name", ["Gamma", "Delta", "Beta", "Alpha", None]),
        ("-cat,name", ["Delta", None, "Beta", "Gamma", "Alpha"]),
        ("cat,-height", ["Alpha", "Gamma", "Beta", None, "Delta"]),
        # A repeated key keeps its first direction.
        ("cat,-cat,-height", ["Alpha", "Gamma", "Beta", None, "Delta"]),
        ("WeirdCol", ["Alpha", "Beta", "Delta", "Gamma", None]),
        ("-built", [None, "Delta", "Gamma", "Beta", "Alpha"]),
    ],
)
async def test_sortby_orders_the_features(
    client: AsyncClient, dataset: Dataset, sortby: str, names: list
):
    resp = await _items(client, dataset, sortby=sortby)

    assert resp.status_code == 200, resp.text
    assert _names(resp) == names


@pytest.mark.parametrize(
    ("sortby", "ids"), [("id", [1, 2, 3, 4, 5]), ("-id", [5, 4, 3, 2, 1])]
)
async def test_id_sorts_by_the_feature_id(
    client: AsyncClient, dataset: Dataset, sortby: str, ids: list[int]
):
    resp = await _items(client, dataset, sortby=sortby)

    assert resp.status_code == 200, resp.text
    assert [f["id"] for f in resp.json()["features"]] == ids


@pytest.mark.parametrize("ascending", ["+", "%20"])
async def test_a_leading_space_reads_as_ascending(
    client: AsyncClient, dataset: Dataset, ascending: str
):
    """An unencoded ``+`` and ``%20`` both decode to a space, as in Records."""
    resp = await client.get(
        f"/collections/{dataset.id}/items?sortby={ascending}cat,-height"
    )

    assert resp.status_code == 200, resp.text
    assert _names(resp) == ["Alpha", "Gamma", "Beta", None, "Delta"]


@pytest.mark.parametrize(
    "sortby",
    [
        "nosuch",
        "height,nosuch",
        # The spatial queryable, a jsonb column and the feature id are not
        # sortable.
        "geometry",
        "meta",
        "gid",
    ],
)
async def test_an_unsortable_field_is_400(
    client: AsyncClient, dataset: Dataset, sortby: str
):
    resp = await _items(client, dataset, sortby=sortby)

    assert resp.status_code == 400, resp.text
    assert "Unknown sortby field" in resp.json()["detail"]


@pytest.mark.parametrize(
    "sortby", ["", ",", "cat,", "cat,,name", "--cat", "+-cat", "Odd Col"]
)
async def test_a_malformed_sortby_is_400(
    client: AsyncClient, dataset: Dataset, sortby: str
):
    resp = await _items(client, dataset, sortby=sortby)

    assert resp.status_code == 400, resp.text
    assert "Invalid sortby value" in resp.json()["detail"]


async def test_after_gid_with_sortby_is_400(client: AsyncClient, dataset: Dataset):
    resp = await _items(client, dataset, sortby="cat", after_gid=1)

    assert resp.status_code == 400, resp.text


async def _ids_by_page(client: AsyncClient, dataset: Dataset, **params):
    resp = await _items(client, dataset, **params)
    pages = []
    while True:
        assert resp.status_code == 200, resp.text
        body = resp.json()
        pages.append([f["id"] for f in body["features"]])
        nexts = [link["href"] for link in body["links"] if link["rel"] == "next"]
        if not nexts:
            return pages
        assert "after_gid" not in nexts[0]
        resp = await client.get(nexts[0].split("/api", 1)[-1])


async def test_a_tie_split_across_pages_neither_repeats_nor_skips(
    client: AsyncClient, dataset: Dataset
):
    # cat 3 is gids 4 and 5, cat 2 is gids 2 and 3: the page boundary falls
    # inside the cat 2 tie, which the id breaks.
    pages = await _ids_by_page(client, dataset, sortby="-cat", limit=3)

    assert pages == [[4, 5, 2], [3, 1]]


@pytest.mark.parametrize(
    ("sortby", "ids"), [("cat", [1, 2, 3, 4, 5]), ("-cat", [4, 5, 2, 3, 1])]
)
async def test_one_feature_pages_serve_each_feature_once_in_order(
    client: AsyncClient, dataset: Dataset, sortby: str, ids: list[int]
):
    pages = await _ids_by_page(client, dataset, sortby=sortby, limit=1)

    assert pages == [[gid] for gid in ids]


async def test_sortby_filter_and_offset_compose(client: AsyncClient, dataset: Dataset):
    resp = await _items(
        client, dataset, sortby="-height", filter="cat IN (2, 3)", offset=1, limit=2
    )

    assert resp.status_code == 200, resp.text
    assert _names(resp) == ["Delta", "Gamma"]
    prev = [link["href"] for link in resp.json()["links"] if link["rel"] == "prev"]
    assert "sortby=-height" in prev[0] and "offset=0" in prev[0]


async def test_an_embed_token_reads_no_items_to_sort(
    client: AsyncClient, test_db_session, embed_headers
):
    """Sortables can be every queryable because no column-limited caller reads items.

    An embed token narrows a read to the dataset's tile columns, so if it
    authorized this route, sorting by a column outside them would leak that
    column's order. It doesn't: the token that reads the dataset's rows gets
    a 404 here.
    """
    async with _dropped(test_db_session, visibility="private") as private_points:
        await set_tile_columns(test_db_session, private_points.id, ["kind"])
        headers = await embed_headers(private_points.id)

        rows = await client.get(f"/datasets/{private_points.id}/rows/", headers=headers)
        assert rows.status_code == 200, rows.text
        assert set(rows.json()["rows"][0]) == {"gid", "kind"}

        for sortby in ("pop", "kind"):
            resp = await client.get(
                f"/collections/{private_points.id}/items",
                params={"sortby": sortby},
                headers=headers,
            )
            assert resp.status_code == 404, resp.text


def _pre_sorting_tag(dataset: Dataset, base: str, params: list, limit: int) -> str:
    """The items ETag of a page whose key doesn't say that it is sorted, by hand."""
    material = json.dumps(
        [
            1,
            str(dataset.id),
            dataset.current_version,
            dataset.tile_cache_version,
            dataset.data_revision,
            dataset.table_name,
            dataset.geometry_type,
            dataset.feature_count,
            f"{base}/",
            limit,
            0,
            None,
            params,
        ],
        separators=(",", ":"),
    )
    return f'W/"{hashlib.sha256(material.encode()).hexdigest()[:32]}"'


async def test_a_tag_from_before_sorting_revalidates_only_an_unsorted_page(
    client: AsyncClient, test_db_session, dataset: Dataset
):
    """The same parameters used to name a page in id order under the same tag."""
    base = "https://geolens.test/api"
    await test_db_session.refresh(dataset)
    sorted_tag = _pre_sorting_tag(dataset, base, [["sortby", "-height"]], 2)
    unsorted_tag = _pre_sorting_tag(dataset, base, [], 2)

    with patch("app.standards.ogc.router.get_public_api_url", return_value=base):
        unsorted = await client.get(
            f"/collections/{dataset.id}/items?limit=2",
            headers={"If-None-Match": unsorted_tag},
        )
        resp = await client.get(
            f"/collections/{dataset.id}/items?sortby=-height&limit=2",
            headers={"If-None-Match": sorted_tag},
        )

    assert unsorted.status_code == 304, unsorted.text
    assert resp.status_code == 200, resp.text
    assert resp.headers["etag"] != sorted_tag
    assert _names(resp) == [None, "Delta"]
    (next_href,) = [li["href"] for li in resp.json()["links"] if li["rel"] == "next"]
    assert "offset=2" in next_href and "after_gid" not in next_href


async def test_a_filtered_tag_with_a_possible_estimate_requires_a_fresh_response(
    client: AsyncClient, test_db_session, dataset: Dataset
):
    base = "https://geolens.test/api"
    await test_db_session.refresh(dataset)
    old_tag = _pre_sorting_tag(dataset, base, [["cat", "2"]], 1)
    with patch("app.standards.ogc.router.get_public_api_url", return_value=base):
        response = await client.get(
            f"/collections/{dataset.id}/items?cat=2&limit=1",
            headers={"If-None-Match": old_tag},
        )
    assert response.status_code == 200
    assert response.json()["numberMatched"] == 2


async def test_the_unique_id_check_reads_the_page_snapshot(
    client: AsyncClient, dataset: Dataset
):
    seen = {}

    async def transaction(db) -> tuple:
        query = "SELECT now(), current_setting('transaction_isolation')"
        return tuple((await db.execute(text(query))).one())

    async def check(db, table_name):
        unique = await real_check(db, table_name)
        seen["check"] = await transaction(db)
        return unique

    async def page(db, *args, **kwargs):
        seen["page"] = await transaction(db)
        return await real_page(db, *args, **kwargs)

    real_check = ogc_router.lock_if_feature_ids_unique
    real_page = ogc_router.get_features
    with (
        patch.object(ogc_router, "lock_if_feature_ids_unique", check),
        patch.object(ogc_router, "get_features", page),
    ):
        resp = await _items(client, dataset, sortby="-height")

    assert resp.status_code == 200, resp.text
    assert seen["check"] == seen["page"]
    assert seen["check"][1] == "repeatable read"


async def test_the_table_stays_as_judged_until_the_page_is_read(
    client: AsyncClient, dataset: Dataset
):
    """A swap to a view that repeats every row, between the check and the read, waits."""
    table = dataset.table_name
    base = f"{table}_base"
    outcome = {}
    calls = 0

    async def check_then_swap(db, table_name):
        nonlocal calls
        unique = await real_check(db, table_name)
        calls += 1
        if calls == 2:
            # The second check is the page transaction's.
            async with db_module.async_session() as other:
                try:
                    await other.execute(text("SET LOCAL lock_timeout = '200ms'"))
                    await other.execute(
                        text(f"ALTER TABLE data.{table} RENAME TO {base}")
                    )
                    await other.execute(
                        text(
                            f"CREATE VIEW data.{table} AS SELECT * FROM data.{base} "
                            f"UNION ALL SELECT * FROM data.{base}"
                        )
                    )
                    await other.commit()
                    outcome["swap"] = "done"
                except DBAPIError as exc:
                    await other.rollback()
                    outcome["swap"] = sqlstate(exc)
        return unique

    real_check = ogc_router.lock_if_feature_ids_unique
    try:
        with patch.object(ogc_router, "lock_if_feature_ids_unique", check_then_swap):
            resp = await _items(client, dataset, sortby="-height")
    finally:
        if outcome.get("swap") == "done":
            async with db_module.async_session() as other:
                await other.execute(text(f"DROP VIEW data.{table}"))
                await other.execute(text(f"ALTER TABLE data.{base} RENAME TO {table}"))
                await other.commit()

    assert calls == 2
    assert outcome["swap"] == "55P03"  # lock_not_available
    assert resp.status_code == 200, resp.text
    assert _names(resp) == [None, "Delta", "Gamma", "Beta", "Alpha"]


async def test_a_cold_table_with_a_sortby_column_keeps_its_filter(
    client: AsyncClient, sortby_column: Dataset
):
    """What ``sortby`` means is read from the table the cold seam restored."""
    table = sortby_column.table_name
    parked = f"{table}_cold"

    async def run(statement: str) -> None:
        async with db_module.async_session() as other:
            await other.execute(text(statement))
            await other.commit()

    class _Restored:
        async def prepare_table_for_read(self, *, table_name, tenant_id):
            await run(f"ALTER TABLE data.{parked} RENAME TO {table_name}")
            return SimpleNamespace(status="hydrated", job_id=None)

    seam = ogc_router._check_cold_rehydrate

    async def rehydrate(table_name, record_status, tenant_id, **request):
        with (
            patch.object(ogc_router, "is_multi_tenant", return_value=True),
            patch.object(
                ogc_router, "get_data_serving_extension", return_value=_Restored()
            ),
        ):
            return await seam(table_name, "cold", tenant_id, **request)

    await run(f"ALTER TABLE data.{table} RENAME TO {parked}")
    try:
        with patch.object(ogc_router, "_check_cold_rehydrate", rehydrate):
            resp = await _items(client, sortby_column, sortby="urban")
    finally:
        await run(f"DROP TABLE IF EXISTS data.{parked}")

    assert resp.status_code == 200, resp.text
    assert _names(resp) == ["Zed"]
    assert resp.json()["numberMatched"] == 1


@pytest.mark.parametrize(
    "params", [{"sortby": "-height"}, {}], ids=["sorted", "unsorted"]
)
async def test_a_table_replaced_after_the_read_began_is_retried(
    client: AsyncClient, dataset: Dataset, params: dict
):
    """A read whose table was replaced after its snapshot answers 503: the
    snapshot sees none of the new table's rows."""
    table = dataset.table_name
    writer = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    fired = []

    def replace_table(_conn, _cursor, statement, *_args):
        if fired or table not in statement:
            return
        fired.append(statement)
        with writer.begin() as w:
            w.execute(
                text(f"CREATE TABLE data.{table}_n (LIKE data.{table} INCLUDING ALL)")
            )
            w.execute(text(f"INSERT INTO data.{table}_n SELECT * FROM data.{table}"))
            w.execute(text(f"GRANT SELECT ON data.{table}_n TO geolens_reader"))
            w.execute(text(f"ALTER TABLE data.{table} RENAME TO {table}_o"))
            w.execute(text(f"ALTER TABLE data.{table}_n RENAME TO {table}"))

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", replace_table)
    try:
        resp = await _items(client, dataset, **params)
    finally:
        event.remove(engine, "before_cursor_execute", replace_table)
        with writer.begin() as w:
            w.execute(text(f"DROP TABLE IF EXISTS data.{table}_o CASCADE"))
        writer.dispose()

    assert len(fired) == 1
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "Dataset table is temporarily unavailable"


async def _cataloged(
    session, table_name: str, column_info: list[dict], feature_count: int
) -> Dataset:
    """Catalog an existing public data table as a vector dataset."""
    await session.execute(text(f"GRANT SELECT ON data.{table_name} TO geolens_reader"))
    record = Record(
        title=f"Sortby test {table_name}",
        theme_category=["test"],
        visibility="public",
        record_status="published",
        created_by=await get_user_id(session, "admin"),
    )
    session.add(record)
    await session.flush()
    created = Dataset(
        record_id=record.id,
        table_name=table_name,
        srid=4326,
        geometry_type="POINT",
        feature_count=feature_count,
        column_info=column_info,
        source_format="created",
    )
    session.add(created)
    await session.commit()
    await session.refresh(created)
    return created


_POINT = "ST_SetSRID(ST_MakePoint(0, 0), 4326)"


async def _table(session, gid_ddl: str, rows: str, *, extra_ddl: str = "") -> str:
    """A point table with ``name`` and ``gid_ddl``; *rows* are (gid, name) VALUES."""
    table_name = f"test_sortby_{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            f"CREATE TABLE data.{table_name} ({gid_ddl}, "
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), name TEXT)"
        )
    )
    await session.execute(
        text(
            f"INSERT INTO data.{table_name} (gid, geom, geom_4326, name) "  # noqa: S608
            f"SELECT gid, {_POINT}, {_POINT}, name FROM (VALUES {rows}) v(gid, name)"
        )
    )
    for statement in filter(None, extra_ddl.format(t=table_name).split(";")):
        await session.execute(text(statement))
    return table_name


_NAME = [{"name": "name", "type": "text"}]


@pytest.fixture
async def repeated_gids(client: AsyncClient, test_db_session):
    """A table whose gid isn't unique, as a registered view's can be."""
    table_name = await _table(
        test_db_session, "gid INTEGER", "(1, 'A'), (1, 'B'), (2, 'C')"
    )
    yield await _cataloged(test_db_session, table_name, _NAME, 3)
    await _cleanup_table(test_db_session, table_name)


async def test_rows_sharing_a_gid_are_each_served_unsorted(
    client: AsyncClient, repeated_gids: Dataset
):
    resp = await _items(client, repeated_gids)

    assert resp.status_code == 200, resp.text
    features = resp.json()["features"]
    assert [f["id"] for f in features] == [1, 1, 2]
    assert sorted(f["properties"]["name"] for f in features[:2]) == ["A", "B"]


@pytest.mark.parametrize(
    ("gid_ddl", "rows", "extra_ddl"),
    [
        ("gid INTEGER", "(1, 'A'), (1, 'B'), (2, 'C')", ""),
        # A NOT NULL added NOT VALID leaves its NULL gids, which no read by
        # id can fetch.
        (
            "gid INTEGER",
            "(1, 'A'), (NULL, 'B'), (2, 'C')",
            "CREATE UNIQUE INDEX ON data.{t} (gid);"
            "ALTER TABLE data.{t} ADD CONSTRAINT {t}_gid_nn NOT NULL gid NOT VALID",
        ),
        # Fractional ids serialize to the same integer feature id.
        ("gid NUMERIC PRIMARY KEY", "(1.2, 'A'), (1.7, 'B'), (2, 'C')", ""),
    ],
    ids=["repeated", "not-null-not-valid", "numeric"],
)
async def test_a_source_without_unique_integer_ids_refuses_sortby(
    client: AsyncClient, test_db_session, gid_ddl: str, rows: str, extra_ddl: str
):
    table_name = await _table(test_db_session, gid_ddl, rows, extra_ddl=extra_ddl)
    try:
        source = await _cataloged(test_db_session, table_name, _NAME, 3)
        resp = await _items(client, source, sortby="-name", limit=1, offset=1)
    finally:
        await _cleanup_table(test_db_session, table_name)

    assert resp.status_code == 400, resp.text
    assert "unique feature id" in resp.json()["detail"]


@pytest.fixture
async def sortby_column(client: AsyncClient, test_db_session):
    """A collection with a property named ``sortby`` beside ``name``."""
    table_name = await _table(
        test_db_session,
        "gid SERIAL PRIMARY KEY",
        "(1, 'Zed'), (2, 'Yon'), (3, 'Ash')",
        extra_ddl=(
            "ALTER TABLE data.{t} ADD COLUMN sortby TEXT;"
            "UPDATE data.{t} SET sortby = (ARRAY['urban', 'name', 'rural'])[gid]"
        ),
    )
    column_info = [{"name": "sortby", "type": "text"}, *_NAME]
    yield await _cataloged(test_db_session, table_name, column_info, 3)
    await _cleanup_table(test_db_session, table_name)


@pytest.mark.parametrize(("value", "names"), [("urban", ["Zed"]), ("name", ["Yon"])])
async def test_a_sortby_property_keeps_its_equality_filter(
    client: AsyncClient, sortby_column: Dataset, value: str, names: list[str]
):
    """``name`` is also a queryable, and still filters rather than sorts."""
    resp = await _items(client, sortby_column, sortby=value)

    assert resp.status_code == 200, resp.text
    assert _names(resp) == names
    assert resp.json()["numberMatched"] == 1


async def test_a_sortby_property_gone_from_the_table_sorts(
    client: AsyncClient, test_db_session
):
    """Stored columns can still list one the owner dropped before a refresh."""
    table_name = await _table(
        test_db_session, "gid SERIAL PRIMARY KEY", "(1, 'Zed'), (2, 'Yon'), (3, 'Ash')"
    )
    try:
        column_info = [{"name": "sortby", "type": "text"}, *_NAME]
        stale = await _cataloged(test_db_session, table_name, column_info, 3)
        resp = await _items(client, stale, sortby="-name")
    finally:
        await _cleanup_table(test_db_session, table_name)

    assert resp.status_code == 200, resp.text
    assert _names(resp) == ["Zed", "Yon", "Ash"]


@pytest.mark.parametrize(
    ("column_type", "values", "legacy", "cql2"),
    [
        ("TEXT", "ARRAY['urban', 'name', 'rural']", "urban", "sortby = 'urban'"),
        ("INTEGER", "ARRAY[42, 7, 9]", "42", "sortby = 42"),
    ],
)
async def test_the_documented_filter_matches_the_legacy_sortby_filter(
    client: AsyncClient,
    test_db_session,
    column_type: str,
    values: str,
    legacy: str,
    cql2: str,
):
    table_name = await _table(
        test_db_session,
        "gid SERIAL PRIMARY KEY",
        "(1, 'Zed'), (2, 'Yon'), (3, 'Ash')",
        extra_ddl=(
            f"ALTER TABLE data.{{t}} ADD COLUMN sortby {column_type};"
            f"UPDATE data.{{t}} SET sortby = ({values})[gid]"
        ),
    )
    try:
        column_info = [{"name": "sortby", "type": column_type.lower()}, *_NAME]
        source = await _cataloged(test_db_session, table_name, column_info, 3)
        old = await _items(client, source, sortby=legacy)
        new = await _items(client, source, filter=cql2)
    finally:
        await _cleanup_table(test_db_session, table_name)

    assert old.status_code == new.status_code == 200, (old.text, new.text)
    assert _names(old) == _names(new) == ["Zed"]


@pytest.mark.parametrize("unique_index", [False, True], ids=["plain", "unique-gid"])
async def test_a_materialized_view_refuses_sortby(
    client: AsyncClient, test_db_session, unique_index: bool
):
    table_name = await _table(
        test_db_session, "gid SERIAL PRIMARY KEY", "(1, 'Zed'), (2, 'Yon'), (3, 'Ash')"
    )
    view_name = f"{table_name}_mv"
    await test_db_session.execute(
        text(
            f"CREATE MATERIALIZED VIEW data.{view_name} AS SELECT * FROM data.{table_name}"
        )
    )
    if unique_index:
        await test_db_session.execute(
            text(f"CREATE UNIQUE INDEX ON data.{view_name} (gid)")
        )
    try:
        source = await _cataloged(test_db_session, view_name, _NAME, 3)
        resp = await _items(client, source, sortby="-name")
    finally:
        await test_db_session.execute(
            text(f"DROP MATERIALIZED VIEW IF EXISTS data.{view_name}")
        )
        await _cleanup_table(test_db_session, table_name)

    assert resp.status_code == 400, resp.text
    assert "unique feature id" in resp.json()["detail"]


async def test_a_property_named_id_takes_the_place_of_the_feature_id(
    client: AsyncClient, test_db_session
):
    table_name = await _table(
        test_db_session,
        "gid SERIAL PRIMARY KEY",
        "(1, 'Zed'), (2, 'Yon'), (3, 'Ash')",
        extra_ddl="ALTER TABLE data.{t} ADD COLUMN id INTEGER;UPDATE data.{t} SET id = 10 - gid",
    )
    try:
        source = await _cataloged(test_db_session, table_name, _NAME, 3)
        resp = await _items(client, source, sortby="id")
    finally:
        await _cleanup_table(test_db_session, table_name)

    assert resp.status_code == 200, resp.text
    assert _names(resp) == ["Ash", "Yon", "Zed"]


@pytest.mark.parametrize("value", ["urban", "New York"])
async def test_a_sortby_column_whose_table_is_missing_is_503(
    client: AsyncClient, sortby_column: Dataset, value: str
):
    """Whether ``sortby`` filters or sorts can't be told, so no parse error is given."""
    table = sortby_column.table_name
    parked = f"{table}_away"

    async def run(statement: str) -> None:
        async with db_module.async_session() as other:
            await other.execute(text(statement))
            await other.commit()

    await run(f"ALTER TABLE data.{table} RENAME TO {parked}")
    try:
        resp = await _items(client, sortby_column, sortby=value)
    finally:
        await run(f"ALTER TABLE data.{parked} RENAME TO {table}")

    assert resp.status_code == 503, resp.text


_PERCENT = "%(label)s"
_COLON = "a:b"


@pytest.fixture
async def percent_named(client: AsyncClient, test_db_session):
    """Sortable ``rank`` beside columns named ``%(label)s`` and ``a:b``."""
    table_name = f"test_sortby_{uuid.uuid4().hex[:8]}"
    connection = await test_db_session.connection()
    # text() would rewrite the names this fixture creates.
    await connection.exec_driver_sql(
        f"CREATE TABLE data.{table_name} (gid SERIAL PRIMARY KEY, rank INTEGER, "
        f'"{_PERCENT}" TEXT, "{_COLON}" TEXT, geom geometry(Point, 4326), '
        "geom_4326 geometry(Point, 4326))"
    )
    await connection.exec_driver_sql(
        f'INSERT INTO data.{table_name} (rank, "{_PERCENT}", "{_COLON}", geom, '  # noqa: S608
        f"geom_4326) SELECT 4 - i, 'p' || i, 'c' || i, {_POINT}, {_POINT} "
        "FROM generate_series(1, 3) AS i"
    )
    column_info = [
        {"name": "rank", "type": "integer"},
        {"name": _PERCENT, "type": "text"},
        {"name": _COLON, "type": "text"},
    ]
    yield await _cataloged(test_db_session, table_name, column_info, 3)
    await _cleanup_table(test_db_session, table_name)


async def test_a_table_with_percent_and_colon_names_sorts(
    client: AsyncClient, percent_named: Dataset
):
    resp = await _items(client, percent_named, sortby="rank", limit=2)

    assert resp.status_code == 200, resp.text
    props = [f["properties"] for f in resp.json()["features"]]
    assert [(p["rank"], p[_PERCENT], p[_COLON]) for p in props] == [
        (1, "p3", "c3"),
        (2, "p2", "c2"),
    ]


@pytest.mark.parametrize("name", [_PERCENT, _COLON])
async def test_a_percent_or_colon_name_is_not_sortable(
    client: AsyncClient, percent_named: Dataset, name: str
):
    """Such names aren't queryables, so they are refused rather than sorted."""
    resp = await _items(client, percent_named, sortby=f"-{name}")

    assert resp.status_code == 400, resp.text
    assert "Unknown sortby field" in resp.json()["detail"]
