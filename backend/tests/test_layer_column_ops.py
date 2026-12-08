"""Integration tests for layer column rename and type alter endpoints."""

from __future__ import annotations

import pytest
from httpx import AsyncClient


async def _create_layer(client: AsyncClient, headers: dict, *, title: str) -> str:
    resp = await client.post(
        "/layers/",
        json={
            "title": title,
            "geometry_type": "Point",
            "columns": [
                {"name": "name", "type": "text"},
                {"name": "value", "type": "text"},
            ],
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.mark.anyio
async def test_rename_column_success(client: AsyncClient, admin_auth_header: dict):
    """PATCH .../columns/{name}/name renames the column and returns the new column list."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Rename Test")

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "amount"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    names = {c["name"] for c in resp.json()["columns"]}
    assert "amount" in names
    assert "value" not in names


@pytest.mark.anyio
async def test_rename_column_to_existing_name_fails(
    client: AsyncClient, admin_auth_header: dict
):
    """Renaming to an existing column name returns 400."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Rename Conflict")

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "name"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 400


@pytest.mark.anyio
async def test_rename_column_preserves_a_dropped_names_metadata(
    client: AsyncClient, admin_auth_header: dict
):
    """A retained name is rejected clearly without losing either column's metadata."""
    dataset_id = await _create_layer(
        client, admin_auth_header, title="Reuse Dropped Column Name"
    )
    inserted = await client.post(
        f"/datasets/{dataset_id}/features/",
        json={
            "geometry": {"type": "Point", "coordinates": [1, 2]},
            "properties": {"name": "preserved", "value": "removed"},
        },
        headers=admin_auth_header,
    )
    assert inserted.status_code == 201, inserted.text
    gid = inserted.json()["id"]

    dropped = await client.delete(
        f"/layers/{dataset_id}/columns/value", headers=admin_auth_header
    )
    assert dropped.status_code == 200, dropped.text
    before = await client.get(
        f"/datasets/{dataset_id}/attributes/",
        params={"include_removed": True},
        headers=admin_auth_header,
    )
    assert before.status_code == 200, before.text
    attributes = {a["field_name"]: a for a in before.json()["attributes"]}
    assert attributes["name"]["is_current"] is True
    assert attributes["value"]["is_current"] is False

    renamed = await client.patch(
        f"/layers/{dataset_id}/columns/name/name",
        json={"new_name": "value"},
        headers=admin_auth_header,
    )
    assert renamed.status_code == 400, renamed.text
    assert "retained metadata" in renamed.json()["detail"]
    assert "different name" in renamed.json()["detail"]

    persisted = await client.get(
        f"/datasets/{dataset_id}/features/{gid}", headers=admin_auth_header
    )
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["properties"] == {"name": "preserved"}
    after = await client.get(
        f"/datasets/{dataset_id}/attributes/",
        params={"include_removed": True},
        headers=admin_auth_header,
    )
    assert after.status_code == 200, after.text
    assert after.json() == before.json()


@pytest.mark.anyio
async def test_rename_column_reserved_rejected(
    client: AsyncClient, admin_auth_header: dict
):
    """Renaming to a reserved column name returns 422 (Pydantic validation)."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Reserved Test")

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "geom"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_alter_column_type_success(client: AsyncClient, admin_auth_header: dict):
    """PATCH .../columns/{name}/type changes the type when no rows exist."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Type Alter Test")

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/type",
        json={"new_type": "integer"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    cols = {c["name"]: c for c in resp.json()["columns"]}
    assert cols["value"]["type"].lower().startswith("int")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("column_type", "value", "next_value"),
    [
        ("date", "2026-09-12", "2026-09-13"),
        ("timestamp", "2026-09-12T10:30:00+00:00", "2026-09-13T11:45:00+00:00"),
    ],
)
async def test_feature_temporal_column_round_trips(
    client: AsyncClient,
    admin_auth_header: dict,
    column_type: str,
    value: str,
    next_value: str,
):
    """JSON temporal values must remain writable after a supported column cast."""
    dataset_id = await _create_layer(
        client, admin_auth_header, title=f"Temporal Edit {column_type}"
    )
    changed = await client.patch(
        f"/layers/{dataset_id}/columns/value/type",
        json={"new_type": column_type},
        headers=admin_auth_header,
    )
    assert changed.status_code == 200, changed.text
    inserted = await client.post(
        f"/datasets/{dataset_id}/features/",
        json={
            "geometry": {"type": "Point", "coordinates": [1, 2]},
            "properties": {"value": value},
        },
        headers=admin_auth_header,
    )
    assert inserted.status_code == 201, inserted.text
    assert inserted.json()["properties"]["value"] == value
    feature_url = f"/datasets/{dataset_id}/features/{inserted.json()['id']}"
    for method in ("PATCH", "PUT"):
        updated = await client.request(
            method,
            feature_url,
            json={
                "geometry": {"type": "Point", "coordinates": [2, 3]},
                "properties": {"value": next_value},
            },
            headers=admin_auth_header,
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["properties"]["value"] == next_value

    invalid = await client.patch(
        feature_url,
        json={"properties": {"name": "partial", "value": "not-a-date"}},
        headers=admin_auth_header,
    )
    assert invalid.status_code == 400, invalid.text
    persisted = await client.get(feature_url, headers=admin_auth_header)
    assert persisted.json()["properties"] == {"name": None, "value": next_value}

    cleared = await client.patch(
        feature_url, json={"properties": {"value": None}}, headers=admin_auth_header
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["properties"]["value"] is None


@pytest.mark.anyio
async def test_alter_column_type_invalid_type(
    client: AsyncClient, admin_auth_header: dict
):
    """Unknown type returns 422 (Pydantic validation)."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Bad Type")

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/type",
        json={"new_type": "bytea"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_rename_column_viewer_forbidden(
    client: AsyncClient, admin_auth_header: dict, viewer_auth_header: dict
):
    """Viewer cannot rename columns (403)."""
    dataset_id = await _create_layer(
        client, admin_auth_header, title="Viewer Rename Block"
    )

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "amount"},
        headers=viewer_auth_header,
    )
    assert resp.status_code == 403


@pytest.mark.anyio
async def test_column_ddl_invalidates_tile_cache(
    client: AsyncClient, admin_auth_header: dict, monkeypatch
):
    """Every column DDL op purges the layer's cached tiles."""
    from unittest.mock import AsyncMock, MagicMock

    import app.modules.catalog.layers.router as layers_router

    mock_cache = MagicMock()
    mock_cache.invalidate_table = AsyncMock()
    monkeypatch.setattr(layers_router, "get_tile_cache", lambda: mock_cache)

    dataset_id = await _create_layer(client, admin_auth_header, title="Tile Purge Test")

    ops = [
        client.post(
            f"/layers/{dataset_id}/columns/",
            json={"column": {"name": "extra", "type": "text"}},
            headers=admin_auth_header,
        ),
        client.patch(
            f"/layers/{dataset_id}/columns/extra/name",
            json={"new_name": "extra2"},
            headers=admin_auth_header,
        ),
        client.patch(
            f"/layers/{dataset_id}/columns/value/type",
            json={"new_type": "integer"},
            headers=admin_auth_header,
        ),
        client.delete(
            f"/layers/{dataset_id}/columns/extra2",
            headers=admin_auth_header,
        ),
    ]
    for op in ops:
        resp = await op
        assert resp.status_code in (200, 201, 204), resp.text

    assert mock_cache.invalidate_table.await_count == 4


@pytest.mark.anyio
async def test_drop_readd_drop_same_column(
    client: AsyncClient, admin_auth_header: dict
):
    """Dropping a re-added column must not 500 on the
    historical AttributeMetadata row left by the first drop."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Drop Readd Test")

    for step in range(2):
        resp = await client.post(
            f"/layers/{dataset_id}/columns/",
            json={"column": {"name": "flaky", "type": "text"}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201, f"add #{step}: {resp.text}"
        resp = await client.delete(
            f"/layers/{dataset_id}/columns/flaky",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, f"drop #{step}: {resp.text}"


@pytest.mark.anyio
async def test_column_references_counts_saved_maps(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """The references probe counts maps whose layer config
    mentions the column, so the schema editor can warn before rename/drop."""
    import uuid as _uuid

    from app.modules.catalog.datasets.domain.models import Dataset
    from app.modules.catalog.maps.models import Map, MapLayer
    from tests.factories import get_user_id

    dataset_id = await _create_layer(client, admin_auth_header, title="Refs Test")

    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await test_db_session.get(Dataset, _uuid.UUID(dataset_id))
    map_obj = Map(
        name=f"Refs Map {_uuid.uuid4().hex[:6]}",
        visibility="private",
        created_by=admin_id,
    )
    test_db_session.add(map_obj)
    await test_db_session.flush()
    test_db_session.add(
        MapLayer(
            map_id=map_obj.id,
            dataset_id=dataset.id,
            sort_order=0,
            style_config={"column": "value", "type": "categorical"},
        )
    )
    await test_db_session.commit()

    referenced = await client.get(
        f"/layers/{dataset_id}/columns/value/references",
        headers=admin_auth_header,
    )
    assert referenced.status_code == 200, referenced.text
    assert referenced.json()["map_count"] == 1

    unreferenced = await client.get(
        f"/layers/{dataset_id}/columns/name/references",
        headers=admin_auth_header,
    )
    assert unreferenced.status_code == 200
    assert unreferenced.json()["map_count"] == 0


@pytest.mark.anyio
async def test_reserved_word_column_full_ddl_lifecycle(
    client: AsyncClient, admin_auth_header: dict
):
    """SQL reserved words as column names (desc, order — routine
    ogr2ogr output from DBF fields) must survive every DDL op and the
    distinct-values probe; unquoted interpolation used to raise syntax errors."""
    dataset_id = await _create_layer(
        client, admin_auth_header, title="Reserved Word DDL"
    )

    resp = await client.post(
        f"/layers/{dataset_id}/columns/",
        json={"column": {"name": "desc", "type": "text"}},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text
    assert "desc" in {c["name"] for c in resp.json()["columns"]}

    resp = await client.get(
        f"/datasets/{dataset_id}/columns/desc/values/",
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/desc/type",
        json={"new_type": "integer"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/desc/name",
        json={"new_name": "order"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert "order" in {c["name"] for c in resp.json()["columns"]}

    resp = await client.delete(
        f"/layers/{dataset_id}/columns/order",
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert "order" not in {c["name"] for c in resp.json()["columns"]}


@pytest.mark.anyio
async def test_column_ddl_recomputes_quality_detail(
    client: AsyncClient, admin_auth_header: dict
):
    """Column DDL recomputes the stored quality score like
    reupload does; it used to stay stale until the next reupload."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Quality Refresh")

    before = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert before.status_code == 200
    computed_before = before.json()["quality_detail"]["computed_at"]

    resp = await client.post(
        f"/layers/{dataset_id}/columns/",
        json={"column": {"name": "extra", "type": "text"}},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text

    after = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert after.status_code == 200
    computed_after = after.json()["quality_detail"]["computed_at"]
    assert computed_after > computed_before


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
async def test_timestamp_writes_preserve_offsets_and_reject_ambiguous_local_time(
    client: AsyncClient, admin_auth_header: dict, method: str
):
    dataset_id = await _create_layer(
        client, admin_auth_header, title=f"Offset {method}"
    )
    changed = await client.patch(
        f"/layers/{dataset_id}/columns/value/type",
        json={"new_type": "timestamp"},
        headers=admin_auth_header,
    )
    assert changed.status_code == 200, changed.text
    collection_url = f"/datasets/{dataset_id}/features/"
    body = {
        "geometry": {"type": "Point", "coordinates": [1, 2]},
        "properties": {"value": "2026-09-12T10:30:00-04:00"},
    }
    created = await client.post(collection_url, json=body, headers=admin_auth_header)
    assert created.status_code == 201, created.text
    feature_url = f"{collection_url}{created.json()['id']}"
    url = collection_url if method == "POST" else feature_url
    accepted = await client.request(method, url, json=body, headers=admin_auth_header)
    assert accepted.status_code == (201 if method == "POST" else 200), accepted.text
    assert accepted.json()["properties"]["value"] == "2026-09-12T14:30:00+00:00"

    body["properties"] = {"name": "must not persist", "value": "2026-09-12T10:30"}
    denied = await client.request(method, url, json=body, headers=admin_auth_header)
    assert denied.status_code == 400, denied.text
    assert "timezone offset" in denied.json()["detail"]
    persisted = await client.get(feature_url, headers=admin_auth_header)
    assert persisted.json()["properties"]["value"] == "2026-09-12T14:30:00+00:00"
    assert persisted.json()["properties"]["name"] is None


@pytest.mark.anyio
async def test_column_edits_keep_the_source_names_of_imported_columns(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    import uuid

    from sqlalchemy import update

    from app.modules.catalog.datasets.domain.models import Dataset

    dataset_id = await _create_layer(client, admin_auth_header, title="Source Names")
    await test_db_session.execute(
        update(Dataset)
        .where(Dataset.id == uuid.UUID(dataset_id))
        .values(
            column_info=[
                {"name": "name", "type": "text", "source_name": "Name"},
                {"name": "value", "type": "text", "source_name": "VALUE 1"},
            ]
        )
    )
    await test_db_session.commit()

    async def source_names() -> dict[str, str | None]:
        body = (
            await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
        ).json()
        return {c["name"]: c["source_name"] for c in body["column_info"]}

    added = await client.post(
        f"/layers/{dataset_id}/columns/",
        json={"column": {"name": "extra", "type": "text"}},
        headers=admin_auth_header,
    )
    assert added.status_code in (200, 201), added.text
    assert await source_names() == {
        "name": "Name",
        "value": "VALUE 1",
        "extra": None,
    }

    renamed = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "amount"},
        headers=admin_auth_header,
    )
    assert renamed.status_code == 200, renamed.text
    assert (await source_names())["amount"] == "VALUE 1"

    retyped = await client.patch(
        f"/layers/{dataset_id}/columns/amount/type",
        json={"new_type": "integer"},
        headers=admin_auth_header,
    )
    assert retyped.status_code == 200, retyped.text
    dropped = await client.delete(
        f"/layers/{dataset_id}/columns/extra", headers=admin_auth_header
    )
    assert dropped.status_code == 200, dropped.text
    assert await source_names() == {"name": "Name", "amount": "VALUE 1"}


@pytest.mark.anyio
async def test_column_rename_and_drop_follow_the_tile_allowlist(
    client: AsyncClient, admin_auth_header: dict
):
    """A rename moves the tile allowlist entry to the new name; a drop removes it."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Tile Allowlist")
    resp = await client.patch(
        f"/datasets/{dataset_id}",
        json={"tile_columns": ["value", "name"]},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "amount"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    resp = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tile_columns"] == ["amount", "name"]

    resp = await client.delete(
        f"/layers/{dataset_id}/columns/amount", headers=admin_auth_header
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post(
        f"/layers/{dataset_id}/columns/",
        json={"column": {"name": "value", "type": "text"}},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text
    resp = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tile_columns"] == ["name"]


@pytest.mark.anyio
async def test_column_rename_onto_a_listed_name_keeps_the_column_out_of_tiles(
    client: AsyncClient, admin_auth_header: dict
):
    """A column outside the tile allowlist stays outside it when renamed to a listed name."""
    dataset_id = await _create_layer(
        client, admin_auth_header, title="Tile Listed Name"
    )
    resp = await client.patch(
        f"/datasets/{dataset_id}",
        json={"tile_columns": ["name", "amount"]},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "amount"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    resp = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tile_columns"] == ["name"]


@pytest.mark.anyio
async def test_dropping_the_last_listed_column_leaves_an_empty_tile_allowlist(
    client: AsyncClient, admin_auth_header: dict
):
    """Dropping the only listed column leaves ``[]``, which publishes no columns, not None."""
    dataset_id = await _create_layer(
        client, admin_auth_header, title="Tile Last Column"
    )
    resp = await client.patch(
        f"/datasets/{dataset_id}",
        json={"tile_columns": ["value"]},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    resp = await client.delete(
        f"/layers/{dataset_id}/columns/value", headers=admin_auth_header
    )
    assert resp.status_code == 200, resp.text
    resp = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tile_columns"] == []


@pytest.mark.anyio
async def test_conditional_metadata_save_from_before_a_rename_is_refused(
    client: AsyncClient, admin_auth_header: dict
):
    """A rename that moves a tile allowlist entry advances the dataset's updated_at token."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Tile Token")
    resp = await client.patch(
        f"/datasets/{dataset_id}",
        json={"tile_columns": ["value", "name"]},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    token = resp.json()["updated_at"]

    resp = await client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": "amount"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    resp = await client.patch(
        f"/datasets/{dataset_id}",
        json={"tile_columns": ["value", "name"], "expected_updated_at": token},
        headers=admin_auth_header,
    )
    assert resp.status_code == 409, resp.text
    resp = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert resp.json()["tile_columns"] == ["amount", "name"]


@pytest.mark.anyio
async def test_adding_a_column_under_a_listed_name_keeps_it_out_of_tiles(
    client: AsyncClient, admin_auth_header: dict
):
    """A new column whose name the tile allowlist already lists is not published by the add."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Tile Add")
    resp = await client.patch(
        f"/datasets/{dataset_id}",
        json={"tile_columns": ["name", "later"]},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    resp = await client.post(
        f"/layers/{dataset_id}/columns/",
        json={"column": {"name": "later", "type": "text"}},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text
    resp = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert resp.json()["tile_columns"] == ["name"]


@pytest.mark.anyio
async def test_column_rename_moves_the_relationship_joins_on_it(
    client: AsyncClient, admin_auth_header: dict
):
    """Joins on a renamed column, from either end, follow it to the new name and stay unbroken."""
    renamed_id = await _create_layer(client, admin_auth_header, title="Join Renamed")
    other_id = await _create_layer(client, admin_auth_header, title="Join Other")
    for source, target, source_column, target_column in (
        (renamed_id, other_id, "value", "gid"),
        (other_id, renamed_id, "name", "value"),
    ):
        resp = await client.post(
            f"/datasets/{source}/relationships/",
            json={
                "target_dataset_id": target,
                "source_column": source_column,
                "target_column": target_column,
            },
            headers=admin_auth_header,
        )
        assert resp.status_code == 201, resp.text

    resp = await client.patch(
        f"/layers/{renamed_id}/columns/value/name",
        json={"new_name": "amount"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    joins = []
    for dataset_id in (renamed_id, other_id):
        resp = await client.get(
            f"/datasets/{dataset_id}/relationships/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        joins += [
            (r["source_column"], r["target_column"], r["broken"])
            for r in resp.json()["relationships"]
        ]
    assert joins == [("amount", "gid", False), ("name", "amount", False)]


@pytest.mark.anyio
async def test_renames_on_datasets_joined_both_ways_queue_instead_of_deadlocking(
    client: AsyncClient, admin_auth_header: dict, monkeypatch
):
    """Two renames that each move joins on the other's dataset both succeed, whatever the interleaving."""
    import asyncio

    import app.core.db as db_module
    from sqlalchemy import select, text
    from sqlalchemy.orm import joinedload

    from app.modules.catalog.datasets.domain.models import Dataset
    from app.modules.catalog.layers import service as layer_service
    from app.modules.catalog.layers.service import rename_column

    bounded = layer_service.bounded_row_lock

    async def _unbounded(session, stmt, **kwargs):
        # The follower waits however long the leader takes; a deadlock still
        # ends one of them, since Postgres detects it whatever lock_timeout is.
        return await bounded(session, stmt, **{**kwargs, "lock_timeout": "0"})

    monkeypatch.setattr(layer_service, "bounded_row_lock", _unbounded)

    first_id = await _create_layer(client, admin_auth_header, title="Both Ways A")
    second_id = await _create_layer(client, admin_auth_header, title="Both Ways B")
    for source, target, source_column, target_column in (
        (first_id, second_id, "value", "name"),
        (second_id, first_id, "name", "value"),
    ):
        resp = await client.post(
            f"/datasets/{source}/relationships/",
            json={
                "target_dataset_id": target,
                "source_column": source_column,
                "target_column": target_column,
            },
            headers=admin_auth_header,
        )
        assert resp.status_code == 201, resp.text

    done = {first_id: asyncio.Event(), second_id: asyncio.Event()}
    pids: dict[str, int] = {}

    async def _other_moved_on(other: str) -> None:
        """Wait until the other rename has run its first join statement or is
        blocked on a row lock, so each takes its first rows before either goes on."""
        async with db_module.async_session() as watcher:
            for _ in range(600):
                if done[other].is_set():
                    return
                waiting = other in pids and await watcher.scalar(
                    text(
                        "SELECT wait_event_type = 'Lock' FROM pg_stat_activity "
                        "WHERE pid = :pid"
                    ),
                    {"pid": pids.get(other)},
                )
                if waiting:
                    return
                # test-wait: poll interval until the other rename waits on a lock
                await asyncio.sleep(0.05)
        raise AssertionError("the other rename never reached its join statements")

    async def _rename(dataset_id: str, other: str, column: str, new_name: str):
        async with db_module.async_session() as session:
            pids[dataset_id] = await session.scalar(text("SELECT pg_backend_pid()"))
            dataset = await session.scalar(
                select(Dataset)
                .options(joinedload(Dataset.record))
                .where(Dataset.id == dataset_id)
            )
            execute = session.execute

            async def _execute(statement, *args, **kwargs):
                result = await execute(statement, *args, **kwargs)
                if (
                    "dataset_relationships" in str(statement)
                    and not done[dataset_id].is_set()
                ):
                    done[dataset_id].set()
                    await _other_moved_on(other)
                return result

            session.execute = _execute
            await rename_column(session, dataset, column, new_name)
            await session.commit()

    results = await asyncio.gather(
        _rename(first_id, second_id, "value", "amount"),
        _rename(second_id, first_id, "name", "label"),
        return_exceptions=True,
    )

    assert [r for r in results if isinstance(r, BaseException)] == []
    joins = []
    for dataset_id in (first_id, second_id):
        resp = await client.get(
            f"/datasets/{dataset_id}/relationships/", headers=admin_auth_header
        )
        joins += [
            (r["source_column"], r["target_column"], r["broken"])
            for r in resp.json()["relationships"]
        ]
    assert joins == [("amount", "label", False), ("label", "amount", False)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "columns/", {"column": {"name": "extra", "type": "text"}}),
        ("PATCH", "columns/value/name", {"new_name": "amount"}),
        ("PATCH", "columns/value/type", {"new_type": "integer"}),
        ("DELETE", "columns/value", None),
    ],
)
async def test_column_ddl_gives_up_behind_a_reader(
    client: AsyncClient, admin_auth_header: dict, method: str, path: str, body
):
    """Column DDL behind an open reader answers 409 and leaves the reader and table as they were."""
    import app.core.db as db_module
    from sqlalchemy import select, text

    from app.modules.catalog.datasets.domain.models import Dataset
    from app.platform.extensions import get_catalog_port

    dataset_id = await _create_layer(client, admin_auth_header, title="DDL Lock Wait")
    before = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert before.status_code == 200, before.text

    async with db_module.async_session() as holder:
        table_name = await holder.scalar(
            select(Dataset.table_name).where(Dataset.id == dataset_id)
        )
        # Ends the holder if the DDL waits it out, so a missing bound shows as a
        # change that went through rather than a hung test.
        await holder.execute(
            text("SET LOCAL idle_in_transaction_session_timeout = '60s'")
        )
        read_sql = f"SELECT 1 FROM {get_catalog_port().quote_table(table_name)} LIMIT 1"
        # codeql[py/sql-injection] table name from the catalog row, quoted by quote_table
        await holder.execute(text(read_sql))
        try:
            resp = await client.request(
                method,
                f"/layers/{dataset_id}/{path}",
                json=body,
                headers=admin_auth_header,
            )
            assert resp.status_code == 409, resp.text
            assert resp.json()["code"] == "catalog_lock_conflict"
            assert (await holder.scalar(text("SELECT 1"))) == 1
        finally:
            await holder.rollback()

    after = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    assert after.status_code == 200, after.text
    assert after.json()["column_info"] == before.json()["column_info"]


async def _map_with_layer(test_db_session, dataset_id: str, **map_fields):
    import uuid as _uuid

    from app.modules.catalog.maps.models import Map, MapLayer
    from tests.factories import get_user_id

    admin_id = await get_user_id(test_db_session, "admin")
    map_obj = Map(
        name=f"Refs Map {_uuid.uuid4().hex[:6]}",
        visibility="private",
        created_by=admin_id,
        **map_fields,
    )
    test_db_session.add(map_obj)
    await test_db_session.flush()
    layer = MapLayer(map_id=map_obj.id, dataset_id=_uuid.UUID(dataset_id), sort_order=0)
    test_db_session.add(layer)
    await test_db_session.commit()
    return map_obj, layer


@pytest.mark.anyio
async def test_column_references_counts_dashboard_widgets(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """A dashboard widget on the dataset's layer counts as a reference;
    a widget on some other layer does not."""
    import uuid as _uuid

    dataset_id = await _create_layer(client, admin_auth_header, title="Widget Refs")
    map_obj, layer = await _map_with_layer(test_db_session, dataset_id)
    other_map, other_layer = await _map_with_layer(test_db_session, dataset_id)
    map_obj.dashboard_config = {
        "version": 2,
        "widgets": [
            {
                "id": str(_uuid.uuid4()),
                "type": "indicator",
                "v": 1,
                "layer_id": str(layer.id),
                "config": {"stat": "sum", "column": "value"},
            }
        ],
    }
    other_map.dashboard_config = {
        "version": 2,
        "widgets": [
            {
                "id": str(_uuid.uuid4()),
                "type": "indicator",
                "v": 1,
                "layer_id": str(_uuid.uuid4()),
                "config": {"stat": "sum", "column": "value"},
            }
        ],
    }
    await test_db_session.commit()

    resp = await client.get(
        f"/layers/{dataset_id}/columns/value/references",
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["map_count"] == 1


@pytest.mark.anyio
async def test_column_references_underscore_is_not_a_wildcard(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """A column named ``tag_1`` does not match a map that uses ``tagx1``."""
    resp = await client.post(
        "/layers/",
        json={
            "title": "Underscore Refs",
            "geometry_type": "Point",
            "columns": [
                {"name": "tag_1", "type": "text"},
                {"name": "tagx1", "type": "text"},
            ],
        },
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text
    dataset_id = resp.json()["id"]
    map_obj, layer = await _map_with_layer(test_db_session, dataset_id)
    layer.style_config = {"column": "tagx1"}
    await test_db_session.commit()

    sibling = await client.get(
        f"/layers/{dataset_id}/columns/tagx1/references", headers=admin_auth_header
    )
    probed = await client.get(
        f"/layers/{dataset_id}/columns/tag_1/references", headers=admin_auth_header
    )
    assert sibling.json()["map_count"] == 1
    assert probed.json()["map_count"] == 0


@pytest.mark.anyio
async def test_retype_keeps_an_edited_domain_type_and_follows_an_unedited_one(
    client: AsyncClient, admin_auth_header: dict
):
    dataset_id = await _create_layer(client, admin_auth_header, title="Retype Domain")
    listed = await client.get(
        f"/datasets/{dataset_id}/attributes/", headers=admin_auth_header
    )
    attrs = {a["field_name"]: a["id"] for a in listed.json()["attributes"]}
    edited = await client.patch(
        f"/datasets/{dataset_id}/attributes/{attrs['name']}",
        json={"domain_type": "categorical"},
        headers=admin_auth_header,
    )
    assert edited.status_code == 200, edited.text

    for column in ("name", "value"):
        retyped = await client.patch(
            f"/layers/{dataset_id}/columns/{column}/type",
            json={"new_type": "integer"},
            headers=admin_auth_header,
        )
        assert retyped.status_code == 200, retyped.text

    listed = await client.get(
        f"/datasets/{dataset_id}/attributes/", headers=admin_auth_header
    )
    domains = {a["field_name"]: a["domain_type"] for a in listed.json()["attributes"]}
    assert domains["name"] == "categorical"
    assert domains["value"] == "discrete"
