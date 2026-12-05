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
#   9. Success: print the ROLLBACK recipe for reference. Any failure: print the
#      same rollback recipe and exit non-zero — and while the app is still
#      deliberately stopped, put the PREVIOUS release back first.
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
# git is NOT required up front: it is only needed to resolve the LATEST release
# tag when no explicit target is given (Step 2 below) and for the best-effort
# release-file sync (Step 3, which warns + continues pull-only without it). A
# Docker-only host can run `scripts/upgrade.sh <version>` with no git installed.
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
  need_command git  # resolving the latest tag needs `git ls-remote`
  TARGET_RAW="$(resolve_latest_remote_tag "$REPO_URL")"
  [ -n "$TARGET_RAW" ] || fail "Could not resolve a release tag from $REPO_URL. Pass an explicit version: scripts/upgrade.sh <version>"
fi
# Published image tags are bare semver (1.2.4); accept either v1.2.4 or 1.2.4.
TARGET_VERSION="${TARGET_RAW#v}"

case "$TARGET_VERSION" in
  [0-9]*.[0-9]*.[0-9]*) : ;;
  *) fail "Target '$TARGET_RAW' is not a vX.Y.Z release version." ;;
esac

# The exact release to roll back to. A `latest` (or missing) pin names whatever
# release the registry holds now, which is the new one, so read the version off
# the running api container's image label, which also works with the container
# stopped. Asked for or refused before anything changes when the label is
# unreadable.
valid_release() {
  case "$1" in *'
'*) return 1 ;; esac
  printf '%s' "$1" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$'
}
# One-off `compose run` containers share the service name; skip them.
service_container() {
  for _sc_cid in $(compose ps -aq "$1" 2>/dev/null); do
    [ "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$_sc_cid" 2>/dev/null || printf '')" = "True" ] && continue
    printf '%s\n' "$_sc_cid"
    return 0
  done
  return 0
}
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
# One fetch of the exact target tag serves this check and the Step 4 sync.
IS_GIT_CHECKOUT=0
TARGET_TAG_FETCHED=0
if command -v git >/dev/null 2>&1 && git rev-parse --git-dir >/dev/null 2>&1; then
  IS_GIT_CHECKOUT=1
  if git fetch --depth 1 --quiet "$REPO_URL" "refs/tags/${TARGET_TAG}:refs/tags/${TARGET_TAG}" 2>/dev/null \
     || git fetch --quiet "$REPO_URL" "refs/tags/${TARGET_TAG}:refs/tags/${TARGET_TAG}" 2>/dev/null; then
    TARGET_TAG_FETCHED=1
  fi
fi
if [ -n "$DATABASE_URL_OVERRIDE_VALUE" ] \
   && [ "$bundled_runtime_override" = "false" ]; then
  say "External database configured (DATABASE_URL_OVERRIDE) — skipping the bundled PostgreSQL major check."
else
  if [ "$IS_GIT_CHECKOUT" = "1" ]; then
    # A tag already present locally answers this even when the fetch failed.
    target_pg_major="$(git show "${TARGET_TAG}:db/Dockerfile" 2>/dev/null \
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
  say "  https://github.com/geolens-io/geolens/blob/${TARGET_TAG}/RUNBOOK.md"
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
  say "  scripts/upgrade.sh --external-db-backup-taken ${TARGET_RAW}"
  say ""
  say "Nothing was changed."
  fail "Refusing to upgrade a database without a confirmed backup."
fi
say ""

# --- Step 3: select the target version for compose ---------------------------
# Export only — the .env pin is deliberately NOT written yet. Compose reads the
# environment ahead of .env, so this is all the sync, pull and migrate steps
# below need in order to resolve the target release's images, while .env keeps
# naming the version that is actually installed until Step 8 says otherwise.
export GEOLENS_VERSION="$TARGET_VERSION"

# --- Step 4: sync the on-disk release files to the target tag ----------------
# `compose pull` refreshes images only. Without this sync the operator would
# keep the old checkout's compose file and container-mounted helper scripts,
# so a release that changed compose (a new service, mount, or env wiring)
# would boot new images against stale config. A path-restricted checkout of
# the target tag refreshes the compose files, scripts/lib, and the mounted
# helper scripts, but deliberately excludes the running scripts (upgrade.sh /
# restore.sh / install.sh) so this script is never swapped under itself
# mid-run, and never touches .env (gitignored). Best-effort: a non-git install
# or any git failure warns and continues with the current files (pull only)
# rather than aborting the upgrade. Local edits to the tracked files above are
# replaced.
say "Step 1/5: syncing release files to ${TARGET_TAG}, then pulling prebuilt images"
DB_CONF="db/postgresql.conf"
DB_CONF_CHANGED=0
DB_CONF_AT_TARGET=0
DB_DOCKERFILE="db/Dockerfile"
if [ "$IS_GIT_CHECKOUT" = "1" ]; then
  if [ "$TARGET_TAG_FETCHED" = "1" ]; then
    # Compose files are the critical part (image tags + services/mounts/env).
    if git checkout --quiet "$TARGET_TAG" -- \
         docker-compose.prod.yml docker-compose.yml .env.example 2>/dev/null; then
      say "  compose files synced to ${TARGET_TAG}"
    else
      warn "Could not check out ${TARGET_TAG} compose files — keeping the current ones."
      warn "If this release changed docker-compose.prod.yml, review it after the upgrade."
    fi
    # Container-mounted helper scripts (best-effort; not every release ships all).
    if git checkout --quiet "$TARGET_TAG" -- \
         scripts/lib scripts/minio-setup.sh scripts/backup-entrypoint.sh 2>/dev/null; then
      say "  mounted helper scripts synced to ${TARGET_TAG}"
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
    if [ -n "${CURRENT_VERSION:-}" ] && [ "$CURRENT_VERSION" != "latest" ]; then
      git fetch --depth 1 --quiet "$REPO_URL" \
        "refs/tags/v${CURRENT_VERSION}:refs/tags/v${CURRENT_VERSION}" 2>/dev/null || true
    fi
    if git cat-file -e "${TARGET_TAG}:${DB_CONF}" 2>/dev/null; then
      _db_conf_target="$(mktemp)"
      _db_conf_installed="$(mktemp)"
      if git show "${TARGET_TAG}:${DB_CONF}" > "$_db_conf_target" 2>/dev/null; then
        if cmp -s "$_db_conf_target" "$DB_CONF"; then
          DB_CONF_AT_TARGET=1   # already the release's file on disk
        elif git show "v${CURRENT_VERSION:-}:${DB_CONF}" > "$_db_conf_installed" 2>/dev/null \
             && cmp -s "$_db_conf_installed" "$DB_CONF"; then
          if git checkout --quiet "$TARGET_TAG" -- "$DB_CONF" 2>/dev/null; then
            DB_CONF_AT_TARGET=1
            say "  ${DB_CONF} synced to ${TARGET_TAG}"
          fi
        else
          warn "${DB_CONF} does not match the installed release — keeping your version."
          warn "  Review 'git diff ${TARGET_TAG} -- ${DB_CONF}', merge any new settings,"
          warn "  then apply them with 'docker compose up -d --force-recreate db'."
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
    if git cat-file -e "${TARGET_TAG}:${DB_DOCKERFILE}" 2>/dev/null; then
      _db_dockerfile_target="$(mktemp)"
      _db_dockerfile_installed="$(mktemp)"
      if git show "${TARGET_TAG}:${DB_DOCKERFILE}" > "$_db_dockerfile_target" 2>/dev/null; then
        if cmp -s "$_db_dockerfile_target" "$DB_DOCKERFILE"; then
          : # already the release's file on disk — nothing to rebuild for
        elif git show "v${CURRENT_VERSION:-}:${DB_DOCKERFILE}" > "$_db_dockerfile_installed" 2>/dev/null \
             && cmp -s "$_db_dockerfile_installed" "$DB_DOCKERFILE"; then
          if git checkout --quiet "$TARGET_TAG" -- "$DB_DOCKERFILE" db/.dockerignore 2>/dev/null; then
            say "  ${DB_DOCKERFILE} synced to ${TARGET_TAG}"
          fi
        else
          warn "${DB_DOCKERFILE} does not match the installed release — keeping your version."
          warn "  Review 'git diff ${TARGET_TAG} -- ${DB_DOCKERFILE}', merge any base-image or"
          warn "  extension bump, then 'docker compose build db && docker compose up -d --force-recreate db'."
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
      say "  scripts/upgrade.sh --keep-current-files ${TARGET_VERSION}" >&2
      fail "Could not fetch release tag ${TARGET_TAG}."
    fi
  fi
else
  warn "git unavailable or not a git checkout — skipping release-file sync; keeping the current compose/scripts."
fi

# Git only says what is on DISK. Whether the running database is
# serving it is a question only the container can answer, and an attempt that
# synced the config and then failed later (a pull error, say) leaves the
# release's file on disk and the OLD inode inside the container — a retry that
# trusted git alone would skip the bounce and run on stale settings forever.
# Scoped to a file that IS the release's, so an operator's own tuning is never
# applied as a side effect of upgrading. No db container (external/managed
# Postgres) or an unreadable file leaves this at 0.
if [ "$DB_CONF_AT_TARGET" = "1" ] && [ -f "$DB_CONF" ]; then
  _db_conf_running="$(mktemp)"
  if compose exec -T db cat /etc/postgresql/custom.conf > "$_db_conf_running" 2>/dev/null \
     && [ -s "$_db_conf_running" ] \
     && ! cmp -s "$_db_conf_running" "$DB_CONF"; then
    DB_CONF_CHANGED=1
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
if [ -f "$DB_DOCKERFILE" ] \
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
if [ "$DB_IMAGE_NEEDS_REBUILD" = "0" ]; then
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
BACKUP_DIR="$PROJECT_ROOT/backups/pre-upgrade"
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
STAMP="$(date '+%Y%m%d_%H%M%S')"
BACKUP_FILE="$BACKUP_DIR/${POSTGRES_DB}_pre_${ROLLBACK_VERSION}_to_${TARGET_VERSION}_${STAMP}.dump"
# The name is predictable, so an entry planted while the directory was looser
# would steer the dump; nobody else can add one now that it is owner-only.
[ ! -e "$BACKUP_FILE" ] && [ ! -L "$BACKUP_FILE" ] \
  || fail "$BACKUP_FILE already exists; refusing to write the backup over it. $BACKUP_TAIL"

# Put the instance back the way we found it. `--no-deps` is load-bearing: the
# prod compose gives api a `depends_on: migrate: service_completed_successfully`
# edge, so a plain `up -d api worker` re-runs the one-shot — which on the
# migrate-failure path is the very thing that just failed, so the app would stay
# down. db is up throughout, so skipping deps costs nothing. GEOLENS_VERSION goes
# back to the previous release in the environment, which is what selects the old
# images; .env still names it (the pin does not move until Step 8).
APP_DOWN=0
restore_previous_app() {
  export GEOLENS_VERSION="$ROLLBACK_VERSION"
  compose up -d --no-deps api worker >/dev/null 2>&1
}

# `compose up -d` returns as soon as the containers are CREATED, which is not
# the same as the previous release serving again.
# The api image runs `alembic upgrade heads` on boot unless
# GEOLENS_API_RUN_MIGRATIONS=false, and refuses to start when it fails. So if a
# failed migration already committed a revision the OLD graph has never heard
# of, the restored api exits and the restart policy loops it. Watch it settle
# instead of reporting a restore that did not happen. An unreadable state fails
# open, like this script's other best-effort probes.
previous_app_settled() {
  _cid="$(compose ps -q api 2>/dev/null | head -n 1)"
  [ -n "$_cid" ] || return 1
  _i=0
  _state=""
  while [ "$_i" -lt 6 ]; do
    _i=$((_i + 1))
    _state="$(docker inspect --format '{{.State.Status}}' "$_cid" 2>/dev/null || printf '')"
    case "$_state" in
      restarting|exited|dead) return 1 ;;
      "") return 0 ;;
    esac
    sleep 5
  done
  [ "$_state" = "running" ]
}

report_restore() {
  if ! restore_previous_app; then
    warn "Could not start api + worker on GeoLens ${ROLLBACK_VERSION} — this instance is DOWN."
    warn "  docker compose $COMPOSE_FLAGS logs api"
    return 0
  fi
  if previous_app_settled; then
    say "Restored GeoLens ${ROLLBACK_VERSION}: api + worker are running again."
    return 0
  fi
  warn "GeoLens ${ROLLBACK_VERSION}'s api did not stay up — this instance is DOWN."
  warn "If the migration got far enough to commit a revision, the previous release"
  warn "cannot start against it: its own boot-time 'alembic upgrade heads' does not"
  warn "know that revision. Check with:"
  warn "  docker compose $COMPOSE_FLAGS logs api"
  if [ "$EXTERNAL_DB" = "1" ]; then
    warn "If that is what happened, going back means restoring the external database"
    warn "from your own backup (step 3 below), not restarting containers."
  else
    warn "If that is what happened, going back means restoring the pre-upgrade dump"
    warn "(step 3 below), not restarting containers."
  fi
}

say "Step 2/5: stopping api + worker — the upgrade outage starts here"
# Hard precondition: if the stop fails, a writer may still be running,
# so the no-writers guarantee is NOT established — taking the rollback dump now
# could miss acknowledged writes, and the migration below could run underneath a
# live old app. Restart whatever we stopped and abort BEFORE the backup (the
# database is still untouched; this is before the rollback trap).
if ! compose stop api worker >/dev/null 2>&1; then
  report_restore
  fail "Could not stop api/worker to quiesce writers. The database was not touched (refusing to dump or migrate under active writers)."
fi
APP_DOWN=1

if [ "$EXTERNAL_DB" = "1" ]; then
  BACKUP_FILE=""
  say "  no pre-upgrade dump: the database is external, so your own backup is the way back"
else
  say "  pre-upgrade database backup -> $BACKUP_FILE"
  # -Fc custom-format dump (the format restore.sh expects via pg_restore). Stream
  # to the host file via `exec -T` so the dump lands outside the container.
  # The empty file is created 0600 first because a default ACL on the directory
  # overrides the umask; the redirect then keeps that mode.
  if ! (umask 077; : > "$BACKUP_FILE" && chmod 600 "$BACKUP_FILE" \
      && compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      -Fc --no-owner --no-acl > "$BACKUP_FILE"); then
    rm -f "$BACKUP_FILE"
    report_restore
    fail "Pre-upgrade backup failed (pg_dump). Aborting before the database was changed."
  fi
  if [ ! -s "$BACKUP_FILE" ]; then
    rm -f "$BACKUP_FILE"
    report_restore
    fail "Pre-upgrade backup is empty. Aborting before the database was changed."
  fi
  # Read the archive back end-to-end before trusting it as the rollback artifact
  # (the same check backup.sh runs). A dump truncated by a disk that
  # filled mid-write is non-empty and still passes `--list`, because the -Fc table
  # of contents sits at the front — the damage is only visible once every data
  # block is read. Do it here, while the pre-upgrade cluster is still intact and
  # a re-dump is free; the next steps migrate the schema, after which this file is
  # the only way back.
  if ! compose exec -T db pg_restore -f /dev/null < "$BACKUP_FILE" >/dev/null 2>&1; then
    rm -f "$BACKUP_FILE"
    report_restore
    fail "Pre-upgrade backup did not read back cleanly (truncated or corrupt). Aborting before the database was changed."
  fi
  say "  backup OK ($(du -h "$BACKUP_FILE" 2>/dev/null | cut -f1) ) — restore with: scripts/restore.sh \"$BACKUP_FILE\""
fi
say ""

# From here on, a failure has (potentially) changed the schema, so every failure
# path must print the rollback recipe. While the app is still
# deliberately stopped, it must also put the previous release back — a failed
# upgrade never leaves the instance down. Doing it in the trap covers every way
# out, including a `set -e` abort nobody wrote a message for.
print_rollback() {
  say ""
  say "=============================== ROLLBACK ==============================="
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
  # Removed, not stopped: restore.sh restarts api and worker, which starts the
  # new release's containers it finds and, through depends_on, its migrate
  # one-shot; either would migrate the restored data forward again. A backup
  # run during the restore would dump the upgraded database as the newest one.
  say "2. Remove the new release's migrate, api, worker and backup containers:"
  say "     $_rollback_compose rm -sf migrate api worker backup"
  if [ "$EXTERNAL_DB" = "1" ]; then
    say "3. Stop any other writer to the external database, then restore it from"
    say "   the backup you took before this upgrade."
  else
    say "3. Restore the pre-upgrade database dump:"
    say "     scripts/restore.sh \"$BACKUP_FILE\""
    say "   It restores into a new database and keeps the upgraded one as"
    say "   <db>_before_restore_<timestamp>, so it needs free disk for a second copy."
    say "   Drop the kept database with the command it prints once you are back up."
  fi
  say "4. Bring the previous version back up:"
  say "     $_rollback_compose up -d"
  say ""
  if [ "$EXTERNAL_DB" = "1" ]; then
    say "Note: 'alembic downgrade' is NOT a supported rollback — restore your backup."
  else
    say "Note: 'alembic downgrade' is NOT a supported rollback — restore the dump."
  fi
  say "======================================================================="
}
rollback_trap() {
  rc=$?
  # `trap` holds one handler per signal, so this trap replaces common.sh's
  # EXIT trap, which cleans up its env-snapshot directory (see the top of
  # common.sh); this cleanup takes over that job too. It runs after $rc is
  # captured, so it never clobbers the exit status being inspected below.
  _env_snapshot_cleanup 2>/dev/null || true
  if [ "$rc" -ne 0 ]; then
    if [ "$EXTERNAL_DB" = "1" ]; then
      warn "Upgrade FAILED (exit $rc). No dump was taken of the external database."
    else
      warn "Upgrade FAILED (exit $rc). Your data is safe in $BACKUP_FILE."
    fi
    if [ "$APP_DOWN" = "1" ]; then
      warn "Bringing the previous version back up so the app is not left stopped."
      report_restore
    fi
    print_rollback
  fi
}
trap rollback_trap EXIT

# The release's db/postgresql.conf needs the container recreated, not
# restarted or reloaded: `git checkout` writes a new inode and a single-file
# bind mount keeps resolving the one the container started with. A rebuilt db
# image (built earlier, pre-outage) needs the same recreate to pick it up. Do
# it before the migrate step, while the app is already stopped and the dump is
# already taken, and wait for the healthcheck.
if [ "$DB_CONF_CHANGED" = "1" ] || [ "$DB_IMAGE_NEEDS_REBUILD" = "1" ] || [ "$DB_IMAGE_STALE_CONTAINER" = "1" ]; then
  say "Recreating the db container"
  compose up -d --force-recreate --no-deps --wait db \
    || fail "Could not recreate the db container after syncing db/Dockerfile and/or ${DB_CONF}."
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
# The prod compose migrate service is a one-shot. `up -d migrate` waits on db
# health and runs alembic upgrade heads; it is fail-closed, so we trust its
# exit code and use --exit-code-from to surface the result. api + worker are
# stopped for the whole step, so a data migration sees the final state of the
# old data: no application write can land behind a one-shot backfill that has
# already passed the row.
if ! compose up -d --no-deps migrate; then
  fail "Migration step failed to start. $TARGET_VERSION was NOT started and the version pin in .env still reads ${PREVIOUS_VERSION}."
fi
# Confirm the one-shot exited 0 before proceeding to the app.
migrate_cid="$(compose ps -aq migrate 2>/dev/null | head -n 1)"
if [ -n "$migrate_cid" ]; then
  # Block until the one-shot actually exits, then read its code. `docker wait`
  # prints the exit code when the container stops — there is NO arbitrary timeout,
  # so a large/long-running migration is never falsely declared failed while it is
  # still applying (which would otherwise tell the operator to restore over a live
  # migration).
  m_exit="$(docker wait "$migrate_cid" 2>/dev/null | head -n 1)"
  [ -n "$m_exit" ] || m_exit="?"
  if [ "$m_exit" != "0" ]; then
    warn "migrate one-shot exit=$m_exit. Last 30 log lines:"
    compose logs --tail 30 migrate 2>&1 | sed 's/^/  /' >&2
    fail "Migrations did NOT complete. The database may already hold part of ${TARGET_VERSION}'s migrations, and $TARGET_VERSION was NOT started. The version pin in .env still reads ${PREVIOUS_VERSION}."
  fi
else
  # `compose up -d --no-deps migrate` just reported success starting this
  # exact container, and `ps -aq` (unlike a bare `ps -q`) includes exited
  # ones, so an empty migrate_cid here means something went wrong between
  # that success and this lookup (a Docker-level race or daemon hiccup), not
  # a normal "not created yet" state as with the db-image-staleness probes
  # elsewhere in this file. Falling through to "migrations applied." would
  # tell the operator, and the code below that commits the upgrade forward
  # (unarming the rollback trap), that the schema is safe to build on with
  # no evidence it ran.
  fail "Could not find the migrate one-shot container after starting it — migrations may not have run. $TARGET_VERSION was NOT started and the version pin in .env still reads ${PREVIOUS_VERSION}."
fi
say "  migrations applied."
# Committed forward. The schema is the new release's, so the trap must not put
# the previous release's containers back on top of it, and the rollback recipe
# (restore the dump, then re-pin) becomes the only correct answer.
#
# This must be the first thing after the migration succeeds, ahead of anything
# that can fail. Pinning .env below is fallible (an unwritable file, a full
# disk), and under `set -e` that abort reaches the EXIT trap. With the flag
# still armed, the trap would start ${PREVIOUS_VERSION} against a fully
# migrated schema, the state this flag exists to prevent. The app is then left
# stopped, which the printed rollback recipe covers; old code on a new schema
# is the worse outcome.
APP_DOWN=0
say ""

# --- Step 8: pin the new version, bring the app up, health gate --------------
# The .env pin moves here, once the migrations have committed, not before
# them. If it moved first, a failed upgrade would leave .env naming a version
# whose migrations had not run, and re-running this script would read that pin
# as the installed version, decide there was nothing to upgrade, and exit 0
# with the app still stopped.
say "Step 4/5: pinning GEOLENS_VERSION=$TARGET_VERSION in .env"
export GEOLENS_VERSION="$TARGET_VERSION"
update_env_value GEOLENS_VERSION "$TARGET_VERSION"
say ""

say "Step 5/5: starting GeoLens $TARGET_VERSION — the outage ends here"
compose up -d || fail "compose up failed for $TARGET_VERSION."
if ! wait_for_healthy; then
  fail "GeoLens $TARGET_VERSION did not come up cleanly. See the failing service output above."
fi

# Success — defuse the failure trap and print the rollback recipe for reference.
# Clearing the trap also removes common.sh's snapshot-cleanup trap (already
# replaced by rollback_trap above), so clean up explicitly so the directory
# does not leak for the rest of this successful run.
_env_snapshot_cleanup 2>/dev/null || true
trap - EXIT
say ""
say "GeoLens upgraded to $TARGET_VERSION and is healthy."
say ""
[ "$EXTERNAL_DB" = "1" ] || say "Pre-upgrade backup kept at: $BACKUP_FILE"
print_rollback
