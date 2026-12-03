"""Map history withholds a layer's dataset from a reader who cannot read it."""

import uuid

import pytest
from httpx import AsyncClient

from app.modules.catalog.maps.service_history import record_map_history_event
from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.anyio


async def _history(client: AsyncClient, map_id: str, headers: dict) -> list[dict]:
    resp = await client.get(f"/maps/{map_id}/history", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["events"]


async def _add_layer(client, map_id, dataset_id, headers) -> str:
    resp = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(dataset_id)},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def test_history_redacts_layers_whose_dataset_the_reader_cannot_read(
    client: AsyncClient,
    admin_auth_header: dict,
    editor_auth_header: dict,
    test_db_session,
):
    admin_id = await get_user_id(test_db_session, "admin")
    removed = await create_dataset(
        test_db_session,
        created_by=admin_id,
        name="Secret parcels",
        visibility="private",
    )
    kept = await create_dataset(
        test_db_session,
        created_by=admin_id,
        name="Secret wells",
        visibility="private",
    )
    shown = await create_dataset(
        test_db_session, created_by=admin_id, name="Open roads", visibility="public"
    )
    await test_db_session.commit()

    resp = await client.post(
        "/maps/", json={"name": "hist"}, headers=editor_auth_header
    )
    assert resp.status_code == 201, resp.text
    map_id = resp.json()["id"]

    removed_layer = await _add_layer(client, map_id, removed.id, admin_auth_header)
    kept_layer = await _add_layer(client, map_id, kept.id, admin_auth_header)
    await _add_layer(client, map_id, shown.id, editor_auth_header)
    resp = await client.patch(
        f"/maps/{map_id}/layers",
        json={
            "updated": [
                {"id": removed_layer, "opacity": 0.5},
                {"id": kept_layer, "opacity": 0.5},
            ]
        },
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    resp = await client.delete(
        f"/maps/{map_id}/layers/{removed_layer}", headers=admin_auth_header
    )
    assert resp.status_code == 204, resp.text

    events = await _history(client, map_id, editor_auth_header)
    hidden = [
        e
        for e in events
        if e["target_type"] == "layer" and e["target_id"] != _shown_target(events)
    ]
    assert {e["action"] for e in hidden} == {
        "layer.add",
        "layer.opacity_update",
        "layer.remove",
    }
    assert len(hidden) == 5
    body = str(events)
    for secret in ("Secret parcels", "Secret wells", str(removed.id), str(kept.id)):
        assert secret not in body
    for secret in (removed_layer, kept_layer):
        assert secret not in body
    assert "Open roads" in body
    assert str(shown.id) in body

    # The admin, who can read every dataset, still sees every name and id.
    admin_body = str(await _history(client, map_id, admin_auth_header))
    for secret in ("Secret parcels", "Secret wells", str(removed.id), str(kept.id)):
        assert secret in admin_body


def _shown_target(events: list[dict]) -> str | None:
    return next(
        (
            e["target_id"]
            for e in events
            if e["action"] == "layer.add" and e["target_name"] == "Open roads"
        ),
        None,
    )


async def test_history_follows_every_dataset_a_layer_drew_and_admins_see_all(
    client: AsyncClient,
    admin_auth_header: dict,
    editor_auth_header: dict,
    test_db_session,
):
    admin_id = await get_user_id(test_db_session, "admin")
    hidden = await create_dataset(
        test_db_session,
        created_by=admin_id,
        name="Hidden parcels",
        visibility="private",
    )
    dem = await create_dataset(
        test_db_session, created_by=admin_id, name="Hidden DEM", visibility="private"
    )
    shown = await create_dataset(
        test_db_session, created_by=admin_id, name="Open roads", visibility="public"
    )
    await test_db_session.commit()
    resp = await client.post(
        "/maps/", json={"name": "repoint"}, headers=editor_auth_header
    )
    assert resp.status_code == 201, resp.text
    map_id = resp.json()["id"]

    layer = await _add_layer(client, map_id, hidden.id, admin_auth_header)
    open_layer = await _add_layer(client, map_id, shown.id, editor_auth_header)
    resp = await client.patch(
        f"/maps/{map_id}/layers",
        json={"updated": [{"id": layer, "opacity": 0.4}]},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    # A full save repoints the same layer id at a dataset the editor can read.
    resp = await client.put(
        f"/maps/{map_id}",
        json={
            "layers": [
                {"id": layer, "dataset_id": str(shown.id)},
                {"id": open_layer, "dataset_id": str(shown.id)},
            ]
        },
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    map_uuid = uuid.UUID(map_id)
    for event in [
        # Recorded before update events carried their dataset.
        dict(
            target_type="layer",
            target_id=uuid.UUID(layer),
            target_name="Hidden parcels",
            action="layer.style_update",
            summary="Updated layer style",
            details={"changed_fields": ["paint"]},
        ),
        # A layer no event or row ties to a dataset.
        dict(
            target_type="layer",
            target_id=uuid.uuid4(),
            target_name="Mystery title",
            action="layer.style_update",
            summary="Updated layer style",
            details={"changed_fields": ["paint"]},
        ),
        dict(
            target_type="map",
            target_id=map_uuid,
            target_name="repoint",
            action="map.terrain_update",
            summary="Updated terrain settings",
            details={
                "field": "terrain_config",
                "previous": None,
                "current": {"source_dataset_id": str(dem.id), "exaggeration": 1.5},
            },
        ),
        dict(
            target_type="map",
            target_id=map_uuid,
            target_name="repoint",
            action="layer.reorder",
            summary="Reordered layers",
            details={"order": [layer, open_layer]},
        ),
        dict(
            target_type="map",
            target_id=map_uuid,
            target_name="repoint",
            action="map.import_style",
            summary="Imported style JSON with 2 layer(s)",
            details={"layer_ids": [layer, open_layer]},
        ),
    ]:
        await record_map_history_event(
            test_db_session, map_id=map_uuid, actor=None, **event
        )
    await test_db_session.commit()

    events = await _history(client, map_id, editor_auth_header)
    body = str(events)
    for secret in (
        "Hidden parcels",
        "Mystery title",
        str(hidden.id),
        str(dem.id),
        layer,
    ):
        assert secret not in body
    assert open_layer in body
    terrain = next(e for e in events if e["action"] == "map.terrain_update")
    assert terrain["details"]["current"] == {"exaggeration": 1.5}
    reorder = next(e for e in events if e["action"] == "layer.reorder")
    assert reorder["details"]["order"] == [open_layer]

    admin_events = await _history(client, map_id, admin_auth_header)
    admin_body = str(admin_events)
    for secret in (
        "Hidden parcels",
        "Mystery title",
        str(hidden.id),
        str(dem.id),
        layer,
    ):
        assert secret in admin_body
    # Update events now record the dataset they edited.
    opacity = next(e for e in admin_events if e["action"] == "layer.opacity_update")
    assert opacity["details"]["dataset_id"] == str(hidden.id)
