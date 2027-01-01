#!/bin/sh
# Regression test for scripts/upgrade.sh, the prebuilt-image upgrade
# flow. Pure shell with stubbed docker/pg_dump/git on PATH that RECORD CALL
# ORDER to a log; no real stack, no DB, no network.
#
# Asserts:
#   - the image pull runs BEFORE api/worker are stopped, so the
#     outage window does not include the download
#   - api/worker stay stopped across the whole migrate step, so a
#     data migration cannot race the previous release's writes
#   - backup (pg_dump) runs after the stop and before migrate
#   - migrate runs BEFORE the app `up -d` and BEFORE the health gate
#   - the .env version pin moves only AFTER migrations succeed
#   - failed or unconfirmed migrations leave both writers stopped and the
#     pin alone, and retries preserve the original rollback dump
#   - a source-build install (COMPOSE_FILE=docker-compose.yml) exits 0 with the
#     source-build instructions and makes NO compose/pg_dump calls
#   - wait_for_healthy edge cases: a still-starting service passes
#     ONLY while its container AGE (now - StartedAt — not the wait budget,
#     which lies about a service that restarted mid-wait)
#     is inside its healthcheck's full tolerance — start_period + timeout +
#     retries x (interval + timeout), per Docker's verdict semantics: grace
#     is judged by probe START time, so one in-flight probe's timeout rides
#     past the boundary — one that outlived it
#     fails the wait; the LIVE Health.Status read in the same inspect wins
#     over the snapshot AND the tolerance math in both directions;
#     an (unhealthy) service at budget end fails the wait; unreadable
#     config, StartedAt, or live status fails open
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"      # scripts/
UPGRADE_SH="$REPO_ROOT/upgrade.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok %d - %s\n' "$((PASS + FAIL))" "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'not ok %d - %s\n' "$((PASS + FAIL))" "$1"; }

# upgrade.sh cd's to its own PROJECT_ROOT (the real repo) and reads ./.env there.
# To run hermetically we copy the two scripts + lib into a throwaway tree and
# drop a fake .env so the real repo's .env (if any) is never touched.
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT INT TERM

FAKE="$WORK/repo"
mkdir -p "$FAKE/scripts/lib"
cp "$UPGRADE_SH" "$FAKE/scripts/upgrade.sh"
cp "$REPO_ROOT/lib/common.sh" "$FAKE/scripts/lib/common.sh"
# restore.sh is only *referenced* in printed text; a placeholder keeps paths real.
printf '#!/bin/sh\nexit 0\n' > "$FAKE/scripts/restore.sh"
chmod +x "$FAKE/scripts/upgrade.sh" "$FAKE/scripts/restore.sh"

# Shared stub bin. docker/pg_dump/git append their invocation to $CALLLOG.
SHIM="$WORK/bin"
mkdir -p "$SHIM"

make_stubs() {
  # The migrate mode controls launch and wait failures as well as the exit code.
  _migrate_mode="$1"
  CALLLOG="$WORK/calls.log"
  : > "$CALLLOG"
  : > "$CALLLOG.files"
  : > "$CALLLOG.restore"
  : > "$CALLLOG.tags"
  : > "$CALLLOG.readiness"
  GITLOG="$WORK/git.log"
  : > "$GITLOG"
  : > "$GITLOG.args"

  # --- docker stub ---------------------------------------------------------
  # Handles: `docker compose version`, `docker compose -f <f> <cmd...>`,
  # and `docker inspect --format <fmt> <cid>`. Logs a normalized event for the
  # compose subcommands we care about, and answers `ps -aq migrate` / `inspect`
  # so the migrate-exit check works. Single-quoted heredoc (no shell expansion
  # in the stub body); $CALLLOG / $_migrate_mode are passed in via the stub's
  # environment as DOCKER_LOG / DOCKER_MIGRATE_MODE.
  cat > "$SHIM/docker" <<'DOCKER'
#!/bin/sh
LOG="${DOCKER_LOG:?}"
MIGRATE_MODE="${DOCKER_MIGRATE_MODE:-ok}"
STOP_MODE="${DOCKER_STOP_MODE:-ok}"
DB_RECREATE_MODE="${DOCKER_DB_RECREATE_MODE:-ok}"
# Hold the call named by READER_AT until nobody reads the output any more.
await_reader_exit() {
  [ "${READER_AT:-}" = "$1" ] || return 0
  _tries=0
  while [ ! -e "$READER_GONE" ] && [ "$_tries" -lt 100 ]; do
    _tries=$((_tries + 1))
    # test-wait: the reader closes the pipe in another process
    /bin/sleep 0.1
  done
}
if [ "$1" = "compose" ]; then
  shift
  # strip "-f <file>"
  # compose() now also
  # emits `--project-directory VALUE` (see scripts/lib/common.sh) -- skip
  # any number of "-f VALUE" / "--project-directory VALUE" pairs, in
  # whichever order compose() sends them, before checking the subcommand.
  while [ "$1" = "-f" ] || [ "$1" = "--project-directory" ]; do
    [ "$1" = "-f" ] && printf '%s\n' "$2" >> "$LOG.files"
    shift 2
  done
  # Like Compose, `build db` and `up db` act on an inactive service when named.
  # `exec` still answers, as a container left from before the cutover would.
  if [ "${DOCKER_DB_SERVICE:-}" = absent ]; then
    case "$*" in build*\ db|up*\ db) echo "unexpected_db" >> "$LOG"; exit 1 ;; esac
  fi
  case "$1" in
    version) exit 0 ;;
    stop)    echo "stop_app" >> "$LOG"; await_reader_exit stop
      [ "$MIGRATE_MODE" != interrupted-stop ] || kill -TERM "$(cat "$SCRIPT_PID")"
      [ "$STOP_MODE" = "fail" ] && exit 1; exit 0 ;;
    pull)
      echo "pull" >> "$LOG"
      [ "$MIGRATE_MODE" != failed-pull ] || exit 1
      if [ "$MIGRATE_MODE" = interrupted-pull ]; then
        kill "-${DOCKER_SIGNAL:-TERM}" "$(cat "$SCRIPT_PID")"
      fi
      exit 0 ;;
    build)   echo "db_build" >> "$LOG"; exit 0 ;;
    exec)
      case "$*" in
        *"cat /usr/local/bin/configure-runtime-db-role")
          printf '%s\n' "$DOCKER_DB_RUNNING_ROLE"
          exit 0 ;;
        *catalog.alembic_version*)
          echo "revision" >> "$LOG"
          [ "$MIGRATE_MODE" != "no-revision" ] || exit 1
          echo "${DOCKER_REVISION:-0111_map_removed_layer_ids}"
          exit 0 ;;
      esac
      # Other in-container calls share `compose exec -T db`:
      #   psql       -> the PG-major probe (Step 2.5); answer server_version_num.
      #   pg_dump    -> the backup path; emit non-empty dump bytes to stdout.
      #   pg_restore -> the end-to-end read-back of that dump.
      #   cat        -> the LIVE postgresql.conf the container is serving
      #                 DOCKER_DB_RUNNING_CONF models a container
      #                 still holding the pre-upgrade inode. Empty output
      #                 models an external/managed DB with no `db` service.
      for a in "$@"; do
        if [ "$a" = "cat" ]; then
          [ -n "${DOCKER_DB_RUNNING_CONF:-}" ] \
            && printf '%s\n' "$DOCKER_DB_RUNNING_CONF"
          exit 0
        fi
        if [ "$a" = "psql" ]; then
          echo "probe_pg" >> "$LOG"
          # "none" models a probe that answers nothing (external/managed
          # Postgres: there is no `db` service to exec into).
          [ "${DOCKER_PG_NUM:-170005}" = "none" ] || echo "${DOCKER_PG_NUM:-170005}"
          exit 0
        fi
        if [ "$a" = "pg_restore" ]; then
          echo "verify_backup" >> "$LOG"
          cat > /dev/null
          [ "${DOCKER_VERIFY_MODE:-ok}" = "fail" ] && exit 1
          exit 0
        fi
      done
      echo "backup" >> "$LOG"
      [ "$MIGRATE_MODE" != interrupted-dump ] || kill -TERM "$(cat "$SCRIPT_PID")"
      printf 'PGDMP-%s\n' "${DOCKER_REVISION:-0111_map_removed_layer_ids}"
      exit 0 ;;
    up)
      # detect the migrate one-shot vs the db-only config recreate vs the
      # previous-release restore vs the app up
      for a in "$@"; do
        if [ "$a" = "migrate" ]; then
          echo "migrate_up" >> "$LOG"
          [ "$MIGRATE_MODE" != "launch-error" ] || exit 1
          exit 0
        fi
      done
      # `up -d --force-recreate --no-deps --wait db` applies a synced
      # db/postgresql.conf. It is NOT an app up — logging it as one would make
      # the ordering assertions read a config bounce as bringing the app back.
      #
      # `up -d --no-deps api worker` is the failure-path restore of
      # the PREVIOUS release. Matching on --no-deps is deliberate: the prod
      # compose gives api a `depends_on: migrate:
      # service_completed_successfully` edge, so a restore that dropped
      # --no-deps would re-run the one-shot that just failed. Such a call falls
      # through to app_up here, and the "no app_up on the failure path"
      # assertions below catch it.
      case "$*" in
        *--no-deps*\ db|*--no-deps*\ db\ *)
          echo "db_recreate" >> "$LOG"
          [ "$DB_RECREATE_MODE" = "fail" ] && exit 1
          exit 0 ;;
        *--no-deps*api\ worker*)            echo "restore_app" >> "$LOG"; echo "restore_app:${GEOLENS_VERSION:-}" >> "$LOG.restore"; exit 0 ;;
      esac
      echo "app_up" >> "$LOG"
      [ "$MIGRATE_MODE" != stack-error ] || exit 1
      exit 0 ;;
    ps)
      # The status fixture overrides individual rows of the healthy stack.
      for a in "$@"; do
        if [ "$a" = "migrate" ]; then
          # DOCKER_MIGRATE_CID_MISSING models `compose ps -aq migrate`
          # finding nothing right after `compose up -d --no-deps migrate`
          # just reported success starting it — a Docker-level race the
          # upgrade script must now fail loudly on instead of silently
          # treating as "migrations applied."
          [ "${DOCKER_MIGRATE_CID_MISSING:-0}" = "1" ] && exit 0
          echo "abc123"
          [ "$MIGRATE_MODE" != "ambiguous" ] || echo "abc456"
          [ "$MIGRATE_MODE" != "ps-error" ] || exit 1
          exit 0
        fi
      done
      case "$*" in
        *"-aq api"*|*"-aq worker"*)
          [ "${DOCKER_LEFT_STATE:-}" != unlisted ] || exit 1
          # The running api container, whose image label carries the release.
          [ -n "${DOCKER_API_LABEL:-}${DOCKER_API_RUNNING:-}" ] || exit 0
          # A one-off `compose run` container is listed first and must be skipped.
          case "$*" in *worker*) echo "cid-oneoffworker"; echo "cid-runworker" ;; *) echo "cid-oneoffapi"; echo "cid-runapi" ;; esac
          exit 0 ;;
        "ps -aq")
          printf '%s\n' cid-migrate cid-db cid-api cid-worker cid-frontend cid-backup
          exit 0 ;;
        *" -q "*)
          for a in "$@"; do svc="$a"; done
          # DOCKER_DB_PS_FAIL models `compose
          # ps -q db` itself failing (the db container vanished between the
          # earlier `compose ps` and this one) — only for svc=db, only when
          # explicitly requested, so the 93 other cid-<svc> lookups in this
          # file are unaffected.
          if [ "$svc" = "db" ] && [ "${DOCKER_DB_PS_FAIL:-0}" = "1" ]; then
            exit 1
          fi
          echo "cid-$svc"
          exit 0 ;;
      esac
      exit 0 ;;
    logs) exit 0 ;;
    config)
      # `compose config --images db` -> the
      # DB_IMAGE_TAG probe in the staleness check. Empty by default (the
      # existing no-op every other test in this file relies on); only
      # DOCKER_DB_IMAGE_TAG opts a test into driving it.
      case "$*" in
        *--services*)
          case "${DOCKER_DB_SERVICE:-}" in
            absent) printf '%s\n' api worker frontend migrate ;;
            unreadable) exit 1 ;;
            *) printf '%s\n' db api worker frontend backup migrate ;;
          esac ;;
        *--images*db*)
          [ -n "${DOCKER_DB_IMAGE_TAG:-}" ] && printf '%s\n' "${DOCKER_DB_IMAGE_TAG}"
          ;;
        *)
          printf 'name: %s\n' "${DOCKER_PROJECT:-example}"
          [ -n "${DOCKER_CONFIG_OUT:-}" ] && printf '%b' "${DOCKER_CONFIG_OUT}"
          ;;
      esac
      exit 0 ;;
    *) exit 0 ;;
  esac
fi
if [ "$1" = exec ]; then
  case "$*" in
    *cid-api*"/health/ready"*8000*) echo api >> "$LOG.readiness"; [ "${DOCKER_UNREADY:-}" != api ] ;;
    *cid-worker*"/health/ready"*8001*) echo worker >> "$LOG.readiness"; [ "${DOCKER_UNREADY:-}" != worker ] ;;
    *) exit 1 ;;
  esac || { echo "HTTP 503"; exit 1; }
  exit 0
fi
if [ "$1" = "wait" ]; then
  # docker wait <cid> -> block-then-print the migrate one-shot's exit code (0|3).
  #
  # This call is the last thing before upgrade.sh pins .env,
  # so it is where the test makes that pin fail for real. Dropping write
  # permission on the install directory means `update_env_value`'s
  # `mv .env.tmp.$$ .env` cannot rename, which is the fallible step that used to
  # reach the EXIT trap with the auto-restore still armed.
  [ -n "${DOCKER_SEAL_DIR:-}" ] && chmod a-w "$DOCKER_SEAL_DIR" 2>/dev/null
  await_reader_exit wait
  case "$MIGRATE_MODE" in
    disconnected) exit 1 ;;
    empty) exit 0 ;;
    partial) echo 0; exit 1 ;;
    invalid) echo unknown; exit 0 ;;
    interrupted)
      # The wait itself succeeds, so only the signal can stop the upgrade.
      kill "-${DOCKER_SIGNAL:-TERM}" "$(cat "$SCRIPT_PID")"
      echo 0
      exit 0 ;;
  esac
  [ "$MIGRATE_MODE" = "fail" ] && echo 3 || echo 0
  exit 0
fi
if [ "$1" = "inspect" ]; then
  # --format '{{.State.Status}}' -> exited ; '{{.State.ExitCode}}' -> 0|3.
  # The healthcheck format (StartedAt + StartPeriod/Interval/
  # Timeout/Retries + live Health.Status fields) -> "<started_at>
  # <start_period> <interval> <timeout> <retries> <live_status>" for the
  # cid-<svc> container, from DOCKER_STARTED_<svc> + DOCKER_HC_<svc> (the HC
  # tuple carries the live status as its last field). Empty/unset HC models an
  # unreadable healthcheck (fail-open branch): the real docker's template
  # errors on a nil Healthcheck and prints nothing to stdout. A non-timestamp
  # DOCKER_STARTED_<svc> models an unparseable StartedAt (also fail-open).
  case "$*" in
    *com.docker.compose.service*)
      echo 'migrate|exited||0|False'
      for svc in db api worker frontend backup; do
        row=$(printf '%s\n' "${DOCKER_PS_STATUS:-}" | grep "^$svc|" || true)
        echo "${row:-$svc|running|healthy|0|False}"
      done
      exit 0 ;;
    *state=*State.Status*)
      for a in "$@"; do cid="$a"; done
      [ "${DOCKER_LEFT_STATE:-exited}" != unreadable ] || exit 1
      case "$cid" in "${DOCKER_LEFT_WRITER:-none}") echo "state=${DOCKER_LEFT_STATE:-exited}" ;; *) echo state=exited ;; esac
      exit 0 ;;
    *oneoff*State.Status*)
      # A successful start command can still leave either writer unhealthy.
      for a in "$@"; do cid="$a"; done
      case "$cid" in
        cid-api) echo "False ${DOCKER_API_STATE:-running healthy}" ;;
        cid-worker) echo "False ${DOCKER_WORKER_STATE:-running healthy}" ;;
        *) echo "False exited" ;;
      esac
      exit 0 ;;
    *oneoff*)
      for a in "$@"; do cid="$a"; done
      case "$cid" in cid-oneoff*) echo True ;; *) echo False ;; esac; exit 0 ;;
    *Labels*)
      for a in "$@"; do cid="$a"; done
      case "$cid" in
        cid-oneoff*) echo 9.9.9 ;;
        cid-runworker) printf '%s\n' "${DOCKER_WORKER_LABEL:-${DOCKER_API_LABEL:-}}" ;;
        *) printf '%s\n' "${DOCKER_API_LABEL:-}" ;;
      esac; exit 0 ;;
    *Config.Image*)
      for a in "$@"; do cid="$a"; done
      echo "${DOCKER_CONFIG_IMAGE:-registry.example:5000/geolens/geolens-api:latest}"; exit 0 ;;
    *StartPeriod*)
      for a in "$@"; do cid="$a"; done
      svc="${cid#cid-}"
      eval "hc=\${DOCKER_HC_${svc}:-}"
      eval "st=\${DOCKER_STARTED_${svc}:-}"
      [ -n "$hc" ] && echo "${st:-unset-started} $hc"
      exit 0 ;;
    *State.ExitCode*) [ "$MIGRATE_MODE" = "fail" ] && echo 3 || echo 0 ; exit 0 ;;
    *.Image*)
      # `docker inspect --format '{{.Image}}'
      # <cid>` -> the RUNNING container's image id in the db-staleness
      # check. Only answers for cid-db, and only when
      # DOCKER_DB_RUNNING_IMAGE_ID is set — every other cid is unaffected
      # (empty output, matching the pre-existing default).
      for a in "$@"; do cid="$a"; done
      case "$cid" in
        cid-db) [ -n "${DOCKER_DB_RUNNING_IMAGE_ID:-}" ] && printf '%s\n' "${DOCKER_DB_RUNNING_IMAGE_ID}" ;;
        cid-run*) echo "sha256:img-api" ;;
      esac
      exit 0 ;;
  esac
  exit 0
fi
if [ "$1" = "tag" ]; then echo "tag $2 $3" >> "$LOG.tags"; exit 0; fi
if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then
  # `docker image inspect --format '{{.Id}}'
  # <tag>` -> the LOCAL built-image lookup in the db-staleness check.
  # DOCKER_DB_BUILT_IMAGE_MISSING=1 models the tag being pruned locally
  # (nonzero exit, matching the real CLI's "No such image" failure);
  # otherwise answers DOCKER_DB_BUILT_IMAGE_ID (empty by default, the
  # existing no-op for every other test).
  # DOCKER_TAGGED_IMAGE_ID models <repo>:<version> already pointing at an image.
  case "$*" in *geolens-api:*) [ -n "${DOCKER_TAGGED_IMAGE_ID:-}" ] && { printf '%s\n' "$DOCKER_TAGGED_IMAGE_ID"; exit 0; } ;; esac
  if [ "${DOCKER_DB_BUILT_IMAGE_MISSING:-0}" = "1" ]; then
    exit 1
  fi
  [ -n "${DOCKER_DB_BUILT_IMAGE_ID:-}" ] && printf '%s\n' "${DOCKER_DB_BUILT_IMAGE_ID}"
  exit 0
fi
exit 0
DOCKER
  chmod +x "$SHIM/docker"

  # --- pg_dump stub (need_command pg_dump must succeed) --------------------
  printf '#!/bin/sh\nexit 0\n' > "$SHIM/pg_dump"
  chmod +x "$SHIM/pg_dump"

  # Health and readiness polls would otherwise take 90 seconds per failure.
  printf '#!/bin/sh\nexit 0\n' > "$SHIM/sleep"
  chmod +x "$SHIM/sleep"

  # --- git stub: ls-remote returns a newer tag for auto-resolve. fetch/checkout
  # (the release-file sync) record to $GIT_LOG so the sync can be asserted
  # WITHOUT polluting the docker call-order log. rev-parse --git-dir succeeds so
  # upgrade.sh treats the fake tree as a git checkout. Everything else is a no-op.
  #
  # `show <tag>:db/postgresql.conf` answers per tag, so the config
  # sync can be exercised for real — v1.2.3 is what the install is running,
  # v1.2.4 is what the release ships. `checkout ... db/postgresql.conf` writes
  # the target content, matching what real git does to the worktree.
  cat > "$SHIM/git" <<'GIT'
#!/bin/sh
GLOG="${GIT_LOG:-/dev/null}"
DB_CONF_INSTALLED='temp_file_limit = 0
'
DB_CONF_TARGET='temp_file_limit = 4GB
'
# GIT_DOCKERFILE_SYNC_TEST switches `show <tag>:db/Dockerfile` to
# per-tag content (DOCKERFILE_INSTALLED/DOCKERFILE_TARGET below), the same
# shape as db/postgresql.conf's pair, so the new sync-and-rebuild path can be
# exercised for real. Unset (the default), it keeps the ORIGINAL behavior
# every other test in this file relies on: a single GIT_TARGET_PG-driven
# string regardless of tag, which is all the Step 2.5 PG-major guard needs
# (it only ever asks for the TARGET tag). The two blobs deliberately share the
# SAME PostGIS major (17) and differ only in the extension minor (3.5 -> 3.6)
# — the finding's own example of a Dockerfile bump that does not cross a
# major — so this exercises Step 4's content sync without also tripping the
# unrelated Step 2.5 PG-major guard (GIT_TARGET_PG defaults to 17 too).
DOCKERFILE_INSTALLED='FROM --platform=linux/amd64 postgis/postgis:17-3.5
'
DOCKERFILE_TARGET='FROM --platform=linux/amd64 postgis/postgis:17-3.6
'
case "$1" in
  ls-remote) printf 'deadbeef\trefs/tags/v1.2.4\n' ;;
  fetch)     echo "fetch" >> "$GLOG"; echo "$*" >> "$GLOG.args"
    # GIT_FETCH_FAIL refuses fetches of the exact tag ref only, so a
    # fetch of all tags from the same remote would still succeed.
    if [ -n "${GIT_FETCH_FAIL:-}" ]; then
      case "$*" in *refs/tags/*) exit 128 ;; esac
    fi ;;
  checkout)
    echo "checkout" >> "$GLOG"
    for a in "$@"; do
      if [ "$a" = "scripts/lib/configure-runtime-db-role.sh" ]; then
        printf '%s\n' "release helper" > "$a"
      fi
      if [ "$a" = "db/postgresql.conf" ]; then
        printf '%s' "$DB_CONF_TARGET" > db/postgresql.conf
      fi
      if [ "$a" = "db/Dockerfile" ]; then
        printf '%s' "$DOCKERFILE_TARGET" > db/Dockerfile
      fi
    done ;;
  # `git show <tag>:db/Dockerfile` -> the target release's bundled db base
  # image, which the Step 2.5 PG-major guard parses AND  the
  # Step 4 sync-and-rebuild content comparison reads.
  show)
    case "$2" in
      *:db/postgresql.conf)
        case "$2" in
          refs/tags/v1.2.4:*) printf '%s' "$DB_CONF_TARGET" ;;
          *)        printf '%s' "$DB_CONF_INSTALLED" ;;
        esac ;;
      *:db/Dockerfile)
        if [ -n "${GIT_DOCKERFILE_SYNC_TEST:-}" ]; then
          case "$2" in
            refs/tags/v1.2.4:*) printf '%s' "$DOCKERFILE_TARGET" ;;
            *)        printf '%s' "$DOCKERFILE_INSTALLED" ;;
          esac
        else
          printf 'FROM --platform=linux/amd64 postgis/postgis:%s-3.6\n' "${GIT_TARGET_PG:-17}"
        fi ;;
      *) printf 'FROM --platform=linux/amd64 postgis/postgis:%s-3.6\n' "${GIT_TARGET_PG:-17}" ;;
    esac ;;
  *)         exit 0 ;;
esac
GIT
  chmod +x "$SHIM/git"
}

# Seed a PREBUILT (.prod) .env pinned to an OLDER version so v1.2.4 is an upgrade.
seed_prod_env() {
  cat > "$FAKE/.env" <<'ENV'
COMPOSE_FILE=docker-compose.prod.yml
GEOLENS_VERSION=1.2.3
POSTGRES_USER=geolens
POSTGRES_DB=geolens
ENV
  # compose files referenced by name only (stub never reads them) but keep real.
  printf 'services: {}\n' > "$FAKE/docker-compose.prod.yml"
  printf 'services: {}\n' > "$FAKE/docker-compose.yml"
  # the bind-mounted Postgres config, seeded to the INSTALLED
  # release's content ($DB_CONF_INSTALLED in the git stub) so the default case
  # is an untouched file the upgrade may sync. Pass $1 to seed something else
  # and model an operator who tuned it.
  mkdir -p "$FAKE/db"
  printf '%s\n' "${1:-temp_file_limit = 0}" > "$FAKE/db/postgresql.conf"
}

# seed db/Dockerfile matching the git stub's DOCKERFILE_INSTALLED
# blob (an untouched file the upgrade may sync), or pass $1 to model an
# operator who edited it. Only called by tests that also set
# DOCKERFILE_SYNC_TEST=1 so the git stub answers per-tag for db/Dockerfile;
# every other test leaves db/Dockerfile absent, matching the pre-existing
# (harmless) "keeping your version" no-op that produces.
seed_db_dockerfile() {
  _dockerfile_installed='FROM --platform=linux/amd64 postgis/postgis:17-3.5
'
  printf '%s' "${1:-$_dockerfile_installed}" > "$FAKE/db/Dockerfile"
}

# Byte-identical to the git stub's DOCKERFILE_TARGET (the sync destination
# content) — used by cases that model db/Dockerfile as already having been
# synced to the target release.
DOCKERFILE_TARGET_FOR_TESTS='FROM --platform=linux/amd64 postgis/postgis:17-3.6
'

# A shell can't trap a signal that was ignored when it started, and CI runners
# ignore PIPE. Start the script with the default actions, or with PIPE ignored if
# PIPE_ACTION says so, and record its PID for the stubs that signal it.
LAUNCH='$SIG{$_} = "DEFAULT" for qw(HUP INT TERM);
  $SIG{PIPE} = $ENV{PIPE_ACTION} || "DEFAULT";
  open(my $f, ">", $ENV{SCRIPT_PID}) or die; print $f $$; close $f;
  exec @ARGV or die'

run_upgrade() {  # $1=migrate mode, rest=args to upgrade.sh
  _mode="$1"; shift
  make_stubs "$_mode"
  # Independent cases use a fresh upgrade history. A retry keeps it intact.
  if [ "${RETRY:-0}" = 0 ] && [ ! -L "$FAKE/backups/pre-upgrade" ]; then
    rm -f "$FAKE/backups/pre-upgrade/rollback.txt"
    rmdir "$FAKE/backups/pre-upgrade/in-progress" 2>/dev/null || true
    for _d in "$FAKE"/backups/pre-upgrade/*.dump; do
      [ -f "$_d" ] && [ ! -L "$_d" ] && rm -f "$_d"
    done
  fi
  # A retry asks whether anything was written. CONFIRM is the operator's answer.
  if [ "${RETRY:-0}" = 1 ] && [ "${CONFIRM-yes}" != no-terminal ]; then
    printf '%s\n' "${CONFIRM-yes}" > "$WORK/confirm"
    UPGRADE_TTY="$WORK/confirm"
  fi
  ( env "PATH=${EXTRA_BIN:+$EXTRA_BIN:}$SHIM:$PATH" GEOLENS_REPO_URL="file:///fake" \
      DOCKER_LOG="$CALLLOG" DOCKER_MIGRATE_MODE="$_mode" GIT_LOG="$GITLOG" \
      DOCKER_STOP_MODE="${STOP_MODE:-ok}" \
      DOCKER_VERIFY_MODE="${VERIFY_MODE:-ok}" \
      DOCKER_PS_STATUS="${PS_STATUS:-}" \
      DOCKER_HC_backup="${HC_BACKUP:-}" DOCKER_HC_api="${HC_API:-}" \
      DOCKER_HC_frontend="${HC_FRONTEND:-}" \
      DOCKER_STARTED_backup="${STARTED_BACKUP:-}" \
      DOCKER_STARTED_api="${STARTED_API:-}" \
      DOCKER_STARTED_frontend="${STARTED_FRONTEND:-}" \
      DOCKER_API_LABEL="${API_LABEL:-}" DOCKER_API_RUNNING="${API_RUNNING:-}" DOCKER_CONFIG_IMAGE="${CONFIG_IMAGE:-}" DOCKER_TAGGED_IMAGE_ID="${TAGGED_IMAGE_ID:-}" DOCKER_WORKER_LABEL="${WORKER_LABEL:-}" GEOLENS_UPGRADE_TTY="${UPGRADE_TTY:-$WORK/no-such-dir/tty}" \
      DOCKER_SEAL_DIR="${SEAL_DIR:-}" DOCKER_API_STATE="${API_STATE:-}" \
      DOCKER_WORKER_STATE="${WORKER_STATE:-}" DOCKER_REVISION="${REVISION:-}" DOCKER_PROJECT="${PROJECT:-}" \
      DOCKER_PG_NUM="${PG_NUM:-170005}" GIT_TARGET_PG="${TARGET_PG:-17}" \
      DOCKER_DB_RUNNING_ROLE="${DB_RUNNING_ROLE-release helper}" \
      DOCKER_DB_RUNNING_CONF="${DB_RUNNING_CONF-temp_file_limit = 0}" \
      GIT_DOCKERFILE_SYNC_TEST="${DOCKERFILE_SYNC_TEST:-}" \
      GIT_FETCH_FAIL="${FETCH_FAIL:-}" \
      DOCKER_DB_SERVICE="${DB_SERVICE:-}" \
      DOCKER_DB_RECREATE_MODE="${DB_RECREATE_MODE:-ok}" \
      DOCKER_DB_IMAGE_TAG="${DB_IMAGE_TAG:-}" \
      DOCKER_CONFIG_OUT="${CONFIG_OUT:-}" \
      DOCKER_DB_PS_FAIL="${DB_PS_FAIL:-0}" \
      DOCKER_DB_RUNNING_IMAGE_ID="${DB_RUNNING_IMAGE_ID:-}" \
      DOCKER_DB_BUILT_IMAGE_ID="${DB_BUILT_IMAGE_ID:-}" \
      DOCKER_DB_BUILT_IMAGE_MISSING="${DB_BUILT_IMAGE_MISSING:-0}" \
      DOCKER_MIGRATE_CID_MISSING="${MIGRATE_CID_MISSING:-0}" \
      DOCKER_UNREADY="${UNREADY:-}" DOCKER_LEFT_WRITER="${LEFT_WRITER:-}" DOCKER_LEFT_STATE="${LEFT_STATE:-}" \
      DOCKER_SIGNAL="${SIGNAL:-TERM}" READER_AT="${READER_AT:-}" READER_GONE="$WORK/gone" \
      SCRIPT_PID="$WORK/pid" PIPE_ACTION="${PIPE_ACTION:-}" perl -e "$LAUNCH" \
      "${RUN_SHELL:-sh}" "${HELPERS:-$FAKE/scripts}/upgrade.sh" "$@" </dev/null > "${OUT:-$WORK/out.txt}" 2>&1 )
  echo $? > "$WORK/code.txt"
}

# $1=last output line that is read, $2=stubbed call that waits until the reader
# has gone, $3=migrate mode. $shell and $action come from the caller's loop.
run_without_reader() {
  rm -f "$WORK/pipe" "$WORK/gone"
  mkfifo "$WORK/pipe"
  { sed "/$1/q" >/dev/null; exec <&-; : > "$WORK/gone"; } < "$WORK/pipe" &
  (RUN_SHELL="$shell" PIPE_ACTION="$action" OUT="$WORK/pipe" READER_AT="$2" run_upgrade "$3" 1.2.4)
  wait
}

# Position of an event in the call log (line number; empty if absent).
pos_of() { grep -n "^$1\$" "$WORK/calls.log" 2>/dev/null | head -n1 | cut -d: -f1; }

check_rollback_storage() {
  if awk '
    /^=+ ROLLBACK / { recipe = 1 }
    !recipe { next }
    /geolens\/blob\/v1\.2\.4\/RUNBOOK\.md$/ { runbook = NR }
    /rm -sf migrate api worker backup/ { removed = NR }
    /current catalog and storage/ { saved = NR }
    /^3\. Restore/ { restore = NR }
    /lacks everything written since/ { lacks = NR }
    /Reconcile storage after restore or rollback/ { reconcile = NR }
    /Check both .*Start the old worker last/ { queue = NR }
    /mv -i .*rollback\.txt.*rollback_/ { archive = NR }
    /Verify the application/ { verify = NR }
    /docker compose .* up -d/ {
      if (!start) start = NR
      if (/up -d --scale backup=0 --scale worker=0$/) api = NR
      if (/up -d --scale backup=0$/) app = NR
      if (/up -d backup$/) backup = NR
    }
    END { exit !(runbook && runbook < removed && removed < saved && saved < restore && restore < lacks && lacks < reconcile &&
                 reconcile < archive && archive < start && start == api && api < queue && queue < app &&
                 app < verify && verify < backup) }
  ' "$WORK/out.txt"; then
    ok "$1 rollback archives the record before any writer starts, and starts backup last"
  else
    bad "$1 rollback can start a writer or backup before the steps they need"
  fi
}

# RFC3339 UTC timestamp $1 seconds in the past — the shape docker prints for
# `.State.StartedAt`. GNU date first, BSD date fallback (same dual-branch
# strategy as common.sh's iso_to_epoch).
iso_ago() {
  _e=$(( $("$SHIM/date" -u +%s) - $1 ))
  date -u -d "@${_e}" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null \
    || date -u -r "${_e}" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null
}

# ============================================================================
# CASE 1 — happy path, explicit target. Assert ordering.
# ============================================================================
seed_prod_env
run_upgrade ok 1.2.4

if ! grep -q -- '--tags' "$WORK/git.log.args" && grep -q 'refs/tags/v1.2.4' "$WORK/git.log.args"; then
  ok "the target tag is fetched by exact ref, never with --tags"
else
  bad "unexpected git fetch arguments: $(tr '\n' ';' < "$WORK/git.log.args")"
fi
if [ "$(cat "$WORK/code.txt")" = "0" ]; then
  ok "happy-path upgrade exits 0"
else
  bad "happy-path upgrade exit=$(cat "$WORK/code.txt")"
  sed 's/^/    # /' "$WORK/out.txt"
fi

b="$(pos_of backup)"; p="$(pos_of pull)"; m="$(pos_of migrate_up)"; a="$(pos_of app_up)"
s="$(pos_of stop_app)"
# The download must not be charged to the operator as downtime. The
# pull happens while the previous release is still serving; only stop -> dump ->
# migrate -> start is the outage.
if [ -n "$p" ] && [ -n "$s" ] && [ "$p" -lt "$s" ]; then
  ok "image pull runs BEFORE the app is stopped ($p < $s)"
else
  bad "pull did not precede the stop (pull=$p stop=$s)"
fi
if [ -n "$m" ] && [ -n "$a" ] && [ "$m" -lt "$a" ]; then
  ok "migrate runs BEFORE the app up -d ($m < $a)"
else
  bad "migrate did not precede app up (migrate=$m app=$a)"
fi
if [ -n "$p" ] && [ -n "$m" ] && [ "$p" -lt "$m" ]; then
  ok "pull runs before migrate ($p < $m)"
else
  bad "pull did not precede migrate (pull=$p migrate=$m)"
fi
if grep -q 'ROLLBACK' "$WORK/out.txt"; then
  ok "success path prints the rollback recipe for reference"
else
  bad "success path did not print rollback recipe"
fi

# Full expected order: probe_pg, pull, stop_app, revision, backup, verify_backup,
# db_recreate, migrate_up, app_up. The PG-major probe runs first — it must
# decide before anything is changed. The pull sits before the stop,
# so the outage is stop -> dump -> migrate -> start and nothing else.
# db_recreate appears because the git stub reports a db/postgresql.conf that
# differs from the target tag; it lands after the dump and before
# migrate, so migrations already run under the release's Postgres settings.
order="$(tr '\n' ',' < "$WORK/calls.log")"
expected="probe_pg,pull,stop_app,revision,backup,verify_backup,db_recreate,migrate_up,app_up,"
if [ "$order" = "$expected" ]; then
  ok "full call order is probe pg major -> pull -> stop api/worker -> backup -> verify -> db conf recreate -> migrate -> app_up"
else
  bad "unexpected call order: $order"
fi

# The config bounce must not straddle the migrate step or the app up.
# It also belongs inside the outage — bouncing the database under a running old
# app would break its connections for nothing.
d="$(pos_of db_recreate)"
if [ -n "$d" ] && [ -n "$b" ] && [ -n "$m" ] && [ "$b" -lt "$d" ] && [ "$d" -lt "$m" ]; then
  ok "synced db/postgresql.conf is applied between the backup and migrate ($b < $d < $m)"
else
  bad "db config recreate out of place (backup=$b db_recreate=$d migrate=$m)"
fi

# The rollback dump is read back end-to-end BEFORE the first
# irreversible step, which is the migrate (the pull only downloads images, and
# since the .env pin does not move until migrations have committed).
# A dump truncated by a full disk is non-empty and passes `--list`, so `-s`
# alone would let the upgrade migrate the schema behind an unrestorable
# rollback artifact.
v="$(pos_of verify_backup)"
if [ -n "$v" ] && [ -n "$b" ] && [ -n "$m" ] && [ "$b" -lt "$v" ] && [ "$v" -lt "$m" ]; then
  ok "rollback dump verified between the dump and the first irreversible step ($b < $v < $m)"
else
  bad "backup not verified before the migrate (backup=$b verify=$v migrate=$m)"
fi

# Writers quiesced BEFORE the dump (so the snapshot loses no acknowledged writes on
# rollback) and before migrate.
if [ -n "$s" ] && [ -n "$b" ] && [ -n "$m" ] && [ "$s" -lt "$b" ] && [ "$b" -lt "$m" ]; then
  ok "api/worker stopped before the backup dump and before migrate ($s < $b < $m)"
else
  bad "writers not quiesced before the dump (stop=$s backup=$b migrate=$m)"
fi

# Nothing restarts api/worker between the stop and the final app up,
# so the whole migrate step runs with no application writer alive. A restore_app
# in the happy path would mean something brought the OLD release back mid-upgrade.
if [ -z "$(pos_of restore_app)" ]; then
  ok "no writer restart between the stop and the app up (migrate sees no app writes)"
else
  bad "the previous release was restarted mid-upgrade: $(tr '\n' ',' < "$WORK/calls.log")"
fi

# A successful upgrade is what moves the .env pin.
if grep -q '^GEOLENS_VERSION=1.2.4$' "$FAKE/.env"; then
  ok "successful upgrade pins GEOLENS_VERSION=1.2.4 in .env"
else
  bad "successful upgrade did not pin the new version: $(grep GEOLENS_VERSION "$FAKE/.env")"
fi

# Release-file sync: the prebuilt flow fetches the target tag and
# checks out the compose/scripts BEFORE pulling images, so new images get the new
# release's config. (git fetch/checkout are recorded to git.log; both happen in the
# Step-3 sync, which runs before the docker `pull` logged above.)
if grep -q '^fetch$' "$WORK/git.log" 2>/dev/null && grep -q '^checkout$' "$WORK/git.log" 2>/dev/null; then
  ok "release files are fetched + checked out from the target tag before the pull"
else
  bad "release-file sync did not run (git.log: $(tr '\n' ',' < "$WORK/git.log" 2>/dev/null))"
fi

seed_prod_env
run_upgrade interrupted-pull 1.2.4
if [ "$(cat "$WORK/code.txt")" = 1 ] && [ -n "$(pos_of pull)" ] \
   && [ -z "$(pos_of stop_app)$(pos_of migrate_up)$(pos_of restore_app)" ] \
   && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ] && grep -qx 'GEOLENS_VERSION=1.2.3' "$FAKE/.env"; then
  ok "TERM during pull releases the lock and leaves the running release alone"
else
  bad "TERM during pull did not abort cleanly (exit=$(cat "$WORK/code.txt"))"
fi

mkdir "$WORK/claim-bin" "$WORK/record-bin"
cat > "$WORK/claim-bin/mkdir" <<'STUB'
#!/bin/sh
/bin/mkdir "$@" || exit 1
case "$*" in */in-progress) kill -TERM "$(cat "$SCRIPT_PID")" ;; esac
STUB
# Publishing the rollback record starts with this chmod.
cat > "$WORK/record-bin/chmod" <<'STUB'
#!/bin/sh
case "$*" in
  *.rollback.*)
    _tries=0
    while [ ! -e "$READER_GONE" ] && [ "$_tries" -lt 100 ]; do
      _tries=$((_tries + 1))
      # test-wait: the reader closes the pipe in another process
      /bin/sleep 0.1
    done ;;
esac
exec /bin/chmod "$@"
STUB
chmod +x "$WORK/claim-bin/mkdir" "$WORK/record-bin/chmod"

for shell in bash dash; do
  command -v "$shell" >/dev/null 2>&1 || continue
  for signal in HUP INT PIPE; do
    seed_prod_env
    (RUN_SHELL="$shell" SIGNAL="$signal" run_upgrade interrupted-pull 1.2.4)
    if [ "$(cat "$WORK/code.txt")" = 1 ] && [ -n "$(pos_of pull)" ] && [ -z "$(pos_of stop_app)" ] \
       && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ]; then
      ok "$signal during pull releases the lock ($shell)"
    else
      bad "$signal during pull left the lock or went on ($shell)"
    fi
    seed_prod_env
    (RUN_SHELL="$shell" SIGNAL="$signal" run_upgrade interrupted 1.2.4)
    if [ "$(cat "$WORK/code.txt")" = 1 ] && [ -n "$(pos_of migrate_up)" ] \
       && [ -d "$FAKE/backups/pre-upgrade/in-progress" ] && [ -z "$(pos_of app_up)$(pos_of restore_app)" ] \
       && grep -q 'rmdir backups/pre-upgrade/in-progress' "$WORK/out.txt"; then
      ok "$signal while a migration may be running keeps the lock and explains it ($shell)"
    else
      bad "$signal during the migration lost the lock or its explanation ($shell)"
    fi
  done

  seed_prod_env
  (RUN_SHELL="$shell" run_upgrade interrupted-dump 1.2.4)
  if [ "$(cat "$WORK/code.txt")" = 1 ] && [ -n "$(pos_of restore_app)" ] && [ -z "$(pos_of migrate_up)" ] \
     && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ] && grep -q 'api + worker are running again' "$WORK/out.txt"; then
    ok "TERM during the dump brings the old writers back ($shell)"
  else
    bad "TERM during the dump left the writers stopped ($shell)"
  fi

  # The stop has its output redirected, which must not swallow the messages.
  seed_prod_env
  printf 'DATABASE_URL_OVERRIDE=postgresql://managed.example.com/geolens\n' >> "$FAKE/.env"
  (RUN_SHELL="$shell" run_upgrade interrupted-stop --external-db-backup-taken 1.2.4)
  if [ "$(cat "$WORK/code.txt")" = 1 ] && [ -n "$(pos_of restore_app)" ] && [ -z "$(pos_of migrate_up)" ] \
     && grep -q '^Restarting GeoLens 1.2.3' "$WORK/out.txt" \
     && grep -q 'api + worker are running again' "$WORK/out.txt" \
     && grep -q 'Your backup may now lack recent edits' "$WORK/out.txt"; then
    ok "TERM during the stop brings the old writers back and says so ($shell)"
  else
    bad "TERM during the stop left the writers stopped or said nothing ($shell)"
  fi

  seed_prod_env
  (RUN_SHELL="$shell" EXTRA_BIN="$WORK/claim-bin" run_upgrade ok 1.2.4)
  if [ "$(cat "$WORK/code.txt")" = 1 ] && [ -z "$(pos_of pull)$(pos_of stop_app)" ] \
     && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ]; then
    ok "TERM while the lock is taken still stops the upgrade ($shell)"
  else
    bad "TERM while the lock is taken was lost ($shell)"
  fi

  for action in DEFAULT IGNORE; do
    where="$shell, PIPE $action"
    # Whatever fails after the stop, the old writers have to come back.
    for failure in stop revision verify none; do
      seed_prod_env
      mode=ok; STOP_MODE=ok; VERIFY_MODE=ok
      case "$failure" in
        stop) STOP_MODE=fail ;;
        revision) mode=no-revision ;;
        verify) VERIFY_MODE=fail ;;
      esac
      run_without_reader '^Step 2' stop "$mode"
      STOP_MODE=ok; VERIFY_MODE=ok
      if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -n "$(pos_of stop_app)" ] && [ -n "$(pos_of restore_app)" ] \
         && [ -z "$(pos_of migrate_up)" ] && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ]; then
        ok "the old writers come back although nobody reads the output (failure: $failure, $where)"
      else
        bad "a closed output pipe left the old writers stopped (failure: $failure, $where)"
      fi
    done

    # The record blocks an automatic restart, so no write may fail between
    # publishing it and the migration.
    seed_prod_env
    EXTRA_BIN="$WORK/record-bin"
    run_without_reader '^Step 3' record ok
    EXTRA_BIN=""
    if [ -n "$(pos_of restore_app)$(pos_of app_up)" ] && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ]; then
      ok "a pipe closed around the rollback record leaves writers running ($where)"
    else
      bad "a pipe closed around the rollback record left the writers stopped ($where)"
    fi

    seed_prod_env
    run_without_reader '^  rollback record' wait ok
    if [ -n "$(pos_of app_up)" ] && grep -qx 'GEOLENS_VERSION=1.2.4' "$FAKE/.env" \
       && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ]; then
      ok "the new release starts after the migration although nobody reads the output ($where)"
    else
      bad "a closed output pipe stopped the upgrade after its migration ($where)"
    fi

    seed_prod_env
    run_without_reader '^  rollback record' wait fail
    if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -n "$(pos_of migrate_up)" ] && [ -z "$(pos_of app_up)$(pos_of restore_app)" ] \
       && [ ! -e "$FAKE/backups/pre-upgrade/in-progress" ] && [ -f "$FAKE/backups/pre-upgrade/rollback.txt" ]; then
      ok "a failed migration releases the lock although nobody reads the output ($where)"
    else
      bad "a closed output pipe left the lock after a finished migration ($where)"
    fi
  done
done

# ============================================================================
# CASE 2 — migrate fails: must abort BEFORE app up_d and print rollback.
# ============================================================================
seed_prod_env
run_upgrade fail 1.2.4

if [ "$(cat "$WORK/code.txt")" != "0" ]; then
  ok "failed migrate makes upgrade exit non-zero"
else
  bad "failed migrate did NOT fail the upgrade"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ -z "$(pos_of app_up)" ]; then
  ok "failed migrate aborts BEFORE the app up -d (no app_up call)"
else
  bad "app was brought up despite a failed migrate"
fi
if [ -n "$(pos_of migrate_up)" ]; then
  ok "migrate WAS attempted before the abort"
else
  bad "migrate was never attempted"
fi
if grep -q 'ROLLBACK' "$WORK/out.txt" && grep -q 'restore.sh' "$WORK/out.txt"; then
  ok "failed migrate prints the rollback recipe (restore.sh)"
else
  bad "failed migrate did not print the rollback recipe"
  sed 's/^/    # /' "$WORK/out.txt"
fi
check_rollback_storage bundled
# The next boot must not rerun the new release's migrations.
_rm_line="$(grep -n 'rm -sf migrate api worker backup' "$WORK/out.txt" | head -n 1 | cut -d: -f1)"
_restore_line="$(grep -n 'scripts/restore.sh' "$WORK/out.txt" | tail -n 1 | cut -d: -f1)"
if [ -n "$_rm_line" ] && [ -n "$_restore_line" ] && [ "$_rm_line" -lt "$_restore_line" ]; then
  ok "the rollback removes the migrate/api/worker/backup containers before restore.sh"
else
  bad "the rollback does not remove the migrate/api/worker/backup containers before restore.sh"
  sed 's/^/    # /' "$WORK/out.txt"
fi
# compose() passes --project-directory, so the printed rollback commands do too.
if grep -qF -- "docker compose --project-directory $FAKE -f docker-compose.prod.yml rm -sf migrate api worker backup" "$WORK/out.txt" \
   && grep -qF -- "docker compose --project-directory $FAKE -f docker-compose.prod.yml up -d" "$WORK/out.txt"; then
  ok "the rollback's rm and up -d name the install's project directory"
else
  bad "the rollback's rm or up -d leaves out the project directory"
  sed 's/^/    # /' "$WORK/out.txt" | grep 'docker compose'
fi
# Compose reads an exported GEOLENS_VERSION ahead of the re-pinned .env.
if grep -q 'unset GEOLENS_VERSION' "$WORK/out.txt"; then
  ok "the rollback clears an exported GEOLENS_VERSION"
else
  bad "the rollback leaves an exported GEOLENS_VERSION in force"
fi
# Run with no project name, so the rollback clears one the recovery shell may
# export for another project.
_unset_line="$(grep -n 'unset COMPOSE_PROJECT_NAME' "$WORK/out.txt" | head -n 1 | cut -d: -f1)"
_rm_line="$(grep -n 'rm -sf migrate api worker backup' "$WORK/out.txt" | head -n 1 | cut -d: -f1)"
if [ -n "$_unset_line" ] && [ -n "$_rm_line" ] && [ "$_unset_line" -lt "$_rm_line" ] \
   && ! grep -q 'export COMPOSE_PROJECT_NAME' "$WORK/out.txt"; then
  ok "a rollback from a run with no project name unsets it before removing containers"
else
  bad "a rollback from a run with no project name leaves the shell's project name in force"
fi
# Backup must still have happened before the abort (data is safe).
if [ -n "$(pos_of backup)" ] && [ -z "$(pos_of app_up)" ]; then
  ok "backup was taken before the failed migrate (data safe)"
else
  bad "backup ordering wrong on the failure path"
fi
if [ -z "$(pos_of restore_app)" ] && grep -q 'may already hold part' "$WORK/out.txt"; then
  ok "a confirmed non-zero exit warns of partial changes and leaves writers stopped"
else
  bad "a failed migration did not protect the previous release from a partial schema"
fi
# The pin must NOT have moved. It used to move before the migrate,
# so a re-run read the new version as installed, decided there was nothing to
# upgrade, and exited 0 with the app still down and the schema unmigrated.
if grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env"; then
  ok "failed migrate leaves GEOLENS_VERSION at the installed version"
else
  bad "failed migrate moved the version pin: $(grep GEOLENS_VERSION "$FAKE/.env")"
fi

# ...and because the pin did not move, re-running the upgrade actually retries
# instead of reporting "nothing to upgrade".
(RETRY=1 run_upgrade ok 1.2.4)
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of migrate_up)" ] && [ -n "$(pos_of app_up)" ]; then
  ok "re-running after a failed migrate retries the upgrade (not a no-op)"
else
  bad "re-run after a failed migrate did not retry (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# An error before the first launch can restart the previous writers. A
# successful Docker command alone cannot establish that either one is ready.
seed_prod_env
(DB_RECREATE_MODE=fail run_upgrade ok 1.2.4)
if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of migrate_up)" ] \
   && [ "$(cat "$CALLLOG.restore")" = "restore_app:1.2.3" ] \
   && grep -q 'Restored GeoLens 1.2.3' "$WORK/out.txt" \
   && grep -qx api "$CALLLOG.readiness" && grep -qx worker "$CALLLOG.readiness"; then
  ok "a confirmed pre-launch failure restores and checks both previous writers"
else
  bad "pre-launch restore did not confirm both writers"
fi
if ! grep -Eq 'ROLLBACK|rm -sf migrate|restore.sh' "$WORK/out.txt" && [ ! -e "$FAKE/backups/pre-upgrade/rollback.txt" ]; then
  ok "resuming writes after a failed database recreate never recommends the stale dump"
else
  bad "pre-launch failure printed a stale restore recipe"
fi

for failed_writer in api worker; do
  seed_prod_env
  API_STATE="" WORKER_STATE=""
  case "$failed_writer" in api) API_STATE=restarting ;; worker) WORKER_STATE='running unhealthy' ;; esac
  (DB_RECREATE_MODE=fail run_upgrade ok 1.2.4)
  if [ -n "$(pos_of restore_app)" ] && ! grep -q 'Restored GeoLens' "$WORK/out.txt" \
     && grep -q "$failed_writer.*not ready" "$WORK/out.txt"; then
    ok "the previous $failed_writer was started but never became ready"
  else
    bad "the restart of $failed_writer was misreported"
  fi
  run_upgrade ok 1.2.4
  if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -n "$(pos_of app_up)" ] \
     && [ -z "$(pos_of restore_app)" ] && grep -q "$failed_writer.*not ready" "$WORK/out.txt"; then
    ok "the new $failed_writer must also be ready"
  else
    bad "the new $failed_writer was incorrectly declared healthy"
  fi
done
unset API_STATE WORKER_STATE
for writer in api worker; do
  seed_prod_env
  (UNREADY=$writer DB_RECREATE_MODE=fail run_upgrade ok 1.2.4)
  if [ -n "$(pos_of restore_app)" ] && ! grep -q 'Restored GeoLens' "$WORK/out.txt" \
     && grep -q "$writer.*not ready" "$WORK/out.txt"; then
    ok "a live previous $writer returning 503 is not a successful restore"
  else
    bad "previous $writer liveness passed as readiness"
  fi
  (UNREADY=$writer run_upgrade ok 1.2.4)
  if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -n "$(pos_of app_up)" ] \
     && grep -q "$writer.*not ready" "$WORK/out.txt"; then
    ok "a live new $writer returning 503 fails the upgrade"
  else
    bad "new $writer liveness passed as readiness"
  fi
done

# The directory beside scripts survives checkout of the target's scripts/lib.
# The old installer and restore helper must never be selected by a retry.
seed_prod_env
HELPERS="$(mktemp -d "$FAKE/.upgrade.XXXXXX")"
mkdir "$HELPERS/lib"
cp "$REPO_ROOT"/upgrade.sh "$REPO_ROOT"/restore.sh "$HELPERS/"
cp "$REPO_ROOT"/lib/common.sh "$HELPERS/lib/"
printf '%s\n' 'exit 93' > "$FAKE/scripts/lib/common.sh"
printf 'DATABASE_URL_OVERRIDE=postgresql://managed.example.com/geolens\n' >> "$FAKE/.env"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != 0 ] && grep -Fq "$HELPERS/upgrade.sh --external-db-backup-taken 1.2.4" "$WORK/out.txt"; then
  ok "external backup confirmation uses the staged upgrade helper"
else
  bad "external backup confirmation directed the operator to the installed helper"
fi
seed_prod_env
run_upgrade fail 1.2.4
(RETRY=1 run_upgrade fail 1.2.4)
if [ -n "$(pos_of migrate_up)" ] && grep -Fq "$HELPERS/restore.sh " "$WORK/out.txt" \
   && ! grep -q 'scripts/restore.sh' "$WORK/out.txt" && grep -qx 'GEOLENS_VERSION=1.2.3' "$FAKE/.env"; then
  ok "the staged helper uses its own library and restore script through retries"
else
  bad "a staged upgrade selected installed helpers"
fi
cp "$REPO_ROOT/lib/common.sh" "$FAKE/scripts/lib/common.sh"
unset HELPERS

seed_prod_env
printf 'COMPOSE_FILE=docker-compose.prod.yml:alternate.yml\n' >> "$FAKE/.env"
touch "$FAKE/alternate.yml"
(PROJECT=original run_upgrade disconnected 1.2.4)
(PROJECT=other RETRY=1 run_upgrade ok 1.2.4)
cp "$WORK/out.txt" "$WORK/with-record.txt"
mv "$FAKE/backups/pre-upgrade/rollback.txt" "$WORK/rollback.txt"
(PROJECT=other RETRY=1 run_upgrade ok 1.2.4)
for out in with-record out; do
  case "$out" in with-record) project=original ;; *) project='not recorded .*' ;; esac
  if [ "$(cat "$WORK/code.txt")" != 0 ] && grep -Fq 'docker ps -a --format' "$WORK/$out.txt" \
     && grep -q 'rmdir backups/pre-upgrade/in-progress' "$WORK/$out.txt" \
     && grep -q "^Compose project: $project\$" "$WORK/$out.txt" \
     && ! grep -q 'docker compose' "$WORK/$out.txt"; then
    ok "a stale lock names the recorded project and never guesses one ($out)"
  else
    bad "a stale lock guessed the project or gave no steps ($out)"
  fi
done
# With the lock cleared and the target pinned, the record names the project.
mv "$WORK/rollback.txt" "$FAKE/backups/pre-upgrade/rollback.txt"
rmdir "$FAKE/backups/pre-upgrade/in-progress"
printf 'GEOLENS_VERSION=1.2.4\n' >> "$FAKE/.env"
(PROJECT=other RETRY=1 run_upgrade ok 1.2.4)
if [ "$(cat "$WORK/code.txt")" != 0 ] && grep -q -- '-p original .* -f alternate.yml ps -a migrate' "$WORK/out.txt" \
   && ! grep -q -- '-p other' "$WORK/out.txt"; then
  ok "an open record identifies the original project with the install's overrides"
else
  bad "an open record printed the wrong status command"
fi

seed_prod_env
run_upgrade stack-error 1.2.4
if [ "$(cat "$WORK/code.txt")" != 0 ] && grep -qx 'GEOLENS_VERSION=1.2.4' "$FAKE/.env" \
   && [ -d "$FAKE/backups/pre-upgrade/in-progress" ] && [ -z "$(pos_of restore_app)" ] \
   && ! grep -Eq 'rm -sf migrate|restore.sh' "$WORK/out.txt" && grep -Fq 'docker ps -a --format' "$WORK/out.txt" \
   && grep -q '^Compose project: example$' "$WORK/out.txt"; then
  ok "an interrupted stack start may have relaunched migrate and retains the lock"
else
  bad "an interrupted stack start allowed rollback over an unresolved launch"
fi
for lock in present cleared; do
  if [ "$lock" = cleared ]; then rmdir "$FAKE/backups/pre-upgrade/in-progress" 2>/dev/null || true; fi
  (RETRY=1 run_upgrade ok 1.2.4)
  if [ "$(cat "$WORK/code.txt")" != 0 ] && ! grep -q 'nothing to upgrade' "$WORK/out.txt" \
     && grep -q 'RUNBOOK.md section 10' "$WORK/out.txt" \
     && [ -z "$(pos_of stop_app)$(pos_of migrate_up)$(pos_of app_up)$(pos_of restore_app)" ]; then
    ok "the target pin cannot mask unfinished startup with the lock $lock"
  else
    bad "a retry declared unfinished startup a no-op with the lock $lock"
  fi
done

# An autocommit block can persist 0109 on the way from 0108 to a refused
# migration. The same refusal from 0111 leaves that revision unchanged.
BK="$FAKE/backups/pre-upgrade"
record="$BK/rollback.txt"
for source in 0108_procrastinate_fetch_job_null_lock 0111_map_removed_layer_ids; do
  case "$source" in
    0108*) installed=1.35.0; persisted=0109_users_must_change_password ;;
    *) installed=1.36.0; persisted=$source ;;
  esac
  seed_prod_env
  sed "s/^GEOLENS_VERSION=.*/GEOLENS_VERSION=$installed/" "$FAKE/.env" > "$FAKE/.env.tmp" && mv "$FAKE/.env.tmp" "$FAKE/.env"
  (REVISION=$source run_upgrade fail 1.37.0)
  initial="$(find "$BK" -name '*_pre_*.dump' | head -n 1)"
  if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -n "$initial" ] \
     && grep -qx "revision=$source" "$record" && grep -Fqx "dump=${initial##*/}" "$record" \
     && [ -n "$(find "$record" -perm 0600 -print)" ]; then
    ok "$source refusal records the original verified dump and revision privately"
  else
    bad "$source original dump record missing or incorrect"
  fi
  for result in fail ok; do
    (RETRY=1 REVISION=$persisted run_upgrade "$result" 1.37.0)
    if [ -n "$(pos_of migrate_up)" ] && grep -Fq "scripts/restore.sh --keep-stopped $initial" "$WORK/out.txt" \
       && grep -qx "revision=$source" "$record" && grep -Fqx "dump=${initial##*/}" "$record" \
       && grep -qx "PGDMP-$source" "$initial" && grep -qx "PGDMP-$persisted" "$BK"/*_retry_*.dump \
       && [ -z "$(pos_of restore_app)" ] \
       && { { [ "$result" = fail ] && [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of app_up)" ]; } \
         || { [ "$result" = ok ] && [ "$(cat "$WORK/code.txt")" = 0 ] && [ -n "$(pos_of app_up)" ]; }; }; then
      ok "$source retry ($result) after $persisted keeps the first dump as rollback"
    else
      bad "$source retry ($result) lost its rollback target or started the wrong release"
    fi
  done
done

seed_prod_env
run_upgrade no-revision 1.2.4
if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of migrate_up)" ] \
   && [ ! -f "$record" ] && [ -n "$(pos_of restore_app)" ]; then
  ok "an unreadable source revision stops the first attempt before migration"
else
  bad "migration went ahead without its source revision"
fi

seed_prod_env
run_upgrade fail 1.2.4
(RETRY=1 PROJECT=other run_upgrade ok 1.2.4)
if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of stop_app)" ] \
   && grep -q 'does not match this project' "$WORK/out.txt"; then
  ok "a different project cannot reuse the rollback record"
else
  bad "a different project reused the rollback record"
fi
(RETRY=1 VERIFY_MODE=fail run_upgrade ok 1.2.4)
if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of migrate_up)" ] && [ -z "$(pos_of restore_app)" ] \
   && [ -n "$(pos_of verify_backup)" ] && [ -z "$(pos_of backup)" ]; then
  ok "failed verification on a retry cannot restart old writers"
else
  bad "failed retry verification did not leave writers stopped"
fi
# After a finished rollback the old release runs again. Reusing the first dump
# would drop the edits made since, so only a run with both writers down retries.
cp "$record" "$WORK/open-record"
for left in "cid-runapi running" "cid-runworker running" "cid-oneoffworker running" \
    "cid-runapi restarting" "cid-runapi paused" "cid-runapi unreadable" "cid-runapi unlisted"; do
  (RETRY=1 API_RUNNING=1 LEFT_WRITER="${left% *}" LEFT_STATE="${left#* }" run_upgrade ok 1.2.4)
  if [ "$(cat "$WORK/code.txt")" != 0 ] && cmp -s "$record" "$WORK/open-record" \
     && [ -z "$(pos_of pull)$(pos_of stop_app)$(pos_of backup)$(pos_of migrate_up)$(pos_of restore_app)" ] \
     && ! grep -q 'Retrying the open upgrade' "$WORK/out.txt" && ! ls "$BK"/*_retry_*.dump >/dev/null 2>&1 \
     && [ ! -d "$BK/in-progress" ]; then
    ok "an open record is not reused while a writer may be up ($left)"
  else
    bad "an open record was reused while a writer may be up ($left)"
  fi
done
# Rolled back, edited, then both writers stopped: every container looks the
# same as after a failed migration.
for answer in no y '' no-terminal; do
  (RETRY=1 CONFIRM="$answer" run_upgrade ok 1.2.4)
  if [ "$(cat "$WORK/code.txt")" != 0 ] && cmp -s "$record" "$WORK/open-record" \
     && [ -z "$(pos_of pull)$(pos_of stop_app)$(pos_of backup)$(pos_of migrate_up)$(pos_of restore_app)" ] \
     && ! grep -q 'Retrying the open upgrade' "$WORK/out.txt" && [ ! -d "$BK/in-progress" ] \
     && grep -q 'scheduled worker jobs' "$WORK/out.txt"; then
    ok "stopped writers alone do not allow a retry (answer '$answer')"
  else
    bad "a retry went ahead without confirmation (answer '$answer')"
  fi
done
mv "$record" "$BK/rollback_archived.txt"
first="$(sed -n 's/^dump=//p' "$BK/rollback_archived.txt")"
mv "$BK/$first" "$WORK/first-dump"
(RETRY=1 API_RUNNING=1 LEFT_WRITER=cid-runapi LEFT_STATE=running run_upgrade fail 1.2.4)
if [ -n "$(pos_of migrate_up)" ] && [ -f "$BK/$(sed -n 's/^dump=//p' "$record")" ] \
   && ! grep -q 'Retrying the open upgrade' "$WORK/out.txt"; then
  ok "archiving the record makes the next run take a new rollback dump"
else
  bad "an archived record still shaped the next run"
fi
rm -f "$BK"/*.dump "$BK/rollback_archived.txt"
mv "$WORK/first-dump" "$BK/$first"
cp "$WORK/open-record" "$record"
(RETRY=1 API_RUNNING=1 LEFT_WRITER=cid-runapi LEFT_STATE=exited run_upgrade fail 1.2.4)
if grep -q 'Retrying the open upgrade' "$WORK/out.txt" && [ -n "$(pos_of migrate_up)" ]; then
  ok "a retry goes ahead with both writers stopped"
else
  bad "stopped writers blocked a real retry"
fi
mv "$record" "$WORK/real-record"
ln -s "$WORK/real-record" "$record"
(RETRY=1 run_upgrade ok 1.2.4)
if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of stop_app)" ] && [ -L "$record" ] \
   && grep -q 'Unsafe or empty' "$WORK/out.txt"; then
  ok "a symlink cannot supply the rollback record"
else
  bad "a symlink supplied the rollback record"
fi
rm "$record"
mv "$WORK/real-record" "$record"
rm -f "$BK"/*.dump
(RETRY=1 run_upgrade ok 1.2.4)
if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of stop_app)" ] && [ -f "$record" ]; then
  ok "a missing rollback file cannot be replaced by a retry dump"
else
  bad "a retry with a missing original went ahead"
fi

# ============================================================================
# CASE 2d — migrations commit, then pinning .env fails. The
# automatic restore must already be disarmed, because starting the PREVIOUS
# release against a fully migrated schema is the state the flag exists to
# prevent. The docker stub drops write permission on the install directory
# during `docker wait`, so `update_env_value`'s rename genuinely fails and
# `set -e` carries the abort into the EXIT trap.
# ============================================================================
seed_prod_env
SEAL_DIR="$FAKE"
run_upgrade ok 1.2.4
SEAL_DIR=""
chmod u+w "$FAKE" 2>/dev/null

if [ "$(cat "$WORK/code.txt")" != "0" ]; then
  ok "an unwritable .env after a successful migration fails the upgrade"
else
  bad "unwritable .env did not fail the upgrade (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ -z "$(pos_of restore_app)" ]; then
  ok "a failed pin after committed migrations does NOT restart the previous release"
else
  bad "the previous release was restarted onto a migrated schema: $(tr '\n' ',' < "$WORK/calls.log")"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if grep -q 'ROLLBACK' "$WORK/out.txt"; then
  ok "a failed pin prints the rollback recipe"
else
  bad "a failed pin did not print the rollback recipe"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 2b — a tuned db/postgresql.conf survives the upgrade.
# The customization test is CONTENT-based (worktree vs the installed release's
# blob), not `git diff`-based, so it holds whether or not the operator staged
# or committed their tuning — an operator who version-controls production
# tuning would otherwise look clean to git and get silently overwritten.
# ============================================================================
seed_prod_env 'temp_file_limit = 64GB   # tuned by the operator'
run_upgrade ok 1.2.4

if grep -q '64GB' "$FAKE/db/postgresql.conf"; then
  ok "customized db/postgresql.conf is NOT overwritten by the upgrade"
else
  bad "upgrade clobbered a customized db/postgresql.conf: $(cat "$FAKE/db/postgresql.conf")"
fi
if [ -z "$(pos_of db_recreate)" ]; then
  ok "no db container bounce when the config was left alone"
else
  bad "db was recreated even though the config was not synced"
fi
if grep -q 'keeping your version' "$WORK/out.txt"; then
  ok "upgrade warns that it kept the operator's config"
else
  bad "upgrade did not warn about the retained config"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# An unmodified config IS synced, and the sync is what triggers the bounce.
seed_prod_env
run_upgrade ok 1.2.4
if grep -q '4GB' "$FAKE/db/postgresql.conf" && [ -n "$(pos_of db_recreate)" ]; then
  ok "unmodified db/postgresql.conf is synced to the target release and applied"
else
  bad "unmodified config was not synced/applied (conf=$(cat "$FAKE/db/postgresql.conf"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi

# ============================================================================
# CASE 2c — a retry after an interrupted upgrade still bounces the
# db. The earlier attempt already wrote the release's config to disk, so git
# sees nothing to do; only the RUNNING container knows it is still serving the
# pre-upgrade inode.
# ============================================================================
seed_prod_env 'temp_file_limit = 4GB'          # synced by the failed attempt
DB_RUNNING_CONF='temp_file_limit = 0'          # container still on the old file
run_upgrade ok 1.2.4
if [ -n "$(pos_of db_recreate)" ]; then
  ok "retry after an interrupted upgrade still recreates db (config on disk, not live)"
else
  bad "retry skipped the db recreate: calls=$(tr '\n' ',' < "$WORK/calls.log")"
fi

# ...and once it IS live, the upgrade does not bounce the database for nothing.
seed_prod_env 'temp_file_limit = 4GB'
DB_RUNNING_CONF='temp_file_limit = 4GB'
run_upgrade ok 1.2.4
if [ -z "$(pos_of db_recreate)" ]; then
  ok "no db bounce when the running container already serves the release config"
else
  bad "db was recreated despite already serving the release config"
fi
# Keep config and image unchanged. Only the bind-mounted role helper differs.
DB_RUNNING_ROLE='old helper'
for attempt in fresh retry; do
  seed_prod_env "$DB_RUNNING_CONF"
  role_file="$FAKE/scripts/lib/configure-runtime-db-role.sh"
  printf '%s\n' "$DB_RUNNING_ROLE" > "$role_file"
  if [ "$attempt" = retry ]; then
    run_upgrade failed-pull 1.2.4
    if [ "$(cat "$WORK/code.txt")" = 1 ] && [ -n "$(pos_of pull)" ] \
       && [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of db_recreate)" ] \
       && grep -qx 'release helper' "$role_file"; then
      ok "a failed pull leaves the new role helper on disk and the old one live"
    else
      bad "failed pull did not preserve the running release"
    fi
  fi
  run_upgrade ok 1.2.4
  if [ "$(cat "$WORK/code.txt")" = 0 ] && [ -z "$(pos_of db_build)" ] \
     && grep -qx 'release helper' "$role_file" \
     && [ "$(tr '\n' ',' < "$WORK/calls.log")" = "$expected" ]; then
    ok "a helper-only upgrade recreates db after backup verification ($attempt)"
  else
    bad "helper-only upgrade ($attempt): $(tr '\n' ',' < "$WORK/calls.log")"
  fi
done
unset DB_RUNNING_ROLE DB_RUNNING_CONF

# ============================================================================
# CASE 2e — db is the ONLY locally-built image in a prebuilt
# install (compose pull --ignore-buildable skips it), so a release that
# bumps db/Dockerfile never reached an existing install through this script.
# An unmodified db/Dockerfile is synced to the target release AND rebuilt
# before the migrate step, using the same content-vs-release-blob comparison
# as db/postgresql.conf.
# ============================================================================
seed_prod_env
seed_db_dockerfile
# No build-state marker yet — this is the "never built
# under the new tracking" starting point every case below is explicit about.
rm -f "$FAKE/.geolens-db-image-built-from"
DOCKERFILE_SYNC_TEST=1
run_upgrade ok 1.2.4
DOCKERFILE_SYNC_TEST=

if grep -q 'postgis:17-3.6' "$FAKE/db/Dockerfile"; then
  ok "unmodified db/Dockerfile is synced to the target release"
else
  bad "db/Dockerfile was not synced to the target: $(cat "$FAKE/db/Dockerfile")"
fi
build_pos="$(pos_of db_build)"
recreate_pos="$(pos_of db_recreate)"
migrate_pos="$(pos_of migrate_up)"
backup_pos="$(pos_of backup)"
pull_pos="$(pos_of pull)"
stop_pos="$(pos_of stop_app)"
if [ -n "$build_pos" ]; then
  ok "a synced db/Dockerfile triggers a db image rebuild (compose build db)"
else
  bad "db/Dockerfile was synced but no rebuild was triggered: calls=$(tr '\n' ',' < "$WORK/calls.log")"
fi
# `compose build db` moved to BEFORE Step 6's
# stop — a db/Dockerfile base-layer fetch (the one thing --ignore-buildable
# deliberately skips) used to run inside the outage window, extending it or
# failing the upgrade after downtime had already begun. It now runs in the
# same pre-outage window as the pull.
if [ -n "$pull_pos" ] && [ -n "$build_pos" ] && [ -n "$stop_pos" ] \
   && [ "$pull_pos" -lt "$build_pos" ] && [ "$build_pos" -lt "$stop_pos" ]; then
  ok "db rebuild runs after the pull and BEFORE the outage stop ($pull_pos < $build_pos < $stop_pos)"
else
  bad "db rebuild out of place relative to pull/stop (pull=$pull_pos build=$build_pos stop=$stop_pos)"
fi
if [ -n "$backup_pos" ] && [ -n "$recreate_pos" ] && [ -n "$migrate_pos" ] \
   && [ "$backup_pos" -lt "$recreate_pos" ] && [ "$recreate_pos" -lt "$migrate_pos" ]; then
  ok "the db container recreate still runs between the backup and migrate ($backup_pos < $recreate_pos < $migrate_pos)"
else
  bad "db recreate out of place (backup=$backup_pos recreate=$recreate_pos migrate=$migrate_pos)"
fi
if [ -n "$build_pos" ] && [ -n "$recreate_pos" ] && [ "$build_pos" -lt "$recreate_pos" ]; then
  ok "the db container is recreated AFTER the rebuild, to pick up the new image ($build_pos < $recreate_pos)"
else
  bad "recreate did not follow the rebuild (build=$build_pos recreate=$recreate_pos)"
fi
if [ -f "$FAKE/.geolens-db-image-built-from" ] \
   && cmp -s "$FAKE/.geolens-db-image-built-from" "$FAKE/db/Dockerfile"; then
  ok "a successful rebuild records the build marker matching the synced Dockerfile"
else
  bad "no build marker was recorded after a successful rebuild"
fi

# A db/Dockerfile the operator customized (matches neither the installed nor
# the target release's blob) must be left alone, exactly like postgresql.conf.
# It's already built (the marker matches it, as if built once at install
# time), so it must not be needlessly rebuilt either.
seed_prod_env
CUSTOM_DOCKERFILE='FROM postgis/postgis:99-custom
# hand-patched by the operator
'
seed_db_dockerfile "$CUSTOM_DOCKERFILE"
printf '%s' "$CUSTOM_DOCKERFILE" > "$FAKE/.geolens-db-image-built-from"
DOCKERFILE_SYNC_TEST=1
run_upgrade ok 1.2.4
DOCKERFILE_SYNC_TEST=

if grep -q 'hand-patched by the operator' "$FAKE/db/Dockerfile"; then
  ok "customized db/Dockerfile is NOT overwritten by the upgrade"
else
  bad "upgrade clobbered a customized db/Dockerfile: $(cat "$FAKE/db/Dockerfile")"
fi
if [ -z "$(pos_of db_build)" ]; then
  ok "no db rebuild when a customized, already-built db/Dockerfile was left alone"
else
  bad "db was rebuilt even though the built image already matched the on-disk Dockerfile"
fi

# ============================================================================
# CASE 2f — a synced-but-never-built db/Dockerfile on
# retry still triggers the build. Before this fix, the rebuild trigger
# (DB_DOCKERFILE_CHANGED) only tracked whether the SYNC STEP wrote a new file
# THIS run, not whether the local image was ever actually rebuilt — so a run
# that synced db/Dockerfile and then failed before reaching the build (a
# `compose pull` failure is enough) left the target file on disk with the OLD
# image still installed. On retry, the sync comparison found disk already
# equal to the target blob and skipped the checkout, so the rebuild was
# skipped too, and migrations ran against the stale image with no signal.
# Model exactly that: the target content is ALREADY on disk (as a prior
# attempt's sync would leave it) and NO build marker exists (the prior
# attempt never reached the build).
# ============================================================================
seed_prod_env
seed_db_dockerfile "$DOCKERFILE_TARGET_FOR_TESTS"
rm -f "$FAKE/.geolens-db-image-built-from"
DOCKERFILE_SYNC_TEST=1
run_upgrade ok 1.2.4
DOCKERFILE_SYNC_TEST=

if [ -n "$(pos_of db_build)" ]; then
  ok "a synced-but-unbuilt db/Dockerfile on retry still triggers the build"
else
  bad "retry with a synced-but-unbuilt Dockerfile skipped the rebuild: calls=$(tr '\n' ',' < "$WORK/calls.log")"
fi
if [ -f "$FAKE/.geolens-db-image-built-from" ] \
   && cmp -s "$FAKE/.geolens-db-image-built-from" "$FAKE/db/Dockerfile"; then
  ok "the retry's rebuild records the build marker, ending the retry loop"
else
  bad "the retry did not record a build marker matching db/Dockerfile"
fi

# ...and once the marker matches what's on disk (the retry above succeeded),
# a further run does not keep rebuilding forever.
seed_prod_env
seed_db_dockerfile "$DOCKERFILE_TARGET_FOR_TESTS"
printf '%s' "$DOCKERFILE_TARGET_FOR_TESTS" > "$FAKE/.geolens-db-image-built-from"
DOCKERFILE_SYNC_TEST=1
run_upgrade ok 1.2.4
DOCKERFILE_SYNC_TEST=

if [ -z "$(pos_of db_build)" ]; then
  ok "no perpetual rebuild once the build marker matches the on-disk Dockerfile"
else
  bad "db was rebuilt again despite the marker already matching db/Dockerfile"
fi

# ============================================================================
# CASE 2g — build succeeds, the FOLLOW-ON
# recreate fails. Before this fix the marker was written right after
# `compose build db`, before the separate `compose up --force-recreate`
# that actually makes the new image live — so a build-ok/recreate-fail run
# left a marker claiming success while the container was still on the old
# image, and a retry saw the matching marker and skipped both the rebuild
# and the recreate. The marker write now happens only after the recreate
# itself succeeds, so a failed recreate must leave NO marker, and a retry
# must attempt (and this time complete) both the rebuild and the recreate.
# ============================================================================
seed_prod_env
seed_db_dockerfile
rm -f "$FAKE/.geolens-db-image-built-from"
DOCKERFILE_SYNC_TEST=1
DB_RECREATE_MODE=fail
run_upgrade ok 1.2.4
DB_RECREATE_MODE=ok

if [ "$(cat "$WORK/code.txt")" != "0" ]; then
  ok "build ok / recreate fail aborts the upgrade (non-zero exit)"
else
  bad "build ok / recreate fail did not fail the upgrade"
fi
if [ -n "$(pos_of db_build)" ] && [ -n "$(pos_of db_recreate)" ]; then
  ok "build ok / recreate fail still attempted both the rebuild and the recreate"
else
  bad "build ok / recreate fail skipped a step: calls=$(tr '\n' ',' < "$WORK/calls.log")"
fi
if [ ! -f "$FAKE/.geolens-db-image-built-from" ]; then
  ok "a failed recreate leaves NO build marker, even though the build itself succeeded"
else
  bad "a build marker was recorded despite the recreate failing"
fi

# ...retry: the Dockerfile is still at target content on disk (nothing to
# re-sync) and, critically, still has no marker — so the retry must rebuild
# AND recreate again, not silently skip both the way the pre-fix script did.
run_upgrade ok 1.2.4
DOCKERFILE_SYNC_TEST=

if [ "$(cat "$WORK/code.txt")" = "0" ]; then
  ok "the retry (recreate now succeeding) completes the upgrade"
else
  bad "the retry did not complete: $(cat "$WORK/out.txt")"
fi
if [ -n "$(pos_of db_build)" ] && [ -n "$(pos_of db_recreate)" ]; then
  ok "the retry attempts both the rebuild and the recreate again"
else
  bad "the retry skipped a step: calls=$(tr '\n' ',' < "$WORK/calls.log")"
fi
if [ -n "$(pos_of migrate_up)" ]; then
  ok "the retry reaches migrate only after rebuild+recreate both completed"
else
  bad "the retry reached migrate without a completed rebuild/recreate"
fi
if [ -f "$FAKE/.geolens-db-image-built-from" ] \
   && cmp -s "$FAKE/.geolens-db-image-built-from" "$FAKE/db/Dockerfile"; then
  ok "the retry's successful recreate records the build marker"
else
  bad "the retry did not record a build marker matching db/Dockerfile"
fi

# ============================================================================
# CASE 3 — source-build install: instructions + exit 0, NO compose/backup calls.
# ============================================================================
cat > "$FAKE/.env" <<'ENV'
COMPOSE_FILE=docker-compose.yml
GEOLENS_VERSION=1.2.3
ENV
make_stubs ok
( env "PATH=$SHIM:$PATH" GEOLENS_REPO_URL="file:///fake" \
    DOCKER_LOG="$CALLLOG" DOCKER_MIGRATE_MODE=ok \
    sh "$FAKE/scripts/upgrade.sh" </dev/null > "$WORK/out.txt" 2>&1 )
echo $? > "$WORK/code.txt"

if [ "$(cat "$WORK/code.txt")" = "0" ]; then
  ok "source-build install exits 0 (no-op with instructions)"
else
  bad "source-build install exit=$(cat "$WORK/code.txt")"
fi
if grep -q 'source-build install' "$WORK/out.txt" && grep -q 'docker compose -f docker-compose.yml build' "$WORK/out.txt"; then
  ok "source-build install prints rebuild-from-source instructions"
else
  bad "source-build install did not print source instructions"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ ! -s "$WORK/calls.log" ]; then
  ok "source-build install makes NO compose/backup calls (safe no-op)"
else
  bad "source-build install touched the stack: $(tr '\n' ',' < "$WORK/calls.log")"
fi

# ============================================================================
# CASE 3b — a COMPOSE_FILE list (prod file + override) is a prebuilt install;
# every compose call keeps the override.
# ============================================================================
seed_prod_env
printf 'COMPOSE_FILE=docker-compose.prod.yml:override.yml:%s/abs-override.yml\nGEOLENS_VERSION=1.2.3\nPOSTGRES_USER=geolens\nPOSTGRES_DB=geolens\n' "$FAKE" > "$FAKE/.env"
printf 'services: {}\n' > "$FAKE/override.yml"
printf 'services: {}\n' > "$FAKE/abs-override.yml"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of migrate_up)" ]; then
  ok "a COMPOSE_FILE list with the prod file upgrades like a plain prod install"
else
  bad "a COMPOSE_FILE list was refused (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if grep -q "^$FAKE/override.yml\$" "$CALLLOG.files" \
   && grep -q "^$FAKE/docker-compose.prod.yml\$" "$CALLLOG.files" \
   && grep -q "^$FAKE/abs-override.yml\$" "$CALLLOG.files"; then
  ok "compose is invoked with every file in the list"
else
  bad "compose calls dropped the override: $(sort -u "$CALLLOG.files" | tr '\n' ',')"
fi

# Equivalent spellings of the prod file still classify as a prebuilt install.
FAKE_ABS="$(cd "$FAKE" && pwd)"
mkdir -p "$FAKE/overrides"
for spelling in "./docker-compose.prod.yml" "$FAKE_ABS/docker-compose.prod.yml" "overrides/../docker-compose.prod.yml"; do
  seed_prod_env
  printf 'COMPOSE_FILE=%s\nGEOLENS_VERSION=1.2.3\nPOSTGRES_USER=geolens\nPOSTGRES_DB=geolens\n' "$spelling" > "$FAKE/.env"
  run_upgrade ok 1.2.4
  if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of migrate_up)" ]; then
    ok "COMPOSE_FILE=$spelling is upgraded as a prebuilt install"
  else
    bad "COMPOSE_FILE=$spelling was not treated as the prod file (exit=$(cat "$WORK/code.txt"))"
  fi
done

# An override that gives an app service a build definition is neither install
# type: the later pull skips buildable images and the checkout would run.
seed_prod_env
printf 'COMPOSE_FILE=docker-compose.prod.yml:override.yml\nGEOLENS_VERSION=1.2.3\n' > "$FAKE/.env"
printf 'services: {}\n' > "$FAKE/override.yml"
CONFIG_OUT='services:\n  db:\n    build:\n      context: db\n  api:\n    build:\n      context: backend\n'
run_upgrade ok 1.2.4
CONFIG_OUT=
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'build or run from the checkout' "$WORK/out.txt" \
   && [ -z "$(pos_of backup)" ]; then
  ok "a COMPOSE_FILE list that makes api buildable is refused before any backup"
else
  bad "a buildable api was not refused (exit=$(cat "$WORK/code.txt"))"
fi
CONFIG_OUT='services:\n  db:\n    build:\n      context: db\n'
run_upgrade ok 1.2.4
CONFIG_OUT=
if [ "$(cat "$WORK/code.txt")" = "0" ]; then
  ok "the db service's own build definition does not block an upgrade"
else
  bad "a buildable db blocked the upgrade (exit=$(cat "$WORK/code.txt"))"
fi

CONFIG_OUT='services:\n  api:\n    volumes:\n      - type: bind\n        source: /srv/geolens/backend/app\n        target: /app/app\n'
run_upgrade ok 1.2.4
CONFIG_OUT=
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'run from the checkout' "$WORK/out.txt" \
   && [ -z "$(pos_of backup)" ]; then
  ok "a source bind mount over the app code is refused before any backup"
else
  bad "a backend/app bind mount was not refused (exit=$(cat "$WORK/code.txt"))"
fi

# A glob character in an entry is literal, not a pattern.
seed_prod_env
printf 'services: {}\n' > "$FAKE/over[1].yml"
printf 'services: {}\n' > "$FAKE/over1.yml"
printf 'COMPOSE_FILE=docker-compose.prod.yml:over[1].yml\nGEOLENS_VERSION=1.2.3\n' > "$FAKE/.env"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && grep -qF "$FAKE/over[1].yml" "$CALLLOG.files" \
   && ! grep -qF "$FAKE/over1.yml" "$CALLLOG.files"; then
  ok "a glob character in a COMPOSE_FILE entry is taken literally"
else
  bad "a glob in a COMPOSE_FILE entry was expanded: $(sort -u "$CALLLOG.files" | tr '\n' ',')"
fi
rm -f "$FAKE/over[1].yml" "$FAKE/over1.yml"

# Entries with spaces stay copy-pasteable in the recovery hints.
mkdir -p "$FAKE/my overrides"
printf 'services: {}\n' > "$FAKE/my overrides/o.yml"
seed_prod_env
printf 'COMPOSE_FILE=docker-compose.prod.yml:my overrides/o.yml\nGEOLENS_VERSION=1.2.3\n' > "$FAKE/.env"
STOP_MODE=ok MIGRATE_FAIL_ON_PURPOSE=1 run_upgrade fail 1.2.4
if grep -q -- "-f docker-compose.prod.yml -f 'my overrides/o.yml' up -d" "$WORK/out.txt"; then
  ok "recovery commands quote compose paths that contain spaces"
else
  bad "recovery commands did not quote a path with a space"
  sed 's/^/    # /' "$WORK/out.txt" | tail -15
fi
rm -rf "$FAKE/my overrides"

rm -f "$FAKE/override.yml" "$FAKE/abs-override.yml"
seed_prod_env
printf 'COMPOSE_FILE=docker-compose.prod.yml:override.yml\nGEOLENS_VERSION=1.2.3\n' > "$FAKE/.env"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'override.yml' "$WORK/out.txt" && [ -z "$(pos_of backup)" ]; then
  ok "a COMPOSE_FILE entry that does not exist is refused before any backup"
else
  bad "a missing override file was not refused (exit=$(cat "$WORK/code.txt"))"
fi

# ============================================================================
# CASE 4 — same-version target is a no-op (exit 0, no backup/pull).
# ============================================================================
seed_prod_env
run_upgrade ok 1.2.3
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of pull)" ]; then
  ok "same-version target is a clean no-op (no backup/pull)"
else
  bad "same-version target was not a clean no-op (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi

# ============================================================================
# CASE 5 — older target is refused (no downgrade).
# ============================================================================
seed_prod_env
run_upgrade ok 1.2.0
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of pull)" ]; then
  ok "older target is refused before any pull (no downgrade)"
else
  bad "older target was not refused (exit=$(cat "$WORK/code.txt"))"
fi

# ============================================================================
# CASE 6 — writer quiesce fails: abort BEFORE the backup, restart writers.
# ============================================================================
seed_prod_env
STOP_MODE=fail
run_upgrade ok 1.2.4
STOP_MODE=ok
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of backup)" ]; then
  ok "failed writer quiesce aborts BEFORE the backup (no dump under active writers)"
else
  bad "failed quiesce did not abort before backup (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi
if [ -n "$(pos_of restore_app)" ] && [ -z "$(pos_of app_up)" ]; then
  ok "failed quiesce restarts api/worker on the previous release"
else
  bad "failed quiesce did not restart api/worker: $(tr '\n' ',' < "$WORK/calls.log")"
fi
if grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env"; then
  ok "failed quiesce leaves the version pin at the installed version"
else
  bad "failed quiesce moved the version pin: $(grep GEOLENS_VERSION "$FAKE/.env")"
fi

# ============================================================================
# CASE 6b — the dump is written but reads back corrupt. Abort before
# the first irreversible step, discard the unusable artifact, restart writers.
# ============================================================================
seed_prod_env
# Clear dumps left by earlier passing cases: the filename carries a
# whole-second timestamp, so the "was it discarded?" check below would
# otherwise pass or fail depending on whether CASE 1 happened to land in the
# same second as this one.
rm -rf "$FAKE/backups/pre-upgrade"
VERIFY_MODE=fail
run_upgrade ok 1.2.4
VERIFY_MODE=ok
# The first IRREVERSIBLE step is the migrate; the pull happens earlier,
# outside the outage, and downloading images changes nothing.
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "unreadable rollback dump aborts BEFORE the migrate (nothing irreversible ran)"
else
  bad "corrupt dump did not abort before migrate (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi
if [ -z "$(find "$FAKE/backups/pre-upgrade" -name '*.dump' 2>/dev/null)" ]; then
  ok "unreadable rollback dump is discarded, not left to look like a backup"
else
  bad "corrupt dump was left on disk: $(find "$FAKE/backups/pre-upgrade" -name '*.dump')"
fi
if [ -n "$(pos_of restore_app)" ] && [ -z "$(pos_of app_up)" ]; then
  ok "failed verification restarts api/worker on the previous release (app not left down)"
else
  bad "failed verification did not restart api/worker: $(tr '\n' ',' < "$WORK/calls.log")"
fi
if grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env"; then
  ok "failed verification leaves the version pin at the installed version"
else
  bad "failed verification moved the version pin: $(grep GEOLENS_VERSION "$FAKE/.env")"
fi

# ============================================================================
# CASE 7 — a target release bundling a DIFFERENT PostgreSQL major
# is refused before ANY change (no stop, no dump, no pull), with a RUNBOOK
# pointer. A PG N volume cannot be opened by a PG N+1 server.
# ============================================================================
seed_prod_env
PG_NUM=170005 TARGET_PG=18 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ]; then
  ok "PG major mismatch refuses the upgrade (non-zero exit)"
else
  bad "PG major mismatch did NOT refuse the upgrade"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of pull)" ]; then
  ok "PG major mismatch aborts before any change (no stop/backup/pull)"
else
  bad "PG major mismatch touched the stack: $(tr '\n' ',' < "$WORK/calls.log")"
fi
if grep -q 'RUNBOOK' "$WORK/out.txt" && grep -q 'PostgreSQL 18' "$WORK/out.txt"; then
  ok "PG major mismatch points at the RUNBOOK major-upgrade procedure"
else
  bad "PG major mismatch did not print the RUNBOOK pointer"
  sed 's/^/    # /' "$WORK/out.txt"
fi
# The .env pin must NOT have moved — the operator is still on their old version.
if grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env"; then
  ok "PG major mismatch leaves GEOLENS_VERSION unchanged"
else
  bad "PG major mismatch moved the version pin: $(grep GEOLENS_VERSION "$FAKE/.env")"
fi

if awk '
  /^\*\*4\. Restore the verified PG 17 dump\./ { pg = 1 }
  pg && /^### / { exit }
  !pg { next }
  /restore\.sh.*--keep-stopped/ { restore = NR }
  /docker compose .*up -d/ {
    if (!start) {
      start = NR
      held = /--scale backup=0( |$)/ && /--scale worker=0( |$)/
    } else if (!resume) {
      resume = NR
      full = /up -d --wait$/
    }
  }
  /uncached vector tile/ { tile = NR }
  /#start-the-old-worker-last/ { jobs = NR }
  END { exit !(restore && restore < start && held && start < tile && tile < resume &&
               start < jobs && jobs < resume && full) }
' "$REPO_ROOT/../RUNBOOK.md"; then
  ok "PG 18 restore keeps workers and backups stopped through tile and job checks"
else
  bad "PG 18 restore must check tiles and jobs before starting workers and backups"
fi

# Matching majors must NOT be blocked (guard is a boundary check, not a gate).
seed_prod_env
PG_NUM=180004 TARGET_PG=18 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "matching PG major upgrades normally"
else
  bad "matching PG major was blocked (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# With DATABASE_URL_OVERRIDE set the app uses an external database,
# but the prod compose still starts the bundled `db`. Probing that stale local
# container would refuse an upgrade for an operator whose provider is already on
# the new major, so the check is skipped entirely in that mode.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://u:p@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=18 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "external database (DATABASE_URL_OVERRIDE) skips the bundled PG major check"
else
  bad "external database was blocked by the bundled check (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ -z "$(pos_of probe_pg)" ]; then
  ok "external database mode does not probe the bundled db container"
else
  bad "external database mode still probed the bundled db"
fi

# The pre-upgrade dump reads the bundled `db` container, so it is no copy of an
# external database the migration changes. Without the operator's confirmation
# that they hold their own backup, the upgrade stops before anything changes.
# Earlier cases leave PG_NUM/TARGET_PG set, so each run below names matching majors.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && [ -z "$(pos_of pull)" ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of migrate_up)" ] \
   && grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env"; then
  ok "external database without --external-db-backup-taken refuses before any change"
else
  bad "external database upgraded without a confirmed backup (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if grep -q -- '--external-db-backup-taken' "$WORK/out.txt"; then
  ok "the external-database refusal names the confirmation flag"
else
  bad "the external-database refusal does not say how to confirm"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if ! grep -q -e 'S3cretPW' -e 'managed.example.com' "$WORK/out.txt"; then
  ok "the external-database refusal does not print the database URL"
else
  bad "the external-database refusal printed the database URL"
fi

# MIGRATION_DATABASE_URL_OVERRIDE is what the migrate one-shot connects with,
# so an external migration URL needs the same confirmation even when the
# runtime URL names the bundled db.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@db:5432/geolens
GEOLENS_RUNTIME_DB_ROLE=geolens_app
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://admin:S3cretPW@managed.example.com:5432/geolens
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of migrate_up)" ]; then
  ok "an external MIGRATION_DATABASE_URL_OVERRIDE needs the backup confirmation"
else
  bad "an external migration URL upgraded without a confirmed backup (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Confirmed: the upgrade proceeds, dumps nothing from the bundled db, and never
# points the operator at a dump or a restore of a database it did not migrate.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ] \
   && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of verify_backup)" ]; then
  ok "confirmed external database upgrades without dumping the bundled db"
else
  bad "confirmed external database upgrade (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if ! grep -q -e 'restore.sh' -e 'backup OK' -e 'Pre-upgrade backup kept' "$WORK/out.txt" \
   && ! ls "$FAKE"/backups/pre-upgrade/*.dump >/dev/null 2>&1; then
  ok "confirmed external database upgrade claims no dump and prints no restore.sh rollback"
else
  bad "confirmed external database upgrade still claims a bundled-db dump"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if ! grep -q -e 'S3cretPW' -e 'managed.example.com' "$WORK/out.txt"; then
  ok "confirmed external database upgrade does not print the database URL"
else
  bad "confirmed external database upgrade printed the database URL"
fi

# A failed migration on an external database: the rollback points at the
# operator's own backup, not at a dump of the bundled db.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade fail --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'ROLLBACK' "$WORK/out.txt" \
   && ! grep -q -e 'restore.sh' -e 'data is safe in' "$WORK/out.txt"; then
  ok "external database rollback names no bundled-db dump"
else
  bad "external database rollback points at the wrong database"
  sed 's/^/    # /' "$WORK/out.txt"
fi
check_rollback_storage external

# Restarted writers make the operator's backup stale, and no dump replaces it.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
STOP_MODE=fail
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
STOP_MODE=ok
if [ "$(cat "$WORK/code.txt")" != 0 ] && grep -q 'take a new one before you retry' "$WORK/out.txt"; then
  ok "an external attempt that restarts the writers asks for a new backup"
else
  bad "an external attempt restarted the writers and left the old backup in use"
fi

# The refusal comes while the old release is still serving, so it says to
# stop the writers before the backup, with the command to do it.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if grep -q 'stop api worker' "$WORK/out.txt" && grep -qi 'point-in-time' "$WORK/out.txt"; then
  ok "the external-database refusal says to stop api/worker first or use point-in-time recovery"
else
  bad "the external-database refusal does not say to stop the writers first"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A confirmed external upgrade's closing rollback note names no dump.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && ! grep -qi 'restore the dump' "$WORK/out.txt"; then
  ok "confirmed external database rollback note does not mention a dump"
else
  bad "confirmed external database rollback note still says to restore the dump"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Compose hands the migrate service an exported override ahead of .env, so a
# shell value with nothing in .env still targets the external database.
seed_prod_env
export MIGRATION_DATABASE_URL_OVERRIDE='postgresql://admin:S3cretPW@managed.example.com:5432/geolens'
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
unset MIGRATION_DATABASE_URL_OVERRIDE
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of migrate_up)" ] && ! grep -q 'S3cretPW' "$WORK/out.txt"; then
  ok "an exported external MIGRATION_DATABASE_URL_OVERRIDE needs the backup confirmation"
else
  bad "an exported external migration URL upgraded without a confirmed backup (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ...and an exported value wins over the one in .env.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@db:5432/geolens\n' >> "$FAKE/.env"
export DATABASE_URL_OVERRIDE='postgresql://u:S3cretPW@managed.example.com:5432/geolens'
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
unset DATABASE_URL_OVERRIDE
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "an exported external DATABASE_URL_OVERRIDE outranks a bundled one in .env"
else
  bad "an exported external DATABASE_URL_OVERRIDE was ignored (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# The api migrates DATABASE_URL_OVERRIDE on boot, so a bundled migration URL
# does not make an external runtime URL safe to upgrade.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://geolens:pw@db:5432/geolens
DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of migrate_up)" ] \
   && ! grep -q -e 'S3cretPW' -e 'managed.example.com' "$WORK/out.txt"; then
  ok "an external runtime URL the api migrates on boot refuses beside a bundled migration URL"
else
  bad "the api's boot migration of an external database went unchecked (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# With boot migrations off, only the migrate step's database changes.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://geolens:pw@db:5432/geolens
DATABASE_URL_OVERRIDE=postgresql://u:S3cretPW@managed.example.com:5432/geolens
GEOLENS_API_RUN_MIGRATIONS=false
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of backup)" ] && [ -n "$(pos_of migrate_up)" ]; then
  ok "a bundled migration URL with api boot migrations off dumps and upgrades"
else
  bad "a bundled migration URL with api boot migrations off did not upgrade (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Settings strips a URL's surrounding whitespace, so a quoted trailing space
# still names the bundled database the migrate step uses.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://geolens:pw@db:5432/geolens
DATABASE_URL_OVERRIDE="postgresql://geolens:pw@db:5432/geolens "
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of backup)" ] && [ -n "$(pos_of migrate_up)" ]; then
  ok "a bundled runtime URL with a trailing space matches the bundled migration URL"
else
  bad "a trailing space in the runtime URL split one database in two (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Two external URLs naming different databases are two databases to restore.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://admin:S3cretPW@managed.example.com:5432/catalog_a
DATABASE_URL_OVERRIDE=postgresql://app:S3cretPW@managed.example.com:5432/catalog_b
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "external migration and runtime URLs naming different databases refuse"
else
  bad "two external databases were upgraded under one backup (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Two names that each carry a `#` are two unread names, not one database.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://admin:S3cretPW@managed.example.com:5432/catalog_a#archive
DATABASE_URL_OVERRIDE=postgresql://app:S3cretPW@managed.example.com:5432/catalog_b#archive
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "external URLs whose database names carry a # refuse"
else
  bad "two database names with a # were taken for one database (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A path and a database= parameter that disagree leave the database unknown,
# even when the two URLs name the same pair.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://admin:S3cretPW@managed.example.com:5432/catalog_a?database=catalog_b
DATABASE_URL_OVERRIDE=postgresql://app:S3cretPW@managed.example.com:5432/catalog_b?database=catalog_a
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "external URLs whose path and database= disagree refuse"
else
  bad "swapped path and database= names were taken for one database (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A pooler and a direct connection to the same external database are one.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://admin:S3cretPW@direct.example.com:5432/geolens
DATABASE_URL_OVERRIDE=postgresql://app:S3cretPW@pooler.example.com:6432/geolens
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of migrate_up)" ] && [ -z "$(pos_of backup)" ]; then
  ok "external URLs on different hosts naming the same database upgrade with the confirmation"
else
  bad "a pooler and a direct URL to one database were refused (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
# ...but the operator hears that the api migrates through another endpoint,
# without either URL's host, port or credentials.
if grep -q 'different hosts or ports' "$WORK/out.txt" && grep -q 'GEOLENS_API_RUN_MIGRATIONS=false' "$WORK/out.txt" \
   && ! grep -q -e 'S3cretPW' -e 'example.com' -e '5432' -e '6432' "$WORK/out.txt"; then
  ok "external URLs on different endpoints are flagged without printing either"
else
  bad "external URLs on different endpoints were not flagged, or part of a URL was printed"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Shapes whose host or port can be a piece of a credential: a password in a
# pathless URL's query, a raw `?` in a password, and a userinfo with a `/`
# whose prefix reads as host:port.
for _mig_url in \
  'postgresql://pg1.example.com?dbname=geolens&password=Marker123' \
  'postgresql://admin:4711?Marker123@pg1.example.com' \
  'postgresql://svc@example.org:27519/rest@direct.example.net/geolens'; do
  seed_prod_env
  printf 'MIGRATION_DATABASE_URL_OVERRIDE=%s\nDATABASE_URL_OVERRIDE=postgresql://app:S3cretPW@pg2.example.com/geolens\n' "$_mig_url" >> "$FAKE/.env"
  PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
  if ! grep -q -e 'Marker123' -e '4711' -e 'admin' -e '27519' -e 'example.org' -e 'example.net' \
       -e 'pg1.example.com' -e 'pg2.example.com' -e 'S3cretPW' "$WORK/out.txt"; then
    ok "no host, port or credential of either URL is printed ($_mig_url)"
  else
    bad "part of a database URL reached the output ($_mig_url)"
    sed 's/^/    # /' "$WORK/out.txt"
  fi
done

# An `@` inside a query parameter leaves the host, db, the bundled one: the
# bundled dump is taken.
seed_prod_env
printf 'DATABASE_URL_OVERRIDE=postgresql://db/geolens?user=geolens&password=Pw4x@example\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of backup)" ] && [ -n "$(pos_of migrate_up)" ]; then
  ok "a bundled URL with an @ in a query parameter is dumped as the bundled database"
else
  bad "a bundled URL with an @ in a query parameter was treated as external (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A project name the run got from its environment is gone in a new shell, so
# the rollback exports it for rm, restore.sh and up alike.
seed_prod_env
export COMPOSE_PROJECT_NAME="blue team's"
run_upgrade fail 1.2.4
unset COMPOSE_PROJECT_NAME
_export_line="$(grep -n "export COMPOSE_PROJECT_NAME='blue team'\\\\''s'" "$WORK/out.txt" | head -n 1 | cut -d: -f1)"
_rm_line="$(grep -n 'rm -sf migrate api worker backup' "$WORK/out.txt" | head -n 1 | cut -d: -f1)"
if [ -n "$_export_line" ] && [ -n "$_rm_line" ] && [ "$_export_line" -lt "$_rm_line" ] \
   && ! grep -q 'unset COMPOSE_PROJECT_NAME' "$WORK/out.txt"; then
  ok "the rollback exports the run's COMPOSE_PROJECT_NAME, quoted, before removing containers"
else
  bad "the rollback does not export the run's COMPOSE_PROJECT_NAME before rm"
  sed 's/^/    # /' "$WORK/out.txt" | tail -20
fi

# An `@` in the database name is part of the path, not of the userinfo.
seed_prod_env
sed 's/^POSTGRES_DB=.*/POSTGRES_DB=catalog@prod/' "$FAKE/.env" > "$FAKE/.env.tmp" && mv "$FAKE/.env.tmp" "$FAKE/.env"
printf 'MIGRATION_DATABASE_URL_OVERRIDE=postgresql://geolens:Pw4x@db:5432/catalog@prod\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of backup)" ] && [ -n "$(pos_of migrate_up)" ]; then
  ok "a bundled database name with an @ is dumped as the bundled database"
else
  bad "a bundled database name with an @ was read as another database (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# An exported empty project name is not an unset one: Compose then ignores the
# name in .env, so the rollback exports the empty value rather than unsetting.
seed_prod_env
printf 'COMPOSE_PROJECT_NAME=green\n' >> "$FAKE/.env"
export COMPOSE_PROJECT_NAME=
run_upgrade fail 1.2.4
unset COMPOSE_PROJECT_NAME
if grep -qx "     export COMPOSE_PROJECT_NAME=''" "$WORK/out.txt" && ! grep -q 'unset COMPOSE_PROJECT_NAME' "$WORK/out.txt"; then
  ok "a rollback from a run with an empty project name exports it empty"
else
  bad "a rollback from a run with an empty project name did not export it empty"
  sed 's/^/    # /' "$WORK/out.txt" | grep COMPOSE_PROJECT_NAME
fi

# SQLAlchemy keeps a `#` in the database name, so this is not POSTGRES_DB.
seed_prod_env
sed 's/^POSTGRES_DB=.*/POSTGRES_DB=catalog@prod/' "$FAKE/.env" > "$FAKE/.env.tmp" && mv "$FAKE/.env.tmp" "$FAKE/.env"
printf 'DATABASE_URL_OVERRIDE=postgresql://operator@db/catalog@prod#archive\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of migrate_up)" ] \
   && grep -q -- '--external-db-backup-taken' "$WORK/out.txt"; then
  ok "a database name with a # is not dumped as the bundled database"
else
  bad "a database name with a # was dumped as POSTGRES_DB (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# SQLAlchemy drops an empty fragment, so `postgres#` migrates `postgres`; a
# database name with a `#` is never taken for POSTGRES_DB.
seed_prod_env
sed "s/^POSTGRES_DB=.*/POSTGRES_DB='postgres#'/" "$FAKE/.env" > "$FAKE/.env.tmp" && mv "$FAKE/.env.tmp" "$FAKE/.env"
printf "DATABASE_URL_OVERRIDE='postgresql://operator@db/postgres#'\n" >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of migrate_up)" ] \
   && grep -q -- '--external-db-backup-taken' "$WORK/out.txt"; then
  ok "a database name ending in # asks for the external backup"
else
  bad "a database name ending in # was dumped as POSTGRES_DB (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A `latest` pin names the new release after the pull, so the rollback pins the
# exact version the running api image reports.
seed_prod_env
sed 's/^GEOLENS_VERSION=.*/GEOLENS_VERSION=latest/' "$FAKE/.env" > "$FAKE/.env.tmp" && mv "$FAKE/.env.tmp" "$FAKE/.env"
API_LABEL=1.2.0
run_upgrade fail 1.2.4
if grep -q 'GEOLENS_VERSION=1.2.0$' "$WORK/out.txt" \
   && grep -q 'refs/tags/v1.2.0:refs/tags/v1.2.0$' "$WORK/git.log.args" \
   && [ ! -s "$CALLLOG.restore" ] \
   && [ "$(cat "$CALLLOG.tags")" = "tag sha256:img-api registry.example:5000/geolens/geolens-api:1.2.0
tag sha256:img-api registry.example:5000/geolens/geolens-api:1.2.0" ]; then
  ok "a rollback from a latest pin names the release the running api reports"
else
  bad "a rollback from a latest pin did not name the running release"
  sed 's/^/    # /' "$WORK/out.txt" | tail -20
fi

# api and worker share the geolens-api repository: a worker image from another
# release is not tagged over the api's.
WORKER_LABEL=1.1.0
run_upgrade fail 1.2.4
if [ "$(cat "$CALLLOG.tags")" = "tag sha256:img-api registry.example:5000/geolens/geolens-api:1.2.0" ] \
   && grep -q 'Not tagging the running worker image' "$WORK/out.txt"; then
  ok "a worker image from another release is not tagged over the api's"
else
  bad "the worker image was tagged over the api's"
  cat "$CALLLOG.tags"
fi
WORKER_LABEL=

# A name that already points at another image is left alone.
TAGGED_IMAGE_ID=sha256:someone-elses
run_upgrade fail 1.2.4
if [ ! -s "$CALLLOG.tags" ] && grep -q 'Not tagging the running api image' "$WORK/out.txt"; then
  ok "a release tag that already names another image is not retagged"
else
  bad "an existing release tag was overwritten"
  cat "$CALLLOG.tags"
fi
TAGGED_IMAGE_ID=

# An image referenced by id or digest has no repository to tag under.
CONFIG_IMAGE=sha256:0123456789abcdef
run_upgrade fail 1.2.4
if [ ! -s "$CALLLOG.tags" ] && grep -q 'Not tagging the running api image' "$WORK/out.txt"; then
  ok "an image referenced by id is not tagged"
else
  bad "an image referenced by id got a junk tag"
  cat "$CALLLOG.tags"
fi
CONFIG_IMAGE=

# A version typed at the prompt is accepted, with or without a leading v.
API_LABEL=
printf 'v1.2.0\n' > "$WORK/typed-tty"
UPGRADE_TTY="$WORK/typed-tty"
API_RUNNING=1
run_upgrade fail 1.2.4
if grep -q 'GEOLENS_VERSION=1.2.0$' "$WORK/out.txt" && [ ! -s "$CALLLOG.restore" ] \
   && [ ! -s "$CALLLOG.tags" ]; then
  ok "a version typed at the prompt is used for the rollback"
else
  bad "a typed version was not used for the rollback"
  sed 's/^/    # /' "$WORK/out.txt" | tail -20
fi
# A typed value that is not a release version is refused before any change.
printf '1.2.3 oops\n' > "$WORK/typed-tty"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of pull)" ]; then
  ok "a typed value that is not a release version is refused"
else
  bad "a malformed typed version was accepted"
fi
UPGRADE_TTY=
API_RUNNING=

# With no readable release and no terminal, nothing changes.
API_LABEL=
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of pull)" ] \
   && grep -q 'no exact version to roll back to' "$WORK/out.txt"; then
  ok "a latest pin with an unreadable running release refuses before changing anything"
else
  bad "a latest pin with an unreadable release went ahead"
  sed 's/^/    # /' "$WORK/out.txt" | tail -20
fi

# With a runtime role the api entrypoint refuses to migrate, so only the
# migrate step's database changes.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://geolens:pw@db:5432/geolens
DATABASE_URL_OVERRIDE=postgresql://geolens_app:S3cretPW@managed.example.com:5432/geolens
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of backup)" ] && [ -n "$(pos_of migrate_up)" ]; then
  ok "a runtime role leaves the api's URL out of the two-database check"
else
  bad "a runtime role install was refused over the api's URL (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# An external migrate URL beside no runtime URL: the api migrates the bundled
# default on boot, which the confirmed external backup does not cover.
seed_prod_env
printf 'MIGRATION_DATABASE_URL_OVERRIDE=postgresql://admin:S3cretPW@managed.example.com:5432/geolens\n' >> "$FAKE/.env"
PG_NUM=170005 TARGET_PG=17 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "an external migration URL with the api migrating the bundled db refuses"
else
  bad "an external migration URL upgraded while the api migrates the bundled db (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# The dump covers POSTGRES_DB only; another database on the bundled server is
# no more covered by it than an external one.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@db:5432/otherdb
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of migrate_up)" ] && grep -q -- '--external-db-backup-taken' "$WORK/out.txt"; then
  ok "a bundled-host URL naming another database needs the backup confirmation"
else
  bad "a bundled-host URL naming another database was dumped as POSTGRES_DB (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A driver reads the database from a database= query parameter too.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@db:5432/geolens?database=otherdb
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "a database= query parameter naming another database needs the backup confirmation"
else
  bad "a database= query parameter was ignored (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# The bundled runtime-role URL still names the bundled db, so the dump is a
# real backup and no confirmation is asked for.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@db:5432/geolens
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=17 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of backup)" ] \
   && [ -n "$(pos_of app_up)" ]; then
  ok "bundled runtime-role mode still dumps the bundled db without a confirmation"
else
  bad "bundled runtime-role mode was treated as external (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# The single-tenant runtime role ALSO uses DATABASE_URL_OVERRIDE, but its
# database is still the bundled volume. It must not inherit the external-DB
# exemption and accidentally cross a PostgreSQL major.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@db:5432/geolens
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=18 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -n "$(pos_of probe_pg)" ]; then
  ok "bundled runtime-role mode keeps the PostgreSQL major guard"
else
  bad "bundled runtime-role mode was misclassified as external (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# libpq also supports a query-string-only host when the URL authority has
# credentials but no hostname. Settings accepts this exact shape, so upgrade
# classification must resolve host=db before applying the external-DB bypass.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@/geolens?host=db
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=18 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -n "$(pos_of probe_pg)" ]; then
  ok "query-host bundled runtime mode keeps the PostgreSQL major guard"
else
  bad "query-host bundled runtime mode was misclassified as external (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Query ordering and percent-encoding do not change the host Settings sees.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@/geolens?sslmode=disable&host=%64%62&port=5432
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=18 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -n "$(pos_of probe_pg)" ]; then
  ok "normalized query-host bundled mode keeps the PostgreSQL major guard"
else
  bad "normalized query-host bundled mode bypassed the major guard (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A non-db query host remains managed/external and must retain the bypass.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@/geolens?host=managed.example.com
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=18 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "query-host managed runtime mode skips the bundled PostgreSQL major check"
else
  bad "query-host managed runtime mode was blocked by the bundled check (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ -z "$(pos_of probe_pg)" ]; then
  ok "query-host managed runtime mode does not probe bundled db"
else
  bad "query-host managed runtime mode still probed bundled db"
fi

# A managed database can use the dedicated runtime role too.
# The hostname, not merely the role flag, distinguishes that path from the
# bundled `db` service; a stale local db container must not block its upgrade.
seed_prod_env
cat >> "$FAKE/.env" <<'ENV'
DATABASE_URL_OVERRIDE=postgresql://geolens_app:runtime@managed.example.com:5432/geolens
GEOLENS_RUNTIME_DB_ROLE=geolens_app
ENV
PG_NUM=170005 TARGET_PG=18 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "managed runtime-role mode skips the bundled PostgreSQL major check"
else
  bad "managed runtime-role mode was blocked by the bundled check (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ -z "$(pos_of probe_pg)" ]; then
  ok "managed runtime-role mode does not probe the bundled db container"
else
  bad "managed runtime-role mode still probed the bundled db"
fi

# Fail-open: an unreadable server version (a bundled db that cannot be reached)
# must NOT block an otherwise valid upgrade. Guards the `set -eu` edge where an
# empty probe could abort the script outright.
seed_prod_env
PG_NUM=none TARGET_PG=18 run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "unreadable server version fails open (upgrade proceeds)"
else
  bad "unreadable server version blocked the upgrade (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 8 — wait_for_healthy: a service still `(health: starting)`
# at budget end passes ONLY while inside its healthcheck's full tolerance:
# start_period + timeout + retries x (interval + timeout). The prod backup service
# declares start_period 10m for its first pg_dump — far beyond the 90s
# budget — so it must warn and succeed, not fail the upgrade.
# (sleep is stubbed, so the 18 x 5s poll loop runs instantly.)
# HC tuple format: "<start_period> <interval> <timeout> <retries> <live_status>".
# ============================================================================
# StartedAt and the health check must share a clock. Even with sleep stubbed,
# setup and polling can take longer than the five-second tolerance margin.
cat > "$SHIM/date" <<'SH'
#!/bin/sh
[ "$*" = "-u +%s" ] && { echo 1767225600; exit 0; }
exec /bin/date "$@"
SH
chmod +x "$SHIM/date"

seed_prod_env
PS_STATUS='backup|running|starting|0|False'
HC_BACKUP='600 30 5 3 starting'   # tolerance 600 + 5 + 3x35 = 710s > container age
STARTED_BACKUP="$(iso_ago 95)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "still-starting service INSIDE its healthcheck tolerance converges (upgrade succeeds)"
else
  bad "in-tolerance service failed the wait (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if grep -q "within their healthcheck's tolerance" "$WORK/out.txt"; then
  ok "converging services are surfaced with the tolerance warning"
else
  bad "no tolerance warning was printed for the converging service"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# start_period alone is NOT the boundary. After it ends,
# failing probes only accumulate toward `retries` consecutive failures, and
# the service honestly stays `starting` until the streak is exhausted. The
# prod frontend (start_period 15s, interval 30s, timeout 10s, retries 3) can
# legitimately report `starting` at the 90s budget with only two post-grace
# failures — tolerance 15 + 10 + 3x40 = 145s > its 95s age — and must PASS
# the wait, even though its bare start_period (15s) is far below both.
seed_prod_env
PS_STATUS='frontend|running|starting|0|False'
HC_FRONTEND='15 30 10 3 starting'
STARTED_FRONTEND="$(iso_ago 95)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "service past start_period but inside its retry tolerance PASSES (Codex P2)"
else
  bad "mid-retry-streak service was failed prematurely (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A restart-policy service that crashed and
# restarted mid-wait is seconds old with a freshly reset health clock. Its
# tolerance (40s) is far below the 90s budget, but its AGE (5s) is inside
# start_period — comparing tolerance against the spent budget would fail an
# upgrade that is actually recovering. Age must win: this PASSES.
seed_prod_env
PS_STATUS='backup|running|starting|0|False'
HC_BACKUP='10 5 5 3 starting'
STARTED_BACKUP="$(iso_ago 5)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "service restarted mid-wait (young age, small tolerance) PASSES (Codex P2 round 2)"
else
  bad "freshly restarted service was classified overdue (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Grace is judged by probe START time, so a probe
# launched just inside start_period can run `timeout` past the boundary
# before the counted retry cycles begin — the worst-case verdict lands at
# start_period + timeout + retries x (interval + timeout), one `timeout`
# later than the start_period + retries bound. A container aged inside that
# final `timeout` margin (140s: past the 135s bound for 15/30/10/3, inside
# the true 145s bound) was previously misclassified overdue and must PASS.
seed_prod_env
PS_STATUS='frontend|running|starting|0|False'
HC_FRONTEND='15 30 10 3 starting'
STARTED_FRONTEND="$(iso_ago 140)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "service inside the in-flight-probe timeout margin PASSES (Codex P2 round 3)"
else
  bad "service in the final timeout margin was classified overdue (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 9 — a service whose container AGE is past its FULL
# tolerance (start_period + timeout + retries x (interval + timeout)) and still
# `(health: starting)` has outlived every verdict Docker could still be
# working on. It must FAIL the wait, not ride the converging branch — this
# was the untested hole where a broken healthcheck passed the upgrade.
# ============================================================================
seed_prod_env
PS_STATUS='backup|running|starting|0|False'
HC_BACKUP='10 5 5 3 starting'   # tolerance 10 + 5 + 3x10 = 45s, well under the 120s age
STARTED_BACKUP="$(iso_ago 120)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ]; then
  ok "service stuck past its healthcheck tolerance FAILS the wait (upgrade exits non-zero)"
else
  bad "stuck service passed the wait (exit=0)"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if grep -q 'these services are not converging' "$WORK/out.txt" \
   && grep -q 'ended at 45s' "$WORK/out.txt"; then
  ok "failure names the overdue service with its computed tolerance"
else
  bad "overdue-service diagnostic missing from the output"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if grep -q 'ROLLBACK' "$WORK/out.txt"; then
  ok "stuck service failure prints the rollback recipe"
else
  bad "stuck service failure did not print the rollback recipe"
fi
# The automatic restore stops at the migrate boundary. Once
# migrations have committed and the pin has moved, starting the PREVIOUS
# release's containers on top of the new schema is not a rollback — restoring
# the dump and then re-pinning is, and that stays the operator's call.
if [ -z "$(pos_of restore_app)" ]; then
  ok "a health-gate failure does not put old containers back on a migrated schema"
else
  bad "the previous release was restarted after migrations had committed"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Mixed: one straggler within its tolerance, one past it — the overdue one
# must still fail the wait (no blanket pass because A converging service
# exists).
seed_prod_env
PS_STATUS='backup|running|starting|0|False
api|running|starting|0|False'
HC_BACKUP='600 30 5 3 starting'
STARTED_BACKUP="$(iso_ago 120)"
HC_API='10 5 5 3 starting'
STARTED_API="$(iso_ago 120)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'api: still (health: starting)' "$WORK/out.txt"; then
  ok "mixed stragglers: the overdue service fails the wait even beside a converging one"
else
  bad "mixed stragglers did not fail on the overdue service (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
HC_API=""
STARTED_API=""

# Unreadable healthcheck config fails OPEN (converging), matching the
# script's other best-effort probes — a docker inspect hiccup must not tell
# the operator to roll back a stack that is coming up fine.
seed_prod_env
PS_STATUS='backup|running|starting|0|False'
HC_BACKUP=""
STARTED_BACKUP="$(iso_ago 120)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && grep -q "within their healthcheck's tolerance" "$WORK/out.txt"; then
  ok "unreadable healthcheck config fails open (still-starting service treated as converging)"
else
  bad "unreadable healthcheck config blocked the upgrade (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Unparseable StartedAt also fails OPEN: without a
# trustworthy age, classifying the service overdue could fail a recovering
# stack — same best-effort posture as unreadable healthcheck config.
seed_prod_env
PS_STATUS='backup|running|starting|0|False'
HC_BACKUP='10 5 5 3 starting'
STARTED_BACKUP='garbage-not-a-timestamp'
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && grep -q "within their healthcheck's tolerance" "$WORK/out.txt"; then
  ok "unparseable StartedAt fails open (no age, service treated as converging)"
else
  bad "unparseable StartedAt blocked the upgrade (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# The `remaining` table is a snapshot — a probe can
# complete between the stack snapshot and the per-service inspect and flip
# the container out of `starting`. The tolerance math must yield to the LIVE
# status read in the same inspect.
#
# Flip to (unhealthy): Docker has ruled; the service must FAIL even though
# its age (5s) is comfortably inside its tolerance — age math must not
# overrule a verdict.
seed_prod_env
PS_STATUS='backup|running|starting|0|False'
HC_BACKUP='10 5 5 3 unhealthy'
STARTED_BACKUP="$(iso_ago 5)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'is (unhealthy) on inspection' "$WORK/out.txt"; then
  ok "service that flipped to (unhealthy) after the snapshot FAILS the wait (Codex P2 round 4)"
else
  bad "raced-to-unhealthy service was not failed (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Flip to (healthy): converged; the service must PASS even though its age
# (120s) is far past its 45s tolerance — the verdict wins in both directions.
seed_prod_env
PS_STATUS='backup|running|starting|0|False'
HC_BACKUP='10 5 5 3 healthy'
STARTED_BACKUP="$(iso_ago 120)"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of app_up)" ]; then
  ok "service that flipped to (healthy) after the snapshot PASSES the wait (Codex P2 round 4)"
else
  bad "raced-to-healthy service was failed by stale tolerance math (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 10 — an (unhealthy) service at budget end takes the broken
# branch and fails the wait (previously untested — the stub always answered
# an empty, instantly-healthy stack).
# ============================================================================
seed_prod_env
PS_STATUS='api|running|unhealthy|0|False'
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'timed out after 90s waiting for services' "$WORK/out.txt"; then
  ok "(unhealthy) service at budget end fails the wait with the timeout diagnostic"
else
  bad "(unhealthy) service did not fail the wait (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
PS_STATUS=""
HC_BACKUP=""
HC_FRONTEND=""
STARTED_BACKUP=""
STARTED_FRONTEND=""
rm -f "$SHIM/date"

# ============================================================================
# CASE 11 — the db-image-staleness probe
# (`compose ps -q db` / `docker inspect --format '{{.Image}}'` / `docker
# image inspect --format '{{.Id}}'`) had no `|| printf ''` guard on any of
# its three lookups, so any of them returning nonzero under `set -eu`
# aborted the WHOLE upgrade — contradicting the "fails open" comment right
# above that block in upgrade.sh. None of CASE 1-10 above ever drive
# DB_IMAGE_TAG non-empty, so this is the first coverage of that block at
# all.
# ============================================================================
# Reset ALL five staleness-probe knobs before every scenario below (not
# just the ones a given test happened to set) — a stray leftover value
# from an earlier scenario silently changing which branch the NEXT one
# takes is exactly the kind of bug this suite exists to catch.
reset_db_image_probe() {
  DB_IMAGE_TAG=""
  DB_PS_FAIL=0
  DB_RUNNING_IMAGE_ID=""
  DB_BUILT_IMAGE_ID=""
  DB_BUILT_IMAGE_MISSING=0
}

reset_db_image_probe
seed_prod_env
DB_IMAGE_TAG="geolens-db:local"
DB_RUNNING_IMAGE_ID="sha256:running123"
DB_BUILT_IMAGE_MISSING=1
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] \
   && grep -qF "was not found locally (pruned?)" "$WORK/out.txt" \
   && [ -n "$(pos_of db_build)" ]; then
  ok "a pruned local db image forces a rebuild instead of aborting the upgrade"
else
  bad "pruned local db image did not force a rebuild (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

reset_db_image_probe
seed_prod_env
DB_IMAGE_TAG="geolens-db:local"
DB_PS_FAIL=1
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -z "$(pos_of db_build)" ]; then
  ok "the db container vanishing during the staleness probe does not abort the upgrade"
else
  bad "a vanished db container aborted the upgrade or forced a spurious rebuild (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

reset_db_image_probe
seed_prod_env
DB_IMAGE_TAG="geolens-db:local"
DB_BUILT_IMAGE_ID="sha256:built123"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -z "$(pos_of db_build)" ]; then
  ok "an unreadable running-container image id fails open (no forced rebuild)"
else
  bad "an unreadable running image id aborted the upgrade or forced a spurious rebuild (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

reset_db_image_probe
seed_prod_env
DB_IMAGE_TAG="geolens-db:local"
DB_RUNNING_IMAGE_ID="sha256:running123"
DB_BUILT_IMAGE_ID="sha256:built456"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] \
   && grep -qF "does not match the locally built db image" "$WORK/out.txt" \
   && [ -n "$(pos_of db_build)" ]; then
  ok "a genuine running-vs-built image mismatch still forces a rebuild"
else
  bad "a genuine image mismatch did not force a rebuild (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

reset_db_image_probe
seed_prod_env
DB_IMAGE_TAG="geolens-db:local"
DB_RUNNING_IMAGE_ID="sha256:same789"
DB_BUILT_IMAGE_ID="sha256:same789"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -z "$(pos_of db_build)" ]; then
  ok "matching running/built image ids skip the rebuild"
else
  bad "matching image ids incorrectly forced a rebuild (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
reset_db_image_probe

# ============================================================================
# A successful launch does not prove that migrations have finished.
# ============================================================================
seed_prod_env
MIGRATE_CID_MISSING=1
run_upgrade ok 1.2.4
MIGRATE_CID_MISSING=0

if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -qF "Could not find the migrate one-shot container" "$WORK/out.txt"; then
  ok "an empty migrate_cid after a successful compose up fails the upgrade loudly"
else
  bad "an empty migrate_cid did not fail the upgrade (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ -z "$(pos_of app_up)" ]; then
  ok "the NEW app is never brought up when the migrate container could not be found"
else
  bad "the new app was brought up despite the missing migrate container: calls=$(tr '\n' ',' < "$WORK/calls.log")"
fi
if [ -z "$(pos_of restore_app)" ] && grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env"; then
  ok "a missing migrate ID leaves the previous writers stopped and pin intact"
else
  bad "a missing migrate ID let writers restart or moved the pin"
fi

for result in launch-error ambiguous ps-error disconnected empty partial invalid interrupted; do
  seed_prod_env
  run_upgrade "$result" 1.2.4
  if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -n "$(pos_of migrate_up)" ] \
     && [ -z "$(pos_of app_up)$(pos_of restore_app)" ] && [ ! -s "$CALLLOG.readiness" ] \
     && grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env" \
     && grep -Fq 'docker ps -a --format' "$WORK/out.txt" \
     && grep -q '^Compose project: example$' "$WORK/out.txt" \
     && ! grep -q 'rm -sf migrate\|scripts/restore.sh' "$WORK/out.txt"; then
    ok "$result leaves both releases stopped and prints only read-only migration checks"
  else
    bad "$result did not protect the migration or explain how to check the project"
  fi
  (RETRY=1 run_upgrade ok 1.2.4)
  if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -d "$BK/in-progress" ] && [ -f "$record" ] \
     && [ -z "$(pos_of migrate_up)$(pos_of stop_app)$(pos_of restore_app)$(pos_of app_up)" ]; then
    ok "$result blocks another upgrade until the operator confirms migration exit"
  else
    bad "$result let a second upgrade race the first"
  fi
done

# ============================================================================
# The pre-upgrade dump holds password hashes and encrypted credentials: the
# backup directory is 0700 and the dump 0600 under the usual umask 022, and a
# directory an earlier upgrade left at 0755 is tightened.
# ============================================================================
seed_prod_env
BK="$FAKE/backups/pre-upgrade"
rm -rf "$FAKE/backups"
mkdir -p "$BK"
chmod 755 "$BK"
(umask 022; run_upgrade ok 1.2.4)
dump="$(ls "$BK"/*.dump 2>/dev/null | head -n 1)"
if [ -n "$dump" ] \
   && [ "$(ls -ld "$BK" | cut -c1-10)" = "drwx------" ] \
   && [ "$(ls -l "$dump" | cut -c1-10)" = "-rw-------" ]; then
  ok "pre-upgrade backup dir is 0700 and the dump 0600, tightening a looser existing dir"
else
  bad "backup perms wrong: dir=$(ls -ld "$BK" | cut -c1-10) dump=$(ls -l "$dump" 2>/dev/null | cut -c1-10)"
fi
if grep -qF "tightening" "$WORK/out.txt"; then
  ok "tightening an existing looser backup dir is announced"
else
  bad "no tightening notice for a 0755 backup dir"
fi

# A symlinked backup dir is refused before anything is stopped, so a plain
# chmod can't be steered at the link's target.
seed_prod_env
rm -rf "$FAKE/backups"
mkdir -p "$FAKE/backups" "$WORK/elsewhere"
chmod 755 "$WORK/elsewhere"
ln -s "$WORK/elsewhere" "$FAKE/backups/pre-upgrade"
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -qF "is a symlink" "$WORK/out.txt" \
   && [ -z "$(pos_of stop_app)" ] \
   && [ "$(ls -ld "$WORK/elsewhere" | cut -c1-10)" = "drwxr-xr-x" ]; then
  ok "a symlinked backup dir is refused before the app is stopped, target untouched"
else
  bad "symlinked backup dir not refused cleanly (exit=$(cat "$WORK/code.txt"))"
fi
rm -rf "$FAKE/backups"

# A dump name planted before the run (it is predictable to the second) is
# refused before anything is stopped, so the dump can't follow a symlink.
seed_prod_env
rm -rf "$FAKE/backups"
mkdir -p "$FAKE/backups/pre-upgrade"
printf 'keep\n' > "$WORK/planted-target"
cat > "$SHIM/date" <<'SH'
#!/bin/sh
[ "$1" = "+%Y%m%d_%H%M%S" ] && { echo 20261126_120000; exit 0; }
exec /bin/date "$@"
SH
chmod +x "$SHIM/date"
ln -s "$WORK/planted-target" "$FAKE/backups/pre-upgrade/geolens_pre_1.2.3_to_1.2.4_20261126_120000.dump"
run_upgrade ok 1.2.4
rm -f "$SHIM/date"
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -qF "already exists" "$WORK/out.txt" \
   && [ -z "$(pos_of stop_app)" ] \
   && [ "$(cat "$WORK/planted-target")" = "keep" ]; then
  ok "a planted dump name is refused before the app is stopped, target untouched"
else
  bad "planted dump name not refused cleanly (exit=$(cat "$WORK/code.txt"))"
fi
rm -rf "$FAKE/backups" "$WORK/planted-target"

# ============================================================================
# CASE 13 — in a git checkout, a release tag that can't be fetched stops the
# upgrade before anything changes; --keep-current-files accepts the old files.
# ============================================================================
seed_prod_env
FETCH_FAIL=1
run_upgrade ok 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -qF -- "--keep-current-files" "$WORK/out.txt" \
   && [ -z "$(pos_of pull)" ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of migrate_up)" ] \
   && [ -z "$(pos_of app_up)" ] \
   && grep -q '^GEOLENS_VERSION=1.2.3$' "$FAKE/.env"; then
  ok "an unfetchable release tag stops the upgrade before pull, stop and migrate"
else
  bad "unfetchable tag did not stop cleanly (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi
if ! grep -q '^checkout$' "$WORK/git.log" && ! grep -q -- '--tags' "$WORK/git.log.args"; then
  ok "an unfetchable release tag checks nothing out and never fetches all tags"
else
  bad "checkout ran although the tag fetch failed"
fi
( cd "$FAKE/scripts" && env "PATH=$SHIM:$PATH" DOCKER_LOG="$CALLLOG" ./upgrade.sh --help ) > "$WORK/help.txt" 2>&1
if grep -qF -- "--keep-current-files" "$WORK/help.txt" && ! grep -qi "sed:" "$WORK/help.txt"; then
  ok "--help prints the usage text from the scripts directory"
else
  bad "--help failed: $(cat "$WORK/help.txt")"
fi
mv "$FAKE/.env" "$WORK/env.saved"
( cd "$FAKE/scripts" && env "PATH=$SHIM:$PATH" DOCKER_LOG="$CALLLOG" ./upgrade.sh --help ) > "$WORK/help-noenv.txt" 2>&1
help_noenv_code=$?
mv "$WORK/env.saved" "$FAKE/.env"
if [ "$help_noenv_code" = "0" ] && grep -qF -- "--keep-current-files" "$WORK/help-noenv.txt"; then
  ok "--help works before an install has written .env"
else
  bad "--help without .env failed (exit=$help_noenv_code): $(cat "$WORK/help-noenv.txt")"
fi
seed_prod_env
run_upgrade ok --keep-current-files 1.2.4
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of migrate_up)" ] \
   && grep -q '^GEOLENS_VERSION=1.2.4$' "$FAKE/.env"; then
  ok "--keep-current-files upgrades with the current files when the tag can't be fetched"
else
  bad "--keep-current-files did not proceed (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi
FETCH_FAIL=

# A target tag already cached locally still answers the PostgreSQL major check
# when the fetch fails, so --keep-current-files cannot cross a major.
seed_prod_env
FETCH_FAIL=1 PG_NUM=170005 TARGET_PG=18 run_upgrade ok --keep-current-files 1.2.4
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'PostgreSQL 18' "$WORK/out.txt" \
   && [ -z "$(pos_of pull)" ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of backup)" ] && [ -z "$(pos_of migrate_up)" ]; then
  ok "a locally cached target tag still refuses a PostgreSQL major change when the fetch fails"
else
  bad "major mismatch slipped past a failed fetch (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi

# An install on an external database may remove db, put it in an inactive
# profile or leave it active.
FETCH_FAIL=
for marker in missing stale current; do
  seed_prod_env
  seed_db_dockerfile
  case "$marker" in
    missing) rm -f "$FAKE/.geolens-db-image-built-from" ;;
    stale) cp "$FAKE/db/Dockerfile" "$FAKE/.geolens-db-image-built-from" ;;
    current) printf '%s' "$DOCKERFILE_TARGET_FOR_TESTS" > "$FAKE/.geolens-db-image-built-from" ;;
  esac
  if [ "$marker" = stale ]; then
    export DATABASE_URL_OVERRIDE=postgresql://catalog.invalid/geolens
  else
    printf '%s\n' 'DATABASE_URL_OVERRIDE=postgresql://catalog.invalid/geolens' >> "$FAKE/.env"
  fi
  DB_SERVICE=absent DOCKERFILE_SYNC_TEST=1 run_upgrade ok --external-db-backup-taken 1.2.4
  unset DATABASE_URL_OVERRIDE
  if [ "$(cat "$WORK/code.txt")" = 0 ] && [ -n "$(pos_of app_up)" ] \
     && [ -n "$(pos_of migrate_up)" ] && [ -z "$(pos_of unexpected_db)" ] \
     && [ -z "$(pos_of backup)" ]; then
    ok "external upgrade without db leaves it alone ($marker build marker)"
  else
    bad "external upgrade without db targeted it or failed ($marker build marker, exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
  fi
done

seed_prod_env
seed_db_dockerfile
rm -f "$FAKE/.geolens-db-image-built-from"
printf '%s\n' 'DATABASE_URL_OVERRIDE=postgresql://catalog.invalid/geolens' >> "$FAKE/.env"
DB_SERVICE=unreadable DOCKERFILE_SYNC_TEST=1 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" != 0 ] && [ -z "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of db_build)" ] && [ -z "$(pos_of migrate_up)" ] \
   && grep -q 'Could not list the active Compose services' "$WORK/out.txt"; then
  ok "an unreadable service list stops an external upgrade before downtime"
else
  bad "external upgrade continued without the active service list"
fi

seed_prod_env
seed_db_dockerfile
rm -f "$FAKE/.geolens-db-image-built-from"
printf '%s\n' 'DATABASE_URL_OVERRIDE=postgresql://catalog.invalid/geolens' >> "$FAKE/.env"
DB_SERVICE=present DOCKERFILE_SYNC_TEST=1 run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = 0 ] && [ -n "$(pos_of db_build)" ] \
   && [ -n "$(pos_of db_recreate)" ] && [ -z "$(pos_of backup)" ]; then
  ok "an active db still gets image updates with an external database"
else
  bad "external upgrade skipped a required image update for the active db"
fi

# A db container left from before the cutover can run an older image. The config
# matches here, so only the image comparison could ask for a rebuild.
seed_prod_env
seed_db_dockerfile "$DOCKERFILE_TARGET_FOR_TESTS"
printf '%s' "$DOCKERFILE_TARGET_FOR_TESTS" > "$FAKE/.geolens-db-image-built-from"
printf '%s\n' 'DATABASE_URL_OVERRIDE=postgresql://catalog.invalid/geolens' >> "$FAKE/.env"
DB_SERVICE=absent DOCKERFILE_SYNC_TEST=1 DB_RUNNING_CONF='temp_file_limit = 4GB' \
  DB_IMAGE_TAG=geolens-db:local DB_RUNNING_IMAGE_ID=sha256:old DB_BUILT_IMAGE_ID=sha256:new \
  run_upgrade ok --external-db-backup-taken 1.2.4
if [ "$(cat "$WORK/code.txt")" = 0 ] && [ -n "$(pos_of app_up)" ] \
   && [ -z "$(pos_of unexpected_db)" ]; then
  ok "external upgrade without db ignores the image of a leftover db container"
else
  bad "a leftover db container made an external upgrade rebuild db (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
fi
DB_IMAGE_TAG='' DB_RUNNING_IMAGE_ID='' DB_BUILT_IMAGE_ID=''

# The advice for edited db files must not tell the operator to start a db that
# the install leaves out.
for service in absent present; do
  seed_prod_env "temp_file_limit = 9GB"
  seed_db_dockerfile 'FROM example.invalid/custom-postgis:17
'
  printf '%s\n' 'DATABASE_URL_OVERRIDE=postgresql://catalog.invalid/geolens' >> "$FAKE/.env"
  DB_SERVICE=$service DOCKERFILE_SYNC_TEST=1 run_upgrade ok --external-db-backup-taken 1.2.4
  kept="$(grep -c 'keeping your version' "$WORK/out.txt")"
  advised="$(grep -c "docker compose up -d --force-recreate db'" "$WORK/out.txt")"
  case "$service" in absent) expected=0 ;; *) expected=2 ;; esac
  if [ "$(cat "$WORK/code.txt")" = 0 ] && [ "$kept" = 2 ] && [ "$advised" = "$expected" ]; then
    ok "edited db files get the recreate command only for an active db ($service)"
  else
    bad "wrong advice for edited db files ($service, exit=$(cat "$WORK/code.txt"), kept=$kept, advised=$advised)"
  fi
done

echo "1..$((PASS + FAIL))"
echo "# $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
