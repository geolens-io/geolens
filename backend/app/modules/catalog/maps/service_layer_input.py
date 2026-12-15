"""Build saved layers for a single add or a new map imported from a style."""

import uuid

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.maps.author_key import map_author_key_id
from app.modules.catalog.maps.models import MapLayer
from app.modules.catalog.maps.schemas import MapLayerInput, split_legacy_builder_paint
from app.modules.catalog.maps.service_shared import (
    _infer_layer_type,
    generate_default_style,
    normalize_dem_style_config,
)
from app.platform.extensions import get_catalog_port


def new_layer_values(
    map_id: uuid.UUID,
    body: MapLayerInput,
    *,
    record_type: str | None,
    geometry_type: str | None,
    title: str | None,
    is_dem: bool | None,
) -> dict:
    """Apply the dataset's defaults before assigning any missing sort order."""
    # Asked even when the caller names a layer type, so a dataset that cannot
    # be a layer is refused either way.
    dataset_layer_type = _infer_layer_type(record_type)
    resolved_layer_type = body.layer_type or dataset_layer_type

    paint = body.paint
    layout = body.layout
    style_config = body.style_config
    # Raster layers use empty paint/layout (no vector style defaults)
    if resolved_layer_type == "raster_geolens":
        if paint is None:
            paint = {}
        if layout is None:
            layout = {}
    elif paint is None or layout is None:
        defaults = generate_default_style(geometry_type)
        if paint is None:
            paint = defaults["paint"]
        if layout is None:
            layout = defaults["layout"]
        if style_config is None:
            style_config = defaults.get("style_config")

    paint, style_config = split_legacy_builder_paint(paint, style_config)
    style_config = normalize_dem_style_config(
        style_config,
        is_dem=is_dem,
    )
    return {
        **body.model_dump(exclude={"id"}),
        "map_id": map_id,
        "paint": paint,
        "layout": layout,
        "style_config": style_config,
        "layer_type": resolved_layer_type,
        "display_name": body.display_name or title,
    }


async def insert_imported_layers(
    session: AsyncSession, map_id: uuid.UUID, layers: list[MapLayerInput]
) -> list[uuid.UUID]:
    """Insert the new map's layers after the import cap, locks and permission recheck."""
    if not layers:
        return []
    RasterAsset = get_catalog_port().raster_asset_orm_class()
    rows = await session.execute(
        select(
            Dataset.id,
            Record.record_type,
            Dataset.geometry_type,
            Record.title,
            RasterAsset.is_dem,
        )
        .join(Record, Dataset.record_id == Record.id)
        .outerjoin(RasterAsset, RasterAsset.dataset_id == Dataset.id)
        .where(Dataset.id.in_({body.dataset_id for body in layers}))
    )
    metadata = {row.id: row for row in rows}
    append_only = map_author_key_id(session) is not None
    result = []
    for index, body in enumerate(layers):
        meta = metadata[body.dataset_id]
        layer = new_layer_values(
            map_id,
            body,
            record_type=meta.record_type,
            geometry_type=meta.geometry_type,
            title=meta.title,
            is_dem=meta.is_dem,
        )
        if append_only or body.sort_order is None:
            layer["sort_order"] = index
        # History records the ids in document order, independent of RETURNING order.
        layer["id"] = uuid.uuid4()
        result.append(layer)
    await session.execute(insert(MapLayer).values(result))
    return [row["id"] for row in result]
