"""The staging sweep reclaims abandoned raster and workspace scratch."""

from __future__ import annotations

import ast
import errno
import os
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.runtime.staging import (
    EXPORTS_PERIODIC_SWEEP_AGE_SECONDS,
    RASTER_SCRATCH_PREFIX,
    WORKSPACE_SCRATCH_PREFIX,
    sweep_orphaned_write_scratch,
    workspace_scratch,
)
from app.processing.raster import cog as cog_module

_OLD = EXPORTS_PERIODIC_SWEEP_AGE_SECONDS * 2
_MARKER = ".geolens-workspace-scratch-v1"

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


def _aged_workspace(root: Path) -> Path:
    directory = Path(tempfile.mkdtemp(prefix=WORKSPACE_SCRATCH_PREFIX, dir=root))
    (directory / _MARKER).write_bytes(directory.name.encode("ascii") + b"\n")
    (directory / _MARKER).chmod(0o644)
    directory.chmod(0o711)
    (directory / "work").mkdir(mode=0o700)
    (directory / "work" / "table.parquet").write_bytes(b"rows")
    for path in (*directory.rglob("*"), directory):
        _age(path)
    return directory


@pytest.mark.parametrize(
    "kind", ["absent", "wrong", "trailing", "crlf", "symlink", "directory", "fifo"]
)
def test_workspace_name_alone_does_not_identify_scratch(staging, kind):
    directory = _aged_workspace(staging)
    marker = directory / _MARKER
    expected = marker.read_bytes()
    marker.unlink()
    if kind == "wrong":
        marker.write_bytes(
            expected[:-2] + (b"a\n" if expected[-2:] != b"a\n" else b"b\n")
        )
    elif kind == "trailing":
        marker.write_bytes(expected + b"x")
    elif kind == "crlf":
        marker.write_bytes(expected[:-1] + b"\r\n")
    elif kind == "symlink":
        target = staging.parent / "marker"
        target.write_bytes(expected)
        _age(target)
        marker.symlink_to(target)
    elif kind == "directory":
        marker.mkdir()
    elif kind == "fifo":
        os.mkfifo(marker)
    if kind != "absent":
        _age(marker)
    _age(directory)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert (directory / "work" / "table.parquet").read_bytes() == b"rows"


def test_unmarked_workspace_contents_survive_the_recursive_sweep(staging):
    directory = _aged_workspace(staging)
    (directory / _MARKER).unlink()
    stored = directory / "oapif_items_12345678.geojson"
    stored.write_bytes(b"operator data")
    _age(stored)
    _age(directory)

    assert sweep_orphaned_write_scratch(staging) == 0
    assert stored.read_bytes() == b"operator data"


def test_workspace_worker_does_not_overwrite_a_marker(staging, monkeypatch):
    import fcntl

    real_flock = fcntl.flock

    def create_before_lock(fd, operation):
        (directory,) = staging.iterdir()
        (directory / _MARKER).write_bytes(b"existing")
        return real_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", create_before_lock)
    with pytest.raises(FileExistsError), workspace_scratch(staging):
        pytest.fail("unexpected package writes")
    (directory,) = staging.iterdir()
    assert (directory / _MARKER).read_bytes() == b"existing"


@pytest.mark.parametrize(
    "failure", ["open", "flush", "replaced_marker", "replaced_directory"]
)
def test_failed_workspace_marker_setup_cleans_only_its_own_files(
    staging, monkeypatch, failure
):
    real_open, real_fdopen = os.open, os.fdopen

    def fail_open(path, *args, **kwargs):
        if path == _MARKER:
            raise OSError(errno.ENOSPC, "disk full")
        return real_open(path, *args, **kwargs)

    @contextmanager
    def fail_flush(*args, **kwargs):
        with real_fdopen(*args, **kwargs) as marker:
            yield marker
            (directory,) = staging.iterdir()
            if failure == "replaced_marker":
                (directory / _MARKER).unlink()
                (directory / _MARKER).write_bytes(b"operator data")
            elif failure == "replaced_directory":
                directory.rename(staging.parent / "moved")
                directory.mkdir()
            raise OSError(errno.ENOSPC, "disk full")

    if failure == "open":
        monkeypatch.setattr(os, "open", fail_open)
    else:
        monkeypatch.setattr(os, "fdopen", fail_flush)
    with pytest.raises(OSError, match="disk full"), workspace_scratch(staging):
        pytest.fail("unexpected package writes")
    if failure == "replaced_marker":
        (directory,) = staging.iterdir()
        assert (directory / _MARKER).read_bytes() == b"operator data"
    elif failure == "replaced_directory":
        (directory,) = staging.iterdir()
        assert list(directory.iterdir()) == []
    else:
        assert list(staging.iterdir()) == []


@pytest.mark.parametrize("mask", [0o077, 0o000])
def test_workspace_backup_can_read_only_the_marker(staging, mask):
    previous = os.umask(mask)
    try:
        with workspace_scratch(staging) as scratch:
            (directory,) = staging.iterdir()
            assert scratch == directory / "work"
            marker = directory / _MARKER
            assert marker.read_bytes() == directory.name.encode("ascii") + b"\n"
            assert stat.S_IMODE(directory.stat().st_mode) == 0o711
            assert stat.S_IMODE(marker.lstat().st_mode) == 0o644
            assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
            (scratch / "table.parquet").write_bytes(b"private rows")
            assert set(directory.iterdir()) == {marker, scratch}
    finally:
        os.umask(previous)
    assert list(staging.iterdir()) == []


def test_workspace_cleanup_handles_a_stale_listing_on_the_lock_fd(staging, monkeypatch):
    import fcntl

    real_flock, real_listdir = fcntl.flock, os.listdir
    snapshots = {}

    def snapshot_on_lock(fd, operation):
        real_flock(fd, operation)
        snapshots[fd] = real_listdir(fd)

    def listdir(path="."):
        return snapshots[path] if path in snapshots else real_listdir(path)

    monkeypatch.setattr(fcntl, "flock", snapshot_on_lock)
    monkeypatch.setattr(os, "listdir", listdir)
    with workspace_scratch(staging) as scratch:
        (scratch / "table.parquet").write_bytes(b"private rows")
    assert list(staging.iterdir()) == []


def test_workspace_cleanup_can_retry_if_a_file_arrives_before_rmdir(
    staging, monkeypatch
):
    directory = _aged_workspace(staging)
    real_rmdir = os.rmdir

    def arrive_late(path, *args, **kwargs):
        if Path(path) == directory:
            (directory / "work").mkdir(mode=0o700)
            (directory / "work" / "late.parquet").write_bytes(b"private rows")
        return real_rmdir(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rmdir", arrive_late)
        assert sweep_orphaned_write_scratch(staging) == 0
    assert (directory / "work" / "late.parquet").exists()
    marker = directory / _MARKER
    assert marker.read_bytes() == directory.name.encode("ascii") + b"\n"
    assert stat.S_IMODE(marker.lstat().st_mode) == 0o644
    for path in (*directory.rglob("*"), directory):
        _age(path)
    assert sweep_orphaned_write_scratch(staging) == 1
    assert not directory.exists()


def test_workspace_worker_keeps_a_replacement_at_the_same_path(staging):
    with workspace_scratch(staging):
        (directory,) = staging.iterdir()
        directory.rename(staging / "moved")
        directory.mkdir()
        (directory / "keep").write_bytes(b"operator data")
    assert (directory / "keep").read_bytes() == b"operator data"


def test_workspace_sweep_checks_age_under_lock(staging, monkeypatch):
    import fcntl

    directory = _aged_workspace(staging)
    real_flock = fcntl.flock

    def refresh_before_lock(fd, operation):
        (directory / "work" / "table.parquet").touch()
        return real_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", refresh_before_lock)
    assert sweep_orphaned_write_scratch(staging) == 0
    assert (directory / "work" / "table.parquet").exists()


def test_workspace_sweep_can_retry_after_cleanup_fails(staging, monkeypatch):
    directory = _aged_workspace(staging)
    real_unlink = os.unlink

    def refuse_one(path, *args, **kwargs):
        if Path(path).name == "table.parquet":
            raise PermissionError
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", refuse_one)
        assert sweep_orphaned_write_scratch(staging) == 0
    assert (directory / _MARKER).exists()
    _age(directory)
    assert sweep_orphaned_write_scratch(staging) == 1
    assert not directory.exists()


@pytest.mark.anyio
async def test_an_idle_workspace_export_survives_the_sweep(staging, monkeypatch):
    from app.modules.workspace import export_jobs

    abandoned = _aged_workspace(staging)
    results = []

    async def idle_export(session, ids, scratch):
        directory = scratch.parent
        assert scratch.name == "work"
        assert (directory / _MARKER).read_bytes() == directory.name.encode(
            "ascii"
        ) + b"\n"
        # Hashing stored originals can leave scratch untouched for hours.
        (scratch / "table.parquet").write_bytes(b"rows")
        for path in (*directory.rglob("*"), directory):
            _age(path)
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
