"""The layer ids publishes removed from a map, and the full-update refusal
that keeps a stale layer list from bringing one back as a new layer."""

import uuid
from collections.abc import Iterable

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.maps.models import Map

# A full update sends at most this many layers (_MAX_LAYERS_PER_MAP), so a
# publish that empties a full map is remembered whole. 200 ids is 3.2 KB.
REMOVED_LAYER_IDS_KEPT = 200


async def remember_removed_layers(
    session: AsyncSession, map_id: uuid.UUID, layer_ids: Iterable[uuid.UUID]
) -> None:
    """Append ``layer_ids`` to the map's removed ids, keeping the most recent
    ``REMOVED_LAYER_IDS_KEPT``. Call it in the transaction that removed the
    layers, holding the map's layer lock. Flushes nothing."""
    new = list(dict.fromkeys(layer_ids))
    if not new:
        return
    stored = await session.scalar(select(Map.removed_layer_ids).where(Map.id == map_id))
    kept = [layer_id for layer_id in stored or () if layer_id not in new]
    await session.execute(
        update(Map)
        .where(Map.id == map_id)
        .values(removed_layer_ids=[*kept, *new][-REMOVED_LAYER_IDS_KEPT:])
        .execution_options(synchronize_session=False)
    )


async def refuse_removed_layer_ids(
    session: AsyncSession, map_id: uuid.UUID, layers: Iterable[dict]
) -> None:
    """409 ``stale_write`` naming the sent layer ids a publish removed from
    the map, before anything is written. Ids the map never had pass."""
    sent = {str(layer.get("id")) for layer in layers if layer.get("id") is not None}
    if not sent:
        return
    stored = await session.scalar(select(Map.removed_layer_ids).where(Map.id == map_id))
    removed = sorted(sent & {str(layer_id) for layer_id in stored or ()})
    if removed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "stale_write",
                "message": (
                    f"A publish removed layer {', '.join(removed)} from this "
                    "map after it was read, so nothing was written. Read the "
                    "map again and retry."
                ),
                "layers": removed,
            },
        )
