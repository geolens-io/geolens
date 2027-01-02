# Contributing to GeoLens

Thanks for your interest in contributing to GeoLens. This guide covers the development setup, code conventions, and pull request process. No CLA is required; the Apache 2.0 license covers all contributions.

## Documentation

Full user, admin, and API documentation lives at **[docs.getgeolens.com](https://docs.getgeolens.com)**. The docs site's source isn't public yet, so report doc problems as [issues in this repo](https://github.com/geolens-io/geolens/issues/new?labels=documentation) with the `documentation` label and we'll port the fixes over.

Keep README images under `.github/assets/`, release notes in `CHANGELOG.md`, support routing in `SUPPORT.md`, and private or internal material out of the public repository tree.

## Development Setup

The stack runs in Docker. Install Git, Make, Bash and Docker with Compose v2. The local verification commands also need Python 3.9 or newer. For browser tests install Node.js 22 with npm on the host. Install uv for host backend tests and the pre-commit hooks.

### 1. Fork and clone

```bash
git clone https://github.com/<your-username>/geolens.git
cd geolens
```

### 2. Start the stack

```bash
make dev-init
```

This runs the installer, `scripts/install.sh`, which copies `.env.example` to `.env`, generates a strong `JWT_SECRET_KEY`, sets up the admin credentials, and runs `docker compose up -d`. (A bare `docker compose up -d` requires a populated `.env` first -- run `make dev`, which runs the preflight check.)

The default app URL is [http://localhost:8080](http://localhost:8080). The installer stores the generated admin password in `.env`. The local test launcher reads it directly.

### 3. Verify services are running

```bash
docker compose ps
```

All services (db, migrate, api, worker, frontend, titiler) should show as healthy or exited (migrate exits after completing).

#### The `migrate` container exits -- that's expected

`migrate` is a one-shot container: it runs `alembic upgrade heads` and exits, and the `api` and `worker` services wait on its successful completion before starting. An `Exited (0)` status in `docker compose ps` is the normal, healthy state, not a crash. If `api` or `worker` never become healthy, check whether the migration step actually succeeded:

```bash
docker compose logs migrate
```

A non-zero exit there (a failed migration, schema drift) is what blocks the rest of the stack from starting.

### Making changes

- **Backend (FastAPI):** Edit files under `backend/`. The API container mounts the source directory and reloads on changes.
- **Frontend (React):** Edit files under `frontend/`. The `frontend` Docker service runs Vite, which provides hot module replacement automatically — edits to `frontend/src/` reload in the browser within a second.
- **Migrations:** Add new Alembic migrations under `backend/alembic/versions/`. Run them with `make migrate`, which reruns the one-shot `migrate` service to apply `alembic upgrade heads` (plural, because an installed overlay adds its own head; this repository keeps one).

### Running tests

Use the [verification matrix](../AGENTS.md#commands-and-verification) for every change, including configuration and docs. Record the commands and results in the PR and explain each relevant skip.

**Backend:**

```bash
make check-api   # Check API and database mounts and ports before a filtered run
make test   # Full test suite (wraps the writable uv environment below)

# The API runs as appuser and mounts /tmp with noexec. Keep executable test
# fixtures in the writable test environment. Run from the read-only backend
# mount so the tests can find sibling directories in the checkout.
docker compose exec --user appuser --workdir /app/backend api env \
  -u PROMETHEUS_MULTIPROC_DIR -u prometheus_multiproc_dir \
  PYTHONPATH=/app/backend PYTHONPYCACHEPREFIX=/app/staging/geolens-api-test-venv/pycache \
  UV_CACHE_DIR=/app/staging/uv-cache \
  UV_PROJECT_ENVIRONMENT=/app/staging/geolens-api-test-venv TMPDIR=/app/staging/geolens-api-test-venv \
  uv run pytest -o cache_dir=/app/staging/.pytest_cache -v -k "<pattern>"
docker compose exec --user appuser --workdir /app/backend api env \
  -u PROMETHEUS_MULTIPROC_DIR -u prometheus_multiproc_dir \
  PYTHONPATH=/app/backend PYTHONPYCACHEPREFIX=/app/staging/geolens-api-test-venv/pycache \
  UV_CACHE_DIR=/app/staging/uv-cache \
  UV_PROJECT_ENVIRONMENT=/app/staging/geolens-api-test-venv TMPDIR=/app/staging/geolens-api-test-venv \
  uv run pytest -o cache_dir=/app/staging/.pytest_cache tests/test_auth.py
```

For any change under `backend/`, also run `make backend-gates` on the host. It runs the structural tests for access control, URL fetching, locking and module layering, which need uv but no database.

In a linked worktree without a local `.env`, `make env-test`, `make check-test-db` and `make cli-test` use the primary checkout’s `.env` if available. Set `DEV_STACK_ROOT` to select a stack explicitly. The generated `.env.test` stays in the worktree. Move it aside before switching stacks.

If you edit `.env.test`, use shell assignments. The database check resolves `$NAME` and `${NAME}` from earlier assignments or the exported environment. Single quotes keep dollar signs literal. The check rejects commands and complex shell expansions.

The export tests behind PgBouncer skip, in CI too, unless `GEOLENS_TEST_PGBOUNCER_PORT` names the port of a PgBouncer 1.20 or later in transaction mode in front of the test server. The tests replace only the port, so PgBouncer must answer on `POSTGRES_HOST` and accept the same login and password. Each test session creates its own database, so forward any name with `* = host=<host> port=<port>` under `[databases]`. Set `default_pool_size = 1`, so that anything an export leaves on a connection shows. Run them on the host, which needs `ogr2ogr`, rather than in the API container, where `POSTGRES_HOST` is the `db` service:

```bash
(cd backend && set -a && source ../.env.test && set +a && GEOLENS_TEST_PGBOUNCER_PORT=6432 uv run pytest tests/test_export_reader_role.py -k PgBouncer)
```

Backend tests live under `backend/tests/` as a flat directory of `test_*.py` files (no `unit/` or `api/` subdirectories). Coverage thresholds are configured in `backend/pyproject.toml`.

**Frontend:**

```bash
docker compose exec frontend npm test
docker compose exec frontend npm run test -- --watch  # Watch mode
```

**End-to-end (Playwright):**

Run these commands in the repository root after `make dev-init`. On Linux, use `npx playwright install --with-deps chromium` if the host lacks Chromium’s system libraries.

```bash
npm ci
npx playwright install chromium
make check-stack
make smoke
```

`make check-stack` prints the checkout and Git commit, then checks the live bind mounts and published ports. `make smoke` repeats the check and runs `npm run e2e:smoke:core` with the selected stack’s credentials. It reads `.env` without executing it. Exported values take precedence. Keep the generated credentials out of shell history and logs.

In a linked worktree, verify the checkout first, then run `E2E_ALLOW_WORKTREE=1 make smoke`. To share a stack or run Vite separately, follow the [worktree instructions](../AGENTS.md#worktrees). A version number alone cannot distinguish checkouts.

CI runs the core group for PRs that touch the stack and the full browser suite nightly. Run the relevant extra groups locally before requesting review. Changes to accessibility, the public viewer, the demo seed or record detail also require the audit group.

```bash
make smoke SMOKE=builder   # Builder and styling
make smoke SMOKE=fixtures  # Upload and non-spatial data
make smoke SMOKE=audit     # Accessibility, public viewer, demo seed and record detail
make e2e                   # Full suite
```

Record-detail cases in `make smoke SMOKE=audit` and `make e2e` need targets from the selected site. Set `E2E_QA_TARGETS_PATH` to a local JSON file or use `e2e/fixtures/qa-targets.json`. Without targets, Playwright reports the record-detail audit as skipped. Use the actual ID and title of a visible record. The other supported keys are `raster_dataset`, `vrt_dataset` and `collection`. Omit `baseUrl` to use the browser target printed by the launcher. A conflicting origin stops the run.

```json
{"targets":{"vector_dataset":{"id":"<dataset ID>","title":"<dataset title>"}}}
```

The showcase specs in the audit group need a stack seeded with `scripts/seed-showcase.py`. Run them with `E2E_SHOWCASE_SEEDED=1 make smoke SMOKE=audit`.

### Isolated worktree setup

Start in a fresh worktree. Pick an unused Compose project name and free ports. The installer preserves an existing database password and refuses a blank one in an existing `.env`. Generate it when you prepare the file. This command refuses to overwrite an existing file.

```bash
python3 - <<'PY'
from pathlib import Path
import os, re, secrets

os.umask(0o077)
text = Path(".env.example").read_text()
for key, value in {
    "POSTGRES_PASSWORD": secrets.token_hex(32),
    "DB_PORT": "35431",
    "API_PORT": "35432",
    "FRONTEND_PORT": "35433",
}.items():
    text, count = re.subn(f"(?m)^{key}=.*$", f"{key}={value}", text)
    assert count == 1
with Path(".env").open("x") as file:
    file.write(text + "\nCOMPOSE_PROJECT_NAME=geolens_worktree_a\n")
PY
make dev-init
make check-stack check-test-db
```

Install the [browser test dependencies](#running-tests) in this checkout, then run `E2E_ALLOW_WORKTREE=1 make smoke`. The database check compares the mount and connection settings. [Run a database-backed test](../AGENTS.md#commands-and-verification) to verify login.

## Code Style

Code style is enforced by linters and formatters. Run them before submitting a PR:

- **Backend:** `ruff check` and `ruff format` (configured in `pyproject.toml`)
- **Frontend:** ESLint (configured in `frontend/eslint.config.js`)
- **All user-facing strings** must be added to all 5 locale files (en, fr, es, de, zh) under `frontend/src/i18n/locales/`

Check both before committing:

```bash
# Backend (host; ruff is a dev-only dependency the api container doesn't install)
cd backend && uv run ruff check . && uv run ruff format --check .

# Frontend
docker compose exec frontend npx eslint src/
docker compose exec frontend npm run typecheck
docker compose exec frontend npm run knip   # unused files, exports and dependencies
```

## Commit Messages

We use [Conventional Commits](https://www.conventionalcommits.org/):

```
feat: add bbox spatial filter to catalog search
fix: correct CRS reprojection for EPSG:4326 exports
docs: update install guide with MinIO configuration
test: add unit tests for tile token validation
chore: bump vite to the latest minor
refactor: extract tile URL builder into shared utility
```

Keep the subject line under 72 characters. Use the body for additional context when needed.

## Licensing of contributions

GeoLens is licensed under Apache-2.0. Under section 5 of the license, anything you submit for inclusion is licensed under the same terms unless you say otherwise. Only submit work you have the right to contribute. No sign-off or contributor agreement is needed.

## Pull Requests

1. Create a feature branch from `main`:
   ```bash
   git checkout -b feat/my-feature
   ```
2. Make your changes, commit with conventional commit messages.
3. Push your branch and open a pull request against `main`.
4. Fill out the PR description -- explain what changed and why.
5. Ensure CI checks pass (linting, tests, build).

CI OK requires the [dependency audit](workflows/dep-audit.yml) and the [frontend license check](workflows/ci.yml) on every PR, including docs-only changes. An unavailable advisory service blocks the check. The weekly audit runs separately.

Path filters can skip unrelated jobs on a PR. In the merge queue, every job that feeds CI OK must succeed. Backend and CLI integration tests set `GEOLENS_REQUIRE_TEST_DB=1` so a database setup error fails the job. Each backend shard reports its results in the run summary.

If a PR template exists at `.github/PULL_REQUEST_TEMPLATE.md`, your PR description will be pre-populated with the template.

### PR guidelines

- Keep PRs focused -- one feature or fix per PR.
- Include tests for new functionality.
- Update documentation if your change affects user-facing behavior.
- Add locale strings to all 5 language files if you introduce new UI text.

### Advisory reviews

When enabled, automatic and label reviews share one $5 attempt per PR head.
To review a fork or draft, someone with write access can add the `claude-review`
label. To retry the same head, including after budget exhaustion, post
`/claude-review <full-head-sha> <reason>` in a new comment and add the label
yourself. Check the run summary for skips. The workflow skips incomplete
patches, paths over 512 characters, lines over 1,800 bytes and diffs over
32 pages. A review must account for every page before it can publish findings
or a clean verdict. Advisory reviews never count as independent approval.

### Independent review pilot

Keep the existing merge checks. The [replay workflow](workflows/review-evidence.yml)
is optional and runs at enqueue and on the proposed merge group. Do not make it
a required check. The enqueue event runs on the default branch and the group
can change its own workflow.

An independent reviewer approves the current commit through GitHub and puts
this line first in the review body, using full SHAs.

```text
GeoLens review v1 base=<merge-base> head=<head> coderabbit=<checked-commit>
```

Approval covers the whole diff from the merge base. Use the head for
`coderabbit` if CodeRabbit succeeded there. If it succeeded on a previous
commit still in the PR, review the intervening changes and name that commit.
Only Dependabot PRs with a confirmed author exclusion may use
`coderabbit=dependabot-skip`. A new head needs a new approval.

The check run's `head_sha` must match the checked commit. GitHub must link
the check to this PR alone and report its current base. The linked PR's head
can be the checked commit or the current head. Replay fails if GitHub omits
the PR link, as it can for forks. A base change can require a fresh check.

Admins can set `REVIEWER_IDS` to comma-separated numeric GitHub user IDs of
independent reviewers and `CODERABBIT_APP_ID` to the verified app ID. The
script rejects the PR author and linked commit authors and committers.
With these values exported and `gh` authenticated, set `PR_NUMBER` and replay
the PR from a trusted checkout of `main`.

```sh
GITHUB_REPOSITORY=geolens-io/geolens python3 .github/review/evidence.py "$PR_NUMBER"
```

Set those repository variables and `REVIEW_EVIDENCE_ENABLED=true` for a trial.
Verify queue read access and the base-to-head chain on a real multi-PR group.
Incomplete reads fail, including queues over 100 entries and PRs over 250
commits. Clear the enable flag to stop the trial. Enforcement needs independent
review coverage and a trusted external check publisher that reports on both
the PR head and the merge group SHA.

## AI-assisted contributions

Code written with AI tools is welcome from anyone, and it gets the same review as any other change.

Whoever opens a pull request is responsible for it, however it was written:

- You have read the change and can explain what it does and why.
- You ran the checks it needs ([Running tests](#running-tests), the [verification matrix](../AGENTS.md#commands-and-verification)) and read the results yourself.
- Your description and review replies are accurate about what the change does.

## Project Structure

[ARCHITECTURE.md](ARCHITECTURE.md) covers the runtime layout, extension points and a "where do I change X?" map. `AGENTS.md` at the repository root lists the top-level directories.

Most backend domain modules under `backend/app/modules/<domain>/` follow a consistent pattern:

| File | Purpose |
|---|---|
| `router.py` | FastAPI route handlers |
| `service.py` | Business logic (called by the router) |
| `schemas.py` | Pydantic request/response models |
| `models.py` | SQLAlchemy ORM models |

Larger domains (`catalog/datasets/`, `catalog/maps/`, `catalog/search/`) split the
service layer into multiple `service_*.py` modules behind a stable facade and
add architecture-guard tests in `backend/tests/test_layering.py` that prevent
direct imports of split internals from outside the domain.

## First Contribution

Look for an issue labeled [**good first issue**](https://github.com/geolens-io/geolens/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).
If the list is empty, you can add a component test without running Docker.
For example, check that removing a [saved search](../frontend/src/components/search/SavedSearches.tsx)
leaves the current filters alone, or that pressing Enter on a [report entry with details](../frontend/src/components/report/ReportEntryList.tsx)
reveals them. Check for existing tests before picking a case.

Run these related tests from the repository root.

```sh
cd frontend
npm ci
npx vitest run src/components/search/hooks/__tests__/use-saved-searches.test.ts src/components/report/__tests__/ReportProblemWizard.test.tsx
```

Add a test beside the component. From `frontend/`, run `npx vitest run <path-to-your-test>`.
Check that the test fails if you break the behavior.

If you're unsure where to start, open an issue describing what you'd like to work on and we'll point you in the right direction.

## Pick freely or coordinate first

Beyond good first issues, pick up any self-contained bug fix, docs change or test without asking. A comment saying you're on it helps others avoid duplicate work.

For the following, open an issue or comment on the existing one and wait for a maintainer to agree before you write code:

- A change to the extension Protocols or registry contracts ([Product](../AGENTS.md#product)).
- A migration that drops or renames a column or table, narrows a column, or could lose existing data ([Code Review Rules](../AGENTS.md#code-review-rules)).
- A change that breaks callers of the REST API, the map or dashboard JSON that clients write, stable publish manifest versions, or CLI commands and flags, and any change to what the OGC API, STAC, DCAT or tile endpoints return other than a fix that brings them closer to their specification ([Product](../AGENTS.md#product)).
- A new outbound call, which needs an opt-in (an admin setting, or an explicit user action) and a row in [EGRESS.md](../EGRESS.md), or a wider default CSP ([Product](../AGENTS.md#product)).
- Access control, SSRF and GDAL handling, or credentials ([Security](../AGENTS.md#security), Rules 1 to 3). If the change fixes a vulnerability, report it privately as described below instead of opening an issue.
- A new dependency ([Third-party material](../AGENTS.md#third-party-material)).
- Any issue labeled `needs-design`.

One thing isn't open for discussion: an existing open feature never moves behind an edition, license or availability check, and the standards endpoints are never gated ([Product](../AGENTS.md#product)).

## Reporting Security Issues

Do not open a public issue for a vulnerability. Follow the process in our [Security Policy](SECURITY.md).

## Reporting Issues

For non-security bugs, feature requests, and questions, open an issue in the [GeoLens repo](https://github.com/geolens-io/geolens/issues). Include:

- GeoLens version (find in admin overview or the `version` field of `curl -s http://localhost:8001/health`)
- Reproduction steps
- Expected vs. actual behavior
- Logs (`docker compose logs api worker | tail -200`)

Search existing issues before opening a new one. For documentation bugs, open an issue here with the `documentation` label.

## Questions?

Open a [discussion](https://github.com/geolens-io/geolens/discussions) or file an issue. We're happy to help.
