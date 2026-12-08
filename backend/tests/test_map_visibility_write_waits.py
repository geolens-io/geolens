"""A visibility-only map save waits for a concurrent publish, then writes and records its own visibility."""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update

from app.modules.catalog.maps.models import Map
from tests.factories import create_map_via_api, create_user


async def _wait_for_a_blocked_writer(session) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        # The activity view is snapshotted once per transaction.
        await session.execute(text("SELECT pg_stat_clear_snapshot()"))
        blocked = (
            await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
            )
        ).scalar_one()
        if blocked:
            return
        # test-wait: poll interval until the save waits on the locked map
        await asyncio.sleep(0.1)
    pytest.fail("the save never waited on the locked map")


async def test_a_visibility_save_waiting_on_a_publish_writes_its_visibility(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.modules.catalog.maps.service_layers._LAYER_LOCK_TIMEOUT", "30s"
    )
    owner_headers, _ = await create_user(client, admin_auth_header, "editor")
    created = await create_map_via_api(client, owner_headers)
    assert created["visibility"] == "private"
    map_id = uuid.UUID(created["id"])

    await test_db_session.execute(
        update(Map).where(Map.id == map_id).values(visibility="public")
    )
    save = asyncio.create_task(
        client.put(
            f"/maps/{map_id}", json={"visibility": "private"}, headers=owner_headers
        )
    )
    try:
        await _wait_for_a_blocked_writer(test_db_session)
        await test_db_session.commit()
    finally:
        await test_db_session.rollback()
    resp = await asyncio.wait_for(save, timeout=20)

    assert resp.status_code == 200, resp.text
    assert resp.json()["visibility"] == "private"
    stored = await test_db_session.scalar(
        select(Map.visibility)
        .where(Map.id == map_id)
        .execution_options(populate_existing=True)
    )
    assert stored == "private"
    history = await client.get(f"/maps/{map_id}/history", headers=owner_headers)
    assert history.status_code == 200, history.text
    changes = [
        event["details"]
        for event in history.json()["events"]
        if event["action"] == "map.visibility_update"
    ]
    assert changes == [
        {"field": "visibility", "previous": "public", "current": "private"}
    ]
