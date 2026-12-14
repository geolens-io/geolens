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
    docker() { return 1; }
    compose() {
      case "$*" in
        'config --services')
          [ "$scenario" != config-error ] || return 1
          [ "$scenario" != config-empty ] || return 0
          printf '%s\n' api worker frontend db migrate
          case "$scenario" in cache*) echo valkey ;; cloud) echo minio-setup ;; esac ;;
        'ps --all --format '*)
          [ "$scenario" != empty ] || return 0
          echo 'db|running|healthy|0|False'
          [ "$scenario" != db-alone ] || return 0
          echo 'worker|running|healthy|0|False'
          echo 'frontend|running|healthy|0|False'
          case "$scenario" in
            no-migrate) ;;
            migrating) echo 'migrate|running|starting|0|False' ;;
            unknown) echo 'migrate|exited|||False' ;;
            failed) echo 'migrate|exited||1|False' ;;
            *) echo 'migrate|exited||0|False' ;;
          esac
          case "$scenario" in
            no-api) ;;
            exited) echo 'api|exited||0|False' ;;
            oneoff) echo 'api|running|healthy|0|True' ;;
            unhealthy) echo 'api|running|unhealthy|0|False' ;;
            starting)
              if [ ! -f poll ]; then touch poll; echo 'api|running|starting|0|False'; return 0; fi
              touch repolled
              echo 'api|running|healthy|0|False' ;;
            *) echo 'api|running|healthy|0|False' ;;
          esac
          case "$scenario" in
            cache) echo 'valkey|running|healthy|0|False' ;;
            disabled) echo 'valkey|exited||1|False' ;;
            cloud) echo 'minio-setup|exited||0|False' ;;
            ps-error) return 1 ;;
          esac ;;
        *) return 1 ;;
      esac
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
    for scenario in config-error config-empty ps-error empty db-alone no-api exited oneoff unhealthy no-migrate migrating unknown failed cache-missing; do
      check "$scenario" 1
    done
    for scenario in healthy starting cache disabled cloud; do check "$scenario" 0; done
    [ ! -f failures ]
  ) || failed=1
done
[ "$failed" = 0 ]
echo 'PASS: installer and upgrade readiness'
