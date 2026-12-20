"""The staging sweep reclaims abandoned raster and workspace scratch."""

from __future__ import annotations

import ast
import errno
import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.runtime.staging import (
    EXPORTS_PERIODIC_SWEEP_AGE_SECONDS,
    RASTER_SCRATCH_PREFIX,
    WORKSPACE_SCRATCH_PREFIX,
    sweep_orphaned_write_scratch,
)
from app.processing.raster import cog as cog_module

_OLD = EXPORTS_PERIODIC_SWEEP_AGE_SECONDS * 2

_RASTER_WRITERS = (
    "processing/raster/cog.py",
    "processing/ingest/tasks_raster.py",
    "processing/ingest/tasks_raster_replace.py",
    "processing/ingest/tasks_vrt.py",
)
_DIRECTORY_CREATORS = {"mkdtemp", "TemporaryDirectory"}
_TEMPFILE_CREATORS = {"mkdtemp", "mkstemp", "NamedTemporaryFile", "TemporaryDirectory"}


def _age(path: Path, seconds: float = _OLD) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def _scratch_dir_with_output(root: Path) -> Path:
    """A working directory named the way the raster tasks name theirs."""
    directory = Path(tempfile.mkdtemp(prefix=RASTER_SCRATCH_PREFIX, dir=root))
    (directory / "source.cog.tif").write_bytes(b"half a COG")
    return directory


def _overview_copy(root: Path, monkeypatch, *, suffix: str = ".tif") -> Path:
    """The copy ``prepare_with_overviews`` itself leaves for the translate run."""
    source = root.parent / f"upload{suffix}"
    source.write_bytes(b"\x00" * 8)
    monkeypatch.setattr(cog_module, "_scratch_dir", lambda: str(root))
    return Path(
        cog_module.prepare_with_overviews(
            str(source), "uint8", has_internal_overviews=True
        )
    )


@pytest.fixture
def staging(tmp_path) -> Path:
    root = tmp_path / "staging"
    root.mkdir()
    return root


def test_every_raster_tempfile_carries_the_prefix_its_sweep_matches() -> None:
    """Directories carry the scratch prefix and files the copy prefix."""
    app_root = Path(cog_module.__file__).resolve().parents[2]
    unnamed: list[str] = []
    found = 0
    for rel in _RASTER_WRITERS:
        tree = ast.parse((app_root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _TEMPFILE_CREATORS
            ):
                continue
            found += 1
            prefixes = [
                kw.value.id
                for kw in node.keywords
                if kw.arg == "prefix" and isinstance(kw.value, ast.Name)
            ]
            expected = (
                "RASTER_SCRATCH_PREFIX"
                if node.func.attr in _DIRECTORY_CREATORS
                else "RASTER_COPY_PREFIX"
            )
            if prefixes != [expected]:
                unnamed.append(f"{rel}:{node.lineno}")

    assert found == 5
    assert unnamed == []


def test_an_abandoned_working_directory_goes_and_a_fresh_one_stays(staging) -> None:
    aged = _scratch_dir_with_output(staging)
    _age(aged / "source.cog.tif")
    _age(aged)
    fresh = _scratch_dir_with_output(staging)

    assert sweep_orphaned_write_scratch(staging) == 1

    assert not aged.exists()
    assert (fresh / "source.cog.tif").exists()


@pytest.mark.anyio
async def test_an_idle_workspace_export_survives_the_sweep(staging, monkeypatch):
    from app.modules.workspace import export_jobs

    abandoned = Path(tempfile.mkdtemp(prefix=WORKSPACE_SCRATCH_PREFIX, dir=staging))
    _age(abandoned)
    results = []

    async def idle_export(session, ids, scratch):
        # Hashing stored originals can leave scratch untouched for hours.
        for file in scratch.iterdir():
            _age(file)
        _age(scratch)
        removed = sweep_orphaned_write_scratch(staging)
        results.append((removed, abandoned.exists(), scratch.is_dir()))

    monkeypatch.setattr(export_jobs.settings, "upload_staging_dir", str(staging))
    monkeypatch.setattr(
        export_jobs, "claim_job_attempt_and_start_heartbeat", AsyncMock()
    )
    monkeypatch.setattr(export_jobs, "stop_ingest_job_heartbeat", AsyncMock())
    monkeypatch.setattr(export_jobs, "_run", idle_export)
    await export_jobs.run_workspace_export(
        export_id=str(uuid4()), job_id=str(uuid4()), attempt_id=str(uuid4())
    )

    assert results == [(1, False, True)]
    assert list(staging.iterdir()) == []


def test_a_directory_a_conversion_is_still_writing_into_stays(staging) -> None:
    """The directory's own mtime is its creation; the output inside is what moves."""
    working = _scratch_dir_with_output(staging)
    _age(working)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert (working / "source.cog.tif").exists()


def test_a_nested_fresh_file_keeps_its_working_directory(staging) -> None:
    working = _scratch_dir_with_output(staging)
    nested = working / "parts"
    nested.mkdir()
    (nested / "block.bin").write_bytes(b"x")
    _age(working / "source.cog.tif")
    _age(nested)
    _age(working)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert (nested / "block.bin").exists()


@pytest.mark.parametrize("suffix", [".tif", ".TIFF", ".img", "", "."])
def test_an_abandoned_overview_copy_goes_with_its_sidecar(
    staging, monkeypatch, suffix
) -> None:
    aged = _overview_copy(staging, monkeypatch, suffix=suffix)
    sidecar = Path(f"{aged}.ovr")
    sidecar.write_bytes(b"overviews")
    _age(aged)
    _age(sidecar)

    assert sweep_orphaned_write_scratch(staging) == 2

    assert not aged.exists()
    assert not sidecar.exists()


def test_a_fresh_overview_copy_stays(staging, monkeypatch) -> None:
    fresh = _overview_copy(staging, monkeypatch)
    Path(f"{fresh}.ovr").write_bytes(b"overviews")

    assert sweep_orphaned_write_scratch(staging) == 0
    assert fresh.exists()
    assert Path(f"{fresh}.ovr").exists()


def test_the_copy_of_an_old_upload_is_not_read_as_abandoned(
    staging, monkeypatch
) -> None:
    """The copy's age is its own, whatever the mtime of the file it was made from."""
    source = staging.parent / "seed.tif"
    source.write_bytes(b"\x00" * 8)
    _age(source, 10 * 24 * 3600)
    monkeypatch.setattr(cog_module, "_scratch_dir", lambda: str(staging))

    copy = Path(
        cog_module.prepare_with_overviews(
            str(source), "uint8", has_internal_overviews=True
        )
    )

    assert sweep_orphaned_write_scratch(staging) == 0
    assert copy.exists()


@pytest.mark.parametrize(
    "name",
    [
        "geolens_raster_scratch_abcd123",
        "geolens_raster_scratch_abcd12345",
        "geolens_raster_scratch_ABCD1234",
        "geolens_raster_scratch_abcd-234",
        "geolens_raster_scratc_abcd1234",
        "xgeolens_raster_scratch_abcd1234",
        "geolens_raster_scratch_abcd1234.d",
        "geolens_raster_scratch_abcd1234\n",
        "geolens_raster_copy_abcd1234.tif",
        "tmpabcd1234",
    ],
)
def test_a_directory_that_is_not_raster_scratch_is_kept(staging, name) -> None:
    """A near miss of the working-directory name, and the copy's name on a directory."""
    directory = staging / name
    directory.mkdir()
    (directory / "keep.tif").write_bytes(b"a real object")
    _age(directory / "keep.tif")
    _age(directory)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert (directory / "keep.tif").exists()


@pytest.mark.parametrize(
    "name",
    [
        "geolens_raster_copy_abcd123.tif",
        "geolens_raster_copy_abcd12345.tif",
        "geolens_raster_copy_abcd1234tif",
        "geolens_raster_copy_ABCD1234.tif",
        "geolens_raster_cop_abcd1234.tif",
        "xgeolens_raster_copy_abcd1234.tif",
        "geolens_raster_scratch_abcd1234",
        "tmpabcd1234.tif",
        "tmpabcd1234.tif.ovr",
        "geolens_raster_copy_abcd1234.tif.backup",
        "geolens_raster_copy_abcd1234.tif.ovr.bak",
        "geolens_raster_copy_abcd1234.tif.aux.xml",
    ],
)
def test_a_file_that_is_not_raster_scratch_is_kept(staging, name) -> None:
    """A near miss of the copy's name, and the working directory's name on a file."""
    path = staging / name
    path.write_bytes(b"an operator's seed file")
    _age(path)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert path.exists()


def test_a_directory_that_cannot_be_removed_is_not_counted(
    staging, monkeypatch
) -> None:
    stuck = _scratch_dir_with_output(staging)
    _age(stuck / "source.cog.tif")
    _age(stuck)
    real_rmtree = shutil.rmtree

    def _refuse(path, ignore_errors=False, **kwargs):
        if Path(path) == stuck:
            if ignore_errors:
                return
            raise PermissionError(errno.EACCES, "Permission denied")
        real_rmtree(path, ignore_errors=ignore_errors, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _refuse)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert stuck.exists()


def test_the_removable_part_of_a_stubborn_directory_still_goes(
    staging, monkeypatch
) -> None:
    """One child that won't delete leaves the directory uncounted, not its siblings.

    The first child the removal reaches is the one refused, whichever that is,
    so a removal that stopped at its first error would leave both."""
    stubborn = _scratch_dir_with_output(staging)
    (stubborn / "other.bin").write_bytes(b"x")
    children = {"source.cog.tif", "other.bin"}
    for path in (*(stubborn / name for name in children), stubborn):
        _age(path)
    real_unlink = os.unlink
    refused: list[str] = []

    def _unlink(path, *args, **kwargs):
        name = os.path.basename(os.fspath(path))
        if name in children and (not refused or refused == [name]):
            refused[:] = [name]
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", _unlink)

    assert sweep_orphaned_write_scratch(staging) == 0
    (kept,) = refused
    (gone,) = children - {kept}
    assert (stubborn / kept).exists()
    assert not (stubborn / gone).exists()


def test_raster_scratch_names_below_the_root_are_kept(staging) -> None:
    """Raster scratch is only created in the root, so a stored object keeps such a name."""
    stored = staging / "originals" / "dataset"
    stored.mkdir(parents=True)
    as_file = stored / "geolens_raster_copy_abcd1234.tif"
    as_file.write_bytes(b"an uploaded original")
    as_directory = stored / "geolens_raster_scratch_abcd1234"
    as_directory.mkdir()
    (as_directory / "keep.tif").write_bytes(b"a real object")
    for path in (as_file, as_directory / "keep.tif", as_directory):
        _age(path)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert as_file.exists()
    assert (as_directory / "keep.tif").exists()


def test_a_link_named_like_scratch_is_not_followed(staging) -> None:
    outside = staging.parent / "outside"
    outside.mkdir()
    (outside / "keep.tif").write_bytes(b"a real object")
    _age(outside / "keep.tif")
    _age(outside)
    link = staging / "geolens_raster_scratch_abcd1234"
    link.symlink_to(outside, target_is_directory=True)
    _age(link)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert (outside / "keep.tif").exists()


def test_a_failed_copy_leaves_no_partial_file(staging, monkeypatch) -> None:
    """The copy runs out of disk part way: its partial file goes with the error."""
    source = staging.parent / "upload.tif"
    source.write_bytes(b"\x00" * 8)
    monkeypatch.setattr(cog_module, "_scratch_dir", lambda: str(staging))

    def _out_of_space(_src, dst, **_kwargs):
        Path(dst).write_bytes(b"\x00" * 4)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", _out_of_space)

    with pytest.raises(OSError, match="No space left"):
        cog_module.prepare_with_overviews(
            str(source), "uint8", has_internal_overviews=False
        )

    assert list(staging.iterdir()) == []


def test_a_build_between_uploads_keeps_its_aged_directory(staging) -> None:
    """Refreshing before an upload keeps a directory whose files are all old."""
    from app.processing.ingest.tasks_vrt import keep_scratch_fresh

    directory = _scratch_dir_with_output(staging)
    vrt = directory / "source.vrt"
    vrt.write_bytes(b"<VRTDataset/>")
    for path in (vrt, directory / "source.cog.tif", directory):
        _age(path)

    keep_scratch_fresh(str(vrt))

    assert sweep_orphaned_write_scratch(staging) == 0
    assert vrt.exists()


def test_every_vrt_upload_reads_its_file_after_refreshing_the_directory() -> None:
    app_root = Path(cog_module.__file__).resolve().parents[2]
    lines = (app_root / "processing/ingest/tasks_vrt.py").read_text().splitlines()
    opens = [
        i
        for i, line in enumerate(lines)
        if "open(" in line and '"rb"' in line and "fobj" in line
    ]
    assert len(opens) == 4
    assert all("keep_scratch_fresh(" in lines[i - 1] for i in opens)
