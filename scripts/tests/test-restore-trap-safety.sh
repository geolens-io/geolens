#!/bin/sh
# restore.sh restarts api/worker only after a clean restore and verified
# grants; every other exit leaves them stopped and fails. Real restore.sh and
# common.sh with a stubbed `docker` that records call order; no stack or DB.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"       # scripts/
RESTORE_SH="$REPO_ROOT/restore.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok %d - %s\n' "$((PASS + FAIL))" "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'not ok %d - %s\n' "$((PASS + FAIL))" "$1"; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT INT TERM

FAKE="$WORK/repo"
mkdir -p "$FAKE/scripts/lib"
cp "$RESTORE_SH" "$FAKE/scripts/restore.sh"
cp "$REPO_ROOT/lib/common.sh" "$FAKE/scripts/lib/common.sh"
chmod +x "$FAKE/scripts/restore.sh"
printf 'services: {}\n' > "$FAKE/docker-compose.yml"

# A real .dump file the pg_restore-integrity stub reads (content is never
# parsed for real; the stub decides pass/fail from env vars).
BACKUP_FILE="$WORK/geolens_20260101_000000.dump"
printf 'PGDMP-fake-custom-format-dump-bytes\n' > "$BACKUP_FILE"

SHIM="$WORK/bin"
mkdir -p "$SHIM"

# --- docker stub -------------------------------------------------------------
# Dispatches on the compose subcommand and, for `exec`, on a distinguishing
# substring of the remaining args (restore.sh's SQL text arrives via argv for
# the -tAc calls and via stdin heredoc for the DDL setup, so only the -tAc
# calls are pattern-matchable that way).
cat > "$SHIM/docker" <<'DOCKER'
#!/bin/sh
LOG="${DOCKER_LOG:?}"
RESTORE_EXIT="${RESTORE_EXIT:-0}"
RESTORE_STDERR_TEXT="${RESTORE_STDERR_TEXT:-}"
READER_USAGE_OUT="${READER_USAGE_OUT:-t}"
RECONCILE_EXIT="${RECONCILE_EXIT:-0}"
STOP_EXIT="${STOP_EXIT:-0}"
RUNNING="${RUNNING_FILE:?}"

if [ "$1" = "run" ] && [ -n "${RESTORED_STORAGE:-}" ]; then
  [ "$1 $2 $3 $4 $5 $6 $7 $8" = 'run --rm -i -v test_upload_staging:/staging -w /staging alpine' ] || exit 1
  shift 8
  cd "$RESTORED_STORAGE" || exit 1
  exec "$@"
fi

if [ "$1" = "inspect" ]; then
  for arg in "$@"; do
    case "$arg" in
      cid-db) echo 'db|running|False' ;;
      cid-stopped)
        case "${WRITER_PROBE:-}" in
          partial) continue ;;
          unknown) echo 'worker||False' ;;
          restarting) echo 'worker|restarting|False' ;;
          *) echo 'worker|exited|False' ;;
        esac ;;
      cid-run-*) echo "${arg#cid-run-}|running|true" ;;
      cid-*) echo "${arg#cid-}|running|False" ;;
    esac
  done
  [ "${WRITER_PROBE:-}" != inspect-error ]
  exit $?
fi

if [ "$1" = "compose" ]; then
  shift
  # compose() now also
  # emits `--project-directory VALUE` (see scripts/lib/common.sh) -- skip
  # any number of "-f VALUE" / "--project-directory VALUE" pairs, in
  # whichever order compose() sends them, before checking the subcommand.
  while [ "$1" = "-f" ] || [ "$1" = "--project-directory" ]; do shift 2; done
  case "$1" in
    stop)
      echo "stop_app" >> "$LOG"
      if [ "$STOP_EXIT" = "0" ]; then
        grep -vxE 'api|worker' "$RUNNING" > "$RUNNING.tmp"; mv "$RUNNING.tmp" "$RUNNING"
        # A `compose run -d` one-off is not stopped by `compose stop`.
        [ -n "${SURVIVOR:-}" ] && printf '%s\n' "$SURVIVOR" >> "$RUNNING"
      else
        printf '%s' "${RUNNING_AFTER_FAILED_STOP-api worker}" | tr ' ' '\n' > "$RUNNING"
      fi
      exit "$STOP_EXIT" ;;
    start)
      echo "restart_app" >> "$LOG"
      shift
      printf '%s\n' "$*" >> "$LOG.start"
      # A worker starting against empty storage also retires a due deletion.
      if [ -f "$LOG.due" ] && [ -n "${RESTORED_STORAGE:-}" ]; then
        case " $* " in
          *" worker "*) rm -f "$RESTORED_STORAGE/tiles3d/deleted/attempt/tileset.json" "$LOG.due" ;;
        esac
      fi
      # START_LEAVES_RUNNING: Compose errs although the services came up.
      [ "${START_LEAVES_RUNNING:-0}" = "0" ] || printf '%s\n' "$@" >> "$RUNNING"
      [ -z "${START_STDERR:-}" ] || printf '%s\n' "$START_STDERR" >&2
      exit "${START_EXIT:-0}" ;;
    logs)
      # OLD_COMPOSE_LOGS_TEXT was there before the run; COMPOSE_LOGS_TEXT
      # appears once api/worker were stopped.
      [ -z "${OLD_COMPOSE_LOGS_TEXT:-}" ] || printf '%s\n' "$OLD_COMPOSE_LOGS_TEXT"
      if grep -qx stop_app "$LOG" && [ -n "${COMPOSE_LOGS_TEXT:-}" ]; then
        printf '%s\n' "$COMPOSE_LOGS_TEXT"
      fi
      exit 0 ;;
    cp)
      # The server's log directory: OLD_LOG_TEXT was there when restore.sh
      # recorded the file sizes, DB_LOG_TEXT was written after.
      # LOG_FILE_TEXT stands for a file rotated and regrown since.
      printf '%s%s' "${OLD_LOG_TEXT:-}" "${DB_LOG_TEXT:-}" > "$3/postgresql-Sat.log"
      [ -z "${LOG_FILE_TEXT:-}" ] || printf '%s' "$LOG_FILE_TEXT" > "$3/postgresql-Sat.log"
      exit 0 ;;
    ps)
      [ "${PS_FAIL:-0}" = "1" ] && exit 1
      [ "${PS_FAIL_AFTER_START:-0}" = "1" ] && grep -qx restart_app "$LOG" && exit 1
      if [ "${PS_FAIL_FIRST:-0}" = "1" ] && [ ! -e "$RUNNING.ps-failed" ]; then
        : > "$RUNNING.ps-failed"; exit 1
      fi
      case "$*" in
        # Compose 2.20.3 rejects custom ps templates.
        *--format*) exit 1 ;;
        *--services*) awk '{ print $1 }' "$RUNNING" ;;
        'ps -aq')
          [ "${WRITER_PROBE:-}" != empty ] || exit 0
          printf '%s\n' cid-db cid-stopped
          awk '{ print ($2 == "oneoff" ? "cid-run-" : "cid-") $1 }' "$RUNNING" ;;
        *) exit 1 ;;
      esac
      exit 0 ;;
    exec)
      shift  # drop "exec"
      case "$*" in
        *--clean*)
          echo "restore" >> "$LOG"
          cat > /dev/null
          [ -n "$RESTORE_STDERR_TEXT" ] && printf '%s' "$RESTORE_STDERR_TEXT" >&2
          exit "$RESTORE_EXIT" ;;
        *configure-runtime-db-role*)
          echo "reconcile" >> "$LOG"
          exit "$RECONCILE_EXIT" ;;
        *has_schema_privilege*)
          echo "check_reader" >> "$LOG"
          printf '%s' "$READER_USAGE_OUT"
          exit 0 ;;
        *pg_restore*)
          # The pre-restore integrity check (`pg_restore -f /dev/null`,
          # stdin-fed): succeeds unless VALIDATE_EXIT says otherwise, so
          # every other case reaches the actual restore call above.
          cat > /dev/null
          [ -z "${VALIDATE_STDERR:-}" ] || printf '%s\n' "$VALIDATE_STDERR" >&2
          exit "${VALIDATE_EXIT:-0}" ;;
        *pg_isready*)
          exit "${ISREADY_EXIT:-0}" ;;
        *" df -Pk "*)
          # The free-space check; DF_EXIT=127 stands in for an image without df.
          [ "${DF_EXIT:-0}" = "0" ] || exit "$DF_EXIT"
          printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
          printf '/dev/vda1 104857600 1 %s 1%% /var/lib/postgresql/data\n' "${DF_AVAIL_KB:-104857600}"
          exit 0 ;;
        *)
          # DDL setup (heredoc stdin) and the final post-restore validation
          # query — neither is asserted on here. The database OID lookups
          # need a number back. CREATE_EXIT fails the CREATE DATABASE step,
          # UNDO_EXIT fails the undo and UNDO_OUT is what it prints, SWAP_EXIT
          # fails the swap after it committed (the OID check that follows then
          # finds the copy under POSTGRES_DB), STATE_OUT answers the state
          # lookup and
          # STATE_HANG_PID
          # makes the state lookup after it hang like a wedged docker client,
          # which turns SIGINT back on.
          case "$(cat 2>/dev/null)" in
            *log_dir_preflight*)
              echo /var/lib/postgresql/18/docker/log
              echo "$(printf '%s' "${OLD_LOG_TEXT:-}" | wc -c | tr -d ' ')|$(printf '%s' "${OLD_LOG_TEXT:-}" | head -c 64 | od -An -v -tx1 | tr -d ' \n')|postgresql-Sat.log" ;;
            *disk_preflight*)
              # database bytes|max_wal_size bytes|data directory
              printf '%s\n' "${SIZE_ROW-1048576|1073741824|/var/lib/postgresql/data}" ;;
            *"CREATE DATABASE %I"*)
              [ "${CREATE_EXIT:-0}" = "0" ] || exit "$CREATE_EXIT"
              echo 16385 ;;
            *restore_oid*) echo 16384 ;;
            *catalog.cache_generations*)
              echo "rotate" >> "$LOG"
              exit "${ROTATE_EXIT:-0}" ;;
            *swap_wrong*)
              [ -z "${RESTORED_STORAGE:-}" ] || : > "$LOG.due"
              : > "$LOG.swapped"
              exit "${SWAP_EXIT:-0}" ;;
            *target_unchanged*)
              if [ -n "${SWAP_EXIT:-}" ] && [ -e "$LOG.swapped" ]; then echo f; else echo t; fi ;;
            *new_oid_known*)
              [ -z "${UNDO_OUT:-}" ] || echo "$UNDO_OUT"
              exit "${UNDO_EXIT:-0}" ;;
            *"'gone')"*)
              if [ -n "${STATE_OUT:-}" ]; then
                echo "$STATE_OUT"
              elif [ -n "${STATE_HANG_PID:-}" ]; then
                echo $$ > "$STATE_HANG_PID"
                exec perl -e '$SIG{INT} = "DEFAULT"; sleep 60'
              fi ;;
          esac
          exit 0 ;;
      esac ;;
    *) exit 0 ;;
  esac
fi
exit 0
DOCKER
chmod +x "$SHIM/docker"

run_restore() {
  CALLLOG="$WORK/calls.log"
  : > "$CALLLOG"
  : > "$CALLLOG.start"
  rm -f "$WORK/running.ps-failed" "$CALLLOG.swapped"
  printf '%s' "${RUNNING_BEFORE-api worker}" | tr ' ' '\n' | grep . > "$WORK/running"
  [ -z "${ONEOFF:-}" ] || printf '%s oneoff\n' "$ONEOFF" >> "$WORK/running"
  ( cd "$WORK" && env "PATH=$SHIM:$PATH" \
      DOCKER_LOG="$CALLLOG" \
      RESTORE_EXIT="${RESTORE_EXIT:-0}" \
      RESTORE_STDERR_TEXT="${RESTORE_STDERR_TEXT:-}" \
      READER_USAGE_OUT="${READER_USAGE_OUT:-t}" \
      RECONCILE_EXIT="${RECONCILE_EXIT:-0}" \
      STOP_EXIT="${STOP_EXIT:-0}" \
      RUNNING_FILE="$WORK/running" PS_FAIL="${PS_FAIL:-0}" SURVIVOR="${SURVIVOR:-}" \
      PS_FAIL_FIRST="${PS_FAIL_FIRST:-0}" \
      ${RUNNING_AFTER_FAILED_STOP+RUNNING_AFTER_FAILED_STOP="$RUNNING_AFTER_FAILED_STOP"} \
      bash "$FAKE/scripts/restore.sh" "$@" "$BACKUP_FILE" </dev/null > "$WORK/out.txt" 2>&1 )
  echo $? > "$WORK/code.txt"
}

pos_of() { grep -n "^$1\$" "$WORK/calls.log" 2>/dev/null | head -n1 | cut -d: -f1; }

# ============================================================================
# A failed cache rotation must abort before the rename and leave writers down.
export ROTATE_EXIT=1
run_restore
unset ROTATE_EXIT
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -n "$(pos_of rotate)" ] \
   && [ ! -e "$CALLLOG.swapped" ] && [ ! -s "$CALLLOG.start" ]; then
  ok "cache namespace failure stops before swap and restart"
else
  bad "cache namespace rotation was skipped or its failure ignored"
fi

# CASE 1 — hard pg_restore failure (stderr carries "ERROR:"): the trap must
# leave api/worker STOPPED, not restart them onto a half-restored database.
# ============================================================================
RESTORE_EXIT=1
RESTORE_STDERR_TEXT='pg_restore: error: could not execute query: ERROR:  syntax error'
run_restore
RESTORE_EXIT=0
RESTORE_STDERR_TEXT=

if [ "$(cat "$WORK/code.txt")" != "0" ]; then
  ok "hard pg_restore failure makes restore.sh exit non-zero"
else
  bad "hard pg_restore failure did not fail restore.sh"
fi
if [ -z "$(pos_of restart_app)" ]; then
  ok "hard pg_restore failure leaves api/worker STOPPED (no restart_app call)"
else
  bad "hard pg_restore failure restarted api/worker onto a half-restored DB"
fi
if [ -z "$(pos_of reconcile)" ]; then
  ok "hard pg_restore failure never reaches the grant reconciliation step"
else
  bad "grant reconciliation ran despite the hard pg_restore failure"
fi
if grep -q 'Leaving api/worker STOPPED' "$WORK/out.txt"; then
  ok "hard pg_restore failure explains why the app was left stopped"
else
  bad "hard pg_restore failure did not explain the stopped app"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 2 — grant verification fails (geolens_reader lacks USAGE) even though
# pg_restore itself succeeded: same reasoning, same left-stopped outcome.
# ============================================================================
READER_USAGE_OUT='f'
run_restore
READER_USAGE_OUT='t'

if [ "$(cat "$WORK/code.txt")" != "0" ]; then
  ok "failed grant verification makes restore.sh exit non-zero"
else
  bad "failed grant verification did not fail restore.sh"
fi
if [ -n "$(pos_of reconcile)" ]; then
  ok "failed grant verification case DID attempt reconciliation"
else
  bad "reconciliation was never attempted"
fi
if [ -z "$(pos_of restart_app)" ]; then
  ok "failed grant verification leaves api/worker STOPPED (no restart_app call)"
else
  bad "failed grant verification restarted api/worker with grants unverified"
fi

# ============================================================================
# CASE 3 — a nonzero restore exit with empty or non-error stderr: a killed exec
# (137/143), a Docker CLI failure (125, or a daemon message) or a bare warning
# summary must fail and leave api/worker stopped without reconciling.
# ============================================================================
for spec in \
  '137|' \
  '143|' \
  '125|' \
  '1|Error response from daemon: container db is not running' \
  '1|pg_restore: warning: errors ignored on restore: 1'
do
  RESTORE_EXIT="${spec%%|*}"
  RESTORE_STDERR_TEXT="${spec#*|}"
  label="restore exit ${RESTORE_EXIT} with stderr '${RESTORE_STDERR_TEXT}'"
  run_restore
  RESTORE_EXIT=0
  RESTORE_STDERR_TEXT=

  if [ "$(cat "$WORK/code.txt")" != "0" ]; then
    ok "${label} makes restore.sh exit non-zero"
  else
    bad "${label} did not fail restore.sh"
  fi
  if [ -z "$(pos_of reconcile)" ] && [ -z "$(pos_of restart_app)" ]; then
    ok "${label} neither reconciles nor restarts api/worker"
  else
    bad "${label} reconciled or restarted api/worker"
    sed 's/^/    # /' "$WORK/calls.log"
  fi
  if grep -q 'Leaving api/worker STOPPED' "$WORK/out.txt"; then
    ok "${label} explains why the app was left stopped"
  else
    bad "${label} did not explain the stopped app"
  fi
done

# ============================================================================
# CASE 4 — api/worker could not be stopped: restoring under running writers
# could interleave their commits with the --clean replay, so nothing is dropped.
# ============================================================================
STOP_EXIT=1
run_restore
STOP_EXIT=0
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -n "$(pos_of stop_app)" ] \
   && [ -z "$(pos_of restore)" ] && [ -z "$(pos_of reconcile)" ]; then
  ok "a failed api/worker stop aborts before pg_restore"
else
  bad "restore ran after a failed api/worker stop (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if grep -q 'Nothing was dropped or restored' "$WORK/out.txt"; then
  ok "a failed api/worker stop says nothing was dropped"
else
  bad "a failed api/worker stop did not say nothing was dropped"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A worker the operator left stopped stays stopped when the refused restore
# restarts what it had stopped.
STOP_EXIT=1 RUNNING_BEFORE="api" RUNNING_AFTER_FAILED_STOP="api"
export STOP_EXIT RUNNING_BEFORE RUNNING_AFTER_FAILED_STOP
run_restore
unset STOP_EXIT RUNNING_BEFORE RUNNING_AFTER_FAILED_STOP
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of restore)" ] \
   && ! grep -q worker "$WORK/calls.log.start"; then
  ok "a refused restore restarts only the writers that were running before"
else
  bad "a refused restore started a writer that was not running (starts: $(tr '\n' ';' < "$WORK/calls.log.start"))"
fi

# A stop that errors because the Compose file has no api or worker service
# leaves no writer running, so the restore goes ahead.
STOP_EXIT=1 RUNNING_BEFORE="" RUNNING_AFTER_FAILED_STOP=""
export STOP_EXIT RUNNING_BEFORE RUNNING_AFTER_FAILED_STOP
run_restore
unset STOP_EXIT RUNNING_BEFORE RUNNING_AFTER_FAILED_STOP
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of restore)" ]; then
  ok "a failed stop with no writer left running still restores"
else
  bad "a failed stop with no writer running refused the restore (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# When Compose cannot say what is running after a failed stop, nothing is
# dropped.
STOP_EXIT=1 RUNNING_AFTER_FAILED_STOP="" PS_FAIL=1
export STOP_EXIT RUNNING_AFTER_FAILED_STOP PS_FAIL
run_restore
unset STOP_EXIT RUNNING_AFTER_FAILED_STOP PS_FAIL
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of restore)" ]; then
  ok "a failed stop whose result cannot be checked refuses the restore"
else
  bad "a failed stop with an unreadable service state restored anyway"
fi

# A one-off `compose run -d worker` survives a successful stop and still writes.
SURVIVOR=worker
export SURVIVOR
run_restore
unset SURVIVOR
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of restore)" ]; then
  ok "a writer still running after a successful stop refuses the restore"
else
  bad "restore ran with a writer still running (exit=$(cat "$WORK/code.txt"))"
fi

# A successful stop whose result Compose cannot report drops nothing either.
PS_FAIL=1
export PS_FAIL
run_restore
unset PS_FAIL
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of restore)" ]; then
  ok "an unreadable service state after a successful stop refuses the restore"
else
  bad "restore ran although Compose could not say what is running"
fi

for WRITER_PROBE in empty inspect-error partial unknown restarting; do
  export WRITER_PROBE
  run_restore
  if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of restore)" ] \
     && grep -q 'Nothing was dropped or restored' "$WORK/out.txt"; then
    ok "restore refuses an unsafe writer status ($WRITER_PROBE)"
  else
    bad "restore ignored an unsafe writer status ($WRITER_PROBE)"
  fi
done
unset WRITER_PROBE

# A one-off `compose run -d worker` keeps running through the stop. The refusal
# must not start the regular worker service the operator had stopped.
RUNNING_BEFORE="" ONEOFF=worker
export RUNNING_BEFORE ONEOFF
run_restore
unset RUNNING_BEFORE ONEOFF
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of restore)" ] \
   && [ ! -s "$WORK/calls.log.start" ]; then
  ok "a refusal over a one-off worker starts no service"
else
  bad "a refusal over a one-off worker started: $(tr '\n' ';' < "$WORK/calls.log.start") (exit=$(cat "$WORK/code.txt"))"
fi

RUNNING_BEFORE="api" ONEOFF=worker
export RUNNING_BEFORE ONEOFF
run_restore
unset RUNNING_BEFORE ONEOFF
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ "$(cat "$WORK/calls.log.start")" = "api" ]; then
  ok "a refusal over a one-off worker restarts only the regular api it stopped"
else
  bad "a refusal over a one-off worker started: $(tr '\n' ';' < "$WORK/calls.log.start")"
fi

# With the state before the stop unknown, the refusal says api/worker may be
# stopped and how to start them.
PS_FAIL=1
export PS_FAIL
run_restore
unset PS_FAIL
if grep -q 'may have been stopped' "$WORK/out.txt" \
   && grep -qE 'docker compose .*--project-directory .* start api worker' "$WORK/out.txt"; then
  ok "an unknown prior state names the possible stop and the start command"
else
  bad "an unknown prior state does not say api/worker may be stopped"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 5 — clean pg_restore success reconciles grants, then restarts
# api/worker.
# ============================================================================
run_restore
r="$(pos_of restart_app)"; c="$(pos_of reconcile)"
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$r" ] && [ -n "$c" ] && [ "$c" -lt "$r" ]; then
  ok "clean pg_restore success reconciles grants THEN restarts api/worker ($c < $r)"
else
  bad "clean pg_restore success did not reconcile-then-restart (exit=$(cat "$WORK/code.txt") reconcile=$c restart=$r)"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A backup can contain both an overdue cleanup row and its published files.
archive="$WORK/staging-20260101_000000.tar.gz"
export RESTORED_STORAGE="$WORK/empty"
mkdir -p "$RESTORED_STORAGE" "$WORK/source/tiles3d/deleted/attempt" "$WORK/source/tiles3d/live"
printf '{}' > "$WORK/source/tiles3d/deleted/attempt/tileset.json"
printf '{}' > "$WORK/source/tiles3d/live/tileset.json"
tar czf "$archive" -C "$WORK/source" .
run_restore --keep-stopped
extract=$(grep '^  docker run .*tar xzf ' "$WORK/out.txt")
start=$(grep '^  docker compose .* start api worker$' "$WORK/out.txt")
run_printed() {
  env "PATH=$SHIM:$PATH" project=test DOCKER_LOG="$CALLLOG" RUNNING_FILE="$WORK/running" bash -c "$1"
}
printf 'keep' > "$RESTORED_STORAGE/.operator"
if ! run_printed "$extract" 2>"$WORK/refusal" && grep -q 'not empty' "$WORK/refusal" \
   && [ "$(cat "$RESTORED_STORAGE/.operator")" = keep ] && [ ! -e "$RESTORED_STORAGE/tiles3d" ]; then
  ok "full extraction refuses a volume containing only a hidden file without changing it"
else
  bad "full extraction failed to protect the previous volume"
fi
RESTORED_STORAGE="$WORK/fresh"
mkdir "$RESTORED_STORAGE"
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -f "$CALLLOG.due" ] && [ ! -s "$CALLLOG.start" ] \
   && run_printed "$extract" && [ -f "$RESTORED_STORAGE/tiles3d/deleted/attempt/tileset.json" ] \
   && run_printed "$start" && [ ! -f "$CALLLOG.due" ] \
   && [ ! -f "$RESTORED_STORAGE/tiles3d/deleted/attempt/tileset.json" ] \
   && [ -f "$RESTORED_STORAGE/tiles3d/live/tileset.json" ]; then
  ok "a full restore keeps the deletion pending until the archived tileset is back"
else
  bad "a full restore lost the pending delete or restarted before extraction"
  sed 's/^/    # /' "$WORK/out.txt"
fi
unset RESTORED_STORAGE

run_restore
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ "$(cat "$CALLLOG.start")" = "api worker" ] \
   && grep -q -- '--keep-stopped' "$WORK/out.txt" && ! grep -q 'tar x' "$WORK/out.txt"; then
  ok "a database-only restore restarts writers without suggesting live extraction"
else
  bad "unsafe database-only restore guidance with a sibling archive"
fi
mv "$archive" "$WORK/staging-20260102_000000.tar.gz"
RUNNING_BEFORE=api run_restore --keep-stopped
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ ! -s "$CALLLOG.start" ] \
   && ! grep -q 'tar x' "$WORK/out.txt" && grep -q 'no matching' "$WORK/out.txt" \
   && grep -q 'start api$' "$WORK/out.txt" && ! grep -q 'start api worker' "$WORK/out.txt"; then
  ok "a full restore without a matching archive leaves writers stopped"
else
  bad "restore suggested a mismatched archive or started writers"
fi
rm -f "$WORK/staging-20260102_000000.tar.gz"

# Only what was running before the restore starts again after it.
RUNNING_BEFORE="api"
export RUNNING_BEFORE
run_restore
unset RUNNING_BEFORE
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ "$(cat "$WORK/calls.log.start")" = "api" ] \
   && grep -q 'Leaving worker stopped' "$WORK/out.txt"; then
  ok "a worker stopped before the restore stays stopped and is named"
else
  bad "a successful restore started: $(tr '\n' ';' < "$WORK/calls.log.start")"
  sed 's/^/    # /' "$WORK/out.txt"
fi

RUNNING_BEFORE=""
export RUNNING_BEFORE
run_restore
unset RUNNING_BEFORE
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ ! -s "$WORK/calls.log.start" ]; then
  ok "nothing starts after a restore when neither service was running"
else
  bad "a restore with nothing running started: $(tr '\n' ';' < "$WORK/calls.log.start")"
fi

# Compose cannot say what ran before the stop but answers after it: the
# restore goes ahead and starts nothing it cannot account for.
PS_FAIL_FIRST=1
export PS_FAIL_FIRST
run_restore
unset PS_FAIL_FIRST
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ ! -s "$WORK/calls.log.start" ] \
   && grep -q 'none were started' "$WORK/out.txt"; then
  ok "nothing starts after a restore when Compose could not say what was running"
else
  bad "an unknown running-before state started: $(tr '\n' ';' < "$WORK/calls.log.start")"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 6 — POSTGRES_DB names the maintenance database the swap runs from, or a
# template: refused before anything stops or is created.
# ============================================================================
for target in postgres template1; do
  POSTGRES_DB="$target"
  export POSTGRES_DB
  run_restore
  unset POSTGRES_DB
  if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
     && [ -z "$(pos_of restore)" ] && grep -q "POSTGRES_DB is ${target}" "$WORK/out.txt"; then
    ok "POSTGRES_DB=${target} is refused before anything stops"
  else
    bad "POSTGRES_DB=${target} was not refused up front (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
    sed 's/^/    # /' "$WORK/out.txt"
  fi
done

# ============================================================================
# CASE 7 — the undo fails and the lookup of where each database is hangs: the
# error header comes first, and a Ctrl-C (INT to the process group, as a
# terminal sends it) ends the lookup and leaves the message that drops nothing.
# ============================================================================
: > "$WORK/calls.log"
printf 'api\nworker\n' > "$WORK/running"
rm -f "$WORK/state.pid" "$WORK/running.ps-failed"
( cd "$WORK" && exec env "PATH=$SHIM:$PATH" DOCKER_LOG="$WORK/calls.log" \
    RUNNING_FILE="$WORK/running" RESTORE_EXIT=1 UNDO_EXIT=1 \
    STATE_HANG_PID="$WORK/state.pid" \
    perl -e 'setpgrp(0, 0); exec @ARGV' bash "$FAKE/scripts/restore.sh" "$BACKUP_FILE" \
    </dev/null > "$WORK/out.txt" 2>&1 ) &
GROUP_PID=$!
i=0
while [ ! -s "$WORK/state.pid" ] && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
if [ -s "$WORK/state.pid" ] && grep -q 'putting the original database back failed' "$WORK/out.txt"; then
  ok "a failed undo prints its error before looking up the databases"
else
  bad "no error before the database lookup"
  sed 's/^/    # /' "$WORK/out.txt"
fi
kill -INT -"$GROUP_PID" 2>/dev/null
i=0
while kill -0 "$GROUP_PID" 2>/dev/null && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
if kill -0 "$GROUP_PID" 2>/dev/null; then
  kill -KILL -"$GROUP_PID" 2>/dev/null
  [ -s "$WORK/state.pid" ] && kill -KILL "$(cat "$WORK/state.pid")" 2>/dev/null
  bad "a Ctrl-C did not end a hung database lookup"
fi
wait "$GROUP_PID"
code=$?
if [ "$code" != "0" ] && grep -q 'Drop nothing until' "$WORK/out.txt"; then
  ok "a Ctrl-C during a hung lookup falls back to the message that drops nothing"
else
  bad "a Ctrl-C during a hung lookup exited $code without the fallback message"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 8 — CREATE DATABASE fails, so this run never learned the new database's
# OID. A database found under the restore name only by its name may belong to
# another run: no ready-to-run drop is printed for it, whether the undo then
# succeeds or fails with that database still there.
# ============================================================================
CREATE_EXIT=1
export CREATE_EXIT
for undo in 0 1; do
  UNDO_EXIT="$undo" STATE_OUT="target new"
  export UNDO_EXIT STATE_OUT
  run_restore
  if [ "$(cat "$WORK/code.txt")" != "0" ] && ! grep -q dropdb "$WORK/out.txt" \
     && grep -q "couldn't confirm it created it" "$WORK/out.txt"; then
    ok "a failed CREATE DATABASE (undo exit ${undo}) prints no drop for a name-only match"
  else
    bad "a failed CREATE DATABASE (undo exit ${undo}) printed a drop or no warning"
    sed 's/^/    # /' "$WORK/out.txt"
  fi
done
unset CREATE_EXIT UNDO_EXIT STATE_OUT

# ============================================================================
# CASE 9 — the swap committed but its psql client failed, so the OID check
# after it finds the copy under POSTGRES_DB. The undo swaps back and keeps the
# copy: the report names the kept copy and its drop, not a moved target.
# ============================================================================
SWAP_EXIT=1 UNDO_OUT=restored-copy-kept
export SWAP_EXIT UNDO_OUT
run_restore
unset SWAP_EXIT UNDO_OUT
kept_copy="$(sed -n 's/^Creating the empty database \(geolens_restoring_[0-9]\{8\}_[0-9]\{6\}\) to restore into\.\.\.$/\1/p' "$WORK/out.txt")"
if [ "$(cat "$WORK/code.txt")" != "0" ] && ! grep -q 'nothing was renamed' "$WORK/out.txt" \
   && [ -n "$kept_copy" ] \
   && grep -qx "The restored copy had already replaced it and is kept as ${kept_copy}." "$WORK/out.txt" \
   && grep -qE "^  docker compose .* exec -T db dropdb -U [^ ]+ -- ${kept_copy}\$" "$WORK/out.txt"; then
  ok "a swap that committed before its client failed reports the kept copy and its drop"
else
  bad "a swap that committed before its client failed was reported as a moved target"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 10 — the volume cannot hold a second copy of the database: refused with
# both numbers before anything stops. 100 MB database, 1 GB max_wal_size: the
# copy, as much WAL as data and a tenth for index builds make 210 MB.
# ============================================================================
SIZE_ROW="104857600|1073741824|/var/lib/postgresql/data" DF_AVAIL_KB=61440
export SIZE_ROW DF_AVAIL_KB
run_restore
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && grep -q 'not enough free disk space' "$WORK/out.txt" \
   && grep -q 'needs about 210 MB free' "$WORK/out.txt" \
   && grep -q '60 MB is free' "$WORK/out.txt" \
   && grep -q 'Nothing was stopped or changed' "$WORK/out.txt" \
   && grep -q 'RESTORE_SKIP_DISK_CHECK=1' "$WORK/out.txt"; then
  ok "too little free disk is refused with both numbers before anything stops"
else
  bad "too little free disk was not refused up front (exit=$(cat "$WORK/code.txt"), calls=$(tr '\n' ',' < "$WORK/calls.log"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

RESTORE_SKIP_DISK_CHECK=1
export RESTORE_SKIP_DISK_CHECK
run_restore
unset RESTORE_SKIP_DISK_CHECK
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of restore)" ] \
   && grep -q 'Going ahead because' "$WORK/out.txt"; then
  ok "RESTORE_SKIP_DISK_CHECK=1 turns the refusal into a warning"
else
  bad "RESTORE_SKIP_DISK_CHECK=1 did not let the restore go ahead (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

DF_AVAIL_KB=$((211 * 1024))
export DF_AVAIL_KB
run_restore
if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of restore)" ] \
   && grep -q '^Free disk space: 211 MB' "$WORK/out.txt"; then
  ok "enough free disk lets the restore go ahead"
else
  bad "enough free disk was refused (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi
unset SIZE_ROW DF_AVAIL_KB

# A restore onto a new install replaces a nearly empty database; the dump,
# which restores to several times its size, then sets the size of the copy.
# 3 MB of dump needs more than the 10 MB free, though the dump itself fits.
BIG_DUMP="$WORK/geolens_20260101_000001.dump"
head -c 3145728 /dev/zero > "$BIG_DUMP"
SIZE_ROW="8192|1073741824|/var/lib/postgresql/data" DF_AVAIL_KB=$((10 * 1024))
export SIZE_ROW DF_AVAIL_KB
SMALL_DUMP="$BACKUP_FILE"
BACKUP_FILE="$BIG_DUMP"
run_restore
BACKUP_FILE="$SMALL_DUMP"
unset SIZE_ROW DF_AVAIL_KB
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && grep -q 'not enough free disk space' "$WORK/out.txt"; then
  ok "a dump larger than the database it replaces sets the space needed"
else
  bad "a dump larger than the database was not counted (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A dump a little smaller than the database it replaces still restores to
# about twice its size or more: 3 MB of dump over a 4 MB database needs more
# than the 10 MB free.
SIZE_ROW="4194304|1073741824|/var/lib/postgresql/data" DF_AVAIL_KB=$((10 * 1024))
export SIZE_ROW DF_AVAIL_KB
BACKUP_FILE="$BIG_DUMP"
run_restore
BACKUP_FILE="$SMALL_DUMP"
unset SIZE_ROW DF_AVAIL_KB
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && grep -q 'not enough free disk space' "$WORK/out.txt"; then
  ok "a dump smaller than the database still counts at twice its size"
else
  bad "a dump smaller than the database was not counted at twice its size (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A check that cannot run (no df in the image, an unreadable size) warns and
# goes on.
for spec in 'DF_EXIT=127|could not run df' 'SIZE_ROW=|could not read the size'; do
  export "${spec%%|*}"
  run_restore
  unset DF_EXIT SIZE_ROW
  if [ "$(cat "$WORK/code.txt")" = "0" ] && [ -n "$(pos_of restore)" ] \
     && grep -q "WARNING: ${spec#*|}" "$WORK/out.txt"; then
    ok "an unrunnable free-space check (${spec%%|*}) warns and restores"
  else
    bad "an unrunnable free-space check (${spec%%|*}) did not warn and restore (exit=$(cat "$WORK/code.txt"))"
    sed 's/^/    # /' "$WORK/out.txt"
  fi
done

# ============================================================================
# CASE 11 — the db log shows a full disk: the failure says so.
# ============================================================================
RESTORE_EXIT=1
ENOSPC_LINE='2026-12-05 17:28:04.123 UTC [219] PANIC:  could not write to file pg_wal/xlogtemp.219: No space left on device'
OLD_LOG_TEXT='2026-12-05 09:00:00.000 UTC [1] LOG:  database system is ready to accept connections
'
DB_LOG_TEXT="$ENOSPC_LINE"
export RESTORE_EXIT OLD_LOG_TEXT DB_LOG_TEXT
run_restore
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'reported "No space left on device" during this run' "$WORK/out.txt" \
   && grep -q 'Free space on that volume or grow it' "$WORK/out.txt"; then
  ok "a full disk in the server's log files is named in the failure"
else
  bad "a full disk in the server's log files was not named"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A full disk logged before this run started is not this run's cause.
OLD_LOG_TEXT="$ENOSPC_LINE
" DB_LOG_TEXT='2026-12-05 17:28:04.123 UTC [219] ERROR:  relation x does not exist'
export OLD_LOG_TEXT DB_LOG_TEXT
run_restore
unset OLD_LOG_TEXT DB_LOG_TEXT
if [ "$(cat "$WORK/code.txt")" != "0" ] && ! grep -q 'No space left on device' "$WORK/out.txt"; then
  ok "a full disk logged before the run is not reported"
else
  bad "a full disk logged before the run was reported as this run's"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A log file rotated and regrown past its recorded size since the baseline:
# its start, where the full-disk line sits, still counts.
OLD_LOG_TEXT="$(printf '2026-11-28 09:00:00.000 UTC [1] LOG:  last week, long enough to be recorded\n%.0s' 1 2 3)
"
LOG_FILE_TEXT="${ENOSPC_LINE}
$(printf '2026-12-05 17:28:05.000 UTC [219] LOG:  filler line to outgrow the old size\n%.0s' 1 2 3 4 5 6 7 8)"
export OLD_LOG_TEXT LOG_FILE_TEXT
run_restore
unset OLD_LOG_TEXT LOG_FILE_TEXT
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'reported "No space left on device" during this run' "$WORK/out.txt"; then
  ok "a log file rotated and regrown past its recorded size is read from its start"
else
  bad "a log file rotated and regrown past its recorded size lost its start"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A disk too full for the log file itself: the server's complaint about that
# reaches only the container's output.
COMPOSE_LOGS_TEXT='2026-12-05 17:28:04.123 GMT [31] FATAL:  could not write to log file: No space left on device'
export COMPOSE_LOGS_TEXT
run_restore
unset COMPOSE_LOGS_TEXT
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'reported "No space left on device" during this run' "$WORK/out.txt"; then
  ok "a full disk in the container's output is named in the failure"
else
  bad "a full disk in the container's output was not named"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# A full disk the container's output reported before this run is not this
# run's cause.
OLD_COMPOSE_LOGS_TEXT='2026-11-30 03:00:00.000 GMT [31] FATAL:  could not write to log file: No space left on device'
export OLD_COMPOSE_LOGS_TEXT
run_restore
if [ "$(cat "$WORK/code.txt")" != "0" ] && ! grep -q 'No space left on device' "$WORK/out.txt"; then
  ok "a full disk in the container's output before the run is not reported"
else
  bad "a full disk in the container's output before the run was reported as this run's"
  sed 's/^/    # /' "$WORK/out.txt"
fi
COMPOSE_LOGS_TEXT='2026-12-05 17:28:04.123 GMT [31] FATAL:  could not write to log file: No space left on device'
export COMPOSE_LOGS_TEXT
run_restore
unset OLD_COMPOSE_LOGS_TEXT COMPOSE_LOGS_TEXT
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'reported "No space left on device" during this run' "$WORK/out.txt"; then
  ok "a full disk in the container's output after earlier lines is named"
else
  bad "a full disk in the container's output after earlier lines was not named"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# With nothing in the logs and the server not answering, the failure says to
# check the disk and the server log.
ISREADY_EXIT=2
export ISREADY_EXIT
run_restore
unset ISREADY_EXIT
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'The database server is not answering' "$WORK/out.txt" \
   && grep -q 'PGDATA/log' "$WORK/out.txt"; then
  ok "a server that stopped answering is named with the disk and its log"
else
  bad "a server that stopped answering was not named"
  sed 's/^/    # /' "$WORK/out.txt"
fi

run_restore
RESTORE_EXIT=0
if ! grep -qE 'No space left on device|not answering' "$WORK/out.txt"; then
  ok "a failure without a full disk does not mention one"
else
  bad "a failure without a full disk mentioned one"
fi

# ============================================================================
# CASE 12 — the restore succeeded but api/worker did not start again: exit
# nonzero, naming the services, Compose's reason and the start command.
# ============================================================================
START_EXIT=1 START_STDERR='service migrate did not complete successfully: exit 1'
export START_EXIT START_STDERR
run_restore
unset START_EXIT START_STDERR
if [ "$(cat "$WORK/code.txt")" != "0" ] && grep -q 'Restore complete' "$WORK/out.txt" \
   && grep -q 'these services did not start: api worker' "$WORK/out.txt" \
   && grep -q 'migrate did not complete successfully' "$WORK/out.txt" \
   && grep -qE '^  docker compose .* start api worker$' "$WORK/out.txt"; then
  ok "a failed restart of api/worker exits nonzero and names the start command"
else
  bad "a failed restart of api/worker was not reported (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Compose errs although both services report running: the message says so
# instead of naming them as not started, and the run still fails.
START_EXIT=1 START_LEAVES_RUNNING=1 START_STDERR='service migrate did not complete successfully: exit 1'
export START_EXIT START_LEAVES_RUNNING START_STDERR
run_restore
unset START_EXIT START_LEAVES_RUNNING START_STDERR
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'api worker$' "$WORK/out.txt" \
   && grep -q 'report running, but starting them returned an error' "$WORK/out.txt" \
   && grep -q 'migrate did not complete successfully' "$WORK/out.txt" \
   && ! grep -q 'did not start' "$WORK/out.txt"; then
  ok "a start that errs with both services running says they run and still fails"
else
  bad "a start that errs with both services running was misreported (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# Compose errs and cannot say what runs: no service is named as started or
# not started, and the run still fails.
START_EXIT=1 PS_FAIL_AFTER_START=1 START_STDERR='service migrate did not complete successfully: exit 1'
export START_EXIT PS_FAIL_AFTER_START START_STDERR
run_restore
unset START_EXIT PS_FAIL_AFTER_START START_STDERR
if [ "$(cat "$WORK/code.txt")" != "0" ] \
   && grep -q 'could not report which services are running' "$WORK/out.txt" \
   && grep -q 'See which are running with:' "$WORK/out.txt" \
   && grep -qE '^  docker compose .* ps$' "$WORK/out.txt" \
   && grep -qE '^  docker compose .* start api worker$' "$WORK/out.txt" \
   && ! grep -q 'did not start' "$WORK/out.txt"; then
  ok "a start that errs when Compose cannot list services claims nothing and still fails"
else
  bad "a start that errs when Compose cannot list services was misreported (exit=$(cat "$WORK/code.txt"))"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# ============================================================================
# CASE 13 — the dump fails validation: pg_restore's own reason is printed.
# ============================================================================
VALIDATE_EXIT=1
VALIDATE_STDERR='pg_restore: error: unsupported version (1.99) in file header'
export VALIDATE_EXIT VALIDATE_STDERR
run_restore
unset VALIDATE_EXIT VALIDATE_STDERR
if [ "$(cat "$WORK/code.txt")" != "0" ] && [ -z "$(pos_of stop_app)" ] \
   && grep -q 'corrupt, truncated, or invalid' "$WORK/out.txt" \
   && grep -q 'unsupported version (1.99) in file header' "$WORK/out.txt"; then
  ok "a dump that fails validation prints pg_restore's reason"
else
  bad "a dump that fails validation hid pg_restore's reason"
  sed 's/^/    # /' "$WORK/out.txt"
fi

echo "1..$((PASS + FAIL))"
echo "# ${PASS} passed, ${FAIL} failed"
[ "$FAIL" -eq 0 ]
