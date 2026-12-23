"""backup_staging keeps an archive when files change or vanish while tar runs.

api and worker write to the staging volume during a backup. GNU tar exits 1 for
a file that changed and 2 for a listed file that is gone. Every other file in
the archive is sound, and failing the cycle would leave the freshness check
unhealthy on a busy install. Any other error is fatal.

These tests extract backup_staging from scripts/backup-entrypoint.sh, so they
can't drift from it, and run it against a stub or the system's tar.
"""

from __future__ import annotations

import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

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
    tmp_path: Path,
    tar_exit: int,
    verify_exit: int = 0,
    *,
    fail_listing: bool = False,
    find_errors: str = "",
    find_exit: int = 1,
    tar_errors: str = "",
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
            "    *' -print0 '*) printf './object.bin\\0'\n"
            f'    printf "%s" "{find_errors}" >&2; exit {find_exit} ;;\n'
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
        f"    printf '%s' '{tar_errors}' >&2\n"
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

    @pytest.mark.parametrize(
        ("errors", "kept"),
        [
            ("tar: ./gone: Cannot stat: No such file or directory\n", True),
            ("tar: ./gone: Cannot open: No such file or directory\n", True),
            (
                "tar: ./a: file changed as we read it\n"
                "tar: ./gone: Cannot stat: No such file or directory\n",
                True,
            ),
            ("tar: ./locked: Cannot open: Permission denied\n", False),
            (
                "tar: ./gone: Cannot stat: No such file or directory\n"
                "tar: ./locked: Cannot open: Permission denied\n",
                False,
            ),
            ("gzip: stdout: No space left on device\n", False),
            ("", False),
        ],
    )
    def test_only_a_vanished_file_excuses_a_fatal_exit(
        self, tmp_path: Path, errors: str, kept: bool
    ):
        result, archive = _run_cycle(
            tmp_path,
            tar_exit=2,
            tar_errors=errors
            + "tar: Exiting with failure status due to previous errors\n",
        )
        assert (result.returncode == 0) is kept, result.stderr
        assert archive.exists() is kept
        assert errors in result.stderr

    def test_failed_listing_discards_successful_tar_archive(self, tmp_path: Path):
        result, archive = _run_cycle(tmp_path, tar_exit=0, fail_listing=True)
        assert result.returncode != 0
        assert not archive.exists()
        assert not (archive.parent / (archive.name + ".tmp")).exists()
        assert "ERROR: object-storage archive failed" in result.stderr

    @pytest.mark.parametrize(
        ("errors", "find_exit", "kept"),
        [
            ("find: './scratch_1': No such file or directory\n", 1, True),
            ("find: './scratch_1': No such file or directory\n", 137, False),
            ("find: './locked': Permission denied\n", 1, False),
            (
                "find: './scratch_1': No such file or directory\n"
                "find: './locked': Permission denied\n",
                1,
                False,
            ),
        ],
    )
    def test_only_a_vanished_folder_excuses_a_partial_listing(
        self, tmp_path: Path, errors: str, find_exit: int, kept: bool
    ):
        result, archive = _run_cycle(
            tmp_path,
            tar_exit=0,
            fail_listing=True,
            find_errors=errors,
            find_exit=find_exit,
        )
        assert (result.returncode == 0) is kept, result.stderr
        assert archive.exists() is kept
        assert ("WARNING: staging changed" in result.stderr) is kept
        assert errors in result.stderr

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


def _archive_staging(
    tmp_path: Path, inventory: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\n"
            'log() { echo "$@" >&2; }\n'
            f"{_extract_backup_staging()}\n"
            'backup_staging 20260728_000000 staging "$1"\n',
            "_",
            inventory,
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


def test_archive_survives_a_file_deleted_after_the_listing(tmp_path: Path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "gone.bin").write_bytes(b"gone")
    (staging / "kept.bin").write_bytes(b"kept")
    # Read the whole listing first, then delete one listed file and run the real tar.
    stub = tmp_path / "tar"
    stub.write_text(
        "#!/bin/sh\n"
        '[ "$1" = czf ] || exec /usr/bin/tar "$@"\n'
        f'cat > "{tmp_path}/names"\n'
        f'rm -f "{staging}/gone.bin"\n'
        f'exec /usr/bin/tar "$@" < "{tmp_path}/names"\n'
    )
    stub.chmod(0o755)

    result = _archive_staging(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "No such file or directory" in result.stderr
    with tarfile.open(tmp_path / "staging-20260728_000000.tar.gz") as tar:
        assert tar.getnames() == ["./kept.bin"]


def test_operator_directory_is_archived_or_fails_if_unreadable(tmp_path: Path):
    directory = tmp_path / "staging" / "geolens_workspace_scratch_abcdefgh"
    work = directory / "work"
    work.mkdir(parents=True)
    (work / "data.parquet").write_bytes(b"operator rows")
    marker = directory / ".geolens-workspace-scratch-v1"
    marker.write_text(directory.name + "\n")

    directory.chmod(0o111)
    try:
        if not os.access(directory, os.R_OK):
            assert _archive_staging(tmp_path).returncode != 0
            assert not (tmp_path / "staging-20260728_000000.tar.gz").exists()
    finally:
        directory.chmod(0o700)

    result = _archive_staging(tmp_path)
    assert result.returncode == 0, result.stderr
    with tarfile.open(tmp_path / "staging-20260728_000000.tar.gz") as tar:
        prefix = f"./{directory.name}/"
        assert tar.extractfile(prefix + marker.name).read() == marker.read_bytes()
        assert tar.extractfile(prefix + "work/data.parquet").read() == b"operator rows"


def test_backup_needs_matching_export_and_tenant_to_exclude_files(tmp_path: Path):
    export_id = "20ee2b34-c948-43c9-87cd-e663ce9fbb21"
    tenant = "580934d1-c6dc-4328-a663-17f38f7ed37b"
    prefix = f"workspace/exports/{export_id}"
    owned = f"tenants/{tenant}/{prefix}"
    staging = tmp_path / "staging"
    for directory in (prefix, owned):
        (staging / directory).mkdir(parents=True)
    (staging / prefix / "workspace.json").write_bytes(b"operator data")
    (staging / owned / "workspace.json").write_bytes(b"ready")
    (staging / owned / "report.json").write_bytes(b"unlisted")
    inventory = tmp_path / "inventory"
    ready = f"{owned}/workspace.json"
    inventory.write_text(f"workspace\n{ready.encode().hex()}\n")
    psql = tmp_path / "psql"
    psql.write_text(f"#!/bin/sh\necho '{export_id},{tenant}'\n")
    psql.chmod(0o755)

    result = _archive_staging(tmp_path, str(inventory))
    assert result.returncode == 0, result.stderr
    with tarfile.open(tmp_path / "staging-20260728_000000.tar.gz") as tar:
        assert tar.extractfile(f"./{prefix}/workspace.json").read() == b"operator data"
        assert tar.extractfile(f"./{ready}").read() == b"ready"
        assert f"./{owned}/report.json" not in tar.getnames()


def _runbook_command(heading: str, index: int = 0) -> str:
    text = (REPO_ROOT / "RUNBOOK.md").read_text()
    section = text.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
    return re.findall(r"```bash\n(.*?)```", section, re.DOTALL)[index]


_FULL_RESTORE = "Step-by-step: full restore (DB + object storage)"


@pytest.mark.parametrize(
    "heading", [_FULL_RESTORE, "Step-by-step: full restore (managed DB mode)"]
)
@pytest.mark.parametrize("failure", ["copy", "validation"])
def test_archive_copy_retry_preserves_failed_attempt(
    tmp_path: Path, heading: str, failure: str
):
    copy = _runbook_command(heading)
    # An interactive zsh runs a comment line as a command, which breaks the chain.
    assert "&&\n#" not in copy
    # Substitute a local directory for the backup volume. Run the actual
    # copy commands and host validation, without a Docker daemon.
    out = "../restore" if heading == _FULL_RESTORE else "restore"
    copy = re.sub(r"(?<!:)/out", out, copy.replace("/backups/daily", "daily")).replace(
        "<project>", "recovery_test"
    )
    # Like Docker, know only the volumes of the project that exists.
    docker = """
    docker() {
        if [ "$1" = volume ]; then
            case "$3" in
                recovery_test_backup_data|recovery_test_upload_staging) return 0 ;;
            esac
            return 1
        fi
        case " $* " in *" -v recovery_test_backup_data:/backups:ro "*) ;; *) return 125 ;; esac
        owner="$(id -u):$(id -g)" stamp="$stamp" sh -ec "${!#}"
    }
    """
    daily = tmp_path / "daily"
    daily.mkdir()
    archive = daily / "staging-20260728_000000.tar.gz"
    if failure == "validation":
        archive.write_bytes(b"truncated")
    (daily / "globals-20260728_000000.sql").touch()
    (daily / "geolens_20260728_000000.dump").touch()

    def run(command: str):
        return subprocess.run(
            [
                "bash",
                "-c",
                docker + command.replace("<YYYYmmdd_HHMMSS>", "20260728_000000"),
            ],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin:/usr/sbin"},
            capture_output=True,
            text=True,
        )

    restore = tmp_path / "restore"
    for project in ("", "other"):
        wrong = copy.replace("project='recovery_test'", f"project='{project}'")
        assert wrong != copy
        assert run(wrong).returncode != 0
        assert not restore.exists()
    assert run(copy).returncode != 0
    assert restore.is_dir()
    (restore / ".note").write_text("keep")
    with tarfile.open(archive, "w:gz"):
        pass
    assert run(copy).returncode != 0
    result = run(_runbook_command("Retry a failed archive copy"))
    assert result.returncode == 0, result.stderr
    result = run(copy)
    assert result.returncode == 0, result.stderr
    assert (restore / archive.name).read_bytes() == archive.read_bytes()
    assert not (restore / ".note").exists()
    (saved,) = tmp_path.glob("restore-attempt.*/restore")
    if failure == "validation":
        assert (saved / archive.name).read_bytes() == b"truncated"
    else:
        assert not (saved / archive.name).exists()
    assert (saved / ".note").read_text() == "keep"


@pytest.mark.parametrize(
    "inventory", ["", "workspace\n"], ids=["pre-export", "empty-exports"]
)
def test_matching_restore_keeps_newer_files_out_of_next_backup(
    tmp_path: Path, inventory: str
):
    staging = tmp_path / "staging"
    staging.mkdir()
    newer = (
        staging
        / "workspace/exports/20ee2b34-c948-43c9-87cd-e663ce9fbb21/workspace.json"
    )
    newer.parent.mkdir(parents=True)
    newer.write_bytes(b"unfinished")
    archive = tmp_path / "restore/staging-20260728_000000.tar.gz"
    archive.parent.mkdir()
    source = tmp_path / "seed.csv"
    source.write_bytes(b"operator data")
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname="seed.csv")

    def extract():
        return subprocess.run(
            [
                "bash",
                "-c",
                "project=test; stamp=20260728_000000\n"
                'docker() { (cd staging && sh -ec "${!#}"); }\n'
                + _runbook_command(_FULL_RESTORE, -1),
            ],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "COPYFILE_DISABLE": "1"},
            capture_output=True,
            text=True,
        )

    assert extract().returncode != 0
    assert not (staging / "seed.csv").exists()
    saved = tmp_path / "saved"
    staging.rename(saved)
    staging.mkdir()
    result = extract()
    assert result.returncode == 0, result.stderr
    assert (saved / newer.relative_to(staging)).read_bytes() == b"unfinished"
    keys = tmp_path / "inventory"
    keys.write_text(inventory)
    result = _archive_staging(tmp_path, str(keys))
    assert result.returncode == 0, result.stderr
    with tarfile.open(tmp_path / archive.name) as tar:
        assert [m.name for m in tar if m.isfile()] == ["./seed.csv"]
        assert tar.extractfile("./seed.csv").read() == source.read_bytes()


def test_restored_catalog_cannot_reclassify_generated_files_as_operator_data(tmp_path):
    staging = tmp_path / "staging"
    export = "20ee2b34-c948-43c9-87cd-e663ce9fbb21"
    prefix = f"workspace/exports/{export}/"
    package = staging / prefix / ("report.json.geolens-v1-" + "a" * 32)
    package.parent.mkdir(parents=True)
    package.write_bytes(b"unfinished")
    marker = staging / ".geolens-workspace-volume-v1"
    marker.write_text("a" * 32 + "\n")
    inventory = tmp_path / "inventory"
    psql = tmp_path / "psql"
    psql.write_text("#!/bin/sh\nexit 0\n")
    psql.chmod(0o755)

    def run(provider="local"):
        return subprocess.run(
            [
                "bash",
                "-c",
                'set -euo pipefail\nlog() { echo "$@" >&2; }\n'
                + _extract_backup_staging()
                + '\nbackup_staging test partial "$1"',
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
                "STORAGE_PROVIDER": provider,
            },
        )

    for schema in ("", "workspace\n"):
        inventory.write_text(schema)
        result = run()
        assert result.returncode != 0, result.stderr
        assert "storage disagrees with the catalog" in result.stderr
        assert not list(tmp_path.glob("partial-*"))
        assert package.read_bytes() == b"unfinished"
    seed = staging / "seeds" / "parcels.csv"
    seed.parent.mkdir()
    seed.write_bytes(b"operator")
    legacy = package.with_name("workspace.json")
    legacy.write_bytes(b"manifest")
    for provider in ("s3", "azure"):
        psql.write_text(f"#!/bin/sh\necho '{export},'\n")
        result = run(provider)
        assert result.returncode == 0, result.stderr
        archive = Path(result.stdout.strip())
        with tarfile.open(archive) as tar:
            assert tar.extractfile("./seeds/parcels.csv").read() == b"operator"
            assert tar.extractfile(f"./{prefix}workspace.json").read() == b"manifest"
            assert "./" + package.relative_to(staging).as_posix() not in tar.getnames()
        archive.unlink()
        assert package.read_bytes() == b"unfinished"
        psql.write_text("#!/bin/sh\nexit 0\n")
        for schema in ("", "workspace\n"):
            inventory.write_text(schema)
            assert run(provider).returncode != 0
            assert not list(tmp_path.glob("partial-*"))
    marker.unlink()
    assert run().returncode != 0
    package.rename(package.with_name("report.json"))
    result = run()
    assert result.returncode == 0, result.stderr
    with tarfile.open(result.stdout.strip()) as tar:
        assert tar.extractfile(f"./{prefix}report.json").read() == b"unfinished"
