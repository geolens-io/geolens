#!/bin/sh
# Regression test for the installer's newer-release detection
# (scripts/install.sh). Pure shell with stubbed docker/git on PATH; no real
# stack, no DB, no network.
#
# Asserts, for a RE-RUN of an existing install (current dir has .env):
#   - a NEWER remote tag  -> non-interactive notice naming the newer version
#                            ("Run './scripts/upgrade.sh' ...") and continues
#                            (does NOT exec upgrade.sh)
#   - the SAME remote tag -> no notice
#   - an OLDER remote tag -> no notice
#   - --upgrade with a newer tag -> exec's scripts/upgrade.sh <newer> (the
#                            stubbed upgrade.sh prints a sentinel and the
#                            installer does NOT continue to its own start)
#   - an unavailable or incompatible helper -> staging guidance only
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_SH="$SCRIPT_DIR/../install.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok %d - %s\n' "$((PASS + FAIL))" "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'not ok %d - %s\n' "$((PASS + FAIL))" "$1"; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT INT TERM

SHIM="$WORK/bin"
mkdir -p "$SHIM"
cp "$SCRIPT_DIR/installer-docker.sh" "$SHIM/docker"
printf '#!/bin/sh\nexit 0\n' > "$SHIM/sleep"
chmod +x "$SHIM/docker" "$SHIM/sleep"
# Make both prompt branches deterministic even when run from a terminal.
sed -e 's|>/dev/tty|>>tty.log|g; s|</dev/tty|<tty.in|g' \
    -e "s/^  HAS_TTY=true$/  HAS_TTY=\$TEST_TTY/" "$INSTALL_SH" > "$WORK/install.sh"
INSTALL_SH="$WORK/install.sh"

# Build a fake existing install dir: docker-compose.yml + .env.example so the
# installer takes the "Using current directory" path, and a .env with a pinned
# GEOLENS_VERSION so EXISTING_INSTALL=true and the version is readable.
make_install_dir() {
  _dir="$1"; _installed="$2"
  mkdir -p "$_dir"
  printf 'services: {}\n' > "$_dir/docker-compose.yml"
  cp "$_dir/docker-compose.yml" "$_dir/docker-compose.prod.yml"
  printf 'JWT_SECRET_KEY=x\nDB_PORT=5434\nAPI_PORT=8001\nFRONTEND_PORT=8080\n' > "$_dir/.env.example"
  cat > "$_dir/.env" <<ENV
JWT_SECRET_KEY=already-set
POSTGRES_PASSWORD=already-set
GEOLENS_ADMIN_USERNAME=admin
GEOLENS_ADMIN_PASSWORD=admin
MINIO_ROOT_USER=x
MINIO_ROOT_PASSWORD=x
COMPOSE_FILE=docker-compose.prod.yml
GEOLENS_VERSION=${_installed}
ENV
  # a stubbed scripts/upgrade.sh that prints a sentinel + its args so we can
  # detect whether the installer exec'd it.
  mkdir -p "$_dir/scripts/lib"
  for _f in restore.sh lib/common.sh; do
    sed -n '/^# GeoLens installer handoff: /p' "$SCRIPT_DIR/../$_f" > "$_dir/scripts/$_f"
  done
  chmod 755 "$_dir/scripts/restore.sh"
  : > "$_dir/tty.in"
  echo '#!/bin/sh' > "$_dir/scripts/upgrade.sh"
  sed -n '/^# GeoLens installer handoff: /p' "$SCRIPT_DIR/../upgrade.sh" >> "$_dir/scripts/upgrade.sh"
  cat >> "$_dir/scripts/upgrade.sh" <<'UPG'
[ ! -e backups/pre-upgrade/in-progress ] || exit 1
echo "UPGRADE_SH_INVOKED args=$*"
exit 0
UPG
  chmod +x "$_dir/scripts/upgrade.sh"
}

make_git_stub() {
  printf '%s\n' "$1" > "$WORK/latest"
  cat > "$SHIM/git" <<'GIT'
#!/bin/sh
case "$1" in
  ls-remote) printf 'deadbeef\trefs/tags/%s\n' "$(cat "$FIXTURE/latest")" ;;
  describe) echo "${CHECKOUT_TAG:-}" ;;
esac
GIT
  cat > "$SHIM/curl" <<'CURL'
#!/bin/sh
echo request >> requests
echo "https://github.com/geolens-io/geolens/releases/tag/${PUBLISHED:-v1.37.0}"
exit "${CURL_RC:-0}"
CURL
  chmod +x "$SHIM/git" "$SHIM/curl"
}

# A shell can't trap a signal that was ignored when it started, and CI runners
# ignore PIPE. Start the script with the default actions, or with PIPE ignored if
# PIPE_ACTION says so, and record its PID for the stubs that signal it.
LAUNCH='$SIG{$_} = "DEFAULT" for qw(HUP INT TERM);
  $SIG{PIPE} = $ENV{PIPE_ACTION} || "DEFAULT";
  open(my $f, ">", $ENV{SCRIPT_PID}) or die; print $f $$; close $f;
  exec @ARGV or die'

# $1=dir, rest=installer args. An empty tty.in declines prompts.
run_install() {
  _dir="$1"; shift
  ( cd "$_dir" \
    && env "PATH=${EXTRA_BIN:+$EXTRA_BIN:}$SHIM:$PATH" FIXTURE="$WORK" GEOLENS_REPO_URL="${REMOTE-file:///fake}" \
         TEST_TTY="${TEST_TTY:-false}" CHECKOUT_TAG="${TAG:-}" PULL_RC="${PULL_RC:-0}" CURL_RC="${CURL_RC:-0}" \
         UP_RC="${UP_RC:-0}" TRY_UPGRADE="${TRY_UPGRADE:-}" UNREADY="${UNREADY:-}" GEOLENS_VERSION=9.9.9 \
         SIGNAL_AT="${SIGNAL_AT:-}" SIGNAL="${SIGNAL:-}" READER_GONE="${READER_GONE:-}" \
         SCRIPT_PID="$WORK/pid" PIPE_ACTION="${PIPE_ACTION:-}" \
         GEOLENS_ADMIN_USERNAME=admin GEOLENS_ADMIN_PASSWORD="${ADMIN_PASSWORD-admin}" \
         perl -e "$LAUNCH" "${RUN_SHELL:-sh}" "$INSTALL_SH" "$@" </dev/null > "${OUT:-$_dir/out.txt}" 2>&1 )
  echo $? > "$_dir/code.txt"
}

# --- CASE 1: newer tag -> notice, no exec of upgrade.sh ---------------------
D1="$WORK/newer"
make_install_dir "$D1" "1.2.3"
make_git_stub "v1.2.4"
run_install "$D1"
if grep -q "newer GeoLens release (v1.2.4)" "$D1/out.txt"; then
  ok "newer tag prints a notice naming v1.2.4"
else
  bad "newer tag did not print the expected notice"
  sed 's/^/    # /' "$D1/out.txt"
fi
if grep -Fq "Run './scripts/upgrade.sh'" "$D1/out.txt"; then
  ok "newer-tag notice points at scripts/upgrade.sh"
else
  bad "notice did not mention scripts/upgrade.sh"
fi
if ! grep -q "UPGRADE_SH_INVOKED" "$D1/out.txt"; then
  ok "non-interactive newer tag does NOT surprise-upgrade (upgrade.sh not exec'd)"
else
  bad "non-interactive run unexpectedly exec'd upgrade.sh"
fi

# --- CASE 2: same tag -> no notice ------------------------------------------
D2="$WORK/same"
make_install_dir "$D2" "1.2.4"
make_git_stub "v1.2.4"
run_install "$D2"
if ! grep -q "newer GeoLens release" "$D2/out.txt"; then
  ok "same tag prints no upgrade notice"
else
  bad "same tag wrongly printed an upgrade notice"
  sed 's/^/    # /' "$D2/out.txt"
fi

# --- CASE 3: older remote tag -> no notice ----------------------------------
D3="$WORK/older"
make_install_dir "$D3" "1.2.4"
make_git_stub "v1.2.0"
run_install "$D3"
if ! grep -q "newer GeoLens release" "$D3/out.txt"; then
  ok "older remote tag prints no upgrade notice"
else
  bad "older remote tag wrongly printed an upgrade notice"
  sed 's/^/    # /' "$D3/out.txt"
fi

# --- CASE 4: --upgrade with a newer tag -> exec upgrade.sh <newer> ----------
D4="$WORK/doupgrade"
make_install_dir "$D4" "1.2.3"
make_git_stub "v1.2.4"
run_install "$D4" --upgrade
if grep -q "UPGRADE_SH_INVOKED args=1.2.4" "$D4/out.txt"; then
  ok "--upgrade execs scripts/upgrade.sh with the newer version (1.2.4)"
else
  bad "--upgrade did not exec upgrade.sh with the right version"
  sed 's/^/    # /' "$D4/out.txt"
fi
# After exec, the installer must NOT continue to its own "Starting GeoLens".
if ! grep -q "Starting GeoLens" "$D4/out.txt"; then
  ok "--upgrade hands off (installer does not also start the old version)"
else
  bad "--upgrade did not hand off cleanly (installer continued)"
fi

dir="$WORK/accept"
make_install_dir "$dir" "1.2.3"
echo yes > "$dir/tty.in"
( TEST_TTY=true run_install "$dir" )
if grep -Fq 'Upgrade now?' "$dir/tty.log" && grep -qx 'UPGRADE_SH_INVOKED args=1.2.4' "$dir/out.txt" &&
   [ ! -e "$dir/docker.log" ]; then
  ok "accepting the prompt hands off to a compatible helper"
else bad "interactive handoff failed"; fi

# A helper can record rollback.txt but still restart writers during restore.
# An interrupted copy can leave a new helper beside an old one.
for helper in unknown old missing nonexecutable \
    old-restore missing-restore nonexecutable-restore old-common missing-common; do
  for mode in upgrade prompt restart; do
    dir="$WORK/$helper-$mode"
    make_install_dir "$dir" "1.2.3"
    case "$helper" in
      unknown|old)
        sed '/^# GeoLens installer handoff:/d' "$dir/scripts/upgrade.sh" > "$dir/stub"
        cat "$dir/stub" > "$dir/scripts/upgrade.sh"
        if [ "$helper" = old ]; then
          echo '# Records rollback.txt but lacks restore --keep-stopped' >> "$dir/scripts/upgrade.sh"
        fi ;;
      old-restore) echo '#!/bin/sh' > "$dir/scripts/restore.sh" ;;
      missing-restore) rm "$dir/scripts/restore.sh" ;;
      nonexecutable-restore) chmod 600 "$dir/scripts/restore.sh" ;;
      old-common) echo '# shellcheck shell=sh' > "$dir/scripts/lib/common.sh" ;;
      missing-common) rm "$dir/scripts/lib/common.sh" ;;
      missing) rm "$dir/scripts/upgrade.sh" ;;
      nonexecutable) chmod 600 "$dir/scripts/upgrade.sh" ;;
    esac
    case "$mode" in
      upgrade) run_install "$dir" --upgrade ;;
      prompt) echo yes > "$dir/tty.in"; ( TEST_TTY=true run_install "$dir" ) ;;
      restart) run_install "$dir" ;;
    esac
    if grep -Fq 'Stage the upgrade helpers' "$dir/out.txt" &&
       ! grep -Eq 'UPGRADE_SH_INVOKED|scripts/upgrade.sh|Upgrade now\?' "$dir/out.txt" "$dir/tty.log" &&
       grep -qx 'GEOLENS_VERSION=1.2.3' "$dir/.env" && [ ! -e "$dir/backups/pre-upgrade/in-progress" ]; then
      ok "$helper helper is neither offered nor run ($mode)"
    else bad "unsafe or missing guidance for $helper helper ($mode)"; fi
    if [ "$mode" = upgrade ]; then
      if [ "$(cat "$dir/code.txt")" != 0 ] && [ ! -e "$dir/docker.log" ]; then
        ok "--upgrade stops before pull or startup with $helper helper"
      else bad "--upgrade continued with $helper helper"; fi
    elif [ "$(cat "$dir/code.txt")" = 0 ] && [ -f "$dir/docker.log" ] &&
         grep -qx '1.2.3 compose -f docker-compose.prod.yml up -d' "$dir/docker.log"; then
      ok "$helper helper does not block pinned restart ($mode)"
    else bad "$helper helper blocked restart ($mode)"; fi
  done
done

for pin in missing latest; do
  dir="$WORK/pin-$pin"
  make_install_dir "$dir" "$pin"
  if [ "$pin" = missing ]; then
    grep -v '^GEOLENS_VERSION=' "$dir/.env" > "$dir/new"
    mv "$dir/new" "$dir/.env"
  fi
  run_install "$dir" --upgrade
  if [ "$(cat "$dir/code.txt")" != 0 ] && [ ! -e "$dir/docker.log" ] &&
     grep -q 'Set GEOLENS_VERSION' "$dir/out.txt" && ! grep -Eq 'scripts/upgrade.sh|UPGRADE_SH_INVOKED' "$dir/out.txt"; then
    ok "$pin pin requires correction before upgrading"
  else bad "unsafe upgrade guidance for $pin pin"; fi
done

make_git_stub "v1.38.0"
for tag in v1.2.3 v1.38.0 missing; do
  dir="$WORK/checkout-$tag"
  make_install_dir "$dir" "1.37.0"
  ( TAG="${tag%missing}" REMOTE="" run_install "$dir" )
  if [ "$(cat "$dir/code.txt")" = 0 ] && ! grep -q 'newer GeoLens' "$dir/out.txt" &&
     grep -qx '1.37.0 compose -f docker-compose.prod.yml pull --ignore-buildable' "$dir/docker.log" &&
     grep -qx '1.37.0 compose -f docker-compose.prod.yml up -d' "$dir/docker.log" &&
     grep -qx 'GEOLENS_VERSION=1.37.0' "$dir/.env" && grep -qx 'COMPOSE_FILE=docker-compose.prod.yml' "$dir/.env"; then
    ok "checkout $tag restarts the saved version and ignores unpublished tags"
  else
    bad "checkout $tag did not use the saved prebuilt install"
  fi
  : > "$dir/docker.log"
  ( PULL_RC=1 TAG="${tag%missing}" REMOTE="" run_install "$dir" )
  if [ "$(cat "$dir/code.txt")" != 0 ] && ! grep -q ' up ' "$dir/docker.log" &&
     grep -qx '1.37.0 compose -f docker-compose.prod.yml pull --ignore-buildable' "$dir/docker.log" &&
     grep -qx 'GEOLENS_VERSION=1.37.0' "$dir/.env" && grep -qx 'COMPOSE_FILE=docker-compose.prod.yml' "$dir/.env"; then
    ok "failed pull preserves prebuilt install at checkout $tag"
  else bad "failed pull changed the install at checkout $tag"; fi
done

dir="$WORK/decline"
make_install_dir "$dir" "1.36.0"
( TEST_TTY=true TAG=v1.38.0 REMOTE="" run_install "$dir" )
if grep -q 'Skipping upgrade' "$dir/out.txt" &&
   grep -qx '1.36.0 compose -f docker-compose.prod.yml up -d' "$dir/docker.log" &&
   grep -qx 'GEOLENS_VERSION=1.36.0' "$dir/.env" && grep -qx 'COMPOSE_FILE=docker-compose.prod.yml' "$dir/.env"; then
  ok "declining an upgrade keeps the installed pin"
else bad "decline changed the pin"; fi

dir="$WORK/official"
make_install_dir "$dir" "1.36.0"
( REMOTE="" run_install "$dir" --upgrade )
if grep -qx 'UPGRADE_SH_INVOKED args=1.37.0' "$dir/out.txt" && [ "$(cat "$dir/requests")" = request ]; then
  ok "official upgrade handoff resolves the published release once"
else bad "unexpected official upgrade handoff"; fi
( CURL_RC=1 REMOTE="" run_install "$dir" --upgrade )
if [ "$(cat "$dir/code.txt")" != 0 ] && [ ! -e "$dir/docker.log" ] &&
   ! grep -Eq 'scripts/upgrade.sh|UPGRADE_SH_INVOKED' "$dir/out.txt"; then
  ok "requested upgrade fails closed without metadata"
else bad "upgraded without release metadata"; fi
( CURL_RC=1 REMOTE="" run_install "$dir" )
if [ "$(cat "$dir/code.txt")" = 0 ] && grep -qx '1.36.0 compose -f docker-compose.prod.yml up -d' "$dir/docker.log"; then
  ok "pinned restart works without release metadata"
else bad "offline release lookup blocked pinned restart"; fi

dir="$WORK/overrides"
make_install_dir "$dir" "1.36.0"
mkdir -p "$dir/scripts/lib"
cp "$SCRIPT_DIR/../lib/common.sh" "$dir/scripts/lib/"
files="./docker-compose.prod.yml:site.yml"
printf 'COMPOSE_FILE="%s"\nGEOLENS_VERSION="1.37.0"\n' "$files" >> "$dir/.env"
touch "$dir/site.yml"
( TAG=v1.38.0 REMOTE="" run_install "$dir" )
if [ "$(cat "$dir/code.txt")" = 0 ] && grep -qx '1.37.0 compose up -d' "$dir/docker.log" &&
   [ "$(cat "$dir/files.log")" = "$(printf '%s\n%s' "$files" "$files")" ] &&
   grep -qx "COMPOSE_FILE=\"$files\"" "$dir/.env"; then
  ok "the saved Compose override and last quoted version apply to pull and up"
else bad "Compose override or saved version was lost"; fi

dir="$WORK/source"
make_install_dir "$dir" "1.36.0"
printf 'COMPOSE_FILE=docker-compose.yml\n' >> "$dir/.env"
mkdir -p "$dir/scripts/lib"
cp "$SCRIPT_DIR/../lib/common.sh" "$dir/scripts/lib/"
( TAG=v1.38.0 REMOTE="" run_install "$dir" )
if [ "$(cat "$dir/code.txt")" = 0 ] && ! grep -q ' pull ' "$dir/docker.log" &&
   grep -q 'compose -f docker-compose.yml up -d' "$dir/docker.log" && [ ! -e "$dir/requests" ]; then
  ok "a saved source build stays on source even at an exact tag"
else bad "source build switched to images"; fi

for state in lock both record; do
  for mode in restart decline upgrade; do
    dir="$WORK/$state-$mode"
    make_install_dir "$dir" "1.35.0"
    bk="$dir/backups/pre-upgrade"
    mkdir -p "$bk"
    if [ "$state" != record ]; then mkdir "$bk/in-progress"; fi
    if [ "$state" != lock ]; then echo 'project=deployed' > "$bk/rollback.txt"; fi
    cp "$dir/.env" "$dir/original"
    case "$mode" in
      restart) run_install "$dir" ;;
      decline) ( TEST_TTY=true run_install "$dir" ) ;;
      upgrade) run_install "$dir" --upgrade ;;
    esac
    if [ "$(cat "$dir/code.txt")" != 0 ] && cmp -s "$dir/.env" "$dir/original" &&
       [ ! -e "$dir/docker.log" ] && ! grep -q UPGRADE_SH_INVOKED "$dir/out.txt" &&
       grep -q 'RUNBOOK.md section 10' "$dir/out.txt" &&
       { [ "$state" != record ] || grep -q 'staged' "$dir/out.txt"; } &&
       { [ "$state" = record ] || [ -d "$bk/in-progress" ]; } &&
       { [ "$state" != record ] || [ ! -e "$bk/in-progress" ]; } &&
       { [ "$state" = lock ] || grep -qx 'project=deployed' "$bk/rollback.txt"; }; then
      ok "recovery state $state blocks $mode before environment changes or handoff"
    else bad "$state did not protect recovery during $mode"; fi
  done
done

dir="$WORK/overlap"
make_install_dir "$dir" "1.37.0"
( TRY_UPGRADE=yes run_install "$dir" )
if [ "$(cat "$dir/code.txt")" = 0 ] && [ "$(cat "$dir/race.log")" = "$(printf 'blocked\nblocked')" ] &&
   [ ! -e "$dir/backups/pre-upgrade/in-progress" ]; then
  ok "a competing upgrade cannot enter during pull or startup"
else bad "restart did not serialize with an upgrade"; fi
( PULL_RC=1 run_install "$dir" )
if [ "$(cat "$dir/code.txt")" != 0 ] && [ ! -e "$dir/backups/pre-upgrade/in-progress" ]; then
  ok "a failed pull releases the installer lock"
else bad "failed pull left a stale lock"; fi

( UP_RC=1 run_install "$dir" )
if [ "$(cat "$dir/code.txt")" != 0 ] && [ -d "$dir/backups/pre-upgrade/in-progress" ] &&
   grep -Fq 'docker ps -a --format' "$dir/out.txt" &&
   grep -q 'RUNBOOK.md section 10' "$dir/out.txt"; then
  ok "an uncertain stack launch keeps the lock and points to the installed release"
else bad "missing migration lock or release recovery instructions"; fi

dir="$WORK/fresh source"
make_install_dir "$dir" ""
rm "$dir/.env"
( UP_RC=7 run_install "$dir" )
if [ "$(cat "$dir/code.txt")" = 7 ] && [ -d "$dir/backups/pre-upgrade/in-progress" ] &&
   grep -Fq 'compose -f docker-compose.yml up -d' "$dir/docker.log" &&
   grep -Fq "$dir/backups/pre-upgrade/in-progress" "$dir/out.txt" &&
   grep -Fq 'docker ps -a --format' "$dir/out.txt" &&
   grep -Fq 'missing container is inconclusive' "$dir/out.txt" &&
   grep -Fq 'Remove it only when' "$dir/out.txt" &&
   grep -Fq 'rmdir backups/pre-upgrade/in-progress' "$dir/out.txt"; then
  ok "failed fresh startup explains how to check migration status and clear the lock safely"
else bad "failed fresh startup lost the lock or its recovery instructions"; fi

dir="$WORK/project identity"
make_install_dir "$dir" "1.37.0"
mkdir "$dir/site"
touch "$dir/site/base.yml"
files="site/base.yml:docker-compose.prod.yml"
sed "s|^COMPOSE_FILE=.*|COMPOSE_FILE=$files|" "$dir/.env" > "$dir/env.new"
mv "$dir/env.new" "$dir/.env"
run_install "$dir"
if [ "$(cat "$dir/code.txt")" = 0 ] && [ "$(sort -u "$dir/projects.log" 2>/dev/null)" = "$dir" ] &&
   [ "$(cat "$dir/files.log")" = "$(printf '%s\n%s' "$files" "$files")" ]; then
  ok "subdirectory-first overrides use the installation root"
else bad "the first file changed the Compose project"; fi
for writer in api worker; do
  dir="$WORK/unready-$writer"
  make_install_dir "$dir" "1.37.0"
  ( UNREADY="$writer" run_install "$dir" )
  if [ "$(cat "$dir/code.txt")" != 0 ] && ! grep -q 'GeoLens is ready' "$dir/out.txt" &&
     grep -q "$writer is not ready" "$dir/out.txt" &&
     grep -qx api "$dir/readiness.log" && grep -qx worker "$dir/readiness.log"; then
    ok "a live but unready $writer blocks installer success"
  else bad "$writer liveness passed for readiness"; fi
done

# --- Options: answered before anything is written, locked or started --------
mkdir "$WORK/options"
for shell in sh bash dash; do
  command -v "$shell" >/dev/null 2>&1 || continue
  for option in --help -h --bogus extra; do
    for how in file pipe; do
      if [ "$how" = file ]; then
        ( cd "$WORK/options" && PATH="$SHIM:$PATH" "$shell" "$SCRIPT_DIR/../install.sh" "$option" ) \
          < /dev/null > "$WORK/stdout" 2> "$WORK/stderr"
      else
        ( cd "$WORK/options" && PATH="$SHIM:$PATH" "$shell" -s -- "$option" ) \
          < "$SCRIPT_DIR/../install.sh" > "$WORK/stdout" 2> "$WORK/stderr"
      fi
      rc=$?
      case "$option" in
        -h|--help) want=0; text="$WORK/stdout" ;;
        *) want=2; text="$WORK/stderr" ;;
      esac
      if [ "$rc" = "$want" ] && grep -q '^Usage: install.sh' "$text" && [ -z "$(ls -A "$WORK/options")" ] &&
         { [ "$want" = 0 ] || grep -Fq "Unknown option: $option" "$text"; }; then
        ok "$option exits $want and changes nothing ($shell, $how)"
      else bad "$option exited $rc or changed something ($shell, $how)"; fi
    done
  done
done

dir="$WORK/piped-upgrade"
make_install_dir "$dir" "1.2.3"
make_git_stub "v1.2.4"
( cd "$dir" && PATH="$SHIM:$PATH" FIXTURE="$WORK" GEOLENS_REPO_URL=file:///fake TEST_TTY=false \
    sh -s -- --upgrade < "$INSTALL_SH" > out.txt 2>&1 )
if grep -qx 'UPGRADE_SH_INVOKED args=1.2.4' "$dir/out.txt"; then
  ok "sh -s -- --upgrade still upgrades"
else bad "the piped --upgrade option was lost"; fi

mkdir "$WORK/claim-bin" "$WORK/stty-bin"
cat > "$WORK/claim-bin/mkdir" <<'STUB'
#!/bin/sh
/bin/mkdir "$@" || exit 1
case "$*" in */in-progress) kill "-$CLAIM_SIGNAL" "$(cat "$SCRIPT_PID")" ;; esac
STUB
cat > "$WORK/stty-bin/stty" <<'STUB'
#!/bin/sh
echo "$*" >> stty.log
if [ "$1" = -echo ]; then kill -TERM "$(cat "$SCRIPT_PID")"; fi
STUB
chmod +x "$WORK/claim-bin/mkdir" "$WORK/stty-bin/stty"

# --- Interruptions: the lock stays only while a migration may be running ----
for shell in bash dash; do
  command -v "$shell" >/dev/null 2>&1 || continue
  for signal in HUP INT PIPE TERM; do
    for point in pull up; do
      dir="$WORK/$shell-$signal-$point"
      make_install_dir "$dir" "1.2.4"
      ( RUN_SHELL="$shell" SIGNAL_AT="$point" SIGNAL="$signal" run_install "$dir" )
      lock="$dir/backups/pre-upgrade/in-progress"
      if [ "$point" = pull ]; then
        if [ "$(cat "$dir/code.txt")" = 130 ] && [ ! -e "$lock" ] && ! grep -q ' up ' "$dir/docker.log"; then
          ok "$signal before the start releases the lock ($shell)"
        else bad "$signal before the start left the lock or went on ($shell)"; fi
        continue
      fi
      if [ "$(cat "$dir/code.txt")" = 130 ] && [ -d "$lock" ] &&
         grep -q 'migration may still be running' "$dir/out.txt" && grep -q 'rmdir backups' "$dir/out.txt"; then
        ok "$signal during the start keeps the lock and explains it ($shell)"
      else bad "$signal during the start lost the lock or its explanation ($shell)"; fi
      : > "$dir/docker.log"
      ( RUN_SHELL="$shell" run_install "$dir" )
      clear="$(sed -n 's/^  \(rmdir .*\)/\1/p' "$dir/out.txt")"
      if [ "$(cat "$dir/code.txt")" = 1 ] && [ -d "$lock" ] && [ ! -s "$dir/docker.log" ] &&
         grep -Fq "ps -ef | grep -E" "$dir/out.txt" && grep -Fq 'docker ps -a --format' "$dir/out.txt" &&
         ( cd "$dir" && sh -c "$clear" ) && [ ! -e "$lock" ]; then
        ok "the refusal after $signal gives the checks and a command that clears the lock ($shell)"
      else bad "the refusal after $signal lacks usable steps ($shell)"; fi
    done
  done

  for action in DEFAULT IGNORE; do
    dir="$WORK/$shell-closed-pipe-$action"
    make_install_dir "$dir" "1.2.4"
    mkfifo "$dir/pipe"
    { sed '/^Pulling/q' >/dev/null; exec <&-; : > "$dir/gone"; } < "$dir/pipe" &
    ( RUN_SHELL="$shell" PIPE_ACTION="$action" OUT="$dir/pipe" READER_GONE="$dir/gone" run_install "$dir" )
    wait
    if [ "$(cat "$dir/code.txt")" != 0 ] && [ ! -e "$dir/backups/pre-upgrade/in-progress" ] &&
       grep -q ' pull ' "$dir/docker.log" && ! grep -q ' up ' "$dir/docker.log"; then
      ok "losing the reader of its output releases the lock ($shell, PIPE $action)"
    else bad "a closed output pipe left the lock or went on ($shell, PIPE $action)"; fi
  done

  for signal in HUP INT TERM; do
    dir="$WORK/$shell-claim-$signal"
    make_install_dir "$dir" "1.2.4"
    ( RUN_SHELL="$shell" EXTRA_BIN="$WORK/claim-bin" CLAIM_SIGNAL="$signal" run_install "$dir" )
    if [ "$(cat "$dir/code.txt")" = 130 ] && [ ! -e "$dir/backups/pre-upgrade/in-progress" ] &&
       [ -d "$dir/backups/pre-upgrade" ] && [ ! -e "$dir/docker.log" ]; then
      ok "$signal while the lock is taken still stops the installer ($shell)"
    else bad "$signal while the lock is taken was lost ($shell)"; fi
  done

  for prompt in hidden none; do
    dir="$WORK/$shell-echo-$prompt"
    make_install_dir "$dir" "1.2.4"
    if [ "$prompt" = hidden ]; then
      sed '/^GEOLENS_ADMIN_PASSWORD=/d' "$dir/.env" > "$dir/new"
      mv "$dir/new" "$dir/.env"
      ( RUN_SHELL="$shell" EXTRA_BIN="$WORK/stty-bin" TEST_TTY=true ADMIN_PASSWORD="" run_install "$dir" )
      # The prompt itself turns echo on once, and the handler does it again.
      want="$(printf '%s\n' -echo echo echo)"
    else
      ( RUN_SHELL="$shell" EXTRA_BIN="$WORK/stty-bin" SIGNAL_AT=pull SIGNAL=TERM run_install "$dir" )
      want=""
    fi
    if [ "$(cat "$dir/code.txt")" = 130 ] && [ "$(cat "$dir/stty.log" 2>/dev/null)" = "$want" ]; then
      ok "an interruption touches terminal echo only after the hidden prompt ($shell, prompt $prompt)"
    else bad "wrong terminal echo after an interruption ($shell, prompt $prompt)"; fi
  done

  dir="$WORK/$shell-handoff"
  make_install_dir "$dir" "1.2.3"
  sed 's/^exit 0$/kill -TERM $$; echo SURVIVED/' "$dir/scripts/upgrade.sh" > "$dir/stub"
  cat "$dir/stub" > "$dir/scripts/upgrade.sh"
  ( RUN_SHELL="$shell" run_install "$dir" --upgrade )
  if grep -q UPGRADE_SH_INVOKED "$dir/out.txt" && ! grep -q SURVIVED "$dir/out.txt"; then
    ok "the upgrade that the installer hands off to can be interrupted ($shell)"
  else bad "the handoff left signals ignored ($shell)"; fi
done

# A directory that can't be created is not a lock to clear.
dir="$WORK/unwritable"
make_install_dir "$dir" "1.2.4"
: > "$dir/backups"
run_install "$dir"
if [ "$(cat "$dir/code.txt")" = 1 ] && grep -q 'Could not create' "$dir/out.txt" && ! grep -q rmdir "$dir/out.txt"; then
  ok "a lock that can't be created is not reported as another run"
else bad "a failed mkdir was reported as another run"; fi

for script in install.sh upgrade.sh; do
  sed -n '/^lock_steps() {$/,/^}$/p' "$SCRIPT_DIR/../$script" > "$WORK/steps-$script"
done
if [ -s "$WORK/steps-install.sh" ] && cmp -s "$WORK/steps-install.sh" "$WORK/steps-upgrade.sh"; then
  ok "the installer and the upgrade script print the same lock steps"
else bad "the lock steps of install.sh and upgrade.sh differ"; fi

echo "1..$((PASS + FAIL))"
echo "# $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
