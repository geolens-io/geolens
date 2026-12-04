"""An admin's publish key reads collection summaries at its own scope, cached or not."""

import uuid

import pytest
from httpx import AsyncClient

from app.modules.catalog.search.router import _COLLECTION_META_CACHE
from tests.factories import create_dataset, create_user

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _clear_collection_cache():
    _COLLECTION_META_CACHE.clear()
    yield
    _COLLECTION_META_CACHE.clear()


async def _keywords(client: AsyncClient, headers: dict) -> list[str]:
    resp = await client.get("/collections/datasets", headers=headers)
    assert resp.status_code == 200, resp.text
    return (resp.json().get("summaries") or {}).get("keywords") or []


async def test_publish_key_does_not_read_its_admins_cached_summaries(
    client: AsyncClient, admin_auth_header: dict, test_db_session, clean_tables
):
    _, editor_id = await create_user(client, admin_auth_header, "editor")
    keyword = f"secret-{uuid.uuid4().hex[:8]}"
    await create_dataset(
        test_db_session,
        created_by=uuid.UUID(str(editor_id)),
        name="Editor's private parcels",
        visibility="private",
        keywords=[keyword],
    )
    await test_db_session.commit()
    resp = await client.post(
        "/auth/api-keys/",
        json={"name": "Publisher", "scope": "publish"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text
    publish = {"X-Api-Key": resp.json()["key"]}

    assert keyword not in await _keywords(client, publish)
    _COLLECTION_META_CACHE.clear()

    assert keyword in await _keywords(client, admin_auth_header)
    assert keyword not in await _keywords(client, publish)
