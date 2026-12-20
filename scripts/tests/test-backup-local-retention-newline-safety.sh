#!/usr/bin/env bash
# The LOCAL half of retention pruning had the
# same "env-derived value fed through a line-oriented tool" shape as the S3
# half (see test-backup-s3-retention-newline-safety.sh), reached a different
# way: dump_listing (renamed dump_listing_arrays) used to build its listing
# via `find "$dir" -maxdepth 1 -name "*.dump" -type f | while IFS= read -r
# dump; do ...`. find's own output is one pathname per line, so a single
# on-disk dump file whose NAME contains a literal embedded newline byte —
# exactly what `${POSTGRES_DB}_<timestamp>.dump` becomes when POSTGRES_DB
# itself carries one — already reads back as TWO separate `dump` values from
# that while-read loop, before the (also-vulnerable) sed timestamp
# extraction downstream ever got a chance to make it worse. The resulting
# "<ts>\t<path>" text blob was then filtered with grep, counted with wc,
# and sliced with head/cut/while-read — every one of those tools able to
# re-split a record on a newline that was never meant to be a record
# boundary.
#
# Measured against the actual earlier `dump_listing`/`prune_old_backups`
# on this exact fixture (not assumed): find's line-splitting happens to break
# the compound name into a real leading fragment (with the true directory
# prefix) and a bogus TRAILING fragment with no directory prefix at all, so
# the phantom record's `rm -f` targets a path that does not exist and silently
# no-ops — the real file survives THIS particular fixture by that accident,
# not by correctness. What the old code demonstrably gets wrong regardless:
# it logs "Pruning 2 old backup(s)" while only removing 1 real file (the
# phantom fragment counts toward `to_remove` and toward the log message), a
# silently inaccurate audit trail, and `dump_listing`'s listing itself
# depends on find's per-line output for correctness at all — a differently
# shaped embedded newline (e.g. one whose bogus trailing fragment DOES
# resolve to another real file's name) is one text-processing accident away
# from acting on the wrong path. The class fix (NUL-safe array enumeration)
# closes that dependency entirely rather than leaving it correct by luck.
#
# This test extracts the real log/dump_listing_arrays/newest_complete_ts/
# prune_old_backups/prune_orphaned_companions function bodies out of the
# shipped script (same awk-extraction technique as the S3 sibling test and
# scripts/tests/test-install-secret-generation.sh) and drives them directly
# against a real directory of crafted files — no live Postgres needed, this
# is pure retention-logic over on-disk names.
#
# Fixture (mirrors the S3 test's, on a local filesystem instead of an S3
# listing):
#   - one dump FILE whose actual name contains an embedded newline:
#     "evil_20240601_000000.dump\nreal_20260101_000000.dump" — the real,
#     protected timestamp (20260101_000000) is on the second line;
#   - its paired globals-20260101_000000.sql;
#   - an older, unpaired dump (veryold, 20240101_000000);
#   - a newer, unpaired dump with no globals (newpartial, 20260201_000000).
#
# With keep=1, the correct outcome is: veryold is pruned, and the protected
# dump, its globals, and newpartial all survive. Run:
#   bash scripts/tests/test-backup-local-retention-newline-safety.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="${REPO_ROOT}/scripts/backup-entrypoint.sh"
[ -f "$SCRIPT" ] || { echo "FAIL: cannot find backup-entrypoint.sh at $SCRIPT"; exit 1; }

WORKDIR="$(mktemp -d)"
cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT

pass=0
fail=0
check() {
    label="$1"; result="$2"
    if [ "$result" = "ok" ]; then
        printf "PASS: %s\n" "$label"
        pass=$((pass + 1))
    else
        printf "FAIL: %s\n" "$label"
        fail=$((fail + 1))
    fi
}
die() {
    echo "FAIL: $1" >&2
    exit 1
}

# --- Extract the functions under test ---
HARNESS="${WORKDIR}/harness.sh"
{
    echo 'set -euo pipefail'
    awk '/^log\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^backup_staging\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^verify_staging_files\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^dump_listing_arrays\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^newest_complete_ts\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^backup_period_key\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^mark_retained\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^prune_old_backups\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
    awk '/^prune_orphaned_companions\(\) \{/{f=1} f{print} f&&/^}/{exit}' "$SCRIPT"
} > "$HARNESS"

for fn in log dump_listing_arrays newest_complete_ts backup_period_key mark_retained prune_old_backups prune_orphaned_companions; do
    grep -q "^${fn}() {" "$HARNESS" \
        && check "extracted ${fn}() from the shipped script" "ok" \
        || check "extracted ${fn}() from the shipped script — not found in harness" "fail"
done
LINES="$(wc -l < "$HARNESS" | tr -d ' ')"
[ "$LINES" -gt 60 ] \
    && check "extracted harness is non-trivial (${LINES} lines)" "ok" \
    || check "extracted harness looks too small (${LINES} lines) — extraction likely broken" "fail"

# --- Fixture: crafted on-disk filenames, one with a real embedded newline
#     byte (bash ANSI-C quoting: $'...\n...' is one string, one filename) ---
DIR="${WORKDIR}/daily"
mkdir -p "$DIR"
PROTECTED_NAME=$'evil_20240601_000000.dump\nreal_20260101_000000.dump'
touch -- "${DIR}/${PROTECTED_NAME}"
: > "${DIR}/globals-20260101_000000.sql"
touch -- "${DIR}/veryold_20240101_000000.dump"
touch -- "${DIR}/newpartial_20260201_000000.dump"

# Sanity: confirm the fixture itself really did land as ONE file with an
# embedded newline (not two files, which would prove nothing about the bug).
DUMP_COUNT="$(find "$DIR" -maxdepth 1 -name '*.dump' -type f -print0 | grep -zc . || true)"
[ "$DUMP_COUNT" = "3" ] \
    && check "fixture has exactly 3 *.dump dirents (1 crafted + veryold + newpartial)" "ok" \
    || check "fixture has exactly 3 *.dump dirents — found ${DUMP_COUNT}" "fail"
[ -e "${DIR}/${PROTECTED_NAME}" ] \
    && check "the crafted embedded-newline filename exists as a single dirent" "ok" \
    || check "the crafted embedded-newline filename exists as a single dirent" "fail"

# --- Run: dump_listing_arrays, then prune_old_backups(keep=1), then
#     prune_orphaned_companions, all via the real extracted functions ---
bash -c '
set -euo pipefail
. "$1"
dump_listing_arrays "$2"
printf "DL_COUNT=%s\n" "${#DL_TS[@]}"
prune_old_backups "$2" "$3" day
prune_orphaned_companions "$2"
' _ "$HARNESS" "$DIR" 1 > "${WORKDIR}/run.log" 2>&1 \
    || { cat "${WORKDIR}/run.log" >&2; die "the extracted retention pipeline exited non-zero against the fixture"; }
cat "${WORKDIR}/run.log"

grep -q '^DL_COUNT=3$' "${WORKDIR}/run.log" \
    && check "dump_listing_arrays enumerated all 3 dumps as 3 array elements (the embedded-newline dump is ONE element, not two)" "ok" \
    || check "dump_listing_arrays enumerated all 3 dumps as 3 array elements — $(grep '^DL_COUNT=' "${WORKDIR}/run.log" || echo 'not found')" "fail"

[ ! -e "${DIR}/veryold_20240101_000000.dump" ] \
    && check "the genuine oldest unprotected dump (veryold) was pruned" "ok" \
    || check "the genuine oldest unprotected dump (veryold) was pruned" "fail"

[ -e "${DIR}/${PROTECTED_NAME}" ] \
    && check "the protected complete dump (embedded-newline filename) survived retention-1 pruning" "ok" \
    || check "the protected complete dump (embedded-newline filename) survived retention-1 pruning" "fail"

[ -e "${DIR}/globals-20260101_000000.sql" ] \
    && check "the protected dump's paired globals file survived the orphan pass" "ok" \
    || check "the protected dump's paired globals file survived the orphan pass" "fail"

[ -e "${DIR}/newpartial_20260201_000000.dump" ] \
    && check "the newer partial-upload dump (retention pressure) survived" "ok" \
    || check "the newer partial-upload dump (retention pressure) survived" "fail"

REMAINING="$(find "$DIR" -maxdepth 1 -type f -print0 | grep -zc . || true)"
[ "$REMAINING" = "3" ] \
    && check "exactly one file was pruned this cycle (veryold only; 3 of 4 remain)" "ok" \
    || check "exactly one file was pruned this cycle — ${REMAINING} of 4 remain" "fail"

# A directory name alone cannot identify worker files in old archives.
# shellcheck source=/dev/null
. "$HARNESS"
DAILY_DIR="$DIR"
STAGING_DIR="$WORKDIR/staging"
scratch=geolens_workspace_scratch_a1b2c3_d
mkdir -p "$STAGING_DIR/$scratch"
marker=.geolens-workspace-scratch-v1
printf temporary > "$STAGING_DIR/$scratch/data.parquet"
COPYFILE_DISABLE=1 tar czf "$DAILY_DIR/legacy.tar.gz" -C "$STAGING_DIR" .
if [ "$(verify_staging_files "$DAILY_DIR/legacy.tar.gz")" = durable ]; then
    check "unmarked historical contents count as durable" ok
else
    check "legacy operator files counted as scratch" fail
fi
printf '%s\n' "$scratch" > "$STAGING_DIR/$scratch/$marker"
archive="$(backup_staging 20260102_000000)"
[ -z "$archive" ] \
    && check "workspace scratch alone produces no archive" ok \
    || check "workspace scratch alone produced an archive" fail

nested=$'uploaded\nobjects'/"$scratch"
mkdir -p "$STAGING_DIR/$nested" "$WORKDIR/restored"
printf durable > "$STAGING_DIR/$nested/data.parquet"
printf '%s\n' "$scratch" > "$STAGING_DIR/$nested/$marker"
archive="$(backup_staging 20260103_000000)"
tar xzf "$archive" -C "$WORKDIR/restored"
[ ! -e "$WORKDIR/restored/$scratch" ] \
    && check "mixed archive omits root workspace scratch" ok \
    || check "mixed archive contains root workspace scratch" fail
[ "$(verify_staging_files "$archive")" = durable ] \
    && cmp -s "$WORKDIR/restored/$nested/data.parquet" "$STAGING_DIR/$nested/data.parquet" \
    && check "nested upload survives and counts as durable" ok \
    || check "nested upload missing or counted as scratch" fail

# Preserve unmarked operator directories and lookalike markers.
for id in unmarked symlink1 badbytes wrongdir; do
    name="geolens_workspace_scratch_$id"
    mkdir "$STAGING_DIR/$name"
    printf durable > "$STAGING_DIR/$name/data.parquet"
    case "$id" in
        unmarked)
            subdir="$name/"$'nested\nfolder'
            mkdir "$STAGING_DIR/$subdir"
            printf kept > "$STAGING_DIR/$subdir/data.parquet"
            ln -s .. "$STAGING_DIR/$subdir/parent" ;;
        symlink1)
            printf '%s\n' "$name" > "$WORKDIR/target"
            ln -s "$WORKDIR/target" "$STAGING_DIR/$name/$marker" ;;
        badbytes) printf '%s\n\0' "$name" > "$STAGING_DIR/$name/$marker" ;;
        wrongdir) printf '%s\n' "$scratch" > "$STAGING_DIR/$name/$marker" ;;
    esac
done
# A regular file can have the exact scratch basename.
upload=geolens_workspace_scratch_abcd1234
printf upload > "$STAGING_DIR/$upload"
archive="$(backup_staging 20260104_000000)"
mkdir "$WORKDIR/operator"
tar xzf "$archive" -C "$WORKDIR/operator"
if [ -L "$WORKDIR/operator/$subdir/parent" ] && \
    cmp -s "$WORKDIR/operator/$subdir/data.parquet" "$STAGING_DIR/$subdir/data.parquet"; then
    check "operator directory preserves nested files and symlinks" ok
else
    check "operator directory lost nested files or symlinks" fail
fi
for id in unmarked symlink1 badbytes wrongdir; do
    name="geolens_workspace_scratch_$id"
    if [ "$(tar xOzf "$archive" "./$name/data.parquet" 2>/dev/null)" = durable ]; then
        check "$id directory survives" ok
    else
        check "$id directory missing" fail
    fi
done
[ "$(tar xOzf "$archive" "./$upload")" = upload ] \
    && check "root file with a scratch basename survives" ok \
    || check "root file with a scratch basename missing" fail

printf "\n%d passed, %d failed\n" "$pass" "$fail"
[ "$fail" -eq 0 ] || exit 1
