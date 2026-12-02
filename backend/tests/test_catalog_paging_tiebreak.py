"""Offset paging over rows that share a timestamp is stable.

Rows written in one transaction share ``created_at``, so ordering by the
timestamp alone leaves their order to the planner and a page boundary can
repeat or drop a row. Each listing breaks ties on the primary key.
"""

import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient

from app.modules.catalog.collections.models import Collection, CollectionDataset
from app.modules.catalog.collections.service import (
    get_dataset_collections,
    list_collections,
)
from app.modules.catalog.search.saved import SavedSearch, list_saved_searches
from app.processing.raster.models import VrtGeneration
from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.anyio

_TIED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
_IDS = [uuid.UUID(f"00000000-0000-0000-0000-00000000000{n}") for n in range(1, 5)]
# Inserted out of id order so physical order differs from the tiebreak order.
_INSERT_ORDER = [_IDS[1], _IDS[3], _IDS[0], _IDS[2]]
_NEWEST_ID_FIRST = sorted(_IDS, reverse=True)


async def test_collections_page_through_a_shared_created_at(test_db_session):
    for row_id in _INSERT_ORDER:
        test_db_session.add(
            Collection(id=row_id, name=f"c-{row_id.int}", created_at=_TIED_AT)
        )
    await test_db_session.commit()

    seen: list[uuid.UUID] = []
    for skip in range(len(_IDS)):
        page, total = await list_collections(test_db_session, skip=skip, limit=1)
        assert total == len(_IDS)
        seen.extend(c.id for c in page)

    assert seen == _NEWEST_ID_FIRST


async def test_saved_searches_page_through_a_shared_updated_at(test_db_session):
    user_id = await get_user_id(test_db_session, "admin")
    for row_id in _INSERT_ORDER:
        test_db_session.add(
            SavedSearch(
                id=row_id,
                user_id=user_id,
                name=f"s-{row_id.int}",
                params={},
                created_at=_TIED_AT,
                updated_at=_TIED_AT,
            )
        )
    await test_db_session.commit()

    seen: list[uuid.UUID] = []
    for skip in range(len(_IDS)):
        page, _ = await list_saved_searches(
            test_db_session, user_id, skip=skip, limit=1
        )
        seen.extend(s.id for s in page)

    assert seen == _NEWEST_ID_FIRST


async def test_vrt_generations_page_through_a_shared_created_at(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    vrt = await create_dataset(
        test_db_session,
        created_by=admin_id,
        name="Tied Mosaic",
        record_type="vrt_dataset",
        source_format="geotiff",
        visibility="public",
    )
    for row_id in _INSERT_ORDER:
        test_db_session.add(
            VrtGeneration(
                id=row_id,
                vrt_dataset_id=vrt.id,
                status="completed",
                created_at=_TIED_AT,
            )
        )
    await test_db_session.commit()

    seen: list[str] = []
    for offset in range(len(_IDS)):
        resp = await client.get(
            f"/datasets/{vrt.id}/vrt/generations/",
            params={"limit": 1, "offset": offset},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, resp.text
        seen.extend(g["id"] for g in resp.json()["generations"])

    assert seen == [str(i) for i in _NEWEST_ID_FIRST]


async def test_dataset_collections_come_back_in_name_order(test_db_session):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(test_db_session, created_by=admin_id, name="Member")
    names = {_IDS[0]: "Zulu", _IDS[1]: "Alpha", _IDS[2]: "Mike"}
    for row_id in (_IDS[2], _IDS[0], _IDS[1]):
        test_db_session.add(Collection(id=row_id, name=names[row_id]))
    await test_db_session.flush()
    for row_id in (_IDS[2], _IDS[0], _IDS[1]):
        test_db_session.add(
            CollectionDataset(collection_id=row_id, dataset_id=dataset.id)
        )
    await test_db_session.commit()

    collections = await get_dataset_collections(test_db_session, dataset.id)

    assert [c.name for c in collections] == ["Alpha", "Mike", "Zulu"]
