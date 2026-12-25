"""Saved map layers follow a column their dataset renamed."""

import re
import uuid
from collections.abc import Collection
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.audit.service import AuditEvent, audit_emit
from app.modules.catalog.maps.dashboard import (
    can_drop_widgets,
    stored_widgets,
    widget_columns,
)
from app.modules.catalog.maps.manifest_columns import (
    named_columns,
    rename_layer_columns,
)
from app.modules.catalog.maps.models import NEXT_MAP_VERSION, Map, MapLayer
from app.modules.catalog.maps.schemas import MapLayerInput, PopupConfig
from app.modules.catalog.maps.service_history import record_map_history_event
from app.modules.catalog.write_recheck import recheck_after_locks, write_scope
from app.platform.catalog_locks import CatalogLockConflict, bounded_row_lock

_MAPS_BUSY = "A map that uses this layer is being changed. Try again shortly."
_LAYER_FIELDS = tuple(
    "paint layout filter label_config popup_config style_config".split()
)


async def lock_maps_on_dataset(
    session: AsyncSession, dataset_id: uuid.UUID
) -> set[uuid.UUID]:
    """Take the row of every map with a layer on the dataset, in id order.

    Call before taking the dataset's own row: a map save holds its map and then
    waits on the dataset. A lost wait answers 409.
    """
    drawing = select(MapLayer.map_id).where(MapLayer.dataset_id == dataset_id)
    locked = await bounded_row_lock(
        session,
        select(Map.id)
        .where(Map.id.in_(drawing))
        .order_by(Map.id)
        .with_for_update(key_share=True),
        message=_MAPS_BUSY,
    )
    map_ids = set(locked.scalars())
    write_scope(session).hold("maps", map_ids)
    return map_ids


def _mentions(value: Any, name: str) -> bool:
    """Whether any text in a stored JSON value holds ``name`` as a whole word."""
    if isinstance(value, dict):
        return any(_mentions(item, name) for item in value.values())
    if isinstance(value, list):
        return any(_mentions(item, name) for item in value)
    return isinstance(value, str) and bool(re.search(rf"\b{re.escape(name)}\b", value))


def _rename_icon_category(style: Any, old: str, new: str) -> None:
    """Rename, in place, the column a symbol picks its icons by. A manifest
    ignores that column until a category has an icon; the editor keeps it."""
    if not isinstance(style, dict):
        return
    for holder in (style, style.get("builder")):
        symbol = holder.get("symbol") if isinstance(holder, dict) else None
        if isinstance(symbol, dict):
            for key in ("categoryColumn", "category_column"):
                if symbol.get(key) == old:
                    symbol[key] = new


def _renamed_fields(layer: MapLayer, old: str, new: str) -> dict[str, Any]:
    """The stored fields of ``layer`` that name ``old``, rewritten.

    Works on the values as stored, so nothing but the name changes. Raises
    ``ValueError`` when a layer that mentions ``old`` isn't valid, or still
    reads it after the rewrite.
    """
    stored = {name: getattr(layer, name) for name in _LAYER_FIELDS}
    if not _mentions(stored, old):
        return {}
    fields = {"dataset_id": layer.dataset_id, **stored}
    popup = stored["popup_config"]
    parsed = PopupConfig.model_validate(popup) if popup is not None else None
    MapLayerInput.model_validate(fields)
    renamed = rename_layer_columns(
        MapLayerInput.model_construct(**{**fields, "popup_config": parsed}),
        lambda name: new if name == old else name,
    )
    after = {name: getattr(renamed, name) for name in _LAYER_FIELDS}
    if popup is not None:
        after["popup_config"] = {k: getattr(renamed.popup_config, k) for k in popup}
    _rename_icon_category(after["style_config"], old, new)
    # Reading a layer accepts older spellings of a key that the rewrite skips.
    if old in named_columns(MapLayerInput.model_validate({**fields, **after})):
        raise ValueError("The layer still reads the renamed column")
    return {name: value for name, value in after.items() if value != stored[name]}


def _dashboard_reads(stored: Any, layers: Collection[MapLayer], name: str) -> bool:
    """Whether a widget on ``layers`` reads the column. A dashboard this server
    can't fully parse counts as reading any name it mentions."""
    if not can_drop_widgets(stored):
        return _mentions(stored, name)
    layer_ids = {layer.id for layer in layers}
    return any(
        getattr(widget, "layer_id", None) in layer_ids
        and name in {column for column, _ in widget_columns(widget)}
        for widget in stored_widgets(stored)
    )


async def rename_column_on_maps(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    old: str,
    new: str,
    *,
    held: Collection[uuid.UUID],
    actor: Identity,
) -> tuple[int, int]:
    """Point the saved map layers on the dataset that read ``old`` at ``new``.

    ``held`` is what ``lock_maps_on_dataset`` took. Call with the dataset's rows
    held too, after the transaction's last lock. ``actor`` needs no right to edit
    the maps: only the name changes, so each keeps drawing what its author chose.
    A map that mentions ``old`` and can't be rewritten in full, or whose
    dashboard reads the column, is left as it was. Returns how many maps changed
    and how many were left.
    """
    rows = await session.execute(
        select(MapLayer, Map)
        .join(Map, Map.id == MapLayer.map_id)
        .where(MapLayer.dataset_id == dataset_id)
        .order_by(Map.id, MapLayer.sort_order, MapLayer.id)
        .execution_options(populate_existing=True)
    )
    maps: dict[Map, list[MapLayer]] = {}
    for layer, map_obj in rows.all():
        maps.setdefault(map_obj, []).append(layer)
    # A layer added to another map before the dataset's row was held.
    if not {map_obj.id for map_obj in maps} <= set(held):
        raise CatalogLockConflict(_MAPS_BUSY)
    if not maps:
        return 0, 0
    await recheck_after_locks(session)

    names = {"dataset_id": str(dataset_id), "old_name": old, "new_name": new}
    updated = left = 0
    for map_obj, layers in maps.items():
        try:
            changes = [(layer, _renamed_fields(layer, old, new)) for layer in layers]
        except ValueError:
            left += 1
            continue
        if _dashboard_reads(map_obj.dashboard_config, layers, old):
            left += 1
            continue
        changes = [(layer, fields) for layer, fields in changes if fields]
        if not changes:
            continue
        updated += 1
        # An editor who loaded the map before this is refused as stale.
        map_obj.updated_at = NEXT_MAP_VERSION
        for layer, fields in changes:
            for name, value in fields.items():
                setattr(layer, name, value)
            # Names no column: a reader of the history may have lost access to
            # the dataset.
            await record_map_history_event(
                session,
                map_id=layer.map_id,
                actor=actor,
                target_type="layer",
                target_id=layer.id,
                target_name=layer.display_name or "Layer",
                action="layer.column_rename",
                summary="Followed a column renamed in the layer's dataset",
                details={"dataset_id": str(dataset_id)},
            )
        await audit_emit(
            session,
            AuditEvent(
                user_id=actor.id,
                action="map.update",
                resource_type="map",
                resource_id=changes[0][0].map_id,
                details={"changed_fields": ["layers"], "renamed_column": names},
            ),
        )
    return updated, left
