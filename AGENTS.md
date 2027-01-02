# Repository Guidelines

Shared instructions for people and agents. `CLAUDE.md` holds only `@AGENTS.md`. Keep rules and traps here, and link to the source for the rest.

## Product

GeoLens is an open-source, self-hosted alternative to ArcGIS Online for one organization. It puts files, database tables, managed copies of services and remote assets into one searchable catalog and records where each dataset came from. Teams build maps, stories and dashboards from that catalog, share them with groups or the public, and read the same data from QGIS, scripts and AI agents. `CONTEXT.md` defines the vocabulary: use its terms in code, UI text and issues.

These commitments constrain every change:

- **Open-core boundary.** Everything here is Apache-2.0, and an open feature stays open: never move one behind an edition, license or availability check, and never gate `backend/app/standards/` or data export. Paid add-ons plug in through the Protocols in `backend/app/platform/extensions/`, and public code never imports private packages. Changing a Protocol's required members or a registry contract bumps `EXTENSION_API_VERSION` in its `version.py`, with a note on what changed. See `EDITIONS.md`.
- **One organization per deployment.** Tenant columns, mode-gated RLS, tenant context and extension ports are dormant by design, so leave them in place. `multi_tenant` mode refuses to start without an isolation overlay.
- **No telemetry; outbound calls are opt-in.** A new server or browser outbound call needs an opt-in (an admin setting, or an explicit user action) and a row in `EGRESS.md`. Keep the default CSP's `script-src` at `'self'` plus WebAssembly; operators add hosts with `CSP_SCRIPT_SRC_EXTRA`.
- **Public contracts.** OGC API Features/Records, STAC, DCAT and the tile endpoints follow their specifications. The REST API may change between minor releases: state contract changes in the PR and the CHANGELOG. When a change breaks callers, keep the old form working for the later of the next minor release and 90 days, and record its removal date under `### Deprecated`. This covers REST routes and fields, map and dashboard JSON that clients write, stable publish manifest versions, and CLI commands and flags (policy: `GOVERNANCE.md`). A fix for a security problem or wrong results may skip the period when the old form can't be kept safely; the PR and `UPGRADING.md` then say so. SDKs follow the API, and MCP tools are exempt. The QGIS plugin and other desktop clients live in their own repositories, so a search here won't show every caller.
- **AI is optional.** Every workflow works with no AI provider configured. AI features stay off until an admin configures a provider, and they never hide provenance.
- **Accessible and localized.** Every workflow works with a keyboard and assistive technology, in all five locales (en, es, fr, de, zh). Desktop layouts come first, then tablet, then phone.

## Project Map

[ARCHITECTURE](.github/ARCHITECTURE.md) covers the services, request and upload flows, backend packages and where to make a given change.

- `backend/app/`: FastAPI API and Procrastinate worker. Migrations are in `backend/alembic/`, tests in `backend/tests/`.
- `frontend/src/`: React and Vite, with Vitest tests beside the code. The map builder spans `components/builder/`, `builder/` and `lib/builder/`.
- `cli/geolens_cli/`, `mcp/geolens_mcp/`, `sdks/` (generated), `e2e/` (Playwright), `examples/manifests/`.
- `scripts/`, `db/`, `infra/monitoring/`, `.github/`: operations. `tests/` holds script checks and load tests.

Import a domain through its service façade (datasets: `backend/app/modules/catalog/datasets/domain/service.py`), never another domain's split internals. Catalog code can't import `app.processing.*`; shared security helpers go in `platform/`.

Frontend API calls use `apiFetch()` in `frontend/src/api/client.ts`. Outside React, read the token with `useAuthStore.getState().token`. Reuse `components/ui/`, TanStack Query and the existing zustand stores.

## Agent skills

- **Issue tracker:** GitHub Issues through `gh`. See `docs/agents/issue-tracker.md`.
- **Triage labels:** the five default names. See `docs/agents/triage-labels.md`.
- **Domain docs:** one context, with ADRs in `docs/adr/`. See `docs/agents/domain.md` before a design change.

## Working Principles

- Build the requested behavior with the smallest correct diff, and preserve edits you didn't make.
- Use project helpers first, then the standard library or platform, then installed dependencies.
- Keep one definition per domain fact, but copy a few lines rather than violate a layer boundary.
- Keep validation, authorization, SSRF defenses, accessibility and the error handling that prevents data loss.
- Test behavior. A bug fix carries a regression test that fails without the fix: break the code once to check.
- Get a maintainer's agreement before writing code for a new dependency or outbound call, a destructive migration, a breaking API change, an extension contract, or access control, SSRF or credentials ([full list](.github/CONTRIBUTING.md#pick-freely-or-coordinate-first)).

## Third-party material

Third-party material is code, files or services that come from outside GeoLens. The PR description names each piece with its source and license.

- An agreed dependency needs a reason in the PR, and its manifest and lockfile change together. CI checks package licenses against the project's policy.
- Copy or adapt code only from a permissively licensed project (MIT, BSD, Apache-2.0 or similar), and keep its original copyright and license notice. Add the project to `NOTICE` when its license asks for attribution.
- Bundled files such as fonts, icons and images get their license text beside them, and a `NOTICE` entry when the license asks for attribution. Sample data that a script downloads goes in `THIRD_PARTY_DATA.md`.
- Pin outside container images in Dockerfiles and compose files as `image:tag@sha256:<digest>`, and GitHub Actions to a full commit SHA. Tests enforce these pins.
- A runtime call to an outside service follows the outbound-call rule under Product. The default test suites run against local fakes and need no outside account, secret or hosted service. A new vendor product, account or CI secret is a maintainer's decision: name it in the PR and wait for a maintainer to agree.

## Commands and Verification

Commands run from the repository root unless shown otherwise. `make dev-init` bootstraps the stack, `make dev` starts it and `make down` stops it; [CONTRIBUTING](.github/CONTRIBUTING.md) has the setup, container test commands and browser test groups. The API reloads on `backend/app/` edits, but the worker needs `docker compose restart worker`.

Run focused tests while you work. Apply every matching row and record each command and result in the PR, failures included. Give a specific reason for each relevant check you skipped.

| Changed | Run |
|---|---|
| `backend/` | the affected tests, `make backend-gates` (structural tests; no database needed; cases that want one skip without it), and `cd backend && uv run ruff check . && uv run ruff format --check .` |
| Models or migrations | `make migrate`, then `make alembic-check` in this checkout's running `api` container; also `scripts/previous-release-compat.sh` (Docker and uv) when a migration drops, renames or tightens a column |
| API routes, schemas or their docstrings | `make sdks`, then `cd frontend && npm run types:generate`. Stage the result, which the last two checks compare against, then run `make openapi-check`, `make sdks-check` and, in `frontend/`, `npm run types:check` |
| `frontend/` | from `frontend/`: `npm run lint && npm run typecheck && npm run knip && npm run build:app && npm run test:coverage` (`npx tsc --noEmit` doesn't check this project) |
| UI strings, or a backend `detail=` string | from `frontend/`: `npm run test:i18n`, `npm run check:i18n:changed`, `npm run check:i18n:toast-strings` and `npm run check:i18n:api-errors` |
| A user flow | `make smoke` plus [the smoke groups for the area](.github/CONTRIBUTING.md#running-tests), such as `make smoke SMOKE=builder`, against a running dev stack. PR checks skip `accessibility.spec.ts`, `keyboard-nav.spec.ts` and the STAC validator, which the merge queue requires, so run the two specs when you change markup, focus or keyboard handling |
| `cli/` or `examples/manifests/` | `make cli-test` (needs the database) and, in `cli/`, `uv run --project ../backend ruff check .`. Requests go through the SDK: CI refuses a module-level `httpx` or `requests` import in `geolens_cli/`, and either one as a dependency |
| `mcp/`, or an API response an MCP tool reads | `make mcp-test`, and `make mcp-live-test` against a running stack |
| Settings or env vars | `make env-doc-check` |
| README or other public wording | `make public-surface-check` and `python3 scripts/check_docs_contract.py`; carry README changes into the four translations |
| `scripts/` | the matching `scripts/tests/test-*.sh` |
| Versions | `make bump VERSION=X.Y.Z` (never by hand) and `make version-check`; `scripts/previous-release-compat.sh` before tagging |
| Documentation only | check links and commands, and `git diff --check`; for `UPGRADING.md` or `RUNBOOK.md` also `make env-doc-check` and `sh scripts/tests/test-upgrading-doc-consistency.sh`; for `CHANGELOG.md` that script and `make version-check` |

If another migration merges before yours, renumber yours and point its `down_revision` at the new head. `make migrate` accepts two heads; CI's clean-database job fails on them.

`pre-commit run --files <changed paths>` runs the hooks CI runs.

For host tests, `make check-test-db` runs `make env-test` to create `.env.test` once, then checks it against the running database. It maps the dev stack’s `DB_PORT` to `POSTGRES_PORT` and copies `POSTGRES_USER` and `POSTGRES_PASSWORD`. After a change, update `.env.test` or move it aside and rerun the check. This compares settings and mounts. To verify database login, confirm the test below passes without skipping.

```bash
docker compose up -d --wait db
make check-test-db
(cd backend && set -a && source ../.env.test && set +a && uv run pytest tests/test_auth.py::TestLogin::test_login_success -v)
```

For a focused frontend test, run `npx vitest run src/path/foo.test.ts` from `frontend/`. Direct commands such as `npx playwright test e2e/foo.spec.ts --project=chromium` need credentials in the environment and skip the Compose checks. To check the app by hand through the Playwright MCP, read `docs/agents/browser-smoke.md` first.

Limits: 80% backend coverage and McCabe complexity 15. `per-file-ignores` in `backend/pyproject.toml` may only shrink. `_MODULE_LOC_CAPS` entries in `test_layering.py` hold exact line counts, each with a short current rationale; the other size caps there are ceilings. Every timer wait in a backend, CLI, MCP or `e2e/` test needs a `test-wait: <reason>` comment on its line or the line above. `make ai-evals` spends live provider tokens.

### Worktrees

Run `make check-stack` to see the test checkout and commit and check the live Compose mounts and published ports. In a linked checkout use `E2E_ALLOW_WORKTREE=1 make smoke` after verifying the target. The flag only acknowledges the worktree. It leaves the mount and port checks in place.

- Follow the [isolated worktree setup](.github/CONTRIBUTING.md#isolated-worktree-setup) to generate a database password and choose separate ports before running `make dev-init`.
- For a spec-only change against another checkout, run `DEV_STACK_ROOT=/path/to/stack E2E_ALLOW_WORKTREE=1 make smoke`. To run host tests against that stack’s database use `DEV_STACK_ROOT=/path/to/stack make check-test-db`.
- To serve only the worktree’s frontend, start Vite in its `frontend/` with `API_PROXY_TARGET=http://localhost:8001 npm run dev -- --port 5174 --strictPort`. Substitute the stack’s API port. From the worktree root run `DEV_STACK_ROOT=/path/to/stack E2E_VITE_PORT=5174 E2E_ALLOW_WORKTREE=1 make smoke`. Check the Vite checkout and proxy yourself. The API and worker still use the selected stack’s code.

## Contracts and Comments

- Never hand-edit generated code: `frontend/src/types/api.generated.ts`, `sdks/typescript/src/client/` and, apart from `SDK_PRESERVED_FILES` in the `Makefile`, `sdks/python/geolens/`. The CLI and MCP server wrap the Python SDK.
- New UI strings use `t()` with the same keys, plural forms included, in all five locales; a `defaultValue` isn't enough. Interpolate `{{count}}` in every plural form, since French uses `_one` for 0. Add `_many` where a count can reach a million: Spanish and French need it for "1000000 de filas".
- Comments explain a reason or constraint the code can't show; docstrings state contracts. Describe the current state, and put a maintenance rule in a test or gate.
- Keep provenance in Git, issues and PRs: no `fix(#1234)` prefixes, phase IDs, review rounds, agent names or private finding codes in source. Keep a reference only when the local explanation can't carry the context.
- Preserve functional annotations with their reasons: `noqa`, `type: ignore`, `eslint-disable`, `@ts-expect-error`, `# broad:` and CodeQL directives. Every `except Exception` in `backend/app/` carries `# broad: <reason>` on its line.

## Security

These rules apply to data access, writes, URL fetching, ingestion and credentials. `make backend-gates` runs their structural tests, which don't prove every path is safe: add behavioral tests too. The gates also hold rules not listed here; each test file's docstring states its rule.

Report a vulnerability privately, as [SECURITY.md](.github/SECURITY.md) says, and keep its details out of public issues, PRs and commits until a maintainer publishes the fix. A flaw that exists only in an open PR's own changes is an ordinary review finding: report it on that PR.

**Rule 1 — Access control.** Every handler that fetches a `Dataset`, `Record`, `Map`, `Story`, `StoryAsset`, `RecordEmbedding` or `IngestJob` calls a guard sanctioned in `backend/tests/test_rule1_structural.py`. Dataset guards live in `backend/app/modules/catalog/authorization.py`:

- Reads: `check_dataset_access_or_anonymous(...)`, or `check_dataset_access(...)` for signed-in callers. Denial is 404. Both check visibility only, so neither authorizes a write.
- Writes: `check_dataset_write_access(...)` checks visibility (404), then owner or admin rights (403).
- Lists: execute the statement `apply_visibility_filter(...)` returns; calling it and discarding the result protects nothing.

A supplied credential that doesn't resolve answers 401 and never falls back to anonymous access. `backend/tests/test_optional_auth_failure_mode_1518.py` pins the exceptions.

**Rule 2 — SSRF and GDAL.** Check submitted URLs with `validate_url_for_ssrf`. An `httpx.AsyncClient` that follows redirects comes from `make_safe_client()` in `backend/app/platform/security.py`, which checks every hop and pins its address (the internal Titiler client is the one exception); pass `credential_header` when forwarding a custom credential header. GDAL follows redirects itself and has no option to stop it (`GDAL_HTTP_FOLLOWLOCATION` does nothing), so its protection is structural:

1. Read managed storage (`/vsis3/`, `/vsiaz/`, validated local keys). Never open a caller-controlled remote source in-process.
2. A remote service import or preview runs GDAL inside `service_egress_proxy(...)` (`platform/egress_proxy.py`), with `origin=pinned_origin(...)` and the environment from `gdal_service_safe_env(egress)`. Leave the proxy variables and GDAL config file to that helper.
3. Raster subprocesses use `gdal_safe_env()` and in-process opens use `gdal_safe_open_env()` (`processing/raster/vrt.py`). A local vector subprocess needs both `local_input_driver_args()` (`processing/ingest/gdal_drivers.py`) and `gdal_vector_safe_env()` (`platform/gdal_env.py`).
4. Uploads pass `validate_zip_safety` and then `validate_content_directives` (`processing/ingest/validation.py`) before GDAL reads them, both at upload and when a staged file is opened. SQLite and GeoPackage files can point at outside sources, and GDAL's own security options don't catch that.

Also run `test_service_egress_proxy.py` and `test_gdal_driver_clamp_1846.py` (needs real GDAL) for these changes.

**Rule 3 — Credentials.** Never add a publicly known credential as a default, fallback, example or test value; `validate_known_bad_credentials` in `backend/app/core/config.py` rejects them. MinIO credentials sit outside `Settings`: the entrypoint rejects blank ones, and `docker-compose.yml` keeps `${MINIO_ROOT_USER:-}` and `${MINIO_ROOT_PASSWORD:-}` because `:?required` breaks parsing even with the profile off.

**Rule 4 — Concurrent writes and stale reads.** A permission, a row or a cached value can change while a request waits on a lock:

- A request handler guarded by `check_dataset_write_access` takes the dataset and record rows with `lock_dataset_rows_for_write` (`backend/app/modules/catalog/authorization.py`), which locks in one fixed order and then checks the caller again. The `/records` routes have their own guard, so they call `lock_catalog_rows` and then `recheck_record_write_access`. A worker uses `lock_catalog_rows` (`platform/catalog_locks.py`) with its own timeout. Take these locks after any data-table work and before the first write to a catalog row, in this order: the raster asset if the write touches it, the dataset, then the record. A request that can't get a lock answers 409.
- A map, layer or sharing write calls `recheck_after_locks` (`modules/catalog/write_recheck.py`) after its last lock and before the write that follows.
- GET and HEAD requests read one snapshot and can't commit (`core/db/read_snapshot.py`). Mark a read-only POST with `snapshot_read`, and use `side_session` when a read has to write. `test_read_snapshot_structural.py` lists the exceptions.
- Cached tiles and signed URLs go stale unless the write says so: `record_live_data_write` for a live table, `bump_tile_cache_version_on` for anything else a tile shows, and a `bump_publication_version*` helper for who may read the dataset. Tests pin the existing calls, but none catches a new write that omits one.

**CodeQL.** Suppress `py/sql-injection` only where the dynamic identifier is validated, with `# codeql[py/sql-injection]` alone on the line directly above the `text()` call. `backend/tests/test_codeql_qtable_suppressions.py` checks the markers, the suppression query and the workflow.

## Code Review Rules

Reviewers, human or bot, treat these as P1:

- A violation of Rules 1 to 4, a new outbound call without an opt-in (admin setting or explicit user action) and an `EGRESS.md` row, or a wider default CSP.
- An open feature moved behind an edition, license or availability check, or a gated standards endpoint.
- A breaking change to a public contract with no deprecation period, unless it fixes a security problem or wrong results, the old form can't be kept safely, and the PR and `UPGRADING.md` say so.
- A migration that can lose existing data.
- A migration whose `upgrade()` drops or renames a column or table, or narrows a column (type, `NOT NULL`, a tighter check), that the previous release reads. The previous release keeps running during a rolling upgrade: keep the old form for one release and drop it in a later minor, unless the PR's own `UPGRADING.md` step says which service to stop first.
- A regression test that would still pass with the fix removed.
- A user-facing string missing from any of the five locales.
- Third-party material that misses a rule in its section: an unnamed source, a license those rules don't allow, a missing notice, an unpinned image or action, or a new vendor product, account or secret in the code, tests or CI.

Check by hand what no gate catches: an outbound call without an `EGRESS.md` row, a missing `### Deprecated` entry, a tighter check constraint, a write that leaves tiles stale, or a CHANGELOG line in a released section.

Don't flag generated files unless their source is wrong, or formatting that ruff and ESLint own. A PR that only moves code re-reports CodeQL sites already suppressed on `main`; compare the moved code first.

## Commits and Documentation

Changes land through pull requests, and `main` merges through a merge queue. Use scoped Conventional Commits and fill in `.github/PULL_REQUEST_TEMPLATE.md`. A change users or operators will notice gets a line under `## [Unreleased]` in `CHANGELOG.md`, and an upgrade step also goes in `UPGRADING.md`. After a rebase across a release, check that your line is still there.

- Product docs live at docs.getgeolens.com; link to them instead of copying. `docs/` holds only agent configuration and ADRs.
- README images go in `.github/assets/`. Brand assets come from a tagged `geolens-io/branding` release and are never edited here.
- `RUNBOOK.md` covers recovery and `RELEASE.md` the version surfaces.
- Never commit secrets, `.env` files, dependencies, coverage or Playwright output. `.claude/`, `.planning/` and `docs-internal/` stay ignored.
