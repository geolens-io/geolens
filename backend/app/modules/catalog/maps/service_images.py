"""Clearing the stored images of maps whose layers changed under them."""

import time
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime

import structlog
from fastapi import HTTPException, status
from sqlalchemy import Row, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.maps.service_crud import (
    discard_map_asset_objects,
    lock_map_for_asset_write,
)
from app.modules.catalog.maps.service_layers import touch_map
from app.modules.catalog.write_recheck import system_write

logger = structlog.stdlib.get_logger(__name__)

_DATASET_DELETE_MAP_BUDGET_S = 2.0


async def clear_map_images(
    session: AsyncSession,
    map_id: uuid.UUID,
    locked: Row,
    images: Iterable[str] = ("thumbnail_uri", "og_image_uri"),
) -> list[str]:
    """Point the map at none of ``images`` (both by default) without marking
    it edited. ``locked`` is the row ``lock_map_for_asset_write`` returned in
    this transaction. Does not commit.

    For a map whose layers no longer show a dataset its images may show,
    while readers are authorized against the datasets it shows now.
    Returns the keys the map pointed at, which the caller passes to
    ``discard_map_asset_objects`` once it has committed.
    """
    cleared = {image: None for image in images if getattr(locked, image)}
    if cleared:
        await session.execute(
            update(Map)
            .where(Map.id == map_id)
            .values(
                thumbnail_updated_at=datetime.now(UTC),
                updated_at=Map.updated_at,
                **cleared,
            )
        )
    return [getattr(locked, image) for image in cleared]


async def map_ids_drawing_dataset(
    session: AsyncSession, dataset_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """The ids of the maps with a layer on the dataset, read without locking them."""
    result = await session.scalars(
        select(MapLayer.map_id)
        .where(MapLayer.dataset_id == dataset_id)
        .distinct()
        .order_by(MapLayer.map_id)
    )
    return tuple(result)


async def touch_maps_after_dataset_delete(
    session: AsyncSession, map_ids: Iterable[uuid.UUID]
) -> int:
    """Move the version of each map that drew a deleted dataset and clear its
    stored images, once the delete has committed, and return how many maps
    had images cleared.

    The cascade took the map's layers without touching the map row, so a
    write naming the version read before the delete would still pass. Best
    effort: each map is written and committed in a transaction of its own,
    and all of them share one wait budget; once it is spent, a map that is
    held is skipped at once. A skipped or failed map is logged and keeps its
    version and images. Taking these rows inside the delete would deadlock
    with a builder save, which holds the map and then waits on the dataset.
    Call it last: a failure rolls the session back, which expires its
    instances.
    """
    ids = sorted(set(map_ids))
    if not ids:
        return 0
    deadline = time.monotonic() + _DATASET_DELETE_MAP_BUDGET_S
    cleared: list[tuple[uuid.UUID, list[str]]] = []
    for map_id in ids:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        try:
            with system_write(session, "maps a committed dataset delete left stale"):
                locked = await lock_map_for_asset_write(
                    session, map_id, lock_timeout=f"{remaining_ms}ms"
                )
                keys = await clear_map_images(session, map_id, locked)
                await touch_map(session, map_id)
                await session.commit()
        except Exception as exc:  # broad: the delete has committed; leave this map
            await session.rollback()
            if (
                isinstance(exc, HTTPException)
                and exc.status_code == status.HTTP_404_NOT_FOUND
            ):
                # Deleted since the dataset delete read its id.
                logger.info("map_after_dataset_delete_gone", map_id=str(map_id))
            else:
                logger.warning(
                    "map_after_dataset_delete_skipped",
                    map_id=str(map_id),
                    exc_info=True,
                )
            continue
        if keys:
            cleared.append((map_id, keys))
    # Storage last, so no object round trip delays another map's write.
    for map_id, keys in cleared:
        await discard_map_asset_objects(session, map_id, keys)
    return len(cleared)
