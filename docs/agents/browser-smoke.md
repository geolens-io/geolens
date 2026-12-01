# Browser smoke checks with the Playwright MCP

Use this when you check the running app in a browser by hand, through the Playwright MCP server, rather than through `npm run e2e`.

## Signing in

`make smoke-auth` signs the admin in through the real login form and writes the session to `playwright/.auth/smoke.json`. It reads `GEOLENS_ADMIN_USERNAME` and `GEOLENS_ADMIN_PASSWORD` from `.env`, so the password never passes through your context. The file holds the live refresh cookie, and the setup also writes `smoke.token.json` beside it with an access token, so never print either.

On a stack whose admin password `install.sh` generated, the first sign-in lands on the change-password page, so `make smoke-auth` times out waiting for the catalog. Change the password in the web app first, set the new one as `GEOLENS_ADMIN_PASSWORD` in `.env`, then run `make smoke-auth`. `make dev-init` and CI never set `GEOLENS_ADMIN_PASSWORD_GENERATED`, so this only affects stacks built by running `scripts/install.sh` directly.

Start the Playwright MCP server with `--isolated --storage-state playwright/.auth/smoke.json` (an absolute path), and every page opens signed in. The browser starts on the first browser tool call, so run `make smoke-auth` before that call. The app keeps its access token in memory and gets it back from the refresh cookie on every page load, which rotates the cookie. A page that lands on `/login`, or whose `geolens-auth` entry in `localStorage` has a null `sessionId`, is signed out. Run `make smoke-auth` before every browser start, not only after a sign-out: once the first browser has rotated the saved cookie, a browser started later from the same file presents the old cookie, and after a 30-second grace window the server revokes the whole session, including the one the open browser is using. After `make smoke-auth`, run `browser_close`, and the next browser call opens a browser with the new session.

The session belongs to the origin it was created on, `E2E_BASE_URL` (default `http://localhost:8080`). For a Vite server on another port, run `E2E_BASE_URL=http://localhost:5174 make smoke-auth`.

To sign in through the form instead, copy the locators in `e2e/auth.setup.ts`. The password field is `#password`, since `getByLabel(/password/i)` also matches the show-password toggle.

The e2e suite keeps its own session in `playwright/.auth/user.json`, so the two don't collide. Signing out still revokes the smoke session. To test sign-out or roles, create a throwaway user through the admin API. Give each parallel browser agent its own user.

## Locators

Copy locators from the spec for the area you're checking (`e2e/<area>.spec.ts`), since those already match the UI's accessible names. Start each `browser_run_code_unsafe` script with `page.setDefaultTimeout(5000)` so a wrong locator fails fast. Several labels repeat on one page (`Create`, `Data`, `Save`), so pass `exact: true` or scope the locator to a region.

`browser_run_code_unsafe` has no `require` and no dynamic `import`, so it cannot read local files.

## Fixtures

- Read rows with `docker compose exec -T db psql -U <POSTGRES_USER from .env> -d <POSTGRES_DB from .env>`. Catalog tables live in the `catalog` schema and imported data in `data`. Run `\d catalog.<table>` before writing a query: a dataset's title and creation time are on `catalog.records`, not `catalog.datasets`.
- Feature editing is off by default. A check that edits features turns on **Admin → Settings → General → dataset editing**, and turns it off again when done.

## Screenshots

Take viewport screenshots. Full-page captures of long pages exceed the image size limit. When one panel or dialog is what you're checking, screenshot just that element (`browser_take_screenshot` with its `ref`, or `locator.screenshot()`): a smaller image costs fewer tokens to read. The server writes only under the working directory and its `--output-dir`, so save screenshots there and not to a temp path.

Map tiles paint only in a visible browser. A blank map in a hidden Chrome tab proves nothing, so verify map rendering in Playwright.

## Throwaway fixtures

The dev catalog is demo content, so a check that imports, re-uploads or edits works on a copy it creates and then deletes. Shapes that are easy to get wrong:

- `catalog.datasets.id` is the dataset id the API and pages use; `catalog.datasets.record_id` joins to `catalog.records`, which holds the title and visibility. Relationship rows reference the record id.
- A service import is `POST /api/services/preview/` with `{url, service_type, layer_name, layer_title, layer_id}` where `service_type` is the display string (`ArcGIS FeatureServer`), then `POST /api/ingest/commit/{job_id}` with `{"title": ...}`. A URL that is already registered is refused with `duplicate_source`, so pick a layer the catalog does not have (the Esri `P3ePLMYs2RVChkJx` samples such as `World_Cities` work).
- A service re-upload is `POST /api/datasets/{id}/reupload/service/preview` with the same body, then `POST /api/datasets/{id}/reupload/{job_id}/commit`; pass the preview's `review_fingerprint` to accept its review reasons, omit it to leave a held run.
- The builder is `/maps/{id}` for the map's owner; `/maps/{id}/edit` is not a route. Copy a demo map with `POST /api/maps/{id}/duplicate/` and delete the copy afterwards.
- Map sharing: `GET /api/maps/{id}/share/` returns a token hint, not the raw token. To obtain a new raw token, first call `DELETE /api/maps/{id}/share/` to revoke the existing token, then call `POST /api/maps/{id}/share/`. The DELETE also revokes the map's embed tokens, so embeds of that map stop working until new ones are created.
- A story reads at `/stories/{id}` and edits at `/stories/{id}/edit`. Copy one with `POST /api/stories/{id}/duplicate` and delete the copy afterwards.
- A relationship reports `broken` from the dataset's stored `column_info`, not the live table.
- A throwaway user is `POST /api/admin/users/` with `{username, password, role}` as an admin. `role` is `admin`, `editor` or `viewer` and defaults to `viewer`. The password must meet the stack's policy and fit in 72 UTF-8 bytes; the defaults are 12 characters from three of the four character classes (`PASSWORD_MIN_LENGTH`, `PASSWORD_REQUIRE_CLASSES`). For API calls as that user, `POST /api/auth/login` with a form-encoded `username` and `password` returns its tokens in the response and counts against the per-minute sign-in limit. Send it without the `X-GeoLens-Auth-Mode: cookie` header the web app adds: with that header the response replaces the browser's refresh cookie, and without it the open browser stays signed in as the admin. To check a role or sign-out in the browser, sign in through the form in a fresh browser context.

## Cleaning up

Delete what the smoke check created through the API:

- `DELETE /api/datasets/{id}` requires a JSON body `{"confirm_title": "<the dataset's title>"}`.
- `GET /api/admin/users/` returns `{"users": [...]}`; delete each user with `DELETE /api/admin/users/{id}`.
- `DELETE /api/maps/{id}` removes a map.
- `DELETE /api/stories/{id}` removes a story. Images uploaded to it go with the story or the periodic story image sweep.
