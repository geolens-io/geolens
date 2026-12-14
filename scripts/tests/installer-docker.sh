#!/bin/sh
# Offline Compose fixture for full installer runs.
case "$*" in
  *" config") echo "name: fixture" ;;
  *" config --services") printf '%s\n' db migrate api worker frontend titiler backup valkey ;;
  *" ps --all --format "*)
    echo 'migrate|exited||0|False'
    for svc in db api worker frontend titiler backup valkey; do
      echo "$svc|running|healthy|0|False"
    done ;;
  *" pull "*|*" up "*)
    printf '%s\n' "${COMPOSE_FILE:-}" >> files.log
    printf '%s %s\n' "${GEOLENS_VERSION:-source}" "$*" >> docker.log
    case "$*" in *" pull "*) exit "${PULL_RC:-0}" ;; esac ;;
esac
exit 0
