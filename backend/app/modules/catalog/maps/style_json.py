"""MapLibre style JSON import/export helpers for saved maps."""

from __future__ import annotations

import html
import logging
import math
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlencode, urlsplit

from app.modules.catalog.maps.manifest_columns import emitted_columns
from app.modules.catalog.maps.models import Map
from app.modules.catalog.maps.schemas import (
    BUILDER_SNAKE_TO_CAMEL_KEYS,
    MapLayerResponse,
)
from app.modules.catalog.maps.style_import import (
    BUILDER_FEATURE_OPACITY_DEFAULTS,
    BUILDER_MAX_ZOOM,
    BUILDER_MIN_ZOOM,
    DEFAULT_ARROW_BASE_SIZE,
    FOLDED_OPACITY_KEYS,
    GEOLENS_SPRITE_ID,
    STYLE_VERSION,
    ImportedStyleMap,
    parse_maplibre_style_import,
)
from app.modules.catalog.maps.style_sanitizers import (
    builder_style_config as _builder_style_config,
    clamp_number as _clamp_number,
    clean_basemap_config as _clean_basemap_config,
    clean_label_metadata as _clean_label_metadata,
    clean_layout as _clean_layout,
    clean_paint as _clean_paint,
    clean_style_metadata as _clean_style_metadata,
    finite_number as _finite_number,
)
from app.platform.extensions import get_catalog_port
from app.core.public_urls import join_public_url
from app.core.tile_scope import (
    tile_signature_scope,
    tile_template_params,
    versioned_raster_tile_template,
)
from app.core.record_types import RASTER_FAMILY_RECORD_TYPES

__all__ = ["ImportedStyleMap", "build_maplibre_style", "parse_maplibre_style_import"]

SPRITE_URL = "/maps/sprites/geolens"
PREFIXED_SPRITE_URL = "/maps/sprites/geolens-prefixed"
GLYPHS_PATH = "/fonts/{fontstack}/{range}.pbf"
# GeoLens default palette and arrow/extrusion constants, re-exported so
# `generate_default_style` shares them rather than hardcoding literals that
# could diverge.
DEFAULT_FILL_COLOR = "#3b82f6"
DEFAULT_STROKE_COLOR = "#1d4ed8"
DEFAULT_OUTLINE_WIDTH = 1
DEFAULT_ARROW_ICON = "arrow-right"
DEFAULT_ARROW_SPACING = 80
DEFAULT_EXTRUSION_MIN_ZOOM = 14
EXTRUSION_OPACITY_CAP = 0.85
# Backend color-relief companion defaults: elevation range 0-4000 m (mirrors
# color-relief-sync.ts) with a 7-stop ramp; the emitted layer reuses the ramp
# name the builder DEM editor authored.
COLOR_RELIEF_DEFAULT_RAMP = "Viridis"
COLOR_RELIEF_DEFAULT_OPACITY = 0.7
COLOR_RELIEF_ELEV_MIN = 0
COLOR_RELIEF_ELEV_MAX = 4000
CLUSTER_GEOJSON_FEATURE_LIMIT = 5000
LABEL_FONT_STACK = ["Noto Sans Regular"]

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_HILLSHADE_PAINT_KEYS = {
    "hillshade-illumination-direction",
    "hillshade-illumination-anchor",
    "hillshade-exaggeration",
    "hillshade-shadow-color",
    "hillshade-highlight-color",
    "hillshade-accent-color",
}
# Source types that can render `line-gradient` paint. MapLibre requires the
# source to be built with `lineMetrics: true` (set by `build_maplibre_style`).
_LINE_GRADIENT_SOURCE_TYPES = {"vector", "geojson"}
_BUILDER_KEY_ALIASES = BUILDER_SNAKE_TO_CAMEL_KEYS
# What a malformed stored style value raises when a serializer descends into
# it. Not `Exception`: `_tile_url_for_layer`'s RuntimeError (no tenant
# context) must stay fail-closed, not degrade.
_MALFORMED_STYLE_ERRORS = (AttributeError, IndexError, KeyError, TypeError, ValueError)
# The bundled proxy answers 414 to a request line over 16 KiB; the margin
# covers a path prefix that a proxy in front of it adds.
_TILE_REQUEST_LINE_BUDGET = 16 * 1024 - 256
logger = logging.getLogger(__name__)


def _safe_id(value: str) -> str:
    safe = _SAFE_ID_RE.sub("-", value).strip("-")
    return safe or "layer"


def _extrusion_height_expression(height_column: str, height_scale: float) -> list[Any]:
    base_expression: list[Any] = [
        "coalesce",
        ["to-number", ["get", height_column], 0],
        0,
    ]
    if height_scale == 1:
        return base_expression
    return ["*", base_expression, height_scale]


def _layer_uses_line_gradient(layer: MapLayerResponse) -> bool:
    """Return True if this layer needs `lineMetrics: true` on its backing source.

    Detection: a non-None `paint['line-gradient']` or a non-empty
    `style_config.builder.lineGradient` dict. Sticky: once a source emits the
    flag, later saves don't recompute it; the source is torn down only when no
    consumers remain.
    """
    paint = layer.paint or {}
    if paint.get("line-gradient") is not None:
        return True
    builder = (layer.style_config or {}).get("builder") or {}
    intent = builder.get("lineGradient") if isinstance(builder, dict) else None
    if isinstance(intent, dict) and len(intent) > 0:
        return True
    return False


def _drop_unsupported_line_gradient(
    layer: MapLayerResponse, paint: dict[str, Any], source_type: str
) -> dict[str, Any]:
    """Drop `line-gradient` paint when the backing source type cannot support it.

    Mirrors the `_HILLSHADE_PAINT_KEYS` silent-filter convention and logs a
    warning to API logs.
    """
    if "line-gradient" not in paint:
        return paint
    if source_type in _LINE_GRADIENT_SOURCE_TYPES:
        return paint
    filtered = {k: v for k, v in paint.items() if k != "line-gradient"}
    logger.warning(
        "Dropping line-gradient paint on layer %s: source type %r cannot support lineMetrics",
        layer.id,
        source_type,
    )
    return filtered


def _cluster_feature_count(layer: MapLayerResponse) -> int | None:
    count = layer.dataset_feature_count
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return count
    return None


def _is_cluster_point_vector(layer: MapLayerResponse) -> bool:
    if (layer.style_config or {}).get("render_mode") != "cluster":
        return False
    if layer.is_dem is True:
        return False
    if layer.layer_type == "raster_geolens":
        return False
    if layer.dataset_record_type and layer.dataset_record_type != "vector_dataset":
        return False
    geometry_type = (layer.dataset_geometry_type or "").upper()
    return "POINT" in geometry_type


def _cluster_source_strategy(layer: MapLayerResponse) -> tuple[str, str]:
    count = _cluster_feature_count(layer)
    if (layer.style_config or {}).get("render_mode") != "cluster":
        return "fallback", "not-cluster"
    if not _is_cluster_point_vector(layer):
        return "fallback", "unsupported-source"
    if count is None:
        return "fallback", "missing-count"
    if count > CLUSTER_GEOJSON_FEATURE_LIMIT:
        return "server-tile", "too-many-features"
    return "bounded-geojson", "eligible"


def _append_cluster_source_metadata(
    source: dict[str, Any],
    layer: MapLayerResponse,
) -> None:
    """Annotate a cluster source with the resolved render strategy.

    Advisory only: no backend or frontend code reads it; it lets an external
    introspector see the chosen fallback strategy.

    Cluster rendering does not round-trip through export. GeoLens clustering
    is server-side, which plain MapLibre style.json can't express, so this
    metadata block is the only trace an external consumer sees.
    """
    if (layer.style_config or {}).get("render_mode") != "cluster":
        return
    metadata = source.setdefault("metadata", {})
    geolens = metadata.setdefault("geolens", {})
    if not isinstance(geolens, dict):
        return
    strategy, status = _cluster_source_strategy(layer)
    renderers = geolens.setdefault("cluster_renderers", [])
    if not isinstance(renderers, list):
        return
    renderers.append(
        {
            "layer_id": str(layer.id),
            "source_strategy": strategy,
            "status": status,
            "feature_count": _cluster_feature_count(layer),
            "geojson_feature_limit": CLUSTER_GEOJSON_FEATURE_LIMIT,
            "standalone_fallback": "point-vector-tile",
        }
    )


def _geometry_layer_type(
    geometry_type: str | None,
    style_config: dict | None,
    *,
    is_dem: bool = False,
    layer_type: str | None = None,
) -> str:
    render_mode = (style_config or {}).get("render_mode")
    if render_mode == "hillshade" and (is_dem or layer_type == "raster_geolens"):
        return "hillshade"
    if render_mode == "heatmap":
        return "heatmap"
    if render_mode == "symbol":
        return "symbol"
    if render_mode == "arrow":
        return "line"
    if layer_type == "raster_geolens":
        return "raster"
    gt = (geometry_type or "").upper()
    if "POINT" in gt:
        return "circle"
    if "LINE" in gt:
        return "line"
    return "fill"


def _mvt_source_layer(
    layer: MapLayerResponse, mvt_source_layer_prefix: str = "data"
) -> str:
    """Return the MVT ``source-layer`` name for a GeoLens vector layer.

    Single source of truth for the ``data.<table>`` name the runtime client
    (``map-sync.ts``) and the tile server agree on. Style export must emit the
    same name, or the exported style loads the source but renders nothing; it
    must also match ``_tile_url_for_layer``'s signed scope.
    """
    return f"{mvt_source_layer_prefix}.{layer.dataset_table_name}"


def _source_type_for_layer(layer: MapLayerResponse) -> str:
    """Return the MapLibre source ``type`` for a layer: raster-dem / raster / vector.

    The single 3-way branch consumed by both ``_source_for_layer`` and the
    line-gradient gating in ``_style_layer_for_map_layer``, so the two cannot
    desync when a new raster record_type is added.
    """
    if (layer.is_dem is True) and (
        (layer.style_config or {}).get("render_mode") == "hillshade"
    ):
        return "raster-dem"
    if (
        layer.layer_type == "raster_geolens"
        or layer.dataset_record_type in RASTER_FAMILY_RECORD_TYPES
    ):
        return "raster"
    return "vector"


def _absolute(base_url: str | None, path: str) -> str:
    return join_public_url(base_url, path) if base_url else path


def _tile_request_line_bytes(tile_url: str) -> int:
    """Return the size of the longest request line a tile URL template yields."""
    parts = urlsplit(tile_url)
    target = f"{parts.path}?{parts.query}"
    for token, longest in (("{z}", "22"), ("{x}", "4194303"), ("{y}", "4194303")):
        target = target.replace(token, longest)
    return len(f"GET {target} HTTP/1.1\r\n".encode())


def _tile_url_for_layer(
    layer: MapLayerResponse,
    api_url: str | None = None,
    app_url: str | None = None,
    cols: Iterable[str] | None = None,
) -> str:
    if (
        layer.layer_type == "raster_geolens"
        or layer.dataset_record_type in RASTER_FAMILY_RECORD_TYPES
    ):
        return _absolute(
            app_url,
            versioned_raster_tile_template(
                layer.dataset_id, layer.tile_version, layer.publication_version
            ),
        )
    port = get_catalog_port()
    exp = port.round_tile_expiry()
    scope = tile_signature_scope(layer.dataset_table_name, layer.publication_version)
    # The counter is inside `scope` for the signature to bind, and
    # beside it as `pv` because that is the name both cache layers key on.
    params: dict[str, Any] = {
        "sig": port.generate_tile_signature(scope, exp),
        "exp": exp,
        "scope": scope,
        **tile_template_params(None, layer.publication_version),
    }
    path = f"/tiles/data.{layer.dataset_table_name}/{{z}}/{{x}}/{{y}}.pbf"
    if cols:
        # Stable attribute projection that data-driven styles need at z<10.
        url = _absolute(
            api_url, f"{path}?{urlencode({**params, 'cols': ','.join(sorted(cols))})}"
        )
        if _tile_request_line_bytes(url) <= _TILE_REQUEST_LINE_BUDGET:
            return url
        # A proxy would refuse every tile of this source. Without `cols` the
        # tiles still carry each column the caller may read from zoom 10 up.
        logger.warning(
            "Exported tile URL for dataset %s leaves out its column list, which "
            "would not fit a request line; its layers lose data-driven styling "
            "below zoom 10",
            layer.dataset_id,
        )
    return _absolute(api_url, f"{path}?{urlencode(params)}")


def _raster_dem_source(
    layer: MapLayerResponse, api_url: str | None = None, app_url: str | None = None
) -> dict[str, Any]:
    return {
        "type": "raster-dem",
        "tiles": [_tile_url_for_layer(layer, api_url, app_url)],
        "tileSize": 256,
        "encoding": "mapbox",
    }


def _source_for_layer(
    layer: MapLayerResponse,
    api_url: str | None = None,
    app_url: str | None = None,
    cols: Iterable[str] | None = None,
) -> dict[str, Any]:
    source: dict[str, Any]
    source_type = _source_type_for_layer(layer)
    if source_type == "raster-dem":
        source = _raster_dem_source(layer, api_url, app_url)
    elif source_type == "raster":
        source = {
            "type": "raster",
            "tiles": [_tile_url_for_layer(layer, api_url, app_url)],
            "tileSize": 256,
        }
    else:
        # Source maxzoom mirrors map-sync.ts: 14 for plain vector (overzooms
        # z15+ instead of hitting the backend); 22 for server-cluster, since
        # unclustering only starts past z14.
        is_cluster = (layer.style_config or {}).get("render_mode") == "cluster"
        source = {
            "type": "vector",
            "tiles": [_tile_url_for_layer(layer, api_url, app_url, cols)],
            "minzoom": 1,
            "maxzoom": 22 if is_cluster else 14,
        }
    # The dataset's required credit, on the common tail so vector, raster and
    # raster-dem sources all carry it; MapLibre reads `attribution` off the
    # source of an externally rendered style.
    if layer.dataset_attribution and layer.dataset_attribution.strip():
        # `attribution` is HTML the consuming app assigns to innerHTML. Write
        # paths reject `<`/`>`, so this only escapes `&`, keeping a value that
        # predates the guard inert.
        source["attribution"] = html.escape(
            layer.dataset_attribution.strip(), quote=False
        )
    source["metadata"] = {
        "geolens": {
            "dataset_id": str(layer.dataset_id),
            "table_name": layer.dataset_table_name,
            "geometry_type": layer.dataset_geometry_type,
            "record_type": layer.dataset_record_type,
        }
    }
    _append_cluster_source_metadata(source, layer)
    return source


def _label_layout(label_config: dict[str, Any]) -> dict[str, Any]:
    column = label_config.get("column")
    layout: dict[str, Any] = {}
    if column:
        layout["text-field"] = ["get", column]
    layout["text-size"] = label_config.get("fontSize", 12)
    layout["text-font"] = list(LABEL_FONT_STACK)
    layout["text-allow-overlap"] = label_config.get("allowOverlap", False)
    layout["text-anchor"] = label_config.get("textAnchor", "center")
    layout["text-offset"] = label_config.get("textOffset", [0, -1.5])
    return layout


def _label_paint(label_config: dict[str, Any]) -> dict[str, Any]:
    return {
        "text-color": label_config.get("textColor", "#111827"),
        "text-halo-color": label_config.get("haloColor", "#ffffff"),
        "text-halo-width": label_config.get("haloWidth", 1.5),
        "text-opacity": label_config.get("textOpacity", 1),
    }


def _symbol_layout_from_style(
    layout: dict[str, Any],
    style_config: dict[str, Any] | None,
    label_config: dict[str, Any] | None,
) -> dict[str, Any]:
    symbol = dict((style_config or {}).get("symbol") or {})
    builder_symbol = dict(
        ((style_config or {}).get("builder") or {}).get("symbol") or {}
    )
    symbol = {**builder_symbol, **symbol}
    next_layout = dict(layout)
    icon_image = _symbol_icon_expression(symbol)
    if icon_image:
        next_layout["icon-image"] = icon_image
    if symbol.get("iconSize") is not None:
        next_layout["icon-size"] = symbol["iconSize"]
    if symbol.get("iconRotation") is not None:
        next_layout["icon-rotate"] = symbol["iconRotation"]
    if symbol.get("iconAnchor"):
        next_layout["icon-anchor"] = symbol["iconAnchor"]
    if symbol.get("iconOffset") is not None:
        next_layout["icon-offset"] = symbol["iconOffset"]
    if label_config and label_config.get("column"):
        next_layout.update(_label_layout(label_config))
    # Mirrors the live adapter: the label overlap toggle governs the icon too,
    # gated on an active label column.
    next_layout["icon-allow-overlap"] = not (
        label_config
        and label_config.get("column")
        and label_config.get("allowOverlap") is False
    )
    return next_layout


def _symbol_match_label(value: Any) -> str:
    """Stringify a category value the way JS ``String()`` does.

    Match labels are compared against a ``["to-string", ["get", col]]`` input
    (below), so every label must be a string and integral floats must drop
    their ``.0`` (MapLibre's to-string renders 4.0 as "4"), matching the
    frontend adapter byte for byte.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _symbol_icon_expression(symbol: dict[str, Any]) -> Any:
    fallback = symbol.get("iconImage") or symbol.get("icon_image") or "marker"
    category_column = symbol.get("categoryColumn") or symbol.get("category_column")
    categories = symbol.get("categories")
    if category_column and isinstance(categories, list):
        pairs: list[Any] = []
        for entry in categories:
            # Skip null category values too: the to-string input renders null
            # as "", so a "None"/null label could never match.
            if (
                not isinstance(entry, dict)
                or entry.get("icon") is None
                or entry.get("value") is None
            ):
                continue
            pairs.append(_symbol_match_label(entry.get("value")))
            pairs.append(_sprite_icon_id(entry["icon"]))
        if not pairs:
            # Zero surviving pairs would emit a 3-element match expression
            # (spec minimum is 5): MapLibre throws and the layer never renders.
            return _sprite_icon_id(fallback)
        # To-string the input so numeric MVT values match the stringified
        # sample values the editor stores.
        expression: list[Any] = [
            "match",
            ["to-string", ["get", category_column]],
            *pairs,
            _sprite_icon_id(fallback),
        ]
        return expression
    return _sprite_icon_id(fallback)


def _sprite_icon_id(icon: Any) -> Any:
    if isinstance(icon, str) and ":" not in icon:
        return f"{GEOLENS_SPRITE_ID}:{icon}"
    if isinstance(icon, list):
        if len(icon) >= 4 and icon[0] == "match":
            result = [icon[0], icon[1]]
            for index in range(2, len(icon) - 1, 2):
                result.append(icon[index])
                if index + 1 < len(icon) - 1:
                    result.append(_sprite_icon_id(icon[index + 1]))
            result.append(_sprite_icon_id(icon[-1]))
            return result
        return icon
    return icon


def _layer_metadata(layer: MapLayerResponse) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "geolens": {
            "layer_id": str(layer.id),
            "dataset_id": str(layer.dataset_id),
            "display_name": layer.display_name,
            "sort_order": layer.sort_order,
            "opacity": layer.opacity,
            "show_in_legend": layer.show_in_legend,
            "style_config": _clean_style_metadata(layer.style_config),
            "label_config": _clean_label_metadata(layer.label_config),
            # Exported so popup config survives an export/import cycle; a plain
            # settings model round-trips as its JSON dump.
            "popup_config": layer.popup_config.model_dump(mode="json")
            if layer.popup_config is not None
            else None,
            "layer_type": layer.layer_type,
        }
    }
    return metadata


def _companion_visibility(
    layer: MapLayerResponse, hidden: bool = False
) -> dict[str, Any]:
    return {"visibility": "none"} if hidden or not layer.visible else {}


def _fill_companion_layers(
    layer: MapLayerResponse,
    source_id: str,
    layer_id: str,
    mvt_source_layer_prefix: str = "data",
) -> list[dict[str, Any]]:
    builder = _builder_style_config(layer.style_config)
    paint = dict(layer.paint or {})
    stroke_disabled = bool(
        builder.get("strokeDisabled") or paint.get("_stroke-disabled")
    )
    native = paint.get("fill-outline-color")
    outline_color = (
        builder.get("outlineColor")
        or paint.get("_outline-color")
        or paint.get("outline-color")
        or (native if isinstance(native, str) else None)
        or DEFAULT_STROKE_COLOR
    )
    outline_width = (
        builder.get("outlineWidth")
        or paint.get("_outline-width")
        or paint.get("outline-width")
        or DEFAULT_OUTLINE_WIDTH
    )
    companions: list[dict[str, Any]] = [
        {
            "id": f"{layer_id}-outline",
            "type": "line",
            "source": source_id,
            "source-layer": _mvt_source_layer(layer, mvt_source_layer_prefix),
            "metadata": {
                "geolens": {
                    "companion": "outline",
                    "parent_layer_id": str(layer.id),
                }
            },
            "layout": _companion_visibility(layer, hidden=stroke_disabled),
            "paint": {
                "line-color": outline_color,
                "line-width": outline_width,
                "line-opacity": layer.opacity,
            },
        }
    ]
    if layer.filter:
        companions[0]["filter"] = layer.filter

    height_column = builder.get("heightColumn") or paint.get("_height_column")
    if isinstance(height_column, str) and height_column:
        # A patterned layer keeps no `fill-color`; the extrusion companion
        # reads the builder stash instead of defaulting to blue. A `None`
        # check, so an expression passes.
        fill_color = paint.get("fill-color")
        if fill_color is None:
            # `style_config` has only size validation, so an API-authored layer
            # can stash a non-string. Resolve here rather than let
            # `_strip_wrong_typed_values` drop the key (spec default black).
            stashed = builder.get("fillColorSaved")
            fill_color = stashed if isinstance(stashed, str) else None
        if fill_color is None:
            fill_color = DEFAULT_FILL_COLOR
        height_scale = _finite_number(builder.get("heightScale")) or 1
        extrusion_min_zoom = (
            _finite_number(builder.get("extrusionMinZoom"))
            or DEFAULT_EXTRUSION_MIN_ZOOM
        )
        configured_opacity = _finite_number(builder.get("extrusionOpacity"))
        extrusion_opacity = min(
            layer.opacity,
            EXTRUSION_OPACITY_CAP
            if configured_opacity is None
            else _clamp_number(configured_opacity, 0, 1),
        )
        extrusion_layer: dict[str, Any] = {
            "id": f"{layer_id}-extrusion",
            "type": "fill-extrusion",
            "source": source_id,
            "source-layer": _mvt_source_layer(layer, mvt_source_layer_prefix),
            "metadata": {
                "geolens": {
                    "companion": "extrusion",
                    "parent_layer_id": str(layer.id),
                }
            },
            "layout": _companion_visibility(layer),
            "minzoom": extrusion_min_zoom,
            "paint": {
                "fill-extrusion-height": _extrusion_height_expression(
                    height_column,
                    height_scale,
                ),
                "fill-extrusion-base": 0,
                "fill-extrusion-color": fill_color,
                "fill-extrusion-opacity": extrusion_opacity,
                "fill-extrusion-vertical-gradient": True,
            },
        }
        if layer.filter:
            extrusion_layer["filter"] = layer.filter
        companions.append(extrusion_layer)
    return companions


def _line_arrow_companion_layer(
    layer: MapLayerResponse,
    source_id: str,
    layer_id: str,
    style_config: dict,
    paint: dict,
    mvt_source_layer_prefix: str = "data",
) -> dict[str, Any] | None:
    if style_config.get("render_mode") != "arrow":
        return None
    builder = _builder_style_config(style_config)
    line_color = paint.get("line-color", DEFAULT_STROKE_COLOR)
    arrow_color = builder.get("arrowColor") or line_color
    arrow_size = _finite_number(builder.get("arrowSize")) or DEFAULT_ARROW_BASE_SIZE
    arrow_spacing = _finite_number(builder.get("arrowSpacing")) or DEFAULT_ARROW_SPACING
    arrow_layer: dict[str, Any] = {
        "id": f"{layer_id}-arrow",
        "type": "symbol",
        "source": source_id,
        "source-layer": _mvt_source_layer(layer, mvt_source_layer_prefix),
        "metadata": {
            "geolens": {
                "companion": "arrow",
                "parent_layer_id": str(layer.id),
            }
        },
        "layout": {
            "symbol-placement": "line",
            "symbol-spacing": arrow_spacing,
            "icon-image": _sprite_icon_id(DEFAULT_ARROW_ICON),
            "icon-size": arrow_size / DEFAULT_ARROW_BASE_SIZE,
            "icon-allow-overlap": True,
            "icon-ignore-placement": True,
            "icon-rotation-alignment": "map",
            **_companion_visibility(layer),
        },
        "paint": {
            "icon-color": arrow_color,
            "icon-opacity": layer.opacity,
        },
    }
    if layer.filter:
        arrow_layer["filter"] = layer.filter
    return arrow_layer


# The seven colors the builder tints elevation with, per ramp: frontend
# `getRampColors(name, 7)`, plus the three marked below. Names match in any case
# and unknown ones use YlOrRd.
_COLOR_RELIEF_RAMPS: dict[str, str] = {
    "YlOrRd": "#ffffcc #ffe692 #febf5a #fd8d3c #f43d25 #ca0923 #800026",
    "YlGnBu": "#ffffd9 #e0f3b2 #97d6b9 #41b6c4 #1f80b8 #24429b #081d58",
    "Viridis": "#440154 #45337d #365d8d #26838f #39ad7a #9dd93b #fee825",
    "Inferno": "#000004 #320a5e #781c6d #bb3754 #ed6925 #fcb519 #fcffa4",
    "Plasma": "#0d0887 #5302a3 #8b0aa5 #b83289 #db5c68 #f48849 #f0f921",
    "Blues": "#f7fbff #d6e6f4 #abd0e6 #6baed6 #3787c0 #105ca4 #08306b",
    "Greens": "#f7fcf5 #dbf1d5 #aedea7 #74c476 #37a055 #0c7734 #00441b",
    "Oranges": "#fff5eb #fedfbf #fdb97d #fd8d3c #e95e0d #b73c02 #7f2704",
    "Reds": "#fff5f0 #fdd4c2 #fca082 #fb6a4a #e32f27 #b21218 #67000d",
    "Purples": "#fcfbfd #e8e7f2 #c6c7e1 #9e9ac8 #796eb2 #5b3596 #3f007d",
    "BuGn": "#f7fcfd #ddf2f3 #aadfd3 #66c2a4 #37a266 #0c7734 #00441b",
    "BuPu": "#f7fcfd #d5e4ef #a9c4de #8c96c6 #8b5daa #832087 #4d004b",
    "OrRd": "#fff7ec #fee1ba #fdc38d #fc8d59 #e7533a #bf100a #7f0000",
    "YlGn": "#ffffe5 #edf8b2 #bce395 #78c679 #379e54 #0c713b #004529",
    "RdYlBu": "#a50026 #ea593a #fdbf71 #ffffbf #bde2ee #649ac7 #313695",
    "RdYlGn": "#a50026 #ea593a #fdbf6f #ffffbf #b7e075 #4db15d #006837",
    "RdBu": "#67001f #ca4842 #f7b799 #f7f7f7 #a7d0e4 #3884bb #053061",
    "BrBG": "#543005 #ae7121 #e7cf94 #f5f5f5 #98d7cd #24877f #003c30",
    "PiYG": "#8e0152 #d6589e #f5c4e1 #f7f7f7 #c7e89f #6eae36 #276419",
    "PRGn": "#40004b #8d599e #ceb5d7 #f7f7f7 #b7e2b1 #459c53 #00441b",
    "Spectral": "#9e0142 #ea5d47 #fdbf6f #ffffbf #bfe5a0 #55afad #5e4fa2",
    "Set1": "#e41a1c #377eb8 #4daf4a #984ea3 #ff7f00 #ffff33 #a65628",
    "Set2": "#66c2a5 #fc8d62 #8da0cb #e78ac3 #a6d854 #ffd92f #e5c494",
    "Set3": "#8dd3c7 #ffffb3 #bebada #fb8072 #80b1d3 #fdb462 #b3de69",
    "Paired": "#a6cee3 #1f78b4 #b2df8a #33a02c #fb9a99 #e31a1c #fdbf6f",
    "Dark2": "#1b9e77 #d95f02 #7570b3 #e7298a #66a61e #e6ab02 #a6761d",
    "Accent": "#7fc97f #beaed4 #fdc086 #ffff99 #386cb0 #f0027f #bf5b17",
    "Pastel1": "#fbb4ae #b3cde3 #ccebc5 #decbe4 #fed9a6 #ffffcc #e5d8bd",
    "Pastel2": "#b3e2cd #fdcdac #cbd5e8 #f4cae4 #e6f5c9 #fff2ae #f1e2cc",
    # The builder doesn't offer these three, so the export is the only place
    # that draws them.
    "Magma": "#000004 #2c115f #721f81 #b5367a #f1605d #feae77 #fcfdbf",
    "Cividis": "#00204d #00336f #39486b #575d6d #707173 #a99d59 #ffea46",
    "Turbo": "#30123b #4145ab #4675ed #39a2fc #1bcfd4 #62fc6b #d2e935",
}
_COLOR_RELIEF_RAMPS_BY_LOWER = {
    name.lower(): colors.split() for name, colors in _COLOR_RELIEF_RAMPS.items()
}


def _color_relief_color_expression(
    ramp_name: str, reversed_: bool = False
) -> list[Any]:
    """Build a MapLibre ``color-relief-color`` interpolate-over-elevation expression.

    The same expression as frontend ``buildElevationExpression``. Masked DEM
    pixels read as the encoding floor, so everything up to the lowest land is
    transparent.
    """
    colors = _COLOR_RELIEF_RAMPS_BY_LOWER.get(
        ramp_name.lower(), _COLOR_RELIEF_RAMPS_BY_LOWER["ylorrd"]
    )
    if reversed_:
        colors = list(reversed(colors))
    step = (COLOR_RELIEF_ELEV_MAX - COLOR_RELIEF_ELEV_MIN) / (len(colors) - 1)
    expr: list[Any] = ["interpolate", ["linear"], ["elevation"]]
    expr += [-10000, "rgba(0,0,0,0)", -500, "rgba(0,0,0,0)", -499, colors[0]]
    for index, color in enumerate(colors):
        expr.append(COLOR_RELIEF_ELEV_MIN + index * step)
        expr.append(color)
    return expr


def _hypso_config_for_layer(layer: MapLayerResponse) -> tuple[bool, str, bool]:
    """Resolve (enabled, ramp_name, reversed) for a DEM layer's color-relief companion.

    Reads the builder-private hypsometric flags from either the builder block
    (snake_case ``hypso_enabled``/``hypso_ramp``/``hypso_reversed`` after the
    paint->builder split, or camelCase if a client sent it that way) or the raw
    ``_hypso-*`` paint keys.
    """
    builder = _builder_style_config(layer.style_config)
    paint = layer.paint or {}
    enabled = bool(
        builder.get("hypso_enabled")
        or builder.get("hypsoEnabled")
        or paint.get("_hypso-enabled")
    )
    ramp = (
        builder.get("hypso_ramp")
        or builder.get("hypsoRamp")
        or paint.get("_hypso-ramp")
        or COLOR_RELIEF_DEFAULT_RAMP
    )
    if not isinstance(ramp, str) or not ramp:
        ramp = COLOR_RELIEF_DEFAULT_RAMP
    reversed_ = bool(
        builder.get("hypso_reversed")
        or builder.get("hypsoReversed")
        or paint.get("_hypso-reversed")
    )
    return enabled, ramp, reversed_


def _color_relief_companion_layer(
    layer: MapLayerResponse,
    source_id: str,
    layer_id: str,
) -> dict[str, Any] | None:
    """Emit a native ``color-relief`` companion for a hypsometric-tinted DEM layer.

    The builder-internal ``_hypso-*`` paint keys are stripped from the primary
    paint by ``_clean_paint``; this reconstructs the visible tint as a
    spec-valid layer that re-imports cleanly.
    """
    enabled, ramp, reversed_ = _hypso_config_for_layer(layer)
    if not enabled:
        return None
    return {
        "id": f"{layer_id}-colorrelief",
        # `color-relief` is a native MapLibre 5.24 layer type.
        "type": "color-relief",
        "source": source_id,
        "metadata": {
            "geolens": {
                "companion": "color-relief",
                "parent_layer_id": str(layer.id),
                "ramp": ramp,
            }
        },
        "layout": _companion_visibility(layer),
        "paint": {
            "color-relief-color": _color_relief_color_expression(ramp, reversed_),
            "color-relief-opacity": COLOR_RELIEF_DEFAULT_OPACITY,
        },
    }


def _fold_master_opacity(base: dict[str, Any], layer: MapLayerResponse) -> None:
    """Apply ``layer.opacity`` to the primary fill/line layer's exported paint.

    Companion layers apply master opacity themselves; the primary layer
    copies ``layer.paint`` verbatim, so the fold happens here.

    Export can't emit v6's ``*-layer-opacity`` (it hard-fails style load on
    pre-6 maplibre-gl), so it multiplies master into the per-feature value,
    keeping the un-folded value in ``metadata.geolens.feature_opacity`` for
    import to undo.

    At master opacity 1 the emitted paint stays bit-identical to the stored
    paint. That leaves one divergence alone (an absent per-feature opacity
    renders at spec default 1, not the builder's 0.3), since bit-identical
    output for untouched layers matters more here.
    """
    feature_key = FOLDED_OPACITY_KEYS.get(str(base.get("type")))
    opacity = _finite_number(layer.opacity)
    if feature_key is None or opacity is None or opacity >= 1:
        return
    paint = dict(base["paint"])
    feature_opacity: Any = paint.get(feature_key)
    if isinstance(feature_opacity, list):
        paint[feature_key] = ["*", feature_opacity, opacity]
    elif _finite_number(feature_opacity) is not None:
        paint[feature_key] = feature_opacity * opacity
    else:
        feature_opacity = None
        feature_default = BUILDER_FEATURE_OPACITY_DEFAULTS[str(base.get("type"))]
        paint[feature_key] = feature_default * opacity
    base["paint"] = paint
    base["metadata"]["geolens"]["feature_opacity"] = feature_opacity


def _style_layer_for_map_layer(
    layer: MapLayerResponse,
    source_id: str,
    mvt_source_layer_prefix: str = "data",
) -> list[dict[str, Any]]:
    style_config = layer.style_config or {}
    # A DEM in "terrain" mode is mesh-only: a visible raster here would lay a
    # flat DEM image over the `terrain` block. The mesh source is still added
    # in build_maplibre_style.
    if bool(layer.is_dem) and style_config.get("render_mode") == "terrain":
        return []
    layer_type = _geometry_layer_type(
        layer.dataset_geometry_type,
        style_config,
        is_dem=bool(layer.is_dem),
        layer_type=layer.layer_type,
    )
    layout = _clean_layout(layer.layout)
    paint = _clean_paint(layer.paint)
    if layer_type == "line":
        legacy_dasharray = dict(layer.layout or {}).get("line-dasharray")
        if legacy_dasharray is not None and "line-dasharray" not in paint:
            paint["line-dasharray"] = legacy_dasharray
    # Source type gates line-gradient paint.
    source_type = _source_type_for_layer(layer)
    paint = _drop_unsupported_line_gradient(layer, paint, source_type)
    if layer_type == "hillshade":
        paint = {
            key: value for key, value in paint.items() if key in _HILLSHADE_PAINT_KEYS
        }
    layer_id = f"layer-{_safe_id(str(layer.id))}"
    base: dict[str, Any] = {
        "id": layer_id,
        "type": layer_type,
        "source": source_id,
        "metadata": _layer_metadata(layer),
        "layout": layout,
        "paint": paint,
    }
    if layer.layer_type != "raster_geolens" and layer_type not in {
        "raster",
        "hillshade",
    }:
        base["source-layer"] = _mvt_source_layer(layer, mvt_source_layer_prefix)
    if layer.filter:
        base["filter"] = layer.filter
    if not layer.visible:
        base["layout"] = {**layout, "visibility": "none"}

    # The builder stores zoom range as private layout keys that
    # `_clean_layout` strips; re-emit them as spec-level `minzoom`/`maxzoom`
    # or exported layers render at all zooms.
    raw_layout = dict(layer.layout or {})
    export_minzoom = raw_layout.get("_minzoom")
    export_maxzoom = raw_layout.get("_maxzoom")

    # Companions below the primary in painter order (drawn first).
    below_companions: list[dict[str, Any]] = []
    # Companions above the primary (outline/extrusion/arrow/label).
    above_companions: list[dict[str, Any]] = []
    label_config = layer.label_config or {}
    if layer_type == "fill":
        builder = _builder_style_config(style_config)
        if builder.get("strokeDisabled") or (layer.paint or {}).get("_stroke-disabled"):
            base["paint"] = {**base["paint"], "fill-outline-color": "rgba(0,0,0,0)"}
        # Seed from the stash before `_strip_builtin_fill_pattern`: a
        # patterned layer keeps no `fill-color`, so the stripper's blue
        # fallback would otherwise repaint it.
        stashed_fill = builder.get("fillColorSaved")
        if (
            isinstance(stashed_fill, str)
            # Absent or null: a null `fill-color` must not read as "already
            # set", or the pattern would be stripped while the null stays and
            # resolves to the spec default.
            and base["paint"].get("fill-color") is None
            and _references_builtin_fill_pattern(base["paint"].get("fill-pattern"))
        ):
            base["paint"] = {**base["paint"], "fill-color": stashed_fill}
        above_companions.extend(
            _fill_companion_layers(layer, source_id, layer_id, mvt_source_layer_prefix)
        )
    elif layer_type == "line":
        arrow_layer = _line_arrow_companion_layer(
            layer,
            source_id,
            layer_id,
            style_config,
            paint,
            mvt_source_layer_prefix,
        )
        if arrow_layer:
            above_companions.append(arrow_layer)
    elif layer_type == "hillshade":
        # Color-relief renders below the hillshade so the shading sits on top
        # of the tint (mirrors color-relief-sync.ts beforeId).
        relief = _color_relief_companion_layer(layer, source_id, layer_id)
        if relief is not None:
            below_companions.append(relief)
    # After the fill branch above, which rewrites base["paint"]; the fold must
    # see the final per-feature value.
    _fold_master_opacity(base, layer)

    if layer_type == "symbol":
        base["layout"] = _symbol_layout_from_style(
            base["layout"], style_config, label_config
        )
        base["paint"] = {
            **paint,
            # The live adapter always drives icon-opacity from the master
            # opacity, so export emits it too.
            "icon-opacity": layer.opacity,
            **(_label_paint(label_config) if label_config else {}),
        }
    elif label_config.get("column") and layer_type not in {
        "heatmap",
        "raster",
        "hillshade",
    }:
        label_metadata = _clean_label_metadata(label_config)
        label_layer = {
            "id": f"{layer_id}-label",
            "type": "symbol",
            "source": source_id,
            "source-layer": _mvt_source_layer(layer, mvt_source_layer_prefix),
            "metadata": {
                "geolens": {
                    "companion": "label",
                    "parent_layer_id": str(layer.id),
                    "label_config": label_metadata,
                }
            },
            "layout": _label_layout(label_config),
            "paint": _label_paint(label_config),
        }
        if layer.filter:
            label_layer["filter"] = layer.filter
        above_companions.append(label_layer)

    # The zoom range applies to companions too. Merge rather than clobber,
    # since the 3D extrusion companion emits its own (tighter) minzoom.
    emitted = [*below_companions, base, *above_companions]
    # 0/22 are the builder's substituted range, the values that make a key a
    # no-op; the import that reads them back shares these constants.
    if isinstance(export_minzoom, (int, float)) and export_minzoom > BUILDER_MIN_ZOOM:
        for style_layer in emitted:
            style_layer["minzoom"] = max(
                style_layer.get("minzoom", BUILDER_MIN_ZOOM), export_minzoom
            )
    if isinstance(export_maxzoom, (int, float)) and export_maxzoom < BUILDER_MAX_ZOOM:
        for style_layer in emitted:
            style_layer["maxzoom"] = min(
                style_layer.get("maxzoom", BUILDER_MAX_ZOOM), export_maxzoom
            )
    return emitted


# Per-layer-type MapLibre paint/layout allow-lists. build_maplibre_style
# copies stored paint/layout verbatim, so an unknown property would persist;
# stripping (not raising) degrades gracefully.
_COMMON_LAYOUT_PROPERTIES = frozenset({"visibility"})
_PAINT_PROPERTIES_BY_TYPE: dict[str, frozenset[str]] = {
    "background": frozenset(
        {"background-color", "background-pattern", "background-opacity"}
    ),
    # `*-layer-opacity` is deliberately not listed: export folds master
    # opacity into `*-opacity` (see `_fold_master_opacity`), so any stored
    # value is stripped here.
    "fill": frozenset(
        {
            "fill-antialias",
            "fill-opacity",
            "fill-color",
            "fill-outline-color",
            "fill-translate",
            "fill-translate-anchor",
            "fill-pattern",
        }
    ),
    "line": frozenset(
        {
            "line-opacity",
            "line-color",
            "line-translate",
            "line-translate-anchor",
            "line-width",
            "line-gap-width",
            "line-offset",
            "line-blur",
            "line-dasharray",
            "line-pattern",
            "line-gradient",
        }
    ),
    "symbol": frozenset(
        {
            "icon-opacity",
            "icon-color",
            "icon-halo-color",
            "icon-halo-width",
            "icon-halo-blur",
            "icon-translate",
            "icon-translate-anchor",
            "text-opacity",
            "text-color",
            "text-halo-color",
            "text-halo-width",
            "text-halo-blur",
            "text-translate",
            "text-translate-anchor",
        }
    ),
    "circle": frozenset(
        {
            "circle-radius",
            "circle-color",
            "circle-blur",
            "circle-opacity",
            "circle-translate",
            "circle-translate-anchor",
            "circle-pitch-scale",
            "circle-pitch-alignment",
            "circle-stroke-width",
            "circle-stroke-color",
            "circle-stroke-opacity",
        }
    ),
    "heatmap": frozenset(
        {
            "heatmap-radius",
            "heatmap-weight",
            "heatmap-intensity",
            "heatmap-color",
            "heatmap-opacity",
        }
    ),
    "fill-extrusion": frozenset(
        {
            "fill-extrusion-opacity",
            "fill-extrusion-color",
            "fill-extrusion-translate",
            "fill-extrusion-translate-anchor",
            "fill-extrusion-pattern",
            "fill-extrusion-height",
            "fill-extrusion-base",
            "fill-extrusion-vertical-gradient",
        }
    ),
    "raster": frozenset(
        {
            "raster-opacity",
            "raster-hue-rotate",
            "raster-brightness-min",
            "raster-brightness-max",
            "raster-saturation",
            "raster-contrast",
            "raster-resampling",
            "raster-fade-duration",
        }
    ),
    "hillshade": frozenset(_HILLSHADE_PAINT_KEYS),
    "color-relief": frozenset({"color-relief-color", "color-relief-opacity"}),
}
_LAYOUT_PROPERTIES_BY_TYPE: dict[str, frozenset[str]] = {
    "background": _COMMON_LAYOUT_PROPERTIES,
    "fill": _COMMON_LAYOUT_PROPERTIES | frozenset({"fill-sort-key"}),
    "circle": _COMMON_LAYOUT_PROPERTIES | frozenset({"circle-sort-key"}),
    "heatmap": _COMMON_LAYOUT_PROPERTIES,
    "fill-extrusion": _COMMON_LAYOUT_PROPERTIES,
    "raster": _COMMON_LAYOUT_PROPERTIES,
    "hillshade": _COMMON_LAYOUT_PROPERTIES,
    "color-relief": _COMMON_LAYOUT_PROPERTIES,
    "line": _COMMON_LAYOUT_PROPERTIES
    | frozenset(
        {
            "line-cap",
            "line-join",
            "line-miter-limit",
            "line-round-limit",
            "line-sort-key",
        }
    ),
    "symbol": _COMMON_LAYOUT_PROPERTIES
    | frozenset(
        {
            "symbol-placement",
            "symbol-spacing",
            "symbol-avoid-edges",
            "symbol-sort-key",
            "symbol-z-order",
            "icon-allow-overlap",
            "icon-overlap",
            "icon-ignore-placement",
            "icon-optional",
            "icon-rotation-alignment",
            "icon-size",
            "icon-text-fit",
            "icon-text-fit-padding",
            "icon-image",
            "icon-rotate",
            "icon-padding",
            "icon-keep-upright",
            "icon-offset",
            "icon-anchor",
            "icon-pitch-alignment",
            "text-pitch-alignment",
            "text-rotation-alignment",
            "text-field",
            "text-font",
            "text-size",
            "text-max-width",
            "text-line-height",
            "text-letter-spacing",
            "text-justify",
            "text-radial-offset",
            "text-variable-anchor",
            "text-anchor",
            "text-max-angle",
            "text-writing-mode",
            "text-rotate",
            "text-padding",
            "text-keep-upright",
            "text-transform",
            "text-offset",
            "text-allow-overlap",
            "text-overlap",
            "text-ignore-placement",
            "text-optional",
        }
    ),
}


def _strip_unknown_properties(
    layer: dict[str, Any],
    key: str,
    allowed: frozenset[str],
) -> None:
    block = layer.get(key)
    if not isinstance(block, dict):
        return
    unknown = [name for name in block if name not in allowed]
    if not unknown:
        return
    for name in unknown:
        block.pop(name, None)
    logger.warning(
        "Stripping unknown %s propert%s on emitted %r layer %s: %s",
        key,
        "y" if len(unknown) == 1 else "ies",
        layer.get("type"),
        layer.get("id"),
        ", ".join(sorted(unknown)),
    )


def _strip_wrong_typed_values(layer: dict[str, Any], key: str) -> None:
    """Strip paint/layout values whose scalar type violates the GL spec contract.

    The property-name allowlist catches misspelled keys but not a wrong-typed
    value (e.g. a string where ``*-opacity`` expects a number, which produced
    NaN opacity). Expressions (lists) are validated at runtime by MapLibre and
    pass through; only plainly mistyped scalars are dropped, so stored data
    never causes a 500.
    """
    block = layer.get(key)
    if not isinstance(block, dict):
        return
    bad: list[str] = []
    for name, value in block.items():
        if value is None or isinstance(value, list):
            continue  # None == default; list == expression (runtime-validated)
        if name.endswith("-color"):
            if not isinstance(value, str):
                bad.append(name)
        elif name.endswith("-opacity"):
            # bool is an int subclass — reject it explicitly.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                bad.append(name)
    for name in bad:
        block.pop(name, None)
    if bad:
        logger.warning(
            "Stripping wrong-typed %s value%s on emitted %r layer %s: %s",
            key,
            "" if len(bad) == 1 else "s",
            layer.get("type"),
            layer.get("id"),
            ", ".join(sorted(bad)),
        )


# The builder's builtin fill patterns, registered in the browser by
# `layer-adapters/fill-pattern-images.ts` and never in the served `map_icons`
# sprite. Mirrors `FILL_PATTERN_IDS`.
#
# Matched exactly, never by prefix: a real `map_icons` slug like
# `geolens-fill-logo.png` can carry the `geolens-fill-` prefix, and reserving
# it would strip a working pattern.
_BUILTIN_FILL_PATTERN_IDS = frozenset(
    {
        "geolens-fill-hatch",
        "geolens-fill-crosshatch",
        "geolens-fill-diagonal",
        "geolens-fill-dots",
        "geolens-fill-grid",
    }
)


def _references_builtin_fill_pattern(value: Any) -> bool:
    """Whether a fill-pattern value is a builtin id.

    A plain string only. A composite value (expression, legacy function
    object) is left alone on purpose: MapLibre resolves a missing pattern by
    skipping it (`styleimagemissing` is the documented runtime hook), so a
    plain builtin degrades and stays repairable, while stripping a working
    expression would remove authored content no hook can restore.

    The builder only ever writes a plain string; every composite arrives via
    import or the open `paint` API and is the author's to own. Reading one
    correctly needs a real expression evaluator.
    """
    return isinstance(value, str) and value in _BUILTIN_FILL_PATTERN_IDS


def _strip_builtin_fill_pattern(layer: dict[str, Any]) -> None:
    """Drop a builtin fill-pattern from an emitted layer, falling back to a colour.

    An external client asks the sprite for an id it doesn't contain and
    renders no fill. In-app surfaces never hit this: they use the client-side
    adapter registry that generates images in-browser.

    A solid fill is the honest export of a pattern the document can't carry;
    baking the generators into the sprite can't hold the per-layer tint the
    client-side generator applies.

    Only the five builtin ids are stripped, a closed set known absent from the
    sprite. Any other value may name a real ``map_icons`` entry, and dropping
    it would break a working style.
    """
    paint = layer.get("paint")
    if not isinstance(paint, dict):
        return
    if not _references_builtin_fill_pattern(paint.get("fill-pattern")):
        return
    del paint["fill-pattern"]
    if "fill-color" not in paint:
        paint["fill-color"] = DEFAULT_FILL_COLOR
    logger.debug(
        "Exported layer %s as a solid fill: builtin fill patterns are not in the sprite",
        layer.get("id"),
    )


def _validate_emitted_layer(layer: dict[str, Any]) -> None:
    """Strip non-spec paint/layout properties from ONE emitted layer in place."""
    layer_type = layer.get("type")
    if layer_type == "fill":
        _strip_builtin_fill_pattern(layer)
    paint_allowed = _PAINT_PROPERTIES_BY_TYPE.get(layer_type)
    if paint_allowed is not None:
        _strip_unknown_properties(layer, "paint", paint_allowed)
    layout_allowed = _LAYOUT_PROPERTIES_BY_TYPE.get(layer_type)
    if layout_allowed is not None:
        _strip_unknown_properties(layer, "layout", layout_allowed)
    # Type-contract check runs after the name allowlist on every typed layer.
    _strip_wrong_typed_values(layer, "paint")


def _validated_layers(layers: list[Any]) -> list[Any]:
    """``layers`` with the non-spec paint/layout properties stripped in place
    and any layer that can't be validated dropped."""
    kept: list[Any] = []
    for layer in layers:
        if isinstance(layer, dict):
            try:
                _validate_emitted_layer(layer)
            except _MALFORMED_STYLE_ERRORS:
                # A nonsense stored paint value must degrade one layer, not
                # 500 the whole style endpoint. A dropped primary's companion
                # is left in place and still renders.
                logger.warning(
                    "Dropping emitted style layer %r: its stored paint/layout "
                    "could not be validated",
                    layer.get("id"),
                    exc_info=True,
                )
                continue
        kept.append(layer)
    return kept


def _validate_emitted_style(style: dict[str, Any]) -> None:
    """Strip non-spec paint/layout properties from every emitted layer in place."""
    layers = style.get("layers")
    if not isinstance(layers, list):
        return
    kept = _validated_layers(layers)
    if len(kept) != len(layers):
        style["layers"] = kept


def project_terrain_config(
    terrain_config: Any, visible_dataset_ids: Iterable[Any]
) -> dict[str, Any] | None:
    """Return the terrain binding only when its DEM is among the visible datasets.

    The binding names its DEM by dataset id, so handing it to a caller who cannot
    see that dataset discloses the id of a hidden dataset. A binding without a DEM
    id names nothing and passes through.
    """
    if not isinstance(terrain_config, dict):
        return None
    source_id = terrain_config.get("source_dataset_id")
    if source_id is None:
        return terrain_config
    if str(source_id) in {str(dataset_id) for dataset_id in visible_dataset_ids}:
        return terrain_config
    return None


def _column_names(layer: MapLayerResponse) -> set[str]:
    return {
        column["name"]
        for column in layer.dataset_column_info or []
        if isinstance(column, dict) and isinstance(column.get("name"), str)
    }


def _warn_dropped(layer: MapLayerResponse) -> None:
    logger.warning(
        "Dropping map layer %s from the exported style: its stored "
        "paint/layout could not be serialized",
        layer.id,
        exc_info=True,
    )


def build_maplibre_style(
    map_obj: Map,
    layers: list[MapLayerResponse],
    *,
    mvt_source_layer_prefix: str = "data",
    terrain_dataset_ids: Iterable[Any] | None = None,
    app_url: str | None = None,
    api_url: str | None = None,
    plain_sprite: bool = False,
) -> dict[str, Any]:
    """Build a complete MapLibre style document from saved map data.

    ``plain_sprite`` writes ``sprite`` as a URL string naming a sprite whose
    entries carry the ``geolens:`` prefix, so every image name stays as is.

    The terrain binding is kept only when its DEM is in ``terrain_dataset_ids``,
    which defaults to the layers' datasets. Vector tile and sprite URLs are on
    ``api_url``; raster tile URLs and ``glyphs`` are on ``app_url``, where the
    frontend serves them. Without a base URL a path stays relative.
    """
    sources: dict[str, Any] = {}
    style_layers: list[dict[str, Any]] = []
    # MapLibre draws later layers on top; sort_order 0 draws on top in GeoLens.
    emitted_by_layer: list[tuple[MapLayerResponse, str, list[dict[str, Any]]]] = []
    # A dataset's layers share one source, whose tiles must carry every
    # column any emitted layer of it keeps after validation, whichever layer
    # creates it.
    shared_cols: dict[str, set[str]] = {}
    known_cols: dict[str, set[str]] = {}
    for layer in sorted(layers, key=lambda item: item.sort_order, reverse=True):
        source_id = f"geolens-{_safe_id(str(layer.dataset_id))}"
        # Same bound as `_validate_emitted_style`, one stage earlier. A
        # malformed layer is dropped and its source stays unregistered until
        # it serializes, so no orphan is left behind.
        try:
            emitted = _validated_layers(
                _style_layer_for_map_layer(layer, source_id, mvt_source_layer_prefix)
            )
        except _MALFORMED_STYLE_ERRORS:
            _warn_dropped(layer)
            continue
        emitted_by_layer.append((layer, source_id, emitted))
        if layer.dataset_column_info is not None:
            known_cols.setdefault(source_id, set()).update(_column_names(layer))
        for style_layer in emitted:
            shared_cols.setdefault(source_id, set()).update(
                emitted_columns(style_layer)
            )
    for layer, source_id, emitted in emitted_by_layer:
        try:
            # A layer that draws nothing, such as a mesh-only terrain DEM,
            # registers no source for the dataset's drawn layers to inherit.
            new_source = None
            if source_id in sources:
                _append_cluster_source_metadata(sources[source_id], layer)
            elif emitted:
                cols = shared_cols.get(source_id)
                if cols is not None and source_id in known_cols:
                    # The static keys a style reads include data, such as a
                    # literal object's; only the dataset's columns can be asked
                    # for.
                    cols = cols & known_cols[source_id]
                new_source = _source_for_layer(layer, api_url, app_url, cols)
        except _MALFORMED_STYLE_ERRORS:
            _warn_dropped(layer)
            continue
        if new_source is not None:
            sources[source_id] = new_source
        style_layers.extend(emitted)
    # Labels draw above every layer's geometry, as in the map builder; the
    # sort is stable, so each group keeps its order.
    style_layers.sort(
        key=lambda item: item["metadata"]["geolens"].get("companion") == "label"
    )

    # Set lineMetrics: true on vector sources needing line-gradient
    # (paint['line-gradient'] or builder.lineGradient), tracking the
    # originating layer per source for the incompatibility warning.
    gradient_layer_by_source: dict[str, MapLayerResponse] = {}
    for layer in layers:
        if _layer_uses_line_gradient(layer):
            source_id = f"geolens-{_safe_id(str(layer.dataset_id))}"
            # First wins: `_drop_unsupported_line_gradient` already warned on
            # layers with paint set, and one layer per source is enough to
            # identify the warning.
            gradient_layer_by_source.setdefault(source_id, layer)
    for source_id, originating_layer in gradient_layer_by_source.items():
        src = sources.get(source_id)
        if src is None:
            continue
        src_type = src.get("type")
        if src_type in _LINE_GRADIENT_SOURCE_TYPES:
            src["lineMetrics"] = True
        else:
            # Builder intent on an incompatible source needs its own warning:
            # paint['line-gradient'] warns via the paint-drop path, but a
            # builder-only mismatch wouldn't.
            logger.warning(
                "Skipping lineMetrics on source %s: type %r cannot support line-gradient "
                "(originating layer %s)",
                source_id,
                src_type,
                originating_layer.id,
            )

    terrain_block: dict[str, Any] | None = None
    if terrain_dataset_ids is None:
        terrain_dataset_ids = [layer.dataset_id for layer in layers]
    tc = project_terrain_config(map_obj.terrain_config, terrain_dataset_ids)
    if tc and tc.get("enabled") and tc.get("source_dataset_id"):
        try:
            exaggeration = float(tc.get("exaggeration", 1.0))
        except (TypeError, ValueError):
            exaggeration = 1.0
        terrain_dataset_id = str(tc["source_dataset_id"])
        terrain_source_id = f"geolens-{_safe_id(terrain_dataset_id)}"
        existing = sources.get(terrain_source_id)
        if isinstance(existing, dict) and existing.get("type") == "raster-dem":
            # The visible DEM is already a raster-dem mesh (hillshade mode);
            # point the terrain root straight at it.
            terrain_block = {"source": terrain_source_id, "exaggeration": exaggeration}
        else:
            # The DEM renders as plain raster or has no visible layer, so the
            # existing source isn't a valid `raster-dem`; emit a dedicated
            # mesh source.
            terrain_layer = next(
                (
                    layer
                    for layer in layers
                    if str(layer.dataset_id) == terrain_dataset_id
                ),
                None,
            )
            if terrain_layer is not None:
                mesh_source_id = f"geolens-terrain-{_safe_id(terrain_dataset_id)}"
                if mesh_source_id not in sources:
                    mesh_source = _raster_dem_source(terrain_layer, api_url, app_url)
                    mesh_source["metadata"] = {
                        "geolens": {
                            "dataset_id": terrain_dataset_id,
                            "table_name": terrain_layer.dataset_table_name,
                            "geometry_type": terrain_layer.dataset_geometry_type,
                            "record_type": terrain_layer.dataset_record_type,
                            "terrain_mesh": True,
                        }
                    }
                    sources[mesh_source_id] = mesh_source
                terrain_block = {
                    "source": mesh_source_id,
                    "exaggeration": exaggeration,
                }

    style: dict[str, Any] = {
        "version": STYLE_VERSION,
        "name": map_obj.name,
        "metadata": {
            "geolens": {
                "map_id": str(map_obj.id),
                "description": map_obj.description,
                "basemap_style": map_obj.basemap_style,
                "show_basemap_labels": map_obj.show_basemap_labels,
                # Lenient on the read/export path, so stored schema skew
                # degrades instead of 500-ing GET style.json.
                "basemap_config": _clean_basemap_config(
                    getattr(map_obj, "basemap_config", None), lenient=True
                ),
                "terrain_config": tc,
            }
        },
        "sprite": (
            _absolute(api_url, PREFIXED_SPRITE_URL)
            if plain_sprite
            else [{"id": GEOLENS_SPRITE_ID, "url": _absolute(api_url, SPRITE_URL)}]
        ),
        "glyphs": _absolute(app_url, GLYPHS_PATH),
        "sources": sources,
        "layers": style_layers,
    }
    # Emit `projection` at the GL style root from basemap_config so a
    # spec-conformant consumer honors it, not only the private basemap_config
    # metadata namespace.
    basemap_config = style["metadata"]["geolens"]["basemap_config"]
    if isinstance(basemap_config, dict) and basemap_config.get("projection"):
        style["projection"] = {"type": basemap_config["projection"]}
    # Root `light`/`sky`/`fog`/`transition` are not emitted: the Map model has
    # no column to persist them, so there is nothing to round-trip.
    if (
        map_obj.center_lng is not None
        and map_obj.center_lat is not None
        and math.isfinite(map_obj.center_lng)
        and math.isfinite(map_obj.center_lat)
    ):
        style["center"] = [map_obj.center_lng, map_obj.center_lat]
    if map_obj.zoom is not None:
        style["zoom"] = map_obj.zoom
    style["bearing"] = map_obj.bearing or 0
    style["pitch"] = map_obj.pitch or 0
    if terrain_block:
        style["terrain"] = terrain_block
    # Validate against the per-layer paint/layout allow-list so a misspelled
    # or wrong-surface property cannot be emitted.
    _validate_emitted_style(style)
    return style
