"""Conditional feature edits compare the row as it stands after any lock wait."""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import text

import app.core.db as db_module
from app.modules.catalog.features.idempotency import current_table_oid
from app.modules.catalog.features.versions import current_feature_version
from tests.lock_wait import await_lock_wait_query
from tests.test_features_batch_delete import (
    POINTS,
    _add_points,
    _catalog_state,
    _drop_layer,
    _gids,
    _layer,
)


def test_versions_preserve_python_sdk_positional_arguments(monkeypatch):
    sdk = Path(__file__).resolve().parents[2] / "sdks" / "python"
    if not sdk.is_dir():
        pytest.skip("sdks/python is not available")
    monkeypatch.syspath_prepend(sdk)
    from geolens import models
    from geolens.types import UNSET

    page = models.DatasetRowsResponse([], [], 0, UNSET, None, [], None, "123")
    assert page.table_id == "123"
    for model in (
        models.ReplaceSingleFeatureDatasetsDatasetIdFeaturesGidPutGeoJSONFeature,
        models.PatchSingleFeatureDatasetsDatasetIdFeaturesGidPatchGeoJSONFeature,
    ):
        properties = model.from_dict({"id": 1, "properties": {}}).properties
        edit = model(1, properties, "Feature", None, "123", 42)
        assert edit.tile_cache_version == 42


@pytest.fixture
async def layer(client, admin_auth_header, test_db_session):
    dataset = await _layer(test_db_session)
    try:
        gids = await _add_points(client, admin_auth_header, dataset)
        yield dataset, gids
    finally:
        await _drop_layer(test_db_session, dataset)


async def _read(client, headers, dataset, gid):
    response = await client.get(
        f"/datasets/{dataset.id}/features/{gid}", headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def _changed(response):
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "feature_changed"


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
async def test_stale_edit_or_delete_preserves_the_newer_row(
    client, admin_auth_header, test_db_session, layer, method
):
    dataset, gids = layer
    gid = gids[0]
    url = f"/datasets/{dataset.id}/features/{gid}"
    old = await _read(client, admin_auth_header, dataset, gid)
    newer = await client.patch(
        url,
        headers=admin_auth_header,
        json={"geometry": POINTS[1]}
        if method == "PATCH"
        else {"properties": {"name": "first"}},
    )
    assert newer.status_code == 200, newer.text
    before = await _catalog_state(test_db_session, dataset)
    response = await client.request(
        method,
        url,
        headers=admin_auth_header,
        params={
            "table_id": old["table_id"],
            "expected_feature_version": old["feature_version"],
        },
        json=None
        if method == "DELETE"
        else {"geometry": POINTS[2], "properties": {"name": "late"}},
    )
    _changed(response)
    current = await _read(client, admin_auth_header, dataset, gid)
    assert current["properties"] == newer.json()["properties"]
    assert current["geometry"] == newer.json()["geometry"]
    assert await _catalog_state(test_db_session, dataset) == before


async def test_sorted_page_tokens_follow_rows_and_chain_across_writes(
    client, admin_auth_header, layer
):
    dataset, gids = layer
    response = await client.get(
        f"/datasets/{dataset.id}/rows/",
        headers=admin_auth_header,
        params={"sort": "name", "order": "desc", "with_feature_versions": True},
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert [row["gid"] for row in page["rows"]] == gids[::-1]
    tokens = dict(zip(gids[::-1], page["feature_versions"], strict=True))
    assert len(set(tokens.values())) == len(gids)
    url = f"/datasets/{dataset.id}/features"
    for gid in gids[:2]:
        token = tokens[gid]
        assert (
            token
            == (await _read(client, admin_auth_header, dataset, gid))["feature_version"]
        )
        for method in ("PUT", "PATCH"):
            write = await client.request(
                method,
                f"{url}/{gid}",
                headers=admin_auth_header,
                params={"expected_feature_version": token},
                json={"geometry": POINTS[3], "properties": {"name": method}},
            )
            assert write.status_code == 200, write.text
            updated = write.json()["feature_version"]
            assert updated and updated != token
            token = updated
            assert (
                token
                == (await _read(client, admin_auth_header, dataset, gid))[
                    "feature_version"
                ]
            )
        delete = await client.delete(
            f"{url}/{gid}",
            headers=admin_auth_header,
            params={"expected_feature_version": token},
        )
        assert delete.status_code == 204, delete.text


async def test_versions_require_an_editable_read(
    client, admin_auth_header, editor_auth_header, layer
):
    dataset, gids = layer
    url = f"/datasets/{dataset.id}/rows/"
    for headers, params in (
        (admin_auth_header, {}),
        (editor_auth_header, {"with_feature_versions": True}),
        ({}, {"with_feature_versions": True}),
    ):
        page = await client.get(url, headers=headers, params=params)
        assert page.status_code == 200, page.text
        assert page.json()["feature_versions"] is None
    assert (await _read(client, editor_auth_header, dataset, gids[0]))[
        "feature_version"
    ] is None


_JOIN_VIEW = "VIEW {name} AS SELECT b.* FROM {base} b JOIN (SELECT 1) one ON true"
_MATERIALIZED_VIEW = "MATERIALIZED VIEW {name} AS SELECT * FROM {base}"
_PLAIN_VIEW = "VIEW {name} AS SELECT * FROM {base}"


async def _put_a_relation_over(session, dataset, relation: str, trigger: str = ""):
    """Rename the layer's table and give the dataset ``relation`` instead."""
    name = f"data.{dataset.table_name}"
    base = f"{name}_base"
    await session.execute(
        text(f"ALTER TABLE {name} RENAME TO {dataset.table_name}_base")
    )
    await session.execute(text("CREATE " + relation.format(name=name, base=base)))
    if trigger:
        await session.execute(
            text(
                f"CREATE FUNCTION {base}_edit() RETURNS trigger LANGUAGE plpgsql "
                "AS 'BEGIN RETURN OLD; END'"
            )
        )
        await session.execute(
            text(
                f"CREATE TRIGGER edit INSTEAD OF {trigger} ON {name} "
                f"FOR EACH ROW EXECUTE FUNCTION {base}_edit()"
            )
        )
    await session.commit()
    return base


async def _put_the_table_back(session, dataset, base: str) -> None:
    kind = await session.scalar(
        text("SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:name)"),
        {"name": f"data.{dataset.table_name}"},
    )
    drop = "MATERIALIZED VIEW" if kind == "m" else "VIEW"
    await session.execute(text(f"DROP {drop} data.{dataset.table_name}"))
    await session.execute(text(f"DROP FUNCTION IF EXISTS {base}_edit()"))
    await session.execute(text(f"ALTER TABLE {base} RENAME TO {dataset.table_name}"))
    await session.commit()


@pytest.mark.parametrize(
    ("relation", "trigger", "versioned"),
    [
        (_JOIN_VIEW, "", False),
        (_MATERIALIZED_VIEW, "", False),
        (_PLAIN_VIEW, "", True),
        (_JOIN_VIEW, "UPDATE", True),
        (_JOIN_VIEW, "DELETE", True),
        (_JOIN_VIEW, "INSERT", False),
    ],
)
async def test_only_an_editable_relation_has_versions(
    client, admin_auth_header, test_db_session, layer, relation, trigger, versioned
):
    dataset, gids = layer
    base = await _put_a_relation_over(test_db_session, dataset, relation, trigger)
    try:
        page = await client.get(
            f"/datasets/{dataset.id}/rows/",
            headers=admin_auth_header,
            params={"with_feature_versions": True},
        )
        assert page.status_code == 200, page.text
        assert len(page.json()["rows"]) == len(gids)
        one = await _read(client, admin_auth_header, dataset, gids[0])
        if versioned:
            assert all(page.json()["feature_versions"])
            assert one["feature_version"]
        else:
            assert page.json()["feature_versions"] is None
            assert one["feature_version"] is None
    finally:
        await _put_the_table_back(test_db_session, dataset, base)


@pytest.mark.parametrize("relation", [_JOIN_VIEW, _MATERIALIZED_VIEW])
@pytest.mark.parametrize("version", [None, "from-an-earlier-table"])
@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
async def test_an_edit_through_a_read_only_view_is_refused_clearly(
    client, admin_auth_header, test_db_session, layer, relation, version, method
):
    dataset, gids = layer
    base = await _put_a_relation_over(test_db_session, dataset, relation)
    try:
        response = await client.request(
            method,
            f"/datasets/{dataset.id}/features/{gids[0]}",
            headers=admin_auth_header,
            params={"expected_feature_version": version} if version else {},
            json=None
            if method == "DELETE"
            else {"geometry": POINTS[3], "properties": {"name": "changed"}},
        )
        if version and response.status_code == 409:
            _changed(response)
        else:
            assert response.status_code == 400, response.text
            assert "doesn't accept this edit" in response.text
        kept = await _read(client, admin_auth_header, dataset, gids[0])
        assert kept["properties"]["name"] == "0"
    finally:
        await _put_the_table_back(test_db_session, dataset, base)


async def test_a_computed_column_of_a_view_is_refused_clearly(
    client, admin_auth_header, test_db_session, layer
):
    dataset, gids = layer
    base = await _put_a_relation_over(
        test_db_session,
        dataset,
        "VIEW {name} AS SELECT gid, upper(name) AS name, geom, geom_4326 FROM {base}",
    )
    try:
        version = (await _read(client, admin_auth_header, dataset, gids[0]))[
            "feature_version"
        ]
        assert version
        response = await client.patch(
            f"/datasets/{dataset.id}/features/{gids[0]}",
            headers=admin_auth_header,
            params={"expected_feature_version": version},
            json={"properties": {"name": "changed"}},
        )
        assert response.status_code == 400, response.text
        assert "doesn't accept this edit" in response.text
    finally:
        await _put_the_table_back(test_db_session, dataset, base)


async def test_a_role_with_column_grants_alone_reads_no_version(test_db_session, layer):
    dataset, gids = layer
    session = test_db_session
    table = f'data."{dataset.table_name}"'
    oid = await current_table_oid(session, dataset.table_name)
    await session.execute(text(f"REVOKE ALL ON {table} FROM geolens_reader"))
    await session.execute(
        text(f"GRANT SELECT (gid, name) ON {table} TO geolens_reader")
    )
    await session.execute(text("SET LOCAL ROLE geolens_reader"))
    await session.execute(text(f"SELECT gid, name FROM {table}"))
    assert await current_feature_version(session, dataset, oid, gids[0]) is None

    await session.execute(text("RESET ROLE"))
    await session.execute(text(f"GRANT SELECT ON {table} TO geolens_reader"))
    await session.execute(text("SET LOCAL ROLE geolens_reader"))
    assert await current_feature_version(session, dataset, oid, gids[0])
    await session.execute(text("RESET ROLE"))


@pytest.mark.parametrize(
    "gids,tokens",
    [([1, 2], ["a"]), ([1, 1], ["a", "b"]), ([1], [""]), ([1, 2], ["a", None])],
)
async def test_batch_rejects_ambiguous_versions(
    client, admin_auth_header, test_db_session, layer, gids, tokens
):
    dataset, original = layer
    response = await client.post(
        f"/datasets/{dataset.id}/features/delete/",
        headers=admin_auth_header,
        json={"gids": gids, "expected_feature_versions": tokens},
    )
    assert response.status_code == 422, response.text
    assert await _gids(test_db_session, dataset) == original


async def test_batch_checks_every_row_before_deleting(
    client, admin_auth_header, test_db_session, layer
):
    dataset, gids = layer
    url = f"/datasets/{dataset.id}/features"
    wanted = gids[2::-1]
    tokens = [
        (await _read(client, admin_auth_header, dataset, gid))["feature_version"]
        for gid in wanted
    ]

    async def remove(versions):
        return await client.post(
            f"{url}/delete/",
            headers=admin_auth_header,
            json={"gids": wanted, "expected_feature_versions": versions},
        )

    _changed(await remove(tokens[::-1]))
    update = await client.patch(
        f"{url}/{wanted[-1]}",
        headers=admin_auth_header,
        json={"properties": {"name": "winner"}},
    )
    assert update.status_code == 200, update.text
    before = await _catalog_state(test_db_session, dataset)
    _changed(await remove(tokens))
    assert await _gids(test_db_session, dataset) == gids
    assert await _catalog_state(test_db_session, dataset) == before
    tokens[-1] = update.json()["feature_version"]
    response = await remove(tokens)
    assert response.status_code == 200, response.text
    assert await _gids(test_db_session, dataset) == gids[3:]


async def test_edit_compares_version_after_waiting_for_the_row(
    client, admin_auth_header, layer
):
    dataset, gids = layer
    gid = gids[0]
    old = await _read(client, admin_auth_header, dataset, gid)
    async with db_module.async_session() as first:
        pid = await first.scalar(text("SELECT pg_backend_pid()"))
        await first.execute(
            text(
                f"UPDATE data.{dataset.table_name} SET name = 'first' WHERE gid = :gid"
            ),
            {"gid": gid},
        )
        waiting = asyncio.create_task(
            client.patch(
                f"/datasets/{dataset.id}/features/{gid}",
                headers=admin_auth_header,
                params={"expected_feature_version": old["feature_version"]},
                json={"properties": {"name": "second"}},
            )
        )
        try:
            await await_lock_wait_query(blocked_by=pid)
        finally:
            await first.commit()
    _changed(await waiting)
    row = await _read(client, admin_auth_header, dataset, gid)
    assert row["properties"]["name"] == "first"


async def test_only_one_writer_can_use_a_version(client, admin_auth_header, layer):
    dataset, gids = layer
    gid = gids[0]
    old = await _read(client, admin_auth_header, dataset, gid)
    responses = await asyncio.gather(
        *(
            client.patch(
                f"/datasets/{dataset.id}/features/{gid}",
                headers=admin_auth_header,
                params={"expected_feature_version": old["feature_version"]},
                json={"properties": {"name": name}},
            )
            for name in ("one", "two")
        )
    )
    winner, conflict = sorted(responses, key=lambda response: response.status_code)
    assert winner.status_code == 200, winner.text
    _changed(conflict)
    stored = await _read(client, admin_auth_header, dataset, gid)
    assert stored["feature_version"] == winner.json()["feature_version"]
    assert stored["properties"] == winner.json()["properties"]


async def test_editing_disabled_keeps_reads_available_without_versions(
    client, admin_auth_header, layer, monkeypatch
):
    import app.core.persistent_config as pc

    class Disabled:
        async def get(self, _db):
            return False

    dataset, gids = layer
    monkeypatch.setattr(pc, "ENABLE_DATASET_EDITING", Disabled())
    row = await _read(client, admin_auth_header, dataset, gids[0])
    assert row["feature_version"] is None
    page = await client.get(
        f"/datasets/{dataset.id}/rows/",
        params={"with_feature_versions": True},
        headers=admin_auth_header,
    )
    assert page.status_code == 200, page.text
    assert page.json()["feature_versions"] is None


@pytest.mark.parametrize("blocked", ["table", "row"])
async def test_conditional_write_bounds_table_and_row_waits(
    client, admin_auth_header, layer, blocked
):
    dataset, gids = layer
    gid = gids[0]
    before = await _read(client, admin_auth_header, dataset, gid)
    async with db_module.async_session() as holder:
        if blocked == "table":
            await holder.execute(
                text(f"LOCK TABLE data.{dataset.table_name} IN ACCESS EXCLUSIVE MODE")
            )
        else:
            await holder.execute(
                text(
                    f"SELECT gid FROM data.{dataset.table_name} WHERE gid = :gid FOR UPDATE"
                ),
                {"gid": gid},
            )
        write = asyncio.create_task(
            client.patch(
                f"/datasets/{dataset.id}/features/{gid}",
                headers=admin_auth_header,
                params={"expected_feature_version": before["feature_version"]},
                json={"properties": {"name": "blocked"}},
            )
        )
        # test-wait: release the holder even if the database wait limit is missing.
        await asyncio.wait({write}, timeout=8)

    response = await write
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "catalog_lock_conflict"
    assert await _read(client, admin_auth_header, dataset, gid) == before
