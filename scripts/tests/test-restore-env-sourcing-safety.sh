#!/bin/sh
# Regression test for scripts/restore.sh and scripts/check-env.sh reading
# `.env` with get_env_value (an awk parser) instead of shell-sourcing it.
#
# Docker Compose's own `.env` parser and `sh` disagree about the same file:
# install.sh writes values verbatim (an operator-typed admin password can
# legally contain a space, and compose accepts it), and `. .env` under
# `set -e` either dies on a 127 (a value containing a bare space becomes "set
# VAR=<first word>, then run <second word> as a command") or, worse,
# EXECUTES a value containing `$(...)` or backticks with the operator's
# privileges. Neither script should do either.
#
# Pure shell with a stubbed `docker` on PATH; no real stack, no DB, no
# network. Real restore.sh / check-env.sh / common.sh.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"       # scripts/

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok %d - %s\n' "$((PASS + FAIL))" "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'not ok %d - %s\n' "$((PASS + FAIL))" "$1"; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT INT TERM

FAKE="$WORK/repo"
mkdir -p "$FAKE/scripts/lib"
cp "$REPO_ROOT/restore.sh" "$FAKE/scripts/restore.sh"
cp "$REPO_ROOT/check-env.sh" "$FAKE/scripts/check-env.sh"
cp "$REPO_ROOT/lib/common.sh" "$FAKE/scripts/lib/common.sh"
chmod +x "$FAKE/scripts/restore.sh" "$FAKE/scripts/check-env.sh"
printf 'services: {}\n' > "$FAKE/docker-compose.yml"

BACKUP_FILE="$WORK/geolens_20260101_000000.dump"
printf 'PGDMP-fake-custom-format-dump-bytes\n' > "$BACKUP_FILE"

# A marker only real shell-sourcing of the poisoned .env line below would
# create. Its mere existence after a run is the injection succeeding.
PWNED_MARKER="$WORK/pwned"
rm -f "$PWNED_MARKER"

# .env carries three shapes real `.env` files can legally have and `sh`
# cannot safely `.` source:
#   - POSTGRES_USER: an operator-typed value containing a bare space
#     (install.sh's admin-password prompt accepts one; Compose does too).
#   - MINIO_ROOT_PASSWORD: a value containing a command substitution. This
#     key is NOT one restore.sh/check-env.sh ever reads — sourcing pulls it
#     in anyway as a side effect; get_env_value never touches a line it was
#     not asked to look up.
#   - GEOLENS_RUNTIME_DB_ROLE: backticks, the other command-substitution form.
# Ordered with the space-containing value LAST: shell-sourcing this file
# aborts on the first bad line, so this order proves the payload lines
# execute (or don't) independently of the space-value crash, not merely that
# neither was reached.
cat > "$FAKE/.env" <<EOF
COMPOSE_FILE=docker-compose.yml
MINIO_ROOT_PASSWORD=\$(touch $PWNED_MARKER)
GEOLENS_RUNTIME_DB_ROLE=\`touch $PWNED_MARKER\`
POSTGRES_PASSWORD=irrelevant
POSTGRES_DB=geolens
POSTGRES_USER=geolens admin
EOF

SHIM="$WORK/bin"
mkdir -p "$SHIM"
cat > "$SHIM/docker" <<'DOCKER'
#!/bin/sh
if [ "$1" = "inspect" ]; then
  echo 'db|running|False'
  exit 0
fi
if [ "$1" = "compose" ]; then
  shift
  # compose() now also emits `--project-directory VALUE` (see
  # scripts/lib/common.sh) -- skip any number of "-f VALUE" / "--project-directory VALUE" pairs, in
  # whichever order compose() sends them, before checking the subcommand.
  while [ "$1" = "-f" ] || [ "$1" = "--project-directory" ]; do shift 2; done
  case "$1" in
    ps) echo cid-db; exit 0 ;;
    stop|start) exit 0 ;;
    exec)
      # Test support: opt-in argv logging so
      # a test can prove which POSTGRES_USER/POSTGRES_DB restore.sh
      # actually invoked psql with, without restore.sh itself changing.
      [ -n "${DOCKER_EXEC_LOG:-}" ] && printf '%s\n' "$*" >> "${DOCKER_EXEC_LOG}"
      # A single query result column is enough to satisfy every -tAc caller
      # (has_schema_privilege, the missing-roles check, etc.); the database
      # OID lookups need a number.
      case "$(cat 2>/dev/null)" in
        *restore_oid*) echo 16384 ;;
        *) echo "t" ;;
      esac
      exit 0 ;;
    *) exit 0 ;;
  esac
fi
exit 0
DOCKER
chmod +x "$SHIM/docker"

# ============================================================================
# CASE 1 — restore.sh must not crash on a POSTGRES_USER value with a space,
# and must not execute the $(...) / backtick payloads elsewhere in .env.
# ============================================================================
( cd "$WORK" && env "PATH=$SHIM:$PATH" \
    bash "$FAKE/scripts/restore.sh" "$BACKUP_FILE" </dev/null > "$WORK/out.txt" 2>&1 )
RC=$?

if [ "$RC" != "127" ]; then
  ok "restore.sh does not die with 127 on a POSTGRES_USER value containing a space"
else
  bad "restore.sh hit a 127 (command not found) sourcing the space-containing value"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if ! grep -q 'admin: command not found' "$WORK/out.txt" \
   && ! grep -q ': admin: ' "$WORK/out.txt"; then
  ok "the space-containing value's second word was never run as a command"
else
  bad "the second word of the POSTGRES_USER value was executed"
  sed 's/^/    # /' "$WORK/out.txt"
fi
if [ ! -e "$PWNED_MARKER" ]; then
  ok "the \$(...) / backtick payloads elsewhere in .env were never executed"
else
  bad "restore.sh executed a command-substitution payload from an unrelated .env line"
  rm -f "$PWNED_MARKER"
fi

# ============================================================================
# CASE 2 — check-env.sh: the same three payload shapes, same non-execution
# contract. Its docker calls always report success/reachable, so a clean run
# is expected regardless of the .env parsing method — the only thing under
# test is whether sourcing ever ran.
# ============================================================================
rm -f "$PWNED_MARKER"
( cd "$WORK" && env "PATH=$SHIM:$PATH" \
    bash "$FAKE/scripts/check-env.sh" </dev/null > "$WORK/out-checkenv.txt" 2>&1 )
CE_RC=$?

if [ "$CE_RC" != "127" ]; then
  ok "check-env.sh does not die with 127 on a POSTGRES_USER value containing a space"
else
  bad "check-env.sh hit a 127 (command not found) sourcing the space-containing value"
  sed 's/^/    # /' "$WORK/out-checkenv.txt"
fi
if [ ! -e "$PWNED_MARKER" ]; then
  ok "check-env.sh never executed the \$(...) / backtick payloads in .env"
else
  bad "check-env.sh executed a command-substitution payload from .env"
fi

# ============================================================================
# CASE 3: get_env_value must not return a Compose-quoted value WITH its quote
# characters still attached — a legal, common .env line like
# COMPOSE_FILE="docker-compose.prod.yml" (or POSTGRES_USER="geolens") would come
# back as the 25-character string `"docker-compose.prod.yml"`, quotes and all,
# silently breaking any caller that put it in a path or SQL identifier.
# Compose itself strips exactly one
# matching pair of quotes and, inside double quotes, unescapes \" and \\.
# Drive get_env_value directly (not through restore.sh/check-env.sh, which
# only exercise a handful of keys) against every shape Compose's env-file
# reference documents, plus the $(...) payload again at the parser level —
# the value must round-trip as inert text, never be evaluated.
# ============================================================================
QUOTE_ENV="$WORK/.env.quoting"
cat > "$QUOTE_ENV" <<EOF
DOUBLE_QUOTED="docker-compose.prod.yml"
SINGLE_QUOTED='geolens'
UNQUOTED=geolens
DOUBLE_WITH_ESCAPES="a \"quoted\" value with \\\\backslash"
UNQUOTED_WITH_COMMENT=value # trailing comment
UNQUOTED_HASH_NO_SPACE=value#nothash
EMPTY_DOUBLE=""
EMPTY_SINGLE=''
DOLLAR_PAREN=\$(touch $PWNED_MARKER)
COMPOSE_FILE="docker-compose.prod.yml" # production
HASH_INSIDE_DOUBLE="value#withhash"
SINGLE_WITH_TRAILING_COMMENT='geolens' # trailing comment on a single quote
SINGLE_TRAILING_COMMENT_HAS_QUOTE='geolens' # use 'production'
DOUBLE_ESCAPED_WITH_COMMENT="a \"quoted\" value" # trailing comment too
SINGLE_HASH='value#hash'
UNQUOTED_HAS_EQUALS=a=b
SINGLE_HAS_EQUALS='a=b'
DOUBLE_UNKNOWN_ESCAPE="a\db"
PURE_BACKSLASH="a\\\\b"
EOF
rm -f "$PWNED_MARKER"

QUOTE_DRIVER="$WORK/quote_driver.sh"
cat > "$QUOTE_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
for key in DOUBLE_QUOTED SINGLE_QUOTED UNQUOTED DOUBLE_WITH_ESCAPES \\
           UNQUOTED_WITH_COMMENT UNQUOTED_HASH_NO_SPACE EMPTY_DOUBLE \\
           EMPTY_SINGLE DOLLAR_PAREN COMPOSE_FILE HASH_INSIDE_DOUBLE \\
           SINGLE_WITH_TRAILING_COMMENT SINGLE_TRAILING_COMMENT_HAS_QUOTE \\
           DOUBLE_ESCAPED_WITH_COMMENT SINGLE_HASH UNQUOTED_HAS_EQUALS \\
           SINGLE_HAS_EQUALS DOUBLE_UNKNOWN_ESCAPE PURE_BACKSLASH; do
  printf '%s=[%s]\n' "\$key" "\$(get_env_value "\$key" "$QUOTE_ENV")"
done
DRIVER
QUOTE_OUT="$(sh "$QUOTE_DRIVER" 2>&1)"

_assert_quote_line() {
  # $1 = expected "KEY=[value]" line, $2 = description
  if printf '%s\n' "$QUOTE_OUT" | grep -qxF "$1"; then
    ok "$2"
  else
    bad "$2 (got: $(printf '%s\n' "$QUOTE_OUT" | grep "^${1%%=*}=" || echo "<no line>"))"
  fi
}

_assert_quote_line 'DOUBLE_QUOTED=[docker-compose.prod.yml]' \
  "a double-quoted value round-trips without its quotes"
_assert_quote_line 'SINGLE_QUOTED=[geolens]' \
  "a single-quoted value round-trips without its quotes"
_assert_quote_line 'UNQUOTED=[geolens]' \
  "an unquoted value is unaffected"
_assert_quote_line 'DOUBLE_WITH_ESCAPES=[a "quoted" value with \backslash]' \
  'double-quote escapes (\" and \\) unescape correctly'
_assert_quote_line 'UNQUOTED_WITH_COMMENT=[value]' \
  "an unquoted value's inline ' #comment' is stripped, matching Compose"
_assert_quote_line 'UNQUOTED_HASH_NO_SPACE=[value#nothash]' \
  "a '#' with no preceding space is literal, matching Compose"
_assert_quote_line 'EMPTY_DOUBLE=[]' "an empty double-quoted value is empty, not two quote chars"
_assert_quote_line 'EMPTY_SINGLE=[]' "an empty single-quoted value is empty, not two quote chars"

# A comment MAY follow the closing quote —
# `COMPOSE_FILE="docker-compose.prod.yml" # production` is valid Compose
# syntax. The raw text does not end in a quote (it ends in the comment), so
# the "starts and ends with a quote" dispatch used to take the unquoted
# branch, strip the comment, and return the value WITH its quotes attached.
_assert_quote_line 'COMPOSE_FILE=[docker-compose.prod.yml]' \
  "a double-quoted value followed by a comment strips the comment, not just the trailing quote check"
_assert_quote_line 'HASH_INSIDE_DOUBLE=[value#withhash]' \
  "a '#' inside double quotes is preserved even with no trailing comment"
_assert_quote_line 'SINGLE_WITH_TRAILING_COMMENT=[geolens]' \
  "a single-quoted value followed by a comment strips the comment and the quotes"

# The greedy `(.*)` in get_env_value's own
# single-quote branch backtracked to the LAST `'` on the line — a trailing
# comment containing its own apostrophe (a real-world "prefer this instead"
# comment style) matched all the way to THAT quote, returning
# "geolens' # use 'production" instead of stopping at the value's own
# closing quote right after "geolens".
_assert_quote_line "SINGLE_TRAILING_COMMENT_HAS_QUOTE=[geolens]" \
  "a single-quoted value's trailing comment may contain its own apostrophe without corrupting the parse"
_assert_quote_line 'DOUBLE_ESCAPED_WITH_COMMENT=[a "quoted" value]' \
  "a double-quoted value with an escaped quote AND a trailing comment resolves correctly"
_assert_quote_line 'SINGLE_HASH=[value#hash]' \
  "a '#' inside single quotes is preserved, matching the double-quoted case"
_assert_quote_line 'UNQUOTED_HAS_EQUALS=[a=b]' \
  "an unquoted value containing '=' is not truncated at it"
_assert_quote_line 'SINGLE_HAS_EQUALS=[a=b]' \
  "a single-quoted value containing '=' is not truncated at it"

# Compose's env-file syntax
# (https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/#env-file-syntax)
# documents \\, \", \n, \r, \t as the escape sequences a double-quoted
# value decodes. Everything else (\d here) is left completely unchanged —
# the prior blanket `\X -> X` unescape did not distinguish the two, so an
# undocumented escape silently lost its backslash too.
_assert_quote_line 'DOUBLE_UNKNOWN_ESCAPE=[a\db]' \
  "an undocumented double-quoted escape (not \\\\, \\\", \\n, \\r, \\t) is left completely unchanged"
_assert_quote_line 'PURE_BACKSLASH=[a\b]' \
  "a double-quoted \\\\ decodes to a single literal backslash"

if printf '%s\n' "$QUOTE_OUT" | grep -qxF 'DOLLAR_PAREN=[$(touch '"$PWNED_MARKER"')]'; then
  ok "a \$(...) value is returned as literal text by get_env_value"
else
  bad "get_env_value did not return the \$(...) value as literal text: $(printf '%s\n' "$QUOTE_OUT" | grep '^DOLLAR_PAREN=')"
fi
if [ ! -e "$PWNED_MARKER" ]; then
  ok "get_env_value never executes a \$(...) value while parsing quotes/escapes"
else
  bad "get_env_value executed a \$(...) payload while parsing"
  rm -f "$PWNED_MARKER"
fi

# ============================================================================
# CASE 3b — Compose's env-file syntax
# (https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/#env-file-syntax)
# documents \n, \r, \t (and \\, \") as the escape sequences a
# double-quoted value decodes — POSTGRES_DB="geo\tlens" is a literal tab
# between "geo" and "lens", per Compose. The prior blanket `\X -> X`
# unescape ignored that distinction and returned "geotlens", a different
# database than the one the app containers actually connect to. Verified
# via hex digests, not _assert_quote_line's exact-line text match — a
# decoded \n embeds a real newline byte into the captured value, which
# would otherwise split it across two lines and break that comparison.
# ============================================================================
TABNL_ENV="$WORK/.env.tabnl"
cat > "$TABNL_ENV" <<EOF
TAB_ESCAPE="geo\tlens"
NEWLINE_ESCAPE="line1\nline2"
EOF

TABNL_DRIVER="$WORK/tabnl_driver.sh"
cat > "$TABNL_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
get_env_value TAB_ESCAPE "$TABNL_ENV" | od -An -tx1 | tr -d ' \\n'
echo
get_env_value NEWLINE_ESCAPE "$TABNL_ENV" | od -An -tx1 | tr -d ' \\n'
echo
DRIVER
TABNL_OUT="$(sh "$TABNL_DRIVER" 2>&1)"
TAB_ACTUAL="$(printf '%s\n' "$TABNL_OUT" | sed -n '1p')"
NL_ACTUAL="$(printf '%s\n' "$TABNL_OUT" | sed -n '2p')"
TAB_EXPECTED="$(printf 'geo\tlens' | od -An -tx1 | tr -d ' \n')"
NL_EXPECTED="$(printf 'line1\nline2' | od -An -tx1 | tr -d ' \n')"

if [ "$TAB_ACTUAL" = "$TAB_EXPECTED" ]; then
  ok "a double-quoted value's documented \\t escape decodes to an actual tab byte, not the literal letter t"
else
  bad "\\t decode mismatch: got $TAB_ACTUAL want $TAB_EXPECTED"
fi
if [ "$NL_ACTUAL" = "$NL_EXPECTED" ]; then
  ok "a double-quoted value's documented \\n escape decodes to an actual newline byte, not the literal letter n"
else
  bad "\\n decode mismatch: got $NL_ACTUAL want $NL_EXPECTED"
fi

# ============================================================================
# CASE 4 — Compose-compatible ${VAR}
# interpolation. A valid Compose .env may write
# COMPOSE_FILE="${DEPLOY_FILE}"; the plain quote/comment parsing above
# returns that literally, `${DEPLOY_FILE}` and all, instead of the value
# real Compose resolves there. get_env_value now interpolates
# ${VAR}/$VAR/${VAR:-d}/${VAR-d}/${VAR:?m} against an earlier line in the
# SAME file, then the process environment, leaving an unresolved reference
# completely unchanged (Compose's own choice — expand to empty with a
# warning — has no channel to reach an operator here; see the doc comment
# on _env_interpolate in scripts/lib/common.sh for the full reasoning).
# ============================================================================
INTERP_ENV="$WORK/.env.interp"
cat > "$INTERP_ENV" <<EOF
DEPLOY_FILE=docker-compose.prod.yml
COMPOSE_FILE="\${DEPLOY_FILE}"
UNKNOWN_REF="prefix-\${TOTALLY_UNKNOWN_XYZ}-suffix"
CHAINED_A=alpha
CHAINED_B="\${CHAINED_A}-beta"
FROM_ENV="\${GEOLENS_TEST_INTERP_VAR}"
DOLLAR_PAREN_AGAIN=\$(touch $PWNED_MARKER)
EOF
rm -f "$PWNED_MARKER"

INTERP_DRIVER="$WORK/interp_driver.sh"
cat > "$INTERP_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
for key in DEPLOY_FILE COMPOSE_FILE UNKNOWN_REF CHAINED_B FROM_ENV \\
           DOLLAR_PAREN_AGAIN; do
  printf '%s=[%s]\n' "\$key" "\$(get_env_value "\$key" "$INTERP_ENV")"
done
DRIVER
INTERP_OUT="$(GEOLENS_TEST_INTERP_VAR=from-process-env sh "$INTERP_DRIVER" 2>&1)"

_assert_interp_line() {
  # $1 = expected "KEY=[value]" line, $2 = description
  if printf '%s\n' "$INTERP_OUT" | grep -qxF "$1"; then
    ok "$2"
  else
    bad "$2 (got: $(printf '%s\n' "$INTERP_OUT" | grep "^${1%%=*}=" || echo "<no line>"))"
  fi
}

_assert_interp_line 'COMPOSE_FILE=[docker-compose.prod.yml]' \
  "COMPOSE_FILE=\"\${DEPLOY_FILE}\" resolves against the earlier DEPLOY_FILE= line"
_assert_interp_line 'UNKNOWN_REF=[prefix-${TOTALLY_UNKNOWN_XYZ}-suffix]' \
  "an unresolved \${UNKNOWN} reference is left completely unchanged, not blanked"
_assert_interp_line 'CHAINED_B=[alpha-beta]' \
  "a chained reference (B references A) resolves within the bounded-pass loop"
_assert_interp_line 'FROM_ENV=[from-process-env]' \
  "a reference with no earlier-file definition falls back to the process environment"

if printf '%s\n' "$INTERP_OUT" | grep -qxF 'DOLLAR_PAREN_AGAIN=[$(touch '"$PWNED_MARKER"')]'; then
  ok "a \$(...) value survives interpolation as literal text too"
else
  bad "interpolation altered a \$(...) payload: $(printf '%s\n' "$INTERP_OUT" | grep '^DOLLAR_PAREN_AGAIN=')"
fi
if [ ! -e "$PWNED_MARKER" ]; then
  ok "interpolation never executes a \$(...) payload"
else
  bad "interpolation executed a \$(...) payload"
  rm -f "$PWNED_MARKER"
fi

# ============================================================================
# CASE 5 — get_env_value distinguishes "key
# absent from the file" (returns 1, prints nothing) from "key present with
# an empty value" (returns 0, prints ""), and resolves a duplicate key to
# its LAST definition (Compose's own rule) instead of its first.
# ============================================================================
GETENV_ENV="$WORK/.env.getenv"
cat > "$GETENV_ENV" <<'EOF'
PRESENT_EMPTY=
DUPLICATE_KEY=first
DUPLICATE_KEY=second
EOF

GETENV_DRIVER="$WORK/getenv_driver.sh"
cat > "$GETENV_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"

if val="\$(get_env_value MISSING_KEY "$GETENV_ENV")"; then
  echo "MISSING_KEY=FOUND:[\$val]"
else
  echo "MISSING_KEY=NOTFOUND:[\$val]"
fi

if val="\$(get_env_value PRESENT_EMPTY "$GETENV_ENV")"; then
  echo "PRESENT_EMPTY=FOUND:[\$val]"
else
  echo "PRESENT_EMPTY=NOTFOUND:[\$val]"
fi

if val="\$(get_env_value DUPLICATE_KEY "$GETENV_ENV")"; then
  echo "DUPLICATE_KEY=FOUND:[\$val]"
else
  echo "DUPLICATE_KEY=NOTFOUND:[\$val]"
fi

if val="\$(get_env_value NO_SUCH_KEY "$WORK/does-not-exist.env")"; then
  echo "NO_SUCH_FILE=FOUND:[\$val]"
else
  echo "NO_SUCH_FILE=NOTFOUND:[\$val]"
fi
DRIVER
GETENV_OUT="$(sh "$GETENV_DRIVER" 2>&1)"

if printf '%s\n' "$GETENV_OUT" | grep -qxF 'MISSING_KEY=NOTFOUND:[]'; then
  ok "get_env_value reports NOT FOUND (nonzero exit) for a key with no line in the file"
else
  bad "get_env_value did not report NOT FOUND for a missing key (got: $(printf '%s\n' "$GETENV_OUT" | grep '^MISSING_KEY=' || echo '<none>'))"
fi

if printf '%s\n' "$GETENV_OUT" | grep -qxF 'PRESENT_EMPTY=FOUND:[]'; then
  ok "get_env_value reports FOUND (exit 0) for a key present with an empty value"
else
  bad "get_env_value did not report FOUND for a present-but-empty key (got: $(printf '%s\n' "$GETENV_OUT" | grep '^PRESENT_EMPTY=' || echo '<none>'))"
fi

if printf '%s\n' "$GETENV_OUT" | grep -qxF 'DUPLICATE_KEY=FOUND:[second]'; then
  ok "get_env_value resolves a duplicate key to its LAST definition, matching Compose"
else
  bad "get_env_value did not return the last duplicate-key definition (got: $(printf '%s\n' "$GETENV_OUT" | grep '^DUPLICATE_KEY=' || echo '<none>'))"
fi

if printf '%s\n' "$GETENV_OUT" | grep -qxF 'NO_SUCH_FILE=NOTFOUND:[]'; then
  ok "get_env_value reports NOT FOUND when the .env file itself does not exist"
else
  bad "get_env_value did not report NOT FOUND for a missing file (got: $(printf '%s\n' "$GETENV_OUT" | grep '^NO_SUCH_FILE=' || echo '<none>'))"
fi

# ============================================================================
# CASE 6 — a setting Compose supports
# supplying purely through the process environment (`POSTGRES_DB=prod
# scripts/restore.sh ...`), deliberately OMITTED from .env, must survive —
# not be overwritten with "" and then masked by restore.sh's own
# `${POSTGRES_DB:-geolens}` default. Runs the REAL restore.sh end to end
# (same stubbed docker as CASE 1-4) and reads back which -d value the
# stubbed docker actually received.
# ============================================================================
OVERRIDE_ENV="$FAKE/.env"
cat > "$OVERRIDE_ENV" <<'EOF'
COMPOSE_FILE=docker-compose.yml
POSTGRES_USER=geolens
EOF
# POSTGRES_DB is deliberately NOT in this .env at all.

DOCKER_EXEC_LOG="$WORK/docker-exec.log"
rm -f "$DOCKER_EXEC_LOG"
( cd "$WORK" && env "PATH=$SHIM:$PATH" DOCKER_EXEC_LOG="$DOCKER_EXEC_LOG" \
    POSTGRES_DB=customdb \
    bash "$FAKE/scripts/restore.sh" "$BACKUP_FILE" </dev/null > "$WORK/case6-out.txt" 2>&1 )

if grep -qF -- '-d customdb' "$DOCKER_EXEC_LOG" 2>/dev/null; then
  ok "restore.sh preserves a POSTGRES_DB supplied only via the process environment"
else
  bad "restore.sh did not use the process-environment POSTGRES_DB (exec log: $(cat "$DOCKER_EXEC_LOG" 2>/dev/null | head -3 || echo '<empty>'))"
fi
if ! grep -qF -- '-d geolens' "$DOCKER_EXEC_LOG" 2>/dev/null; then
  ok "restore.sh did not fall back to the hardcoded 'geolens' default, masking the override"
else
  bad "restore.sh fell back to the 'geolens' default instead of the process-environment override"
fi


# ============================================================================
# CASE 7 — a leading UTF-8 BOM (bytes
# EF BB BF, common from PowerShell's default UTF-8 output or some Windows
# editors saving .env) sits BEFORE the first line's own text, so `^KEY=`
# never matched a key on line 1 at all — get_env_value returned "not
# found" (rc=1) for a key that genuinely IS on line 1, and every guarded
# caller's fallback then silently kept the inherited/unset value instead
# of the operator's actual setting.
# ============================================================================
BOM_ENV="$WORK/.env.bom"
printf '\357\273\277POSTGRES_DB=geolens\n' > "$BOM_ENV"

BOM_DRIVER="$WORK/bom_driver.sh"
cat > "$BOM_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
if val="\$(get_env_value POSTGRES_DB "$BOM_ENV")"; then
  echo "FOUND:[\$val]"
else
  echo "NOTFOUND:[]"
fi
DRIVER
BOM_OUT="$(sh "$BOM_DRIVER" 2>&1)"

if [ "$BOM_OUT" = "FOUND:[geolens]" ]; then
  ok "a BOM-prefixed single-line .env still returns its key's value"
else
  bad "a BOM-prefixed single-line .env did not return the value (got: $BOM_OUT)"
fi

# Building the BOM inside awk via `sprintf("%c%c%c", 239, 187, 191)` is
# correct under BWK awk on macOS and mawk in the postgres:18 image, but wrong
# on gawk under a UTF-8 locale: gawk's `%c` there encodes each numeric
# argument as the UTF-8 bytes for that CODE POINT, not the raw byte, so the
# 3-`%c` BOM never equals the file's real 3-byte BOM (gawk, LANG=...UTF-8).
# C.UTF-8 is used rather than en_US.UTF-8 because it needs no locale
# generation and is present by default on this repo's CI runner and on
# every awk (gawk, mawk, BWK) tested by hand, and the sprintf-based approach
# fails under it on gawk the same as under en_US.UTF-8.
# Re-runs the same case under it so a regression to a locale-dependent
# construct fails here, on whatever awk this runner actually has, instead of
# only surfacing on CI.
BOM_UTF8_OUT="$(LANG=C.UTF-8 LC_ALL=C.UTF-8 sh "$BOM_DRIVER" 2>&1)"

if [ "$BOM_UTF8_OUT" = "FOUND:[geolens]" ]; then
  ok "a BOM-prefixed single-line .env still returns its key's value under a UTF-8 locale"
else
  bad "a BOM-prefixed single-line .env did not return the value under a UTF-8 locale (got: $BOM_UTF8_OUT)"
fi

# ============================================================================
# CASE 8 — _env_interpolate's
# multi-pass loop resolves a chained ${VAR} reference by looking up the
# REFERENCED key's raw value and re-scanning IT for further ${VAR} tokens —
# but it reused the OUTER key's own `before_line` bound for every
# subsequent pass, instead of re-deriving the bound for each newly
# substituted value's OWN defining line. With C=orig / B=${C} / C=updated
# (C redefined AFTER B) / A=${B}: resolving B directly correctly bounds the
# ${C} lookup to "before B's own line" and gets "orig" — but resolving A
# (a DIFFERENT key, defined after both C definitions) reused A's own
# before_line for the ${C} token that came from substituting B's value,
# so that lookup saw the LATER "C=updated" line too and returned
# "updated" instead of "orig". A and B must agree on what ${C} means.
# ============================================================================
CHAIN_ENV="$WORK/.env.chain"
cat > "$CHAIN_ENV" <<'EOF'
C=orig
B="${C}"
C=updated
A="${B}"
EOF

CHAIN_DRIVER="$WORK/chain_driver.sh"
cat > "$CHAIN_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
echo "A:[\$(get_env_value A "$CHAIN_ENV")]"
echo "B:[\$(get_env_value B "$CHAIN_ENV")]"
DRIVER
CHAIN_OUT="$(sh "$CHAIN_DRIVER" 2>&1)"
A_VAL="$(printf '%s\n' "$CHAIN_OUT" | sed -n 's/^A:\[\(.*\)\]$/\1/p')"
B_VAL="$(printf '%s\n' "$CHAIN_OUT" | sed -n 's/^B:\[\(.*\)\]$/\1/p')"

if [ "$A_VAL" = "$B_VAL" ]; then
  ok "a chained \${VAR} reference resolves consistently regardless of which key asks for it (A=[$A_VAL] B=[$B_VAL])"
else
  bad "a chained \${VAR} reference resolved inconsistently: A=[$A_VAL] B=[$B_VAL] (expected both to equal B's own resolution)"
fi

# ============================================================================
# CASE 9 — three bugs
# in the SAME interpolation/decoding core CASE 8 already covers, all fixed
# by replacing the old flat multi-pass loop + sed-built substitution with a
# recursive, newline-safe resolver (see scripts/lib/common.sh,
# _env_interp_resolve):
#
#   1. SIBLING scoping — resolving one ${VAR} token used to narrow the
#      bound seen by every OTHER token in the same value, not just the ones
#      it introduced.
#   2. A substitution's REPLACEMENT text containing a literal newline (from
#      an already-decoded \n escape) used to be built into a sed program —
#      sed cannot parse an embedded raw newline mid-expression, so it
#      errored, and because callers read this through `if _v="$(...)"`, the
#      failure surfaced as SUCCESS with an EMPTY value.
#   3. `$(...)` unconditionally strips a trailing newline — decoding a
#      value that legitimately ENDS in one (`"geo\n"`) used to lose that
#      byte inside common.sh's own internal capture, before it ever reached
#      the caller.
# ============================================================================
SIBLING_ENV="$WORK/.env.sibling"
cat > "$SIBLING_ENV" <<'EOF'
A=alpha
B=beta
POSTGRES_DB="${A}_${B}"
EOF

SIBLING_DRIVER="$WORK/sibling_driver.sh"
cat > "$SIBLING_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
get_env_value POSTGRES_DB "$SIBLING_ENV"
DRIVER
SIBLING_OUT="$(sh "$SIBLING_DRIVER" 2>&1)"

if [ "$SIBLING_OUT" = "alpha_beta" ]; then
  ok "sibling \${A} and \${B} tokens in the same value both resolve against the value's own outer bound"
else
  bad "sibling token resolution regressed: got [$SIBLING_OUT], want [alpha_beta] (a prior fix narrowed \${B}'s bound to \${A}'s own line)"
fi

# A double-quoted value's \n decodes to a real newline BEFORE this key is
# referenced elsewhere as ${DB_NAME} — the referencing value's substitution
# must carry that literal newline through without building a sed program
# out of it, and get_env_value must not report success with an empty value
# if it ever fails to.
NLREF_ENV="$WORK/.env.nlref"
printf 'DB_NAME="prod\\narchive"\nPOSTGRES_DB="${DB_NAME}_suffix"\n' > "$NLREF_ENV"

NLREF_DRIVER="$WORK/nlref_driver.sh"
cat > "$NLREF_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
if val="\$(get_env_value POSTGRES_DB "$NLREF_ENV" && printf x)"; then
  val="\${val%x}"
  printf 'FOUND:[%s]' "\$val"
else
  printf 'NOTFOUND'
fi
DRIVER
NLREF_OUT="$(sh "$NLREF_DRIVER" 2>&1)"
NLREF_EXPECTED="$(printf 'FOUND:[prod\narchive_suffix]')"

if [ "$NLREF_OUT" = "$NLREF_EXPECTED" ]; then
  ok "a referenced value containing a decoded literal newline substitutes correctly instead of breaking a sed-built program"
else
  bad "newline-in-replacement handling regressed (got: $(printf '%s' "$NLREF_OUT" | od -An -c | tr -s ' ' | tr '\n' ' '))"
fi

# A value that decodes to end in a real trailing newline must not lose that
# byte inside get_env_value's own internal capture (independent of whatever
# the caller's own $(...) does afterward, which is a separate, unavoidable
# shell characteristic outside this parser's control).
TRAILING_ENV="$WORK/.env.trailing"
printf 'TRAILING_NL="geo\\n"\n' > "$TRAILING_ENV"

TRAILING_DRIVER="$WORK/trailing_driver.sh"
cat > "$TRAILING_DRIVER" <<DRIVER
#!/bin/sh
set -eu
. "$FAKE/scripts/lib/common.sh"
val="\$(get_env_value TRAILING_NL "$TRAILING_ENV" && printf x)"
val="\${val%x}"
printf '%s' "\$val"
# Sentinel-terminate
# the DRIVER's own stdout too — the driver correctly reconstructs "geo\n"
# above via its own sentinel-protected capture, but that trailing newline
# would be stripped ALL OVER AGAIN by the plain \$(sh "\$TRAILING_DRIVER")
# capture below if this script's output ended in it undecorated.
printf x
DRIVER
TRAILING_OUT="$(sh "$TRAILING_DRIVER" 2>&1)"
TRAILING_OUT="${TRAILING_OUT%x}"
TRAILING_EXPECTED="$(printf 'geo\n' && printf x)"
TRAILING_EXPECTED="${TRAILING_EXPECTED%x}"

if [ "$TRAILING_OUT" = "$TRAILING_EXPECTED" ]; then
  ok "a decoded value ending in a real trailing newline is not truncated inside get_env_value's own capture"
else
  bad "trailing-newline preservation regressed (got: $(printf '%s' "$TRAILING_OUT" | od -An -c | tr -s ' ' | tr '\n' ' '))"
fi

# ============================================================================
# CASE 10 — restore.sh's real call sequence:
# _env_resolve_name's "process environment wins" check consults an
# immutable snapshot taken the moment common.sh is sourced, not the live
# shell variable table. Without this, a SECOND env_value_into call (for a
# DIFFERENT key) that happens to assign a value into the SAME name a
# LATER key's forward reference asks about is misread as an inherited
# override — restore.sh's own real sequence (COMPOSE_FILE, POSTGRES_USER,
# POSTGRES_DB, GEOLENS_RUNTIME_DB_ROLE) is exactly that shape.
#
# A small harness sources the REAL common.sh (copied into $FAKE above)
# directly, since proving order-independence and the "bare assignment
# does not count as inherited" case need FULL CONTROL over the call
# order and pre-state that restore.sh's own fixed call sequence does not
# exercise on its own.
# ============================================================================
ORDER_ENV="$WORK/.env.order"
cat > "$ORDER_ENV" <<'EOF'
POSTGRES_DB=${POSTGRES_USER:-dbfallback}
POSTGRES_USER=admin
EOF

ORDER_HARNESS="$WORK/order_harness.sh"
cat > "$ORDER_HARNESS" <<HARNESSEOF
#!/usr/bin/env bash
set -euo pipefail
. "$FAKE/scripts/lib/common.sh"
ENV_FILE="\$1"
ORDER="\$2"
BARE_ASSIGN="\${3:-no}"

if [ "\$BARE_ASSIGN" = "yes" ]; then
  POSTGRES_USER="notinherited"
fi

if [ "\$ORDER" = "user-first" ]; then
  env_value_into POSTGRES_USER POSTGRES_USER "\$ENV_FILE" || true
  env_value_into POSTGRES_DB POSTGRES_DB "\$ENV_FILE" || true
else
  env_value_into POSTGRES_DB POSTGRES_DB "\$ENV_FILE" || true
  env_value_into POSTGRES_USER POSTGRES_USER "\$ENV_FILE" || true
fi

printf 'POSTGRES_DB=%s\n' "\${POSTGRES_DB:-<unset>}"
HARNESSEOF
chmod +x "$ORDER_HARNESS"

# 10a — no real inherited value, user-first order (restore.sh's own order,
# and the exact order the reported bug needs): the forward reference must
# fall through to the file's default, since POSTGRES_USER was never
# actually inherited and is defined AFTER POSTGRES_DB in the file.
OUT_10A="$(env -u POSTGRES_USER -u POSTGRES_DB bash "$ORDER_HARNESS" "$ORDER_ENV" user-first 2>&1)"
if printf '%s\n' "$OUT_10A" | grep -qF 'POSTGRES_DB=dbfallback'; then
  ok "user-first order, no inherited value: POSTGRES_DB falls through to the default (dbfallback), not the file's later POSTGRES_USER=admin"
else
  bad "user-first order, no inherited value: expected POSTGRES_DB=dbfallback, got: $OUT_10A"
fi

# 10b — same file, db-first order (the "control": the shell variable
# POSTGRES_USER is untouched by this script at resolution time either
# way): must resolve to the SAME value as 10a, proving order-independence.
OUT_10B="$(env -u POSTGRES_USER -u POSTGRES_DB bash "$ORDER_HARNESS" "$ORDER_ENV" db-first 2>&1)"
if printf '%s\n' "$OUT_10B" | grep -qF 'POSTGRES_DB=dbfallback'; then
  ok "db-first order, no inherited value: same result as user-first (order-independent)"
else
  bad "db-first order, no inherited value: expected POSTGRES_DB=dbfallback, got: $OUT_10B"
fi

# 10c — a REAL inherited POSTGRES_USER, user-first order: the forward
# reference must resolve via the environment (realuser), even though the
# EARLIER env_value_into call for POSTGRES_USER has ALREADY overwritten
# this shell's own POSTGRES_USER variable with the file's "admin" by the
# time POSTGRES_DB is resolved — the snapshot, not the live variable, is
# what the interpolation check consults.
OUT_10C="$(env POSTGRES_USER=realuser bash "$ORDER_HARNESS" "$ORDER_ENV" user-first 2>&1)"
if printf '%s\n' "$OUT_10C" | grep -qF 'POSTGRES_DB=realuser'; then
  ok "user-first order, WITH a real inherited POSTGRES_USER: POSTGRES_DB resolves via the environment (realuser), immune to the prior env_value_into's own overwrite"
else
  bad "user-first order, WITH a real inherited POSTGRES_USER: expected POSTGRES_DB=realuser, got: $OUT_10C"
fi

# 10d — same real inherited value, db-first order: must match 10c.
OUT_10D="$(env POSTGRES_USER=realuser bash "$ORDER_HARNESS" "$ORDER_ENV" db-first 2>&1)"
if printf '%s\n' "$OUT_10D" | grep -qF 'POSTGRES_DB=realuser'; then
  ok "db-first order, WITH a real inherited POSTGRES_USER: same result as user-first (order-independent)"
else
  bad "db-first order, WITH a real inherited POSTGRES_USER: expected POSTGRES_DB=realuser, got: $OUT_10D"
fi

# 10e — the SCRIPT ITSELF (not env_value_into, not a real export) sets a
# bare POSTGRES_USER shell variable BEFORE resolution — must NOT count as
# inherited, since it happened after common.sh's own snapshot was already
# taken. Still resolves to the file's default.
OUT_10E="$(env -u POSTGRES_USER -u POSTGRES_DB bash "$ORDER_HARNESS" "$ORDER_ENV" user-first yes 2>&1)"
if printf '%s\n' "$OUT_10E" | grep -qF 'POSTGRES_DB=dbfallback'; then
  ok "a bare shell assignment made after common.sh is sourced does not count as an inherited environment value"
else
  bad "a bare shell assignment was wrongly treated as inherited: expected POSTGRES_DB=dbfallback, got: $OUT_10E"
fi

# ============================================================================
# CASE 11 — the dash branch of the environment snapshot in
# scripts/lib/common.sh: a NAME is identified per PHYSICAL line of `export -p`'s
# output. An inherited value containing a real embedded newline
# immediately followed by text that itself looks like "export X=" gets
# misread as a second, phantom declaration of X. Two distinct failures
# followed from that:
#   (a) under `set -u`, blindly `eval`-reading a phantom that is not
#       really set anywhere aborts the WHOLE capture with a misleading
#       "could not enumerate the process environment (export -p failed)"
#       — the real cause (an unset phantom name) never surfaces.
#   (b) if the phantom name happens to be COMPOSE_FILE — which this file
#       itself gave a local default via `: "${COMPOSE_FILE:=...}"` BEFORE
#       the snapshot was taken — the phantom write
#       succeeds (COMPOSE_FILE genuinely was "set", just never actually
#       exported/inherited) and contaminates the snapshot with
#       "docker-compose.yml" as if an operator had exported it. Anything
#       that later references ${COMPOSE_FILE} through interpolation then
#       prefers that phantom value over .env's own COMPOSE_FILE=... line.
#
# Fixed two ways: the dash branch now confirms a candidate name is
# REALLY set (`${name+set}`, the nounset-safe existence test) before
# `eval`-reading it, so a phantom that is not a real name anywhere is
# silently skipped instead of crashing; and COMPOSE_FILE's own default
# assignment moved to AFTER the snapshot block, so it is never a
# pre-existing local value the phantom mechanism could read back as
# "inherited" in the first place.
#
# Both scenarios below are run under REAL dash (not just "sh", which on
# macOS happens to be bash) AND bash, each with PATH restricted to
# /usr/bin:/bin so no Homebrew coreutils tool can mask anything.
# ============================================================================

PHANTOM_HARNESS="$WORK/phantom_harness.sh"
cat > "$PHANTOM_HARNESS" <<HARNESSEOF
#!/bin/sh
set -eu
export NL="\$(printf 'a\nexport PHANTOM=1')"
. "$FAKE/scripts/lib/common.sh"
echo "SNAPSHOT_BUILT_OK"
if [ -f "\${_ENV_SNAPSHOT_DIR}/PHANTOM" ]; then
  echo "PHANTOM_LEAKED"
else
  echo "PHANTOM_ABSENT"
fi
HARNESSEOF
chmod +x "$PHANTOM_HARNESS"

for _shell in dash bash; do
  PHANTOM_OUT="$(env -i PATH=/usr/bin:/bin "$_shell" "$PHANTOM_HARNESS" 2>&1)"
  PHANTOM_RC=$?
  if [ "$PHANTOM_RC" -eq 0 ] && printf '%s\n' "$PHANTOM_OUT" | grep -qF 'SNAPSHOT_BUILT_OK' \
      && printf '%s\n' "$PHANTOM_OUT" | grep -qF 'PHANTOM_ABSENT'; then
    ok "[$_shell, PATH=/usr/bin:/bin] a newline-plus-export-lookalike value does not crash the snapshot, and the phantom name is not written"
  else
    bad "[$_shell, PATH=/usr/bin:/bin] phantom-name handling regressed (rc=$PHANTOM_RC): $PHANTOM_OUT"
  fi
done

CONTAM_ENV="$WORK/.env.compose_file_contam"
cat > "$CONTAM_ENV" <<'EOF'
COMPOSE_FILE=docker-compose.prod.yml
DERIVED=${COMPOSE_FILE}-suffix
EOF

CONTAM_HARNESS="$WORK/contam_harness.sh"
cat > "$CONTAM_HARNESS" <<HARNESSEOF
#!/bin/sh
set -eu
export NL="\$(printf 'a\nexport COMPOSE_FILE=docker-compose.yml')"
. "$FAKE/scripts/lib/common.sh"
env_value_into DERIVED DERIVED "$CONTAM_ENV" || true
printf 'DERIVED=%s\n' "\${DERIVED:-<unset>}"
HARNESSEOF
chmod +x "$CONTAM_HARNESS"

for _shell in dash bash; do
  CONTAM_OUT="$(env -i PATH=/usr/bin:/bin "$_shell" "$CONTAM_HARNESS" 2>&1)"
  if printf '%s\n' "$CONTAM_OUT" | grep -qF 'DERIVED=docker-compose.prod.yml-suffix'; then
    ok "[$_shell, PATH=/usr/bin:/bin] a phantom COMPOSE_FILE name does not shadow .env's own COMPOSE_FILE value in a later \${COMPOSE_FILE} reference"
  else
    bad "[$_shell, PATH=/usr/bin:/bin] COMPOSE_FILE contamination regressed: expected DERIVED=docker-compose.prod.yml-suffix, got: $CONTAM_OUT"
  fi
done

# Count how often the shell expands the end of a synthetic file. Adding
# comments above the record must not copy the entire suffix for every line.
# Trace only this fixture in an empty environment, after snapshot creation.
scan_tail_references() {
  {
    printf '\357\273\277# header\r\n'
    awk -v n="$2" 'BEGIN { for (i = 0; i < n; i++) print "# comment" }'
    printf 'PROBE="start\r\n# keep\r\n\r\nPROBE=inside\r\nscan-tail"'
  } > "$WORK/scan.input"
  env -i PATH=/usr/bin:/bin "$1" -eus -- "$FAKE/scripts/lib/common.sh" "$WORK/scan.input" \
    > "$WORK/scan.out" 2> "$WORK/scan.trace" <<'PROBE' || return 1
. "$1"
set -x
get_env_value PROBE "$2"
PROBE
  printf 'start\n# keep\n\nPROBE=inside\nscan-tail' | cmp -s - "$WORK/scan.out" || return 1
  grep -c 'scan-tail' "$WORK/scan.trace"
}

for _shell in dash bash; do
  if short=$(scan_tail_references "$_shell" 8) && long=$(scan_tail_references "$_shell" 128) \
      && [ "$long" -le "$((2 * short))" ]; then
    ok "[$_shell] comment padding leaves multiline data intact and tail expansions bounded"
  else
    bad "[$_shell] multiline lookup failed or repeatedly copied the tail ($short to ${long:-unknown})"
  fi
done

unset _shell

echo "1..$((PASS + FAIL))"
echo "# ${PASS} passed, ${FAIL} failed"
[ "$FAIL" -eq 0 ]
