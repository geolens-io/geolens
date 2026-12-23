# Browser smoke checks with the Playwright MCP

Use this when you check the running app in a browser by hand, through the Playwright MCP server, rather than through `npm run e2e`.

## Before you start

Follow the [host setup](../../.github/CONTRIBUTING.md#running-tests) for Playwright. Run `make check-stack` from the test checkout. Compare the printed commit with the one you intend to test. The check compares the checkout paths to Docker’s running bind mounts and verifies the published database, API and frontend ports.

- Run `make migrate` in the selected stack checkout after a migration change.
- The API reloads by itself when `backend/app/` changes. The worker does not: run `docker compose restart worker`.
- The backend's Python packages are baked into the images. After a `backend/uv.lock` change, run `docker compose build migrate api worker` before `make migrate`, then `docker compose up -d --no-deps api worker`.
- The frontend container runs Vite on the bind-mounted `frontend/`, so source changes hot-reload. After a `package-lock.json` change, run `docker compose up -d --build --no-deps frontend`; without `--no-deps`, compose recreates the database too.
- Use the printed browser target for `/health`. It reports the product version, which multiple commits can share. Restart or rebuild stale processes even when the mounts match.

## Signing in

`make smoke-auth` signs the admin in through the real login form and writes the session to `playwright/.auth/smoke.json`. It reads `GEOLENS_ADMIN_USERNAME` and `GEOLENS_ADMIN_PASSWORD` from `.env`, so the password never passes through your context. The file holds the live refresh cookie, and the setup also writes `smoke.token.json` beside it with an access token, so never print either.

On a stack whose admin password `install.sh` generated, the first sign-in lands on `/change-password`, so `make smoke-auth` times out waiting for the catalog. Change the password in the web app first, set the new one as `GEOLENS_ADMIN_PASSWORD` in `.env`, then run `make smoke-auth`. `make dev-init` and CI never set `GEOLENS_ADMIN_PASSWORD_GENERATED`, so this only affects stacks built by running `scripts/install.sh` directly.

Start the Playwright MCP server with `--isolated --storage-state <absolute path to playwright/.auth/smoke.json>`, and every page opens signed in. The browser starts on the first browser tool call, so run `make smoke-auth` before that call. The app keeps its access token in memory and gets it back from the refresh cookie on every page load, which rotates the cookie. A page that lands on `/login`, or whose `geolens-auth` entry in `localStorage` has a null `sessionId`, is signed out. Run `make smoke-auth` before every browser start, not only after a sign-out: once the first browser has rotated the saved cookie, a browser started later from the same file presents the old cookie, and after a 30-second grace window (`REFRESH_ROTATION_GRACE_SECONDS`) the server revokes the whole session, including the one the open browser is using. After `make smoke-auth`, run `browser_close`, and the next browser call opens a browser with the new session.

Open the exact origin printed by the launcher. In a linked checkout with its own stack, run `E2E_ALLOW_WORKTREE=1 make smoke-auth`. For a local Vite server on port 5174 with a shared API, follow the [worktree instructions](../../AGENTS.md#worktrees) and run `DEV_STACK_ROOT=/path/to/stack E2E_VITE_PORT=5174 E2E_ALLOW_WORKTREE=1 make smoke-auth`.

To sign in through the form instead, copy the locators in `e2e/auth.setup.ts`. The password field is `#password`, since `getByLabel(/password/i)` also matches the show-password toggle.

The e2e suite keeps its own session in `playwright/.auth/user.json`, so the two don't collide. Signing out still revokes the smoke session, so test sign-out with a throwaway user (see Roles).

## Locators and scripts

Copy locators from the spec for the area you're checking (`e2e/<area>.spec.ts`), since those already match the UI's accessible names. `browser_run_code_unsafe` takes a function, `async (page) => { ... }`. Start it with `page.setDefaultTimeout(5000)` so a wrong locator fails fast. Several labels repeat on one page (`Create`, `Data`, `Save`), so pass `exact: true` or scope the locator to a region. The script runs without `require` or dynamic `import`, so it cannot read local files. Return only what you need to read; a script that returns page text or response bodies whole fills the context fast.

Leaving the builder or the story editor with unsaved edits raises a `beforeunload` prompt, and the next tool call reports a modal state. Answer it with `browser_handle_dialog` (`accept: true` to leave). A script that calls `page.reload()` or `page.goto()` on such a page stops at the same prompt.

## Calling the API during a smoke

To check the API from the shell, set `ORIGIN` to the exact `Browser target` printed by `make smoke-auth`. This example checks the saved session origin before sending the token and prints only the HTTP status. Run `make smoke-auth` and `browser_close` again when the token expires (15 minutes by default).

```bash
python3 - "${ORIGIN:?Set ORIGIN to the printed browser target}" <<'PY'
import http.client, json, re, sys
from pathlib import Path

origin = sys.argv[1]
auth = Path("playwright/.auth")
session = json.loads((auth / "smoke.json").read_text())
if not re.fullmatch(r"http://localhost:[0-9]+", origin) or origin not in {
    entry["origin"] for entry in session["origins"]
}:
    sys.exit("Use the origin of the saved smoke session.")
token = json.loads((auth / "smoke.token.json").read_text())["token"]
conn = http.client.HTTPConnection("localhost", int(origin.rsplit(":", 1)[1]), timeout=10)
conn.request("GET", "/api/maps/", headers={"Authorization": f"Bearer {token}"})
print(conn.getresponse().status)
conn.close()
PY
```

From the page, borrow the header the app sends, and return only the result:

```js
async (page) => {
  const req = page.waitForRequest((r) => !!r.headers()['authorization']);
  await page.reload();
  const auth = (await req).headers()['authorization'];
  return page.evaluate(([a]) => fetch('/api/maps/', { headers: { Authorization: a } }).then((r) => r.status), [auth]);
}
```

API keys go in the `X-Api-Key` header. Create one in Settings → API Keys for yourself, or from a user's edit dialog in Admin → Users. In Settings, Create Key opens an inline form (name `#api-key-name-input`, a Scope select, Create), not a dialog, and the new key is shown once: read it from the page inside the script and use it there without returning it. Scopes are `full`, `read_only`, `publish` and `map_author`. A `map_author` key reads what a `read_only` key reads, its own key list included; it can create maps and change the maps it created, and admin routes, key creation and every other write answer 403 `api_key_scope`. Revoke test keys when done; a revoked key stays listed as Revoked.

## Viewports and locales

Check each changed page at 1440×900 first, then at tablet sizes (1180×820 and 820×1180), then at 390×844 (`browser_resize`). Findings rank in that order. On the phone width, navigation sits behind the Menu button; open it and reach the page from there. Every dialog and its buttons must be reachable without zooming, and the page must not scroll sideways: `document.documentElement.scrollWidth > document.documentElement.clientWidth` from `browser_evaluate` is a finding. In the builder at phone width, the layer editor and the Dashboard rail each open as a full-width sheet over the map; an open sheet takes the clicks meant for anything behind it, so press Escape before reaching for another panel.

The UI ships in en, es, fr, de and zh. Switch in Settings → Preferences → Language, or set `localStorage` key `i18nextLng` to the code and reload. A string missing from one locale falls back to English, so look for English text on a translated page. A key missing everywhere renders as the raw key, such as `general.enableDatasetEditing`. Labels change with the locale, so a locator by name needs the translated label or a role and position. Set `i18nextLng` back to `en` when done.

`browser_emulate_media` (or `page.emulateMedia()` in a script) switches `forcedColors`, `colorScheme`, `contrast` and `reducedMotion`. Check legends, icons and focus rings with `forcedColors: "active"` when a change touches them, and reset it afterwards.

## Errors

After each flow, read `browser_console_messages` with `level: "error"` and `browser_network_requests` with `filter: "/api/"`. A 5xx, a 4xx the flow did not expect, an uncaught exception, or the route error page (title "Page error" with a "Reload page" button) is a finding. Expected refusals, such as a 409 on a stale save or a 403 on a role check, are not. Neither are the aborted request pairs (`net::ERR_ABORTED`) on a first load in dev, where React's StrictMode fetches twice.

Per-minute rate limits apply to a smoke too. A scripted walk over search answers 429 after a few dozen requests, sign-in after 5 attempts a minute by default, set by Login Rate Limit (per min) in `/admin/settings/auth`, and the upload previews refuse a third preview in flight for one account with 429 and `Retry-After`. Pace loops, treat such a 429 as the limit working, and run a check that trips the sign-in limit last, since it blocks sign-in for a minute.

## Maps

Map tiles paint only in a visible browser. A blank map in a hidden Chrome tab proves nothing, so verify map rendering in Playwright. Vector tiles load from `/tiles/.../{z}/{x}/{y}.pbf` and raster tiles from `/raster-tiles/...`; in dev the tile URLs may point at the API port rather than `/api`. Filter `browser_network_requests` on `tiles/` and expect 200 (204 is an empty tile, which is fine where there is no data). Then screenshot the map element and look at it: a blank canvas is a finding, and so is one with only the basemap where the extent should show features.

## Uploads

`browser_file_upload` takes absolute paths, and only after a click has opened the file chooser. It reads files only under the server's `--output-dir` and its working directory; a refused path names both in its error. Copy a fixture from `e2e/fixtures/` (`sample.geojson`, `multi-layer-gpkg.gpkg`, `sample-dem.tif`, `sample-nonspatial.csv`) into the `--output-dir` and upload it from there.

## Roles and two-tab checks

`browser_tabs` with `action: "new"` and an `isolatedContext` name opens a tab with its own cookies and storage, so you can sign in there as another user without touching the admin session. Inside one script, `const ctx = await page.context().browser().newContext({ viewport: { width: 1440, height: 900 } })` does the same; sign in on `ctx.newPage()` and `ctx.close()` at the end. Create the user through the admin API (see Throwaway fixtures), sign in through the form, and check what an `editor` or `viewer` sees and is refused. Give each parallel browser agent its own user.

To see a mode the stack isn't in, such as the sign-in page with password sign-in off, stub the response in a separate context instead of changing a server setting: `ctx.newPage()` then `p.route(/\/api\/auth\/config/, ...)` with `route.fetch()` and `route.fulfill({ response, json })`. A stub shows only what the frontend does with that answer; the server's behaviour needs its own check.

For stale writes, open the same map in a second tab of the default context, save a change in one tab, then save a different change in the other. The second save must be refused with 409 and the UI must say so without losing the edit. The builder sends the map's `expected_updated_at`, gets `stale_write` and shows a toast with a Reload page action that closes after a few seconds, so read it right after the save. The story editor at `/stories/{id}/edit` sends the draft's `revision`, gets `stale_revision` and says inline that the draft changed somewhere else.

## Regression sweep

Besides the release's own changes, walk these core flows:

- Sign in at `/login`, sign out (throwaway user), and `/change-password`.
- Catalog home `/`: search with `?q=`, facets, paging; `/collections` and `/collections/{id}`.
- Dataset `/datasets/{id}` tabs (`#overview`, `#metadata`, `#data`, `#structure`, `#sources` for lineage and refresh runs, `#access`), its preview map and the download menu.
- `/import` modes: Upload File (a vector file, then replace it from the dataset page), a raster upload and its tiles, File URL, Service URL, STAC Catalog, Database, and Register Table, whose list discovers unregistered tables in the `data` schema.
- An export from the download menu, and its job in `/admin/jobs`.
- `/maps` and `/maps?type=stories`; a map at `/maps/{id}` as viewer and as owner (builder: add a layer, style it, save). `/maps/{id}` opens the builder for anyone the map lets edit and the viewer for everyone else, so check the viewer as a user who can't edit the map; `?preview=viewer` shows an editor the viewer. Then the share link `/m/{token}` and `?embed=true`, and a dashboard on a map, as the author and on the public share link.
- A story at `/stories/{id}`, `/stories/{id}/edit` and `/stories/{id}/embed`.
- Admin: `/admin/overview`, `/admin/users`, `/admin/jobs`, `/admin/shared-maps`, `/admin/audit`, `/admin/groups`, `/admin/settings/{tab}`, `/admin/config-ops`; `/settings` with its API Keys tab.
- Standards, anonymous and signed in: `/api/` and `/api/conformance` (OGC API), `/api/collections/{dataset_id}/items` (Features), `/api/collections/datasets/items` (Records), `/api/stac/` and `/api/stac/search`, `/api/datasets/dcat/`.
- The catalog API behind search: `/api/search/datasets/` (a GeoJSON FeatureCollection with `numberMatched`) and `/api/search/facets/`; an export at `/api/datasets/{id}/export?format=` (`geojson`, `csv`, `gpkg`, `parquet`, `shp` and others).

## Fixtures and settings

- Read rows with `docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "$1"' sh '<sql>'` from the stack checkout. Catalog tables live in the `catalog` schema and imported data in `data`. Run `\d catalog.<table>` before writing a query: a dataset's title and creation time are on `catalog.records`, not `catalog.datasets`. Jobs are in `catalog.ingest_jobs` (`status`, `source_filename`, `user_metadata`) and the migration head in `catalog.alembic_version`.
- To check the forced password change, set `must_change_password = true` on a throwaway user in `catalog.users`; its next form sign-in lands on `/change-password`.
- Feature editing is off by default. A check that edits features turns on **Enable Dataset Editing** in Admin → Settings → General (`/admin/settings/general`), and turns it off again when done.

## Screenshots

Take viewport screenshots. Full-page captures of long pages exceed the image size limit. When one panel or dialog is what you're checking, screenshot just that element (`browser_take_screenshot` with its `ref`, or `locator.screenshot()`): a smaller image costs fewer tokens to read. The server writes only under its working directory and its `--output-dir`, so save screenshots there and not to a temp path. Give an absolute path under `--output-dir`: a bare filename resolves against the server's working directory, which is usually the repository, and leaves an untracked file there. An element screenshot doesn't scroll a panel's inner list; set `scrollTop` on the scrolling element, then take a page screenshot with `clip` set to the panel's `boundingBox()`.

## Throwaway fixtures

The dev catalog is demo content, so a check that imports, re-uploads or edits works on a copy it creates and then deletes. The API refuses an unslashed path where the route is declared with a slash, and the other way round, so copy each path exactly. Shapes that are easy to get wrong:

- `catalog.datasets.id` is the dataset id the API and pages use; `catalog.datasets.record_id` joins to `catalog.records`, which holds the title and visibility. Relationship rows reference the record id.
- A service import is `POST /api/services/preview/` with `{url, service_type, layer_name, layer_title, layer_id}` where `service_type` is the display string (`ArcGIS FeatureServer`), then `POST /api/ingest/commit/{job_id}` with `{"title": ...}`. A URL that is already registered is refused with `duplicate_source`, so pick a layer the catalog does not have (the Esri `P3ePLMYs2RVChkJx` samples such as `World_Cities` work).
- A service re-upload is `POST /api/datasets/{id}/reupload/service/preview` with the same body, then `POST /api/datasets/{id}/reupload/{job_id}/commit`. Pass the preview's `review_fingerprint` to accept its review reasons; without it, a run with review reasons ends `blocked`.
- The builder is `/maps/{id}` for anyone who can edit the map; `/maps/{id}/edit` is not a route. Copy a demo map with `POST /api/maps/{id}/duplicate/` and delete the copy afterwards.
- Map sharing needs a `public` map; otherwise `POST /api/maps/{id}/share/` answers 400. `GET /api/maps/{id}/share/`, and a POST while a link is live, return the token hint, not the raw token. To get a raw token, `POST /api/maps/{id}/share/rotate/`, which replaces the live link and the map's embed token, or `DELETE /api/maps/{id}/share/` first, then POST. The DELETE also revokes the map's embed tokens (`/api/maps/{id}/embed-tokens/`), so embeds of that map stop working until new ones are created.
- A story reads at `/stories/{id}` and edits at `/stories/{id}/edit`. Copy one with `POST /api/stories/{id}/duplicate` and delete the copy afterwards.
- A relationship reports `broken` from the dataset's stored `column_info`, not the live table.
- Register Table reads `GET /api/ingest/discover/`, which lists unregistered tables, views, materialized views and foreign tables in `data` with their `kind`. `POST /api/ingest/register/` takes `{table_name, title}` (optional `summary` and `visibility`; the table must be in the `data` schema), and `POST /api/ingest/register/bulk/` takes `{"tables": [{table_name, title}, ...]}` and reports each refusal's `refusal_code`. A view, materialized view or foreign table registers only when it has its own `geom_4326` column and selects an integer `gid` that names one row each and doesn't change, such as its base table's key; GeoLens can add `gid` only to a table. Create the source tables with psql under a `smoke`-prefixed name.
- An analysis output is `POST /api/datasets/{id}/analysis/preview/` with `{"operation": "centroid"}` (or `buffer` with `distance_meters`, and others), then `POST /api/datasets/{id}/analysis/materialize/` with the same and a `title`; poll `GET /api/jobs/{job_id}` until `complete`, which names the new `dataset_id`.
- A throwaway user is `POST /api/admin/users/` with `{username, password, role}` as an admin. `role` is `admin`, `editor` or `viewer` and defaults to `viewer`. The password must meet the stack's policy and fit in 72 UTF-8 bytes; the defaults are 12 characters from three of the four character classes (`PASSWORD_MIN_LENGTH`, `PASSWORD_REQUIRE_CLASSES`). For API calls as that user, `POST /api/auth/login` with a form-encoded `username` and `password` returns its tokens in the response. It counts against the sign-in limit. Send it without the `X-GeoLens-Auth-Mode: cookie` header the web app adds: with that header the response replaces the browser's refresh cookie, and without it the open browser stays signed in as the admin.

## Cleaning up

Delete what the smoke check created through the API:

- `DELETE /api/datasets/{id}` requires a JSON body `{"confirm_title": "<the dataset's title>"}`. It is refused with 422 `dataset_in_shared_maps` while one of the owner's shared maps shows it to readers who would lose it, so delete such maps first.
- `GET /api/admin/users/` returns `{"users": [...]}`; delete each user with `DELETE /api/admin/users/{id}`.
- `DELETE /api/maps/{id}` removes a map.
- `DELETE /api/stories/{id}` removes a story. Images uploaded to it go with the story or the periodic story image sweep.
- Deleting a dataset made with Register Table leaves the table, view, materialized view or foreign table it read, since those belong to the operator. Drop the ones you created with psql.
- A file you previewed in `/import` but never imported leaves a `pending` job. Cancel each with `POST /api/jobs/{id}/cancel`; find them in `catalog.ingest_jobs` by `source_filename`.
- Reset what you changed in the browser: `i18nextLng` back to `en`, emulated media back to none, and any setting you turned on.

## Reporting a finding

Give the page URL and viewport, the user and role, the steps from a known state, what you expected and what happened. Attach a viewport or element screenshot and the console errors and failing requests (method, path, status, `detail`) from the same run. Never paste tokens, cookies or passwords.
