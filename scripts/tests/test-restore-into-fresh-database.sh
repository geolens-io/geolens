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
RESTORE_PID=""
# A cancelled run can leave restore.sh running in its own process group, or
# stopped by case 17, so the terminal's signal never reaches it. It is
# continued and sent TERM, with its process group when it leads one, so its
# undo can run. A case's own lock or sleeping grant session can hold that undo
# for minutes, so after 10 seconds the project is removed under it, which ends
# every client it has left. The parent check skips a PID already reaped and
# reused.
restore_alive() {
    local _row
    [ -n "$RESTORE_PID" ] || return 1
    _row="$(ps -o ppid=,stat= -p "$RESTORE_PID" 2>/dev/null)" || return 1
    # shellcheck disable=SC2086 # split into parent PID and state
    set -- $_row
    [ "${1:-}" = "$$" ] && case "${2:-}" in Z*) false ;; *) true ;; esac
}
cleanup() {
    local _i
    if restore_alive; then
        kill -CONT "$RESTORE_PID" 2>/dev/null || true
        kill -TERM -- "-$RESTORE_PID" 2>/dev/null || kill -TERM "$RESTORE_PID" 2>/dev/null || true
        for _i in $(seq 1 100); do restore_alive || break; sleep 0.1; done
    fi
    docker compose down -v --remove-orphans >/dev/null 2>&1 || true
    if restore_alive; then
        for _i in $(seq 1 100); do restore_alive || break; sleep 0.1; done
        restore_alive && { kill -KILL -- "-$RESTORE_PID" 2>/dev/null || kill -KILL "$RESTORE_PID" 2>/dev/null; }
        wait "$RESTORE_PID" 2>/dev/null || true
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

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

# Compose reads the exported COMPOSE_FILE, which the last case extends.
dc() { docker compose "$@"; }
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
-- Named like the copy step's own session settings.
ALTER DATABASE geolens SET geolens_restore.new_db TO 'geolens_restore_test_nowhere';
ALTER DATABASE geolens SET search_path TO catalog, data, public;
ALTER DATABASE geolens SET work_mem TO '24MB';
GRANT CONNECT ON DATABASE geolens TO geolens_restore_test_bi;
-- Settings that would change who runs the copy step, or make it read-only.
ALTER ROLE geolens_restore_test_bi IN DATABASE geolens SET role TO geolens_restore_test_owner;
ALTER ROLE geolens_restore_test_bi IN DATABASE geolens SET session_authorization TO geolens_restore_test_owner;
ALTER ROLE geolens_restore_test_bi IN DATABASE geolens SET transaction_read_only TO on;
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
-- A setting naming an object that exists only in this database.
CREATE TEXT SEARCH CONFIGURATION public.geolens_restore_test_ts (COPY = pg_catalog.simple);
ALTER ROLE geolens_restore_test_bi IN DATABASE geolens
    SET default_text_search_config TO 'public.geolens_restore_test_ts';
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

# Seeds a dump whose load waits for a database named geolens_restore_test_go
# and then fails its CHECK if geolens_restore_test_fail exists, and runs the
# restore. While the load waits, the original is renamed to
# geolens_restore_test_displaced and a new database takes the name geolens.
# $1 is passes or fails.
run_with_name_taken_during_load() {
    seed_original
    psql_db -d postgres -c "CREATE DATABASE geolens_restore_test_go" >/dev/null
    psql_db -d geolens <<'EOSQL'
CREATE FUNCTION public.wait_for_go(int) RETURNS boolean LANGUAGE plpgsql AS $$
BEGIN
    WHILE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'geolens_restore_test_go') LOOP
        PERFORM pg_sleep(0.2);
    END LOOP;
    RETURN NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'geolens_restore_test_fail');
END $$;
CREATE TABLE public.gated (v int CHECK (public.wait_for_go(v)));
INSERT INTO public.gated VALUES (1);
EOSQL
    psql_db -d postgres -c "DROP DATABASE geolens_restore_test_go" >/dev/null
    take_dump
    UPGRADED="$(snapshot geolens)"
    OID_BEFORE="$(db_oid geolens)"
    [ "$1" = passes ] || psql_db -d postgres -c "CREATE DATABASE geolens_restore_test_fail" >/dev/null
    start_restore_in_group
    OTHER_OID=""
    if wait_until "SELECT EXISTS (SELECT 1 FROM pg_stat_activity
            WHERE datname LIKE 'geolens\_restoring\_%' AND wait_event = 'PgSleep');"; then
        psql_db -d postgres -c "ALTER DATABASE geolens RENAME TO geolens_restore_test_displaced" >/dev/null
        psql_db -d postgres -c "CREATE DATABASE geolens" >/dev/null
        OTHER_OID="$(db_oid geolens)"
    else
        bad "the gated load never started"
    fi
    psql_db -d postgres -c "CREATE DATABASE geolens_restore_test_go" >/dev/null
    RC=0
    wait "$RESTORE_PID" || RC=$?
}
drop_name_change_databases() {
    psql_db -d postgres -c "DROP DATABASE IF EXISTS geolens_restore_test_displaced" \
        -c "DROP DATABASE IF EXISTS geolens_restore_test_go" \
        -c "DROP DATABASE IF EXISTS geolens_restore_test_fail" >/dev/null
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

# A psql session the test feeds statement by statement, to hold a lock on
# pg_database and then rename databases inside the same transaction.
start_holder() {
    rm -f "$WORK/holder.fifo"
    mkfifo "$WORK/holder.fifo"
    dc exec -T -e PGAPPNAME=restore-test-holder db psql -X -q -v ON_ERROR_STOP=1 \
        -U "$POSTGRES_USER" -d postgres < "$WORK/holder.fifo" > "$WORK/holder.out" 2>&1 &
    HOLDER_PID=$!
    exec 7> "$WORK/holder.fifo"
}
holder_sql() { printf '%s\n' "$1" >&7; }
end_holder() {
    exec 7>&-
    wait "$HOLDER_PID" || { echo "    # holder: $(cat "$WORK/holder.out")"; }
}
HOLDER_LOCKED="SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a USING (pid)
    WHERE l.relation = 'pg_database'::regclass AND l.mode = 'ShareLock' AND l.granted
      AND a.application_name = 'restore-test-holder');"
RENAME_WAITING="SELECT EXISTS (SELECT 1 FROM pg_stat_activity
    WHERE application_name LIKE 'geolens-restore-%' AND wait_event_type = 'Lock'
      AND query LIKE 'ALTER DATABASE%');"

# Runs a command restore.sh printed from another directory and without
# COMPOSE_FILE, so it works only if it names the project itself.
run_printed() { ( cd / && unset COMPOSE_FILE && eval "$1" ); }

# After a failure past the swap, the restored copy is kept under its restore
# name. With $2 = printed, the printed command must drop it; otherwise (output
# to a closed pipe) the test drops it.
drop_kept_copy() {
    local _copy _cmd
    _copy="$(value postgres "SELECT COALESCE(string_agg(datname, ' '), '') FROM pg_database
        WHERE datname LIKE 'geolens\_restoring\_%';")"
    _cmd="$(sed -n 's/^  \(docker compose .* exec -T db dropdb .*_restoring_.*\)$/\1/p' "$WORK/out.txt")"
    case "$_copy" in
        "" | *" "*) bad "$1: expected one kept restored copy, found '$_copy'"; return ;;
    esac
    if [ -n "$_cmd" ]; then
        run_printed "$_cmd" >/dev/null 2>&1 || bad "$1: the printed drop failed: $_cmd"
    elif [ "${2:-}" = printed ]; then
        bad "$1: no drop command was printed for $_copy"; show_output
    else
        psql_db -d postgres -c "DROP DATABASE \"${_copy}\"" >/dev/null
    fi
    ok "$1: the restored copy is kept as $_copy"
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
echo "[1/19] restore over an upgraded database"
seed_original
DUMPED="$(snapshot geolens)"
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
SETTINGS_BEFORE="$(db_settings geolens)"
run_restore

if [ "$RC" = "0" ]; then ok "restore over an upgraded database exits 0"; else bad "restore exited $RC"; show_output; fi
# The free-space check runs for real in the shipped db image: its size query
# and df answer, rather than falling back to the warning.
if grep -qE '^Free disk space: [0-9]+ MB; the restore needs about [0-9]+ MB\.$' "$WORK/out.txt"; then
    ok "the free disk space is checked before the restore"
else
    bad "the free disk space was not checked"; show_output
fi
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
    *"*:geolens_restore.new_db=geolens_restore_test_nowhere"*"*:work_mem=24MB"*"${GEOLENS_RUNTIME_DB_ROLE}:statement_timeout=45s"*) ;;
    *) bad "the original's settings were not seeded: $SETTINGS_BEFORE" ;;
esac
case "$SETTINGS_BEFORE" in
    *"geolens_restore_test_bi:default_text_search_config=public.geolens_restore_test_ts"*"geolens_restore_test_bi:role=geolens_restore_test_owner"*"geolens_restore_test_bi:transaction_read_only=on"*) ;;
    *) bad "the per-role identity settings were not seeded: $SETTINGS_BEFORE" ;;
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

DROP_CMD="$(sed -n 's/^  \(docker compose .* exec -T db dropdb .*\)$/\1/p' "$WORK/out.txt")"
if [ -n "$DROP_CMD" ] && run_printed "$DROP_CMD" && [ -z "$(db_oid "$KEPT")" ]; then
    ok "the printed command drops the kept database"
else
    bad "the printed drop command did not drop $KEPT: '$DROP_CMD'"
fi

# The first dump predates row retention. A newer dump must keep the policy
# for the owner to review without activating it on the restored table.
psql_db -d geolens <<'EOSQL'
ALTER TABLE catalog.datasets ADD COLUMN retention_column text, ADD COLUMN retention_days int,
    ADD COLUMN retention_table_oid bigint, ADD COLUMN retention_column_attnum int,
    ADD COLUMN retention_column_type text, ADD COLUMN retention_confirmation_id uuid,
    ADD COLUMN paused_retention jsonb;
UPDATE catalog.datasets SET retention_column = 'seen_at', retention_days = 30,
    retention_table_oid = 'data.features'::regclass::oid, retention_column_attnum = 4,
    retention_column_type = 'date', retention_confirmation_id = gen_random_uuid() WHERE id = 1;
ALTER TABLE data.features ADD COLUMN seen_at date DEFAULT DATE '2001-01-01';
CREATE TABLE catalog.cache_generations (name text PRIMARY KEY, generation bigint NOT NULL);
INSERT INTO catalog.cache_generations VALUES ('deployment', 12345), ('settings', 37);
EOSQL
take_dump
run_restore
if [ "$RC" = "0" ] && [ "$(value geolens "SELECT generation <> 12345 FROM catalog.cache_generations WHERE name = 'deployment'")" = t ] \
   && [ "$(value geolens "SELECT generation FROM catalog.cache_generations WHERE name = 'settings'")" = 37 ]; then
    ok "the restored database has a fresh cache namespace with the saved settings counter"
else
    bad "restore reused the old cache namespace or damaged a saved counter"; show_output
fi
if [ "$RC" = "0" ] && [ "$(value geolens "SELECT retention_column IS NULL AND retention_days IS NULL
        AND retention_table_oid IS NULL AND retention_column_attnum IS NULL AND retention_column_type IS NULL
        AND retention_confirmation_id IS NULL
        AND paused_retention = jsonb_build_object('column', 'seen_at', 'days', 30)
        FROM catalog.datasets WHERE id = 1;")" = t ] && [ "$(value geolens 'SELECT count(*) FROM data.features')" = 20 ]; then
    ok "the restore pauses row retention and keeps the policy and rows"
else
    bad "the restore failed to pause row retention"; show_output
fi

# ============================================================================
# 2. A pg_restore that fails partway leaves the original as it was.
#    A CHECK constraint calls a function that reads a table loaded after the
#    checked one, so loading the checked table's data fails.
# ============================================================================
echo "[2/19] pg_restore fails partway"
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
echo "[3/19] grant reconciliation fails after the swap"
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
drop_kept_copy "a failed grant step" printed
if [ -z "$(restore_databases)" ]; then ok "no other database is left after a failed grant step"; else bad "databases left: $(restore_databases)"; fi

# ============================================================================
# 4. A closed pipe on stdout while pg_restore fails: the cleanup still drops
#    the restored copy.
# ============================================================================
echo "[4/19] stdout closes before a failed pg_restore"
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
echo "[5/19] stdout closes after the swap"
seed_original
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
: > "$WORK/out.txt"
run_restore_into_closed_pipe "Swapping the restored database in"
if grep -q 'Swapping the restored database in' "$WORK/out.txt"; then
    drop_kept_copy "closed stdout after the swap"
    assert_original_kept "closed stdout after the swap"
else
    bad "closed stdout after the swap: the restore never reached the swap"; show_output
fi

# ============================================================================
# 6. SIGTERM during the restore: the cleanup still runs and exits nonzero.
# ============================================================================
echo "[6/19] SIGTERM during the restore"
seed_original
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
( cd "$WORK" && exec bash "$FAKE/scripts/restore.sh" "$DUMP" ) </dev/null > "$WORK/out.txt" 2>&1 &
RESTORE_PID=$!
for _ in $(seq 1 600); do
    grep -q 'Running pre-restore setup' "$WORK/out.txt" && break
    sleep 0.1
done
grep -q 'Running pre-restore setup' "$WORK/out.txt" \
    || { bad "SIGTERM: the restore never reached the pre-restore setup"; show_output; }
kill -TERM "$RESTORE_PID"
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ]; then ok "SIGTERM makes restore.sh exit nonzero ($RC)"; else bad "SIGTERM: restore.sh exited 0"; fi
assert_original_kept "SIGTERM"

# ============================================================================
# 7. A POSTGRES_DB that does not exist: nothing is created or changed, and the
#    message says so.
# ============================================================================
echo "[7/19] POSTGRES_DB does not exist"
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
echo "[8/19] a second Ctrl-C while the original is put back"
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
drop_kept_copy "a second Ctrl-C during the undo" printed
assert_original_kept "a second Ctrl-C during the undo"

# ============================================================================
# 9. The original is dropped while the grant step runs: the undo fails, and
#    the message keeps the restored copy, the only one left.
# ============================================================================
echo "[9/19] the original is gone when the undo runs"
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
    && grep -q '^  /.*/restore.sh ' "$WORK/out.txt" \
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
echo "[10/19] the swap back fails"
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
    && grep -q 'Only once geolens is the original again' "$WORK/out.txt" \
    && grep -q 'Check it for writes and recover any you need, then drop it' "$WORK/out.txt"; then
    ok "a failed swap back says which database holds which name"
else
    bad "the message for a failed swap back (exit $RC)"; show_output
fi
[ -z "$NEW_NAME" ] || psql_db -d postgres -c "DROP DATABASE \"${NEW_NAME}\"" >/dev/null
SWAP_CMD="$(sed -n 's/^  \(docker compose .* exec -T db psql .* -c .*\)$/\1/p' "$WORK/out.txt")"
DROP_CMD="$(sed -n 's/^  \(docker compose .* exec -T db dropdb .*\)$/\1/p' "$WORK/out.txt")"
if [ -n "$SWAP_CMD" ] && [ -n "$DROP_CMD" ] \
    && { run_printed "$SWAP_CMD" && run_printed "$DROP_CMD"; } >/dev/null 2>&1; then
    assert_original_kept "the printed commands after a failed swap back"
else
    bad "the printed commands did not run: '$SWAP_CMD' / '$DROP_CMD'"
fi

# ============================================================================
# 11. SIGQUIT (Ctrl-\) to restore.sh during the grant step after the swap: the
#     cleanup still puts the original back. Bash runs the trap once the grant
#     step's client returns, which ending its session makes happen.
# ============================================================================
echo "[11/19] SIGQUIT after the swap"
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
drop_kept_copy "SIGQUIT after the swap" printed
assert_original_kept "SIGQUIT after the swap"

# ============================================================================
# 12. Another database takes the name POSTGRES_DB while the dump loads: the
#     restore renames nothing and drops its copy. A CHECK in the dump waits for
#     a database named geolens_restore_test_go, which holds the load.
# ============================================================================
echo "[12/19] POSTGRES_DB changes before the swap"
run_with_name_taken_during_load passes
if [ "$RC" != "0" ] && grep -q 'is no longer the database this' "$WORK/out.txt"; then
    ok "a POSTGRES_DB replaced during the restore is refused"
else
    bad "a POSTGRES_DB replaced during the restore exited $RC"; show_output
fi
if [ -n "$OTHER_OID" ] && [ "$(db_oid geolens)" = "$OTHER_OID" ] \
    && [ "$(db_oid geolens_restore_test_displaced)" = "$OID_BEFORE" ] \
    && [ "$(snapshot geolens_restore_test_displaced)" = "$UPGRADED" ] && [ -z "$(restore_databases)" ]; then
    ok "nothing was renamed and the restored copy was dropped"
else
    bad "after a replaced POSTGRES_DB: geolens oid $(db_oid geolens) (other $OTHER_OID), databases left: '$(restore_databases)'"
fi
drop_name_change_databases

# ============================================================================
# 13. CREATE DATABASE fails because another database took the restore name
#     after the preflight check: the cleanup leaves that database alone. A
#     rename of template0 held open stalls the restore's CREATE ... TEMPLATE
#     template0 while the test takes the name.
# ============================================================================
echo "[13/19] CREATE DATABASE fails on a taken name"
seed_original
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
dc exec -T -e PGAPPNAME=restore-test-lock db psql -X -q -U "$POSTGRES_USER" -d postgres \
    -c "BEGIN; ALTER DATABASE template0 RENAME TO geolens_restore_test_t0;
        ALTER DATABASE geolens_restore_test_t0 RENAME TO template0; SELECT pg_sleep(300);" \
    >/dev/null 2>&1 &
LOCK_PID=$!
wait_until "SELECT EXISTS (SELECT 1 FROM pg_stat_activity
    WHERE application_name = 'restore-test-lock' AND wait_event = 'PgSleep');" \
    || bad "the test could not hold template0"
start_restore_in_group
SQUAT_OID=""
if wait_until "SELECT EXISTS (SELECT 1 FROM pg_stat_activity
        WHERE application_name LIKE 'geolens-restore-%' AND wait_event_type = 'Lock'
          AND query LIKE 'CREATE DATABASE%');"; then
    NEW_NAME="$(sed -n 's/^Creating the empty database \(.*\) to restore into\.\.\.$/\1/p' "$WORK/out.txt")"
    psql_db -d postgres -c "CREATE DATABASE \"${NEW_NAME}\"" >/dev/null
    SQUAT_OID="$(db_oid "$NEW_NAME")"
else
    bad "the restore's CREATE DATABASE never waited"
fi
value postgres "SELECT pg_terminate_backend(pid) FROM pg_stat_activity
    WHERE application_name = 'restore-test-lock';" >/dev/null
wait "$LOCK_PID" || true
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ] && grep -q 'stopped while creating' "$WORK/out.txt"; then
    ok "a failed CREATE DATABASE exits nonzero and says where it stopped"
else
    bad "a failed CREATE DATABASE exited $RC"; show_output
fi
if [ -n "$SQUAT_OID" ] && [ "$(db_oid "$NEW_NAME")" = "$SQUAT_OID" ]; then
    ok "the database that took the restore name is left alone"
else
    bad "the database that took the restore name was dropped"
fi
[ -z "$SQUAT_OID" ] || psql_db -d postgres -c "DROP DATABASE IF EXISTS \"${NEW_NAME}\"" >/dev/null
assert_original_kept "a failed CREATE DATABASE"

# ============================================================================
# 14. A failure before the swap drops the copy; one after it keeps the copy,
#     which clients could have written to, and prints its drop command (cases
#     3, 8 and 11). Here a write lands in the swapped-in copy before the
#     grant step fails, and survives the undo.
# ============================================================================
echo "[14/19] a write to the swapped-in copy survives the undo"
seed_slow_grants
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
start_restore_in_group
if wait_until "$GRANT_SLEEPING"; then
    psql_db -d geolens -c "INSERT INTO catalog.records (name) VALUES ('written-after-swap')" >/dev/null
    kill -INT -- "-$RESTORE_PID"
else
    bad "the grant step never started"
    kill -INT -- "-$RESTORE_PID"
fi
RC=0
wait "$RESTORE_PID" || RC=$?
COPY_NAME="$(value postgres "SELECT datname FROM pg_database WHERE datname LIKE 'geolens\_restoring\_%';")"
if [ "$RC" != "0" ] && [ -n "$COPY_NAME" ] \
    && [ "$(value "$COPY_NAME" "SELECT count(*) FROM catalog.records WHERE name = 'written-after-swap';")" = "1" ]; then
    ok "the copy with the write is kept as $COPY_NAME"
else
    bad "the copy written to after the swap was not kept (exit $RC)"; show_output
fi
drop_kept_copy "a write after the swap" printed
assert_original_kept "a write after the swap"

# ============================================================================
# 15. Another database takes POSTGRES_DB while the swap waits for its first
#     rename. A session holding SHARE on pg_database blocks the restore's
#     ALTER DATABASE after its checks have passed, then renames the databases
#     in its own transaction. The check after the renames refuses the swap.
#     A CHECK in the dump waits for the role geolens_restore_test_go, which
#     holds the load until the lock is in place.
# ============================================================================
echo "[15/19] POSTGRES_DB changes while the swap waits"
seed_original
psql_db -d postgres -c "CREATE ROLE geolens_restore_test_go NOLOGIN" >/dev/null
psql_db -d geolens <<'EOSQL'
CREATE FUNCTION public.wait_for_role(int) RETURNS boolean LANGUAGE plpgsql AS $$
BEGIN
    WHILE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'geolens_restore_test_go') LOOP
        PERFORM pg_sleep(0.2);
    END LOOP;
    RETURN true;
END $$;
CREATE TABLE public.role_gated (v int CHECK (public.wait_for_role(v)));
INSERT INTO public.role_gated VALUES (1);
EOSQL
psql_db -d postgres -c "DROP ROLE geolens_restore_test_go" >/dev/null
take_dump
upgrade_original
UPGRADED="$(snapshot geolens)"
OID_BEFORE="$(db_oid geolens)"
psql_db -d postgres -c "CREATE DATABASE geolens_restore_test_y" >/dev/null
OTHER_OID="$(db_oid geolens_restore_test_y)"
start_restore_in_group
if wait_until "SELECT EXISTS (SELECT 1 FROM pg_stat_activity
        WHERE datname LIKE 'geolens\_restoring\_%' AND wait_event = 'PgSleep');"; then
    start_holder
    holder_sql "BEGIN; LOCK TABLE pg_database IN SHARE MODE;"
    wait_until "$HOLDER_LOCKED" || bad "the test could not lock pg_database"
    psql_db -d postgres -c "CREATE ROLE geolens_restore_test_go NOLOGIN" >/dev/null
    if wait_until "$RENAME_WAITING"; then
        holder_sql "ALTER DATABASE geolens RENAME TO geolens_restore_test_displaced;
            ALTER DATABASE geolens_restore_test_y RENAME TO geolens; COMMIT;"
    else
        bad "the swap never waited at its rename"
    fi
    end_holder
else
    bad "the gated load never started"
    psql_db -d postgres -c "CREATE ROLE geolens_restore_test_go NOLOGIN" >/dev/null
fi
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ] && grep -q 'is no longer the database this' "$WORK/out.txt" \
    && ! grep -q 'is the original, exactly as it was' "$WORK/out.txt"; then
    ok "a name change during the swap's wait is refused and reported"
else
    bad "a name change during the swap's wait exited $RC"; show_output
fi
if [ "$(db_oid geolens)" = "$OTHER_OID" ] \
    && [ "$(db_oid geolens_restore_test_displaced)" = "$OID_BEFORE" ] \
    && [ "$(snapshot geolens_restore_test_displaced)" = "$UPGRADED" ] && [ -z "$(restore_databases)" ]; then
    ok "the swap renamed nothing and dropped its copy"
else
    bad "after a name change during the swap: geolens oid $(db_oid geolens) (other $OTHER_OID), databases left: '$(restore_databases)'"
fi
psql_db -d postgres -c "DROP DATABASE IF EXISTS geolens_restore_test_displaced" \
    -c "DROP ROLE IF EXISTS geolens_restore_test_go" >/dev/null

# ============================================================================
# 16. Another database takes POSTGRES_DB while the swap back waits for its
#     first rename (the same lock, during the undo after a Ctrl-C in the grant
#     step). The swap back refuses, so nothing is renamed onto the other
#     database and no drop is printed for it.
# ============================================================================
echo "[16/19] POSTGRES_DB changes while the swap back waits"
seed_slow_grants
upgrade_original
OID_BEFORE="$(db_oid geolens)"
psql_db -d postgres -c "CREATE DATABASE geolens_restore_test_w" >/dev/null
OTHER_OID="$(db_oid geolens_restore_test_w)"
start_restore_in_group
COPY_OID=""
if wait_until "$GRANT_SLEEPING"; then
    COPY_OID="$(db_oid geolens)"
    start_holder
    holder_sql "BEGIN; LOCK TABLE pg_database IN SHARE MODE;"
    wait_until "$HOLDER_LOCKED" || bad "the test could not lock pg_database"
    kill -INT -- "-$RESTORE_PID"
    if wait_until "$RENAME_WAITING"; then
        holder_sql "ALTER DATABASE geolens RENAME TO geolens_restore_test_z;
            ALTER DATABASE geolens_restore_test_w RENAME TO geolens; COMMIT;"
    else
        bad "the swap back never waited at its rename"
    fi
    end_holder
else
    bad "the grant step never started"
    kill -INT -- "-$RESTORE_PID"
fi
RC=0
wait "$RESTORE_PID" || RC=$?
if [ "$RC" != "0" ] && grep -q 'changed names during the swap back' "$WORK/out.txt" \
    && ! grep -q dropdb "$WORK/out.txt"; then
    ok "a name change during the swap back's wait is refused, with no drop printed"
else
    bad "a name change during the swap back's wait (exit $RC)"; show_output
fi
KEPT_NOW="$(value postgres "SELECT datname FROM pg_database WHERE oid = ${OID_BEFORE};")"
if [ "$(db_oid geolens)" = "$OTHER_OID" ] && [ -n "$COPY_OID" ] \
    && [ "$(db_oid geolens_restore_test_z)" = "$COPY_OID" ] \
    && case "$KEPT_NOW" in geolens_before_restore_*) true ;; *) false ;; esac; then
    ok "the swap back renamed nothing"
else
    bad "after a name change during the swap back: geolens oid $(db_oid geolens) (other $OTHER_OID), original named '$KEPT_NOW'"
fi
psql_db -d postgres -c "DROP DATABASE IF EXISTS geolens_restore_test_z" >/dev/null

# ============================================================================
# 17. Another session renames the swapped-in copy before the undo runs: the
#     undo keeps it under that name, prints no drop for it, and names the
#     original, still under its kept name. restore.sh is stopped (SIGSTOP)
#     while the test ends the grant step and renames the copy, so the undo
#     starts only after the rename.
# ============================================================================
echo "[17/19] the swapped-in copy is renamed before the undo"
seed_slow_grants
upgrade_original
OID_BEFORE="$(db_oid geolens)"
start_restore_in_group
COPY_OID=""
KEPT_AT_STOP=""
if wait_until "$GRANT_SLEEPING"; then
    COPY_OID="$(db_oid geolens)"
    kill -STOP "$RESTORE_PID"
    KEPT_AT_STOP="$(value postgres "SELECT datname FROM pg_database WHERE oid = ${OID_BEFORE};")"
    value postgres "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
        WHERE datname = 'geolens' AND wait_event = 'PgSleep';" >/dev/null
    wait_until "SELECT NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = 'geolens');" \
        || bad "a session stayed on the copy"
    psql_db -d postgres -c "ALTER DATABASE geolens RENAME TO geolens_restore_test_elsewhere" >/dev/null \
        || bad "the test could not rename the copy"
    kill -CONT "$RESTORE_PID"
else
    bad "the grant step never started"
    kill -INT -- "-$RESTORE_PID"
fi
RC=0
wait "$RESTORE_PID" || RC=$?
KEPT_NOW="$(value postgres "SELECT datname FROM pg_database WHERE oid = ${OID_BEFORE};")"
if [ "$RC" != "0" ] && [ -n "$COPY_OID" ] && [ -n "$KEPT_AT_STOP" ] \
    && grep -q "The restored copy (OID ${COPY_OID}) is now named geolens_restore_test_elsewhere\." "$WORK/out.txt" \
    && grep -q "geolens is no longer the database this" "$WORK/out.txt" \
    && grep -qx "The database this restore started from is now named ${KEPT_AT_STOP}\." "$WORK/out.txt" \
    && ! grep -qE 'dropdb|copy was dropped|exactly as it was' "$WORK/out.txt"; then
    ok "a renamed copy is reported under its new name, with no drop printed"
else
    bad "the report for a copy renamed before the undo (exit $RC)"; show_output
fi
if [ -n "$COPY_OID" ] && [ "$(db_oid geolens_restore_test_elsewhere)" = "$COPY_OID" ] \
    && [ -n "$KEPT_AT_STOP" ] && [ "$KEPT_NOW" = "$KEPT_AT_STOP" ] \
    && case "$KEPT_AT_STOP" in geolens_before_restore_*) true ;; *) false ;; esac; then
    ok "the undo kept the renamed copy and renamed nothing"
else
    bad "after the copy was renamed: copy oid $(db_oid geolens_restore_test_elsewhere) (was $COPY_OID), original named '$KEPT_NOW' (was '$KEPT_AT_STOP')"
fi
psql_db -d postgres -c "DROP DATABASE IF EXISTS geolens_restore_test_elsewhere" >/dev/null

# ============================================================================
# 18. Another database takes POSTGRES_DB while the dump loads, and the load
#     then fails: the report checks the name rather than calling it the
#     original.
# ============================================================================
echo "[18/19] the load fails after POSTGRES_DB changes"
run_with_name_taken_during_load fails
if [ "$RC" != "0" ] && grep -q 'pg_restore failed' "$WORK/out.txt" \
    && grep -q "geolens is no longer the database this" "$WORK/out.txt" \
    && grep -q "which has OID ${OID_BEFORE}\." "$WORK/out.txt" \
    && grep -q 'The restored copy was dropped.' "$WORK/out.txt" \
    && ! grep -q 'exactly as it was' "$WORK/out.txt"; then
    ok "a failed load after POSTGRES_DB changed says it no longer names the original"
else
    bad "the report for a failed load after POSTGRES_DB changed (exit $RC)"; show_output
fi
if [ -n "$OTHER_OID" ] && [ "$(db_oid geolens)" = "$OTHER_OID" ] \
    && [ "$(db_oid geolens_restore_test_displaced)" = "$OID_BEFORE" ] && [ -z "$(restore_databases)" ]; then
    ok "the failed load renamed nothing and dropped its copy"
else
    bad "after a failed load: geolens oid $(db_oid geolens) (other $OTHER_OID), databases left: '$(restore_databases)'"
fi
drop_name_change_databases

# ============================================================================
# 19. The database volume can't hold the restored copy: the restore is refused
#     before anything stops, and when the check is skipped and the disk fills,
#     the failure names the full disk that the server logged to its log files.
#     Last, since PostgreSQL stops for good on the full tmpfs.
# ============================================================================
echo "[19/19] the database volume is too small for the copy"
dc down -v --remove-orphans >/dev/null 2>&1 || true
export COMPOSE_FILE="${COMPOSE_FILE}:$REPO_ROOT/scripts/tests/ci-restore-db.small-disk.compose.yml"
dc up -d --wait db >/dev/null 2>&1 || { dc up -d --wait db; exit 1; }
seed_original
psql_db -d geolens -c "CREATE TABLE data.bulk AS
    SELECT g, md5(g::text) || md5((g + 1)::text) AS t FROM generate_series(1, 700000) g;"
take_dump
# Leave about 60 MB free: less than the copy alone.
free_mb="$(dc exec -T db df -Pm /var/lib/postgresql | awk 'NR == 2 { print $4 }' | tr -d '\r')"
dc exec -T db dd if=/dev/zero of=/var/lib/postgresql/ballast bs=1M count="$((free_mb - 60))" 2>/dev/null
run_restore
if [ "$RC" != "0" ] && grep -q 'not enough free disk space' "$WORK/out.txt" \
    && ! grep -q 'Stopping API' "$WORK/out.txt"; then
    ok "a volume too small for the copy is refused before anything stops"
else
    bad "a volume too small for the copy was not refused (exit $RC)"; show_output
fi
RC=0
( cd "$WORK" && RESTORE_SKIP_DISK_CHECK=1 bash "$FAKE/scripts/restore.sh" "$DUMP" ) \
    </dev/null > "$WORK/out.txt" 2>&1 || RC=$?
if [ "$RC" != "0" ] && grep -q 'Going ahead because' "$WORK/out.txt" \
    && grep -q 'reported "No space left on device" during this run' "$WORK/out.txt"; then
    ok "a restore that fills the disk names the full disk"
else
    bad "a restore that filled the disk did not name it (exit $RC)"; show_output
fi

echo "# ${PASS} passed, ${FAIL} failed"
[ "$FAIL" -eq 0 ]
