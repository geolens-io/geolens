#!/bin/sh
# Regression test: the installer must not ship or default
# to weak credentials. Verifies that generate_password() produces a strong,
# class-diverse value and that install.sh generates POSTGRES_PASSWORD and the
# admin password instead of keeping the public defaults `geolens` / `admin`.
set -eu

INSTALL_SH="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/install.sh"
[ -f "$INSTALL_SH" ] || { echo "FAIL: cannot find install.sh at $INSTALL_SH"; exit 1; }

# --- behavioral: extract and exercise generate_password() in isolation ---------
fns="$(mktemp)"
# Extract from generate_jwt_secret() up to (but not including) check_port().
awk '/^generate_jwt_secret\(\) \{/{f=1} /^check_port\(\) \{/{f=0} f{print}' \
  "$INSTALL_SH" >"$fns"
fail() { echo "$*" >&2; exit 1; }  # stub the helper the functions may call
# shellcheck disable=SC1090
. "$fns"
rm -f "$fns"

pw="$(generate_password)"
[ "${#pw}" -ge 16 ] || { echo "FAIL: generated password too short (${#pw})"; exit 1; }
[ "$pw" != "admin" ] || { echo "FAIL: generated password is 'admin'"; exit 1; }
[ "$pw" != "geolens" ] || { echo "FAIL: generated password is 'geolens'"; exit 1; }
printf '%s' "$pw" | grep -q '[a-z]' || { echo "FAIL: no lowercase in password"; exit 1; }
printf '%s' "$pw" | grep -q '[A-Z]' || { echo "FAIL: no uppercase in password"; exit 1; }
printf '%s' "$pw" | grep -q '[0-9]' || { echo "FAIL: no digit in password"; exit 1; }
printf '%s' "$pw" | grep -q '[^A-Za-z0-9]' || { echo "FAIL: no symbol in password"; exit 1; }
# .env / connection-string safety: must not contain = $ " ' @ : / or whitespace.
case "$pw" in
  *=* | *'$'* | *'"'* | *"'"* | *@* | *:* | */* | *' '*)
    echo "FAIL: generated password contains an unsafe character"; exit 1 ;;
esac

# --- structural: install.sh no longer defaults to weak credentials -------------
if grep -q "prompt_value 'Admin password' 'admin'" "$INSTALL_SH"; then
  echo "FAIL: install.sh still defaults the admin password to 'admin' (SEC-011)"; exit 1
fi
grep -q 'Generated POSTGRES_PASSWORD' "$INSTALL_SH" \
  || { echo "FAIL: install.sh does not generate POSTGRES_PASSWORD (SEC-010)"; exit 1; }
grep -q 'generated_admin_pw=true' "$INSTALL_SH" \
  || { echo "FAIL: install.sh does not generate an admin password (SEC-011)"; exit 1; }

# --- behavioral: POSTGRES_PASSWORD on a new or existing .env -----------------
# Rule: the installer writes POSTGRES_PASSWORD only into a .env this run created
# from the template. An existing .env is never rewritten: it is checked as
# Compose reads it, and an empty value stops the install.
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
pgfns="$work/pgfns.sh"
for fn in generate_jwt_secret generate_password get_env_value get_env_value_decoded update_env_value compose_env_value ensure_postgres_password ensure_bundled_runtime_role ensure_dedicated_signing_keys warn_if_database_volume_exists prompt_value password_digest admin_password_marker ensure_admin_credentials say_generated_admin_login; do
  awk -v fn="$fn" '$0 ~ "^" fn "\\(\\) \\{" {f=1} f{print} f&&/^}/{exit}' "$INSTALL_SH" >>"$pgfns"
done
say() { :; }
warn() { printf 'Warning: %s\n' "$*" >&2; }
# shellcheck disable=SC1090
. "$pgfns"
proj="$work/install"
mkdir -p "$proj/scripts/lib"
cp "$(dirname "$INSTALL_SH")/lib/common.sh" "$proj/scripts/lib/common.sh"
cd "$proj"

# Stub: STUB_VOLUME=1 lists a database volume, STUB_DOCKER_FAIL=1 fails the call.
docker() {
  [ "${STUB_DOCKER_FAIL:-0}" = 1 ] && return 1
  [ "${STUB_VOLUME:-0}" = 1 ] && echo other_pgdata
  return 0
}

# run_ensure ENV_CREATED STUB_VOLUME STUB_DOCKER_FAIL: runs ensure_postgres_password
# in a subshell, so a fail() exit is its rc 1; warnings go to $work/stderr.
run_ensure() {
  (
    unset POSTGRES_PASSWORD
    ENV_CREATED="$1" STUB_VOLUME="$2" STUB_DOCKER_FAIL="$3"
    ensure_postgres_password
  ) 2>"$work/stderr"
}
pg_value() { v="$(compose_env_value POSTGRES_PASSWORD)" && printf '%s' "${v%x}"; }
file_mode() { ls -l .env | cut -c1-10; }
# write_env BODY: a .env holding BODY (printf escapes) with mode 600.
write_env() {
  printf "POSTGRES_USER=geolens\\n$1\\n" >.env
  chmod 600 .env
  cp -p .env "$work/before"
}
unchanged() { cmp -s .env "$work/before" && [ "$(file_mode)" = "-rw-------" ]; }

# A .env this run created gets a generated value in place of the template's.
for body in 'POSTGRES_PASSWORD=' 'POSTGRES_PASSWORD=geolens'; do
  write_env "$body"
  run_ensure true 0 0 || { echo "FAIL: new .env [$body] stopped the install"; exit 1; }
  v="$(pg_value)"
  [ -n "$v" ] && [ "$v" != geolens ] || { echo "FAIL: new .env [$body] was not generated"; exit 1; }
done
write_env 'POSTGRES_PASSWORD='
run_ensure true 1 0 && [ -n "$(pg_value)" ] || { echo "FAIL: an existing volume blocked a new .env"; exit 1; }
grep -q 'already has a database volume' "$work/stderr" || { echo "FAIL: no warning about the existing volume"; exit 1; }
write_env 'POSTGRES_PASSWORD='
run_ensure true 0 1 && [ -n "$(pg_value)" ] || { echo "FAIL: a failed volume listing blocked a new .env"; exit 1; }

# An existing .env that resolves empty stops the install and is left as it was.
for body in 'POSTGRES_PASSWORD=' 'POSTGRES_PASSWORD=""' "POSTGRES_PASSWORD=''" '' \
  'export POSTGRES_PASSWORD=' 'POSTGRES_PASSWORD = ' '  POSTGRES_PASSWORD=' 'POSTGRES_PASSWORD=\r' \
  'POSTGRES_PASSWORD' 'POSTGRES_PASSWORD:' \
  'OTHER="a\nPOSTGRES_PASSWORD=x\nb"'; do
  write_env "$body"
  run_ensure false 0 0 && { echo "FAIL: existing .env [$body] did not stop"; exit 1; }
  unchanged || { echo "FAIL: existing .env [$body] was changed"; exit 1; }
done

# An existing .env that resolves to a value goes on, byte for byte and mode intact.
for body in 'POSTGRES_PASSWORD=existing' 'export POSTGRES_PASSWORD=existing' \
  'POSTGRES_PASSWORD = existing' 'POSTGRES_PASSWORD=\nPOSTGRES_PASSWORD=existing' \
  'POSTGRES_PASSWORD=existing\r' 'POSTGRES_PASSWORD= # set me' \
  'OTHER_PW=abc\nPOSTGRES_PASSWORD=${OTHER_PW}' 'POSTGRES_PASSWORD: existing' \
  'OTHER="a\nPOSTGRES_PASSWORD=\nb"\nPOSTGRES_PASSWORD=existing' 'POSTGRES_PASSWORD=geolens' \
  'POSTGRES_PASSWORD=${UNSET_IN_THIS_TEST}'; do
  write_env "$body"
  run_ensure false 1 0 || { echo "FAIL: existing .env [$body] stopped the install"; exit 1; }
  unchanged || { echo "FAIL: existing .env [$body] was changed"; exit 1; }
done
write_env 'POSTGRES_PASSWORD=geolens'
run_ensure false 0 0 && grep -q "public default 'geolens'" "$work/stderr" \
  || { echo "FAIL: no warning for the published default"; exit 1; }

write_env 'POSTGRES_PASSWORD="unterminated'
run_ensure false 0 0 && { echo "FAIL: an unreadable line did not stop"; exit 1; }
unchanged || { echo "FAIL: an unreadable line was changed"; exit 1; }

# A value exported in the shell wins over .env, as in Compose.
write_env 'POSTGRES_PASSWORD='
( POSTGRES_PASSWORD=from-shell; export POSTGRES_PASSWORD; ENV_CREATED=false; ensure_postgres_password ) \
  || { echo "FAIL: a value exported in the shell stopped the install"; exit 1; }
( POSTGRES_PASSWORD=from-shell; export POSTGRES_PASSWORD; ENV_CREATED=true; ensure_postgres_password ) \
  || { echo "FAIL: a value exported in the shell stopped a new install"; exit 1; }
unchanged || { echo "FAIL: .env was written although the shell value wins"; exit 1; }
( POSTGRES_PASSWORD=; export POSTGRES_PASSWORD; ENV_CREATED=false; ensure_postgres_password ) 2>/dev/null \
  && { echo "FAIL: an empty value exported in the shell did not stop"; exit 1; }

# A checkout without the Compose-compatible reader never stops or writes on an
# existing .env.
mv scripts/lib/common.sh "$work/common.sh"
for body in 'export POSTGRES_PASSWORD=existing' 'POSTGRES_PASSWORD='; do
  write_env "$body"
  run_ensure false 0 0 && unchanged || { echo "FAIL: [$body] without the reader stopped or changed .env"; exit 1; }
done
mv "$work/common.sh" scripts/lib/common.sh

# An earlier release's Compose file may not support splitting the two logins.
(
  unset GEOLENS_DEV_INSTALL POSTGRES_PASSWORD POSTGRES_USER POSTGRES_DB GEOLENS_RUNTIME_DB_ROLE \
    GEOLENS_RUNTIME_DB_PASSWORD DATABASE_URL_OVERRIDE MIGRATION_DATABASE_URL_OVERRIDE \
    TILE_DATABASE_URL_OVERRIDE GEOLENS_MIGRATION_DB_ROLE GEOLENS_API_RUN_MIGRATIONS \
    GEOLENS_TENANCY_MODE GEOLENS_MIGRATION_DB_LOCAL GEOLENS_RUNTIME_DB_ROLE_ADOPT_EXISTING
  compose() { printf 'name: %s\n' "$project_name"; return "${config_rc:-0}"; }
  project_name=fixture
  docker() { [ "$volume" = unknown ] && return 1; echo "$volume"; }
  ENV_CREATED=true
  volume=other_pgdata
  bootstrap="$(generate_password)"
  write_env "POSTGRES_DB=geolens\nPOSTGRES_PASSWORD=$bootstrap"
  ensure_bundled_runtime_role
  unchanged || fail "changed login on an older release"
  cp "$(dirname "$INSTALL_SH")/../docker-compose.prod.yml" .
  cp "$(dirname "$INSTALL_SH")/lib/configure-runtime-db-role.sh" scripts/lib/
  for volume in fixture_pgdata unknown; do
    ensure_bundled_runtime_role
    unchanged || fail "changed login on existing or unknown volume"
  done
  volume=123_pgdata
  for project_name in '"123"' "'123'"; do
    ensure_bundled_runtime_role
    unchanged || fail "changed login on an existing numeric project's volume"
  done
  volume=other_pgdata
  project_name='"123'
  ensure_bundled_runtime_role
  unchanged || fail "changed login with an invalid Compose project name"
  project_name=fixture
  (config_rc=1; ensure_bundled_runtime_role)
  unchanged || fail "trusted partial output from failed Compose config"

  # The same numeric project without a volume should reach the write.
  # Fail the rename that would publish the runtime password.
  project_name='"123"'
  if (
    # shellcheck disable=SC2329 # The sourced installer calls mv.
    mv() {
      if grep -q '^GEOLENS_RUNTIME_DB_PASSWORD=.' "$1"; then return 1; fi
      command mv "$@"
    }
    ensure_bundled_runtime_role
  ); then
    fail "ignored a database settings write failure"
  fi
  unchanged || fail "published partial database settings"
  [ -z "$(find . -name '.env.tmp.*')" ] || fail "left staged credentials behind"

  ENV_CREATED=false
  ensure_bundled_runtime_role
  unchanged || fail "changed login on an existing install"
  ENV_CREATED=true
  (export GEOLENS_DEV_INSTALL=1; ensure_bundled_runtime_role)
  unchanged || fail "changed development credentials"
  (export DATABASE_URL_OVERRIDE=; ensure_bundled_runtime_role)
  unchanged || fail "ignored exported URL override"
  (export GEOLENS_TENANCY_MODE=multi_tenant; ensure_bundled_runtime_role)
  unchanged || fail "changed multi-tenant credentials"
  # Run the whole prebuilt path, including the call that persists the login.
  mkdir "$work/bin"
  cp "$(dirname "$INSTALL_SH")/tests/installer-docker.sh" "$work/bin/docker"
  cat > "$work/bin/git" <<'GIT'
#!/bin/sh
case "$1" in
  symbolic-ref) exit 1 ;;
  describe) echo v1.0.0 ;;
  *) exit 1 ;;
esac
GIT
  chmod +x "$work/bin/git" "$work/bin/docker"
  touch docker-compose.yml
  mv .env .env.example
  printf 'GEOLENS_ADMIN_USERNAME=admin\nGEOLENS_ADMIN_PASSWORD=%s\n' "$(generate_password)" >> .env.example
  env -i PATH="$work/bin:$PATH" GEOLENS_REPO_URL=file:///fixture \
    sh "$INSTALL_SH" </dev/null > "$work/runtime-output" 2>&1
  runtime="$(get_env_value GEOLENS_RUNTIME_DB_PASSWORD)"
  [ "${#runtime}" -ge 32 ] && [ "$runtime" != "$bootstrap" ] || fail "missing distinct runtime login"
  [ "$(get_env_value GEOLENS_RUNTIME_DB_ROLE)" = geolens_app ] || fail "missing runtime role"
  [ "$(get_env_value GEOLENS_MIGRATION_DB_ROLE)" = geolens ] || fail "wrong migration owner"
  [ "$(get_env_value GEOLENS_API_RUN_MIGRATIONS)" = false ] || fail "API might run migrations"
  [ "$(get_env_value DATABASE_URL_OVERRIDE)" = "postgresql://geolens_app:$runtime@db:5432/geolens" ] || fail "incorrect runtime URL"
  [ "$(get_env_value MIGRATION_DATABASE_URL_OVERRIDE)" = "postgresql://geolens:$bootstrap@db:5432/geolens" ] || fail "incorrect migration URL"
  [ "$(file_mode)" = "-rw-------" ] || fail "lost private mode"
  case "$(cat "$work/runtime-output")" in
    *"$runtime"*|*"$bootstrap"*) fail "logged a database password" ;;
  esac
)

# TILE_SIGNING_SECRET and SESSION_SECRET_KEY: generated, distinct and 32+ long
# only for a .env this run created; an existing .env stays byte-identical.
write_env 'POSTGRES_PASSWORD=x'
( ENV_CREATED=true; ensure_dedicated_signing_keys ) \
  || { echo "FAIL: ensure_dedicated_signing_keys failed on a new .env"; exit 1; }
tile_v="$(get_env_value TILE_SIGNING_SECRET)"; sess_v="$(get_env_value SESSION_SECRET_KEY)"
[ "${#tile_v}" -ge 32 ] && [ "${#sess_v}" -ge 32 ] && [ "$tile_v" != "$sess_v" ] \
  || { echo "FAIL: a new .env did not get two distinct 32+ character keys"; exit 1; }
[ "$(file_mode)" = "-rw-------" ] || { echo "FAIL: a new .env lost mode 600"; exit 1; }
write_env 'POSTGRES_PASSWORD=x'
( ENV_CREATED=false; ensure_dedicated_signing_keys )
unchanged || { echo "FAIL: an existing .env was changed by the signing keys step"; exit 1; }
write_env 'TILE_SIGNING_SECRET=keepme'
( ENV_CREATED=true; ensure_dedicated_signing_keys )
[ "$(get_env_value TILE_SIGNING_SECRET)" = keepme ] && [ -n "$(get_env_value SESSION_SECRET_KEY)" ] \
  || { echo "FAIL: a key already set in a new .env was replaced"; exit 1; }

# GEOLENS_ADMIN_PASSWORD_GENERATED=true only when this run generated the admin
# password, and it holds that password's digest; an operator's own password turns a stale value off.
marks_env_password() {
  [ "$(get_env_value GEOLENS_ADMIN_PASSWORD_GENERATED)" = "$(password_digest "$(get_env_value GEOLENS_ADMIN_PASSWORD)")" ] \
    && [ "$(get_env_value GEOLENS_ADMIN_PASSWORD_GENERATED)" != true ]
}
run_admin() {
  ( unset GEOLENS_ADMIN_USERNAME GEOLENS_ADMIN_PASSWORD; HAS_TTY=false
    [ -n "${1:-}" ] && GEOLENS_ADMIN_PASSWORD="$1"
    ensure_admin_credentials )
}
mkdir -p backend/app/core
printf '    geolens_admin_password_generated: str = "false"\n' >backend/app/core/config.py
write_env 'GEOLENS_ADMIN_USERNAME=\nGEOLENS_ADMIN_PASSWORD='
run_admin
marks_env_password && [ -n "$(get_env_value GEOLENS_ADMIN_PASSWORD)" ] \
  || { echo "FAIL: a generated admin password was not marked generated"; exit 1; }
# A checkout whose settings read the marker as a boolean gets `true`, not a digest.
printf '    geolens_admin_password_generated: bool = False\n' >backend/app/core/config.py
write_env 'GEOLENS_ADMIN_USERNAME=\nGEOLENS_ADMIN_PASSWORD='
run_admin
[ "$(get_env_value GEOLENS_ADMIN_PASSWORD_GENERATED)" = true ] \
  || { echo "FAIL: an older checkout's generated admin password got a digest marker"; exit 1; }
printf '    geolens_admin_password_generated: str = "false"\n' >backend/app/core/config.py
write_env 'GEOLENS_ADMIN_USERNAME=\nGEOLENS_ADMIN_PASSWORD='
( export GEOLENS_DEV_INSTALL=1; run_admin )
[ -z "$(get_env_value GEOLENS_ADMIN_PASSWORD_GENERATED)" ] && [ -n "$(get_env_value GEOLENS_ADMIN_PASSWORD)" ] \
  || { echo "FAIL: make dev-init's generated admin password was marked generated"; exit 1; }
write_env 'GEOLENS_ADMIN_USERNAME=\nGEOLENS_ADMIN_PASSWORD='
run_admin 'Operator-Chosen-1'
[ -z "$(get_env_value GEOLENS_ADMIN_PASSWORD_GENERATED)" ] \
  || { echo "FAIL: an operator's admin password was marked generated"; exit 1; }
write_env 'GEOLENS_ADMIN_USERNAME=\nGEOLENS_ADMIN_PASSWORD=\nGEOLENS_ADMIN_PASSWORD_GENERATED=true'
run_admin 'Operator-Chosen-1'
[ "$(get_env_value GEOLENS_ADMIN_PASSWORD_GENERATED)" = false ] \
  || { echo "FAIL: a stale generated marker survived an operator's password"; exit 1; }
# The closing banner promises a password change only where the marker is written.
# say_generated_admin_login reads generated_admin_pw from the caller.
# shellcheck disable=SC2034
banner="$( say() { printf '%s\n' "$*"; }; generated_admin_pw=true; say_generated_admin_login )"
case "$banner" in *"choose a new password"*) ;; *) echo "FAIL: the banner left out the first sign-in password change"; exit 1 ;; esac
# shellcheck disable=SC2034
banner="$( say() { printf '%s\n' "$*"; }; generated_admin_pw=true; GEOLENS_DEV_INSTALL=1; say_generated_admin_login )"
case "$banner" in *"new password"*) echo "FAIL: make dev-init's banner promised a password change"; exit 1 ;; esac

# A run stopped right after the credentials are written, then rerun, still
# leaves the generated password marked.
write_env 'GEOLENS_ADMIN_USERNAME=\nGEOLENS_ADMIN_PASSWORD='
( say() { case "$1" in Generated*) exit 1 ;; esac; }
  run_admin ) || true
run_admin
marks_env_password && [ -n "$(get_env_value GEOLENS_ADMIN_PASSWORD)" ] \
  || { echo "FAIL: an install stopped after the credentials left the generated password unmarked"; exit 1; }
write_env 'GEOLENS_ADMIN_USERNAME=admin\nGEOLENS_ADMIN_PASSWORD=kept'
run_admin
unchanged || { echo "FAIL: existing admin credentials were changed"; exit 1; }

echo "PASS: install.sh secret generation (SEC-010 / SEC-011)"
