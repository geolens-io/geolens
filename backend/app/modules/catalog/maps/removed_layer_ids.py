"""The layer ids publishes removed from a map, and the full-update refusal
that keeps a stale layer list from bringing one back as a new layer."""

import uuid
from collections.abc import Iterable

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.maps.manifest_messages import LAYER_REMOVED
from app.modules.catalog.maps.models import Map, MapLayer

# A full update sends at most this many layers (_MAX_LAYERS_PER_MAP), so a
# publish that empties a full map is remembered whole. 200 ids is 3.2 KB.
REMOVED_LAYER_IDS_KEPT = 200


async def _layer_ids_on(session: AsyncSession, map_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        await session.scalars(select(MapLayer.id).where(MapLayer.map_id == map_id))
    )


async def remember_removed_layers(
    session: AsyncSession, map_id: uuid.UUID, layer_ids: Iterable[uuid.UUID]
) -> set[uuid.UUID]:
    """Append those of ``layer_ids`` no longer on the map to its removed ids,
    keeping the most recent ``REMOVED_LAYER_IDS_KEPT``, and return them. Call
    it after the save that removed them, holding the map's layer lock."""
    new = list(dict.fromkeys(layer_ids))
    if not new:
        return set()
    on_map = await _layer_ids_on(session, map_id)
    new = [layer_id for layer_id in new if layer_id not in on_map]
    if not new:
        return set()
    stored = await session.scalar(select(Map.removed_layer_ids).where(Map.id == map_id))
    kept = [layer_id for layer_id in stored or () if layer_id not in new]
    await session.execute(
        update(Map)
        .where(Map.id == map_id)
        .values(removed_layer_ids=[*kept, *new][-REMOVED_LAYER_IDS_KEPT:])
        .execution_options(synchronize_session=False)
    )
    return set(new)


async def record_publish_removals(
    session: AsyncSession, map_id: uuid.UUID, result: dict
) -> None:
    """Remember the layers a publish's map ``result`` plans to remove, and
    leave in its ``removed_layers`` and ``LAYER_REMOVED`` messages only those
    the save removed: one it found hidden from the publisher stays."""
    planned = result["removed_layers"]
    gone = await remember_removed_layers(
        session, map_id, [removed["layer_id"] for removed in planned]
    )
    result["removed_layers"] = [r for r in planned if r["layer_id"] in gone]
    stayed = {r["key"] for r in planned if r["layer_id"] not in gone}
    result["messages"] = [
        m
        for m in result["messages"]
        if m["code"] != LAYER_REMOVED or m["layer"] not in stayed
    ]


async def refuse_removed_layer_ids(
    session: AsyncSession, map_id: uuid.UUID, layers: Iterable[dict]
) -> None:
    """409 ``stale_write`` naming the sent layer ids a publish removed from
    the map, before anything is written. Ids the map never had, and ids of
    layers on it now, pass. Call it holding the map's layer lock."""
    sent = {str(layer.get("id")) for layer in layers if layer.get("id") is not None}
    if not sent:
        return
    stored = await session.scalar(select(Map.removed_layer_ids).where(Map.id == map_id))
    removed = sent & {str(layer_id) for layer_id in stored or ()}
    if removed:
        removed -= {str(layer_id) for layer_id in await _layer_ids_on(session, map_id)}
    if removed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "stale_write",
                "message": (
                    f"A publish removed layer {', '.join(sorted(removed))} from this "
                    "map after it was read, so nothing was written. Read the "
                    "map again and retry."
                ),
                "layers": sorted(removed),
            },
        )
