"""A filter geometry PostGIS refuses is the caller's mistake on every dataset route."""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError, InternalError

from app.modules.catalog.datasets.domain.models import Dataset
from app.standards.ogc.filtering import MAX_FEATURE_FILTER_LENGTH

from tests.factories import get_user_id
from tests.test_analysis_layer_filter import KEEP, _create_points, _create_squares

pytestmark = pytest.mark.anyio

_REFUSED = "Invalid spatial filter geometry"


def _touching(*positions: list[float]) -> dict:
    line = {"type": "LineString", "coordinates": list(positions)}
    return {"op": "s_intersects", "args": [{"property": "geometry"}, line]}


ONE_POSITION = _touching([0, 0])
TWO_POSITIONS = _touching([0, 0], [0.003, 0])


@pytest.fixture
async def points(test_db_session) -> Dataset:
    admin_id = await get_user_id(test_db_session, "admin")
    return await _create_points(test_db_session, created_by=admin_id)


@pytest.fixture
async def squares(test_db_session) -> Dataset:
    admin_id = await get_user_id(test_db_session, "admin")
    return await _create_squares(test_db_session, created_by=admin_id)


async def _rows(client: AsyncClient, points: Dataset, expr: dict):
    return await client.get(
        f"/datasets/{points.id}/rows/", params={"filter": json.dumps(expr)}
    )


async def _count_in_view(client: AsyncClient, points: Dataset, expr: dict):
    return await client.post(
        f"/datasets/{points.id}/aggregate/",
        json={"op": "count", "filter": expr, "bbox": [-1, -1, 1, 1]},
    )


async def test_rows_answer_400(client: AsyncClient, points: Dataset):
    refused = await _rows(client, points, ONE_POSITION)
    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"] == _REFUSED

    accepted = await _rows(client, points, TWO_POSITIONS)
    assert accepted.status_code == 200, accepted.text
    assert [row["gid"] for row in accepted.json()["rows"]] == [1, 2, 3]


async def test_an_aggregate_over_a_view_answers_422(
    client: AsyncClient, points: Dataset
):
    refused = await _count_in_view(client, points, ONE_POSITION)
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == {
        "code": "query_data_error",
        "message": _REFUSED,
    }

    accepted = await _count_in_view(client, points, TWO_POSITIONS)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["result"]["count"] == 3


async def test_saving_an_analysis_answers_422(
    client: AsyncClient, admin_auth_header: dict, points: Dataset
):
    resp = await client.post(
        f"/datasets/{points.id}/analysis/materialize/",
        json={
            "operation": "buffer",
            "distance_meters": 10,
            "title": "Buffer",
            "filter": ONE_POSITION,
        },
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == _REFUSED


@pytest.mark.parametrize("action", ["preview", "materialize"])
async def test_a_mask_layer_filter_answers_422(
    client: AsyncClient,
    admin_auth_header: dict,
    points: Dataset,
    squares: Dataset,
    action: str,
):
    body = {
        "operation": "clip",
        "mask_dataset_id": str(squares.id),
        "mask_filter": ONE_POSITION,
    }
    if action == "materialize":
        body["title"] = "Clip"

    resp = await client.post(
        f"/datasets/{points.id}/analysis/{action}/",
        json=body,
        headers=admin_auth_header,
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == _REFUSED


# Within the length limit as the request is compiled, and past it with the spaces
# and escapes json.dumps adds by default.
_LONG = {
    "op": "or",
    "args": [{"op": "=", "args": [{"property": "kind"}, "\u4fdd\u7559"]}] * 190,
}


async def test_a_long_filter_keeps_the_answer_for_its_geometry(
    client: AsyncClient, points: Dataset
):
    long = {"op": "and", "args": [_LONG, ONE_POSITION]}
    compact = json.dumps(long, ensure_ascii=False, separators=(",", ":"))
    assert len(compact) < MAX_FEATURE_FILTER_LENGTH < len(json.dumps(_LONG))

    rows = await _rows(client, points, long)
    assert (rows.status_code, rows.json()["detail"]) == (400, _REFUSED)

    view = await _count_in_view(client, points, long)
    assert view.status_code == 422, view.text
    assert view.json()["detail"] == {"code": "query_data_error", "message": _REFUSED}


class _Canceled(Exception):
    sqlstate = "57014"


async def test_a_long_filter_that_times_out_is_a_503(
    client: AsyncClient,
    admin_auth_header: dict,
    points: Dataset,
    monkeypatch: pytest.MonkeyPatch,
):
    async def time_out(*args, **kwargs):
        raise DBAPIError("SELECT", {}, _Canceled("canceling statement"))

    api = "app.modules.catalog.datasets.api"
    monkeypatch.setattr(f"{api}.router_data.get_dataset_rows", time_out)
    monkeypatch.setattr(f"{api}.router_analysis.resolve_source_feature_count", time_out)

    rows = await _rows(client, points, _LONG)
    assert rows.status_code == 503, rows.text

    saved = await client.post(
        f"/datasets/{points.id}/analysis/materialize/",
        json={
            "operation": "buffer",
            "distance_meters": 10,
            "title": "Buffer",
            "filter": _LONG,
        },
        headers=admin_auth_header,
    )
    assert saved.status_code == 503, saved.text
    assert saved.json()["detail"] == rows.json()["detail"]


class _TableSwapped(Exception):
    sqlstate = "XX000"


@pytest.mark.parametrize("route", ["rows", "aggregate"])
async def test_an_internal_database_error_blames_only_a_spatial_filter(
    client: AsyncClient,
    points: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
):
    """PostGIS and PostgreSQL's own faults share one SQLSTATE."""

    async def fail(*args, **kwargs):
        raise InternalError(
            "SELECT", {}, _TableSwapped("could not open relation with OID 12345")
        )

    datasets = "app.modules.catalog.datasets"
    monkeypatch.setattr(f"{datasets}.api.router_data.get_dataset_rows", fail)
    monkeypatch.setattr(f"{datasets}.domain.aggregate.planner_row_estimate", fail)
    request = {"rows": _rows, "aggregate": _count_in_view}[route]

    resp = await request(client, points, TWO_POSITIONS)
    assert resp.status_code in (400, 422), resp.text
    with pytest.raises(InternalError):
        await request(client, points, KEEP)
