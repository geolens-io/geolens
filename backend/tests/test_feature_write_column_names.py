"""Feature writes store a value in any column the dataset lists, whatever its name.

Requires the Docker test database.
"""

import uuid

import pytest
from httpx import AsyncClient

from app.modules.catalog.datasets.domain.models import Dataset
from tests.factories import (
    create_named_columns_dataset,
    drop_dataset_table,
    get_user_id,
)

pytestmark = pytest.mark.anyio

POINT = {"type": "Point", "coordinates": [-74.0, 40.7]}


# Quoting, text() bind syntax, SQLAlchemy's own placeholders, PostgreSQL's
# length limit, and the names the write statements themselves use.
NAMES = [
    "name",
    "Name",
    "_notes",
    "Straßen Name",
    "Fläche (m²)",
    'dq"uote',
    ":id",
    "a::b",
    "100%",
    "%(x)s",
    "%(prop_0)s",
    "__[POSTCOMPILE_x]",
    "back\\slash",
    "back\\:slash",
    "n" * 63,
    "ü" * 31,
    "🏠",
    "123",
    "prior",
    "prop_1",
    "t",
    "it's",
]


@pytest.fixture
async def named_dataset(client: AsyncClient, test_db_session):
    dataset = await create_named_columns_dataset(
        test_db_session,
        {name: "text" for name in NAMES},
        created_by=await get_user_id(test_db_session, "admin"),
    )
    yield dataset
    await drop_dataset_table(test_db_session, dataset)


async def test_post_patch_and_put_store_every_column(
    client: AsyncClient, named_dataset: Dataset, admin_auth_header
):
    url = f"/datasets/{named_dataset.id}/features/"
    values = {name: f"new {i}" for i, name in enumerate(NAMES)}
    resp = await client.post(
        url,
        json={"geometry": POINT, "properties": values},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["properties"] == values
    gid = resp.json()["id"]

    for name in NAMES:
        values[name] = "patched"
        resp = await client.patch(
            f"{url}{gid}",
            json={"properties": {name: "patched"}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, (name, resp.text)
        assert resp.json()["properties"] == values, name

    kept = {":id": "kept", "Straßen Name": "kept"}
    resp = await client.put(
        f"{url}{gid}",
        json={"geometry": POINT, "properties": kept},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["properties"] == dict.fromkeys(NAMES) | kept


async def test_a_property_filter_applies_to_every_column(
    client: AsyncClient, named_dataset: Dataset, admin_auth_header
):
    url = f"/datasets/{named_dataset.id}/features/"
    for value in ("one", "two"):
        resp = await client.post(
            url,
            json={"geometry": POINT, "properties": dict.fromkeys(NAMES, value)},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201, resp.text

    for name in NAMES:
        resp = await client.get(url, params={name: "two"}, headers=admin_auth_header)
        assert resp.status_code == 200, (name, resp.text)
        found = [f["properties"][name] for f in resp.json()["features"]]
        assert found == ["two"], name


async def test_an_unknown_property_is_still_a_400(
    client: AsyncClient, named_dataset: Dataset, admin_auth_header
):
    for name in ("nosuchcolumn", 'x" = 1, "name', "NAME"):
        resp = await client.post(
            f"/datasets/{named_dataset.id}/features/",
            json={"geometry": POINT, "properties": {name: "x"}},
            headers=admin_auth_header,
        )

        assert resp.status_code == 400
        assert name in resp.json()["detail"]


@pytest.mark.parametrize(
    "column_name",
    ["_notes", "n" * 64],
    ids=["leading-underscore", "over-63-characters"],
)
async def test_creating_a_column_outside_the_name_rule_is_refused(
    client: AsyncClient, admin_auth_header, column_name
):
    resp = await client.post(
        "/datasets/create/",
        json={
            "title": f"Column name {uuid.uuid4().hex[:8]}",
            "columns": [{"name": column_name, "type": "text"}],
        },
        headers=admin_auth_header,
    )

    assert resp.status_code == 400, resp.text
    assert "column name" in resp.json()["detail"].lower()


async def test_creating_a_mixed_case_column_works(
    client: AsyncClient, admin_auth_header
):
    resp = await client.post(
        "/datasets/create/",
        json={
            "title": f"Column name {uuid.uuid4().hex[:8]}",
            "columns": [{"name": "Notes", "type": "text"}],
        },
        headers=admin_auth_header,
    )

    assert resp.status_code in (200, 201), resp.text


async def test_a_write_to_a_generated_column_is_refused(
    client: AsyncClient, admin_auth_header, test_db_session
):
    dataset = await create_named_columns_dataset(
        test_db_session,
        {"note": "text", "calc x": "integer GENERATED ALWAYS AS (1) STORED"},
        created_by=await get_user_id(test_db_session, "admin"),
    )
    url = f"/datasets/{dataset.id}/features/"
    created = await client.post(
        url,
        json={"geometry": POINT, "properties": {"note": "kept"}},
        headers=admin_auth_header,
    )
    assert created.status_code == 201, created.text
    feature = f"{url}{created.json()['id']}"

    for send, body in (
        (client.patch, {"properties": {"note": "lost", "calc x": 2}}),
        (client.put, {"geometry": POINT, "properties": {"note": "lost"}}),
    ):
        resp = await send(feature, json=body, headers=admin_auth_header)
        assert resp.status_code == 400, resp.text
        assert "computed" in resp.json()["detail"]
    kept = await client.get(feature, headers=admin_auth_header)
    assert kept.json()["properties"] == {"note": "kept", "calc x": 1}
    await drop_dataset_table(test_db_session, dataset)
