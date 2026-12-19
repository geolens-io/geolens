"""The package's file list: files the export writes, and stored ones it names.

A stored raster, point cloud, original, icon or story image is listed by
reference under its logical key and streamed at download; only JSON, Parquet
and tileset archives are written under the export's own prefix. Each content
is one entry, so a COG that is also the archived original has both roles.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from app.core.async_io import run_in_thread_draining
from app.platform.storage.provider import get_storage
from app.platform.storage.titiler_url import resolve_current_storage_key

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


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as source:
        while chunk := source.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


async def _put_file(key: str, path: Path) -> None:
    with open(path, "rb") as source:
        await get_storage().put(resolve_current_storage_key(key), source)


@dataclass
class Files:
    """The files of one package, in the order they were added."""

    export_id: uuid.UUID
    scratch: Path
    checkpoint: Callable[[], Awaitable[None]]
    entries: dict[str, PackageFile] = field(default_factory=dict)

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
        key = export_prefix(self.export_id) + path
        await get_storage().put(resolve_current_storage_key(key), data)
        file = PackageFile(
            path, {role}, len(data), hashlib.sha256(data).hexdigest(), key
        )
        self._add(file)
        return file

    async def write_local(
        self, local: Path, *, path: str | None, role: str, rows: int | None = None
    ) -> PackageFile:
        """Store a scratch file and delete it; ``path`` None names it by content."""
        try:
            await self.checkpoint()
            sha256, size = await run_in_thread_draining(_sha256_file, local)
            path = path or f"files/{sha256}"
            if path not in self.entries:
                key = export_prefix(self.export_id) + path
                await _put_file(key, local)
                self._add(PackageFile(path, {role}, size, sha256, key, rows))
            else:
                self.entries[path].roles.add(role)
        finally:
            local.unlink(missing_ok=True)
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

    async def tileset(self, entry_key: str) -> str:
        """Archive the tileset whose entry point is ``entry_key`` and list it.

        Stored, not compressed, with sorted names and one fixed date, so the
        same files give the same checksum.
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
        fd, name = tempfile.mkstemp(dir=self.scratch, suffix=".zip")
        os.close(fd)
        local = Path(name)
        try:
            with zipfile.ZipFile(local, "w", zipfile.ZIP_STORED) as archive:
                for key in sorted(names):
                    await self.checkpoint()
                    info = zipfile.ZipInfo(key[len(physical) :], date_time=_ZIP_DATE)
                    info.external_attr = 0o644 << 16
                    with archive.open(info, "w", force_zip64=True) as member:
                        try:
                            async for chunk in storage.get_stream(key):
                                member.write(chunk)
                        except FileNotFoundError:
                            raise FileGone from None
        except BaseException:
            local.unlink(missing_ok=True)
            raise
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
                path = await files.reference(key, role="original", sha256=sha256)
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
