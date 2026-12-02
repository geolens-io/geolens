"""The gallery list builds its cards without the columns it defers."""

import pytest
from httpx import AsyncClient

from app.modules.catalog.maps.models import Map
from tests.factories import get_user_id

pytestmark = pytest.mark.anyio


async def test_map_list_serializes_with_the_large_columns_deferred(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """The deferred columns are never touched while the list is built."""
    admin_id = await get_user_id(test_db_session, "admin")
    test_db_session.add(
        Map(
            name="Heavy Map",
            visibility="public",
            created_by=admin_id,
            notes="n" * 50_000,
            bookmarks=[{"name": "b", "center": [0, 0], "zoom": 1}],
            basemap_config={"style": "x"},
            plugins=[],
            dashboard_config={"version": 2, "widgets": []},
        )
    )
    await test_db_session.commit()

    resp = await client.get(
        "/maps/", params={"search": "Heavy Map"}, headers=admin_auth_header
    )

    assert resp.status_code == 200, resp.text
    assert [m["name"] for m in resp.json()["maps"]] == ["Heavy Map"]
