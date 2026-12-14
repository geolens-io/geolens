#!/bin/sh
# Regression test for the installer release-tag checkout (scripts/install.sh).
#
# Guards the fix for the branch/tag shadowing vulnerability: `git clone --branch
# <name>` resolves <name> as a branch before a tag, so a remote branch named
# identically to a release tag could be built by fresh installs instead of the
# tag. The installer must check out release tags by their fully-qualified
# refs/tags/ ref, which a same-named branch cannot shadow.
#
# Pure shell + git: no Docker, no DB, no network (uses file:// remotes and a
# fake `docker` shim). Runnable locally and in CI.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_SH="$SCRIPT_DIR/../install.sh"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT INT TERM

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok %d - %s\n' "$((PASS + FAIL))" "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'not ok %d - %s\n' "$((PASS + FAIL))" "$1"; }

# Deterministic git invocation: pin default branch + identity + disable commit/tag
# signing, so fixture creation does not depend on (or fail under) the runner's
# global git config (e.g. a global commit.gpgsign=true with no key).
g() {
  git -c init.defaultBranch=main -c user.email=ci@geolens.test -c user.name=ci \
      -c commit.gpgsign=false -c tag.gpgsign=false "$@"
}

# The real git binary, captured before any PATH shim is prepended (the atomicity
# case below runs the installer with a git wrapper that fails only `fetch`).
REAL_GIT="$(command -v git)"

# Exercise the same service inventory for source and image installs.
SHIM="$WORK/bin"
mkdir -p "$SHIM"
cp "$SCRIPT_DIR/installer-docker.sh" "$SHIM/docker"
chmod +x "$SHIM/docker"

seed_common() {
  printf 'JWT_SECRET_KEY=\nDB_PORT=5434\nAPI_PORT=8001\nFRONTEND_PORT=8080\n' > .env.example
  printf 'services: {}\n' > docker-compose.yml
  mkdir -p db scripts/lib backend/app/api backend/alembic frontend/src
  touch db/postgresql.conf scripts/init-db.sh scripts/lib/configure-runtime-db-role.sh \
    scripts/backup-entrypoint.sh backend/app/api/main.py backend/alembic/env.py frontend/src/main.ts
  chmod 755 scripts/init-db.sh scripts/lib/configure-runtime-db-role.sh scripts/backup-entrypoint.sh
}

# --- Remote A: annotated release tag v9.9.9 (the real-world tag shape) shadowed
#     by a same-named malicious branch; plus a normal feature branch. ---
SRC="$WORK/src"
mkdir -p "$SRC"
g init -q "$SRC"
(
  cd "$SRC" || exit 1
  seed_common
  printf 'DEFAULT\n' > marker.txt
  g add -A && g commit -qm c1
  printf 'TAG_RELEASE\n' > marker.txt
  g add -A && g commit -qm c2
  g tag -a v9.9.9 -m 'release 9.9.9'   # annotated, like real GeoLens releases
  g tag -a v9.8.0 -m 'release 9.8.0' HEAD~1
  g checkout -q -b v9.9.9               # malicious branch shadowing the tag
  printf 'MALICIOUS_BRANCH\n' > marker.txt
  g add -A && g commit -qm c3
  g checkout -q -b feature-x main
  printf 'FEATURE_X\n' > marker.txt
  g add -A && g commit -qm c4
  g checkout -q -b linked
  mkdir "$WORK/external"
  (umask 077 && touch "$WORK/external/postgresql.conf")
  g mv db saved-db && ln -s "$WORK/external" db
  g add db && g commit -qm linked
  g checkout -q main
)
REMOTE="$WORK/remote.git"
g clone -q --bare "$SRC" "$REMOTE" 2>/dev/null

# --- Remote B: no semver tags (exercises the default-branch fallback). ---
SRC2="$WORK/src2"
mkdir -p "$SRC2"
g init -q "$SRC2"
(
  cd "$SRC2" || exit 1
  seed_common
  printf 'DEFAULT_BRANCH\n' > marker.txt
  g add -A && g commit -qm only
)
NOTAGS="$WORK/notags.git"
g clone -q --bare "$SRC2" "$NOTAGS" 2>/dev/null

# --- Remote C: a real release tag v1.2.0 plus a NESTED decoy tag
#     refs/tags/decoy/v9.9.99 whose basename (v9.9.99) sorts above the real
#     release. A correct resolver matches the full refs/tags/ ref and ignores it.
SRC3="$WORK/src3"
mkdir -p "$SRC3"
g init -q "$SRC3"
(
  cd "$SRC3" || exit 1
  seed_common
  printf 'REAL_REL\n' > marker.txt
  g add -A && g commit -qm c1
  g tag -a v1.2.0 -m 'release 1.2.0'
  printf 'DECOY\n' > marker.txt
  g add -A && g commit -qm c2
  g tag -a decoy/v9.9.99 -m 'nested decoy'   # refs/tags/decoy/v9.9.99
  g checkout -q main
)
DECOY="$WORK/decoy.git"
g clone -q --bare "$SRC3" "$DECOY" 2>/dev/null

# Run the real installer non-interactively with the docker shim on PATH.
# $1 = case name, $2 = repo url, $3 = optional GEOLENS_REF, $4 = optional destination
run_installer() {
  _name="$1"; _url="$2"; _ref="${3:-}"
  _dir="$WORK/run-$_name"
  mkdir -p "$_dir"
  if [ -n "$_ref" ]; then _refenv="GEOLENS_REF=$_ref"; else _refenv="GEOLENS_REF="; fi
  ( cd "$_dir" \
    && umask "${INSTALL_UMASK:-077}" \
    && env "PATH=$SHIM:$PATH" "$_refenv" \
         GEOLENS_REPO_URL="$_url" \
         GEOLENS_INSTALL_DIR="${4:-$_dir/install}" \
         GEOLENS_ADMIN_USERNAME=admin GEOLENS_ADMIN_PASSWORD=admin \
         sh "$INSTALL_SH" </dev/null > "$_dir/out.txt" 2>&1 )
  echo $? > "$_dir/code.txt"
}

marker_of() { cat "$WORK/run-$1/install/marker.txt" 2>/dev/null; }
expect_exit0() {  # assert a case completed cleanly (catches post-checkout regressions)
  if [ "$(cat "$WORK/run-$1/code.txt")" = "0" ]; then
    ok "$1 installer exits 0"
  else
    bad "$1 installer exit=$(cat "$WORK/run-$1/code.txt")"
  fi
}

# 1) PRIMARY GUARD: auto-resolve must check out the release TAG, never the
#    same-named shadow branch.
run_installer auto "file://$REMOTE"
if [ "$(marker_of auto)" = "TAG_RELEASE" ]; then
  ok "auto-resolve checks out the release tag, not the shadowing branch"
else
  bad "auto-resolve installed '$(marker_of auto)' (expected TAG_RELEASE)"
  sed 's/^/    # /' "$WORK/run-auto/out.txt"
fi
if [ "$(cat "$WORK/run-auto/code.txt")" = "0" ]; then
  ok "auto-resolve installer exits 0"
else
  bad "auto-resolve installer exit=$(cat "$WORK/run-auto/code.txt")"
fi
if grep -q 'Installing release v9.9.9' "$WORK/run-auto/out.txt"; then
  ok "auto-resolve announces the highest release tag (v9.9.9)"
else
  bad "auto-resolve did not announce 'Installing release v9.9.9'"
fi

# 2) Explicit tag pin must also take the shadow-safe path.
run_installer pin "file://$REMOTE" v9.9.9
if [ "$(marker_of pin)" = "TAG_RELEASE" ]; then
  ok "explicit GEOLENS_REF=<tag> checks out the tag (shadow-safe)"
else
  bad "tag pin installed '$(marker_of pin)' (expected TAG_RELEASE)"
fi
expect_exit0 pin

# 3) Non-tag GEOLENS_REF must still track the branch (no regression).
run_installer branch "file://$REMOTE" feature-x
if [ "$(marker_of branch)" = "FEATURE_X" ]; then
  ok "GEOLENS_REF=<branch> still tracks the branch"
else
  bad "branch override installed '$(marker_of branch)' (expected FEATURE_X)"
fi
expect_exit0 branch

# 4) No release tags => default-branch fallback.
run_installer notags "file://$NOTAGS"
if [ "$(marker_of notags)" = "DEFAULT_BRANCH" ]; then
  ok "no-tags remote falls back to the default branch"
else
  bad "no-tags fallback installed '$(marker_of notags)' (expected DEFAULT_BRANCH)"
fi
expect_exit0 notags

# 5) ATOMICITY: a tag-path fetch failure must leave NO INSTALL_DIR behind, so a
#    re-run is not wedged (the tag checkout builds in a temp dir and only moves
#    into place on success). Inject the failure with a git wrapper that fails
#    only `fetch` (ls-remote classification still passes through to real git).
FAILBIN="$WORK/failbin"
mkdir -p "$FAILBIN"
printf '#!/bin/sh\nexit 0\n' > "$FAILBIN/docker"
chmod +x "$FAILBIN/docker"
{
  printf '#!/bin/sh\n'
  printf 'for a in "$@"; do\n'
  printf '  if [ "$a" = fetch ]; then echo "fatal: simulated fetch failure" >&2; exit 128; fi\n'
  printf 'done\n'
  printf 'exec %s "$@"\n' "$REAL_GIT"
} > "$FAILBIN/git"
chmod +x "$FAILBIN/git"
atomic_dir="$WORK/run-atomic"
mkdir -p "$atomic_dir"
( cd "$atomic_dir" \
  && env "PATH=$FAILBIN:$PATH" GEOLENS_REPO_URL="file://$REMOTE" GEOLENS_REF=v9.9.9 \
       GEOLENS_INSTALL_DIR="$atomic_dir/install" \
       GEOLENS_ADMIN_USERNAME=admin GEOLENS_ADMIN_PASSWORD=admin \
       sh "$INSTALL_SH" </dev/null > "$atomic_dir/out.txt" 2>&1 )
atomic_code=$?
if [ "$atomic_code" -ne 0 ] && [ ! -e "$atomic_dir/install" ]; then
  ok "failed tag fetch exits non-zero and leaves no INSTALL_DIR (atomic, re-runnable)"
else
  bad "fetch failure was not atomic (exit=$atomic_code, INSTALL_DIR exists=$([ -e "$atomic_dir/install" ] && echo yes || echo no))"
  sed 's/^/    # /' "$atomic_dir/out.txt"
fi

# 6) SLASH-TAG DECOY: a nested refs/tags/decoy/v9.9.99 must NOT outrank the real
#    top-level v1.2.0 release (basename matching would pick the decoy, mis-announce
#    it, then fail the fetch).
run_installer decoy "file://$DECOY"
if [ "$(marker_of decoy)" = "REAL_REL" ]; then
  ok "nested decoy tag is ignored; real top-level release is installed"
else
  bad "decoy test installed '$(marker_of decoy)' (expected REAL_REL)"
  sed 's/^/    # /' "$WORK/run-decoy/out.txt"
fi
if grep -q 'Installing release v1.2.0' "$WORK/run-decoy/out.txt"; then
  ok "decoy test announces the real release (v1.2.0), not the decoy"
else
  bad "decoy test announced the wrong release"
fi

# 7) FAIL-CLOSED: if the tag list cannot be queried for an explicit tag-shaped
#    GEOLENS_REF, the installer must FAIL — never silently fall back to the
#    shadowable `clone --branch`. Inject via a git wrapper that fails only
#    `ls-remote` (clone/fetch pass through), against Remote A where a v9.9.9
#    branch shadows the v9.9.9 tag: pre-fix code would clone the malicious branch.
NOLSBIN="$WORK/nolsbin"
mkdir -p "$NOLSBIN"
printf '#!/bin/sh\nexit 0\n' > "$NOLSBIN/docker"
chmod +x "$NOLSBIN/docker"
{
  printf '#!/bin/sh\n'
  printf 'for a in "$@"; do\n'
  printf '  if [ "$a" = ls-remote ]; then echo "fatal: simulated ls-remote failure" >&2; exit 128; fi\n'
  printf 'done\n'
  printf 'exec %s "$@"\n' "$REAL_GIT"
} > "$NOLSBIN/git"
chmod +x "$NOLSBIN/git"
fc_dir="$WORK/run-failclosed"
mkdir -p "$fc_dir"
( cd "$fc_dir" \
  && env "PATH=$NOLSBIN:$PATH" GEOLENS_REPO_URL="file://$REMOTE" GEOLENS_REF=v9.9.9 \
       GEOLENS_INSTALL_DIR="$fc_dir/install" \
       GEOLENS_ADMIN_USERNAME=admin GEOLENS_ADMIN_PASSWORD=admin \
       sh "$INSTALL_SH" </dev/null > "$fc_dir/out.txt" 2>&1 )
fc_code=$?
if [ "$fc_code" -ne 0 ] && [ ! -e "$fc_dir/install" ]; then
  ok "unqueryable remote with an explicit tag ref fails closed (no shadowable fallback)"
else
  bad "fail-closed not honored (exit=$fc_code, INSTALL_DIR exists=$([ -e "$fc_dir/install" ] && echo yes || echo no))"
  sed 's/^/    # /' "$fc_dir/out.txt"
fi

# The official URL always resolves to a local fixture, including in a fresh
# git init. A failed smoke left v1.38.0 on the remote without a release.
OFFICIAL=https://github.com/geolens-io/geolens.git
(
  cd "$SRC2" || exit 1
  cp docker-compose.yml docker-compose.prod.yml
  echo VERIFIED > marker.txt
  g add -A && g commit -qm published && g tag v1.37.0
  echo FAILED > marker.txt
  g add -A && g commit -qm failed && g tag v1.38.0 && g tag v1.39.0-rc.1
)
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="url.file://$SRC2.insteadOf" GIT_CONFIG_VALUE_0="$OFFICIAL" GIT_ALLOW_PROTOCOL=file
cat > "$SHIM/curl" <<'CURL'
#!/bin/sh
case "$*" in *https://github.com/geolens-io/geolens/releases/latest*) ;; *) exit 1 ;; esac
echo request >> requests
echo "https://github.com/geolens-io/geolens/releases/tag/${PUBLISHED:-v1.37.0}"
exit "${CURL_RC:-0}"
CURL
chmod +x "$SHIM/curl"
run_installer official "$OFFICIAL"
expect_exit0 official
official="$WORK/run-official/install"
if [ "$(marker_of official)" = VERIFIED ] && [ "$(cat "$WORK/run-official/requests")" = request ] &&
   grep -qx 'GEOLENS_VERSION=1.37.0' "$official/.env" &&
   grep -qx '1.37.0 compose -f docker-compose.prod.yml up -d' "$official/docker.log"; then
  ok "official checkout and images use one published stable release"
else bad "official installer selected the wrong release"; fi

( PULL_RC=1 run_installer unavailable "$OFFICIAL" )
expect_exit0 unavailable
if [ "$(marker_of unavailable)" = VERIFIED ] &&
   grep -qx '1.37.0 compose -f docker-compose.prod.yml pull --ignore-buildable' "$WORK/run-unavailable/install/docker.log" &&
   grep -qx 'source compose -f docker-compose.yml up -d' "$WORK/run-unavailable/install/docker.log"; then
  ok "failed image pull builds the same published checkout"
else bad "failed image pull lost the verified release"; fi

for scenario in offline prerelease; do
  if [ "$scenario" = offline ]; then
    ( CURL_RC=1 run_installer "$scenario" "$OFFICIAL" )
  else
    ( PUBLISHED=v1.39.0-rc.1 run_installer "$scenario" "$OFFICIAL" )
  fi
  if [ "$(cat "$WORK/run-$scenario/code.txt")" != 0 ] && [ ! -e "$WORK/run-$scenario/install" ]; then
    ok "$scenario release metadata stops before checkout"
  else bad "$scenario release lookup installed a fallback"; fi
done

( CURL_RC=1 run_installer explicit "$OFFICIAL" v1.38.0 )
expect_exit0 explicit
if [ "$(marker_of explicit)" = FAILED ] && [ ! -e "$WORK/run-explicit/requests" ]; then
  ok "explicit ref bypasses latest release metadata"
else bad "explicit tag override was ignored"; fi
( CURL_RC=1 run_installer main "$OFFICIAL" main )
expect_exit0 main
if [ ! -e "$WORK/run-main/requests" ] && grep -qx 'source compose -f docker-compose.yml up -d' "$WORK/run-main/install/docker.log"; then
  ok "an explicit branch remains a source build even at a tagged commit"
else bad "branch install used a release tag"; fi

has_mode() { [ -n "$(find "$1" -prune -perm "$2" -print)" ]; }
run_installer nested "file://$REMOTE" v9.9.9 apps/geolens
if [ "$(cat "$WORK/run-nested/code.txt")" = 0 ] && has_mode "$WORK/run-nested/apps" 700 &&
   has_mode "$WORK/run-nested/apps/geolens/.env" 600; then
  ok "a nested destination creates missing parents under the caller's mask"
else bad "nested destination failed or widened permissions"; fi

run_installer trailing "file://$REMOTE" feature-x install///
if [ "$(cat "$WORK/run-trailing/code.txt")" = 0 ] && [ "$(marker_of trailing)" = FEATURE_X ] &&
   has_mode "$WORK/run-trailing/install" 700; then
  ok "a trailing slash still stages the checkout beside its destination"
else bad "trailing slash broke the install"; fi

mkdir "$WORK/run-symlink"
ln -s "$WORK/run-branch/install" "$WORK/run-symlink/install"
run_installer symlink "file://$REMOTE" feature-x install/
if [ "$(cat "$WORK/run-symlink/code.txt")" != 0 ] &&
   grep -q 'Refusing a symlink' "$WORK/run-symlink/out.txt"; then
  ok "a trailing slash cannot disguise a symlink to an existing checkout"
else bad "installer followed a symlinked destination"; fi

for scenario in official unavailable branch notags; do
  root="$WORK/run-$scenario/install"
  if has_mode "$root" 700 && has_mode "$root/.env" 600 &&
     has_mode "$root/marker.txt" 600 &&
     has_mode "$root/db/postgresql.conf" 644 &&
     has_mode "$root/scripts/init-db.sh" 755 &&
     has_mode "$root/scripts/lib/configure-runtime-db-role.sh" 755; then
    ok "$scenario gives Postgres access while keeping the checkout private under umask 077"
  else bad "$scenario has unsafe or unreadable checkout modes"; fi
  [ "$scenario" != official ] || continue
  if has_mode "$root/backend/app" 755 && has_mode "$root/backend/app/api" 755 &&
     has_mode "$root/backend/app/api/main.py" 644 &&
     has_mode "$root/backend/alembic/env.py" 644 &&
     has_mode "$root/frontend" 755 &&
     has_mode "$root/frontend/src/main.ts" 644 &&
     has_mode "$root/scripts" 755 && has_mode "$root/scripts/backup-entrypoint.sh" 755; then
    ok "$scenario makes source service mounts readable under umask 077"
  else bad "$scenario broke source mounts"; fi
done

run_installer linked "file://$REMOTE" linked
if [ "$(cat "$WORK/run-linked/code.txt")" != 0 ] && [ ! -e "$WORK/run-linked/install" ] &&
   has_mode "$WORK/external/postgresql.conf" 600; then
  ok "a symlinked mount parent stops the install without touching its target"
else bad "installer trusted a symlinked mount"; fi

chmod 600 "$WORK/run-branch/install/db/postgresql.conf"
run_installer branch "file://$REMOTE" feature-x
expect_exit0 branch
if has_mode "$WORK/run-branch/install/db/postgresql.conf" 600; then
  ok "restarting an existing checkout leaves its file permissions alone"
else bad "installer widened existing permissions"; fi

( INSTALL_UMASK=022 UP_RC=1 run_installer interrupted "$OFFICIAL" )
if has_mode "$WORK/run-interrupted/install" 700 &&
   has_mode "$WORK/run-interrupted/install/.env" 600 &&
   has_mode "$WORK/run-interrupted/install/backups/pre-upgrade/in-progress" 700; then
  ok "an interrupted startup keeps the checkout, credentials and lock private even under umask 022"
else bad "missing or exposed recovery lock"; fi

# Exercise the actual upgrade entry point through the pull. Its failure must
# stop the upgrade with the previous pin intact.
mkdir -p "$official/scripts/lib"
cp "$SCRIPT_DIR/../upgrade.sh" "$official/scripts/"
cp "$SCRIPT_DIR/../lib/common.sh" "$official/scripts/lib/"
for mode in default offline prerelease explicit; do
  printf 'COMPOSE_FILE=docker-compose.prod.yml\nGEOLENS_VERSION=1.36.0\n' > "$official/.env"
  : > "$official/docker.log"
  : > "$official/requests"
  set --
  metadata_rc=0
  published=v1.37.0
  case "$mode" in
    offline) metadata_rc=1 ;;
    prerelease) published=v1.39.0-rc.1 ;;
    explicit) metadata_rc=1; set -- 1.38.0 ;;
  esac
  rc=0
  env "PATH=$SHIM:$PATH" GEOLENS_REPO_URL="$OFFICIAL" CURL_RC="$metadata_rc" PUBLISHED="$published" PULL_RC=1 \
    sh "$official/scripts/upgrade.sh" "$@" </dev/null > "$official/upgrade.out" 2>&1 || rc=$?
  if [ "$rc" = 0 ] || ! grep -qx 'GEOLENS_VERSION=1.36.0' "$official/.env"; then bad "$mode upgrade changed the pin"; continue; fi
  case "$mode" in
    default) grep -q '^1.37.0 .* pull ' "$official/docker.log" && [ "$(cat "$official/requests")" = request ] ;;
    offline|prerelease) [ ! -s "$official/docker.log" ] && [ "$(cat "$official/requests")" = request ] ;;
    explicit) grep -q '^1.38.0 .* pull ' "$official/docker.log" && [ ! -s "$official/requests" ] ;;
  esac && ok "$mode upgrade respects release selection" || bad "$mode upgrade selected wrong target"
done

# Real checkouts replace changed files. A stub redirecting into the old
# inode would keep its original mode even under a restrictive umask.
(
  set -e
  cd "$SRC2"
  echo updated > db/postgresql.conf
  for path in scripts/init-db.sh scripts/lib/configure-runtime-db-role.sh scripts/minio-setup.sh scripts/backup-entrypoint.sh; do
    echo updated > "$path"
    chmod 755 "$path"
  done
  echo private > scripts/lib/other.sh
  g add db scripts
  g update-ref refs/tags/v1.40.0 "$(g write-tree)"
  g update-index --force-remove scripts/lib/configure-runtime-db-role.sh
  echo legacy > scripts/init-db.sh
  g add scripts/init-db.sh
  g update-ref refs/tags/v1.41.0 "$(g write-tree)"
  touch db/.dockerignore
  for release in 1.42.0 1.43.0; do
    for path in db/postgresql.conf db/Dockerfile scripts/init-db.sh; do
      echo "$release" > "$path"
    done
    g add db scripts/init-db.sh
    g update-ref "refs/tags/v$release" "$(g write-tree)"
  done
) || exit 1

sync_release() (
  umask 077
  cd "$official" || exit 1
  : > docker.log
  if [ -n "${2:-}" ]; then
    export GEOLENS_UPGRADE_TTY="$WORK/source-version"
    printf '%s\n' "$2" > "$GEOLENS_UPGRADE_TTY"
  fi
  env "PATH=$SHIM:$PATH" GEOLENS_REPO_URL="$OFFICIAL" PULL_RC=1 \
    sh scripts/upgrade.sh "$1" </dev/null > upgrade.out 2>&1 && exit 1
  grep -q "^$1 .* pull " docker.log
)
printf 'COMPOSE_FILE=docker-compose.prod.yml\nGEOLENS_VERSION=1.37.0\n' > "$official/.env"
sync_release 1.40.0 || bad "changed mount upgrade did not reach the pull"
for path in db/postgresql.conf scripts/init-db.sh scripts/lib/configure-runtime-db-role.sh scripts/minio-setup.sh scripts/backup-entrypoint.sh; do
  case "$path" in *.sh) expected=755 ;; *) expected=644 ;; esac
  if grep -qx updated "$official/$path" && has_mode "$official/$path" "$expected"; then
    ok "upgrade makes the new $path usable under umask 077"
  else bad "upgrade left $path stale or unreadable"; fi
done
if has_mode "$official/scripts/lib/other.sh" 600 && has_mode "$official/.env" 600 &&
   has_mode "$official/backups/pre-upgrade" 700; then
  ok "upgrade preserves privacy outside the release mounts"
else bad "upgrade exposed other files"; fi

echo customized > "$official/db/postgresql.conf"
chmod 600 "$official/db/postgresql.conf"
printf 'COMPOSE_FILE=docker-compose.prod.yml\nGEOLENS_VERSION=1.40.0\n' > "$official/.env"
if sync_release 1.41.0 && grep -qx legacy "$official/scripts/init-db.sh" &&
   grep -qx customized "$official/db/postgresql.conf" && has_mode "$official/db/postgresql.conf" 600; then
  ok "a release without the role helper still syncs init-db and preserves a private tuned config"
else bad "missing role helper disrupted sync or changed the tuned config"; fi

echo customized > "$official/scripts/init-db.sh"
chmod 700 "$official/scripts/init-db.sh"
if sync_release 1.41.0 && grep -qx customized "$official/scripts/init-db.sh" &&
   has_mode "$official/scripts/init-db.sh" 700; then
  ok "a local initialization script keeps its contents and mode"
else bad "upgrade replaced a local initialization script"; fi

# The first upgrade fetches the installed tag. A mirror can later prune it.
for pin in missing latest cached customized unknown; do
  if [ "$pin" = cached ]; then
    g -C "$official" show-ref --verify --quiet refs/tags/v1.42.0 || exit 1
    g -C "$SRC2" update-ref -d refs/tags/v1.42.0 || exit 1
  fi
  echo COMPOSE_FILE=docker-compose.prod.yml > "$official/.env"
  [ "$pin" = missing ] || echo GEOLENS_VERSION=latest >> "$official/.env"
  source_version=1.42.0
  expected=1.43.0
  if [ "$pin" = unknown ]; then source_version=1.42.1; expected=1.42.0; fi
  for path in db/postgresql.conf db/Dockerfile scripts/init-db.sh; do
    echo 1.42.0 > "$official/$path"
  done
  chmod 755 "$official/scripts/init-db.sh"
  expected_config=$expected
  if [ "$pin" = customized ]; then
    expected_config=tuned
    echo tuned > "$official/db/postgresql.conf"
    chmod 600 "$official/db/postgresql.conf"
  fi
  if sync_release 1.43.0 "$source_version" &&
     grep -qxF "$expected" "$official/scripts/init-db.sh" &&
     grep -qxF "$expected" "$official/db/Dockerfile" &&
     grep -qxF "$expected_config" "$official/db/postgresql.conf" &&
     { [ "$pin" != customized ] || has_mode "$official/db/postgresql.conf" 600; }; then
    ok "$pin upgrade syncs only verified source files"
  else bad "$pin upgrade used the wrong source release"; fi
done

echo "1..$((PASS + FAIL))"
echo "# $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
