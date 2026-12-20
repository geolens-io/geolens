"""backup_staging must tolerate tar's live-write-skew exit (1).

GNU tar exits 1 ("some files differ", e.g. "file changed as we read it") when
api/worker write to the staging volume mid-archive; the archive is still fully
written and every quiescent file in it is sound. Only exit >= 2 is a fatal tar
error. Before the fix, exit 1 deleted the archive and failed the cycle, so the
freshness healthcheck sat unhealthy on any busy install.

These tests run the REAL backup_staging function — extracted from
scripts/backup-entrypoint.sh at test time so the harness cannot drift — against
a stub tar forced to each exit code.
"""

from __future__ import annotations

import os
import re
import subprocess
import tarfile
from pathlib import Path

from tests.repo_paths import repo_root

REPO_ROOT = repo_root(__file__)
SCRIPT = REPO_ROOT / "scripts" / "backup-entrypoint.sh"


def _extract_backup_staging() -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"^backup_staging\(\) \{.*?^\}", source, re.DOTALL | re.MULTILINE)
    assert match, (
        f"backup_staging() not found in {SCRIPT}; if the function was renamed "
        f"or moved, update this test."
    )
    return match.group(0)


def _run_cycle(
    tmp_path: Path, tar_exit: int, verify_exit: int = 0, *, fail_listing: bool = False
) -> tuple[subprocess.CompletedProcess, Path]:
    staging = tmp_path / "staging"
    daily = tmp_path / "daily"
    weekly = tmp_path / "weekly"
    bin_dir = tmp_path / "bin"
    for d in (staging, daily, weekly, bin_dir):
        d.mkdir()
    (staging / "object.bin").write_bytes(b"payload")

    if fail_listing:
        (staging / "omitted.bin").touch()
        find_stub = bin_dir / "find"
        find_stub.write_text(
            "#!/bin/sh\n"
            'case " $* " in\n'
            "    *' -print0 '*) printf './object.bin\\0'; exit 1 ;;\n"
            "esac\n"
            'exec /usr/bin/find "$@"\n'
        )
        find_stub.chmod(0o755)

    # As with tar -T -, consume the entire listing even on exit 1. Closing
    # the pipe early can turn a successful find into a fatal SIGPIPE.
    tar_stub = bin_dir / "tar"
    tar_stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "czf" ]; then\n'
        '    cat > "$2"\n'
        f"    exit {tar_exit}\n"
        "fi\n"
        f"exit {verify_exit}\n"
    )
    tar_stub.chmod(0o755)

    harness = (
        "set -euo pipefail\n"
        'log() { echo "$@" >&2; }\n'
        f'STAGING_DIR="{staging}"\n'
        f'DAILY_DIR="{daily}"\n'
        f'WEEKLY_DIR="{weekly}"\n'
        f"{_extract_backup_staging()}\n"
        'backup_staging "20260728_000000"\n'
    )
    result = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
    )
    archive = daily / "staging-20260728_000000.tar.gz"
    return result, archive


class TestBackupStagingTarSkew:
    def test_tar_success_archives_and_prints_path(self, tmp_path: Path):
        result, archive = _run_cycle(tmp_path, tar_exit=0)
        assert result.returncode == 0, result.stderr
        assert archive.exists()
        assert str(archive) in result.stdout
        assert archive.read_bytes() == b"./object.bin\0"

    def test_tar_live_write_skew_keeps_archive_and_succeeds(self, tmp_path: Path):
        """Exit 1 = files changed mid-archive: warn, keep the archive, continue."""
        result, archive = _run_cycle(tmp_path, tar_exit=1)
        assert result.returncode == 0, result.stderr
        assert archive.exists()
        assert str(archive) in result.stdout
        assert "WARNING" in result.stderr
        assert "ERROR" not in result.stderr

    def test_tar_fatal_error_removes_archive_and_fails(self, tmp_path: Path):
        """Exit >= 2 = fatal tar error: the cycle must still fail."""
        result, archive = _run_cycle(tmp_path, tar_exit=2)
        assert result.returncode != 0
        assert not archive.exists()
        assert "ERROR: object-storage archive failed" in result.stderr

    def test_failed_listing_discards_successful_tar_archive(self, tmp_path: Path):
        result, archive = _run_cycle(tmp_path, tar_exit=0, fail_listing=True)
        assert result.returncode != 0
        assert not archive.exists()
        assert not (archive.parent / (archive.name + ".tmp")).exists()
        assert "ERROR: object-storage archive failed" in result.stderr

    def test_tar_writes_to_tmp_name_before_publishing(self, tmp_path: Path):
        """`tar czf` must target `<archive>.tmp`, not the final
        name directly — before the fix it wrote straight to `staging-*.tar.gz`,
        so a container killed mid-write (OOM, `compose stop`, disk full) left
        a truncated archive sitting under its final name, indistinguishable
        from a good one until restore.sh tried to extract it."""
        source = _extract_backup_staging()
        assert 'tar czf "${archive}.tmp"' in source
        assert 'tar czf "$archive"' not in source

    def test_tar_verification_failure_discards_archive_and_fails(self, tmp_path: Path):
        """`tar tzf` failing on the freshly written .tmp — a
        truncated gzip member neither tar exit code above catches — must
        discard the archive and fail the cycle, the tar-side analogue of the
        dump's `pg_restore -f /dev/null` verification."""
        result, archive = _run_cycle(tmp_path, tar_exit=0, verify_exit=2)
        assert result.returncode != 0
        assert not archive.exists()
        assert not (archive.parent / (archive.name + ".tmp")).exists()
        assert "failed verification" in result.stderr


def test_archive_reflects_staging_changes_made_after_the_dump(tmp_path: Path):
    """The dump is authoritative; the archive may lead it by the archive window.

    A fake dump records the catalog (the staging file names and contents it
    references), then one staged file is replaced and another deleted before
    the real backup_staging runs with the real tar. The cycle must succeed,
    the dump must keep the pre-change state, and the archive must hold the
    changed state, which is what RUNBOOK.md section 1 tells operators to
    reconcile after a restore.
    """
    staging = tmp_path / "staging"
    daily = tmp_path / "daily"
    weekly = tmp_path / "weekly"
    for d in (staging, daily, weekly):
        d.mkdir()
    (staging / "replaced.bin").write_bytes(b"old")
    (staging / "deleted.bin").write_bytes(b"gone-later")
    (staging / "kept.bin").write_bytes(b"same")
    dump = tmp_path / "catalog.dump"

    harness = (
        "set -euo pipefail\n"
        'log() { echo "$@" >&2; }\n'
        f'STAGING_DIR="{staging}"\n'
        f'DAILY_DIR="{daily}"\n'
        f'WEEKLY_DIR="{weekly}"\n'
        f"{_extract_backup_staging()}\n"
        f'(cd "{staging}" && for f in *; do echo "$f=$(cat "$f")"; done) > "{dump}"\n'
        f'printf new > "{staging}/replaced.bin"\n'
        f'rm "{staging}/deleted.bin"\n'
        'backup_staging "20260728_000000"\n'
    )
    result = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "COPYFILE_DISABLE": "1"},
    )
    assert result.returncode == 0, result.stderr

    assert sorted(dump.read_text().split()) == [
        "deleted.bin=gone-later",
        "kept.bin=same",
        "replaced.bin=old",
    ]
    archive = daily / "staging-20260728_000000.tar.gz"
    with tarfile.open(archive) as tar:
        members = {m.name.removeprefix("./"): m for m in tar.getmembers() if m.isfile()}
        contents = {n: tar.extractfile(m).read() for n, m in members.items()}
    assert contents == {"replaced.bin": b"new", "kept.bin": b"same"}


def test_export_committed_during_listing_is_not_in_dump(tmp_path: Path):
    """Ownership must include new jobs, while readiness must come from the dump."""
    staging = tmp_path / "staging"
    staging.mkdir()
    inventory = tmp_path / "inventory"
    inventory.write_text("workspace\n")
    export_id = "20ee2b34-c948-43c9-87cd-e663ce9fbb21"
    prefix = f"workspace/exports/{export_id}"
    # The job starts after pg_dump. Its owner is visible by the time find
    # finishes. Treating membership in the later query as readiness leaks it.
    listing = tmp_path / "find"
    listing.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        f"mkdir -p {prefix}/files\n"
        f"touch {prefix}/workspace.json {prefix}/files/{'a' * 64}.{'f' * 32}.tmp\n"
        f"touch {prefix}/operator.txt\n"
        '/usr/bin/find "$@"\n'
        f'echo "{export_id}," > "$OWNERS"\n'
    )
    listing.chmod(0o755)
    psql = tmp_path / "psql"
    psql.write_text('#!/bin/sh\ncat "$OWNERS"\nexit "$QUERY_STATUS"\n')
    psql.chmod(0o755)
    owners = tmp_path / "owners"
    archive = tmp_path / "staging-20260728_000000.tar.gz"

    def run(status: int) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "bash",
                "-c",
                "set -euo pipefail\n"
                'log() { echo "$@" >&2; }\n'
                f"{_extract_backup_staging()}\n"
                'backup_staging 20260728_000000 staging "$1"\n',
                "_",
                str(inventory),
            ],
            capture_output=True,
            text=True,
            env={
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "COPYFILE_DISABLE": "1",
                "STAGING_DIR": str(staging),
                "DAILY_DIR": str(tmp_path),
                "OWNERS": str(owners),
                "QUERY_STATUS": str(status),
            },
        )

    result = run(1)
    assert result.returncode != 0
    assert not archive.exists()
    assert not (tmp_path / (archive.name + ".tmp")).exists()
    owners.unlink()
    result = run(0)
    assert result.returncode == 0, result.stderr
    with tarfile.open(archive) as tar:
        assert [m.name for m in tar if m.isfile()] == [f"./{prefix}/operator.txt"]


def _archive_staging(tmp_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\n"
            'log() { echo "$@" >&2; }\n'
            f"{_extract_backup_staging()}\n"
            "backup_staging 20260728_000000\n",
        ],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "COPYFILE_DISABLE": "1",
            "STAGING_DIR": str(tmp_path / "staging"),
            "DAILY_DIR": str(tmp_path),
        },
    )


def test_worker_removes_scratch_while_listing_is_buffered(tmp_path: Path):
    staging = tmp_path / "staging"
    envelope = staging / "geolens_workspace_scratch_abcdefgh"
    envelope.mkdir(parents=True)
    marker = envelope / ".geolens-workspace-scratch-v1"
    marker.write_text(envelope.name + "\n")
    (staging / "durable").write_bytes(b"saved")
    # Keep the output pipe open until cleanup completes, so the short
    # listing reaches the reader only after the worker directory is gone.
    listing = tmp_path / "find"
    listing.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        '/usr/bin/find "$@"\n'
        f"unlink {envelope.name}/{marker.name}\n"
        f"rmdir {envelope.name}\n"
    )
    listing.chmod(0o755)
    result = _archive_staging(tmp_path)
    assert not envelope.exists()
    assert result.returncode == 0, result.stderr
    with tarfile.open(tmp_path / "staging-20260728_000000.tar.gz") as tar:
        assert tar.getnames() == ["./durable"]
        assert tar.extractfile("./durable").read() == b"saved"


def test_unlistable_scratch_is_pruned_only_with_valid_marker(tmp_path: Path):
    staging = tmp_path / "staging"
    envelope = staging / "geolens_workspace_scratch_abcdefgh"
    work = envelope / "work"
    work.mkdir(parents=True)
    (work / "data.parquet").write_bytes(b"temporary")
    marker = envelope / ".geolens-workspace-scratch-v1"
    marker.write_text(envelope.name + "\n")
    marker.chmod(0o644)
    (staging / "durable").touch()

    # Give the owner the access a separate backup UID sees on 0711/0700.
    envelope.chmod(0o111)
    work.chmod(0)
    try:
        result = _archive_staging(tmp_path)
        assert result.returncode == 0, result.stderr
        with tarfile.open(tmp_path / "staging-20260728_000000.tar.gz") as tar:
            assert tar.getnames() == ["./durable"]
        if not os.access(envelope, os.R_OK):
            marker.write_text("wrong\n")
            assert _archive_staging(tmp_path).returncode != 0
    finally:
        envelope.chmod(0o700)
        work.chmod(0o700)
