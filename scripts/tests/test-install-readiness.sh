#!/bin/sh
# Both the streamed installer and upgrade library must need a complete stack.
set -eu
scripts=$(CDPATH='' cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
sed '$d' "$scripts/install.sh" > installer.sh
# Upgrade recovery also checks writers without waiting for the full stack.
cat "$scripts/lib/common.sh" > upgrade.sh
sed -n '/^writer.*ready() {/,/^}/p' "$scripts/upgrade.sh" >> upgrade.sh
failed=0
for impl in "$work/installer.sh" "$work/upgrade.sh"; do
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
            replica-*) echo cid-worker2 ;;
            cache|disabled) echo cid-valkey ;;
            cloud) echo cid-minio-setup ;;
            ps-error) return 1 ;;
          esac ;;
        'ps --all -q api'|'ps -q api') echo api1; [ "$scenario" = single ] || echo api2 ;;
        'ps --all -q worker'|'ps -q worker')
          [ "$scenario" != empty ] || return 0
          [ "$scenario" != oneoff ] || { echo job; return 0; }
          echo worker1
          [ "$scenario" != lookup-error ] || return 1
          [ "$scenario" != single ] || return 0
          [ "$scenario:$*" != 'exited:ps -q worker' ] || return 0
          printf '%s\n' job worker2 ;;
        *) return 1 ;;
      esac
    }
    docker() {
      case "$1 $2" in
        "inspect --format")
          case "$4:$scenario" in
            job:*) echo 'True running healthy' ;;
            worker2:exited) echo 'False exited healthy' ;;
            worker2:unhealthy) echo 'False running unhealthy' ;;
            worker2:inspect-error) return 1 ;;
            api1:*|api2:*|worker1:*|worker2:*)
              case "$3" in *oneoff*) printf 'False ' ;; esac
              echo 'running healthy' ;;
            *) return 1 ;;
          esac
          return ;;
        "exec "*)
          case "$2:$7" in api[12]:8000|worker[12]:8001) ;; *) return 1 ;; esac
          echo "$2" >> checked
          [ "$2:$scenario" != worker2:unready ]
          return ;;
        "inspect --type") ;;
        *) return 1 ;;
      esac
      for arg in "$@"; do
        case "$arg" in cid-*) svc=${arg#cid-} ;; *) continue ;; esac
        case "$svc:$scenario" in
          worker2:replica-exited) echo 'worker|exited||1|False' ;;
          worker2:replica-unhealthy) echo 'worker|running|unhealthy|0|False' ;;
          worker2:replica-healthy) echo 'worker|running|healthy|0|False' ;;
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
    check replica-exited 1
    check replica-unhealthy 1
    for scenario in healthy starting cache disabled cloud replica-healthy; do check "$scenario" 0; done
    for scenario in single replicas empty oneoff lookup-error inspect-error exited unhealthy unready; do
      : > checked
      rc=0
      writers_ready > output 2>&1 || rc=$?
      case "$scenario" in
        single) [ "$rc" = 0 ] && [ "$(cat checked)" = "$(printf 'api1\nworker1')" ] ;;
        replicas) [ "$rc" = 0 ] && [ "$(cat checked)" = "$(printf 'api1\napi2\nworker1\nworker2')" ] ;;
        *) [ "$rc" = 1 ] ;;
      esac || { echo "FAIL: $impl writers $scenario (exit $rc)"; touch failures; }
    done
    [ ! -f failures ]
  ) || failed=1
done
[ "$failed" = 0 ]
echo 'PASS: installer and upgrade readiness'
