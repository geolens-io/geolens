"""The package's file list: files the export writes, and stored ones it names.

A stored raster, point cloud, original, icon or story image is listed by
reference under its logical key and streamed at download; only JSON, Parquet
and tileset archives are written under the export's own prefix. Each content
is one entry, so a COG identical to a requested original has both roles.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from app.core.async_io import run_in_thread_draining
from app.core.db.tenant_session import current_tenant_var
from app.core.tenancy import is_multi_tenant
from app.platform.storage.local import LocalStorageProvider
from app.platform.storage.provider import get_storage
from app.platform.storage.raster_relay import is_remote_asset_uri
from app.platform.storage.reap import PrefixDeleteError, delete_prefix
from app.platform.storage.titiler_url import resolve_current_storage_key

if TYPE_CHECKING:
    from app.modules.workspace.export_catalog import Report
    from app.modules.workspace.export_request import Catalog

TABLE_KINDS = ("vector_dataset", "table")
_ARCHIVED = "archived_original:"
_ARCHIVE_HASH_CHARS = 32
_CHUNK = 1024 * 1024
# Storage clocks may differ from the database's.
ORIGINAL_CLOCK_MARGIN = timedelta(minutes=1)
# A tileset archive's entries all carry this date, so an unchanged tileset
# gives the same bytes, and a repeated export can reuse a downloaded copy.
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


class FileGone(Exception):
    """A stored object the snapshot names isn't in storage."""


@dataclass
class PackageFile:
    path: str
    roles: set[str]
    size: int
    sha256: str
    storage_key: str  # a logical key, without a tenant prefix
    rows: int | None = None

    def entry(self) -> dict:
        entry = {
            "path": self.path,
            "roles": sorted(self.roles),
            "size": self.size,
            "sha256": self.sha256,
        }
        if self.rows is not None:
            entry["rows"] = self.rows
        return entry


def export_prefix(export_id: uuid.UUID) -> str:
    """The logical prefix everything an export writes goes under."""
    return f"workspace/exports/{export_id}/"


async def delete_export_prefix(export_id: uuid.UUID) -> None:
    """Delete the files an export wrote under its own storage prefix.

    Any storage failure raises ``PrefixDeleteError``, a failed listing included.
    """
    tenant_id = current_tenant_var.get() if is_multi_tenant() else None
    try:
        await delete_prefix(export_prefix(export_id), tenant_id=tenant_id)
    except PrefixDeleteError:
        raise
    except Exception as exc:  # broad: each storage provider raises its own errors
        raise PrefixDeleteError("could not list the export's files") from exc


def _local_volume(storage: LocalStorageProvider) -> str:
    # The identifier stays outside swept prefixes. Each generated key carries
    # it so old catalogs cannot mistake newer output for an operator file.
    key = resolve_current_storage_key(".geolens-workspace-volume-v1")
    marker = storage._resolve_contained(key, follow_symlinks=False)
    marker.parent.mkdir(parents=True, exist_ok=True)
    if not marker.exists():
        temporary = marker.with_name(f"{marker.name}.{uuid.uuid4().hex}.tmp")
        with temporary.open("xb") as out:
            try:
                out.write((uuid.uuid4().hex + "\n").encode("ascii"))
                out.flush()
                os.fsync(out.fileno())
                with suppress(FileExistsError):
                    os.link(temporary, marker)
            finally:
                temporary.unlink(missing_ok=True)
    directory = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
        fd = os.open(
            marker.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Invalid workspace volume identifier")
            data = source.read(34)
    finally:
        os.close(directory)
    if not re.fullmatch(rb"[0-9a-f]{32}\n", data):
        raise ValueError("Invalid workspace volume identifier")
    return data[:-1].decode("ascii")


def _sha256_file(source: BinaryIO) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    source.seek(0)
    while chunk := source.read(_CHUNK):
        digest.update(chunk)
        size += len(chunk)
    source.seek(0)
    return digest.hexdigest(), size


@dataclass
class Files:
    """The files of one package, in the order they were added."""

    export_id: uuid.UUID
    scratch: Path
    checkpoint: Callable[[], Awaitable[None]]
    entries: dict[str, PackageFile] = field(default_factory=dict)
    _volume: str | None = field(default=None, init=False)

    async def _put(self, path: str, data: BinaryIO | bytes) -> str:
        storage = get_storage()
        key = export_prefix(self.export_id) + path
        if isinstance(storage, LocalStorageProvider):
            if self._volume is None:
                self._volume = await run_in_thread_draining(_local_volume, storage)
            key += f".geolens-v1-{self._volume}"
        await storage.put(resolve_current_storage_key(key), data)
        return key

    def _add(self, file: PackageFile) -> str:
        known = self.entries.get(file.path)
        if known is None:
            self.entries[file.path] = file
        else:
            known.roles |= file.roles
        return file.path

    async def write_bytes(self, path: str, data: bytes, role: str) -> PackageFile:
        """Store ``data`` as the package file ``path`` and list it."""
        await self.checkpoint()
        key = await self._put(path, data)
        file = PackageFile(
            path, {role}, len(data), hashlib.sha256(data).hexdigest(), key
        )
        self._add(file)
        return file

    async def write_local(
        self, local: BinaryIO, *, path: str | None, role: str, rows: int | None = None
    ) -> PackageFile:
        """Store an open scratch file, naming it by content when no path is supplied."""
        await self.checkpoint()
        sha256, size = await run_in_thread_draining(_sha256_file, local)
        path = path or f"files/{sha256}"
        if path not in self.entries:
            key = await self._put(path, local)
            self._add(PackageFile(path, {role}, size, sha256, key, rows))
        else:
            self.entries[path].roles.add(role)
        return self.entries[path]

    async def reference(self, key: str, *, role: str, sha256: str | None = None) -> str:
        """List the stored object at the logical ``key`` and return its path.

        A stored checksum is trusted; otherwise the object is read once to
        hash it. The size comes from storage. Raises ``FileGone``.
        """
        await self.checkpoint()
        storage = get_storage()
        physical = resolve_current_storage_key(key)
        try:
            if sha256 is None:
                sha256, size = await _hash_object(physical)
            else:
                size = await storage.size(physical)
        except FileNotFoundError:
            raise FileGone from None
        return self._add(PackageFile(f"files/{sha256}", {role}, size, sha256, key))

    async def tileset(
        self, entry_key: str, *, expected_bytes: int | None = None
    ) -> str:
        """Archive the tileset whose entry point is ``entry_key`` and list it.

        Stored, not compressed, with sorted names and one fixed date, so the
        same files give the same checksum. The unpacked total catches a
        child that disappeared before storage listed the attempt.
        """
        await self.checkpoint()
        physical_entry = resolve_current_storage_key(entry_key)
        physical = physical_entry.rsplit("/", 1)[0] + "/"
        storage = get_storage()
        names: list[str] = []
        async for page in storage.iter_object_pages(physical):
            names += [entry.key for entry in page]
        if physical_entry not in names:
            raise FileGone
        unpacked_bytes = 0
        with tempfile.TemporaryFile(dir=self.scratch) as local:
            with zipfile.ZipFile(local, "w", zipfile.ZIP_STORED) as archive:
                for key in sorted(names):
                    await self.checkpoint()
                    info = zipfile.ZipInfo(key[len(physical) :], date_time=_ZIP_DATE)
                    info.external_attr = 0o644 << 16
                    with archive.open(info, "w", force_zip64=True) as member:
                        try:
                            async for chunk in storage.get_stream(key):
                                member.write(chunk)
                                unpacked_bytes += len(chunk)
                        except FileNotFoundError:
                            raise FileGone from None
            if expected_bytes is not None and unpacked_bytes != expected_bytes:
                raise FileGone
            return (await self.write_local(local, path=None, role="tileset")).path


async def _hash_object(physical: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    async for chunk in get_storage().get_stream(physical):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


@dataclass(frozen=True)
class Original:
    """A vector dataset's chosen original, or why there is none."""

    path: str | None
    verified: bool
    code: str | None  # the report code, when there is one


async def vector_original(
    files: Files,
    dataset_id: uuid.UUID,
    *,
    file_hash: str | None,
    owed: bool,
    snapshot_at: datetime,
) -> Original:
    """Choose the archived upload under ``originals/<dataset_id>/``.

    No column names it and several uploads can leave one there. With the
    stored ``file_hash`` it is the object whose SHA-256 matches. Without it,
    the only object, or the newest, unverified. Never one stored later than a
    minute before the snapshot, and none while the archive is still owed.
    """
    if owed:
        return Original(None, False, "original_pending")
    await files.checkpoint()
    logical = f"originals/{dataset_id}/"
    physical = resolve_current_storage_key(logical)
    cutoff = snapshot_at - ORIGINAL_CLOCK_MARGIN
    stored = []
    async for page in get_storage().iter_object_pages(physical):
        stored += page
    eligible = sorted(
        (entry for entry in stored if entry.last_modified < cutoff),
        key=lambda entry: entry.last_modified,
        reverse=True,
    )
    newer = len(eligible) < len(stored)
    if file_hash is not None:
        for entry in eligible:
            await files.checkpoint()
            try:
                sha256, _size = await _hash_object(entry.key)
            except FileNotFoundError:
                continue
            if sha256 == file_hash:
                key = logical + entry.key[len(physical) :]
                try:
                    path = await files.reference(key, role="original", sha256=sha256)
                except FileGone:
                    continue
                return Original(path, True, None)
        return Original(
            None, False, "original_too_new" if newer else "original_missing"
        )
    if not eligible:
        return Original(
            None, False, "original_too_new" if newer else "original_missing"
        )
    key = logical + eligible[0].key[len(physical) :]
    try:
        path = await files.reference(key, role="original")
    except FileGone:
        return Original(None, False, "original_missing")
    return Original(path, False, "original_unverified")


async def list_dataset_files(
    files: Files,
    row: Any,
    catalog: Catalog,
    include_originals: bool,
    snapshot_at: datetime,
    report: Report,
) -> dict[str, Any]:
    """List a dataset's stored files and return its ``files`` facts."""
    dataset_id, kind = row["id"], row["record_type"]
    raster = catalog.rasters.get(dataset_id)
    assets = {asset["key"]: asset for asset in catalog.assets.get(dataset_id, ())}
    found: dict[str, Any] = {}
    if kind == "raster_dataset":
        if raster is None:
            raise FileGone
        if is_remote_asset_uri(raster["asset_uri"]):
            found["remote_url"] = raster["asset_uri"]
        else:
            found["data"] = await files.reference(
                raster["asset_uri"], role="raster", sha256=raster["sha256"]
            )
    elif kind == "tiles3d_dataset":
        asset = assets.get("tileset")
        if asset is None:
            raise FileGone
        found["data"] = await files.tileset(
            asset["href"], expected_bytes=asset["size_bytes"]
        )
    elif kind == "pointcloud_dataset":
        if "pointcloud" not in assets:
            raise FileGone
        found["data"] = await files.reference(
            assets["pointcloud"]["href"], role="pointcloud"
        )
    if not include_originals:
        return found
    ref = row["ref"] if isinstance(row["ref"], dict) else {}
    file_hash = ref.get("file_hash") if isinstance(ref.get("file_hash"), str) else None
    if kind in TABLE_KINDS:
        original = await vector_original(
            files,
            dataset_id,
            file_hash=file_hash,
            owed=dataset_id in catalog.owed,
            snapshot_at=snapshot_at,
        )
        found["original"] = original.path
        found["original_verified"] = original.verified
        if original.code is not None:
            report.add("dataset", dataset_id, row["title"], original.code)
        return found
    hashes = [h for h in (file_hash, (raster or {}).get("source_sha256")) if h]
    archived = {
        key: asset["href"] for key, asset in assets.items() if key.startswith(_ARCHIVED)
    }
    original_path = await _archived_original(files, archived, hashes)
    stored_raster = kind == "raster_dataset" and "data" in found
    if original_path is None and stored_raster:
        data = files.entries[found["data"]]
        # Lossless conversion preserves samples but can change the upload bytes.
        if set(hashes) == {data.sha256}:
            data.roles.add("original")
            original_path = data.path
    if original_path is not None:
        found["original"] = original_path
        found["original_verified"] = True
    elif archived or stored_raster:
        report.add("dataset", dataset_id, row["title"], "original_missing")
    return found


async def _archived_original(
    files: Files, archived: dict[str, str], hashes: list[str]
) -> str | None:
    for key, href in archived.items():
        full = next(
            (h for h in hashes if h[:_ARCHIVE_HASH_CHARS] == key[len(_ARCHIVED) :]),
            None,
        )
        if full is None:
            continue
        try:
            return await files.reference(href, role="original", sha256=full)
        except FileGone:
            break
    return None


def files_not_accounted(
    catalog: Catalog,
    dataset_files: dict[Any, dict],
    built: dict[str, Any],
    report: Report,
    include_originals: bool,
) -> list[str]:
    """Each object whose snapshot rows name a stored file that has neither an
    entry nor a report line, by package path."""
    # Only a line about the original excuses a missing original.
    reported = {
        entry["id"]
        for entry in report.entries
        if entry["kind"] == "dataset" and entry["code"].startswith("original_")
    }
    missing = []
    for row in catalog.datasets:
        dataset_id, kind = row["id"], row["record_type"]
        found = dataset_files[dataset_id]
        raster = catalog.rasters.get(dataset_id) or {}
        stored_raster = kind == "raster_dataset" and not is_remote_asset_uri(
            raster.get("asset_uri")
        )
        stored = stored_raster or kind in ("tiles3d_dataset", "pointcloud_dataset")
        archived = any(
            asset["key"].startswith(_ARCHIVED)
            for asset in catalog.assets.get(dataset_id, ())
        )
        if (stored and found.get("data") is None) or (
            include_originals
            and (stored_raster or archived)
            and found.get("original") is None
            and str(dataset_id) not in reported
        ):
            missing.append(f"objects/datasets/{dataset_id}.json")
    icons = {icon["id"] for icon in built["objects/icons.json"]["icons"]}
    used = {
        icon_id
        for path, obj in built.items()
        if path.startswith("objects/maps/")
        for layer in obj["layers"]
        for icon_id in layer["icon_ids"]
    }
    missing += ["objects/icons.json" for _icon in used - icons]
    return missing
