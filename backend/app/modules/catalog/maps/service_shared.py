"""Shared maps service contracts and query helpers."""

import uuid
from datetime import datetime
from typing import NamedTuple

import structlog
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.identity import Identity
from app.core.record_types import capabilities
from app.modules.auth.models import User
from app.modules.catalog.authorization import (
    apply_visibility_filter,
    get_user_roles,
    visible_vrt_extents,
)
from app.modules.catalog.datasets.domain.models import Dataset, DatasetGrant, Record
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.maps.style_json import (
    DEFAULT_FILL_COLOR,
    DEFAULT_STROKE_COLOR,
)
from app.modules.catalog.sources.provenance import shows_account_identity
from app.platform.extensions import get_catalog_port

logger = structlog.stdlib.get_logger(__name__)


def map_creator_fields(
    map_obj: Map, username: str | None, viewer: Identity | None
) -> dict:
    """A map summary's ``created_by`` and ``created_by_username``: both null
    for a viewer who may not see account identity (``shows_account_identity``)."""
    if not shows_account_identity(viewer):
        return {"created_by": None, "created_by_username": None}
    return {"created_by": map_obj.created_by, "created_by_username": username}


class DatasetMeta(NamedTuple):
    """Metadata returned by get_dataset_meta — one row per dataset."""

    record_type: str | None
    title: str | None
    geometry_type: str | None
    table_name: str | None
    extent: object | None
    column_info: list | None
    feature_count: int | None
    sample_values: dict | None
    is_3d: bool | None
    is_dem: bool | None
    dem_vertical_units: str | None
    band_count: int | None
    tile_version: int | None
    # The counter the signed tile scope binds, so the saved-map style document
    # signs at the version the tile route verifies.
    publication_version: int | None
    # Dataset visibility/status so the builder can flag layers hidden
    # from a public map's anonymous audience.
    visibility: str | None
    record_status: str | None
    # The record's required credit line, for the viewer's
    # attribution control.
    attribution: str | None
    tile_columns: list[str] | None = None


class LayerRow(NamedTuple):
    """One joined row from the map-layer SELECT in _fetch_layer_rows_ordered.

    Used by ``get_map_with_layers`` (read path) and ``update_map`` /
    ``duplicate_map`` (save path) to denormalize layer + record + dataset
    metadata into a single response.
    """

    layer: MapLayer
    title: str | None
    geometry_type: str | None
    table_name: str | None
    spatial_extent: object | None
    column_info: list | None
    feature_count: int | None
    sample_values: dict | None
    record_type: str | None
    is_3d: bool | None
    is_dem: bool | None
    dem_vertical_units: str | None
    band_count: int | None
    tile_version: int | None
    publication_version: int | None = None  # signed-scope counter
    visibility: str | None = None  # Dataset visibility for audience-badge
    record_status: str | None = None
    attribution: str | None = None  # Required credit line
    tile_columns: list[str] | None = None


def _extract_dem_vertical_units(band_info: object) -> str | None:
    if not isinstance(band_info, list):
        return None
    for band in band_info:
        if not isinstance(band, dict):
            continue
        for key in ("unit", "units", "unit_name"):
            value = band.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


async def get_dataset_meta(
    session: AsyncSession,
    dataset_id: uuid.UUID,
) -> DatasetMeta | None:
    """Fetch dataset metadata for building a layer response. Single query."""
    RasterAsset = get_catalog_port().raster_asset_orm_class()
    result = await session.execute(
        select(
            Record.record_type,
            Record.title,
            Dataset.geometry_type,
            Dataset.table_name,
            Record.spatial_extent,
            Dataset.column_info,
            Dataset.feature_count,
            Dataset.sample_values,
            Dataset.is_3d,
            RasterAsset.is_dem,
            RasterAsset.band_info,
            RasterAsset.band_count,
            # tile_version reads the dedicated URL cache-buster: current_version
            # only changes on reupload, so feature edits and column DDL would
            # never roll the _v= param (stale CDN/browser tiles).
            Dataset.tile_cache_version,
            Dataset.publication_version,
            Record.visibility,
            Record.record_status,
            Record.attribution,
            Dataset.tile_columns,
        )
        .join(Record, Dataset.record_id == Record.id)
        .outerjoin(RasterAsset, RasterAsset.dataset_id == Dataset.id)
        .where(Dataset.id == dataset_id)
    )
    row = result.one_or_none()
    if row is None:
        return None
    return DatasetMeta(
        record_type=row[0],
        title=row[1],
        geometry_type=row[2],
        table_name=row[3],
        extent=row[4],
        column_info=row[5],
        feature_count=row[6],
        sample_values=row[7],
        is_3d=row[8],
        is_dem=bool(row[9]) if row[9] is not None else None,
        dem_vertical_units=_extract_dem_vertical_units(row[10]),
        band_count=row[11],
        tile_version=row[12],
        publication_version=row[13],
        visibility=row[14],
        record_status=row[15],
        attribution=row[16],
        tile_columns=row[17],
    )


def normalize_dem_style_config(
    style_config: dict | None,
    *,
    is_dem: bool | None,
) -> dict | None:
    """Persist canonical DEM render modes so backend exports match the builder UI."""
    if is_dem is not True:
        return style_config
    if not isinstance(style_config, dict):
        return {"render_mode": "hillshade"}

    render_mode = style_config.get("render_mode")
    if render_mode in {"terrain", "hillshade"}:
        return style_config

    normalized = dict(style_config)
    normalized["render_mode"] = "hillshade"
    return normalized


def generate_default_style(geometry_type: str | None) -> dict[str, dict | None]:
    """Generate MapLibre-native default paint/layout for a geometry type.

    Returns paint/layout plus optional builder style_config ready to store in
    map_layers.
    """
    gt = (geometry_type or "").upper()
    if not gt:
        logger.warning(
            "generate_default_style called with null geometry_type; defaulting to fill"
        )

    # Palette constants come from style_json so storage defaults cannot
    # diverge from export defaults.
    if "POINT" in gt:
        return {
            "paint": {
                "circle-radius": 5,
                "circle-color": DEFAULT_FILL_COLOR,
                "circle-stroke-color": DEFAULT_STROKE_COLOR,
                "circle-stroke-width": 1,
                "circle-opacity": 1,
            },
            "layout": {},
        }
    elif "LINE" in gt:
        return {
            "paint": {
                "line-color": DEFAULT_FILL_COLOR,
                "line-width": 2,
                "line-opacity": 1,
            },
            "layout": {
                "line-cap": "round",
                "line-join": "round",
            },
        }
    else:
        # Default to fill (polygon, geometry collection, unknown)
        return {
            "paint": {
                "fill-color": DEFAULT_FILL_COLOR,
                "fill-opacity": 0.3,
            },
            "layout": {},
            "style_config": {
                "builder": {
                    "outline_color": DEFAULT_STROKE_COLOR,
                    "outline_width": 1,
                }
            },
        }


async def _fetch_layer_rows_ordered(
    session: AsyncSession, map_id: uuid.UUID
) -> list[LayerRow]:
    """Fetch the joined layer-row tuples for a map, ordered by sort_order.

    Map has no relationship() to MapLayer, so the ordering lives in the
    explicit SELECT.
    """
    RasterAsset = get_catalog_port().raster_asset_orm_class()
    stmt = (
        select(
            MapLayer,
            Record.title,
            Dataset.geometry_type,
            Dataset.table_name,
            Record.spatial_extent,
            Dataset.column_info,
            Dataset.feature_count,
            Dataset.sample_values,
            Record.record_type,
            Dataset.is_3d,
            RasterAsset.is_dem,
            RasterAsset.band_info,
            RasterAsset.band_count,
            # tile_version reads the dedicated URL cache-buster: current_version
            # only changes on reupload, so feature edits and column DDL would
            # never roll the _v= param (stale CDN/browser tiles).
            Dataset.tile_cache_version,
            Dataset.publication_version,
            Record.visibility,
            Record.record_status,
            Record.attribution,
            Dataset.tile_columns,
        )
        .join(Dataset, MapLayer.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .outerjoin(RasterAsset, RasterAsset.dataset_id == Dataset.id)
        .where(MapLayer.map_id == map_id)
        # Concurrent adds can collide on sort_order (the read and write are
        # not atomic); the id tiebreak keeps stacking order deterministic.
        .order_by(MapLayer.sort_order, MapLayer.id)
    )
    result = await session.execute(stmt)
    return [
        LayerRow(
            layer=row[0],
            title=row[1],
            geometry_type=row[2],
            table_name=row[3],
            spatial_extent=row[4],
            column_info=row[5],
            feature_count=row[6],
            sample_values=row[7],
            record_type=row[8],
            is_3d=row[9],
            is_dem=bool(row[10]) if row[10] is not None else None,
            dem_vertical_units=_extract_dem_vertical_units(row[11]),
            band_count=row[12],
            tile_version=row[13],
            publication_version=row[14],
            visibility=row[15],
            record_status=row[16],
            attribution=row[17],
            tile_columns=row[18],
        )
        for row in result.all()
    ]


async def filter_layer_rows_by_dataset_visibility(
    session: AsyncSession,
    layer_rows: list[LayerRow],
    user: Identity | None,
) -> list[LayerRow]:
    """Drop layer rows whose backing dataset is not visible to ``user``.

    ``GET /maps/{id}`` and ``/style.json`` gate only the map, so a public map
    referencing a private dataset would otherwise leak its metadata (and, via
    the signed tile URL, its tiles) to anonymous callers. Mirrors
    ``get_shared_map``'s per-layer filtering. Layer order is preserved.

    ``bulk_check_dataset_access`` is not a substitute: it dereferences
    ``user.id`` (crashes on anonymous ``user is None``) and lacks the
    published-status nuance.
    """
    if not layer_rows:
        return layer_rows
    visible_ids = await readable_dataset_ids(
        session, {row.layer.dataset_id for row in layer_rows}, user
    )
    return await with_visible_vrt_extents(
        session,
        [row for row in layer_rows if row.layer.dataset_id in visible_ids],
        user,
    )


async def with_visible_vrt_extents(
    session: AsyncSession, layer_rows: list[LayerRow], user: Identity | None
) -> list[LayerRow]:
    """``layer_rows`` with each VRT's extent as ``visible_vrt_extents`` shows it to ``user``."""
    vrt_ids = [r.layer.dataset_id for r in layer_rows if r.record_type == "vrt_dataset"]
    if not vrt_ids:
        return layer_rows
    user_roles = await get_user_roles(session, user) if user is not None else set()
    extents = await visible_vrt_extents(session, vrt_ids, user, user_roles)
    return [
        row._replace(spatial_extent=extents[row.layer.dataset_id])
        if row.layer.dataset_id in extents
        else row
        for row in layer_rows
    ]


async def readable_dataset_ids(
    session: AsyncSession, dataset_ids: set[uuid.UUID], user: Identity | None
) -> set[uuid.UUID]:
    """The ids in ``dataset_ids`` whose dataset map reads show to ``user``."""
    if not dataset_ids:
        return set()
    user_roles = await get_user_roles(session, user) if user is not None else set()
    stmt = (
        select(Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(Dataset.id.in_(dataset_ids))
    )
    stmt = apply_visibility_filter(stmt, user, user_roles, Record, DatasetGrant)
    return set((await session.execute(stmt)).scalars().all())


async def _resolve_save_response_metadata(
    session: AsyncSession, map_obj: Map
) -> tuple[str | None, str | None, datetime | None]:
    """Resolve forked_from_name + owner_username + DB-side updated_at via one LEFT JOIN.

    One atomic query for update_map/duplicate_map, where map_obj is already
    in-session (get_map_with_layers keeps its own inline query for a 2-query
    read path). ``Map.updated_at`` avoids a ``session.refresh(map_obj)``
    round-trip for the DB-side onupdate value.
    """
    ForkedMap = aliased(Map)
    stmt = (
        select(ForkedMap.name, User.username, Map.updated_at)
        .select_from(Map)
        .outerjoin(ForkedMap, Map.forked_from == ForkedMap.id)
        .outerjoin(User, Map.created_by == User.id)
        .where(Map.id == map_obj.id)
    )
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        return None, None, None
    return row[0], row[1], row[2]


def _infer_layer_type(record_type: str | None) -> str:
    """Return the layer type a dataset renders as; 400 if it cannot be a layer."""
    layer_type = capabilities(record_type).map_layer_type
    if layer_type is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This dataset cannot be added to a map",
        )
    return layer_type
