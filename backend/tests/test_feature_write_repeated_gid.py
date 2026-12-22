"""Feature writes on a view change exactly the rows they name, or are refused with 409.

Requires the Docker test database.
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update

from app.core.db.feature_ids import FEATURE_IDS_REPEAT, FEATURE_IDS_UNVERIFIED
from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import Dataset
from tests.test_ogc_features_sortby import _cataloged

pytestmark = pytest.mark.anyio

# (shared_gid, name, x): Alpha and Beta share gid 1 in the repeating view.
_ROWS = [(1, "Alpha", 0), (1, "Beta", 10), (2, "Gamma", 20), (3, "Delta", 30)]
_COLUMNS = [{"name": "name", "type": "text"}]
_POINT = {"type": "Point", "coordinates": [5.0, 5.0]}


async def _view_dataset(session, gid_column: str, issue: str | None):
    """A dataset over a simple view of a base table; the view's gid is *gid_column*."""
    base = f"test_gidw_{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            f"CREATE TABLE data.{base} (id SERIAL PRIMARY KEY, shared_gid INTEGER, "
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), name TEXT)"
        )
    )
    values = ", ".join(
        f"({gid}, ST_SetSRID(ST_MakePoint({x}, {x}), 4326), "
        f"ST_SetSRID(ST_MakePoint({x}, {x}), 4326), '{name}')"
        for gid, name, x in _ROWS
    )
    await session.execute(
        text(
            f"INSERT INTO data.{base} (shared_gid, geom, geom_4326, name) "  # noqa: S608
            f"VALUES {values}"
        )
    )
    view = f"{base}_v"
    await session.execute(
        text(
            f"CREATE VIEW data.{view} AS "  # noqa: S608
            f"SELECT {gid_column} AS gid, geom, geom_4326, name FROM data.{base}"
        )
    )
    dataset = await _cataloged(session, view, _COLUMNS, len(_ROWS))
    if issue is not None:
        await session.execute(
            update(Dataset)
            .where(Dataset.id == dataset.id)
            .values(feature_id_issue=issue)
        )
        await session.commit()
    dataset.base_table = base
    record_id = dataset.record_id
    yield dataset
    await session.rollback()
    await session.execute(
        text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
    )
    await session.execute(text(f"DROP VIEW IF EXISTS data.{view}"))
    await session.execute(text(f"DROP TABLE IF EXISTS data.{base}"))
    await session.commit()


@pytest.fixture(params=[None, FEATURE_IDS_UNVERIFIED])
async def repeating(request, client: AsyncClient, test_db_session):
    """A view whose gid 1 names two rows, with no issue or an unverified one recorded."""
    async for dataset in _view_dataset(test_db_session, "shared_gid", request.param):
        yield dataset


@pytest.fixture(params=[None, FEATURE_IDS_UNVERIFIED])
async def unique(request, client: AsyncClient, test_db_session):
    """A view whose gid is its base table's primary key."""
    async for dataset in _view_dataset(test_db_session, "id", request.param):
        yield dataset


@pytest.fixture
async def flagged(client: AsyncClient, test_db_session):
    """A view whose gid is unique but whose dataset is flagged as repeating ids."""
    async for dataset in _view_dataset(test_db_session, "id", FEATURE_IDS_REPEAT):
        yield dataset


async def _base_rows(session, dataset) -> list[tuple]:
    result = await session.execute(
        text(
            f"SELECT id, shared_gid, name, ST_AsText(geom) "  # noqa: S608
            f"FROM data.{dataset.base_table} ORDER BY id"
        )
    )
    return [tuple(row) for row in result.all()]


async def _catalog_state(session, dataset) -> tuple:
    result = await session.execute(
        select(Dataset.feature_count, Dataset.tile_cache_version).where(
            Dataset.id == dataset.id
        )
    )
    return tuple(result.one())


async def _feature_audits(session, dataset) -> list[str]:
    result = await session.execute(
        select(AuditLog.action).where(
            AuditLog.resource_id == dataset.id, AuditLog.action.like("feature.%")
        )
    )
    return list(result.scalars().all())


def _url(dataset, suffix: str = "") -> str:
    return f"/datasets/{dataset.id}/features/{suffix}"


async def _assert_refused_unchanged(resp, session, dataset, before, code: str):
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == code
    assert await _base_rows(session, dataset) == before[0]
    assert await _catalog_state(session, dataset) == before[1]
    assert await _feature_audits(session, dataset) == []


async def _snapshot(session, dataset) -> tuple:
    return await _base_rows(session, dataset), await _catalog_state(session, dataset)


async def test_a_single_delete_of_a_repeated_gid_deletes_nothing(
    client: AsyncClient, admin_auth_header: dict, test_db_session, repeating
):
    before = await _snapshot(test_db_session, repeating)

    resp = await client.delete(_url(repeating, "1"), headers=admin_auth_header)

    await _assert_refused_unchanged(
        resp, test_db_session, repeating, before, FEATURE_IDS_REPEAT
    )


async def test_a_batch_delete_naming_a_repeated_gid_deletes_nothing(
    client: AsyncClient, admin_auth_header: dict, test_db_session, repeating
):
    before = await _snapshot(test_db_session, repeating)

    resp = await client.post(
        _url(repeating, "delete/"), json={"gids": [2, 1, 3]}, headers=admin_auth_header
    )

    await _assert_refused_unchanged(
        resp, test_db_session, repeating, before, FEATURE_IDS_REPEAT
    )
    assert resp.json()["detail"]["gids"] == [1]


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("PATCH", {"properties": {"name": "Changed"}}),
        ("PATCH", {"geometry": _POINT}),
        ("PUT", {"geometry": _POINT, "properties": {"name": "Changed"}}),
    ],
)
async def test_an_update_of_a_repeated_gid_changes_nothing(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    repeating,
    method,
    body,
):
    before = await _snapshot(test_db_session, repeating)

    resp = await client.request(
        method, _url(repeating, "1"), json=body, headers=admin_auth_header
    )

    await _assert_refused_unchanged(
        resp, test_db_session, repeating, before, FEATURE_IDS_REPEAT
    )


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("POST", "", {"type": "Feature", "geometry": _POINT, "properties": {}}),
        (
            "POST",
            "",
            {
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "geometry": _POINT, "properties": {}}],
            },
        ),
        ("PATCH", "1", {"properties": {"name": "Changed"}}),
        ("PUT", "1", {"geometry": _POINT, "properties": {"name": "Changed"}}),
        ("DELETE", "1", None),
        ("POST", "delete/", {"gids": [1]}),
    ],
)
async def test_a_flagged_dataset_refuses_every_feature_write(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    flagged,
    method,
    suffix,
    body,
):
    before = await _snapshot(test_db_session, flagged)

    resp = await client.request(
        method, _url(flagged, suffix), json=body, headers=admin_auth_header
    )

    await _assert_refused_unchanged(
        resp, test_db_session, flagged, before, FEATURE_IDS_REPEAT
    )


async def test_a_flagged_dataset_is_refused_before_its_relation_is_read(
    client: AsyncClient, admin_auth_header: dict, test_db_session, flagged
):
    await test_db_session.execute(text(f"DROP VIEW data.{flagged.table_name}"))
    await test_db_session.commit()

    resp = await client.delete(_url(flagged, "1"), headers=admin_auth_header)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == FEATURE_IDS_REPEAT


async def test_a_repeated_gid_cannot_supply_the_surviving_rows_version(
    client: AsyncClient, admin_auth_header: dict, test_db_session, repeating
):
    url = _url(repeating, "1")
    read = await client.get(url, headers=admin_auth_header)
    assert read.status_code == 200, read.text
    displayed = read.json()
    await test_db_session.execute(
        text(f"DELETE FROM data.{repeating.base_table} WHERE name = :name"),  # noqa: S608
        {"name": displayed["properties"]["name"]},
    )
    await test_db_session.commit()
    survivor = await client.get(url, headers=admin_auth_header)
    assert survivor.status_code == 200, survivor.text
    assert survivor.json()["properties"] != displayed["properties"]
    assert survivor.json()["feature_version"]
    assert displayed["feature_version"] is None


@pytest.mark.parametrize("limit", [3, 4])
async def test_only_unique_rows_get_versions_even_when_a_twin_is_off_page(
    client: AsyncClient, admin_auth_header: dict, repeating, limit
):
    response = await client.get(
        f"/datasets/{repeating.id}/rows/",
        headers=admin_auth_header,
        params={
            "sort": "name",
            "order": "desc",
            "limit": limit,
            "with_feature_versions": True,
        },
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert [row["gid"] for row in page["rows"]] == [2, 3, 1, 1][:limit]
    versions = []
    for gid in ("2", "3"):
        read = await client.get(_url(repeating, gid), headers=admin_auth_header)
        assert read.status_code == 200, read.text
        versions.append(read.json()["feature_version"])
    assert all(versions) and versions[0] != versions[1]
    assert page["feature_versions"] == versions + [None] * (limit - 2)


async def test_a_view_versions_geometry_changes(
    client: AsyncClient, admin_auth_header: dict, unique
):
    url = _url(unique, "1")
    read = await client.get(url, headers=admin_auth_header)
    assert read.status_code == 200, read.text
    version = read.json()["feature_version"]
    assert version
    params = {"expected_feature_version": version}

    edit = await client.patch(
        url, headers=admin_auth_header, params=params, json={"geometry": _POINT}
    )
    assert edit.status_code == 200, edit.text
    assert edit.json()["feature_version"] != version
    stale = await client.delete(url, headers=admin_auth_header, params=params)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "feature_changed"


async def test_a_view_with_unique_gids_accepts_feature_writes(
    client: AsyncClient, admin_auth_header: dict, test_db_session, unique
):
    created = await client.post(
        _url(unique),
        json={"type": "Feature", "geometry": _POINT, "properties": {"name": "New"}},
        headers=admin_auth_header,
    )
    assert created.status_code == 201, created.text
    assert created.json()["id"] == len(_ROWS) + 1

    patched = await client.patch(
        _url(unique, "1"),
        json={"properties": {"name": "Changed"}},
        headers=admin_auth_header,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["properties"]["name"] == "Changed"

    replaced = await client.put(
        _url(unique, "2"),
        json={"geometry": _POINT, "properties": {"name": "Replaced"}},
        headers=admin_auth_header,
    )
    assert replaced.status_code == 200, replaced.text

    deleted = await client.delete(_url(unique, "3"), headers=admin_auth_header)
    assert deleted.status_code == 204, deleted.text

    batch = await client.post(
        _url(unique, "delete/"), json={"gids": [4]}, headers=admin_auth_header
    )
    assert batch.status_code == 200, batch.text
    assert batch.json()["deleted"] == 1

    assert await _base_rows(test_db_session, unique) == [
        (1, 1, "Changed", "POINT(0 0)"),
        (2, 1, "Replaced", "POINT(5 5)"),
        (5, None, "New", "POINT(5 5)"),
    ]
    count, _ = await _catalog_state(test_db_session, unique)
    assert count == len(_ROWS) - 1


@pytest.fixture
async def loose_table(client: AsyncClient, test_db_session):
    """A dataset over a plain table whose gid has no unique constraint."""
    table = f"test_gidk_{uuid.uuid4().hex[:8]}"
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table} (gid INTEGER DEFAULT 100, "
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), name TEXT)"
        )
    )
    dataset = await _cataloged(test_db_session, table, _COLUMNS, 0)
    record_id = dataset.record_id
    yield dataset
    await test_db_session.rollback()
    await test_db_session.execute(
        text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
    )
    await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table}"))
    await test_db_session.commit()


@pytest.mark.parametrize("edited", [False, True])
async def test_a_keyed_create_sent_again_onto_a_repeated_gid_changes_nothing(
    client: AsyncClient, admin_auth_header: dict, test_db_session, loose_table, edited
):
    def keyed(attempt: int):
        return client.post(
            _url(loose_table),
            json={"type": "Feature", "geometry": _POINT, "properties": {"name": "K"}},
            headers={
                **admin_auth_header,
                "Idempotency-Key": "repeat-key",
                "Idempotency-Attempt": str(attempt),
            },
        )

    first = await keyed(1)
    assert first.status_code == 201, first.text
    assert first.json()["id"] == 100
    if edited:
        changed = await client.patch(
            _url(loose_table, "100"),
            headers=admin_auth_header,
            json={"properties": {"name": "Edited"}},
        )
        assert changed.status_code == 200, changed.text
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{loose_table.table_name} "  # noqa: S608
            "(gid, geom, geom_4326, name) VALUES (100, "
            "ST_SetSRID(ST_MakePoint(9, 9), 4326), "
            "ST_SetSRID(ST_MakePoint(9, 9), 4326), 'Twin')"
        )
    )
    await test_db_session.commit()
    rows_sql = text(
        f"SELECT gid, name, ST_AsText(geom) FROM data.{loose_table.table_name} "  # noqa: S608
        "ORDER BY name"
    )
    rows_before = (await test_db_session.execute(rows_sql)).all()
    state_before = await _catalog_state(test_db_session, loose_table)

    resp = await keyed(2)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == FEATURE_IDS_REPEAT
    assert (await test_db_session.execute(rows_sql)).all() == rows_before
    assert await _catalog_state(test_db_session, loose_table) == state_before


@pytest.fixture
async def trigger_deleted(client: AsyncClient, test_db_session):
    """A repeating view whose INSTEAD OF DELETE trigger deletes every base row with the gid.

    It returns the old row only when it deleted something, so a second call
    for the same gid reports nothing.
    """
    async for dataset in _view_dataset(test_db_session, "shared_gid", None):
        view, base = dataset.table_name, dataset.base_table
        await test_db_session.execute(
            text(
                f"CREATE FUNCTION data.{view}_del() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                f"DELETE FROM data.{base} WHERE shared_gid = OLD.gid; "
                "IF FOUND THEN RETURN OLD; END IF; RETURN NULL; END $$"
            )
        )
        await test_db_session.execute(
            text(
                f"CREATE TRIGGER del INSTEAD OF DELETE ON data.{view} "
                f"FOR EACH ROW EXECUTE FUNCTION data.{view}_del()"
            )
        )
        await test_db_session.commit()
        yield dataset
        await test_db_session.rollback()
        await test_db_session.execute(text(f"DROP VIEW IF EXISTS data.{view}"))
        await test_db_session.execute(
            text(f"DROP FUNCTION IF EXISTS data.{view}_del()")
        )
        await test_db_session.commit()


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [("DELETE", "1", None), ("POST", "delete/", {"gids": [2, 1]})],
)
async def test_a_trigger_view_keeps_both_rows_of_a_repeated_gid(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    trigger_deleted,
    method,
    suffix,
    body,
):
    before = await _snapshot(test_db_session, trigger_deleted)

    resp = await client.request(
        method, _url(trigger_deleted, suffix), json=body, headers=admin_auth_header
    )

    await _assert_refused_unchanged(
        resp, test_db_session, trigger_deleted, before, FEATURE_IDS_REPEAT
    )


@pytest.fixture
async def counted(client: AsyncClient, test_db_session):
    """A repeating view whose base table bumps a sequence on every row update or delete.

    A sequence keeps its value through a rollback, so it records a trigger
    firing for a write that was later refused.
    """
    async for dataset in _view_dataset(test_db_session, "shared_gid", None):
        view, base = dataset.table_name, dataset.base_table
        await test_db_session.execute(text(f"CREATE SEQUENCE data.{base}_fires"))
        await test_db_session.execute(
            text(
                f"CREATE FUNCTION data.{base}_fire() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                f"PERFORM nextval('data.{base}_fires'); "
                "RETURN COALESCE(NEW, OLD); END $$"
            )
        )
        await test_db_session.execute(
            text(
                f"CREATE TRIGGER fire BEFORE UPDATE OR DELETE ON data.{base} "
                f"FOR EACH ROW EXECUTE FUNCTION data.{base}_fire()"
            )
        )
        await test_db_session.commit()
        yield dataset
        await test_db_session.rollback()
        await test_db_session.execute(text(f"DROP VIEW IF EXISTS data.{view}"))
        await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{base}"))
        await test_db_session.execute(
            text(f"DROP FUNCTION IF EXISTS data.{base}_fire()")
        )
        await test_db_session.execute(
            text(f"DROP SEQUENCE IF EXISTS data.{base}_fires")
        )
        await test_db_session.commit()


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("PATCH", {"properties": {"name": "Changed"}}),
        ("PUT", {"geometry": _POINT, "properties": {"name": "Changed"}}),
        ("DELETE", None),
    ],
)
async def test_a_refused_write_fires_no_base_table_trigger(
    client: AsyncClient, admin_auth_header: dict, test_db_session, counted, method, body
):
    before = await _snapshot(test_db_session, counted)

    resp = await client.request(
        method, _url(counted, "1"), json=body, headers=admin_auth_header
    )

    await _assert_refused_unchanged(
        resp, test_db_session, counted, before, FEATURE_IDS_REPEAT
    )
    fired = await test_db_session.scalar(
        text(f"SELECT is_called FROM data.{counted.base_table}_fires")
    )
    assert fired is False


@pytest.mark.parametrize(
    ("gids", "status_code"), [([1], 409), ([1, 2], 409), ([1, 99], 404)]
)
async def test_a_refused_batch_delete_fires_no_base_table_trigger(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    counted,
    gids,
    status_code,
):
    before = await _snapshot(test_db_session, counted)

    resp = await client.post(
        _url(counted, "delete/"), json={"gids": gids}, headers=admin_auth_header
    )

    assert resp.status_code == status_code, resp.text
    assert await _snapshot(test_db_session, counted) == before
    fired = await test_db_session.scalar(
        text(f"SELECT is_called FROM data.{counted.base_table}_fires")
    )
    assert fired is False


async def test_a_missing_gid_wins_over_a_repeated_one_in_a_batch(
    client: AsyncClient, admin_auth_header: dict, test_db_session, repeating
):
    before = await _snapshot(test_db_session, repeating)

    resp = await client.post(
        _url(repeating, "delete/"),
        json={"gids": [1, 1, 99]},
        headers=admin_auth_header,
    )

    assert resp.status_code == 404, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "feature_not_found"
    assert detail["gids"] == [99]
    assert await _base_rows(test_db_session, repeating) == before[0]
    assert await _catalog_state(test_db_session, repeating) == before[1]


async def test_a_repeated_gid_listed_twice_is_named_once(
    client: AsyncClient, admin_auth_header: dict, test_db_session, repeating
):
    before = await _snapshot(test_db_session, repeating)

    resp = await client.post(
        _url(repeating, "delete/"), json={"gids": [1, 1]}, headers=admin_auth_header
    )

    await _assert_refused_unchanged(
        resp, test_db_session, repeating, before, FEATURE_IDS_REPEAT
    )
    assert resp.json()["detail"]["gids"] == [1]


async def test_a_flagged_dataset_refuses_a_create_dry_run(
    client: AsyncClient, admin_auth_header: dict, test_db_session, flagged
):
    resp = await client.post(
        _url(flagged, "dry-run/"),
        json={"type": "Feature", "geometry": _POINT, "properties": {}},
        headers=admin_auth_header,
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == FEATURE_IDS_REPEAT
