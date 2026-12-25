"""The backup container starts as root only to hand its files to uid 1001.

These tests run the start of scripts/backup-entrypoint.sh, up to the schedule
check, against a temporary directory. Stubs stand in for `id`, `chown` and
`setpriv`, so no test changes an owner or a user. The backup-roundtrip CI job
runs the real container.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.repo_paths import repo_root

SCRIPT = repo_root(__file__) / "scripts" / "backup-entrypoint.sh"

_STUBS = {
    "id": '#!/bin/sh\necho "${STUB_UID:-0}"\n',
    # Lists every path the real command would change. It needs -h or -R, the
    # forms that change a symbolic link itself and never its target.
    "chown": """#!/bin/sh
case "$1" in
    -h) depth="-maxdepth 0" ;;
    -R) depth="" ;;
    *) exit 64 ;;
esac
[ "$2" = 1001:1001 ] || { echo "$2 $3" >> "$CHOWN_LOG.back"; exit 0; }
shift 2
for path; do find "$path" $depth 2>/dev/null; done >> "$CHOWN_LOG"
""",
    "setpriv": """#!/bin/sh
[ -z "${NO_CAPS:-}" ] || exit 1
[ "$1 $2 $3" = "--reuid=1001 --regid=1001 --clear-groups" ] || exit 64
shift 3
[ "$1" != true ] || exit 0
[ -z "${ONLY_APP:-}" ] || chmod 0700 "$ONLY_APP"
if [ -n "${ONLY_ROOT:-}" ]; then
    chmod 0500 "$ONLY_ROOT"
    STUB_UID=1001 "$@"
    code=$?
    chmod 0700 "$ONLY_ROOT"
    exit $code
fi
STUB_UID=1001 exec "$@"
""",
    # Every file starts out as root's, whoever runs the tests.
    "ls": """#!/bin/sh
[ "$1" != -nd ] || { echo "-rw------- 1 0 0 0 Jan 1 00:00 $2"; exit 0; }
exec /bin/ls "$@"
""",
}


def _start(
    tmp_path: Path, *args: str, **env: str
) -> tuple[subprocess.CompletedProcess, set[str]]:
    """Run the entrypoint's start; return it and the paths handed to uid 1001."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, content in _STUBS.items():
        (bin_dir / name).write_text(content)
        (bin_dir / name).chmod(0o755)

    source = SCRIPT.read_text(encoding="utf-8")
    entrypoint = tmp_path / "entrypoint.sh"
    entrypoint.write_text(
        source[: source.index('CRON_EXPR="${BACKUP_SCHEDULE')]
        + 'echo "started uid=$(id -u) home=$HOME args=$*"\n'
    )
    entrypoint.chmod(0o755)

    chown_log = tmp_path / "chown.log"
    chown_log.touch()
    backups = tmp_path / "backups"
    result = subprocess.run(
        [str(entrypoint), *args],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": "/root",
            "BACKUP_DIR": str(backups),
            "CHOWN_LOG": str(chown_log),
            **env,
        },
    )
    handed_over = {
        os.path.relpath(path, backups) for path in chown_log.read_text().splitlines()
    }
    return result, handed_over


def _populate(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    (backups / "daily").mkdir(parents=True)
    (backups / "weekly").mkdir()
    (backups / "daily" / "geolens_20261011_020000.dump").touch()
    (backups / "weekly" / "geolens_20261011_020000.dump").touch()
    (backups / ".last-success").touch()
    (backups / ".last-good-dump").touch()


def test_a_container_that_is_not_root_changes_no_owner(tmp_path: Path):
    _populate(tmp_path)
    result, handed_over = _start(tmp_path, "--run-backup", STUB_UID="1000")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "started uid=1000 home=/root args=--run-backup\n"
    assert not handed_over


def test_root_without_the_capability_warns_and_backs_up_as_root(tmp_path: Path):
    _populate(tmp_path)
    result, handed_over = _start(tmp_path, "--run-backup", NO_CAPS="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("WARNING:") == 1
    assert "docker-compose" in result.stdout
    assert result.stdout.endswith("started uid=0 home=/root args=--run-backup\n")
    assert not handed_over


@pytest.mark.parametrize("args", [(), ("--run-backup",)])
def test_root_hands_over_only_backup_files_and_restarts_as_the_app_user(
    tmp_path: Path, args: tuple[str, ...]
):
    _populate(tmp_path)
    backups = tmp_path / "backups"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private").touch()
    (backups / "daily" / "elsewhere").symlink_to(outside)
    (backups / "photos").mkdir()
    (backups / "photos" / "cat.jpg").touch()
    (backups / ".profile").touch()

    result, handed_over = _start(tmp_path, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == (
        f"started uid=1001 home=/home/appuser args={' '.join(args)}\n"
    )
    assert handed_over == {
        ".",
        "daily",
        "daily/elsewhere",
        "daily/geolens_20261011_020000.dump",
        "weekly",
        "weekly/geolens_20261011_020000.dump",
        ".last-success",
        ".last-good-dump",
    }


def test_storage_only_root_can_write_keeps_root_and_its_owners(tmp_path: Path):
    _populate(tmp_path)
    backups = tmp_path / "backups"
    daily = backups / "daily"
    result, handed_over = _start(tmp_path, "--run-backup", ONLY_ROOT=str(daily))
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.endswith("started uid=0 home=/root args=--run-backup\n")
    assert "ERROR:" not in result.stdout
    (warning,) = [line for line in result.stdout.splitlines() if "WARNING:" in line]
    assert f"cannot write {daily}, so backups still run as root" in warning
    assert "uid=1001,gid=1001" in warning
    returned = (tmp_path / "chown.log.back").read_text().splitlines()
    assert {line.split(" ", 1)[0] for line in returned} == {"0:0"}
    assert {
        os.path.relpath(line.split(" ", 1)[1], backups) for line in returned
    } == handed_over
    assert not list(backups.rglob(".write-check"))


def test_storage_only_the_app_user_can_write_drops_root(tmp_path: Path):
    _populate(tmp_path)
    daily = tmp_path / "backups" / "daily"
    daily.chmod(0o500)
    result, _ = _start(tmp_path, ONLY_APP=str(daily))
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "started uid=1001 home=/home/appuser args=\n"
    assert not (tmp_path / "chown.log.back").exists()


def test_root_creates_private_directories_on_a_new_volume(tmp_path: Path):
    result, handed_over = _start(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert handed_over == {".", "daily", "weekly"}
    for name in ("daily", "weekly"):
        assert (tmp_path / "backups" / name).stat().st_mode & 0o777 == 0o700


def test_a_directory_the_app_user_cannot_use_stops_the_container(tmp_path: Path):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "daily").touch()
    result, _ = _start(tmp_path)
    assert result.returncode != 0
    assert "started" not in result.stdout
    (error,) = [line for line in result.stdout.splitlines() if "ERROR:" in line]
    assert f"cannot create {backups / 'daily'}." in error
    assert "1001:1001" in error
    assert "uid=1001,gid=1001" in error


@pytest.mark.parametrize("mode", [0o400, 0o200])
def test_a_marker_the_app_user_cannot_read_and_update_stops_the_container(
    tmp_path: Path, mode: int
):
    _populate(tmp_path)
    marker = tmp_path / "backups" / ".last-success"
    marker.chmod(mode)
    if os.access(marker, os.R_OK | os.W_OK):
        pytest.skip("this user can read and write any file")
    result, _ = _start(tmp_path)
    assert result.returncode != 0
    assert "started" not in result.stdout
    (error,) = [line for line in result.stdout.splitlines() if "ERROR:" in line]
    assert f"cannot write {marker}." in error


@pytest.mark.parametrize("name", ["daily", "weekly"])
def test_a_directory_the_app_user_cannot_search_stops_the_container(
    tmp_path: Path, name: str
):
    directory = tmp_path / "backups" / name
    directory.mkdir(parents=True)
    directory.chmod(0o600)
    if os.access(directory, os.X_OK):
        pytest.skip("this user can search any directory")
    result, _ = _start(tmp_path)
    assert result.returncode != 0
    assert "started" not in result.stdout
    (error,) = [line for line in result.stdout.splitlines() if "ERROR:" in line]
    assert f"cannot write {directory}." in error
    assert "to 1001:1001 with mode u+rwX" in error
