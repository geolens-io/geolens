"""The loss kinds and style fixtures publishing clients share are sound.

``fixtures/publish_loss_kinds.json`` names the losses clients write to a map's
``loss_report``; ``fixtures/publish_style_fixtures.json`` holds the styling a
client should send for each case. The CLI ships copies of both.
"""

from __future__ import annotations

import copy
import json
import operator
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from app.modules.catalog.maps import manifest_messages, publish_vocabulary
from app.modules.catalog.maps.manifest_apply import _check_layer, _Dataset
from app.modules.catalog.maps.manifest_columns import named_columns
from app.modules.catalog.maps.schemas import canonicalize_builder_style_config
from app.modules.catalog.maps.style_sanitizers import (
    clean_label_metadata,
    clean_style_metadata,
)
from app.processing.ingest import manifest_dataset_fields
from app.processing.ingest.manifest_schemas import ManifestApplyRequest

FIXTURES = Path(__file__).parent / "fixtures"
LOSS_KINDS = json.loads((FIXTURES / "publish_loss_kinds.json").read_text())
STYLES = json.loads((FIXTURES / "publish_style_fixtures.json").read_text())
CASES = STYLES["cases"]
SCHEMA = json.loads((FIXTURES / "publish_manifest_v2.schema.json").read_text())
EXAMPLES = json.loads((FIXTURES / "publish_contract_v2.json").read_text())["valid"]

GEOLIBRE_RELEASED = {
    "unsupported_layer",
    "external_layer",
    "local_raster",
    "no_features",
    "mixed_geometry",
    "symbol_style",
    "label_style",
    "rule_style",
    "computed_fields",
    "nested_group",
    "raster_style",
    "basemap",
    "excluded_field",
    "server_dataset",
    "upload_failed",
    "publish_failed",
}
RUSTGIS_RELEASED = {
    "unsupported_layer",
    "external_layer",
    "local_raster",
    "no_features",
    "symbol_style",
    "label_style",
    "rule_style",
    "nested_group",
    "raster_style",
    "basemap",
    "server_dataset",
    "scale_range_clamped",
}
CLIENTS = {"geolibre", "rustgis", "qgis-geolens-plugin", "geolens-arcgis-import"}
SNAKE_CASE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
PAINT_PREFIX = {"point": "circle-", "line": "line-", "polygon": "fill-"}


def _server_codes() -> set[str]:
    return {
        value
        for module in (manifest_messages, manifest_dataset_fields)
        for value in vars(module).values()
        if isinstance(value, str) and re.fullmatch(r"A\d{3}", value)
    }


def test_loss_kinds_are_well_formed():
    kinds = LOSS_KINDS["kinds"]
    names = [kind["name"] for kind in kinds]
    assert len(names) == len(set(names))
    for kind in kinds:
        assert set(kind) == {
            "name",
            "scope",
            "meaning",
            "still_publishes",
            "related_code",
            "used_by",
        }
        assert SNAKE_CASE.match(kind["name"]), kind["name"]
        assert kind["scope"] in {"layer", "map", "field"}
        assert kind["meaning"].strip() and kind["still_publishes"].strip()
        assert kind["used_by"] and set(kind["used_by"]) <= CLIENTS


@pytest.mark.parametrize(
    ("client_id", "released"),
    [("geolibre", GEOLIBRE_RELEASED), ("rustgis", RUSTGIS_RELEASED)],
)
def test_loss_kinds_keep_every_name_the_client_released(client_id, released):
    used = {kind["name"]: kind["used_by"] for kind in LOSS_KINDS["kinds"]}
    assert released <= set(used)
    assert all(client_id in used[name] for name in released)


def test_a_related_code_is_one_the_server_answers_with():
    codes = _server_codes()
    related = [k["related_code"] for k in LOSS_KINDS["kinds"] if k["related_code"]]
    assert related
    assert set(related) <= codes


def test_style_case_ids_are_unique_and_well_formed():
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids))
    assert all(SNAKE_CASE.match(case_id) for case_id in ids)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_style_case_draws_its_geometry(case):
    prefix = PAINT_PREFIX[case["geometry"]]
    assert case["intent"].strip()
    assert all(key.startswith(prefix) for key in case["layer"]["paint"])


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_style_case_passes_the_style_sanitizers_unchanged(case):
    style = case["layer"]["style_config"]
    # The style export spells builder keys in camelCase; storage in snake_case.
    assert canonicalize_builder_style_config(clean_style_metadata(style)) == style
    builder = (style or {}).get("builder") or {}
    assert set(builder) <= publish_vocabulary.BUILDER_STYLE_KEYS
    labels = case["layer"].get("label_config")
    assert clean_label_metadata(labels) == labels


def _manifest_with(case: dict) -> dict:
    manifest = copy.deepcopy(
        next(e["manifest"] for e in EXAMPLES if e["name"] == "maps_only_by_dataset_id")
    )
    base = manifest["maps"][0]["layers"][0]
    manifest["maps"][0]["layers"] = [
        {"key": base["key"], "dataset_id": base["dataset_id"], **case["layer"]}
    ]
    return manifest


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_style_case_is_kept_as_sent_by_a_manifest_map_layer(case):
    manifest = _manifest_with(case)
    assert list(Draft202012Validator(SCHEMA).iter_errors(manifest)) == []
    layer = ManifestApplyRequest.model_validate(manifest).maps[0].layers[0]
    dataset = _Dataset(
        columns=[{"name": name, "type": "text"} for name in case["fields"]],
        record_type="vector_dataset",
        visibility="private",
        record_status="published",
        geometry_type=case["geometry"],
        is_dem=None,
        band_count=None,
        tile_columns=None,
    )

    messages, stored = _check_layer(layer, layer.dataset_id, dataset, pending=False)

    assert messages == []
    assert stored is not None
    sent = case["layer"]
    assert stored.style_config == sent["style_config"]
    assert stored.paint == sent["paint"]
    assert stored.label_config == sent.get("label_config")
    zooms = {
        key: value
        for key, value in (stored.layout or {}).items()
        if key in {"_minzoom", "_maxzoom"}
    }
    assert zooms == {
        stored_key: sent[key]
        for key, stored_key in (("min_zoom", "_minzoom"), ("max_zoom", "_maxzoom"))
        if key in sent
    }
    assert named_columns(stored) == set(case["fields"])


def _maplibre_type(found) -> str:
    if found is None:
        return "null"
    # bool before int: Python's bool is an int subclass.
    for python_type, name in (
        (bool, "boolean"),
        ((int, float), "number"),
        (str, "string"),
        (list, "array"),
        (dict, "object"),
    ):
        if isinstance(found, python_type):
            return name
    raise ValueError(f"{found!r} has no MapLibre type")


def _evaluate(expression, properties: dict):
    """MapLibre's semantics for the few operators the rule-based case uses."""
    if not isinstance(expression, list):
        return expression
    op, *args = expression

    def value(index: int):
        return _evaluate(args[index], properties)

    if op == "get":
        return properties.get(args[0])
    if op == "typeof":
        return _maplibre_type(value(0))
    if op == "to-number":
        for index in range(len(args)):
            found = value(index)
            # MapLibre reads null as 0, which is why the case guards with typeof.
            if found is None:
                return 0
            if isinstance(found, (int, float)):
                return found
        raise ValueError("no argument converts to a number")
    if op == "all":
        return all(value(index) for index in range(len(args)))
    if op in {"==", "!=", "<", ">="}:
        compare = {
            "==": operator.eq,
            "!=": operator.ne,
            "<": operator.lt,
            ">=": operator.ge,
        }[op]
        return compare(value(0), value(1))
    if op == "case":
        for index in range(0, len(args) - 1, 2):
            if value(index):
                return value(index + 1)
        return value(len(args) - 1)
    raise ValueError(f"operator {op!r} is not evaluated here")


@pytest.mark.parametrize(
    ("properties", "colour"),
    [
        ({"zoning": "commercial", "height_m": 60}, "#b2182b"),
        ({"zoning": "commercial", "height_m": None}, "#ef8a62"),
        ({"zoning": "residential", "height_m": 5}, "#67a9cf"),
        ({"zoning": "residential", "height_m": None}, "#d1d5db"),
        ({"zoning": "residential"}, "#d1d5db"),
    ],
)
def test_rule_based_case_sends_a_null_height_to_the_fallback(properties, colour):
    case = next(c for c in CASES if c["id"] == "polygon_rule_based_fallback")
    fill = case["layer"]["paint"]["fill-color"]
    assert _evaluate(fill, properties) == colour


def test_a_null_colour_is_the_colour_a_null_value_draws():
    cases = [c for c in CASES if "nullColor" in (c["layer"]["style_config"] or {})]
    assert cases
    for case in cases:
        prop = PAINT_PREFIX[case["geometry"]] + "color"
        colour = _evaluate(case["layer"]["paint"][prop], {})
        assert colour == case["layer"]["style_config"]["nullColor"], case["id"]


def test_a_label_said_to_sit_above_its_point_is_anchored_above_it():
    cases = [c for c in CASES if "above the point" in c["intent"]]
    assert cases
    for case in cases:
        labels = case["layer"]["label_config"]
        # MapLibre's text-offset y grows downward, in ems.
        assert labels["textAnchor"] == "bottom", case["id"]
        assert labels["textOffset"][1] <= 0, case["id"]


def test_a_null_size_gets_radius_0():
    case = next(c for c in CASES if c["id"] == "point_graduated_size")
    paint = case["layer"]["paint"]
    assert _evaluate(paint["circle-radius"], {}) == 0
