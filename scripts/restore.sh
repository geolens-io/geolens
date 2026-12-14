#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# shellcheck source=scripts/lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"

# Read only the four values this script needs from .env with get_env_value's
# awk parser, not by shell-sourcing the file. Compose's own `.env` parser and
# `sh` disagree about the same file: install.sh writes values verbatim (an
# operator-typed admin password can legally contain a space), and `.` executes
# the rest of such a line as a command. Under `set -e` that is a 127 exit
# before this disaster-recovery entry point has validated anything; a value
# containing backticks or $(...) is executed with the operator's privileges.
# Sourcing would also pull in every other secret in the file when only these
# four are read.
#
# Assign to each target only when get_env_value reports the key is present in
# .env (exit 0). A setting supplied purely through the process environment
# (`POSTGRES_DB=production scripts/restore.sh ...`, omitted from .env) must
# not be overwritten with an empty string; get_env_value returns 1 for
# "missing", distinct from "present but empty". The `if` guard is exempt from
# `set -e`, and assigning the real target only inside it preserves the
# inherited value.
#
# Assign straight into each target via env_value_into rather than
# `_v="$(get_env_value ...)"`: command substitution strips a trailing newline,
# so a decoded POSTGRES_DB with a trailing \n escape would lose that byte at
# the assignment.
if [ -f "$PROJECT_ROOT/.env" ]; then
    env_value_into COMPOSE_FILE COMPOSE_FILE "$PROJECT_ROOT/.env" || true
    env_value_into POSTGRES_USER POSTGRES_USER "$PROJECT_ROOT/.env" || true
    env_value_into POSTGRES_DB POSTGRES_DB "$PROJECT_ROOT/.env" || true
    env_value_into GEOLENS_RUNTIME_DB_ROLE GEOLENS_RUNTIME_DB_ROLE "$PROJECT_ROOT/.env" || true
fi

# Use the shared compose() wrapper (scripts/lib/common.sh) rather than a local
# COMPOSE=(...) array: Compose also needs the project directory for its own
# .env-driven controls (COMPOSE_PROJECT_NAME, COMPOSE_PROFILES); see compose()
# in common.sh. PROJECT_ROOT, set above before common.sh was sourced, is what
# the wrapper uses.

# Argument validation
if [ $# -ne 1 ]; then
    echo "Usage: $0 <backup-file>" >&2
    exit 1
fi

BACKUP_FILE="$1"

if [ ! -f "$BACKUP_FILE" ]; then
    echo "Error: Backup file not found: $BACKUP_FILE" >&2
    exit 1
fi

# Validate backup integrity before restore
# Read stdin by omitting the filename: the literal "-" alias is not documented
# for pg_restore and PG 18 rejects it as a filename.
#
# Use `-f /dev/null`, not `--list`: the -Fc table of contents sits at the
# front of the archive, so `--list` reports a truncated dump as valid (a
# 60%-truncated dump passes). A short dump passing this gate would stop api and
# worker and build a second copy of the database before failing partway.
# `-f /dev/null` forces every data block to be read
# and decompressed, at the cost of one extra stream of the dump into the
# container (~0.1s per 20 MB).
echo "Validating backup integrity..."
if ! _validate_err="$(compose exec -T db \
    pg_restore -f /dev/null < "$BACKUP_FILE" 2>&1 > /dev/null)"; then
    echo "ERROR: Backup file is corrupt, truncated, or invalid: $BACKUP_FILE" >&2
    # The reason tells a damaged file from one written by a newer pg_dump,
    # which needs a newer pg_restore rather than another backup.
    _validate_err="$(printf '%s\n' "$_validate_err" | tr -d '\r' | awk '
        NF && first == "" { first = $0 }
        tolower($0) ~ /error/ && err == "" { err = $0 }
        END { print (err != "" ? err : first) }')"
    [ -z "$_validate_err" ] || echo "  ${_validate_err}" >&2
    echo "pg_restore could not read the archive end-to-end. Aborting restore" >&2
    echo "BEFORE dropping anything — the existing database is untouched." >&2
    exit 1
fi
echo "Backup validation passed (archive read end-to-end)."
echo ""

# Configuration with defaults
POSTGRES_USER="${POSTGRES_USER:-geolens}"
POSTGRES_DB="${POSTGRES_DB:-geolens}"

# The swap renames POSTGRES_DB from the postgres database, and PostgreSQL
# refuses to rename the database a session is connected to; the templates are
# not GeoLens databases.
case "$POSTGRES_DB" in
    postgres | template0 | template1)
        echo "ERROR: POSTGRES_DB is ${POSTGRES_DB}, which restore.sh cannot replace." >&2
        echo "Restore into a database of its own. Nothing was stopped or changed." >&2
        exit 1
        ;;
esac

# The command line compose() runs, shell-quoted, for commands printed to the
# operator, so they carry the same -f and --project-directory arguments.
compose_cmdline() (
    # shellcheck disable=SC2329 # compose() calls it
    docker() {
        local _line
        _line="$(printf '%q ' docker "$@")"
        printf '%s' "${_line% }"
    }
    compose "$@"
)

# Sibling-artifact lookup. Both the object-storage archive and the globals
# dump are written by backup-entrypoint.sh next to the dump with the same
# timestamp, so one parse serves both (the staging block near the end of this
# script reuses it). The dump name is <db>_<YYYYmmdd_HHMMSS>.dump.
_dump_dir="$(cd "$(dirname "$BACKUP_FILE")" && pwd)"
_dump_base="$(basename "$BACKUP_FILE")"
# Anchored at the end of the name: a leftmost `grep -oE ... | head -n1` would
# match inside $POSTGRES_DB whenever the database name carried its own
# 8-digit_6-digit run, sending every sibling lookup down the unpaired-fallback
# path.
#
# The match is bash `=~`, not `printf '%s' "$_dump_base" | sed -nE '...p'`.
# `_dump_base` is `basename "$BACKUP_FILE"`, and a POSTGRES_DB with an
# embedded newline puts one inside it intact (basename does not strip it, and
# `$(...)` only strips a trailing newline). sed would read it as multiple
# lines and could print more than one match, so `$_ts` would stop being a
# single timestamp and the paired-artifact lookups below would silently fall
# back to "unpaired". `[[ str =~ regex ]]` matches the whole string in one
# shot, so an embedded newline can only make the anchored pattern fail (as
# with any other name this script cannot parse), never yield a second match.
if [[ "$_dump_base" =~ ^.*_([0-9]{8}_[0-9]{6})(\..*)?$ ]]; then
    _ts="${BASH_REMATCH[1]}"
else
    _ts=""
fi

# Roles are cluster objects and travel in globals-<ts>.sql, never in
# the dump. Report BEFORE the destructive --clean rather than after: replaying
# globals is a pre-restore step, and on a fresh cluster a restore that runs
# without it lands every object owned by the restoring user with no tenant
# grants. Non-fatal — a same-cluster restore (the common case) already has its
# roles, and only the roles the globals dump would actually create are checked.
_globals_dump=""
if [ -n "$_ts" ] && [ -f "${_dump_dir}/globals-${_ts}.sql" ]; then
    _globals_dump="${_dump_dir}/globals-${_ts}.sql"
fi
if [ -n "$_globals_dump" ]; then
    # Unquoted identifiers only: pg_dumpall quotes names that need it, and the
    # GeoLens roles never do. Restricting to [A-Za-z0-9_] also keeps the names
    # safe to inline in the query below.
    _globals_roles="$(grep -oE '^CREATE ROLE [A-Za-z0-9_]+' "$_globals_dump" | awk '{print $3}' | sort -u || true)"
    if [ -n "$_globals_roles" ]; then
        _role_array="$(printf '%s\n' "$_globals_roles" | sed "s/.*/'&'/" | paste -sd, -)"
        _missing_roles="$(compose exec -T db \
            psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc \
            "SELECT r FROM unnest(ARRAY[${_role_array}]::text[]) r
             WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r);" \
            2>/dev/null | tr -d '\r' | paste -sd' ' - || true)"
        if [ -n "${_missing_roles// /}" ]; then
            echo "WARNING: this cluster is missing roles that the paired globals dump defines:"
            echo "           ${_missing_roles}"
            echo "         Replay them BEFORE continuing, or restored objects will carry"
            echo "         neither their owners nor their grants (RUNBOOK.md"
            echo "         §\"Role reconstruction after a fresh-cluster restore\"):"
            echo ""
            echo "           $(compose_cmdline exec -T db psql -U "$POSTGRES_USER" -d postgres) \\"
            echo "             < $(printf '%q' "$_globals_dump")"
            echo ""
        else
            echo "Paired globals dump found (${_globals_dump##*/}); every role it defines already exists."
        fi
    fi
fi

# The dump is restored into a new, empty database that replaces POSTGRES_DB
# only once the restore has succeeded. pg_restore --clean over the live
# database cannot do that: objects the dump does not know (a table a later
# migration added with a foreign key to a dumped one) block the drops, and
# pg_restore carries on, leaving part old and part new.
# Identifiers longer than 63 bytes are truncated, which could alias the
# original's name, so a long POSTGRES_DB gets fixed names instead.
_restore_ts="$(date -u +%Y%m%d_%H%M%S)"
NEW_DB="${POSTGRES_DB}_restoring_${_restore_ts}"
KEPT_DB="${POSTGRES_DB}_before_restore_${_restore_ts}"
if [ "$(($(printf '%s' "$KEPT_DB" | LC_ALL=C wc -c)))" -gt 63 ]; then
    NEW_DB="geolens_restoring_${_restore_ts}"
    KEPT_DB="geolens_before_restore_${_restore_ts}"
fi

# Every session this run opens carries its application name, which lets the
# cleanup find and end one still running in the container after this script's
# docker client was killed: killing the client leaves the process inside
# running, and it could otherwise connect again after the original was put
# back.
RESTORE_APP="geolens-restore-${_restore_ts}"
db_exec() {
    compose exec -T -e "PGAPPNAME=${RESTORE_APP}" db "$@"
}

# Statements about whole databases run from the postgres maintenance database:
# PostgreSQL renames or drops a database only while nobody is connected to it.
ORIG_OID=""
NEW_OID=""
cluster_psql() {
    db_exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres \
        -v "app_name=${RESTORE_APP}" -v "target_db=${POSTGRES_DB}" \
        -v "new_db=${NEW_DB}" -v "kept_db=${KEPT_DB}" \
        -v "orig_oid=${ORIG_OID}" -v "new_oid=${NEW_OID}" "$@"
}

# Compose 2.20.3 rejects custom ps templates. Get all IDs (including
# `compose run` one-offs) and check the state of each container directly.
# The db container must exist even on a stack without api or worker.
running_writers() {
    local _output
    local -a _ids
    _output="$(compose ps -aq 2>/dev/null)" || return 1
    [ -n "$_output" ] || return 1
    read -r -a _ids <<< "${_output//$'\n'/ }"
    docker inspect --type container --format \
        '{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Status}}|{{index .Config.Labels "com.docker.compose.oneoff"}}' \
        -- "${_ids[@]}" 2>/dev/null |
        awk -F'|' -v expected="${#_ids[@]}" -v scope="${1:-all}" '
            NF != 3 || $1 == "" { exit 1 }
            $1 == "api" || $1 == "worker" {
                if ($2 ~ /^(created|exited|dead)$/) next
                if ($2 != "running" || tolower($3) !~ /^(true|false)$/) exit 1
                if (scope == "all" || tolower($3) == "false") print $1
            }
            END { if (NR != expected) exit 1 }
        ' | sort -u
}

# A one-off must block the restore but never cause a stopped service to start.
running_writer_services() {
    running_writers services
}

# The restored copy is built next to the original, which keeps its space until
# the operator drops it, so the volume must hold a second copy. Running out
# partway does more than fail the restore: PostgreSQL stops when it cannot
# write WAL and its crash recovery fails on the same full disk, which takes the
# original offline too. The copy is estimated as the larger of the database's
# size and DUMP_FLOOR times the dump, or, when the dump is larger than the
# database (a restore onto a new install, over a nearly empty database), as
# DUMP_EXPANSION times the dump: a -Fc dump is compressed and holds no index
# data. Restoring generated GeoLens-shaped tables into the db image gave
# restored-to-dump ratios of 4.5 for points with a GiST index, 4.1 for a mix
# of points, polygons, embeddings and attributes, and 2.1 for polygons or
# embeddings alone, but 20 for repetitive text under a trigram index, so the
# estimate can still fall short for data like that. The floor stays under the
# lowest ratio, 2.1, so it never outgrows a rollback, where the database is
# about the size the dump restores to. On top come
# the WAL the load writes before a checkpoint recycles it (about as much as the
# data, up to max_wal_size) and a tenth for the temporary files index builds
# sort in. A check that cannot run warns and goes on rather than block a
# restore because the image lacks df, and RESTORE_SKIP_DISK_CHECK=1 turns a
# refusal into a warning for an operator who knows the volume has room.
DUMP_EXPANSION=5
DUMP_FLOOR=2
_mb_up() { printf '%s MB' "$((($1 + 1048575) / 1048576))"; }
_disk_preflight() {
    local _row _db_bytes _wal_max _dir _dump_bytes _avail_kb _base _wal _need _avail
    _row="$(cluster_psql -q -tA 2>/dev/null <<'EOSQL' | tr -d '\r'
SELECT pg_database_size(d.oid) AS disk_preflight,
       pg_size_bytes(current_setting('max_wal_size')),
       COALESCE(NULLIF(pg_tablespace_location(d.dattablespace), ''),
                current_setting('data_directory'))
FROM pg_database AS d WHERE d.datname = :'target_db';
EOSQL
)" || _row=""
    IFS='|' read -r _db_bytes _wal_max _dir <<< "$_row"
    case "${_db_bytes}:${_wal_max}" in
        *[!0-9:]* | :* | *:)
            echo "WARNING: could not read the size of ${POSTGRES_DB}, so the free disk space"
            echo "         was not checked. The restore needs room for a second copy of it."
            return 0 ;;
    esac
    _avail_kb="$(db_exec df -Pk -- "$_dir" 2>/dev/null | awk 'NR == 2 { print $4 }')" \
        || _avail_kb=""
    case "$_avail_kb" in
        "" | *[!0-9]*)
            echo "WARNING: could not run df in the db container, so the free disk space"
            echo "         was not checked. The restore needs room for a second copy of"
            echo "         ${POSTGRES_DB}, which takes $(_mb_up "$_db_bytes") now."
            return 0 ;;
    esac
    _dump_bytes="$(($(wc -c < "$BACKUP_FILE")))"
    _base="$_db_bytes"
    if [ "$_dump_bytes" -gt "$_db_bytes" ]; then
        _base="$((_dump_bytes * DUMP_EXPANSION))"
    elif [ "$((_dump_bytes * DUMP_FLOOR))" -gt "$_base" ]; then
        _base="$((_dump_bytes * DUMP_FLOOR))"
    fi
    _wal="$_wal_max"
    [ "$_base" -ge "$_wal" ] || _wal="$_base"
    _need="$((_base + _wal + _base / 10))"
    _avail="$((_avail_kb * 1024))"
    if [ "$_avail" -lt "$_need" ]; then
        if [ "${RESTORE_SKIP_DISK_CHECK:-}" = "1" ]; then
            echo "WARNING: the restore needs about $(_mb_up "$_need") free on the volume holding"
            echo "         ${_dir}, and $((_avail / 1048576)) MB is free. Going ahead because"
            echo "         RESTORE_SKIP_DISK_CHECK=1."
            return 0
        fi
        echo "ERROR: not enough free disk space to restore ${POSTGRES_DB}. The restore builds" >&2
        echo "a second copy next to the original and needs about $(_mb_up "$_need") free on the" >&2
        echo "volume holding ${_dir}: $(_mb_up "$_base") for the copy and the rest for WAL" >&2
        echo "and index builds. $((_avail / 1048576)) MB is free. Nothing was stopped or changed." >&2
        echo "Free space or grow that volume, then run the restore again. A database an" >&2
        echo "earlier restore kept (${POSTGRES_DB}_before_restore_<timestamp>) holds its" >&2
        echo "space until you drop it. The need is an estimate: if you know the volume" >&2
        echo "has room, run the restore again with RESTORE_SKIP_DISK_CHECK=1." >&2
        exit 1
    fi
    echo "Free disk space: $((_avail / 1048576)) MB; the restore needs about $(_mb_up "$_need")."
}
_disk_preflight

# With the shipped configuration PostgreSQL logs to files under its data
# directory; the container's output gets only what it cannot write there. The
# log directory and each file's size and first 64 bytes (hex; empty when the
# role cannot read files or the file went away) are recorded now, so a failed
# run reads only what the server wrote since. Empty when the server does not
# log to files or the lookup fails.
DB_LOG_DIR=""
DB_LOG_SIZES=""
_db_log_lines="$(cluster_psql -q -tA 2>/dev/null <<'EOSQL' | tr -d '\r'
SELECT current_setting('logging_collector')::bool AS collector_on
\gset
\if :collector_on
SELECT CASE WHEN current_setting('log_directory') LIKE '/%'
            THEN current_setting('log_directory')
            ELSE current_setting('data_directory') || '/' || current_setting('log_directory')
       END AS log_dir_preflight;
SELECT l.size || '|'
       || CASE WHEN l.size > 0 AND ((SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
                                    OR pg_has_role(current_user, 'pg_read_server_files', 'member'))
               THEN COALESCE(encode(pg_read_binary_file(
                        CASE WHEN current_setting('log_directory') LIKE '/%'
                             THEN current_setting('log_directory')
                             ELSE current_setting('data_directory') || '/' || current_setting('log_directory')
                        END || '/' || l.name, 0, LEAST(l.size, 64), true), 'hex'), '')
               ELSE ''
          END || '|' || l.name
FROM pg_ls_logdir() AS l;
\endif
EOSQL
)" || _db_log_lines=""
if [ -n "$_db_log_lines" ]; then
    DB_LOG_DIR="${_db_log_lines%%$'\n'*}"
    [ "$DB_LOG_DIR" = "$_db_log_lines" ] || DB_LOG_SIZES="${_db_log_lines#*$'\n'}"
fi
# The container's output holds its whole history, so its line count now marks
# where this run starts; empty when Compose cannot print it.
DB_OUTPUT_LINES="$(compose logs --no-color db </dev/null 2>/dev/null | wc -l | tr -d ' ')" \
    || DB_OUTPUT_LINES=""

echo "Stopping API to prevent write conflicts during restore..."
WRITERS_BEFORE_KNOWN=1
WRITERS_BEFORE="$(running_writer_services)" || { WRITERS_BEFORE=""; WRITERS_BEFORE_KNOWN=0; }
# A writer still running during the restore commits into the database being
# replaced, and those commits stay behind in the kept copy. The stop can fail
# with none left running (a Compose file without these services) and succeed
# with one left (a `compose run -d worker` one-off), so what decides is whether
# Compose still reports one running, or cannot say. Only what was running
# before restarts.
compose stop api worker 2>/dev/null || true
if ! _still_running="$(running_writers)" || [ -n "$_still_running" ]; then
    if [ -n "$WRITERS_BEFORE" ]; then
        # shellcheck disable=SC2086 # one service name per word
        compose start $WRITERS_BEFORE >/dev/null 2>&1 || true
    fi
    echo "ERROR: api/worker are still running or Compose cannot say; refusing to" >&2
    echo "restore under running writers. Nothing was dropped or restored." >&2
    if [ "$WRITERS_BEFORE_KNOWN" = "0" ]; then
        echo "Compose could not say which were running before the stop, so api and" >&2
        echo "worker may have been stopped. Start them with:" >&2
        echo "  $(compose_cmdline start api worker)" >&2
    fi
    exit 1
fi

# Puts the original database back under POSTGRES_DB. Both databases are found
# by OID, not name, so the undo is right however far the swap got, including a
# swap that committed in the container after the docker client running it was
# killed. Any statement of this run still running there is ended first, so the
# state cannot change under the undo. A copy that still has its restore name
# and was never swapped in is dropped. One that was is renamed aside and kept,
# since a client may have written to it under POSTGRES_DB, and the undo prints
# restored-copy-kept. One that another session renamed may have been
# POSTGRES_DB too, so it is kept where it is and the undo prints
# restored-copy-renamed with its current name.
# Without the new database's OID nothing is dropped: a CREATE DATABASE that
# failed because the name was taken must not remove that database.
# The swap back checks before COMMIT that each name holds the database it
# expects, since the names are read before its transaction. ON_ERROR_STOP keeps
# the restored copy when the swap back fails, since it then still holds the
# name POSTGRES_DB.
_undo_restore() {
    cluster_psql -q <<'EOSQL'
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
WHERE application_name = :'app_name' AND pid <> pg_backend_pid()
\g /dev/null
SELECT :'new_oid' <> '' AS new_oid_known
\gset
\if :new_oid_known
SELECT
    COALESCE((SELECT datname::text FROM pg_database WHERE oid = :'orig_oid'::oid), '')
        AS orig_name,
    COALESCE((SELECT datname::text FROM pg_database WHERE oid = :'new_oid'::oid), '')
        AS restored_name
\gset
SELECT :'restored_name' = :'target_db' AS swapped, :'orig_name' <> '' AS orig_present
\gset
\if :swapped
\if :orig_present
BEGIN;
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
WHERE datname = :'target_db' AND pid <> pg_backend_pid()
\g /dev/null
ALTER DATABASE :"target_db" RENAME TO :"new_db";
ALTER DATABASE :"orig_name" RENAME TO :"target_db";
SELECT NOT (
    EXISTS (SELECT 1 FROM pg_database WHERE datname = :'new_db' AND oid = :'new_oid'::oid)
    AND EXISTS (SELECT 1 FROM pg_database WHERE datname = :'target_db' AND oid = :'orig_oid'::oid)
) AS swap_back_wrong
\gset
\if :swap_back_wrong
DO $error$
BEGIN
    RAISE EXCEPTION 'the databases changed names during the swap back; nothing was renamed.';
END
$error$;
\endif
COMMIT;
\echo restored-copy-kept
\else
DO $error$
BEGIN
    RAISE EXCEPTION 'the original database is gone; leaving the restored copy in place.';
END
$error$;
\endif
\else
SELECT format('DROP DATABASE %I WITH (FORCE)', datname)
FROM pg_database WHERE oid = :'new_oid'::oid AND datname = :'new_db'
\gexec
SELECT COALESCE((SELECT datname::text FROM pg_database WHERE oid = :'new_oid'::oid), '')
    AS copy_name
\gset
SELECT :'copy_name' <> '' AS copy_left
\gset
\if :copy_left
\echo restored-copy-renamed :copy_name
\endif
\endif
\endif
EOSQL
}

# Where the original and the restored copy are now, as "<original> <copy>":
# each is target (named POSTGRES_DB), kept, new, other or gone.
_restore_state() {
    cluster_psql -q -tA <<'EOSQL'
SELECT COALESCE((
        SELECT CASE datname WHEN :'target_db' THEN 'target' WHEN :'kept_db' THEN 'kept'
                            ELSE 'other' END
        FROM pg_database WHERE oid = :'orig_oid'::oid
    ), 'gone') || ' ' || COALESCE((
        SELECT CASE datname WHEN :'target_db' THEN 'target' WHEN :'new_db' THEN 'new'
                            ELSE 'other' END
        FROM pg_database
        WHERE oid = NULLIF(:'new_oid', '')::oid OR (:'new_oid' = '' AND datname = :'new_db')
    ), 'gone');
EOSQL
}

# Whether POSTGRES_DB still has the OID this run recorded at the start: 0 yes,
# 1 no, 2 when the lookup fails.
_target_unchanged() {
    local _now
    _now="$(cluster_psql -q -tA <<'EOSQL'
SELECT EXISTS (
    SELECT 1 FROM pg_database WHERE datname = :'target_db' AND oid = :'orig_oid'::oid
) AS target_unchanged;
EOSQL
)" || return 2
    case "$(printf '%s' "$_now" | tr -d '[:space:]')" in
        t) return 0 ;;
        f) return 1 ;;
        *) return 2 ;;
    esac
}

# The original's current name; empty when it is gone or the lookup fails.
_original_name() {
    cluster_psql -q -tA 2>/dev/null <<'EOSQL' || true
SELECT datname FROM pg_database WHERE oid = :'orig_oid'::oid;
EOSQL
}

# Runs a command as a background job under job control, which gives it its own
# process group. A Ctrl-C signals the terminal's whole foreground group, and
# docker compose turns SIGINT and SIGTERM back on even when started with them
# ignored, so in the foreground a second Ctrl-C would kill the undo's client
# partway through.
_in_own_group() {
    local rc=0
    set -m
    "$@" &
    wait "$!" || rc=$?
    set +m
    return "$rc"
}

# A double-quoted SQL identifier, for the commands printed to the operator.
_sql_ident() {
    printf '"%s"' "${1//\"/\"\"}"
}

# A database named NEW_DB that this run cannot prove it created: CREATE
# DATABASE may have failed because another run already held the name.
_report_unconfirmed_new_db() {
    echo "${POSTGRES_DB} is the original database. A database named ${NEW_DB}"
    echo "exists, but this run couldn't confirm it created it, so it prints no"
    echo "command to drop it. Check that it is empty and that no other restore is"
    echo "using it before you drop it."
}

# The restored copy, now named NEW_DB, may have held POSTGRES_DB: the swap or
# a swap back can commit before its client fails.
_report_copy_may_hold_writes() {
    echo "A client may have written to the restored copy while it was ${POSTGRES_DB}."
    echo "Check it for writes and recover any you need, then drop it with:"
    echo "  $(compose_cmdline exec -T db dropdb -U "$POSTGRES_USER" -- "$NEW_DB")"
}

# Says where each database is after a failed undo and the next safe step. It
# never suggests dropping a database unless the original holds POSTGRES_DB.
# The lookup runs in the foreground after the header is printed: if it hangs,
# a Ctrl-C ends only its client, and the report falls back to the message that
# drops nothing.
_report_failed_undo() {
    local _state _psql
    _psql="$(compose_cmdline exec -T db psql -U "$POSTGRES_USER" -d postgres)"
    echo "ERROR: the restore failed and putting the original database back failed" >&2
    echo "too. Leaving api/worker STOPPED. Checking which database holds which name..." >&2
    _state="$(_restore_state 2>/dev/null | tr -d '\r')" || _state=""
    case "$_state" in
        "target gone")
            echo "${POSTGRES_DB} is the original database, and the restored copy is gone." >&2
            echo "Nothing is left to undo." >&2
            ;;
        "target new")
            if [ -n "$NEW_OID" ]; then
                echo "${POSTGRES_DB} is the original database. The restored copy is" >&2
                echo "left as ${NEW_DB}." >&2
                _report_copy_may_hold_writes >&2
            else
                _report_unconfirmed_new_db >&2
            fi
            ;;
        "kept target")
            echo "${POSTGRES_DB} is the restored copy, and the original database is" >&2
            echo "${KEPT_DB}." >&2
            echo "With nothing else connected to either, rename them back in one transaction:" >&2
            echo "  ${_psql} -c $(printf '%q' "BEGIN; ALTER DATABASE $(_sql_ident "$POSTGRES_DB") RENAME TO $(_sql_ident "$NEW_DB"); ALTER DATABASE $(_sql_ident "$KEPT_DB") RENAME TO $(_sql_ident "$POSTGRES_DB"); COMMIT;")" >&2
            echo "Only once ${POSTGRES_DB} is the original again, deal with the copy, ${NEW_DB}." >&2
            _report_copy_may_hold_writes >&2
            ;;
        "gone target")
            echo "The original database no longer exists. ${POSTGRES_DB} is the restored" >&2
            echo "copy and the only one left: do not drop it. Fix the cause and run the" >&2
            echo "restore again, which keeps this copy as the database it replaces:" >&2
            echo "  $(printf '%q' "$SCRIPT_DIR/restore.sh") $(printf '%q' "$BACKUP_FILE")" >&2
            ;;
        *)
            echo "Could not tell which database holds which name. In psql, run" >&2
            echo "SELECT oid, datname FROM pg_database: the original database has OID" >&2
            echo "${ORIG_OID} and the restored copy OID ${NEW_OID:-unknown} (named ${NEW_DB} when" >&2
            echo "it was created). Drop nothing until ${POSTGRES_DB} names the original again." >&2
            echo "  ${_psql}" >&2
            ;;
    esac
}

# What the server wrote to its log files since DB_LOG_SIZES was recorded. The
# recorded size is an offset only while the file still starts with the bytes
# recorded for it: a file that is new, shorter, or rotated and regrown (the
# shipped configuration truncates a weekday's file on rotation) counts whole,
# as does one whose start was not recorded. Prints nothing when the files
# cannot be read. `compose cp` also reads them from a stopped or restarting
# container.
_db_log_since_start() {
    local _tmp _f _old _hex _n
    [ -n "$DB_LOG_DIR" ] || return 0
    _tmp="$(mktemp -d)" || return 0
    if compose cp "db:${DB_LOG_DIR}/." "$_tmp" >/dev/null 2>&1; then
        for _f in "$_tmp"/*; do
            [ -f "$_f" ] || continue
            _old=""
            _hex=""
            _n="$(printf '%s\n' "$DB_LOG_SIZES" \
                | awk -F'|' -v n="${_f##*/}" '$3 == n { print $1 "|" $2; exit }')"
            if [ -n "$_n" ]; then
                _old="${_n%%|*}"
                _hex="${_n#*|}"
            fi
            if [ -n "$_old" ] && [ -n "$_hex" ] \
               && [ "$(($(wc -c < "$_f")))" -ge "$_old" ] \
               && [ "$(head -c "$((${#_hex} / 2))" "$_f" | od -An -v -tx1 | tr -d ' \n')" = "$_hex" ]; then
                tail -c "+$((_old + 1))" "$_f"
            else
                cat "$_f"
            fi
        done
    fi
    rm -rf "$_tmp"
}

# The EXIT trap restarts api/worker only after the restore and the grant
# reconciliation below both succeed. On any other exit it puts the original
# database back and leaves api/worker stopped: the run may be a rollback whose
# previous release must not boot against the database it was restoring over.
# The undo runs first and with errors ignored, so a closed terminal or a
# broken pipe, which makes every later write fail, cannot stop it.
RESTORE_SUCCEEDED=0
NEW_DB_CREATED=0
TARGET_MOVED=0
_cleanup() {
    set +e
    trap '' INT TERM HUP PIPE QUIT
    # `trap` holds one handler per signal, so this trap (set below)
    # replaces common.sh's EXIT trap, which cleans up its env-snapshot
    # directory (see the top of common.sh). This cleanup takes over that
    # job too rather than leaking the directory.
    _env_snapshot_cleanup 2>/dev/null
    local _undo_rc=0 _undo_out="" _target_rc _orig_now _line _copy_fate="" _db_log
    local _start_rc=0 _start_err _running_now _failed="" _ps_ok=1
    if [ "$RESTORE_SUCCEEDED" != "1" ] && [ "$NEW_DB_CREATED" = "1" ]; then
        _undo_out="$(_in_own_group _undo_restore 2>&1)"
        _undo_rc=$?
    fi
    # The undo's marker is a line of its own and the first one wins: the
    # renamed copy's name follows its marker and can hold any text.
    while IFS= read -r _line; do
        _line="${_line%$'\r'}"
        case "$_line" in
            restored-copy-kept | "restored-copy-renamed "*) _copy_fate="$_line"; break ;;
        esac
    done <<< "$_undo_out"
    echo ""
    # A full disk stops PostgreSQL itself, and the client errors that follow
    # read as a lost connection.
    if [ "$RESTORE_SUCCEEDED" != "1" ]; then
        # The container's output carries what the server could not write to
        # its log file, the full-disk error among it.
        _db_log="$(_db_log_since_start
            [ -z "$DB_OUTPUT_LINES" ] || compose logs --no-color db </dev/null 2>/dev/null \
                | tail -n "+$((DB_OUTPUT_LINES + 1))")"
        case "${_db_log}${_undo_out}" in
            *"No space left on device"*)
                echo "The database server reported \"No space left on device\" during this run:" >&2
                echo "the volume holding its data is full, and PostgreSQL may have stopped." >&2
                echo "Free space on that volume or grow it, and check that the db service is" >&2
                echo "running again, before acting on anything below." >&2
                echo "" >&2
                ;;
            *)
                if ! db_exec pg_isready -q </dev/null >/dev/null 2>&1; then
                    echo "The database server is not answering. PostgreSQL stops when its disk" >&2
                    echo "fills up: check the free space on its volume and the server log in" >&2
                    echo "\$PGDATA/log before acting on anything below." >&2
                    echo "" >&2
                fi
                ;;
        esac
    fi
    if [ "$RESTORE_SUCCEEDED" = "1" ] && [ "$WRITERS_BEFORE_KNOWN" = "0" ]; then
        # Starting both could start a restore-test instance's worker (below).
        echo "Compose could not say which services were running before the restore,"
        echo "so none were started. Start the ones you run with:"
        echo "  $(compose_cmdline start api worker)"
    elif [ "$RESTORE_SUCCEEDED" = "1" ]; then
        # A restore-test instance keeps its worker stopped so its sweeps can't
        # delete objects in shared storage; a restore must not start it.
        if [ -n "$WRITERS_BEFORE" ]; then
            echo "Restarting services..."
            # Compose's progress lines go to stderr; they are shown only when
            # the start fails.
            # shellcheck disable=SC2086 # one service name per word
            { _start_err="$(compose start $WRITERS_BEFORE 2>&1 1>&3)"; } 3>&1
            _start_rc=$?
        fi
        for _svc in api worker; do
            printf '%s\n' "$WRITERS_BEFORE" | grep -qx "$_svc" \
                || echo "Leaving $_svc stopped: it was not running before the restore."
        done
        if [ "$_start_rc" -ne 0 ]; then
            if _running_now="$(running_writer_services)"; then
                for _svc in $WRITERS_BEFORE; do
                    printf '%s\n' "$_running_now" | grep -qx "$_svc" \
                        || _failed="${_failed:+$_failed }$_svc"
                done
            else
                _ps_ok=0
            fi
            if [ "$_ps_ok" -eq 0 ]; then
                echo "ERROR: the restore completed, but starting $(printf '%s\n' "$WRITERS_BEFORE" | paste -sd' ' -) returned an error" >&2
                echo "and Compose could not report which services are running:" >&2
            elif [ -n "$_failed" ]; then
                echo "ERROR: the restore completed, but these services did not start: ${_failed}" >&2
            else
                echo "ERROR: the restore completed, and $(printf '%s\n' "$WRITERS_BEFORE" | paste -sd' ' -)" >&2
                echo "report running, but starting them returned an error:" >&2
            fi
            printf '%s\n' "$_start_err" | tr -d '\r' | sed '/^$/d; s/^/  /' >&2
            if [ "$_ps_ok" -eq 0 ]; then
                echo "See which are running with:" >&2
                echo "  $(compose_cmdline ps)" >&2
                echo "and start any that are stopped with:" >&2
                # shellcheck disable=SC2086 # one service name per word
                echo "  $(compose_cmdline start $WRITERS_BEFORE)" >&2
            elif [ -n "$_failed" ]; then
                echo "Start them once the cause is fixed with:" >&2
                # shellcheck disable=SC2086 # one service name per word
                echo "  $(compose_cmdline start $_failed)" >&2
            fi
        fi
    elif [ "$NEW_DB_CREATED" = "0" ]; then
        echo "Leaving api/worker STOPPED: the restore stopped before it created a"
        echo "database, so no database was changed. Fix the cause and run the restore"
        echo "again."
    elif [ "$_undo_rc" -ne 0 ]; then
        printf '%s\n' "$_undo_out" >&2
        _report_failed_undo
    elif [ -z "$NEW_OID" ]; then
        echo "Leaving api/worker STOPPED: the restore stopped while creating ${NEW_DB}."
        echo "${POSTGRES_DB} was not changed. If a database named ${NEW_DB} exists, this"
        echo "run couldn't confirm it created it, so it prints no command to drop it."
        echo "Check that it is empty and that no other restore is using it before you"
        echo "drop it."
    else
        # The undo prints restored-copy-kept only after checking, before its
        # COMMIT, that POSTGRES_DB holds the original again; a swap that
        # committed before its client failed also reads as a moved target.
        # TARGET_MOVED is set only at the swap, so a run that stopped before it
        # never looked.
        _target_rc=0
        if [ "$_copy_fate" = restored-copy-kept ]; then
            :
        elif [ "$TARGET_MOVED" = "1" ]; then
            _target_rc=1
        else
            _target_unchanged || _target_rc=$?
        fi
        case "$_target_rc" in
            0)
                echo "Leaving api/worker STOPPED: the restore did not complete. The database"
                echo "${POSTGRES_DB} is the original, exactly as it was before this run."
                ;;
            1)
                echo "Leaving api/worker STOPPED: ${POSTGRES_DB} is no longer the database this"
                echo "restore started from, which has OID ${ORIG_OID}."
                _orig_now="$(_original_name | tr -d '\r')"
                [ -z "$_orig_now" ] \
                    || echo "The database this restore started from is now named ${_orig_now}."
                ;;
            *)
                echo "Leaving api/worker STOPPED: the restore did not complete, and this run"
                echo "could not check which database ${POSTGRES_DB} names now. The one it"
                echo "started from has OID ${ORIG_OID}."
                ;;
        esac
        case "$_copy_fate" in
            restored-copy-kept)
                echo "The restored copy had already replaced it and is kept as ${NEW_DB}."
                _report_copy_may_hold_writes
                ;;
            restored-copy-renamed*)
                echo "The restored copy (OID ${NEW_OID}) is now named ${_copy_fate#restored-copy-renamed }."
                echo "It was kept because this run can't tell whether a client wrote to it;"
                echo "check it before you drop it."
                ;;
            *) echo "The restored copy was dropped." ;;
        esac
        if [ "$_target_rc" = "0" ]; then
            echo "Fix the cause and run the restore again."
        else
            echo "Check which database should hold the name ${POSTGRES_DB} before running"
            echo "the restore again."
        fi
    fi
    [ "$_start_rc" -eq 0 ] || exit 1
}
trap _cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 131' QUIT
trap 'exit 141' PIPE
trap 'exit 143' TERM

echo "Creating the empty database ${NEW_DB} to restore into..."
ORIG_OID="$(cluster_psql -q -tA <<'EOSQL'
SELECT NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'target_db')
    AS target_missing,
    EXISTS (
        SELECT 1 FROM pg_database WHERE datname IN (:'new_db', :'kept_db')
    ) AS names_taken
\gset
\if :target_missing
    DO $error$
    BEGIN
        RAISE EXCEPTION 'the database named by POSTGRES_DB does not exist; nothing was restored.';
    END
    $error$;
\endif
\if :names_taken
    DO $error$
    BEGIN
        RAISE EXCEPTION 'a database with this run''s restore name already exists; wait a second and run the restore again.';
    END
    $error$;
\endif
SELECT oid AS restore_oid FROM pg_database WHERE datname = :'target_db';
EOSQL
)"
ORIG_OID="$(printf '%s' "$ORIG_OID" | tr -d '[:space:]')"
case "$ORIG_OID" in
    "" | *[!0-9]*) echo "ERROR: could not read the OID of ${POSTGRES_DB}." >&2; exit 1 ;;
esac
NEW_DB_CREATED=1

# The dump carries the schema objects but nothing that lives on the database
# object itself, which a rename leaves behind on the original. Copy the owner,
# encoding and locale, tablespace, connection limit, comment, database-level
# grants and every ALTER DATABASE / ALTER ROLE ... IN DATABASE setting.
# A setting is copied with SET ... FROM CURRENT after loading its stored text
# with set_config, so PostgreSQL parses it as it did when it was set (list
# values such as search_path included).
NEW_OID="$(cluster_psql -q -tA <<'EOSQL'
SELECT format(
    'CREATE DATABASE %I WITH TEMPLATE template0 OWNER %I ENCODING %L'
    ' LOCALE_PROVIDER %s LC_COLLATE %L LC_CTYPE %L%s TABLESPACE %I'
    ' CONNECTION LIMIT %s',
    :'new_db', pg_get_userbyid(d.datdba), pg_encoding_to_char(d.encoding),
    CASE d.datlocprovider WHEN 'i' THEN 'icu' WHEN 'b' THEN 'builtin' ELSE 'libc' END,
    d.datcollate, d.datctype,
    CASE d.datlocprovider
        WHEN 'i' THEN format(' ICU_LOCALE %L', d.datlocale)
            || CASE WHEN d.daticurules IS NULL THEN ''
                    ELSE format(' ICU_RULES %L', d.daticurules) END
        WHEN 'b' THEN format(' BUILTIN_LOCALE %L', d.datlocale)
        ELSE ''
    END,
    t.spcname, d.datconnlimit
)
FROM pg_database AS d
JOIN pg_tablespace AS t ON t.oid = d.dattablespace
WHERE d.datname = :'target_db'
\gexec
SELECT oid AS restore_oid FROM pg_database WHERE datname = :'new_db';
EOSQL
)"
NEW_OID="$(printf '%s' "$NEW_OID" | tr -d '[:space:]')"
case "$NEW_OID" in
    "" | *[!0-9]*) NEW_OID=""; echo "ERROR: could not read the OID of ${NEW_DB}." >&2; exit 1 ;;
esac

cluster_psql -q <<'EOSQL'
SELECT format(
    'COMMENT ON DATABASE %I IS %L', :'new_db', shobj_description(d.oid, 'pg_database')
)
FROM pg_database AS d
WHERE d.datname = :'target_db'
  AND shobj_description(d.oid, 'pg_database') IS NOT NULL
\gexec

SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'new_db')
\gexec
SELECT format(
    'GRANT %s ON DATABASE %I TO %s%s',
    acl.privilege_type, :'new_db',
    CASE WHEN acl.grantee = 0 THEN 'PUBLIC'
         ELSE quote_ident(pg_get_userbyid(acl.grantee)) END,
    CASE WHEN acl.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END
)
FROM pg_database AS d
CROSS JOIN LATERAL aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) AS acl
WHERE d.datname = :'target_db'
\gexec

SELECT set_config('geolens_restore.source_db', :'target_db', false),
       set_config('geolens_restore.new_db', :'new_db', false)
\g /dev/null
-- A copied literal naming an object only the source database has draws a
-- NOTICE that reads like a failure in a restore that succeeds.
SET client_min_messages = warning;
DO $copy$
DECLARE
    -- Read before any copied setting is applied, since a source database can
    -- store these custom settings too.
    source_db text := current_setting('geolens_restore.source_db');
    new_db text := current_setting('geolens_restore.new_db');
    setting record;
    entry text;
    setting_name text;
    setting_value text;
    alter_target text;
BEGIN
    FOR setting IN
        SELECT s.setrole, s.setconfig
        FROM pg_db_role_setting AS s
        JOIN pg_database AS d ON d.oid = s.setdatabase
        WHERE d.datname = source_db
    LOOP
        IF setting.setrole = 0 THEN
            alter_target := format('ALTER DATABASE %I', new_db);
        ELSE
            alter_target := format(
                'ALTER ROLE %I IN DATABASE %I', pg_get_userbyid(setting.setrole), new_db
            );
        END IF;
        FOREACH entry IN ARRAY setting.setconfig LOOP
            setting_name := split_part(entry, '=', 1);
            setting_value := substr(entry, length(setting_name) + 2);
            -- Applied here, the first three would change who runs the rest of
            -- the block or make it read-only, and the others name an object
            -- that set_config refuses when it is missing here, such as a text
            -- search configuration that exists only in the source database;
            -- ALTER ... SET of a literal only notes that. None is a list, so
            -- the stored text copies as one literal.
            IF setting_name IN (
                'role', 'session_authorization', 'transaction_read_only',
                'default_text_search_config', 'default_table_access_method',
                'default_tablespace'
            ) THEN
                EXECUTE format('%s SET %I = %L', alter_target, setting_name, setting_value);
            ELSE
                PERFORM set_config(setting_name, setting_value, true);
                EXECUTE format('%s SET %I FROM CURRENT', alter_target, setting_name);
            END IF;
        END LOOP;
    END LOOP;
END
$copy$;
EOSQL

echo "Running pre-restore setup..."

# ON_ERROR_STOP: a silently failed CREATE EXTENSION/SCHEMA here must abort the
# restore, not surface later as a half-restored DB (init-db.sh sets it too).
db_exec \
    psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$NEW_DB" <<EOSQL
-- Extensions
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS vector;

-- Schemas
CREATE SCHEMA IF NOT EXISTS catalog;
CREATE SCHEMA IF NOT EXISTS data;

EOSQL

echo "Restoring from: $BACKUP_FILE"

# Any nonzero exit is a failed restore: pg_restore exits nonzero only after an
# `error:` report, and a killed exec (137/143) or a Docker CLI failure (125)
# reports nothing while leaving the database partly restored. --clean
# --if-exists clears the schemas and extensions the setup above created.
RESTORE_RC=0
db_exec \
    pg_restore -U "$POSTGRES_USER" -d "$NEW_DB" --clean --if-exists --no-owner \
    < "$BACKUP_FILE" || RESTORE_RC=$?

if [ "$RESTORE_RC" -ne 0 ]; then
    echo "" >&2
    echo "ERROR: pg_restore failed (exit code ${RESTORE_RC})." >&2
    exit 1
fi

# A logical restore can reuse a table OID and renumber columns. Invalidate
# bindings before the swap, including those that happen to compare equal.
db_exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$NEW_DB" <<'EOSQL'
SET search_path = pg_catalog;
-- Redis outlives the database. Reusing a catalog counter must never reuse
-- the answers from another timeline. Older dumps acquire a seed on upgrade.
DO $cache$
BEGIN
    IF to_regclass('catalog.cache_generations') IS NOT NULL THEN
        INSERT INTO catalog.cache_generations (name, generation)
        VALUES ('deployment', (floor(random() * 4611686018427387904))::bigint)
        ON CONFLICT (name) DO UPDATE SET generation = EXCLUDED.generation;
    END IF;
END
$cache$;
DO $retention$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = to_regclass('catalog.datasets')
          AND attname = 'paused_retention' AND NOT attisdropped
    ) THEN
        UPDATE catalog.datasets
        SET paused_retention = jsonb_build_object('column', retention_column, 'days', retention_days),
            retention_column = NULL, retention_days = NULL, retention_table_oid = NULL,
            retention_column_attnum = NULL, retention_column_type = NULL, retention_confirmation_id = NULL
        WHERE retention_column IS NOT NULL;
    END IF;
END
$retention$;
EOSQL

# Both renames commit together, so POSTGRES_DB always names one whole
# database. A rename needs the database free of sessions: api and worker are
# stopped, and anything else still connected (the backup service, a pooler, an
# operator's psql) is closed here and reconnects to the restored database.
echo ""
echo "Swapping the restored database in as ${POSTGRES_DB}..."
# POSTGRES_DB must still be the database this run started from: if something
# else took the name meanwhile, renaming it aside and later back would leave
# the wrong database in place. This check gives the clear message; the one that
# decides runs after the renames, inside the transaction, where the locks the
# renames hold keep the names from changing until COMMIT.
_target_rc=0
_target_unchanged || _target_rc=$?
if [ "$_target_rc" = "1" ]; then
    TARGET_MOVED=1
    echo "ERROR: ${POSTGRES_DB} is no longer the database this restore started from" >&2
    echo "(OID ${ORIG_OID}). Nothing was renamed." >&2
    exit 1
elif [ "$_target_rc" != "0" ]; then
    echo "ERROR: could not check that ${POSTGRES_DB} is still the database this" >&2
    echo "restore started from. Nothing was renamed." >&2
    exit 1
fi
if ! cluster_psql -q <<'EOSQL'
BEGIN;
SELECT format(
    'Closing a session on %s: user %s, application %s',
    datname, usename, COALESCE(NULLIF(application_name, ''), '(none)')
)
FROM pg_stat_activity
WHERE datname IN (:'target_db', :'new_db')
  AND pid <> pg_backend_pid()
  AND backend_type = 'client backend'
\g (tuples_only=on format=unaligned)
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
WHERE datname IN (:'target_db', :'new_db') AND pid <> pg_backend_pid()
\g /dev/null
ALTER DATABASE :"target_db" RENAME TO :"kept_db";
ALTER DATABASE :"new_db" RENAME TO :"target_db";
SELECT NOT (
    EXISTS (SELECT 1 FROM pg_database WHERE datname = :'kept_db' AND oid = :'orig_oid'::oid)
    AND EXISTS (SELECT 1 FROM pg_database WHERE datname = :'target_db' AND oid = :'new_oid'::oid)
) AS swap_wrong
\gset
\if :swap_wrong
DO $error$
BEGIN
    RAISE EXCEPTION 'POSTGRES_DB is no longer the database this restore started from; nothing was renamed.';
END
$error$;
\endif
COMMIT;
EOSQL
then
    _target_rc=0
    _target_unchanged || _target_rc=$?
    [ "$_target_rc" != "1" ] || TARGET_MOVED=1
    exit 1
fi

# Reconcile runtime ownership/grants AFTER pg_restore, not before: --clean drops
# schema ACLs/default privileges and --no-owner makes POSTGRES_USER own restored
# relations. The privileged db-container script re-grants geolens_reader and,
# when the single-tenant runtime-role opt-in is enabled, transfers only data.*
# runtime relations to the non-superuser login. Catalog ownership stays with the
# migrator; the app receives DML/sequence/function rights there.
# It runs after the swap because the runtime role's marker names the database
# it serves, and the reconciler refuses that role from any other database
# name. A failure here or in the checks below swaps the original back.
echo ""
echo "Re-applying database runtime grants..."
db_exec /usr/local/bin/configure-runtime-db-role

# Assert the grant actually took — a restore that leaves the reader role
# without schema access breaks every read-only consumer until someone
# notices, so fail loudly here instead.
READER_USAGE="$(db_exec \
    psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc \
    "SELECT has_schema_privilege('geolens_reader', 'data', 'USAGE');" | tr -d '[:space:]')"
if [ "$READER_USAGE" != "t" ]; then
    echo "ERROR: geolens_reader has no USAGE on schema data after restore." >&2
    exit 1
fi
echo "geolens_reader grants verified."

if [ -n "${GEOLENS_RUNTIME_DB_ROLE:-}" ]; then
    RUNTIME_ROLE_SAFE="$(db_exec \
        psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc \
        "SELECT NOT rolsuper AND NOT rolbypassrls AND NOT rolcreaterole
                AND NOT rolcreatedb AND NOT rolreplication
         FROM pg_roles WHERE rolname = '${GEOLENS_RUNTIME_DB_ROLE}';" \
        | tr -d '[:space:]')"
    if [ "$RUNTIME_ROLE_SAFE" != "t" ]; then
        echo "ERROR: ${GEOLENS_RUNTIME_DB_ROLE} is absent or privileged after restore." >&2
        exit 1
    fi
    echo "${GEOLENS_RUNTIME_DB_ROLE} least-privilege attributes verified."
fi

# The mandatory reconciliation step (RUNBOOK.md: "start runtime
# services only after that command succeeds") has now run and every grant it
# makes has been verified — restarting api/worker on exit is safe from here.
RESTORE_SUCCEEDED=1

# Post-restore validation
echo ""
echo "Verifying restore..."
compose exec -T db \
    psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
    "SELECT 'records' AS tbl, COUNT(*) FROM catalog.records UNION ALL SELECT 'datasets', COUNT(*) FROM catalog.datasets;" \
    2>/dev/null || echo "WARNING: Post-restore validation query failed (non-fatal)"

echo ""
echo "Restore complete."

_kept_size="$(cluster_psql -tA <<'EOSQL' 2>/dev/null | tr -d '[:space:]' || true
SELECT pg_size_pretty(pg_database_size(:'kept_db'));
EOSQL
)"
echo ""
echo "The database this restore replaced is kept as ${KEPT_DB}"
echo "and still takes its disk space (${_kept_size:-size unknown}). Once the restored"
echo "data checks out, drop it with:"
echo "  $(compose_cmdline exec -T db dropdb -U "$POSTGRES_USER" -- "$KEPT_DB")"

# Object-storage (upload_staging) is backed up as a sibling
# staging-<timestamp>.tar.gz next to the dump. restore.sh keeps its
# single-arg, DB-focused contract; restoring objects into the upload_staging
# volume requires a one-off container with that volume mounted, so it is a
# documented manual step (RUNBOOK.md
# §"Step-by-step: full restore (DB + object storage)"). If the matching archive
# is found, point the operator at it rather than silently dropping the staged
# objects. _dump_dir / _ts are parsed once before the restore (see the globals
# block).
_staging_archive=""
_staging_match="exact"
if [ -n "$_ts" ] && [ -f "${_dump_dir}/staging-${_ts}.tar.gz" ]; then
    _staging_archive="${_dump_dir}/staging-${_ts}.tar.gz"
elif ls "${_dump_dir}"/staging-*.tar.gz >/dev/null 2>&1; then
    _staging_archive="$(ls -t "${_dump_dir}"/staging-*.tar.gz 2>/dev/null | head -n1)"
    _staging_match="fallback"
fi
if [ -n "$_staging_archive" ]; then
    echo ""
    if [ "$_staging_match" = "fallback" ]; then
        echo "WARNING: no object-storage archive matches this dump's timestamp (${_ts:-unrecognized})."
        echo "         The NEWEST archive in the directory is listed below, but it was taken"
        echo "         in a DIFFERENT backup cycle and may not pair with this dump:"
    else
        echo "NOTE: a matching object-storage archive was found:"
    fi
    echo "        ${_staging_archive}"
    echo "      The database is restored, but staged source objects are NOT"
    echo "      auto-extracted. To restore them into the upload_staging volume, run"
    echo "      the documented manual step (RUNBOOK.md §\"Step-by-step: full restore (DB + object storage)\"):"
    echo ""
    echo "        docker run --rm \\"
    echo "          -v <project>_upload_staging:/staging \\"
    echo "          -v \"${_dump_dir}\":/restore:ro \\"
    echo "          alpine sh -c 'cd /staging && tar xzf /restore/$(basename "$_staging_archive")'"
    echo ""
fi
# _cleanup trap restarts api/worker on exit (runs here too — normal exit).

# WAL archiving (optional PITR upgrade)
#
# For point-in-time recovery (PITR), WAL archiving enables restoring the
# database to any moment between backups. This is NOT configured by default.
#
# MANAGED DATABASES (recommended):
#   AWS RDS, Google Cloud SQL, and Azure Database for PostgreSQL provide
#   native automated backups with PITR. Enable via the provider's console:
#   - AWS RDS: Modify instance -> Backup -> Enable automated backups
#   - Cloud SQL: Edit instance -> Backups -> Enable PITR
#   - Azure: Server -> Backup -> Configure retention
#   No application changes required.
#
# SELF-HOSTED DOCKER (advanced):
#   Requires postgresql.conf modifications in the db container:
#     wal_level = replica
#     archive_mode = on
#     archive_command = 'test ! -f /wal_archive/%f && cp %p /wal_archive/%f'
#   Plus a volume mount for /wal_archive and a separate WAL shipping process.
#   Consider pgBackRest for production WAL management.
#
#   WARNING: a failing archive_command makes PostgreSQL retain WAL until
#   pg_wal fills the filesystem and the database stops accepting writes.
#   Monitor archiver health before enabling this. See RUNBOOK.md section 3.
#
# Docs pinned to the bundled major; move with db/Dockerfile.
# See: https://www.postgresql.org/docs/18/continuous-archiving.html
