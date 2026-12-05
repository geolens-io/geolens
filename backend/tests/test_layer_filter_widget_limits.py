"""A layer filter change that puts a dashboard widget past the aggregate's limits is refused."""

import json
import uuid

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import text

import app.core.db as db_module
from app.modules.auth.models import User
from app.modules.catalog.maps.dashboard import DashboardConfigInput
from app.modules.catalog.maps.dashboard_filters import (
    filter_changed,
    widget_filter_refusals,
)
from app.modules.catalog.maps.models import MapLayer
from app.modules.catalog.maps.service_crud import update_map

from tests.factories import create_dataset, get_user_id
from tests.test_dataset_aggregate import _dropped
from tests.test_map_dashboard_config import _map_with_layers, _store, _widget
from tests.test_map_save_keeps_unreadable_layers import _map_with_hidden_middle_layer

pytestmark = pytest.mark.anyio

READS = ["indicator:1", "indicator:2", "indicator:3"]


def _listing(count: int) -> list:
    return ["in", ["get", "kind"], ["literal", [f"v{i}" for i in range(count)]]]


async def _layer_filter(session, layer_id: str):
    return await session.scalar(
        text("SELECT filter FROM catalog.map_layers WHERE id = :id"),
        {"id": uuid.UUID(layer_id)},
    )


async def _patch(client, headers, map_id, layer_id, filter_):
    return await client.patch(
        f"/maps/{map_id}/layers",
        json={"updated": [{"id": layer_id, "filter": filter_}]},
        headers=headers,
    )


async def _put(client, headers, map_id, dataset, layer_id, filter_, dashboard=None):
    body: dict = {
        "layers": [{"id": layer_id, "dataset_id": str(dataset.id), "filter": filter_}]
    }
    if dashboard is not None:
        body["dashboard_config"] = dashboard
    return await client.put(f"/maps/{map_id}", json=body, headers=headers)


async def _with_widget(client, headers, map_id, widget):
    resp = await client.put(
        f"/maps/{map_id}",
        json={"dashboard_config": {"readable": READS, "widgets": [widget]}},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text


def _refused(resp, widget) -> None:
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["widgets"] == [
        {
            "id": widget["id"],
            "layer_id": widget["layer_id"],
            "reason": "filter_too_large",
        }
    ]


ROUTES = ["patch_layers", "put_layers", "put_layers_and_dashboard"]


async def _save(route, client, headers, map_id, dataset, layer_id, filter_, widget):
    if route == "patch_layers":
        return await _patch(client, headers, map_id, layer_id, filter_)
    dashboard = None
    if route == "put_layers_and_dashboard":
        dashboard = {"readable": READS, "widgets": [widget]}
    return await _put(
        client, headers, map_id, dataset, layer_id, filter_, dashboard=dashboard
    )


@pytest.mark.parametrize("route", ROUTES)
async def test_a_layer_filter_past_the_limits_is_refused_for_a_plain_widget(
    client: AsyncClient, admin_auth_header: dict, test_db_session, route
):
    async with _dropped(test_db_session) as dataset:
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        widget = _widget("indicator", layer_id)
        await _with_widget(client, admin_auth_header, map_id, widget)

        resp = await _save(
            route,
            client,
            admin_auth_header,
            map_id,
            dataset,
            layer_id,
            _listing(1001),
            widget,
        )

        _refused(resp, widget)
        assert await _layer_filter(test_db_session, layer_id) is None


@pytest.mark.parametrize("route", ROUTES)
async def test_a_layer_filter_that_takes_a_widget_filter_past_the_limits_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session, route
):
    async with _dropped(test_db_session) as dataset:
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        widget = _widget("indicator", layer_id, v=3, filter=_listing(600))
        await _with_widget(client, admin_auth_header, map_id, widget)

        resp = await _save(
            route,
            client,
            admin_auth_header,
            map_id,
            dataset,
            layer_id,
            _listing(600),
            widget,
        )

        _refused(resp, widget)
        assert await _layer_filter(test_db_session, layer_id) is None


@pytest.mark.parametrize("route", ["patch_layers", "put_layers"])
async def test_a_layer_with_no_widgets_saves_a_filter_past_the_limits(
    client: AsyncClient, admin_auth_header: dict, test_db_session, route
):
    async with _dropped(test_db_session) as dataset:
        map_id, (layer_id, other_id) = await _map_with_layers(
            client, admin_auth_header, dataset, dataset
        )
        await _with_widget(
            client, admin_auth_header, map_id, _widget("indicator", other_id)
        )

        if route == "patch_layers":
            resp = await _patch(
                client, admin_auth_header, map_id, layer_id, _listing(1001)
            )
        else:
            resp = await client.put(
                f"/maps/{map_id}",
                json={
                    "layers": [
                        {
                            "id": layer_id,
                            "dataset_id": str(dataset.id),
                            "filter": _listing(1001),
                        },
                        {"id": other_id, "dataset_id": str(dataset.id)},
                    ]
                },
                headers=admin_auth_header,
            )

        assert resp.status_code == 200, resp.text
        assert await _layer_filter(test_db_session, layer_id) == _listing(1001)


async def test_a_dashboard_only_save_refuses_a_filterless_widget_on_an_oversized_layer_filter(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    async with _dropped(test_db_session) as dataset:
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        resp = await _patch(client, admin_auth_header, map_id, layer_id, _listing(1001))
        assert resp.status_code == 200, resp.text
        widget = _widget("indicator", layer_id)

        resp = await client.put(
            f"/maps/{map_id}",
            json={"dashboard_config": {"readable": READS, "widgets": [widget]}},
            headers=admin_auth_header,
        )

        _refused(resp, widget)


async def _stored_oversized(client, headers, test_db_session, dataset):
    """A map that already holds a filterless indicator on an oversized layer filter."""
    map_id, (layer_id,) = await _map_with_layers(client, headers, dataset)
    widget = _widget("indicator", layer_id)
    await _with_widget(client, headers, map_id, widget)
    await test_db_session.execute(
        text("UPDATE catalog.map_layers SET filter = CAST(:f AS jsonb) WHERE id = :id"),
        {"f": json.dumps(_listing(1001)), "id": uuid.UUID(layer_id)},
    )
    await test_db_session.commit()
    return map_id, layer_id, widget


async def test_a_dashboard_save_keeps_a_stored_filterless_widget_on_an_oversized_layer_filter(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    async with _dropped(test_db_session) as dataset:
        map_id, layer_id, widget = await _stored_oversized(
            client, admin_auth_header, test_db_session, dataset
        )
        other = _widget("markdown")

        resp = await client.put(
            f"/maps/{map_id}",
            json={"dashboard_config": {"readable": READS, "widgets": [widget, other]}},
            headers=admin_auth_header,
        )

        assert resp.status_code == 200, resp.text


async def test_a_full_save_that_keeps_the_layer_filter_keeps_the_stored_widget(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    async with _dropped(test_db_session) as dataset:
        map_id, layer_id, widget = await _stored_oversized(
            client, admin_auth_header, test_db_session, dataset
        )

        resp = await _put(
            client,
            admin_auth_header,
            map_id,
            dataset,
            layer_id,
            _listing(1001),
            dashboard={"readable": READS, "widgets": [widget]},
        )

        assert resp.status_code == 200, resp.text


async def test_a_full_save_that_changes_the_layer_filter_refuses_the_stored_widget(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    async with _dropped(test_db_session) as dataset:
        map_id, layer_id, widget = await _stored_oversized(
            client, admin_auth_header, test_db_session, dataset
        )

        resp = await _put(
            client,
            admin_auth_header,
            map_id,
            dataset,
            layer_id,
            _listing(1002),
            dashboard={"readable": READS, "widgets": [widget]},
        )

        _refused(resp, widget)


async def test_a_save_that_keeps_a_layer_filter_is_not_refused_for_it(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    async with _dropped(test_db_session) as dataset:
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        widget = _widget("indicator", layer_id)
        await _with_widget(client, admin_auth_header, map_id, widget)
        await test_db_session.execute(
            text(
                "UPDATE catalog.map_layers SET filter = cast(:f AS jsonb) WHERE id = :id"
            ),
            {"f": json.dumps(_listing(1001)), "id": uuid.UUID(layer_id)},
        )
        await test_db_session.commit()

        put = await _put(
            client, admin_auth_header, map_id, dataset, layer_id, _listing(1001)
        )
        renamed = await client.patch(
            f"/maps/{map_id}/layers",
            json={"updated": [{"id": layer_id, "display_name": "Renamed"}]},
            headers=admin_auth_header,
        )

        assert put.status_code == 200, put.text
        assert renamed.status_code == 200, renamed.text


async def test_a_widget_the_client_keeps_without_showing_is_checked(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    async with _dropped(test_db_session) as dataset:
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        kept = _widget("pie_chart", layer_id)
        await _store(test_db_session, map_id, {"version": 1, "widgets": [kept]})

        # A client reading the earlier widgets keeps the pie chart unseen.
        resp = await _put(
            client,
            admin_auth_header,
            map_id,
            dataset,
            layer_id,
            _listing(1001),
            dashboard={"widgets": []},
        )

        _refused(resp, kept)


@pytest.mark.parametrize("path", ["layers", "layers/"])
async def test_a_filter_change_on_a_layer_the_caller_cant_read_names_no_widget(
    client: AsyncClient, admin_auth_header: dict, test_db_session, path
):
    owner, map_id, layer_ids, _ = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )
    hidden = _widget("indicator", layer_ids["hidden"])
    await _store(test_db_session, map_id, {"version": 1, "widgets": [hidden]})

    resp = await client.patch(
        f"/maps/{map_id}/{path}",
        json={"updated": [{"id": layer_ids["hidden"], "filter": _listing(1001)}]},
        headers=owner,
    )

    assert resp.status_code == 403, resp.text
    assert hidden["id"] not in resp.text
    assert await _layer_filter(test_db_session, layer_ids["hidden"]) is None


@pytest.mark.parametrize("own", [None, ["==", ["get", "kind"], "keep"]])
async def test_a_layer_filter_on_a_column_the_layer_lacks_is_not_counted(
    client: AsyncClient, admin_auth_header: dict, test_db_session, own
):
    gone = ["in", ["get", "gone"], ["literal", [f"v{i}" for i in range(1001)]]]
    async with _dropped(test_db_session) as dataset:
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        widget = (
            _widget("indicator", layer_id)
            if own is None
            else _widget("indicator", layer_id, v=3, filter=own)
        )
        await _with_widget(client, admin_auth_header, map_id, widget)

        resp = await _patch(client, admin_auth_header, map_id, layer_id, gone)

        assert resp.status_code == 200, resp.text


async def _set_columns(session, dataset, columns) -> None:
    await session.execute(
        text(
            "UPDATE catalog.datasets SET column_info = cast(:c AS jsonb) WHERE id = :id"
        ),
        {"c": json.dumps(columns), "id": dataset.id},
    )
    await session.commit()


async def test_a_filter_on_a_layer_with_no_columns_is_not_counted(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    async with _dropped(test_db_session) as dataset:
        await _set_columns(test_db_session, dataset, [])
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        await _with_widget(
            client, admin_auth_header, map_id, _widget("indicator", layer_id)
        )

        resp = await _patch(client, admin_auth_header, map_id, layer_id, _listing(1001))

        assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("route", ["patch_layers", "put_layers"])
async def test_a_large_whole_number_the_viewer_sends_is_counted(
    client: AsyncClient, admin_auth_header: dict, test_db_session, route
):
    async with _dropped(test_db_session) as dataset:
        await _set_columns(
            test_db_session,
            dataset,
            [
                {"name": "kind", "type": "text"},
                {"name": "score", "type": "double precision"},
            ],
        )
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        widget = _widget("indicator", layer_id)
        await _with_widget(client, admin_auth_header, map_id, widget)
        filter_ = ["all", [">", ["get", "score"], 1e20], _listing(1000)]

        resp = await _save(
            route, client, admin_auth_header, map_id, dataset, layer_id, filter_, widget
        )

        _refused(resp, widget)


@pytest.mark.parametrize("pg_type", ["smallint", "integer", "bigint"])
@pytest.mark.parametrize("route", ["patch_layers", "put_layers"])
async def test_a_whole_number_past_the_double_range_is_saved_and_not_counted(
    client: AsyncClient, admin_auth_header: dict, test_db_session, route, pg_type
):
    async with _dropped(test_db_session) as dataset:
        await _set_columns(test_db_session, dataset, [{"name": "pop", "type": pg_type}])
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, dataset)
        widget = _widget("indicator", layer_id)
        await _with_widget(client, admin_auth_header, map_id, widget)
        filter_ = ["==", ["get", "pop"], 10**400]

        resp = await _save(
            route, client, admin_auth_header, map_id, dataset, layer_id, filter_, widget
        )

        assert resp.status_code == 200, resp.text


def test_a_boolean_literal_swapped_for_a_number_counts_as_a_changed_filter():
    booleans = ["in", ["get", "flag"], ["literal", [True, False]]]
    numbers = ["in", ["get", "flag"], ["literal", [1, 0]]]
    assert filter_changed(booleans, numbers)
    assert not filter_changed(
        booleans, ["in", ["get", "flag"], ["literal", [True, False]]]
    )


async def _without_the_filtered_column(session):
    admin_id = await get_user_id(session, "admin")
    return await create_dataset(
        session, created_by=admin_id, column_info=[{"name": "other", "type": "text"}]
    )


async def test_a_layer_moved_to_another_dataset_under_the_same_filter_is_checked(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    source = await _without_the_filtered_column(test_db_session)
    async with _dropped(test_db_session) as target:
        map_id, (layer_id,) = await _map_with_layers(client, admin_auth_header, source)
        widget = _widget("indicator", layer_id)
        await _store(test_db_session, map_id, {"version": 1, "widgets": [widget]})
        # Dropped on the source, which has no "kind" column, so it counted nothing.
        await test_db_session.execute(
            text(
                "UPDATE catalog.map_layers SET filter = CAST(:f AS jsonb) WHERE id = :id"
            ),
            {"f": json.dumps(_listing(1001)), "id": uuid.UUID(layer_id)},
        )
        await test_db_session.commit()
        admin_id = uuid.UUID(str(await get_user_id(test_db_session, "admin")))

        async with db_module.async_session() as session:
            with pytest.raises(HTTPException) as refused:
                await update_map(
                    session,
                    uuid.UUID(map_id),
                    layers=[
                        {
                            "id": uuid.UUID(layer_id),
                            "dataset_id": target.id,
                            "filter": _listing(1001),
                        }
                    ],
                    user=await session.get(User, admin_id),
                    keep_widgets_of=[uuid.UUID(layer_id)],
                )

        assert refused.value.status_code == 422
        assert refused.value.detail["widgets"] == [
            {"id": widget["id"], "layer_id": layer_id, "reason": "filter_too_large"}
        ]


async def test_a_resent_widget_on_a_layer_moved_under_the_same_filter_is_checked(
    test_db_session,
):
    source = await _without_the_filtered_column(test_db_session)
    async with _dropped(test_db_session) as target:
        layer = MapLayer(
            id=uuid.uuid4(), dataset_id=target.id, filter=_listing(1001), sort_order=0
        )
        widget = _widget("indicator", layer.id)
        stored = {"version": 1, "widgets": [widget]}

        refusals = await widget_filter_refusals(
            test_db_session,
            DashboardConfigInput.model_validate(stored),
            [layer],
            (),
            stored,
            {layer.id: (source.id, _listing(1001))},
        )

        assert refusals == {widget["id"]: "filter_too_large"}
