"""Stored files a package names, the archives it writes, and which original it takes."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.modules.workspace.export_files import (
    FileGone,
    Files,
    export_prefix,
    files_not_accounted,
    list_dataset_files,
    vector_original,
)
from app.platform.storage.provider import get_storage

pytestmark = pytest.mark.anyio


@pytest.fixture
async def files(test_db_session, tmp_path):
    """A file list for a new export, on the test's local storage."""
    export_id = uuid.uuid4()
    yield Files(export_id, tmp_path, AsyncMock())


async def _store(key: str, data: bytes, *, age: timedelta | None = None) -> None:
    await get_storage().put(key, data)
    if age is not None:
        moment = (datetime.now(timezone.utc) - age).timestamp()
        os.utime(Path(settings.upload_staging_dir) / key, (moment, moment))


async def _read(path_key: str) -> bytes:
    return b"".join([c async for c in get_storage().get_stream(path_key)])


async def test_a_raster_without_a_checksum_is_hashed(files):
    key = f"rasters/{uuid.uuid4()}/a/source.cog.tif"
    await _store(key, b"pixels")

    path = await files.reference(key, role="raster")

    digest = hashlib.sha256(b"pixels").hexdigest()
    assert path == f"files/{digest}"
    entry = files.entries[path]
    assert (entry.size, entry.storage_key, entry.roles) == (6, key, {"raster"})


async def test_one_content_with_two_roles_is_one_entry(files):
    key = f"rasters/{uuid.uuid4()}/a/source.cog.tif"
    await _store(key, b"same bytes")
    digest = hashlib.sha256(b"same bytes").hexdigest()

    first = await files.reference(key, role="raster", sha256=digest)
    second = await files.reference(key, role="original", sha256=digest)

    assert first == second
    assert len(files.entries) == 1
    assert files.entries[first].roles == {"raster", "original"}
    assert files.entries[first].entry()["roles"] == ["original", "raster"]


async def test_a_deleted_object_fails_with_file_gone(files):
    with pytest.raises(FileGone):
        await files.reference(f"rasters/{uuid.uuid4()}/gone.tif", role="raster")
    with pytest.raises(FileGone):
        await files.reference(
            f"rasters/{uuid.uuid4()}/gone.tif", role="raster", sha256="0" * 64
        )


async def test_a_tileset_exported_twice_has_one_checksum(
    test_db_session, tmp_path, monkeypatch
):
    prefix = f"tilesets/{uuid.uuid4()}/attempt/"
    names = ("tileset.json", "b/2.b3dm", "a/1.b3dm")
    for name in names:
        await _store(prefix + name, name.encode())

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    streams = []
    real_open = zipfile.ZipFile.open

    def open_member(archive, name, mode="r", *args, **kwargs):
        if mode == "w":
            streams.append(archive.fp)
            assert not list(scratch.iterdir())
            info = os.fstat(archive.fp.fileno())
            assert info.st_dev == scratch.stat().st_dev and info.st_nlink == 0
        return real_open(archive, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", open_member)
    paths = []
    for expected_bytes in (sum(len(name.encode()) for name in names), None):
        files = Files(uuid.uuid4(), scratch, AsyncMock())
        paths.append(
            await files.tileset(prefix + "tileset.json", expected_bytes=expected_bytes)
        )
        [entry] = files.entries.values()
        data = await _read(entry.storage_key)
        assert entry.storage_key.startswith(export_prefix(files.export_id))
        assert entry.sha256 == hashlib.sha256(data).hexdigest()
        assert entry.size == len(data)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert archive.namelist() == ["a/1.b3dm", "b/2.b3dm", "tileset.json"]
            infos = archive.infolist()
            assert {i.date_time for i in infos} == {(1980, 1, 1, 0, 0, 0)}
            assert {i.compress_type for i in infos} == {zipfile.ZIP_STORED}
    assert paths[0] == paths[1]
    assert streams and all(stream.closed for stream in streams)
    assert list(scratch.iterdir()) == []


async def test_a_tileset_child_deleted_before_listing_fails_the_export(files):
    from app.core.tiles3d import TILESET_ENTRY_POINT, tileset_attempt_prefix
    from app.modules.workspace.export_catalog import Report
    from app.modules.workspace.export_request import Catalog, Scope

    dataset_id = uuid.uuid4()
    prefix = tileset_attempt_prefix(dataset_id, uuid.uuid4())
    entry = b'{"root":{"content":{"uri":"child/tile.b3dm"}}}'
    child = b"tile"
    await _store(prefix + TILESET_ENTRY_POINT, entry)
    await _store(prefix + "child/tile.b3dm", child)
    row = {"id": dataset_id, "record_type": "tiles3d_dataset"}
    catalog = Catalog(scope=Scope(frozenset({dataset_id}), frozenset(), frozenset()))
    catalog.assets[dataset_id] = [
        {
            "key": "tileset",
            "href": prefix + TILESET_ENTRY_POINT,
            "size_bytes": len(entry) + len(child),
        }
    ]
    snapshot_at = datetime.now(timezone.utc)
    await get_storage().delete(prefix + "child/tile.b3dm")

    with pytest.raises(FileGone):
        await list_dataset_files(files, row, catalog, False, snapshot_at, Report())
    assert files.entries == {}
    assert await get_storage().list(export_prefix(files.export_id)) == []


@pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
async def test_tileset_upload_failure_closes_the_archive(files, monkeypatch, error):
    entry = f"tilesets/{uuid.uuid4()}/attempt/tileset.json"
    await _store(entry, b"{}")
    streams = []

    async def fail_upload(key, source):
        streams.append(source)
        assert source.tell() == 0 and source.read(2) == b"PK"
        assert os.fstat(source.fileno()).st_nlink == 0
        raise error

    monkeypatch.setattr(get_storage(), "put", fail_upload)
    with pytest.raises(error):
        await files.tileset(entry)
    assert len(streams) == 1 and streams[0].closed
    assert files.entries == {}


async def test_an_owed_archive_is_pending_and_nothing_is_listed(files, monkeypatch):
    listed = []
    storage = get_storage()
    monkeypatch.setattr(storage, "iter_object_pages", lambda *a, **k: listed.append(1))

    original = await vector_original(
        files,
        uuid.uuid4(),
        file_hash=None,
        owed=True,
        snapshot_at=datetime.now(timezone.utc),
    )

    assert (original.path, original.code) == (None, "original_pending")
    assert listed == []


async def test_the_checksum_chooses_among_two_originals(files):
    dataset_id = uuid.uuid4()
    await _store(f"originals/{dataset_id}/first.zip", b"older", age=timedelta(hours=2))
    await _store(f"originals/{dataset_id}/second.zip", b"newer", age=timedelta(hours=1))

    # After a version restore the older upload is the current one.
    original = await vector_original(
        files,
        dataset_id,
        file_hash=hashlib.sha256(b"older").hexdigest(),
        owed=False,
        snapshot_at=datetime.now(timezone.utc),
    )

    assert original.verified and original.code is None
    assert (
        files.entries[original.path].storage_key == f"originals/{dataset_id}/first.zip"
    )


@pytest.mark.parametrize("has_copy", [True, False])
async def test_a_matching_original_disappears_after_hashing(
    files, monkeypatch, has_copy
):
    dataset_id = uuid.uuid4()
    newest = f"originals/{dataset_id}/newest.zip"
    older = f"originals/{dataset_id}/older.zip"
    await _store(newest, b"upload", age=timedelta(hours=1))
    if has_copy:
        await _store(older, b"upload", age=timedelta(hours=2))
    storage = get_storage()
    size = storage.size

    async def size_after_deletion(key):
        if key == newest:
            await storage.delete(key)
        return await size(key)

    monkeypatch.setattr(storage, "size", size_after_deletion)
    original = await vector_original(
        files,
        dataset_id,
        file_hash=hashlib.sha256(b"upload").hexdigest(),
        owed=False,
        snapshot_at=datetime.now(timezone.utc),
    )

    if has_copy:
        assert original.verified and original.code is None
        assert files.entries[original.path].storage_key == older
    else:
        assert (original.path, original.code) == (None, "original_missing")
        assert files.entries == {}


async def test_a_first_imports_original_is_unverified(files):
    dataset_id = uuid.uuid4()
    await _store(
        f"originals/{dataset_id}/tmpab12.gpkg", b"upload", age=timedelta(hours=1)
    )

    original = await vector_original(
        files,
        dataset_id,
        file_hash=None,
        owed=False,
        snapshot_at=datetime.now(timezone.utc),
    )

    assert (original.verified, original.code) == (False, "original_unverified")
    assert original.path == f"files/{hashlib.sha256(b'upload').hexdigest()}"


async def test_an_original_stored_after_the_snapshot_is_left_out(files):
    dataset_id = uuid.uuid4()
    await _store(f"originals/{dataset_id}/late.zip", b"late")

    original = await vector_original(
        files,
        dataset_id,
        file_hash=hashlib.sha256(b"late").hexdigest(),
        owed=False,
        snapshot_at=datetime.now(timezone.utc),
    )

    assert (original.path, original.code) == (None, "original_too_new")
    assert files.entries == {}


async def test_no_original_is_missing(files):
    original = await vector_original(
        files,
        uuid.uuid4(),
        file_hash="0" * 64,
        owed=False,
        snapshot_at=datetime.now(timezone.utc),
    )
    assert (original.path, original.code) == (None, "original_missing")


def _raster_catalog(dataset_id, asset_uri, archived: dict[str, str]):
    from app.modules.workspace.export_request import Catalog, Scope

    row = {
        "id": dataset_id,
        "record_type": "raster_dataset",
        "title": "Raster",
        "ref": {},
    }
    catalog = Catalog(scope=Scope(frozenset({dataset_id}), frozenset(), frozenset()))
    catalog.datasets = [row]
    catalog.rasters = {
        dataset_id: {"asset_uri": asset_uri, "sha256": None, "source_sha256": None}
    }
    catalog.assets = {
        dataset_id: [
            {"dataset_id": dataset_id, "key": key, "href": href, "size_bytes": 1}
            for key, href in archived.items()
        ]
    }
    return row, catalog


@pytest.mark.parametrize("hash_source", ["both", "source_sha256", "file_hash"])
async def test_a_byte_identical_raster_is_its_own_original(files, hash_source):
    from app.modules.workspace.export_catalog import Report

    dataset_id = uuid.uuid4()
    asset = f"rasters/{dataset_id}/a/source.cog.tif"
    await _store(asset, b"upload")
    digest = hashlib.sha256(b"upload").hexdigest()
    row, catalog = _raster_catalog(dataset_id, asset, {})
    raster = catalog.rasters[dataset_id]
    if hash_source == "both":
        raster["sha256"] = digest
    if hash_source != "file_hash":
        raster["source_sha256"] = digest
    if hash_source != "source_sha256":
        row["ref"]["file_hash"] = digest
    report = Report()

    found = await list_dataset_files(
        files, row, catalog, True, datetime.now(timezone.utc), report
    )

    assert found["original"] == found["data"] == f"files/{digest}"
    assert found["original_verified"] is True
    assert files.entries[found["data"]].roles == {"raster", "original"}
    assert report.entries == []


@pytest.mark.parametrize("has_archive", [True, False])
async def test_a_raster_original_that_matches_nothing_is_reported(files, has_archive):
    from app.modules.workspace.export_catalog import Report

    dataset_id = uuid.uuid4()
    asset = f"rasters/{dataset_id}/a/source.cog.tif"
    await _store(asset, b"pixels")
    kept = f"originals/{dataset_id}/earlier.tif"
    archived = {}
    if has_archive:
        await _store(kept, b"an earlier upload")
        archived[f"archived_original:{'0' * 32}"] = kept
    row, catalog = _raster_catalog(dataset_id, asset, archived)
    if not has_archive:
        digest = hashlib.sha256(b"upload").hexdigest()
        row["ref"]["file_hash"] = catalog.rasters[dataset_id]["source_sha256"] = digest
    report = Report()

    found = await list_dataset_files(
        files, row, catalog, True, datetime.now(timezone.utc), report
    )

    assert "original" not in found
    assert files.entries[found["data"]].roles == {"raster"}
    assert [(e["id"], e["code"]) for e in report.entries] == [
        (str(dataset_id), "original_missing")
    ]
    built = {"objects/icons.json": {"icons": []}}
    assert files_not_accounted(catalog, {dataset_id: found}, built, report, True) == []
    assert files_not_accounted(catalog, {dataset_id: found}, built, Report(), True) == [
        f"objects/datasets/{dataset_id}.json"
    ]


async def test_a_named_file_with_no_entry_and_no_report_line_is_caught(files):
    from app.modules.workspace.export_catalog import Report

    dataset_id = uuid.uuid4()
    _row, catalog = _raster_catalog(
        dataset_id,
        f"rasters/{dataset_id}/a/source.cog.tif",
        {f"archived_original:{'0' * 32}": f"originals/{dataset_id}/x.tif"},
    )
    built = {
        "objects/icons.json": {"icons": []},
        "objects/maps/m.json": {"layers": [{"icon_ids": ["an-icon"]}]},
    }

    unaccounted = files_not_accounted(catalog, {dataset_id: {}}, built, Report(), True)

    assert sorted(unaccounted) == [
        f"objects/datasets/{dataset_id}.json",
        "objects/icons.json",
    ]
    with_data = {dataset_id: {"data": "files/x"}}
    assert (
        files_not_accounted(
            catalog, with_data, {"objects/icons.json": {"icons": []}}, Report(), False
        )
        == []
    )


async def test_only_a_line_about_the_original_excuses_it():
    from app.modules.workspace.export_catalog import Report

    dataset_id = uuid.uuid4()
    _row, catalog = _raster_catalog(
        dataset_id,
        f"rasters/{dataset_id}/a/source.cog.tif",
        {f"archived_original:{'0' * 32}": f"originals/{dataset_id}/x.tif"},
    )
    built = {"objects/icons.json": {"icons": []}}
    found = {dataset_id: {"data": "files/x"}}
    other = Report()
    other.add("dataset", dataset_id, "Raster", "auth_required")
    about_it = Report()
    about_it.add("dataset", dataset_id, "Raster", "original_missing")

    assert files_not_accounted(catalog, found, built, other, True) == [
        f"objects/datasets/{dataset_id}.json"
    ]
    assert files_not_accounted(catalog, found, built, about_it, True) == []


async def test_local_export_records_ownership_before_the_first_write(
    tmp_path, monkeypatch
):
    import subprocess
    import tarfile

    from app.modules.workspace import export_files
    from app.platform.storage.local import LocalStorageProvider
    from tests.test_backup_retention_periods import _extract_function

    staging = tmp_path / "staging"
    storage = LocalStorageProvider(str(staging))
    monkeypatch.setattr(export_files, "get_storage", lambda: storage)
    files = Files(uuid.uuid4(), tmp_path, AsyncMock())
    marker = staging / ".geolens-workspace-volume-v1"
    original = storage.put

    async def put(key, data):
        assert key.endswith(".geolens-v1-" + marker.read_text().strip())
        return await original(key, data)

    monkeypatch.setattr(storage, "put", put)

    def interrupted(fd):
        assert not marker.exists()
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupted)
        with pytest.raises(InterruptedError):
            await files.write_bytes("workspace.json", b"{}", "object")
    assert not list(staging.iterdir())
    await files.write_local(io.BytesIO(b"data"), path=None, role="tileset")
    await files.write_bytes("workspace.json", b"{}", "object")
    assert len(files.entries) == 2
    inventory = tmp_path / "keys"
    inventory.write_text(
        "workspace\n"
        + "".join(
            item.storage_key.encode().hex() + "\n" for item in files.entries.values()
        )
    )
    archive = tmp_path / "retry.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(staging, arcname=".")
    verified = subprocess.run(
        [
            "bash",
            "-c",
            _extract_function("verify_staging_files")
            + '\nverify_staging_files "$1" "$2"',
            "_",
            str(archive),
            str(inventory),
        ],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert verified.returncode == 0, verified.stderr
    assert verified.stdout.strip() == "exports"
    receipt = marker.read_bytes()
    for _ in range(3):
        await Files(uuid.uuid4(), tmp_path, AsyncMock()).write_bytes(
            "report.json", b"other", "object"
        )
    assert list(staging.glob(".geolens-*")) == [marker]
    assert marker.read_bytes() == receipt
    marker.write_bytes(b"operator")
    with pytest.raises(ValueError):
        await Files(files.export_id, tmp_path, AsyncMock()).write_bytes(
            "report.json", b"other", "object"
        )
    assert marker.read_bytes() == b"operator"
