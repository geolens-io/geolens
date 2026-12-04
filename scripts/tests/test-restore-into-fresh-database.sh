#!/usr/bin/env bash
# restore.sh leaves either the restored dump or the untouched original database,
# keeping the replaced one under the name it prints. Runs the real restore.sh
# against a disposable db-only compose project, which it removes on exit.
#
#   bash scripts/tests/test-restore-into-fresh-database.sh
#
# Prints "SKIP:" and exits 0 when Docker is unavailable.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1 \
    || ! docker info >/dev/null 2>&1; then
    echo "SKIP: docker with the compose plugin is not available"
    exit 0
fi

# Its own project, never the one a developer's stack runs as.
export COMPOSE_PROJECT_NAME="${RESTORE_TEST_PROJECT:-geolens-restore-swap-test-$$}"
case "$COMPOSE_PROJECT_NAME" in
    geolens | "") echo "FAIL: refusing to run against compose project '${COMPOSE_PROJECT_NAME}'" >&2; exit 1 ;;
esac
export COMPOSE_FILE="$REPO_ROOT/scripts/tests/ci-restore-db.compose.yml"
random_secret() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
export POSTGRES_USER=geolens
export POSTGRES_DB=geolens
POSTGRES_PASSWORD="$(random_secret)"
GEOLENS_RUNTIME_DB_PASSWORD="$(random_secret)"
export POSTGRES_PASSWORD GEOLENS_RUNTIME_DB_PASSWORD
export GEOLENS_RUNTIME_DB_ROLE=geolens_restore_test_app

WORK="$(mktemp -d)"
cleanup() {
    docker compose -f "$COMPOSE_FILE" down -v --remove-orphans >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT

# restore.sh runs from a copy without a .env, so a developer's .env cannot
# point it at another stack.
FAKE="$WORK/repo"
mkdir -p "$FAKE/scripts/lib"
cp "$REPO_ROOT/scripts/restore.sh" "$FAKE/scripts/restore.sh"
cp "$REPO_ROOT/scripts/lib/common.sh" "$FAKE/scripts/lib/common.sh"

PASS=0
FAIL=0
ok() { PASS=$((PASS + 1)); echo "ok - $1"; }
bad() { FAIL=$((FAIL + 1)); echo "not ok - $1"; }

dc() { docker compose -f "$COMPOSE_FILE" "$@"; }
psql_db() { dc exec -T db psql -X -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" "$@"; }
# A failed query yields an empty value, so a wrecked database fails the
# assertion that reads it instead of ending the run.
value() { { psql_db -tA -d "$1" -c "$2" 2>/dev/null || true; } | tr -d '\r'; }

echo "Starting the disposable db project ${COMPOSE_PROJECT_NAME}..."
dc up -d --build --wait db >/dev/null 2>&1 || { dc up -d --build --wait db; exit 1; }

# A GeoLens-shaped database with properties that live on the database object
# rather than in a dump, reconciled the way a running install is.
seed_original() {
    psql_db -d postgres <<'EOSQL'
SELECT format('DROP DATABASE %I WITH (FORCE)', datname) FROM pg_database
WHERE datname = 'geolens' OR datname LIKE 'geolens\_before\_restore\_%'
   OR datname LIKE 'geolens\_restoring\_%'
\gexec
SELECT 'CREATE ROLE geolens_restore_test_owner NOLOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'geolens_restore_test_owner')
\gexec
SELECT 'CREATE ROLE geolens_restore_test_bi NOLOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'geolens_restore_test_bi')
\gexec
CREATE DATABASE geolens OWNER geolens_restore_test_owner CONNECTION LIMIT 90;
COMMENT ON DATABASE geolens IS 'restore test original';
ALTER DATABASE geolens SET search_path TO catalog, data, public;
ALTER DATABASE geolens SET work_mem TO '24MB';
GRANT CONNECT ON DATABASE geolens TO geolens_restore_test_bi;
EOSQL
    psql_db -d geolens <<'EOSQL'
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS vector;
-- What the postgis image's own init and init-db.sh add to POSTGRES_DB.
CREATE EXTENSION IF NOT EXISTS postgis_topology;
CREATE EXTENSION IF NOT EXISTS fuzzystrmatch;
CREATE EXTENSION IF NOT EXISTS postgis_tiger_geocoder;
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE SCHEMA catalog;
CREATE SCHEMA data;
CREATE TABLE catalog.records (id serial PRIMARY KEY, name text NOT NULL);
CREATE TABLE catalog.datasets (
    id serial PRIMARY KEY,
    record_id int NOT NULL REFERENCES catalog.records (id),
    slug text NOT NULL
);
CREATE TABLE catalog.stories (id serial PRIMARY KEY, title text NOT NULL);
INSERT INTO catalog.records (name) SELECT 'record-' || g FROM generate_series(1, 113) g;
INSERT INTO catalog.datasets (record_id, slug) SELECT g, 'dataset-' || g FROM generate_series(1, 57) g;
INSERT INTO catalog.stories (title) SELECT 'story-' || g FROM generate_series(1, 5) g;
CREATE TABLE data.features (id serial PRIMARY KEY, geom public.geometry(Point, 4326), label text);
INSERT INTO data.features (geom, label)
SELECT public.ST_SetSRID(public.ST_MakePoint(g, g), 4326), 'feature-' || g FROM generate_series(1, 20) g;
EOSQL
    dc exec -T db /usr/local/bin/configure-runtime-db-role >/dev/null
    psql_db -d postgres -c \
        "ALTER ROLE ${GEOLENS_RUNTIME_DB_ROLE} IN DATABASE geolens SET statement_timeout TO '45s';"
}

# What an upgrade does after the dump: a table with a foreign key to a dumped
# one, a new column, and changed rows.
upgrade_original() {
    psql_db -d geolens <<'EOSQL'
CREATE TABLE catalog.story_grants (
    id serial PRIMARY KEY,
    story_id int NOT NULL REFERENCES catalog.stories (id),
    grantee text NOT NULL
);
INSERT INTO catalog.story_grants (story_id, grantee) SELECT g, 'user-' || g FROM generate_series(1, 5) g;
ALTER TABLE catalog.datasets ADD COLUMN extra text;
UPDATE catalog.records SET name = name || '-upgraded' WHERE id <= 10;
DELETE FROM catalog.datasets WHERE id > 50;
INSERT INTO catalog.records (name) VALUES ('added-after-dump');
EOSQL
}

take_dump() {
    DUMP="$WORK/geolens_20260101_000000.dump"
    dc exec -T db pg_dump -U "$POSTGRES_USER" -d geolens -Fc --no-owner --no-acl > "$DUMP"
}

# Row counts and a checksum of every row of each table.
snapshot() {
    value "$1" "SELECT string_agg(t, ' ' ORDER BY t) FROM (
        SELECT 'records:' || count(*) || ':' || md5(string_agg(r::text, ',' ORDER BY r.id)) AS t FROM catalog.records r
        UNION ALL SELECT 'datasets:' || count(*) || ':' || md5(string_agg(d::text, ',' ORDER BY d.id)) FROM catalog.datasets d
        UNION ALL SELECT 'stories:' || count(*) || ':' || md5(string_agg(s::text, ',' ORDER BY s.id)) FROM catalog.stories s
        UNION ALL SELECT 'features:' || count(*) || ':' || md5(string_agg(f::text, ',' ORDER BY f.id)) FROM data.features f
    ) AS parts;"
}

db_settings() {
    value postgres "SELECT string_agg(COALESCE(pg_get_userbyid(NULLIF(s.setrole, 0)), '*') || ':' || c, ',' ORDER BY s.setrole, c)
        FROM pg_db_role_setting s JOIN pg_database d ON d.oid = s.setdatabase, unnest(s.setconfig) c
        WHERE d.datname = '$1';"
}
db_oid() { value postgres "SELECT oid FROM pg_database WHERE datname = '$1';"; }
restore_databases() {
    value postgres "SELECT COALESCE(string_agg(datname, ' ' ORDER BY datname), '') FROM pg_database
        WHERE datname LIKE 'geolens\_restoring\_%' OR datname LIKE 'geolens\_before\_restore\_%';"
}
has_story_grants() { value "$1" "SELECT to_regclass('catalog.story_grants') IS NOT NULL;"; }

# A dump whose data load fails partway: a CHECK constraint calls a function
# that reads a table loaded after the checked one.
seed_failing_load() {
    seed_original
    psql_db -d geolens <<'EOSQL'
CREATE TABLE public.z_lookup (v int PRIMARY KEY);
INSERT INTO public.z_lookup SELECT generate_series(1, 5);
CREATE FUNCTION public.in_lookup(int) RETURNS boolean LANGUAGE plpgsql STABLE
AS $$ BEGIN RETURN EXISTS (SELECT 1 FROM public.z_lookup WHERE v = $1); END $$;
CREATE TABLE public.a_checked (v int CHECK (public.in_lookup(v)));
INSERT INTO public.a_checked SELECT generate_series(1, 5);
EOSQL
    take_dump
}

# A dump that restores cleanly but carries an event trigger refusing the
# reconciler's GRANT, so the grant step fails after the swap.
seed_refusing_grants() {
    seed_original
    psql_db -d geolens <<'EOSQL'
CREATE FUNCTION public.refuse_grants() RETURNS event_trigger LANGUAGE plpgsql
AS $$ BEGIN RAISE EXCEPTION 'grants refused by the restore test'; END $$;
CREATE EVENT TRIGGER refuse_grants ON ddl_command_start WHEN TAG IN ('GRANT')
EXECUTE FUNCTION public.refuse_grants();
EOSQL
    take_dump
}

# A dump that restores cleanly but carries an event trigger that holds the
# reconciler's GRANT in pg_sleep, so a test can act while the grant step runs
# after the swap.
seed_slow_grants() {
    seed_original
    psql_db -d geolens <<'EOSQL'
CREATE FUNCTION public.slow_grants() RETURNS event_trigger LANGUAGE plpgsql
AS $$ BEGIN PERFORM pg_sleep(300); END $$;
CREATE EVENT TRIGGER slow_grants ON ddl_command_start WHEN TAG IN ('GRANT')
EXECUTE FUNCTION public.slow_grants();
EOSQL
    take_dump
}

# Polls a query on the postgres database until it returns t.
wait_until() {
    local _i
    for _i in $(seq 1 240); do
        [ "$(value postgres "$1")" = "t" ] && return 0
        sleep 0.25
    done
    return 1
}
GRANT_SLEEPING="SELECT EXISTS (SELECT 1 FROM pg_stat_activity
    WHERE datname = 'geolens' AND wait_event = 'PgSleep');"

# Starts restore.sh as a job in its own process group, as a terminal runs it,
# so `kill -INT -- -$RESTORE_PID` acts as a Ctrl-C.
start_restore_in_group() {
    : > "$WORK/out.txt"
    set -m
    ( cd "$WORK" && exec bash "$FAKE/scripts/restore.sh" "$DUMP" ) </dev/null > "$WORK/out.txt" 2>&1 &
    RESTORE_PID=$!
    set +m
}

# The original must hold its name with the same OID and rows, and no restore
# database may be left.
assert_original_kept() {
    if [ "$(db_oid geolens)" = "$OID_BEFORE" ] && [ "$(snapshot geolens)" = "$UPGRADED" ] \
        && [ "$(has_story_grants geolens)" = "t" ] && [ -z "$(restore_databases)" ]; then
        ok "$1: the original database is back, unchanged, and no restore database is left"
    else
        bad "$1: original oid $(db_oid geolens) (was $OID_BEFORE), databases left: '$(restore_databases)'"
        show_output
    fi
}

# Runs restore.sh with its output going to a reader that stops reading at the
# first line starting with $1, so every later write hits a closed pipe.
run_restore_into_closed_pipe() {
    ( cd "$WORK" && bash "$FAKE/scripts/restore.sh" "$DUMP" </dev/null 2>&1 ) \
        | { while IFS= read -r line; do
                printf '%s\n' "$line" >> "$WORK/out.txt"
                case "$line" in "$1"*) exit 0 ;; esac
            done; } || true
}

run_restore() {
    RC=0
    ( cd "$WORK" && bash "$FAKE/scripts/restore.sh" "$DUMP" ) </dev/null > "$WORK/out.txt" 2>&1 || RC=$?
}
show_output() { sed 's/^/    # /' "$WORK/out.txt"; }

# ============================================================================
# 1. Rolling back over an upgraded database restores the dump exactly and
#    keeps the upgraded database under the printed name.
# ============================================================================
echo "[1/11] restore over an upgraded database"
seed_original
DUMPED="$(snapshot geolens)"
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
SETTINGS_BEFORE="$(db_settings geolens)"
run_restore

if [ "$RC" = "0" ]; then ok "restore over an upgraded database exits 0"; else bad "restore exited $RC"; show_output; fi
if [ "$(snapshot geolens)" = "$DUMPED" ]; then
    ok "the database equals the dump"
else
    bad "the database differs from the dump: $(snapshot geolens) != $DUMPED"
fi
if [ "$(has_story_grants geolens)" = "f" ]; then ok "the table added after the dump is gone"; else bad "the table added after the dump survived the restore"; fi

KEPT="$(sed -n 's/^The database this restore replaced is kept as \(.*\)$/\1/p' "$WORK/out.txt")"
case "$KEPT" in
    geolens_before_restore_*) ok "the output names the kept database ($KEPT)" ;;
    *) bad "the output does not name the kept database"; show_output ;;
esac
if [ -n "$KEPT" ] && [ -n "$(db_oid "$KEPT")" ] && [ "$(snapshot "$KEPT")" = "$UPGRADED" ] \
    && [ "$(has_story_grants "$KEPT")" = "t" ]; then
    ok "the replaced database is kept, unchanged, under the printed name"
else
    bad "the kept database is missing or changed"
fi
if [ "$(restore_databases)" = "$KEPT" ]; then ok "no temporary database is left"; else bad "databases left: $(restore_databases)"; fi

PROPS="$(value postgres "SELECT pg_get_userbyid(datdba) || '|' || datconnlimit || '|'
        || COALESCE(shobj_description(oid, 'pg_database'), '') || '|'
        || has_database_privilege('geolens_restore_test_bi', oid, 'CONNECT') || '|'
        || has_database_privilege('public', oid, 'CONNECT')
    FROM pg_database WHERE datname = 'geolens';")"
if [ "$PROPS" = "geolens_restore_test_owner|90|restore test original|true|false" ]; then
    ok "owner, connection limit, comment and database grants carry over"
else
    bad "database properties after restore: $PROPS"
fi
case "$SETTINGS_BEFORE" in
    *"*:work_mem=24MB"*"${GEOLENS_RUNTIME_DB_ROLE}:statement_timeout=45s"*) ;;
    *) bad "the original's settings were not seeded: $SETTINGS_BEFORE" ;;
esac
if [ "$(db_settings geolens)" = "$SETTINGS_BEFORE" ]; then
    ok "database and per-role settings carry over"
else
    bad "settings after restore: $(db_settings geolens) != $SETTINGS_BEFORE"
fi
RUNTIME_READ="$(dc exec -T -e PGPASSWORD="$GEOLENS_RUNTIME_DB_PASSWORD" db \
    psql -X -h 127.0.0.1 -U "$GEOLENS_RUNTIME_DB_ROLE" -d geolens -tAc \
    "SELECT count(*) || '|' || current_setting('statement_timeout') || '|' || pg_get_userbyid(relowner)
     FROM catalog.records, pg_class WHERE pg_class.oid = 'data.features'::regclass GROUP BY relowner;" \
    2>&1 | tr -d '\r' || true)"
if [ "$RUNTIME_READ" = "113|45s|${GEOLENS_RUNTIME_DB_ROLE}" ]; then
    ok "the runtime role connects, reads the restored catalog and owns data relations"
else
    bad "runtime role after restore: '$RUNTIME_READ'"
fi

DROP_CMD="$(sed -n 's/^  \(docker compose exec -T db dropdb .*\)$/\1/p' "$WORK/out.txt")"
if [ -n "$DROP_CMD" ] && (cd "$FAKE" && eval "$DROP_CMD") && [ -z "$(db_oid "$KEPT")" ]; then
    ok "the printed command drops the kept database"
else
    bad "the printed drop command did not drop $KEPT: '$DROP_CMD'"
fi

# ============================================================================
# 2. A pg_restore that fails partway leaves the original as it was.
#    A CHECK constraint calls a function that reads a table loaded after the
#    checked one, so loading the checked table's data fails.
# ============================================================================
echo "[2/11] pg_restore fails partway"
seed_failing_load
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
run_restore

if [ "$RC" != "0" ] && grep -q 'pg_restore failed' "$WORK/out.txt"; then
    ok "a pg_restore failure exits nonzero"
else
    bad "a pg_restore failure exited $RC"; show_output
fi
if [ "$(db_oid geolens)" = "$OID_BEFORE" ] && [ "$(snapshot geolens)" = "$UPGRADED" ] \
    && [ "$(has_story_grants geolens)" = "t" ]; then
    ok "the original database is untouched after a failed pg_restore"
else
    bad "the original database changed after a failed pg_restore"
fi
if [ -z "$(restore_databases)" ]; then ok "no temporary database is left after a failed pg_restore"; else bad "databases left: $(restore_databases)"; fi
if grep -q 'is the original, exactly as it was before this run' "$WORK/out.txt"; then
    ok "the error says the original database is untouched"
else
    bad "the error does not say the original database is untouched"; show_output
fi

# ============================================================================
# 3. A grant step that fails after the swap puts the original back. An event
#    trigger restored with the dump refuses the reconciler's GRANT.
# ============================================================================
echo "[3/11] grant reconciliation fails after the swap"
seed_refusing_grants
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
run_restore

if [ "$RC" != "0" ] && grep -q 'Swapping the restored database in' "$WORK/out.txt" \
    && grep -q 'grants refused by the restore test' "$WORK/out.txt"; then
    ok "a grant failure after the swap exits nonzero"
else
    bad "a grant failure after the swap exited $RC"; show_output
fi
if [ "$(db_oid geolens)" = "$OID_BEFORE" ] && [ "$(snapshot geolens)" = "$UPGRADED" ] \
    && [ "$(has_story_grants geolens)" = "t" ]; then
    ok "the original database is back under its name after a failed grant step"
else
    bad "the original database was not put back after a failed grant step"
fi
if [ -z "$(restore_databases)" ]; then ok "no temporary or kept database is left after a failed grant step"; else bad "databases left: $(restore_databases)"; fi

# ============================================================================
# 4. A closed pipe on stdout while pg_restore fails: the cleanup still drops
#    the restored copy.
# ============================================================================
echo "[4/11] stdout closes before a failed pg_restore"
seed_failing_load
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
: > "$WORK/out.txt"
run_restore_into_closed_pipe "Restoring from:"
assert_original_kept "closed stdout, failed pg_restore"

# ============================================================================
# 5. A closed pipe on stdout after the swap: the cleanup swaps the original
#    back.
# ============================================================================
echo "[5/11] stdout closes after the swap"
seed_original
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
: > "$WORK/out.txt"
run_restore_into_closed_pipe "Swapping the restored database in"
if grep -q 'Swapping the restored database in' "$WORK/out.txt"; then
    assert_original_kept "closed stdout after the swap"
else
    bad "closed stdout after the swap: the restore never reached the swap"; show_output
fi

# ============================================================================
# 6. SIGTERM during the restore: the cleanup still runs and exits nonzero.
# ============================================================================
echo "[6/11] SIGTERM during the restore"
seed_original
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
( cd "$WORK" && exec bash "$FAKE/scripts/restore.sh" "$DUMP" ) </dev/null > "$WORK/out.txt" 2>&1 &
RESTORE_PID=$!
for _ in $(seq 1 600); do
    grep -q 'Creating the empty database' "$WORK/out.txt" && break
    sleep 0.1
done
kill -TERM "$RESTORE_PID"
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ]; then ok "SIGTERM makes restore.sh exit nonzero ($RC)"; else bad "SIGTERM: restore.sh exited 0"; fi
assert_original_kept "SIGTERM"

# ============================================================================
# 7. A POSTGRES_DB that does not exist: nothing is created or changed, and the
#    message says so.
# ============================================================================
echo "[7/11] POSTGRES_DB does not exist"
RC=0
( cd "$WORK" && POSTGRES_DB=geolens_restore_test_missing bash "$FAKE/scripts/restore.sh" "$DUMP" ) \
    </dev/null > "$WORK/out.txt" 2>&1 || RC=$?
if [ "$RC" != "0" ] && grep -q 'no database was changed' "$WORK/out.txt" \
    && ! grep -q 'exactly as it was' "$WORK/out.txt"; then
    ok "a missing POSTGRES_DB exits nonzero and says no database was changed"
else
    bad "a missing POSTGRES_DB exited $RC"; show_output
fi

# ============================================================================
# 8. Ctrl-C during the grant step and again while the original is put back:
#    the undo still finishes. A SHARE lock on pg_database holds the undo at its
#    first rename, which lets the second Ctrl-C arrive while it runs.
# ============================================================================
echo "[8/11] a second Ctrl-C while the original is put back"
seed_slow_grants
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
start_restore_in_group
if wait_until "$GRANT_SLEEPING"; then
    APP="$(value postgres "SELECT application_name FROM pg_stat_activity
        WHERE datname = 'geolens' AND wait_event = 'PgSleep' LIMIT 1;")"
    case "$APP" in
        geolens-restore-*) ok "the grant step's session carries the restore's application name" ;;
        *) bad "the grant step's session is named '$APP', so the undo cannot end it" ;;
    esac
    dc exec -T -e PGAPPNAME=restore-test-lock db psql -X -q -U "$POSTGRES_USER" -d postgres \
        -c "BEGIN; LOCK TABLE pg_database IN SHARE MODE; SELECT pg_sleep(300);" >/dev/null 2>&1 &
    LOCK_PID=$!
    wait_until "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE relation = 'pg_database'::regclass
        AND mode = 'ShareLock' AND granted);" || bad "the test could not lock pg_database"
    kill -INT -- "-$RESTORE_PID"
    if wait_until "SELECT EXISTS (SELECT 1 FROM pg_stat_activity
            WHERE application_name LIKE 'geolens-restore-%' AND wait_event_type = 'Lock'
              AND query LIKE 'ALTER DATABASE%');"; then
        kill -INT -- "-$RESTORE_PID"
        sleep 2
    else
        bad "the undo never reached its rename"
    fi
    value postgres "SELECT pg_terminate_backend(pid) FROM pg_stat_activity
        WHERE application_name = 'restore-test-lock';" >/dev/null
    wait "$LOCK_PID" || true
else
    bad "the grant step never started"
    kill -INT -- "-$RESTORE_PID"
fi
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ] && grep -q 'is the original, exactly as it was before this run' "$WORK/out.txt"; then
    ok "two Ctrl-Cs exit nonzero and say the original is back"
else
    bad "two Ctrl-Cs exited $RC"; show_output
fi
assert_original_kept "a second Ctrl-C during the undo"

# ============================================================================
# 9. The original is dropped while the grant step runs: the undo fails, and
#    the message keeps the restored copy, the only one left.
# ============================================================================
echo "[9/11] the original is gone when the undo runs"
seed_slow_grants
DUMPED="$(snapshot geolens)"
upgrade_original
OID_BEFORE="$(db_oid geolens)"
start_restore_in_group
if wait_until "$GRANT_SLEEPING"; then
    KEPT_NOW="$(value postgres "SELECT datname FROM pg_database WHERE oid = ${OID_BEFORE};")"
    psql_db -d postgres -c "DROP DATABASE \"${KEPT_NOW}\" WITH (FORCE)" >/dev/null \
        || bad "the test could not drop the original"
else
    bad "the grant step never started"
fi
kill -INT -- "-$RESTORE_PID"
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ] && grep -q 'the only one left: do not drop it' "$WORK/out.txt" \
    && grep -q '^  scripts/restore.sh ' "$WORK/out.txt" \
    && ! grep -qiE 'dropdb|drop the' "$WORK/out.txt"; then
    ok "with the original gone, the message keeps the restored copy and suggests no drop"
else
    bad "the message for a missing original (exit $RC)"; show_output
fi
if [ -n "$(db_oid geolens)" ] && [ "$(snapshot geolens)" = "$DUMPED" ]; then
    ok "the restored copy is left under the name geolens"
else
    bad "the restored copy is not under the name geolens"
fi

# ============================================================================
# 10. A database squatting the restore name blocks the swap back: the message
#     names both databases, and its commands put the original back once the
#     name is free.
# ============================================================================
echo "[10/11] the swap back fails"
seed_slow_grants
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
start_restore_in_group
NEW_NAME=""
if wait_until "$GRANT_SLEEPING"; then
    NEW_NAME="$(sed -n 's/^Creating the empty database \(.*\) to restore into\.\.\.$/\1/p' "$WORK/out.txt")"
    psql_db -d postgres -c "CREATE DATABASE \"${NEW_NAME}\"" >/dev/null \
        || bad "the test could not take the name ${NEW_NAME}"
else
    bad "the grant step never started"
fi
kill -INT -- "-$RESTORE_PID"
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ] && grep -q 'geolens is the restored copy, and the original database is' "$WORK/out.txt" \
    && grep -q 'Only once geolens is the original again, drop the copy' "$WORK/out.txt"; then
    ok "a failed swap back says which database holds which name"
else
    bad "the message for a failed swap back (exit $RC)"; show_output
fi
[ -z "$NEW_NAME" ] || psql_db -d postgres -c "DROP DATABASE \"${NEW_NAME}\"" >/dev/null
SWAP_CMD="$(sed -n 's/^  \(docker compose exec -T db psql .* -c .*\)$/\1/p' "$WORK/out.txt")"
DROP_CMD="$(sed -n 's/^  \(docker compose exec -T db dropdb .*\)$/\1/p' "$WORK/out.txt")"
if [ -n "$SWAP_CMD" ] && [ -n "$DROP_CMD" ] \
    && (cd "$FAKE" && eval "$SWAP_CMD" && eval "$DROP_CMD") >/dev/null 2>&1; then
    assert_original_kept "the printed commands after a failed swap back"
else
    bad "the printed commands did not run: '$SWAP_CMD' / '$DROP_CMD'"
fi

# ============================================================================
# 11. SIGQUIT (Ctrl-\) to restore.sh during the grant step after the swap: the
#     cleanup still puts the original back. Bash runs the trap once the grant
#     step's client returns, which ending its session makes happen.
# ============================================================================
echo "[11/11] SIGQUIT after the swap"
seed_slow_grants
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
start_restore_in_group
if wait_until "$GRANT_SLEEPING"; then
    kill -QUIT "$RESTORE_PID"
    sleep 1
    value postgres "SELECT pg_terminate_backend(pid) FROM pg_stat_activity
        WHERE datname = 'geolens' AND wait_event = 'PgSleep';" >/dev/null
else
    bad "the grant step never started"
    kill -INT -- "-$RESTORE_PID"
fi
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ]; then ok "SIGQUIT makes restore.sh exit nonzero ($RC)"; else bad "SIGQUIT: restore.sh exited 0"; fi
assert_original_kept "SIGQUIT after the swap"

echo "# ${PASS} passed, ${FAIL} failed"
[ "$FAIL" -eq 0 ]
