#!/bin/sh
# Consistency test for UPGRADING.md: the documented commands/paths must
# match the actual tooling (scripts/upgrade.sh, scripts/restore.sh, the compose
# files), and the doc must never tell anyone to `psql < dump` a -Fc custom-format
# dump. Commands run in a temporary installation with a fake Docker CLI.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DOC="$ROOT/UPGRADING.md"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok %d - %s\n' "$((PASS + FAIL))" "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'not ok %d - %s\n' "$((PASS + FAIL))" "$1"; }

[ -f "$DOC" ] && ok "UPGRADING.md exists" || bad "UPGRADING.md missing"

# Referenced scripts must exist and be executable.
for s in scripts/upgrade.sh scripts/restore.sh scripts/backup-entrypoint.sh; do
  if grep -q "$s" "$DOC"; then
    if [ -x "$ROOT/$s" ]; then
      ok "doc references $s and it exists+executable"
    else
      bad "doc references $s but it is missing or not executable"
    fi
  fi
done

# Referenced compose files must exist.
for c in docker-compose.prod.yml docker-compose.yml; do
  if grep -q "$c" "$DOC"; then
    [ -f "$ROOT/$c" ] && ok "doc references $c and it exists" \
                      || bad "doc references $c but it is missing"
  fi
done

# upgrade.sh is the documented primary; the doc must call it out.
grep -q './scripts/upgrade.sh' "$DOC" \
  && ok "doc presents ./scripts/upgrade.sh as the primary path" \
  || bad "doc does not present ./scripts/upgrade.sh"

# The database and storage can refer to different recovery points.
grep -Fqx '"${helpers:?}/restore.sh" --keep-stopped "backups/pre-upgrade/${dump:?}"' "$DOC" \
  && ok "doc restores the recorded dump with writers stopped" \
  || bad "doc must pass --keep-stopped and the recorded dump to restore.sh"

# The next start must not reuse the upgraded containers or take an immediate
# backup of a database that no longer matches storage.
for d in "$DOC" "$ROOT/RUNBOOK.md"; do
  _rm="$(grep -n 'project-directory .* rm -sf migrate api worker backup' "$d" | head -n 1 | cut -d: -f1)"
  _restore="$(awk -v rm="${_rm:-0}" 'NR <= rm { next } /^##/ { exit } /restore\.sh.*--keep-stopped/ { print NR; exit }' "$d")"
  if [ -n "$_rm" ] && [ -n "$_restore" ]; then
    ok "$(basename "$d") removes migrate/api/worker/backup in the install's project before the rollback restore"
  else
    bad "$(basename "$d") does not remove migrate/api/worker/backup in the install's project before the rollback restore"
  fi
  if awk -v restore="${_restore:-0}" '
    NR <= restore { next }
    /^##/ { exit }
    /#reconcile-storage-after-restore-or-rollback/ { checked = NR }
    /docker compose --project-directory \. up -d/ {
      if (!start) start = NR
      if (/up -d --scale backup=0 --scale worker=0/) api = NR
      else if (/up -d --scale backup=0/) app = NR
      if (/up -d backup/) backup = NR
    }
    /#archive-the-rollback-record/ { archive = NR }
    /#start-the-old-worker-last/ { queue = NR }
    /#close-the-upgrade/ { if (!closed) closed = NR }
    END { exit !(checked && checked < archive && archive < start && start == api && api < queue &&
                 queue < app && app < closed && closed < backup) }
  ' "$d"; then
    ok "$(basename "$d") archives the rollback before any writer starts and resumes backup last"
  else
    bad "$(basename "$d") can start the worker or backup before the rollback checks"
  fi
  if grep -q 'unset COMPOSE_PROJECT_NAME' "$d"; then
    ok "$(basename "$d") clears a project name the upgrade ran without"
  else
    bad "$(basename "$d") leaves the shell's project name in force in the rollback"
  fi
  if grep -q 'unset GEOLENS_VERSION' "$d"; then
    ok "$(basename "$d") clears an exported GEOLENS_VERSION in the rollback"
  else
    bad "$(basename "$d") leaves an exported GEOLENS_VERSION in the rollback"
  fi
done

# After a rollback the record has to go before any writer starts. Verifying the
# rollback first means running the old release with the record still open.
for d in UPGRADING.md RUNBOOK.md CHANGELOG.md; do
  if tr -s ' \n' ' ' < "$ROOT/$d" | grep -Eiq \
      'verif[a-z]* the upgrade or rollback, \[?archive|archive the (rollback )?record\]\([^)]*\) (after|once)[^.]* the upgrade or (the )?rollback'; then
    bad "$d archives the record only after the rollback is running"
  else
    ok "$d never waits for a running rollback before archiving the record"
  fi
done

# Rollback must explicitly state alembic downgrade is NOT supported.
grep -qi 'alembic downgrade.*not' "$DOC" \
  && ok "doc states alembic downgrade is NOT a supported rollback" \
  || bad "doc does not warn against alembic downgrade as rollback"

# HARD: never psql < a -Fc dump. restore.sh uses pg_restore; -Fc dumps are not
# plain SQL. Fail if any 'psql ... < ...dump' pattern appears.
if grep -Eiq 'psql[^\n]*<[^\n]*\.dump' "$DOC"; then
  bad "doc tells the user to 'psql < <dump>' a -Fc dump (WRONG — use pg_restore)"
else
  ok "doc never pipes a -Fc dump into psql"
fi

# The dump format the doc produces must be -Fc (matches restore.sh's pg_restore).
grep -q 'pg_dump' "$DOC" && grep -q -- '-Fc' "$DOC" \
  && ok "doc's pg_dump uses -Fc (custom format restore.sh expects)" \
  || bad "doc's backup command is not the -Fc custom format"

# restore.sh really uses pg_restore (sanity-check the claim the doc makes).
grep -q 'pg_restore' "$ROOT/scripts/restore.sh" \
  && ok "restore.sh uses pg_restore (consistent with doc)" \
  || bad "restore.sh does not use pg_restore — doc claim is wrong"

# upgrade.sh really writes to backups/pre-upgrade (the path the doc cites).
grep -q 'backups/pre-upgrade' "$ROOT/scripts/upgrade.sh" \
  && ok "upgrade.sh writes to backups/pre-upgrade (matches doc)" \
  || bad "upgrade.sh backup dir does not match the doc"

# README points at UPGRADING.md.
grep -q 'UPGRADING.md' "$ROOT/README.md" \
  && ok "README links to UPGRADING.md" \
  || bad "README does not link to UPGRADING.md"

# The full procedure lives in the docs-site upgrade guide; the doc must link it.
grep -Fq 'docs.getgeolens.com/guides/quickstart/upgrade/' "$DOC" \
  && ok "doc links the docs-site upgrade guide" \
  || bad "doc does not link the docs-site upgrade guide"

# Exercise the two recovery snippets against a checkout whose installed
# scripts cannot be used. Neither the installer nor the sync may select them.
work="$(mktemp -d)" || exit 1
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/install/scripts" "$work/bin"
printf 'exit 91\n' > "$work/install/scripts/upgrade.sh"
printf 'GEOLENS_VERSION=latest\nCOMPOSE_FILE=docker-compose.prod.yml:override.yml\n' > "$work/install/.env"
sed -n '/^helpers="$(mktemp /,/^```/p' "$DOC" | sed '/^```/d' > "$work/stage"
if (
  cd "$work/install" || exit 1
  export release_dir="$ROOT"
  . "$work/stage" >/dev/null || exit 1
  [ -n "${helpers:-}" ] && [ "$(dirname "$helpers")" = "$PWD" ] &&
    cmp "$helpers/upgrade.sh" "$ROOT/scripts/upgrade.sh" &&
    cmp "$helpers/lib/common.sh" "$ROOT/scripts/lib/common.sh" &&
    cmp "$helpers/restore.sh" "$ROOT/scripts/restore.sh" &&
    [ -x "$helpers/restore.sh" ] && "$helpers/upgrade.sh" --help >/dev/null &&
    grep -qx 'exit 91' scripts/upgrade.sh && grep -qx 'GEOLENS_VERSION=latest' .env
); then
  ok "staging keeps the installed helper and pin intact and copies a matching set"
else
  bad "the documented helper staging procedure did not produce a usable set"
fi

# Closing the upgrade has to leave a set that accepts the documented restore
# command. An older installed script refuses --keep-stopped.
section() { awk -v head="$1" '$0 == head { on = 1; next } on && /^##/ { exit } on' "$ROOT/$2"; }
section '### Close the upgrade' RUNBOOK.md | sed -n '/^\[ "${helpers:?}" -ef scripts \]/,/^```/p' | sed '/^```/d' > "$work/close"
section '#### Archive the rollback record' RUNBOOK.md | sed -n '/^mv -i /,/^```/p' | sed '/^```/d' > "$work/archive"
if (
  cd "$work/install" || exit 1
  mkdir -p scripts/lib backups/pre-upgrade
  printf 'exit 92\n' > scripts/restore.sh
  printf 'exit 93\n' > scripts/lib/common.sh
  chmod 755 scripts/upgrade.sh
  chmod 644 scripts/restore.sh
  echo dump=first.dump > backups/pre-upgrade/rollback.txt
  helpers="$(echo "$PWD"/.upgrade.*)"
  [ -s "$work/close" ] && [ -s "$work/archive" ] || exit 1
  # An interrupted copy must leave the old upgrade helper, which the installer
  # refuses, and running the block again must finish the set.
  mv "$helpers/restore.sh" "$work/held"
  ! . "$work/close" && grep -qx 'exit 91' scripts/upgrade.sh || exit 1
  mv "$work/held" "$helpers/restore.sh"
  chmod 600 "$helpers/upgrade.sh" "$helpers/restore.sh"
  . "$work/close" || exit 1
  for f in upgrade.sh restore.sh lib/common.sh; do cmp "scripts/$f" "$ROOT/scripts/$f" || exit 1; done
  [ -x scripts/upgrade.sh ] && [ -x scripts/restore.sh ] && ./scripts/restore.sh 2>&1 | grep -q -- '--keep-stopped' || exit 1
  helpers="$PWD/scripts"
  . "$work/close" && cmp scripts/restore.sh "$ROOT/scripts/restore.sh" || exit 1
  . "$work/archive" && [ ! -e backups/pre-upgrade/rollback.txt ] &&
    grep -qx dump=first.dump backups/pre-upgrade/rollback_*.txt
) >/dev/null 2>&1; then
  ok "closing the upgrade installs the matching helpers and archives the record"
else
  bad "closing the upgrade leaves an old helper or an open record"
fi

sed -n '/^\[ ! -e "backups\/recovery-/,/^```/p' "$DOC" | sed '/^```/d' > "$work/save"
if (
  cd "$work/install" || exit 1
  stamp=20260728_000000
  mkdir restore && echo first > restore/globals && [ -s "$work/save" ] || exit 1
  . "$work/save" && grep -qx first "backups/recovery-$stamp/globals" && [ ! -e restore ] || exit 1
  mkdir restore && echo second > restore/globals
  ! . "$work/save" && grep -qx first "backups/recovery-$stamp/globals" && grep -qx second restore/globals
) >/dev/null 2>&1; then
  ok "saving a recovery set never replaces or nests into an earlier one"
else
  bad "saving a recovery set can disturb an earlier one"
fi

cat > "$work/bin/docker" <<'SH'
#!/bin/sh
printf '%s %s %s\n' "${GEOLENS_VERSION:-}" "${COMPOSE_FILE:-from-dotenv}" "$*" >> "$DOCKER_LOG"
SH
chmod +x "$work/bin/docker"
sed -n '/^unset GEOLENS_VERSION COMPOSE_FILE$/,/^```/p' "$ROOT/RUNBOOK.md" | sed '/^```/d' > "$work/restart"
if (
  cd "$work/install" || exit 1
  export PATH="$work/bin:$PATH" DOCKER_LOG="$work/commands" GEOLENS_VERSION=9.9.9 COMPOSE_FILE=wrong.yml
  for source_version in latest '' 1.35.0 1.36.0; do
    printf '%s\n' "$source_version" | bash "$work/restart" >/dev/null 2>&1 || true
  done
  [ "$(cat "$DOCKER_LOG" 2>/dev/null)" = "1.35.0 from-dotenv compose --project-directory . up -d --no-deps api worker
1.36.0 from-dotenv compose --project-directory . up -d --no-deps api worker" ]
); then
  ok "manual writer restart rejects missing and floating pins and ignores conflicting exports"
else
  bad "manual restart did not require the exact source and installed Compose files"
fi

section '#### Resume backups without upgrading' RUNBOOK.md | sed -n '/^GEOLENS_VERSION=/p' > "$work/backup"
if (
  cd "$work/install" || exit 1
  export PATH="$work/bin:$PATH" DOCKER_LOG="$work/backup-commands" GEOLENS_VERSION=9.9.9
  unset COMPOSE_FILE source_version
  bash "$work/backup" >/dev/null 2>&1 && exit 1
  source_version=1.37.0 bash "$work/backup"
  [ "$(cat "$DOCKER_LOG" 2>/dev/null)" = "1.37.0 from-dotenv compose --project-directory . up -d --no-deps backup" ]
); then
  ok "resuming backup needs the exact source version and never starts migrate"
else
  bad "resuming backup can start migrate or an unknown release"
fi

echo "1..$((PASS + FAIL))"
echo "# $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
