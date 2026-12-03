"""A full map PUT refuses a layer id a publish removed, and keeps new ids working.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import select, update

from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.maps import manifest_apply
from app.modules.catalog.maps.manifest_messages import LAYER_REMOVED
from app.modules.catalog.maps.models import Map
from app.modules.catalog.maps.removed_layer_ids import (
    REMOVED_LAYER_IDS_KEPT,
    remember_removed_layers,
)
from app.modules.catalog.maps.schemas import MapLayerInput
from tests.test_manifest_maps_apply import _PARKS, _apply, _dataset
from tests.test_manifest_maps_dry_run import _admin, _layer, _person
from tests.test_manifest_maps_dry_run import _map as _entry

pytestmark = pytest.mark.anyio


def _publish(dataset_id, *keys: str) -> dict:
    layers = {
        "parks": _layer("parks", dataset_id=str(dataset_id), **_PARKS),
        "names": _layer("names", dataset_id=str(dataset_id)),
        "trails": _layer("trails", dataset_id=str(dataset_id)),
    }
    return _entry("qgis-map-parks", *(layers[key] for key in keys), styling="replace")


def _as_sent(layers: list[dict]) -> list[dict]:
    return [
        {k: v for k, v in layer.items() if k in MapLayerInput.model_fields}
        for layer in layers
    ]


async def _read(client, headers, map_id) -> dict:
    response = await client.get(f"/maps/{map_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _published_then_dropped(client, session, headers):
    """A map published with parks and names, read by a client, then
    republished without names. Returns the map id, the client's read and the
    removed layer's id."""
    admin = await _admin(session)
    dataset_id = await _dataset(session, admin.id)
    [created] = (
        await _apply(session, admin, _publish(dataset_id, "parks", "names"))
    ).maps
    await session.commit()
    stale = await _read(client, headers, created.map_id)
    [result] = (await _apply(session, admin, _publish(dataset_id, "parks"))).maps
    await session.commit()
    [removed] = result.removed_layers
    assert removed.key == "names"
    return created.map_id, stale, str(removed.layer_id)


async def test_a_stale_put_cannot_bring_back_a_layer_a_publish_removed(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, stale, removed_id = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    before = await _read(client, admin_auth_header, map_id)

    response = await client.put(
        f"/maps/{map_id}",
        json={"layers": _as_sent(stale["layers"])},
        headers=admin_auth_header,
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "stale_write"
    assert detail["layers"] == [removed_id]
    assert removed_id in detail["message"]
    assert await _read(client, admin_auth_header, map_id) == before


async def test_a_stale_put_with_its_timestamp_still_names_the_removed_layer(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, stale, removed_id = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    kept = [layer for layer in stale["layers"] if layer["id"] != removed_id]

    with_removed, timestamp_only = [
        await client.put(
            f"/maps/{map_id}",
            json={"layers": _as_sent(sent), "expected_updated_at": stale["updated_at"]},
            headers=admin_auth_header,
        )
        for sent in (stale["layers"], kept)
    ]

    assert with_removed.status_code == 409, with_removed.text
    assert with_removed.json()["detail"]["layers"] == [removed_id]
    assert timestamp_only.status_code == 409, timestamp_only.text
    assert timestamp_only.json()["detail"]["code"] == "stale_write"
    assert "layers" not in timestamp_only.json()["detail"]


async def test_a_layer_still_on_the_map_is_never_refused(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, _, _ = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    current = await _read(client, admin_auth_header, map_id)
    await test_db_session.execute(
        update(Map)
        .where(Map.id == map_id)
        .values(
            removed_layer_ids=[uuid.UUID(layer["id"]) for layer in current["layers"]]
        )
    )
    await test_db_session.commit()

    response = await client.put(
        f"/maps/{map_id}",
        json={"layers": _as_sent(current["layers"])},
        headers=admin_auth_header,
    )

    assert response.status_code == 200, response.text


async def _set_visibility(session, dataset_id, visibility: str) -> None:
    await session.execute(
        update(Record)
        .where(
            Record.id
            == select(Dataset.record_id)
            .where(Dataset.id == dataset_id)
            .scalar_subquery()
        )
        .values(visibility=visibility)
    )


async def test_a_layer_the_publish_could_not_remove_is_not_recorded(
    client, test_db_session, admin_auth_header, clean_tables
):
    admin = await _admin(test_db_session)
    editor, _ = await _person(client, test_db_session, admin_auth_header)
    parks_dataset = await _dataset(test_db_session, admin.id)
    names_dataset = await _dataset(test_db_session, admin.id)
    parks = _layer("parks", dataset_id=str(parks_dataset), **_PARKS)
    names = _layer("names", dataset_id=str(names_dataset))
    [created] = (
        await _apply(
            test_db_session,
            editor,
            _entry("qgis-map-parks", parks, names, styling="replace"),
        )
    ).maps
    await test_db_session.commit()
    write_map = manifest_apply._write_map

    async def lose_access_then_write(session, *args):
        await _set_visibility(session, names_dataset, "private")
        return await write_map(session, *args)

    with patch.object(manifest_apply, "_write_map", lose_access_then_write):
        [result] = (
            await _apply(
                test_db_session,
                editor,
                _entry("qgis-map-parks", parks, styling="replace"),
            )
        ).maps
    await test_db_session.commit()
    await _set_visibility(test_db_session, names_dataset, "public")
    await test_db_session.commit()

    assert result.action == "update", result.messages
    assert result.removed_layers == []
    assert LAYER_REMOVED not in [message.code for message in result.messages]
    assert not await test_db_session.scalar(
        select(Map.removed_layer_ids).where(Map.id == created.map_id)
    )
    [republished] = (
        await _apply(
            test_db_session,
            editor,
            _entry("qgis-map-parks", parks, names, styling="replace"),
        )
    ).maps
    await test_db_session.commit()
    assert republished.action == "update", republished.messages
    assert [m.code for m in republished.messages if m.severity == "error"] == []
    current = await _read(client, admin_auth_header, created.map_id)
    assert str(names_dataset) in [layer["dataset_id"] for layer in current["layers"]]
    response = await client.put(
        f"/maps/{created.map_id}",
        json={"layers": _as_sent(current["layers"])},
        headers=admin_auth_header,
    )
    assert response.status_code == 200, response.text


async def test_the_same_put_without_the_removed_layer_saves(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, stale, removed_id = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    kept = [layer for layer in stale["layers"] if layer["id"] != removed_id]

    response = await client.put(
        f"/maps/{map_id}", json={"layers": _as_sent(kept)}, headers=admin_auth_header
    )

    assert response.status_code == 200, response.text
    assert [layer["id"] for layer in response.json()["layers"]] == [
        layer["id"] for layer in kept
    ]


async def test_a_new_client_id_still_creates_a_layer_its_widget_follows(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, stale, removed_id = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    kept = [layer for layer in stale["layers"] if layer["id"] != removed_id]
    sent_id = str(uuid.uuid4())
    widget = {
        "id": str(uuid.uuid4()),
        "type": "indicator",
        "v": 1,
        "layer_id": sent_id,
        "config": {"stat": "count"},
    }

    response = await client.put(
        f"/maps/{map_id}",
        json={
            "layers": [
                *_as_sent(kept),
                {"id": sent_id, "dataset_id": kept[0]["dataset_id"], "sort_order": 1},
            ],
            "dashboard_config": {"widgets": [widget]},
        },
        headers=admin_auth_header,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    created = [layer["id"] for layer in body["layers"] if layer["id"] != kept[0]["id"]]
    assert len(created) == 1 and created[0] not in (sent_id, removed_id)
    assert [w["layer_id"] for w in body["dashboard_config"]["widgets"]] == created


async def test_a_republish_can_add_a_removed_layer_back(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, stale, removed_id = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    admin = await _admin(test_db_session)
    [layer] = (await _read(client, admin_auth_header, map_id))["layers"]

    [result] = (
        await _apply(
            test_db_session,
            admin,
            _publish(layer["dataset_id"], "parks", "names"),
        )
    ).maps

    assert result.action == "update", result.messages
    await test_db_session.commit()
    current = await _read(client, admin_auth_header, map_id)
    assert len(current["layers"]) == 2
    assert removed_id not in [layer["id"] for layer in current["layers"]]

    fresh, old = [
        await client.put(
            f"/maps/{map_id}",
            json={"layers": _as_sent(read["layers"])},
            headers=admin_auth_header,
        )
        for read in (current, stale)
    ]

    assert fresh.status_code == 200, fresh.text
    assert old.status_code == 409, old.text
    assert old.json()["detail"]["layers"] == [removed_id]


async def test_an_id_removed_twice_is_stored_once_as_the_newest(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, _, removed_id = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    other = uuid.uuid4()

    await remember_removed_layers(test_db_session, map_id, [other, other])
    await remember_removed_layers(test_db_session, map_id, [uuid.UUID(removed_id)])

    stored = await test_db_session.scalar(
        select(Map.removed_layer_ids).where(Map.id == map_id)
    )
    assert stored == [other, uuid.UUID(removed_id)]


class _NoQueries:
    async def execute(self, *args, **kwargs):
        raise AssertionError("no query expected")

    scalar = scalars = execute


async def test_a_publish_that_removed_nothing_reads_nothing():
    assert await remember_removed_layers(_NoQueries(), uuid.uuid4(), []) == set()


async def test_the_removed_ids_keep_only_the_most_recent(
    client, test_db_session, admin_auth_header, clean_tables
):
    map_id, _, removed_id = await _published_then_dropped(
        client, test_db_session, admin_auth_header
    )
    later = [uuid.uuid4() for _ in range(REMOVED_LAYER_IDS_KEPT - 1)]
    await remember_removed_layers(test_db_session, map_id, later)
    await remember_removed_layers(test_db_session, map_id, [uuid.UUID(removed_id)])
    newest = uuid.uuid4()

    await remember_removed_layers(test_db_session, map_id, [newest])

    stored = await test_db_session.scalar(
        select(Map.removed_layer_ids).where(Map.id == map_id)
    )
    assert len(stored) == REMOVED_LAYER_IDS_KEPT
    assert stored[-2:] == [uuid.UUID(removed_id), newest]
    assert later[0] not in stored
