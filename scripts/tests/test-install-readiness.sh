#!/bin/sh
# Both the streamed installer and upgrade library must need a complete stack.
set -eu
scripts=$(CDPATH='' cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
sed '$d' "$scripts/install.sh" > installer.sh
failed=0
for impl in "$work/installer.sh" "$scripts/lib/common.sh"; do
  (
    # shellcheck disable=SC1090
    . "$impl"
    sleep() { :; }
    compose() {
      case "$*" in
        'config --services')
          [ "$scenario" != config-error ] || return 1
          [ "$scenario" != config-empty ] || return 0
          printf '%s\n' api worker frontend db migrate
          case "$scenario" in cache*) echo valkey ;; cloud) echo minio-setup ;; esac ;;
        # Compose 2.20.3 supports quiet IDs but rejects custom ps templates.
        'ps -aq')
          [ "$scenario" != empty ] || return 0
          echo cid-db
          [ "$scenario" != db-alone ] || return 0
          printf '%s\n' cid-worker cid-frontend
          [ "$scenario" = no-migrate ] || echo cid-migrate
          [ "$scenario" = no-api ] || echo cid-api
          case "$scenario" in
            cache|disabled) echo cid-valkey ;;
            cloud) echo cid-minio-setup ;;
            ps-error) return 1 ;;
          esac ;;
        *) return 1 ;;
      esac
    }
    docker() {
      [ "$1" = inspect ] || return 1
      for arg in "$@"; do
        case "$arg" in cid-*) svc=${arg#cid-} ;; *) continue ;; esac
        case "$svc:$scenario" in
          migrate:healthy) echo 'migrate|exited|unhealthy|0|False' ;;
          migrate:migrating) echo 'migrate|running|starting|0|False' ;;
          migrate:unknown) echo 'migrate|exited|||False' ;;
          migrate:failed) echo 'migrate|exited||1|False' ;;
          migrate:*|minio-setup:*) echo "$svc|exited||0|False" ;;
          api:exited) echo 'api|exited||0|False' ;;
          api:oneoff) echo 'api|running|healthy|0|True' ;;
          api:unhealthy) echo 'api|running|unhealthy|0|False' ;;
          api:starting)
            if [ ! -f poll ]; then touch poll; echo 'api|running|starting|0|False'; continue; fi
            touch repolled
            echo 'api|running|healthy|0|False' ;;
          valkey:disabled) echo 'valkey|exited||1|False' ;;
          *) echo "$svc|running|healthy|0|False" ;;
        esac
      done
      [ "$scenario" != inspect-error ]
    }
    check() {
      scenario=$1
      rc=0
      wait_for_healthy > output 2>&1 || rc=$?
      if [ "$rc" -ne "$2" ] || { [ "$scenario" = starting ] && [ ! -f repolled ]; }; then
        echo "FAIL: $impl $scenario (exit $rc, expected $2)"
        touch failures
      fi
    }
    rm -f poll repolled failures
    for scenario in config-error config-empty ps-error inspect-error empty db-alone no-api exited oneoff unhealthy no-migrate migrating unknown failed cache-missing; do
      check "$scenario" 1
    done
    for scenario in healthy starting cache disabled cloud; do check "$scenario" 0; done
    [ ! -f failures ]
  ) || failed=1
done
[ "$failed" = 0 ]
echo 'PASS: installer and upgrade readiness'
