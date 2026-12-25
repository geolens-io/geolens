"""A column rename follows into the saved map layers that read the column."""

import asyncio
import uuid

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select, text

from app.core import db as db_module
from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import AttributeMetadata
from app.modules.catalog.layers import service as layers_service
from app.modules.catalog.maps.models import Map, MapLayer
from tests.factories import create_user, get_user_id
from tests.test_layer_column_ops import _create_layer
from tests.test_map_share_waits_on_dataset_change import _drain, _until_blocked
from tests.test_previous_version_2590 import (
    _cleanup,
    _replace,
    _restore_version,
    _seed,
)
from tests.write_recheck_races import _demote_to_viewer, at_recheck  # noqa: F401

pytestmark = pytest.mark.anyio

_STYLED = {
    "paint": {"circle-radius": ["get", "value"], "circle-color": "value"},
    "layout": {"text-field": "Site {value} {name}"},
    "filter": ["all", ["==", "value", "a"], ["==", ["get", "name"], "value"]],
    "label_config": {"column": "value", "fontSize": 12},
    "popup_config": {
        "enabled": True,
        "expression": "Site {value}",
        "visible_fields": ["name", "value"],
    },
    "style_config": {"mode": "categorical", "column": "value"},
}
_RENAMED = {
    "paint": {"circle-radius": ["get", "amount"], "circle-color": "value"},
    "layout": {"text-field": "Site {amount} {name}"},
    "filter": ["all", ["==", "amount", "a"], ["==", ["get", "name"], "value"]],
    "label_config": {"column": "amount", "fontSize": 12},
    "popup_config": {
        "enabled": True,
        "expression": "Site {amount}",
        "visible_fields": ["name", "amount"],
    },
    "style_config": {"mode": "categorical", "column": "amount"},
}


@pytest.fixture
async def owner(client: AsyncClient, admin_auth_header: dict) -> tuple[dict, uuid.UUID]:
    headers, user_id = await create_user(client, admin_auth_header, "editor")
    return headers, uuid.UUID(str(user_id))


async def _add_map(session, *layers: dict, **fields) -> uuid.UUID:
    """A private map of the admin's with the given layers."""
    map_obj = Map(
        name=f"Rename {uuid.uuid4().hex[:6]}",
        visibility="private",
        created_by=await get_user_id(session, "admin"),
        **fields,
    )
    session.add(map_obj)
    await session.flush()
    for order, layer in enumerate(layers):
        session.add(MapLayer(map_id=map_obj.id, sort_order=order, **layer))
    await session.commit()
    return map_obj.id


async def _state(map_id: uuid.UUID) -> tuple:
    """The map's version and its layers' styling, as committed."""
    async with db_module.async_session() as session:
        version = await session.scalar(select(Map.updated_at).where(Map.id == map_id))
        layers = await session.scalars(
            select(MapLayer)
            .where(MapLayer.map_id == map_id)
            .order_by(MapLayer.sort_order)
        )
        return version, [{f: getattr(la, f) for f in _STYLED} for la in layers]


async def _columns(session, dataset_id: str) -> set[str]:
    """The data table's columns, as committed."""
    names = await session.scalars(
        text(
            "SELECT c.column_name FROM information_schema.columns c"
            " JOIN catalog.datasets d ON d.table_name = c.table_name"
            " WHERE c.table_schema = 'data' AND d.id = :id"
        ),
        {"id": uuid.UUID(dataset_id)},
    )
    return set(names)


def _rename(client: AsyncClient, dataset_id: str, headers: dict, new: str = "amount"):
    return client.patch(
        f"/layers/{dataset_id}/columns/value/name",
        json={"new_name": new},
        headers=headers,
    )


async def test_a_rename_rewrites_the_layers_that_read_the_column(
    client: AsyncClient, admin_auth_header: dict, owner, test_db_session
):
    """Another person's private map follows, its other layer stays, and the
    version, audit log and history record the change."""
    headers, owner_id = owner
    dataset_id = await _create_layer(client, headers, title="Follow")
    other_id = await _create_layer(client, headers, title="Other")
    map_id = await _add_map(
        test_db_session,
        {"dataset_id": uuid.UUID(dataset_id), **_STYLED},
        {"dataset_id": uuid.UUID(other_id), **_STYLED},
    )
    plain_id = await _add_map(test_db_session, {"dataset_id": uuid.UUID(dataset_id)})
    version, _ = await _state(map_id)
    plain = await _state(plain_id)

    response = await _rename(client, dataset_id, headers)

    assert response.status_code == 200, response.text
    assert response.json()["maps_updated"] == 1
    assert response.json()["maps_not_updated"] == 0
    after, layers = await _state(map_id)
    assert layers == [_RENAMED, _STYLED]
    assert after > version
    assert await _state(plain_id) == plain

    stale = await client.put(
        f"/maps/{map_id}",
        json={"name": "Stale", "expected_updated_at": version.isoformat()},
        headers=admin_auth_header,
    )
    assert stale.status_code == 409, stale.text

    details = await test_db_session.scalar(
        select(AuditLog.details).where(
            AuditLog.resource_id == map_id,
            AuditLog.action == "map.update",
            AuditLog.user_id == owner_id,
        )
    )
    assert details["renamed_column"] == {
        "dataset_id": dataset_id,
        "old_name": "value",
        "new_name": "amount",
    }
    history = await client.get(f"/maps/{map_id}/history", headers=admin_auth_header)
    assert history.status_code == 200, history.text
    assert "layer.column_rename" in history.text


def _dashboard(version: int, layer_id: uuid.UUID, column: str = "value") -> dict:
    widget = {
        "id": str(uuid.uuid4()),
        "type": "indicator",
        "v": 1,
        "layer_id": str(layer_id),
        "config": {"stat": "sum", "column": column},
    }
    return {"version": version, "widgets": [widget]}


_LONG_TITLE = {"enabled": True, "expression": "{value}" + "x" * 493}
_OLD_KEY = {
    "mode": "graduated",
    "column": "value",
    "builder": {"heightColumn": "value"},
}
# A legacy list filter, which a layer no longer validates with.
_UNREADABLE = ["in", "name", "a", "b"]


@pytest.mark.parametrize(
    ("layer", "version"),
    [
        pytest.param({"popup_config": _LONG_TITLE}, None, id="no-room-in-title"),
        pytest.param({"style_config": _OLD_KEY}, None, id="old-key-spelling"),
        pytest.param(
            {"filter": _UNREADABLE, "label_config": {"column": "value"}},
            None,
            id="unreadable-layer",
        ),
        pytest.param({}, 1, id="dashboard"),
        pytest.param({}, 2, id="dashboard-from-a-newer-server"),
    ],
)
async def test_a_map_that_cannot_follow_in_full_is_left_whole(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    layer: dict,
    version: int | None,
):
    """Every layer of the map keeps the old name, and the reply counts it."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Whole")
    dataset = {"dataset_id": uuid.UUID(dataset_id)}
    layer_id = uuid.uuid4()
    map_id = await _add_map(
        test_db_session,
        {**dataset, **_STYLED},
        {**dataset, "id": layer_id, **layer},
        dashboard_config=version and _dashboard(version, layer_id),
    )
    before = await _state(map_id)

    response = await _rename(client, dataset_id, admin_auth_header)

    assert response.status_code == 200, response.text
    assert response.json()["maps_updated"] == 0
    assert response.json()["maps_not_updated"] == 1
    assert await _state(map_id) == before


async def test_a_map_that_never_mentions_the_column_is_not_counted(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """A layer or a dashboard this server can't read counts only by the name."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Unread")
    dataset = {"dataset_id": uuid.UUID(dataset_id)}
    layer_id = uuid.uuid4()
    map_id = await _add_map(
        test_db_session,
        {**dataset, "id": layer_id, "filter": _UNREADABLE},
        dashboard_config=_dashboard(2, layer_id, "name"),
    )
    before = await _state(map_id)

    response = await _rename(client, dataset_id, admin_auth_header)

    assert response.status_code == 200, response.text
    assert response.json()["maps_updated"] == 0
    assert response.json()["maps_not_updated"] == 0
    assert await _state(map_id) == before


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("key", ["categoryColumn", "category_column"])
async def test_an_icon_category_column_follows_before_icons_are_picked(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    key: str,
    nested: bool,
):
    def style(column: str) -> dict:
        symbol = {"symbol": {"iconImage": "marker", key: column, "categories": []}}
        return {"builder": symbol} if nested else symbol

    dataset_id = await _create_layer(client, admin_auth_header, title="Icons")
    map_id = await _add_map(
        test_db_session,
        {"dataset_id": uuid.UUID(dataset_id), "style_config": style("value")},
    )

    response = await _rename(client, dataset_id, admin_auth_header)

    assert response.status_code == 200, response.text
    assert response.json()["maps_updated"] == 1
    _, [layer] = await _state(map_id)
    assert layer["style_config"] == style("amount")


async def test_a_copy_made_during_a_rename_takes_the_new_name(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    monkeypatch: pytest.MonkeyPatch,
):
    """The copy waits on the dataset the rename holds, then reads the layers."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Copied")
    map_id = await _add_map(
        test_db_session, {"dataset_id": uuid.UUID(dataset_id), **_STYLED}
    )
    holding, copying = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task] = []
    rewrite = layers_service.rename_column_on_maps

    async def rewrite_then_hold(session, *args, **kwargs):
        result = await rewrite(session, *args, **kwargs)
        await session.flush()
        holding.set()
        await copying.wait()
        await _until_blocked(session, tasks[1])
        return result

    monkeypatch.setattr(layers_service, "rename_column_on_maps", rewrite_then_hold)
    try:
        tasks.append(
            asyncio.create_task(_rename(client, dataset_id, admin_auth_header))
        )
        # test-wait: the rename signals once it holds every lock
        await asyncio.wait_for(holding.wait(), timeout=30)
        tasks.append(
            asyncio.create_task(
                client.post(f"/maps/{map_id}/duplicate/", headers=admin_auth_header)
            )
        )
        copying.set()
        renamed, copied = await asyncio.gather(*tasks)
    finally:
        await _drain(tasks)

    assert renamed.status_code == 200, renamed.text
    assert copied.status_code == 201, copied.text
    _, layers = await _state(uuid.UUID(copied.json()["id"]))
    assert layers == [_RENAMED]


async def test_a_layer_added_to_another_map_meanwhile_refuses_the_rename(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """That map's row isn't held, so nothing is renamed."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Raced")
    other_id = await _create_layer(client, admin_auth_header, title="Elsewhere")
    held_map = await _add_map(
        test_db_session, {"dataset_id": uuid.UUID(dataset_id), **_STYLED}
    )
    late_map = await _add_map(
        test_db_session, {"dataset_id": uuid.UUID(other_id), **_STYLED}
    )
    before = [await _state(held_map), await _state(late_map)]
    tasks: list[asyncio.Task] = []
    try:
        async with db_module.engine.connect() as adding:
            await adding.execute(
                text("SELECT id FROM catalog.datasets WHERE id = :id FOR UPDATE"),
                {"id": uuid.UUID(dataset_id)},
            )
            tasks.append(
                asyncio.create_task(_rename(client, dataset_id, admin_auth_header))
            )
            await _until_blocked(adding, tasks[0])
            await adding.execute(
                text(
                    "UPDATE catalog.map_layers SET dataset_id = :dataset"
                    " WHERE map_id = :map"
                ),
                {"dataset": uuid.UUID(dataset_id), "map": late_map},
            )
            await adding.commit()
        response = await tasks[0]
    finally:
        await _drain(tasks)

    assert response.status_code == 409, response.text
    assert [await _state(held_map), await _state(late_map)] == before
    assert "value" in await _columns(test_db_session, dataset_id)


async def test_a_rename_keeps_an_edit_saved_while_it_waited(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """The rename waits for a save in progress and rewrites what it stored."""
    dataset_id = await _create_layer(client, admin_auth_header, title="Waits")
    map_id = await _add_map(
        test_db_session, {"dataset_id": uuid.UUID(dataset_id), **_STYLED}
    )
    tasks: list[asyncio.Task] = []
    try:
        async with db_module.engine.connect() as saving:
            await saving.execute(
                text("SELECT id FROM catalog.maps WHERE id = :id FOR NO KEY UPDATE"),
                {"id": map_id},
            )
            tasks.append(
                asyncio.create_task(_rename(client, dataset_id, admin_auth_header))
            )
            await _until_blocked(saving, tasks[0])
            await saving.execute(
                text(
                    "UPDATE catalog.map_layers SET label_config ="
                    """ '{"column": "value", "fontSize": 20}' WHERE map_id = :id"""
                ),
                {"id": map_id},
            )
            await saving.commit()
        response = await tasks[0]
    finally:
        await _drain(tasks)

    assert response.status_code == 200, response.text
    _, [layer] = await _state(map_id)
    assert layer == {
        **_RENAMED,
        "label_config": {"column": "amount", "fontSize": 20},
    }


async def test_a_caller_demoted_while_the_rename_waited_changes_nothing(
    client: AsyncClient,
    owner,
    test_db_session,
    at_recheck,  # noqa: F811
):
    """The refusal rolls back the column's rename with the maps."""
    headers, owner_id = owner
    dataset_id = await _create_layer(client, headers, title="Demoted")
    map_id = await _add_map(
        test_db_session, {"dataset_id": uuid.UUID(dataset_id), **_STYLED}
    )
    before = await _state(map_id)
    judged = at_recheck(_demote_to_viewer(owner_id))

    response = await _rename(client, dataset_id, headers)

    assert judged(), "the write was never judged after its locks"
    assert response.status_code == 403, response.text
    assert await _state(map_id) == before
    assert "value" in await _columns(test_db_session, dataset_id)


@pytest.mark.parametrize("described", [True, False])
async def test_maps_match_again_after_an_older_version_is_restored(
    client: AsyncClient, admin_auth_header: dict, test_db_session, described: bool
):
    """Restoring the renamed version, or picking the column again in the map,
    makes them match. Renaming again works only with no metadata kept."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    dataset_id = str(dataset.id)

    async def rename() -> Response:
        return await client.patch(
            f"/layers/{dataset_id}/columns/name/name",
            json={"new_name": "city"},
            headers=admin_auth_header,
        )

    async def label() -> str:
        return (await _state(map_id))[1][0]["label_config"]["column"]

    try:
        await _replace(session, dataset, admin_id, ["paris"])
        if not described:
            await session.execute(
                delete(AttributeMetadata).where(
                    AttributeMetadata.dataset_id == dataset.id
                )
            )
            await session.commit()
        map_id = await _add_map(
            session, {"dataset_id": dataset.id, "label_config": {"column": "name"}}
        )
        renamed = await rename()
        assert renamed.status_code == 200, renamed.text
        restored = await _restore_version(client, admin_auth_header, dataset, 1)
        assert restored.status_code == 202, restored.text
        assert "name" in await _columns(session, dataset_id)
        assert await label() == "city"

        again = await rename()

        if not described:
            assert again.status_code == 200, again.text
            assert "city" in await _columns(session, dataset_id)
            return
        assert again.status_code == 400, again.text
        assert "retained metadata" in again.json()["detail"]

        layer_id = await session.scalar(
            select(MapLayer.id).where(MapLayer.map_id == map_id)
        )
        picked = await client.patch(
            f"/maps/{map_id}/layers",
            json={
                "updated": [{"id": str(layer_id), "label_config": {"column": "name"}}]
            },
            headers=admin_auth_header,
        )
        assert picked.status_code == 200, picked.text
        assert await label() == "name"
        picked = await client.patch(
            f"/maps/{map_id}/layers",
            json={
                "updated": [{"id": str(layer_id), "label_config": {"column": "city"}}]
            },
            headers=admin_auth_header,
        )
        assert picked.status_code == 200, picked.text

        restored = await _restore_version(client, admin_auth_header, dataset, 2)
        assert restored.status_code == 202, restored.text
        assert "city" in await _columns(session, dataset_id)
        assert await label() == "city"
    finally:
        await _cleanup(session, dataset)
