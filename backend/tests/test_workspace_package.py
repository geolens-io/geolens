"""The workspace package format refuses unsafe files and checks a whole package."""

import hashlib
import json
import re
import tracemalloc
from typing import Any, get_args
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import ARRAY, CheckConstraint, Text

from app.core.record_types import DATASET_RECORD_TYPES
from app.modules.auth.models import Group, Role, User
from app.modules.catalog.collections.models import Collection
from app.modules.catalog.datasets.domain.models import (
    AttributeMetadata,
    Dataset,
    DatasetRelationship,
    Record,
    RecordContact,
    RecordDistribution,
    RecordKeyword,
    RecordTranslation,
)
from app.modules.catalog.maps.models import Map, MapIconAsset, MapLayer
from app.modules.catalog.stories.models import Story
from app.modules.workspace import column_types, package
from app.modules.workspace.checks import check_package
from app.modules.workspace.column_types import parse_column_type
from app.modules.workspace.package import (
    MAX_DEPTH,
    MAX_FILES,
    MAX_MANIFEST_BYTES,
    MAX_OBJECT_BYTES,
    MAX_OBJECTS_BYTES,
    MAX_PACKAGE_VALUES,
    MAX_VALUES,
    PackageError,
    check_package_values,
    check_path,
    dump,
    left_out_ids,
    package_id,
    parse_manifest,
    parse_object,
    read_json,
)
from app.processing.raster.models import RasterAsset

MARKER = "SECRET-MARKER-7f3a"


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _encode(value: Any) -> bytes:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode()


USER, GROUP, ICON = _id(1), _id(2), _id(3)
VECTOR, RASTER, MOSAIC = _id(10), _id(11), _id(12)
VECTOR_RECORD, RASTER_RECORD, MOSAIC_RECORD = _id(20), _id(21), _id(22)
MAP, LAYER, STORY, IMAGE = _id(30), _id(31), _id(40), _id(41)
COLLECTION, RELATIONSHIP, INSTANCE = _id(50), _id(51), _id(99)
ORIGINAL, COG, ICON_FILE, IMAGE_FILE = (
    f"files/{_sha(name)}" for name in ("original", "cog", "icon", "image")
)
LINEAGE = [{"instance_id": INSTANCE, "id": _id(98)}]
AUTHORSHIP = {
    "created_by": "ana",
    "updated_by": None,
    "created_at": "2026-01-02T03:04:05+00:00",
    "updated_at": None,
    "published_at": None,
}
INTENDED = {
    "visibility": "restricted",
    "record_status": "published",
    "groups": [f"g:{GROUP}"],
    "roles": ["editor"],
}


def _record(title: str) -> dict:
    return {
        "title": title,
        "summary": None,
        "license": "CC-BY-4.0",
        "attribution": None,
        "source_organization": None,
        "owner_org": None,
        "language": "en",
        "temporal_start": "2020-01-01",
        "temporal_end": None,
        "lineage_summary": None,
        "update_frequency": "annually",
        "usage_constraints": None,
        "access_constraints": None,
        "theme_category": ["environment"],
        "sensitivity_classification": "internal",
        "contacts": [
            {
                "role": "author",
                "name": "Ana",
                "email": "ana@example.org",
                "organization": None,
                "phone": None,
                "extra_json": None,
                "sort_order": 0,
            }
        ],
        "keywords": [
            {"keyword": "parks", "vocabulary_uri": None, "keyword_type": "theme"}
        ],
        "translations": [{"language": "fr", "title": "Parcs", "summary": None}],
        "distributions": [
            {
                "distribution_type": "download",
                "format": "GeoJSON",
                "url": "https://example.org/parks.geojson",
                "title": None,
                "description": None,
                "protocol": None,
                "media_type": None,
                "is_primary": False,
            }
        ],
        "derived_from": None,
    }


def _dataset(dataset_id: str, record_id: str, kind: str) -> dict:
    return {
        "id": dataset_id,
        "record_id": record_id,
        "kind": kind,
        "owner": f"u:{USER}",
        "record": _record(kind),
        "table": None,
        "attributes": [],
        "serving": {
            "tile_columns": None,
            "tile_cache_ttl": None,
            "quality_statement": None,
            "original_srid": None,
            "source_format": None,
            "retention": None,
        },
        "origin": {
            "source_url": "https://example.org/parks",
            "kind": "upload",
            "filename": "parks.gpkg",
            "ref": None,
        },
        "files": {"data": None, "original": None, "original_verified": True},
        "mosaic": None,
        "raster": None,
        "intended": INTENDED,
        "authorship": AUTHORSHIP,
        "manifest_key": None,
        "lineage": LINEAGE,
    }


def _objects() -> dict[str, dict]:
    vector = _dataset(VECTOR, VECTOR_RECORD, "vector_dataset")
    vector["table"] = {
        "srid": 2263,
        "epsg": 2263,
        "geometry_type": "MULTIPOLYGON",
        "dimensions": "XY",
        "key": "gid",
        "key_type": "integer",
        "sequence": 1311,
        "columns": [
            {"name": "site_gid", "type": "integer", "nullable": True},
            {"name": "cost", "type": "numeric(12,2)", "nullable": True},
            {"name": "mood", "type": "text", "nullable": False, "source_type": "mood"},
        ],
        "rows": 3,
    }
    vector["attributes"] = [
        {
            "field": "cost",
            "title": "Cost",
            "description": None,
            "units": "USD",
            "domain_type": "continuous",
            "semantic_role": "measure",
            "example_values": [1.5, None, "n/a"],
            "value_labels": {"1": "low"},
            "user_modified_fields": ["title"],
        }
    ]
    vector["serving"]["retention"] = {"column": "seen_at", "days": 30}
    vector["files"]["original"] = ORIGINAL
    raster = _dataset(RASTER, RASTER_RECORD, "raster_dataset")
    raster["files"] = {"data": COG, "original": COG, "original_verified": True}
    raster["raster"] = {
        "is_dem": True,
        "remote_url": None,
        "width": 10,
        "height": 10,
        "band_count": 1,
        "data_type": "float32",
        "nodata": "-9999",
        "epsg": 4326,
        "band_info": [{"band": 1}],
    }
    mosaic = _dataset(MOSAIC, MOSAIC_RECORD, "vrt_dataset")
    mosaic["origin"] = {"source_url": None, "kind": None, "filename": None, "ref": None}
    mosaic["mosaic"] = {
        "vrt_type": "mosaic",
        "resolution_strategy": "finest",
        "members": [RASTER],
        "outdated": False,
    }
    layer = {
        "id": LAYER,
        "dataset_id": VECTOR,
        "sort_order": 0,
        "visible": True,
        "opacity": 1.0,
        "layer_type": "vector_geolens",
        "display_name": "Parks",
        "paint": {"fill-color": "#0a0"},
        "layout": {},
        "filter": ["==", ["get", "site_gid"], 10],
        "label_config": None,
        "popup_config": None,
        "style_config": None,
        "show_in_legend": True,
        "icon_ids": [ICON],
        "manifest_key": "parks",
    }
    map_ = {
        "id": MAP,
        "owner": f"u:{USER}",
        "name": "Parks",
        "description": None,
        "notes": None,
        "camera": {
            "center_lng": -73.9,
            "center_lat": 40.7,
            "zoom": 10.0,
            "bearing": 0.0,
            "pitch": 0.0,
        },
        "basemap": {
            "basemap_style": "custom-1",
            "config": None,
            "show_labels": True,
            "entry": {
                "id": "custom-1",
                "name": "Custom",
                "url": "https://tiles.example",
            },
        },
        "plugins": ["measurement"],
        "legend_title": None,
        "terrain": {"enabled": True, "source_dataset_id": RASTER, "exaggeration": 1.5},
        "dashboard": None,
        "bookmarks": [],
        "show_attribute_table": True,
        "forked_from": _id(97),
        "layers": [layer],
        "intended": INTENDED,
        "authorship": AUTHORSHIP,
        "manifest_key": None,
        "lineage": LINEAGE,
    }
    story = {
        "id": STORY,
        "owner": f"u:{USER}",
        "title": "Parks story",
        "summary": None,
        "draft": {
            "version": 1,
            "chapters": [{"id": _id(42), "scene": {"map_id": MAP}}],
        },
        "cover_image_id": IMAGE,
        "images": [{"id": IMAGE, "file": IMAGE_FILE, "width": 10, "height": 10}],
        "published": None,
        "intended": INTENDED,
        "authorship": AUTHORSHIP,
        "lineage": LINEAGE,
    }
    return {
        "objects/users.json": {
            "users": [{"id": USER, "username": "ana", "email_hint": "a@example.org"}]
        },
        "objects/groups.json": {
            "groups": [{"id": GROUP, "name": "Parks team", "members": [f"u:{USER}"]}]
        },
        "objects/icons.json": {
            "icons": [
                {
                    "id": ICON,
                    "name": "tree",
                    "slug": "tree",
                    "media_type": "image/svg+xml",
                    "file": ICON_FILE,
                    "lineage": LINEAGE,
                }
            ]
        },
        "objects/collections.json": {
            "collections": [
                {
                    "id": COLLECTION,
                    "name": "Parks",
                    "description": None,
                    "owner": f"u:{USER}",
                    "members": [VECTOR],
                    "authorship": AUTHORSHIP,
                    "lineage": LINEAGE,
                }
            ]
        },
        "objects/relationships.json": {
            "relationships": [
                {
                    "id": RELATIONSHIP,
                    "source_record_id": VECTOR_RECORD,
                    "target_record_id": VECTOR_RECORD,
                    "source_column": "site_gid",
                    "target_column": "gid",
                    "type": "foreign_key",
                    "label": None,
                    "matched": 3,
                    "unmatched": 0,
                    "lineage": LINEAGE,
                }
            ]
        },
        f"objects/datasets/{VECTOR}.json": vector,
        f"objects/datasets/{RASTER}.json": raster,
        f"objects/datasets/{MOSAIC}.json": mosaic,
        f"objects/maps/{MAP}.json": map_,
        f"objects/stories/{STORY}.json": story,
        "report.json": {
            "entries": [
                {
                    "kind": "dataset",
                    "id": None,
                    "name": "receipts",
                    "field": None,
                    "code": "feature_receipts",
                    "count": 2,
                }
            ]
        },
    }


def _manifest() -> dict:
    def blob(path: str, roles: list[str], **extra: Any) -> dict:
        sha = path.removeprefix("files/") if path.startswith("files/") else _sha(path)
        return {"path": path, "roles": roles, "size": 100, "sha256": sha, **extra}

    return {
        "format": "geolens-workspace",
        "format_version": "1.0",
        "created_at": "2026-12-20T19:04:11Z",
        "generator": {"geolens": "1.38.0", "postgis": "3.6"},
        "source": {"instance_id": INSTANCE, "url": "https://maps.example.org"},
        "snapshot_at": "2026-12-20T18:20:02Z",
        "scope": {"all": True},
        "counts": {
            "datasets": 3,
            "maps": 1,
            "stories": 1,
            "collections": 1,
            "relationships": 1,
        },
        "requires": ["raster", "vector"],
        "files": [
            blob(f"data/{VECTOR}.parquet", ["features"], rows=3),
            blob(ORIGINAL, ["original"]),
            blob(COG, ["raster", "original"]),
            blob(ICON_FILE, ["icon"]),
            blob(IMAGE_FILE, ["story_image"]),
        ],
    }


def _encode_package(objects: dict[str, Any], manifest: dict) -> dict[str, bytes]:
    files = {path: _encode(value) for path, value in objects.items()}
    entries = [
        {
            "path": path,
            "roles": ["report" if path == "report.json" else "object"],
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        for path, data in files.items()
    ]
    manifest = {**manifest, "files": entries + manifest["files"]}
    return {"workspace.json": _encode(manifest), **files}


def _package(edit=None, edit_manifest=None) -> dict[str, bytes]:
    objects, manifest = _objects(), _manifest()
    if edit:
        edit(objects)
    if edit_manifest:
        edit_manifest(manifest)
    return _encode_package(objects, manifest)


def _load(files: dict[str, bytes]):
    manifest, _ = parse_manifest(files["workspace.json"])
    objects = {
        entry.path: parse_object(entry, files[entry.path], manifest)[0]
        for entry in manifest.files
        if entry.path in files and entry.path != "workspace.json"
    }
    return manifest, objects


def _problems(
    files: dict[str, bytes], left_out=frozenset()
) -> set[tuple[str, str, str]]:
    manifest, objects = _load(files)
    errors = check_package(manifest, objects, left_out=left_out)
    return {(error.code, error.path, error.where) for error in errors}


def _refusal(call) -> PackageError:
    with pytest.raises(PackageError) as caught:
        call()
    assert MARKER not in str(caught.value)
    assert MARKER not in caught.value.where
    return caught.value


def _manifest_refusal(edit_manifest) -> tuple[str, str]:
    error = _refusal(
        lambda: parse_manifest(_package(edit_manifest=edit_manifest)["workspace.json"])
    )
    return error.code, error.where


def _object_refusal(edit) -> tuple[str, str, str]:
    error = _refusal(lambda: _load(_package(edit)))
    return error.code, error.path, error.where


def _set(path: str, *keys: Any):
    """An edit that sets ``objects[path][keys[0]]...[keys[-2]]`` to ``keys[-1]``."""

    def edit(objects):
        target = objects[path]
        for key in keys[:-2]:
            target = target[key]
        target[keys[-2]] = keys[-1]

    return edit


V, R, M = (f"objects/datasets/{n}.json" for n in (VECTOR, RASTER, MOSAIC))
MAP_FILE, STORY_FILE = f"objects/maps/{MAP}.json", f"objects/stories/{STORY}.json"


# A valid package


def test_valid_package_parses_passes_and_round_trips():
    files = _package()
    manifest, objects = _load(files)

    assert check_package(manifest, objects) == []
    assert dump(manifest) == files["workspace.json"]
    for path, obj in objects.items():
        assert dump(obj) == files[path], path
    assert (
        package_id(files["workspace.json"])
        == hashlib.sha256(files["workspace.json"]).hexdigest()
    )


def test_one_file_with_raster_and_original_roles_serves_both():
    raster = _objects()[f"objects/datasets/{RASTER}.json"]
    assert raster["files"]["data"] == raster["files"]["original"] == COG
    assert _problems(_package()) == set()


def test_null_owners_pass_on_all_four_kinds():
    def edit(objects):
        for path in (f"objects/datasets/{VECTOR}.json", f"objects/maps/{MAP}.json"):
            objects[path]["owner"] = None
        objects[f"objects/stories/{STORY}.json"]["owner"] = None
        objects["objects/collections.json"]["collections"][0]["owner"] = None

    assert _problems(_package(edit)) == set()


def test_left_out_ids_lists_every_id_in_the_report():
    def edit(objects):
        entry = {"name": "x", "field": None, "code": "a", "count": None}
        objects["report.json"]["entries"] = [
            {**entry, "kind": "dataset", "id": _id(70)},
            {**entry, "kind": "server", "id": None},
        ]

    _, objects = _load(_package(edit))
    assert left_out_ids(objects["report.json"]) == frozenset({UUID(_id(70))})


# Paths


@pytest.mark.parametrize(
    "path",
    [
        "../x",
        "/x",
        "objects/datasets/ABCDEF00-0000-4000-8000-000000000010.json",
        "report.json\n",
        "objects\\users.json",
        f"files/{'a' * 63}",
        "files/" + "a" * 63 + "１",
        f"data/{VECTOR}.parquet/../x",
    ],
)
def test_check_path_refuses(path):
    error = _refusal(lambda: check_path(path))
    assert error.code == "bad_path"
    assert path not in str(error)


def test_check_path_names_each_kind():
    assert check_path("workspace.json") == "manifest"
    assert check_path(f"objects/maps/{MAP}.json") == "maps"
    assert check_path(f"data/{VECTOR}.parquet") == "features"
    assert check_path(f"files/{'0' * 64}") == "file"


def test_parse_manifest_refuses_a_bad_path_in_files():
    def edit_manifest(manifest):
        manifest["files"][0]["path"] = "../" + MARKER

    assert _manifest_refusal(edit_manifest) == ("bad_path", "/files/11")


def test_parse_manifest_refuses_workspace_json_listing_itself():
    def edit_manifest(manifest):
        entry = {"path": "workspace.json", "roles": ["object"], "size": 1}
        manifest["files"].append({**entry, "sha256": "0" * 64})

    assert _manifest_refusal(edit_manifest) == ("bad_path", "/files/16")


def test_check_package_stops_at_a_problem_in_the_file_list():
    manifest, objects = _load(_package(_break_every_reference))
    manifest.files.append(manifest.files[0])
    errors = check_package(manifest, objects)
    assert [(e.code, e.where) for e in errors] == [("duplicate", "/files/16")]


# JSON


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b'{"a":1,"a":2}', "not_json"),
        (b'{"a":NaN}', "not_json"),
        (b'{"a":Infinity}', "not_json"),
        (b'{"a":1e999}', "not_json"),
        (b'{"a":-1e999}', "not_json"),
        (b"1" * 5000, "not_json"),
        (f'{{"a": {MARKER}}}'.encode(), "not_json"),
        (b"[" * 100_000 + b"]" * 100_000, "too_deep"),
        (b"[" * (MAX_DEPTH + 1) + b"]" * (MAX_DEPTH + 1), "too_deep"),
        (b'{"a\\u0000":1}', "bad_text"),
        (f'{{"{MARKER}":"a\\u0000"}}'.encode(), "bad_text"),
        (f'{{"{MARKER}":"\\ud800"}}'.encode(), "bad_text"),
        (b'\xef\xbb\xbf{"a":1}', "bad_text"),
        (b'{"a":"\xff"}', "bad_text"),
    ],
)
def test_read_json_refuses(data, code):
    assert (
        _refusal(lambda: read_json(data, path="report.json", limit=10**6)).code == code
    )


def test_bad_text_is_named_where_it_sits():
    data = b'{"files":[0,{"path":"\\u0000"}]}'
    error = _refusal(lambda: read_json(data, path="report.json", limit=100))
    assert (error.code, error.where) == ("bad_text", "/files/1/path")


def test_read_json_size_limit_is_exact():
    data = b'{"a":"' + b"x" * 10 + b'"}'
    assert read_json(data, path="report.json", limit=len(data)) == {"a": "x" * 10}
    error = _refusal(lambda: read_json(data, path="report.json", limit=len(data) - 1))
    assert error.code == "too_large"


def test_read_json_accepts_the_depth_limit():
    data = b"[" * MAX_DEPTH + b"]" * MAX_DEPTH
    assert read_json(data, path="report.json", limit=10**6) is not None


# Column types

LISTED_TYPES = [
    "smallint",
    "integer",
    "bigint",
    "real",
    "double precision",
    "boolean",
    "text",
    "date",
    "uuid",
    "json",
    "jsonb",
    "bytea",
    "interval",
    "numeric",
    "numeric(12,2)",
    "numeric(1,-1000)",
    "numeric(1000,1000)",
    "character varying",
    "character varying(255)",
    "character(1)",
    "character varying(10485760)",
    "time without time zone",
    "time with time zone",
    "time(0) without time zone",
    "timestamp(3) without time zone",
    "timestamp(6) with time zone",
    "timestamp with time zone",
    "integer[]",
    "timestamp(3) with time zone[]",
    "character varying(20)[]",
]


@pytest.mark.parametrize("spelling", LISTED_TYPES)
def test_listed_types_survive(spelling):
    parsed = parse_column_type(spelling)
    assert parsed is not None
    assert parsed.sql == spelling


@pytest.mark.parametrize(
    "spelling",
    [
        "numeric(1001,0)",
        "numeric(0,0)",
        "character varying(10485761)",
        "character(0)",
        "text; drop table x",
        "integer[][]",
        "mood",
        "time(7) without time zone",
        "timestamp(3)",
        "INTEGER",
        "integer ",
    ],
)
def test_other_types_are_none(spelling):
    assert parse_column_type(spelling) is None


# Columns


def _with_column(name: str, extra: dict | None = None):
    def edit(objects):
        columns = objects[f"objects/datasets/{VECTOR}.json"]["table"]["columns"]
        columns.append(
            {"name": name, "type": "text", "nullable": True, **(extra or {})}
        )

    return _package(edit)


def _parse_vector(files: dict[str, bytes]):
    manifest, _ = parse_manifest(files["workspace.json"])
    path = f"objects/datasets/{VECTOR}.json"
    entry = next(entry for entry in manifest.files if entry.path == path)
    return parse_object(entry, files[path], manifest)


@pytest.mark.parametrize(
    "name", ["é" * 31 + "a", "lat deg", "Área", "2020_pop", "a:b", "50%", "GID"]
)
def test_column_names_pass(name):
    assert len(name.encode()) <= 63
    _parse_vector(_with_column(name))


@pytest.mark.parametrize("name", ["é" * 32, "", "gid", "geom", "geom_4326"])
def test_column_names_fail(name):
    error = _refusal(lambda: _parse_vector(_with_column(name)))
    assert (error.code, error.where) == ("invalid", "/table/columns/3/name")


def test_repeated_column_name_fails():
    error = _refusal(lambda: _parse_vector(_with_column("cost")))
    assert (error.code, error.where) == ("invalid", "/table")


def test_column_type_outside_the_list_fails():
    def edit(objects):
        column = objects[f"objects/datasets/{VECTOR}.json"]["table"]["columns"][0]
        column["type"] = "mood"

    error = _refusal(lambda: _parse_vector(_package(edit)))
    assert (error.code, error.where) == ("invalid", "/table/columns/0")


def test_source_type_needs_type_text():
    error = _refusal(
        lambda: _parse_vector(
            _with_column("x", {"type": "integer", "source_type": "y"})
        )
    )
    assert (error.code, error.where) == ("invalid", "/table/columns/3")


def test_key_type_outside_its_two_values_fails():
    def edit(objects):
        objects[f"objects/datasets/{VECTOR}.json"]["table"]["key_type"] = "smallint"

    error = _refusal(lambda: _parse_vector(_package(edit)))
    assert (error.code, error.where) == ("invalid", "/table/key_type")


# Versions and unknown fields


def test_newer_major_is_refused_before_anything_else():
    data = _encode({"format_version": "2.0", "files": MARKER, "format": 7})
    assert _refusal(lambda: parse_manifest(data)).code == "unsupported_version"


def test_newer_minor_lists_unknown_fields_at_every_depth():
    def edit_manifest(manifest):
        manifest["format_version"] = "1.1"
        manifest["later"] = MARKER
        manifest["counts"]["later"] = 1
        manifest["files"][0]["later"] = [MARKER]

    files = _package(edit_manifest=edit_manifest)
    _, unknown = parse_manifest(files["workspace.json"])
    assert sorted(unknown) == [
        "workspace.json#/counts/later",
        "workspace.json#/files/11/later",
        "workspace.json#/later",
    ]


def test_newer_minor_lists_unknown_fields_in_objects():
    def edit(objects):
        objects[f"objects/datasets/{VECTOR}.json"]["table"]["columns"][0]["later"] = 1

    def edit_manifest(manifest):
        manifest["format_version"] = "1.1"

    _, unknown = _parse_vector(_package(edit, edit_manifest))
    assert unknown == [f"objects/datasets/{VECTOR}.json#/table/columns/0/later"]


def test_same_minor_refuses_an_unknown_field():
    def edit(objects):
        objects[f"objects/maps/{MAP}.json"]["layers"][0]["later"] = MARKER

    files = _package(edit)
    manifest, _ = parse_manifest(files["workspace.json"])
    path = f"objects/maps/{MAP}.json"
    entry = next(entry for entry in manifest.files if entry.path == path)
    error = _refusal(lambda: parse_object(entry, files[path], manifest))
    assert (error.code, error.where) == ("unknown_field", "/layers/0/later")


def test_missing_required_field_is_invalid_even_in_a_newer_minor():
    def edit_manifest(manifest):
        manifest["format_version"] = "1.9"
        del manifest["snapshot_at"]

    files = _package(edit_manifest=edit_manifest)
    error = _refusal(lambda: parse_manifest(files["workspace.json"]))
    assert (error.code, error.where) == ("invalid", "/snapshot_at")


# Files


def test_files_entry_named_by_another_sha256_is_invalid():
    def edit_manifest(manifest):
        manifest["files"][1]["sha256"] = "0" * 64

    files = _package(edit_manifest=edit_manifest)
    error = _refusal(lambda: parse_manifest(files["workspace.json"]))
    assert (error.code, error.where) == ("invalid", "/files/12")


def test_rows_only_with_the_features_role():
    def edit_manifest(manifest):
        manifest["files"][1]["rows"] = 3

    files = _package(edit_manifest=edit_manifest)
    assert _refusal(lambda: parse_manifest(files["workspace.json"])).code == "invalid"


def test_story_image_listed_only_as_original_is_wrong_role():
    def edit_manifest(manifest):
        manifest["files"][4]["roles"] = ["original"]

    problems = _problems(_package(edit_manifest=edit_manifest))
    assert problems == {
        ("wrong_role", f"objects/stories/{STORY}.json", "/images/0/file")
    }


def test_a_role_that_does_not_fit_the_path_is_wrong_role():
    def edit_manifest(manifest):
        manifest["files"][0]["roles"] = ["features", "raster"]

    assert _manifest_refusal(edit_manifest) == ("wrong_role", "/files/11/roles")


def test_a_mosaic_may_not_supply_a_data_file():
    def edit(objects):
        objects[f"objects/datasets/{MOSAIC}.json"]["files"]["data"] = COG

    problems = _problems(_package(edit))
    assert problems == {
        ("wrong_role", f"objects/datasets/{MOSAIC}.json", "/files/data")
    }


def test_unlisted_file_is_a_missing_reference():
    def edit_manifest(manifest):
        del manifest["files"][3]

    problems = _problems(_package(edit_manifest=edit_manifest))
    assert problems == {("missing_reference", "objects/icons.json", "/icons/0/file")}


def test_features_rows_must_match_the_table():
    def edit_manifest(manifest):
        manifest["files"][0]["rows"] = 4

    problems = _problems(_package(edit_manifest=edit_manifest))
    assert problems == {("count_mismatch", "workspace.json", "/files/11/rows")}


def test_a_table_needs_its_features_file_and_the_file_a_table():
    def edit_manifest(manifest):
        manifest["files"][0]["path"] = f"data/{RASTER}.parquet"

    problems = _problems(_package(edit_manifest=edit_manifest))
    assert problems == {
        ("missing_reference", "workspace.json", "/files/11"),
        ("missing_reference", f"objects/datasets/{VECTOR}.json", "/table"),
    }


def _sized(sizes: dict[str, int]) -> bytes:
    manifest = json.loads(_package()["workspace.json"])
    for entry in manifest["files"]:
        entry["size"] = sizes.get(entry["path"], entry["size"])
    return _encode(manifest)


@pytest.mark.parametrize(
    ("path", "limit"), [(V, MAX_OBJECT_BYTES), ("report.json", MAX_MANIFEST_BYTES)]
)
def test_each_object_file_has_a_size_limit(path, limit):
    parse_manifest(_sized({path: limit}))
    error = _refusal(lambda: parse_manifest(_sized({path: limit + 1})))
    index = list(_objects()).index(path)
    assert (error.code, error.where) == ("too_large", f"/files/{index}/size")


def test_object_files_and_the_report_together_have_a_size_limit():
    paths = list(_objects())
    sizes = {"report.json": MAX_MANIFEST_BYTES}
    for path in paths[:-1]:
        sizes[path] = min(MAX_OBJECT_BYTES, MAX_OBJECTS_BYTES - sum(sizes.values()))
    assert sum(sizes.values()) == MAX_OBJECTS_BYTES
    parse_manifest(_sized(sizes))
    sizes[paths[-2]] += 1
    error = _refusal(lambda: parse_manifest(_sized(sizes)))
    assert (error.code, error.where) == ("too_large", "/files")


def test_repeated_file_path_is_duplicate():
    def edit_manifest(manifest):
        manifest["files"].append(dict(manifest["files"][1]))

    assert _manifest_refusal(edit_manifest) == ("duplicate", "/files/16")


def test_a_package_without_a_report_is_refused():
    manifest = json.loads(_package()["workspace.json"])
    manifest["files"] = [e for e in manifest["files"] if e["path"] != "report.json"]
    error = _refusal(lambda: parse_manifest(_encode(manifest)))
    assert (error.code, error.where) == ("no_report", "/files")


# Ids and references


def test_repeated_object_id_is_duplicate():
    def edit(objects):
        objects[f"objects/maps/{MAP}.json"]["layers"][0]["id"] = STORY

    duplicates = {p for p in _problems(_package(edit)) if p[0] == "duplicate"}
    assert duplicates == {("duplicate", f"objects/stories/{STORY}.json", "/id")}


def test_id_inside_must_match_the_file_name():
    def edit(objects):
        objects[f"objects/maps/{MAP}.json"]["id"] = _id(77)

    problems = _problems(_package(edit))
    assert ("invalid", f"objects/maps/{MAP}.json", "/id") in problems


MISSING = _id(66)


def _break_every_reference(objects):
    dataset = objects[f"objects/datasets/{VECTOR}.json"]
    dataset["owner"] = f"u:{MISSING}"
    dataset["intended"] = {**INTENDED, "groups": [f"g:{MISSING}"]}
    objects["objects/groups.json"]["groups"][0]["members"] = [f"u:{MISSING}"]
    collection = objects["objects/collections.json"]["collections"][0]
    collection["members"] = [MISSING]
    relationship = objects["objects/relationships.json"]["relationships"][0]
    relationship["source_record_id"] = relationship["target_record_id"] = MISSING
    objects[f"objects/datasets/{MOSAIC}.json"]["mosaic"]["members"] = [MISSING]
    map_ = objects[f"objects/maps/{MAP}.json"]
    map_["terrain"]["source_dataset_id"] = MISSING
    map_["layers"][0]["dataset_id"] = MISSING
    map_["layers"][0]["icon_ids"] = [MISSING]
    story = objects[f"objects/stories/{STORY}.json"]
    story["draft"]["chapters"][0]["scene"]["map_id"] = MISSING


EVERY_REFERENCE = {
    (f"objects/datasets/{VECTOR}.json", "/owner"),
    (f"objects/datasets/{VECTOR}.json", "/intended/groups/0"),
    ("objects/groups.json", "/groups/0/members/0"),
    ("objects/collections.json", "/collections/0/members/0"),
    ("objects/relationships.json", "/relationships/0/source_record_id"),
    ("objects/relationships.json", "/relationships/0/target_record_id"),
    (f"objects/datasets/{MOSAIC}.json", "/mosaic/members/0"),
    (f"objects/maps/{MAP}.json", "/terrain/source_dataset_id"),
    (f"objects/maps/{MAP}.json", "/layers/0/dataset_id"),
    (f"objects/maps/{MAP}.json", "/layers/0/icon_ids/0"),
    (f"objects/stories/{STORY}.json", "/draft/chapters/0/scene/map_id"),
}


def test_every_missing_reference_is_reported_in_one_call():
    problems = _problems(_package(_break_every_reference))
    assert problems == {("missing_reference", *place) for place in EVERY_REFERENCE}


def test_left_out_excuses_only_scene_terrain_and_mosaic():
    problems = _problems(_package(_break_every_reference), frozenset({UUID(MISSING)}))
    excused = {
        (f"objects/datasets/{MOSAIC}.json", "/mosaic/members/0"),
        (f"objects/maps/{MAP}.json", "/terrain/source_dataset_id"),
        (f"objects/stories/{STORY}.json", "/draft/chapters/0/scene/map_id"),
    }
    assert problems == {
        ("missing_reference", *place) for place in EVERY_REFERENCE - excused
    }


def test_left_out_never_excuses_an_object_the_package_holds():
    def edit(objects):
        objects[f"objects/datasets/{MOSAIC}.json"]["mosaic"]["members"] = [VECTOR]

    problems = _problems(_package(edit), frozenset({UUID(VECTOR)}))
    assert problems == {
        ("missing_reference", f"objects/datasets/{MOSAIC}.json", "/mosaic/members/0")
    }


def test_derived_from_and_forked_from_may_point_outside():
    def edit(objects):
        objects[f"objects/datasets/{VECTOR}.json"]["record"]["derived_from"] = {
            "dataset_id": MISSING
        }
        objects[f"objects/maps/{MAP}.json"]["forked_from"] = MISSING

    assert _problems(_package(edit)) == set()


# Counts and requires


def test_counts_and_requires_must_match():
    def edit_manifest(manifest):
        manifest["counts"]["maps"] = 2
        manifest["counts"]["relationships"] = 0
        manifest["requires"] = ["vector"]

    problems = _problems(_package(edit_manifest=edit_manifest))
    assert problems == {
        ("count_mismatch", "workspace.json", "/counts/maps"),
        ("count_mismatch", "workspace.json", "/counts/relationships"),
        ("count_mismatch", "workspace.json", "/requires"),
    }


def test_requires_naming_an_absent_kind_mismatches():
    def edit_manifest(manifest):
        manifest["requires"] = ["pointcloud", "raster", "vector"]

    problems = _problems(_package(edit_manifest=edit_manifest))
    assert problems == {("count_mismatch", "workspace.json", "/requires")}


# Messages never repeat a value


@pytest.mark.parametrize(
    "edit",
    [
        lambda o: o[f"objects/maps/{MAP}.json"].update(name=MARKER * 6000),
        lambda o: o[f"objects/maps/{MAP}.json"].update(owner=MARKER),
        lambda o: o[f"objects/maps/{MAP}.json"].update(forked_from=MARKER),
        lambda o: o[f"objects/datasets/{VECTOR}.json"].update(kind=MARKER),
        lambda o: o[f"objects/datasets/{VECTOR}.json"]["attributes"][0].update(
            value_labels={MARKER: "x" * 501}
        ),
        lambda o: o[f"objects/maps/{MAP}.json"]["layers"][0].update(
            paint={MARKER: "a\u0000"}
        ),
        lambda o: o[f"objects/maps/{MAP}.json"].update(camera=MARKER),
    ],
)
def test_no_message_repeats_a_value(edit):
    files = _package(edit)
    manifest, _ = parse_manifest(files["workspace.json"])
    for entry in manifest.files:
        if entry.path in files and entry.path != "workspace.json":
            try:
                parse_object(entry, files[entry.path], manifest)
            except PackageError as error:
                assert MARKER not in str(error)
                assert MARKER not in error.where
                return
    pytest.fail("the edit wasn't refused")


def test_check_package_messages_never_repeat_a_value():
    manifest, objects = _load(_package(_break_every_reference))
    objects[V].table.columns[0].name = MARKER
    objects["objects/relationships.json"].relationships[0].source_column = MARKER
    errors = check_package(manifest, objects)
    assert errors
    assert all(MARKER not in str(error) for error in errors)


# Memory


def test_the_value_limit_is_exact():
    data = b"[" + b"0," * (MAX_VALUES - 1) + b"0]"
    assert len(read_json(data, path="report.json", limit=len(data))) == MAX_VALUES
    over = b"[" + data
    error = _refusal(lambda: read_json(over, path="report.json", limit=len(over)))
    assert error.code == "too_large"


@pytest.mark.parametrize(
    ("model", "field", "data"),
    [
        (package.ReportObject, "entries", b'{"entries":[' + b"{}," * 999 + b"{}]}"),
        (
            package.ScopeSome,
            "datasets",
            b'{"datasets":[' + b"1," * 999 + b'1],"maps":[],"stories":[]}',
        ),
    ],
)
def test_a_long_list_reports_only_its_first_bad_entry(model, field, data):
    with pytest.raises(ValidationError) as caught:
        model.model_validate_json(data, strict=True)
    assert {error["loc"][:2] for error in caught.value.errors()} == {(field, 0)}


def test_a_long_theme_category_reports_only_its_first_bad_entry():
    data = b'{"theme_category":[' + b"1," * 999 + b"1]}"
    with pytest.raises(ValidationError) as caught:
        package.RecordFacts.model_validate_json(data, strict=True)
    errors = [
        e["loc"][:2] for e in caught.value.errors() if e["loc"][0] == "theme_category"
    ]
    assert errors == [("theme_category", 0)]


def test_a_long_flat_list_is_checked_in_little_memory():
    data = b"[" + b"0," * 999_999 + b"0]"
    tracemalloc.start()
    try:
        read_json(data, path="report.json", limit=len(data))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # About 9 MB with one stack entry per container, against 170 MB with one per
    # value; the bound leaves room for other Python builds.
    assert peak < 64 * 1024 * 1024


# Dataset kinds and their parts


@pytest.mark.parametrize(
    ("edit", "path", "where"),
    [
        (_set(V, "table", None), V, "/table"),
        (_set(R, "files", "data", None), R, "/files/data"),
        (_set(R, "raster", None), R, "/raster"),
        (_set(M, "mosaic", None), M, "/mosaic"),
        (_set(V, "raster", _objects()[R]["raster"]), V, "/raster"),
        (_set(V, "mosaic", _objects()[M]["mosaic"]), V, "/mosaic"),
        (_set(R, "table", _objects()[V]["table"]), R, "/table"),
    ],
)
def test_a_dataset_carries_the_parts_of_its_kind(edit, path, where):
    assert ("wrong_kind", path, where) in _problems(_package(edit))


def test_a_remote_raster_needs_no_data_file():
    def edit(objects):
        objects[R]["files"]["data"] = None
        objects[R]["raster"]["remote_url"] = "https://example.org/dem.tif"

    assert _problems(_package(edit)) == set()


@pytest.mark.parametrize(
    ("edit", "where"),
    [
        (_set(M, "mosaic", "members", [VECTOR]), (M, "/mosaic/members/0")),
        (_set(M, "mosaic", "members", [MOSAIC]), (M, "/mosaic/members/0")),
        (
            _set(MAP_FILE, "terrain", "source_dataset_id", VECTOR),
            (MAP_FILE, "/terrain/source_dataset_id"),
        ),
        (_set(STORY_FILE, "cover_image_id", _id(43)), (STORY_FILE, "/cover_image_id")),
        (
            _set(
                "objects/relationships.json", "relationships", 0, "source_column", "x"
            ),
            ("objects/relationships.json", "/relationships/0/source_column"),
        ),
    ],
)
def test_a_reference_names_something_of_the_right_kind(edit, where):
    assert _problems(_package(edit)) == {("missing_reference", *where)}


def test_terrain_may_be_a_mosaic():
    assert (
        _problems(_package(_set(MAP_FILE, "terrain", "source_dataset_id", MOSAIC)))
        == set()
    )


# Limits against the catalog's columns


def test_text_the_server_holds_today_is_accepted():
    def edit(objects):
        objects[MAP_FILE]["name"] = "m" * 249 + " (copy)"
        objects[STORY_FILE]["title"] = ""
        objects[V]["record"]["title"] = ""
        objects[MAP_FILE]["description"] = "d" * 2001
        objects[V]["record"]["theme_category"] = ["t" * 101] * 101

    assert _problems(_package(edit)) == set()


# Text columns get one generous limit: duplicating, style import and other
# writers fill them without the save schemas' limits, and a value over a
# limit would end the whole export.
LONG = 100_000
LIMITS = [
    (package.Intended, "record_status", Record, "record_status"),
    (package.Intended, "roles", Role, "name"),
    (package.UserRef, "username", User, "username"),
    (package.UserRef, "email_hint", User, "email"),
    (package.GroupRef, "name", Group, "name"),
    (package.CollectionObject, "name", Collection, "name"),
    (package.CollectionObject, "description", Collection, "description"),
    (package.RelationshipObject, "source_column", DatasetRelationship, "source_column"),
    (package.RelationshipObject, "target_column", DatasetRelationship, "target_column"),
    (package.RelationshipObject, "type", DatasetRelationship, "relationship_type"),
    (package.RelationshipObject, "label", DatasetRelationship, "label"),
    (package.IconObject, "name", MapIconAsset, "name"),
    (package.IconObject, "slug", MapIconAsset, "slug"),
    *(
        (package.Contact, f, RecordContact, f)
        for f in ("name", "email", "organization", "phone")
    ),
    (package.Keyword, "keyword", RecordKeyword, "keyword"),
    (package.Keyword, "vocabulary_uri", RecordKeyword, "vocabulary_uri"),
    (package.Translation, "title", RecordTranslation, "title"),
    (package.Translation, "summary", RecordTranslation, "summary"),
    *(
        (package.Distribution, f, RecordDistribution, f)
        for f in ("format", "url", "title", "description", "protocol", "media_type")
    ),
    *(
        (package.RecordFacts, f, Record, f)
        for f in (
            "title",
            "summary",
            "license",
            "attribution",
            "source_organization",
            "owner_org",
            "language",
            "lineage_summary",
            "usage_constraints",
            "access_constraints",
            "theme_category",
        )
    ),
    (package.AttributeFacts, "field", AttributeMetadata, "field_name"),
    *(
        (package.AttributeFacts, f, AttributeMetadata, f)
        for f in ("title", "description", "units", "user_modified_fields")
    ),
    (package.OriginFacts, "source_url", Dataset, "source_url"),
    (package.OriginFacts, "filename", Dataset, "source_filename"),
    (package.RasterFacts, "remote_url", RasterAsset, "asset_uri"),
    (package.RasterFacts, "data_type", RasterAsset, "dtype"),
    (package.RasterFacts, "nodata", RasterAsset, "nodata"),
    (package.Retention, "column", Dataset, "retention_column"),
    (package.ServingFacts, "tile_columns", Dataset, "tile_columns"),
    (package.ServingFacts, "quality_statement", Dataset, "quality_statement"),
    (package.Basemap, "basemap_style", Map, "basemap_style"),
    (package.LayerObject, "display_name", MapLayer, "display_name"),
    (package.LayerObject, "manifest_key", MapLayer, "manifest_key"),
    *(
        (package.MapObject, f, Map, f)
        for f in ("name", "description", "notes", "legend_title", "manifest_key")
    ),
    (package.StoryObject, "title", Story, "title"),
    (package.StoryObject, "summary", Story, "summary"),
]


def _string_schema(model, field: str) -> dict:
    schema = model.model_json_schema()["properties"][field]
    option = next(o for o in schema.get("anyOf", [schema]) if o.get("type") != "null")
    return option.get("items", option)


@pytest.mark.parametrize(("model", "field", "table", "column"), LIMITS)
def test_text_limits_follow_the_catalog_columns(model, field, table, column):
    column_type = table.__table__.c[column].type
    if isinstance(column_type, ARRAY):
        column_type = column_type.item_type
    length = None if isinstance(column_type, Text) else column_type.length
    schema = _string_schema(model, field)
    if length is None:
        assert (schema["maxLength"], schema.get("minLength", 0)) == (LONG, 0)
    else:
        assert schema["maxLength"] == length


# Closed lists against the catalog's constraints


def _constraint_values(table, name: str) -> set[str]:
    constraint = next(
        c
        for c in table.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name == name
    )
    return set(re.findall(r"'([^']+)'", str(constraint.sqltext)))


@pytest.mark.parametrize(
    ("values", "table", "constraint"),
    [
        (column_types.GEOMETRY_TYPES, Dataset, "chk_datasets_geometry_type"),
        (get_args(column_types.SourceFormat), Dataset, "chk_datasets_source_format"),
        (
            get_args(column_types.UpdateFrequency),
            Record,
            "chk_records_update_frequency",
        ),
        (get_args(column_types.Sensitivity), Record, "chk_records_sensitivity"),
        (get_args(package.Visibility), Record, "chk_records_visibility"),
        (get_args(column_types.ContactRole), RecordContact, "chk_contact_role"),
        (get_args(column_types.KeywordType), RecordKeyword, "chk_keyword_type"),
        (
            get_args(column_types.DistributionType),
            RecordDistribution,
            "chk_distribution_type",
        ),
        (get_args(column_types.SemanticRole), AttributeMetadata, "chk_semantic_role"),
        (get_args(column_types.DomainType), AttributeMetadata, "chk_domain_type"),
        (
            ("vector_geolens", "raster_geolens", "geojson"),
            MapLayer,
            "chk_map_layers_layer_type",
        ),
        (
            ("image/svg+xml", "image/png"),
            MapIconAsset,
            "chk_map_icon_assets_media_type",
        ),
    ],
)
def test_closed_lists_match_the_catalog_constraints(values, table, constraint):
    assert set(values) == _constraint_values(table, constraint)


def test_every_dataset_record_type_has_a_package_kind():
    assert set(package._DATASET_KINDS) == set(DATASET_RECORD_TYPES)


# Values PostgreSQL would refuse, and guards on the way in

UPPER = "ABCDEF00-0000-4000-8000-000000000020"
TOO_MANY_LINEAGE = [{"instance_id": INSTANCE, "id": _id(n)} for n in range(101)]


@pytest.mark.parametrize(
    ("edit", "path", "where"),
    [
        (_set(V, "record_id", UPPER), V, "/record_id"),
        (_set(V, "table", "sequence", 2**63), V, "/table/sequence"),
        (_set(V, "table", "rows", 2**63), V, "/table/rows"),
        (_set(R, "raster", "width", 2**31), R, "/raster/width"),
        (_set(V, "table", "srid", 0), V, "/table/srid"),
        (
            _set(V, "table", "geometry_type", "; drop table x"),
            V,
            "/table/geometry_type",
        ),
        (_set(V, "table", "geometry_type", "poınt"), V, "/table/geometry_type"),
        (
            _set(V, "record", "contacts", 0, "role", "boss"),
            V,
            "/record/contacts/0/role",
        ),
        (
            _set(V, "record", "keywords", 0, "keyword_type", "x"),
            V,
            "/record/keywords/0/keyword_type",
        ),
        (_set(V, "serving", "source_format", "x"), V, "/serving/source_format"),
        (_set(V, "attributes", 0, "domain_type", "x"), V, "/attributes/0/domain_type"),
        (
            _set(V, "attributes", 0, "semantic_role", "x"),
            V,
            "/attributes/0/semantic_role",
        ),
        (_set(V, "record", "temporal_end", "2019-12-31"), V, "/record"),
        (_set(V, "lineage", TOO_MANY_LINEAGE), V, "/lineage"),
        (_set(M, "mosaic", "members", [RASTER, RASTER]), M, "/mosaic/members"),
        (
            _set("objects/collections.json", "collections", 0, "members", [VECTOR] * 2),
            "objects/collections.json",
            "/collections/0/members",
        ),
        (
            _set("objects/relationships.json", "relationships", 0, "matched", 2**63),
            "objects/relationships.json",
            "/relationships/0/matched",
        ),
    ],
)
def test_values_postgresql_would_refuse_are_invalid(edit, path, where):
    assert _object_refusal(edit) == ("invalid", path, where)


def test_two_primary_distributions_are_invalid():
    def edit(objects):
        distributions = objects[V]["record"]["distributions"]
        distributions[0]["is_primary"] = True
        distributions.append({**distributions[0], "url": "https://example.org/b"})

    assert _object_refusal(edit) == ("invalid", V, "/record")


@pytest.mark.parametrize("name", ["ctid", "xmin", "xmax", "cmin", "cmax", "tableoid"])
def test_system_column_names_fail(name):
    error = _refusal(lambda: _parse_vector(_with_column(name)))
    assert (error.code, error.where) == ("invalid", "/table/columns/3/name")


@pytest.mark.parametrize("code", [True, 0, -4326, "4326", 4326.0])
def test_table_epsg_requires_a_positive_integer(code):
    assert _object_refusal(_set(V, "table", "epsg", code)) == (
        "invalid",
        V,
        "/table/epsg",
    )


def test_table_epsg_is_optional_and_separate_from_the_srid():
    def omit_epsg(objects):
        del objects[V]["table"]["epsg"]

    for files in (_package(omit_epsg), _package(_set(V, "table", "epsg", None))):
        dataset, _ = _parse_vector(files)
        assert dataset.table.epsg is None
        assert "epsg" not in json.loads(dump(dataset))["table"]
    files = _package(_set(V, "table", "epsg", 4326))
    dataset, unknown = _parse_vector(files)
    assert unknown == []
    assert dataset.table.srid == 2263
    assert dataset.table.epsg == 4326
    assert dump(dataset) == files[V]


def test_a_geometry_type_passes_in_any_case():
    assert _problems(_package(_set(V, "table", "geometry_type", "point"))) == set()


def test_a_geometry_type_comes_back_in_the_spelling_the_table_accepts():
    assert column_types.check_geometry_type("MultiPolygon") == "MULTIPOLYGON"


def test_a_table_holds_at_most_1597_columns():
    def columns(count: int):
        return [
            {"name": f"c{n}", "type": "text", "nullable": True} for n in range(count)
        ]

    _parse_vector(_package(_set(V, "table", "columns", columns(1597))))
    error = _refusal(
        lambda: _parse_vector(_package(_set(V, "table", "columns", columns(1598))))
    )
    assert (error.code, error.where) == ("invalid", "/table/columns")


@pytest.mark.parametrize(
    ("field", "value", "where"),
    [
        ("format_version", "01.0", "/format_version"),
        ("format_version", "1.00", "/format_version"),
        ("created_at", "1700000000", "/created_at"),
        ("created_at", "0001-01-01T00:00:00+14:00", "/created_at"),
        ("created_at", 1700000000, "/created_at"),
    ],
)
def test_manifest_versions_and_times_are_strict(field, value, where):
    assert _manifest_refusal(lambda m: m.update({field: value})) == ("invalid", where)


def test_the_files_list_entries_are_strict():
    def edit_manifest(manifest):
        manifest["files"][0]["size"] = "100"

    assert _manifest_refusal(edit_manifest) == ("invalid", "/files/11/size")


def test_a_repeated_role_is_invalid():
    def edit_manifest(manifest):
        manifest["files"][1]["roles"] = ["original", "original"]

    assert _manifest_refusal(edit_manifest) == ("invalid", "/files/12/roles")


def test_the_files_list_has_an_entry_limit():
    entry = {"path": "report.json", "roles": ["report"], "size": 0, "sha256": "0" * 64}

    def edit_manifest(manifest):
        manifest["files"] = [entry] * (MAX_FILES + 1)

    assert _manifest_refusal(edit_manifest) == ("invalid", "/files")


def test_a_listed_object_that_was_not_parsed_is_missing():
    manifest, objects = _load(_package())
    del objects[MAP_FILE]
    problems = {(e.code, e.where) for e in check_package(manifest, objects)}
    assert ("missing_reference", "/files/8") in problems


def test_a_parsed_object_that_is_not_listed_is_missing():
    manifest, objects = _load(_package())
    manifest.files = [e for e in manifest.files if e.path != MAP_FILE]
    problems = {(e.code, e.where) for e in check_package(manifest, objects)}
    assert ("missing_reference", "/files") in problems


@pytest.mark.parametrize(
    ("path", "roles"),
    [(f"data/{VECTOR}.parquet", ["features"]), (MAP_FILE, ["original"])],
)
def test_parse_object_takes_only_object_files(path, roles):
    manifest, _ = _load(_package())
    entry = manifest.files[0].model_copy(update={"path": path, "roles": roles})
    error = _refusal(lambda: parse_object(entry, b"{}", manifest))
    assert error.code == "wrong_role"


def test_parse_object_has_a_size_limit():
    manifest, _ = _load(_package())
    entry = next(entry for entry in manifest.files if entry.path == MAP_FILE)
    data = b" " * (MAX_OBJECT_BYTES + 1)
    assert _refusal(lambda: parse_object(entry, data, manifest)).code == "too_large"


# Unknown fields in a newer minor


def test_an_unknown_field_shows_only_a_plain_name():
    def edit_manifest(manifest):
        manifest["format_version"] = "1.1"
        manifest["counts"][MARKER + "\n\x1b[2J"] = 1
        manifest["counts"]["plain_name"] = 1

    _, unknown = parse_manifest(_package(edit_manifest=edit_manifest)["workspace.json"])
    assert sorted(unknown) == [
        "workspace.json#/counts/*",
        "workspace.json#/counts/plain_name",
    ]


def test_unknown_fields_are_listed_up_to_100():
    def edit_manifest(manifest):
        manifest["format_version"] = "1.1"
        manifest.update({f"later_{n}": n for n in range(250)})

    _, unknown = parse_manifest(_package(edit_manifest=edit_manifest)["workspace.json"])
    assert len(unknown) == 101
    assert unknown[-1] == "workspace.json: 150 more"


# Memory across a whole object and a whole package


def test_missing_fields_around_a_long_list_stay_small():
    data = b'{"record":{"distributions":[{"x":[' + b"{}," * 130_000 + b"{}]}]}}"
    assert len(data) < 400_000
    manifest, _ = _load(_package())
    entry = next(entry for entry in manifest.files if entry.path == V)
    tracemalloc.start()
    try:
        error = _refusal(lambda: parse_object(entry, data, manifest))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert error.code == "invalid"
    # About 9 MB; validating the bytes instead copies the list into each
    # missing-field error, at every level, and passes 300 MB.
    assert peak < 64 * 1024 * 1024


def test_parsed_objects_carry_their_value_count():
    files = _package()
    _, objects = _load(files)
    counts = {path: obj._values for path, obj in objects.items()}
    assert counts[V] == sum(files[V].count(c) for c in (b",", b"[", b"{"))
    check_package_values(objects.values())
    objects[V]._values += MAX_PACKAGE_VALUES - sum(counts.values()) + 1
    error = _refusal(lambda: check_package_values(objects.values()))
    assert (error.code, error.where) == ("too_large", "/files")


# Strict values from the parsed tree


@pytest.mark.parametrize(
    ("edit", "path", "where"),
    [
        (
            _set(MAP_FILE, "camera", "center_lng", 10**400),
            MAP_FILE,
            "/camera/center_lng",
        ),
        (_set(MAP_FILE, "layers", 0, "opacity", True), MAP_FILE, "/layers/0/opacity"),
        (_set(MAP_FILE, "layers", 0, "opacity", "1"), MAP_FILE, "/layers/0/opacity"),
        (_set(MAP_FILE, "layers", 0, "visible", 1), MAP_FILE, "/layers/0/visible"),
        (
            _set(MAP_FILE, "layers", 0, "sort_order", 1.0),
            MAP_FILE,
            "/layers/0/sort_order",
        ),
        (
            _set(MAP_FILE, "layers", 0, "sort_order", "1"),
            MAP_FILE,
            "/layers/0/sort_order",
        ),
        (
            _set(MAP_FILE, "layers", 0, "sort_order", False),
            MAP_FILE,
            "/layers/0/sort_order",
        ),
        (
            _set(MAP_FILE, "layers", 0, "dataset_id", 10),
            MAP_FILE,
            "/layers/0/dataset_id",
        ),
        (
            _set(MAP_FILE, "layers", 0, "dataset_id", VECTOR.replace("-", "")),
            MAP_FILE,
            "/layers/0/dataset_id",
        ),
        (_set(V, "record", "temporal_start", "2020-1-1"), V, "/record/temporal_start"),
        (_set(V, "record", "temporal_start", 20200101), V, "/record/temporal_start"),
        (_set(V, "record", "temporal_start", "20200101"), V, "/record/temporal_start"),
        (
            _set(V, "record", "temporal_start", "2020-02-30"),
            V,
            "/record/temporal_start",
        ),
    ],
)
def test_the_parsed_tree_is_validated_strictly(edit, path, where):
    assert _object_refusal(edit) == ("invalid", path, where)


def test_an_integer_is_taken_where_a_float_goes():
    assert _problems(_package(_set(MAP_FILE, "layers", 0, "opacity", 1))) == set()


def test_a_map_centre_is_finite():
    with pytest.raises(ValidationError):
        package.Camera.model_validate(
            {
                "center_lng": float("inf"),
                "center_lat": 0.0,
                "zoom": None,
                "bearing": 0.0,
                "pitch": 0.0,
            }
        )


def test_a_report_entry_name_may_be_as_long_as_a_map_name():
    def edit(objects):
        objects["report.json"]["entries"][0]["name"] = "n" * 5000

    assert _problems(_package(edit)) == set()


def test_a_published_scene_names_a_map_too():
    def edit(objects):
        objects[STORY_FILE]["published"] = {
            "chapters": [{"scene": {"map_id": MISSING}}]
        }

    assert _problems(_package(edit)) == {
        ("missing_reference", STORY_FILE, "/published/chapters/0/scene/map_id")
    }


@pytest.mark.parametrize("name", ["a\x00b", "a\ud800"])
def test_check_column_name_refuses_nul_and_lone_surrogates(name):
    with pytest.raises(ValueError):
        column_types.check_column_name(name)
