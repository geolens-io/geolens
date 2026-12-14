#!/bin/sh
# Run the local launchers in two synthetic checkouts, without Docker or a browser.
set -eu
root=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
tmp=$(cd "$tmp" && pwd -P)
mkdir -p "$tmp/bin" "$tmp/site/scripts/lib" "$tmp/other"
cp "$root/Makefile" "$root/.env.test.example" "$tmp/site/"
cp "$root/scripts/lib/common.sh" "$tmp/site/scripts/lib/"
cp "$root/scripts/dev-test.py" "$tmp/site/scripts/"
cd "$tmp/site"

cat > "$tmp/bin/git" <<'GIT'
#!/bin/sh
case "$PWD" in */other) echo abc111 ;; *) echo abc222 ;; esac
GIT
cat > "$tmp/bin/docker" <<'DOCKER'
#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["context", "inspect"]:
    print(os.getenv("ENDPOINT", "unix:///var/run/docker.sock"))
elif args[:3] == ["compose", "ps", "-q"]:
    print(args[-1])
elif args[0] == "inspect":
    service = args[-1]
    path, dest, port, host = {
        "frontend": ("frontend", "/app", 5173, 18180),
        "api": ("backend/app", "/app/app", 8000, 18181),
        "worker": ("backend/app", "/app/app", None, None),
        "db": ("db/postgresql.conf", "/etc/postgresql/custom.conf", 5432, 15433),
    }[service]
    root = os.getcwd()
    if os.getenv("WRONG") == service:
        root = os.path.join(os.environ["FIXTURE"], "other")
    mounts = [{"Type":"bind","Source":f"{root}/{path}","Destination":dest}]
    if service == "api":
        mounts.append({"Type":"bind","Source":f"{root}/backend/tests","Destination":"/app/tests"})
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
[ "$GEOLENS_ADMIN_USERNAME" = 'test user' ]
[ "$GEOLENS_ADMIN_PASSWORD" = "$EXPECTED" ]
printf '%s\n' "$GEOLENS_ADMIN_USERNAME" "$GEOLENS_ADMIN_PASSWORD"
[ "${E2E_ALLOW_WORKTREE:-}" = "${ACK:-}" ]
printf '%s\n' "$*" > "$FIXTURE/args"
exit "${EXIT_CODE:-0}"
RUNNER
cp "$tmp/bin/npm" "$tmp/bin/npx"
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
run() {
  rm -f "$tmp/launched"
  rc=0
  env -i PATH="$tmp/bin:$PATH" FIXTURE="$tmp" EXPECTED="$pw" "$@" > "$tmp/log" 2>&1 || rc=$?
  if grep -Fq -e "$pw" -e "test user" "$tmp/log" || [ -f sourced ]; then echo "unsafe credential handling"; exit 1; fi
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
echo "local test launchers passed"
