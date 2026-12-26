"""Tests for saved map MapLibre style JSON import/export helpers."""

import json
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app.modules.catalog.maps.models import Map
from app.modules.catalog.maps.schemas import MapLayerResponse
from app.modules.catalog.maps import style_json
from app.modules.catalog.maps.style_json import (
    _COLOR_RELIEF_RAMPS,
    build_maplibre_style,
    parse_maplibre_style_import,
)
from app.processing.tiles.signing import verify_tile_signature


def _map(**overrides):
    map_obj = Map(
        id=overrides.get("id", uuid.uuid4()),
        name=overrides.get("name", "Transit map"),
        description=overrides.get("description", "Routes and stops"),
        created_by=uuid.uuid4(),
        center_lng=-73.98,
        center_lat=40.75,
        zoom=11,
        bearing=15,
        pitch=30,
        basemap_style="openfreemap-positron",
        show_basemap_labels=True,
        visibility="private",
    )
    return map_obj


def _layer(**overrides):
    return MapLayerResponse(
        id=overrides.get("id", uuid.uuid4()),
        dataset_id=overrides.get("dataset_id", uuid.uuid4()),
        dataset_name=overrides.get("dataset_name", "Stops"),
        dataset_geometry_type=overrides.get("dataset_geometry_type", "POINT"),
        dataset_table_name=overrides.get("dataset_table_name", "public_stops"),
        dataset_extent_bbox=None,
        dataset_column_info=overrides.get("dataset_column_info"),
        dataset_feature_count=overrides.get("dataset_feature_count", None),
        dataset_sample_values=None,
        display_name=overrides.get("display_name", "Stops"),
        sort_order=overrides.get("sort_order", 0),
        visible=overrides.get("visible", True),
        opacity=overrides.get("opacity", 0.9),
        paint=overrides.get(
            "paint",
            {
                "circle-color": "#2563eb",
                "circle-radius": 6,
                "_outline-color": "#111827",
            },
        ),
        layout=overrides.get("layout", {}),
        layer_type=overrides.get("layer_type", "vector_geolens"),
        dataset_record_type=overrides.get("dataset_record_type", "vector_dataset"),
        filter=overrides.get("filter", ["==", "status", "open"]),
        label_config=overrides.get("label_config", {"column": "name"}),
        popup_config=overrides.get("popup_config"),
        style_config=overrides.get("style_config", None),
        show_in_legend=True,
        is_3d=overrides.get("is_3d", False),
        is_dem=overrides.get("is_dem", False),
        dem_vertical_units=overrides.get("dem_vertical_units", None),
        dataset_attribution=overrides.get("dataset_attribution", None),
    )


def _dem_layer(dem_id=None, **overrides):
    defaults = {
        "id": uuid.uuid4(),
        "dataset_id": dem_id or uuid.uuid4(),
        "dataset_name": "Elevation",
        "dataset_geometry_type": None,
        "dataset_table_name": "dem_tiles",
        "layer_type": "raster_geolens",
        "dataset_record_type": "raster_dataset",
        "is_dem": True,
        "filter": None,
        "label_config": None,
        "style_config": {"render_mode": "hillshade"},
        "paint": {
            "hillshade-illumination-direction": 315,
            "hillshade-exaggeration": 0.7,
            "hillshade-shadow-color": "#222222",
        },
        "layout": {},
    }
    defaults.update(overrides)
    return _layer(**defaults)


def test_build_maplibre_style_exports_clean_sources_layers_and_viewport():
    dataset_id = uuid.uuid4()
    layer = _layer(dataset_id=dataset_id)

    style = build_maplibre_style(_map(), [layer])

    assert style["version"] == 8
    assert style["center"] == [-73.98, 40.75]
    assert style["zoom"] == 11
    assert style["sprite"] == [{"id": "geolens", "url": "/maps/sprites/geolens"}]
    assert style["glyphs"].endswith("/{fontstack}/{range}.pbf")
    assert list(style["sources"]) == [f"geolens-{dataset_id}"]
    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "vector"
    assert source["metadata"]["geolens"]["dataset_id"] == str(dataset_id)
    tile_url = source["tiles"][0]
    assert tile_url.startswith("/tiles/data.public_stops/{z}/{x}/{y}.pbf?")
    tile_params = parse_qs(urlsplit(tile_url).query)
    assert tile_params["scope"] == ["public_stops:p0"]
    assert "sig" in tile_params
    assert "exp" in tile_params
    assert verify_tile_signature(
        "public_stops:p0", int(tile_params["exp"][0]), tile_params["sig"][0]
    )

    primary = style["layers"][0]
    assert primary["type"] == "circle"
    assert primary["filter"] == ["==", "status", "open"]
    assert "_outline-color" not in primary["paint"]
    assert primary["metadata"]["geolens"]["style_config"] is None
    assert style["layers"][1]["id"].endswith("-label")
    assert style["layers"][1]["layout"]["text-field"] == ["get", "name"]
    assert style["layers"][1]["layout"]["text-font"] == ["Noto Sans Regular"]


def test_hosted_style_tile_signature_is_bound_to_active_tenant(monkeypatch):
    from app.core.db.tenant_session import current_tenant_var

    tenant_id = "00000000-0000-0000-0000-0000000000aa"
    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    token = current_tenant_var.set(tenant_id)
    try:
        style = build_maplibre_style(_map(), [_layer()])
    finally:
        current_tenant_var.reset(token)

    tile_url = next(iter(style["sources"].values()))["tiles"][0]
    params = parse_qs(urlsplit(tile_url).query)
    scope = f"{tenant_id}:public_stops:p0"
    assert params["scope"] == [scope]
    assert verify_tile_signature(scope, int(params["exp"][0]), params["sig"][0])


def test_hosted_style_tile_signature_fails_closed_without_tenant(monkeypatch):
    from app.core.db.tenant_session import current_tenant_var

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    token = current_tenant_var.set(None)
    try:
        with pytest.raises(RuntimeError, match="Tenant context is required"):
            build_maplibre_style(_map(), [_layer()])
    finally:
        current_tenant_var.reset(token)


def test_build_maplibre_style_consolidates_symbol_label_output():
    layer = _layer(
        style_config={
            "render_mode": "symbol",
            "symbol": {
                "iconImage": "bus",
                "iconSize": 1.25,
                "iconRotation": 30,
                "iconAnchor": "bottom",
                "iconOffset": [0, -1],
            },
        },
        label_config={"column": "route"},
    )

    style = build_maplibre_style(_map(), [layer])

    assert len(style["layers"]) == 1
    symbol = style["layers"][0]
    assert symbol["type"] == "symbol"
    assert symbol["layout"]["icon-image"] == "geolens:bus"
    assert symbol["layout"]["icon-size"] == 1.25
    assert symbol["layout"]["icon-rotate"] == 30
    assert symbol["layout"]["icon-anchor"] == "bottom"
    assert symbol["layout"]["icon-offset"] == [0, -1]
    assert symbol["layout"]["text-field"] == ["get", "route"]
    assert symbol["layout"]["text-font"] == ["Noto Sans Regular"]


def test_build_maplibre_style_exports_line_dasharray_as_paint_property():
    layer = _layer(
        dataset_geometry_type="LineString",
        paint={"line-color": "#2255aa", "line-width": 3},
        layout={"line-dasharray": [4, 2], "line-cap": "square"},
        label_config=None,
    )

    style = build_maplibre_style(_map(), [layer])

    line = style["layers"][0]
    assert line["type"] == "line"
    assert line["paint"]["line-dasharray"] == [4, 2]
    assert "line-dasharray" not in line["layout"]


def test_fill_outline_color_in_paint_colors_the_outline_companion():
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#94a3b8", "fill-outline-color": "#14532d"},
        label_config=None,
        style_config=None,
    )

    style = build_maplibre_style(_map(), [layer])

    outline = next(e for e in style["layers"] if e["type"] == "line")
    assert outline["paint"]["line-color"] == "#14532d"


def test_build_maplibre_style_exports_fill_companion_layers():
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#94a3b8"},
        label_config=None,
        style_config={
            "builder": {
                "outlineColor": "#112233",
                "outlineWidth": 4,
                "heightColumn": "height_m",
                "heightScale": 1.6,
                "extrusionMinZoom": 12.5,
                "extrusionOpacity": 0.94,
            }
        },
    )

    style = build_maplibre_style(_map(), [layer])

    assert [entry["type"] for entry in style["layers"]] == [
        "fill",
        "line",
        "fill-extrusion",
    ]
    fill, outline, extrusion = style["layers"]
    assert fill["metadata"]["geolens"]["style_config"] == {
        "builder": {
            "outlineColor": "#112233",
            "outlineWidth": 4,
            "heightColumn": "height_m",
            "heightScale": 1.6,
            "extrusionMinZoom": 12.5,
            "extrusionOpacity": 0.94,
        }
    }
    assert outline["id"] == f"{fill['id']}-outline"
    assert outline["metadata"]["geolens"]["companion"] == "outline"
    assert outline["paint"] == {
        "line-color": "#112233",
        "line-width": 4,
        "line-opacity": 0.9,
    }
    assert outline["filter"] == ["==", "status", "open"]
    assert extrusion["id"] == f"{fill['id']}-extrusion"
    assert extrusion["metadata"]["geolens"]["companion"] == "extrusion"
    assert extrusion["paint"]["fill-extrusion-height"] == [
        "*",
        [
            "coalesce",
            ["to-number", ["get", "height_m"], 0],
            0,
        ],
        1.6,
    ]
    assert extrusion["minzoom"] == 12.5
    # The layer is 90% opaque, and its 3D shapes are never more opaque than it.
    assert extrusion["paint"]["fill-extrusion-opacity"] == 0.9
    assert extrusion["paint"]["fill-extrusion-color"] == "#94a3b8"


# Once a fill pattern owns the fill, the builder keeps `fill-color`
# out of paint and the colour lives in the builder stash. The extrusion companion is
# the only exported layer that needs a solid colour, so it has to read the stash or a
# patterned 3D layer exports default blue while the builder draws the saved colour.
def test_extrusion_companion_colors_from_the_fill_color_stash():
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-pattern": "geolens-fill-hatch", "fill-opacity": 0.8},
        label_config=None,
        style_config={
            "builder": {"heightColumn": "height_m", "fillColorSaved": "#94a3b8"}
        },
    )

    style = build_maplibre_style(_map(), [layer])

    extrusion = style["layers"][-1]
    assert extrusion["type"] == "fill-extrusion"
    assert extrusion["paint"]["fill-extrusion-color"] == "#94a3b8"


def test_extrusion_companion_keeps_an_expression_fill_color_over_the_stash():
    """paint wins when it has a colour, and an expression must survive intact."""
    expression = ["match", ["get", "k"], "a", "#ff0000", "#00ff00"]
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": expression},
        label_config=None,
        style_config={
            "builder": {"heightColumn": "height_m", "fillColorSaved": "#94a3b8"}
        },
    )

    style = build_maplibre_style(_map(), [layer])

    assert style["layers"][-1]["paint"]["fill-extrusion-color"] == expression


def test_extrusion_companion_ignores_a_non_string_fill_color_stash():
    """`style_config` gets size validation only, so the stash may hold anything.

    Offering a number or object as the fallback does not corrupt the document —
    `_strip_wrong_typed_values` pops it on the way out — but the companion then
    ships with NO `fill-extrusion-color`, so MapLibre draws the spec default black
    rather than the brand blue this fallback exists to supply.
    """
    for junk in (42, {"r": 1}, ["#fff"], True, None):
        layer = _layer(
            dataset_geometry_type="POLYGON",
            paint={"fill-pattern": "geolens-fill-hatch"},
            label_config=None,
            style_config={
                "builder": {"heightColumn": "height_m", "fillColorSaved": junk}
            },
        )

        style = build_maplibre_style(_map(), [layer])

        assert (
            style["layers"][-1]["paint"]["fill-extrusion-color"]
            == style_json.DEFAULT_FILL_COLOR
        )


def test_builtin_pattern_export_keeps_the_stashed_fill_color():
    """A builder-patterned polygon exports in the colour the user chose.

    #917 strips a builtin `fill-pattern` at export and falls back to a solid
    colour, but a patterned layer keeps NO `fill-color` in paint —
    the choice lives in `builder.fillColorSaved`. Without seeding it, every
    builder-patterned polygon exported as DEFAULT_FILL_COLOR.
    """
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-pattern": "geolens-fill-hatch", "fill-opacity": 0.5},
        label_config=None,
        style_config={"builder": {"fillColorSaved": "#ff0000"}},
    )

    style = build_maplibre_style(_map(), [layer])

    fill = next(lyr for lyr in style["layers"] if lyr.get("type") == "fill")
    assert fill["paint"]["fill-color"] == "#ff0000"
    assert "fill-pattern" not in fill["paint"]


def test_builtin_pattern_export_seeds_over_an_explicit_null_fill_color():
    """`fill-color: null` is not a colour, so the stash still wins.

    An API-authored or imported layer can carry an explicit null
    there, and a presence test read that as "already coloured" — #917 then stripped the
    pattern and left the null in place (`_strip_wrong_typed_values` does not pop it), so
    MapLibre resolved the null to its own default instead of the saved colour. Measured
    before the fix: the emitted paint was `{'fill-color': None, 'fill-opacity': 0.5}`.
    """
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={
            "fill-pattern": "geolens-fill-hatch",
            "fill-color": None,
            "fill-opacity": 0.5,
        },
        label_config=None,
        style_config={"builder": {"fillColorSaved": "#ff0000"}},
    )

    style = build_maplibre_style(_map(), [layer])

    fill = next(lyr for lyr in style["layers"] if lyr.get("type") == "fill")
    assert fill["paint"]["fill-color"] == "#ff0000"
    assert "fill-pattern" not in fill["paint"]


def test_builtin_pattern_export_falls_back_to_default_without_a_stash():
    """No stash to honour, so #917's own DEFAULT_FILL_COLOR fallback still applies."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-pattern": "geolens-fill-hatch"},
        label_config=None,
        style_config=None,
    )

    style = build_maplibre_style(_map(), [layer])

    fill = next(lyr for lyr in style["layers"] if lyr.get("type") == "fill")
    assert fill["paint"]["fill-color"] == style_json.DEFAULT_FILL_COLOR


def test_non_builtin_pattern_export_is_left_alone_by_the_stash_seed():
    """A real sprite entry is NOT stripped, so the seed must not add a colour to it.

    #917 deliberately leaves non-builtin ids alone; seeding a `fill-color` beside a
    surviving pattern would change a working exported style.
    """
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-pattern": "customer-logo"},
        label_config=None,
        style_config={"builder": {"fillColorSaved": "#ff0000"}},
    )

    style = build_maplibre_style(_map(), [layer])

    fill = next(lyr for lyr in style["layers"] if lyr.get("type") == "fill")
    assert fill["paint"]["fill-pattern"] == "customer-logo"
    assert "fill-color" not in fill["paint"]


def test_build_maplibre_style_glyphs_point_at_the_instance_fonts():
    style = build_maplibre_style(
        _map(), [_layer()], app_url="https://maps.example.org/"
    )

    assert style["glyphs"] == "https://maps.example.org/fonts/{fontstack}/{range}.pbf"


def test_build_maplibre_style_urls_are_absolute_on_the_right_origins():
    """Vector tiles and the sprite are served by the API, raster tiles by the app."""
    vector_id, dem_id = uuid.uuid4(), uuid.uuid4()
    style = build_maplibre_style(
        _map(),
        [_layer(dataset_id=vector_id), _dem_layer(dem_id=dem_id)],
        app_url="https://gis.example.org",
        api_url="https://gis.example.org/api",
    )
    vector_tile = style["sources"][f"geolens-{vector_id}"]["tiles"][0]
    assert vector_tile.startswith(
        "https://gis.example.org/api/tiles/data.public_stops/"
    )
    raster_tile = style["sources"][f"geolens-{dem_id}"]["tiles"][0]
    assert raster_tile.startswith(
        f"https://gis.example.org/raster-tiles/{dem_id}/tiles/"
    )
    assert (
        style["sprite"][0]["url"] == "https://gis.example.org/api/maps/sprites/geolens"
    )
    assert style["glyphs"] == "https://gis.example.org/fonts/{fontstack}/{range}.pbf"


def test_build_maplibre_style_emits_raster_dem_source_for_hillshade():
    dem_id = uuid.uuid4()
    layer = _dem_layer(dem_id=dem_id)
    style = build_maplibre_style(_map(), [layer])
    source = style["sources"][f"geolens-{dem_id}"]
    assert source["type"] == "raster-dem"
    assert source["encoding"] == "mapbox"
    assert source["tileSize"] == 256
    assert source["tiles"][0].startswith(f"/raster-tiles/{dem_id}/tiles/")


def test_build_maplibre_style_emits_hillshade_layer_type_and_no_fill_companions():
    layer = _dem_layer()
    style = build_maplibre_style(_map(), [layer])
    layer_types = [entry["type"] for entry in style["layers"]]
    assert layer_types == ["hillshade"]
    primary = style["layers"][0]
    assert primary["type"] == "hillshade"
    assert "source-layer" not in primary
    assert set(primary["paint"]).issubset(
        {
            "hillshade-illumination-direction",
            "hillshade-illumination-anchor",
            "hillshade-exaggeration",
            "hillshade-shadow-color",
            "hillshade-highlight-color",
            "hillshade-accent-color",
        }
    )
    assert primary["paint"]["hillshade-exaggeration"] == 0.7


def test_build_maplibre_style_exports_terrain_block():
    dem_id = uuid.uuid4()
    map_obj = _map()
    map_obj.terrain_config = {
        "enabled": True,
        "source_dataset_id": str(dem_id),
        "exaggeration": 2.5,
    }
    style = build_maplibre_style(map_obj, [_dem_layer(dem_id=dem_id)])
    assert style["terrain"] == {
        "source": f"geolens-{dem_id}",
        "exaggeration": 2.5,
    }
    # metadata fallback is still emitted
    assert style["metadata"]["geolens"]["terrain_config"]["enabled"] is True
    assert style["metadata"]["geolens"]["terrain_config"]["source_dataset_id"] == str(
        dem_id
    )


def test_build_maplibre_style_exports_basemap_config_metadata():
    map_obj = _map()
    map_obj.basemap_config = {
        "label_mode": "subtle",
        "road_visibility": "hidden",
        "boundary_visibility": "subtle",
        "building_visibility": False,
        "land_water_tone": "muted",
        "relief_contrast": "strong",
    }

    style = build_maplibre_style(map_obj, [_layer()])

    # The serialized output normalizes BasemapConfig through Pydantic, which
    # adds the schema defaults: opacity=1.0,
    # background_color=None, sublayer_overrides=None,
    # and basemap_position=None / projection=None (jsonb-additive).
    expected = {
        **map_obj.basemap_config,
        "opacity": 1.0,
        "background_color": None,
        "sublayer_overrides": None,
        "basemap_position": None,
        "projection": None,
    }
    assert style["metadata"]["geolens"]["basemap_config"] == expected


def test_build_maplibre_style_omits_terrain_when_dem_source_missing():
    missing_dem_id = str(uuid.uuid4())
    map_obj = _map()
    map_obj.terrain_config = {
        "enabled": True,
        "source_dataset_id": missing_dem_id,  # no matching layer below
        "exaggeration": 1.5,
    }
    style = build_maplibre_style(map_obj, [_layer()])  # vector layer only
    assert "terrain" not in style
    assert style["metadata"]["geolens"]["terrain_config"] is None
    assert missing_dem_id not in json.dumps(style)


def test_build_maplibre_style_preserves_builder_style_config_in_layer_metadata():
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#94a3b8"},
        label_config=None,
        style_config={
            "builder": {
                "outlineColor": "#aabbcc",
                "outlineWidth": 2,
                "heightColumn": "h",
                "_private": "should-be-dropped",
            },
            "render_mode": None,  # not a real render mode; ignored by allowlist
        },
    )
    style = build_maplibre_style(_map(), [layer])
    primary = style["layers"][0]
    builder = primary["metadata"]["geolens"]["style_config"]["builder"]
    assert builder["outlineColor"] == "#aabbcc"
    assert builder["outlineWidth"] == 2
    assert builder["heightColumn"] == "h"
    assert "_private" not in builder


def test_build_maplibre_style_canonicalizes_legacy_builder_aliases():
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#94a3b8"},
        label_config=None,
        style_config={
            "builder": {
                "outline_color": "#ffcf66",
                "outline_width": 0.25,
                "height_column": "height_m",
                "height_scale": 1.8,
                "extrusion_min_zoom": 12.5,
                "extrusion_opacity": 0.92,
                "cluster_radius": 72,
                "cluster_max_zoom": 13,
                "cluster_color": "#0ea5e9",
                "cluster_text_color": "#f8fafc",
                "cluster_text_size": 14,
            },
        },
    )

    style = build_maplibre_style(_map(), [layer])

    fill, outline, extrusion = style["layers"]
    builder = fill["metadata"]["geolens"]["style_config"]["builder"]
    assert builder == {
        "outlineColor": "#ffcf66",
        "outlineWidth": 0.25,
        "heightColumn": "height_m",
        "heightScale": 1.8,
        "extrusionMinZoom": 12.5,
        "extrusionOpacity": 0.92,
        "clusterRadius": 72,
        "clusterMaxZoom": 13,
        "clusterColor": "#0ea5e9",
        "clusterTextColor": "#f8fafc",
        "clusterTextSize": 14,
    }
    assert outline["paint"]["line-color"] == "#ffcf66"
    assert outline["paint"]["line-width"] == 0.25
    assert extrusion["minzoom"] == 12.5
    assert extrusion["paint"]["fill-extrusion-height"] == [
        "*",
        [
            "coalesce",
            ["to-number", ["get", "height_m"], 0],
            0,
        ],
        1.8,
    ]
    assert extrusion["paint"]["fill-extrusion-opacity"] == 0.9


@pytest.mark.parametrize(
    ("layer_opacity", "stored", "drawn"),
    [
        (1, None, 0.85),
        (0.5, None, 0.5),
        (0.3, None, 0.3),
        (0, None, 0),
        (1, 0.9, 0.9),
        (0.5, 0.9, 0.5),
        (0.3, 0.9, 0.3),
        (0.3, 0.3, 0.3),
    ],
)
def test_a_3d_layer_keeps_its_opacity_through_export_and_import(
    layer_opacity, stored, drawn
):
    builder = {"heightColumn": "height_m"}
    if stored is not None:
        builder["extrusionOpacity"] = stored
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#94a3b8"},
        label_config=None,
        opacity=layer_opacity,
        style_config={"builder": builder},
    )

    def drawn_opacity(style):
        return style["layers"][-1]["paint"]["fill-extrusion-opacity"]

    style = build_maplibre_style(_map(), [layer])
    [imported] = parse_maplibre_style_import(style).layers
    layer.opacity = imported.opacity
    layer.style_config = imported.style_config

    assert drawn_opacity(style) == drawn
    assert drawn_opacity(build_maplibre_style(_map(), [layer])) == drawn


def test_build_maplibre_style_emits_line_metrics_for_line_gradient_layer():
    gradient = [
        "interpolate",
        ["linear"],
        ["line-progress"],
        0,
        "#0000ff",
        1,
        "#00ff00",
    ]
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint={
            "line-color": "#000000",
            "line-width": 2,
            "line-gradient": gradient,
        },
        label_config=None,
        filter=None,
    )
    style = build_maplibre_style(_map(), [layer])
    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "vector"
    assert source["lineMetrics"] is True
    primary = style["layers"][0]
    assert primary["type"] == "line"
    assert primary["paint"]["line-gradient"] == gradient


def test_build_maplibre_style_emits_line_metrics_for_builder_intent_only():
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint={
            "line-color": "#000000",
            "line-width": 2,
        },
        style_config={
            "builder": {
                "lineGradient": {
                    "stops": [{"position": 0.0, "color": "#0000ff"}],
                }
            }
        },
        label_config=None,
        filter=None,
    )
    style = build_maplibre_style(_map(), [layer])
    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "vector"
    assert source["lineMetrics"] is True
    primary = style["layers"][0]
    assert "line-gradient" not in primary["paint"]


def test_build_maplibre_style_emits_line_arrow_companion_layer():
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="routes",
        paint={"line-color": "#2255aa", "line-width": 3},
        label_config=None,
        style_config={
            "render_mode": "arrow",
            "builder": {
                "arrowColor": "#fb923c",
                "arrowSize": 18,
                "arrowSpacing": 120,
            },
        },
    )

    style = build_maplibre_style(_map(), [layer])

    assert [entry["type"] for entry in style["layers"]] == ["line", "symbol"]
    primary, arrow = style["layers"]
    assert primary["source"] == f"geolens-{dataset_id}"
    assert primary["metadata"]["geolens"]["style_config"] == {
        "render_mode": "arrow",
        "builder": {
            "arrowColor": "#fb923c",
            "arrowSize": 18,
            "arrowSpacing": 120,
        },
    }
    assert arrow["id"] == f"{primary['id']}-arrow"
    assert arrow["metadata"]["geolens"] == {
        "companion": "arrow",
        "parent_layer_id": str(layer.id),
    }
    assert arrow["layout"] == {
        "symbol-placement": "line",
        "symbol-spacing": 120,
        "icon-image": "geolens:arrow-right",
        "icon-size": 18 / 14,
        "icon-allow-overlap": True,
        "icon-ignore-placement": True,
        "icon-rotation-alignment": "map",
    }
    assert arrow["paint"] == {
        "icon-color": "#fb923c",
        "icon-opacity": 0.9,
    }
    assert arrow["filter"] == ["==", "status", "open"]


def test_build_maplibre_style_exports_cluster_intent_with_point_fallback():
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="POINT",
        dataset_feature_count=120,
        paint={"circle-color": "#2255aa", "circle-radius": 6},
        label_config=None,
        style_config={
            "render_mode": "cluster",
            "builder": {
                "clusterRadius": 64,
                "clusterMaxZoom": 12,
                "clusterColor": "#fb923c",
                "clusterTextColor": "#111827",
                "clusterTextSize": 13,
            },
        },
    )

    style = build_maplibre_style(_map(), [layer])

    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "vector"
    assert "cluster" not in source
    assert source["metadata"]["geolens"]["cluster_renderers"] == [
        {
            "layer_id": str(layer.id),
            "source_strategy": "bounded-geojson",
            "status": "eligible",
            "feature_count": 120,
            "geojson_feature_limit": 5000,
            "standalone_fallback": "point-vector-tile",
        }
    ]
    assert [entry["type"] for entry in style["layers"]] == ["circle"]
    primary = style["layers"][0]
    assert primary["paint"] == {"circle-color": "#2255aa", "circle-radius": 6}
    assert primary["metadata"]["geolens"]["style_config"] == {
        "render_mode": "cluster",
        "builder": {
            "clusterRadius": 64,
            "clusterMaxZoom": 12,
            "clusterColor": "#fb923c",
            "clusterTextColor": "#111827",
            "clusterTextSize": 13,
        },
    }


def test_build_maplibre_style_documents_server_cluster_standalone_fallback():
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="POINT",
        dataset_feature_count=50_000,
        paint={"circle-color": "#2255aa", "circle-radius": 6},
        label_config=None,
        style_config={
            "render_mode": "cluster",
            "builder": {
                "clusterRadius": 72,
                "clusterMaxZoom": 13,
            },
        },
    )

    style = build_maplibre_style(_map(), [layer])

    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "vector"
    assert source["tiles"][0].startswith("/tiles/data.public_stops/")
    assert source["metadata"]["geolens"]["cluster_renderers"] == [
        {
            "layer_id": str(layer.id),
            "source_strategy": "server-tile",
            "status": "too-many-features",
            "feature_count": 50_000,
            "geojson_feature_limit": 5000,
            "standalone_fallback": "point-vector-tile",
        }
    ]
    assert style["layers"][0]["metadata"]["geolens"]["style_config"] == {
        "render_mode": "cluster",
        "builder": {
            "clusterRadius": 72,
            "clusterMaxZoom": 13,
        },
    }


def test_parse_maplibre_style_import_preserves_cluster_intent_metadata():
    dataset_id = uuid.uuid4()
    style = build_maplibre_style(
        _map(),
        [
            _layer(
                dataset_id=dataset_id,
                dataset_geometry_type="POINT",
                paint={"circle-color": "#2255aa", "circle-radius": 6},
                label_config=None,
                style_config={
                    "render_mode": "cluster",
                    "builder": {
                        "clusterRadius": 64,
                        "clusterMaxZoom": 12,
                        "clusterColor": "#fb923c",
                        "clusterTextColor": "#111827",
                        "clusterTextSize": 13,
                    },
                },
            )
        ],
    )

    imported = parse_maplibre_style_import(style)

    assert imported.summary.layers_imported == 1
    assert imported.summary.layers_skipped == 0
    layer = imported.layers[0]
    assert layer.dataset_id == dataset_id
    assert layer.paint == {"circle-color": "#2255aa", "circle-radius": 6}
    # MapLayerInput's `_normalize_paint_boundary`
    # post-validator runs `canonicalize_builder_style_config`, converting
    # builder.* keys to snake_case for storage parity (DB-side canonical form).
    # The wire-format export (build_maplibre_style) still emits camelCase, but
    # the model returned by parse_maplibre_style_import is the persistence shape.
    assert layer.style_config == {
        "render_mode": "cluster",
        "builder": {
            "cluster_radius": 64,
            "cluster_max_zoom": 12,
            "cluster_color": "#fb923c",
            "cluster_text_color": "#111827",
            "cluster_text_size": 13,
        },
    }


def test_build_maplibre_style_rejects_array_shaped_builder_line_gradient_intent():
    """Locked contract: builder.lineGradient must be a non-empty plain dict.

    Arrays must be rejected for parity with the frontend `lineGradientNeededFor` helper, which
    uses `!Array.isArray(intent)`. If a future change emits an array-shaped intent,
    both sides must be aligned in lockstep. This test locks the backend half.
    """
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint={"line-color": "#000000", "line-width": 2},
        style_config={
            "builder": {
                "lineGradient": [{"position": 0.0, "color": "#0000ff"}],
            }
        },
        label_config=None,
        filter=None,
    )
    style = build_maplibre_style(_map(), [layer])
    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "vector"
    assert "lineMetrics" not in source


def test_build_maplibre_style_omits_line_metrics_when_source_has_no_gradient_consumer():
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint={"line-color": "#000000", "line-width": 2},
        label_config=None,
        filter=None,
    )
    style = build_maplibre_style(_map(), [layer])
    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "vector"
    assert "lineMetrics" not in source


def test_build_maplibre_style_drops_line_gradient_paint_on_unsupported_source_type(
    caplog,
):
    """Drop line-gradient paint when the backing source type cannot support lineMetrics.

    Mirrors the _HILLSHADE_PAINT_KEYS silent-filter convention.
    """
    import logging

    gradient = [
        "interpolate",
        ["linear"],
        ["line-progress"],
        0,
        "#0000ff",
        1,
        "#00ff00",
    ]
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type=None,
        dataset_table_name="raster_tiles",
        layer_type="raster_geolens",
        dataset_record_type="raster_dataset",
        paint={"line-gradient": gradient},
        label_config=None,
        filter=None,
        style_config=None,
    )
    with caplog.at_level(logging.WARNING, logger="app.modules.catalog.maps.style_json"):
        style = build_maplibre_style(_map(), [layer])
    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "raster"
    assert "lineMetrics" not in source
    primary = style["layers"][0]
    assert "line-gradient" not in primary["paint"]
    assert any(
        "Dropping line-gradient" in record.getMessage() for record in caplog.records
    )


def test_build_maplibre_style_warns_on_builder_line_gradient_intent_with_unsupported_source(
    caplog,
):
    """builder-intent on incompatible source type must emit a warning.

    The paint-drop warning fires only when paint['line-gradient'] is set. Without this
    test, a layer with `style_config.builder.lineGradient` but no paint key (e.g. a
    raster layer with a misconfigured intent) would silently produce no lineMetrics
    and no operator-visible signal. This test asserts the parallel warning path.
    """
    import logging

    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type=None,
        dataset_table_name="raster_tiles",
        layer_type="raster_geolens",
        dataset_record_type="raster_dataset",
        paint={},  # No paint['line-gradient'] — pure builder-intent path.
        style_config={
            "builder": {
                "lineGradient": {
                    "stops": [{"position": 0.0, "color": "#0000ff"}],
                }
            }
        },
        label_config=None,
        filter=None,
    )
    with caplog.at_level(logging.WARNING, logger="app.modules.catalog.maps.style_json"):
        style = build_maplibre_style(_map(), [layer])
    source = style["sources"][f"geolens-{dataset_id}"]
    assert source["type"] == "raster"
    assert "lineMetrics" not in source
    assert any(
        "Skipping lineMetrics" in record.getMessage() for record in caplog.records
    )


def test_parse_maplibre_style_import_matches_geolens_sources_and_warns_external():
    dataset_id = uuid.uuid4()
    style = {
        "version": 8,
        "name": "Imported",
        "center": [1, 2],
        "zoom": 4,
        "sources": {
            "matched": {
                "type": "vector",
                "tiles": ["/tiles/data.tbl/{z}/{x}/{y}.pbf"],
                "metadata": {"geolens": {"dataset_id": str(dataset_id)}},
            },
            "external": {
                "type": "vector",
                "tiles": ["https://tiles.example.com/{z}/{x}/{y}.pbf"],
            },
        },
        "layers": [
            {
                "id": "supported",
                "type": "symbol",
                "source": "matched",
                "source-layer": "tbl",
                "paint": {"text-color": "#111827", "_private": True},
                "layout": {"icon-image": "geolens:bus", "text-field": ["get", "name"]},
                "metadata": {
                    "geolens": {
                        "layer_id": "layer-1",
                        "display_name": "Supported",
                        "sort_order": 3,
                        "opacity": 0.5,
                        "label_config": {"column": "name", "_private": True},
                        "style_config": {
                            "render_mode": "symbol",
                            "symbol": {"iconImage": "bus", "_private": True},
                            "builder": {"fillDisabled": True},
                            "_private": True,
                            "unknown": "ignored",
                        },
                    }
                },
            },
            {
                "id": "supported-outline",
                "type": "line",
                "source": "matched",
                "metadata": {
                    "geolens": {
                        "companion": "outline",
                        "parent_layer_id": "layer-1",
                    }
                },
            },
            {
                "id": "supported-extrusion",
                "type": "fill-extrusion",
                "source": "matched",
                "metadata": {
                    "geolens": {
                        "companion": "extrusion",
                        "parent_layer_id": "layer-1",
                    }
                },
            },
            {"id": "skipped", "type": "circle", "source": "external"},
        ],
    }

    imported = parse_maplibre_style_import(style)

    assert imported.name == "Imported"
    assert imported.center_lng == 1
    assert imported.center_lat == 2
    assert imported.zoom == 4
    assert imported.summary.sources_matched == 1
    assert imported.summary.sources_unsupported == 1
    assert imported.summary.layers_imported == 1
    assert imported.summary.layers_skipped == 1
    assert [warning.code for warning in imported.summary.warnings] == [
        "unsupported_source",
        "skipped_layer",
    ]
    layer = imported.layers[0]
    assert layer.dataset_id == dataset_id
    assert layer.display_name == "Supported"
    assert layer.sort_order == 3
    assert layer.opacity == 0.5
    assert "_private" not in layer.paint
    assert layer.label_config == {"column": "name"}
    # MapLayerInput canonicalizes builder.* keys to
    # snake_case (e.g. fillDisabled -> fill_disabled). Note `symbol.iconImage`
    # stays camelCase — the canonicalization map only covers builder keys.
    assert layer.style_config == {
        "render_mode": "symbol",
        "symbol": {"iconImage": "bus"},
        "builder": {"fill_disabled": True},
    }


def test_parse_maplibre_style_import_rejects_unsupported_version():
    with pytest.raises(ValueError, match="version 8"):
        parse_maplibre_style_import({"version": 7, "sources": {}, "layers": []})


def test_parse_maplibre_style_import_restores_terrain_from_top_level_block():
    dem_id = uuid.uuid4()
    style = {
        "version": 8,
        "name": "Terrain",
        "sources": {
            f"geolens-{dem_id}": {
                "type": "raster-dem",
                "tiles": [f"/raster-tiles/{dem_id}/tiles/{{z}}/{{x}}/{{y}}.png"],
                "tileSize": 256,
                "encoding": "mapbox",
                "metadata": {"geolens": {"dataset_id": str(dem_id)}},
            }
        },
        "layers": [],
        "terrain": {"source": f"geolens-{dem_id}", "exaggeration": 2.5},
    }
    imported = parse_maplibre_style_import(style)
    assert imported.terrain_config == {
        "enabled": True,
        "source_dataset_id": str(dem_id),
        "exaggeration": 2.5,
    }


def test_parse_maplibre_style_import_restores_terrain_from_metadata_fallback():
    dem_id = uuid.uuid4()
    style = {
        "version": 8,
        "name": "Terrain meta",
        "sources": {},
        "layers": [],
        "metadata": {
            "geolens": {
                "terrain_config": {
                    "enabled": True,
                    "source_dataset_id": str(dem_id),
                    "exaggeration": 1.5,
                }
            }
        },
    }
    imported = parse_maplibre_style_import(style)
    assert imported.terrain_config == {
        "enabled": True,
        "source_dataset_id": str(dem_id),
        "exaggeration": 1.5,
    }


@pytest.mark.parametrize(
    "terrain_config",
    [
        {
            "enabled": True,
            "source_dataset_id": "not-a-uuid",
            "exaggeration": 1.5,
        },
        {
            "enabled": True,
            "source_dataset_id": str(uuid.uuid4()),
            "exaggeration": 3.5,
        },
    ],
    ids=["invalid-source-dataset-id", "exaggeration-above-maximum"],
)
def test_parse_maplibre_style_import_drops_invalid_terrain_metadata(
    terrain_config,
):
    imported = parse_maplibre_style_import(
        {
            "version": 8,
            "name": "Invalid terrain metadata",
            "sources": {},
            "layers": [],
            "metadata": {"geolens": {"terrain_config": terrain_config}},
        }
    )

    assert imported.terrain_config is None


def test_parse_maplibre_style_import_restores_basemap_config_from_metadata():
    style = {
        "version": 8,
        "name": "Basemap config style",
        "sources": {},
        "layers": [],
        "metadata": {
            "geolens": {
                "basemap_config": {
                    "label_mode": "hidden",
                    "road_visibility": "subtle",
                    "boundary_visibility": "full",
                    "building_visibility": True,
                    "land_water_tone": "contrast",
                    "relief_contrast": "soft",
                }
            }
        },
    }

    imported = parse_maplibre_style_import(style)

    # The Pydantic schema fills opacity=1.0 (v1000 default),
    # background_color=None, sublayer_overrides=None,
    # and basemap_position=None / projection=None (jsonb-additive default).
    assert imported.basemap_config == {
        "label_mode": "hidden",
        "road_visibility": "subtle",
        "boundary_visibility": "full",
        "building_visibility": True,
        "land_water_tone": "contrast",
        "relief_contrast": "soft",
        "opacity": 1.0,
        "background_color": None,
        "sublayer_overrides": None,
        "basemap_position": None,
        "projection": None,
    }


def test_parse_maplibre_style_import_restores_outline_and_extrusion_companions():
    dataset_id = uuid.uuid4()
    style = {
        "version": 8,
        "name": "Companions",
        "sources": {
            "src": {
                "type": "vector",
                "tiles": ["/tiles/data.tbl/{z}/{x}/{y}.pbf"],
                "metadata": {"geolens": {"dataset_id": str(dataset_id)}},
            }
        },
        "layers": [
            {
                "id": "primary",
                "type": "fill",
                "source": "src",
                "source-layer": "tbl",
                "paint": {"fill-color": "#94a3b8"},
                "metadata": {"geolens": {"layer_id": "layer-1"}},
            },
            {
                "id": "primary-outline",
                "type": "line",
                "source": "src",
                "source-layer": "tbl",
                "paint": {"line-color": "#112233", "line-width": 4},
                "metadata": {
                    "geolens": {"companion": "outline", "parent_layer_id": "layer-1"}
                },
            },
            {
                "id": "primary-extrusion",
                "type": "fill-extrusion",
                "source": "src",
                "source-layer": "tbl",
                "paint": {
                    "fill-extrusion-height": [
                        "coalesce",
                        ["to-number", ["get", "height_m"], 0],
                        0,
                    ]
                },
                "metadata": {
                    "geolens": {"companion": "extrusion", "parent_layer_id": "layer-1"}
                },
            },
        ],
    }
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 1
    layer = imported.layers[0]
    assert layer.style_config is not None
    # MapLayerInput canonicalizes builder.* keys to
    # snake_case. Companion-restoration helpers in style_json.py still write
    # camelCase into the builder dict, but the model_validator rewrites them
    # at the persistence boundary.
    assert layer.style_config["builder"] == {
        "outline_color": "#112233",
        "outline_width": 4,
        "height_column": "height_m",
    }


def test_parse_maplibre_style_import_restores_line_arrow_companion():
    dataset_id = uuid.uuid4()
    style = {
        "version": 8,
        "name": "Arrow routes",
        "sources": {
            "src": {
                "type": "vector",
                "tiles": ["/tiles/data.routes/{z}/{x}/{y}.pbf"],
                "metadata": {"geolens": {"dataset_id": str(dataset_id)}},
            }
        },
        "layers": [
            {
                "id": "routes",
                "type": "line",
                "source": "src",
                "source-layer": "routes",
                "paint": {"line-color": "#2255aa", "line-width": 3},
                "metadata": {"geolens": {"layer_id": "layer-1"}},
            },
            {
                "id": "routes-arrow",
                "type": "symbol",
                "source": "src",
                "source-layer": "routes",
                "layout": {
                    "symbol-placement": "line",
                    "symbol-spacing": 120,
                    "icon-image": "geolens:arrow-right",
                    "icon-size": 18 / 14,
                },
                "paint": {"icon-color": "#fb923c", "icon-opacity": 0.9},
                "metadata": {
                    "geolens": {"companion": "arrow", "parent_layer_id": "layer-1"}
                },
            },
        ],
    }

    imported = parse_maplibre_style_import(style)

    assert imported.summary.layers_imported == 1
    layer = imported.layers[0]
    assert layer.dataset_id == dataset_id
    # MapLayerInput canonicalizes builder.* keys to
    # snake_case. Arrow size/spacing also come back as floats because
    # `_builder_from_arrow_companion` runs the layout values through
    # `_finite_number`, which casts to float.
    assert layer.style_config == {
        "render_mode": "arrow",
        "builder": {
            "arrow_color": "#fb923c",
            "arrow_size": 18.0,
            "arrow_spacing": 120.0,
        },
    }


def test_build_maplibre_style_round_trip_preserves_graduated_null_color():
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="POLYGON",
        dataset_table_name="parcels",
        filter=None,
        label_config=None,
        paint={"fill-color": "#94a3b8"},
        style_config={"mode": "graduated", "column": "area", "nullColor": "#999999"},
    )

    imported = parse_maplibre_style_import(build_maplibre_style(_map(), [layer]))

    [imported_layer] = imported.layers
    assert imported_layer.style_config["nullColor"] == "#999999"


def test_build_maplibre_style_round_trip_preserves_terrain_and_builder_state():
    dem_id = uuid.uuid4()
    polygon_dataset_id = uuid.uuid4()
    polygon_layer = _layer(
        dataset_id=polygon_dataset_id,
        dataset_geometry_type="POLYGON",
        dataset_table_name="parcels",
        filter=None,
        label_config=None,
        paint={"fill-color": "#94a3b8"},
        style_config={
            "builder": {
                "outlineColor": "#abcdef",
                "outlineWidth": 3,
                "heightColumn": "h",
                "heightScale": 1.4,
                "extrusionMinZoom": 12.25,
                "extrusionOpacity": 0.91,
            }
        },
    )
    dem_layer = _dem_layer(dem_id=dem_id)
    map_obj = _map()
    map_obj.terrain_config = {
        "enabled": True,
        "source_dataset_id": str(dem_id),
        "exaggeration": 2.0,
    }

    style = build_maplibre_style(map_obj, [polygon_layer, dem_layer])
    imported = parse_maplibre_style_import(style)

    assert imported.terrain_config is not None
    assert imported.terrain_config["enabled"] is True
    assert imported.terrain_config["source_dataset_id"] == str(dem_id)
    assert imported.terrain_config["exaggeration"] == 2.0

    assert imported.summary.layers_imported == 2

    imported_polygon = next(
        layer for layer in imported.layers if layer.dataset_id == polygon_dataset_id
    )
    assert imported_polygon.style_config is not None
    builder = imported_polygon.style_config["builder"]
    # MapLayerInput canonicalizes builder.* keys to
    # snake_case at the persistence boundary. The full round-trip
    # (build -> parse -> MapLayerInput) lands here with snake_case keys.
    assert builder["outline_color"] == "#abcdef"
    assert builder["outline_width"] == 3
    assert builder["height_column"] == "h"
    assert builder["height_scale"] == 1.4
    assert builder["extrusion_min_zoom"] == 12.25
    assert builder["extrusion_opacity"] == 0.91

    imported_dem = next(
        layer for layer in imported.layers if layer.dataset_id == dem_id
    )
    assert imported_dem.layer_type == "raster_geolens"
    assert imported_dem.style_config is not None
    assert imported_dem.style_config.get("render_mode") == "hillshade"


def test_parse_maplibre_style_import_restores_line_gradient_paint():
    gradient = [
        "interpolate",
        ["linear"],
        ["line-progress"],
        0,
        "#0000ff",
        1,
        "#00ff00",
    ]
    dataset_id = uuid.uuid4()
    style = {
        "version": 8,
        "name": "Gradient roads",
        "sources": {
            f"geolens-{dataset_id}": {
                "type": "vector",
                "tiles": ["/tiles/data.roads/{z}/{x}/{y}.pbf"],
                "minzoom": 1,
                "maxzoom": 22,
                "lineMetrics": True,
                "metadata": {"geolens": {"dataset_id": str(dataset_id)}},
            }
        },
        "layers": [
            {
                "id": "primary",
                "type": "line",
                "source": f"geolens-{dataset_id}",
                "source-layer": "roads",
                "paint": {
                    "line-color": "#000000",
                    "line-width": 2,
                    "line-gradient": gradient,
                },
                "metadata": {"geolens": {"layer_id": "layer-1"}},
            }
        ],
    }
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 1
    layer = imported.layers[0]
    assert layer.paint["line-gradient"] == gradient
    assert layer.paint["line-color"] == "#000000"
    assert layer.paint["line-width"] == 2


def test_parse_maplibre_style_import_restores_builder_line_gradient_intent():
    dataset_id = uuid.uuid4()
    style = {
        "version": 8,
        "name": "Gradient intent",
        "sources": {
            f"geolens-{dataset_id}": {
                "type": "vector",
                "tiles": ["/tiles/data.roads/{z}/{x}/{y}.pbf"],
                "minzoom": 1,
                "maxzoom": 22,
                "lineMetrics": True,
                "metadata": {"geolens": {"dataset_id": str(dataset_id)}},
            }
        },
        "layers": [
            {
                "id": "primary",
                "type": "line",
                "source": f"geolens-{dataset_id}",
                "source-layer": "roads",
                "paint": {
                    "line-color": "#000000",
                    "line-width": 2,
                },
                "metadata": {
                    "geolens": {
                        "layer_id": "layer-1",
                        "style_config": {
                            "builder": {
                                "lineGradient": {
                                    "stops": [
                                        {"position": 0.0, "color": "#0000ff"},
                                        {"position": 1.0, "color": "#00ff00"},
                                    ]
                                }
                            }
                        },
                    }
                },
            }
        ],
    }
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 1
    layer = imported.layers[0]
    assert layer.style_config is not None
    assert layer.style_config["builder"]["lineGradient"]["stops"] == [
        {"position": 0.0, "color": "#0000ff"},
        {"position": 1.0, "color": "#00ff00"},
    ]


def test_build_maplibre_style_round_trip_preserves_line_gradient_paint_and_source_flag():
    gradient = [
        "interpolate",
        ["linear"],
        ["line-progress"],
        0,
        "#0000ff",
        1,
        "#00ff00",
    ]
    line_dataset_id = uuid.uuid4()
    polygon_dataset_id = uuid.uuid4()
    polygon_layer = _layer(
        dataset_id=polygon_dataset_id,
        dataset_geometry_type="POLYGON",
        dataset_table_name="parcels",
        paint={"fill-color": "#94a3b8"},
        label_config=None,
        filter=None,
        sort_order=0,
    )
    line_layer = _layer(
        id=uuid.uuid4(),
        dataset_id=line_dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint={
            "line-color": "#000000",
            "line-width": 2,
            "line-gradient": gradient,
        },
        label_config=None,
        filter=None,
        sort_order=1,
    )

    # First export: build_maplibre_style emits paint['line-gradient'] AND source.lineMetrics=true.
    style = build_maplibre_style(_map(), [polygon_layer, line_layer])
    line_source_id = f"geolens-{line_dataset_id}"
    assert style["sources"][line_source_id]["lineMetrics"] is True
    line_export = next(
        entry
        for entry in style["layers"]
        if entry["type"] == "line" and entry["source"] == line_source_id
    )
    assert line_export["paint"]["line-gradient"] == gradient

    # Import: parse_maplibre_style_import restores paint['line-gradient'].
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 2
    imported_line = next(
        entry for entry in imported.layers if entry.dataset_id == line_dataset_id
    )
    assert imported_line.paint["line-gradient"] == gradient

    # Re-export: construct a MapLayerResponse from the imported MapLayerInput and re-build the style.
    # This mechanic mirrors the round-trip pattern: imported.layers (MapLayerInput) ->
    # _layer(...) factory -> MapLayerResponse -> build_maplibre_style.
    imported_polygon = next(
        entry for entry in imported.layers if entry.dataset_id == polygon_dataset_id
    )
    re_polygon = _layer(
        dataset_id=imported_polygon.dataset_id,
        dataset_geometry_type="POLYGON",
        dataset_table_name="parcels",
        paint=imported_polygon.paint,
        label_config=None,
        filter=None,
        sort_order=0,
    )
    re_line = _layer(
        dataset_id=imported_line.dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint=imported_line.paint,
        label_config=None,
        filter=None,
        sort_order=1,
    )
    re_style = build_maplibre_style(_map(), [re_polygon, re_line])

    # Semantic identity (Python `==` is element-wise structural equality on lists/dicts):
    # line-gradient and lineMetrics survive a full round-trip. Byte-identity is not asserted
    # — undefined paint values may be normalized away across import — but semantic equality
    # is the agreed bar.
    assert re_style["sources"][f"geolens-{line_dataset_id}"]["lineMetrics"] is True
    re_line_export = next(
        entry
        for entry in re_style["layers"]
        if entry["type"] == "line" and entry["source"] == f"geolens-{line_dataset_id}"
    )
    assert re_line_export["paint"]["line-gradient"] == gradient


def test_build_maplibre_style_round_trip_preserves_builder_line_gradient_intent():
    """Full round-trip for the BUILDER-INTENT detection path.

    The companion test above covers paint-driven gradient. This one covers the second
    detection input — `style_config.builder.lineGradient` — through the full
    export -> import -> re-export cycle. The builder UI is the primary consumer
    of this intent field; if a future allowlist change in `_clean_style_metadata`
    silently strips it, this test catches it. Both lineMetrics and the builder.lineGradient
    payload must survive the full round-trip.
    """
    builder_intent = {
        "stops": [
            {"position": 0.0, "color": "#0000ff"},
            {"position": 1.0, "color": "#00ff00"},
        ]
    }
    line_dataset_id = uuid.uuid4()
    line_layer = _layer(
        id=uuid.uuid4(),
        dataset_id=line_dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint={
            "line-color": "#000000",
            "line-width": 2,
            # Note: NO paint['line-gradient'] — builder-intent only.
        },
        style_config={"builder": {"lineGradient": builder_intent}},
        label_config=None,
        filter=None,
        sort_order=0,
    )

    # First export: builder intent triggers source.lineMetrics=true; paint omits line-gradient.
    style = build_maplibre_style(_map(), [line_layer])
    line_source_id = f"geolens-{line_dataset_id}"
    assert style["sources"][line_source_id]["lineMetrics"] is True
    line_export = next(
        entry
        for entry in style["layers"]
        if entry["type"] == "line" and entry["source"] == line_source_id
    )
    assert "line-gradient" not in line_export["paint"]
    # Builder intent must round-trip via metadata.geolens.style_config.
    assert (
        line_export["metadata"]["geolens"]["style_config"]["builder"]["lineGradient"]
        == builder_intent
    )

    # Import: parse_maplibre_style_import restores style_config.builder.lineGradient.
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 1
    imported_line = next(
        entry for entry in imported.layers if entry.dataset_id == line_dataset_id
    )
    assert imported_line.style_config is not None
    assert imported_line.style_config["builder"]["lineGradient"] == builder_intent

    # Re-export: thread the imported style_config back through the layer factory.
    re_line = _layer(
        dataset_id=imported_line.dataset_id,
        dataset_geometry_type="LINESTRING",
        dataset_table_name="roads",
        paint=imported_line.paint,
        style_config=imported_line.style_config,
        label_config=None,
        filter=None,
        sort_order=0,
    )
    re_style = build_maplibre_style(_map(), [re_line])

    # Semantic identity: lineMetrics + builder intent both survive the full round-trip.
    assert re_style["sources"][line_source_id]["lineMetrics"] is True
    re_line_export = next(
        entry
        for entry in re_style["layers"]
        if entry["type"] == "line" and entry["source"] == line_source_id
    )
    assert "line-gradient" not in re_line_export["paint"]
    assert (
        re_line_export["metadata"]["geolens"]["style_config"]["builder"]["lineGradient"]
        == builder_intent
    )


# ---------------------------------------------------------------------------
# Remediation tests (STYLE_JSON cluster)
# ---------------------------------------------------------------------------


def test_export_uses_data_prefixed_mvt_source_layer_p1_01():
    """Exported vector source-layer must be `data.<table>` to match runtime."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        dataset_table_name="parcels",
        paint={"fill-color": "#94a3b8"},
        label_config={"column": "name"},
        style_config={"builder": {"outlineColor": "#112233", "outlineWidth": 2}},
    )
    style = build_maplibre_style(_map(), [layer])
    # primary + outline + label all carry the data.-prefixed source-layer.
    for entry in style["layers"]:
        if "source-layer" in entry:
            assert entry["source-layer"] == "data.parcels", entry["id"]


def test_export_uses_tenant_prefixed_mvt_source_layer():
    """Hosted style exports use the physical MVT layer name in every companion."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        dataset_table_name="parcels",
        paint={"fill-color": "#94a3b8"},
        label_config={"column": "name"},
        style_config={"builder": {"outlineColor": "#112233", "outlineWidth": 2}},
    )

    style = build_maplibre_style(
        _map(),
        [layer],
        mvt_source_layer_prefix=("data_t_12345678_1234_1234_1234_123456789abc"),
    )

    for entry in style["layers"]:
        if "source-layer" in entry:
            assert entry["source-layer"] == (
                "data_t_12345678_1234_1234_1234_123456789abc.parcels"
            ), entry["id"]


def test_export_tile_url_includes_sorted_cols_for_all_references_p1_02():
    """cols= contains data-driven, label, paint ['get'], and filter columns."""
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type="POINT",
        paint={"circle-color": ["get", "category"], "circle-radius": 6},
        label_config={"column": "name"},
        # legacy bare-field filter — must be normalized then walked for `status`.
        filter=["==", "status", "open"],
    )
    style = build_maplibre_style(_map(), [layer])
    tile_url = style["sources"][f"geolens-{dataset_id}"]["tiles"][0]
    cols = parse_qs(urlsplit(tile_url).query)["cols"][0].split(",")
    assert cols == sorted(["category", "name", "status"])
    # Stable + sorted output.
    assert cols == sorted(cols)


def test_export_cols_includes_the_extrusion_height_column_but_not_an_unused_heatmap_weight_p1_02():
    layer = _layer(
        dataset_geometry_type="POLYGON",
        dataset_table_name="parcels",
        paint={"fill-color": "#94a3b8"},
        label_config=None,
        filter=None,
        style_config={
            "builder": {
                "heightColumn": "height_m",
                "heatmapWeightColumn": "magnitude",
            }
        },
    )
    style = build_maplibre_style(_map(), [layer])
    tile_url = style["sources"][f"geolens-{layer.dataset_id}"]["tiles"][0]
    cols = parse_qs(urlsplit(tile_url).query)["cols"][0].split(",")
    assert cols == ["height_m"]


def test_terrain_export_emits_dedicated_raster_dem_source_for_image_dem_p1_05():
    """Terrain must point at a raster-dem source even when DEM renders as image."""
    dem_id = uuid.uuid4()
    map_obj = _map()
    map_obj.terrain_config = {
        "enabled": True,
        "source_dataset_id": str(dem_id),
        "exaggeration": 2.0,
    }
    # DEM rendered as a plain raster image (NOT hillshade) → visible source is `raster`.
    image_dem = _dem_layer(
        dem_id=dem_id,
        style_config={"render_mode": "image"},
        paint={},
    )
    style = build_maplibre_style(map_obj, [image_dem])
    mesh_source_id = f"geolens-terrain-{dem_id}"
    assert style["terrain"]["source"] == mesh_source_id
    assert style["terrain"]["exaggeration"] == 2.0
    assert style["sources"][mesh_source_id]["type"] == "raster-dem"
    assert style["sources"][mesh_source_id]["encoding"] == "mapbox"
    # The visible DEM source stays a plain raster (suppressed terrain-mode visuals).
    assert style["sources"][f"geolens-{dem_id}"]["type"] == "raster"


def test_terrain_export_reuses_visible_raster_dem_when_hillshade_p1_05():
    """Regression: hillshade DEM keeps pointing terrain at its raster-dem source."""
    dem_id = uuid.uuid4()
    map_obj = _map()
    map_obj.terrain_config = {
        "enabled": True,
        "source_dataset_id": str(dem_id),
        "exaggeration": 2.5,
    }
    style = build_maplibre_style(map_obj, [_dem_layer(dem_id=dem_id)])
    assert style["terrain"] == {"source": f"geolens-{dem_id}", "exaggeration": 2.5}
    assert f"geolens-terrain-{dem_id}" not in style["sources"]


def test_export_emits_color_relief_companion_for_hypso_dem_p1_06():
    """A hypsometric-tinted DEM exports a valid color-relief companion layer."""
    dem_id = uuid.uuid4()
    layer = _dem_layer(
        dem_id=dem_id,
        style_config={
            "render_mode": "hillshade",
            "builder": {"hypso_enabled": True, "hypso_ramp": "Inferno"},
        },
    )
    style = build_maplibre_style(_map(), [layer])
    types = [entry["type"] for entry in style["layers"]]
    assert "color-relief" in types
    # Color-relief renders BELOW the hillshade (drawn first in the array).
    assert types.index("color-relief") < types.index("hillshade")
    relief = next(e for e in style["layers"] if e["type"] == "color-relief")
    color_expr = relief["paint"]["color-relief-color"]
    assert color_expr[0] == "interpolate"
    assert color_expr[1] == ["linear"]
    assert color_expr[2] == ["elevation"]
    assert "color-relief-opacity" in relief["paint"]
    assert relief["metadata"]["geolens"]["companion"] == "color-relief"
    assert relief["metadata"]["geolens"]["ramp"] == "Inferno"
    # Builder-internal _hypso-* keys never leak into emitted paint anywhere.
    for entry in style["layers"]:
        assert not any(str(k).startswith("_hypso") for k in entry.get("paint", {}))


_FIXTURES = Path(__file__).parent / "fixtures"
# The style editor's colors per ramp name; the frontend's parity test reads it too.
_EDITOR_RAMPS = json.loads((_FIXTURES / "ramp_parity.json").read_text())


def _exported_tint(ramp: str, reversed_: bool = False) -> list:
    layer = _dem_layer(
        dem_id=uuid.uuid4(),
        style_config={
            "render_mode": "hillshade",
            "builder": {
                "hypso_enabled": True,
                "hypso_ramp": ramp,
                "hypso_reversed": reversed_,
            },
        },
    )
    style = build_maplibre_style(_map(), [layer])
    relief = next(e for e in style["layers"] if e["type"] == "color-relief")
    return relief["paint"]["color-relief-color"]


# Ramps the builder doesn't offer, which it draws as YlOrRd and the export draws.
_EXPORT_ONLY_RAMPS = {"Magma", "Cividis", "Turbo"}
_BUILDER_RAMPS = {
    name for name, by_count in _EDITOR_RAMPS.items() if "7" in by_count
} - _EXPORT_ONLY_RAMPS


def test_color_relief_table_adds_only_the_export_only_ramps():
    assert set(_COLOR_RELIEF_RAMPS) == (
        _BUILDER_RAMPS - {"nonexistent"} | _EXPORT_ONLY_RAMPS
    )
    for ramp in _EXPORT_ONLY_RAMPS:
        assert _exported_tint(ramp)[10::2] != _EDITOR_RAMPS["YlOrRd"]["7"]


@pytest.mark.parametrize("ramp", sorted(_BUILDER_RAMPS))
def test_color_relief_tint_uses_the_style_editor_colors(ramp):
    expected = _EDITOR_RAMPS[ramp]["7"]
    for spelled in (ramp, ramp.lower(), ramp.upper()):
        # The colors over land follow the header and the transparent floor.
        assert _exported_tint(spelled)[10::2] == expected


def test_color_relief_tint_is_the_style_editors_expression():
    """The frontend's color-relief test reads the same file."""
    tint = json.loads((_FIXTURES / "tint_parity.json").read_text())
    assert _exported_tint(tint["ramp"]) == tint["forward"]
    assert _exported_tint(tint["ramp"], reversed_=True) == tint["reversed"]


def test_color_relief_round_trips_through_build_parse_p1_06():
    dem_id = uuid.uuid4()
    layer = _dem_layer(
        dem_id=dem_id,
        style_config={
            "render_mode": "hillshade",
            "builder": {"hypso_enabled": True, "hypso_ramp": "Plasma"},
        },
    )
    style = build_maplibre_style(_map(), [layer])
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 1
    builder = imported.layers[0].style_config["builder"]
    assert builder.get("hypso_enabled") is True
    assert builder.get("hypso_ramp") == "Plasma"

    # Re-export must emit the color-relief companion again (full round-trip).
    re_layer = _dem_layer(
        dem_id=dem_id,
        style_config=imported.layers[0].style_config,
    )
    re_style = build_maplibre_style(_map(), [re_layer])
    assert any(e["type"] == "color-relief" for e in re_style["layers"])


def test_export_basemap_config_drops_unknown_key_forward_skew_style_04():
    """A stored basemap_config with an unknown key degrades, never 500s."""
    map_obj = _map()
    # Forward-compat write then rollback: a key the running backend doesn't know.
    map_obj.basemap_config = {
        "label_mode": "subtle",
        "future_unknown_field": {"nested": 1},
    }
    style = build_maplibre_style(map_obj, [_layer()])
    basemap_config = style["metadata"]["geolens"]["basemap_config"]
    assert basemap_config is not None
    assert "future_unknown_field" not in basemap_config
    assert basemap_config["label_mode"] == "subtle"


def test_export_basemap_config_degrades_to_none_on_invalid_value_style_04():
    """A structurally-invalid stored basemap_config degrades to None."""
    map_obj = _map()
    # background_color must be #RRGGBB; an invalid value would raise under strict
    # validation. On the export path it must degrade rather than 500 the document.
    map_obj.basemap_config = {"background_color": "not-a-hex-color"}
    style = build_maplibre_style(map_obj, [_layer()])
    assert style["metadata"]["geolens"]["basemap_config"] is None


def test_emitted_style_strips_unknown_paint_properties_spec_01():
    """Misspelled / wrong-surface paint properties are stripped on emit."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={
            "fill-color": "#94a3b8",
            "fill-colour": "#000000",  # misspelled — not a real property
            "circle-radius": 9,  # wrong surface for a fill layer
        },
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = next(e for e in style["layers"] if e["type"] == "fill")
    assert "fill-color" in fill["paint"]
    assert "fill-colour" not in fill["paint"]
    assert "circle-radius" not in fill["paint"]


def test_emitted_style_strips_wrong_typed_paint_values_spec_01():
    """A string where ``*-opacity`` expects a number, or a non-string
    ``*-color``, is dropped on emit; valid scalars and expressions survive."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        # opacity 1 keeps the #1626 fold out of this test: at 1 the primary
        # paint is emitted untouched, so the type check alone decides.
        opacity=1,
        paint={
            "fill-color": 123,  # number where a color string is required
            "fill-opacity": "0.5",  # string where a number is required (NaN risk)
            "fill-outline-color": "#1d4ed8",  # valid — kept
        },
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = next(e for e in style["layers"] if e["type"] == "fill")
    assert "fill-color" not in fill["paint"]
    assert "fill-opacity" not in fill["paint"]
    assert fill["paint"]["fill-outline-color"] == "#1d4ed8"


def test_emitted_style_keeps_expression_opacity_spec_01():
    """Guard: a zoom expression for opacity is a list and is preserved."""
    expr = ["interpolate", ["linear"], ["zoom"], 0, 0.2, 10, 0.9]
    layer = _layer(
        dataset_geometry_type="POLYGON",
        opacity=1,  # at 1 the #1626 fold leaves the expression as stored
        paint={"fill-color": "#94a3b8", "fill-opacity": expr},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = next(e for e in style["layers"] if e["type"] == "fill")
    assert fill["paint"]["fill-opacity"] == expr


def test_emitted_style_keeps_all_valid_companion_properties_spec_01():
    """Guard: validation must not strip any property the builder emits."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#94a3b8"},
        label_config={"column": "name"},
        style_config={
            "builder": {
                "outlineColor": "#112233",
                "outlineWidth": 2,
                "heightColumn": "height_m",
            }
        },
    )
    style = build_maplibre_style(_map(), [layer])
    extrusion = next(e for e in style["layers"] if e["type"] == "fill-extrusion")
    assert "fill-extrusion-height" in extrusion["paint"]
    assert "fill-extrusion-vertical-gradient" in extrusion["paint"]
    label = next(e for e in style["layers"] if e["id"].endswith("-label"))
    assert label["layout"]["text-field"] == ["get", "name"]
    assert "text-color" in label["paint"]


def test_style_config_round_trippable_keys_survive_build_parse_spec_03():
    """Legend/ramp/render-mode UI state survives the export/import path."""
    style_config = {
        "mode": "graduated",
        "column": "pop",
        "legendLabel": "Population",
        "reversed": True,
        "sizeRange": [2, 10],
        "sizeLabel": "Size",
        "colorLabel": "Color",
        "heatmapPaint": {"heatmap-radius": 20},
        "savedCirclePaint": {"circle-radius": 5},
    }
    layer = _layer(
        dataset_geometry_type="POINT",
        label_config=None,
        filter=None,
        style_config=style_config,
    )
    style = build_maplibre_style(_map(), [layer])
    emitted = style["layers"][0]["metadata"]["geolens"]["style_config"]
    for key in (
        "legendLabel",
        "reversed",
        "sizeRange",
        "sizeLabel",
        "colorLabel",
        "heatmapPaint",
        "savedCirclePaint",
    ):
        assert emitted[key] == style_config[key], key

    imported = parse_maplibre_style_import(style)
    imported_config = imported.layers[0].style_config
    for key in (
        "legendLabel",
        "reversed",
        "sizeRange",
        "sizeLabel",
        "colorLabel",
        "heatmapPaint",
        "savedCirclePaint",
    ):
        assert imported_config[key] == style_config[key], key


def test_export_emits_projection_at_style_root_spec_07():
    """basemap_config.projection is emitted at the GL style root."""
    map_obj = _map()
    map_obj.basemap_config = {"projection": "globe"}
    style = build_maplibre_style(map_obj, [_layer()])
    assert style["projection"] == {"type": "globe"}


def test_root_light_and_transition_preserved_on_import_spec_07():
    """GL root light/transition are preserved across import."""
    style = {
        "version": 8,
        "name": "Lit",
        "sources": {},
        "layers": [],
        "light": {"anchor": "viewport", "intensity": 0.4},
        "transition": {"duration": 300, "delay": 0},
    }
    imported = parse_maplibre_style_import(style)
    assert imported.light == {"anchor": "viewport", "intensity": 0.4}
    assert imported.transition == {"duration": 300, "delay": 0}


@pytest.mark.parametrize(
    "style_config",
    [
        None,
        {"render_mode": "arrow", "builder": {"arrowColor": "#fb923c", "arrowSize": 18}},
        {
            "builder": {
                "outlineColor": "#112233",
                "outlineWidth": 4,
                "heightColumn": "height_m",
                "heightScale": 1.5,
            }
        },
        {
            "render_mode": "cluster",
            "builder": {"clusterRadius": 64, "clusterMaxZoom": 12},
        },
    ],
)
def test_build_parse_build_idempotence_per_render_mode_style_02(style_config):
    """Build -> parse -> build is idempotent per render mode/companion set."""
    geometry = "POLYGON"
    if style_config and style_config.get("render_mode") == "arrow":
        geometry = "LINESTRING"
    elif style_config and style_config.get("render_mode") == "cluster":
        geometry = "POINT"
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type=geometry,
        dataset_table_name="features",
        paint={"fill-color": "#94a3b8"}
        if geometry == "POLYGON"
        else (
            {"line-color": "#2255aa", "line-width": 3}
            if geometry == "LINESTRING"
            else {"circle-color": "#2255aa", "circle-radius": 6}
        ),
        label_config=None,
        filter=None,
        style_config=style_config,
        dataset_feature_count=120,
    )
    style = build_maplibre_style(_map(), [layer])
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 1

    imported_layer = imported.layers[0]
    re_layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type=geometry,
        dataset_table_name="features",
        paint=imported_layer.paint,
        label_config=imported_layer.label_config,
        filter=imported_layer.filter,
        style_config=imported_layer.style_config,
        dataset_feature_count=120,
    )
    re_style = build_maplibre_style(_map(), [re_layer])

    def _layer_types(doc):
        return [entry["type"] for entry in doc["layers"]]

    assert _layer_types(style) == _layer_types(re_style)


def test_default_palette_constants_exported_for_service_shared_style_07():
    """The default palette/magic constants are named, importable values."""
    assert style_json.DEFAULT_FILL_COLOR == "#3b82f6"
    assert style_json.DEFAULT_STROKE_COLOR == "#1d4ed8"
    assert style_json.DEFAULT_OUTLINE_WIDTH == 1
    assert style_json.DEFAULT_ARROW_BASE_SIZE == 14
    assert style_json.DEFAULT_ARROW_SPACING == 80
    assert style_json.DEFAULT_EXTRUSION_MIN_ZOOM == 14
    assert style_json.EXTRUSION_OPACITY_CAP == 0.85


def test_builder_alias_table_is_single_source_inverse_style_01():
    """style_json reuses the schemas inverse (incl. folder_group_* keys)."""
    from app.modules.catalog.maps.schemas import BUILDER_SNAKE_TO_CAMEL_KEYS

    assert style_json._BUILDER_KEY_ALIASES is BUILDER_SNAKE_TO_CAMEL_KEYS
    # The previously-drifting folder_group_* keys are now present on export.
    assert style_json._BUILDER_KEY_ALIASES["folder_group_id"] == "folderGroupId"


# ---------------------------------------------------------------------------
# Symbol icon-image expression hardening
# ---------------------------------------------------------------------------


def test_symbol_icon_expression_zero_pairs_falls_back_flat_st01():
    """When every category icon is empty, emit the flat fallback id —
    a zero-pair ["match", input, fallback] (length 3) makes addLayer throw."""
    expr = style_json._symbol_icon_expression(
        {
            "iconImage": "marker",
            "categoryColumn": "kind",
            "categories": [
                {"value": "a", "icon": None},
                {"value": "b"},  # no icon key
            ],
        }
    )
    assert expr == "geolens:marker"


def test_symbol_icon_expression_to_string_input_and_labels_st04():
    """Match input is to-string-wrapped and labels are stringified so
    numeric MVT values match the editor's stringified sample values."""
    expr = style_json._symbol_icon_expression(
        {
            "iconImage": "marker",
            "categoryColumn": "mag",
            "categories": [
                {"value": 4.0, "icon": "star"},
                {"value": "5", "icon": "circle"},
                {"value": None, "icon": "square"},  # null value skipped
            ],
        }
    )
    assert expr[0] == "match"
    assert expr[1] == ["to-string", ["get", "mag"]]
    # 4.0 stringifies like JS String(4) — no trailing ".0".
    assert expr[2] == "4"
    assert expr[4] == "5"
    # The null-valued pair was skipped: match has exactly 2 pairs + fallback.
    assert len(expr) == 7


def test_vector_source_maxzoom_mirrors_live_builder_394():
    """Plain vector sources export maxzoom 14 (overzoom beyond, like
    the live builder); server-cluster sources keep 22 so clusters can expand."""
    plain = _layer(style_config=None)
    source = style_json._source_for_layer(plain)
    assert source["maxzoom"] == 14

    cluster = _layer(
        style_config={"render_mode": "cluster"},
        dataset_feature_count=10,
    )
    cluster_source = style_json._source_for_layer(cluster)
    assert cluster_source["maxzoom"] == 22


# The builder stores the per-layer zoom range as
# builder-private `_minzoom`/`_maxzoom` layout keys; export previously
# stripped them (underscore-key cleaning) without re-emitting spec-level
# minzoom/maxzoom, so a zoom-limited layer rendered at ALL zooms in the
# exported style.json.
def test_export_emits_layer_zoom_range_from_builder_layout_keys():
    layer = _layer(layout={"_minzoom": 8, "_maxzoom": 12})
    exported = style_json._style_layer_for_map_layer(layer, "src-1")
    primary = next(entry for entry in exported if entry["id"].startswith("layer-"))
    # Companions (here the -label layer) inherit the
    # range too — the live builder zoom-ranges every companion id.
    assert len(exported) > 1
    for entry in exported:
        assert entry["minzoom"] == 8
        assert entry["maxzoom"] == 12
    # The builder-private keys themselves must not leak into the layout.
    assert "_minzoom" not in primary["layout"]
    assert "_maxzoom" not in primary["layout"]


def test_export_zoom_range_merges_with_extrusion_companion_minzoom():
    """The 3D extrusion companion has its own minzoom (default 14); a parent
    _minzoom above it must win, one below it must not loosen it."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#2563eb", "_height_column": "height"},
        layout={"_minzoom": 16},
        label_config=None,
    )
    exported = style_json._style_layer_for_map_layer(layer, "src-1")
    extrusion = next(e for e in exported if e["id"].endswith("-extrusion"))
    assert extrusion["minzoom"] == 16

    layer_low = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#2563eb", "_height_column": "height"},
        layout={"_minzoom": 8},
        label_config=None,
    )
    exported_low = style_json._style_layer_for_map_layer(layer_low, "src-1")
    extrusion_low = next(e for e in exported_low if e["id"].endswith("-extrusion"))
    assert extrusion_low["minzoom"] == 14


def test_export_omits_default_zoom_range():
    layer = _layer(layout={"_minzoom": 0, "_maxzoom": 22})
    exported = style_json._style_layer_for_map_layer(layer, "src-1")
    primary = next(entry for entry in exported if entry["id"].startswith("layer-"))
    assert "minzoom" not in primary
    assert "maxzoom" not in primary


# Symbol export parity — master opacity drives
# icon-opacity, and the label overlap toggle governs the icon.
def test_symbol_export_emits_icon_opacity_from_master_opacity():
    layer = _layer(
        style_config={"render_mode": "symbol"},
        opacity=0.4,
        label_config=None,
        paint={},
    )
    exported = style_json._style_layer_for_map_layer(layer, "src-1")
    primary = next(e for e in exported if e["type"] == "symbol")
    assert primary["paint"]["icon-opacity"] == 0.4


def test_symbol_export_icon_allow_overlap_follows_label_toggle():
    off = _layer(
        style_config={"render_mode": "symbol"},
        label_config={"column": "name", "allowOverlap": False},
        paint={},
    )
    exported_off = style_json._style_layer_for_map_layer(off, "src-1")
    primary_off = next(e for e in exported_off if e["type"] == "symbol")
    assert primary_off["layout"]["icon-allow-overlap"] is False

    default = _layer(
        style_config={"render_mode": "symbol"},
        label_config={"column": "name"},
        paint={},
    )
    exported_default = style_json._style_layer_for_map_layer(default, "src-1")
    primary_default = next(e for e in exported_default if e["type"] == "symbol")
    assert primary_default["layout"]["icon-allow-overlap"] is True


# ---------------------------------------------------------------------------
# builtin fill patterns are not in the served sprite
# ---------------------------------------------------------------------------


def _polygon_layer_with_pattern(pattern, **paint_extras):
    return _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-pattern": pattern, **paint_extras},
        label_config=None,
        style_config=None,
    )


def _fill_paint(style):
    return next(e for e in style["layers"] if e["type"] == "fill")["paint"]


def test_builtin_fill_pattern_is_exported_as_a_solid_fill():
    """The sprite is indexed from `map_icons` alone, so `geolens-fill-*` is not
    in it — an external MapLibre client got a missing-image warning and rendered
    no fill at all. In-app surfaces only work because the client-side adapter
    registry generates the images in the browser.
    """
    style = build_maplibre_style(
        _map(), [_polygon_layer_with_pattern("geolens-fill-hatch")]
    )

    paint = _fill_paint(style)
    assert "fill-pattern" not in paint
    assert paint["fill-color"] == style_json.DEFAULT_FILL_COLOR


def test_stripping_a_builtin_pattern_keeps_an_authored_fill_color():
    """The fallback colour is a default, not an override."""
    style = build_maplibre_style(
        _map(),
        [_polygon_layer_with_pattern("geolens-fill-dots", **{"fill-color": "#94a3b8"})],
    )

    paint = _fill_paint(style)
    assert "fill-pattern" not in paint
    assert paint["fill-color"] == "#94a3b8"


@pytest.mark.parametrize(
    "pattern",
    [
        "some-uploaded-icon",
        # `create_icon_asset` derives a sprite slug from the
        # uploaded filename, so `geolens-fill-logo.png` becomes a real map_icons
        # entry whose slug carries the builtin prefix. Reserving the prefix
        # would strip a working pattern from every exported style.
        "geolens-fill-logo-a1b2c3d4",
    ],
)
def test_a_non_builtin_fill_pattern_is_left_alone(pattern):
    """Only the five builtin ids are known to be absent from the sprite. Any
    other value may name a real `map_icons` entry, and dropping it would break a
    style that works.
    """
    style = build_maplibre_style(_map(), [_polygon_layer_with_pattern(pattern)])

    assert _fill_paint(style)["fill-pattern"] == pattern


@pytest.mark.parametrize(
    "pattern",
    [
        ["case", ["==", ["get", "kind"], "a"], "geolens-fill-grid", "up-b"],
        ["match", ["get", "kind"], "x", "geolens-fill-hatch", "up-b"],
        ["coalesce", ["image", "geolens-fill-grid"], ["image", "up-a"]],
        ["let", "p", "geolens-fill-grid", ["var", "p"]],
        ["image", "geolens-fill-grid"],
        {"type": "categorical", "stops": [["x", "geolens-fill-grid"]], "default": "up"},
        # Malformed shapes the open-dict `paint` API accepts today, since
        # `_validate_style_dict` bounds only serialized size (#1069).
        {"stops": 1},
        {"stops": "geolens-fill-grid"},
    ],
)
def test_a_composite_fill_pattern_is_left_exactly_as_authored(pattern):
    """Composites are deliberately untouched, not an unfinished case.

    MapLibre SKIPS a missing pattern and fires `styleimagemissing`, documented
    as the hook for supplying the image at runtime, so an export naming a
    builtin degrades and stays repairable by the consumer. Stripping a working
    expression removes authored content no downstream hook can recover — and
    `["coalesce", ["image", builtin], ["image", other]]` is MapLibre's own
    documented way to author a fallback, so it is working input.

    One failure is recoverable by design and the other is permanent, which is
    why the narrow rule is the safe one. The builder only ever writes a plain
    string, so this costs nothing against the bug #917 reports; every value here
    arrives through style import or the open-dict API. A correct reader is an
    expression evaluator, tracked separately.

    Iterating a malformed `stops` also cannot raise from the shared style
    endpoint now that nothing descends into it (#1069).
    """
    style = build_maplibre_style(_map(), [_polygon_layer_with_pattern(pattern)])

    assert _fill_paint(style)["fill-pattern"] == pattern


# The read-side bound. Writes are shape-checked now (see
# `_validate_maplibre_style_dict` in maps/schemas.py), but rows written before
# that check are still in the database, and validating new writes does nothing
# about them. Both tests below install a serializer that DOES descend into a
# `fill-pattern` composite — which is what #1054's intermediate revision did,
# and what the next serializer to walk a paint value will do — and assert the
# blast radius is the one bad layer rather than the whole shared document.


def _descend_into_stops(value):
    """A reader that walks a legacy function value. `{"stops": 1}` raises here."""
    if isinstance(value, dict) and "stops" in value:
        return any(
            output in style_json._BUILTIN_FILL_PATTERN_IDS
            for _, output in value["stops"]
        )
    return isinstance(value, str) and value in style_json._BUILTIN_FILL_PATTERN_IDS


def test_a_layer_that_cannot_be_serialized_is_dropped_not_500(monkeypatch):
    """A malformed row costs its own layer, not the document."""
    real_clean_paint = style_json._clean_paint

    def clean_paint_reading_patterns(paint):
        _descend_into_stops((paint or {}).get("fill-pattern"))
        return real_clean_paint(paint)

    monkeypatch.setattr(style_json, "_clean_paint", clean_paint_reading_patterns)
    bad = _polygon_layer_with_pattern({"stops": 1})
    good = _layer(label_config=None)

    style = build_maplibre_style(_map(), [bad, good])

    assert [entry["id"] for entry in style["layers"]] == [f"layer-{good.id}"]
    # The source is registered only once its layer serializes, so the dropped
    # layer leaves no orphan source (and no signed tile URL) behind.
    assert f"geolens-{bad.dataset_id}" not in style["sources"]
    assert f"geolens-{good.dataset_id}" in style["sources"]


def test_a_layer_that_cannot_be_validated_is_dropped_not_500(monkeypatch):
    """The same bound at the later stage, where #1054's near-miss actually was.

    `_validate_emitted_style` reads stored paint too, so guarding only the
    serializer would have left this path able to 500 the endpoint. Only the
    failing entry is dropped here: the polygon's outline companion carries its
    own generated paint and still renders, so it is deliberately left in place.
    """
    monkeypatch.setattr(
        style_json, "_references_builtin_fill_pattern", _descend_into_stops
    )
    bad = _polygon_layer_with_pattern({"stops": "geolens-fill-grid"})
    good = _layer(label_config=None)

    style = build_maplibre_style(_map(), [bad, good])

    emitted = {entry["id"] for entry in style["layers"]}
    assert f"layer-{bad.id}" not in emitted
    assert f"layer-{good.id}" in emitted


# An exported style is a published artifact rendered outside
# this instance, so a dataset whose terms require credit has to carry it into
# every source type the exporter emits.
_SWISSTOPO_CREDIT = "© swisstopo — swissALTI3D"


def test_exported_vector_source_carries_dataset_attribution():
    style = build_maplibre_style(
        _map(), [_layer(dataset_attribution=_SWISSTOPO_CREDIT)]
    )
    sources = list(style["sources"].values())
    dataset_sources = [s for s in sources if s.get("type") == "vector"]
    assert dataset_sources, "no vector source in exported style"
    assert all(s["attribution"] == _SWISSTOPO_CREDIT for s in dataset_sources)


def test_exported_raster_source_carries_dataset_attribution():
    layer = _layer(
        layer_type="raster_geolens",
        dataset_record_type="raster_dataset",
        is_dem=False,
        filter=None,
        label_config=None,
        paint={"raster-opacity": 1},
        dataset_attribution=_SWISSTOPO_CREDIT,
    )
    style = build_maplibre_style(_map(), [layer])
    raster_sources = [s for s in style["sources"].values() if s.get("type") == "raster"]
    assert raster_sources, "no raster source in exported style"
    assert all(s["attribution"] == _SWISSTOPO_CREDIT for s in raster_sources)


def test_exported_raster_dem_source_carries_dataset_attribution():
    style = build_maplibre_style(
        _map(), [_dem_layer(dataset_attribution=_SWISSTOPO_CREDIT)]
    )
    dem_sources = [
        s for s in style["sources"].values() if s.get("type") == "raster-dem"
    ]
    assert dem_sources, "no raster-dem source in exported style"
    assert all(s["attribution"] == _SWISSTOPO_CREDIT for s in dem_sources)


@pytest.mark.parametrize("credit", [None, "", "   "])
def test_exported_source_omits_attribution_when_no_credit_is_required(credit):
    """The common case must leave the exported source byte-identical to before."""
    style = build_maplibre_style(_map(), [_layer(dataset_attribution=credit)])
    for source in style["sources"].values():
        assert "attribution" not in source


def test_exported_source_attribution_is_html_escaped():
    """The style spec's `attribution` is an HTML string the
    consuming application assigns to innerHTML, so this export hands a third
    party a render context we do not control. The write guard keeps `<`/`>` out
    of the column; this keeps a value that predates it, or arrives by a direct
    database write, inert rather than live markup."""
    layer = _layer(dataset_attribution="Rand & McNally")
    style = build_maplibre_style(_map(), [layer])
    source = next(iter(style["sources"].values()))
    assert source["attribution"] == "Rand &amp; McNally"


def test_exported_source_attribution_neutralizes_stored_markup():
    layer = _layer(dataset_attribution="<img src=1 onerror=alert(1)>")
    style = build_maplibre_style(_map(), [layer])
    source = next(iter(style["sources"].values()))
    assert "<" not in source["attribution"]
    assert ">" not in source["attribution"]


# ---------------------------------------------------------------------------
# The primary fill/line layer applies layer.opacity on export.
# It does so by folding, never by emitting the v6 -layer-opacity
# keys, which abort the whole style load on maplibre-gl < 6.
# ---------------------------------------------------------------------------
def _primary(style, layer_type):
    return next(
        e
        for e in style["layers"]
        if e["type"] == layer_type and "companion" not in e["metadata"]["geolens"]
    )


def test_export_folds_master_opacity_into_numeric_fill_opacity_1626():
    layer = _layer(
        dataset_geometry_type="POLYGON",
        opacity=0.5,
        paint={"fill-color": "#94a3b8", "fill-opacity": 0.3},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = _primary(style, "fill")
    assert fill["paint"]["fill-opacity"] == pytest.approx(0.15)
    assert "fill-layer-opacity" not in fill["paint"]
    # The un-folded per-feature value rides along for the import side.
    assert fill["metadata"]["geolens"]["feature_opacity"] == 0.3
    assert fill["metadata"]["geolens"]["opacity"] == 0.5
    # The outline companion already carried the master before #1626.
    outline = next(e for e in style["layers"] if e["id"].endswith("-outline"))
    assert outline["paint"]["line-opacity"] == 0.5


def test_export_folds_master_opacity_into_expression_fill_opacity_1626():
    expr = ["interpolate", ["linear"], ["zoom"], 0, 0.2, 10, 0.9]
    layer = _layer(
        dataset_geometry_type="POLYGON",
        opacity=0.5,
        paint={"fill-color": "#94a3b8", "fill-opacity": expr},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = _primary(style, "fill")
    assert fill["paint"]["fill-opacity"] == ["*", expr, 0.5]
    assert fill["metadata"]["geolens"]["feature_opacity"] == expr


def test_export_folds_the_builder_default_when_paint_has_no_fill_opacity_1626():
    """Absent per-feature opacity means the BUILDER default
    (fill 0.3, mirrored from getFeatureOpacity in layer-adapters/shared.ts),
    not the spec default of 1 — the live builder draws such a polygon at
    0.3 * master, and the export has to match it."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        opacity=0.5,
        paint={"fill-color": "#94a3b8"},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = _primary(style, "fill")
    assert fill["paint"]["fill-opacity"] == pytest.approx(0.15)
    assert fill["metadata"]["geolens"]["feature_opacity"] is None


def test_export_folds_the_builder_default_when_paint_has_no_line_opacity_1626():
    """The line default is 1, so the master stands alone for lines."""
    layer = _layer(
        dataset_geometry_type="LINESTRING",
        opacity=0.5,
        paint={"line-color": "#2255aa", "line-width": 3},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    line = _primary(style, "line")
    assert line["paint"]["line-opacity"] == pytest.approx(0.5)
    assert line["metadata"]["geolens"]["feature_opacity"] is None


def test_export_treats_wrong_typed_fill_opacity_as_absent_when_folding_1626():
    """A string opacity would be stripped by the spec sanitiser anyway; the master must
    survive that rather than vanish with it."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        opacity=0.5,
        paint={"fill-color": "#94a3b8", "fill-opacity": "0.3"},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = _primary(style, "fill")
    # wrong-typed counts as absent, so the builder default
    # (0.3) is the per-feature starting point, same as the test above.
    assert fill["paint"]["fill-opacity"] == pytest.approx(0.15)
    assert fill["metadata"]["geolens"]["feature_opacity"] is None


def test_export_folds_master_opacity_into_line_opacity_1626():
    layer = _layer(
        dataset_geometry_type="LINESTRING",
        opacity=0.25,
        paint={"line-color": "#2255aa", "line-width": 3, "line-opacity": 0.8},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    line = _primary(style, "line")
    assert line["paint"]["line-opacity"] == pytest.approx(0.2)
    assert "line-layer-opacity" not in line["paint"]
    assert line["metadata"]["geolens"]["feature_opacity"] == 0.8


def test_export_leaves_primary_paint_untouched_at_master_opacity_one_1626():
    """The v6 default of 1 takes the pre-existing path: bit-identical output."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        opacity=1,
        paint={"fill-color": "#94a3b8", "fill-opacity": 0.3},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = _primary(style, "fill")
    assert fill["paint"] == {"fill-color": "#94a3b8", "fill-opacity": 0.3}
    assert "feature_opacity" not in fill["metadata"]["geolens"]


def test_export_does_not_fold_circle_opacity_1626():
    """Circle has no v6 -layer-opacity, and the live adapter still multiplies;
    the export keeps the stored paint as-is for it (pre-existing behaviour)."""
    layer = _layer(
        dataset_geometry_type="POINT",
        opacity=0.5,
        paint={"circle-color": "#2255aa", "circle-radius": 6, "circle-opacity": 0.8},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    circle = _primary(style, "circle")
    assert circle["paint"]["circle-opacity"] == 0.8
    assert "feature_opacity" not in circle["metadata"]["geolens"]


def test_export_strips_a_stored_v6_layer_opacity_key_1625():
    """A stored `fill-layer-opacity` (API-authored, or pasted from a v6 style)
    must not leak into the document: maplibre-gl < 6 refuses to load it."""
    layer = _layer(
        dataset_geometry_type="POLYGON",
        opacity=1,
        paint={"fill-color": "#94a3b8", "fill-layer-opacity": 0.5},
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    fill = _primary(style, "fill")
    assert "fill-layer-opacity" not in fill["paint"]


@pytest.mark.parametrize(
    ("geometry", "paint"),
    [
        ("POLYGON", {"fill-color": "#94a3b8", "fill-opacity": 0.3}),
        (
            "POLYGON",
            {
                "fill-color": "#94a3b8",
                "fill-opacity": ["interpolate", ["linear"], ["zoom"], 0, 0.2, 10, 0.9],
            },
        ),
        ("POLYGON", {"fill-color": "#94a3b8"}),
        ("LINESTRING", {"line-color": "#2255aa", "line-width": 3, "line-opacity": 0.8}),
    ],
)
def test_import_undoes_the_export_fold_so_a_round_trip_keeps_both_tiers_1626(
    geometry, paint
):
    """build -> parse must give back the stored per-feature paint AND the master
    opacity, not the product of the two (which the builder would then apply the
    master to again)."""
    dataset_id = uuid.uuid4()
    layer = _layer(
        dataset_id=dataset_id,
        dataset_geometry_type=geometry,
        opacity=0.5,
        paint=paint,
        label_config=None,
        filter=None,
        style_config=None,
    )
    style = build_maplibre_style(_map(), [layer])
    imported = parse_maplibre_style_import(style)
    assert imported.summary.layers_imported == 1
    restored = imported.layers[0]
    assert restored.opacity == 0.5
    assert restored.paint == paint


def test_import_maps_a_v6_layer_opacity_key_onto_the_master_opacity_1625():
    """A style authored for maplibre-gl v6 carries the master on
    `fill-layer-opacity`; it becomes `layer.opacity` and leaves paint."""
    dataset_id = uuid.uuid4()
    style = build_maplibre_style(
        _map(),
        [
            _layer(
                dataset_id=dataset_id,
                dataset_geometry_type="POLYGON",
                opacity=1,
                paint={"fill-color": "#94a3b8", "fill-opacity": 0.3},
                label_config=None,
                filter=None,
                style_config=None,
            )
        ],
    )
    primary = _primary(style, "fill")
    primary["paint"]["fill-layer-opacity"] = 0.4
    imported = parse_maplibre_style_import(style)
    restored = imported.layers[0]
    assert restored.opacity == pytest.approx(0.4)
    assert restored.paint == {"fill-color": "#94a3b8", "fill-opacity": 0.3}
    assert not imported.summary.warnings


def test_import_composes_v6_layer_opacity_with_the_metadata_master_1625():
    dataset_id = uuid.uuid4()
    style = build_maplibre_style(
        _map(),
        [
            _layer(
                dataset_id=dataset_id,
                dataset_geometry_type="LINESTRING",
                opacity=0.5,
                paint={"line-color": "#2255aa", "line-opacity": 0.8},
                label_config=None,
                filter=None,
                style_config=None,
            )
        ],
    )
    primary = _primary(style, "line")
    primary["paint"]["line-layer-opacity"] = 0.5
    restored = parse_maplibre_style_import(style).layers[0]
    assert restored.opacity == pytest.approx(0.25)
    assert restored.paint == {"line-color": "#2255aa", "line-opacity": 0.8}


def test_import_drops_an_expression_layer_opacity_with_a_warning_1625():
    """`layer.opacity` is a scalar column; a zoom-driven layer opacity has no home."""
    dataset_id = uuid.uuid4()
    style = build_maplibre_style(
        _map(),
        [
            _layer(
                dataset_id=dataset_id,
                dataset_geometry_type="POLYGON",
                opacity=1,
                paint={"fill-color": "#94a3b8"},
                label_config=None,
                filter=None,
                style_config=None,
            )
        ],
    )
    primary = _primary(style, "fill")
    primary["paint"]["fill-layer-opacity"] = [
        "interpolate",
        ["linear"],
        ["zoom"],
        0,
        0.2,
        10,
        1,
    ]
    imported = parse_maplibre_style_import(style)
    restored = imported.layers[0]
    assert restored.opacity == 1
    assert "fill-layer-opacity" not in restored.paint
    assert [w.code for w in imported.summary.warnings] == ["unsupported_layer_opacity"]
    assert imported.summary.warnings[0].layer_id == primary["id"]


@pytest.mark.parametrize("master", [0.0, 0.25, 1.0])
@pytest.mark.parametrize("geometry", ["POLYGON", "LINESTRING", "POINT"])
def test_import_restores_a_zero_master_opacity_1778(geometry, master):
    """`float(x or 1)` read a stored 0.0 as absent and returned 1.0.

    A layer the user made fully transparent came back fully opaque, and for
    fill and line `_restore_master_opacity` popped the folded `*-opacity` out
    of paint in the same pass, so the exported document's own record of the 0
    was discarded too. Codebase audit 2026-08-30 (8dc529f17), tracked in #1778.
    """
    paint = {
        "POLYGON": {"fill-color": "#94a3b8", "fill-opacity": 0.3},
        "LINESTRING": {"line-color": "#2255aa", "line-width": 3, "line-opacity": 0.8},
        "POINT": {"circle-color": "#2255aa", "circle-radius": 6},
    }[geometry]
    layer = _layer(
        dataset_geometry_type=geometry,
        opacity=master,
        paint=paint,
        label_config=None,
        filter=None,
        style_config=None,
    )

    style = build_maplibre_style(_map(), [layer])
    imported = parse_maplibre_style_import(style)

    restored = imported.layers[0]
    assert restored.opacity == master
    assert restored.paint == paint
    assert imported.summary.warnings == []


def test_a_non_numeric_stored_master_opacity_falls_back_to_one_1778():
    """The fallback the truthiness read used to provide, kept explicit."""
    style = build_maplibre_style(
        _map(),
        [
            _layer(
                dataset_geometry_type="POLYGON",
                opacity=1,
                paint={"fill-color": "#94a3b8"},
                label_config=None,
                filter=None,
                style_config=None,
            )
        ],
    )
    _primary(style, "fill")["metadata"]["geolens"]["opacity"] = "not a number"

    imported = parse_maplibre_style_import(style)

    assert imported.layers[0].opacity == 1.0


# ---------------------------------------------------------------------------
# Zoom range and popup config survive a GeoLens round trip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"_minzoom": 8, "_maxzoom": 12}, {"_minzoom": 8, "_maxzoom": 12}),
        ({"_minzoom": 8}, {"_minzoom": 8}),
        ({"_maxzoom": 12}, {"_maxzoom": 12}),
        # 0 and 22 are the range's own defaults; export omits them as no-ops,
        # so import must not write them back as explicit keys.
        ({"_minzoom": 0, "_maxzoom": 22}, {}),
        ({}, {}),
    ],
)
def test_import_restores_the_per_layer_zoom_range_1778(stored, expected):
    """Export promotes the builder-private range to spec minzoom/maxzoom;
    import never read it back, so a zoom-limited map drew at
    all zooms after an export/import cycle, with no warning."""
    layer = _layer(layout=dict(stored), label_config=None, style_config=None)

    style = build_maplibre_style(_map(), [layer])
    imported = parse_maplibre_style_import(style)

    assert imported.layers[0].layout == expected
    assert imported.summary.warnings == []


def test_the_restored_zoom_range_keeps_integers_1778():
    layer = _layer(layout={"_minzoom": 8, "_maxzoom": 12})

    style = build_maplibre_style(_map(), [layer])
    restored = parse_maplibre_style_import(style).layers[0]

    assert isinstance(restored.layout["_minzoom"], int)
    assert isinstance(restored.layout["_maxzoom"], int)


def test_a_non_numeric_spec_zoom_is_ignored_1778():
    style = build_maplibre_style(_map(), [_layer(layout={})])
    primary = _primary(style, "circle")
    primary["minzoom"] = "eight"
    primary["maxzoom"] = None

    restored = parse_maplibre_style_import(style).layers[0]

    assert restored.layout == {}


def test_popup_config_round_trips_1778():
    """`_layer_metadata` never emitted popup_config, so a map's popup settings
    disappeared on any export/import cycle."""
    popup = {"enabled": True, "expression": "{name}", "visible_fields": ["a", "b"]}
    layer = _layer(popup_config=popup)

    style = build_maplibre_style(_map(), [layer])
    imported = parse_maplibre_style_import(style)

    assert _primary(style, "circle")["metadata"]["geolens"]["popup_config"] == popup
    assert imported.layers[0].popup_config.model_dump(mode="json") == popup


def test_a_layer_without_popup_config_imports_none_1778():
    style = build_maplibre_style(_map(), [_layer()])

    assert parse_maplibre_style_import(style).layers[0].popup_config is None


def test_a_malformed_popup_config_is_dropped_not_raised_1778():
    """A hand-edited document must not 400 the whole import over one layer."""
    style = build_maplibre_style(_map(), [_layer()])
    _primary(style, "circle")["metadata"]["geolens"]["popup_config"] = {
        "enabled": "yes please"
    }

    imported = parse_maplibre_style_import(style)

    assert imported.layers[0].popup_config is None
    assert imported.summary.layers_imported == 1


# ---------------------------------------------------------------------------
# A restored minimum must leave a visible band
# ---------------------------------------------------------------------------

# The builder's substituted range, spelled out rather than imported so this
# module still collects against a build that names neither constant.
BUILDER_MAX_ZOOM = 22


def test_the_spelled_out_builder_max_zoom_matches_the_module_1778():
    from app.modules.catalog.maps import style_import

    assert style_import.BUILDER_MAX_ZOOM == BUILDER_MAX_ZOOM
    assert style_import.BUILDER_MIN_ZOOM == 0


def _imported_with_spec_zoom(minzoom=None, maxzoom=None):
    style = build_maplibre_style(_map(), [_layer(layout={})])
    primary = _primary(style, "circle")
    if minzoom is not None:
        primary["minzoom"] = minzoom
    if maxzoom is not None:
        primary["maxzoom"] = maxzoom
    return parse_maplibre_style_import(style)


def test_a_minzoom_above_the_builder_maximum_is_clamped_with_a_warning_1778():
    """MapLibre hides a layer at zoom >= maxzoom, and the builder substitutes 22
    for an absent maximum, so minzoom 23 imported as a layer that never drew."""
    imported = _imported_with_spec_zoom(minzoom=23)

    layout = imported.layers[0].layout
    assert layout["_minzoom"] == BUILDER_MAX_ZOOM - 1
    assert "_maxzoom" not in layout
    assert [w.code for w in imported.summary.warnings] == ["clamped_zoom_range"]
    assert "23" in imported.summary.warnings[0].message


def test_a_minzoom_equal_to_the_builder_maximum_is_clamped_too_1778():
    """[22, 22) is empty, not narrow: maxzoom is exclusive."""
    imported = _imported_with_spec_zoom(minzoom=BUILDER_MAX_ZOOM)

    assert imported.layers[0].layout["_minzoom"] == BUILDER_MAX_ZOOM - 1
    assert [w.code for w in imported.summary.warnings] == ["clamped_zoom_range"]


def test_an_explicitly_inverted_pair_is_clamped_the_same_way_1778():
    imported = _imported_with_spec_zoom(minzoom=8, maxzoom=5)

    layout = imported.layers[0].layout
    assert layout == {"_minzoom": 4, "_maxzoom": 5}
    assert [w.code for w in imported.summary.warnings] == ["clamped_zoom_range"]


def test_a_minimum_that_cannot_be_lowered_is_dropped_1778():
    """With a maximum of 1 the only visible band starts at 0, which is unset."""
    imported = _imported_with_spec_zoom(minzoom=4, maxzoom=1)

    layout = imported.layers[0].layout
    assert "_minzoom" not in layout
    assert layout["_maxzoom"] == 1
    assert [w.code for w in imported.summary.warnings] == ["clamped_zoom_range"]


def test_a_valid_range_is_restored_untouched_and_warns_nothing_1778():
    imported = _imported_with_spec_zoom(minzoom=8, maxzoom=12)

    assert imported.layers[0].layout == {"_minzoom": 8, "_maxzoom": 12}
    assert imported.summary.warnings == []


def test_a_minzoom_just_below_the_builder_maximum_is_kept_1778():
    imported = _imported_with_spec_zoom(minzoom=BUILDER_MAX_ZOOM - 1)

    assert imported.layers[0].layout == {"_minzoom": BUILDER_MAX_ZOOM - 1}
    assert imported.summary.warnings == []


def test_the_layer_at_sort_order_zero_is_emitted_last_so_it_draws_on_top():
    top = _layer(sort_order=0, display_name="Top", label_config=None)
    bottom = _layer(sort_order=1, display_name="Bottom", label_config=None)

    style = build_maplibre_style(_map(), [top, bottom])

    assert [
        layer["metadata"]["geolens"]["sort_order"] for layer in style["layers"]
    ] == [1, 0]


def test_a_plain_style_imports_its_last_layer_on_top():
    dataset_id = uuid.uuid4()
    source = {
        "type": "vector",
        "tiles": [f"/tiles/{dataset_id}/{{z}}/{{x}}/{{y}}.pbf"],
        "metadata": {"geolens": {"dataset_id": str(dataset_id)}},
    }
    style = {
        "version": 8,
        "sources": {"s": source},
        "layers": [
            {"id": name, "type": "circle", "source": "s", "source-layer": "data"}
            for name in ("bottom", "top")
        ],
    }

    imported = parse_maplibre_style_import(style)

    assert {x.display_name: x.sort_order for x in imported.layers} == {
        "top": 0,
        "bottom": 1,
    }


def test_an_exported_style_imports_in_the_same_draw_order():
    layers = [
        _layer(sort_order=n, display_name=name, label_config=None)
        for n, name in enumerate(("Top", "Middle", "Bottom"))
    ]

    imported = parse_maplibre_style_import(build_maplibre_style(_map(), layers))

    assert {x.display_name: x.sort_order for x in imported.layers} == {
        "Top": 0,
        "Middle": 1,
        "Bottom": 2,
    }


def _source_cols(style, dataset_id):
    [url] = style["sources"][f"geolens-{dataset_id}"]["tiles"]
    return parse_qs(urlsplit(url).query).get("cols", [""])[0].split(",")


def test_a_shared_source_requests_the_columns_of_every_layer_that_draws_it():
    dataset_id = uuid.uuid4()
    upper = _layer(
        dataset_id=dataset_id,
        sort_order=0,
        filter=None,
        label_config={"column": "name"},
        paint={"circle-color": ["get", "category"]},
    )
    lower = _layer(dataset_id=dataset_id, sort_order=1, filter=None, label_config=None)

    style = build_maplibre_style(_map(), [upper, lower])

    assert _source_cols(style, dataset_id) == ["category", "name"]


def test_labels_are_emitted_above_every_layers_geometry():
    def polygon(sort_order, label_config):
        return _layer(
            sort_order=sort_order,
            dataset_geometry_type="POLYGON",
            paint={"fill-color": "#336699", "fill-opacity": 1},
            label_config=label_config,
        )

    upper = polygon(0, None)
    lower = polygon(1, {"column": "name"})

    style = build_maplibre_style(_map(), [upper, lower])

    meta = [layer["metadata"]["geolens"] for layer in style["layers"]]
    label = next(i for i, m in enumerate(meta) if m.get("companion") == "label")
    upper_fill = next(
        i
        for i, m in enumerate(meta)
        if m.get("layer_id") == str(upper.id) and "companion" not in m
    )
    assert label > upper_fill
    imported = {x.sort_order: x for x in parse_maplibre_style_import(style).layers}
    assert imported[1].label_config["column"] == "name"
    assert imported[0].label_config is None


@pytest.mark.parametrize(
    "terrain_order", [0, 1], ids=["terrain-above", "terrain-below"]
)
def test_a_mesh_only_terrain_layer_leaves_the_hillshade_its_raster_dem_source(
    terrain_order,
):
    dem_id = uuid.uuid4()
    hillshade = _dem_layer(dem_id, sort_order=1 - terrain_order)
    terrain = _dem_layer(
        dem_id, sort_order=terrain_order, style_config={"render_mode": "terrain"}
    )

    style = build_maplibre_style(_map(), [hillshade, terrain])

    [shaded] = [x for x in style["layers"] if x["type"] == "hillshade"]
    assert style["sources"][shaded["source"]]["type"] == "raster-dem"


def _exported_cols(layer) -> list[str]:
    [src] = style_json.build_maplibre_style(_map(), [layer])["sources"].values()
    cols = parse_qs(urlsplit(src["tiles"][0]).query).get("cols", [""])[0]
    return cols.split(",") if cols else []


def _walked(node):
    layer = _layer(paint={"circle-radius": node}, label_config=None, filter=None)
    return set(_exported_cols(layer))


def test_walker_treats_match_labels_as_values_and_outputs_as_expressions():
    node = ["match", ["get", "kind"], ["get", "has"], ["get", "out"], "#000"]
    assert _walked(node) == {"kind", "out"}


def test_walker_skips_literal_operands():
    assert _walked(["literal", ["get", "x"]]) == set()


def test_walker_reads_through_a_list_whose_head_is_a_list():
    assert _walked([["get", "x"], ["has", "y"]]) == set()


def test_the_export_asks_for_a_get_key_whatever_object_it_reads():
    for obj in (
        ["at", 0, ["literal", [{"radius": 5}]]],
        ["get", "obj"],
        ["var", "unbound"],
        ["coalesce", ["properties"], {}],
        ["properties"],
    ):
        wanted = {"radius", "obj"} if obj == ["get", "obj"] else {"radius"}
        assert _walked(["get", "radius", obj]) == wanted


def test_walker_keeps_legacy_filter_columns_through_the_normalizer():
    layer = _layer(
        paint={}, label_config=None, filter=["all", ["==", "status", "open"]]
    )
    assert _exported_cols(layer) == ["status"]


def test_layer_with_a_dict_in_literal_paint_still_exports_its_columns():
    layer = _layer(
        paint={
            "circle-radius": [
                "get",
                "radius",
                ["at", 0, ["literal", [{"radius": 5}]]],
            ],
            "circle-color": ["get", "tint"],
        },
        label_config=None,
        filter=None,
    )
    assert _exported_cols(layer) == ["radius", "tint"]


_FORMS = {
    "get-feature-object": ["get", "c", ["properties"]],
    "get-literal-name": ["get", ["literal", "c"]],
    "has-literal-name": ["has", ["literal", "c"]],
    "format-options": ["format", "x", {"text-color": ["get", "c"]}],
    "collator-options": ["collator", {"locale": ["get", "c"]}],
    "number-format-options": ["number-format", 1, {"currency": ["get", "c"]}],
    "semiliteral": ["semiliteral", [["get", "c"]]],
    "semiliteral-after-literal": ["semiliteral", [["literal", 1], ["get", "c"]]],
    "semiliteral-after-global-state": [
        "semiliteral",
        [["global-state", "x"], ["get", "c"]],
    ],
    "legacy-function": {"property": "c", "stops": [[0, 1]]},
}


@pytest.mark.parametrize("form", _FORMS.values(), ids=_FORMS.keys())
def test_the_export_asks_for_every_column_the_dry_run_names(form):
    from app.modules.catalog.maps.manifest_columns import named_columns
    from app.modules.catalog.maps.schemas import MapLayerInput

    layer = _layer(paint={"circle-radius": form}, label_config=None, filter=None)
    checked = MapLayerInput(
        dataset_id=layer.dataset_id,
        paint=layer.paint,
        layout={},
        display_name="Stops",
    )

    assert named_columns(checked) == {"c"}
    assert _exported_cols(layer) == ["c"]


_POLYGON = {"dataset_geometry_type": "POLYGON", "paint": {"fill-color": "#fff"}}
_SYMBOL = {"style_config": {"render_mode": "symbol"}}


def _live(**overrides):
    return {"label_config": None, "filter": None, "paint": {}, **overrides}


_LIVE_SETTINGS = {
    "label-column": _live(label_config={"column": "c"}),
    "filter": _live(filter=["has", ["literal", "c"]]),
    "legacy-filter": _live(filter=["==", "c", 1]),
    "paint-expression": _live(paint={"circle-radius": ["get", "c"]}),
    "outline-color": _live(
        **{**_POLYGON, "style_config": {"builder": {"outlineColor": ["get", "c"]}}}
    ),
    "outline-width": _live(
        **{**_POLYGON, "style_config": {"builder": {"outline_width": ["get", "c"]}}}
    ),
    "height-column": _live(
        **{**_POLYGON, "style_config": {"builder": {"heightColumn": "c"}}}
    ),
    "legacy-height-column": _live(
        **{**_POLYGON, "paint": {"fill-color": "#fff", "_height_column": "c"}}
    ),
    "symbol-size": _live(
        style_config={"render_mode": "symbol", "symbol": {"iconSize": ["get", "c"]}}
    ),
    "symbol-icon-token": _live(
        style_config={"render_mode": "symbol", "symbol": {"iconImage": "{c}"}}
    ),
}

_STASHED_SETTINGS = {
    "saved-fill-opacity": {
        "style_config": {"builder": {"fill_opacity_saved": ["get", "c"]}}
    },
    "saved-outline-width": {
        "style_config": {"builder": {"outline_width_saved": ["get", "c"]}}
    },
    "saved-circle-paint": {
        "style_config": {"savedCirclePaint": {"circle-color": ["get", "c"]}}
    },
    "heatmap-paint": {
        "style_config": {"heatmapPaint": {"heatmap-weight": ["get", "c"]}}
    },
    "style-config-column": {"style_config": {"column": "c"}},
    "heatmap-weight-column": {
        "style_config": {"builder": {"heatmapWeightColumn": "c"}}
    },
    "legacy-heatmap-weight-column": {"paint": {"_heatmap-weight-column": "c"}},
}


@pytest.mark.parametrize("overrides", _LIVE_SETTINGS.values(), ids=_LIVE_SETTINGS)
def test_the_export_asks_for_a_column_a_live_setting_reads(overrides):
    assert _exported_cols(_layer(**overrides)) == ["c"]


@pytest.mark.parametrize("overrides", _STASHED_SETTINGS.values(), ids=_STASHED_SETTINGS)
def test_the_export_leaves_out_a_column_only_a_stash_or_a_setting_not_in_use_reads(
    overrides,
):
    layer = _layer(**_live(**overrides))

    assert _exported_cols(layer) == []


_ALIASED = [
    "let",
    "p",
    ["properties"],
    ["get", "radius", ["var", "p"]],
]


def test_the_export_asks_for_a_column_read_through_a_let_bound_properties_object():
    layer = _layer(paint={"circle-radius": _ALIASED}, label_config=None, filter=None)

    assert _exported_cols(layer) == ["radius"]
    [src] = style_json.build_maplibre_style(_map(), [layer])["sources"].values()
    assert "radius" in parse_qs(urlsplit(src["tiles"][0]).query)["cols"][0].split(",")


@pytest.mark.parametrize(
    "builder",
    [
        {"height_column": "old_height", "heightColumn": "height"},
        {"heightColumn": "height", "height_column": "old_height"},
    ],
    ids=["snake-first", "camel-first"],
)
def test_the_export_asks_for_the_height_column_the_renderer_reads(builder):
    layer = _layer(
        dataset_geometry_type="POLYGON",
        paint={"fill-color": "#fff"},
        label_config=None,
        filter=None,
        style_config={"builder": {**builder, "extrusionMinZoom": 1}},
    )

    assert _exported_cols(layer) == ["height"]


def _nested(depth: int, inner: list) -> list:
    node = inner
    for _ in range(depth):
        node = ["to-number", node]
    return node


def test_a_deeply_nested_value_keeps_every_other_column_of_its_layer():
    layer = _layer(
        paint={
            "circle-radius": _nested(3000, ["get", "size"]),
            "circle-color": ["get", "tint"],
        },
        label_config={"column": "name"},
        filter=["==", ["get", "status"], "open"],
    )

    assert _exported_cols(layer) == [
        "name",
        "size",
        "status",
        "tint",
    ]


def test_a_deep_value_in_one_layer_leaves_the_style_exporting_with_its_columns():
    deep = _layer(
        paint={"circle-radius": _nested(500, ["get", "size"])},
        label_config=None,
        filter=None,
    )
    other = _layer(
        paint={"circle-color": ["get", "kind"]}, label_config=None, filter=None
    )

    style = style_json.build_maplibre_style(_map(), [deep, other])

    cols = [
        parse_qs(urlsplit(src["tiles"][0]).query)["cols"][0]
        for src in style["sources"].values()
    ]
    assert sorted(cols) == ["kind", "size"]


def _renamed_paint(value) -> object:
    from app.modules.catalog.maps.manifest_columns import rename_layer_columns
    from app.modules.catalog.maps.schemas import MapLayerInput

    layer = MapLayerInput(
        dataset_id=uuid.uuid4(), paint={"circle-radius": value}, display_name="Stops"
    )
    renamed = rename_layer_columns(layer, lambda name: f"stored_{name}")
    return renamed.paint["circle-radius"]


def test_a_publish_leaves_a_get_on_a_var_alone():
    literal = [
        "let",
        "p",
        ["literal", {"PARK_NAME": 7}],
        ["get", "PARK_NAME", ["var", "p"]],
    ]

    assert _renamed_paint(literal) == literal
    assert _renamed_paint(_ALIASED) == _ALIASED


def test_the_export_still_asks_for_a_get_on_a_let_bound_literal_object():
    value = [
        "let",
        "p",
        ["literal", {"PARK_NAME": 7}],
        ["get", "PARK_NAME", ["var", "p"]],
    ]
    layer = _layer(paint={"circle-radius": value}, label_config=None, filter=None)

    assert _exported_cols(layer) == ["PARK_NAME"]


def test_a_deeply_nested_filter_still_exports_its_column():
    node: list = ["has", "radius"]
    for _ in range(600):
        node = ["all", node]
    layer = _layer(paint={}, label_config=None, filter=node)

    style = style_json.build_maplibre_style(_map(), [layer])

    [src] = style["sources"].values()
    assert parse_qs(urlsplit(src["tiles"][0]).query)["cols"] == ["radius"]


_MALFORMED_NAMES = {
    "let-name": ["let", [], ["properties"], ["get", "radius", ["var", "p"]]],
    "var-name": ["let", "p", ["properties"], ["get", "radius", ["var", {}]]],
}


@pytest.mark.parametrize("value", _MALFORMED_NAMES.values(), ids=_MALFORMED_NAMES)
def test_a_malformed_let_or_var_name_leaves_the_layer_exporting(value):
    layer = _layer(
        paint={"circle-color": ["get", "kind"], "circle-opacity": value},
        label_config=None,
        filter=None,
    )

    assert _exported_cols(layer) == ["kind", "radius"]
    assert style_json.build_maplibre_style(_map(), [layer])["layers"]


def test_the_export_asks_for_a_get_on_a_semiliteral_holding_the_feature():
    value = ["get", "radius", ["at", 0, ["semiliteral", [["properties"]]]]]
    layer = _layer(paint={"circle-radius": value}, label_config=None, filter=None)

    [src] = style_json.build_maplibre_style(_map(), [layer])["sources"].values()
    assert parse_qs(urlsplit(src["tiles"][0]).query)["cols"] == ["radius"]


def test_deeply_nested_object_assertions_leave_the_style_exporting():
    node: list = ["properties"]
    for _ in range(990):
        node = ["object", node]
    layer = _layer(
        paint={
            "circle-radius": ["get", "radius", node],
            "circle-opacity": ["get", "x", node],
        },
        label_config=None,
        filter=None,
    )

    [src] = style_json.build_maplibre_style(_map(), [layer])["sources"].values()
    assert parse_qs(urlsplit(src["tiles"][0]).query)["cols"] == ["radius,x"]


def test_the_export_does_work_linear_in_the_size_of_the_styling():
    import sys

    def chain(column: str) -> list:
        node: list = ["properties"]
        for _ in range(900):
            node = ["get", column, node]
        return node

    paint = {
        "circle-radius": chain("a"),
        "circle-color": chain("b"),
        "circle-opacity": chain("c"),
        "circle-stroke-width": chain("d"),
    }
    layers = [_layer(paint=paint, label_config=None, filter=None) for _ in range(20)]
    nodes = 20 * 4 * 901
    from app.modules.catalog.maps import manifest_columns

    files = {style_json.__file__, manifest_columns.__file__}
    # Lines run in the two modules; the walk costs about 30 a node.
    budget = 60 * nodes
    lines = 0

    def line(frame, event, arg):
        nonlocal lines
        if event == "line":
            lines += 1
            assert lines <= budget, "the export's work isn't linear in its input"
        return line

    def call(frame, event, arg):
        return line if frame.f_code.co_filename in files else None

    previous = sys.gettrace()
    sys.settrace(call)
    try:
        style = style_json.build_maplibre_style(_map(), layers)
    finally:
        sys.settrace(previous)

    assert len(style["sources"]) == 20
    for source in style["sources"].values():
        assert parse_qs(urlsplit(source["tiles"][0]).query)["cols"] == ["a,b,c,d"]
    assert all(set(x["paint"]) >= set(paint) for x in style["layers"])


def _saved_paint_layer(dataset_id, tag, **overrides):
    return _layer(
        dataset_id=dataset_id,
        paint={},
        label_config=None,
        filter=None,
        style_config={
            "savedCirclePaint": {
                f"circle-color-{i}": ["get", f"saved_column_{tag}_{i}_" + "x" * 30]
                for i in range(8)
            },
            "heatmapPaint": {"heatmap-weight": ["get", "weight_" + tag]},
            "builder": {
                "fill_opacity_saved": ["get", f"saved_opacity_{tag}_" + "x" * 30],
                "outline_width_saved": ["get", f"saved_width_{tag}_" + "x" * 30],
            },
        },
        **overrides,
    )


def test_the_export_leaves_inactive_saved_paint_out_of_cols_but_the_dry_run_checks_it():
    from app.modules.catalog.maps.manifest_columns import named_columns
    from app.modules.catalog.maps.schemas import MapLayerInput

    layer = _saved_paint_layer(uuid.uuid4(), "a")

    assert _exported_cols(layer) == []
    checked = MapLayerInput(
        dataset_id=layer.dataset_id,
        style_config=layer.style_config,
        display_name="Stops",
    )
    assert "weight_a" in named_columns(checked)


def test_layers_sharing_a_source_keep_the_tile_url_under_the_request_line_limit():
    dataset_id = uuid.uuid4()
    layers = [_saved_paint_layer(dataset_id, str(n)) for n in range(20)]

    style = style_json.build_maplibre_style(_map(), layers)

    urls = [tile for src in style["sources"].values() for tile in src["tiles"]]
    assert urls
    assert max(len(url) for url in urls) < 8192


def test_a_layout_the_export_strips_adds_no_column_to_the_shared_tile_url():
    dataset_id = uuid.uuid4()
    layers = [
        _layer(
            dataset_id=dataset_id,
            sort_order=n,
            paint={"circle-color": ["get", "kind"]},
            layout={
                "text-field": "".join(
                    "{token_%d_%d_%s}" % (n, i, "x" * 30) for i in range(8)
                )
            },
            label_config=None,
            filter=None,
        )
        for n in range(20)
    ]

    style = build_maplibre_style(_map(), layers)

    [tile_url] = style["sources"][f"geolens-{dataset_id}"]["tiles"]
    assert len(tile_url) < 8192
    assert parse_qs(urlsplit(tile_url).query)["cols"] == ["kind"]
    assert all("text-field" not in (x.get("layout") or {}) for x in style["layers"])


def test_cols_keep_only_the_columns_of_the_dataset():
    layer = _layer(
        dataset_column_info=[{"name": "kind"}, {"name": "real"}],
        paint={
            "circle-color": ["get", "kind"],
            "circle-radius": ["get", "x" * 300, ["literal", {"x" * 300: 1}]],
            "circle-opacity": ["get", "real"],
        },
        label_config=None,
        filter=None,
    )

    assert _exported_cols(layer) == ["kind", "real"]


def test_a_recorded_empty_column_list_asks_for_no_columns():
    paint = {"circle-color": ["get", "kind"], "circle-opacity": ["get", "real"]}
    recorded_empty = _layer(
        dataset_column_info=[], paint=paint, label_config=None, filter=None
    )
    unknown = _layer(
        dataset_column_info=None, paint=paint, label_config=None, filter=None
    )

    assert _exported_cols(recorded_empty) == []
    assert _exported_cols(unknown) == ["kind", "real"]
