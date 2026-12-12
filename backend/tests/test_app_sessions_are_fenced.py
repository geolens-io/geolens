"""The sessions the app opens for a request and for a worker task are
fenced, with no help from the test: an unjudged write to a map raises on
them. The other fence tests ask for ``fenced_test_sessions``; these two
must not, since they check what the app does on its own.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.maps import service_layers
from app.modules.catalog.maps.models import Map
from app.platform.write_fence import Standing, UncheckedWrite
from app.processing.ingest.tasks_common import _job_phase_session
from tests.factories import create_dataset
from tests.test_layer_write_read_recheck import _layer_count, _map
from tests.write_recheck_races import people  # noqa: F401 - fixture

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("clean_tables")]


async def test_a_request_session_refuses_a_layer_nobody_was_judged_for(
    client: AsyncClient,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers, owner_id = people["owner"]
    dataset_id = (await create_dataset(test_db_session, created_by=owner_id)).id
    await test_db_session.commit()
    map_id = await _map(client, headers)

    async def judged_nothing(session: AsyncSession) -> Standing:
        return Standing(None)

    monkeypatch.setattr(service_layers, "recheck_after_locks", judged_nothing)
    with pytest.raises(UncheckedWrite):
        await client.post(
            f"/maps/{map_id}/layers",
            json={"dataset_id": str(dataset_id)},
            headers=headers,
        )

    assert await _layer_count(test_db_session, map_id) == 0


async def test_a_worker_session_refuses_a_map_write_for_no_caller(
    client: AsyncClient,
    people: dict,  # noqa: F811
) -> None:
    headers, _ = people["owner"]
    map_id = await _map(client, headers)

    async with _job_phase_session(uuid.uuid4(), phase="publish") as (session, job):
        assert job is None
        with pytest.raises(UncheckedWrite, match="no caller to judge"):
            await session.execute(
                update(Map).where(Map.id == map_id).values(name="Renamed")
            )
