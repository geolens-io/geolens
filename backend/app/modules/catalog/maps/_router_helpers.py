"""Shared pure helpers for the maps router (response builders + access checks).

No dependency on ``router.py``, so importing these back does not create a
circular import.
"""

import hashlib
import uuid

from fastapi import HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.geo import extent_to_bbox
from app.core.identity import Identity
from app.modules.auth.permissions import get_effective_permissions

# check_map_access is re-exported for processing/ai, which reaches maps only
# through this module.
from app.modules.catalog.authorization import (
    ANONYMOUS_MAP_VISIBILITIES,
    apply_map_visibility_filter,
    check_map_access as check_map_access,
    get_user_roles,
)
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.maps.schemas import (
    DatasetMetaKwargs,
    MapLayerResponse,
    MapResponse,
)
from app.modules.catalog.maps.service import (
    LayerRow,
    bulk_check_dataset_access,
    filter_layer_rows_by_dataset_visibility,
    terrain_dataset_ids_visible_to,
    validate_public_visibility,
    with_attribute_display,
)
from app.modules.catalog.maps.sharing import StoredImage, readable_stored_images
from app.modules.catalog.maps.dashboard import render_dashboard
from app.modules.catalog.maps.style_json import project_terrain_config
from app.modules.catalog.sources.provenance import shows_account_identity
from app.modules.catalog.write_recheck import expect_dataset_read
from app.platform.extensions import get_permission_extension
from app.platform.extensions.reader_theme import current_reader_theme
from app.platform.http.ranges import stored_object_response
from app.platform.storage.titiler_url import resolve_current_storage_key


def _build_frame_ancestors(origins: list[str] | None) -> str:
    """Build a CSP frame-ancestors directive value from an allowed_origins list.

    Two defense-in-depth filters on top of the schema-layer 422 at
    create/update time, guarding any stale DB row that bypassed it — CRLF
    entries (would split the response header) and wildcard entries ('*' in
    frame-ancestors disables clickjacking protection entirely).
    """
    if not origins:
        return "frame-ancestors 'self'"
    safe: list[str] = []
    for o in origins:
        if "\r" in o or "\n" in o or "*" in o or not o.strip():
            # Silently drop malformed or wildcard entries — see docstring.
            continue
        safe.append(o.strip())
    if not safe:
        return "frame-ancestors 'self'"
    return f"frame-ancestors 'self' {' '.join(safe)}"


def _meta_to_kwargs(meta) -> DatasetMetaKwargs:
    """Map a DatasetMeta tuple (or None) to the kwargs _build_layer_response expects (centralizes Unknown/empty/None defaults)."""
    if meta is None:
        return DatasetMetaKwargs(
            dataset_name="Unknown",
            geometry_type=None,
            table_name="",
            extent=None,
            column_info=None,
            tile_columns=None,
            feature_count=None,
            sample_values=None,
            record_type=None,
            is_3d=None,
            is_dem=None,
            dem_vertical_units=None,
            band_count=None,
            tile_version=None,
            publication_version=None,
            dataset_visibility=None,
            dataset_status=None,
            dataset_attribution=None,
        )
    return DatasetMetaKwargs(
        dataset_name=meta.title,
        geometry_type=meta.geometry_type,
        table_name=meta.table_name,
        extent=meta.extent,
        column_info=meta.column_info,
        tile_columns=meta.tile_columns,
        feature_count=meta.feature_count,
        sample_values=meta.sample_values,
        record_type=meta.record_type,
        is_3d=meta.is_3d,
        is_dem=meta.is_dem,
        dem_vertical_units=meta.dem_vertical_units,
        band_count=meta.band_count,
        tile_version=meta.tile_version,
        publication_version=meta.publication_version,
        dataset_visibility=meta.visibility,
        dataset_status=meta.record_status,
        dataset_attribution=meta.attribution,
    )


def _build_layer_response(
    layer: MapLayer,
    meta: DatasetMetaKwargs,
) -> MapLayerResponse:
    return MapLayerResponse(
        id=layer.id,
        dataset_id=layer.dataset_id,
        dataset_name=meta.get("dataset_name", ""),
        dataset_geometry_type=meta.get("geometry_type"),
        dataset_table_name=meta.get("table_name", ""),
        # RFC 7946 §5.2 bbox (west > east on a crossing) — the
        # builder fit paths unwrap it past 180, while normalizeRasterBounds
        # re-spans it at the source boundary (an inverted pair matches no tile).
        dataset_extent_bbox=extent_to_bbox(meta.get("extent")),
        dataset_column_info=meta.get("column_info"),
        dataset_tile_columns=meta.get("tile_columns"),
        dataset_feature_count=meta.get("feature_count"),
        dataset_sample_values=meta.get("sample_values"),
        display_name=layer.display_name,
        sort_order=layer.sort_order,
        visible=layer.visible,
        opacity=layer.opacity,
        paint=layer.paint,
        layout=layer.layout,
        layer_type=getattr(layer, "layer_type", "vector_geolens") or "vector_geolens",
        dataset_record_type=meta.get("record_type"),
        filter=layer.filter,
        label_config=layer.label_config,
        popup_config=layer.popup_config,
        style_config=layer.style_config,
        show_in_legend=layer.show_in_legend,
        is_3d=meta.get("is_3d"),
        is_dem=meta.get("is_dem"),
        dem_vertical_units=meta.get("dem_vertical_units"),
        band_count=meta.get("band_count"),
        tile_version=meta.get("tile_version"),
        publication_version=meta.get("publication_version"),
        dataset_visibility=meta.get("dataset_visibility"),
        dataset_status=meta.get("dataset_status"),
        dataset_attribution=meta.get("dataset_attribution"),
    )


def _layers_from_tuples(layer_rows: list[LayerRow]) -> list[MapLayerResponse]:
    """Build a list of MapLayerResponse from the LayerRow tuples returned by get_map_with_layers."""
    return [
        _build_layer_response(
            row.layer,
            DatasetMetaKwargs(
                dataset_name=row.title,
                geometry_type=row.geometry_type,
                table_name=row.table_name,
                extent=row.spatial_extent,
                column_info=row.column_info,
                tile_columns=row.tile_columns,
                feature_count=row.feature_count,
                sample_values=row.sample_values,
                record_type=row.record_type,
                is_3d=row.is_3d,
                is_dem=row.is_dem,
                dem_vertical_units=row.dem_vertical_units,
                band_count=row.band_count,
                tile_version=row.tile_version,
                publication_version=row.publication_version,
                dataset_visibility=row.visibility,
                dataset_status=row.record_status,
                dataset_attribution=row.attribution,
            ),
        )
        for row in layer_rows
    ]


def _layer_history_name(layer: MapLayer, dataset_name: str | None = None) -> str:
    return layer.display_name or dataset_name or "Layer"


def _layer_rows_by_id(layer_rows: list[LayerRow]) -> dict[uuid.UUID, LayerRow]:
    return {row.layer.id: row for row in layer_rows}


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


async def _reject_non_public_datasets(
    db: AsyncSession, map_obj: Map, reader: Identity
) -> None:
    """Raise 400 when a public map has a non-public dataset ``reader`` can read.

    Publishing runs the same check, but a map that is already public only
    meets it again when its layers change.
    """
    if map_obj.visibility != "public":
        return
    non_public = await validate_public_visibility(db, map_obj.id, reader)
    if non_public:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "A public map can't contain non-public datasets",
                "datasets": ", ".join(non_public),
            },
        )


async def _stored_image_cache_control(
    db: AsyncSession, map_obj: Map, user: Identity | None, image: StoredImage
) -> str | None:
    """Cache-Control for a map's stored thumbnail or OG image; None withholds it.

    A stored image can't leave out a layer the way live map responses do, so
    it goes only to a caller who can read every dataset the map draws, and
    only while the map draws the set that image was captured from. It is
    publicly cacheable only when an anonymous caller could read it too, and
    every use is revalidated, since narrowing a dataset or changing layers
    withholds it.
    """
    if image not in await readable_stored_images(db, map_obj, user):
        return None
    if map_obj.visibility in ANONYMOUS_MAP_VISIBILITIES and (
        user is None or image in await readable_stored_images(db, map_obj, None)
    ):
        return "public, no-cache"
    return "private, no-cache"


async def _stored_images_readable(
    db: AsyncSession, map_obj: Map, user: Identity | None
) -> frozenset[str]:
    """The stored images, by column, the image routes would serve ``user``."""
    if not (map_obj.thumbnail_uri or map_obj.og_image_uri):
        return frozenset()
    return await readable_stored_images(db, map_obj, user)


async def _stored_image_response(
    request: Request, storage_key: str, cache_control: str, missing: str
) -> Response:
    """A map's stored image, or a 304 decided from its key before reading it:
    each upload is written once under its own key."""
    from app.platform.storage.provider import get_storage

    try:
        return await stored_object_response(
            request,
            lambda: get_storage().get(resolve_current_storage_key(storage_key)),
            etag='"' + hashlib.sha256(storage_key.encode()).hexdigest() + '"',
            media_type="image/jpeg" if storage_key.endswith(".jpg") else "image/png",
            cache_control=cache_control,
        )
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=missing
        ) from None


async def _can_edit_map(
    map_obj: Map,
    user: Identity | None,
    db: AsyncSession,
) -> bool:
    if user is None:
        return False
    user_roles = await get_user_roles(db, user)
    matrix = await get_effective_permissions(db)
    granted = await get_permission_extension().check_permission(
        db,
        user,
        "edit_metadata",
        user_roles=user_roles,
        permission_matrix=matrix,
    )
    return granted and ("admin" in user_roles or map_obj.created_by == user.id)


def _build_map_response(
    map_obj: Map,
    layers: list[MapLayerResponse],
    forked_from_name: str | None = None,
    created_by_username: str | None = None,
    *,
    include_notes: bool,
    terrain_dataset_ids: set[str] | None = None,
    stored_images_readable: frozenset[str] = frozenset(),
    viewer: Identity | None = None,
) -> MapResponse:
    """Build the map response.

    Notes are private to the map's owner and administrators, so pass
    ``include_notes`` only for one of them.

    With no ``viewer`` the creator's id and username are null
    (``shows_account_identity``).

    The thumbnail and OG image URLs are set only for the columns in
    ``stored_images_readable`` (see ``_stored_images_readable``).

    ``terrain_dataset_ids`` is for reads filtered by what the caller may see:
    the stored terrain binding then survives only when its DEM is one of those
    ids, so a hidden DEM's id is not echoed. The dashboard keeps only the
    widgets on ``layers``.
    """
    terrain_config = map_obj.terrain_config
    if terrain_dataset_ids is not None:
        terrain_config = project_terrain_config(terrain_config, terrain_dataset_ids)
    thumbnail_url = og_image_url = None
    shows_creator = shows_account_identity(viewer)
    if "thumbnail_uri" in stored_images_readable:
        thumbnail_url = f"/maps/{map_obj.id}/thumbnail/"
    if "og_image_uri" in stored_images_readable:
        og_image_url = f"/maps/{map_obj.id}/og-image/"
    return MapResponse(
        id=map_obj.id,
        name=map_obj.name,
        description=map_obj.description,
        notes=map_obj.notes if include_notes else None,
        center_lng=map_obj.center_lng,
        center_lat=map_obj.center_lat,
        zoom=map_obj.zoom,
        bearing=map_obj.bearing,
        pitch=map_obj.pitch,
        basemap_style=map_obj.basemap_style,
        show_basemap_labels=map_obj.show_basemap_labels,
        show_attribute_table=map_obj.show_attribute_table,
        basemap_config=map_obj.basemap_config,
        terrain_config=terrain_config,
        dashboard_config=render_dashboard(
            map_obj.dashboard_config, [layer.id for layer in layers]
        ),
        bookmarks=map_obj.bookmarks or [],
        visibility=map_obj.visibility,
        thumbnail_url=thumbnail_url,
        og_image_url=og_image_url,
        forked_from_id=map_obj.forked_from,
        forked_from_name=forked_from_name,
        created_by=map_obj.created_by if shows_creator else None,
        created_by_username=created_by_username if shows_creator else None,
        created_at=map_obj.created_at,
        updated_at=map_obj.updated_at,
        layers=layers,
        layer_count=len(layers),
        plugins=map_obj.plugins,
        legend_title=map_obj.legend_title,
        reader_theme=current_reader_theme(),
    )


async def _readable_layers(
    db: AsyncSession, layer_rows: list[LayerRow], user: Identity | None
) -> list[MapLayerResponse]:
    """The layers ``user`` may read, as map responses return them: each VRT's
    extent as ``user`` sees it, and each column's current attribute display."""
    visible_rows = await filter_layer_rows_by_dataset_visibility(db, layer_rows, user)
    return _layers_from_tuples(await with_attribute_display(db, visible_rows))


async def _visible_map_response(
    db: AsyncSession,
    map_obj: Map,
    layer_rows: list[LayerRow],
    user: Identity | None,
    forked_from_name: str | None,
    created_by_username: str | None,
    *,
    include_notes: bool,
    roles: set[str] | None = None,
) -> MapResponse:
    """Build the map response from only the layers, terrain DEM and fork
    source name ``user`` may read. ``roles`` are the caller's, when known.

    Stored layers are untouched; this shapes the response only.
    """
    layers = await _readable_layers(db, layer_rows, user)
    if forked_from_name is not None:
        if roles is None:
            roles = await get_user_roles(db, user) if user is not None else set()
        source = select(Map.id).where(Map.id == map_obj.forked_from)
        readable = apply_map_visibility_filter(
            source, user.id if user is not None else None, "admin" in roles
        )
        if await db.scalar(readable) is None:
            forked_from_name = None
    return _build_map_response(
        map_obj,
        layers,
        forked_from_name=forked_from_name,
        created_by_username=created_by_username,
        include_notes=include_notes,
        viewer=user,
        terrain_dataset_ids=await terrain_dataset_ids_visible_to(
            db, map_obj.terrain_config, [layer.dataset_id for layer in layers], user
        ),
        stored_images_readable=await _stored_images_readable(db, map_obj, user),
    )


async def _readable_terrain(
    db: AsyncSession,
    user: Identity,
    terrain_config: object,
    stored: object = None,
    *,
    refuse: bool = True,
) -> object:
    """Return ``terrain_config`` when ``user`` may bind its DEM.

    The caller may bind a DEM it can read, or the one the map already binds.
    Otherwise this answers 403, or returns None with ``refuse=False``. A DEM
    that doesn't exist is treated the same way, so the answer doesn't tell the
    caller whether a dataset it can't read exists.

    The DEM's row is not held. A refusing caller's write is judged on it
    again once it has waited on the rows it changes; a caller that passes
    ``refuse=False`` calls this after that wait instead.
    """
    if isinstance(terrain_config, dict):
        dem_id = terrain_config.get("source_dataset_id")
    else:
        dem_id = getattr(terrain_config, "source_dataset_id", None)
    stored_id = stored.get("source_dataset_id") if isinstance(stored, dict) else None
    if dem_id is None or str(dem_id) == str(stored_id):
        return terrain_config
    try:
        parsed = uuid.UUID(str(dem_id))
    except ValueError:
        parsed = None
    if parsed is not None and parsed in await bulk_check_dataset_access(
        db, [parsed], user, await get_user_roles(db, user)
    ):
        if refuse:
            expect_dataset_read(db, user, [parsed], _terrain_refusal)
        return terrain_config
    if not refuse:
        return None
    raise _terrain_refusal({parsed} if parsed is not None else set())


def _terrain_refusal(dataset_ids: set[uuid.UUID]) -> Exception:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Cannot access the terrain dataset",
    )
