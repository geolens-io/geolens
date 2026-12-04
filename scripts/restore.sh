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
# 60%-truncated dump passes). That matters most here because the restore below
# runs `--clean --if-exists`, which drops the existing objects first; a short
# dump passing this gate would drop a live database and then fail partway
# through repopulating it. `-f /dev/null` forces every data block to be read
# and decompressed, at the cost of one extra stream of the dump into the
# container (~0.1s per 20 MB).
echo "Validating backup integrity..."
if ! compose exec -T db \
    pg_restore -f /dev/null < "$BACKUP_FILE" > /dev/null 2>&1; then
    echo "ERROR: Backup file is corrupt, truncated, or invalid: $BACKUP_FILE" >&2
    echo "pg_restore could not read the archive end-to-end. Aborting restore" >&2
    echo "BEFORE dropping anything — the existing database is untouched." >&2
    exit 1
fi
echo "Backup validation passed (archive read end-to-end)."
echo ""

# Configuration with defaults
POSTGRES_USER="${POSTGRES_USER:-geolens}"
POSTGRES_DB="${POSTGRES_DB:-geolens}"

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
            echo "           docker compose exec -T db psql -U \"\$POSTGRES_USER\" -d postgres \\"
            echo "             < ${_globals_dump}"
            echo ""
        else
            echo "Paired globals dump found (${_globals_dump##*/}); every role it defines already exists."
        fi
    fi
fi

echo "Running pre-restore setup..."

# ON_ERROR_STOP: this DDL is the last gate before --clean drops the live
# database — a silently failed CREATE EXTENSION/SCHEMA here must abort the
# restore, not surface later as a half-restored DB (init-db.sh sets it too).
compose exec -T db \
    psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<EOSQL
-- Extensions
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS vector;

-- Schemas
CREATE SCHEMA IF NOT EXISTS catalog;
CREATE SCHEMA IF NOT EXISTS data;

EOSQL

# The api/worker services with a running container, one per line, including
# `compose run` one-offs, which `ps` lists only with -a; nonzero when Compose
# cannot answer.
running_writers() {
    local _services
    _services="$(compose ps -a --services --filter status=running 2>/dev/null)" || return 1
    printf '%s\n' "$_services" | grep -xE 'api|worker' | sort -u || true
}

# The same for regular service containers only: a `compose run` one-off was
# not started as the service, so restarting the service would start something
# the operator had stopped.
running_writer_services() {
    local _rows
    _rows="$(compose ps -a --filter status=running \
        --format '{{.Service}} {{.Label "com.docker.compose.oneoff"}}' 2>/dev/null)" || return 1
    printf '%s\n' "$_rows" | awk '$2 != "True" && ($1 == "api" || $1 == "worker") { print $1 }' | sort -u
}

echo "Stopping API to prevent write conflicts during restore..."
WRITERS_BEFORE_KNOWN=1
WRITERS_BEFORE="$(running_writer_services)" || { WRITERS_BEFORE=""; WRITERS_BEFORE_KNOWN=0; }
# A writer still running during the --clean replay commits into a database
# that is being dropped and reloaded. The stop can fail with none left running
# (a Compose file without these services) and succeed with one left (a
# `compose run -d worker` one-off), so what decides is whether Compose still
# reports one running, or cannot say. Only what was running before restarts.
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
        echo "  docker compose start api worker" >&2
    fi
    exit 1
fi

# The EXIT trap restarts api/worker only after the restore and the grant
# reconciliation below both succeed; before that the database is --clean-dropped
# and partly repopulated, and their boot-time migrations would run against it.
RESTORE_SUCCEEDED=0
_cleanup() {
    # `trap` holds one handler per signal, so this trap (set below)
    # replaces common.sh's EXIT trap, which cleans up its env-snapshot
    # directory (see the top of common.sh). This cleanup takes over that
    # job too rather than leaking the directory.
    _env_snapshot_cleanup 2>/dev/null || true
    echo ""
    if [ "$RESTORE_SUCCEEDED" = "1" ] && [ "$WRITERS_BEFORE_KNOWN" = "0" ]; then
        # Starting both could start a restore-test instance's worker (below).
        echo "Compose could not say which services were running before the restore,"
        echo "so none were started. Start the ones you run with:"
        echo "  docker compose start api worker"
    elif [ "$RESTORE_SUCCEEDED" = "1" ]; then
        # A restore-test instance keeps its worker stopped so its sweeps can't
        # delete objects in shared storage; a restore must not start it.
        if [ -n "$WRITERS_BEFORE" ]; then
            echo "Restarting services..."
            # shellcheck disable=SC2086 # one service name per word
            compose start $WRITERS_BEFORE 2>/dev/null || true
        fi
        for _svc in api worker; do
            printf '%s\n' "$WRITERS_BEFORE" | grep -qx "$_svc" \
                || echo "Leaving $_svc stopped: it was not running before the restore."
        done
    else
        echo "Leaving api/worker STOPPED: the database is in a partially-restored"
        echo "state (pg_restore failed, or the mandatory grant reconciliation below"
        echo "did not complete and verify). Starting the app now would run its"
        echo "boot-time migrations against that wreckage."
        echo "Re-run the restore, or restore a different dump."
    fi
}
trap _cleanup EXIT

echo "Restoring from: $BACKUP_FILE"

# Any nonzero exit is a failed restore: pg_restore exits nonzero only after an
# `error:` report, and a killed exec (137/143) or a Docker CLI failure (125)
# reports nothing while leaving the database partly restored.
RESTORE_RC=0
compose exec -T db \
    pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner \
    < "$BACKUP_FILE" || RESTORE_RC=$?

if [ "$RESTORE_RC" -ne 0 ]; then
    echo "" >&2
    echo "ERROR: pg_restore failed (exit code ${RESTORE_RC}); the database may be" >&2
    echo "only partly restored." >&2
    exit 1
fi

# Reconcile runtime ownership/grants AFTER pg_restore, not before: --clean drops
# schema ACLs/default privileges and --no-owner makes POSTGRES_USER own restored
# relations. The privileged db-container script re-grants geolens_reader and,
# when the single-tenant runtime-role opt-in is enabled, transfers only data.*
# runtime relations to the non-superuser login. Catalog ownership stays with the
# migrator; the app receives DML/sequence/function rights there.
echo ""
echo "Re-applying database runtime grants..."
compose exec -T db \
    /usr/local/bin/configure-runtime-db-role

# Assert the grant actually took — a restore that leaves the reader role
# without schema access breaks every read-only consumer until someone
# notices, so fail loudly here instead.
READER_USAGE="$(compose exec -T db \
    psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc \
    "SELECT has_schema_privilege('geolens_reader', 'data', 'USAGE');" | tr -d '[:space:]')"
if [ "$READER_USAGE" != "t" ]; then
    echo "ERROR: geolens_reader has no USAGE on schema data after restore." >&2
    echo "Re-run the grant block above manually and re-check with:" >&2
    echo "  SELECT has_schema_privilege('geolens_reader', 'data', 'USAGE');" >&2
    exit 1
fi
echo "geolens_reader grants verified."

if [ -n "${GEOLENS_RUNTIME_DB_ROLE:-}" ]; then
    RUNTIME_ROLE_SAFE="$(compose exec -T db \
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
