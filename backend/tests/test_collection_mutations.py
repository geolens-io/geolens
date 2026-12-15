"""Collection PATCH semantics and post-commit catalog cache changes."""

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from app.modules.audit.models import AuditLog
from app.modules.catalog.collections.models import Collection
from app.platform.cache.generation import cache_generation
from tests import conftest
from tests.factories import create_collection_via_api, create_dataset, get_user_id


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({}, "old"),
        ({"description": None}, None),
        ({"description": ""}, ""),
        ({"description": "new"}, "new"),
    ],
)
async def test_patch_description(
    client, admin_auth_header, test_db_session, body, expected
):
    collection = await create_collection_via_api(
        client, admin_auth_header, description="old"
    )
    path = f"/catalog/collections/{collection['id']}"
    response = await client.patch(path, headers=admin_auth_header, json=body)
    assert response.status_code == 200
    assert response.json()["description"] == expected
    assert (await client.get(path)).json()["description"] == expected
    details = await test_db_session.scalar(
        select(AuditLog.details).where(
            AuditLog.action == "collection.update",
            AuditLog.resource_id == uuid.UUID(collection["id"]),
        )
    )
    assert details == body


@pytest.mark.parametrize("concurrent", [False, True])
async def test_conflicting_renames_have_one_winner(
    client, admin_auth_header, test_db_session, concurrent
):
    ids = [
        (await create_collection_via_api(client, admin_auth_header))["id"]
        for _ in range(2)
    ]
    name = f"target-{uuid.uuid4()}"
    writes = [
        client.patch(
            f"/catalog/collections/{id_}",
            headers=admin_auth_header,
            json={"name": name},
        )
        for id_ in ids
    ]
    results = (
        await asyncio.gather(*writes)
        if concurrent
        else [await write for write in writes]
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(r.json()["id"] for r in results if r.status_code == 200)
    for id_ in ids:
        fresh = (await client.get(f"/catalog/collections/{id_}")).json()
        assert (fresh["name"] == name) == (id_ == winner)
    events = await test_db_session.scalars(
        select(AuditLog.resource_id).where(
            AuditLog.action == "collection.update",
            AuditLog.resource_id.in_([uuid.UUID(i) for i in ids]),
        )
    )
    assert events.all() == [uuid.UUID(winner)]


async def test_tenant_collection_rename_conflict(
    client, admin_auth_header, test_db_session
):
    tenant = uuid.uuid4()
    first = Collection(tenant_id=tenant, name=uuid.uuid4().hex)
    second = Collection(tenant_id=tenant, name=uuid.uuid4().hex)
    test_db_session.add_all([first, second])
    await test_db_session.commit()

    response = await client.patch(
        f"/catalog/collections/{second.id}",
        headers=admin_auth_header,
        json={"name": first.name},
    )
    assert response.status_code == 409
    assert (
        response.json()["detail"]
        == f"Collection with name '{first.name}' already exists"
    )


@pytest.fixture
def one_connection(monkeypatch):
    def small_pool(url):
        return create_async_engine(url, pool_size=1, max_overflow=0, pool_timeout=0.25)

    monkeypatch.setattr(conftest, "_make_test_async_engine", small_pool)


async def test_catalog_generation_with_one_connection(
    one_connection, client, admin_auth_header, test_db_session, monkeypatch
):
    async def generation():
        value = await cache_generation(test_db_session, "catalog")
        await test_db_session.commit()
        return value

    async def names():
        response = await client.get("/catalog/collections/", headers=admin_auth_header)
        return {c["name"] for c in response.json()["collections"]}

    name = uuid.uuid4().hex
    before = await generation()
    assert name not in await names()
    collection = await create_collection_via_api(client, admin_auth_header, name)
    assert await generation() == before + 1
    assert name in await names()

    path = f"/catalog/collections/{collection['id']}"
    response = await client.patch(
        path, headers=admin_auth_header, json={"name": name + "2"}
    )
    assert response.json()["name"] == name + "2"
    assert await generation() == before + 2
    assert name + "2" in await names()

    monkeypatch.setattr(
        "app.platform.cache.advance_cache_generation", AsyncMock(return_value=False)
    )
    response = await client.patch(
        path, headers=admin_auth_header, json={"name": name + "3"}
    )
    assert response.status_code == 200
    assert await generation() == before + 2
    assert name + "3" in await names()


async def test_dataset_generation_with_one_connection(
    one_connection, client, admin_auth_header, test_db_session
):
    admin = await get_user_id(test_db_session, "admin")
    ds = await create_dataset(test_db_session, created_by=admin)
    before = await cache_generation(test_db_session, "catalog")
    await test_db_session.commit()
    response = await client.patch(
        f"/datasets/{ds.id}",
        headers=admin_auth_header,
        json={"data_vintage_start": "2020-01-01"},
    )
    assert response.status_code == 200
    assert await cache_generation(test_db_session, "catalog") == before + 1
    await test_db_session.commit()
    response = await client.post(
        f"/records/{ds.record_id}/distributions/",
        headers=admin_auth_header,
        json={
            "distribution_type": "api",
            "format": "json",
            "url": "https://example.org/a",
        },
    )
    assert response.status_code == 201
    assert await cache_generation(test_db_session, "catalog") == before + 2
