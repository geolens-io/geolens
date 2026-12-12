# Bash with pipefail, so a piped recipe such as `make sdks`'s `... | tee log`
# fails when the command fails rather than reporting tee's 0. GNU Make 3.81,
# the version macOS ships, ignores .SHELLFLAGS, so piped recipes also run
# `set -o pipefail` themselves.
SHELL := /bin/bash
.SHELLFLAGS := -o pipefail -c

.PHONY: dev dev-init down reset-db migrate migration alembic-check overlay-migration-check test test-sequential test-cov env-test backend-gates ai-evals e2e smoke-auth logs logs-db logs-api status doctor preflight openapi openapi-check sdks _sdks_generate sdks-check sdks-test manifest-contract-check publish-sdks-py publish-sdks-ts cli-build cli-test cli-check publish-cli mcp-build mcp-test mcp-live-test publish-mcp audit-sink-discipline billing-extraction-discipline catalog-domain-discipline bump version-check env-doc-check public-surface-check deployed-surface-check

# Pre-flight: verify boot-required env vars are non-empty in .env before any
# `docker compose` build (which takes 5-10 minutes on a cold cache only to crash
# at startup if JWT_SECRET_KEY / GEOLENS_ADMIN_USERNAME / GEOLENS_ADMIN_PASSWORD
# are empty). Skip with `make dev SKIP_PREFLIGHT=1` if you know your .env is good.
preflight:
ifndef SKIP_PREFLIGHT
	@bash scripts/preflight-env.sh
endif

dev: preflight
	docker compose up --build

# One-shot contributor bootstrap: scripts/install.sh generates .env with dev
# creds + secrets and starts the stack. It prints how to retrieve the generated
# admin password (`grep '^GEOLENS_ADMIN_PASSWORD=' .env`) rather than echoing the
# secret itself.
dev-init: ## One-shot contributor bootstrap (.env + secrets + start stack)
	@GEOLENS_DEV_INSTALL=1 bash scripts/install.sh

# Friendly per-service health view + URL crib sheet.
status:
	@docker compose ps --format "table {{.Service}}\t{{.State}}\t{{.Status}}" 2>/dev/null
	@echo ""
	@echo "URLs (defaults — override via .env):"
	@echo "  Frontend:  http://localhost:8080"
	@echo "  API docs:  http://localhost:8080/api/docs"
	@echo "  OpenAPI:   http://localhost:8080/api/openapi.json"

# Post-flight health probe: env vars + db connectivity + GDAL availability.
# Requires the stack to be running.
doctor:
	@bash scripts/check-env.sh

down:
	docker compose down

# `down -v` would also delete the backup, upload-staging and object storage
# volumes, which on an install whose .env selects the prod compose file hold its
# restore points, and some Compose v2 releases do so even with a service named.
# So the database volume is found by its Compose labels and removed by name;
# a renamed volume leaves two with those labels, and only the operator knows
# which one holds the data.
reset-db:
	@set -e; \
	project="$$(docker compose config 2>/dev/null | sed -n 's/^name: //p' | head -n 1 | tr -d "\"'")"; \
	[ -n "$$project" ] || { echo "reset-db: could not resolve the Compose project; nothing was removed." >&2; exit 1; }; \
	volumes="$$(docker volume ls -q --filter "label=com.docker.compose.project=$$project" --filter label=com.docker.compose.volume=pgdata)"; \
	if [ "$$(printf '%s\n' "$$volumes" | grep -c .)" -gt 1 ]; then \
		echo "reset-db: more than one volume is labelled as project $$project's database volume; nothing was removed. Remove the right one by hand:" >&2; \
		printf '  %s\n' $$volumes >&2; exit 1; \
	fi; \
	docker compose down; \
	if [ -n "$$volumes" ]; then docker volume rm $$volumes; else echo "reset-db: no database volume found for project $$project; nothing was removed." >&2; fi
	docker compose up --build

# The one-shot migrate service carries the privileged migration identity, which the api lacks
# when GEOLENS_RUNTIME_DB_ROLE is set.
migrate:
	docker compose run --rm migrate

migration:
	docker compose exec -T -e UV_CACHE_DIR=/tmp/uv-cache api uv run --no-sync alembic revision --autogenerate -m "$(msg)"

# Autogenerate drift gate. `alembic check` exits non-zero if the ORM
# models have drifted from the migration scripts (a model column added without
# a matching migration, etc.). Run against a DB that is already at head — the
# migrate target / `docker compose up` brings it there. Mirrors the drift gate
# in scripts/test_alembic_upgrade_clean_db.sh and runs in CI (Backend Tests job).
alembic-check:
	# Requires an OSS-clean DB at head. A dev DB that carries cloud c-chain revisions
	# (from prior overlay work) can't be resolved by the OSS image and will report a
	# missing revision — reset the dev DB or use a clean OSS DB. UV_CACHE_DIR points at a
	# writable path because the running container's default ~/.cache/uv is read-only.
	docker compose exec -T -e UV_CACHE_DIR=/tmp/uv-cache api uv run --no-sync alembic check

# Requires a real migration overlay to already be installed in the api image.
# The verifier fails (never skips) when the geolens.migrations entry point is
# absent, making it suitable for an overlay-owned cross-repository release gate.
overlay-migration-check:
	docker compose exec -T -e UV_CACHE_DIR=/tmp/uv-cache api uv run --no-sync python scripts/verify_overlay_migrations.py

# Defaults to parallel execution.
# Use `make test-sequential` to opt into sequential debugging mode.
test:
	docker compose exec api env UV_CACHE_DIR=/app/staging/uv-cache UV_PROJECT_ENVIRONMENT=/app/staging/geolens-api-test-venv uv run pytest -o cache_dir=/app/staging/.pytest_cache -n 4 -v --tb=short

test-sequential:
	docker compose exec api env UV_CACHE_DIR=/app/staging/uv-cache UV_PROJECT_ENVIRONMENT=/app/staging/geolens-api-test-venv uv run pytest -o cache_dir=/app/staging/.pytest_cache -v --tb=short

test-cov:
	docker compose exec api env UV_CACHE_DIR=/app/staging/uv-cache UV_PROJECT_ENVIRONMENT=/app/staging/geolens-api-test-venv COVERAGE_FILE=/app/staging/.coverage uv run pytest -o cache_dir=/app/staging/.pytest_cache -v --tb=short --cov=app --cov-report=term-missing

# Creates the gitignored .env.test once and never overwrites it. Host tests sign
# in to the dev database, so POSTGRES_PASSWORD comes from the dev stack's .env:
# this checkout's, or the main checkout's when run in a linked worktree.
env-test:
	@if [ -f .env.test ]; then \
		echo ".env.test already exists, leaving it alone"; \
	else \
		. scripts/lib/common.sh; \
		dev_env=.env; \
		[ -f "$$dev_env" ] || dev_env="$$(dirname "$$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)")/.env"; \
		pg_pw=; effective_env_value_into pg_pw POSTGRES_PASSWORD "$$dev_env" || :; \
		(umask 077 && cp .env.test.example .env.test) || exit 1; \
		if [ -n "$$pg_pw" ]; then \
			PG_PW="$$pg_pw" python3 -c 'import os, re, shlex; p = ".env.test"; t = open(p).read(); v = "POSTGRES_PASSWORD=" + shlex.quote(os.environ["PG_PW"]); open(p, "w").write(re.sub(r"(?m)^POSTGRES_PASSWORD=.*$$", lambda m: v, t, count=1))' || exit 1; \
			echo "created .env.test from .env.test.example, POSTGRES_PASSWORD from $$dev_env"; \
		else \
			echo "created .env.test from .env.test.example; no dev .env found, so set POSTGRES_PASSWORD in .env.test to the dev database's password" >&2; \
		fi; \
	fi

# Live-provider AI evals (assertion-based NL->SQL regression suite). Skipped
# in normal test runs; costs real provider tokens. Needs the dev DB up and
# ANTHROPIC_API_KEY (or the configured provider's key) in the environment.
#
# With no .env.test, Settings reads .env directly. A .env.test is sourced over
# it, so its POSTGRES_PASSWORD must match the dev database's (`make env-test`
# copies it from .env).
ai-evals:
	cd backend && set -a && if [ -f ../.env.test ]; then . ../.env.test; fi && set +a && RUN_AI_EVALS=1 uv run pytest tests/evals/ -v

e2e:
	npx playwright test

# Resolves the admin credentials the way Compose does (quotes, exported
# overrides) without sourcing .env. Sign-in only: no shared fixture is seeded
# or torn down, and the session and runner output go to their own paths, so an
# e2e run keeps its login, fixture, report and failure artifacts. A failed fill
# can echo its value, so the output is redacted.
smoke-auth: ## Sign the admin in and save the session to playwright/.auth/smoke.json
	set -o pipefail; . scripts/lib/common.sh && \
	effective_env_value_into admin_user GEOLENS_ADMIN_USERNAME .env && \
	effective_env_value_into admin_pass GEOLENS_ADMIN_PASSWORD .env && \
	GEOLENS_ADMIN_USERNAME="$$admin_user" GEOLENS_ADMIN_PASSWORD="$$admin_pass" E2E_SKIP_SEED=1 \
	E2E_AUTH_FILE=playwright/.auth/smoke.json \
	npx playwright test e2e/auth.setup.ts --project=setup --no-deps --grep "authenticate as admin" \
		--output=playwright/.auth/smoke-auth-results --reporter=line 2>&1 | \
	SMOKE_AUTH_SECRET="$$admin_pass" python3 -c 'import os, sys; s = os.environ["SMOKE_AUTH_SECRET"]; sys.stdout.write(sys.stdin.read().replace(s, "[redacted]"))'

logs:
	docker compose logs -f

logs-db:
	docker compose logs -f db

logs-api:
	docker compose logs -f api

# Snapshot the OpenAPI schema. Commit backend/openapi.json with the route changes;
# CI runs `openapi-check` to fail builds when the snapshot drifts from runtime.
# Settings refuse to load without the boot-required variables, and a worktree
# has no .env, so the dump reads .env.test when present. It opens no database.
DUMP_OPENAPI := cd backend && set -a && if [ -f ../.env.test ]; then . ../.env.test; fi && set +a && PYTHONPATH=. uv run python scripts/dump_openapi.py

openapi:
	$(DUMP_OPENAPI)

openapi-check:
	$(DUMP_OPENAPI) --check

# ----- SDK generation -----
# Hand-maintained files under sdks/ that the generators' --overwrite would
# clobber (or that stay hand-written and are never regenerated at all, like
# the READMEs/LICENSEs). One list drives both the stash/restore below and
# sdks-check's drift-check exclusions, so there's a single place to update
# when a hand-maintained SDK file is added.
SDK_PRESERVED_FILES := \
  sdks/python/geolens/auth.py \
  sdks/python/geolens/__init__.py \
  sdks/python/geolens/cog_download.py \
  sdks/python/README.md \
  sdks/python/LICENSE \
  sdks/typescript/src/auth.ts \
  sdks/typescript/src/index.ts \
  sdks/typescript/README.md \
  sdks/typescript/LICENSE

# make sdks stashes/restores through this checkout-local scratch directory
# instead of fixed /tmp paths, so two checkouts regenerating at once don't
# share a path and can't swap files. It's one fixed directory per
# checkout, not a fresh one per run: a leftover directory from an interrupted
# run is a signal to investigate, not something the next run should delete
# (see the guard in the sdks recipe below). $(CURDIR) makes it absolute so it
# still resolves correctly from recipe lines that `cd` into a subdirectory
# first, and every expansion of it below is quoted because $(CURDIR) is the
# checkout's real path and may contain spaces.
SDKS_TMPDIR := $(CURDIR)/.sdks-tmp

# `make sdks` regenerates Python + TypeScript SDKs from backend/openapi.json.
#
# Pipeline (in _sdks_generate):
#   1. dump_openapi.py refreshes backend/openapi.json (the committed snapshot).
#   2. flatten_openapi_defs.py reads that snapshot and writes a generator-only
#      intermediate under $(SDKS_TMPDIR). FastAPI/pydantic v2 emits OpenAPI 3.1
#      with inline `$defs` blocks that @hey-api/openapi-ts cannot resolve
#      (TypeError) and openapi-python-client silently omits endpoints from.
#      The flatten script rewrites every `#/$defs/X` reference into
#      `#/components/schemas/X`, promoting non-matching inline schemas under
#      deterministic synthetic names (`X__inline_<sha1[:8]>`). The committed
#      backend/openapi.json snapshot is NEVER modified, it stays as the
#      contract source-of-truth, and only the SDK generators consume the
#      flattened intermediate. See scripts/flatten_openapi_defs.py docstring.
#   3. Run the Python + TypeScript generators against the flat intermediate.
#   4. sync_sdk_versions.py pins both SDK package versions to the OpenAPI
#      info.version (version drift is caught alongside code drift in
#      `make sdks-check`).
#
# `sdks` itself only stashes $(SDK_PRESERVED_FILES), delegates the pipeline to
# _sdks_generate, and always restores them and removes $(SDKS_TMPDIR), whether
# generation succeeded or failed. Recipe lines each run in their own shell, so
# there's no single process to hang a `trap` off of; a failed generation's
# exit code is threaded through a file in $(SDKS_TMPDIR) instead. Plain
# `mkdir` (no -p) both creates $(SDKS_TMPDIR) and claims it: it fails
# atomically if the directory already exists, whether left behind by an
# interrupted run that never restored its stashed files, or by another make
# sdks already running in this checkout, and refuses rather than deleting
# what may be the only good copy or racing that other run for the same files.
# `make -n` still runs the $(MAKE) line, so it writes that file only on
# failure: a dry run leaves an existing run's scratch state alone, and a
# failure it can't record stops make before the restore reports success.
sdks:
	@mkdir "$(SDKS_TMPDIR)" 2>/dev/null || { \
	    echo "ERROR: $(SDKS_TMPDIR) already exists." >&2; \
	    echo "Either a previous make sdks run was interrupted before it restored its stashed files there, or another make sdks is already running in this checkout. Restore the files listed in SDK_PRESERVED_FILES yourself (or confirm the working tree is already correct), then remove that directory before running make sdks again." >&2; \
	    exit 1; \
	  }
	@$(foreach f,$(SDK_PRESERVED_FILES),mkdir -p "$(SDKS_TMPDIR)/$(dir $(f))"; if [ -e "$(f)" ]; then cp "$(f)" "$(SDKS_TMPDIR)/$(f)" || { echo "ERROR: failed to back up $(f) to $(SDKS_TMPDIR); nothing has been generated yet." >&2; rm -rf -- "$(SDKS_TMPDIR)"; exit 1; }; fi;)
	@$(MAKE) _sdks_generate || echo $$? > "$(SDKS_TMPDIR)/.generate-failed"
	@restore_failed=0; \
	$(foreach f,$(SDK_PRESERVED_FILES),if [ -e "$(SDKS_TMPDIR)/$(f)" ]; then cp "$(SDKS_TMPDIR)/$(f)" "$(f)" || restore_failed=1; fi;) \
	ec=$$(cat "$(SDKS_TMPDIR)/.generate-failed" 2>/dev/null || echo 0); \
	if [ "$$restore_failed" != 0 ]; then \
	    echo "ERROR: failed to restore one or more hand-maintained files from $(SDKS_TMPDIR); left in place, fix manually then remove it." >&2; \
	    exit 1; \
	  fi; \
	  rm -rf -- "$(SDKS_TMPDIR)"; \
	  exit $$ec

_sdks_generate:
	$(DUMP_OPENAPI)
	uv run --no-project python scripts/flatten_openapi_defs.py \
	  --input backend/openapi.json \
	  --output "$(SDKS_TMPDIR)/openapi-flat.json"
	# Post-hook ruff is pinned to the backend's version (keep in sync with
	# backend uv.lock): left unpinned, the ruff 0.16.0 release (2026-07)
	# rewrote generated output and broke `make sdks-check` on every PR.
	set -o pipefail; uvx --with "ruff==0.15.22" openapi-python-client@0.28.3 generate \
	  --path "$(SDKS_TMPDIR)/openapi-flat.json" \
	  --output-path sdks/python/geolens \
	  --overwrite --meta none \
	  --config sdks/python/.openapi-python-client.yaml \
	  2>&1 | tee "$(SDKS_TMPDIR)/openapi-python-client.log"
	# PEP 561 marker — generator with --meta none doesn't emit it; touch so
	# typecheckers consume the inline annotations on consumers' machines.
	touch sdks/python/geolens/py.typed
	# openapi-python-client assigns the UNSET sentinel to
	# `json` for an optional request body, so calling such an endpoint the
	# documented way (omit the body) raises TypeError inside httpx before
	# anything is sent. Guarded here, in the pipeline, because a fix applied to
	# the generated files themselves lasts exactly until the next regen. The
	# script exits non-zero if the generator's emission stops matching, so a
	# version bump cannot silently reinstate the bug.
	uv run --no-project python scripts/fix_sdk_optional_body.py
	# Widen `client` to AuthenticatedClient | Client for operations whose
	# security allows anonymous access; see the script's docstring.
	uv run --no-project python scripts/fix_sdk_anonymous_client.py
	# Run the generator from the LOCAL lockfile-pinned install, not a
	# fresh `npx @hey-api/openapi-ts@…` resolve. openapi-ts declares an
	# open-ended `typescript >=5.5.3 || >=6.0.0` peer, so a cold npx resolve
	# pulls typescript 7 (published 2026-07-08), whose changed compiler API
	# crashes the generator (`ts.NewLineKind` undefined) — and npm lets the peer
	# range beat even an explicit `-p typescript@5.9.x`. package.json pins the
	# generator + typescript exactly; package-lock.json makes it reproducible.
	cd sdks/typescript && npm install --silent && ./node_modules/.bin/openapi-ts -i "$(SDKS_TMPDIR)/openapi-flat.json"
	uv run --no-project python scripts/sync_sdk_versions.py
	# SDK-gen gate: openapi-python-client emits `WARNING parsing <METHOD> <ROUTE>`
	# when a route's body shape is unparseable (e.g., text/plain), and silently drops the
	# endpoint from the generated Python SDK. The gate fails the build on any such line.
	# Pattern is anchored to openapi-python-client's literal emission format to avoid
	# false-positives on AuthlibDeprecationWarning / uv VIRTUAL_ENV / other env noise.
	#
	# Explicitly assert the log file exists before grep, so
	# a missing log (e.g., generator crashed before tee opened the file, or
	# the build env wiped the scratch directory between recipe lines) prints a
	# clear error rather than the misleading "emitted  warning(s)" with empty count.
	@if [ ! -f "$(SDKS_TMPDIR)/openapi-python-client.log" ]; then \
	    echo "ERROR: $(SDKS_TMPDIR)/openapi-python-client.log missing — openapi-python-client did not run or its output was discarded." >&2; \
	    exit 1; \
	  fi; \
	  _count=$$(grep -c '^WARNING parsing' "$(SDKS_TMPDIR)/openapi-python-client.log" || true); \
	  if [ "$$_count" != "0" ]; then \
	    echo "" >&2; \
	    echo "ERROR: openapi-python-client emitted $$_count warning(s) — endpoint(s) silently dropped from Python SDK:" >&2; \
	    grep '^WARNING parsing' "$(SDKS_TMPDIR)/openapi-python-client.log" >&2; \
	    echo "" >&2; \
	    echo "Fix the FastAPI route schema at the source (typically by replacing a non-JSON body shape with a Pydantic JSON body)." >&2; \
	    exit 1; \
	  fi

# `make sdks-check` regenerates and fails if anything changed.
# $(SDK_PRESERVED_FILES) are excluded via :! pathspecs, hand-maintained, not
# generator output.
sdks-check:
	$(MAKE) sdks
	git diff --exit-code -- sdks/ $(foreach f,$(SDK_PRESERVED_FILES),':!$(f)')
	test -z "$$(git ls-files --others --exclude-standard -- sdks/)" || { echo 'ERROR: untracked files under sdks/ after regenerating; commit or ignore them:' >&2; git ls-files --others --exclude-standard -- sdks/ >&2; exit 1; }
	cd sdks/typescript && npm run build && npm test

# `make sdks-test` runs the SDK round-trip integration test.
sdks-test:
	cd backend && PYTHONPATH=. uv run pytest tests/test_sdks_round_trip.py -v

manifest-contract-check:
	cd cli && uv run --extra dev python -m pytest tests/test_manifest_schema.py tests/test_manifest_validate.py tests/test_manifest_apply.py tests/test_manifest_examples.py tests/test_manifest_cli_offline.py -q
	cd backend && PYTHONPATH=. POSTGRES_HOST=localhost POSTGRES_PORT="$${DB_PORT:-5434}" JWT_SECRET_KEY=test-secret-key-for-ci-padding-32chars GEOLENS_ADMIN_USERNAME=admin GEOLENS_ADMIN_PASSWORD=geolens-ci-admin-password uv run pytest tests/test_manifest_apply_api.py tests/test_manifest_apply_service.py tests/test_manifest_apply_vrt.py tests/test_manifest_apply_roundtrip.py tests/test_layering.py::test_manifest_apply_backend_has_no_cli_sdk_or_enterprise_imports tests/test_layering.py::test_manifest_apply_router_uses_upload_permission -q
	$(MAKE) openapi-check
	$(MAKE) sdks-check

# Publish targets — require local registry credentials. Running them is a
# manual maintainer action.
publish-sdks-py:
	cd sdks/python && uv build && uv publish

publish-sdks-ts:
	cd sdks/typescript && npm install && npm run build && npm publish --access public

# ----- CLI -----
# `make cli-build` builds the geolens CLI wheel + sdist.
cli-build: ## Build the geolens CLI wheel + sdist
	cd cli && uv build

# Sets pg_pw to the test database password: from .env.test, sourced as host
# pytest sources it (`make env-test` writes it in shell quoting), else from .env
# as Compose reads it.
READ_TEST_DB_PASSWORD = . scripts/lib/common.sh; pg_pw=; \
	if [ -f .env.test ]; then pg_pw="$$(. ./.env.test && printf '%sx' "$${POSTGRES_PASSWORD-}")"; pg_pw="$${pg_pw%x}"; fi; \
	[ -n "$$pg_pw" ] || effective_env_value_into pg_pw POSTGRES_PASSWORD .env || :

# `make cli-test` runs CLI unit tests + the round-trip integration test.
cli-test: ## Run CLI unit tests + round-trip integration test
	cd cli && uv run --extra dev python -m pytest -v
	@$(READ_TEST_DB_PASSWORD); \
	[ -n "$$pg_pw" ] || { echo "cli-test: no POSTGRES_PASSWORD in .env.test or .env; run make env-test" >&2; exit 1; }; \
	cd backend && PYTHONPATH=. POSTGRES_HOST=localhost POSTGRES_PORT="$${DB_PORT:-5434}" POSTGRES_USER=geolens POSTGRES_PASSWORD="$$pg_pw" POSTGRES_DB=postgres JWT_SECRET_KEY=test-secret-key-for-ci-padding-32chars GEOLENS_ADMIN_USERNAME=admin GEOLENS_ADMIN_PASSWORD=geolens-ci-admin-password uv run --with-editable ../sdks/python --with-editable '../cli[dev]' pytest tests/test_cli_round_trip.py -v

# `make cli-check` — version drift in cli/pyproject.toml is caught by sdks-check.
cli-check: sdks-check ## Alias — version drift in cli/pyproject.toml is caught by sdks-check
	@echo "cli-check OK (drift gate is sdks-check; sync_sdk_versions extension catches CLI version drift)"

# `make publish-cli` — manual user action; requires PyPI credentials outside CI.
publish-cli: ## Build + publish geolens-cli to PyPI
	cd cli && uv build && uv publish

# ----- MCP server -----
# `make mcp-build` builds the geolens-mcp wheel + sdist.
mcp-build: ## Build the geolens-mcp wheel + sdist
	cd mcp && uv build

# `make mcp-test` runs the MCP server's unit tests (DB-less; MockTransport).
mcp-test: ## Run MCP server unit tests
	cd mcp && uv run --extra dev python -m pytest -v

# `make mcp-live-test` runs the MCP live-contract tier against a RUNNING
# instance: every tool in server.py against the real API, asserting response
# shape. Defaults to the dev stack (http://localhost:8080); admin credentials
# come from GEOLENS_ADMIN_USERNAME/GEOLENS_ADMIN_PASSWORD or, when unset, from
# the repo root .env (where `make dev-init` generates them). Point
# GEOLENS_INSTANCE / GEOLENS_ADMIN_* elsewhere to target another instance. It
# seeds and deletes its own dataset + map via the admin account.
mcp-live-test: ## Run MCP live-contract tests against a running instance
	cd mcp && RUN_MCP_LIVE=1 uv run --extra dev python -m pytest tests/test_live_contract.py -v

# `make publish-mcp` — manual user action; requires PyPI credentials outside CI.
publish-mcp: ## Build + publish geolens-mcp to PyPI
	cd mcp && uv build && uv publish

# The dp04 gate checks a live tenant schema, so it needs the database and runs
# in the full suite only. Tests here that need one skip without it.
backend-gates: env-test ## Run the structural backend checks (no database needed)
	set -a; . ./.env.test; set +a; cd backend && uv run pytest -q -n auto \
		$$(ls tests/test_*structural*.py | grep -v test_dp04_) \
		tests/test_layering.py tests/test_standards_layering.py \
		tests/test_migration_upgrade_contract.py tests/test_feature_lock_order_1847.py \
		tests/test_optional_auth_failure_mode_1518.py tests/test_codeql_qtable_suppressions.py \
		tests/test_credential_secret_registration_1857.py tests/test_sql_text_identifiers.py \
		tests/test_audit_action_registry.py
	python3 backend/tests/finding_markers.py
	python3 backend/tests/wait_reasons.py

# Invariant: log_action() is called only by DefaultAuditSink.emit(); every
# emit site routes through audit_emit(session, AuditEvent(...)).
# This target runs the architecture-guard test in isolation — quick local verification
# without spinning up the full pytest suite.
audit-sink-discipline: ## Verify no `await log_action(` calls exist outside audit/service.py + extensions/defaults_extensions.py
	cd backend && PYTHONPATH=. uv run pytest tests/test_layering.py::test_no_log_action_calls_outside_audit_service -v

# Invariants:
#   - app.core.marketplace must not exist as a module under backend/app/
#   - No `from app.core.marketplace` import anywhere in backend/app/
#   - The production dispatch loop in api/main.py uses literal timeout=10.0
# This target runs both architecture-guard tests in isolation — quick local
# verification without spinning up the full pytest suite.
billing-extraction-discipline: ## Verify app.core.marketplace is absent + dispatch hardcodes timeout=10.0
	cd backend && PYTHONPATH=. uv run pytest tests/test_layering.py::test_no_core_marketplace_import tests/test_layering.py::test_billing_dispatch_uses_hardcoded_timeout -v

# Invariant: no external module imports from the
# catalog/datasets/domain/service_X sub-modules directly. Consumers import
# via the façade in service.py; cross-imports between the sub-modules are
# permitted.
# This target runs the architecture-guard test in isolation — quick local
# verification without spinning up the full pytest suite (uses git grep,
# no DB required).
catalog-domain-discipline: ## Verify no external imports of catalog/datasets/domain/service_X sub-modules
	cd backend && PYTHONPATH=. uv run pytest tests/test_layering.py::test_no_external_imports_of_dataset_domain_submodules -v

# ----- Version management -----
# `make bump VERSION=X.Y.Z` rewrites EVERY version site atomically (backend +
# cli + sdks×2 + root/frontend package.json + openapi.json info.version + the
# metadata fallback constant in main.py + the 5 lockfiles that embed the
# package's own version — backend/mcp uv.lock and root/frontend/sdks-ts
# package-lock.json). The write side of the version contract;
# `make version-check` is the read/verify side.
bump: ## Rewrite all version sites to VERSION=X.Y.Z (single source of truth)
ifndef VERSION
	$(error VERSION is required: make bump VERSION=X.Y.Z)
endif
	uv run --no-project python scripts/bump_version.py "$(VERSION)"

# `make version-check` — version-coherence gate. Reads every version
# site (backend/cli/sdks×2/root+frontend package.json/openapi.json info.version/
# main.py fallback constant/the 5 lockfiles) and exits non-zero if any disagree.
# Run in CI to block a release where one site silently drifted from the rest.
version-check: ## Assert all version sites agree (CI gate)
	uv run --no-project python scripts/check_version_coherence.py

# `make env-doc-check` — environment-contract drift gate. Keeps
# Settings, Compose service plumbing, installer writes, and .env.example
# aligned. Plain python3 — no project dependencies.
env-doc-check: ## Assert Settings, Compose, installer, and env docs stay aligned
	python3 scripts/check_env_doc_drift.py

# `make public-surface-check` — public launch-surface wording gate. Plain
# python3; no project dependencies or package install required.
public-surface-check: ## Assert public source surfaces avoid launch-sensitive terms
	python3 scripts/check_public_surface.py

# `make deployed-surface-check` — live marketing/docs deploy drift gate. Plain
# python3; no project dependencies or package install required.
deployed-surface-check: ## Assert deployed marketing/docs pages match launch-surface expectations
	python3 scripts/check_deployed_surface.py
