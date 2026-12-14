"""The cost of importing and sharing a map stays bounded at the layer limit."""

import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.engine import Engine

from app.modules.catalog.datasets.domain.models import Record
from app.modules.catalog.maps.models import Map, MapEditHistoryEvent, MapLayer
from app.modules.embed_tokens.service import create_embed_token

from tests.factories import create_dataset, create_user, get_user_id
from tests.test_map_style_import_layer_visibility import _style
from tests.test_shared_map_embed_scope import _make_public_shared_map


@contextmanager
def _statements():
    reads = []

    def record(conn, cursor, statement, parameters, context, executemany):
        reads.append((statement, cursor.rowcount))

    event.listen(Engine, "after_cursor_execute", record)
    try:
        yield reads
    finally:
        event.remove(Engine, "after_cursor_execute", record)


@pytest.mark.parametrize("distinct", [False, True])
async def test_style_import_batches_layers(
    client, admin_auth_header, test_db_session, distinct
):
    db = test_db_session
    admin = await get_user_id(db, "admin")
    datasets = [
        await create_dataset(db, created_by=admin, geometry_type="Point")
        for _ in range(200 if distinct else 1)
    ]
    await db.execute(
        update(Record)
        .where(Record.id == datasets[0].record_id)
        .values(attribution="Survey")
    )
    await db.commit()
    totals = []
    for size in (1, 10, 50, 200):
        ids = [ds.id for ds in datasets[:size]] if distinct else [datasets[0].id] * size
        style = _style(*ids)
        for layer in style["layers"]:
            layer["type"] = "circle"
        with _statements() as sql:
            response = await client.post(
                "/maps/import", json=style, headers=admin_auth_header
            )
        assert response.status_code == 201, response.text
        saved = response.json()["map"]
        layers = saved["layers"]
        assert [layer["display_name"] for layer in layers] == [
            f"layer-{i}" for i in reversed(range(size))
        ]
        assert layers[-1]["dataset_attribution"] == "Survey"
        assert len({layer["id"] for layer in layers}) == size
        history = await db.scalar(
            select(MapEditHistoryEvent.details).where(
                MapEditHistoryEvent.map_id == uuid.UUID(saved["id"]),
                MapEditHistoryEvent.action == "map.import_style",
            )
        )
        assert history["layer_ids"] == [layer["id"] for layer in reversed(layers)]
        totals.append(
            (
                len(sql),
                sum("count(" in s.lower() for s, _ in sql),
                sum("sample_values" in s for s, _ in sql),
                sum(s.startswith("INSERT INTO catalog.map_layers ") for s, _ in sql),
                sum(s.startswith("UPDATE catalog.maps ") for s, _ in sql),
            )
        )
    assert max(row[0] for row in totals) <= totals[0][0]
    assert all(row[1:] == totals[0][1:] for row in totals)
    assert totals[0][-2] == 1 and totals[0][-1] <= 1


@pytest.mark.parametrize("size", [1, 200])
async def test_shared_map_reads_public_fields_once(
    client, admin_auth_header, test_db_session, size
):
    db = test_db_session
    admin = await get_user_id(db, "admin")
    dataset = await create_dataset(db, created_by=admin)
    map_id, token, _ = await _make_public_shared_map(
        client, admin_auth_header, [str(dataset.id)]
    )
    map_id = uuid.UUID(map_id)
    notes = "x" * 50_000
    await db.execute(
        update(Map).where(Map.id == map_id).values(notes=notes, legend_title="Legend")
    )
    db.add_all(
        MapLayer(map_id=map_id, dataset_id=dataset.id, sort_order=i)
        for i in range(1, size)
    )
    await db.commit()
    with _statements() as sql:
        shared = await client.get(f"/maps/shared/{token}")
    assert shared.status_code == 200, shared.text
    assert len(shared.json()["layers"]) == size
    assert shared.json()["legend_title"] == "Legend"
    assert "notes" not in shared.json() and notes not in shared.text
    note_bytes = sum(count * len(notes) for s, count in sql if "maps.notes" in s)
    assert note_bytes == 0
    assert sum(count for s, count in sql if "maps.legend_title" in s) == 1

    _, embed = await create_embed_token(db, map_id, admin)
    await db.commit()
    headers = {"X-Embed-Token": embed}
    with _statements() as sql:
        scoped = await client.get(f"/maps/shared/{token}", headers=headers)
    assert scoped.status_code == 200, scoped.text
    assert scoped.json() == shared.json()
    assert sum(count for s, count in sql if "map_layers.paint" in s) == size
    assert not any("maps.notes" in s for s, _ in sql)

    await db.execute(update(Map).where(Map.id == map_id).values(visibility="private"))
    await db.commit()
    private = await client.get(f"/maps/shared/{token}", headers=headers)
    assert private.status_code == 404


@pytest.mark.parametrize(
    ("overrides", "status"),
    [({"visibility": "private"}, 403), ({"record_type": "pointcloud_dataset"}, 400)],
)
async def test_failed_style_import_leaves_no_map(
    client, admin_auth_header, test_db_session, overrides, status
):
    db = test_db_session
    admin = await get_user_id(db, "admin")
    editor, _ = await create_user(client, admin_auth_header, "editor")
    first = await create_dataset(db, created_by=admin)
    last = await create_dataset(db, created_by=admin, **overrides)
    style = _style(first.id, last.id)
    response = await client.post("/maps/import", json=style, headers=editor)
    assert response.status_code == status, response.text
    assert await db.scalar(select(Map.id).where(Map.name == style["name"])) is None
    assert (
        await db.scalar(select(MapLayer.id).where(MapLayer.dataset_id == first.id))
        is None
    )


async def test_create_records_the_creators_terrain_without_rereading_the_map(
    client, admin_auth_header, test_db_session
):
    admin = await get_user_id(test_db_session, "admin")
    dem = await create_dataset(test_db_session, created_by=admin)
    editor, _ = await create_user(client, admin_auth_header, "editor")
    with _statements() as statements:
        created = await client.post(
            "/maps/",
            headers=editor,
            json={
                "name": "Terrain",
                "terrain_config": {"enabled": True, "source_dataset_id": str(dem.id)},
            },
        )
    assert created.status_code == 201, created.text
    assert not any("FROM catalog.maps" in sql for sql, _ in statements)
    path = f"/maps/{created.json()['id']}"
    clear = {
        "expected_updated_at": created.json()["updated_at"],
        "terrain_config": None,
    }
    # The admin can edit but has never seen this version of the map.
    refused = await client.put(path, headers=admin_auth_header, json=clear)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "stale_write"
    saved = await client.put(path, headers=editor, json=clear)
    assert saved.status_code == 200, saved.text
    assert saved.json()["terrain_config"] is None
