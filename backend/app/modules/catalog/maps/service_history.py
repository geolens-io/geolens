"""Map edit history recording and retrieval helpers."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.catalog.authorization import apply_visibility_filter, get_user_roles
from app.modules.catalog.datasets.domain.models import Dataset, DatasetGrant, Record
from app.modules.catalog.maps.models import MapEditHistoryEvent, MapLayer
from app.modules.catalog.maps.schemas import MapHistoryEventResponse

_HIDDEN_LAYER_SUMMARIES = {
    "layer.add": "Added a layer",
    "layer.remove": "Removed a layer",
}
# Map-level events whose details list layer ids, and the key holding the list.
_LAYER_ID_LISTS = {"layer.reorder": "order", "map.import_style": "layer_ids"}


def _actor_id(actor: Identity | None) -> uuid.UUID | None:
    return actor.id if actor is not None else None


def _actor_username(actor: Identity | None) -> str | None:
    return actor.username if actor is not None else None


async def record_map_history_event(
    session: AsyncSession,
    *,
    map_id: uuid.UUID,
    actor: Identity | None,
    target_type: str,
    action: str,
    summary: str,
    target_id: uuid.UUID | None = None,
    target_name: str | None = None,
    details: dict[str, Any] | None = None,
) -> MapEditHistoryEvent:
    """Add a map edit history row to the current transaction.

    ``created_at`` is the database's clock when the row is inserted, not the
    API host's and not the transaction's start, and always after the map's
    newest event, whatever time an older row carries or however the clock
    stepped. Writers record their event while holding the map row, so the
    times order the events as the lock did.
    """
    newest = (
        select(func.max(MapEditHistoryEvent.created_at))
        .where(MapEditHistoryEvent.map_id == map_id)
        .scalar_subquery()
    )
    event = MapEditHistoryEvent(
        map_id=map_id,
        actor_id=_actor_id(actor),
        actor_username=_actor_username(actor),
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
        action=action,
        summary=summary,
        details=jsonable_encoder(details or {}),
        created_at=func.greatest(
            func.clock_timestamp(),
            newest + literal_column("interval '1 microsecond'"),
        ),
    )
    session.add(event)
    await session.flush()
    return event


async def list_map_history(
    session: AsyncSession,
    map_id: uuid.UUID,
    *,
    skip: int = 0,
    limit: int = 50,
) -> tuple[list[MapEditHistoryEvent], int]:
    """Return newest-first map history events and total count."""
    total_result = await session.execute(
        select(func.count())
        .select_from(MapEditHistoryEvent)
        .where(MapEditHistoryEvent.map_id == map_id)
    )
    total = total_result.scalar_one()

    events_result = await session.execute(
        select(MapEditHistoryEvent)
        .where(MapEditHistoryEvent.map_id == map_id)
        .order_by(MapEditHistoryEvent.created_at.desc(), MapEditHistoryEvent.id.desc())
        .offset(skip)
        .limit(limit)
    )
    return list(events_result.scalars().all()), total


def _parse_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _recorded_dataset(details: dict | None) -> uuid.UUID | None:
    value = (details or {}).get("dataset_id")
    return _parse_uuid(value) if value is not None else None


def _terrain_dem(value: object) -> uuid.UUID | None:
    if isinstance(value, dict) and value.get("source_dataset_id") is not None:
        return _parse_uuid(value["source_dataset_id"])
    return None


async def _layer_datasets(
    session: AsyncSession, map_id: uuid.UUID, layer_ids: set[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Every dataset each layer is known to have drawn: those its events
    recorded and the one its stored row draws now."""
    datasets: dict[uuid.UUID, set[uuid.UUID]] = {}
    if not layer_ids:
        return datasets
    recorded = await session.execute(
        select(
            MapEditHistoryEvent.target_id,
            MapEditHistoryEvent.details["dataset_id"].astext,
        ).where(
            MapEditHistoryEvent.map_id == map_id,
            MapEditHistoryEvent.target_id.in_(layer_ids),
            MapEditHistoryEvent.details["dataset_id"].astext.is_not(None),
        )
    )
    stored = await session.execute(
        select(MapLayer.id, MapLayer.dataset_id).where(
            MapLayer.map_id == map_id, MapLayer.id.in_(layer_ids)
        )
    )
    for layer_id, dataset_id in [*recorded, *stored]:
        parsed = _parse_uuid(dataset_id)
        if parsed is not None:
            datasets.setdefault(layer_id, set()).add(parsed)
    return datasets


async def _hidden_datasets(
    session: AsyncSession,
    dataset_ids: set[uuid.UUID],
    user: Identity,
    roles: set[str],
) -> set[uuid.UUID]:
    """The datasets in ``dataset_ids`` that exist and ``user`` may not read."""
    if not dataset_ids:
        return set()
    stmt = (
        select(Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(Dataset.id.in_(dataset_ids))
    )
    existing = set((await session.execute(stmt)).scalars())
    readable = await session.execute(
        apply_visibility_filter(stmt, user, roles, Record, DatasetGrant)
    )
    return existing - set(readable.scalars())


async def readable_map_history(
    session: AsyncSession,
    map_id: uuid.UUID,
    events: list[MapEditHistoryEvent],
    user: Identity,
) -> list[MapHistoryEventResponse]:
    """``events`` as ``user`` may read them now.

    An admin reads every event as recorded. For anyone else, a layer event
    loses the layer's name and id and its dataset id when its dataset exists
    and is hidden from them, or when no dataset can be determined for it. An
    event that recorded its dataset is judged by that one; one that did not is
    judged by every dataset its layer is known to have drawn, so repointing a
    layer does not reveal what it drew before. A dataset since deleted hides
    nothing. A hidden terrain DEM's id, and the ids of layers judged hidden in
    a reorder or style import, are left out too.
    """
    responses = [MapHistoryEventResponse.model_validate(e) for e in events]
    roles = await get_user_roles(session, user)
    if "admin" in roles:
        return responses

    listed: dict[int, list[uuid.UUID | None]] = {}
    for index, event in enumerate(events):
        key = _LAYER_ID_LISTS.get(event.action)
        values = (event.details or {}).get(key) if key else None
        if isinstance(values, list):
            listed[index] = [_parse_uuid(value) for value in values]
    layer_ids = {
        e.target_id
        for e in events
        if e.target_type == "layer" and e.target_id is not None
    } | {layer_id for ids in listed.values() for layer_id in ids if layer_id}
    layer_datasets = await _layer_datasets(session, map_id, layer_ids)
    wanted = {d for ds in layer_datasets.values() for d in ds}
    for event in events:
        details = event.details or {}
        wanted |= {
            d
            for d in (
                _recorded_dataset(details),
                _terrain_dem(details.get("previous")),
                _terrain_dem(details.get("current")),
            )
            if d is not None
        }
    hidden = await _hidden_datasets(session, wanted, user, roles)

    def layer_hidden(layer_id: uuid.UUID | None) -> bool:
        drawn = layer_datasets.get(layer_id) if layer_id is not None else None
        return not drawn or bool(drawn & hidden)

    for index, event in enumerate(events):
        response = responses[index]
        details = dict(response.details)
        if event.target_type == "layer":
            recorded = _recorded_dataset(details)
            if (
                recorded in hidden
                if recorded is not None
                else layer_hidden(event.target_id)
            ):
                details.pop("dataset_id", None)
                responses[index] = response.model_copy(
                    update={
                        "target_id": None,
                        "target_name": None,
                        "summary": _HIDDEN_LAYER_SUMMARIES.get(
                            event.action, "Changed a layer"
                        ),
                        "details": details,
                    }
                )
            continue
        if index in listed:
            key = _LAYER_ID_LISTS[event.action]
            details[key] = [
                value
                for value, layer_id in zip(details[key], listed[index], strict=True)
                if not layer_hidden(layer_id)
            ]
        for side in ("previous", "current"):
            if _terrain_dem(details.get(side)) in hidden:
                details[side] = {
                    k: v for k, v in details[side].items() if k != "source_dataset_id"
                }
        responses[index] = response.model_copy(update={"details": details})
    return responses


def _style_config_mentions_symbol(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    stack: list[object] = [value]
    symbol_keys = {"symbol", "icon", "icon_id", "iconColor", "sprite_id"}
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, item in current.items():
                key_text = str(key)
                if key_text in symbol_keys or key_text.lower() in {
                    "symbol",
                    "icon",
                    "icon_id",
                    "sprite_id",
                    "render_mode",
                }:
                    return True
                if isinstance(item, str) and item.lower() == "symbol":
                    return True
                stack.append(item)
        elif isinstance(current, list):
            stack.extend(current)
    return False


def _layer_patch_history_actions(patch: dict) -> list[tuple[str, str]]:
    actions: list[tuple[str, str]] = []
    if "display_name" in patch:
        actions.append(("layer.rename", "Renamed layer"))
    if "visible" in patch:
        state = "shown" if patch["visible"] else "hidden"
        actions.append(("layer.visibility_update", f"Layer {state}"))
    if "opacity" in patch:
        actions.append(("layer.opacity_update", "Changed layer opacity"))
    if "filter" in patch:
        actions.append(("layer.filter_update", "Updated layer filter"))
    if "label_config" in patch:
        actions.append(("layer.label_update", "Updated layer labels"))
    if "popup_config" in patch:
        actions.append(("layer.popup_update", "Updated layer popup"))
    if "style_config" in patch and _style_config_mentions_symbol(patch["style_config"]):
        actions.append(("layer.symbol_update", "Updated symbol styling"))

    style_fields = {"paint", "layout", "style_config", "layer_type", "show_in_legend"}
    if style_fields & set(patch):
        actions.append(("layer.style_update", "Updated layer style"))
    if "sort_order" in patch:
        actions.append(("layer.reorder", "Reordered layer"))
    return actions
