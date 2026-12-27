# Scripts

Utility scripts for GeoLens administration and data seeding.

## Seed scripts

### `seed-showcase.py`

Builds the seven showcase hero maps from public, openly licensed data against a
running stack — Restless Earth (quakes + volcanic eruptions + plate boundaries
over ETOPO global relief), Manhattan (3D skyline by construction era + the MTA
subway), The Matterhorn (3D lidar terrain), Hurricane Alley (major Atlantic
storms since 1950 from HURDAT2), Everything That Fell From the Sky (clustered
meteorite falls), New York From Orbit (Sentinel-2 COGs by reference), and
Hurricane Exposure (the Category 3+ storm legs buffered, intersected with the
Atlantic basin regions and dissolved per region, all through the analysis API,
so each derived dataset carries a real provenance chain) — plus catalog-only
AI-demo datasets, the "Restless Planet" / "Human World" collections, and a
private embed-token demo. The three global maps (Restless Earth, Everything
That Fell From the Sky, Hurricane Alley) are put on the globe projection; the
regional maps stay Mercator. The authoritative map list, data sources, and the
API gotchas each builder encodes live in the script's module docstring.

```bash
pip install httpx

# Build the full showcase (terrain, Sentinel-2 and the ETOPO relief download
# are all ON by default; use the --no-* flags to trim seed time)
python scripts/seed-showcase.py \
  --username "${GEOLENS_ADMIN_USERNAME:-admin}" \
  --password "$GEOLENS_ADMIN_PASSWORD"

# Upgrade an instance seeded with the first-generation showcase: delete the
# retired maps/datasets first, then build the new set
python scripts/seed-showcase.py \
  --username "${GEOLENS_ADMIN_USERNAME:-admin}" \
  --password "$GEOLENS_ADMIN_PASSWORD" \
  --prune

# Build just one showcase item
python scripts/seed-showcase.py \
  --username "${GEOLENS_ADMIN_USERNAME:-admin}" \
  --password "$GEOLENS_ADMIN_PASSWORD" \
  --only hurricanes

# Swap a fresh USGS 30-day feed into the earthquake dataset (in place), then exit.
# Run every week or two so "last 30 days" stays honest on a long-lived instance.
python scripts/seed-showcase.py \
  --username "${GEOLENS_ADMIN_USERNAME:-admin}" \
  --password "$GEOLENS_ADMIN_PASSWORD" \
  --refresh-quakes

# Add (or update in place) the hurricane story and the earthquake dashboard map
# on an instance that already has the hurricane and earthquake maps and their
# datasets, then exit. A full seed creates both too.
python scripts/seed-showcase.py \
  --username "${GEOLENS_ADMIN_USERNAME:-admin}" \
  --password "$GEOLENS_ADMIN_PASSWORD" \
  --story-and-dashboard
```

Run `python scripts/seed-showcase.py --help` for the flags and their defaults.

On an install where `install.sh` generated the admin password, the admin account is
refused (403 `password_change_required`) until it chooses a new password. Sign
in to the web app once and change it, then pass the new password here; `.env`
keeps the generated one, so update `GEOLENS_ADMIN_PASSWORD` there too if you
read it from `.env`.

Requires internet access to the upstream open-data sources (NYC Open Data, MTA
via data.ny.gov, USDA ERS, USGS, NOAA NHC/NCEI, NASA, Natural Earth,
OpenStreetMap, swisstopo, Element84 Earth Search). Maps are skipped if they
already exist (`--force` recreates them); builders are isolated, so one
unreachable upstream fails only its own map. Downloads retry connect errors
and timeouts twice with backoff, and a builder that still fails prints its
`--only` rerun command. At the end of a successful seed, if AI is enabled and an OpenAI-compatible
embedding key (`OPENAI_API_KEY`) is configured, and Semantic Search was never
set, the seed runs the embedding backfill and then turns Semantic Search on, so
the natural-language examples return results; otherwise it prints why search
stays off. It never reads or writes a key, and `--no-semantic` skips it. Two passes run after the builders
and cover whatever showcase content is present, so an instance seeded by an
older revision picks them up: catalog metadata (license + keywords) and the
globe projection. Map thumbnails/OG images are a separate post-step (headless
browser capture + `PUT /maps/{id}/thumbnail/`).

`hurricane-exposure` is the one item that runs server-side analysis rather than
uploads: it materializes three derived datasets (buffer → intersect →
dissolve), each an async job, so it is slower than the other vector items and
needs the `upload` and `export` capabilities on the seeding account.

## Shell scripts

| Script | Purpose |
|--------|---------|
| `install.sh` | First-run installer (see below) |
| `upgrade.sh` | One-command upgrade for a prebuilt-image install: pre-upgrade backup, migrate, restart, and a printed rollback recipe (`RUNBOOK.md` §10) |
| `preflight-env.sh` | Refuse a `.env` line Compose cannot load, then validate the boot-required settings (JWT secret, admin creds, encryption key shape) as Compose will resolve them, shell environment first and then `.env`, via `make preflight` / `make dev` |
| `check-env.sh` | Probe the running stack's env, DB connectivity, and GDAL via `make doctor` (requires the stack up) |
| `check-demo-config.sh` | Read-only check that the public demo's rendered Compose config and API container have `LANDING_FIRST=false`, no `landing_first` DB override exists, and the effective public value is `false` |
| `init-db.sh` | Initialize the PostGIS database schema (mounted into the db container's init) |
| `init-test-db.sh` | Initialize a host-accessible `geolens_test` database (extensions, schemas, roles) for local `psql` debugging. Not used by CI. CI and pytest each bootstrap their own test databases. |
| `backup-entrypoint.sh` | Scheduled `pg_dump` backups with retention + optional S3 upload (the default Docker Compose backup service) |
| `restore.sh` | Restore a database backup |
| `audit_retention.sh` | Apply a retention window to `catalog.audit_logs`: export the window through the API, verify the archive, then delete exactly those rows (`RUNBOOK.md` §8) |
| `run-baseline.sh` | Run performance baselines |
| `analyze-query-plans.sh` | Analyze slow query plans |
| `cleanup-test-pollution.sql` | Remove leftover test data (manual `psql`) |

Run the demo-specific guard from the checkout on the demo host after recreating
the API container. It inspects the rendered Compose value, running container,
and bundled database, then checks the value exposed by the public auth
configuration endpoint:

```bash
sh scripts/check-demo-config.sh
```

The command is read-only and intentionally fails when any DB override remains,
even a stored `false`: the demo's catalog-first behavior is owned by its
environment configuration, and an old override can silently take precedence
later. If it fails, reset **Login as Landing Page** in Admin → Settings → Auth,
set `LANDING_FIRST=false` in the demo deployment environment, recreate
the API service, and run the check again. Do not turn on `ENV_ONLY_CONFIG` as a
shortcut; that changes the configuration contract for every setting.

## Build & release glue

Wired into the `Makefile` / `package.json`, not run by operators directly:

| Script | Purpose |
|--------|---------|
| `flatten_openapi_defs.py` | Post-process `backend/openapi.json` for the SDK generators. Runs stdlib-only via `uv run --no-project` outside the backend venv (`make sdks`) |
| `sync_sdk_versions.py` | Sync the generated SDK package versions (`make sdks`) |
| `check-readme-locales.mjs` | Verify the README locale stubs stay in sync (`npm run check:readme-locales`) |
| `check_public_surface.py` | Scan tracked public source surfaces for launch-sensitive wording (`make public-surface-check` / `npm run check:public-surface`) |
| `public_surface_gate.json` | Configure scan boundaries, forbidden pattern IDs, and exact allowlist entries |
| `check_deployed_surface.py` | Check live marketing/docs pages after deploy (`make deployed-surface-check` / `npm run check:deployed-surface`) |
| `deployed_surface_gate.json` | Configure deployed page URLs plus required and forbidden assertion IDs |
| `previous-release-compat.sh` | Boot a published release's api and worker (default: the newest release and the newest of the minor line before it), upgrade the schema to this tree's heads under them, then read a dataset, ingest one and list datasets. CI's Previous-Release Compatibility job; run it locally before tagging (needs docker, uv and free ports, and pulls the release images) |
| `bump_version.py` | Rewrite every version site in one pass (`make bump VERSION=X.Y.Z`) |
| `check_version_coherence.py` | Assert every version site and the CHANGELOG headers agree (`make version-check`) |
| `check_docs_contract.py` | Validate `docs-contract.json` against the repo and scan public READMEs for its forbidden wording (CI) |
| `check_env_doc_drift.py` | Keep Settings, Compose, the installer and `.env.example` aligned (`make env-doc-check`) |
| `check_suppressed_alerts.py` | Dismiss open CodeQL alerts that are suppressed in source and fail if a dismissal fails (CodeQL workflow) |
| `check-readme-assets.mjs` | Pin the size of every committed README image in `.github/assets/` (`npm run check:readme-assets`) |
| `ci_backend_shards.py` | List the files in one backend shard. Pass all four JUnit reports from each of several successful merge groups to `--timings` to refresh `ci_backend_timings.json` with median file durations. |
| `fix_sdk_anonymous_client.py` | Widen the generated Python SDK's client type for operations that allow anonymous access (`make sdks`) |
| `fix_sdk_optional_body.py` | Fix the generated Python SDK's handling of an omitted optional request body (`make sdks`) |
| `audit_python.py` | Check licenses and advisories against the same Python production export in the dependency workflow |
| `check_prod_compose.py` | Check the active services and security settings in each rendered production Compose profile |
| `js-audit-gate.mjs` | `npm audit` gate that fails on high or critical advisories outside a dated allowlist (dep-audit workflow) |

Allowlist entries in `public_surface_gate.json` must name an exact path, pattern ID, match, and rationale. Wildcard allowlist paths and stale entries fail the gate.

Run `make deployed-surface-check` after a marketing or docs deploy that affects
install, OGC, backup, or self-hosted provider copy. The command fetches
`https://getgeolens.com/` and selected `https://docs.getgeolens.com/` pages,
then reports any missing required copy or stale deployed copy.

## Other helpers

| Script | Purpose |
|--------|---------|
| `benchmark-shard-capacity.py` | Benchmark how many tables one Postgres schema can hold before relcache, autovacuum and `pg_dump` times degrade, and write a findings report; run by hand (see its docstring) |
| `env-value.sh` | Print one key from a `.env` file without sourcing it, for `RUNBOOK.md` snippets |
| `minio-setup.sh` | Create the `geolens` bucket on the cloud-dev MinIO (run by the Compose `minio-setup` service) |
| `backfill-map-thumbnails.mjs` | Open each map that has no thumbnail in a real browser so the builder captures one |
| `seed_showcase_cambridge.py` | The City of Cambridge section of the showcase seed, imported by `seed-showcase.py` |
| `cambridge_trees_webmap.json` | Web map used by the Cambridge section of the showcase seed |
| `showcase-121-state.py` | Save and restore the editable showcase state without replacing the database |
| `prepare-showcase-canopy.sh` | Download and package the NYC tree canopy change data for the showcase |
| `prepare-showcase-tiles3d.py` | Package four central Amsterdam 3DBAG tiles as the showcase's 3D Tiles archive |
| `login-globe-land-mask.py` | Generate the land mask for the sign-in globe's dot lattice (`frontend/src/lib/login-globe.ts`) |

### `install.sh`

First-run installer for a self-hosted GeoLens stack. Verifies prerequisites
(`git`, `docker`, Docker Compose v2), generates a `JWT_SECRET_KEY` (via
`openssl rand -hex 32`, with `/dev/urandom` fallback), seeds admin
credentials in `.env`, checks the configured `DB_PORT` / `API_PORT` /
`FRONTEND_PORT` are free, and runs `docker compose up -d`.

```bash
# From inside a checkout
bash scripts/install.sh

# Or have the script clone for you
GEOLENS_INSTALL_DIR=geolens bash <(curl -fsSL https://raw.githubusercontent.com/geolens-io/geolens/main/scripts/install.sh)

# Non-interactive: env vars override the prompts
GEOLENS_ADMIN_USERNAME=admin \
GEOLENS_ADMIN_PASSWORD="$(openssl rand -base64 24)" \
bash scripts/install.sh
```

`--help` lists the options. An unknown option stops the installer with exit code
2 before it changes anything.

| Variable | Purpose |
|----------|---------|
| `GEOLENS_REPO_URL` | Clone or fetch releases from a mirror. The default is `https://github.com/geolens-io/geolens.git`. |
| `GEOLENS_INSTALL_DIR` | Directory to clone into when not already in a checkout (default: `geolens`) |
| `GEOLENS_REF` | Install a specific ref instead of the latest release tag: a tag (e.g. `v1.2.0`) or a branch (e.g. `main`). Tags are checked out by their fully-qualified `refs/tags/` ref so a same-named branch cannot shadow them. |
| `GEOLENS_ADMIN_USERNAME` | Skip the admin-username prompt with this value |
| `GEOLENS_ADMIN_PASSWORD` | Skip the admin-password prompt with this value |

For the official repository, the installer uses `curl` to look up GitHub's
latest published stable release. If the lookup fails, retry or set
`GEOLENS_REF` to a tag or branch you trust. A fresh install can build that
same checkout from source if the image pull fails.

For a fresh install from a mirror without `GEOLENS_REF`, the installer
selects the highest stable top-level `vX.Y.Z` tag. Mirror only tags you
trust. If the mirror has no stable tags, the installer builds its default
branch from source.

Before upgrading a prebuilt install, [save a recovery set](../UPGRADING.md#save-a-recovery-set).
On 1.37 and earlier, [stage the new helpers](../UPGRADING.md#stage-the-upgrade-helpers)
and run the staged upgrade script directly. The older installer can hand off
to a script that restarts writers after a failed migration. If that already
happened, [recover the original database](../RUNBOOK.md#if-an-older-script-made-the-failed-attempt)
before retrying.

For an external database, [confirm the backup and run the upgrade helper](../UPGRADING.md#upgrade-with-an-external-database)
directly. The installer can't pass `--external-db-backup-taken`.

For a bundled database, use the 1.38 installer and compatible helpers to
upgrade to the latest stable release from the install directory.

```bash
# Bundled database only, with the 1.38 installer and compatible helpers
bash scripts/install.sh --upgrade
```

The 1.38 installer can also offer an upgrade at the terminal. Unless you
accept or pass `--upgrade`, it keeps the version and Compose files saved
in `.env`. If the image pull fails, the installer stops.

With `--upgrade`, the installer stops if it can't find a stable release.
It also stops if a newer release is available but the installed helpers
are missing or incompatible. In that case,
[stage the upgrade helpers](../UPGRADING.md#stage-the-upgrade-helpers).

An open upgrade or a lock from an earlier run also stops the installer.
Follow [the recovery steps](../RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback)
before restarting.

The installer keeps existing `.env` values, including your
`JWT_SECRET_KEY`. Only missing or empty values are
populated, except `POSTGRES_PASSWORD`: it is generated only into a `.env` the
script creates from the template. In an existing `.env` it is read the way
Docker Compose reads it, with one difference: a reference to an unset variable
(`${NAME}`) is kept as written, where Compose substitutes an empty string. When
the value is empty the script stops and asks you to set it to the existing
database's password, or to a new value for a first install.

A `.env` the script creates is mode 600. Updating a value keeps the file's
existing mode, so an existing `.env` that is looser than 600 stays as it is.
