#!/usr/bin/env bash
# The backup service of both Compose files works without root: on a new volume,
# on one that a root container filled, and again as root after a rollback. On a
# disk that only root can write, it keeps backing up as root until that is fixed.
#
#   BACKUP_IMAGE=<image> POSTGRES_CONTAINER=<id> MINIO_CONTAINER=<id> \
#     bash scripts/tests/test-backup-nonroot.sh
#
# Also reads PGUSER, PGPASSWORD, S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY. The
# two containers join this test's own Compose networks, and it removes all it
# created on exit. Prints "SKIP:" and exits 0 when Docker or a container is
# missing.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
IMAGE="${BACKUP_IMAGE:-geolens-backup:ci}"

if ! docker compose version >/dev/null 2>&1 \
    || ! docker inspect "$IMAGE" "${POSTGRES_CONTAINER:-}" "${MINIO_CONTAINER:-}" >/dev/null 2>&1; then
    echo "SKIP: needs docker compose, BACKUP_IMAGE, POSTGRES_CONTAINER and MINIO_CONTAINER"
    exit 0
fi

# What both Compose files interpolate into the service.
export POSTGRES_USER="$PGUSER" POSTGRES_PASSWORD="$PGPASSWORD" POSTGRES_DB="geolens_nonroot_$$"
export BACKUP_S3_ENABLED=true S3_ENDPOINT=http://minio:9000 S3_ADDRESSING_STYLE=path
export S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY

WORK="$(mktemp -d)"
FILES=(docker-compose.yml docker-compose.prod.yml)
PROJECT="" FILE="" CID="" DISK="" FAT="geolens-nonroot-$$-fat"
# Point the helpers below at the project of $FILE.
use() {
    PROJECT="geolens-nonroot-$$-$(echo "${FILE%.yml}" | tr . -)"
    CID="$(dc ps -aq backup)"
}
# CI differs from an install only in where the image comes from.
printf 'services:\n  backup:\n    image: %s\n' "$IMAGE" > "$WORK/image.yml"
dc() {
    S3_BUCKET="$PROJECT" docker compose --env-file "$REPO_ROOT/.env.example" -p "$PROJECT" \
        -f "$REPO_ROOT/$FILE" -f "$WORK/image.yml" "$@"
}
up() { dc up --no-deps --no-build --pull never --force-recreate "$@" backup; }
pg() { docker exec -i "$POSTGRES_CONTAINER" "$@"; }
# Run the script on stdin as root in a container with the project's volumes.
vol() {
    docker run --rm -i --network "${PROJECT}_default" \
        -v "${PROJECT}_backup_data:/backups" -v "${PROJECT}_upload_staging:/staging" \
        -e AWS_ACCESS_KEY_ID="$S3_ACCESS_KEY_ID" -e AWS_SECRET_ACCESS_KEY="$S3_SECRET_ACCESS_KEY" \
        -e AWS_DEFAULT_REGION=us-east-1 -e BUCKET="s3://$PROJECT" \
        --entrypoint bash "$IMAGE" -euo pipefail -s -- "$@"
}

cleanup() {
    local container
    for FILE in "${FILES[@]}"; do
        use || true
        vol <<'SH' || true
aws configure set default.s3.addressing_style path
aws --endpoint-url http://minio:9000 s3 rb --force "$BUCKET" >/dev/null
SH
        for container in "$POSTGRES_CONTAINER" "$MINIO_CONTAINER"; do
            docker network disconnect "${PROJECT}_default" "$container" || true
        done
        dc down -v || true
    done
    # By file name, because a stopped probe may not have reported its device.
    # shellcheck disable=SC2016 # expands in the container
    docker run --rm --init --privileged -e FAT="$FAT" alpine sh -c '
        losetup -a | grep "/$FAT\$" | cut -d: -f1 | xargs -r -n 1 losetup -d' || true
    docker volume rm "geolens-nonroot-$$-disk" "geolens-nonroot-$$-probe" || true
    pg dropdb -U "$PGUSER" --if-exists --force "$POSTGRES_DB" || true
    pg dropdb -U "$PGUSER" --if-exists --force "${POSTGRES_DB}_restored" || true
    rm -rf "$WORK"
} >/dev/null 2>&1
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

ok() { echo "ok - $FILE: $1"; }
fail() {
    echo "FAIL: $FILE: $1"
    [ -z "$CID" ] || docker logs "$CID" 2>&1 | tail -n 60 || true
    exit 1
}

wait_for_cycles() {
    local logs deadline=$((SECONDS + 240))
    until logs="$(docker logs "$CID" 2>&1)" \
        && [ "$(grep -c 'Backup cycle complete' <<< "$logs")" -ge "$1" ]; do
        [[ "$logs" != *ERROR:* ]] || fail "a backup cycle failed"
        [ "$SECONDS" -lt "$deadline" ] || fail "no backup cycle $1 within 4 minutes"
        sleep 2
    done
}

newest_ts() {
    vol <<'SH'
ls /backups/daily | sed -nE 's/.*_([0-9]{8}_[0-9]{6})\.dump$/\1/p' | sort | tail -n 1
SH
}

marker_time() { echo "stat --format=%Y '/backups/$1'" | vol; }

# Every file outside photos/, which stands for an operator's own files.
owners() {
    vol <<'SH'
find /backups -path /backups/photos -prune -o -exec stat --format=%u:%g {} + | sort -u
SH
}

files() {
    vol <<'SH'
find /backups -type d -exec stat --format='%n %a' {} + -o -exec stat --format='%n %a %y %h %i' {} + | sort
SH
}

rows() {
    pg psql -U "$PGUSER" -d "$1" -XAtc "SELECT count(*), md5(string_agg(r::text, ',' ORDER BY id)) FROM catalog.records r
        UNION ALL SELECT count(*), md5(string_agg(d::text, ',' ORDER BY id)) FROM catalog.datasets d"
}

# A set is good when its dump and archive give back exactly the source.
check_set() {
    local ts="$1" restored="${POSTGRES_DB}_restored"
    pg dropdb -U "$PGUSER" --if-exists "$restored"
    pg createdb -U "$PGUSER" "$restored"
    vol "${POSTGRES_DB}_$ts" <<'SH' | pg pg_restore -U "$PGUSER" -d "$restored" --no-owner --exit-on-error \
        || fail "the dump of $ts does not restore"
cat "/backups/daily/$1.dump"
SH
    [ "$(rows "$restored")" = "$(rows "$POSTGRES_DB")" ] || fail "the dump of $ts restores other rows"
    vol "$ts" <<'SH' || fail "the archive or globals file of $ts is incomplete"
grep -q 'CREATE ROLE' "/backups/daily/globals-$1.sql"
out="$(mktemp -d)"
tar xzf "/backups/daily/staging-$1.tar.gz" -C "$out"
diff -r /staging "$out"
tree() { (cd "$1" && find . -mindepth 1 -exec stat --format='%n %F %a %u:%g' {} + | sort); }
diff <(tree /staging) <(tree "$out")
SH
}

check_offsite() {
    vol "$1" <<'SH' || fail "the offsite copy of $1 differs"
aws configure set default.s3.addressing_style path
copies=(/backups/daily/*"$1"*)
[ "${#copies[@]}" -eq 3 ]
for copy in "${copies[@]}"; do
    aws --endpoint-url http://minio:9000 s3 cp "$BUCKET/backups/daily/${copy##*/}" - | cmp - "$copy"
done
SH
}

check_process() {
    local uids
    uids="$(docker exec "$CID" ps -eo uid=,args= | awk '$2 == "bash" && $3 ~ /backup-entrypoint/ { print $1 }' | sort -u)"
    [ "$uids" = 1001 ] || fail "the backup process runs as uid '$uids'"
    if docker exec "$CID" touch /probe 2>/dev/null; then fail "the root file system is writable"; fi
    docker exec "$CID" sh -c '[ "$(stat --format=%u "$1")" = 1001 ] && grep -q "addressing_style = path" "$1"' \
        sh /home/appuser/.aws/config || fail "the AWS CLI settings were not written"
}

# Docker's init stays root, so it needs the KILL capability to signal uid 1001.
# Without it, init itself exits with 1. A stop signal that the waiting shell
# ignores ends in Docker's SIGKILL after the time limit, which exits with 137.
check_stop() {
    local code
    timeout 30 docker stop -t 5 "$CID" >/dev/null || fail "docker stop did not finish"
    code="$(docker inspect --format '{{.State.ExitCode}}' "$CID")"
    [ "$code" = 143 ] || fail "docker stop ended the container with exit code $code"
}

# This image under the Compose files before 1.38: root without capabilities.
older_compose_backup() {
    docker run --rm --init --cap-drop ALL --security-opt no-new-privileges=true \
        --tmpfs /var/lib/postgresql:size=1m,mode=0700 --network "${PROJECT}_default" \
        -v "${PROJECT}_backup_data:/backups" -v "${PROJECT}_upload_staging:/staging:ro" \
        -e POSTGRES_USER -e POSTGRES_PASSWORD -e POSTGRES_DB "$IMAGE" --run-backup > "$WORK/older.log" 2>&1
}

# Attach a FAT disk, which has no owners of its own, and mount it once. A host may
# refuse either step, so a failure returns 1 and leaves its cause in $1. Without
# --init, sh as PID 1 would ignore the signal that timeout sends.
make_disk() {
    local probe="geolens-nonroot-$$-probe"
    {
        # shellcheck disable=SC2016 # expands in the container
        DISK="$(timeout -k 10 120 docker run --rm --init --privileged -e FAT="$FAT" \
            -v "geolens-nonroot-$$-disk:/disk" alpine sh -ec '
            dd if=/dev/zero of="/disk/$FAT" bs=1M count=64 2>/dev/null
            mkfs.vfat "/disk/$FAT" >&2
            loop="$(losetup -f)"
            losetup "$loop" "/disk/$FAT"
            echo "$loop"')" \
            && docker volume create --driver local -o type=vfat -o device="$DISK" "$probe" >/dev/null \
            && timeout -k 10 120 docker run --rm --init -v "$probe:/disk" alpine touch /disk/probe \
            && docker volume rm "$probe" >/dev/null
    } 2> "$1"
}

# Mount the FAT disk as the backup volume.
mount_disk() {
    dc rm -sf backup >/dev/null 2>&1
    docker volume rm "${PROJECT}_backup_data" >/dev/null
    docker volume create --driver local -o type=vfat -o device="$DISK" -o o="$1" \
        --label com.docker.compose.project="$PROJECT" --label com.docker.compose.volume=backup_data \
        "${PROJECT}_backup_data" >/dev/null
}

# Start the service, wait for its first cycle and a healthy state, and check the set.
start_on() {
    local wanted="$1" health="" deadline
    up -d || fail "the service does not start on this volume"
    use
    wait_for_cycles 1
    deadline=$((SECONDS + 60))
    until [ "$health" = healthy ]; do
        [ "$SECONDS" -lt "$deadline" ] || fail "the service is '$health', not healthy"
        sleep 1
        health="$(docker inspect --format '{{.State.Health.Status}}' "$CID")"
    done
    [ "$(docker exec "$CID" ps -eo uid=,args= | awk '$2 == "bash" { print $1 }' | sort -u)" = "$wanted" ] \
        || fail "the backup process does not run as uid $wanted"
    [ "$(docker logs "$CID" 2>&1 | grep -c 'WARNING: uid 1001 cannot write .* still run as root')" = "$((wanted == 0))" ] \
        || fail "wrong number of warnings about root"
    check_offsite "$(newest_ts)"
    check_set "$(newest_ts)"
}

# Storage that only root can write is backed up and pruned as root.
check_root_only() {
    local first days
    export BACKUP_RETENTION_DAILY=1
    start_on 0
    first="$(newest_ts)"
    # Two older days, of which a retention of one day keeps one complete set.
    for days in 2 3; do
        vol "$first" "$(echo "date --date='$days days ago' +%Y%m%d" | vol)_020000" <<'SH'
for file in /backups/daily/*"$1"*; do cp "$file" "${file/$1/$2}"; done
SH
    done
    start_on 0
    [ "$(newest_ts)" != "$first" ] || fail "the second start wrote no new set"
    [ "$(echo 'ls /backups/daily/*.dump | wc -l' | vol)" -le 2 ] || fail "retention pruned nothing"
}

# Give the volume to user $1 alone and print the user a run starts as. Without
# these capabilities root can neither change an owner nor write any file, as on a
# file server that refuses root.
squashed_uid() {
    echo "chown -R $1:$1 /backups; chmod 0700 /backups" | vol
    docker run --rm --cap-drop ALL --cap-add SETUID --cap-add SETGID \
        -v "${PROJECT}_backup_data:/backups" --entrypoint bash "$IMAGE" -c '
            sed "s/^CRON_EXPR=.*/id -u; exit 0/" /scripts/backup-entrypoint.sh > /tmp/start.sh
            chmod 0755 /tmp/start.sh
            exec /tmp/start.sh' 2>/dev/null | tail -n 1
}

docker run --rm --user 1001 --entrypoint sh "$IMAGE" -c 'touch "$HOME/probe"' \
    || { echo "FAIL: the image gives uid 1001 no writable home"; exit 1; }

pg createdb -U "$PGUSER" "$POSTGRES_DB"
pg psql -U "$PGUSER" -d "$POSTGRES_DB" -Xq -v ON_ERROR_STOP=1 <<'SQL'
CREATE SCHEMA catalog;
CREATE TABLE catalog.records (id serial PRIMARY KEY, name text);
CREATE TABLE catalog.datasets (id serial PRIMARY KEY, slug text);
INSERT INTO catalog.records (name) SELECT 'record-' || g FROM generate_series(1, 113) g;
INSERT INTO catalog.datasets (slug) SELECT 'dataset-' || g FROM generate_series(1, 57) g;
SQL

for FILE in "${FILES[@]}"; do
    use
    up --no-start
    docker network connect --alias db "${PROJECT}_default" "$POSTGRES_CONTAINER"
    docker network connect --alias minio "${PROJECT}_default" "$MINIO_CONTAINER"
    vol <<'SH'
aws configure set default.s3.addressing_style path
aws --endpoint-url http://minio:9000 s3 mb "$BUCKET"
cd /staging
mkdir -p rasters geolens_raster_scratch_abcd1234
echo raster > rasters/object.tif
echo private > oapif_items_1.geojson
echo scratch > geolens_raster_scratch_abcd1234/tile.tif
chmod 0600 oapif_items_1.geojson geolens_raster_scratch_abcd1234/tile.tif
chmod 0700 geolens_raster_scratch_abcd1234
chown -R 1001:1001 .
SH
done

# --- A new volume, then the next scheduled run ------------------------------
for FILE in "${FILES[@]}"; do
    use
    up -d
done

declare -A first
for FILE in "${FILES[@]}"; do
    use
    wait_for_cycles 1
    first[$FILE]="$(newest_ts)"
    [ "$(owners)" = 1001:1001 ] || fail "files on a new volume belong to $(owners)"
    check_process
    check_offsite "${first[$FILE]}"
    check_set "${first[$FILE]}"
    ok "a new volume gets a restorable set and offsite copy from uid 1001"
done

# The checks above can outlast a schedule set before them, so start again with one.
scheduled=$((($(date +%s) / 60 + 3) * 60))
export BACKUP_SCHEDULE="$((scheduled / 60 % 60)) $((scheduled / 3600 % 24)) * * *"
for FILE in "${FILES[@]}"; do
    use
    up -d
done
for FILE in "${FILES[@]}"; do
    use
    wait_for_cycles 2
    second="$(newest_ts)"
    [[ "$second" > "${first[$FILE]}" ]] || fail "the scheduled run wrote no new set"
    for marker in .last-success .last-offsite-success; do
        [ "$(marker_time "$marker")" -ge "$scheduled" ] || fail "the scheduled run left $marker old"
    done
    check_offsite "$second"
    check_set "$second"
    ok "the scheduled run writes a second restorable set"
    check_stop
    ok "docker stop ends the backup process of uid 1001 with SIGTERM"
done
unset BACKUP_SCHEDULE

# --- A volume that a root container filled ----------------------------------
for FILE in "${FILES[@]}"; do
    use
    old="$(echo "date --date='7 days ago' +%Y%m%d" | vol)_020000"
    # Age the last set into another retention day and week, and give it to root.
    vol "$(newest_ts)" "$old" <<'SH'
cd /backups
for file in daily/*"$1"*; do mv "$file" "${file/$1/$2}"; done
rm -f weekly/*
ln daily/*"$2"* weekly/
sed -i.bak "s/$1/$2/" .last-good-dump
rm .last-good-dump.bak
mkdir photos
touch .allow-empty-staging photos/cat.jpg
chmod 0640 photos/cat.jpg
touch --date='7 days ago' daily/* .last-* .allow-empty-staging photos/cat.jpg
chown -R root:root .
chown -R 1234:1234 photos
SH
    before="$(files)"

    # A failed cycle changes no file, so this shows the handover alone.
    if dc run --rm --no-deps -T -e POSTGRES_HOST=127.0.0.1 backup --run-backup > "$WORK/failed.log" 2>&1; then
        fail "a backup without a database succeeded"
    fi
    grep -q 'ERROR: pg_dump failed' "$WORK/failed.log" || { cat "$WORK/failed.log"; fail "the cycle failed early"; }
    diff <(echo "$before") <(files) || fail "the handover changed a mode, time or link"
    [ "$(owners)" = 1001:1001 ] || fail "retained files belong to $(owners)"
    ok "retained sets and markers keep their modes, times and links"

    started="$(date +%s)"
    up -d
    use
    wait_for_cycles 1
    check_process
    newest="$(newest_ts)"
    [[ "$newest" > "$old" ]] || fail "the start wrote no new set"
    for marker in .last-success .last-offsite-success; do
        [ "$(marker_time "$marker")" -ge "$started" ] || fail "the start left $marker old"
    done
    check_offsite "$newest"
    check_set "$newest"
    check_set "$old"
    after="$(files)"
    diff <(grep -e "$old" -e photos <<< "$before") <(grep -e "$old" -e photos <<< "$after") \
        || fail "the backup changed a retained or foreign file"
    [ "$(echo 'stat --format=%u:%g /backups/photos /backups/photos/cat.jpg' | vol | sort -u)" = 1234:1234 ] \
        || fail "a foreign file changed owner"
    ok "a volume filled by root gets a new set beside the retained one"
    docker kill "$CID" >/dev/null

    # --- Back to a root container ---------------------------------------------
    # Such a container can't archive private files, so only the volume may refuse it.
    echo 'chmod -R a+rX /staging' | vol
    if older_compose_backup; then fail "an older Compose file can write files of uid 1001"; fi
    grep -q '/backups/.*Permission denied' "$WORK/older.log" \
        || { cat "$WORK/older.log"; fail "the backup before the reversal failed for another reason"; }
    awk '/^##+ / { on = $0 ~ /^#+ Backups run without root$/ } on && /^```/ { code = !code; next } on && code' \
        "$REPO_ROOT/UPGRADING.md" | sed "s/^project=.*/project='$PROJECT'/" > "$WORK/reversal.sh"
    grep -q "^project='$PROJECT'$" "$WORK/reversal.sh" || fail "UPGRADING.md has no command that returns the files to root"
    bash "$WORK/reversal.sh" >/dev/null
    diff <(echo "$after") <(files) || fail "the reversal changed a mode, time or link"
    [ "$(owners)" = 0:0 ] || fail "after the reversal files belong to $(owners)"
    older_compose_backup || { cat "$WORK/older.log"; fail "no backup under an older Compose file"; }
    grep -q 'WARNING: .*docker-compose' "$WORK/older.log" || fail "no warning under an older Compose file"
    [[ "$(newest_ts)" > "$newest" ]] || fail "an older Compose file wrote no new set"
    check_set "$(newest_ts)"
    ok "after the documented reversal an older Compose file backs up as root"
done

# --- Storage that uid 1001 can't write --------------------------------------
# On the last project's volume: a directory without search permission, then fixed.
echo 'chown 0:0 /backups; chown -R 0:0 /backups/daily /backups/weekly /backups/.last-*; chmod 0600 /backups/daily' | vol
check_root_only
[ "$(owners)" = 0:0 ] || fail "a volume that stays with root has files of $(owners)"
ok "a volume only root can write keeps its owners and is backed up as root"
echo 'chmod 0700 /backups/daily' | vol
start_on 1001
[ "$(owners)" = 1001:1001 ] || fail "after the repair files belong to $(owners)"
ok "the next start after the repair drops root"

dc rm -sf backup >/dev/null 2>&1
[ "$(squashed_uid 1001)" = 1001 ] || fail "storage that accepts only uid 1001 does not drop root"
[ "$(squashed_uid 0)" = 0 ] || fail "storage that accepts only root does not stay with root"
[[ "$(squashed_uid 1234)" == *'ERROR: uid 1001 cannot '* ]] || fail "storage that refuses both users does not stop the start"
ok "a start uses whichever user the storage accepts, and stops when it accepts none"

# --- A FAT disk, whose owner is fixed when it is mounted ---------------------
disk_legs=("a disk mounted for root is backed up and pruned as root" "the same disk mounted for uid 1001 drops root")
if make_disk "$WORK/disk.err"; then
    mount_disk umask=022
    check_root_only
    ok "${disk_legs[0]}"
    mount_disk uid=1001,gid=1001,umask=022
    start_on 1001
    ok "${disk_legs[1]}"
else
    printf 'NOT RUN - no FAT disk on this host: %s\n' "${disk_legs[@]}"
    reason="$(grep -v -e '^$' -e 'docker run --help' "$WORK/disk.err" | tail -n 1 || true)"
    echo "  reason: ${reason:-timed out}"
fi

echo "PASS: the backup service of both Compose files runs without root"
