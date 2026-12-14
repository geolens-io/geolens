"""Style vocabulary accepted from map publishers, and its published descriptions.

The style field kinds also tell the manifest which top-level values can
refer to source columns. The vocabulary supplies both the style sanitizers
and the OpenAPI descriptions of ``MapLayerInput``.
"""

from collections.abc import Collection
from enum import Enum, auto

PUBLISHING_GUIDE_URL = (
    "https://docs.getgeolens.com/guides/api/publishing-from-desktop-gis/"
)

LABEL_METADATA_KEYS = frozenset(
    {
        "column",
        "fontSize",
        "textColor",
        "haloColor",
        "haloWidth",
        "minZoom",
        "maxZoom",
        "placement",
        "textAnchor",
        "textOpacity",
        "textOffset",
        "allowOverlap",
    }
)


class StyleMetadataKind(Enum):
    VALUE = auto()
    COLUMN = auto()
    SAVED_PAINT = auto()
    SYMBOL = auto()
    BUILDER = auto()


STYLE_METADATA_FIELDS = {
    "column": StyleMetadataKind.COLUMN,
    "heatmapPaint": StyleMetadataKind.SAVED_PAINT,
    "savedCirclePaint": StyleMetadataKind.SAVED_PAINT,
    "symbol": StyleMetadataKind.SYMBOL,
    "builder": StyleMetadataKind.BUILDER,
    "mode": StyleMetadataKind.VALUE,
    "ramp": StyleMetadataKind.VALUE,
    "classCount": StyleMetadataKind.VALUE,
    "method": StyleMetadataKind.VALUE,
    "categories": StyleMetadataKind.VALUE,
    "breaks": StyleMetadataKind.VALUE,
    "colors": StyleMetadataKind.VALUE,
    "target": StyleMetadataKind.VALUE,
    "sizes": StyleMetadataKind.VALUE,
    "render_mode": StyleMetadataKind.VALUE,
    "legendLabel": StyleMetadataKind.VALUE,
    "reversed": StyleMetadataKind.VALUE,
    "sizeRange": StyleMetadataKind.VALUE,
    "sizeLabel": StyleMetadataKind.VALUE,
    "colorLabel": StyleMetadataKind.VALUE,
    "nullColor": StyleMetadataKind.VALUE,
}
STYLE_METADATA_KEYS = STYLE_METADATA_FIELDS.keys()

SYMBOL_METADATA_KEYS = frozenset(
    {
        "iconImage",
        "iconSize",
        "iconRotation",
        "iconAnchor",
        "iconOffset",
        "categoryColumn",
        "categories",
    }
)

# Spellings as stored. Writes also accept the camelCase aliases of the
# snake_case keys; lineGradient and symbol are stored as written.
BUILDER_STYLE_KEYS = frozenset(
    {
        "fill_disabled",
        "stroke_disabled",
        "fill_opacity_saved",
        "fill_color_saved",
        "outline_width_saved",
        "outline_color",
        "outline_width",
        "heatmap_ramp",
        "heatmap_reversed",
        "heatmap_weight_column",
        "height_column",
        "height_scale",
        "extrusion_min_zoom",
        "extrusion_opacity",
        "arrow_color",
        "arrow_size",
        "arrow_spacing",
        "cluster_radius",
        "cluster_max_zoom",
        "cluster_color",
        "cluster_text_color",
        "cluster_text_size",
        "cluster_color_ramp",
        "cluster_show_counts",
        "folder_group_id",
        "folder_group_name",
        "folder_group_expanded",
        "colormap",
        "stretch",
        "pmin",
        "pmax",
        "sigma",
        "hypso_enabled",
        "hypso_ramp",
        "hypso_reversed",
        "lineGradient",
        "symbol",
    }
)


def _listed(keys: Collection[str]) -> str:
    return ", ".join(sorted(keys))


LABEL_CONFIG_DESCRIPTION = (
    f"Text label configuration. Accepted keys: {_listed(LABEL_METADATA_KEYS)}. "
    "Unknown keys are dropped when the map is exported as a MapLibre style. "
    f"See {PUBLISHING_GUIDE_URL}"
)

STYLE_CONFIG_DESCRIPTION = (
    "Data-driven and builder UI style configuration. Accepted top-level keys: "
    f"{_listed(STYLE_METADATA_KEYS)}; other top-level keys are dropped when the "
    "map is exported as a MapLibre style. Builder-only state lives under "
    f"builder, whose interpreted keys are {_listed(BUILDER_STYLE_KEYS)}. "
    "Other builder keys are stored and exported unchanged but have no effect. "
    "legendLabel replaces the layer's name in the legend and layer list; "
    "colorLabel and sizeLabel replace the column name in the title of the "
    "color and size legend sections. "
    f"See {PUBLISHING_GUIDE_URL}"
)
