"""The workspace package format, and the checks an importer runs on each file of
a package it can't trust; ``checks`` compares the files with each other.
``workspace.json`` lists every other file with its size and SHA-256, and its own
SHA-256 is the package id. Errors never repeat a value from it.
"""

import codecs
import hashlib
import json
import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import cache
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    FiniteFloat,
    JsonValue,
    PrivateAttr,
    ValidationError,
    model_validator,
)

from app.modules.workspace import column_types as pg

FORMAT = "geolens-workspace"
FORMAT_VERSION = "1.0"
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_OBJECT_BYTES = 10 * 1024 * 1024
MAX_OBJECTS_BYTES = 128 * 1024 * 1024
MAX_VALUES = 2_500_000
MAX_PACKAGE_VALUES = 8_000_000
MAX_DEPTH = 64
MAX_FILES = 200_000

MANIFEST_PATH = "workspace.json"
_VERSION = re.compile(r"(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})")
_MAJOR, _MINOR = (int(part) for part in FORMAT_VERSION.split("."))


class PackageError(ValueError):
    """A refusal: a stable ``code``, the file's ``path`` and a JSON pointer ``where``."""

    def __init__(self, code: str, message: str, *, path: str = "", where: str = ""):
        super().__init__(message)
        self.code, self.path, self.where = code, path, where

    def __str__(self) -> str:
        location = f"{self.path}#{self.where}" if self.where else self.path
        return f"{self.code} at {location or 'the package'}: {self.args[0]}"


_BAD_TEXT = re.compile("[\x00\ud800-\udfff]")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise PackageError("not_json", "an object repeats a key")
    return result


def _constant(_text: str) -> None:
    raise PackageError("not_json", "NaN and Infinity aren't JSON numbers")


def _float(text: str) -> float:
    # 1e999 arrives here as a float, not as the Infinity constant.
    if math.isinf(value := float(text)):
        raise PackageError("not_json", "a number is too large for a double")
    return value


def _values(data: bytes) -> int:
    # An upper bound on the values in a JSON text, counted without parsing it.
    return data.count(b",") + data.count(b"[") + data.count(b"{")


def read_json(data: bytes, *, path: str, limit: int) -> Any:
    """Parse one package file, refusing what PostgreSQL or a strict reader can't hold."""
    if len(data) > limit:
        raise PackageError("too_large", f"the file is over {limit} bytes", path=path)
    # Counted before parsing, since a parsed value takes many times its text and
    # a validation error can copy the whole object it sits in.
    if _values(data) > MAX_VALUES:
        message = f"the file holds over {MAX_VALUES} values"
        raise PackageError("too_large", message, path=path)
    if data.startswith(codecs.BOM_UTF8):
        raise PackageError("bad_text", "the file starts with a BOM", path=path)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise PackageError("bad_text", "the file isn't UTF-8", path=path) from None
    hooks = {"parse_constant": _constant, "parse_float": _float}
    try:
        value = json.loads(text, object_pairs_hook=_object, **hooks)
    except RecursionError:
        raise PackageError("too_deep", "the file nests too deeply", path=path) from None
    except PackageError as exc:
        raise PackageError(exc.code, exc.args[0], path=path) from None
    except ValueError:
        # Not the decoder's message, which can quote the document.
        raise PackageError("not_json", "the file isn't JSON", path=path) from None
    _check_tree(value, path)
    return value


def _check_tree(value: Any, path: str) -> None:
    # A loop over iterators, not children: no recursion, and a long list is one
    # stack entry. The pointer is built only for a refusal.
    stack: list[Iterator[tuple[Any, Any]]] = [iter([(None, value)])]
    keys: list[Any] = []
    while stack:
        if (pair := next(stack[-1], None)) is None:
            stack.pop()
            if keys:
                keys.pop()
            continue
        key, node = pair
        bad = isinstance(node, str) and _BAD_TEXT.search(node)
        if not bad and isinstance(node, dict):
            bad = any(_BAD_TEXT.search(name) for name in node)
        if bad:
            message = "a key or string holds NUL or a lone surrogate"
            where = _pointer((*keys, key)[1:])
            raise PackageError("bad_text", message, path=path, where=where)
        if not isinstance(node, dict | list):
            continue
        if len(stack) > MAX_DEPTH:
            message = f"the file nests deeper than {MAX_DEPTH} levels"
            raise PackageError("too_deep", message, path=path)
        stack.append(iter(node.items() if isinstance(node, dict) else enumerate(node)))
        keys.append(key)


def dump(model: BaseModel) -> bytes:
    """The only writer of package JSON: sorted keys, compact, UTF-8, no NaN."""
    options = {"sort_keys": True, "separators": (",", ":"), "ensure_ascii": False}
    return json.dumps(
        model.model_dump(mode="json"), allow_nan=False, **options
    ).encode()


def package_id(data: bytes) -> str:
    """The package id: the SHA-256 of the exact ``workspace.json`` bytes."""
    return hashlib.sha256(data).hexdigest()


_PLAIN_NAME = re.compile("[A-Za-z0-9_]{1,64}")


def _pointer(parts: Iterable[Any], *, keep_names: bool = False) -> str:
    # A key that isn't a schema field may be data, such as a value label's
    # code, so it shows as "*". An unknown field shows if it is a plain name.
    segments = []
    for part in parts:
        plain = keep_names and isinstance(part, str) and _PLAIN_NAME.fullmatch(part)
        if isinstance(part, str) and not plain and part not in _field_names():
            part = "*"
        segments.append("/" + str(part).replace("~", "~0").replace("/", "~1"))
    return "".join(segments)


_LIST_FILES = ("users", "groups", "collections", "relationships", "icons")
_FOLDERS = ("datasets", "maps", "stories")
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_SHA256 = "[0-9a-f]{64}"
_PATH_KINDS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(pattern))
    for kind, pattern in (
        ("manifest", r"workspace\.json"),
        ("report", r"report\.json"),
        *((name, rf"objects/{name}\.json") for name in _LIST_FILES),
        *((name, rf"objects/{name}/{_UUID}\.json") for name in _FOLDERS),
        ("features", rf"data/{_UUID}\.parquet"),
        ("file", rf"files/{_SHA256}"),
    )
)


def check_path(path: str) -> str:
    """The kind of file at ``path``; ``bad_path`` for any other path."""
    for kind, pattern in _PATH_KINDS:
        if pattern.fullmatch(path):
            return kind
    raise PackageError("bad_path", "the path isn't one a package may hold")


@dataclass(frozen=True)
class _Ref:
    """Field metadata: the value names an object of ``kind`` in the package.

    ``own`` marks an id the object defines; a file role, a file listed with it;
    ``data``, a file with the role the dataset's kind needs. With ``left_out``,
    an id the report lists may stand in for a missing one.
    """

    kind: str
    left_out: bool = False


def _lowercase_uuid(value: Any) -> Any:
    if isinstance(value, str) and not re.fullmatch(_UUID, value):
        raise ValueError("must be a lowercase UUID with hyphens")
    return UUID(value) if isinstance(value, str) else value


def _timestamp(value: Any) -> datetime:
    # Parsed here: Pydantic would take a string of digits as seconds, and a time
    # near year 1 or 9999 can have no UTC value in Python.
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            parsed.astimezone(UTC)
            return parsed
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError("must be an ISO 8601 time with an offset and a UTC value")


def _date(value: Any) -> date:
    if isinstance(value, str) and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError("must be an ISO 8601 date")


def _unique(items: list[Any]) -> list[Any]:
    if len(set(items)) != len(items):
        raise ValueError("an entry repeats")
    return items


Id = Annotated[UUID, BeforeValidator(_lowercase_uuid)]
NewId = Annotated[Id, _Ref("own")]
UserRefId = Annotated[str, Field(pattern=f"^u:{_UUID}$")]
GroupRefId = Annotated[str, Field(pattern=f"^g:{_UUID}$")]
Owner = Annotated[UserRefId | None, _Ref("users")]
FilePath = Annotated[str, Field(pattern=f"^files/{_SHA256}$")]
Json = dict[str, JsonValue]
Word = Annotated[str, Field(pattern="^[a-z][a-z0-9_]{0,63}$")]
Language = Annotated[
    str, Field(max_length=35, pattern="^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
]
Int32 = Annotated[int, Field(ge=0, le=2**31 - 1)]
Int64 = Annotated[int, Field(ge=0, le=2**63 - 1)]
Day = Annotated[date, BeforeValidator(_date)]
Timestamp = Annotated[AwareDatetime, BeforeValidator(_timestamp)]
Unique = AfterValidator(_unique)
Visibility = Literal["private", "internal", "restricted", "public"]
Requirement = Literal["vector", "raster", "tileset", "pointcloud"]
# fmt: off
Role = Literal["object", "features", "raster", "tileset", "pointcloud", "original",
               "story_image", "icon", "report"]
# fmt: on
# Limits for text the server stores as ``text``: other writers than the save
# schemas fill those columns, and MAX_OBJECT_BYTES bounds the file anyway.
_LONG = 100_000


def _text(max_length: int, *, min_length: int = 0) -> Any:
    return Field(min_length=min_length, max_length=max_length)


def _many() -> Any:
    # Stop at the first bad entry: each error can hold a copy of its input.
    return Field(max_length=MAX_FILES, fail_fast=True)


def _absent_when_none(**constraints: Any) -> Any:
    return Field(default=None, exclude_if=lambda value: value is None, **constraints)


class _Model(BaseModel):
    # Unknown fields are kept so the version rule can list or refuse them.
    model_config = ConfigDict(extra="allow")
    _values: int = PrivateAttr(default=0)


class LineageEntry(_Model):
    instance_id: Id  # an opaque id of the source workspace
    id: Id


Lineage = Annotated[list[LineageEntry], Field(max_length=100)]


class Intended(_Model):
    """The sharing an object had at the source; an import stores it and applies none."""

    visibility: Visibility
    record_status: str | None = _text(20)
    groups: Annotated[list[GroupRefId], _Ref("groups"), Unique] = Field(max_length=100)
    roles: list[Annotated[str, _text(50, min_length=1)]] = Field(max_length=100)


class Authorship(_Model):
    """Who made and last changed an object, and when, as text for the report."""

    created_by: str | None = _text(150)
    updated_by: str | None = _text(150)
    created_at: str | None = _text(64)
    updated_at: str | None = _text(64)
    published_at: str | None = _text(64)


class Generator(_Model):
    geolens: str = _text(50, min_length=1)
    postgis: str | None = _text(50)


class Source(_Model):
    instance_id: Id  # an opaque id of the source workspace
    url: str | None = _text(2000)


class ScopeAll(_Model):
    all: Literal[True]


class ScopeSome(_Model):
    datasets: list[Id] = _many()
    maps: list[Id] = _many()
    stories: list[Id] = _many()


class Counts(_Model):
    datasets: Int64
    maps: Int64
    stories: Int64
    collections: Int64
    relationships: Int64


class FileEntry(_Model):
    path: str = _text(80)
    roles: Annotated[list[Role], Unique] = Field(min_length=1, max_length=4)
    size: Int64
    sha256: str = Field(pattern=f"^{_SHA256}$")
    rows: Int64 | None = _absent_when_none()

    @model_validator(mode="after")
    def _check(self) -> "FileEntry":
        if (self.rows is not None) != ("features" in self.roles):
            raise ValueError("rows goes with the features role, and only with it")
        if self.path.startswith("files/") and self.path != f"files/{self.sha256}":
            raise ValueError("a files/ entry is named by its sha256")
        return self


class Manifest(_Model):
    format: Literal["geolens-workspace"]
    format_version: str = Field(pattern=f"^{_VERSION.pattern}$")
    created_at: Timestamp
    generator: Generator
    source: Source
    snapshot_at: Timestamp
    scope: ScopeAll | ScopeSome
    counts: Counts
    requires: list[Requirement] = Field(max_length=4)
    files: list[FileEntry] = _many()


class UserRef(_Model):
    id: NewId
    username: str = _text(150, min_length=1)
    email_hint: str | None = _text(255)


class GroupRef(_Model):
    id: NewId
    name: str = _text(255, min_length=1)
    members: Annotated[list[UserRefId], _Ref("users"), Unique] = _many()


class CollectionObject(_Model):
    id: NewId
    name: str = _text(_LONG)
    description: str | None = _text(_LONG)
    owner: Owner
    members: Annotated[list[Id], _Ref("datasets"), Unique] = _many()
    authorship: Authorship
    lineage: Lineage


class RelationshipObject(_Model):
    id: NewId
    source_record_id: Annotated[Id, _Ref("records")]
    target_record_id: Annotated[Id, _Ref("records")]
    source_column: str = _text(100, min_length=1)
    target_column: str = _text(100, min_length=1)
    type: str = _text(20, min_length=1)
    label: str | None = _text(200)
    matched: Int64
    unmatched: Int64
    lineage: Lineage


class IconObject(_Model):
    id: NewId
    name: str = _text(255, min_length=1)
    slug: str = _text(255, min_length=1)
    media_type: Literal["image/svg+xml", "image/png"]
    file: Annotated[FilePath, _Ref("icon")]
    lineage: Lineage


# Each server-wide object file holds one list under one key.
class UsersFile(_Model):
    users: list[UserRef] = _many()


class GroupsFile(_Model):
    groups: list[GroupRef] = _many()


class CollectionsFile(_Model):
    collections: list[CollectionObject] = _many()


class RelationshipsFile(_Model):
    relationships: list[RelationshipObject] = _many()


class IconsFile(_Model):
    icons: list[IconObject] = _many()


class Column(_Model):
    name: Annotated[str, AfterValidator(pg.check_column_name)]
    type: str = _text(200)
    nullable: bool
    # The source's own spelling of a type outside the list; shown, never run.
    source_type: str | None = _absent_when_none(max_length=200)

    @model_validator(mode="after")
    def _check(self) -> "Column":
        if pg.parse_column_type(self.type) is None:
            raise ValueError("type isn't one a package carries")
        if self.source_type is not None and self.type != "text":
            raise ValueError("source_type goes only with type text")
        return self


class TableFacts(_Model):
    srid: int | None = Field(ge=1, le=999_999)
    epsg: int | None = _absent_when_none(strict=True, gt=0)
    geometry_type: Annotated[str, AfterValidator(pg.check_geometry_type)] | None
    dimensions: Literal["XY", "XYZ", "XYM", "XYZM"] | None
    key: Literal["gid"] | None
    key_type: Literal["integer", "bigint"]
    sequence: int | None = Field(ge=-(2**63), le=2**63 - 1)
    # PostgreSQL's limit is 1,600, and gid, geom and geom_4326 count towards it.
    columns: list[Column] = Field(max_length=1597)
    rows: Int64

    @model_validator(mode="after")
    def _check(self) -> "TableFacts":
        names = [column.name for column in self.columns]
        if len(set(names)) != len(names):
            raise ValueError("column names repeat")
        return self


class Contact(_Model):
    role: pg.ContactRole
    name: str | None = _text(_LONG)
    email: str | None = _text(_LONG)
    organization: str | None = _text(_LONG)
    phone: str | None = _text(_LONG)
    extra_json: Json | None
    sort_order: int = Field(ge=0, le=9999)


class Keyword(_Model):
    keyword: str = _text(_LONG)
    vocabulary_uri: str | None = _text(_LONG)
    keyword_type: pg.KeywordType


class Translation(_Model):
    language: Language
    title: str = _text(_LONG)
    summary: str | None = _text(_LONG)


class Distribution(_Model):
    distribution_type: pg.DistributionType
    format: str = _text(50, min_length=1)
    url: str = _text(_LONG)
    title: str | None = _text(_LONG)
    description: str | None = _text(_LONG)
    protocol: str | None = _text(100)
    media_type: str | None = _text(100)
    is_primary: bool


class RecordFacts(_Model):
    title: str = _text(_LONG)
    summary: str | None = _text(_LONG)
    license: str | None = _text(_LONG)
    attribution: str | None = _text(_LONG)
    source_organization: str | None = _text(_LONG)
    owner_org: str | None = _text(_LONG)
    language: Language | None
    temporal_start: Day | None
    temporal_end: Day | None
    lineage_summary: str | None = _text(_LONG)
    update_frequency: pg.UpdateFrequency | None
    usage_constraints: str | None = _text(_LONG)
    access_constraints: str | None = _text(_LONG)
    theme_category: list[Annotated[str, _text(_LONG)]] | None = Field(fail_fast=True)
    sensitivity_classification: pg.Sensitivity | None
    # The server has no cap on these, but a record with over 1,000 of one is
    # hand-crafted, and each entry is a model held in the planning job.
    contacts: list[Contact] = Field(max_length=1000)
    keywords: list[Keyword] = Field(max_length=1000)
    translations: list[Translation] = Field(max_length=1000)
    distributions: list[Distribution] = Field(max_length=1000)  # hand-made only
    # Names a source dataset that may be outside the package.
    derived_from: Json | None

    @model_validator(mode="after")
    def _check(self) -> "RecordFacts":
        start, end = self.temporal_start, self.temporal_end
        if start is not None and end is not None and end < start:
            raise ValueError("temporal_end is before temporal_start")
        if sum(item.is_primary for item in self.distributions) > 1:
            raise ValueError("more than one distribution is primary")
        return self


class AttributeFacts(_Model):
    field: str = _text(_LONG)
    title: str | None = _text(_LONG)
    description: str | None = _text(_LONG)
    units: str | None = _text(_LONG)
    domain_type: pg.DomainType | None
    semantic_role: pg.SemanticRole | None
    example_values: list[JsonValue] | None = Field(max_length=100)
    value_labels: dict[str, Annotated[str, _text(500)]] | None = Field(max_length=5000)
    user_modified_fields: list[Annotated[str, _text(_LONG)]] = Field(max_length=50)


class OriginFacts(_Model):
    """Where the dataset came from. ``origin_uri`` isn't carried: the importer
    builds it from ``ref``."""

    source_url: str | None = _text(2000)
    kind: Literal["upload", "service", "stac", "postgis", "created", "database"] | None
    filename: str | None = _text(500)
    # Checked on import by the origin module's per-kind key allowlist.
    ref: Json | None


class DatasetFiles(_Model):
    data: Annotated[FilePath | None, _Ref("data")]
    original: Annotated[FilePath | None, _Ref("original")]
    original_verified: bool


class MosaicFacts(_Model):
    vrt_type: Literal["mosaic", "band_stack"]
    resolution_strategy: Literal["finest", "coarsest", "average"]
    members: Annotated[list[Id], _Ref("rasters", left_out=True), Unique] = Field(
        min_length=1, max_length=500
    )
    outdated: bool


class RasterFacts(_Model):
    is_dem: bool
    remote_url: str | None = _text(_LONG)
    width: Int32 | None
    height: Int32 | None
    band_count: Int32 | None
    data_type: str | None = _text(30)
    nodata: str | None = _text(_LONG)
    epsg: Int32 | None
    band_info: list[JsonValue] | None


class Retention(_Model):
    column: str = _text(63, min_length=1)
    days: int = Field(ge=1, le=3650)


class ServingFacts(_Model):
    tile_columns: list[Annotated[str, _text(_LONG)]] | None = Field(max_length=1600)
    tile_cache_ttl: Int32 | None
    quality_statement: str | None = _text(_LONG)
    original_srid: int | None = Field(ge=1, le=999_999)
    source_format: pg.SourceFormat | None
    # Reported only: an imported dataset never deletes rows on a schedule.
    retention: Retention | None


class DatasetObject(_Model):
    """``objects/datasets/<id>.json``."""

    id: NewId
    record_id: NewId
    kind: pg.DatasetKind
    owner: Owner
    record: RecordFacts
    table: TableFacts | None
    attributes: list[AttributeFacts] = Field(max_length=1600)
    serving: ServingFacts
    origin: OriginFacts
    files: DatasetFiles
    mosaic: MosaicFacts | None
    raster: RasterFacts | None
    intended: Intended
    authorship: Authorship
    manifest_key: str | None = _text(128)
    lineage: Lineage


class Camera(_Model):
    center_lng: FiniteFloat | None
    center_lat: FiniteFloat | None
    zoom: float | None = Field(ge=0, le=24)
    bearing: float = Field(ge=-180, le=180)
    pitch: float = Field(ge=0, le=85)


class BasemapEntry(_Model):
    id: str = _text(2000, min_length=1)
    name: str = _text(255)
    url: str = _text(2000)


class Basemap(_Model):
    basemap_style: str = _text(2000)
    config: Json | None
    show_labels: bool
    entry: BasemapEntry | None  # the settings entry basemap_style names


class LayerObject(_Model):
    id: NewId
    dataset_id: Annotated[Id, _Ref("datasets")]
    sort_order: int = Field(ge=0, le=32767)
    visible: bool
    opacity: float = Field(ge=0, le=1)
    layer_type: Literal["vector_geolens", "raster_geolens", "geojson"]
    display_name: str | None = _text(_LONG)
    paint: Json
    layout: Json
    filter: list[JsonValue] | None
    label_config: Json | None
    popup_config: Json | None
    style_config: Json | None
    show_in_legend: bool
    icon_ids: Annotated[list[Id], _Ref("icons")] = Field(max_length=100)
    manifest_key: str | None = _text(128)


class MapObject(_Model):
    """``objects/maps/<id>.json``. ``terrain.source_dataset_id`` names a dataset."""

    id: NewId
    owner: Owner
    name: str = _text(_LONG)
    description: str | None = _text(_LONG)
    notes: str | None = _text(_LONG)
    camera: Camera
    basemap: Basemap
    plugins: list[Annotated[str, _text(100)]] | None = Field(max_length=50)
    legend_title: str | None = _text(_LONG)
    terrain: Json | None
    dashboard: Json | None
    bookmarks: list[JsonValue] | None = Field(max_length=100)
    show_attribute_table: bool
    # May name a map outside the package.
    forked_from: Id | None
    layers: list[LayerObject] = Field(max_length=200)
    intended: Intended
    authorship: Authorship
    manifest_key: str | None = _text(128)
    lineage: Lineage


class StoryImage(_Model):
    id: NewId
    file: Annotated[FilePath, _Ref("story_image")]
    width: int = Field(ge=1, le=2**31 - 1)
    height: int = Field(ge=1, le=2**31 - 1)


class StoryObject(_Model):
    """``objects/stories/<id>.json``. Each scene's ``map_id``, in the draft and in
    the published document, names a map."""

    id: NewId
    owner: Owner
    title: str = _text(_LONG)
    summary: str | None = _text(_LONG)
    draft: Json
    cover_image_id: Id | None
    images: list[StoryImage] = Field(max_length=200)
    published: Json | None
    intended: Intended
    authorship: Authorship
    lineage: Lineage


class ReportEntry(_Model):
    kind: Word
    id: Id | None
    name: str = _text(_LONG)
    field: str | None = _text(200)
    code: Word
    count: Int64 | None


class ReportObject(_Model):
    """``report.json``: what the export left out or changed, and why."""

    entries: list[ReportEntry] = _many()


# Keyed by path kind; a server-wide file's kind is also its one key.
_OBJECT_MODELS: dict[str, type[_Model]] = {
    **{next(iter(m.model_fields)): m for m in (UsersFile, GroupsFile, IconsFile)},
    **{next(iter(m.model_fields)): m for m in (CollectionsFile, RelationshipsFile)},
    **dict(zip(_FOLDERS, (DatasetObject, MapObject, StoryObject), strict=True)),
    "report": ReportObject,
}
_FOLDER_OF = {model: folder for folder, model in _OBJECT_MODELS.items()}
_FILE_ROLES = {"raster", "tileset", "pointcloud", "original", "story_image", "icon"}
_ROLES_BY_KIND: dict[str, set[str]] = {
    **{kind: {"object"} for kind in _OBJECT_MODELS},
    "report": {"report"},
    "features": {"features"},
    "file": _FILE_ROLES,
}
# For each dataset kind: what ``requires`` calls it, its data file's role, the
# parts it must carry, and the parts it may carry.
_DATASET_KINDS: dict[str, tuple[str, str | None, set[str], set[str]]] = {
    "vector_dataset": ("vector", None, {"table"}, {"table"}),
    "table": ("vector", None, {"table"}, {"table"}),
    "raster_dataset": ("raster", "raster", {"raster"}, {"raster"}),
    "vrt_dataset": ("raster", None, {"mosaic"}, {"mosaic", "raster"}),
    "tiles3d_dataset": ("tileset", "tileset", set(), set()),
    "pointcloud_dataset": ("pointcloud", "pointcloud", set(), set()),
}


@cache
def _field_names() -> frozenset[str]:
    names: set[str] = set()
    pending: list[type[BaseModel]] = [_Model]
    while pending:
        model = pending.pop()
        names.update(model.model_fields)
        pending.extend(model.__subclasses__())
    return frozenset(names)


def _models(value: Any, where: tuple = ()) -> Iterator[tuple[tuple, BaseModel]]:
    """Every model inside ``value``, with where it sits."""
    if isinstance(value, BaseModel):
        yield where, value
        for name in type(value).model_fields:
            yield from _models(getattr(value, name), (*where, name))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _models(item, (*where, index))


def _minor(raw: Any) -> int:
    version = raw.get("format_version") if isinstance(raw, dict) else None
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    place = {"path": MANIFEST_PATH, "where": "/format_version"}
    if match is None:
        message = "format_version is missing or isn't major.minor"
        raise PackageError("invalid", message, **place)
    if int(match[1]) != _MAJOR:
        message = f"this server reads format version {_MAJOR}.x only"
        raise PackageError("unsupported_version", message, **place)
    return int(match[2])


def _validate[M: BaseModel](model: type[M], raw: Any, path: str) -> M:
    try:
        # The parsed tree, not the bytes: from JSON, Pydantic copies the
        # enclosing object into each missing-field error. Strict mode keeps
        # numbers from being text; ids, dates and times are parsed above.
        return model.model_validate(raw, strict=True)
    except ValidationError as exc:
        error = exc.errors(include_url=False, include_input=False)[0]
        if error["type"] == "missing":
            message = "a required field is missing"
        elif error["type"] == "value_error":
            message = str(error["ctx"]["error"])
        else:
            message = f"the field is invalid ({error['type']})"
        where = _pointer(error["loc"])
        # Not chained: a ValidationError's text repeats the input.
        raise PackageError("invalid", message, path=path, where=where) from None


def _unknown_fields(model: BaseModel, path: str, minor: int) -> list[str]:
    found = [
        (*where, key)
        for where, inner in _models(model)
        for key in inner.model_extra or ()
    ]
    shown = [_pointer(parts, keep_names=True) for parts in found[:100]]
    if found and minor <= _MINOR:
        message = f"a field that format version {_MAJOR}.{minor} doesn't define"
        raise PackageError("unknown_field", message, path=path, where=shown[0])
    more = [f"{path}: {len(found) - 100} more"] if len(found) > 100 else []
    return [f"{path}#{where}" for where in shown] + more


def parse_manifest(data: bytes) -> tuple[Manifest, list[str]]:
    """Parse ``workspace.json`` and check its file list, raising on the first
    problem. The list holds a newer minor's first 100 unknown fields.

    A newer minor may only add optional fields: a role, dataset kind or path
    that this version doesn't know is refused, not listed.
    """
    raw = read_json(data, path=MANIFEST_PATH, limit=MAX_MANIFEST_BYTES)
    minor = _minor(raw)
    manifest = _validate(Manifest, raw, MANIFEST_PATH)
    del raw
    _listed(manifest)
    return manifest, _unknown_fields(manifest, MANIFEST_PATH, minor)


def parse_object(
    entry: FileEntry, data: bytes, manifest: Manifest
) -> tuple[_Model, list[str]]:
    """Parse one JSON file the manifest lists, with the model its path names.
    The result carries its value count for ``check_package_values``."""
    kind = check_path(entry.path)
    model = _OBJECT_MODELS.get(kind)
    if model is None or not _ROLES_BY_KIND[kind] & set(entry.roles):
        raise PackageError("wrong_role", "not an object file", path=entry.path)
    raw = read_json(
        data, path=entry.path, limit=_SIZE_LIMIT.get(kind, MAX_OBJECT_BYTES)
    )
    parsed = _validate(model, raw, entry.path)
    del raw
    parsed._values = _values(data)
    minor = int(manifest.format_version.split(".")[1])
    return parsed, _unknown_fields(parsed, entry.path, minor)


def check_package_values(objects: Iterable[BaseModel]) -> None:
    """Refuse parsed object files and a report that together hold over
    MAX_PACKAGE_VALUES values: the planning job keeps all of them in memory."""
    if sum(getattr(obj, "_values", 0) for obj in objects) > MAX_PACKAGE_VALUES:
        message = f"the object files hold over {MAX_PACKAGE_VALUES} values"
        raise PackageError("too_large", message, path=MANIFEST_PATH, where="/files")


def left_out_ids(report: ReportObject) -> frozenset[UUID]:
    """Every id the report names: the objects the export left out."""
    return frozenset(entry.id for entry in report.entries if entry.id is not None)


_MESSAGES = {
    "bad_path": "the path isn't one the files list may hold",
    "duplicate": "the value is used twice in the package",
    "wrong_role": "the file isn't listed with the role this needs",
    "missing_reference": "this names nothing of the needed kind in the package",
    "count_mismatch": "this doesn't match what the package holds",
    "invalid": "the id inside doesn't match the file name",
    "too_large": "a file, or the object files together, are over the size limit",
    "no_report": "the package doesn't list report.json",
    "wrong_kind": "the dataset's kind needs this part, or doesn't allow it",
}
_SIZE_LIMIT = {
    "report": MAX_MANIFEST_BYTES,
    **dict.fromkeys(_FOLDERS + _LIST_FILES, MAX_OBJECT_BYTES),
}


def _problem(code: str, where: str, path: str = MANIFEST_PATH) -> PackageError:
    return PackageError(code, _MESSAGES[code], path=path, where=where)


def _listed(manifest: Manifest) -> dict[str, str]:
    """Each listed path's kind, after the checks the manifest alone allows."""
    kinds: dict[str, str] = {}
    for index, entry in enumerate(manifest.files):
        where = f"/files/{index}"
        kind = next((k for k, p in _PATH_KINDS if p.fullmatch(entry.path)), "manifest")
        if kind == "manifest" or entry.path in kinds:
            raise _problem("bad_path" if kind == "manifest" else "duplicate", where)
        if not set(entry.roles) <= _ROLES_BY_KIND[kind]:
            raise _problem("wrong_role", f"{where}/roles")
        if entry.size > _SIZE_LIMIT.get(kind, entry.size):
            raise _problem("too_large", f"{where}/size")
        kinds[entry.path] = kind
    sizes = (e.size for e in manifest.files if kinds[e.path] in _SIZE_LIMIT)
    if sum(sizes) > MAX_OBJECTS_BYTES:
        raise _problem("too_large", "/files")
    if "report.json" not in kinds:
        raise _problem("no_report", "/files")
    return kinds
