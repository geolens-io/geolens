"""Layer identities, visibility and dashboard references across a map save."""

import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.catalog.maps.dashboard import DashboardConfigInput, stored_widgets
from app.modules.catalog.maps.models import Map, MapLayer, MapLayerRead
from app.modules.catalog.maps.service_layers import terrain_dataset_ids_visible_to
from app.modules.catalog.maps.service_shared import readable_dataset_ids
from app.modules.catalog.write_recheck import stale_write_error


def coerce_uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


async def unreadable_layer_ids(
    session: AsyncSession,
    layers: list[MapLayer],
    user: Identity | None,
    expected: Collection[uuid.UUID] | None = None,
) -> set[uuid.UUID]:
    """Use the same visibility decision to check the precondition and keep hidden rows."""
    readable = await readable_dataset_ids(
        session, {layer.dataset_id for layer in layers}, user
    )
    hidden = {layer.id for layer in layers if layer.dataset_id not in readable}
    if (
        expected is not None
        and set(expected) != {layer.id for layer in layers} - hidden
    ):
        raise stale_write_error()
    return hidden


@dataclass
class LayerRevision:
    """What one save can establish about the layers and widgets its author saw."""

    expected: Collection[uuid.UUID] | None
    seen: set[uuid.UUID] | None
    saw_dem: bool | None = None
    full_response: bool = False
    confirmed_sources: set[uuid.UUID] = field(default_factory=set)
    hidden: set[uuid.UUID] = field(default_factory=set)
    hidden_sources: set[uuid.UUID] = field(default_factory=set)

    @classmethod
    async def for_save(
        cls,
        session: AsyncSession,
        map_obj: Map,
        user: Identity | None,
        expected: Collection[uuid.UUID] | None,
        timestamp: datetime | None,
        *,
        check_terrain: bool,
    ) -> Self:
        """A layer list alone says nothing about a standalone terrain source."""
        if timestamp is None and expected is None:
            return cls(None, None)
        seen = set() if expected is None else None
        if expected is not None and not (check_terrain and map_obj.terrain_config):
            return cls(expected, seen)
        if user is None:
            return cls(expected, seen, False)
        read = await session.execute(
            select(
                MapLayerRead.layer_ids, MapLayerRead.saw_dem, MapLayerRead.partial
            ).where(
                MapLayerRead.map_id == map_obj.id,
                MapLayerRead.editor_id == user.id,
                MapLayerRead.map_version == map_obj.updated_at,
            )
        )
        row = read.one_or_none()
        if row and seen is not None:
            seen.update(row.layer_ids)
        return cls(
            expected,
            seen,
            bool(row and row.saw_dem),
            full_response=bool(row and not row.partial),
        )

    async def keeps_hidden_terrain(
        self,
        session: AsyncSession,
        stored: object,
        requested: object,
        user: Identity | None,
        expected_dem: uuid.UUID | None,
    ) -> bool:
        """Keep a hidden DEM. Refuse an ambiguous clear of a visible DEM."""
        if not isinstance(stored, dict) or stored.get("source_dataset_id") is None:
            return False
        if (
            isinstance(requested, dict)
            and requested.get("source_dataset_id") is not None
        ):
            return False
        source = coerce_uuid(stored["source_dataset_id"])
        if source in self.hidden_sources:
            return True
        visible = await terrain_dataset_ids_visible_to(session, stored, (), user)
        if str(stored["source_dataset_id"]) not in visible:
            return True
        if expected_dem is not None:
            if source != expected_dem:
                raise stale_write_error()
        elif self.saw_dem is False and source not in self.confirmed_sources:
            raise stale_write_error()
        return False

    async def check(
        self,
        session: AsyncSession,
        layers: list[MapLayer],
        user: Identity | None,
        *,
        after_replacement: bool = False,
    ) -> set[uuid.UUID]:
        """Check the original set once. Keep a hidden layer's widgets and DEM
        even if the caller gains access during the rest of the save."""
        hidden = await unreadable_layer_ids(
            session, layers, user, None if after_replacement else self.expected
        )
        # An add response can name the DEM dataset without revealing that the
        # map uses it for terrain. Only full views tie the two together.
        if self.full_response and self.expected is not None and not after_replacement:
            self.confirmed_sources.update(
                layer.dataset_id for layer in layers if layer.id not in hidden
            )
        self.hidden.update(hidden)
        self.hidden_sources.update(
            layer.dataset_id for layer in layers if layer.id in hidden
        )
        return self.hidden

    def check_omissions(
        self,
        stored: list[MapLayer],
        requested_ids: set[uuid.UUID | None],
        retained: Collection[uuid.UUID],
    ) -> None:
        """Adding a layer doesn't show older layers on the same dataset."""
        if self.seen is None:
            return
        if any(
            layer.id not in requested_ids
            and layer.id not in retained
            and layer.id not in self.seen
            for layer in stored
        ):
            raise stale_write_error()

    def check_dashboard(
        self,
        stored: object,
        merged: object,
        layers: list[MapLayer],
        sent: DashboardConfigInput | None,
    ) -> None:
        """Check dashboard-only removals after merging hidden and unknown widgets."""
        if self.seen is None:
            return
        protected = {layer.id for layer in layers} - self.seen
        if sent:
            protected.difference_update(
                getattr(widget, "layer_id", None) for widget in sent.widgets
            )
        kept = {widget.id for widget in stored_widgets(merged)}
        if any(
            widget.id not in kept and getattr(widget, "layer_id", None) in protected
            for widget in stored_widgets(stored)
        ):
            raise stale_write_error()


def with_created_layer_ids(
    dashboard: object, created_ids: dict[uuid.UUID, uuid.UUID]
) -> object:
    """``dashboard`` with each widget's layer id swapped for the id the server
    gave the layer this request created under it."""
    if not created_ids or not isinstance(dashboard, dict):
        return dashboard
    widgets = dashboard.get("widgets")
    if not isinstance(widgets, list):
        return dashboard
    remapped = []
    for widget in widgets:
        sent_id = (
            coerce_uuid(widget.get("layer_id")) if isinstance(widget, dict) else None
        )
        if sent_id in created_ids:
            widget = {**widget, "layer_id": str(created_ids[sent_id])}
        remapped.append(widget)
    return {**dashboard, "widgets": remapped}


async def stored_layers(
    session: AsyncSession, map_id: uuid.UUID
) -> dict[uuid.UUID, tuple[uuid.UUID, object]]:
    """Each stored layer's dataset and filter, by layer id."""
    rows = await session.execute(
        select(MapLayer.id, MapLayer.dataset_id, MapLayer.filter).where(
            MapLayer.map_id == map_id
        )
    )
    return {layer_id: (dataset_id, flt) for layer_id, dataset_id, flt in rows.all()}
