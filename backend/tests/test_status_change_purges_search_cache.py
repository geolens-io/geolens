"""Unpublishing a dataset takes it out of anonymous search at once."""

import uuid

import pytest
from httpx import AsyncClient

from app.platform.cache import get_cache
from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
async def _reset_search_cache(client: AsyncClient):
    await get_cache().delete_pattern("catalog:*")
    yield
    await get_cache().delete_pattern("catalog:*")


async def _anonymous_hits(client: AsyncClient, slug: str) -> int:
    resp = await client.get("/search/datasets/", params={"q": slug})
    assert resp.status_code == 200, resp.text
    return resp.json()["numberMatched"]


@pytest.mark.parametrize(
    ("route", "status"), [("status", "internal"), ("target-status", "draft")]
)
async def test_unpublish_leaves_anonymous_search(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    route: str,
    status: str,
):
    slug = f"unpub{uuid.uuid4().hex[:10]}"
    dataset = await create_dataset(
        test_db_session,
        created_by=await get_user_id(test_db_session, "admin"),
        name=f"Parcels {slug}",
    )
    await test_db_session.commit()
    assert await _anonymous_hits(client, slug) == 1

    resp = await client.patch(
        f"/datasets/{dataset.id}/{route}/",
        json={"status": status},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text

    assert await _anonymous_hits(client, slug) == 0
