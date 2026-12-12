"""The session fence refuses a write to a map, its layers or a sharing grant
that nobody was judged for, or that follows a lock taken after the caller
was last judged.

Sessions a test opens are unfenced unless it asks for
``fenced_test_sessions``, as every test here does.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as db_module
from app.modules.auth.models import User
from app.modules.catalog.datasets.domain.models import Record
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.write_recheck import recheck_after_locks
from app.platform.write_fence import UncheckedWrite, system_write, write_scope
from app.processing.ingest.manifest_publication import settle_created_publication
from tests.factories import create_dataset
from tests.test_layer_write_read_recheck import _layer_count, _map
from tests.write_recheck_races import people  # noqa: F401 - fixture

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("fenced_test_sessions", "clean_tables"),
]


@pytest.fixture
async def fenced(people: dict):  # noqa: F811
    # After ``people``, so it lets go of its rows before they are deleted.
    async with db_module.async_session() as session:
        yield session


@pytest.fixture
async def owned_map(client: AsyncClient, people: dict) -> tuple:  # noqa: F811
    headers, owner_id = people["owner"]
    return await _map(client, headers), owner_id


async def _name(session: AsyncSession, map_id: uuid.UUID) -> str:
    return await session.scalar(
        select(Map.name)
        .where(Map.id == map_id)
        .execution_options(populate_existing=True)
    )


async def _judged_as(session: AsyncSession, owner_id: uuid.UUID) -> None:
    write_scope(session).act_as(await session.get(User, owner_id))
    await recheck_after_locks(session)


@pytest.mark.parametrize("through", ["unit of work", "statement"])
async def test_a_write_nobody_was_judged_for_is_refused(
    fenced: AsyncSession, test_db_session: AsyncSession, owned_map: tuple, through: str
) -> None:
    map_id, _ = owned_map
    before = await _name(test_db_session, map_id)

    with pytest.raises(UncheckedWrite, match="no caller to judge"):
        if through == "statement":
            await fenced.execute(
                update(Map).where(Map.id == map_id).values(name="Renamed")
            )
        else:
            (await fenced.get(Map, map_id)).name = "Renamed"
            await fenced.flush()

    await fenced.rollback()
    assert await _name(test_db_session, map_id) == before


async def test_a_write_after_a_lock_nothing_was_judged_after_is_refused(
    fenced: AsyncSession, test_db_session: AsyncSession, owned_map: tuple
) -> None:
    map_id, owner_id = owned_map
    await _judged_as(fenced, owner_id)
    map_obj = (
        await fenced.execute(select(Map).where(Map.id == map_id).with_for_update())
    ).scalar_one()
    map_obj.name = "Renamed"

    with pytest.raises(UncheckedWrite, match="follows a lock"):
        await fenced.flush()

    # Judged again with the row held, the same write goes through.
    await recheck_after_locks(fenced)
    await fenced.commit()
    assert await _name(test_db_session, map_id) == "Renamed"


async def test_a_lock_after_the_last_judgement_stops_the_commit(
    fenced: AsyncSession, test_db_session: AsyncSession, owned_map: tuple
) -> None:
    map_id, owner_id = owned_map
    before = await _name(test_db_session, map_id)
    await _judged_as(fenced, owner_id)
    (await fenced.get(Map, map_id)).name = "Renamed"
    await fenced.flush()
    await fenced.execute(select(Map.id).where(Map.id == map_id).with_for_update())

    with pytest.raises(UncheckedWrite, match="after recheck_after_locks"):
        await fenced.commit()

    await fenced.rollback()
    assert await _name(test_db_session, map_id) == before


async def test_a_new_layer_on_a_dataset_the_transaction_does_not_hold_is_refused(
    fenced: AsyncSession, test_db_session: AsyncSession, owned_map: tuple
) -> None:
    """Its foreign key would wait on the dataset after the write was judged."""
    map_id, owner_id = owned_map
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    dataset_id = dataset.id
    await test_db_session.commit()
    await fenced.execute(select(Map.id).where(Map.id == map_id).with_for_update())
    write_scope(fenced).hold("maps", [map_id])
    await _judged_as(fenced, owner_id)
    fenced.add(MapLayer(map_id=map_id, dataset_id=dataset_id, sort_order=0))

    with pytest.raises(UncheckedWrite, match="references dataset_id"):
        await fenced.flush()

    await fenced.rollback()
    assert await _layer_count(test_db_session, map_id) == 0


async def test_only_a_records_visibility_is_fenced(
    fenced: AsyncSession, test_db_session: AsyncSession, owned_map: tuple
) -> None:
    _, owner_id = owned_map
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    record_id = dataset.record_id
    await test_db_session.commit()
    record = update(Record).where(Record.id == record_id)

    await fenced.execute(record.values(title="Retitled"))
    with pytest.raises(UncheckedWrite, match="no caller to judge"):
        await fenced.execute(record.values(visibility="private"))


async def test_a_system_write_needs_no_caller(
    fenced: AsyncSession, test_db_session: AsyncSession, owned_map: tuple
) -> None:
    map_id, _ = owned_map

    with system_write(fenced, "a fence test's sweep"):
        (await fenced.get(Map, map_id)).name = "Swept"
        await fenced.commit()

    assert await _name(test_db_session, map_id) == "Swept"


async def test_a_worker_narrows_the_record_it_created_for_no_caller(
    fenced: AsyncSession, test_db_session: AsyncSession, owned_map: tuple
) -> None:
    """A create whose publication settles narrower than the record was stored
    with writes its visibility on the worker's session, which has no caller."""
    _, owner_id = owned_map
    dataset = await create_dataset(
        test_db_session, created_by=owner_id, visibility="internal"
    )
    record_id = dataset.record_id
    await test_db_session.commit()

    record = await fenced.get(Record, record_id)
    await settle_created_publication(fenced, None, record, {"visibility": "private"})
    await fenced.commit()

    assert (
        await test_db_session.scalar(
            select(Record.visibility)
            .where(Record.id == record_id)
            .execution_options(populate_existing=True)
        )
        == "private"
    )
