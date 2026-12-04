#!/bin/sh
# `make reset-db` removes the database volume and no other named volume.
#
# Runs the real Makefile target against a stub `docker` modelled on Compose
# v2.24.7, where `down -v` removes every non-external volume of the project
# even when a service is named. No stack, no daemon, no network.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok %d - %s\n' "$((PASS + FAIL))" "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'not ok %d - %s\n' "$((PASS + FAIL))" "$1"; }

command -v make >/dev/null 2>&1 || { echo "1..0 # SKIP make not installed"; exit 0; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT INT TERM

mkdir -p "$WORK/repo" "$WORK/bin"
cp "$PROJECT_ROOT/Makefile" "$WORK/repo/Makefile"

# Volumes the stub daemon holds: "<name> <project label> <volume label>".
# Another project's pgdata must survive too.
cat > "$WORK/volumes.seed" <<'VOLS'
gl-test_pgdata gl-test pgdata
gl-test_upload_staging gl-test upload_staging
gl-test_backup_data gl-test backup_data
gl-test_minio_data gl-test minio_data
other_pgdata other pgdata
VOLS

cat > "$WORK/bin/docker" <<'DOCKER'
#!/bin/sh
printf '%s\n' "$*" >> "$STUB_CALLS"
remove() { grep -v "^$1 " "$STUB_VOLUMES" > "$STUB_VOLUMES.tmp"; mv "$STUB_VOLUMES.tmp" "$STUB_VOLUMES"; }
if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then
  shift 2
  project=""; key=""
  for a in "$@"; do
    case "$a" in
      label=com.docker.compose.project=*) project="${a#label=com.docker.compose.project=}" ;;
      label=com.docker.compose.volume=*) key="${a#label=com.docker.compose.volume=}" ;;
    esac
  done
  while read -r name p k; do
    { [ -z "$project" ] || [ "$p" = "$project" ]; } \
      && { [ -z "$key" ] || [ "$k" = "$key" ]; } && printf '%s\n' "$name"
  done < "$STUB_VOLUMES"
  exit 0
fi
if [ "$1" = "volume" ] && [ "$2" = "rm" ]; then
  shift 2
  for v in "$@"; do remove "$v"; done
  exit 0
fi
[ "$1" = "compose" ] || exit 0
shift
case "$1" in
  config)
    [ "${STUB_CONFIG_FAIL:-0}" = "1" ] && exit 1
    printf '%s\nservices:\n  db:\n    image: postgis\nvolumes:\n  pgdata:\n    name: gl-test_pgdata\n' "${STUB_NAME_LINE:-name: gl-test}"
    exit 0 ;;
  down)
    for a in "$@"; do
      case "$a" in
        -v|--volumes)
          # v2.24.7 collects the project's volumes before selecting services.
          while read -r name p _k; do
            [ "$p" = "gl-test" ] && remove "$name"
          done < "$STUB_VOLUMES.snapshot" ;;
      esac
    done
    exit 0 ;;
esac
exit 0
DOCKER
chmod +x "$WORK/bin/docker"

run_reset() {
  _seed="${SEED:-$WORK/volumes.seed}"
  cp "$_seed" "$WORK/volumes"
  cp "$_seed" "$WORK/volumes.snapshot"
  : > "$WORK/calls.log"
  ( cd "$WORK/repo" \
    && env PATH="$WORK/bin:$PATH" STUB_CALLS="$WORK/calls.log" \
       STUB_VOLUMES="$WORK/volumes" STUB_CONFIG_FAIL="${CONFIG_FAIL:-0}" \
       STUB_NAME_LINE="${NAME_LINE:-name: gl-test}" \
       make reset-db > "$WORK/out.txt" 2>&1 )
  echo $? > "$WORK/code.txt"
}

run_reset
if [ "$(cat "$WORK/code.txt")" = "0" ]; then
  ok "make reset-db runs as one command"
else
  bad "make reset-db exited $(cat "$WORK/code.txt")"
  sed 's/^/    # /' "$WORK/out.txt"
fi
left="$(cut -d' ' -f1 "$WORK/volumes" | sort | tr '\n' ' ')"
if [ "$left" = "gl-test_backup_data gl-test_minio_data gl-test_upload_staging other_pgdata " ]; then
  ok "make reset-db removes only this project's database volume"
else
  bad "make reset-db left: $left"
fi
if [ "$(tail -n 1 "$WORK/calls.log")" = "compose up --build" ]; then
  ok "make reset-db brings the stack back up last"
else
  bad "make reset-db last call: $(tail -n 1 "$WORK/calls.log")"
fi

# Without a project name there is no safe volume to name, so nothing goes.
CONFIG_FAIL=1 run_reset
CONFIG_FAIL=0
if [ "$(cat "$WORK/code.txt")" != "0" ] && cmp -s "$WORK/volumes" "$WORK/volumes.seed" \
   && ! grep -q '^compose down' "$WORK/calls.log"; then
  ok "make reset-db refuses and removes nothing when the project cannot be resolved"
else
  bad "unresolved project: exit=$(cat "$WORK/code.txt"), left=$(cut -d' ' -f1 "$WORK/volumes" | tr '\n' ' ')"
fi

# Compose quotes a project name YAML would read as a number.
cat > "$WORK/volumes.numeric" <<'VOLS'
123_pgdata 123 pgdata
123_backup_data 123 backup_data
VOLS
SEED="$WORK/volumes.numeric" NAME_LINE='name: "123"' run_reset
SEED="" NAME_LINE=""
if [ "$(cut -d' ' -f1 "$WORK/volumes" | tr '\n' ' ')" = "123_backup_data " ]; then
  ok "make reset-db resolves a quoted numeric project name"
else
  bad "quoted project name: left $(cut -d' ' -f1 "$WORK/volumes" | tr '\n' ' ')"
  sed 's/^/    # /' "$WORK/out.txt"
fi

# After the database volume's name changes, the old and the new one both carry
# the project and pgdata labels; which holds the data is the operator's call.
cat > "$WORK/volumes.two" <<'VOLS'
gl-test_pgdata gl-test pgdata
gl-test_pgdata_v2 gl-test pgdata
gl-test_backup_data gl-test backup_data
VOLS
SEED="$WORK/volumes.two" run_reset
SEED=""
if [ "$(cat "$WORK/code.txt")" != "0" ] && cmp -s "$WORK/volumes" "$WORK/volumes.two" \
   && grep -q gl-test_pgdata_v2 "$WORK/out.txt" && ! grep -q '^compose down' "$WORK/calls.log"; then
  ok "make reset-db refuses, lists them and removes nothing when two volumes match"
else
  bad "two matching volumes: exit=$(cat "$WORK/code.txt"), left=$(cut -d' ' -f1 "$WORK/volumes" | tr '\n' ' ')"
  sed 's/^/    # /' "$WORK/out.txt"
fi

echo "1..$((PASS + FAIL))"
echo "# $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
