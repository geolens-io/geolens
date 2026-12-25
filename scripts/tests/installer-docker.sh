#!/bin/sh
# Offline Compose fixture for full installer runs.
# Record the project separately so version and file assertions stay readable.
if [ "$1" = compose ] && [ "$2" = --project-directory ]; then
  printf '%s\n' "$3" >> projects.log
  shift 3
  set -- compose "$@"
fi
case "$*" in
  *" ps --all -q api") echo cid-api ;;
  *" ps --all -q worker") echo cid-worker ;;
  inspect*"cid-api"|inspect*"cid-worker") echo 'False running healthy' ;;
  exec*)
    case "$*" in
      *cid-api*"/health/ready"*8000) writer=api ;;
      *cid-worker*"/health/ready"*8001) writer=worker ;;
      *) exit 1 ;;
    esac
    echo "$writer" >> readiness.log
    [ "${UNREADY:-}" != "$writer" ] || exit 1 ;;
  *" config") echo "name: fixture" ;;
  *" config --services") printf '%s\n' db migrate api worker frontend titiler backup valkey ;;
  *" ps -aq") printf '%s\n' cid-migrate cid-db cid-api cid-worker cid-frontend cid-titiler cid-backup cid-valkey ;;
  inspect*"com.docker.compose.service"*)
    echo 'migrate|exited||0|False'
    for svc in db api worker frontend titiler backup valkey; do
      echo "$svc|running|healthy|0|False"
    done ;;
  *" pull "*|*" up "*)
    if [ "${TRY_UPGRADE:-}" = yes ]; then
      lock=backups/pre-upgrade/in-progress
      mkdir -p backups/pre-upgrade
      if mkdir "$lock" 2>/dev/null; then
        echo entered >> race.log
        rmdir "$lock"
      else
        echo blocked >> race.log
      fi
    fi
    printf '%s\n' "${COMPOSE_FILE:-}" >> files.log
    printf '%s %s\n' "${GEOLENS_VERSION:-source}" "$*" >> docker.log
    case "$*" in *" ${SIGNAL_AT:-none} "*) kill "-$SIGNAL" "$(cat "$SCRIPT_PID")" ;; esac
    # Hold this call until the installer's output pipe has lost its reader.
    _tries=0
    while [ -n "${READER_GONE:-}" ] && [ ! -e "$READER_GONE" ] && [ "$_tries" -lt 100 ]; do
      _tries=$((_tries + 1))
      # test-wait: the reader closes the pipe in another process
      /bin/sleep 0.1
    done
    case "$*" in
      *" pull "*) exit "${PULL_RC:-0}" ;;
      *" up "*) exit "${UP_RC:-0}" ;;
    esac ;;
esac
exit 0
