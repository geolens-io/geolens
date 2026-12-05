"""A map's updated_at only moves forward, and a dataset delete moves it for each map that drew the dataset."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update

import app.core.db as db_module
from app.modules.catalog.maps.models import Map
from app.modules.catalog.maps.service_layers import touch_map
from tests.factories import create_map_via_api, get_user_id
from tests.test_dataset_delete_shared_maps import _delete, _vector_dataset
from tests.test_embed_tokens import _cleanup_data_table
from tests.test_map_dashboard_config import _map_with_layers

pytestmark = pytest.mark.usefixtures("_init_tile_pool_for_tests")


async def _version(client: AsyncClient, headers: dict, map_id: str) -> str:
    resp = await client.get(f"/maps/{map_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["updated_at"]


async def _rename(client, headers, map_id: str, expected: str):
    return await client.put(
        f"/maps/{map_id}",
        json={
            "name": f"Renamed {uuid.uuid4().hex[:6]}",
            "expected_updated_at": expected,
        },
        headers=headers,
    )


async def _stored_version(map_id: str):
    async with db_module.async_session() as session:
        return await session.scalar(
            select(Map.updated_at).where(Map.id == uuid.UUID(map_id))
        )


@pytest.mark.parametrize("bulk", [False, True])
async def test_a_dataset_delete_moves_the_version_of_each_map_that_drew_it(
    client: AsyncClient, admin_auth_header: dict, test_db_session, bulk: bool
):
    admin_id = await get_user_id(test_db_session, "admin")
    deleted = await _vector_dataset(test_db_session, admin_id)
    kept = await _vector_dataset(test_db_session, admin_id)
    try:
        beside, _ = await _map_with_layers(client, admin_auth_header, kept, deleted)
        alone, _ = await _map_with_layers(client, admin_auth_header, deleted)
        untouched, _ = await _map_with_layers(client, admin_auth_header, kept)
        before = {
            map_id: await _version(client, admin_auth_header, map_id)
            for map_id in (beside, alone, untouched)
        }

        if bulk:
            resp = await client.post(
                "/datasets/bulk-delete/",
                json={
                    "datasets": [
                        {
                            "dataset_id": str(deleted.id),
                            "confirm_title": deleted.record.title,
                        }
                    ]
                },
                headers=admin_auth_header,
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["deleted"] == 1, resp.text
        else:
            resp = await _delete(client, deleted, admin_auth_header)
            assert resp.status_code == 204, resp.text

        for map_id in (beside, alone):
            stale = await _rename(client, admin_auth_header, map_id, before[map_id])
            assert stale.status_code == 409, stale.text
            assert stale.json()["detail"]["code"] == "stale_write"
            current = await _version(client, admin_auth_header, map_id)
            assert current != before[map_id]
            fresh = await _rename(client, admin_auth_header, map_id, current)
            assert fresh.status_code == 200, fresh.text
        assert await _version(client, admin_auth_header, untouched) == before[untouched]
    finally:
        await _cleanup_data_table(test_db_session, deleted.table_name)
        await _cleanup_data_table(test_db_session, kept.table_name)


@pytest.mark.parametrize("write", ["layers", "map_row"])
async def test_a_write_from_a_transaction_that_started_earlier_still_moves_the_version_forward(
    client: AsyncClient, admin_auth_header: dict, write: str
):
    map_id = (await create_map_via_api(client, admin_auth_header))["id"]

    async with db_module.async_session() as earlier:
        # Fixes the transaction's now() before the other write commits.
        await earlier.execute(text("SELECT now()"))
        first = await _rename(
            client,
            admin_auth_header,
            map_id,
            await _version(client, admin_auth_header, map_id),
        )
        assert first.status_code == 200, first.text
        committed = await _stored_version(map_id)

        if write == "layers":
            await touch_map(earlier, uuid.UUID(map_id))
        else:
            await earlier.execute(
                update(Map)
                .where(Map.id == uuid.UUID(map_id))
                .values(description="Written later")
            )
        await earlier.commit()

    assert await _stored_version(map_id) > committed
    stale = await _rename(client, admin_auth_header, map_id, first.json()["updated_at"])
    assert stale.status_code == 409, stale.text
