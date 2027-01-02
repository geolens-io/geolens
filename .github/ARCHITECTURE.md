# GeoLens Architecture

A map of how GeoLens fits together — the runtime pieces, how a request and an upload
flow through them, and **where to make the most common changes**. For the per-module file
pattern and dev setup, see [`CONTRIBUTING.md`](CONTRIBUTING.md).

This document describes things that rarely change. If you find it out of date, a PR
fixing it is a great first contribution.

---

## Runtime topology

GeoLens runs as a small set of Docker services (`docker-compose.yml`):

```mermaid
flowchart TD
    U[Browser / API client / QGIS] --> FE
    FE[frontend<br/>SPA + /api proxy<br/>Vite dev · static build prod] --> API
    FE -->|raster tiles| TT
    API[api<br/>FastAPI / uvicorn] --> DB[(db<br/>PostgreSQL + PostGIS<br/>pgvector · pg_trgm)]
    API -->|enqueue jobs| DB
    API -->|object I/O| OBJ[(storage<br/>MinIO / Azurite / local)]
    API -->|cache| KV[(valkey<br/>Redis-compatible)]
    WK[worker<br/>procrastinate task queue] -->|polls jobs| DB
    WK -->|ogr2ogr ingest| DB
    WK --> OBJ
    TT[titiler<br/>COG raster tiles] --> OBJ
    MIG[migrate<br/>alembic upgrade heads<br/>runs once, then exits] --> DB
```

| Service | Role |
|---|---|
| **db** | PostgreSQL with **PostGIS** (spatial), **pgvector** (semantic search), **pg_trgm** (full-text). Also the task queue backend. |
| **api** | FastAPI app (`backend/app`). Synchronous request/response. |
| **worker** | `backend/app/worker.py` — a [procrastinate](https://procrastinate.readthedocs.io) worker. There is **no separate broker**: jobs live in Postgres. Handles ingest, embeddings, exports and periodic sweeps. |
| **titiler** | Renders raster (COG) tiles; proxied to the browser under `/api`. |
| **frontend** | Serves the React SPA and proxies `/api` to **api** (Vite in dev, static build behind a proxy in prod). |
| **migrate** | Runs Alembic migrations on boot, then exits. |
| **valkey** | Redis-compatible cache (tiles, hot config). |
| **minio / azurite** | Dev object storage (S3 / Azure Blob). Prod points at real buckets via the storage abstraction. |
| **backup** | Default-on `pg_dump` + object-store backup (cron-driven; pull-able `geolens-backup` image). See `RUNBOOK.md`. |

The app version, runtime flags, and DB session live in `backend/app/core/`. The FastAPI
app factory, root router, middleware, and lifespan are in `backend/app/api/`.

---

## Backend layout (by responsibility)

`backend/app/` is organized by **what code does**, not by layer:

| Package | Owns |
|---|---|
| `api/` | App factory (`main.py`), root router (`router.py`), middleware, lifespan startup/shutdown. |
| `core/` | Runtime flags (`edition.py`, availability guards), persistent config, permissions, DB engine/session (`core/db/`), runtime helpers. |
| `modules/` | Domain areas: **`catalog`** (datasets, records, maps, layers, stories, widgets (dashboards), search, collections, sources, validation, features — the big one), `auth`, `admin`, `audit`, `settings`, `embed_tokens`, `quota`, `tenancy`. |
| `standards/` | **OGC API** Features/Records (`ogc/`), `stac/`, `dcat/` + `dcat_us/` + `geodcat_ap/`. **Hard-free — never gate these.** |
| `processing/` | Pipelines: `ingest/` (ogr2ogr), `raster/` (COG/VRT), `tiles/` (vector tiles + token signing), `vector/` (quicklooks), `export/`, `embeddings/` (pgvector), `ai/` (chat, metadata gen). |
| `platform/` | Cross-cutting services: `extensions/` (runtime extension seams), `storage/`, `cache/`, `jobs/`, `sandbox/` (safe SQL), `config_ops/`, `notifications/`, `assets/`, `audit.py`. |
| `observability/` | Logging, metrics, health checks. |

Each domain module follows a stable pattern — `router.py` → `service.py` → `schemas.py`
→ `models.py`. Large domains split the service behind a facade; `backend/tests/test_layering.py`
**guards against importing split internals across domains**, so import from the facade.

---

## How a request flows

**Read / write (synchronous):**
`client → frontend (/api proxy) → FastAPI app → middleware (auth) → root router → modules/<domain>/router.py → service.py → SQLAlchemy → PostGIS`.

Auth is resolved in this order: **`X-Api-Key` header → `?api_key=` query param → JWT Bearer → anonymous**. (The query-param fallback is excluded from OGC/Features reserved params. It is deprecated as of #821 — a key in the URL lands in access and proxy logs — and is kept only for clients that cannot send headers, e.g. XYZ tile URLs in desktop GIS tools.)

The last arrow is narrower than it looks: **anonymous** means *no credential was presented*, not *the presented credential failed*. A credential that cannot be resolved — expired, revoked, mistyped — gets `401` from `get_optional_user`, so an anonymous-capable handler never downgrades a broken credential into a smaller successful answer (#1518). The one sanctioned way out is `get_optional_user_fail_open`, whose users are allowlisted in `backend/tests/test_optional_auth_failure_mode_1518.py`.

**Search** (`modules/catalog/search/`) combines full-text (`pg_trgm`) and semantic
(`pgvector`) ranking **in a single PostGIS query**, so results can be ranked by meaning
*inside* a spatial window.

**Standards** (`standards/{ogc,stac,dcat}`) expose the same catalog as OGC API
Features/Records, STAC, and DCAT.

## How an upload flows (asynchronous)

```
upload → processing/ingest/router.py (validates, stages file, checks the storage quota)
commit → checks the dataset quota, enqueues a procrastinate job (row in Postgres)
       → worker.py picks it up → ogr2ogr pipeline → writes features to PostGIS,
         creates catalog Records, generates embeddings + a quicklook
```

The HTTP request returns immediately; the heavy work happens in the **worker**. The
upload request does an early storage-quota check so an over-quota upload fails fast.
The dataset-count cap is checked at the commit instead, because an upload may replace
an existing dataset through a publish manifest. The authoritative check runs in the
worker: `reserve_dataset_slot` and `reserve_storage_bytes` in
`modules/quota/service.py` take a per-user advisory lock inside the transaction that
creates the record, then recount usage. Concurrent imports by one user serialize on
that lock, so they can't all pass the early checks and overshoot the cap.

---

## Extension Points

GeoLens is Apache-2.0 and fully self-hostable. Runtime extension points live in
`backend/app/platform/extensions/` as `Protocol` interfaces, with default
implementations in `extensions/defaults.py`.

**Rule for contributors:** never move an existing open feature behind a runtime
availability gate, and never gate the standards (`standards/`). New optional
runtime behavior should extend a Protocol instead of adding scattered feature
branches to core code.

---

## Frontend (React + Vite)

`frontend/src/` — React 19, Vite, TanStack Query (server state), Zustand (`stores/`,
client state), `@vis.gl/react-maplibre` v8 + `maplibre-gl`
v6, Tailwind, and shadcn/ui primitives in `components/ui/`.

- **Auth session:** the access token lives in memory only. The `geolens-auth` entry in
  localStorage holds just the session id and the user. On reload, `lib/session-sync.ts`
  gets a new token from the httpOnly refresh cookie. Tabs tell each other about sign-in and
  sign-out over a `BroadcastChannel` (`lib/auth-channel.ts`), and those messages carry only
  the session id. A session on an API that the cookie can't reach keeps its refresh token
  in memory too, so a reload ends it.

- **API access:** `api/client.ts` `apiFetch()` wraps fetch + auth; one file per domain in `api/`.
- **Routes:** `pages/` (admin sub-pages in `pages/admin/`).
- **Map builder:** `components/builder/` + `src/builder/` + `lib/builder/`.
- **Public viewer:** `components/viewer/`. **Map plugins/widgets:** `components/map-plugins/`.
- **i18n:** new user-facing strings must be added to **all 5 locales** in
  `i18n/locales/` (`en`/`fr`/`es`/`de`/`zh`) or the CI "Locale parity" check fails.

---

## Where do I change X?

| I want to… | Start here |
|---|---|
| Add / modify an API endpoint | `backend/app/modules/<domain>/router.py` (+ `service.py`); wire it in `backend/app/api/router.py` |
| Support a new ingest format | `backend/app/processing/ingest/` (ogr2ogr pipeline) |
| Change raster / COG / VRT handling | `backend/app/processing/raster/` (+ the **titiler** service) |
| Adjust an OGC / STAC / DCAT output | `backend/app/standards/{ogc,stac,dcat}/` — *never gate these* |
| Change search ranking or filters | `backend/app/modules/catalog/search/` |
| Add a map-builder layer type or style control | `frontend/src/components/builder/` (+ `src/builder/`, `lib/builder/`) |
| Add a map plugin / toolbar widget | `frontend/src/components/map-plugins/` |
| Touch the public map viewer | `frontend/src/components/viewer/` |
| Add an admin setting | `backend/app/modules/settings/` + `frontend/src/components/admin/settings/` |
| Add optional runtime behavior | Extend a Protocol in `backend/app/platform/extensions/`; keep core behavior in default implementations |
| Change what a dataset records about its source | `backend/app/platform/dataset_origin.py`, the only writer of the source binding (`origin_uri`, `origin_ref`) |
| Add a DB column or table | New migration in `backend/alembic/versions/` + the domain's `models.py`; apply with `alembic upgrade heads` |
| Add UI text | The component + **all 5** `frontend/src/i18n/locales/` files |

---

## Gotchas worth knowing early

- **Migrations use `heads` (plural):** `alembic upgrade heads`, because an installed overlay adds its own head. This repository keeps one. Baseline is squashed (`0001_baseline` + `0002_procrastinate`).
- **Trailing slashes matter:** the app runs with `redirect_slashes=False`; some routes 404 on a trailing slash.
- **Don't import split service internals across domains** — go through the domain facade (enforced by `test_layering.py`).
- **Locale parity is a CI gate** — a new `t()` key needs all 5 locale files, not just a `defaultValue`.
- **The worker is Postgres-backed** (procrastinate) — no Redis/RabbitMQ broker to run.
- **Tests run in the container:** `make test` for the backend (a bare `docker compose exec api pytest` fails against the container's read-only uv cache — CONTRIBUTING.md has the filtered-run recipe) / `docker compose exec frontend npm test`. E2E (Playwright): `e2e:smoke:core` gates PRs that touch the stack; the full matrix runs nightly (see CONTRIBUTING.md's End-to-end section).
