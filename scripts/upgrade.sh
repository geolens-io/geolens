#!/bin/sh
set -eu

# GeoLens prebuilt-image upgrade.
#
# Usage: scripts/upgrade.sh [--keep-current-files] [--external-db-backup-taken] [version]
#
#   version              target release (1.2.4 or v1.2.4); default: newest release
#   --keep-current-files if the target release tag can't be fetched in a git
#                        checkout, upgrade anyway with the compose files,
#                        mounted scripts and db/postgresql.conf already on disk
#                        (default: stop and change nothing)
#   --external-db-backup-taken
#                        confirm that you hold your own backup of an external
#                        database (DATABASE_URL_OVERRIDE or
#                        MIGRATION_DATABASE_URL_OVERRIDE not naming the bundled
#                        db); without it such an upgrade stops before any change
#   -h, --help           show this text
#
# One-command upgrade for a PREBUILT-IMAGE install (COMPOSE_FILE=
# docker-compose.prod.yml). Ordered, fail-safe steps:
#
#   1. Resolve the install dir + read .env (COMPOSE_FILE + current GEOLENS_VERSION).
#      If this is a source-build install (not the prod compose), print the
#      source-build upgrade instructions and exit 0 — this tool targets prebuilt.
#   2. Determine the TARGET version (arg $1, else newest remote release tag).
#   2.5 Refuse to cross a PostgreSQL major — abort before any
#      change with a pointer to RUNBOOK section 6.
#   3. Export GEOLENS_VERSION=<target> for compose (NOT written to .env yet).
#   4. Sync the on-disk release files to the target tag. In a git checkout a
#      tag that can't be fetched stops the upgrade here, before anything
#      changes, unless --keep-current-files accepts the current files.
#   5. compose pull --ignore-buildable.
#   6. OUTAGE STARTS — stop api + worker, then PRE-UPGRADE BACKUP (pg_dump -Fc
#      to a timestamped file). Abort if it is missing/empty/unreadable.
#   7. Run the one-shot migrate (fail-closed) — abort on non-zero
#      BEFORE bringing the app up.
#   8. Persist GEOLENS_VERSION to .env, compose up -d, wait_for_healthy — OUTAGE
#      ENDS.
#   9. Restore the old writers automatically only before the first migration
#      attempt. A lost connection to Docker can leave a migration running.
#
# Steps 3-5 all run before the stop, so the outage is stop -> dump ->
# migrate -> start and never includes the download. Everything from step 6 on
# runs with no application writers, so a data migration may assume it sees the
# final state of the old data.
#
# Shared helpers (compose / wait_for_healthy / update_env_value / tag resolution)
# live in scripts/lib/common.sh. install.sh inlines its own copies (curl|sh
# single-file + getgeolens.com byte-sync contract) and is intentionally NOT
# refactored to source this lib.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
# Help needs no install, so answer it before any check that does.
for _arg in "$@"; do
  case "$_arg" in
    -h|--help) sed -n '3,/^$/p' "$SCRIPT_DIR/upgrade.sh" | sed 's/^# \{0,1\}//'; exit 0 ;;
  esac
done

# shellcheck source=scripts/lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"

# Allow tests / CI to stub the heavy commands, and operate from the repo root so
# `.env`, the compose files, and scripts/ are all relative-resolvable.
cd "$PROJECT_ROOT"

need_command docker
# NOTE: no host pg_dump requirement — the pre-upgrade backup runs INSIDE the db
# container (`compose exec -T db pg_dump`, Step 3 below), which Docker-only
# self-hosters always have. Requiring it on the host would abort the upgrade on
# machines that never installed Postgres client tools.
# Explicit versions work on Docker-only hosts. Git is used to resolve
# mirror tags and sync release files in a checkout.
docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 is required."

[ -f .env ] || fail "No .env found in $PROJECT_ROOT. Run scripts/install.sh first."

REPO_URL="${GEOLENS_REPO_URL:-https://github.com/geolens-io/geolens.git}"

# --- Step 1: read current install state -------------------------------------
# get_env_value returns 1 (empty stdout) when a key has no `key=` line in .env
# at all, distinct from a key present with an empty value. `|| true` keeps
# that a no-op here: every use below treats "" as "not set" via `[ -n "$X" ]
# || X=default` or `${X:-...}`, and nothing reads these vars earlier, so there
# is no inherited process value to preserve (unlike restore.sh and
# check-env.sh). Without the guard, a .env missing one of these optional keys
# would abort the whole upgrade under `set -eu`.
#
# Values are assigned straight into each target via env_value_into rather than
# `VAR="$(get_env_value ...)"`; see restore.sh for why command substitution is
# not enough (it strips a trailing decoded newline).
env_value_into COMPOSE_FILE COMPOSE_FILE .env || true
# env_value_into leaves the target completely unset on failure. Every use
# below is `${VAR:-...}`-guarded except the bare `[ -n "$VAR" ]` checks a few
# lines down, so `:=` gives each var an empty default and a genuinely unset
# var never trips `set -u` there.
: "${COMPOSE_FILE:=}"
[ -n "$COMPOSE_FILE" ] || COMPOSE_FILE="docker-compose.yml"
env_value_into CURRENT_VERSION GEOLENS_VERSION .env || true
: "${CURRENT_VERSION:=}"

# COMPOSE_FILE may list several files separated by ":" (prod file plus
# overrides). Every entry has to exist, and `-f` flags for the hints below are
# built from the whole list so a printed command never drops an override.
shell_quote() {
  case "$1" in
    *[!A-Za-z0-9_./:@%+=,-]*) printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")" ;;
    *) printf '%s' "$1" ;;
  esac
}
COMPOSE_FLAGS=""
COMPOSE_IS_PREBUILT=0
_cf_ifs=$IFS
IFS=:
set -f
for _cf_entry in $COMPOSE_FILE; do
  [ -n "$_cf_entry" ] || continue
  [ -f "$_cf_entry" ] || fail "COMPOSE_FILE lists $_cf_entry, which does not exist in $PROJECT_ROOT."
  COMPOSE_FLAGS="$COMPOSE_FLAGS -f $(shell_quote "$_cf_entry")"
  # Any spelling of the prod file (./, absolute, a/../) counts.
  [ "$(compose_clean_path "$_cf_entry")" != "$PROJECT_ROOT/docker-compose.prod.yml" ] || COMPOSE_IS_PREBUILT=1
done
set +f
IFS=$_cf_ifs
COMPOSE_FLAGS=${COMPOSE_FLAGS# }
if [ "$COMPOSE_IS_PREBUILT" != "1" ]; then
  say "This install builds images from source (COMPOSE_FILE=$COMPOSE_FILE)."
  say ""
  say "scripts/upgrade.sh upgrades PREBUILT-IMAGE installs only. To upgrade a"
  say "source-build install, update the checkout and rebuild:"
  say ""
  say "  docker compose -f docker-compose.yml stop api worker          # outage starts"
  say "  git fetch --tags origin"
  say "  git checkout <new-tag>          # e.g. v1.2.4"
  say "  docker compose -f docker-compose.yml build"
  say "  docker compose -f docker-compose.yml up -d --no-deps migrate  # run migrations"
  say "  docker compose -f docker-compose.yml up -d                    # outage ends"
  say ""
  # The stop leads, and it is part of the recipe rather than an
  # optimisation. Migrations that backfill existing rows must not run while the
  # old release is still writing, and this compose file bind-mounts
  # ./backend/app into the api container, so checking out the new tag under a
  # running app swaps its code immediately.
  say "Take the backup with api + worker already stopped (see UPGRADING.md)."
  say "No changes were made."
  exit 0
fi

BACKUP_DIR="$PROJECT_ROOT/backups/pre-upgrade"
LOCK="$BACKUP_DIR/in-progress"
# GeoLens installer handoff: rollback record and restore --keep-stopped
RECORD="$BACKUP_DIR/rollback.txt"
private_file() {
  [ -f "$1" ] && [ ! -L "$1" ] && [ -s "$1" ] &&
    [ -n "$(find "$1" -type f -perm 0600 -user "$(id -u)" -print)" ]
}
status_hint() {
  # On a retry the caller may have exported a different project name.
  _owner=""
  if [ ! -L "$BACKUP_DIR" ] && private_file "$RECORD"; then
    _owner="$(sed -n 's/^project=//p' "$RECORD")"
  fi
  case "$_owner" in
    ''|[!a-z0-9]*|*[!a-z0-9_-]*)
      warn "Identify the original Compose project from the upgrade log or container labels before removing any lock." ;;
    *)
      warn "Check project $_owner before retrying, restoring or starting either release:"
      warn "  docker compose -p $_owner --project-directory $(shell_quote "$PROJECT_ROOT") $COMPOSE_FLAGS ps -a migrate api worker" ;;
  esac
  warn "A missing container does not prove the migration has stopped. See RUNBOOK.md section 10 from this script's release."
}
# install.sh and upgrade.sh print the same steps. The container list covers
# every Compose project, because the interrupted run may have used another name.
lock_steps() {
  _project="$(sed -n 's/^project=//p' "$PROJECT_ROOT/backups/pre-upgrade/rollback.txt" 2>/dev/null)" || _project=""
  case "$_project" in
    ''|*[!a-z0-9_-]*) _project="not recorded (the default is the directory name)" ;;
  esac
  cat >&2 <<EOF
An installer or upgrade that is still running, or was interrupted, holds this lock:
  $PROJECT_ROOT/backups/pre-upgrade/in-progress
Compose project: $_project
Remove it only when both checks show that nothing is still running.
  1. No installer, upgrade or Compose command for this directory:
       ps -ef | grep -E '[i]nstall\.sh|[u]pgrade\.sh|[d]ocker[ -]compose'
     An installer started with "curl ... | sh" is listed only as "sh", so also check
     the terminal that started it.
  2. No migration in that Compose project, the first column of the list:
       docker ps -a --format '{{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}} {{.Status}}' | grep -E ' (migrate|api) '
     Wait while a migrate container is "Up" or an api container is "health: starting".
     An api that keeps restarting may run the migrations again on each start. In that
     case remove the lock only if migrate shows "Exited (0)" from the interrupted run
     and used the same database as the api. Otherwise keep the lock.
     No containers is normal if a first install stopped before it created any. In any
     other case a missing container is inconclusive: ask the database operator whether
     the migration has ended.
Then clear the lock from $PROJECT_ROOT:
  rmdir backups/pre-upgrade/in-progress
See RUNBOOK.md section 10 from this script's release for recovery after an upgrade.
EOF
}
if [ -e "$LOCK" ] || [ -L "$LOCK" ]; then
  lock_steps
  fail "Another install or upgrade may be running. Nothing was changed."
fi

# The prod file does not reset a build definition or a source bind mount merged
# in from another file. `pull --ignore-buildable` would skip a buildable image,
# and a mounted ./backend/app or ./backend/alembic hides the target image's code,
# so the old checkout would run. The db service builds locally by design.
_rendered="$(compose config 2>/dev/null)" || _rendered=""
_buildable="$(printf '%s\n' "$_rendered" | awk '
  /^services:/ { in_services = 1; next }
  /^[^ ]/ { in_services = 0 }
  in_services && /^  [A-Za-z0-9_-]+:/ { service = $1; sub(":", "", service) }
  in_services && /^    build:/ && service != "db" { print service }
  in_services && /^ +source: .*\/backend\/(app|alembic)\/?$/ { print service }
')"
if [ -n "$_buildable" ]; then
  fail "COMPOSE_FILE makes $(printf '%s' "$_buildable" | sort -u | tr '\n' ' ')build or run from the checkout. This script upgrades prebuilt-image installs only."
fi

export GEOLENS_VERSION="${CURRENT_VERSION:-latest}"
# What every failure path rolls back TO. An install with no GEOLENS_VERSION line
# is already running whatever `latest` resolved to, which is also what compose
# falls back to, so the two spellings are the same instance.
PREVIOUS_VERSION="${CURRENT_VERSION:-latest}"

ROLLBACK_VERSION="$PREVIOUS_VERSION"
ROLLBACK_FROM_LABEL=0

# --- Step 2: determine target version ---------------------------------------
KEEP_CURRENT_FILES=0
EXTERNAL_DB_BACKUP_TAKEN=0
_arg_count=$#
while [ "$_arg_count" -gt 0 ]; do
  _arg_count=$((_arg_count - 1))
  case "$1" in
    --keep-current-files) KEEP_CURRENT_FILES=1; shift ;;
    --external-db-backup-taken) EXTERNAL_DB_BACKUP_TAKEN=1; shift ;;
    -*) fail "Unknown option: $1 (see scripts/upgrade.sh --help)" ;;
    *) set -- "$@" "$1"; shift ;;
  esac
done
if [ "$#" -ge 1 ] && [ -n "${1:-}" ]; then
  TARGET_RAW="$1"
else
  TARGET_RAW="$(resolve_latest_remote_tag "$REPO_URL")" || TARGET_RAW=""
  [ -n "$TARGET_RAW" ] || fail "Could not resolve a published stable release from $REPO_URL. Check network access or pass an explicit version to scripts/upgrade.sh."
fi
# Published image tags are bare semver (1.2.4); accept either v1.2.4 or 1.2.4.
TARGET_VERSION="${TARGET_RAW#v}"

valid_release() {
  case "$1" in *'
'*) return 1 ;; esac
  printf '%s' "$1" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$'
}
valid_release "$TARGET_VERSION" || fail "Target '$TARGET_RAW' is not a vX.Y.Z release version."

# One-off `compose run` containers share the service name; skip them.
service_container() {
  for _sc_cid in $(compose ps -aq "$1" 2>/dev/null); do
    [ "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$_sc_cid" 2>/dev/null || printf '')" = "True" ] && continue
    printf '%s\n' "$_sc_cid"
    return 0
  done
  return 0
}
# The floating pin can move during the pull. Resolve the running release
# once for both rollback and comparison with the installed files.
if [ "$ROLLBACK_VERSION" = "latest" ]; then
  _rb_cid="$(service_container api)"
  _rb_label=""
  if [ -n "$_rb_cid" ]; then
    _rb_label="$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$_rb_cid" 2>/dev/null || printf '')"
  fi
  _rb_label="${_rb_label#v}"
  if valid_release "$_rb_label"; then
    ROLLBACK_VERSION="$_rb_label"
    ROLLBACK_FROM_LABEL=1
  else
    _rb_label=""
    # The test harness sets GEOLENS_UPGRADE_TTY so a run never waits on a terminal.
    _rb_tty="${GEOLENS_UPGRADE_TTY:-/dev/tty}"
    if (printf '' >>"$_rb_tty") 2>/dev/null; then
      printf 'GEOLENS_VERSION pins latest and the running release could not be read.\nExact version you are running now (e.g. 1.2.3): ' >>"$_rb_tty"
      read -r _rb_label <"$_rb_tty" || _rb_label=""
      _rb_label="${_rb_label#v}"
    fi
    valid_release "$_rb_label" \
      || fail "GEOLENS_VERSION pins latest and the running release could not be read, so there is no exact version to roll back to. Pin the version you run now in .env (GEOLENS_VERSION=<version>), then run this again. Nothing was changed."
    ROLLBACK_VERSION="$_rb_label"
  fi
fi

if [ -n "$CURRENT_VERSION" ] && [ "$CURRENT_VERSION" != "latest" ]; then
  cmp="$(semver_compare "$TARGET_VERSION" "$CURRENT_VERSION")"
  if [ "$cmp" = "same" ]; then
    if [ -e "$RECORD" ] || [ -L "$RECORD" ]; then
      status_hint
      fail "The version is pinned but the upgrade is still open. Verify migration exit and finish startup before archiving $RECORD."
    fi
    say "Already on GeoLens $CURRENT_VERSION — nothing to upgrade."
    exit 0
  fi
  if [ "$cmp" = "older" ]; then
    warn "Target $TARGET_VERSION is OLDER than the installed $CURRENT_VERSION."
    warn "Downgrades are not a supported upgrade path (schema may have moved forward)."
    warn "To roll back, restore a pre-upgrade backup — see UPGRADING.md."
    fail "Refusing to 'upgrade' to an older version."
  fi
fi

say "Upgrading GeoLens: ${ROLLBACK_VERSION} -> ${TARGET_VERSION}"
say ""

# See the Step 1 comment above — `|| true`
# keeps a missing key a no-op, since the next two lines already default an
# empty result.
env_value_into POSTGRES_USER POSTGRES_USER .env || true
env_value_into POSTGRES_DB POSTGRES_DB .env || true
: "${POSTGRES_USER:=}"
: "${POSTGRES_DB:=}"
[ -n "$POSTGRES_USER" ] || POSTGRES_USER="geolens"
[ -n "$POSTGRES_DB" ] || POSTGRES_DB="geolens"

TARGET_TAG="v${TARGET_VERSION}"
# The release sync leaves the installed RUNBOOK.md alone, so that copy can
# describe an older recovery.
RUNBOOK_URL="https://github.com/geolens-io/geolens/blob/${TARGET_TAG}/RUNBOOK.md"
TARGET_REF="refs/tags/$TARGET_TAG"

# --- Step 2.5: refuse to cross a PostgreSQL major --------------
# A PG N data volume cannot be opened by a PG N+1 server ("database files are
# incompatible with server"), and this script has no path that migrates one.
# Left undetected, an upgrade that crosses the boundary either leaves the
# operator silently on the OLD major (compose does not rebuild the locally-built
# db image on its own) or crash-loops `db` at the health gate the moment
# anything does rebuild it. Compare the RUNNING server's major against the
# target release's bundled db image and stop here, before anything has changed,
# with a pointer to the dump -> fresh volume -> restore procedure.
#
# Best-effort on both sides: a Docker-only host (no git) cannot read the target
# major, and an unreadable value on either side warns and continues rather than
# blocking an otherwise valid upgrade.
#
# Skipped when DATABASE_URL_OVERRIDE points at an external database.
# A bundled install using the opt-in GEOLENS_RUNTIME_DB_ROLE also sets that
# override, so distinguish it by the Compose-only `db` hostname rather than by
# the role flag alone.
# See the Step 1 comment above: both are
# optional flags already tested with `[ -n "$X" ]` below, so `|| true`
# keeps a missing key a no-op instead of aborting the upgrade.
env_value_into DATABASE_URL_OVERRIDE_VALUE DATABASE_URL_OVERRIDE .env || true
env_value_into RUNTIME_DB_ROLE_VALUE GEOLENS_RUNTIME_DB_ROLE .env || true
: "${DATABASE_URL_OVERRIDE_VALUE:=}"
: "${RUNTIME_DB_ROLE_VALUE:=}"
override_targets_bundled_db() {
  _url="$1"
  _authority="${_url#*://}"
  [ "$_authority" != "$_url" ] || return 1
  _authority="${_authority%%/*}"
  _host_port="${_authority##*@}"

  # libpq permits credentials in the authority with the host supplied only as
  # a query parameter: postgresql://user:pass@/db?host=db. Settings accepts
  # this form, so resolve it before applying the managed-database bypass.
  if [ -z "$_host_port" ]; then
    _query="${_url#*\?}"
    if [ "$_query" != "$_url" ]; then
      _host_port="$(printf '%s' "$_query" \
        | tr '&' '\n' \
        | sed -n 's/^host=\([^#]*\).*$/\1/p' \
        | head -n 1)"
    fi
  fi

  # PostgreSQL hostnames are case-insensitive. Decode the unreserved `db`
  # spelling (and an encoded port separator) that urllib.parse accepts too.
  _host_port="$(printf '%s' "$_host_port" \
    | tr '[:upper:]' '[:lower:]' \
    | sed -e 's/%44/d/g' -e 's/%42/b/g' -e 's/%64/d/g' -e 's/%62/b/g' \
          -e 's/%3a/:/g')"
  case "$_host_port" in
    db|db:*) return 0 ;;
    *) return 1 ;;
  esac
}

bundled_runtime_override=false
if [ -n "$RUNTIME_DB_ROLE_VALUE" ] \
   && override_targets_bundled_db "$DATABASE_URL_OVERRIDE_VALUE"; then
  bundled_runtime_override=true
fi
target_pg_major=""
current_pg_major=""
fetch_release_ref() {
  git fetch --depth 1 --quiet "$REPO_URL" "$1:$1" 2>/dev/null ||
    git fetch --quiet "$REPO_URL" "$1:$1" 2>/dev/null
}

# One fetch of the exact target tag serves this check and the Step 4 sync.
IS_GIT_CHECKOUT=0
TARGET_TAG_FETCHED=0
if command -v git >/dev/null 2>&1 && git rev-parse --git-dir >/dev/null 2>&1; then
  IS_GIT_CHECKOUT=1
  if fetch_release_ref "$TARGET_REF"; then
    TARGET_TAG_FETCHED=1
  fi
fi
if [ -n "$DATABASE_URL_OVERRIDE_VALUE" ] \
   && [ "$bundled_runtime_override" = "false" ]; then
  say "External database configured (DATABASE_URL_OVERRIDE) — skipping the bundled PostgreSQL major check."
else
  if [ "$IS_GIT_CHECKOUT" = "1" ]; then
    # A tag already present locally answers this even when the fetch failed.
    target_pg_major="$(git show "${TARGET_REF}:db/Dockerfile" 2>/dev/null \
      | sed -n 's|^FROM .*postgis/postgis:\([0-9][0-9]*\)-.*|\1|p' | head -n 1)"
  fi
  # server_version_num is major*10000 + minor for every version we support (>= 13).
  current_pg_num="$(compose exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
    -tAc 'SHOW server_version_num' 2>/dev/null | tr -cd '0-9')"
  if [ -n "$current_pg_num" ]; then
    current_pg_major="$((current_pg_num / 10000))"
  fi
fi

if [ -n "$target_pg_major" ] && [ -n "$current_pg_major" ] \
   && [ "$target_pg_major" != "$current_pg_major" ]; then
  say "GeoLens ${TARGET_VERSION} bundles PostgreSQL ${target_pg_major}; this install runs PostgreSQL ${current_pg_major}."
  say ""
  say "A PostgreSQL ${current_pg_major} data directory cannot be opened by a PostgreSQL"
  say "${target_pg_major} server, so this one-command upgrade cannot cross the boundary."
  say "The supported path is dump -> fresh volume -> restore:"
  say ""
  say "  RUNBOOK.md section 6 - Major PostgreSQL version upgrade"
  say "  $RUNBOOK_URL"
  say ""
  say "Nothing was changed. Your database is untouched and still on PostgreSQL ${current_pg_major}."
  fail "Refusing to upgrade across a PostgreSQL major version."
fi

# The database a URL names in its path and in a dbname= (libpq) or database=
# (asyncpg) query parameter, one per line, undecoded. The path starts at the
# first `/` after the authority, so the userinfo is dropped and an `@` in the
# database name kept. A `#` there is not parsed: SQLAlchemy keeps one in the
# name and drops an empty fragment, so two lines that match no single name
# stand in and the URL counts as another database.
url_database_names() {
  _udn="${1#*://}"
  _udn_query=""
  case "$_udn" in *\?*) _udn_query="${_udn#*\?}"; _udn="${_udn%%\?*}" ;; esac
  case "$_udn" in */*) _udn_names="${_udn#*/}" ;; *) _udn_names="" ;; esac
  _udn_names="$_udn_names
$(printf '%s' "$_udn_query" | tr '&' '\n' | sed -n -e 's/^dbname=//p' -e 's/^database=//p')"
  case "$_udn_names" in *'#'*) printf '#\n##\n' ;; *) printf '%s\n' "$_udn_names" | sed '/^$/d' ;; esac
}

# The one database a URL names, for comparing two URLs; rc 1 when the path and
# a query parameter name different databases, or a `#` leaves it unread, since
# which one a driver connects to is then unknown.
url_single_database_name() {
  _usdn="$(url_database_names "$1" | sort -u)"
  case "$_usdn" in ''|*'#'*|*"
"*) return 1 ;; esac
  printf '%s\n' "$_usdn"
}

trim_ws() {
  printf '%s' "$1" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
}

# rc 0 when URL names a database other than POSTGRES_DB in the bundled db
# container; an empty URL is the bundled default.
url_names_external_db() {
  [ -n "$1" ] || return 1
  _named_dbs="$(url_database_names "$1" | sort -u)"
  ! override_targets_bundled_db "$1" || [ "$_named_dbs" != "$POSTGRES_DB" ]
}

# The host[:port] a URL connects to, lowercased and with its credentials
# dropped, for comparing two URLs; rc 1 when it can't be read. Never printed:
# a credential can pass for a host or port.
url_endpoint() {
  _url="$1"
  _rest="${_url#*://}"
  [ "$_rest" != "$_url" ] || return 1
  _authority="${_rest%%[/?#]*}"
  # An `@` only past the cut means a raw `/`, `?` or `#` in the userinfo.
  case "$_authority" in
    *@*) ;;
    *) case "${_rest#"$_authority"}" in *@*) return 1 ;; esac ;;
  esac
  _host_port="${_authority##*@}"

  # libpq takes the host from a host= parameter when the authority has none.
  if [ -z "$_host_port" ]; then
    _query="${_url#*\?}"
    if [ "$_query" != "$_url" ]; then
      _host_port="$(printf '%s' "$_query" \
        | tr '&' '\n' \
        | sed -n 's/^host=\([^#]*\).*$/\1/p' \
        | head -n 1)"
    fi
  fi

  [ -n "$_host_port" ] || return 1
  printf '%s\n' "$_host_port" | tr '[:upper:]' '[:lower:]'
}

# The pre-upgrade dump below reads POSTGRES_DB in the bundled db container,
# while the migrate one-shot connects with MIGRATION_DATABASE_URL_OVERRIDE,
# else DATABASE_URL_OVERRIDE, each taken from the exported environment ahead
# of .env as Compose does. When that URL names another server or another
# database, the dump is not a copy of what gets migrated, so take none and let
# the operator confirm their own backup instead of reporting one that does
# not exist.
effective_env_value_into _migration_override MIGRATION_DATABASE_URL_OVERRIDE .env || true
effective_env_value_into _runtime_override DATABASE_URL_OVERRIDE .env || true
effective_env_value_into _api_run_migrations GEOLENS_API_RUN_MIGRATIONS .env || true
effective_env_value_into _runtime_role GEOLENS_RUNTIME_DB_ROLE .env || true
: "${_migration_override:=}" "${_runtime_override:=}" "${_api_run_migrations:=}" "${_runtime_role:=}"
# Compose picks the migrate URL by emptiness; Settings then strips the URL it
# gets, and reads a blank one as unset.
_migration_db_url="$(trim_ws "${_migration_override:-$_runtime_override}")"
_runtime_override="$(trim_ws "$_runtime_override")"
EXTERNAL_DB=0
url_names_external_db "$_migration_db_url" && EXTERNAL_DB=1
# The api then migrates DATABASE_URL_OVERRIDE on boot as well, unless its
# entrypoint skips that (GEOLENS_API_RUN_MIGRATIONS=false, or a runtime role,
# with which it refuses to migrate). One rollback cannot cover two databases.
# Two external URLs may differ in host or credentials (a pooler and a direct
# connection) but must each name one database, the same one; one URL used for
# both is one database whatever it names.
if [ "${_api_run_migrations:-true}" != "false" ] && [ -z "$_runtime_role" ]; then
  _api_external=0
  url_names_external_db "$_runtime_override" && _api_external=1
  if [ "$_api_external" != "$EXTERNAL_DB" ] \
     || { [ "$EXTERNAL_DB" = "1" ] \
          && [ "$_runtime_override" != "$_migration_db_url" ] \
          && { ! _api_db="$(url_single_database_name "$_runtime_override")" \
               || ! _migrate_db="$(url_single_database_name "$_migration_db_url")" \
               || [ "$_api_db" != "$_migrate_db" ]; }; }; then
    say "The api migrates the database DATABASE_URL_OVERRIDE names when it starts,"
    say "and that is not the one the migrate step uses (MIGRATION_DATABASE_URL_OVERRIDE),"
    say "so this upgrade would change two databases. Point both at the same database,"
    say "or set GEOLENS_API_RUN_MIGRATIONS=false."
    say ""
    say "Nothing was changed."
    fail "Refusing to upgrade two databases at once."
  fi
  # The same name on two endpoints is one database behind a pooler, or two
  # databases; only the operator knows which. Neither endpoint is printed.
  if [ "$EXTERNAL_DB" = "1" ]; then
    _migrate_endpoint="$(url_endpoint "$_migration_db_url" || true)"
    _api_endpoint="$(url_endpoint "$_runtime_override" || true)"
    if [ "$_migrate_endpoint" != "$_api_endpoint" ] || [ -z "$_migrate_endpoint" ]; then
      say "The migrate step and the api, which migrates the database when it starts,"
      say "reach it through different hosts or ports: check MIGRATION_DATABASE_URL_OVERRIDE"
      say "and DATABASE_URL_OVERRIDE in .env. If those are two different databases, this"
      say "upgrade migrates both and your backup has to cover both."
      say "GEOLENS_API_RUN_MIGRATIONS=false leaves the migration to the migrate step."
      say ""
    fi
    _migrate_endpoint=""
    _api_endpoint=""
  fi
fi
_migration_override=""
_runtime_override=""
_migration_db_url=""
_named_dbs=""
if [ "$EXTERNAL_DB" = "1" ] && [ "$EXTERNAL_DB_BACKUP_TAKEN" != "1" ]; then
  say "The migration runs against a database this script cannot dump: the one that"
  say "MIGRATION_DATABASE_URL_OVERRIDE or DATABASE_URL_OVERRIDE names is not"
  say "${POSTGRES_DB} in the bundled db container."
  say ""
  say "Back it up with no writers running: stop them with"
  say "  docker compose $COMPOSE_FLAGS stop api worker"
  say "and take a backup or snapshot, or rely on your provider's point-in-time"
  say "recovery. Then run:"
  say "  $(shell_quote "$SCRIPT_DIR/upgrade.sh") --external-db-backup-taken $(shell_quote "$TARGET_RAW")"
  say ""
  say "Nothing was changed."
  fail "Refusing to upgrade a database without a confirmed backup."
fi
say ""

# The dump holds password hashes, API key hashes and encrypted credentials, so
# keep it owner-only whatever the umask, and tighten a directory an earlier
# upgrade left looser.
BACKUP_TAIL="Nothing was stopped, .env still pins ${PREVIOUS_VERSION}, and the database is untouched."
[ ! -L "$BACKUP_DIR" ] \
  || fail "$BACKUP_DIR is a symlink; refusing to write the backup through it. $BACKUP_TAIL"
if [ -d "$BACKUP_DIR" ] && [ "$(ls -ld "$BACKUP_DIR" | cut -c5-10)" != "------" ]; then
  say "  tightening $BACKUP_DIR to owner-only (0700)"
fi
(umask 077 && mkdir -p "$BACKUP_DIR") && chmod 700 "$BACKUP_DIR" \
  || fail "Could not create $BACKUP_DIR with owner-only permissions; it is owned by $(ls -ld "$BACKUP_DIR" 2>/dev/null | awk '{print $3}'), you are $(id -un). $BACKUP_TAIL"
BACKUP_DIR_OWNER="$(ls -ld "$BACKUP_DIR" | awk '{print $3}')"
[ "$BACKUP_DIR_OWNER" = "$(id -un)" ] \
  || fail "$BACKUP_DIR is owned by $BACKUP_DIR_OWNER, not $(id -un). $BACKUP_TAIL"

# Serialize the release-file sync as well as the outage. A killed shell or a
# lost migration result leaves this directory in place until an operator has
# ruled out a live migration, including on an external database.
PROJECT="$(printf '%s\n' "$_rendered" | awk '/^name: / {gsub(/"/, "", $2); print $2; exit}')"
case "$PROJECT" in
  ''|*[!a-z0-9_-]*) fail "Could not identify the Compose project. $BACKUP_TAIL" ;;
esac
# Hold a signal back until the trap that releases the lock is in place. The
# child ignores it, so mkdir can't take the lock and still report a failure.
SIGNALED=false
trap 'SIGNALED=true' HUP INT PIPE TERM
if ! (trap '' HUP INT PIPE TERM; umask 077 && mkdir "$LOCK"); then
  [ "$SIGNALED" = false ] || exit 1
  if [ -e "$LOCK" ] || [ -L "$LOCK" ]; then
    lock_steps
    fail "Another install or upgrade may be running. Nothing was changed."
  fi
  fail "Could not create $LOCK. $BACKUP_TAIL"
fi
MIGRATION_STATE=before
# Neither a second signal nor a failed write to a closed terminal or pipe may
# stop the cleanup before it releases the lock.
cleanup_upgrade() {
  set +e
  trap '' HUP INT PIPE TERM
  _env_snapshot_cleanup 2>/dev/null || true
  if [ "$MIGRATION_STATE" != unknown ] && [ "$MIGRATION_STATE" != starting ]; then
    rmdir "$LOCK" || warn "Could not release $LOCK. See RUNBOOK.md section 10 from this script's release."
  fi
}
trap cleanup_upgrade EXIT
trap 'exit 1' HUP INT PIPE TERM
[ "$SIGNALED" = false ] || exit 1

# The record is data, never shell input. Check the whole identity before a
# retry can use a file from another release, project or database.
case "$POSTGRES_DB$ROLLBACK_VERSION$TARGET_VERSION" in
  */*|*'
'*) fail "Invalid upgrade backup name. $BACKUP_TAIL" ;;
esac
DUMP_PREFIX="${POSTGRES_DB}_pre_${ROLLBACK_VERSION}_to_${TARGET_VERSION}_"
SOURCE_REVISION=external
BACKUP_FILE=""
RETRY=0
rollback_record() {
  printf '%s\n' "project=$PROJECT" "source=$ROLLBACK_VERSION" "target=$TARGET_VERSION" \
    "revision=$SOURCE_REVISION" "dump=${BACKUP_FILE##*/}"
}
if [ -e "$RECORD" ] || [ -L "$RECORD" ]; then
  private_file "$RECORD" || fail "Unsafe or empty $RECORD. See RUNBOOK.md section 10 from this script's release."
  if [ "$EXTERNAL_DB" = 0 ]; then
    SOURCE_REVISION="$(sed -n 's/^revision=//p' "$RECORD")"
    _dump="$(sed -n 's/^dump=//p' "$RECORD")"
    case "$_dump" in
      */*) fail "Unsafe dump path in $RECORD." ;;
      "$DUMP_PREFIX"????????_??????.dump) BACKUP_FILE="$BACKUP_DIR/$_dump" ;;
      *) fail "Another upgrade is open in $RECORD. See RUNBOOK.md section 10 from this script's release." ;;
    esac
    case "$SOURCE_REVISION" in
      ''|*[!a-zA-Z0-9_,.-]*) fail "Invalid source revision in $RECORD." ;;
    esac
    private_file "$BACKUP_FILE" || fail "Missing or unsafe original dump in $RECORD. Do not replace it with a retry snapshot."
  fi
  rollback_record | cmp -s - "$RECORD" \
    || fail "The open upgrade in $RECORD does not match this project or release. See RUNBOOK.md section 10 from this script's release."
  # A finished rollback looks like a retry until its record is archived. The
  # original dump would then discard everything written since.
  warn "Use the RUNBOOK.md from this release, not an older installed copy: $RUNBOOK_URL"
  for _writer in api worker; do
    _writer_ids="$(compose ps -aq "$_writer" 2>/dev/null)" \
      || fail "Could not check whether $_writer is stopped. Nothing was changed."
    for _writer_id in $_writer_ids; do
      _writer_state="$(docker inspect --format 'state={{.State.Status}}' "$_writer_id" 2>/dev/null)" || _writer_state=""
      case "$_writer_state" in
        state=created|state=exited|state=dead) ;;
        *)
          warn "$_writer may be running while $RECORD is open, so the original dump or backup may lack recent edits."
          fail "Nothing was changed. See 'If anything was written before you archived the record' in RUNBOOK.md section 10." ;;
      esac
    done
  done
  # Stopped containers say nothing about what ran earlier, so only the operator
  # can confirm that the original dump or backup still holds everything.
  warn "$RECORD is open. A retry keeps its original dump or backup as the way back."
  warn "Edits, imports and scheduled worker jobs since then are not in it."
  warn "Answer no if you restored the database or started api or worker since then."
  _tty="${GEOLENS_UPGRADE_TTY:-/dev/tty}"
  _unwritten=""
  if (printf '' >>"$_tty") 2>/dev/null; then
    printf 'Has every writer stayed stopped since the failed attempt? Type yes to retry: ' >>"$_tty"
    read -r _unwritten <"$_tty" || _unwritten=""
  fi
  [ "$_unwritten" = yes ] \
    || fail "Not retried without that confirmation from a terminal. Nothing was changed. See 'If anything was written before you archived the record' in RUNBOOK.md section 10."
  RETRY=1
  say "Retrying the open upgrade recorded in $RECORD."
fi

# --- Step 3: select the target version for compose ---------------------------
# Export only — the .env pin is deliberately NOT written yet. Compose reads the
# environment ahead of .env, so this is all the sync, pull and migrate steps
# below need in order to resolve the target release's images, while .env keeps
# naming the version that is actually installed until Step 8 says otherwise.
export GEOLENS_VERSION="$TARGET_VERSION"

# --- Step 4: sync the on-disk release files to the target tag ----------------
# Pull refreshes images only. Check out release files by path so HEAD stays
# put and the running upgrade and restore helpers stay on disk.
checkout_mount() (
  # Git replaces changed files. Container UIDs need to read the new inode
  # even when the operator runs the upgrade under umask 077.
  umask 022 && git checkout --quiet "$TARGET_REF" -- "$1" 2>/dev/null
)

# Naming a service whose profile is off still builds and starts it, and naming
# one that an override removed fails. An external database doesn't settle it:
# a db service left active still needs its updates. Call this only once the
# compose files are synced, since the sync can bring db back.
db_service_active() {
  [ "$EXTERNAL_DB" = 1 ] || return 0
  _active_services="$(compose config --services)" && [ -n "$_active_services" ] \
    || fail "Could not list the active Compose services. $BACKUP_TAIL"
  printf '%s\n' "$_active_services" | grep -qx db
}

say "Step 1/5: syncing release files to ${TARGET_TAG}, then pulling prebuilt images"
DB_CONF="db/postgresql.conf"
DB_MOUNT_CHANGED=0
DB_ROLE_HELPER="scripts/lib/configure-runtime-db-role.sh"
DB_CONF_AT_TARGET=0
DB_DOCKERFILE="db/Dockerfile"
if [ "$IS_GIT_CHECKOUT" = "1" ]; then
  if [ "$TARGET_TAG_FETCHED" = "1" ]; then
    # Compose files are the critical part (image tags + services/mounts/env).
    if git checkout --quiet "$TARGET_REF" -- \
         docker-compose.prod.yml docker-compose.yml .env.example 2>/dev/null; then
      say "  compose files synced to ${TARGET_TAG}"
    else
      warn "Could not check out ${TARGET_TAG} compose files — keeping the current ones."
      warn "If this release changed docker-compose.prod.yml, review it after the upgrade."
    fi
    # Keep the caller's mask for host-only helpers. Releases can omit
    # individual mounts, so one missing file must not block the others.
    git checkout --quiet "$TARGET_REF" -- scripts/lib \
      ":(exclude)$DB_ROLE_HELPER" 2>/dev/null \
      || warn "Could not sync host helpers from ${TARGET_TAG}."
    for _helper in "$DB_ROLE_HELPER" \
      scripts/minio-setup.sh scripts/backup-entrypoint.sh; do
      git cat-file -e "$TARGET_REF:$_helper" 2>/dev/null || continue
      if ! checkout_mount "$_helper"; then
        warn "Could not sync $_helper from ${TARGET_TAG}."
      elif [ "$_helper" = "$DB_ROLE_HELPER" ] && [ "$EXTERNAL_DB" = 0 ]; then
        # A failed pull can leave the release helper on disk while restore
        # still sees the previous inode, or no mount on an older install.
        if ! compose exec -T db cat /usr/local/bin/configure-runtime-db-role 2>/dev/null | cmp -s - "$DB_ROLE_HELPER"; then
          DB_MOUNT_CHANGED=1
        fi
      fi
    done
    SOURCE_REF="refs/tags/v$ROLLBACK_VERSION"
    if ! valid_release "$ROLLBACK_VERSION"; then
      SOURCE_REF=""
    elif ! fetch_release_ref "$SOURCE_REF"; then
      # A mirror may prune older tags. Use the exact local tag only for comparisons.
      SOURCE_REF="$(git show-ref --verify --hash "$SOURCE_REF" 2>/dev/null)" || SOURCE_REF=""
    fi
    # Sites can customize first-boot SQL. Only replace a known release copy.
    if git cat-file -e "$TARGET_REF:scripts/init-db.sh" 2>/dev/null &&
       ! git diff --quiet "$TARGET_REF" -- scripts/init-db.sh 2>/dev/null; then
      if [ -n "$SOURCE_REF" ] && git cat-file -e "$SOURCE_REF:scripts/init-db.sh" 2>/dev/null &&
         git diff --quiet "$SOURCE_REF" -- scripts/init-db.sh 2>/dev/null; then
        checkout_mount scripts/init-db.sh || warn "Could not sync scripts/init-db.sh from ${TARGET_TAG}."
      else
        warn "Keeping your scripts/init-db.sh. Review it against ${TARGET_TAG}."
      fi
    fi
    # db/postgresql.conf is bind-mounted into the db container, so a
    # release that changes a Postgres setting (temp_file_limit, log_temp_files)
    # never reaches an existing install unless this file is synced too. Unlike
    # the files above it is one operators are told to tune (RUNBOOK section 4),
    # so overwrite it ONLY when it still matches the installed checkout; a
    # customised file is left alone with instructions to merge by hand.
    #
    # Both tests compare file content against release blobs, never against
    # HEAD or the index. A path-restricted checkout updates the index and
    # worktree but leaves HEAD at the tag the install was created from, so
    # a HEAD comparison would read the previous upgrade's own file as an
    # operator edit and freeze the config forever; an index comparison
    # misses tuning the operator has staged, e.g. to version-control it.
    # Content against the installed release's blob is right in both cases:
    #   "needs changing"  = worktree differs from the TARGET tag's blob
    #   "operator edited" = worktree differs from the CURRENT release's blob
    # Unresolvable current tag => treated as edited, i.e. never clobbered.
    if git cat-file -e "${TARGET_REF}:${DB_CONF}" 2>/dev/null; then
      _db_conf_target="$(mktemp)"
      _db_conf_installed="$(mktemp)"
      if git show "${TARGET_REF}:${DB_CONF}" > "$_db_conf_target" 2>/dev/null; then
        if cmp -s "$_db_conf_target" "$DB_CONF"; then
          DB_CONF_AT_TARGET=1   # already the release's file on disk
        elif [ -n "$SOURCE_REF" ] && git show "${SOURCE_REF}:${DB_CONF}" > "$_db_conf_installed" 2>/dev/null \
             && cmp -s "$_db_conf_installed" "$DB_CONF"; then
          if checkout_mount "$DB_CONF"; then
            DB_CONF_AT_TARGET=1
            say "  ${DB_CONF} synced to ${TARGET_TAG}"
          fi
        else
          warn "${DB_CONF} does not match the installed release — keeping your version."
          if db_service_active; then
            warn "  Review 'git diff ${TARGET_TAG} -- ${DB_CONF}', merge any new settings,"
            warn "  then apply them with 'docker compose up -d --force-recreate db'."
          else
            warn "  Your active services leave out db, so there is nothing to apply."
          fi
        fi
      fi
      rm -f "$_db_conf_target" "$_db_conf_installed"
    fi
    # db is the only locally-built image in a prebuilt install: `compose
    # pull --ignore-buildable` at Step 5 skips it by definition, and
    # `docker compose up -d` does not rebuild an existing local image on
    # its own. Left unsynced, a release that bumps the PostGIS/pgvector
    # base (db/Dockerfile) never reaches an existing install through this
    # script, and a migration that depends on the newer base fails
    # mid-migrate with no earlier signal. Same content-vs-release-blob
    # comparison as ${DB_CONF} above: sync only when the file still
    # matches the installed release's blob, so an operator's own
    # Dockerfile edit is left alone.
    if git cat-file -e "${TARGET_REF}:${DB_DOCKERFILE}" 2>/dev/null; then
      _db_dockerfile_target="$(mktemp)"
      _db_dockerfile_installed="$(mktemp)"
      if git show "${TARGET_REF}:${DB_DOCKERFILE}" > "$_db_dockerfile_target" 2>/dev/null; then
        if cmp -s "$_db_dockerfile_target" "$DB_DOCKERFILE"; then
          : # already the release's file on disk — nothing to rebuild for
        elif [ -n "$SOURCE_REF" ] && git show "${SOURCE_REF}:${DB_DOCKERFILE}" > "$_db_dockerfile_installed" 2>/dev/null \
             && cmp -s "$_db_dockerfile_installed" "$DB_DOCKERFILE"; then
          if git checkout --quiet "$TARGET_REF" -- "$DB_DOCKERFILE" db/.dockerignore 2>/dev/null; then
            say "  ${DB_DOCKERFILE} synced to ${TARGET_TAG}"
          fi
        else
          warn "${DB_DOCKERFILE} does not match the installed release — keeping your version."
          if db_service_active; then
            warn "  Review 'git diff ${TARGET_TAG} -- ${DB_DOCKERFILE}', merge any base-image or"
            warn "  extension bump, then 'docker compose build db && docker compose up -d --force-recreate db'."
          else
            warn "  Your active services leave out db, so there is nothing to rebuild."
          fi
        fi
      fi
      rm -f "$_db_dockerfile_target" "$_db_dockerfile_installed"
    fi
  else
    if [ "$KEEP_CURRENT_FILES" = "1" ]; then
      warn "Could not fetch ${TARGET_TAG} from ${REPO_URL} — keeping the current checkout's compose/scripts (--keep-current-files)."
      warn "If this release changed docker-compose.prod.yml, scripts or db/postgresql.conf, review them after the upgrade."
    else
      say "Could not fetch ${TARGET_TAG} from ${REPO_URL}." >&2
      say "Upgrading now would run the new images under the current release's compose files," >&2
      say "mounted scripts and db/postgresql.conf. Nothing was changed." >&2
      say "Check the network and retry, or accept keeping the current files:" >&2
      say "  $(shell_quote "$SCRIPT_DIR/upgrade.sh") --keep-current-files $(shell_quote "$TARGET_VERSION")" >&2
      fail "Could not fetch release tag ${TARGET_TAG}."
    fi
  fi
else
  warn "git unavailable or not a git checkout — skipping release-file sync; keeping the current compose/scripts."
fi

DB_SERVICE_ACTIVE=1
db_service_active || DB_SERVICE_ACTIVE=0

# Compare the live config even on retries. Apply only a release copy so
# an upgrade cannot activate an operator's pending tuning by itself.
if [ "$DB_SERVICE_ACTIVE" = 1 ] && [ "$DB_CONF_AT_TARGET" = "1" ] && [ -f "$DB_CONF" ]; then
  _db_conf_running="$(mktemp)"
  if compose exec -T db cat /etc/postgresql/custom.conf > "$_db_conf_running" 2>/dev/null \
     && [ -s "$_db_conf_running" ] \
     && ! cmp -s "$_db_conf_running" "$DB_CONF"; then
    DB_MOUNT_CHANGED=1
  fi
  rm -f "$_db_conf_running"
fi
say ""

# --- Step 5: pull the new images, rebuild db locally if needed (the last steps before any downtime) ---------
# The running images carry only the `latest` tag. Tag them with the release read
# from the label (never a typed one, which could overwrite another image) so a
# restore under <repo>:<version> finds them locally instead of in the registry.
if [ "$ROLLBACK_FROM_LABEL" = "1" ]; then
  for _tg_svc in api worker; do
    _tg_cid="$(service_container "$_tg_svc")"
    [ -n "$_tg_cid" ] || continue
    _tg_img="$(docker inspect --format '{{.Config.Image}}' "$_tg_cid" 2>/dev/null || printf '')"
    _tg_id="$(docker inspect --format '{{.Image}}' "$_tg_cid" 2>/dev/null || printf '')"
    case "${_tg_img##*/}" in *:*) _tg_img="${_tg_img%:*}" ;; esac
    [ -n "$_tg_img" ] && [ -n "$_tg_id" ] || continue
    # api and worker share one repository, so each image is tagged only when its
    # own label is the release being kept, and never over a different image.
    _tg_label="$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$_tg_cid" 2>/dev/null || printf '')"
    _tg_have="$(docker image inspect --format '{{.Id}}' "$_tg_img:$ROLLBACK_VERSION" 2>/dev/null || printf '')"
    case "$_tg_img" in sha256|*@*) _tg_label="" ;; esac  # an id or digest names no repository
    if [ "${_tg_label#v}" != "$ROLLBACK_VERSION" ] || { [ -n "$_tg_have" ] && [ "$_tg_have" != "$_tg_id" ]; }; then
      warn "Not tagging the running $_tg_svc image as $ROLLBACK_VERSION; a restore will need the registry for it."
      continue
    fi
    docker tag "$_tg_id" "$_tg_img:$ROLLBACK_VERSION" >/dev/null 2>&1 \
      || warn "Could not tag the running $_tg_svc image as $ROLLBACK_VERSION; a restore will need the registry."
  done
fi
compose pull --ignore-buildable \
  || fail "Could not pull prebuilt images for $TARGET_VERSION. Nothing was stopped, .env still pins ${PREVIOUS_VERSION}, and the database is untouched."
say ""

# Deciding whether the db image needs rebuilding, and the `compose build db`
# call itself, run here in the pre-outage window rather than after Step 6's
# `compose stop api worker`. `compose build db` is the only step
# `--ignore-buildable` deliberately skips, so on a cache miss (db/Dockerfile
# changed, or the image's first build) it is a real network fetch of
# db/Dockerfile's base layer, the same slow-registry risk Step 5's pull
# comment above calls out. Running it after the stop would extend the outage
# by that fetch or fail the upgrade with the app already down; here a slow or
# failed fetch is caught before anything is stopped, matching Step 5's
# "Nothing was stopped" failure message. Only the db container recreate (a
# local operation against the image just built) stays in the post-backup
# phase: db must stay up through the dump, and the recreate needs the app
# already stopped to be worth doing before the migrate step.
#
# The rebuild is not gated on whether this run's sync step wrote a new file. A
# run that syncs db/Dockerfile and then fails before reaching the build (a
# compose pull failure is enough) leaves the target Dockerfile on disk with
# the old image still installed. On retry the sync comparison finds disk equal
# to the target blob, so a "file changed this run" flag would be 0 and the
# rebuild skipped, and migrations would run against the stale PostGIS/pgvector
# image with no earlier signal.
#
# DB_IMAGE_BUILT_MARKER tracks image state instead: a byte snapshot of the
# db/Dockerfile the local image was actually built from, written only after
# the build succeeds and the recreate that makes it live (see the post-backup
# block). Comparing the on-disk Dockerfile against that marker, not the
# release blob, answers "does the built image match what's on disk" regardless
# of which run last touched it. A cmp-based snapshot avoids a sha256sum/shasum
# dependency, like the content-vs-release-blob comparisons above. A missing
# marker (first run of this script version, or a lost marker file) means
# "needs rebuild": a one-time rebuild that hits Docker's build cache when the
# image already matches and establishes the marker.
DB_IMAGE_BUILT_MARKER="$PROJECT_ROOT/.geolens-db-image-built-from"
DB_IMAGE_NEEDS_REBUILD=0
if [ "$DB_SERVICE_ACTIVE" = 1 ] && [ -f "$DB_DOCKERFILE" ] \
   && { [ ! -f "$DB_IMAGE_BUILT_MARKER" ] || ! cmp -s "$DB_IMAGE_BUILT_MARKER" "$DB_DOCKERFILE"; }; then
  DB_IMAGE_NEEDS_REBUILD=1
fi

# The marker alone cannot tell "the on-disk Dockerfile matches what was built"
# apart from "and that build is what the container is actually running", which
# is why it is written only after the recreate succeeds: a build that succeeds
# while the recreate fails must not leave a marker claiming success while the
# container is still on the old image, or a retry would skip both and run
# migrations against the stale container. This block is a second, independent
# check for the same class of drift from any other cause (a marker restored
# from backup, an operator's out-of-band `docker restart` or `down`+`up`):
# even when the marker matches db/Dockerfile, compare the running container's
# image id against the id compose would build and run for `db`; a mismatch
# forces a rebuild and recreate. `compose config --images` resolves the
# configured image name from the compose file alone (no container required),
# so this works even before `db` has been created, and db is never stopped by
# this script, so reading its state before the api/worker stop is equivalent
# to after. Any lookup failing empty (no container yet, unreadable) fails
# open, like this script's other best-effort probes, since forcing a rebuild
# on every uncertain read would defeat the marker's purpose.
DB_IMAGE_STALE_CONTAINER=0
if [ "$DB_SERVICE_ACTIVE" = 1 ] && [ "$DB_IMAGE_NEEDS_REBUILD" = "0" ]; then
  # Every lookup below ends in `|| printf ''`: without it, `compose ps -q
  # db`, `docker inspect` or `docker image inspect` returning nonzero (the
  # db container vanished mid-check, or Docker hiccups) would abort the
  # whole upgrade under `set -eu`, contradicting "fails open". A failing
  # probe skips this one drift check instead.
  _db_image_tag="$(compose config --images db 2>/dev/null | head -n 1)"
  _db_container_id="$(compose ps -q db 2>/dev/null || printf '')"
  if [ -n "$_db_image_tag" ] && [ -n "$_db_container_id" ]; then
    _db_running_image_id="$(docker inspect --format '{{.Image}}' "$_db_container_id" 2>/dev/null || printf '')"
    _db_built_image_id="$(docker image inspect --format '{{.Id}}' "$_db_image_tag" 2>/dev/null || printf '')"
    if [ -n "$_db_running_image_id" ] && [ -z "$_db_built_image_id" ]; then
      # The tagged local image `compose config --images` resolved is
      # gone (pruned) even though a `db` container is running from some
      # image, so we cannot prove it still matches what db/Dockerfile
      # would build, which is what this check exists to prove before
      # skipping a rebuild. Treat a missing local image as a confirmed
      # mismatch.
      DB_IMAGE_STALE_CONTAINER=1
      warn "The locally built db image (${_db_image_tag}) was not found locally (pruned?) — rebuilding it."
    elif [ -n "$_db_running_image_id" ] && [ -n "$_db_built_image_id" ] \
       && [ "$_db_running_image_id" != "$_db_built_image_id" ]; then
      DB_IMAGE_STALE_CONTAINER=1
      warn "The running db container's image does not match the locally built db image — rebuilding and recreating it."
    fi
  fi
fi

# Runs here, before Step 6's stop, so a db/Dockerfile base-layer fetch (the
# one thing --ignore-buildable skips) cannot extend the outage or fail the
# upgrade after downtime has begun. Only the container recreate that makes
# this build live stays in the post-backup phase below.
if [ "$DB_IMAGE_NEEDS_REBUILD" = "1" ] || [ "$DB_IMAGE_STALE_CONTAINER" = "1" ]; then
  say "Rebuilding the db image (db/Dockerfile differs from what the local image was last built from)"
  compose build db \
    || fail "Could not rebuild the db image from ${DB_DOCKERFILE}. Nothing was stopped, .env still pins ${PREVIOUS_VERSION}, and the database is untouched."
  say ""
fi

# --- Step 6: stop the app, then take the pre-upgrade backup ------------------
# This line is the boundary. Everything ABOVE it — the release-file
# sync and the image pull — runs with the previous release still serving, which
# is where the download belongs: on a self-hosted link it is the longest part of
# an upgrade and it does not need the app to be down. Everything BELOW it runs
# with api + worker stopped, so a data migration may assume it sees the final
# state of the old data with no concurrent application writes behind it. A
# one-shot backfill that ran while the old code was still accepting writes would
# silently miss every row written in the window, and Alembic never re-runs the
# revision to repair them.
#
# Stopping the writers is also what makes the dump a consistent, no-lost-writes
# snapshot: pg_dump snapshots when it BEGINS and does NOT block
# writers, so a write acknowledged during the dump would be absent from the
# backup and lost if a failed migration later triggered the restore recipe.
#
# api and worker are the only services that write the catalog schema. db stays
# up (the dump and the migration both need it); frontend and titiler stay up and
# keep answering, though the frontend can only return errors for API calls until
# the new api is running.
STAMP="$(date '+%Y%m%d_%H%M%S')"
if [ "$RETRY" = 1 ]; then
  SNAPSHOT="$BACKUP_DIR/${POSTGRES_DB}_retry_${TARGET_VERSION}_${STAMP}_$$.dump"
else
  SNAPSHOT="$BACKUP_DIR/${DUMP_PREFIX}${STAMP}.dump"
  if [ "$EXTERNAL_DB" = 0 ]; then
    BACKUP_FILE=$SNAPSHOT
  fi
fi
[ ! -e "$SNAPSHOT" ] && [ ! -L "$SNAPSHOT" ] \
  || fail "$SNAPSHOT already exists; refusing to write the backup over it. $BACKUP_TAIL"

# Include stopped replicas, but exclude one-off Compose jobs. Image health
# checks only test liveness, so each replica must also pass the database probe.
writer_ready() {
  _ids=$(compose ps --all -q "$1" 2>/dev/null) || return 1
  _found=false
  while IFS= read -r _cid; do
    [ -n "$_cid" ] || continue
    _state=$(docker inspect --format \
      '{{index .Config.Labels "com.docker.compose.oneoff"}} {{.State.Status}} {{with .State.Health}}{{.Status}}{{end}}' \
      "$_cid" 2>/dev/null) || return 1
    case "$_state" in
      [Tt]rue' '*) continue ;;
      [Ff]alse' running healthy') ;;
      *) return 1 ;;
    esac
    docker exec "$_cid" python -B -c '
import http.client, sys
conn = http.client.HTTPConnection("localhost", int(sys.argv[1]), timeout=3)
conn.request("GET", "/health/ready")
sys.exit(conn.getresponse().status != 200)
' "$2" >/dev/null 2>&1 || return 1
    _found=true
  done <<EOF
$_ids
EOF
  [ "$_found" = true ]
}

writers_ready() {
  _try=0
  while [ "$_try" -lt 18 ]; do
    _pending=""
    for _writer in api worker; do
      case "$_writer" in api) _port=8000 ;; worker) _port=8001 ;; esac
      writer_ready "$_writer" "$_port" || _pending="${_pending} $_writer"
    done
    [ -n "$_pending" ] || return 0
    _try=$((_try + 1))
    sleep 5
  done
  for _writer in $_pending; do warn "$_writer is not ready after startup."; done
  return 1
}

WRITERS_HANDLED=false
report_restore() {
  # A signal or a message that nobody can read must not stop the restart.
  set +e
  trap '' HUP INT PIPE TERM
  WRITERS_HANDLED=true
  if [ "$RETRY" = 1 ]; then
    warn "A previous attempt may have committed migrations. Leaving writers stopped. See $RECORD."
    return 0
  fi
  export GEOLENS_VERSION="$ROLLBACK_VERSION"
  say "Restarting GeoLens ${ROLLBACK_VERSION}. Wait for this to finish; it can take a few minutes."
  # Without --no-deps this would also launch the migration.
  if compose up -d --no-deps api worker >/dev/null 2>&1 && writers_ready; then
    say "Restored GeoLens ${ROLLBACK_VERSION}: api + worker are running again."
    say "If you stopped backup and are not retrying now, restart it ($RUNBOOK_URL, section 10)."
  else
    warn "Could not confirm api + worker readiness on GeoLens ${ROLLBACK_VERSION}."
    warn "  docker compose $COMPOSE_FLAGS logs api worker"
  fi
  [ "$EXTERNAL_DB" = 0 ] \
    || warn "Your backup may now lack recent edits. Stop api + worker and take a new one before you retry."
}

# Until rollback_trap takes over, no migration can have started, so any exit
# brings the previous writers back.
outage_trap() {
  rc=$?
  # Bash can run this while a call to compose() still has its output redirected.
  exec >&8 2>&9
  set +e
  trap '' HUP INT PIPE TERM
  if [ "$rc" -ne 0 ] && [ "$WRITERS_HANDLED" = false ]; then
    warn "Upgrade stopped before any migration."
    report_restore
  fi
  cleanup_upgrade
}

say "Step 2/5: stopping api + worker — the upgrade outage starts here"
exec 8>&1 9>&2
trap outage_trap EXIT
# A failed stop cannot guarantee a consistent snapshot.
if ! compose stop api worker >/dev/null 2>&1; then
  report_restore
  fail "Could not stop api/worker to quiesce writers. The database was not touched (refusing to dump or migrate under active writers)."
fi

if [ "$EXTERNAL_DB" = "1" ]; then
  say "  no pre-upgrade dump: the database is external, so your own backup is the way back"
else
  if [ "$RETRY" = 1 ]; then
    compose exec -T db pg_restore -f /dev/null < "$BACKUP_FILE" >/dev/null 2>&1 \
      || fail "Original rollback dump failed verification: $BACKUP_FILE. Leaving writers stopped."
    say "  retry snapshot only (may include committed migrations) -> $SNAPSHOT"
  else
    SOURCE_REVISION="$(compose exec -T db psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      -c "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM catalog.alembic_version")" || SOURCE_REVISION=""
    case "$SOURCE_REVISION" in
      ''|*[!a-zA-Z0-9_,.-]*)
        report_restore
        fail "Could not read the source revision from catalog.alembic_version. No migration started." ;;
    esac
    say "  pre-upgrade database backup at $SOURCE_REVISION -> $SNAPSHOT"
  fi
  # -Fc custom-format dump (the format restore.sh expects via pg_restore). Stream
  # to the host file via `exec -T` so the dump lands outside the container.
  # The empty file is created 0600 first because a default ACL on the directory
  # overrides the umask; the redirect then keeps that mode.
  if ! (umask 077; : > "$SNAPSHOT" && chmod 600 "$SNAPSHOT" \
      && compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      -Fc --no-owner --no-acl > "$SNAPSHOT"); then
    rm -f "$SNAPSHOT"
    report_restore
    fail "Pre-upgrade backup failed (pg_dump). Aborting before the database was changed."
  fi
  if [ ! -s "$SNAPSHOT" ]; then
    rm -f "$SNAPSHOT"
    report_restore
    fail "Pre-upgrade backup is empty. Aborting before the database was changed."
  fi
  # A truncated dump can still pass --list because its table of contents
  # sits at the front. Read every data block before applying migrations.
  if ! compose exec -T db pg_restore -f /dev/null < "$SNAPSHOT" >/dev/null 2>&1; then
    rm -f "$SNAPSHOT"
    report_restore
    fail "Pre-upgrade backup did not read back cleanly (truncated or corrupt). Aborting before the database was changed."
  fi
  say "  verified snapshot: $SNAPSHOT"
fi
say ""

print_rollback() {
  say ""
  say "=============================== ROLLBACK ==============================="
  say "RUNBOOK.md below means this release's copy. The upgrade doesn't replace the one"
  say "in this directory, and older copies lack these steps:"
  say "  $RUNBOOK_URL"
  if [ "$EXTERNAL_DB" = 0 ]; then
    say "Original database revision: $SOURCE_REVISION. A retry snapshot may contain later migrations."
  fi
  # The project directory compose() passes, so these reach the same project
  # whatever directory the files in COMPOSE_FILE sit in.
  _rollback_compose="docker compose --project-directory $(shell_quote "$PROJECT_ROOT") $COMPOSE_FLAGS"
  # Compose reads an exported GEOLENS_VERSION ahead of .env. Every command
  # below, restore.sh's included, has to pick this run's project, whatever
  # project name the recovery shell exports.
  say "1. Re-pin the previous version in .env, and clear any exported value in the"
  say "   shell you run the steps below from:"
  say "     GEOLENS_VERSION=${ROLLBACK_VERSION}"
  say "     unset GEOLENS_VERSION"
  # An exported empty name differs from none: Compose then skips .env's name.
  if [ -n "${COMPOSE_PROJECT_NAME:-}" ]; then
    say "     export COMPOSE_PROJECT_NAME=$(shell_quote "$COMPOSE_PROJECT_NAME")"
  elif [ -n "${COMPOSE_PROJECT_NAME+set}" ]; then
    say "     export COMPOSE_PROJECT_NAME=''"
  else
    say "     unset COMPOSE_PROJECT_NAME"
  fi
  # Starting the upgraded containers could migrate the restored data forward.
  say "2. Confirm migrate has stopped in project $PROJECT before removing any containers:"
  say "     $_rollback_compose ps -a migrate"
  say "   Then remove the new release's migrate, api, worker and backup containers:"
  say "     $_rollback_compose rm -sf migrate api worker backup"
  say "   Stop any remaining writers. Save separate copies of the current catalog and storage."
  if [ "$EXTERNAL_DB" = "1" ]; then
    say "3. Restore the external database from the last backup you took before the"
    say "   attempt that created rollback.txt."
    say "   It lacks everything written since it was taken. If any writer has run since,"
    say "   first follow 'If anything was written before you archived the record' in"
    say "   RUNBOOK.md section 10. Take a new backup before another attempt."
  else
    say "3. Restore the pre-upgrade database dump."
    say "   It lacks everything written since it was taken. If any writer has run since,"
    say "   first follow 'If anything was written before you archived the record' in"
    say "   RUNBOOK.md section 10."
    say "     $(shell_quote "$SCRIPT_DIR/restore.sh") --keep-stopped $(shell_quote "$BACKUP_FILE")"
    say "   Use the matching restore helper from this release. It needs room for a second"
    say "   database. Helpers before 1.36 overwrite the database in place."
  fi
  say "4. After a successful restore, follow RUNBOOK.md section 2,"
  say "   'Reconcile storage after restore or rollback'. While every writer is still"
  say "   stopped, archive the rollback record so that no later edit depends on this dump:"
  say "     mv -i $(shell_quote "$RECORD") $(shell_quote "$BACKUP_DIR")/rollback_\$(date +%Y%m%d_%H%M%S).txt"
  say "   Then start the previous version without its worker."
  say "     $_rollback_compose up -d --scale backup=0 --scale worker=0"
  say "5. Restored retention rules and queued jobs run as soon as the worker starts."
  say "   Check both (RUNBOOK.md section 10, 'Start the old worker last'), then start it."
  say "     $_rollback_compose up -d --scale backup=0"
  say "6. Verify the application (RUNBOOK.md section 10, 'Close the upgrade')."
  say "   If previously enabled, start backup last. It runs immediately."
  say "     $_rollback_compose up -d backup"
  say ""
  if [ "$EXTERNAL_DB" = "1" ]; then
    say "Note: 'alembic downgrade' is NOT a supported rollback — restore your backup."
  else
    say "Note: 'alembic downgrade' is NOT a supported rollback — restore the dump."
  fi
  if [ -f "$RECORD" ]; then
    say "Once you verify the upgrade, archive $RECORD (RUNBOOK.md section 10, 'Close the upgrade')."
  fi
  say "======================================================================="
}
rollback_trap() {
  rc=$?
  set +e
  trap '' HUP INT PIPE TERM
  if [ "$rc" -ne 0 ]; then
    warn "Upgrade FAILED (exit $rc)."
    case "$MIGRATION_STATE" in
      before)
        # Once the record is visible, resuming writes would make it stale.
        if [ ! -e "$RECORD" ]; then
          report_restore
        else
          print_rollback
        fi ;;
      unknown)
        warn "Migration outcome unknown. Keep api and worker stopped. The .env pin is unchanged."
        lock_steps ;;
      starting)
        warn "Stack startup is unresolved. The new pin is in place, and Compose may have launched migrate again."
        lock_steps ;;
      failed)
        warn "Keep api and worker stopped until you finish the upgrade or restore the original database."
        print_rollback ;;
      succeeded) print_rollback ;;
    esac
  fi
  cleanup_upgrade
}
trap rollback_trap EXIT
exec 8>&- 9>&-

# Single-file bind mounts keep the original inode after Git replaces a
# file. Recreate once for stale mounts or images after verifying the dump
# and before the migration, while the app is already stopped.
if [ "$DB_MOUNT_CHANGED" = "1" ] || [ "$DB_IMAGE_NEEDS_REBUILD" = "1" ] || [ "$DB_IMAGE_STALE_CONTAINER" = "1" ]; then
  say "Recreating the db container"
  compose up -d --force-recreate --no-deps --wait db \
    || fail "Could not recreate the db container to apply the release image or mounted files."
  say ""
  # Only now, after the recreate that makes the running container match
  # db/Dockerfile has succeeded, does the built image reflect the current
  # file, so the marker is recorded here rather than right after `compose
  # build db`. A build that succeeds followed by a recreate that fails must
  # leave the marker as it was (missing or stale), so a retry rebuilds and
  # recreates again.
  if [ "$DB_IMAGE_NEEDS_REBUILD" = "1" ] || [ "$DB_IMAGE_STALE_CONTAINER" = "1" ]; then
    # .tmp-then-mv so a container or host killed mid-write never leaves a
    # truncated marker under the final name. Failing to record it is not
    # fatal (it costs a redundant, cache-hit rebuild on the next upgrade)
    # but is surfaced so a repeatedly-rebuilding operator knows why.
    if cp "$DB_DOCKERFILE" "${DB_IMAGE_BUILT_MARKER}.tmp" 2>/dev/null \
       && mv "${DB_IMAGE_BUILT_MARKER}.tmp" "$DB_IMAGE_BUILT_MARKER" 2>/dev/null; then
      :
    else
      rm -f "${DB_IMAGE_BUILT_MARKER}.tmp"
      warn "Could not record the db image build marker at ${DB_IMAGE_BUILT_MARKER} — the next upgrade will rebuild again even if db/Dockerfile has not changed."
    fi
  fi
fi

# --- Step 7: run migrations (fail-closed) BEFORE bringing the app up ---------
say "Step 3/5: running database migrations (fail-closed)"
# Before the record exists: once it does, a failed write would leave the
# writers stopped.
say "  rollback record: $RECORD"
# Publish the verified rollback target atomically before Docker can start
# migration work. A pre-launch db recreate failure can still resume normal
# writes, so it must not pin a snapshot that a future attempt would reuse.
if [ "$RETRY" = 0 ]; then
  _tmp_record="$(mktemp "$BACKUP_DIR/.rollback.XXXXXX")"
  chmod 600 "$_tmp_record"
  rollback_record > "$_tmp_record"
  mv "$_tmp_record" "$RECORD"
fi
# Even a failed launch command can mean the response was lost. Only a
# successful wait with a single numeric exit status establishes completion.
MIGRATION_STATE=unknown
compose up -d --no-deps migrate || fail "Docker did not confirm the migration launch."
migrate_cid="$(compose ps -aq migrate 2>/dev/null)" || migrate_cid=""
case "$migrate_cid" in
  ''|*[!0-9a-f]*) fail "Could not find the migrate one-shot container unambiguously after starting it." ;;
esac
m_exit="$(docker wait "$migrate_cid" 2>/dev/null)" || fail "Lost contact while waiting for migrate."
case "$m_exit" in
  0) MIGRATION_STATE=succeeded ;;
  *[!0-9]*|'') fail "Docker returned no reliable migrate exit code." ;;
  *)
    MIGRATION_STATE=failed
    warn "migrate one-shot exit=$m_exit. Last 30 log lines:"
    compose logs --tail 30 migrate 2>&1 | sed 's/^/  /' >&2
    fail "Migrations did NOT complete. The database may already hold part of ${TARGET_VERSION}'s migrations, and $TARGET_VERSION was NOT started. The version pin in .env still reads ${PREVIOUS_VERSION}." ;;
esac
# The old writers can't run on the new schema, so only the new release ends the
# outage. From here on, output that nobody reads must not stop the script. Drop
# it after the first failed write: bash 3.2 keeps the text and puts it into the
# next command substitution, and Compose dies when it writes to a closed pipe.
trap '' PIPE
say "  migrations applied." || exec >/dev/null
say "" || exec >/dev/null

# --- Step 8: pin the new version, bring the app up, health gate --------------
# The .env pin moves here, once the migrations have committed, not before
# them. If it moved first, a failed upgrade would leave .env naming a version
# whose migrations had not run, and re-running this script would read that pin
# as the installed version, decide there was nothing to upgrade, and exit 0
# with the app still stopped.
say "Step 4/5: pinning GEOLENS_VERSION=$TARGET_VERSION in .env" || exec >/dev/null
export GEOLENS_VERSION="$TARGET_VERSION"
update_env_value GEOLENS_VERSION "$TARGET_VERSION"
say "" || exec >/dev/null

say "Step 5/5: starting GeoLens $TARGET_VERSION — the outage ends here" || exec >/dev/null
printf '\n' >&2 || exec 2>/dev/null
# The full stack includes migrate. A disconnected Compose client cannot tell
# us whether the one-shot has run again or which writers have already started.
MIGRATION_STATE=starting
compose up -d || fail "compose up failed for $TARGET_VERSION."
MIGRATION_STATE=succeeded
if ! wait_for_healthy || ! writers_ready; then
  fail "GeoLens $TARGET_VERSION did not come up cleanly. See the failing service output above."
fi

cleanup_upgrade
trap - EXIT HUP INT PIPE TERM
say ""
say "GeoLens upgraded to $TARGET_VERSION and is healthy."
say ""
[ "$EXTERNAL_DB" = "1" ] || say "Pre-upgrade backup kept at: $BACKUP_FILE"
print_rollback
