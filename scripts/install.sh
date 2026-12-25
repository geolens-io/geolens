#!/bin/sh
set -eu

REPO_URL="${GEOLENS_REPO_URL:-https://github.com/geolens-io/geolens.git}"
INSTALL_DIR="${GEOLENS_INSTALL_DIR:-geolens}"

# Compose file selection. docker-compose.yml builds every service from source;
# docker-compose.prod.yml pulls the prebuilt, version-pinned release images
# (api/worker/frontend) and only builds the small db layer. We switch to the
# prod file below when installing a release tag whose checkout ships it, and
# allow source fallback only on a fresh install. `compose` wraps every call
# so the selected file is used consistently (up, pull, ps, logs).
COMPOSE_FILE="docker-compose.yml"
RELEASE_VERSION=""

# --upgrade: on a re-run against an existing install, perform the upgrade
# (delegate to scripts/upgrade.sh) instead of just restarting the current
# version. Without it, a re-run that detects a newer release only PRINTS a
# notice and restarts the installed version (no surprise upgrades over
# `curl | sh`). main() parses it, so curl has delivered the whole script before
# an early exit could close its pipe.
DO_UPGRADE=false

usage() {
  cat <<'EOF'
Usage: install.sh [--upgrade]

Installs and starts GeoLens in ./geolens, or in the current directory if that is
a GeoLens checkout. On an existing install it restarts the installed version.

  --upgrade   upgrade an existing install to the newest release
  -h, --help  show this text

With a pipe, put options after "sh -s --":
  curl -fsSL https://getgeolens.com/install.sh | sh -s -- --upgrade

Environment: GEOLENS_INSTALL_DIR, GEOLENS_REF, GEOLENS_REPO_URL,
GEOLENS_ADMIN_USERNAME, GEOLENS_ADMIN_PASSWORD
EOF
}

parse_options() {
  for _arg in "$@"; do
    case "$_arg" in
      --upgrade) DO_UPGRADE=true ;;
      -h|--help) usage; exit 0 ;;
      *)
        printf 'Error: Unknown option: %s\n' "$_arg" >&2
        usage >&2
        exit 2 ;;
    esac
  done
}

compose() {
  case "$COMPOSE_FILE" in
    *:*) COMPOSE_FILE="$COMPOSE_FILE" docker compose --project-directory "$PROJECT_ROOT" "$@" ;;
    *) docker compose --project-directory "$PROJECT_ROOT" -f "$COMPOSE_FILE" "$@" ;;
  esac
}

# GitHub publishes the latest release only after verification. Ask for its
# redirect without following it, so no JSON parser or API token is needed.
# A mirror defines its own releases through top-level stable tags.
resolve_latest_remote_tag() {
  _repo=$(printf '%s' "${1%/}" | tr '[:upper:]' '[:lower:]')
  case "${_repo%.git}" in
    https://github.com/geolens-io/geolens|git@github.com:geolens-io/geolens|ssh://git@github.com/geolens-io/geolens)
      _releases=https://github.com/geolens-io/geolens/releases
      _location=$(curl -q -fsSI --max-time 15 -o /dev/null -w '%{redirect_url}' "$_releases/latest") || return 1
      case "$_location" in
        "$_releases"/tag/v*) _tag="${_location#"$_releases"/tag/}" ;;
        *) return 1 ;;
      esac
      case "$_tag" in *[!v0-9.]*) return 1 ;; esac
      printf '%s\n' "$_tag" | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$'
      ;;
    *)
      _tags=$(git ls-remote --tags --refs "$1" 2>/dev/null) || return 1
      printf '%s\n' "$_tags" | awk '{print $2}' \
        | grep -E '^refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$' \
        | sed 's#^refs/tags/##' \
        | sort -t. -k1.2,1n -k2,2n -k3,3n \
        | tail -n 1
      ;;
  esac
}

# Dash runs an EXIT trap only for signals that have a handler of their own.
# Restore terminal echo only if this script's hidden prompt turned it off: a
# background run shares the terminal with other programs. Ignoring TTOU keeps
# stty from stopping such a run.
echo_off=false
trap_signals() {
  trap '[ "$echo_off" = false ] || (trap "" TTOU; stty echo </dev/tty) 2>/dev/null || :; exit 130' HUP INT PIPE TERM
}
trap_signals

say() {
  printf '%s\n' "$*"
}

warn() {
  printf 'Warning: %s\n' "$*" >&2
}

fail() {
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

need_command() {
  command -v "$1" >/dev/null 2>&1 || fail "$1 is required but was not found"
}

# Populate only a new, private staging directory. A failed fetch must never
# leave a partial checkout that a retry treats as an installed project.
fresh_checkout() (
  if [ "$ref_is_tag" = true ]; then
    # clone --branch prefers a same-named branch over the release tag.
    git init -q "$1" &&
      git -C "$1" remote add origin "$REPO_URL" &&
      git -C "$1" fetch -q --depth 1 origin "refs/tags/$ref:refs/tags/$ref" &&
      git -C "$1" update-ref --no-deref HEAD "refs/tags/$ref^{commit}" || exit 1
  elif [ -n "$ref" ]; then
    git clone --no-checkout --depth 1 --branch "$ref" "$REPO_URL" "$1" || exit 1
  else
    git clone --no-checkout --depth 1 "$REPO_URL" "$1" || exit 1
  fi
  cd "$1" || exit 1
  git read-tree HEAD || exit 1

  # Containers run as different UIDs. Let Git create just the tracked
  # runtime mounts with normal read/execute bits, including the source
  # fallback if an image pull fails. Keep the caller's mask elsewhere.
  set -- db/postgresql.conf scripts/init-db.sh scripts/lib/configure-runtime-db-role.sh \
    scripts/minio-setup.sh scripts/backup-entrypoint.sh backend/app backend/alembic frontend
  git ls-files -z -- "$@" ':(exclude)**/.env*' > .git/mounts || exit 1
  (umask 022 && git checkout-index -u -z --stdin < .git/mounts) || exit 1
  rm .git/mounts || exit 1
  git checkout-index -u -a || exit 1

  for path in db scripts scripts/lib backend "$@" scripts/lib/common.sh .env .env.example backups; do
    [ ! -L "$path" ] || fail "Refusing a symlink at $path."
  done
)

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

release_install_lock() {
  # A second signal must not end the script between these steps.
  trap '' HUP INT PIPE TERM
  trap - EXIT
  # An interrupted up can leave a migration running after Compose exits.
  if [ "$install_starting" = true ]; then
    { warn "A migration may still be running." && lock_steps; } || :
  else
    rmdir "$install_lock" || fail "Could not release $install_lock. See RUNBOOK.md section 10 from this installer's release."
  fi
  # exec passes ignored signals on, and upgrade.sh could not trap them again.
  trap_signals
}

# Share the upgrade lock from before the first .env write through startup.
# Check the rollback record under the lock, even if no migration is active.
claim_install_lock() {
  recovery="$PROJECT_ROOT/backups/pre-upgrade"
  install_lock="$recovery/in-progress"
  hint="Follow RUNBOOK.md section 10 and use the staged helper in UPGRADING.md for recovery, both from this installer's release."
  [ ! -L "$recovery" ] || fail "Refusing a symlink at $recovery. $hint"
  # Hold a signal back until the trap that releases the lock is in place. The
  # child ignores it, so mkdir can't take the lock and still report a failure.
  signaled=false
  trap 'signaled=true' HUP INT PIPE TERM
  if ! (trap '' HUP INT PIPE TERM; umask 077 && mkdir -p "$recovery" && mkdir "$install_lock"); then
    [ "$signaled" = false ] || exit 130
    if [ -e "$install_lock" ] || [ -L "$install_lock" ]; then
      lock_steps || :
      fail "Another install or upgrade may be running. Nothing was changed."
    fi
    fail "Could not create $install_lock."
  fi
  install_starting=false
  trap release_install_lock EXIT
  trap_signals
  [ "$signaled" = false ] || exit 130
  if [ -e "$recovery/rollback.txt" ] || [ -L "$recovery/rollback.txt" ]; then
    fail "An upgrade is still open in $recovery/rollback.txt. $hint"
  fi
}

# Detect a usable controlling terminal once. `[ -r /dev/tty ]` is not enough —
# the device file can be readable per perms while open(2) fails with ENXIO when
# there is no controlling terminal (e.g., `curl ... | sh` in some contexts).
HAS_TTY=false
if (printf '' >/dev/tty) 2>/dev/null; then
  HAS_TTY=true
fi

generate_jwt_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
    return
  fi
  if [ -r /dev/urandom ]; then
    LC_ALL=C tr -dc 'a-f0-9' </dev/urandom 2>/dev/null | dd bs=1 count=64 2>/dev/null
    printf '\n'
    return
  fi
  fail "cannot generate JWT_SECRET_KEY: install openssl, or run on a host with /dev/urandom."
}

# SECRET_ENCRYPTION_KEY is a Fernet key: url-safe base64 of 32 random bytes.
# generate_jwt_secret's hex output is not one, so this needs its own generator.
# Unlike the secrets above it is optional (the app falls back to a JWT-derived
# key), so a host with neither openssl nor base64 prints nothing and the caller
# skips it rather than failing the install.
generate_fernet_key() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 32 | tr -d '\n' | tr '+/' '-_'
    printf '\n'
    return
  fi
  if [ -r /dev/urandom ] && command -v base64 >/dev/null 2>&1; then
    head -c 32 /dev/urandom | base64 | tr -d '\n' | tr '+/' '-_'
    printf '\n'
    return
  fi
}

# Generate a strong password from the same entropy source as the JWT secret.
# The "Aa" prefix + "_1" suffix guarantee 4 character classes (upper, lower,
# digit, symbol) so the value satisfies a multi-class complexity policy, and
# uses only .env / connection-string-safe characters (no = $ " ' @ : / space).
generate_password() {
  printf 'Aa%s_1\n' "$(generate_jwt_secret)"
}

# get_env_value with the matching quotes stripped, as Compose reads .env.
get_env_value_decoded() {
  get_env_value "$1" | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

# Compose prefers the installer's own environment over .env, so exported cache
# settings would make anything written to .env moot.
cache_env_exported() {
  if [ "${REDIS_URL+x}${VALKEY_PASSWORD+x}${COMPOSE_PROFILES+x}" = "" ]; then
    return 1
  fi
  warn "REDIS_URL, VALKEY_PASSWORD or COMPOSE_PROFILES is set in this shell and takes precedence over .env; leaving the cache settings alone. Set those three lines in .env yourself."
}

# True when the URL's host is the bundled service (case-insensitive, any port,
# with or without credentials or a path).
is_bundled_cache_url() {
  cache_host="${1#*://}"
  cache_host="${cache_host%%/*}"
  cache_host="${cache_host##*@}"
  cache_host="${cache_host%%:*}"
  [ "$(printf '%s' "$cache_host" | tr 'A-Z' 'a-z')" = "valkey" ]
}

# Token-protected service imports hand the token to the worker through a shared
# cache, so a stock install runs the bundled Valkey (docker-compose.prod.yml,
# profile `cache`). An operator-supplied REDIS_URL is left alone, and the
# bundled service starts only when that URL points at it.
enable_bundled_cache() {
  if cache_env_exported; then
    return 0
  fi
  if [ -z "$(get_env_value_decoded REDIS_URL)" ]; then
    cache_pw="$(get_env_value_decoded VALKEY_PASSWORD)"
    if [ -z "$cache_pw" ]; then
      cache_pw="$(generate_jwt_secret)"
      update_env_value VALKEY_PASSWORD "$cache_pw"
    fi
    update_env_value REDIS_URL "redis://:${cache_pw}@valkey:6379/0"
  fi
  if ! is_bundled_cache_url "$(get_env_value_decoded REDIS_URL)"; then
    return 0
  fi
  profiles="$(get_env_value_decoded COMPOSE_PROFILES)"
  case ",${profiles}," in
    *,cache,*) ;;
    *) update_env_value COMPOSE_PROFILES "${profiles:+${profiles},}cache" ;;
  esac
}

# docker-compose.yml's valkey is passwordless and runs only under `cloud-dev`,
# so a REDIS_URL written for the prebuilt install's bundled cache points nowhere
# once the install falls back to the source build.
drop_bundled_cache_url() {
  if cache_env_exported; then
    return 0
  fi
  redis_url="$(get_env_value_decoded REDIS_URL)"
  is_bundled_cache_url "$redis_url" || return 0
  case "$redis_url" in
    *@*) ;;
    *)
      case ",$(get_env_value_decoded COMPOSE_PROFILES)," in
        *,cloud-dev,*) return 0 ;;
      esac
      ;;
  esac
  update_env_value REDIS_URL ""
  warn "The source build does not run the bundled cache; cleared REDIS_URL. Imports from token-protected services need a cache, so set REDIS_URL to your own Valkey/Redis."
}

# Prints KEY plus an `x` as Compose resolves it, via the checkout's .env reader in
# a child shell. rc 3: no line sets KEY; rc 4: the checkout predates that
# reader; any other failure: a line Compose would refuse.
compose_env_value() {
  [ -f scripts/lib/common.sh ] || return 4
  sh -c '. scripts/lib/common.sh || exit 4
command -v effective_env_value_into >/dev/null 2>&1 || exit 4
effective_env_value_into cev_value "$1" .env
case $? in
  0) printf "%sx" "$cev_value" ;;
  1) exit 3 ;;
  *) exit 2 ;;
esac' sh "$1"
}

# A rerun follows the saved installation, even when the shell exports a
# different version or compose file. Older checkouts lack the Compose reader.
saved_install_value() {
  unset GEOLENS_VERSION COMPOSE_FILE
  if _saved=$(compose_env_value "$1"); then
    printf '%s' "${_saved%x}"
  else
    case $? in
      3) return 0 ;;
      4) get_env_value_decoded "$1" ;;
      *) fail "Could not read $1 from .env." ;;
    esac
  fi
}

# POSTGRES_PASSWORD is written only into a .env this run created from the
# template; an existing .env may belong to a live database, so it is never
# rewritten. A value exported in this shell wins over .env, as in Compose.
ensure_postgres_password() {
  if [ -n "${POSTGRES_PASSWORD+x}" ]; then
    [ -n "$POSTGRES_PASSWORD" ] \
      || fail "POSTGRES_PASSWORD is set but empty in this shell, and Compose would use that over .env. Unset it or give it a value."
    return 0
  fi
  if [ "$ENV_CREATED" = "true" ]; then
    existing_pg_pw="$(get_env_value_decoded POSTGRES_PASSWORD)"
    if [ -z "$existing_pg_pw" ] || [ "$existing_pg_pw" = "geolens" ]; then
      warn_if_database_volume_exists
      update_env_value POSTGRES_PASSWORD "$(generate_password)"
      say "Generated POSTGRES_PASSWORD."
    fi
    return 0
  fi
  if existing_pg_pw="$(compose_env_value POSTGRES_PASSWORD)"; then
    existing_pg_pw="${existing_pg_pw%x}"
  else
    case $? in
      3) existing_pg_pw="" ;;
      4)
        if [ -z "$(get_env_value_decoded POSTGRES_PASSWORD)" ]; then
          warn "POSTGRES_PASSWORD looks empty in .env. Set it to the existing database's password, or to a new value such as \`openssl rand -hex 24\` for a first install."
        fi
        return 0
        ;;
      *) fail "Could not read the POSTGRES_PASSWORD line in .env. Fix that line and run the installer again." ;;
    esac
  fi
  if [ -z "$existing_pg_pw" ]; then
    fail "POSTGRES_PASSWORD is empty in .env. Set it to the existing database's password, or to a new value such as \`openssl rand -hex 24\` for a first install, and run the installer again."
  elif [ "$existing_pg_pw" = "geolens" ]; then
    warn "POSTGRES_PASSWORD is still the public default 'geolens'. A later release refuses to start with it; UPGRADING.md shows how to change it on a running install."
  fi
}

# A streamed installer may have checked out an older release. Only configure
# the complete split on a stock, fresh bundled database with a compatible stack.
ensure_bundled_runtime_role() {
  [ "$ENV_CREATED" = true ] && [ "${GEOLENS_DEV_INSTALL:-0}" != 1 ] || return 0
  [ -f scripts/lib/configure-runtime-db-role.sh ] && \
    grep -q 'GEOLENS_RUNTIME_DB_ROLE' docker-compose.prod.yml || return 0

  for setting in POSTGRES_USER POSTGRES_DB POSTGRES_PASSWORD GEOLENS_TENANCY_MODE \
      DATABASE_URL_OVERRIDE MIGRATION_DATABASE_URL_OVERRIDE TILE_DATABASE_URL_OVERRIDE \
      GEOLENS_RUNTIME_DB_ROLE GEOLENS_RUNTIME_DB_PASSWORD GEOLENS_RUNTIME_DB_ROLE_ADOPT_EXISTING \
      GEOLENS_MIGRATION_DB_ROLE GEOLENS_MIGRATION_DB_LOCAL GEOLENS_API_RUN_MIGRATIONS; do
    # Even an empty exported value takes precedence over the generated .env.
    if printenv "$setting" >/dev/null; then
      warn "Keeping custom database settings ($setting in the shell). See RUNBOOK.md section 2 for the runtime login."
      return 0
    fi
    case "$setting" in
      POSTGRES_USER|POSTGRES_DB|POSTGRES_PASSWORD) ;;
      *) [ -z "$(get_env_value_decoded "$setting")" ] || return 0 ;;
    esac
  done

  # A deleted .env doesn't mean init-db.sh will run again.
  # Compose quotes numeric names in YAML. Trust only one valid project
  # name from a successful render, even if a failed render prints a name.
  if ! project="$(
    config="$(compose config 2>/dev/null)" || exit 1
    printf '%s\n' "$config" | LC_ALL=C awk '
      /^name:/ {
        if (seen++ || NF != 2) exit 1
        name = $2
        if (name ~ /^".*"$/ || name ~ /^\047.*\047$/) name = substr(name, 2, length(name) - 2)
        if (name !~ /^[a-z0-9][a-z0-9_-]*$/) exit 1
        print name
      }
    '
  )" || [ -z "$project" ] || ! volumes="$(docker volume ls -q)" || \
      ! printf '%s\n' "$volumes" | awk -v db="${project}_pgdata" '$0 == db { exit 1 }'; then
    warn "Could not confirm an empty database volume. Keeping the existing login. See RUNBOOK.md section 2 for adoption."
    return 0
  fi

  db_user="$(get_env_value_decoded POSTGRES_USER)"
  db_name="$(get_env_value_decoded POSTGRES_DB)"
  bootstrap_pw="$(get_env_value_decoded POSTGRES_PASSWORD)"
  [ "$db_user" = geolens ] && [ "$db_name" = geolens ] || return 0
  case "$bootstrap_pw" in ''|*[!a-zA-Z0-9._~-]*) return 0 ;; esac
  runtime_pw="$(generate_jwt_secret)"
  [ "${#runtime_pw}" -ge 32 ] && [ "$runtime_pw" != "$bootstrap_pw" ] \
    || fail "Could not generate a distinct runtime database password."

  # A retry treats .env as an existing install. Publish the two logins
  # together so it can never inherit a role without its credentials.
  (
    umask 077
    stage="$(mktemp -d ./.env.tmp.XXXXXX)" || exit 1
    trap 'rm -rf "$stage"' EXIT
    trap 'exit 1' HUP INT TERM
    cp .env "$stage/.env" || exit 1
    (
      cd "$stage" || exit 1
      update_env_value GEOLENS_RUNTIME_DB_ROLE geolens_app || exit 1
      update_env_value GEOLENS_RUNTIME_DB_PASSWORD "$runtime_pw" || exit 1
      update_env_value DATABASE_URL_OVERRIDE "postgresql://geolens_app:$runtime_pw@db:5432/$db_name" || exit 1
      update_env_value GEOLENS_MIGRATION_DB_ROLE "$db_user" || exit 1
      update_env_value MIGRATION_DATABASE_URL_OVERRIDE "postgresql://$db_user:$bootstrap_pw@db:5432/$db_name" || exit 1
      update_env_value GEOLENS_API_RUN_MIGRATIONS false || exit 1
    ) || exit 1
    mv "$stage/.env" .env
  ) || fail "Could not save the database settings."
  say "Configured a dedicated database login for the API and worker."
}

# TILE_SIGNING_SECRET and SESSION_SECRET_KEY are written only into a .env this
# run created: changing either on a live install breaks signed tile URLs and
# sign-ins in progress.
ensure_dedicated_signing_keys() {
  [ "$ENV_CREATED" = "true" ] || return 0
  for dsk_name in TILE_SIGNING_SECRET SESSION_SECRET_KEY; do
    if [ -z "$(get_env_value "$dsk_name")" ]; then
      update_env_value "$dsk_name" "$(generate_jwt_secret)"
      say "Generated $dsk_name."
    fi
  done
}

# A new .env beside an old database volume (a deleted .env, a rerun) gets a
# password that database doesn't know. Warn only: Docker may not answer, and
# the volume may belong to another install on this host.
warn_if_database_volume_exists() {
  pg_volumes="$(docker volume ls -q --filter label=com.docker.compose.volume=pgdata 2>/dev/null || true)"
  [ -z "$pg_volumes" ] \
    || warn "Docker already has a database volume ($(printf '%s' "$pg_volumes" | tr '\n' ' ')). If it belongs to this install, set POSTGRES_PASSWORD in .env to its password before starting."
}

check_port() {
  port="$1"
  if command -v lsof >/dev/null 2>&1 && lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    warn "port $port is already in use. Set the matching *_PORT value in .env before starting GeoLens."
  fi
}

# Read a value from .env. Handles values containing `=` correctly (returns the
# full remainder after the first `=`). Returns empty if the key is missing or
# the value is empty.
get_env_value() {
  key="$1"
  awk -v k="$key" '
    {
      pat = "^" k "="
      if ($0 ~ pat) {
        print substr($0, length(k) + 2)
        exit
      }
    }
  ' .env
}

# Replace `KEY=...` in .env (or append if missing). Pass the value via ENVIRON
# rather than `awk -v` so backslashes in passwords are preserved verbatim —
# `awk -v val=foo\bar` would interpret `\b` as a backspace.
update_env_value() {
  key="$1"
  value="$2"

  # mktemp creates the file exclusively, so a pre-planted link is never
  # followed. It starts private and writable; the mode of the existing .env
  # (read from ls -lL, as stat flags differ between GNU and BSD) is applied last
  # so a read-only .env stays updatable.
  tmp="$(umask 077; mktemp .env.tmp.XXXXXX)" || return 1
  chmod 600 "$tmp" || { rm -f "$tmp"; return 1; }

  __VAL="$value" awk -v key="$key" '
    BEGIN { val = ENVIRON["__VAL"]; updated = 0 }
    $0 ~ "^" key "=" {
      print key "=" val
      updated = 1
      next
    }
    { print }
    END {
      if (!updated) {
        print key "=" val
      }
    }
  ' .env > "$tmp" || { rm -f "$tmp"; return 1; }
  _mode="$(ls -lL .env | awk '{
    m = substr($1, 2, 9); o = 0
    for (i = 1; i <= 9; i++) if (index("rwxst", substr(m, i, 1))) o += 2 ^ (9 - i)
    printf "%03o", o
  }')" || _mode=600
  case "$_mode" in
    [0-7][0-7][0-7]) ;;
    *) _mode=600 ;;
  esac
  chmod "$_mode" "$tmp" || { rm -f "$tmp"; return 1; }
  mv "$tmp" .env || { rm -f "$tmp"; return 1; }
}

# Ask for a value: env-var override > tty prompt > default.
# Args: label default secret(true|false) envvar
prompt_value() {
  label="$1"
  default="$2"
  secret="${3:-false}"
  envvar="${4:-}"

  if [ -n "$envvar" ]; then
    eval "envval=\${$envvar:-}"
    if [ -n "$envval" ]; then
      printf '%s\n' "$envval"
      return
    fi
  fi

  if [ "$HAS_TTY" = "true" ]; then
    if [ "$secret" = "true" ]; then
      printf '%s [%s]: ' "$label" "$default" >/dev/tty
      stty -echo </dev/tty 2>/dev/null || true
      IFS= read -r value </dev/tty || value=""
      stty echo </dev/tty 2>/dev/null || true
      printf '\n' >/dev/tty
    else
      printf '%s [%s]: ' "$label" "$default" >/dev/tty
      IFS= read -r value </dev/tty || value=""
    fi
    if [ -n "$value" ]; then
      printf '%s\n' "$value"
      return
    fi
  fi

  printf '%s\n' "$default"
}

# SHA-256 hex digest of $1; "true" when the host has no hashing tool.
password_digest() {
  _digest=""
  if command -v openssl >/dev/null 2>&1; then
    _digest="$(printf '%s' "$1" | openssl dgst -sha256 | awk '{print $NF}')"
  elif command -v sha256sum >/dev/null 2>&1; then
    _digest="$(printf '%s' "$1" | sha256sum | awk '{print $1}')"
  elif command -v shasum >/dev/null 2>&1; then
    _digest="$(printf '%s' "$1" | shasum -a 256 | awk '{print $1}')"
  fi
  printf '%s\n' "${_digest:-true}"
}

# The marker for a generated admin password. A release whose settings read the
# marker as a boolean would fail to start on a digest, so it gets `true`.
admin_password_marker() {
  if grep -q 'geolens_admin_password_generated: str' backend/app/core/config.py 2>/dev/null; then
    password_digest "$1"
  else
    printf 'true\n'
  fi
}

# Admin credentials: set only if either is empty. Honors GEOLENS_ADMIN_USERNAME /
# GEOLENS_ADMIN_PASSWORD env vars for non-interactive installs. Sets admin_user and
# generated_admin_pw for the closing banner.
ensure_admin_credentials() {
  existing_admin_user="$(get_env_value GEOLENS_ADMIN_USERNAME)"
  existing_admin_pass="$(get_env_value GEOLENS_ADMIN_PASSWORD)"
  generated_admin_pw=false
  if [ -z "$existing_admin_user" ] || [ -z "$existing_admin_pass" ]; then
    admin_user="$(prompt_value 'Admin username' 'admin' false GEOLENS_ADMIN_USERNAME)"
    # Password: honor an explicitly-provided GEOLENS_ADMIN_PASSWORD;
    # interactively let the operator type one (blank = generate). Otherwise
    # GENERATE a strong password — never silently default to 'admin', which a
    # headless `curl | sh` install would otherwise do for an internet-facing app.
    admin_password="${GEOLENS_ADMIN_PASSWORD:-}"
    if [ -z "$admin_password" ] && [ "$HAS_TTY" = "true" ]; then
      echo_off=true
      admin_password="$(prompt_value 'Admin password (blank = generate a strong one)' '' true)"
      echo_off=false
    fi
    if [ -z "$admin_password" ]; then
      admin_password="$(generate_password)"
      generated_admin_pw=true
    fi
    # The marker goes first: a run stopped between the two writes, then rerun,
    # keeps the credentials and never reaches this branch again.
    if [ "$generated_admin_pw" = "true" ] && [ "${GEOLENS_DEV_INSTALL:-}" != 1 ]; then
      # The admin created from it must choose a new password at first sign-in.
      # `make dev-init` skips this: smoke and e2e sign-ins use the .env password.
      # Record which password was generated: seeding ignores a marker whose
      # digest no longer matches the password in .env.
      update_env_value GEOLENS_ADMIN_PASSWORD_GENERATED "$(admin_password_marker "$admin_password")"
    elif [ -n "$(get_env_value GEOLENS_ADMIN_PASSWORD_GENERATED)" ]; then
      # A value left from an earlier generated password no longer describes this one.
      update_env_value GEOLENS_ADMIN_PASSWORD_GENERATED false
    fi
    update_env_value GEOLENS_ADMIN_USERNAME "$admin_user"
    update_env_value GEOLENS_ADMIN_PASSWORD "$admin_password"
    if [ "$generated_admin_pw" = "true" ]; then
      # Do not echo the secret to stdout/logs; it is stored in .env.
      say "Generated a strong admin password — retrieve it with: grep '^GEOLENS_ADMIN_PASSWORD=' .env"
      if [ "${GEOLENS_DEV_INSTALL:-}" != 1 ]; then
        say "If startup creates a new admin account, its first sign-in will ask for a new password."
      fi
    fi
  else
    say ".env already has admin credentials; leaving unchanged."
  fi
}

# Repeat the generated-password hint in the final banner: the one-time note
# printed mid-install scrolls away, and a piped `curl | sh` first-timer
# otherwise dead-ends at the login screen.
say_generated_admin_login() {
  if [ "${generated_admin_pw:-false}" = "true" ]; then
    say ""
    say "Log in as '${admin_user:-admin}' — the generated admin password is stored in .env:"
    if [ -n "${PROJECT_HINT:-}" ]; then
      say "  grep '^GEOLENS_ADMIN_PASSWORD=' $PROJECT_HINT/.env"
    else
      say "  grep '^GEOLENS_ADMIN_PASSWORD=' .env"
    fi
    if [ "${GEOLENS_DEV_INSTALL:-}" != 1 ]; then
      say "If startup created a new admin account, its first sign-in asks you to choose a new password."
    fi
  fi
}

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

# config --services accounts for active profiles. Include stopped containers
# but ignore one-off `compose run` jobs that share the service label.
pending_services() {
  # Older Compose v2 releases reject custom ps templates.
  _ids=$(compose ps -aq) || {
    warn "Could not enumerate Compose containers."
    return 1
  }
  _rows=""
  if [ -n "$_ids" ]; then
    _rows=$(
      set -f
      # shellcheck disable=SC2086 # Pass each container ID as a separate argument.
      docker inspect --type container --format \
        '{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Status}}|{{with .State.Health}}{{.Status}}{{end}}|{{.State.ExitCode}}|{{index .Config.Labels "com.docker.compose.oneoff"}}' -- $_ids
    ) || {
      warn "Could not inspect Compose containers."
      return 1
    }
  fi
  printf '%s\n' "$_rows" | SERVICES="$1" awk -F'|' '
    BEGIN {
      n = split(ENVIRON["SERVICES"], names, "\n")
      for (j = 1; j <= n; j++) required[names[j]] = 1
      required["migrate"] = required["api"] = required["worker"] = required["frontend"] = 1
    }
    !($1 in required) || tolower($5) == "true" { next }
    {
      seen[$1] = 1
      if ($1 == "migrate" || $1 == "minio-setup") {
        if ($2 != "exited" || $4 != "0") print $1 "|" $2 "|exit code " $4
      } else if ($2 != "running" || $3 != "healthy") print
    }
    END { for (svc in required) if (!(svc in seen)) print svc "|missing" }
  '
}

# Wait up to 300s for the stack to become healthy. The migrate one-shot must
# exit 0. Only running services with health checks still starting can
# time out without failing (return 2). On hosts emulating amd64 (ARM
# machines) the database image runs under QEMU and first boot can outlast any
# reasonable budget while still converging, so a timeout gets "still starting"
# guidance instead of a dead-stack alarm.
wait_for_healthy() {
  attempts=60
  sleep_s=5
  expected=$(compose config --services) && [ -n "$expected" ] || {
    warn "Could not determine which Compose services should be running."
    return 1
  }
  i=0
  while [ "$i" -lt "$attempts" ]; do
    i=$((i + 1))
    remaining=$(pending_services "$expected") || return 1
    if [ -z "$remaining" ]; then
      printf '\n'
      return 0
    fi
    if printf '%s\n' "$remaining" | grep -q '^migrate|exited|'; then
      warn "Migration failed. Last 30 log lines:"
      compose logs --tail 30 migrate 2>&1 | sed 's/^/  /' >&2
      return 1
    fi

    if [ "$i" -eq 1 ]; then
      printf 'Waiting for services to become healthy'
    else
      printf '.'
    fi
    sleep "$sleep_s"
  done

  printf '\n' >&2

  remaining=$(pending_services "$expected") || return 1
  [ -n "$remaining" ] || return 0
  stuck=$(printf '%s\n' "$remaining" | grep -v '|running|starting|' || true)
  if [ -n "$stuck" ]; then
    warn "Services missing or failed after $((attempts * sleep_s))s:"
    printf '%s\n' "$stuck" | sed 's/^/  /' >&2
    for svc in $(printf '%s\n' "$stuck" | cut -d'|' -f1); do
      warn "last 30 log lines for $svc:"
      compose logs --tail 30 "$svc" 2>&1 | sed 's/^/  /' >&2
    done
    return 1
  fi

  warn "services are not all healthy yet after $((attempts * sleep_s))s. This is usually still a"
  warn "normal startup: on Apple Silicon and other ARM hosts the database image runs emulated"
  warn "and can take several more minutes on first boot. Current status:"
  compose ps 2>&1 | sed 's/^/  /' >&2
  warn "Watch progress with docker compose --project-directory . ps or docker compose --project-directory . logs <service>"
  return 2
}

offer_upgrade() {
  notice="A newer GeoLens release (v$1) is available (installed: v$2)."
  # Earlier helpers can restart writers before rollback is complete, and an
  # upgrade that fails needs all three files to get back.
  compatible=true
  for helper in scripts/upgrade.sh scripts/restore.sh scripts/lib/common.sh; do
    { [ -f "$helper" ] &&
      grep -Fxq '# GeoLens installer handoff: rollback record and restore --keep-stopped' "$helper"; } || compatible=false
  done
  if [ "$compatible" = false ] || [ ! -x scripts/upgrade.sh ] || [ ! -x scripts/restore.sh ]; then
    steps="No compatible set of upgrade helpers found. Follow 'Stage the upgrade helpers' in UPGRADING.md from the release that supplied this installer."
    [ "$DO_UPGRADE" = false ] || fail "Cannot upgrade to v$1. $steps"
    say "$notice"
    say "$steps"
    return
  fi

  if [ "$DO_UPGRADE" = true ]; then
    say "Upgrading GeoLens from v$2 to v$1."
  elif [ "$HAS_TTY" = true ]; then
    printf '%s\n' "$notice" >/dev/tty
    printf 'Upgrade now? [y/N]: ' >/dev/tty
    IFS= read -r _ans </dev/tty || _ans=""
    case "$_ans" in
      y|Y|yes|YES) ;;
      *) say "Skipping upgrade; restarting the installed version (v$2)."; return ;;
    esac
  else
    say "$notice"
    say "Run './scripts/upgrade.sh' (or re-run the installer with --upgrade) to upgrade."
    return
  fi
  release_install_lock
  exec sh scripts/upgrade.sh "$1"
}

# The entire imperative install sequence lives in main() and is
# invoked by a single `main "$@"` on the LAST line. `sh` parses the whole
# function body before executing it, so a truncated `curl ... | sh` download
# (a connection drop mid-stream) yields a syntax error at EOF instead of
# running a partial prefix that could write a half-configured .env or leave a
# partially-fetched checkout. All function and constant definitions above are
# parse-only (no side effects), so they are safe to stream.
main() {
  parse_options "$@"

  # A trailing slash dereferences a symlink and moves the staging path
  # inside the destination instead of beside it.
  while [ "$INSTALL_DIR" != / ] && [ "${INSTALL_DIR%/}" != "$INSTALL_DIR" ]; do
    INSTALL_DIR="${INSTALL_DIR%/}"
  done
  say "GeoLens installer"
  say "Repository: $REPO_URL"
  say "Install directory: $INSTALL_DIR"

  need_command git
  need_command docker

  # Verify the Compose v2 plugin via the `version` SUBCOMMAND, not a `--version`/
  # `--help` flag. `docker --version` and `docker --help` are answered by the
  # docker root command and exit 0 even when no `compose` plugin is installed, so
  # flag-based checks false-pass — then the install dies cryptically at the first
  # real `docker compose` call ("unknown flag" / "unknown shorthand flag" with
  # docker's root usage). `docker compose version` only exits 0 when the plugin is
  # actually present.
  docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 is required. Install Docker Desktop or the docker compose plugin."

  # Warn when Docker has less memory than the stack's compose
  # limits assume (worker 4g + api 2g + db 2g + titiler 1g). A low-RAM Docker
  # Desktop otherwise OOM-kills services with no explanation. Warn-only: a
  # light catalog can run smaller. Threshold is 7 GiB so a host that gives
  # Docker "8 GB" minus VM overhead does not false-alarm.
  docker_mem="$(docker info --format '{{.MemTotal}}' 2>/dev/null || printf '0')"
  case "$docker_mem" in
    ''|*[!0-9]*) docker_mem=0 ;;
  esac
  if [ "$docker_mem" -gt 0 ] && [ "$docker_mem" -lt 7516192768 ]; then
    warn "Docker reports about $((docker_mem / 1073741824)) GB of memory. GeoLens runs best with 8 GB or more;"
    warn "with less, services may be OOM-killed under load. On Docker Desktop, raise the limit under"
    warn "Settings > Resources > Memory."
  fi

  # If the user already cd'd into a checkout, use it. Otherwise honor INSTALL_DIR.
  PROJECT_HINT=""
  EXISTING_INSTALL=false
  IN_PLACE=true
  if [ -f docker-compose.yml ] && [ -f .env.example ]; then
    say "Using current directory: $(pwd)"
  elif [ -L "$INSTALL_DIR" ]; then
    fail "Refusing a symlink at $INSTALL_DIR."
  elif [ -d "$INSTALL_DIR/.git" ]; then
    say "Using existing checkout: $INSTALL_DIR"
    cd "$INSTALL_DIR"
    PROJECT_HINT="$INSTALL_DIR"
  elif [ -e "$INSTALL_DIR" ]; then
    fail "$INSTALL_DIR exists but is not a Git checkout. Move it or set GEOLENS_INSTALL_DIR."
  else
    IN_PLACE=false
    ref="${GEOLENS_REF:-}"
    ref_is_tag=false
    if [ -z "$ref" ]; then
      ref="$(resolve_latest_remote_tag "$REPO_URL")" \
        || fail "Could not resolve a published stable release from $REPO_URL. Check curl and network access or set GEOLENS_REF to an explicit tag or branch."
      if [ -n "$ref" ]; then
        ref_is_tag=true
      fi
    else
      # Explicit GEOLENS_REF: classify it against the remote's tag list. Capture the
      # query result separately from the membership test so a remote-query FAILURE
      # fails closed — never silently downgrade a ref that might be a release tag to
      # the shadowable `clone --branch` path below. Match the full refs/tags/ ref.
      remote_tags="$(git ls-remote --tags --refs "$REPO_URL" 2>/dev/null)" \
        || fail "Could not query $REPO_URL to classify GEOLENS_REF=$ref"
      if printf '%s\n' "$remote_tags" | awk '{print $2}' | grep -qxF "refs/tags/$ref"; then
        ref_is_tag=true
      fi
    fi
    if [ "$ref_is_tag" = true ]; then
      say "Installing release $ref"
      RELEASE_VERSION="${ref#v}"
    elif [ -n "$ref" ]; then
      say "Installing ref $ref"
    else
      warn "Mirror has no stable tags. Cloning its default branch for a source build."
    fi
    mkdir -p "$(dirname "$INSTALL_DIR")" || fail "Cannot create parent directory for $INSTALL_DIR."
    tmp="$(mktemp -d "${INSTALL_DIR}.tmp.XXXXXXXX")" || fail "Cannot stage $INSTALL_DIR."
    if ! fresh_checkout "$tmp"; then
      rm -rf "$tmp"
      fail "Could not check out ${ref:-the default branch} from $REPO_URL"
    fi
    [ ! -e "$INSTALL_DIR" ] && [ ! -L "$INSTALL_DIR" ] || fail "$INSTALL_DIR appeared during checkout."
    mv "$tmp" "$INSTALL_DIR"
    cd "$INSTALL_DIR"
    PROJECT_HINT="$INSTALL_DIR"
  fi

  PROJECT_ROOT="$(pwd)"
  claim_install_lock
  [ -f .env ] && EXISTING_INSTALL=true

  ENV_CREATED=false
  if [ ! -f .env ]; then
    (umask 077 && cp .env.example .env) || fail "Could not create .env."
    # A default ACL on the directory overrides the umask; narrow it explicitly.
    chmod 600 .env || fail "Could not set .env to mode 600."
    ENV_CREATED=true
  fi

  # JWT_SECRET_KEY: generate iff missing or empty. Existing real values are kept.
  existing_jwt="$(get_env_value JWT_SECRET_KEY)"
  if [ -z "$existing_jwt" ]; then
    jwt="$(generate_jwt_secret)"
    update_env_value JWT_SECRET_KEY "$jwt"
    say "Generated JWT_SECRET_KEY."
  fi

  # SECRET_ENCRYPTION_KEY: fresh installs only. Adding it to an existing .env
  # would work (old ciphertexts still read under the JWT-derived key), but it
  # hands the operator a new value they must now back up, and an upgrade is not
  # where they are reading about that. RUNBOOK.md section 11 is that path.
  existing_secret_key="$(get_env_value SECRET_ENCRYPTION_KEY)"
  if [ "$ENV_CREATED" = "true" ] && [ -z "$existing_secret_key" ]; then
    fernet="$(generate_fernet_key || true)"
    if [ -n "$fernet" ]; then
      update_env_value SECRET_ENCRYPTION_KEY "$fernet"
      say "Generated SECRET_ENCRYPTION_KEY."
    else
      warn "Could not generate SECRET_ENCRYPTION_KEY (no openssl or base64). Stored SSO secrets will be encrypted under a JWT_SECRET_KEY-derived key; see RUNBOOK.md section 11."
    fi
  fi

  ensure_dedicated_signing_keys

  ensure_postgres_password

  ensure_admin_credentials

  # Docker Compose interpolates required MinIO variables even when the cloud-dev
  # profile is inactive, so populate generated values unless the operator already
  # supplied them for local S3 testing.
  existing_minio_user="$(get_env_value MINIO_ROOT_USER)"
  existing_minio_pass="$(get_env_value MINIO_ROOT_PASSWORD)"
  if [ -z "$existing_minio_user" ]; then
    update_env_value MINIO_ROOT_USER "$(generate_jwt_secret)"
  fi
  if [ -z "$existing_minio_pass" ]; then
    update_env_value MINIO_ROOT_PASSWORD "$(generate_jwt_secret)"
  fi

  # Read the configured ports from .env so the in-use check matches what compose
  # will actually bind, even if the user changed DB_PORT/API_PORT/FRONTEND_PORT.
  db_port="$(get_env_value DB_PORT)"
  api_port="$(get_env_value API_PORT)"
  fe_port="$(get_env_value FRONTEND_PORT)"
  # When a key is missing from .env, compose falls back to its own no-.env
  # baseline of 5432/8000, a deliberate, separately pinned decision, so
  # defaulting only this shell variable would make the installer probe (and
  # print) a port compose never binds. Persist the documented value instead,
  # so the port we check, the port compose binds, and the port we print are
  # the same. A verbatim install is unaffected: .env.example already ships
  # all three keys.
  if [ -z "$db_port" ]; then
    db_port=5434
    update_env_value DB_PORT "$db_port"
  fi
  if [ -z "$api_port" ]; then
    api_port=8001
    update_env_value API_PORT "$api_port"
  fi
  if [ -z "$fe_port" ]; then
    fe_port=8080
    update_env_value FRONTEND_PORT "$fe_port"
  fi

  check_port "$db_port"
  check_port "$api_port"
  check_port "$fe_port"

  # Upgrades sync selected files without moving HEAD. A checkout tag
  # therefore describes only a new, in-place install on a detached HEAD.
  if [ "$EXISTING_INSTALL" = true ]; then
    installed_version="$(saved_install_value GEOLENS_VERSION)"
    saved_files="$(saved_install_value COMPOSE_FILE)"
    if [ -n "$saved_files" ]; then
      COMPOSE_FILE="$saved_files"
    elif [ -n "$installed_version" ] && [ -f docker-compose.prod.yml ]; then
      COMPOSE_FILE=docker-compose.prod.yml
    fi
    case ":$COMPOSE_FILE:" in
      *:docker-compose.prod.yml:*|*/docker-compose.prod.yml:*)
        [ -f docker-compose.prod.yml ] || fail "The installed docker-compose.prod.yml is missing. Restore it before restarting."
        RELEASE_VERSION="${installed_version#v}"
        [ -n "$RELEASE_VERSION" ] && [ "$RELEASE_VERSION" != latest ] \
          || fail "Set GEOLENS_VERSION in .env to the installed version before restarting or upgrading."
        ;;
    esac
  elif [ "$IN_PLACE" = true ] && ! git symbolic-ref -q HEAD >/dev/null 2>&1; then
    detected_tag="$(git describe --exact-match --tags HEAD 2>/dev/null || true)"
    case "$detected_tag" in
      v[0-9]*.[0-9]*.[0-9]*) RELEASE_VERSION="${detected_tag#v}" ;;
    esac
  fi

  if [ "$EXISTING_INSTALL" = true ] && [ -n "$RELEASE_VERSION" ]; then
    installed_version="$RELEASE_VERSION"
    latest_tag="$(resolve_latest_remote_tag "$REPO_URL")" || latest_tag=""
    if [ -z "$latest_tag" ]; then
      [ "$DO_UPGRADE" = false ] || fail "Could not resolve a stable release. Check access to the release source and retry."
      warn "Could not check for new releases. Keeping GeoLens $installed_version."
    fi
    latest_version="${latest_tag#v}"
    if [ -n "$latest_version" ]; then
      newer="$(__A="$latest_version" __B="$installed_version" awk '
        BEGIN {
          n = split(ENVIRON["__A"], a, "."); m = split(ENVIRON["__B"], b, ".")
          max = (n > m) ? n : m
          for (i = 1; i <= max; i++) {
            ai = (i <= n) ? a[i] + 0 : 0; bi = (i <= m) ? b[i] + 0 : 0
            if (ai > bi) { print "yes"; exit }
            if (ai < bi) { print "no"; exit }
          }
          print "no"
        }')"
      if [ "$newer" = "yes" ]; then
        offer_upgrade "$latest_version" "$installed_version"
      fi
    fi
  fi

  if [ -n "$RELEASE_VERSION" ] && [ -f docker-compose.prod.yml ]; then
    if [ "$EXISTING_INSTALL" = false ]; then
      COMPOSE_FILE="docker-compose.prod.yml"
    fi
    export GEOLENS_VERSION="$RELEASE_VERSION"
    say "Pulling prebuilt images for GeoLens ${RELEASE_VERSION} (skips the source build)..."
    if compose pull --ignore-buildable; then
      if [ "$EXISTING_INSTALL" = false ]; then
        update_env_value GEOLENS_VERSION "$RELEASE_VERSION"
        update_env_value COMPOSE_FILE "$COMPOSE_FILE"
        ensure_bundled_runtime_role
      fi
      enable_bundled_cache
    elif [ "$EXISTING_INSTALL" = true ]; then
      fail "Could not pull GeoLens $RELEASE_VERSION. Keeping the installed version and Compose files. Retry when the images are available."
    else
      warn "Could not pull prebuilt images for $RELEASE_VERSION. Building the checked-out release from source."
      COMPOSE_FILE="docker-compose.yml"
      unset GEOLENS_VERSION
      update_env_value COMPOSE_FILE "$COMPOSE_FILE"
      drop_bundled_cache_url
    fi
  fi

  say "Starting GeoLens..."
  install_starting=true
  compose up -d
  install_starting=false

  # `set -eu` is active: capture the status without letting a non-zero return
  # abort the script. 1 = migrate failed or a service is stuck in a terminal
  # failed state (fatal); 2 = still converging (not fatal — see wait_for_healthy).
  health_rc=0
  wait_for_healthy || health_rc=$?
  if [ "$health_rc" -eq 1 ]; then
    fail "GeoLens did not come up cleanly. See the failing service output above."
  fi

  say ""
  if [ "$health_rc" -eq 0 ]; then
    writers_ready || fail "GeoLens did not come up cleanly. Check the API and worker logs."
    say "GeoLens is ready."
  else
    say "GeoLens is still starting. Give it a few more minutes, then open the UI."
  fi
  say "UI:  http://localhost:${fe_port}"
  say "API: http://localhost:${api_port}"
  say ""
  say "Check service health with:"
  if [ -n "$PROJECT_HINT" ]; then
    say "  cd $PROJECT_HINT && docker compose --project-directory . ps"
  else
    say "  docker compose --project-directory . ps"
  fi

  say_generated_admin_login

  # Backups are DEFAULT-ON. A plain `docker compose up`
  # runs the backup container (no --profile flag needed). Surface the active
  # mode: S3 offload when BACKUP_S3_ENABLED=true, otherwise local retention.
  _backup_s3="${BACKUP_S3_ENABLED:-false}"
  if [ -f .env ]; then
    _env_s3="$(grep -E '^BACKUP_S3_ENABLED=' .env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' || true)"
    [ -n "$_env_s3" ] && _backup_s3="$_env_s3"
  fi
  say ""
  _backup_running=false
  if compose ps --services 2>/dev/null | grep -qx 'backup'; then
    _backup_running=true
  fi
  if [ "$_backup_running" = "true" ] && [ "$_backup_s3" = "true" ]; then
    say "Automated backups: ENABLED (backup service running, S3 offload active)."
  elif [ "$_backup_running" = "true" ]; then
    say "Automated backups: ENABLED (backup service running, local retention)."
    say "  To also offload backups to S3/MinIO, set BACKUP_S3_ENABLED=true in .env."
  else
    warn "Automated backups: NOT RUNNING. Start the backup service with:"
    warn "  docker compose --project-directory . up -d backup"
  fi
}

main "$@"
