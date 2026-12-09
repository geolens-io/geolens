"""A map republish that moves a layer and adds another takes every dataset
its save holds in one id-ordered statement, so a writer that takes two of
them for update in id order, as a relationship create does, queues behind it
instead of deadlocking with it."""

from __future__ import annotations

import asyncio
import uuid

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError

import app.core.db as db_module
from app.modules.auth.models import User
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.maps.models import Map, MapLayer
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import apply_manifest
from tests.test_dataset_delete_shared_maps import _vector_dataset
from tests.test_embed_tokens import _cleanup_data_table
from tests.test_manifest_maps_dry_run import _body, _http_request, _layer, _person
from tests.test_map_share_waits_on_dataset_change import _drain, _until_blocked

pytestmark = pytest.mark.usefixtures("_init_tile_pool_for_tests")


async def _publish(session, owner, key: str, layers: list[dict]):
    body = _body(
        {"key": key, "name": "Parks", "styling": "keep", "layers": layers},
        dry_run=False,
    )
    response = await apply_manifest(
        session, ManifestApplyRequest.model_validate(body), owner, _http_request()
    )
    [result] = response.maps
    return result


@pytest.fixture
async def world(client: AsyncClient, admin_auth_header: dict, test_db_session):
    """An editor's map whose keyed layer is on one of three of the editor's
    datasets: ``added``, the lowest id, and ``left`` and ``reached``."""
    owner, _ = await _person(client, test_db_session, admin_auth_header)
    datasets = sorted(
        [await _vector_dataset(test_db_session, owner.id) for _ in range(3)],
        key=lambda dataset: dataset.id,
    )
    added, left, reached = (dataset.id for dataset in datasets)
    tables = [dataset.table_name for dataset in datasets]
    key = f"move-lock-{uuid.uuid4().hex[:8]}"
    created = await _publish(
        test_db_session, owner, key, [_layer("parks", dataset_id=str(left))]
    )
    assert created.action == "create", created
    yield {
        "owner": owner,
        "key": key,
        "added": added,
        "left": left,
        "reached": reached,
    }
    await test_db_session.rollback()
    await test_db_session.execute(sa.delete(Map).where(Map.id == created.map_id))
    await test_db_session.commit()
    for table in tables:
        await _cleanup_data_table(test_db_session, table)


@pytest.fixture
async def children():
    tasks: list[asyncio.Task] = []
    yield tasks
    await _drain(tasks)


async def _move_and_add(world):
    """Move the keyed layer from ``left`` to ``reached`` and add one on
    ``added``, keeping the map's styling, in a session of its own."""
    async with db_module.async_session() as session:
        return await _publish(
            session,
            world["owner"],
            world["key"],
            [
                _layer("parks", dataset_id=str(world["reached"])),
                _layer("more", dataset_id=str(world["added"])),
            ],
        )


async def _take_for_update_nowait(holder, dataset_id: uuid.UUID) -> bool:
    """Whether ``holder`` takes the dataset row for update without waiting."""
    try:
        async with holder.begin_nested():
            await holder.execute(
                sa.select(Dataset.id)
                .where(Dataset.id == dataset_id)
                .with_for_update(nowait=True)
            )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            return False
        raise
    return True


async def test_a_move_and_an_add_wait_on_the_lowest_dataset_holding_no_other(
    world, children
):
    async with db_module.async_session() as holder:
        await holder.execute(
            sa.select(Dataset.id).where(Dataset.id == world["added"]).with_for_update()
        )
        children.append(asyncio.create_task(_move_and_add(world)))
        await _until_blocked(holder, children[0])

        # The second dataset a relationship create would take, in id order.
        free = {
            name: await _take_for_update_nowait(holder, world[name])
            for name in ("left", "reached")
        }
        await holder.rollback()

    result = await children[0]
    assert free == {"left": True, "reached": True}
    assert result.action == "update", result
    async with db_module.async_session() as session:
        on = set(
            await session.scalars(
                sa.select(MapLayer.dataset_id)
                .join(Map, Map.id == MapLayer.map_id)
                .where(Map.manifest_key == world["key"])
            )
        )
    assert on == {world["added"], world["reached"]}


async def test_a_dataset_the_caller_cannot_read_is_not_waited_on(
    world, test_db_session
):
    """A layer naming another account's private dataset refuses the map as
    it would with nobody holding that dataset's row."""
    admin = await test_db_session.scalar(
        sa.select(User).where(User.username == "admin")
    )
    private = await _vector_dataset(test_db_session, admin.id, visibility="private")
    try:
        async with db_module.async_session() as holder:
            await holder.execute(
                sa.select(Dataset.id).where(Dataset.id == private.id).with_for_update()
            )
            async with db_module.async_session() as session:
                result = await _publish(
                    session,
                    world["owner"],
                    world["key"],
                    [
                        _layer("parks", dataset_id=str(world["reached"])),
                        _layer("secret", dataset_id=str(private.id)),
                    ],
                )
            await holder.rollback()
    finally:
        await _cleanup_data_table(test_db_session, private.table_name)

    assert result.action == "error", result
    assert [message.layer for message in result.messages] == ["secret"]


async def test_a_kept_layer_on_a_dataset_the_caller_cannot_read_is_not_waited_on(
    world, test_db_session
):
    """Its layer stays as it is, so the save never takes that dataset."""
    admin = await test_db_session.scalar(
        sa.select(User).where(User.username == "admin")
    )
    hidden = await _vector_dataset(test_db_session, admin.id)
    key = f"{world['key']}-kept"
    created = await _publish(
        test_db_session,
        world["owner"],
        key,
        [
            _layer("parks", dataset_id=str(world["left"])),
            _layer("secret", dataset_id=str(hidden.id)),
        ],
    )
    assert created.action == "create", created
    await test_db_session.execute(
        sa.update(Record)
        .where(Record.id == hidden.record_id)
        .values(visibility="private")
    )
    await test_db_session.commit()
    try:
        async with db_module.async_session() as holder:
            await holder.execute(
                sa.select(Dataset.id).where(Dataset.id == hidden.id).with_for_update()
            )
            async with db_module.async_session() as session:
                result = await _publish(
                    session,
                    world["owner"],
                    key,
                    [
                        _layer("parks", dataset_id=str(world["reached"])),
                        _layer("secret", dataset_id=str(world["added"])),
                    ],
                )
            await holder.rollback()
        async with db_module.async_session() as session:
            on = set(
                await session.scalars(
                    sa.select(MapLayer.dataset_id).where(
                        MapLayer.map_id == created.map_id
                    )
                )
            )
    finally:
        await test_db_session.execute(sa.delete(Map).where(Map.id == created.map_id))
        await test_db_session.commit()
        await _cleanup_data_table(test_db_session, hidden.table_name)

    assert result.action == "update", result
    assert on == {world["reached"], hidden.id}
