"""Backup retention keeps one backup per calendar day and per ISO week.

Every container start runs a backup cycle, so counting dump files let a few
restarts on one day push older days out of the daily window, and several
Sunday cycles fill the weekly window with one week. These tests run the real
functions from scripts/backup-entrypoint.sh against a temporary directory,
with stubs only for the Postgres and AWS clients.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from tests.repo_paths import repo_root

REPO_ROOT = repo_root(__file__)
SCRIPT = REPO_ROOT / "scripts" / "backup-entrypoint.sh"

_RETENTION_FUNCTIONS = (
    "log",
    "dump_listing_arrays",
    "newest_complete_ts",
    "backup_period_key",
    "mark_retained",
    "prune_old_backups",
    "prune_orphaned_companions",
)


def _extract_function(name: str) -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    match = re.search(
        rf"^{re.escape(name)}\(\) \{{.*?^\}}", source, re.DOTALL | re.MULTILINE
    )
    assert match, f"{name}() not found in {SCRIPT}"
    return match.group(0)


def _prune(
    directory: Path, keep: int, period: str, good: str = ""
) -> subprocess.CompletedProcess:
    harness = "\n".join(
        ["set -euo pipefail", *(_extract_function(n) for n in _RETENTION_FUNCTIONS)]
    )
    harness += (
        f'\nprune_old_backups "$1" "{keep}" {period} "{good}"\n'
        'prune_orphaned_companions "$1"\n'
    )
    result = subprocess.run(
        ["bash", "-c", harness, "_", str(directory)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def _seed(directory: Path, names: list[str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("bytes\n")


def _names(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()}


class TestDailyRetention:
    def test_several_runs_on_one_day_keep_one_daily(self, tmp_path: Path):
        daily = tmp_path / "daily"
        _seed(
            daily,
            [
                "geolens_20261009_020000.dump",
                "geolens_20261010_020000.dump",
                "geolens_20261010_150000.dump",
                "geolens_20261011_012721.dump",
                "geolens_20261011_020001.dump",
                "geolens_20261011_205402.dump",
            ],
        )
        _prune(daily, keep=7, period="day")
        assert _names(daily) == {
            "geolens_20261009_020000.dump",
            "geolens_20261010_150000.dump",
            "geolens_20261011_205402.dump",
        }

    def test_keeps_the_newest_n_days(self, tmp_path: Path):
        daily = tmp_path / "daily"
        _seed(daily, [f"geolens_202610{day:02d}_020000.dump" for day in range(1, 11)])
        _seed(daily, ["geolens_20261010_210000.dump"])
        _prune(daily, keep=7, period="day")
        assert _names(daily) == {
            *(f"geolens_202610{day:02d}_020000.dump" for day in range(4, 10)),
            "geolens_20261010_210000.dump",
        }

    def test_days_without_a_backup_do_not_count(self, tmp_path: Path):
        daily = tmp_path / "daily"
        names = [
            "geolens_20260101_020000.dump",
            "geolens_20260301_020000.dump",
            "geolens_20260601_020000.dump",
        ]
        _seed(daily, names)
        _prune(daily, keep=7, period="day")
        assert _names(daily) == set(names)

    def test_companions_go_with_a_same_day_run_they_pair_with(self, tmp_path: Path):
        daily = tmp_path / "daily"
        _seed(
            daily,
            [
                "geolens_20261011_020001.dump",
                "globals-20261011_020001.sql",
                "staging-20261011_020001.tar.gz",
                "geolens_20261011_205402.dump",
                "globals-20261011_205402.sql",
                "staging-20261011_205402.tar.gz",
            ],
        )
        _prune(daily, keep=1, period="day")
        assert _names(daily) == {
            "geolens_20261011_205402.dump",
            "globals-20261011_205402.sql",
            "staging-20261011_205402.tar.gz",
        }

    def test_a_newer_partial_run_is_kept_beside_the_complete_set(self, tmp_path: Path):
        daily = tmp_path / "daily"
        _seed(
            daily,
            [
                "geolens_20261010_020000.dump",
                "globals-20261010_020000.sql",
                "geolens_20261011_020000.dump",
                "globals-20261011_020000.sql",
                "geolens_20261011_205402.dump",
            ],
        )
        _prune(daily, keep=1, period="day")
        assert _names(daily) == {
            "geolens_20261011_020000.dump",
            "globals-20261011_020000.sql",
            "geolens_20261011_205402.dump",
        }

    def test_newest_complete_set_survives_outside_the_window(self, tmp_path: Path):
        daily = tmp_path / "daily"
        _seed(daily, ["geolens_20260101_020000.dump", "globals-20260101_020000.sql"])
        _seed(daily, [f"geolens_202602{day:02d}_020000.dump" for day in range(1, 9)])
        _prune(daily, keep=7, period="day")
        remaining = _names(daily)
        assert "geolens_20260101_020000.dump" in remaining
        assert "globals-20260101_020000.sql" in remaining
        assert "geolens_20260201_020000.dump" not in remaining
        assert len([n for n in remaining if n.endswith(".dump")]) == 8

    def test_last_dump_with_records_survives_newer_runs_on_its_day(
        self, tmp_path: Path
    ):
        daily = tmp_path / "daily"
        good_set = [
            "geolens_20261019_020001.dump",
            "globals-20261019_020001.sql",
            "staging-20261019_020001.tar.gz",
        ]
        _seed(daily, good_set)
        _seed(daily, ["geolens_20261019_102717.dump", "globals-20261019_102717.sql"])
        _prune(daily, keep=1, period="day", good="20261019_020001")
        assert _names(daily) == {
            *good_set,
            "geolens_20261019_102717.dump",
            "globals-20261019_102717.sql",
        }

    def test_last_dump_with_records_takes_its_own_slot(self, tmp_path: Path):
        daily = tmp_path / "daily"
        _seed(
            daily,
            [
                "geolens_20261009_020000.dump",
                "globals-20261009_020000.sql",
                "geolens_20261010_020000.dump",
                "geolens_20261011_020000.dump",
            ],
        )
        _prune(daily, keep=1, period="day", good="20261011_020000")
        assert _names(daily) == {
            "geolens_20261009_020000.dump",
            "globals-20261009_020000.sql",
            "geolens_20261011_020000.dump",
        }

    def test_a_marker_the_protected_set_covers_keeps_nothing_extra(
        self, tmp_path: Path
    ):
        daily = tmp_path / "daily"
        for day in (9, 10, 11):
            _seed(
                daily,
                [
                    f"geolens_202610{day:02d}_020000.dump",
                    f"globals-202610{day:02d}_020000.sql",
                ],
            )
        _seed(daily, ["geolens_20261012_020000.dump"])
        _prune(daily, keep=1, period="day", good="20261011_020000")
        assert _names(daily) == {
            "geolens_20261011_020000.dump",
            "globals-20261011_020000.sql",
            "geolens_20261012_020000.dump",
        }

    def test_files_retention_did_not_write_are_left_alone(self, tmp_path: Path):
        daily = tmp_path / "daily"
        foreign = ["notes.txt", "manual.dump", "before-upgrade.sql", "geolens.dump.bak"]
        _seed(daily, foreign)
        _seed(daily, [f"geolens_202610{day:02d}_020000.dump" for day in range(1, 4)])
        _prune(daily, keep=1, period="day")
        assert _names(daily) == {*foreign, "geolens_20261003_020000.dump"}


class TestWeeklyRetention:
    def test_prefers_a_complete_set_before_the_marked_daily_dump(self, tmp_path: Path):
        weekly = tmp_path / "weekly"
        complete = [
            f"{kind}{d}_020000.{ext}"
            for d in ("20261004", "20261018", "20261025")
            for kind, ext in (("geolens_", "dump"), ("globals-", "sql"))
        ]
        _seed(weekly, [*complete, "geolens_20261011_020000.dump"])
        _prune(weekly, keep=1, period="week", good="20261012_020000")
        assert _names(weekly) == set(complete)

    def test_keeps_the_last_weekly_set_before_the_marked_daily_dump(
        self, tmp_path: Path
    ):
        weekly = tmp_path / "weekly"
        names = [
            f"{kind}{d}_020000.{ext}"
            for d in ("20261004", "20261011", "20261018")
            for kind, ext in (("geolens_", "dump"), ("globals-", "sql"))
        ]
        _seed(weekly, names)
        _prune(weekly, keep=1, period="week", good="20261007_020000")
        assert _names(weekly) == set(names)

    def test_runs_on_two_sundays_keep_two_weeklies(self, tmp_path: Path):
        weekly = tmp_path / "weekly"
        _seed(
            weekly,
            [
                "geolens_20261004_020000.dump",
                "geolens_20261011_012721.dump",
                "geolens_20261011_020001.dump",
                "geolens_20261011_205402.dump",
            ],
        )
        _prune(weekly, keep=4, period="week")
        assert _names(weekly) == {
            "geolens_20261004_020000.dump",
            "geolens_20261011_205402.dump",
        }

    def test_keeps_the_newest_m_weeks(self, tmp_path: Path):
        weekly = tmp_path / "weekly"
        sundays = [
            "20260906",
            "20260913",
            "20260920",
            "20260927",
            "20261004",
            "20261011",
        ]
        _seed(weekly, [f"geolens_{d}_020000.dump" for d in sundays])
        _prune(weekly, keep=4, period="week")
        assert _names(weekly) == {f"geolens_{d}_020000.dump" for d in sundays[2:]}

    def test_iso_week_runs_monday_to_sunday_across_new_year(self, tmp_path: Path):
        weekly = tmp_path / "weekly"
        _seed(
            weekly,
            [
                "geolens_20261227_020000.dump",  # Sunday, ISO 2026-W52
                "geolens_20261228_020000.dump",  # Monday, ISO 2026-W53
                "geolens_20270103_020000.dump",  # Sunday, ISO 2026-W53
                "geolens_20270104_020000.dump",  # Monday, ISO 2027-W01
            ],
        )
        _prune(weekly, keep=4, period="week")
        assert _names(weekly) == {
            "geolens_20261227_020000.dump",
            "geolens_20270103_020000.dump",
            "geolens_20270104_020000.dump",
        }


_PG_DUMP_STUB = """#!/bin/sh
prev=""
for arg in "$@"; do
    if [ "$prev" = "-f" ]; then
        printf 'fake dump bytes\\n' > "$arg"
    fi
    prev="$arg"
done
"""

_PG_RESTORE_STUB = "#!/bin/sh\ncat > /dev/null\n"

_PG_DUMPALL_STUB = "#!/bin/sh\necho '-- fake globals dump'\n"

_SUNDAY_DATE_STUB = """#!/bin/sh
case "$*" in "+%u") echo 7; exit 0;; esac
for real in /bin/date /usr/bin/date; do [ -x "$real" ] && exec "$real" "$@"; done
exit 127
"""

_AWS_STUB = """#!/bin/sh
case "$1 $2" in
    "s3 cp") exit "${AWS_STUB_CP_EXIT:-0}" ;;
    "s3api list-objects-v2") echo '{}' ;;
esac
exit 0
"""

# Answers the records check with $PSQL_STUB_ROW ("count|present|sampled ids")
# and saves its arguments; an unset row fails the query.
_PSQL_STUB = """#!/bin/sh
if [ -n "${PGDUMP_TARGET:-}" ]; then exec pg_dump -f "$PGDUMP_TARGET"; fi
printf '%s\\n' "$@" > "$PSQL_STUB_ARGS"
[ -n "${PSQL_STUB_ROW+set}" ] || exit 2
echo "$PSQL_STUB_ROW"
"""

_ID_A, _ID_B, _ID_C = (f"{n}0000000-0000-4000-8000-000000000000" for n in "abc")

_MARKER_MV_FAILS_STUB = """#!/bin/sh
case "$*" in *last-good-dump*) exit 1;; esac
exec /bin/mv "$@"
"""

_REFUSING_LN_STUB = "#!/bin/sh\necho 'ln: Operation not permitted' >&2\nexit 1\n"


def _cycle(
    tmp_path: Path,
    *,
    s3_enabled: bool = False,
    cp_exit: int = 0,
    refuse_links: bool = False,
    globals_fail: bool = False,
    marker_publish_fails: bool = False,
    setup: str = "",
    psql_row: str | None = f"1|0|{_ID_A}",
) -> tuple[subprocess.CompletedProcess, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "pg_dump": _PG_DUMP_STUB,
        "pg_restore": _PG_RESTORE_STUB,
        "pg_dumpall": _PG_DUMPALL_STUB,
        "date": _SUNDAY_DATE_STUB,
        "aws": _AWS_STUB,
        "psql": _PSQL_STUB,
    }
    if globals_fail:
        stubs["pg_dumpall"] = "#!/bin/sh\nexit 1\n"
    if marker_publish_fails:
        stubs["mv"] = _MARKER_MV_FAILS_STUB
    if refuse_links:
        stubs["ln"] = _REFUSING_LN_STUB
    for name, content in stubs.items():
        stub = bin_dir / name
        stub.write_text(content)
        stub.chmod(0o755)

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "object.tif").write_text("raster bytes\n")
    backup_dir = tmp_path / "backups"

    source = SCRIPT.read_text(encoding="utf-8")
    marker_idx = source.index("# Entry point")
    definitions = source[: source.rindex("# ---", 0, marker_idx)]
    # A permissive caller umask proves the script sets its own.
    directories = 'mkdir -p "$DAILY_DIR" "$WEEKLY_DIR"'
    harness = f"umask 022\n{definitions}\n{directories}\n{setup}\nrun_backup\n"
    result = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "BACKUP_DIR": str(backup_dir),
            "STAGING_DIR": str(staging),
            "POSTGRES_DB": "geolens",
            "POSTGRES_HOST": "db",
            "POSTGRES_USER": "geolens",
            "POSTGRES_PASSWORD": "test-password",
            "BACKUP_S3_ENABLED": "true" if s3_enabled else "false",
            "S3_BUCKET": "test-bucket",
            "S3_ACCESS_KEY_ID": "test-key",
            "S3_SECRET_ACCESS_KEY": "test-secret",
            "AWS_STUB_CP_EXIT": str(cp_exit),
            "PSQL_STUB_ARGS": str(tmp_path / "psql-args"),
            **({} if psql_row is None else {"PSQL_STUB_ROW": psql_row}),
        },
    )
    return result, backup_dir


def _weekly_pairs(backup_dir: Path) -> list[tuple[Path, Path]]:
    weekly = sorted((backup_dir / "weekly").iterdir())
    assert {p.suffix for p in weekly} == {".dump", ".sql", ".gz"}, weekly
    return [(backup_dir / "daily" / p.name, p) for p in weekly]


class TestBackupCycleFiles:
    def test_weekly_entries_are_hard_links_to_the_daily_files(self, tmp_path: Path):
        result, backup_dir = _cycle(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        for daily, weekly in _weekly_pairs(backup_dir):
            assert os.stat(daily).st_ino == os.stat(weekly).st_ino, weekly.name
        assert "writing a full copy" not in result.stdout + result.stderr

    def test_falls_back_to_a_copy_when_links_are_refused(self, tmp_path: Path):
        result, backup_dir = _cycle(tmp_path, refuse_links=True)
        assert result.returncode == 0, result.stdout + result.stderr
        for daily, weekly in _weekly_pairs(backup_dir):
            assert os.stat(daily).st_ino != os.stat(weekly).st_ino, weekly.name
            assert daily.read_bytes() == weekly.read_bytes()
        assert "writing a full copy" in result.stderr
        assert not list((backup_dir / "weekly").glob("*.tmp"))

    def test_everything_written_is_owner_only(self, tmp_path: Path):
        result, backup_dir = _cycle(tmp_path, s3_enabled=True)
        assert result.returncode == 0, result.stdout + result.stderr
        paths = [backup_dir, *backup_dir.rglob("*")]
        assert len([p for p in paths if p.is_file()]) >= 8
        for path in paths:
            mode = stat.S_IMODE(path.stat().st_mode)
            expected = 0o700 if path.is_dir() else 0o600
            assert mode == expected, f"{path} is {oct(mode)}"


class TestOffsiteMarker:
    def test_written_after_a_fully_uploaded_cycle(self, tmp_path: Path):
        result, backup_dir = _cycle(tmp_path, s3_enabled=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (backup_dir / ".last-offsite-success").is_file()

    def test_not_written_when_an_upload_fails(self, tmp_path: Path):
        result, backup_dir = _cycle(tmp_path, s3_enabled=True, cp_exit=1)
        assert result.returncode != 0
        assert not (backup_dir / ".last-offsite-success").exists()

    def test_not_written_when_offsite_is_off(self, tmp_path: Path):
        result, backup_dir = _cycle(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (backup_dir / ".last-success").is_file()
        assert not (backup_dir / ".last-offsite-success").exists()


@pytest.mark.parametrize("offsite", [False, True])
@pytest.mark.parametrize("acknowledged", [False, True])
def test_marker_only_archive_survives_failed_copies(
    tmp_path: Path, acknowledged: bool, offsite: bool
):
    import tarfile

    previous, current = "20261206_210000", "20261206_210100"
    marker = ".geolens-workspace-volume-v1"
    volume = b"a" * 32 + b"\n"
    (tmp_path / marker).write_bytes(volume)
    local = tmp_path / "backups"
    remote = tmp_path / "bucket"
    # No daily history or catalog marker to pin the older dump.
    local.mkdir()
    tiers = [remote / "daily", remote / "weekly"] if offsite else [local / "weekly"]
    for tier in tiers:
        _seed(tier, [f"geolens_{previous}.dump", f"globals-{previous}.sql"])
        with tarfile.open(tier / f"staging-{previous}.tar.gz", "w:gz") as tar:
            tar.add(tmp_path / marker, arcname="./" + marker)
    acknowledgment = local / ".allow-empty-staging"
    if acknowledged:
        acknowledgment.touch()

    setup = r"""
export COPYFILE_DISABLE=1
rm "$STAGING_DIR/object.tif"
cp "$BACKUP_DIR/../.geolens-workspace-volume-v1" "$STAGING_DIR/"
date() {
    if [ "$1" = "+%Y%m%d_%H%M%S" ]; then echo 20261206_210100; else command date "$@"; fi
}
if [ "$BACKUP_S3_ENABLED" = false ]; then
    ln() { [[ "$1" != */staging-*.tar.gz ]] && command ln "$@"; }
    cp() { [[ "$1" != */staging-*.tar.gz ]] && command cp "$@"; }
fi
bucket="$BACKUP_DIR/../bucket"
s3_list_prefix() {
    (cd "$bucket/$1" && printf '%s\0' *) > "$2"
}
aws() {
    case "$1 $2" in
        "configure set") return 0 ;;
        "s3 rm") rm "$bucket/${3#*/backups/}" ;;
        "s3 cp")
            if [ "$4" = - ]; then cat "$bucket/${3#*/backups/}"
            elif [[ "$3" = */staging-*.tar.gz ]]; then return 1
            else cp "$3" "$bucket/${4#*/backups/}"
            fi ;;
        *) return 1 ;;
    esac
}
"""
    result, _ = _cycle(tmp_path, s3_enabled=offsite, setup=setup)
    assert result.returncode != 0
    failure = "S3 upload failed for" if offsite else "could not write the weekly object"
    assert failure in result.stdout
    assert "expected staging files are missing" not in result.stdout
    assert acknowledgment.exists() == acknowledged
    assert (local / "daily" / f"staging-{current}.tar.gz").is_file()
    for tier in tiers:
        assert (tier / f"geolens_{current}.dump").is_file()
        assert (tier / f"globals-{current}.sql").is_file()
        assert not (tier / f"staging-{current}.tar.gz").exists()
        assert (tier / f"geolens_{previous}.dump").is_file()
        assert (tier / f"globals-{previous}.sql").is_file()
        with tarfile.open(tier / f"staging-{previous}.tar.gz") as tar:
            assert tar.extractfile("./" + marker).read() == volume


def _seed_earlier_good_set(backup_dir: Path, ids: str) -> tuple[str, set[str]]:
    ts = time.strftime("%Y%m%d") + "_000000"
    names = {f"geolens_{ts}.dump", f"globals-{ts}.sql", f"staging-{ts}.tar.gz"}
    _seed(backup_dir / "daily", sorted(names))
    (backup_dir / ".last-good-dump").write_text(f"{ts} {ids}".strip() + "\n")
    return ts, names


class TestLastDumpWithRecords:
    @pytest.mark.parametrize(
        ("marked_ids", "psql_row"),
        [
            (f"{_ID_A} {_ID_B}", "0|0|"),
            (f"{_ID_A} {_ID_B}", f"5|0|{_ID_C}"),
            (_ID_A, f"1|0|{_ID_C}"),
            ("", "0|0|"),
        ],
        ids=["empty", "new-records-only", "one-record-catalog", "old-marker"],
    )
    def test_the_days_good_set_survives(
        self, tmp_path: Path, marked_ids: str, psql_row: str | None
    ):
        good_ts, good_set = _seed_earlier_good_set(tmp_path / "backups", marked_ids)
        marker_before = (tmp_path / "backups" / ".last-good-dump").read_text()
        result, backup_dir = _cycle(tmp_path, psql_row=psql_row)
        assert result.returncode == 0, result.stdout + result.stderr
        assert good_set <= _names(backup_dir / "daily")
        assert (backup_dir / ".last-good-dump").read_text() == marker_before
        assert f"retention keeps {good_ts}" in result.stderr

    def test_with_no_marker_an_empty_catalog_keeps_the_prior_set(self, tmp_path: Path):
        good_ts, good_set = _seed_earlier_good_set(tmp_path / "backups", "")
        (tmp_path / "backups" / ".last-good-dump").unlink()
        result, backup_dir = _cycle(tmp_path, psql_row="0|0|")
        assert result.returncode == 0, result.stdout + result.stderr
        assert good_set <= _names(backup_dir / "daily")
        # Persisted, so the next empty cycle can't pick this cycle's dump.
        assert (backup_dir / ".last-good-dump").read_text() == f"{good_ts}\n"

    def test_a_failed_check_fails_the_cycle_and_keeps_the_marker(self, tmp_path: Path):
        good_ts, good_set = _seed_earlier_good_set(tmp_path / "backups", _ID_A)
        marker_before = (tmp_path / "backups" / ".last-good-dump").read_text()
        result, backup_dir = _cycle(tmp_path, psql_row=None)
        assert result.returncode != 0
        assert not (backup_dir / ".last-success").exists()
        assert good_set <= _names(backup_dir / "daily")
        assert (backup_dir / ".last-good-dump").read_text() == marker_before
        assert f"retention keeps {good_ts}" in result.stderr

    def test_a_failed_marker_write_fails_the_cycle(self, tmp_path: Path):
        result, backup_dir = _cycle(tmp_path, marker_publish_fails=True)
        assert result.returncode != 0
        assert not (backup_dir / ".last-success").exists()
        assert "could not record" in result.stdout

    def test_the_check_gets_the_marked_ids_and_logs_how_many_remain(
        self, tmp_path: Path
    ):
        good_ts, _ = _seed_earlier_good_set(tmp_path / "backups", f"{_ID_A} {_ID_B}")
        result, _ = _cycle(tmp_path, psql_row=f"5|0|{_ID_C}")
        args = (tmp_path / "psql-args").read_text().splitlines()
        assert f"ids={{{_ID_A},{_ID_B}}}" in args
        assert f"5 catalog records, 0 of the 2 sampled from {good_ts}" in result.stderr

    @pytest.mark.parametrize(
        "failure",
        [{"globals_fail": True}, {"s3_enabled": True, "cp_exit": 1}],
        ids=["globals", "offsite-upload"],
    )
    def test_a_failed_cycle_does_not_take_over(self, tmp_path: Path, failure: dict):
        good_ts, good_set = _seed_earlier_good_set(tmp_path / "backups", _ID_A)
        marker_before = (tmp_path / "backups" / ".last-good-dump").read_text()
        result, backup_dir = _cycle(
            tmp_path, psql_row=f"2|1|{_ID_A} {_ID_B}", **failure
        )
        assert result.returncode != 0
        assert good_set <= _names(backup_dir / "daily")
        assert (backup_dir / ".last-good-dump").read_text() == marker_before
        assert f"retention keeps {good_ts} rather than" in result.stdout

    @pytest.mark.parametrize(
        ("marked_ids", "psql_row"),
        [(f"{_ID_A} {_ID_B}", f"3|1|{_ID_A} {_ID_C}"), ("", f"1|0|{_ID_C}")],
        ids=["half-remain", "old-marker"],
    )
    def test_a_database_with_the_marked_records_takes_over(
        self, tmp_path: Path, marked_ids: str, psql_row: str
    ):
        _, good_set = _seed_earlier_good_set(tmp_path / "backups", marked_ids)
        result, backup_dir = _cycle(tmp_path, psql_row=psql_row)
        assert result.returncode == 0, result.stdout + result.stderr
        new_ts, *sample = (backup_dir / ".last-good-dump").read_text().split()
        assert " ".join(sample) == psql_row.split("|")[2]
        assert f"geolens_{new_ts}.dump" in _names(backup_dir / "daily")
        assert not good_set & _names(backup_dir / "daily")


def _healthcheck_command(compose_file: str) -> str:
    compose = yaml.safe_load((REPO_ROOT / compose_file).read_text(encoding="utf-8"))
    test = compose["services"]["backup"]["healthcheck"]["test"]
    assert test[0] == "CMD-SHELL"
    return test[1]


def _probe(backups: Path) -> int:
    command = _healthcheck_command("docker-compose.prod.yml")
    command = command.replace("${BACKUP_MAX_AGE_MINUTES:-1560}", "1560")
    command = command.replace("/backups/", f"{backups}/")
    return subprocess.run(
        ["sh", "-c", command], env={"PATH": "/usr/bin:/bin"}
    ).returncode


def _mark(backups: Path, name: str, age_hours: float) -> None:
    marker = backups / name
    marker.touch()
    then = time.time() - age_hours * 3600
    os.utime(marker, (then, then))


class TestBackupHealthcheck:
    def test_both_compose_files_share_one_probe(self):
        assert _healthcheck_command("docker-compose.yml") == _healthcheck_command(
            "docker-compose.prod.yml"
        )

    @pytest.mark.parametrize(
        ("last_success_age", "offsite_age", "healthy"),
        [
            (1, None, True),
            (1, 2, True),
            (1, 27, False),
            (27, None, False),
            (27, 1, False),
            (None, None, False),
        ],
        ids=[
            "offsite-never-enabled",
            "offsite-fresh",
            "offsite-stale",
            "local-stale",
            "local-stale-offsite-fresh",
            "no-backup-yet",
        ],
    )
    def test_probe(
        self,
        tmp_path: Path,
        last_success_age: float | None,
        offsite_age: float | None,
        healthy: bool,
    ):
        if last_success_age is not None:
            _mark(tmp_path, ".last-success", last_success_age)
        if offsite_age is not None:
            _mark(tmp_path, ".last-offsite-success", offsite_age)
        assert (_probe(tmp_path) == 0) is healthy


def test_verification_memory_stays_bounded_for_compressible_files(tmp_path: Path):
    """A small gzip stream can expand beyond the backup container's limit."""
    import sys
    import tarfile

    if sys.platform == "win32":
        pytest.skip("resource limits require a POSIX host")
    source = tmp_path / "zeros"
    with source.open("wb") as output:
        output.truncate(200 * 1024 * 1024)
    archive = tmp_path / "staging.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname="./zeros")
    inventory = tmp_path / "keys"
    inventory.write_text(b"zeros".hex() + "\n")
    harness = """
set -euo pipefail
psql() { :; }
python3() {
    shift
    "$PYTHON" -c '
import resource, sys
limit = 256 * 1024 * 1024
if sys.platform == "linux":
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
exec(sys.argv.pop(1))
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
if sys.platform == "darwin" and peak > limit:
    sys.exit(f"peak RSS {peak} bytes exceeds {limit}")
' "$@"
}
"""
    harness += (
        _extract_function("verify_staging_files") + '\nverify_staging_files "$1" "$2"\n'
    )
    result = subprocess.run(
        ["bash", "-c", harness, "_", str(archive), str(inventory)],
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHON": sys.executable,
            "POSTGRES_USER": "fixture",
            "POSTGRES_HOST": "fixture",
            "POSTGRES_DB": "fixture",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("offsite", [False, True])
def test_empty_after_expiry_requires_both_receipts_and_catalog_owner(tmp_path, offsite):
    import io
    import tarfile

    prefix = f"workspace/exports/{_ID_A}/"
    marker = ".geolens-workspace-volume-v1"
    receipt = {marker: b"a" * 32 + b"\n"}
    files = {prefix + "workspace.json.geolens-v1-" + "a" * 32: b"ready"}
    inventory = tmp_path / "keys"

    def archive(name, entries):
        path = tmp_path / name
        with tarfile.open(path, "w:gz") as tar:
            for key, data in entries.items():
                member = tarfile.TarInfo("./" + key)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        return path

    def history(
        previous,
        current=receipt,
        expired=prefix,
        provider="local",
        ready=(),
        error=None,
    ):
        inventory.write_text(
            (f"expired:{expired}\n" if expired else "")
            + "workspace\n"
            + "".join(key.encode().hex() + "\n" for key in ready)
        )
        old = archive("prior", previous)
        harness = "set -euo pipefail\n" + _extract_function("verify_staging_files")
        harness += '\nverify_staging_files "$1" "$2" "$2.db"\nverify_staging_files "$3" "" "$2.db"'
        (tmp_path / "keys.db").unlink(missing_ok=True)
        result = subprocess.run(
            [
                "bash",
                "-c",
                harness,
                "_",
                str(archive("today", current)) if current else "",
                str(inventory),
                "-" if offsite else str(old),
            ],
            input=old.read_bytes() if offsite else None,
            capture_output=True,
            env={"PATH": "/usr/bin:/bin", "STORAGE_PROVIDER": provider},
        )
        if error:
            assert result.returncode != 0
            assert error in result.stderr
            return None
        assert result.returncode == 0, result.stderr
        expected = b"metadata" if current else b"empty"
        assert result.stdout.splitlines()[0] == (b"exports" if ready else expected)
        return result.stdout.splitlines()[1]

    prior = receipt | files
    older = {marker: b"b" * 32 + b"\n", "seeds/one.csv": b"operator"}
    for missing in (files, files | {marker: older[marker]}):
        history(
            older,
            current=missing,
            expired="",
            ready=files,
            error=b"Missing or mismatched workspace volume identifier",
        )
    history(
        older,
        current=receipt,
        expired="",
        ready=files,
        error=b"Staging archive lacks 1 referenced file",
    )
    assert history(older, current=prior, expired="", ready=files) == b"durable"
    assert history(prior, current=prior, expired="", ready=files) == b"exports"
    newer = {f"workspace/exports/{_ID_B}/report.json.geolens-v1-" + "a" * 32: b"report"}
    assert history(prior | newer, current=receipt | newer, ready=newer) == b"exports"
    assert history(prior, current=receipt | newer, ready=newer) == b"empty"
    assert (
        history(prior, current=receipt | newer, expired="", ready=newer) == b"durable"
    )
    assert (
        history(prior, current=receipt | {"exports/scratch": b"temporary"}) == b"empty"
    )
    with tarfile.open(tmp_path / "today") as tar:
        assert tar.getnames() == ["./" + marker]
        restored = {marker: tar.extractfile("./" + marker).read()}
    assert history(prior, current=restored) == b"empty"
    assert history(prior, current={marker: b"b" * 32 + b"\n"}) == b"durable"
    assert history(receipt | {prefix + "workspace.json": b"operator"}) == b"durable"
    assert history(prior, current={}) == b"durable"
    assert history(prior, expired="") == b"durable"
    assert history(prior, expired=f"tenants/{_ID_B}/{prefix}") == b"durable"
    assert history(files) == b"durable"
    assert history(prior | {prefix + "notes": b"operator"}) == b"durable"
    assert history(prior | {"seeds/one.csv": b"data"}) == b"durable"
    assert history(prior | {marker: b"operator file"}) == b"durable"
    for provider in ("s3", "azure"):
        assert (
            history(receipt | {"seeds/one.csv": b"data"}, provider=provider)
            == b"durable"
        )
        assert history(prior, provider=provider) == b"empty"
