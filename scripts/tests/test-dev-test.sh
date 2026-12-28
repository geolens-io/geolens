#!/bin/sh
# Run the local launchers in synthetic checkouts, without Docker or a browser.
set -eu
root=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
tmp=$(cd "$tmp" && pwd -P)
mkdir -p "$tmp/bin" "$tmp/site/scripts/lib" "$tmp/other" "$tmp/main/.git" "$tmp/site/cli" "$tmp/site/backend"
cp "$root/Makefile" "$root/.env.test.example" "$tmp/site/"
cp "$root/scripts/lib/common.sh" "$tmp/site/scripts/lib/"
cp "$root/scripts/dev-test.py" "$tmp/site/scripts/"
cd "$tmp/site"

cat > "$tmp/bin/git" <<'GIT'
#!/bin/sh
if [ "$*" = "rev-parse --path-format=absolute --git-common-dir" ]; then
  echo "$FIXTURE/main/.git"
  exit 0
fi
case "$PWD" in */other) echo abc111 ;; *) echo abc222 ;; esac
GIT
cat > "$tmp/bin/docker" <<'DOCKER'
#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["context", "inspect"]:
    print(os.getenv("ENDPOINT", "unix:///var/run/docker.sock"))
elif args[:3] == ["compose", "ps", "-q"]:
    if os.path.isfile(".env"):
        print(args[-1])
elif args[:2] == ["compose", "exec"]:
    open(os.path.join(os.environ["FIXTURE"], "launched"), "w").close()
    assert args[2:8] == ["--user", "appuser", "--workdir", "/app/backend", "api", "env"]
    env = args[8:args.index("uv")]
    assert "PYTHONPATH=/app/backend" in env
    assert "TMPDIR=/app/staging/geolens-api-test-venv" in env
    assert "PYTHONPYCACHEPREFIX=/app/staging/geolens-api-test-venv/pycache" in env
    inherited = {"PROMETHEUS_MULTIPROC_DIR": "/api/metrics", "prometheus_multiproc_dir": "/api/metrics"}
    effective = subprocess.check_output(["env", *env], env=inherited, text=True)
    assert not any(line.partition("=")[0] in inherited for line in effective.splitlines())
    options = args[args.index("pytest") + 1:]
    if os.environ["TEST_TARGET"] == "test":
        assert options[options.index("-n") + 1] == "4"
        assert options[options.index("-p") + 1] == "tests.fail_on_worker_loss"
    else:
        assert "-n" not in options and "tests.fail_on_worker_loss" not in options
    sys.exit(int(os.getenv("EXIT_CODE", "0")))
elif args[0] == "inspect":
    service = args[-1]
    path, dest, port, host = {
        "frontend": ("frontend", "/app", 5173, 18180),
        "api": ("backend/app", "/app/app", 8000, 18181),
        "worker": ("backend/app", "/app/app", None, None),
        "db": ("db/postgresql.conf", "/etc/postgresql/custom.conf", 5432, 15433),
    }[service]
    root = os.getcwd()
    if service == "db" and root == os.path.join(os.environ["FIXTURE"], "main"):
        host = 15435
    if os.getenv("WRONG") == service:
        root = os.path.join(os.environ["FIXTURE"], "other")
    mounts = [{"Type":"bind","Source":f"{root}/{path}","Destination":dest}]
    if service == "api":
        mounts.append({"Type":"bind","Source":f"{root}/backend/tests","Destination":"/app/tests"})
        backend = os.path.join(root, "other" if os.getenv("WRONG") == "backend" else "backend")
        mounts.append({"Type":"bind","Source":backend,"Destination":"/app/backend"})
    ports = {f"{port}/tcp":[{"HostIp":"127.0.0.1","HostPort":str(host)}]} if port else {}
    print(json.dumps([mounts, ports]))
else:
    sys.exit(1)
DOCKER
cat > "$tmp/bin/npm" <<'RUNNER'
#!/bin/sh
set -eu
touch "$FIXTURE/launched"
[ "$E2E_BASE_URL" = "${EXPECT_URL:-http://localhost:18180}" ]
[ "$GEOLENS_ADMIN_USERNAME" = "${EXPECTED_USER:-test user}" ]
[ "$GEOLENS_ADMIN_PASSWORD" = "$EXPECTED" ]
if [ -n "${STREAM:-}" ]; then
  exec python3 - <<'STREAM'
import os, signal, sys, time
from pathlib import Path

log = Path(os.environ["FIXTURE"]) / "log"
password = os.environ["GEOLENS_ADMIN_PASSWORD"].encode()
split = password.index(b"\n") + 4
os.write(1, b"e2e/admin.spec.ts: authenticate as admin\n")
os.write(1, b"first failure\n" + password[:split])
for _ in range(200):
    if b"first failure" in log.read_bytes():
        break
    time.sleep(0.01)  # test-wait: the launcher must forward progress before the runner exits.
else:
    sys.exit(9)
if os.environ["STREAM"] == "interrupt":
    os.kill(os.getppid(), signal.SIGINT)
    sys.exit(0)
os.write(2, password[split:] + b"\nfinished\n")
sys.exit(7)
STREAM
fi
printf '%s\n' "$GEOLENS_ADMIN_USERNAME" "$GEOLENS_ADMIN_PASSWORD"
[ "${E2E_ALLOW_WORKTREE:-}" = "${ACK:-}" ]
printf '%s\n' "$*" > "$FIXTURE/args"
exit "${EXIT_CODE:-0}"
RUNNER
cp "$tmp/bin/npm" "$tmp/bin/npx"
cat > "$tmp/bin/uv" <<'UV'
#!/bin/sh
set -eu
case "$PWD" in
  */site)
    [ "$1 $2 $3" = "run --project backend" ]
    shift 3
    if [ "$1" = --no-sync ]; then shift; fi
    [ "$1" = python ]
    touch "$FIXTURE/${2##*/}" ;;
  */cli) touch "$FIXTURE/launched" ;;
  */backend)
    if [ "$1 $2" = "run pytest" ]; then exit 0; fi
    [ "${GEOLENS_REQUIRE_TEST_DB:-}" = 1 ]
    [ "$POSTGRES_HOST" = localhost ]
    [ "$POSTGRES_USER" = shared_role ]
    [ "$POSTGRES_PASSWORD" = "$SHARED_PW" ]
    [ "$POSTGRES_PORT" = 15435 ]
    touch "$FIXTURE/round-trip" ;;
  *) exit 1 ;;
esac
UV
chmod +x "$tmp/bin/"*
pw=$(python3 -c 'import secrets; print(secrets.token_hex())')
printf 'GEOLENS_ADMIN_USERNAME="test user"\nGEOLENS_ADMIN_PASSWORD="%s"\nPOSTGRES_PASSWORD=%s\n' "$pw" "$pw" > .env
cat >> .env <<'ENV'
POSTGRES_USER="qa role's $$value"
DB_PORT='15433'
API_PORT=18181
FRONTEND_PORT=18180
IGNORED=$(touch sourced)
ENV
cp .env "$tmp/other/"
shared_pw=$(python3 -c 'import secrets; print(secrets.token_hex()); print(secrets.token_hex())')
printf 'POSTGRES_USER=shared_role\nPOSTGRES_PASSWORD="%s"\nDB_PORT=15435\n' "$shared_pw" > "$tmp/main/.env"
run() {
  rm -f "$tmp/launched" "$tmp/round-trip"
  rc=0
  env -i PATH="$tmp/bin:$PATH" FIXTURE="$tmp" EXPECTED="$pw" SHARED_PW="$shared_pw" "$@" > "$tmp/log" 2>&1 || rc=$?
  if grep -Fq -e "$pw" -e "$shared_pw" -e "test user" "$tmp/log" || [ -f sourced ]; then echo "unsafe credential handling"; exit 1; fi
}
refuse() {
  pattern="$1"
  shift
  run "$@"
  if [ "$rc" = 0 ] || [ -f "$tmp/launched" ] || ! grep -q "$pattern" "$tmp/log"; then
    echo "expected refusal mentioning $pattern"
    exit 1
  fi
}
refuse '/app/backend' WRONG=backend make test
for target in test test-sequential test-cov; do
  run TEST_TARGET="$target" make "$target"
  [ "$rc" = 0 ] && [ -f "$tmp/launched" ] || { echo "wrong backend test layout for $target"; exit 1; }
done
run TEST_TARGET=test EXIT_CODE=1 make test
[ "$rc" != 0 ] && [ -f "$tmp/launched" ] || { echo "make test lost pytest failure"; exit 1; }
# Both scans parse backend syntax that the host Python may not support.
mkdir -p backend/tests
touch backend/tests/test_example_structural.py
run make backend-gates
[ "$rc" = 0 ] && [ -f "$tmp/finding_markers.py" ] && [ -f "$tmp/wait_reasons.py" ] || {
  echo "backend-gates must use the backend Python for both scans"
  exit 1
}
run make env-test
grep -qx 'POSTGRES_PORT=15433' .env.test || { echo "wrong host DB port"; exit 1; }
# shellcheck disable=SC1091 # The generated shell file lives in this fixture.
( . ./.env.test && [ "$POSTGRES_USER" = "qa role's \$value" ] ) || { echo "wrong host DB role"; exit 1; }
run make check-test-db
[ "$rc" = 0 ]
refuse 'POSTGRES_USER' POSTGRES_USER=other_role make check-test-db
refuse 'POSTGRES_USER' POSTGRES_USER= make check-test-db
mv .env.test "$tmp/first"
run POSTGRES_USER=other_role make check-test-db
[ "$rc" = 0 ]
grep -qx 'POSTGRES_USER=other_role' .env.test
mv "$tmp/first" .env.test
refuse 'db' WRONG=db make check-test-db
refuse 'DB_PORT' DB_PORT=15434 make check-test-db
printf '\nPOSTGRES_PORT=15432\n' >> .env.test
refuse 'POSTGRES_PORT' make check-test-db
grep -qx 'POSTGRES_PORT=15432' .env.test
run make smoke
[ "$rc" = 0 ] || { echo 'core smoke failed'; exit 1; }
grep -q 'e2e:smoke:core' "$tmp/args"
run STREAM=finish EXPECTED_USER=admin GEOLENS_ADMIN_USERNAME=admin \
  EXPECTED="admin$shared_pw" GEOLENS_ADMIN_PASSWORD="admin$shared_pw" python3 scripts/dev-test.py e2e
[ "$rc" = 7 ] || { echo "runner progress delayed or exit code lost"; exit 1; }
grep -Fqx 'e2e/admin.spec.ts: authenticate as admin' "$tmp/log" || { echo "admin test name lost"; exit 1; }
grep -Fqx '[redacted]' "$tmp/log"
grep -qx 'finished' "$tmp/log"
run STREAM=interrupt EXPECTED="$shared_pw" GEOLENS_ADMIN_PASSWORD="$shared_pw" python3 scripts/dev-test.py smoke-auth
[ "$rc" = 130 ] || { echo "runner interrupt status lost"; exit 1; }
grep -qx 'first failure' "$tmp/log"
if grep -q 'Traceback' "$tmp/log"; then echo 'launcher traceback on interrupt'; exit 1; fi
refuse 'Docker context' ENDPOINT=ssh://example.invalid make smoke
run EXIT_CODE=7 make smoke-auth
[ "$rc" != 0 ]
grep -q 'authenticate as admin' "$tmp/args"
for service in api frontend db worker; do
  refuse "$service" E2E_ALLOW_WORKTREE=1 WRONG="$service" make smoke
done
refuse 'FRONTEND_PORT' FRONTEND_PORT=8080 make smoke-auth
refuse 'API_PORT' API_PORT=8001 make smoke
refuse 'E2E_BASE_URL' E2E_BASE_URL=http://localhost:8080 make smoke
refuse 'E2E_BASE_URL' E2E_BASE_URL=https://example.invalid make smoke
run ACK=1 E2E_ALLOW_WORKTREE=1 DEV_STACK_ROOT="$tmp/other" E2E_VITE_PORT=5174 EXPECT_URL=http://localhost:5174 make smoke SMOKE=builder
[ "$rc" = 0 ] || { echo "split checkout failed"; exit 1; }
grep -q 'e2e:smoke:builder' "$tmp/args"
grep -q abc111 "$tmp/log"
grep -q abc222 "$tmp/log"
# A linked checkout with its own .env stays local. Only host DB tests
# can fall back to the primary checkout when that file is absent.
touch .git
rm .env.test
run make check-test-db
[ "$rc" = 0 ] || { echo "local worktree DB check failed"; exit 1; }
grep -qx 'POSTGRES_PORT=15433' .env.test
mv .env "$tmp/local"
mv .env.test "$tmp/stale"
run make env-test
[ "$rc" = 0 ]
grep -qx 'POSTGRES_PORT=15435' .env.test
run make check-test-db
[ "$rc" = 0 ] || { echo "shared worktree DB check failed"; exit 1; }
grep -Fq "Selected stack $tmp/main at " "$tmp/log"
run make cli-test
[ "$rc" = 0 ] && [ -f "$tmp/round-trip" ] || { echo "CLI did not require the shared DB with its multiline password"; exit 1; }
# Check file-local and inherited references against the actual shell used
# by the CLI. Single quotes and escaped dollars stay literal.
cat >> .env.test <<'HOST'
export PW=$SHARED_PW
POSTGRES_PASSWORD="${PW}" # a reference, not the literal variable name
ROLE=shared
POSTGRES_USER=${ROLE}_role
DB=local
POSTGRES_HOST="${DB}host"
PORT=15435
POSTGRES_PORT=$PORT
HOST
run make cli-test
[ "$rc" = 0 ] && [ -f "$tmp/round-trip" ] || { echo "CLI used wrong DB settings"; exit 1; }
cp .env.test "$tmp/references"
while IFS= read -r literal; do
  printf 'POSTGRES_PASSWORD=%s\n' "$literal" >> .env.test
  refuse 'POSTGRES_PASSWORD' make check-test-db
done <<'LITERALS'
'$PW'
"\$PW"
LITERALS
while IFS= read -r command; do
  cp "$tmp/references" .env.test
  printf '%s\n' "$command" >> .env.test
  refuse 'Use only assignments' make cli-test
done <<'COMMANDS'
IGNORED=$(touch sourced)
X=`touch sourced`
touch sourced
COMMANDS
# Each of these can look local to the checker while Bash passes a different host.
cat > "$tmp/scoped" <<'HOST'
POSTGRES_HOST=remote
POSTGRES_HOST=localhost export ROLE=local
HOST
cat > "$tmp/continued" <<'HOST'
DB=local
DBhost=remote
POSTGRES_HOST=$DB\
host
HOST
printf 'POSTGRES_HOST=localhost\r\n' > "$tmp/crlf"
for case_name in scoped continued crlf; do
  cat "$tmp/references" "$tmp/$case_name" > .env.test
  refuse 'Use only assignments' make cli-test
done
mv "$tmp/stale" .env.test
refuse 'POSTGRES_PORT' make cli-test
refuse 'running db container' E2E_ALLOW_WORKTREE=1 make smoke
refuse 'running db container' DEV_STACK_ROOT=. make check-test-db
rm .env.test
run DEV_STACK_ROOT="$tmp/other" make check-test-db
[ "$rc" = 0 ] || { echo "explicit worktree DB check failed"; exit 1; }
grep -qx 'POSTGRES_PORT=15433' .env.test
grep -Fq "Selected stack $tmp/other at " "$tmp/log"
echo "local test launchers passed"
