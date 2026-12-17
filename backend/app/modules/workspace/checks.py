"""A parsed workspace package's parts checked against each other."""

import re
from collections.abc import Iterator, Mapping
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from app.core.record_types import is_raster_family

from app.modules.workspace.package import (
    _DATASET_KINDS,
    _FILE_ROLES,
    _FOLDER_OF,
    _FOLDERS,
    _OBJECT_MODELS,
    _UUID,
    MANIFEST_PATH,
    CollectionsFile,
    DatasetObject,
    GroupsFile,
    IconsFile,
    Manifest,
    MapObject,
    PackageError,
    RelationshipsFile,
    StoryObject,
    UsersFile,
    _listed,
    _models,
    _pointer,
    _problem,
    _Ref,
)


def _as_uuid(value: Any) -> UUID | None:
    return (
        UUID(value) if isinstance(value, str) and re.fullmatch(_UUID, value) else None
    )


def _references(obj: BaseModel) -> Iterator[tuple[str, Any, _Ref]]:
    """Each marked field value inside ``obj``, and the ids its plain JSON names."""
    for where, model in _models(obj):
        for name, info in type(model).model_fields.items():
            ref = next((m for m in info.metadata if isinstance(m, _Ref)), None)
            value = getattr(model, name)
            if ref is None or value is None:
                continue
            for index, item in enumerate(value if isinstance(value, list) else [value]):
                tail = (name, index) if isinstance(value, list) else (name,)
                yield _pointer((*where, *tail)), item, ref
    if isinstance(obj, MapObject) and obj.terrain:
        source = obj.terrain.get("source_dataset_id")
        if source is not None:
            ref = _Ref("terrain", left_out=True)
            yield "/terrain/source_dataset_id", _as_uuid(source), ref
    documents = ("draft", "published") if isinstance(obj, StoryObject) else ()
    for name in documents:
        chapters = (getattr(obj, name) or {}).get("chapters")
        for index, chapter in enumerate(chapters if isinstance(chapters, list) else ()):
            scene = chapter.get("scene") if isinstance(chapter, dict) else None
            if isinstance(scene, dict) and "map_id" in scene:
                where = f"/{name}/chapters/{index}/scene/map_id"
                yield where, _as_uuid(scene["map_id"]), _Ref("maps", left_out=True)


class _Check:
    def __init__(self, manifest: Manifest, objects: Mapping[str, BaseModel]):
        self.manifest = manifest
        self.objects = objects
        self.errors: list[PackageError] = []
        self.entries = {entry.path: entry for entry in manifest.files}

    def fail(self, code: str, where: str, path: str = MANIFEST_PATH) -> None:
        self.errors.append(_problem(code, where, path))

    def of[M: BaseModel](self, model: type[M]) -> list[M]:
        return [obj for obj in self.objects.values() if isinstance(obj, model)]

    def files(self) -> None:
        for index, (path, kind) in enumerate(_listed(self.manifest).items()):
            if kind in _OBJECT_MODELS and path not in self.objects:
                self.fail("missing_reference", f"/files/{index}")
            if kind == "features":
                dataset = self.objects.get(f"objects/datasets/{path[5:41]}.json")
                table = getattr(dataset, "table", None)
                if table is None:
                    self.fail("missing_reference", f"/files/{index}")
                elif self.entries[path].rows != table.rows:
                    self.fail("count_mismatch", f"/files/{index}/rows")
        if any(path not in self.entries for path in self.objects):
            self.fail("missing_reference", "/files")

    def references(self, left_out: frozenset[UUID]) -> None:
        datasets = self.of(DatasetObject)
        self.left_out = left_out
        self.records = {dataset.record_id: dataset for dataset in datasets}
        kinds = {dataset.id: dataset.kind for dataset in datasets}
        maps = {map_.id for map_ in self.of(MapObject)}
        # The report only excuses an object the package doesn't hold.
        self.held = set(kinds) | maps
        self.targets: dict[str, set[Any]] = {
            "users": {f"u:{u.id}" for file in self.of(UsersFile) for u in file.users},
            "groups": {f"g:{g.id}" for f in self.of(GroupsFile) for g in f.groups},
            "icons": {icon.id for file in self.of(IconsFile) for icon in file.icons},
            "datasets": set(kinds),
            # Mosaics are built from rasters only; terrain also takes a mosaic.
            "rasters": {id_ for id_, kind in kinds.items() if kind == "raster_dataset"},
            "terrain": {id_ for id_, kind in kinds.items() if is_raster_family(kind)},
            "records": set(self.records),
            "maps": maps,
            "own": set(),
        }
        for path, obj in self.objects.items():
            self.object(path, obj)
            for where, value, ref in _references(obj):
                self.reference(path, obj, where, value, ref)

    def object(self, path: str, obj: BaseModel) -> None:
        folder = _FOLDER_OF.get(type(obj))
        if folder in _FOLDERS and path != f"objects/{folder}/{getattr(obj, 'id')}.json":
            self.fail("invalid", "/id", path)
        if isinstance(obj, DatasetObject):
            self.dataset(path, obj)
        if isinstance(obj, StoryObject) and obj.cover_image_id is not None:
            if obj.cover_image_id not in {image.id for image in obj.images}:
                self.fail("missing_reference", "/cover_image_id", path)
        for index, link in enumerate(getattr(obj, "relationships", ())):
            for end in ("source", "target"):
                dataset = self.records.get(getattr(link, f"{end}_record_id"))
                table = dataset.table if dataset else None
                names = {c.name for c in table.columns} | {table.key} if table else ()
                if dataset and getattr(link, f"{end}_column") not in names:
                    where = f"/relationships/{index}/{end}_column"
                    self.fail("missing_reference", where, path)

    def dataset(self, path: str, dataset: DatasetObject) -> None:
        _, role, needs, allows = _DATASET_KINDS[dataset.kind]
        for part in ("table", "raster", "mosaic"):
            present = getattr(dataset, part) is not None
            if part in needs and not present or present and part not in allows:
                self.fail("wrong_kind", f"/{part}", path)
        remote = dataset.raster is not None and dataset.raster.remote_url
        if role is not None and dataset.files.data is None and not remote:
            self.fail("wrong_kind", "/files/data", path)
        if (
            dataset.table is not None
            and f"data/{dataset.id}.parquet" not in self.entries
        ):
            self.fail("missing_reference", "/table", path)

    def reference(self, path: str, obj: Any, where: str, value: Any, ref: _Ref) -> None:
        if ref.kind == "own":
            if value in self.targets["own"]:
                self.fail("duplicate", where, path)
            self.targets["own"].add(value)
        elif ref.kind == "data" or ref.kind in _FILE_ROLES:
            role = _DATASET_KINDS[obj.kind][1] if ref.kind == "data" else ref.kind
            entry = self.entries.get(value)
            if entry is None:
                self.fail("missing_reference", where, path)
            elif role not in entry.roles:
                self.fail("wrong_role", where, path)
        elif value not in self.targets[ref.kind]:
            if not (ref.left_out and value in self.left_out and value not in self.held):
                self.fail("missing_reference", where, path)

    def summary(self) -> None:
        datasets = self.of(DatasetObject)
        actual = {
            "datasets": len(datasets),
            "maps": len(self.of(MapObject)),
            "stories": len(self.of(StoryObject)),
            "collections": sum(len(f.collections) for f in self.of(CollectionsFile)),
            "relationships": sum(
                len(f.relationships) for f in self.of(RelationshipsFile)
            ),
        }
        for name, count in actual.items():
            if getattr(self.manifest.counts, name) != count:
                self.fail("count_mismatch", f"/counts/{name}")
        kinds = sorted({_DATASET_KINDS[dataset.kind][0] for dataset in datasets})
        if sorted(self.manifest.requires) != kinds:
            self.fail("count_mismatch", "/requires")


def check_package(
    manifest: Manifest,
    objects: Mapping[str, BaseModel],
    *,
    left_out: frozenset[UUID] = frozenset(),
) -> list[PackageError]:
    """Every problem across a parsed package; ``objects`` is keyed by file path.

    A problem in the file list alone ends the check with that one problem.
    ``left_out`` comes from the package's own report, so it only excuses a
    missing scene map, terrain source or mosaic member, and never makes an id
    resolve. The report names a left-out dataset by its dataset id. A
    relationship end is a record id, so the report doesn't excuse one; the
    exporter drops those relationships.
    """
    check = _Check(manifest, objects)
    try:
        check.files()
    except PackageError as exc:
        return [exc]
    check.references(left_out)
    check.summary()
    return check.errors
