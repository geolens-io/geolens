# Changelog

All notable public changes to GeoLens are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and releases use semantic versioning.

## [Unreleased]

### Security

- On a single-tenant server, dataset exports now read their table as
  `geolens_reader`, the read-only role map tiles already use, instead of the
  application's database login. This covers every format, and the checks that a
  GET or HEAD runs when no cached file answers it. The `where` filter language
  stays the main control. When the login can't switch to the role, the role
  has no `SELECT` on the table or row-level security applies to it there,
  GeoLens logs the warning `export_reader_unavailable` and exports as the
  login, as before. A KML or KMZ export does the same when the role can't create
  temporary views. Three kinds of registered dataset can need a step from you.
  A foreign table needs a user mapping that `geolens_reader` can use, and a view
  that calls functions with restricted access needs `EXECUTE` on them for the
  role; until then their exports fail. A view whose rows depend on `current_user`
  has to admit `geolens_reader`; until then its exports succeed with no warning,
  but can hold fewer rows, other rows or none. See
  [Upgrading](UPGRADING.md#exports-read-as-geolens_reader). GeoPackage,
  FlatGeobuf and GeoJSON exports of some datasets imported before 1.23 no
  longer carry GDAL's stored layer metadata. Exports in `multi_tenant` mode, and
  workspace exports, keep the roles they had.

### Changed

- A map's manifest key is now unique per tenant instead of per server. An
  install for one organization has one tenant, so its keys work as before. A
  new map whose key another map takes while it is being published now answers
  `A050` ("This map key is already in use.") instead of `A099`, which said to
  try again.
- The API no longer keeps the database statements of an export with a `where`
  filter in memory after the export. Filters on catalog search, the OGC API,
  table rows, aggregates and analysis already worked this way.

### Fixed

- On a single-tenant server behind PgBouncer 1.20 or later in transaction mode,
  dataset exports now work in every format. Before, PgBouncer refused the
  statement timeout that all formats but GeoParquet sent as a connection option.
- A filter with a geometry PostGIS can't use, such as a line with one point, now
  gets a `400` from a dataset's table rows. An aggregate with a `bbox`, an
  analysis with a mask layer, and saving an analysis that checks the layer's
  size first now answer `422`. They answered `500` before. The message says the
  filter's geometry is invalid.
- A filtered cluster tile no longer leaves its database statement prepared on
  the tile connection. Each new filter kept one there, up to 100 on a
  connection.
- Arithmetic in a catalog CQL2 filter now accepts `-9223372036854775808`, the
  lowest `bigint` value. It was refused as out of range.

## [1.38.1] - 2027-01-02

This release fixes a security problem in CQL2 filters. Upgrade soon if people
outside your organization can reach your instance. An instance on 1.38.0 moves
to 1.38.1 with no migration.

**Upgrading from 1.38.0?** Read requests now stop after 60 seconds, and some
CQL2 filters that 1.38.0 accepted get a `400`. See
[Upgrading to 1.38.1](UPGRADING.md#upgrading-to-1381).

### Security

- A CQL2 filter sent to catalog search, the OGC API or another dataset route
  could use enough processor time or memory to make the API unavailable. The
  catalog routes take filters without a sign-in. This affects 1.2.0 to
  1.38.0. The server now checks a filter before it builds a query, limits what
  one filter can ask for, and no longer keeps each filter's statement in the
  API's statement cache. Clustered map tiles still keep up to 100 recent
  statements on each tile connection. Many filtered requests can still load the
  server, so keep a request limit in front of a public instance.

### Changed

- CQL2 filters are checked more strictly, and some that 1.38.0 accepted now get
  a `400`. A timestamp in CQL2 JSON must be a full date, such as `2026-05-01`,
  or a date and time, such as `2026-05-01T12:00:00Z`. Arithmetic takes only
  numbers and properties, and a comparison can't be used as a value except in
  `IS NULL`. A catalog filter can test the geometry at most 20 times, a
  geometry collection in CQL2 text can nest at most five levels, and a `bbox`
  in CQL2 JSON takes only numbers. Filters the web app builds aren't affected,
  apart from a partial date such as `2024` in the filter of a large clustered
  layer, when the dataset's column list is missing that column. The CLI and
  the GeoLens QGIS plugin send none. See
  [Upgrading to 1.38.1](UPGRADING.md#check-scripts-that-send-cql2-filters).
- Each database query of a read request now stops after 60 seconds instead of
  300. Signed-in callers and API keys no longer keep 300 seconds for reads, as
  the 1.32 entry said they would. This covers GET and HEAD requests,
  `POST /stac/search` and the dataset lookups of AI chat. Set
  `DB_READ_TIMEOUT_SECONDS` to change the limit, or to `0` to leave reads on
  `DB_STATEMENT_TIMEOUT_SECONDS`, which also caps it. A caller with no sign-in
  or API key still gets `DB_ANONYMOUS_READ_TIMEOUT_SECONDS` on the OGC API, STAC
  and catalog search, when that is shorter. Writes, map tiles, the dataset, user
  CSV and audit log exports, and the score that
  `GET /api/datasets/{id}/validate/?refresh=true` computes keep the limits they
  had. So does a streamed OGC API items page as a whole, while each batch of
  features it reads gets the new one. See
  [Upgrading](UPGRADING.md#read-requests-stop-after-60-seconds).
- A read that runs past its limit still answers 503, now with
  `code: "query_timeout"` and a message that says what to do. It has no
  `Retry-After`, and the web app doesn't send a request again after that answer.
  The web app still gives up on most requests after 30 seconds, so at the default
  limit it can show its own timeout message first and try once more.

### Fixed

- CQL2 text filters that mix `AND` and `OR` could return wrong rows with no error, in feature collections and catalog search. `a OR b AND c` was read as `(a OR b) AND c`; `AND` now binds tighter than `OR`, as the standard says. Check any script, link or QGIS project that sends a text filter with an `OR` before an `AND` and no parentheses, because it can now return different rows. Filters with parentheses around each group, CQL2 JSON filters, maps and dashboards are unchanged. Text filters also accept `NOT (a OR b)` and a quote inside a string, written `''` or `\'`, so a string can no longer end in a single backslash; use CQL2 JSON for that value. CQL2 filters in either form can nest at most 50 levels, where a run of `AND`s or `OR`s counts as one level. Deeper filters, and filters the database can't evaluate, such as `srid = title`, now get a 400 in catalog search instead of a 500.

- The TypeScript SDK (`@geolens/sdk`) no longer depends on the deprecated
  `@hey-api/client-fetch` package, which pulled the code generator and
  TypeScript into every install. The SDK's exports, types and compiled code
  are unchanged. If your project runs `tsc` or imports `@hey-api/client-fetch`
  and relied on the SDK to install them, add them to your own `package.json`.

- Importing or migrating an ArcGIS web map now keeps the opacity set on each layer. It used to be multiplied by the service's transparency, so some layers came out too faint.
- **Shapefile downloads warn about shortened text.** The dataset download menu
  and the Access tab explain that Shapefile can shorten field names and text
  values, and suggest GeoPackage to keep them intact.
- A quality score query that times out no longer counts as 100. Its component is
  stored as null and the other components share its weight, as for table
  datasets. Refresh the score to compute it again under the longer limit.

- **The publishing reference now covers RustGIS.** In `publish_loss_kinds.json` and the CLI
  copy, `used_by` now names RustGIS for all 12 types of loss it can report, including a
  change of basemap.

## [1.38.0] - 2027-01-01

The catalog's **Needs attention** filter shows missing sources and failed
refreshes for datasets you can edit. On a tablet, tap **Layers** in the
map builder to open the full layer list when the sidebar collapses.

**Upgrading from 1.37?** Start with the [checklist](UPGRADING.md#from-137).
Pause scheduled publishes of version 2 manifests. The first run can undo
sharing changes made in GeoLens. The guide also covers running jobs,
service imports that hold credentials, reserved export folders, the
PostgreSQL 18.7 restart and recovery after a partial upgrade.

In a rolling upgrade, **stop every 1.37 worker** before you run migrations
0114 to 0121. Keep those workers stopped until you replace them. Running
1.37 API instances can keep serving during migration, but don't restart
them on the new schema. `scripts/upgrade.sh` stops both the API and the
worker. From 1.38, `docker compose stop` gives them time to finish work.
The stop that replaces the 1.37 containers still interrupts running jobs.

Two of the eight migrations change existing rows.

- **0114 pauses every row retention rule.** Wait until every API instance
  runs 1.38. An owner or admin with `edit_metadata` should then check the
  date column and the number of rows due for deletion. Saving the rule
  resumes it.
- **0119 removes account names** from analysis lineage sentences that
  still match the generated text.

Each of these migrations stops before changing rows if row-level security
applies to the migration role on its table. If 0119 stops, the earlier
migrations have already run and retention stays paused. Fix the role and
follow the
[recovery steps](RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback)
before retrying. The other migrations add tables and indexes. Migration
0115 also replaces two search indexes.

The CLI rejects some instance URLs and credentials that 1.37 accepted.
The MCP server rejects the same URLs.
[Check CLI retries](UPGRADING.md#check-cli-retries) if your scripts retry
on exit code 4 or 5. `EXTENSION_API_VERSION` stays at 31. Publish manifest
version 1 is stable. Version 2 remains a preview and may change in any release.

**REST contract changes**

- **Anonymous reads.** On datasets, records, collections, maps and stories,
  callers without a session or API key get `null` for creator and editor
  IDs and names. `created_by_display` returns a label such as `Restricted user`.
- **Settings.** Saving or importing a rate limit, the OGC page size or the
  upload size limit rejects booleans and fractions. A 422 response from
  `PUT /api/settings/` no longer repeats the rejected value.
- **Exports and tiles.** When all export slots are busy, requests for missing
  or expired exports return 429 with `Retry-After`. Fresh cached exports
  remain available. Tile requests can get a 429 with `Retry-After` sooner,
  because the default render limit falls from ten to four per API process.
  An export filter on a missing column returns 400.
- **Imports.** `POST /api/services/stac/import` rolls back the entire batch
  if the caller loses access (401 or 403) or the caller's account is busy
  (409). `POST /api/ingest/register/` also returns 409 for a busy account.
- **Layer selection.** If the preview lists several layers and requires a
  choice, `POST /api/ingest/commit/{job_id}` returns 422 without
  `layer_name`. Without that list, the job can fail with `layer_required`
  after a 202.
- **Maps.** `GET /api/maps/{id}` can return a retryable 409
  (`catalog_lock_conflict`). A write returns 403 if it resends a layer whose
  dataset the caller can no longer read, or 409 if it could remove a layer
  the draft never showed.
- **Collections.** Renaming a collection to a name in use returns 409.
  Sending `"description": null` in a collection PATCH clears the description.
- **Dataset edits.** Writes to read-only views or generated columns return
  400. Renaming a column updates the saved map layers GeoLens can rewrite.
  Check `maps_not_updated` for the number of maps left unchanged. The
  rename returns 409 while a map with a layer on the dataset is being saved.
- **Records.** A distribution with an unsupported type returns 422.

### Added

- A version 2 publish manifest can set `create_only: true` on a dataset or
  map. If its key is already in use, GeoLens refuses that entry with `A050`
  and leaves the existing item alone. Other entries can still succeed.
  Check for `publish_create_only: true` in `GET /api/capabilities/` and
  verify that your client sends the flag. The 1.37.0 Python SDK drops
  `create_only` when it reads a manifest, so a publish can update an
  existing item.
- A host app can provide a COG download handler for the dataset page and
  import results through `CogDownloadContext`.
- On a single-tenant server, administrators with `transfer_workspace` can
  export the whole workspace or selected datasets, maps and stories with
  `geolens workspace export`. The package can include other people's private
  content. When GeoLens removes credentials from links in story blocks,
  popups and labels, it keeps ordinary links and the surrounding text.
  It marks each affected field in `report.json` with `address_shortened`.
  Review the exported text for signed links before sharing it.
  The `workspace.json` manifest records the GeoLens version in `generator.geolens`.
  The API adds `POST /api/admin/workspace/exports`, `GET` and `DELETE`
  on `/api/admin/workspace/exports/{export_id}`, and
  `GET /api/admin/workspace/exports/{export_id}/files/{position}`. Only the
  requester can download files. Workspace import remains disabled.
  See [Workspace exports](RUNBOOK.md#13-workspace-exports).
- An integer column can be marked as a Unix timestamp, in seconds or
  milliseconds, on the dataset's Structure tab. Map popups and their titles
  then show it as a date and time with its time zone instead of a plain number.
  The attribute `units` values are `epoch_seconds` and `epoch_milliseconds`, and
  they need the `temporal` role. Shared and embedded maps show them too: a
  layer's `column_info` gains a `units` key, only for these two values (an
  additive change to the shared-map response and to a map's layers in the
  builder response).
- An admin can choose whether feature popups load images from other sites at
  once or only after a click (Admin > Settings > General, "Popup Images"). By
  default it asks first, with a button that names the host, on public share
  links and embeds even for signed-in viewers, and whenever the viewer is
  signed out; signed-in people in the app see images at once as before.
  `GET /api/settings/feature-flags/` gains `popup_media_loading`.
- An extension can register a `storage_provider_factory` that receives the
  storage provider built from settings and returns the one to use, so it can wrap
  or replace it. Start-up stops if the factory raises or returns something that
  isn't a storage provider. The provider it returns must implement every
  provider method itself and keep the configured bucket or base path and object
  keys, because raster reads address storage directly.
- An extension can register a `workspace_transfer_policy` that can refuse a
  workspace export when it is requested, when it starts and on each file
  download. With none registered, administrators with `transfer_workspace` can
  export. An export is also refused when the policy raises, takes longer than 10
  seconds or gives an invalid answer.
- An entitlement provider can check shared dataset and storage limits in the
  transaction that writes the data. Per-user limits still apply independently.
- `GET /api/datasets/{id}` and the MCP `get_dataset_schema` tool say what each
  column means: its `semantic_role`, `title`, `description`, `units` and
  `value_labels`, the label for each stored code. Up to 32 KB of labels are
  listed per dataset; a column whose labels don't fit gives its
  `value_label_count`, and `/api/datasets/{id}/attributes/` still lists them all.
- The aggregate route's `stats` takes a date or timestamp column for `count`,
  `min` and `max`, so the first and last date no longer need SQL.
- `GET /api/datasets/{id}` has `links` to the dataset's downloads, features,
  tiles, OGC API collection and catalog record. Its OGC API collection links each
  bulk download (`enclosure`) and the dataset's details, and gives its `license`.
- A dataset page shared in chat or on social media shows the dataset's title and
  summary when the dataset is public, as map and story pages already did. With
  JavaScript off, every page says where its data is in the API, and `/llms.txt`
  covers column meanings, aggregates, maps, stories and the MCP server. Every
  page links to `/llms.txt` at the top of its `<head>`.
- A 422 for an invalid request, or for an invalid value in `PUT
  /api/settings/`, now has an `errors` list beside `detail` in its problem
  document. Each entry gives the field's `loc`, the error `type` and any
  numeric limits in `ctx`, and never the submitted value. The OGC API, STAC and
  DCAT error bodies don't change, and clients that ignore the new member keep
  working. `detail` changes only for settings, as described under Security. The
  Create User form and the AI settings tab mark the fields the server refused.
- In **Admin > Jobs**, administrators can retry or release an upload that
  GeoLens couldn't archive. Retry archives the original once it's back.
  Release lets the next cleanup sweep delete the upload. To confirm, enter
  the dataset title. If the title is empty or spans multiple lines, the
  dialog asks for the dataset ID instead. GeoLens records the release in
  the audit log and refuses it while a retry could still archive the upload.
  If any copies remain readable, the dialog lists them and asks again.
  GeoLens archives the upload again if it changes during copying.
  The new routes are
  `POST /api/admin/jobs/{id}/archive/retry` and `.../archive/release`.
- `python -m scripts.repair_restored_bindings --as-service <dataset_id>` records
  a service copy restored from a version kept before 1.27, as `--as-upload`
  does for an upload. It refuses one whose recorded service is missing, lacks
  a URL or layer, or is of another type than the dataset's format.
  `--kept-versions` covers such a version that is still kept and was never
  restored, whose table a delete or pruning left in the database: it records
  the format of each kept version 1 whose one `dataset.create` audit event
  names a format, lists the rest with the reason, and changes nothing without
  `--apply`. `--as-upload` and `--as-service` now also refuse a dataset
  restored from version 1 whose `dataset.create` event records no format, as
  a registration's does, unless an analysis created it, and `--as-upload`
  records the upload format that event names instead of the replacement's.
  `UPGRADING.md` has steps for an upload replaced on 1.22 and restored before
  1.27, which no command can check.
- `geolens arcgis migrate` turns a published ArcGIS StoryMap into a GeoLens
  story, a private draft to review and publish, instead of leaving only
  `story.md`. Headings start chapters, text and images become blocks, and each
  map node becomes a scene on its migrated map with the node's extent and layer
  visibility. What has no equivalent is listed by node type in
  `story-loss/<item id>.json`. A rerun updates the same story unless it was
  changed in GeoLens, which the report says. Classic Story Maps still get only
  `story.md`. The state file moves to version 8, which earlier versions of the
  CLI refuse.
- `geolens login --verify` checks a `--token` or `--api-key` credential with
  the server's `/auth/me` before storing it. If the check fails, login stores
  nothing and keeps the existing login: a rejected credential exits 3, an
  unreachable server or a reply not from a GeoLens server (such as a 500 or 503
  whose body is not GeoLens's) exits 4, any other server error exits 5 and any
  other answer but success exits 1. An instance URL that is not valid or has no
  host name exits 2 before any request. A dataset-scoped API key is
  refused by `/auth/me`, so store it without `--verify`. Without `--verify`,
  login stores the credential without contacting the server, as before.
  (thanks @Nitjsefnie, #4651)
- A feature edit's entry in the dataset's history keeps the old and new value
  of each property it changed, up to 1 KB each, with a cut value marked. Only
  the dataset's owner and administrators see them, in the history panel and in
  the new `property_values` field of `GET /api/datasets/{id}/history` and
  `GET /api/admin/audit-logs/`. The admin audit export carries them in
  `details`. Audit retention is off by default, so the values are kept until an
  administrator sets it, including after the feature, its dataset or the
  editing account is deleted. `UPGRADING.md` names the setting.
- The catalog has a Needs attention filter for people who can edit datasets. It
  lists the datasets you can edit whose source is missing, unreachable or overdue
  for a refresh, or whose latest refresh failed or was blocked, says why for
  each, and links to the dataset's Source tab. `GET /api/search/datasets/` takes
  `needs_attention=true` and then gives each result `attention_reasons`.
  `GET /api/search/facets/` accepts `needs_attention=true` alongside `date_from`,
  `date_to`, `vintage_start` and `vintage_end` so the counts reflect these filters.
- Releases now include `image-digests.json` so operators can check which
  images passed the production smoke test. A retry can no longer replace
  numbered image tags after an interrupted release or move stable aliases
  backward.
- MCP can now estimate up to nine Jenks classes from column quantiles.
  `add_layer` and `update_layer_style` report the requested and effective
  counts and explain any reduction. The column stats endpoint accepts an
  optional `class_count` from 1 to 9 and still defaults to 5.
- A dry run of `PUT /api/datasets/{id}/retention/` returns a `binding_token`
  for the previewed rule. Pass it back on save to check the requested rule
  and the physical column. An invalid rule still returns 422. A valid rule
  that no longer matches the preview returns 409. The dataset page sends
  the token automatically.
  Direct saves without a token still use the current column.
- The dataset download menu lets you cancel an export. Browsers with a file
  picker that supports streaming write the download directly to the chosen file.
- Below 1100 px, where the map builder's sidebar shrinks to icons, a new Layers
  button opens the full layer list over the map. On a tablet you can now show,
  hide, reorder, rename, group and search layers, by touch or keyboard. The icon
  of a hidden layer is dimmed and says so to screen readers.

### Changed

- GeoLens can choose a layer in a multi-layer file when all feature counts
  are known and only one layer has features. Its name must be unique in the
  file. GeoLens imports it and warns about the empty layers.
  If a choice is required and the preview listed several layers,
  `POST /api/ingest/commit/{job_id}` without `layer_name` answers 422 with
  `layer_required` and the layer names. You can still commit the job.
  Without that list, the API can answer 202 and the worker can later fail
  the job with the same code. A publish manifest that omits a required layer
  can also fail at this step. The failed job names the layers, changes
  nothing and offers no retry. Attribute tables count as layers.
  The `layer_styles` and `qgis_projects` tables that QGIS saves in a GeoPackage
  no longer do and aren't offered, and a saved project is never imported.
  The web app already sends the layer you pick. To import every layer, use
  `POST /api/ingest/commit-fan-out/{job_id}`.
  See [Name the layer](UPGRADING.md#name-the-layer-when-importing-multi-layer-files).
- Replacing a dataset from a file with several layers, without naming one, uses
  the layer the dataset's data came from. If the file lacks that layer or holds
  it without features, the job fails with code `replacement_layer_missing` and
  changes nothing. A dataset whose layer isn't recorded needs a layer name. A
  file with only one layer is accepted whatever that layer is called.
- A job's status has a new field, `source_parts_skipped`. It names the empty
  layers and the KML files that an import left out.
- The CLI refuses an instance URL that contains a username or password, names
  no host (as in `https:///geolens`), or whose port isn't a number from 0 to
  65535, from `geolens login`,
  `--instance`, `GEOLENS_INSTANCE` and the saved login. It exits 2 in text and
  JSON modes without printing the URL. If your saved URL is one of these, run
  `geolens logout`, which removes it without sending the URL's credentials to
  the server, then log in with a clean URL. (thanks @chrishimm, #4661)
- Before upgrading, move your files out of the [directories reserved for
  workspace exports](UPGRADING.md#upgrading-to-138). Cleanup can delete them, and
  local backups can skip files whose names match generated export files.
  During [rollback](UPGRADING.md#rollback), keep writers and backups stopped
  until you reconcile storage with the restored catalog.
- Saving or importing a rate limit, the OGC page size or the upload size limit
  now refuses `true`, `false` and fractions such as `50.5`. Before, they were
  turned into whole numbers. Values already saved keep working.
- Anonymous readers no longer see which accounts created or edited public
  content. For a caller with no session or API key, `created_by`,
  `updated_by`, `last_edited_by_display`, `created_by_username` and
  `updated_by_display` are null on datasets, catalog records, collections,
  maps (shared links and embeds included) and stories, and
  `created_by_display` never gives a name (`Restricted user`, or `Unknown` or
  `System` as before). Lineage sentences that analysis tools write no longer
  name the account (`..., created on <date>.`). Migration 0119 removes the name
  from unchanged generated sentences. It stops if row security applies to the
  migration role on `catalog.records`, even if policies allow every row. The
  role must also be able to alter the table to pause the `updated_at` trigger.
  Signed-in users and API keys see the fields as before. Contacts, attribution
  and organizations typed into the metadata are unchanged.
- GeoParquet exports include a GeoParquet 1.1 bbox covering. The column takes
  the first free name among `bbox`, `geom_bbox`, `geom_bbox_1` and so on,
  ignoring case. Scripts should read the name from the covering metadata.
  DuckDB, GDAL and other readers that fetch byte ranges can skip parts of
  the file outside their area. Readers that ignore the covering show it as an
  extra column. Exports of up to a million features whose rows take up to
  about 1 GB in the database are written in spatial order rather than the
  dataset's order, which makes them slower to build; views and foreign tables
  keep the dataset's order. Files use zstd compression instead of Snappy.
- A map republished from a desktop GIS with the default `styling:
  replace_if_unedited` no longer keeps all of its styling because someone
  moved the map, changed its basemap or edited its bookmarks in GeoLens. The
  layers' styling from the desktop app applies, and the view, basemap or
  bookmarks saved in GeoLens stay, each named by a new info message `A075`
  whose new `part` field says `view`, `basemap` or `bookmarks`, on every later
  publish until one with `styling: replace` writes them. The result's
  `styling` reads `applied` in that case: it now speaks for the layers'
  styling, and `A075` names any view, basemap or bookmarks kept. While the
  view or basemap is kept, the map keeps its thumbnail. A
  layer styling edit in GeoLens still keeps all the map's styling (`A070`).
- In the map builder, opening or closing a folder is remembered in your browser
  and no longer marks the map as changed. A folder's state saved earlier, or
  sent by an API client, is still how it first opens. Before, closing a folder
  on a published map and saving made the next publish keep the map's old
  styling.
- Catalog text search uses indexes for keyword and contact matches. Paging
  and sorting reuse fresh facet counts. Ties at the cutoff now sort by value,
  so the same keywords, organizations and SRIDs stay in the list.
- Semantic search stops counting compatible embeddings at 5,001 to decide
  when to use the approximate search window. The result totals are unchanged.
- Row retention pauses when PostgreSQL replaces a dataset's table or date
  column outside GeoLens, even if the new column has the same name and type.
  Managed re-uploads verify the original column before transferring a rule.
  Migration 0114, restoring a previous version and restoring a logical
  database dump with the updated restore script also pause retention.
  Migration 0114 stops if row-level security applies to the migration
  role on `catalog.datasets`.
  Dataset responses show the old setting to owners and admins in
  `paused_retention` and return `retention: null` until someone saves it
  again. See [Upgrading](UPGRADING.md#review-paused-row-retention).
- Importing 2D WGS84 points uses less PostgreSQL storage and writes less to
  the transaction log. Multi-layer S3 imports can now copy a verified upload
  within the bucket for each dataset's original, saving a worker upload per layer.
- The installer gives the API and worker a dedicated database login on new
  prebuilt installs with the stock bundled database. Existing installs keep
  their login. See the [adoption steps](RUNBOOK.md#adopt-the-single-tenant-runtime-role-on-an-existing-install).
- The backup container runs backups as uid 1001 instead of root, on a read-only
  root file system. It can now archive the private files the API and worker keep
  in the upload volume, which used to fail a backup. Its first start changes the
  owner of the backup files, but not their modes or times. On storage that only
  root can write, such as some SMB shares, exFAT disks and NFS exports, backups
  still run as root and the log carries a `WARNING:` that says what to change.
  Read [Backups run without root](UPGRADING.md#backups-run-without-root) if the
  backups live in a host directory, or before you return to an earlier Compose
  file.
  (thanks @Nitjsefnie, #4710)
- Separate Prometheus alerts report audit table and extension failures.
  [Audit log retention](RUNBOOK.md#8-audit-log-retention) explains how to
  reconcile a partial prune and handle fallback logs.
- An extension's audit sink or workflow hook that sends events outside the
  database must now send them through `run_after_commit` in
  `app.platform.after_commit`, which waits for the change to commit. A sink that
  sends at once can report a change that was then refused, such as a map update
  answered with 400. Existing extensions still load, but keep that problem until
  they use it. Delivery is at most once.
- Fresh cached exports remain available when all export slots are busy.
  GET and HEAD requests for missing or expired exports return 429 with
  `Retry-After` before counting rows or planning a GeoParquet export.
  Each inventory scan stops at 1,000 objects or eight storage pages.
  A small, full cache can trigger cleanup and another scan. Larger caches
  use a limited allowance from the last full cleanup.
- An export parses its `where` filter at most once per request instead of up
  to five times, so a long filter holds up other requests for less time.
  (thanks @Nitjsefnie, #4697)
- Tile cache hit and miss counters now group lookups by `provider` instead of
  `table_name`. [Update custom queries](UPGRADING.md#upgrading-to-138) before rollout.
  Grafana shows the actual error and hit ratios even below one request per
  second. An idle API process can no longer hide another process's database
  pool overflow.
- Two indexes let the refresh metrics collector read the last hour of claims
  and completions without scanning months of history.
- `POST /api/services/stac/import` rolls back the whole batch if the caller
  loses access (401 or 403) or another change keeps the caller's account row
  busy (409). This includes items that succeeded before the final permission
  check. A quota refusal affects only the item that exceeded the limit.
- `POST /api/ingest/register/` returns 409 if it cannot lock the caller's
  account. Retry after the account change finishes. Bulk registration at
  `POST /api/ingest/register/bulk/` still reports failures per table and keeps
  successful registrations.
- Each API process now defaults to four vector render slots and four separate
  raster slots, down from ten each. Set `TILE_POOL_MAX_SIZE` to override both.
  [Check the database budget](RUNBOOK.md#sizing-a-deployment) before scaling.
  Concurrent requests for the same vector or cluster tile share a render
  within each API process. Waiting requests recheck access if the dataset
  changes visibility. Excess requests receive 429 with `Retry-After`.
  At low zooms, the renderer estimates how many features fall in each tile
  so it can sort fewer rows in dense areas and keep the same sample.
- `GOVERNANCE.md` states how long a deprecated REST, map or dashboard JSON,
  manifest or CLI form keeps working: the later of the next minor release and
  90 days.
- `geolens apply` reports the uploads it kept under `kept_uploads`, in the JSON
  report and as a warning in text mode, after a server error, a timeout or any
  network error other than a failed connection, instead of `uncancelled_uploads`.
  The server may still be using them, so they are not cancelled. If the
  connection never opened, the uploads are cancelled as after a refusal.
- The CLI handles a server reply it can't read, such as a proxy's HTML page or a
  body it can't decode, without a traceback, and the exit codes change.
  (thanks @chrishimm, #4660)
  - 5 instead of 1 or 4 when the reply answers a request that may have started
    work, in `publish`, `replace`, `refresh`, `analysis materialize`, `apply`,
    `workspace export`, `arcgis migrate` and `admin users import`. The error
    gives the IDs the CLI knows.
  - 5 instead of 1 or 4 when `publish`, `replace`, `refresh`,
    `analysis materialize`, `apply` or `workspace export` reads the status of
    work the server accepted, or 3 for an unreadable 401 or 403.
  - 4 instead of 1 on most other requests.
  - A lost reply and a refused connection still exit 4.
- `geolens arcgis migrate` and `geolens admin users import` now stop when they
  can't read the reply to a create. They used to go on to the next item or user.
- With `--json`, the commands above set `"status": "unreadable"` when the work
  may have started, so check it before retrying on 4 or 5. There are two
  exceptions. `admin users import` names the user who may exist under
  `unconfirmed`. `workspace export` and `arcgis migrate` don't set it when they
  can't read the status of work they are following. A rerun of `arcgis migrate`
  uses its saved state. `workspace export` resumes a saved export only while
  it's queued, running or ready. In any other state, or when a file of a
  ready export was gone during the download, a retry with `--yes` can start
  a new snapshot without asking.
- `POST /api/ingest/manifest/apply` identifies a spare upload by
  `unused_upload_id` when a dataset is unchanged or only its sharing changes.
  The CLI uses `POST /api/jobs/{job_id}/cancel-upload` to cancel it only
  while it remains unclaimed. Older servers leave the upload in place.
  After a refusal or an interruption, check `uncancelled_uploads` and
  `kept_uploads`.
- Fresh installs and upgrades from the official repository now default to
  the latest stable GitHub Release. Re-running the installer keeps the saved
  image version and Compose project. It stops if an upgrade is still open.
  If the installed upgrade helper is missing or incompatible, the installer
  directs you to [stage the upgrade helpers](UPGRADING.md#stage-the-upgrade-helpers).

### Fixed

- On short maps, feature popups stay still with reduced motion and the arrow no longer covers field values.
- On the dataset map, you can keep editing a shape while it saves and undo
  later edits back to the saved shape. The map asks before discarding a drag
  that changed the shape. A late response can no longer replace your new
  selection or interrupt a drawing.
- If you try to save attributes or delete a feature after someone replaces
  the dataset, the map keeps your unsaved changes to the shape and warns
  you that the data changed.
- In the map builder, elevation icons use the theme's raster colors. New
  layers fade in and panel controls follow the theme's transition speed.
- **Opening the discard dialog stops a drag on the dataset map.** The
  feature stays where you left it as you move the pointer to the dialog.
  Releasing the right mouse button over a vertex after pressing it outside
  the map no longer deletes that vertex.
- **Shift-dragging over a selected shape zooms the dataset map without
  moving the shape.** Pressing Delete on the map no longer removes the
  shape from your current edit. To delete it, choose **Delete feature**
  on the drawing toolbar and confirm.
- If the browser restores graphics while a map is opening, the editor
  and viewer can finish loading the map without a page reload.
- The feature attribute window stays visible when the dataset map is full
  screen. If a save fails, the window shows the error. You can still copy
  your edits if someone replaced the dataset or deleted the feature.
- In Admin, each API key now has a text label showing its status.
- The story editor keeps the title and save status visible on narrow screens
  by moving the controls to the next line.
- On a small screen, open the map description to read the full title and
  scroll through the text with the keyboard. Press Escape to close it.
- Ask AI keeps your place in the conversation when the map gets too short
  for the side panel and the chat opens in a dialog. You can still stop
  a reply in progress and dismiss highlighted results while Map data is
  open.
- On short screens, the map's data table can open full screen so you can
  read a row and reach the filters. The keyword search in the catalog stays
  in view as you scroll through the choices.
- When you press Tab or Shift+Tab in the Map data table, the focused row
  stays visible below the header even on short screens. If the resize
  handle disappears while it has focus, focus moves to Expand.
- In high contrast mode, a check mark identifies the selected sharing
  option even when the keyboard focus moves to another option.
- On the import page, moving through the sources with Tab brings the whole
  name of each source into view, even on a narrow screen. When you confirm
  a single upload, the progress list gets keyboard focus when it opens
  unless you've already moved focus elsewhere.
- The German Unpublish button is no longer cut, and long field labels on the
  dataset Overview no longer overlap their values. In German, French, Spanish
  and Chinese, the refused private-network URL error, extents and several names
  are now translated. Wording, plurals, quotation marks and admin help texts
  are corrected.
- A Shapefile export keeps text in every script. Letters outside Latin-1, such
  as Greek or Chinese, used to become "?", and a column named with them was left
  out of the file without a message. Export again if you need those columns. The
  text was Latin-1 before and is UTF-8 now, and a `.cpg` file in the ZIP says so.
  A script that reads the `.dbf` as Latin-1 must read UTF-8. The format still
  cuts a text value at 254 bytes and a column name at 10, now between
  characters, and up to 100 names that become the same get a number. An accented
  letter takes two bytes, so `propriété` is now `propriét`. The app doesn't say
  when it shortened something: export a GeoPackage to keep everything.
- Saved basemap settings are drawn as soon as a map opens. The background color,
  hidden roads, opacity and label order used to be skipped while the basemap
  was still loading, in the map builder, the viewer, share links, embeds, stories
  and dashboards, until something else redrew the map.
- The OpenFreeMap basemaps show everything their style draws. Since 1.28.0 the sea
  and most main roads were missing from Bright, and town names from Positron.
  Road numbers in both have their shields again.
- The basemap opacity keeps faint basemap layers faint. Before, any change to the
  basemap settings drew them at full strength, such as the woods in Bright.
  Layers whose opacity changes with zoom, such as the parks in Bright, still
  ignore the setting.
- Layers that a basemap's own style hides stay hidden. Before, the default
  settings could draw them, such as 3D buildings on a flat city map.
- Turning off basemap labels hides all labels and icons in the vector basemap,
  including one-way arrows, each time the map opens. Some used to reappear.
- In the map builder, clicking a feature while map tiles are still loading opens
  its popup. Before, the click was ignored.
- A column whose name has a space, an accent, a capital letter or a symbol, such
  as "Straßen Name" or "pop.density", no longer shows empty cells in the dataset's
  Data tab, the map builder's attribute table and the viewer's map data panel. It
  also sorts, filters and saves edits like any other column. The feature write
  API stores values in such columns, where it answered 422, so a PUT that leaves
  one out now succeeds and clears it, as for any other column; `?column=value`
  filters on features, which skipped them, now apply; and distinct values, column
  statistics, related records and dashboard widgets accept them. On OGC API
  Features items, which ignored such a `?Name=value` too, the first request after
  the upgrade fetches the page again. CQL2 filters, `/queryables` and vector tiles
  still leave out a column whose name has anything but A-Z, a-z, 0-9 and
  underscores or starts with a digit; the first two also leave out one that starts
  with an underscore. Color and size by attribute in the style editor, and the AI
  chat, don't use such a column and say why. The lists for heatmap weight and 3D
  height still show it, but the map can't use it. A column the table can't show,
  such as an enum, says so in its cells.
- Writing to a generated column of a table answers 400 with a reason instead of 500.
- Each editable cell in a dataset's Data tab now has a name for screen readers
  with its column and value, such as "Edit plantdate, 2024-05-01" or "Edit
  plantdate, empty". Empty cells had no name and filled ones read only their value.
  After Enter or Escape closes a cell's editor, focus returns to that cell, or to
  the table when the saved row is no longer on the page. It was lost before, so
  the next Tab started at the top of the page.
- Saving a dataset's metadata no longer replaces what someone else saved in the same
  field meanwhile. The page names the field, shows the other value and asks which one
  to keep. This covers the pending edits, the title and the data's start and end
  dates. A visibility or theme category change is refused with a message instead.
  Leaving the page with the question open asks first.
- A dataset's title or data date that couldn't be saved stays in the open editor with
  the reason under it, also when you switch tabs. The editor used to close and the
  typed text was lost.
- The report button no longer covers Save in a dataset's pending edits bar.
- A raster's Access tab names its COG download, and Provenance on a dataset's
  Overview says "1 feature" for a version with one.
- "Create New Dataset" says at the column why its name was refused.
- The Quality Score card on a dataset has a Recompute button for people who can edit
  it, so the score can follow metadata edits.
- The Python example on a dataset's Access tab loads every feature. It loaded the
  first 10 without saying so. For a dataset that isn't open to everyone it shows
  where the API key goes.
- "Click to add" on a dataset's Metadata tab opens the field for typing with one
  click.
- Pressing Enter in the catalog search no longer lets the suggestion list open over
  the results.
- The "Dates covered by the data" filter in search now takes a From and To range
  and applies it with Apply, as "Date Added" does. It used to apply the first
  digit typed for the year and close. In both filters, emptying the two dates and
  choosing Apply removes the filter.
- Messages no longer cover Save and Discard in the bar for unsaved metadata edits,
  and that bar no longer covers the text editor you are typing in.
- Saving pending edits on a dataset now says which field the server refused and
  why, such as a source URL that isn't a web address, and keeps every edit. A
  refused contact or keyword shows one message with its reason, not two without.
- Undo on a dataset's map now takes back one whole edit: a finished drag, a moved
  or added vertex, or the last vertex of a line or polygon still being drawn. It
  used to go back one mouse movement at a time.
- `scripts/seed-showcase.py --prune-userdata --execute` now keeps every dataset
  titled "Manhattan Building Heights", whoever owns it. The Manhattan map
  examples use that layer. (thanks @swastiktawate, #4603)
- `geolens publish` no longer imports only the last layer of a file with
  several and reports success. When more than one has features it lists the
  layers and exits 2, and the new `--layer` option picks one. `geolens replace`
  keeps to the layer the data came from, and needs `--layer` when the file has
  several and that one is missing, empty or not recorded.
- In version 1 and 2 manifests, `geolens apply` lets you choose a file's layer
  by setting `layer` beside `uri` in the dataset's only source. The version 2
  connector schema now accepts this optional field.
- `geolens publish` warns when it detects coordinate or WKT columns in a CSV
  that will become a table without geometry and explains how to import a map
  layer. In text mode the warning goes to standard error.
  `geolens --json publish` includes it in an optional `warnings` list.
- `geolens publish --no-wait` says the import is queued and prints the command
  that follows it, `geolens status --job JOB_ID`, which is new. It used to say
  "Published" and link to a page that doesn't exist. While there is no dataset,
  `dataset_url` in its JSON output, and `url` in the JSON output of `geolens
  analysis materialize`, are null.
- When an import fails, `geolens publish` and `geolens analysis materialize` show
  the job's own reason, and in the JSON output `error_message` has the reason of
  every failure. After a publish the command says who can see the dataset, in
  `visibility` in the JSON output.
- `geolens --json status` writes times with a `T` between date and time, as in
  `2026-12-25T09:30:00+00:00`. It used to write a space. `geolens status --job`
  exits 0 for a failed job, so a script has to read `status`. If you pass an
  empty ID, `geolens status` names the argument (`dataset_id` or `--job`),
  asks for a UUID and exits 2.
- `geolens apply --wait` fills in the dataset ID of each first import, and no
  longer calls a finished one queued, also in `message` in its JSON output.
- When `geolens` can't connect through a proxy, the error names the proxy's host
  and port, without its user name or password. To decide whether to name
  the proxy, the CLI now checks the destination port against `NO_PROXY`.
- Importing a file in a national CRS, such as EPSG:2056, no longer warns about
  geometry outside the Web Mercator bounds when none was removed. Polar data in
  a CRS such as EPSG:3413 gets no warning either: features past 85.06 degrees are
  kept, but the map can't draw them.
- A source column named `gid` keeps its values. Text, decimals, empty or repeated
  values and numbers of 2147483647 or more were lost without a warning, or failed the
  import with only "ogr2ogr failed (exit 1)". They now arrive as `src_gid`, with
  the usual note that the column was renamed. A `gid` with a different whole
  number in every row is still the feature id, unless the dataset already has
  `src_gid`, which then stays. To bring a lost column back, replace the dataset
  with the same file. The key column of a GeoPackage is not a source column, so
  its values are still not kept, whatever its name.
- A KMZ whose main document has folders keeps the attributes of its placemarks.
  GeoLens imported only the standard KML columns from one, without a warning.
  Replace a dataset with the same file to add the missing columns. A KMZ whose
  main document links to other KML files inside it can still lose attributes in
  folders and the main document's own placemarks, and the import now warns about
  it. It also names the KML files in a KMZ that it didn't read.
- A CSV or Shapefile whose text isn't UTF-8 now fails with that reason and says
  how to save the file, instead of "ogr2ogr failed (exit 1)". So does a KML or
  KMZ in an encoding that GDAL can't read.
- OGC, STAC and DCAT links and the connection snippets now use your address when
  you set only `PUBLIC_APP_URL`. Both compose files filled in
  `http://localhost:8080/api` for an unset `PUBLIC_API_URL`; it now defaults to
  `PUBLIC_APP_URL` plus `/api`, and a `PUBLIC_BASE_URL` set on its own works
  again. See [Check the public API address](UPGRADING.md#check-the-public-api-address).
- `POST /api/query/` and the MCP `query` tool answer 422 and say what is wrong
  when PostgreSQL refuses the caller's SQL, such as a misspelled column or table
  alias, or a function given the wrong types. They used to answer 500 "Query
  failed". A dataset whose table is gone answers 404, like a table that doesn't
  exist.
- Ask AI no longer writes the regular expression operators `~` and `~*`, which
  GeoLens refuses in a query. It uses `ILIKE` and `SIMILAR TO`.
- SQL pasted from a document, with non-breaking spaces between its words, runs.
  Comments are dropped before the query runs.
- A cast in a caller's query can name the common types of PostgreSQL, PostGIS and
  pgvector only, and the refusal names the type. Compare an enum column as text, such
  as `status::text = 'open'`.
- A caller's query can read a field from a table or its alias only, not from an
  expression, and can't call a function in FROM. An alias or CTE called `data`
  can't qualify a column. A name that starts with `pg_` can only be a column written
  with an alias of its table. A column named like a refused function of a whole row,
  such as `json_agg`, has to be written without its table or alias.
- A caller's query has to write a named argument with `=>` instead of `:=`, an
  operator without `OPERATOR(...)`, and a table without the database name. It
  can't call `JSON_VALUE`. [Check your saved
  queries](UPGRADING.md#upgrading-to-138).
- A dataset title still being typed is no longer saved to another dataset after
  browser Back or Forward. The title editor, the header menus, the Unpublish,
  Delete, Re-upload and Create VRT dialogs and the AI chat now close when the
  page changes dataset.
- Ticking several theme categories quickly on a dataset's Metadata tab no longer
  keeps only the last one. Each save now sends every box that is ticked.
- License can be edited on a dataset's Metadata tab, and the "License is
  required" check links to it. Before, only the API could set it, so that check
  could block publishing.
- "Save details" in a story's Details dialog now saves group access at the same
  time. Before, the dialog closed and dropped the group change, so a group
  removed from the list could still read the story. The separate "Save groups"
  button is gone. If the save fails, the dialog stays open with both drafts
  and says what went wrong. Picking Private on a story shared only with groups
  removes those groups. If someone else added a group in the meantime, the
  dialog names the groups that can still read the story.
- Saving a map's groups warns you if someone else changed its visibility.
  Closing the story or map sharing dialog with Escape, X or a click outside
  asks first when a sharing change isn't saved. A dataset's Access tab keeps
  an unsaved group change when you switch tabs.
- When you add groups to a restricted story, the Details dialog names datasets
  in its maps that you can read but at least one new group can't. Members of
  those groups could otherwise open an empty map without knowing why.
  `PUT /api/stories/{id}/groups/` returns that list in `hidden_datasets`.
- An API key that stopped working because its account's role, password, sign-in
  method or status changed is no longer shown as active. Settings, the admin's
  Edit User dialog and a dataset's write keys now mark it as stopped and say why.
  A dataset's owner sees that someone else's key stopped, but not why. The three
  API key lists return `stopped_reason`, and `is_active` still means only that
  the key wasn't revoked.
- A signed-out visitor who opens a link to a dataset they can't see gets a Sign
  in button. That button and the header's Sign In return to the same page
  afterwards, also with single sign-on.
- For a dataset that isn't public, the curl, Python and QGIS examples on its
  Access tab now say that they need an API key. Signed-out visitors no longer get
  an empty Validation Status card on the Metadata tab.
- Revoking several embed tokens at once from the admin page no longer answers 500
  when all of them were replaced or revoked meanwhile. It reports none revoked.
- In the map builder's share dialog, Regenerate on an embed token and Regenerate
  link replace the tokens in one request, so a failure or a page reload no longer
  loses the embed token's allowed domains, nor a domain another tab adds
  meanwhile. On an all-public map, Regenerate link now replaces an unrestricted
  embed token instead of only revoking it. The new routes return the raw tokens
  they create and change nothing if they refuse: `POST /api/maps/{id}/share/rotate/`
  and `POST /api/maps/{id}/embed-tokens/{token_id}/rotate/`.
  (thanks @Nitjsefnie, #4692)
- Newly built CSV exports, and newly built filtered exports in every format, go
  by the table's current columns, not the stored metadata, as GeoParquet already
  did. A filter on a column the table no longer has answers 400, and a filter on
  a column that the metadata missed works. A CSV with `xy=true` adds no
  coordinate columns when the table has its own `longitude` or `latitude`, and
  adds them when only the metadata still names one. Negative numbers in a
  numeric column that the metadata missed are written unchanged. If a column
  changes outside GeoLens, an identical GET or HEAD can still use the cached
  file for up to 60 seconds. (thanks @Nitjsefnie, #4654, #4688)
- The CLI refuses a token or API key that has surrounding whitespace or
  non-ASCII characters. `geolens login` stores nothing and keeps the previous
  login. A saved value or `GEOLENS_TOKEN` like that, or a saved value that isn't
  a string, gets a usage error that names the input, where a non-ASCII value
  used to end in a traceback. All exit 2 in text and JSON modes, the value isn't
  printed, and `geolens logout` still clears the saved login.
  (thanks @chrishimm, #4662, #4664)
- The CLI reads `config.toml` and a `refresh --auth-file` as UTF-8, so a
  non-ASCII value in them is no longer misread on Windows. A file saved in
  another encoding, such as Windows ANSI, has to be saved again as UTF-8.
- The CLI reports an unusable proxy (`HTTP_PROXY`, `HTTPS_PROXY`,
  `ALL_PROXY`, `NO_PROXY`) or CA bundle (`SSL_CERT_FILE`) setting with one
  error line naming the setting family and exit code 2 in text and JSON modes
  instead of a Python traceback. Proxy URLs, credentials, paths and exception
  text stay out of the output, the saved login is left unchanged, and
  `geolens logout` still clears it locally. (thanks @chrishimm, #4663)
  The retry that follows a token refresh reports it the same way.
- Handled SDK errors in the CLI are reported as a JSON error object
  under `--json`, with any configured credential mask applied.
  (thanks @swastiktawate, #4604)
- On the Structure tab, tabbing through a field description without changing
  it no longer overwrites someone else’s edit. If a save fails, you can retry
  without retyping your changes.
- Field titles, descriptions and units on the Structure tab stay editable when an
  administrator turns off dataset editing. That setting now hides only the
  controls that add or remove columns there, as the server already allowed.
- The MCP server refuses a `GEOLENS_INSTANCE` address that contains a username
  or password, names no host, or whose port isn't a number from 0 to 65535,
  without repeating the address. Before, it sent the username and password as Basic auth,
  replacing a configured `GEOLENS_TOKEN`, and wrote them to its log. Remove them
  from the address, set `GEOLENS_API_KEY` or `GEOLENS_TOKEN`, and change the
  password if those logs are shared or kept. If you used them to pass a proxy
  that asks for Basic auth, the MCP server has no other setting for that.
- When a version 2 publish manifest sets a map's view, GeoLens limits zoom
  to 22 and pitch to 60 degrees. The dry run and the publish both report
  warning `A076` with the values that changed. Views kept from an earlier
  edit stay as they were.
- Saving a map in the builder no longer replaces a stored view that nobody
  moved. The builder opens zoom levels below 2 at 2 and shifts a view near a
  pole or in a very tall window, and a save of any other edit used to store
  that shifted view.
- The map builder takes a new picture when you reopen a map whose stored version
  changed since its last automatic picture. Before, a map that lost its picture
  because you added a layer and left without saving stayed without one until you
  saved it or reloaded the page.
- Publishing an unchanged version 2 manifest entry again now sets the dataset's
  sharing back to the `visibility` and `groups` it names if someone changed them
  in GeoLens. Before, GeoLens answered `skip` and the change stayed, so a group
  the entry left out could keep access. The answer is `update`; the data and
  other edits made in GeoLens are left alone. If the data was changed in GeoLens
  since the last publish, the entry only takes access away. If the sharing can't
  be put back, the answer is still `skip`, with the reason as a warning. While
  another change holds the dataset, the answer is `dataset_busy`. An entry that
  names neither field keeps the current sharing.
- Publishing an unchanged version 2 manifest entry again now says so with `A053`
  if the dataset's data was changed in GeoLens since the last publish. Before,
  GeoLens only said "unchanged", though the data no longer matched yours. The
  message has severity `info`, because nothing is overwritten: it says that your
  data wasn't sent again, that GeoLens kept its version, and how to use yours
  instead. A dry run says the same. `A053` is still a warning when a publish
  replaces data changed in GeoLens, or keeps narrower sharing than the entry
  names.
- A publish key can now change a raster's title, description, tags, collection,
  status or groups through a version 2 manifest. It was refused with `A054`,
  because the entry counted as a replacement of the raster. GeoLens now compares
  the file's checksum with the file the raster was made from, updates the details
  if they match and leaves the data alone. If both entries omit the checksum,
  GeoLens can match the file by address when the last publish used 1.38.0 or
  later and the address contains no credentials. In that case, changing details
  such as the title triggers warning `A054` because GeoLens didn't read the file
  again. Changing only visibility or groups skips this warning. A new address
  requires a matching checksum. GeoLens still refuses a different checksum,
  a change to `crs` or an update to data changed in GeoLens since the last
  publish.
- When a publish changes a dataset's details or sharing without importing its
  data, the dataset's history now names the fields that changed. It used to name
  only the visibility, even when that stayed the same.
- A publish key's publish that adds, removes or moves a layer no longer leaves
  the map's card without a picture. Such a change withholds or clears the stored
  picture, and the key was refused with `A072` when it sent a new one. A publish
  key may now replace a thumbnail or preview image that GeoLens no longer shows
  because the map's datasets changed; one still in use stays refused.
- When a publish keeps the map's styling (`A070`) and the layers end in another
  order than the one sent, the message now says that they kept their places. If
  you added a layer, it also says that the new one can be lower than you put it.
- A version 2 publish that changes the name of an existing map now says so in new
  warning `A078`, with both names, in a dry run too. It used to rename the map
  and update its layers without a word.
- The warnings of a version 2 publish use plain words that fit any desktop
  program. They no longer name an "Organization" level, a `styling` value, an API
  route or a sign-in that a program with an API key doesn't have. The codes are
  the same.
- Publishing an elevation raster with a color ramp now answers info `A062` on its
  layer, in a dry run too: GeoLens draws elevation as shaded relief and doesn't
  show the ramp. Before, the map turned gray and no message said why.
  A dry run that also creates the dataset can't tell yet whether the raster holds
  elevations, and says so.
- One version 2 publish can now lower the sharing of a dataset and of the maps in
  the same request that show it. It used to refuse the dataset with `A056`. A map
  loses readers first and keeps that sharing even if the dataset is then refused
  or its job fails; if the map isn't written, info `A077` says who could still
  see it. Shared maps the request doesn't lower, and swapping one group for another,
  still block the dataset. `A056` now names the level the dataset keeps.
- A map layer that names, by key, a dataset whose entry failed in the same version
  2 publish now answers `A052` with "its dataset couldn't be published". It used
  to say that the dataset didn't exist, hadn't finished publishing or couldn't be
  read.
- The API description of a manifest apply result now says what `visibility`
  and `groups` mean while a job that another account accepted from a held run
  is pending: `visibility` does not yet count the groups the job shares with,
  and `groups` are the dataset's current groups, or empty when `visibility`
  reads `private`.
- When a version 2 manifest entry changes only a dataset's sharing and more
  people can now see the dataset, the apply says so with warning `A057`. Only
  the dry run did before.
- A publish that changes only a dataset's sharing no longer clears the import
  warnings on the dataset page: `GET /api/jobs/by-dataset/{id}` leaves such
  jobs out. One that ran before the upgrade still hides them until the next
  import.
- On the Structure tab, if someone changes or replaces a field while you
  edit it, you can review the current value and keep or discard your draft.
  Attribute responses now include `attribute_version`. Pass it as the optional
  `expected_attribute_version` query parameter when updating or resetting
  field metadata. A mismatch returns 409 with `detail.code` set to
  `attribute_changed`, and a removed field returns 404. Requests without a
  version work as before.
- The data and field tables keep a refused edit while you switch dataset tabs,
  so you can copy it before reviewing the other person's change. A save that
  fails for another reason keeps your text too, even after you open another
  cell. Leaving the dataset asks first while an edit is unsaved.
- The story reader's chapter tab strip keeps a thin horizontal scrollbar below
  the tabs instead of drawing it over the chapter titles when the tabs
  overflow, and pads the tabs so the keyboard focus ring is not clipped; the
  fade masks at the strip ends still show there are more chapters.
  (thanks @chrishimm, #4612)
- A `config.toml` that isn't valid TOML, has the wrong shape or can't be read
  now stops any command that needs the stored default instance with exit code
  1 and names the file. `--instance` and `GEOLENS_INSTANCE` still work, and
  `geolens login` refuses to replace the file. Before, invalid TOML was read as
  no config (exit 2 or 3, and `login` replaced it), most other cases ended in a
  traceback, and a non-string `username` was ignored.
- Opening a public page while signed out no longer checks an earlier
  analysis job for a new thumbnail. The check resumes after sign-in.
- An empty `--token` or `--api-key` exits 2 instead of prompting.
- MCP tools report a success status whose body isn't JSON as an error naming
  the API path, instead of a JSON decode error. Map tools also say the change
  may have been made, and what to check before trying again, after a non-JSON
  success, a 500, 502 or 504, an undecodable reply or redirect loop, or a
  timeout or dropped connection once the request was sent.
- Editing a feature saves only the attributes you change. Each new feature
  starts with a fresh form, and selecting a feature without moving it no
  longer rewrites its coordinates. The data table also checks that the
  dataset still uses the same table before saving a cell.
- A dataset's Change History includes an edit you just made. It used to show the
  list from before the edit for up to two minutes.
- The attribute table no longer offers editing on a dataset registered from a
  view that PostgreSQL can't update or delete through, such as a join view or
  a materialized view. Pages of such a view also load faster for editors,
  because GeoLens no longer computes row versions for them. An edit sent
  through the API anyway answers 400 instead of 500.
- The Python SDK keeps the 1.37 positional argument order for dataset,
  retention, OGC collection and record responses.
- The Collections page can find and sort collections beyond the first 200.
  `GET /api/catalog/collections/` accepts `search`, `sort_by` and `sort_dir`
  and returns the matching total. The API still lists new collections first
  by default.
- Sending `"description": null` in a collection PATCH clears the description
  and records the change in the audit log. Renaming a collection to an
  existing name returns HTTP 409.
- A collection's date range stays open when a visible dataset is ongoing.
- When the server refuses a dataset's start or end date, the Metadata tab keeps
  the date you typed and shows the reason under it.
- `geolens apply` can replace a raster from a local file when its owner is at
  the storage limit. For a version 2 manifest, the CLI sends the dataset key
  with the upload. The two upload endpoints accept it as the optional query
  parameter `manifest_dataset_key`. An upload that receives credit for the
  existing raster can only replace that raster through the manifest.
  The file size limit and the storage check on the converted raster still apply.
- Record distributions accept `ogc_wms` and `ogc_wfs` as aliases for
  `ogcService` on create and update. Unsupported types return HTTP 422.
  Duplicate errors now name all four matching fields, including the URL.
- The dataset page loads up to 500 contacts, keywords and distributions instead of
  100, and says "Showing 500 of 612" when there are more.
- Before you delete a column, the Structure tab now counts saved maps that
  use the column in a popup title, label or icon template.
- Renaming a column now updates the saved map layers that use it, in styles,
  filters, labels and popups, and whoever owns the map. The audit log and the
  map's history record it. `PATCH /api/layers/{id}/columns/{name}/name` returns
  how many maps changed (`maps_updated`). It also returns how many were left as
  they were (`maps_not_updated`), because their dashboard reads the column or
  because a layer that mentions the old name can't be rewritten. A rename answers
  409 while one of the maps is being saved, and a map builder tab opened before
  the rename gets a 409 when it saves. Restoring an older version of the dataset
  brings back that version's column names, and the maps keep the new one, so they
  no longer match. Renaming the column again is normally refused, because the new
  name's metadata is kept. Restore the renamed version while it is kept, or pick
  the column again in each map.
- Changing a column's type also refreshes its sample values.
- Asking for the values of a column that doesn't exist answers 404, not 503.
- Adding or renaming a column to a name PostgreSQL keeps for itself, such as
  `xmin` or `ctid`, answers 422 with the reason, as the other reserved names do.
- The Structure tab asks you to review a column again if another edit in
  GeoLens changed the data or replaced the column while you were deciding
  whether to delete it. The column references API returns `column_version`.
  Pass it as `expected_column_version` on DELETE to get a 409
  (`column_changed`) when the preview is stale. The parameter is optional.
- Adding a column named `id`, `fid`, `ogc_fid` or after a PostgreSQL system
  column, such as `xmin`, now says that the name is reserved before it is sent.
- A dataset's time period can't be saved ending before it starts. The API
  answers 422 and says which dates to change, where it used to answer 500.
- A translation can't be stored in the language that another save has just made
  the record's main language.
- Collection and metadata edits can refresh the catalog cache with one
  database connection.
- Restoring a database with `scripts/restore.sh` isolates its cached tiles and
  downloads from earlier edits, even when the same version numbers recur.
  For a [full restore](RUNBOOK.md#step-by-step-full-restore-db--object-storage),
  use `--keep-stopped` to keep workers from processing pending deletions
  before you restore the files. The extraction command now checks that
  `upload_staging` is empty so files from a later backup cannot mix with
  the restored data.
- The worker retries storage cleanup if a dataset deletion commits and the
  API exits or the object store fails.
- A missing or emptied staging volume can no longer displace the last backup
  with files, even if cached downloads remain. Backups also fail if the
  archive lacks a local file the catalog references. They keep the remaining
  files in a partial archive for
  [individual recovery](RUNBOOK.md#what-each-backup-cycle-captures).
- Dev stack checks start faster with long `.env` files, especially on macOS.
- `docker compose stop` and `docker compose restart api worker` give the API and
  worker up to 30 seconds to finish requests and jobs. Both services used to be
  killed at once, because the stop signal never reached them. `docker compose
  restart` without service names stops the database at the same moment, so use
  `stop` and then `start` for the whole stack. The API, worker and migrate
  containers now also have the `KILL` capability. If you override the API or
  worker command with `sh -c`, start it with `exec`.
- Stopping an idle backup container no longer waits for Docker to force-kill
  its scheduler; the backup image uses SIGTERM rather than PostgreSQL's SIGINT.
  (thanks @Zabeeh-Ullah-Dev, #4711)
- Prometheus alerts when all worker targets disappear from discovery for two
  minutes, even if the API stays up.
- A one-off command in the API container that replaces the entrypoint, such as
  `docker compose run --entrypoint`, no longer fails because the Prometheus
  metrics folder doesn't exist yet.
- Under `umask 077`, fresh installs and prebuilt upgrades now give containers
  read access to the release files they mount. See
  [recovery for existing checkouts](UPGRADING.md#unreadable-bind-mounts).
- A web page on another origin that sends an API key can now read
  `GET /settings/feature-flags/`, as `GET /capabilities/` already allowed. The
  answer holds four instance settings and nothing about a user. It takes no
  cookies, and the other settings routes stay closed.
- API key descriptions now list the read-only POST routes and explain how
  a publish key can update a map through a version 2 manifest. Settings no
  longer says that a publish key can't update an existing map. Permissions are
  unchanged.
- `scripts/upgrade.sh` keeps the first verified dump and its database revision
  across retries. A failed or unconfirmed migration leaves the API and worker
  stopped. [Archive the rollback record](RUNBOOK.md#archive-the-rollback-record)
  after verifying a successful upgrade, or before starting any writer after a
  rollback.
- `scripts/upgrade.sh` no longer retries an open upgrade while the API or worker
  may be running, and asks on a terminal whether anything has written since the
  failed attempt. After a rollback, [archive the record](RUNBOOK.md#archive-the-rollback-record)
  so the next attempt takes a new dump that includes later edits. The printed
  rollback steps now start the old worker only after you check
  [retention rules and queued jobs](RUNBOOK.md#start-the-old-worker-last).
- `install.sh --help` prints the options instead of starting an installation,
  and an unknown option stops it with exit code 2.
- An installer or `scripts/upgrade.sh` run that is interrupted, also by a closed
  terminal or pipe, releases its lock unless a migration may still be running.
  In that case the next run says how to check and how to clear the lock.
- On a first attempt, `scripts/upgrade.sh` tries to restart the previous release
  and checks both writers for readiness if interrupted or if its output pipe
  closes after it stops the API and worker but before it saves the rollback
  record. Once the migration succeeds, a closed output pipe no longer stops
  the new release from starting.
- `scripts/upgrade.sh` no longer builds or starts `db` when you use an external
  database and your Compose override removes `db` or puts it in an inactive
  profile. Before, a removed `db` could stop the upgrade, and an inactive one
  could be started. If `db` is still active, the script updates it as before.
- The installer and upgrade script check that the migration completed and
  all services in the active Compose profiles are present. Both the API and
  worker must pass `/health/ready` before either script reports readiness.
- `PUT /api/maps/{id}` accepts `expected_layer_ids` from the last map read.
  Resending a layer whose dataset you can no longer read returns 403. If
  access checks pass and the readable layers have changed, a layer or
  dashboard replacement with these IDs returns 409 `stale_write`. The builder
  sends the IDs for dashboard edits and ArcGIS migration sends them on updates.
- When two people edit the same feature, the second editor can review the
  conflict without losing their draft. Edits to other features can still
  save. Editors get `feature_version` on single reads and updates. Send
  `expected_feature_version` on PUT, PATCH or DELETE to check it. The rows
  API accepts `with_feature_versions=true` and returns `feature_versions` in
  row order. A null version means the server could not identify the row
  reliably. For batch deletion, send `expected_feature_versions` in the same
  order as the IDs. A stale version returns 409 (`feature_changed`)
  and cancels the whole write. All version checks are optional for API clients.
- When a concurrent edit prevents GeoLens from recording which layers or
  terrain an editor saw, `GET /api/maps/{id}` returns 409
  `catalog_lock_conflict`. Retry the read. Reopening an unchanged view
  skips this write.
- Older clients can still remove visible layers and widgets with only
  `expected_updated_at`. GeoLens remembers which layers and terrain source
  it showed each editor at that map timestamp. Send `expected_updated_at`
  when adding or removing layers or setting sharing groups to carry that
  information forward. Without it, only a newly added layer counts as seen,
  even if the group list stays the same or a bulk delete finds no matches.
  If a later save could remove something the draft never showed, it returns
  409. Review the map detail response and send all its layer IDs in
  `expected_layer_ids`. A map list shows when a map changed but cannot
  tell you which layers a draft contains.
  To confirm a terrain removal, send its `source_dataset_id` in
  `expected_terrain_dataset_id`, as the builder does. A layer list alone
  cannot confirm a standalone terrain source. Hidden layers keep their
  widgets and terrain binding. Unconditional saves still work.
- MapLibre style imports now insert layers in one batch. Shared maps read
  map settings once and leave private builder notes out of the query.
- After a temporary access check failure, the map builder keeps unsaved edits
  hidden until it confirms you can still edit the map.
- Saving a dashboard twice in quick succession now stores a panel moved back
  to its original position, even if the first refresh is still pending.
- If a story publishes but its draft fails to refresh, the editor confirms
  publication and lets you retry the refresh without publishing again.
- OGC Records identifies Shapefile downloads as `application/zip`. Tables
  list CSV as their only bulk download. OGC API Features still serves table
  rows as GeoJSON.
  Existing download URLs and format parameters still work.
- The map builder reduces oversized PNGs to fit the legend and source credits
  and tells you when it reduced the image.
- The dataset's Data tab scrolls sideways to reveal column sort buttons
  when you reach them with the keyboard.
- The Data tab goes back a page when the next page turns out to have no rows,
  instead of saying that no rows match.
- The drawing toolbar and the discard notice stay inside the dataset map on
  narrow and short screens.
- Tenant ownership adoption now accepts a reader with table access and no
  sequence privileges. Applying adoption removes old reader grants on sequences,
  so a reader cannot advance a table's next ID.
- Maps wait for the site's basemap settings before contacting a provider.
  When a provider is missing or its style fails to load, data layers still
  appear against a blank background. Readers can retry the basemap.
  Custom basemaps keep their fill patterns.
- Dataset previews wait for a signed URL before requesting vector tiles.
  If the token request fails, readers can retry the preview.
- A raster dataset's page is much less likely to leave gaps in its map preview
  when the server is busy. A tab loads at most six preview tiles at a time and
  retries a 429 answer up to twice.
- Maps, stories, dashboards and embeds also retry a raster tile up to twice when
  the server is busy. Before, that part of the map stayed blurred until the
  reader moved it.
- Signed-in readers start loading the map viewer during the access check.
  Maps with many distinct sources spend less time preparing tile requests.
- If a language download fails, GeoLens opens in English and remembers your
  choice. If the app itself cannot load, a retry button appears.
- In Admin settings, GeoLens asks before you reset role permissions, regenerate
  all embeddings or remove custom basemaps, allowed origins or story sites.
  It also asks before a reset deletes data, changes a public address, the AI
  service, a request rate or a per-user limit, or loosens a sign-up, publishing
  or sharing rule. For simple values, the reset shows the current value and
  the default.
- The Permissions tab offers managing users and settings to administrators
  only, as the server does, so a save is no longer lost to a right that can't be
  given. The import page, the Create menu, collections and the dataset page now
  follow the rights an administrator set for a role instead of its name. A role
  that may create layers but not upload keeps the STAC and database sources.
- If the dataset page can't check your permissions, you can click "Try again".
  The page no longer says you lack permission to edit while the check runs.
- Admin > Jobs finds the jobs whose original waits on an archive hold: a status
  filter lists them, the list marks them "Complete, archive on hold", and the
  open row names the place where the job records the upload.
- When the server refuses a change on the General, Authentication, Storage or
  Network settings, or a sign-in provider, the form names and marks the field.
- Admin > Config Operations says that the exported file contains the API keys of
  custom basemaps.
- The admin overview reports whether a background worker runs, and no longer
  says "All Systems Operational" while imports wait for one.
- Small repairs on the admin pages: creating a user says whether the username or
  the email is in use, approving a sign-up preselects the role set for new
  sign-ups, an empty job list says whether filters caused it, Settings > Map
  states the limits of the default view, embeddings can't be started without
  their API key, and deleting an empty group no longer speaks of its members.
- Published Maps also lists nonpublic maps while an active embed token still
  serves their data.
- In Admin settings, resetting a field no longer erases text you type while
  the reset finishes, even if you switch tabs and come back.
- Every form that takes a new password says what makes a strong one, and a
  refusal says what is missing. The browser no longer names 8 characters as the
  minimum.
- A new map opens at the default view set in Settings > Map. The builder no
  longer offers a basemap an administrator switched off, except on a map that
  already uses it, where it is marked as switched off. A custom basemap appears
  by its name.
- Sign-in says when an account waits for its email address to be confirmed, or
  when you declined at the sign-in provider. A refused configuration import
  names the setting or provider.
- Most French and Spanish counts of features and rows use their wording for a
  million, such as "de lignes" and "de filas". So do some counts of other
  things, such as matching maps on the search page.
- The admin user list now translates roles and unlimited storage. The German
  dataset menu includes “Mehr” in its accessible name, and the problem reporter
  announces the full error count even when the badge shows “9+”.
- Screen readers announce search failures before the error count.
- Signing out or switching accounts clears cached results and captured errors
  even if the profile never loaded. Late request and upload failures stay out
  of the next session's problem reports.
- If a session takes a few seconds to restore, the catalog repeats any search
  still in progress so the results include records visible after sign-in.
  The map builder also waits for the signed-in view before loading terrain.
- Catalog search announces empty suggestions and keeps keyboard focus in the
  search box while you browse matches. Layer and basemap drag handles now have
  a 24 by 24 pixel target.
- Dragging a basemap, layer or group by its handle works on touchscreens. You
  can still swipe over the row to scroll.
- The first in-page link you follow after loading a page, such as "Go to field"
  on a dataset, scrolls to its target instead of jumping back to the top.
- The `email_not_verified` sign-in error now asks you to verify your email with
  your provider. It no longer assumes you have a GeoLens account.
- `/sitemap.xml` answers 404 instead of the app's page.
- Map and dataset chat now send a completed answer in one event while token
  accounting finishes. If the provider disconnects before reporting how the
  reply ended, chat shows an error. The 90-second deadline also stops a stalled
  provider.
- Embedding backfills load up to 128 records at a time with the built-in
  catalog and read raster metadata in batches. Progress includes records
  skipped because they have no text.
- GeoLens waits for the deployment mode before requesting or showing detailed
  AI status. If the lookup fails, editors with chat access can still check
  whether chat is available.
- Saved analyses preserve attributes from materialized views. Spatial joins
  can transfer those fields, and dissolve can group by them.
- A clip preview stops processing features once it has enough matches.
  Saved clips can use the source's spatial index for each mask piece.
  Overlapping masks still return one feature per matching source row.
- Analysis jobs now stop while writing rows once the output exceeds 2 GiB,
  instead of only after building it. The worker checks the size again after it
  builds the indexes.
- OGC API Features reports an exact `numberMatched`, even for filters that
  match more than 20,000 rows. The MCP `get_features` tool labels estimates
  from older servers as `numberMatchedEstimate`. REST and OGC feature totals
  reflect changes made directly to registered tables and views.
- REST and OGC feature pages skip rows with null IDs and respect `limit`
  when several rows share an ID. Sources without a unique ID use offsets.
  OGC reads each page from a view once, even when it streams large rows
  in separate batches.
- REST feature links keep the page size, filters and `include_geometry=false`.
  STAC search links preserve invalid IDs. A POST search keeps its request
  body when an ID is empty or contains a comma.
- A group removed in the same save as a story edit cannot see the new
  details. `PUT /api/stories/{story_id}/groups/` now
  accepts an optional `details` object and returns the updated `story` when
  it does. To share maps with a restricted story's groups during a combined
  save, review the 409 `maps_narrower_than_story` response. If you can share
  all the maps, retry with `confirm` set to `share_maps` and `confirmed_map_ids`
  set to the IDs from `detail.maps`. A changed list returns a new 409. If no
  maps need sharing, retry without confirmation. Group-only requests can still
  omit the IDs.
- Saving the groups of a dataset or story no longer undoes a change someone
  else made to its groups or visibility since the page loaded. It used to give
  a group back the access an administrator had just removed. The page now says
  that the sharing changed, shows it as it is and keeps your own change to save
  again. `PUT /api/datasets/{dataset_id}/groups/` and
  `PUT /api/stories/{story_id}/groups/` take optional `expected_group_ids` and
  `expected_visibility`, and answer 409 `stale_write` when either no longer
  matches. Requests without them work as before.
- The Access tab of a private dataset says that the groups in its list can't
  open it, and one button shares it with them again.
- After a group regains access to a dataset, newly signed vector, cluster and
  raster tile requests no longer return 403 while cached permissions expire.
- Vector and cluster tiles, cache seeding and the infrastructure panel honor
  the tile lifetime in Storage settings. A dataset override takes precedence.
  Zero bypasses the tile byte cache and sends `Cache-Control: no-store`.
- Vector tile links in catalog records, a record's distributions and the DCAT
  feeds carry the dataset's content version (`_v`), so a client that rereads
  one after an edit doesn't get tiles its cache kept from before it.
- GeoLens can now check service layers that contain curved geometry, such as
  circular arcs. This check used to fail during a refresh or replacement.
- A failed refresh updates the dataset's source health. A web service, STAC
  catalog or SQL Server table that stopped answering used to stay "Healthy"
  beside a new "Last checked" time, or keep its old time. It now reads
  "Inaccessible" with the reason, or "Missing" when a service answers that the
  data is gone. A failure on GeoLens's side, such as its outbound policy, leaves
  the status alone.
- Checking an ArcGIS source reads any error the service returns as
  "Inaccessible". A removed service answers HTTP 200 with the error inside, and
  the check called that healthy.
- A rerun of `geolens arcgis migrate` uploads a web map's missing thumbnail
  only while the GeoLens map is as the command last left it. Otherwise it
  uploads nothing, and a note on the item says why.
- In `multi_tenant` mode, streamed reads use the tenant role for every
  batch. Refreshes can compare incoming rows with live data and skip a
  new version when the data is unchanged.
- In `multi_tenant` mode, vector imports can detect geometry before the
  reader has access to the table. Replacements can record the previous
  version without giving the data writer access to the catalog.
- When a vector replacement keeps the live table, the reader loses access
  to the discarded copy before the job commits.
- A failed raster replacement can no longer delete the original file kept by
  a successful retry with identical bytes.
- An import that still owes the archive of its original, and whose staged
  upload is gone, is no longer retried every four hours without end. After a
  day it goes to review with a reason, and an administrator decides what to do
  in **Admin > Jobs**. Nothing is deleted.
- Checking an import job's status no longer drops the leftover staging tables
  of other jobs while the request waits. The background sweep removes them, so
  a stale job's own table can stay for about five minutes longer.
- `POST /api/ingest/commit-fan-out/{job_id}` keeps the child job ID when a
  worker starts before the queue acknowledges dispatch. Repeating the same
  request returns the existing IDs without importing the layers twice.
  The import dialog shows which layers are awaiting confirmation and
  tracks their jobs separately from layers that failed to queue.
- If `geolens apply --wait` loses contact with the server or you interrupt
  it after the manifest was accepted, the CLI still prints the job IDs and
  new share links. Save those links before retrying. The server only returns
  them once. If a later step fails, the JSON report identifies the step
  in `failed_stage` and includes the CLI exit code in `exit_code`.
- Import workers send failure notices only after recording the failure.
  A late error after cancellation no longer triggers a false alarm.
- A `SECRET_ENCRYPTION_KEY` or `SECRET_ENCRYPTION_KEY_PREVIOUS` that holds a
  non-ASCII character now works at SSO sign-in. Before, GeoLens started with it
  and failed at the first sign-in. Keys that already worked are unchanged.
- Opening a search link applies its filters before the first request, so
  results from an earlier search no longer show first.
- The numbers beside the catalog filters follow the chosen dates and collection.
  They used to count datasets outside them too. The collection picker uses
  the new `include_other_collections=true` option on `GET /api/search/facets/`
  to show alternatives even when the chosen collection has no matches. Only
  the `collections` counts ignore `collection_id` with this option. By default,
  all counts still respect `collection_id`.
- On tablets and phones, a new area picked in the filter sheet had no effect
  while a drawn polygon was applied. It now replaces the polygon.
  (thanks @Nitjsefnie, #4748)
- Paging with the keyboard keeps focus when Previous or Next becomes disabled.
- When part of a shared map or the map builder fails to download, the page
  offers a reload instead of staying incomplete.
- In the map builder, Add layer in a folder's menu keeps the Add Dataset dialog
  open and puts the datasets in that folder. The dialog used to close again at
  once. A layer added to a folder, from the menu or by dragging, keeps its place
  after a save and reload. So does a layer added at the top and moved to the
  bottom before the first save, and a duplicated layer. A layer duplicated in a
  folder that you ungroup before saving no longer returns to that folder.
- The map builder no longer scrolls into blank space when a map has a dashboard.
  Tab strips fade only where more tabs are hidden, your own API key list in
  Settings keeps a stable order with revoked keys last, and a missing dataset's
  page says why it may not open. Map history and the DuckDB snippet scroll with
  the keyboard.
- When the builder's side panels squeeze the map, the legend narrows, then
  folds to its button, so it no longer covers the panel beside it. It is hidden
  while the map is less than about 100 px wide.
- The sign-in page has one top-level heading, and headings on the Import page
  and admin settings tabs no longer skip a level.
- Published Maps names its details column, and dashboard widget previews in
  the builder are no longer landmarks that share one name.
- The finish card for uploaded files shows each file's import warnings, as File
  URL and Service URL already did, and marks that file **Warnings** instead of
  **Ready**. It also flags empty imports and shows when GeoLens had to
  choose a different table name.
- The import review lets you replace a detected CRS. When a vector file or
  raster has no CRS, the review says so and asks for its EPSG code before the
  import can start. If the preview finds geometry outside the longitude and
  latitude range in a file read as EPSG:4326, it warns that the import would
  drop that geometry. The review names layers that need a CRS or whose CRS
  GeoLens couldn't check. Import those layers one at a time. Clear any CRS
  override for a single layer before importing all layers together.
- Preview and import now refuse a zipped Shapefile missing its `.shx` index
  or `.dbf` attributes and name the missing file. This also applies to files
  imported by URL and dataset replacements. The import preview returns 422
  with code `archive_missing_shapefile_part`. The `shapefile` and `missing`
  fields in `detail` name the two files.
- A ZIP that GeoLens can't read as one dataset is refused with the data formats
  found in it and what to do. The codes are `archive_mixed_content`,
  `archive_holds_rasters`, `archive_holds_tileset` and `archive_no_data`
  instead of `preview_failed` on both import and re-upload previews. The review
  names any formats GeoLens detected but left out. For local uploads, the
  finish card repeats that warning once per ZIP.
- The upload and File URL forms keep your draft when you visit another tab or
  page and come back. The layer picker stays available even if the next preview
  lists only the selected layer. Choosing another layer resets the form.
- **Import All with Defaults** imports only the selected layer of each file
  and skips files that still need a layer choice or a CRS. Files marked
  **Check CRS** are included. The batch uses detected geometry columns even
  if you chose **Import as non-spatial**. It keeps your EPSG code only when
  the selected and detected columns match, including when both lists are empty.
- The import page distinguishes a missing permission to create layers from
  a rejected service credential. An unknown host and an ArcGIS ImageServer
  URL each get their own message.
  You can select a detected coordinate column that holds text. **Load more**
  disappears once every STAC item is listed.
- Dropping the files of a shapefile or a `.gdb` folder on the import page gives
  one message that says to zip them, instead of an error for each file. Other
  refused files share one message per reason.
- On a phone, the **Fetch**, **Probe** and **Connect** buttons of the import page
  are no longer cut off.
- `POST /api/ingest/preview/{job_id}` returns `crs_required`,
  `coordinates_outside_lonlat` and `left_out_formats` for vector files.
  Each entry in `layers` can also include `crs_required`. A value of `true`
  means you must supply `srid_override`, `false` means it's optional and
  `null` means the preview couldn't check. The re-upload preview
  (`POST /api/datasets/{dataset_id}/reupload/{job_id}/preview`) reports
  `crs_required` only for the selected layer at the top level.
- Importing a file geodatabase now says when its attachment tables were left
  out, on the import page, in the dataset's re-upload dialog and as
  `attachments_omitted` in the file preview: true, false, or null when GeoLens
  couldn't check. The re-upload preview returns the same field. Replacing
  the data checks the file again. `geolens arcgis migrate --cutover` reads the
  migration state. If it records attachments for a migrated file geodatabase
  or lacks a definite answer, even for an older run, cutover now requires
  `--accept-attachment-loss`.
- The note `geolens arcgis migrate` writes for an ArcGIS Dashboard now lists the
  pie chart, table and feature list widgets. It said lists had no equivalent in
  GeoLens.
- On a dataset page, the facts above the tabs are now as wide as their content,
  so longer ones wrap less, and "Show map preview" sits with the page's actions
  instead of on a row of its own.
- On admin pages, the sidebar no longer covers the start of the site banner or
  of the notice that a new version is available.
- Below 1280 px, the audit log shows a row's resource, with its link, under
  its action, and the resource ID and IP address in the row's details, to
  leave room on a portrait tablet. A column the list is sorted by stays
  visible.
- On a shared map, the open basemap menu now sits above the legend. In windows
  up to about 1366 px wide, a long legend could cover the first choices. The
  "Basemap unavailable" message is no longer behind the legend or a story's
  text panel; the legend moves down to make room for it.
- Below 1280 px, the admin Jobs list shows a job's status under its filename,
  and the Users list shows an account's status under its username. On tablets,
  you had to scroll sideways to see whether a job had failed.
- On a short screen, or at 200% zoom, a story's map gives up height to its text,
  and its zoom and fullscreen buttons sit in one row.
- Screen readers announce the names of the Keywords and date popovers in search,
  a tab panel shows when it has keyboard focus, and the resource link in an
  opened audit log row has enough contrast.
- The message shown when a session ends says that unsaved changes are lost. It
  used to say you could pick up where you left off.
- Create Account names the field the server refused and says why.
- Create Account and sign-in say when the server accepts only certain email
  domains, instead of "Access denied".
- Escape, a click beside the attribute window or its X no longer drops a new
  shape, or values typed for a stored feature, without asking.
- If someone edited a feature you just created, the attribute window warns
  when saving again would overwrite their changes. If the feature is gone or
  the dataset's table was replaced, you can copy your draft before discarding it.
- A window taller than the screen, such as the attributes of a feature with many
  columns, now scrolls. Its buttons used to be out of reach.
- On a touch screen, the tap that finishes a shape no longer presses a button of
  the attribute window that opens.
- A new map made without naming a basemap starts on the first one that is
  switched on, also when an administrator switched OpenFreeMap Positron off.
- AI-generated maps no longer use a basemap that is switched off.
- A feature popup stays inside the map and opens in front of the legend and the
  map buttons. Near the top edge its title and close button could be out of
  sight, and on a phone the map buttons could cover the close button.
- A feature popup shows a video on another site as a link only. It used to add a
  player that the page policy kept empty.
- Deleting the only map on the last page of the Maps list goes back a page. It
  used to leave an empty page.
- Each delete button on the Maps page names its map for screen readers. Cards no
  longer leave an empty band above or below the picture, and a map with nothing
  to list in its legend shows no legend panel.
- When a session ends, the open page loads what a visitor may see. For an
  account that can only view, Collections used to stay on its loading
  placeholders.
- In the light theme, the label of a blue button stays readable under the
  pointer. The Resampling list of a raster layer has a name for screen readers.
- The Collections and Maps pages use the same sizes and spacing for their
  buttons, counts, search fields and card titles. Collection cards show when a
  collection was last updated, which matches the default sort order.
- The buttons that create a collection, map or story are worded the same way:
  New collection, New map and New story.
- An external page framed in a story has a white background, so its text stays
  readable in dark mode when the page sets no colors of its own.
- A raster dataset's Access tab lists its GeoTIFF with a download link that
  works. It used to show the file's storage key, which no address serves.
- Copied COG, XYZ tile and vector tile addresses include `?api_key={your_key}`
  unless the dataset is public and published. Before, a private raster's COG
  address and a public draft's vector tile address had no key, and a public
  raster's XYZ address had one that failed as pasted. The point cloud and 3D
  Tiles client examples of a public draft now include the key too.
- An uploaded raster with values in a small part of its data type's range,
  such as a 16-bit satellite scene, used to look almost black. With the default
  stretch or Min/Max, GeoLens now uses the data range on dataset pages, in
  maps and at the tile address. This also applies to mosaics and band stacks
  of 16-bit and 32-bit integers. For those integer types, if a few extreme
  values take up most of the range, GeoLens uses the 2nd to 98th percentiles
  where available. Colors can shift on layers with a colormap and on 16-bit
  or 32-bit color imagery.
  A one- or two-band unsigned 8-bit raster with more than one value, all
  below 128, also gets brighter. Examples include dark scans and percent
  cover. An 8-bit raster with a single low class value stays dark, as does a
  mosaic of 8-bit class rasters.
  Layers set to Percentile or Std Deviation look the same as before, as do
  8-bit color pictures, 8-bit grayscale pictures that reach 128, rasters with
  an embedded color table, terrain, floating-point rasters and single-band
  signed rasters.
  Neighboring scenes uploaded as separate datasets each use their own range,
  so their brightness may no longer match. Stored map cards and share pictures
  stay dark until the map is saved again. A browser can show cached tiles for
  up to an hour after the upgrade. Reload without the cache to replace them.
- A raster dataset's Overview tab shows its pixel size with up to six
  significant digits. Sizes of 0.01 and up used to be rounded to two decimals.
  When the size is in degrees, the tab also gives the approximate ground
  distance.
- If the browser blocks the tab that a GeoTIFF download opens, GeoLens shows an
  error. Before, nothing happened.
- That error now says that the browser blocked the new tab, on the Access tab,
  in the dataset header and on the import page. An email verification link
  without its token no longer says that it expired.
- Dark mode now covers the browser's own controls, such as scroll bars and date
  pickers, and the Map data button on a shared map is no longer see-through.
- In dark mode, a translucent legend swatch over a light basemap has the
  basemap's tone behind it, so it matches the color on the map.
- The Inferno and Plasma color ramps draw their real colors. The map builder
  and Ask AI used to draw them as YlOrRd, and the MCP server refused both names.
  Elevation tints exported to `style.json` now match them in any letter case.
  Saved elevation tints that use either ramp change color. Saved heatmaps and
  graduated layers keep the colors stored with them. To update a heatmap, pick
  the ramp again; for a graduated layer, pick another ramp first.
- A saved heatmap reopens with its own color ramp selected, not
  Yellow-Orange-Red, and ticking Reverse keeps that ramp. A heatmap with colors
  of its own, for example one published through the API, shows them as custom
  colors with Reverse turned off. A heatmap made from a graduated layer and
  saved without picking a ramp draws the ramp the builder showed, not the
  graduated layer's ramp. The builder's ramp also wins over a top-level `ramp`
  that an API client wrote.
- Switching a heatmap back to Point after reloading the map restores the
  layer's circle style instead of the default circles.
- A name typed for a layer in the legend survives a reload on heatmaps and on
  layers with no other styling.
- A line with a gradient no longer draws solid black. Map tiles can't carry a
  gradient, so the map, the legend and the arrows use one plain color from it,
  and the builder no longer offers gradients for lines. The saved gradient stays
  until you pick a color.
- A layer drawn with icons shows those icons in the legend, the layer list and
  the exported PNG, not a blue dot. With icons by value, the legend lists each
  value with its icon, and the style editor shows the value beside its field.
- Layer opacity works on every 3D building layer, on the map, in the legend and
  in `style.json`. A 3D layer whose saved 3D opacity is above its Layer opacity
  used to ignore it and now looks more transparent. In the builder, 3D mode saved
  85%, so this affects layers with Layer opacity below 85%, and 85% gives the old
  3D look back. An API client, a manifest or an imported style may have saved
  another value. If a manifest publishes the map, change the opacity there. A 3D
  layer whose saved 3D opacity is below its Layer opacity keeps it until you move
  Layer opacity. From then on Layer opacity decides, up to 85%. The style editor
  says that Fill opacity is for the flat shape at lower zooms.
- A thick outline no longer covers the class color in a legend swatch.
- The builder's legend lists the points per cluster behind each cluster color,
  as the shared map's legend does.
- The **More actions** button for several selected layers is no longer cut off,
  and opening it no longer pushes the layer panel sideways.
- In the layer list, the badge on layers with the same name reads **1 of 2**
  and is no longer cut off, and the delete confirmation names the layer. The
  style editor rounds class breaks as the legend does, and both add decimals or
  write large numbers out where rounded breaks would read the same. It also says
  that a height column's range comes from a sample. Pale line colors have a thin outline in
  the legend, and the label settings' Column and Anchor lists have names for
  screen readers.
- **Switching a filtered point layer to Symbols no longer closes the builder.** The change of render mode could replace the page with an error and lose unsaved work.
- Equal interval, natural breaks and standard deviation keep their classes on
  columns with a small range, such as rates and shares. Every break was rounded
  to two decimals, so all features could end up in one color. A layer saved that
  way gets its classes when you change the method or the number of classes.
- The OpenStreetMap basemap stays visible past zoom 19. The map was empty there
  and showed "Map tile error".
- An uploaded icon shows on the map at once. The icon picture was cached for an
  hour, so a new icon drew nothing in the builder, the shared map or another
  program that reads the map's `style.json`, and an open builder never loaded
  it. The icon addresses now answer `Cache-Control: no-cache` with an `ETag`,
  and new icons go at the end of the picture, so existing ones keep their place.
  For up to an hour after the upgrade, another program that still holds the old
  picture can show the wrong uploaded icon. So can GeoLens itself when 1.37 and
  1.38 servers run side by side during the upgrade.
- The elevation tint in an exported `style.json` draws the same colors as the
  map builder for every ramp the picker offers. Fourteen ramps used to export
  as Yellow-Orange-Red and five others with different stops, and the export now
  leaves masked pixels transparent.
- On a touch screen, the dataset map's buttons no longer cover the compass.
- On a phone, story titles wrap instead of being cut to a few letters, and
  French and German buttons no longer push pages wider than the screen.
- On a phone, the dataset Data tab's table is tall enough to show several rows.
- On a phone, the Ask AI button is a round icon, so it covers less of the page.
- A story's title uses the free space beside its chapter list, and the builder's
  small-DEM warning no longer covers the icon rail.
- A collection whose datasets you can't open says so instead of claiming that it
  has no datasets yet.
- German, Spanish, French and Chinese pages translate a column's role, and
  feature counts use the language's number format. French no longer calls an
  upload a download, and missing accents and umlauts are back.
- The admin overview's latencies and dataset counts use the language's number
  format.
- Relative dates count whole months, so a date six weeks back reads as 1 month
  ago instead of 2 months ago.
- Replacing a dataset's data with a file, a publish or a re-upload from a
  service pauses its row retention when the new data holds rows older than the
  retention window. Before, the rule moved to the new table and the next hourly
  run deleted those rows, which could empty the dataset without warning. All
  rows are kept until someone saves the rule again, under
  **Structure → Retention** or through the API. The dataset's change history
  records the pause. A replacement whose rows are all inside the window keeps
  the rule, and so does a refresh of a service or database dataset. A recurring
  publish from the CLI, a manifest apply or a desktop connector whose file
  holds rows older than the window now pauses the rule on every run, where 1.37
  kept deleting them. Publish only rows inside the window, or save the rule
  again after each publish. The job that replaced the data reports the pause:
  `GET /api/jobs/{id}`, `GET /api/jobs/by-dataset/{id}` and
  `POST /api/jobs/status/` return it as `retention_paused`, with the rule's
  `column` and `days`, and `geolens apply --wait`, `geolens replace --wait` and
  `geolens refresh --wait` print it. A pause for any other reason is only in the
  dataset's `paused_retention`. The dataset page shows owners and admins a
  notice for as long as the rule is paused, whatever paused it. Renaming the
  rule's column while it is paused updates the name in `paused_retention`.
- Leave now leaves after browser Back in the map builder and the admin
  settings. The question about unsaved changes came back each time.
- The map builder's scale readout (1:N) shows the true scale. It showed twice
  the real number.
- When GeoLens refuses an analysis because of a column, the map builder says
  which column and what to do about it. Intersect, Measure, Dissolve and Join
  all said "The submitted values are invalid." A preview that takes too long
  now says so too.
- Deleting a layer, a folder or several layers in the map builder says how
  many dashboard widgets go with them, and so does the chat when it asks to
  remove a layer. They were removed without a word.
- When another session changed a map first, the map builder now says that
  reloading discards the edits made here, and offers Reload in place of a
  Retry that could only fail again.
- Regenerate link and Regenerate in the map builder's share dialog ask first,
  since the current link, or the pages that embed the map, stop working.
- Finishing an area for an analysis with a double-click no longer zooms the
  map in and opens a feature's pop-up.
- The Bookmarks button on a shared map can be seen in the dark theme. Its icon
  was dark on dark.
- The share dialog's hint to leave the date blank for a link that never
  expires now shows only beside the custom date.
- The layer count in the map builder no longer counts folders.
- The notice that an analysis is ready closes after a minute, so several no
  longer pile up over the header.
- A preview in the layer list is marked Not saved in place of Ephemeral, and a
  map panel's close button names its panel.
- The chat's "AI is unavailable" message is no longer see-through over older
  messages.
- When the chat asks to add or remove layers, it shows each layer's whole
  name.
- The AI chats tell the limit of questions a minute and the limit of requests
  in progress from the daily one, which was named for all three.
- Ask AI on the dataset page and in the map viewer names the reason when AI
  is unavailable or switched off, or a limit is reached.
- The message box of the map builder's chat keeps the focus after an answer,
  and its list of commands shows the whole names.
- Admin > Published Maps asks about one embed token in the singular, and says
  what revoking it does.
- When a field a map uses was deleted, the map builder's Filter and Labels
  tabs name it, and a refused save names the field of the popup title and the
  tab to fix it in.

### Security

- Someone with permission to run SQL queries could read tables they can't open,
  and learn which tables and columns exist. This affects 1.2.0 to 1.37.0 and is
  fixed: a query now reaches only the tables its caller can open.
- In 1.31.0 to 1.37.0, a query could run functions that GeoLens refuses and use
  them to drop the database role that limits what a query can read. Any signed-in
  account allowed to use `POST /api/query/`, AI chat or the MCP `query` tool could
  then read every table in the database, including user accounts and the stored
  hashes of passwords and API keys. In a default Docker Compose installation
  GeoLens connects as a PostgreSQL superuser, so the query could also read files
  on the database server. The transaction was read-only, so it couldn't change
  table data. An update of the SQL parser left part of a query unchecked. GeoLens
  now refuses a query if any name, text, function call or subquery in it wasn't
  checked.
- A refused `PUT /api/settings/` value no longer appears in the 422 `detail`.
  The detail still starts with `Validation error for '<key>': `. After that it
  gives pydantic's message without the input, the validator's own sentence
  when that sentence never quotes the value, or `invalid value.`. Permission
  matrix refusals no longer name the custom role.
- Database builds now install Debian security updates and use `setpriv` to
  start PostgreSQL as the `postgres` user. Compose pins TiTiler and Valkey by
  digest and updates Valkey to 9.2.2. The backend image pins uv by digest.
  Upgrading the bundled production Valkey clears service credentials that
  queued imports and refreshes still need; [let those jobs finish
  first](UPGRADING.md#upgrading-to-138).
- The bundled database moves to PostgreSQL 18.7, and a build that would
  install an older server fails. An upgrade restarts the database once; see
  [Upgrading](UPGRADING.md#postgresql-187-in-the-bundled-database) for the
  optional index rebuild.
- Raster processing no longer loads GDAL's netCDF, HDF4, GRIB and HDF5-based
  drivers. Only GeoTIFF uploads reach it, so no import changes.
- The frontend container stops at start when `API_BASE_URL`,
  `TILE_BASE_URL` or `PUBLIC_APP_URL` is set and lacks a host or an `http://` or
  `https://` scheme, or holds a character other than letters, digits and
  `: / . - _ ~ % @ [ ] ! $ ' ( ) * + , ; =`, plus `&` in the path of either
  base URL. Unset or empty, each works as before. These values are written
  into `env-config.js` and the link-preview image tag, where a double quote,
  `<`, `|`, a line break or, in the link-preview tag, `&` broke the page or
  added markup to it. The log names the setting, not the value. The two base
  URLs can still be a path such as the default `/api`. See
  [Upgrading](UPGRADING.md#check-the-frontend-url-settings).
  (thanks @Nitjsefnie, #4643)
- A rerun of `geolens arcgis migrate` could put a web map's ArcGIS thumbnail
  back on its GeoLens map after a layer was removed there. The map's picture
  could then show that layer's data to people who can't open its dataset. Reruns
  no longer do this. After upgrading the CLI, open and save each migrated map
  that had a layer removed between runs, so it gets a new picture. Then check
  the picture on the map's card, and save again if it still shows the old one.
- Rotating an embed token, or regenerating a share link that has one, no longer
  gives the new embed token the access of the person who rotated it. Unless its
  creator rotates it, the new token keeps the old one's creator and covers no
  layer the old one didn't. When the creator rotates their own token it covers
  the map's current layers with the creator's access, as a new token from them
  would. A rotation by someone else answers 409 when the creator's account is
  deleted or can't sign in: revoke the token and create a new one.
- Crafted form data sent to the sign-in or upload routes could keep an API
  process busy before GeoLens checked who sent it. python-multipart 0.0.36
  fixes this (CVE-2026-149228).
- The curl and Python examples on a dataset's Access tab, and a command that
  `geolens arcgis migrate` suggests, could contain a command hidden in an
  address by someone allowed to edit the dataset or the ArcGIS item. They now
  write the address safely. The curl example also sends one request when the
  address contains a range such as `[1-100]`.
- Distribution addresses and the DuckDB example are copied without control
  characters such as line breaks. The API now answers 422 to a new or changed
  distribution address that contains one.
- Titles, file names and messages could change what the terminal shows when
  the `geolens` CLI printed them. The CLI now prints control characters and
  characters that reorder text as escapes such as `\x1b`, and its tables and
  progress lines show formatting tags as plain text. `--json` output is
  unchanged.

## [1.37.0] - 2026-12-12

1.37.0 adds two migrations, and neither changes an existing row. 0112 adds the
`catalog.cache_generations` table. 0113 makes user names and emails unique
regardless of letter case. If two accounts already differ only in case, 0113
stops the upgrade, lists them and leaves the database as 1.36 left it;
`UPGRADING.md` has a query to run first. In a rolling upgrade, instances still
on 1.36.0 keep serving while the migrations run; sign-ups and account changes
wait while 0113 builds its indexes. `scripts/upgrade.sh` stops the API and the
worker first, as before. `EXTENSION_API_VERSION` moves from 29 to 31. Publish
manifest version 2 is still a preview and may change in any release; version 1
is stable.

REST contract changes, each described below: a GeoJSON export that names no
`target_crs` is WGS 84; OGC API Records search no longer returns collection
records; a map, layer, sharing, dataset, record, collection or story write
whose caller's account, session or API key ended while it waited answers 401; a
map, layer or sharing write whose caller lost a permission meanwhile answers
403; a write that stores a row naming its caller, such as a new map, a share
link or a VRT change, answers 409 while another change holds that account; a
map copy answers 409 while a delete, ownership transfer or image write holds
its source map; a GET that waits on an embedding provider, an export build or a
catalog feed answers 401 when its caller's account, session or key ended
meanwhile; an OGC items page answers the retryable 503 when its table was
replaced after the request began; the files of a public, published 3D Tiles
tileset or COPC point cloud may be kept by shared caches; a manifest update of
a dataset that reads a registered table is refused at apply; and in manifest
version 2, `publication` is optional on an update (`A022`) and required on a
create (`A021`), and an update that changes only sharing keeps the data and
answers with a job that has already completed when the dataset is unchanged
since its last publish and no run of its key is held for review, or
`dataset_busy` while another run may replace its data. The flat `token` request field is deprecated and is
refused from 2027-03-12.

The upgrade steps, and the notes for overlay authors, are in `UPGRADING.md`.

### Added

- `AWS_USE_INSTANCE_PROFILE` (default `false`) lets GeoLens read and write S3 with an EC2 instance's IAM role, with no access keys in `.env`. With it on and both `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY` unset, the API, the worker and off-site backups start and the AWS libraries get credentials from the role. Setting only one of the two keys is still refused. A container needs the instance's metadata hop limit set to 2, and the instance should require IMDSv2; `.env.example` has the command and the bucket policy, and `EGRESS.md` lists the metadata address. (thanks @chrishimm)
- Publishing clients get two shared files next to the publish manifest v2 schema. `publish_loss_kinds.json` lists the kind names a client writes to a map's `loss_report`, with each kind's scope, what it means, what still publishes, the related server code where there is one and the clients that declare it; it keeps the 16 names GeoLibre has released and adds `non_spatial_layer` and `scale_range_clamped`, which the QGIS plugin declares. `publish_style_fixtures.json` holds 11 vector styling cases, each a map layer's `style_config`, `paint`, labels and zoom range as the builder keeps them, for client tests to compare against. The CLI ships them as `cli/geolens_cli/manifest/schemas/geolens-loss-kinds.json` and `cli/geolens_cli/manifest/schemas/geolens-style-fixtures.json`. The server still accepts any loss kind.
- `python -m scripts.repair_restored_bindings --as-upload <dataset_id>` lets an operator record an upload as an upload again after a restore of a version it kept on 1.22. The 1.27 upgrade recorded those versions with no source, so GeoLens can't tell one from a registered table's, and after a restore it refused to replace the dataset's data and left its table behind on delete. The command prints what it would change and what it can't check; `--apply` makes the change and records a `dataset.binding_repair` audit event. It refuses a dataset whose live data doesn't trace to such a version, or whose version GeoLens recorded from a registered table.

### Changed

- The bundled TiTiler image moves from 2.4.1 to 2.5.1.
- TiTiler no longer sets `MALLOC_ARENA_MAX=2` by default, and `TITILER_MALLOC_ARENA_MAX` is no longer read. Measured on TiTiler 2.4.1, the cap made a worker's memory grow faster under tile load (+148 MB against +86 to 118 MB uncapped over 2,880 distinct tiles). Operators who want a cap can set `MALLOC_ARENA_MAX` on the `titiler` service in a compose override file.
- `make sdks-check` now also fails on an untracked file under `sdks/`, so a regenerated SDK file that was never committed no longer passes. The `download-cog-token` e2e spec, which never ran because nothing set its dataset, is removed. Backend tests cover the server-side download-token checks, but the browser flow (the page mints a download token and the COG URL carries it) no longer has an end-to-end check. `scripts/README.md` now lists the scripts it was missing.
- A CDN or other shared cache may now keep the files of a public, published 3D Tiles tileset or COPC point cloud. Before, they answered `Cache-Control: private, no-cache` to everyone. A COPC file, whole or by range, now answers `public, max-age=3600, s-maxage=60`, and a tileset's files answer `public, no-cache`, since a replacement publish serves new files under the same URLs. Any other dataset keeps `private, no-cache`, and so does a read with `api_key` in its query, a read the permission extension would refuse an anonymous caller, and, under such an extension, a read carrying an API key. After a dataset turns private, a shared cache can keep serving a COPC file's ranges for up to 60 seconds, and a browser can keep serving the ranges it already fetched for up to an hour. A COPC read answered from either cache writes no `dataset.pointcloud_read` audit row. A dataset's quicklook follows the same rule: under a permission extension that refuses anonymous callers, or with `api_key` in its query, it now answers `private, no-store` where it used to be public.
- The map builder's tools (Pan, Measure, Legend and Table) now sit in one column under the zoom buttons, and the Measure panel opens beside its tool as a callout pointing at it, with no title bar or close button of its own. When nothing is being measured, Escape closes it and returns focus to the Measure tool. Style JSON and Keyboard shortcuts moved from the map to the header's More actions menu. The `?` key still opens the shortcuts, which now list Up and Down for moving between the map tools. The coordinate readout sits level with the zoom buttons.
- The map builder's attribute table is easier to find. The layer editor's header button now reads "Table" beside its icon, and the map toolbar has a Table tool that opens the table for the selected layer, or for the first layer that has one. The tool is disabled, with the reason, when no layer on the map can show a table.
- The API reference for `/search/datasets/` and `/collections/datasets/items` now says that paging a query ranked by meaning (hybrid or semantic search) is best effort. Pages are not a snapshot, so a record removed, made private or newly embedded between two page requests can repeat or drop a result, and once the catalog holds more than 5000 usable embeddings (those for the current model and configuration) `numberMatched` counts only the 200 nearest vector matches plus the text matches (below that it is exact), and a last page with no `next` link does not mean every semantic match was returned. No behavior changes.
- In publish manifest version 2 (still a preview), `publication` is optional on an update. An entry that leaves it out keeps the dataset's current status, says so with info `A022`, and its job stores a null status, so a status changed in GeoLens before the job runs is kept too. An entry otherwise the same as an earlier run of its key, completed, in flight, held or accepted, is answered as a repeat of that run with that run's intent, as it would be had it sent that intent. Before, every entry had to send `publication.intent`, so a republish from a desktop client reset a dataset its owner had moved to another status. A create without it is refused with error `A021`, in the dry run too. Entries that send it work as before, and version 1 still requires it. The publish manifest v2 schema and the SDKs' `ManifestDataset` mark the field optional; the Python SDK keeps it the fourth constructor argument.
- OGC API Records search (`/collections/datasets/items`) no longer returns collection records. They were listed with item URLs that answered 404, and only a `q`, `ids` or `type=collection` request showed them, so the unfiltered listing and `numberMatched` disagreed with filtered ones. `type=collection` now returns an empty result, and `q` returns datasets only. The catalog's own `/search/datasets/` still lists collections, and `/catalog/collections/{id}` still serves them.
- The CLI's v1 manifest schema and its ArcGIS inventory and migration plan
  schemas now name `$id`s on getgeolens.com, where they are served, instead of
  a host that never resolved. The schema contents are unchanged.
- GeoJSON export now writes WGS 84 longitude and latitude (EPSG:4326), as
  RFC 7946 requires, when the request names no `target_crs`. Before, a dataset
  stored in another CRS came out in that CRS. A request that names a
  `target_crs` still gets that CRS, so a caller who wants the old projected
  output passes the dataset's CRS as `target_crs`.
- A GET or HEAD request now reads the database as it stood at one moment, so
  the caller's roles and every row in the response come from the same committed
  state. Its session is read-only. A request that waits on an embedding
  provider or an export build reads the caller's roles again afterwards, and
  answers 401 when the account, session or API key ended during the wait. The
  tile, export, job status and OAuth sign-in routes read as before. Search,
  facets, Records, STAC, DCAT and collection cache entries, and the cached
  settings that decide access, are
  keyed by a generation that advances right after each committed catalog or
  settings write. Once it has advanced, an entry built before the write is no
  longer served, with or without `REDIS_URL`. A write made by an instance
  still on 1.36 during a rolling upgrade doesn't advance it, so entries built
  before that write can be served until they expire, within a minute. An OGC
  items page, sorted or not, answers the retryable 503 when its table was
  replaced after the request began. Migration 0112 adds the
  `catalog.cache_generations` table and changes nothing else.
  `EXTENSION_API_VERSION` moves from 29 to 30: an extension that writes on the
  request session during a GET must open a session of its own, `ProcessingPort`
  gains the required `refresh_caller`, and `search_datasets` gains the optional
  keyword `embedding`. See UPGRADING.md.
- A map, layer or sharing change is judged again, as a new request would be,
  once it has waited on the rows it changes; a caller whose account or key
  ended meanwhile gets 401, and one who lost a permission or access gets the
  refusal a new request would. An account that ended before the change
  applied now gets 401 instead of 403, and a permission withdrawn by then
  stops the change with 403 `Missing permission`, where it used to go ahead.
  A change that stores a row naming its caller (a new or copied map, an
  import, a share link, an embed token, a share with groups, a generated map,
  a VRT change) answers 409 `This account is being changed. Retry shortly.`
  when the caller's account stays held by another change for two seconds.
  This covers map and layer saves, map and dataset sharing with groups, share links,
  embed tokens, ownership transfer, style and ArcGIS web map import, generated
  maps, VRT source changes and manifest map applies. Sharing a dataset and
  deactivating its sharer at the same moment no longer makes one of the two
  fail and need a retry. A publish job that finds its submitter's account
  held by another change when it shares the dataset, and still held a moment
  later, leaves the dataset's groups as they were, with warning A058;
  publishing again shares it. A publish job whose publish key was revoked
  after the run was queued still publishes the dataset; it leaves the groups
  as they were with A058 and now also leaves the manifest's collection as
  it was, with warning A033: a dataset not yet in the collection is not
  added, and one already in it stays. A manifest map whose publisher's
  account stays held for two seconds is not written, and its message names
  the account.
  A dataset, record, collection or story write whose caller's account,
  session or API key ended while it waited for its rows gets the same 401;
  an ended account got 403, and an ended session or key went ahead. An API
  key that expires while a write waits is refused the same way. A map copy
  answers 409 `Another change to this map is in progress. Retry shortly.`
  when its source map is held for two seconds by a delete or ownership
  transfer of that map, or by a write or clearing of its thumbnail or share
  image. Saves of the source map and its layers do not hold a copy up.
  `EXTENSION_API_VERSION` moves from 30 to 31:
  `ProcessingPort` gains the required `recheck_after_locks`.

### Deprecated

- The flat `token` field on service probe, service preview, ingest commit, STAC connect and search, re-upload preview and commit, and dataset refresh requests still works as a bearer credential. From 2027-03-12 those requests refuse it; send `"auth": {"method": "bearer", "token": "..."}` instead.

### Fixed

- Editing a feature no longer hides every other feature whose data has no `id` property from the dataset map.
- Search cards read "Actualizado hace 10 minutos", "Mis à jour il y a 10 minutes" and "Aktualisiert vor 10 Minuten" in Spanish, French and German. They repeated "hace", "il y a" or "vor" before.
- A dataset's change history shows an export as "Format: GPKG" and no longer lists the raw audit field names. Other events with no label list only the fields that were set.
- Count labels read correctly for one item: "1 numeric column available in graduated mode" in the style editor and "Showing 1-1 of 1 row" in the attribute table.
- The Metadata tab's History toggle reports whether it is expanded to screen readers, and each remove button on a collection page now names its dataset.
- In Windows high-contrast mode the selected tab is marked, a very dark point or polygon class colour in a dark-mode legend keeps a faint edge, and a long unbroken URL in the Metadata tab wraps instead of scrolling the page sideways. Opening a dataset at `#access` on a narrow screen scrolls the tab strip to the selected tab.
- The Actions column on the Published Maps and Users admin pages stays pinned at the end edge while the table scrolls, so row actions are reachable on tablets and at 1440 px. Revoke on Published Maps is an icon button named after its map, and long map names are truncated.
- A dataset page's stat tiles wrap a long value, such as "14 minutes ago" on a tablet, instead of cutting it off.
- Generated download rows on a dataset's Access tab (for example "KML Download") are titled in the interface language. Button names and saved file names are unchanged.
- In publish manifest version 2 (still a preview), republishing a dataset with only a new `visibility` or `groups` no longer imports its data again. The apply publishes the new sharing itself, with the same checks and publish key limits an update's job applies, and answers `update` with a job that has already completed. The data is kept only while the dataset still holds what its last publish left. When its data was edited, replaced or restored in GeoLens since then, the entry is queued and imports the data, with warning `A053` (a retention purge or a new choice of tile columns counts as a change); it is queued too, without the warning, when a run of the key is held for review or the last publish recorded nothing to compare with. A publish key still gets `A054` for a raster in any of these cases. While a re-upload, refresh or restore of the dataset is pending or running, or when its data changes during the apply, the apply answers `dataset_busy` and changes nothing. Before, any change to an entry's sharing imported the data again, and a publish key was refused a raster with error `A054`, so a desktop client that resends a map's sharing failed on every raster in it. Datasets published before this release are matched too. A change to anything else in the entry still imports the data.
- In the map builder, the Measure panel and other top-left plugin panels no longer cover the zoom buttons. They now start to the right of them and below the coordinate readout. The readout hides while the map column is under 360 px, where it would run into the zoom buttons.
- The map legend now lists a class for each rule of a rule-based colour, such as the QGIS plugin's or GeoLibre's rule styles, named from its condition ("10 – 20", "≥ 50", "type: park"), followed by the fallback colour, and keeps a null test that no other test on that column covers. Before, a colour `case` with range or multi-column conditions listed no classes.
- A server-clustered point layer whose filter can't be sent with its cluster tiles now draws plain points under that filter. Before, its bubbles counted points the filter hides. That covers a filter with no CQL2 form (such as the empty `any` the QGIS plugin sends for a layer QGIS never draws), a value that doesn't match its column's type, a property outside the dataset's tile columns, and a filter past the route's size limits. A filter on a property outside the tile columns can't match on it, so the layer shows none of its points, or all of them for a negated test.
- `scripts/audit_retention.sh` now deletes only the audit rows whose archive it verified. Before, it deleted by date, so a row whose transaction began before the cutoff and committed after the check was deleted without being archived. Such a row is now kept, the run names it and exits non-zero, and the next run archives and deletes it.
- A refresh, replacement, restore, held-run accept or manifest apply refused because another run holds the dataset no longer says a refresh is running. The message, and the refresh panel's "already in progress" hint, now say a refresh, replacement or restore is running.
- A rerun of `geolens arcgis migrate` that translates a changed web map again no longer deletes map layers it didn't make. Its save replaces the map's layers, so a layer someone else added in GeoLens, hidden from the run's account at its last save and readable to it now, was deleted. The rerun now sends those layers back unchanged, below the web map's own. The `PUT /maps/{map_id}` description now states the full-replace rule: a `layers` list deletes every stored layer the caller can read and doesn't name; `PATCH /maps/{map_id}/layers` with `removed` deletes only the layers it names. The server's behavior is unchanged.
- A publish manifest update of a dataset that reads a table registered from the database is now refused when it is applied, and in the dry run, with `registered_table_reupload_unsupported` in the entry's `errors` and `A099` in a version 2 entry's messages. Before, the apply answered `update`, fetched an `https://` source, and queued a job the worker then refused.
- A map republish that keeps the map's styling and moves a layer to another dataset now takes every dataset its layer writes touch in one id order. Before, it took the move's datasets first and the added layers' datasets after, so a relationship created between two of them at the same moment could deadlock with it, and one of the two requests failed with a 409.
- The text-to-SQL prompt no longer says the geography form of `ST_DWithin` uses the spatial index. It can't, and a join written that way scanned every pair and hit the time limit. When both sides are points, the prompt now has the model add a planar `ST_DWithin` on `geom_4326`, which uses the index, ahead of the exact geography test, with its radius taken from the outer row so a `LEFT JOIN` can still probe the inner table's index. Lines and polygons keep the geography test alone, because PostGIS reads their edges as great-circle arcs that can lie kilometers outside a planar radius. The sandbox now accepts `ST_YMin` and `ST_YMax`, which the planar test needs.
- Purging expired ingest jobs no longer slows down as tables and expired jobs pile up. The purge checked each job for a leftover staging table with its own scan of the database catalog; it now reads the catalog once, so purging 33,000 jobs takes under a second instead of about 25 seconds.
- A desktop publish refused because the dataset key belongs to someone else now carries code A050 in the entry's messages, as maps do, so a client can offer to publish as new.
- Cancelling an upload that was never imported now deletes its staged file straight away. Before, the file stayed in staging until a cleanup pass removed it about a day later, so a desktop client that uploads a file only to check it and then cancels left a copy behind for that long.
- A graduated style's colour for features with no value (`nullColor`) now survives style export and import and a manifest publish.
- The dataset page's Access tab no longer puts a download button on GeoLens's own API rows, such as the OGC API Features items link. It saved one page of items as `OGC API Features.geojson`, which is not the dataset. Those rows keep their copy button, the export rows still download the whole dataset, and an external service row you added by hand keeps its open link.
- The map builder's line Pattern control no longer shows Solid for a line whose dash pattern matches none of the presets. It shows Custom and leaves the pattern as it is until you pick a preset.
- The legend now describes maps published from GeoLibre the way they draw. Colour classes are titled with the field they colour, not the field that sizes the points. Categorized and graduated line layers list their classes with line swatches. Rule-based layers whose rules each test one field for one value list each rule's colour and label, plus the fallback colour when some features get it. Points sized continuously by a field get a size section with a circle and the value at each end of the scale.
- Each Download and Copy URL button on a dataset's Access tab now names the row it belongs to ("Download GeoParquet", "Copy GeoParquet URL"), and Change History shows a readable label for refresh, upload, feature-edit and export events instead of the raw event name.
- Map messages from a publish manifest apply or dry run, such as `A056` (a layer's dataset isn't shared with the map's audience), now name a layer by its name in the layer list, and by its manifest key only when it has none. They used to print the key, for example "Layer qgis-22d0...".
- Dashed lines now draw dashed in the map legend, and a deleted dataset no longer reappears in the catalog on the next visit.
- The "map changed in another session" toast stays until it is dismissed, and the builder's Filters pill no longer overlaps the coordinate readout.
- Accounts whose user names or emails differ only in letter case no longer make sign-in fail. Releases before 1.36 could store such accounts when two sign-ups landed at the same moment, and sign-in, SSO sign-in and resending a verification email then answered 500 for both. Migration 0113 makes user names and emails unique regardless of case and changes no account. When such accounts exist it stops the upgrade, lists them, and leaves the database as 1.36 left it, so 1.36 keeps running; choose which account keeps each name, change the others and upgrade again. UPGRADING.md has a query to check before you upgrade and the steps.
- `configure-runtime-db-role.sh` now removes the temporary membership it grants the provider admin, or the migration role, in the runtime role when the admin holds ADMIN through another role, as on Amazon RDS. Before, the revoke named the wrong grantor, printed `has not been granted membership ... by role`, and left the membership in place. It also puts back the options of an existing migration-role membership that its grant changed. If a change still can't be undone, the script prints a warning with the SQL to run and finishes. An install that already ran the script on Amazon RDS keeps the old membership: RUNBOOK lists the query that finds it and the `REVOKE` the master user runs once.
- A table with no geometry added to a map no longer asks for map tiles it can't have, which filled the console with errors and showed a "Failed to load" message. The builder, viewer, shared links, embeds and stories draw nothing for it. The layer list shows it with a table icon and a Table badge, and its editor says why there is nothing to style. Its attribute table and dashboard widgets work as before.
- A map exported as PNG now lists every class of a classified layer in its legend, each with its own swatch, the way the on-screen legend does. If the image would get too large to save, the classes left out are counted. Raster and hillshade layers show their icon instead of a blue square.
- The "Report a problem" button that appears after an error no longer covers the panels on the right of the map builder. It now sits at the bottom of the tool strip beside them, unless the window is too short to fit it there.

## [1.36.0] - 2026-12-06

1.36.0 adds three migrations, and each only adds. 0109 adds
`must_change_password` to users, false by default; 0110 adds a nullable
`feature_id_issue` to datasets, with a check constraint validated without
blocking reads or writes; 0111 adds a nullable `removed_layer_ids` to maps.
Instances still on 1.35.0 keep serving while they run. `EXTENSION_API_VERSION`
moves from 28 to 29. Publish manifest version 2 is still a preview and may
change in any release; version 1 is stable.

REST contract changes, each described below: a `map_author` key whose owner is
an admin reads as its owner would without admin rights; a GeoJSON whose CRS is
a link or can't be resolved needs `srid_override`, and the upload and URL
import preview gains `crs_unresolved`; the re-upload preview gains
`crs_unresolved` and `crs_required` and answers 422 for an unassigned
`srid_override`; the four preview routes answer 429 with `Retry-After` above
two previews in flight per account (every API worker shares the count only when
`REDIS_URL` is set); a map's thumbnail and share image answer 404 after the set
of datasets it draws changes, until new ones are stored, except that images
stored before 1.36.0 are served until replaced or cleared with
`clear_unstamped_images`, and an image upload answers 409 `stale_write` when
that set changes while it is stored; registration refuses a view whose `gid`
repeats or is missing, dataset responses gain `feature_id_issue` and bulk
registration results `refusal_code`; `GET /ingest/discover/` gains `kind`; a
full map `PUT` that sends a layer a publish removed answers 409 `stale_write`
with `detail.layers`, and a publish result's `removed_layers` lists only layers
it removed; the map layer routes take `expected_updated_at` and answer 409
`stale_write`; job status responses gain `accepted_by_job_id`; replacing a
registered table's data from a file or a service answers 409
`registered_table_reupload_unsupported`; STAC search reads a record with one
temporal bound as that day; an empty `bbox` answers 400 on STAC Item Search and
collection items, OGC API Features and Records, and catalog search
(`/search/datasets` and `/search/facets`, where a valid `geometry` still wins
over it); an empty `datetime` answers 400 on STAC, OGC API Records and catalog
search, an empty `ids`, `collections` or `intersects` on STAC Item Search;
`/search/datasets` and `/search/facets` also refuse a `datetime` that is not
RFC 3339; OGC API Features `sortby` now sorts, and an invalid one answers 400;
search `numberMatched` counts only the results paging can reach;
`POST /auth/change-password/` refuses an unchanged password with 400, and
requests from the first admin of an install that generated its password answer
403 `password_change_required` until that admin changes it, with
`must_change_password` on `GET /auth/me/`; an enabled generic OIDC provider
without a discovery URL or authorization endpoint answers 422;
`POST /ai/generate-map/` needs `edit_metadata`; `PATCH` of an embed token
without `allowed_origins` keeps its restriction; the 409 for deleting a raster
that mosaics use gains `hidden_vrt_count` and names only mosaics the caller can
read; a long STAC `POST` search pages with POST links and the `Link` header
drops POST links and links over 1 KB (#4471); and the DCAT 3 and GeoDCAT-AP
feeds write URLs, licenses and four more properties as resources. Registration
refuses a table an analysis job records as its output (a bulk item's
`refusal_code` is `source_table_analysis_output`), and discover stops listing
it (#4474). A publish manifest entry sent again over a deleted queued
replacement is refused in version 1, where it answered `skip`, and `A099` and
`dataset_busy` carry `job_id` (#4475). Deleting a dataset moves the
`updated_at` of the maps that lost a layer (#4473). Restoring a kept version of
a dataset whose live data is a registered table, view or materialized view
answers 409 `registered_table_reupload_unsupported` (#4478).

Rendering: a remote two-band raster now draws its first band alone.

Three one-off commands and the other operator steps are in `UPGRADING.md`.

### Added
- OGC API Features items (`GET /collections/{dataset_id}/items`) now sort by `sortby`, after the draft OGC API Features Part 8: Sorting: a comma-separated list of properties, each ascending or prefixed with `-` for descending. The sortable properties are `id`, the feature id, and the collection's queryables other than geometry; features with equal keys are ordered by id, NULLs sort last, and a sorted page's `next` and `prev` links page by `offset`. An unknown property, a value outside the parameter's syntax, `after_gid` with `sortby`, or a collection whose source isn't a table with a unique feature id, such as a registered view or materialized view, is answered 400. The parameter used to be ignored. The conformance declaration lists no sorting class while Part 8 is a draft.
- When `install.sh` generates the admin password, the first sign-in now asks for a new one. The installer writes `GEOLENS_ADMIN_PASSWORD_GENERATED=true` to `.env`, and the admin account created at first startup is marked. Until that account changes its password it can read `GET /auth/me/`, change the password and sign out; every other request it makes, with a session or an API key, answers 403 with code `password_change_required`, and the web app keeps it on a change-password page. `GET /auth/me/` gains `must_change_password`. Existing installs and accounts aren't affected, and SSO accounts never get the requirement.
- The import page's table list now includes views, materialized views and foreign tables, marked by kind, in the same name order as tables, and marks the ones registration would refuse. `GET /ingest/discover/` returns `kind` (`table`, `view`, `materialized_view` or `foreign_table`) on each entry, and `estimated_rows` is null for a view. Registration already accepted them.

### Changed
- A hybrid search over a catalog with more than 5,000 embedded records now builds its last page once. It used to build that page twice, because a full vector window and a short page looked like a row lost to vetting; the second pass now runs only when the page holds fewer rows than the counted matches it covers, or the count found fewer of the window's rows than the window held. Results and totals are unchanged.
- STAC search (`/stac/search` and the collection items route) now treats a record with only one temporal bound as a single day: a record with only a start matches a `datetime` instant or interval that covers its start day, not every later one, and a record with only an end now shows that end as its item's `datetime` (it showed the creation time) and matches only a `datetime` covering that day, not every earlier one. A year-0000 end or instant matches no STAC item. The STAC collection temporal extent counts those days, and counts a record with no bounds as the day it was created, so the extent reaches every item. OGC API Records, DCAT and the app's search still treat a record with only a start as ongoing, and a record with both bounds or neither is unchanged.
- The embed code for a map now lets a link inside the embed open a new tab that works as an ordinary page (`allow-popups allow-popups-to-escape-sandbox` in the iframe's `sandbox`), as a story's embed code already did. Without it, "Sign in" and "Browse catalog" on an embedded map's error card, and links in popups, did nothing. Embed code copied earlier keeps working as before; copy it again to pick up the change. The same snippet is returned in a version 2 publish's `links.embed`.
- A version 2 publish manifest that updates a dataset now warns `A053` on the real apply, not only on a dry run, when the dataset's features were edited in GeoLens since the last publish. The action is unchanged, so clients that skip the dry run now see the warning.
- In a publish manifest version 2 dry run (still a preview), a layer on a dataset the same request publishes is judged on the level, status and groups its entry leaves the dataset with, after any group is held back or left off; that includes a layer a kept publish will move to such a dataset. An entry sent again while its replacement is still queued or held for review reports the groups that job will share with, so a group taken off the dataset since is no longer listed or counted as reading the layer, and a dry run of it is refused with error `A056` when that job will fail for keeping a group the entry leaves out.
- A publish manifest entry sent again while its earlier apply's job is still queued or running answers that its key belongs to a dataset you don't own when that dataset has passed to another owner since, in manifest version 1 too. It used to answer for the queued job as a skip.
- A version 2 publish manifest dataset result carries `job_pending`, true when the entry matched an earlier apply's job that is still queued or running, so a client polls `job_id` before sending maps that use the dataset.
- A publish manifest version 2 entry sent again while its earlier apply's job is still queued or running is now refused, in an apply as in a dry run, when the caller's roles no longer cover what that job writes, where it used to be answered for the job as a skip. It is refused with error `A056` when the group change it asks for would be refused and the queued job will be refused the same way, where it used to answer `dataset_busy`; a job that will still publish answers `dataset_busy` as before.
- A publish manifest version 2 replacement whose job would be refused, because its new level or groups would strand one of the owner's shared maps or because the dataset would keep a group the entry leaves out, is now refused when it is applied: the entry answers error `A056` with no `job_id`. It used to answer `update` with a job id, and the failure showed only on that job, so a client that polls the returned job should read the entry's error instead.
- Overlay authors: `EXTENSION_API_VERSION` is now 29. `ProcessingPort.apply_manifest_maps` takes `pending_datasets` as a map from the key and the dataset id of each of the request's entries that change their dataset to a `PendingManifestDataset` from `app.core.processing_port`, a named tuple of the visibility, status, title and groups the entry publishes and whether a role grant keeps the dataset restricted. `RecordAudienceQuery` gains the optional `group_ids`: when it is set, `record_audience` answers as if the dataset were shared with exactly those groups, which a publish dry run uses for a dataset the same request shares; an overlay whose `record_audience` reads group grants itself must honor it, and one that passes the query to the community default needs no change. `ProcessingPort.plan_manifest_groups` takes the optional keyword-only `planned_from`, `granted_at_plan` and `record_status`, the dataset's visibility and groups when a queued job planned its share, and then answers what that job would share now; its `ManifestGroupsPlan` gains `refused`, default None, set when that share's write would strand one of the owner's shared maps at the `level` and `record_status` the job shares it at. `ProcessingPort` also gains the required `manifest_publication_refusal`, which judges a queued job's publication by the same shared-map guard on the group grants its share leaves. An overlay that wraps the default port by delegation only needs to declare 29, passing the new keywords through if it names the method's arguments.
- `POST /auth/change-password/` refuses a new password that matches the current one with 400.
- The sign-in page, when password sign-in is off, says that a first sign-in creates an account (if registration is open), shows the provider buttons with their names, and lists the administrator password link below them.
- A STAC `POST /stac/search` whose paging link, written as a GET URL carrying every filter, would be longer than 4,096 characters now gets a POST link instead: `href` is the search endpoint, `method` is `POST` and `body` repeats the request's filters with that page's `limit` and `offset`. Such a search, for example one with 1,000 ids, used to answer 502 behind the bundled nginx. Shorter POST searches and all GET searches keep their GET links. The `Link` header on STAC and OGC responses now leaves out POST links and any link longer than 1 KB, which stay in the response body, and the bundled nginx allows 16 KB of response headers on `/api/`.
- The catalog home page no longer downloads the map viewer's code on a first visit, where no map is shown; it loads when a map opens.

### Deprecated
- On a collection whose table has a column named `sortby`, `GET /collections/{dataset_id}/items?sortby=value` still filters that column for equality, as it did before items could be sorted, and doesn't sort. From 2027-03-05 `sortby` sorts on every collection; filter such a column with CQL2 instead, `filter=sortby = 'value'` for text or `filter=sortby = 42` for a number.

### Fixed
- A dataset's Download button in the Access tab now fetches the export through the app's own API address. When the server's public API URL named a different origin than the page, such as a dev server or another host name, the browser blocked the request and nothing downloaded.
- An import committed while its upload was still completing is now refused with the usual "complete the upload" 400, and committing again goes through. Before, such a commit was checked against what the job held before the upload finished: a 3D Tiles tileset skipped the commit's check of its size against the storage quota, and a point cloud failed with a 500.
- The DCAT 3 feed writes each distribution's `dcat:accessURL` as an IRI node (`{"@id": url}`) instead of a string literal, and in the DCAT 3 and GeoDCAT-AP feeds `dcterms:license` is `{"@id": url}` for an `http(s)` URL and `{"@type": "dcterms:LicenseDocument", "rdfs:label": name}` for a license name (before, the dataset-level license was a string in both feeds and a GeoDCAT-AP distribution's was `{"@id": name}`), so RDF consumers read links rather than text. A tile URL template is not an IRI, so a tile distribution's `accessURL` (and a GeoDCAT-AP `dcat:endpointURL`) is now the dataset's URL and the template is in the distribution's `dcterms:description`, and GeoDCAT-AP no longer writes `dcat:downloadURL` for a templated download row. DCAT 3 distributions now also write `dcterms:description` for every stored row that has one, which they never did. DCAT-US also treats a URL holding only `}` as a template. JSON clients that read these fields as strings now read the `@id` of an access URL or a license URL, and the `rdfs:label` of a named license; a license URL with a character an IRI can't hold, such as `{`, is published as a named license.
- `scripts/upgrade.sh` on an install pinned to `GEOLENS_VERSION=latest` now reads the release the running api image reports before it changes anything, prints that exact version in the rollback steps and restarts it when the upgrade fails after the app was stopped but before the migration finishes. Before, the rollback re-pinned `latest`, which by then named the new release. When the version can't be read it asks for it, or stops without changing anything if there is no terminal.
- A STAC item or OGC API Records record whose temporal extent is stored as dates now publishes `end_datetime` as the last second of its end day (`2026-06-11T23:59:59Z`, as the collection extent already does) instead of the start of that day, so it matches the datetime search that includes the whole end day.
- A dataset's Change History now says when the system turned retention off, and why: "Retention turned off: the column seen_at is missing" or "is no longer a date or timestamp", instead of "Changed: retention, retention_cleared".
- A filtered OGC API Features items page (`filter`, a property filter or `bbox`) for a registered view or materialized view whose ids repeat no longer includes rows the filter excludes. A row that shared an id with a matching row used to be returned with it.
- Map builder saves and layer writes now carry the map version the user saw in more cases, so a change made in another session is refused instead of overwritten: a save sends only the map settings edited on this visit, such as the title, description, notes, basemap, terrain, view, plugins and legend title (a save from a builder opened on an older cached copy used to put back the values an earlier save had replaced), a layer delete held while offline or a save still running after leaving the builder keeps the version from when the user acted, the group picker applies its additions and removals to the groups a refetch shows instead of granting back one another editor revoked, and against a server that returns no version after a layer add or bulk delete the builder reads the map once before the next write. A few writes that used to be refused as changed elsewhere now go through, a refused layer removal no longer brings back a folder deleted meanwhile, and a layer delete answered 404 counts as done unless the map itself reads as gone, whatever the error's wording. The MCP `set_camera` and `set_basemap` tools take an optional `expected_updated_at`, and `add_layer` styles a new layer on the version it read after the add when the server names none.
- The map builder no longer squeezes the map to a sliver when a layer or basemap editor and a right-rail panel such as Dashboard are open together on a narrow window. Opening one now closes the other when the map would fall under 340 px wide, and a Dashboard closed that way still opens on the next load.
- A GeoJSON file that declares its CRS as a link (a `crs` member of type `link` or `url`) is no longer read as WGS 84. GeoLens doesn't follow the link, so the preview now reports no CRS and sets `crs_unresolved`, the upload and URL import forms ask for the EPSG code, and the import fails with `missing_crs` unless `srid_override` is set, as it does for a Shapefile with no `.prj`. A zipped GeoJSON, a manifest source and a file re-upload follow the same rule. Such a file used to load with its projected coordinates taken as degrees. This changes the import contract: such a file now needs `srid_override`, and `crs_unresolved` is a new field on the upload and URL import preview.
- The replace-file dialog now asks for a CRS, and sends it as `srid_override`, when the commit would otherwise be refused as `missing_crs_reupload`: a file with a CRS GeoLens can't resolve, or one with none in a format that doesn't default to EPSG:4326. `POST /datasets/{dataset_id}/reupload/{job_id}/preview` gains two additive fields, `crs_unresolved` and `crs_required`, and refuses an unassigned `srid_override` with 422 as the commit does.
- The DCAT 3 and GeoDCAT-AP feeds now write four properties as the resources DCAT gives them, not as text. `dcterms:accrualPeriodicity` is an EU frequency IRI for each stored ISO 19115 word (`continual` is `CONT`, `biannually` `ANNUAL_2`, `asNeeded` `AS_NEEDED`, `irregular` `IRREG`, `notPlanned` `NOT_PLANNED`, and so on). In DCAT 3, `dcterms:accessRights` is a `dcterms:RightsStatement` node. Contact email, `vcard:hasEmail` in DCAT 3 and `foaf:mbox` and `vcard:hasEmail` in GeoDCAT-AP, is a `mailto:` IRI. `dcat:mediaType` is an IANA media type IRI when the text is a registered plain `type/subtype`; text with parameters, an `x-` subtype, a subtype with an uppercase letter, or an unregistered type GeoLens emits (`application/vnd.laszip+copc`, `application/vnd.flatgeobuf`) becomes a labelled `dcterms:MediaType` node. Access, download and endpoint URLs are percent-encoded where they held a character an IRI can't contain, such as a space, `|`, `[`, a second `#` or a stray `%`. Stored URLs and DCAT-US are unchanged.
- Registering a plain view that has any column besides `gid` and its geometry no longer fails with a server error, and a refresh of one no longer fails while sampling its values. Its sample values are now read from its first rows, since PostgreSQL can't sample a view at random; tables and materialized views are sampled as before.
- Registering a view or foreign table whose `gid` repeats, or that has a row without a `gid`, is now refused, with a message asking for a `gid` of its own on every row that does not change, such as the key of its base table: GeoLens identifies features by `gid`, so such a view served one feature in place of another. A view too slow to check within 10 seconds still registers and is flagged as not verified, a refresh of a registered view or materialized view that finds a repeated or missing `gid` still completes and flags the dataset, replacing the dataset's table clears the flag, restoring a kept view checks it again, and the dataset page shows a warning for either flag. Dataset responses carry the flag in a new `feature_id_issue` field, and a bulk registration result carries a new `refusal_code` field, a stable code for each refusal it can name, so the import page shows the reason in the reader's language. To check views registered before this release, run `python -m app.processing.ingest.gid_uniqueness` from `backend/` once (single-organization mode only). This changes the registration contract: such a view used to register; `feature_id_issue` and `refusal_code` are additive.
- A feature create that carries an `Idempotency-Key` on a registered view no longer answers 400. The create and its repeats work as on a table, including the refusal of a later attempt after someone else edited the feature.
- A feature write, the retention run and its settle step no longer contact a foreign server to lock a dataset's table when a foreign table inherits from it, is one of its partitions, or sits under a view the dataset reads. They took the lock by running an empty query that opened a connection to that server and failed or waited when it was down; the lock is now taken by a query the planner knows returns no rows, so no connection is made. A dataset that is itself a foreign table is no longer contacted for its lock either.
- A dataset export whose `where` filter PostgreSQL refuses on type grounds, such as a text column used alone as the condition or compared to a number, now answers 400 naming the filter, on GET and HEAD for every format. It used to answer 500, or 200 on HEAD for the formats converted by ogr2ogr.
- Column statistics, distinct values, AI metadata null counts and the GeoParquet export plan now read a materialized view's columns, which `information_schema` leaves out. Before, statistics answered 400 "Column not found", distinct timestamps weren't returned as UTC text, and the export didn't see json columns. Statistics and AI metadata no longer fail on a table or view with a json, xml or geometric-type column.
- GeoParquet export of a materialized view or a foreign table now streams its rows. Before, the export failed with a 500 because PostgreSQL refuses `LOCK TABLE` on those relations. The export still holds a read lock for the stream, so a `REFRESH MATERIALIZED VIEW` waits for it.
- Restoring an earlier version of an analysis result keeps its table one GeoLens made, so deleting the dataset afterwards drops the table; it used to be left in place on delete. Registration now refuses an analysis's output table that isn't registered yet while the analysis job still records it: `POST /ingest/register/` answers 400 with the reason in `detail`, and a `/register/bulk/` item fails with `refusal_code` `source_table_analysis_output`. A table already registered gets the existing `source_table_registered` refusal first. `GET /ingest/discover/` and the import page no longer list such a table: registering the output before the analysis did made the analysis fail. A table that only has the same name shape, ending in `_` and 16 hexadecimal characters, still registers.
- The hourly retention run now turns a dataset's row retention off when it finds the retention column missing from the table or no longer a date or timestamp, and records it in the dataset's change history and the audit log, as a refresh that loses the column does. The run used to skip the dataset and keep the setting, so on a registered table a column dropped in the database and later added back under the same name had its older rows deleted without anyone setting retention again. A dataset that reads from a view keeps its setting, and so does a column that is dropped and comes back as a date or timestamp before the run next checks it.
- Row retention is now turned off, with the same change history and audit log entry, in two more cases where its column is lost: when following a relationship finds the join column dropped from the database and that column is the dataset's retention column, and when a refresh measures the retention column retyped to something other than a date or timestamp, even if the column is a date or timestamp again by the time the refresh writes. A column retyped to a domain defined over another domain is measured as a custom type and loses its retention too, even when that domain resolves to a date or timestamp; set retention again after such a change. A refresh that turns retention off no longer leaves the record naming the last person who edited it as the one who made the change.
- On a dataset registered from a postgres_fdw foreign table, or from a table whose feature is stored in a postgres_fdw partition or inheritance child, a feature create sent again with the same `Idempotency-Key` and a higher attempt number now answers 409 `feature_changed` when someone else edited the feature in between, as it does on a table or a view. It used to overwrite that edit, because every row read through a foreign table carries the same transaction id, so the feature never looked changed.
- Opening a map that has a thumbnail but no share preview image now uploads the missing preview, so a shared link no longer shows the generic site card.
- A materialized view can now be registered (`POST /ingest/register/` and `/register/bulk/`); it used to be answered as a table that does not exist. One that has not been populated is refused with a message to refresh it first. A view, materialized view or foreign table that has a `geom` column but no `geom_4326`, or has no `gid`, is now refused before its rows are read, with a message saying what to select, since GeoLens can add those columns only to a table; it used to fail with "Failed to add" the column. Registration no longer writes to a view's existing `geom_4326`, which failed on a computed column and on other views wrote through to the base table; curved values are refused instead. A refresh of a registered view that has a `geom_4326` column no longer tries to write to it, an attempt that failed on every refresh and left the reader grant unrestored, and a refresh of an already registered materialized view now reports its geometry, extent and sample values.
- An account can now run at most two file or service previews at once. A third answers 429 with `Retry-After` on `POST /ingest/preview/{job_id}`, which also serves URL imports and presigned uploads, `POST /services/preview/`, and both re-upload previews, `POST /datasets/{dataset_id}/reupload/{job_id}/preview` and `POST /datasets/{dataset_id}/reupload/service/preview`. Admins are held to it too. With `REDIS_URL` set every API worker shares the count; without it each worker keeps its own. Previews used to have no limit, and each one can hold a subprocess and a worker thread for up to five minutes. The web app now previews at most two files of an upload batch at a time and waits out a 429 before it tries again, so a large batch still finishes; a client that previews in parallel should do the same. This changes the preview contract: those four routes had no per-account limit before.
- A GeoJSON file that declares a CRS GDAL can't resolve is no longer read as WGS 84. That covers a name that isn't a known code (such as `NAD83 / UTM zone 18N` or `ESRI:102100`), an unknown EPSG code, a `proj4` type and a `crs` given as a string. Like a link CRS, the preview reports no CRS and sets `crs_unresolved`, and the import fails with `missing_crs` unless `srid_override` is set. A file that declares WGS 84 as EPSG:4326, EPSG:4979, CRS84 or CRS84h in the short, URN or opengis URL form, or has a `null` or no `crs`, imports as before. This changes the import contract for those files: they now need `srid_override`.
- Deleting a dataset now moves the `updated_at` of each map that lost a layer with it, right after the delete commits, so a builder tab or client that read the map before the delete gets 409 `stale_write` when it sends that value as `expected_updated_at`, and those maps move up in lists sorted by last update. This is best effort: a map that another write holds for longer than the delete's 2 second wait keeps its version, and the skip is logged. A map's `updated_at` also only moves forward now: a write from a transaction that started before another write committed used to store an older value than that write's, which an older `expected_updated_at` could match.
- A map save that moves a layer to another dataset under the same filter, as a publish manifest that keeps the layer's widgets does, now checks that filter against the dashboard widgets' aggregate limits as if it had changed. Before, the new dataset's columns could make the filter count past the limit and the save went through.
- A zipped GeoJSON that declares WGS 84 by a name GDAL resolves without an EPSG code, such as `urn:ogc:def:crs:OGC::CRS84`, now imports as EPSG:4326 with no prompt, as the same file does uploaded on its own. The import and a file re-upload used to fail it with `missing_crs`. A zipped GeoJSON whose declared CRS can't be resolved still asks for one.
- A raster upload or replacement that holds more than one image is now refused before it is converted, with a message giving the number of images and asking for each to be uploaded as its own file. That includes a TIFF with any extra page, a thumbnail page included, unless the page is tagged as an overview or mask. Only the first page used to be imported, and the upload was then deleted, so the other pages were lost.
- A publish manifest entry sent again while its queued replacement's dataset has been deleted is now refused in version 1 too, where it answered `skip` for a job that publishes nothing, and a delete that lands while the entry is judged answers that refusal (`A099` in version 2) instead of saying the key belongs to a dataset you don't own or returning an internal error. That refusal and `dataset_busy` for the key's own queued job now carry that job's `job_id`. A replacement whose dataset is deleted before its worker starts now fails at once with `dataset_deleted`, where it stayed pending until the stale-job pass ended it an hour later. A map save or publish that moves a layer to another dataset now waits for a visibility change on the dataset the layer leaves, so the move is judged on that dataset as changed.
- A raster whose uncompressed size, from its declared width, height, bands and data type, is over the new setting `MAX_RASTER_UNCOMPRESSED_MB` (default 20480) is now refused when it is previewed, imported or used to replace a dataset, with code `raster_too_large` and the size and limit in MB, and a VRT mosaic whose half-resolution overview would be over it is built without that overview, as one that would not fit on disk already is. Set it for both the api and the worker, and raise it too if you raise `UPLOAD_MAX_SIZE_MB` well past its default. Such a file could be a few MB on disk and still keep a worker converting it until the job's time limit.
- Creating or regenerating a VRT, or adding or removing one of its sources, now fails, naming the member and the reason, when one of its members can't be combined with the first, such as one in another coordinate reference system, with a different band count or data type, a palette member beside grayscale ones, a member stored south-up, one smaller than a pixel at the chosen resolution, or a member that can't be opened. The build used to leave that member out and mark the VRT ready while its source list still named it. A VRT built that way now fails to regenerate until the member is removed or replaced with a compatible raster; the VRT it served before keeps serving meanwhile. When the first member is the odd one out, the message names it.
- An ArcGIS FeatureServer import or refresh that pages through a layer no longer lists every page before fetching the first, so a server that reports a huge feature count can't exhaust the worker's memory. A layer that reports more than 2,147,483,647 features, more than a dataset table can hold, is refused before anything is fetched.
- A service import whose URL the worker's safety check refuses, for example because the host now resolves to a private address, now fails with the refusal as its reason. It used to stay `pending` until the stale sweep ended it as "Stale: pending too long (never queued)". Nothing is fetched, as before.
- Probes and item walks of remote services no longer reuse a connection opened for another host name that resolves to the same address; each of their requests opens its own connection.
- A raster uploaded or replaced with a nodata override now gets overviews that leave the nodata value out, so zoomed-out tiles no longer average it into the data. A COG converted with a nodata or CRS override is now built with five overview levels, down to 1/32; it used to lose its two coarsest. Rasters converted before keep their overviews until they are replaced.
- A remote raster with one constant band now draws on the map with the same per-band stretch as its catalog preview, where it used to turn near-black.
- A GeoJSON file whose layer is a named FeatureCollection below the root, with its own `crs` naming a CRS that has no EPSG code (such as `ESRI:102100`), is no longer imported as WGS 84. The preview now reports no CRS and sets `crs_unresolved`, and the import and a file re-upload fail with `missing_crs` unless `srid_override` is set. Such a collection that declares CRS84 imports as before.
- A GeoJSON file whose layer is a named FeatureCollection below the root, with its own `crs` that is a link, a name GDAL doesn't know or another type it can't read, is no longer imported as WGS 84. The preview reports no CRS and sets `crs_unresolved`, and the import fails with `missing_crs` unless `srid_override` is set. A zipped file is held to the same rule.
- An ArcGIS OGC Features page that sets `exceededTransferLimit` but carries no `next` link no longer reads as the end of the collection. An import or refresh that reaches such a page fails with "collection may not be complete", and a preview without `numberMatched` reports an unknown total instead of the sample size.
- A GeoJSON source whose JSON report from `ogrinfo` can't be read now fails the read instead of importing as WGS 84 with no prompt, since the text report it falls back to names no CRS.
- A map save, story publish or published manifest map that fails after revoking the map's embed token no longer leaves the embed refused for up to five minutes while the token is still active. The token is refused once the revocation is saved, and not before.
- STAC Item Search now answers 400 when `intersects` is present but not a valid GeoJSON geometry, such as `{}` or an empty `intersects=`, instead of running with no spatial filter. Item Search and a collection's items list also answer 400 for an empty `bbox` instead of ignoring it. A search whose `ids` can't match anything now checks `bbox` and `intersects` before it answers its empty result, so an invalid one answers 400 there too. An absent or `null` value still means no filter.
- GeoLens no longer drops a table, view or partitioned table it didn't create after a file replaced a registered dataset's data. The replacement keeps the operator's relation as a previous version, and deleting the dataset, keeping more versions than the limit, or deleting that version used to drop it; each now stops tracking it and leaves it in place under its previous-version name, `<table>_previous_<version>_<dataset id without dashes>` with the table name shortened to fit 63 characters, which registration refuses: rename it to a new name before registering it again. The audit log names each relation left in place: a `dataset.previous_version_detached` entry with its schema-qualified name for a discarded or evicted version, and `detached_relations` on the `dataset.delete` entry. Restoring that version binds the dataset to it as a registered table again, so a later delete leaves it, as it now does for a registered table restored before this release. A kept view no longer makes those deletes, later replacements or its restore fail, and replacing a registered partitioned table keeps it and its partitions as the previous version instead of dropping them, including a partition registered as a dataset of its own.
- Pressing Escape in a search box, menu or dialog no longer clears the measure tool, a widget that crashed on bad data draws again once its data or settings change, and aggregates below 1 show two significant digits instead of "0".
- A legend whose radius classes run past the 24 px cell now scales the whole list to fit, so the largest classes draw at different sizes instead of the same one. A dashed line icon draws its dashes with flat ends, so a short gap stays open.
- A `.tif` or `.tiff` upload written as little-endian BigTIFF (the format GDAL writes for files over 4 GB) is accepted and ingested as a raster. Before, it was refused with "File content detected as 'unknown'".
- In forced colors, a dotted line icon shrinks its dots and halos so neighbouring halos stay apart, and a pattern that mixes dots and dashes keeps round dots while its dashes keep flat ends.
- `geolens export stac -o` now creates the file with the permissions your umask gives a new file and never loosens the permissions of a file it replaces. It used to set 0644 regardless, so an item carrying a signed download URL, as it can on S3 storage, was readable by other local users even with a restrictive umask or an existing owner-only file.
- `geolens logout` now fails, and keeps the instance's stored credentials so that running it again can finish, when the OS keyring holding the credential is locked or unavailable in the session, refuses to delete an entry it holds, or still returns one after deleting it. A credential stored in `credentials.toml` is still removed when the keyring can't be reached. Logout used to report that you were logged out while an API key stayed in the keyring, ready to be used again once the keyring unlocked.
- `scripts/restore.sh` stops before dropping anything when the API or worker is still running after `docker compose stop api worker`, including a `docker compose run` one-off the stop doesn't reach, and restarts only the ones that were running before. It used to ignore a failed stop and restore the dump while the API and worker could still be writing.
- `scripts/restore.sh` starts again only the `api` and `worker` services that were running before the restore, and names the ones it leaves stopped, so a restore-test instance keeps its worker off. When Compose can't say what was running, it starts neither and prints the command.
- `scripts/restore.sh` now restores into a new, empty database and swaps it in only after the restore succeeds, so a restore leaves either the dump or the untouched original database. It then reapplies and checks the database grants, and puts the original back if they fail. Restoring a pre-upgrade dump over the upgraded database, the rollback `UPGRADING.md`, `RUNBOOK.md` and `scripts/upgrade.sh` describe, used to fail partway when the upgrade had added a table with a foreign key to a dumped one, and left a database that was part old and part new. The replaced database is kept as `<db>_before_restore_<timestamp>`, so a restore needs free disk for a second copy; the script prints its name, its size and the `dropdb` command that frees the space. The new database gets the original's owner, encoding and locale, tablespace, connection limit, comment, database grants and `ALTER DATABASE` settings, and sessions still open on the original, such as the backup service's, are closed at the swap. When the restore fails or is interrupted, including by a second Ctrl-C, the script puts the original back; a restored copy that had already been swapped in is kept under its restore name, with the command to drop it, since a client may have written to it. If putting the original back fails too, the script says which database holds which name and prints the next safe command, or, when it can't tell, prints both databases' OIDs and says to drop nothing. Every command it prints names the Compose files and project directory it used. It refuses `POSTGRES_DB=postgres`, and it renames nothing if `POSTGRES_DB` was replaced by another database while the dump loaded.
- `scripts/restore.sh` now checks before it stops anything that the database volume can hold the second copy a restore builds, and refuses with both sizes when it can't; `RESTORE_SKIP_DISK_CHECK=1` turns the refusal into a warning. Running out of space partway used to stop PostgreSQL, taking the original database offline until space was freed, with a message about database names rather than disk. A failed restore now says so when the server's log shows a full disk, or when the server stopped answering. A restore whose `api` or `worker` doesn't start again exits nonzero with Compose's error instead of exiting 0, and a dump that fails validation prints pg_restore's reason, such as a dump from a newer pg_dump.
- `install.sh` now writes a digest of the generated admin password to `GEOLENS_ADMIN_PASSWORD_GENERATED` instead of `true`, so an operator who replaces that password in `.env` before the first start is no longer asked to change it again; `true` on existing installs keeps working.
- `make reset-db` now deletes only the database volume. It used to run `docker compose down -v`, which also deleted the upload-staging, backup and object-storage volumes, and on an install whose `.env` selects `docker-compose.prod.yml` that included every local backup.
- `scripts/upgrade.sh` no longer reports a pre-upgrade backup of a database that it never dumped. When `MIGRATION_DATABASE_URL_OVERRIDE` or `DATABASE_URL_OVERRIDE`, from the shell or `.env`, points the migration at an external server or at a database other than `POSTGRES_DB`, the upgrade stops before changing anything unless you back that database up yourself and pass `--external-db-backup-taken`; it then takes no dump, and its rollback steps send you to your own backup. It used to dump the bundled `db` container, call that dump your safe copy, and print a `scripts/restore.sh` rollback that restores the wrong database.
- `scripts/benchmark-shard-capacity.py` names the connected database in its report instead of the DSN, so a URI DSN's password is no longer written there, and a run without `--dsn` no longer fails when it writes the report.
- The showcase seeder's metadata pass no longer publishes a private dataset titled "Cambridge Parcels FY2027" unless it was uploaded from the seeder's own parcels file.
- OGC Records items, dataset search and its facets now answer 400 for an empty `bbox=` or `datetime=`, a STAC collection's items list answers 400 for an empty `datetime=`, and STAC Item Search answers 400 for an empty `ids` or `datetime` on GET and POST (`"ids": []`, `"datetime": ""`), where each used to run with no filter. An absent or `null` value still means no filter, and on dataset search and facets a valid `geometry` still takes precedence over `bbox`, empty or not.
- In a catalog with more than 5,000 embedded records, OGC API Records text search no longer repeats or skips a collection, and no longer leaves out a dataset when another match is removed or made private while the search runs. Semantic and hybrid search also no longer list a dataset that was made private while the search ran.
- After you follow a link inside the app, keyboard focus now moves to the page content instead of dropping to the top of the document. SAML metadata downloads respect a custom API base URL. The "View existing" button on a duplicate import opens the dataset without reloading the app. A failed SSO sign-in shows a fixed message instead of text taken from the link.
- A story draft save now answers the revision and document it wrote, not another editor's save that landed between its commit and its response.
- A story editor that finishes Publish after another tab saved the draft, with edits typed meanwhile, now reports the draft changed elsewhere instead of autosaving over it.
- A dashboard-only `PUT /maps/{id}` now refuses an indicator with no filter of its own on a layer whose filter is past the aggregate's limit, as the layer save already does.
- A shared map, an embed or the map builder whose layers draw from more than 50 datasets now shows its data layers. The page asked for every dataset's tile token in one request, which the server refuses past 50, so only the basemap drew; it now asks in groups of 50.
- Notes typed in the map builder while a save is in flight are no longer replaced by the saved notes when the save finishes.
- Clearing a map's description in the map builder and saving now removes it. The save used to report success and keep the old description.
- When the sign-in page can't load the list of single sign-on providers, it now says single sign-on is unavailable instead of showing no sign-in buttons and no message.
- OGC API Features items now answer 400 for an empty `bbox=` instead of returning unfiltered features. STAC Item Search now answers 400 for an empty `collections` (`collections=` or `"collections": []`), where it used to search every collection the caller can see. The STAC API README asks for one or more collection IDs, though its OpenAPI schema allows an empty list, so refusing it is GeoLens's choice. A value such as `collections=,` or `[""]` still matches nothing, as an unknown ID does. A search whose `ids` can't match anything now checks `datetime` before it answers its empty result, so an invalid one answers 400 there too. An absent or `null` value still means no filter.
- OGC API Features `items` with a CQL2 `filter` or a matching `If-None-Match`, `queryables` and `POST /datasets/{id}/aggregate/` now work for a dataset whose table is a materialized view, where each answered 503.
- `datetime` on STAC search, OGC API Records, `/search/datasets` and `/search/facets` now compares a record's creation time as an instant in UTC. `datetime=2026-06-10T23:00:00-05:00` matches a record created at 04:00 UTC on 11 June, not a record created at 02:00 UTC, and an instant or interval bound with a time no longer matches the whole day around it. A bare date still names its UTC day, and an offset now moves the day a bound names for records with a temporal extent. `/search/datasets` and `/search/facets` now refuse a `datetime` that is not RFC 3339 (an hour past 23 such as `25:00:00Z`, or a time with no offset) with 400.
- OGC API Features items paging no longer fails with 400 on a registered table with negative feature ids: `after_gid` accepts a negative cursor, so the `next` link works.
- Importing a STAC item with a six-value bbox (`[minx, miny, minz, maxx, maxy, maxz]`) now stores its horizontal extent, not one that read the elevation as the east edge.
- A registered table that was replaced from a file and then restored to its registered version on 1.35 or earlier is still bound as an upload, so OGC, aggregate and export reads treat it as a copy GeoLens made. A one-off command, `python -m scripts.repair_restored_bindings` from `backend/` (single-organization mode only), binds each such dataset as registered again when its version rows and the restore's audit entry agree, binds an analysis result restored the same way as a table GeoLens made, leaves any other dataset as it is, and prints how many datasets it checked, repaired and skipped, by reason. Each repair records a `dataset.binding_repair` audit event, and running it again changes nothing it already repaired. A restore now binds a dataset as registered only when the version it restores was first recorded from a registration, not from a version kept before 1.27 or a row an earlier migration wrote, neither of which records its format; such a restore keeps the dataset's current binding, the file that had replaced that version, and the command skips it as `restored_version_unrecorded`.
- Behind chained proxies, a comma-separated `X-Forwarded-Proto` or `X-Forwarded-Host` no longer produces a malformed origin when `PUBLIC_API_URL` and `PUBLIC_APP_URL` are unset; the first element of each header is used, and a forwarded scheme other than `http` or `https` is ignored.
- The bundled nginx now takes the first value of a chained `X-Forwarded-Proto` from a trusted proxy, as it already did for a single value, so `https, http` no longer falls back to the scheme of the hop in front of the API.
- A dataset export's `where` filter with text shaped like `%(name)s` in a quoted value or column name, such as `name LIKE '%(former)school%'`, no longer answers 500 or counts different rows when the export counts its selection or writes GeoParquet. Those steps now read the filter as written, as the other formats do. A GeoParquet export of a dataset with a column named that way no longer fails either.
- After a dataset is deleted on a deployment whose API workers share the tile cache through Redis, tile requests for it on a worker that did not serve the delete now answer 404 at once. Each request used to wait up to a second for that 404 until the worker's cached metadata expired, up to 60 seconds later. Once a worker's re-read finds a raster dataset gone, its later requests for that raster answer 404 as well, where they kept answering from the stale metadata or with 500 until it expired.
- A dataset with a column whose name holds text shaped like `%(name)s`, such as a CSV header `%(label)s`, no longer answers 500 on feature reads and aggregates, and no longer reads a different value when the name matches one of the query's own parameters. A raw SQL query or AI chat query with a literal such as `'%(x)s'` or `' :x'` now returns it as written instead of failing.
- KML and KMZ exports no longer fail with a server error when the selected rows hold an invalid polygon, such as a self-intersecting ring, or an empty geometry. Invalid polygons are written repaired, an empty part of a multi-part geometry is left out, and an empty geometry becomes a placemark without a location; lines, points and every attribute are written as stored.
- The sweep that purges ingest jobs past retention no longer fails, and rolls back its stale-job settlement with it, when more than 32,767 staged files are purgeable in one pass.
- Committing a presigned upload before its completion call now answers 400 and leaves the upload committable once it completes. It used to answer 400 and then refuse every later commit with "Job already processed", so the upload had to start over.
- Retrying a failed import now drops the staging table its last attempt left in the database, if the cleanup pass hasn't yet, before it queues the job again. A table it can't drop, such as one a view depends on, is kept, and the retry answers 409 and leaves the job failed. A retry used to leave that table behind for good. A retry of a job deleted while the request ran answers 404.
- A config import that creates an OpenID Connect provider, including one from an exported config, no longer fails on the dry run or on apply in the Community edition.
- Two sign-ups, or an admin-created account and a sign-up or first SSO sign-in, that claim the same user name or email in different letter case at the same moment no longer both create an account. The second now waits for the first and is refused as taken, so neither spelling is left unable to sign in.
- A request with an API key whose last use is due to be recorded no longer waits for a second database connection when the pool has none free. It records the use if a connection frees within a second and otherwise skips it, instead of stalling until the pool timeout.
- A `map_author` API key whose owner is an administrator is now refused the admin routes a `publish` key is refused, with a 403 `api_key_scope`: everything under `/admin/` (users, the user CSV export, audit logs, API keys), a dataset's keys, `/settings/all`, `/config-ops/export`, `/ingest/discover` and any route that needs an admin permission. It used to read all of them. It also lists only its owner's own sharing groups (`/groups/mine/` and `me.groups` in `/capabilities/`) and reads in full only the ingest jobs its owner started, or whose held replacement its owner submitted. It now also reads the catalog as its owner would without admin rights, as a `publish` key does: another user's private or draft dataset answers 404, and another user's column-change feed and map embed tokens answer 403 where the key can see the dataset or map, and 404 where it can't. The key still lists its owner's own keys and creates and styles maps. This changes the API key contract for such a key: those admin routes answered 200, and another user's private or draft dataset was readable.
- In Community, an enabled SAML provider left over from a paid edition no longer counts as a way to sign in when a settings save, a configuration import, or disabling or deleting another provider would turn off password login. Community sign-in does not offer SAML, so those changes are now refused. Disabling or deleting a provider is also judged on the provider as a concurrent change left it, and deleting a provider sign-in doesn't offer is no longer refused.
- Signing out in one tab while another tab of the same browser signs in to a different account no longer erases that sign-in's cookie or ends its session. The sign-out now holds the lock that sign-ins and refreshes take; when another tab already holds it, the sign-out sends only its access token, without cookies, so its response can't clear the cookie that tab writes. A sign-in to the same account that is already in flight when you sign out can still have its new session revoked on the server, since signing out ends every session of the account.
- Enabling a generic OIDC provider now needs a discovery URL or an authorization endpoint, on create, update and configuration import; a provider without either answers 422. An enabled one saved earlier without either is no longer offered at sign-in and no longer counts as a way to sign in when password sign-in is turned off; add a discovery URL or endpoints to bring it back.
- A `POSTGRES_PASSWORD` or `POSTGRES_USER` that contains `@`, `:`, `/` or `%` now builds a working database URL for the API, migrations and tests. The web API used to fail to connect at start-up while the worker connected.
- A KML, KMZ, CSV, Shapefile or PMTiles export no longer asks the database for GDAL layer metadata, which none of those formats write. On a database that has GDAL's `ogr_system_tables` schema, the lookup logged a permission warning when the runtime role could not read it. GeoPackage, FlatGeobuf and GeoJSON exports still read that metadata, since they carry it into the file.
- Collections, saved searches and VRT generation history no longer repeat or skip a row between pages when several rows share a timestamp, and the collections listed on a dataset come back in name order. The maps gallery loads less data per card. The column rename and drop warning now counts dashboard widgets that read the column, and no longer over-counts a column whose name contains an underscore. An edit to a record's contacts, keywords, translations or distributions is now audited in the same transaction as the edit.
- A second `PATCH /datasets/{id}` sent with an out-of-date `expected_updated_at` is now refused with 409 when the earlier edit came from the same account and changed only a dataset field such as `quality_statement` or `source_url`.
- Two edits to one attribute at the same moment, one setting `units` and the other another field, no longer lose one of the two entries in `user_modified_fields`, so a re-upload keeps the curated `units`.
- Changing a column's type no longer replaces a domain type an owner set by hand. An unedited domain type still follows the new type.
- `GET /datasets/{id}/features.geojson` now returns the Z coordinate of 3D geometries, as its description says.
- With an AI provider configured, a search no longer skips one result and repeats another when paged. Results that tie in the merged order are now sorted by id. Contract change for the search API and OGC API Records clients: in a catalog with more than 5,000 embedded records, a match found only by vector search past the 200 nearest is no longer returned on any page, `numberMatched` is now the exact count of results paging can reach, without the extra one it used to add, and `next` no longer points past the last page.
- Replacing a raster no longer deletes a GeoTIFF download link added by hand with an `http` or `https` URL. Only the managed GeoTIFF row is swapped.
- A `datetime` in year 0000, such as `0000-02-29T00:00:00Z` or `0000-01-01T00:00:00Z/2021-01-01T00:00:00Z`, is now accepted on OGC API Features items, OGC Records items, dataset search and STAC search instead of answering 400. A year-0000 start reads as an open start, and a year-0000 instant or end matches only records whose time range has an open start. Such a value must be valid RFC 3339 as a whole, so `0000-02-30` and a reversed interval still answer 400.
- A feature edit or delete on a registered view whose feature ids repeat is refused with 409 and changes nothing, where it used to change or delete every row sharing the id and leave the feature count off. A dataset whose `feature_id_issue` is `feature_ids_repeat` refuses feature writes with 409 until a refresh clears the flag.
- Registering a table from the import page now shows a refusal in your language, with the table's name, for every reason registration refuses one: a missing, staging, kept-previous-version, already registered or deleted-name table, an unpopulated materialized view, a misnamed geometry column, an undeclared SRID, a view without a `geom_4326` or `gid`, a curved `geom_4326` or an undeclared SRID on a view, an unusable or repeated `gid`, and a failed preparation step. `POST /ingest/register/bulk/` returns the code in `refusal_code` beside the English `error`, which is unchanged; the codes are listed in the field's description.
- After someone else accepts a held file replacement, such as an admin accepting a held publish manifest update, the account that submitted it can read the job that publishes it through `GET /jobs/{id}` and `POST /jobs/status/`, with its publish key too. Those reads used to answer 404 and `not_found`. This covers a held file re-upload and a held publish manifest update from any source, since a manifest stages its source as a file. Accepting a held service re-upload, service refresh or database refresh fetches the source again, and the job that does it is still read only by its creator and admins. Who may cancel or retry a job is unchanged, and no other account's jobs become readable.
- A version 2 publish manifest refused for a local staging path now tells a non-admin caller to send the file through `POST /api/ingest/upload` and use `upload:<job_id>` with its `checksum`.
- A publish manifest version 2 dry run (still a preview) now judges a layer's move to another dataset on the sharing the same request publishes for either dataset. It used to read both datasets' sharing as it was before the publish, so it could answer differently from the apply that follows once the datasets are published. A move that widens who reads the layer takes the manifest's styling (`A073`) when the map's styling is kept, and is refused with `A099` under a dashboard this server can't rewrite. A kept layer moving to a dataset the request creates, which the dry run used to pass over, gets warning `A052`: its styling is judged once that dataset is published, unless the move already widens. A kept layer on a dataset another job is still writing, moving to a dataset the request creates, now gets error `A052` in the dry run, as the apply answers, where the dry run used to say nothing.
- A publish manifest version 2 entry (still a preview) sent again while its earlier job is queued or running is now refused with error `A099` when that job replaces a dataset that has since been deleted, in a dry run too. It used to be answered `skip` for a job that could no longer publish, and a dry run judged the request's map layers as if that job would create the dataset. Once that job has ended, publishing the entry again creates the dataset.
- An edit to a dataset's tile column list or columns now reaches the next vector or cluster tile. Tiles used to be built and served with the old column list for up to a minute, so a column taken off the list could still appear in them. With more than one API worker and no `REDIS_URL`, a worker that did not handle the edit can still serve tiles it had already cached for up to a minute, but builds new ones from the new list.
- The "Browse catalog" and "Sign in" actions on the error card of an expired or invalid map link now open in a new tab when the map is embedded in another page, instead of loading the app inside the embed frame.
- A refresh or replacement that drops a column now takes it off the dataset's tile column list, as dropping the column by hand does. The old name used to stay listed, so a later column added under that name was published in tiles and embed reads without anyone choosing it. Adding a column under a name the list already holds no longer publishes it either, and renaming a column now moves the relationships joined on it to the new name instead of leaving them broken.
- An analysis job that fails after building its output table no longer drops that table when someone registered it as a dataset in the meantime, and the cleanup waits for a registration still in progress. It used to drop it, leaving the new dataset without its table.
- Switching AI features off now stops a running embedding backfill before its next batch, with no further calls to the embedding provider. The job ends failed with code `ai_disabled` and says how many records it reached. It used to run to the end.
- An unfiltered export of a dataset whose feature count is unknown, or of a registered table, now counts the table, up to the 5,000,000-feature limit, and is refused over it. It used to trust the stored count, which a registered table can outgrow.
- A CSV export requested with `xy=true` that resumes with a bare `Range` header after a replacement added `longitude` or `latitude` columns now gets the whole new file. It used to get a slice of the new file to append to the old one.
- An analysis job's checks on its inputs now run under the analysis statement timeout, so a source locked by a replacement or an `ALTER` fails the job on that timeout instead of holding its slot until the lock is released.
- In publish manifest version 2 (still a preview), a map shared with the whole organization now gets one `A056` warning naming its datasets that are published and internal or public but that an installed permission extension keeps from some active account, in a dry run and in an apply. A dataset that several layers draw is named once. An account the extension can't classify counts as kept from it. A dataset the same request publishes is judged on the audience its entry leaves it with. The check used to follow the built-in rule alone, so such an account saw the map without the layer and the publish said nothing. Without a permission extension the warnings are the same as before.
- When a relationship read finds its join column was dropped directly in the database and takes it off the dataset's column list, the dataset's cached vector tiles are now cleared too. They used to keep the dropped column's values until they expired.
- Raster conversion scratch that a killed worker leaves in the staging directory is now removed by the periodic sweep once nothing has written to it for four hours; the working directories and overview copies are named `geolens_raster_scratch_*` and `geolens_raster_copy_*`, and a copy that fails part way no longer leaves its partial file. Scratch that earlier versions left there under `tmp` names (`tmpXXXXXXXX` directories holding `source.cog.tif` or `source.vrt`, and `tmpXXXXXXXX.tif` copies with any `.ovr` beside them) is not removed by the sweep and can be deleted by hand while no import is running. A two-band remote raster with statistics now draws its first band alone, where its second band used to be read as transparency, and when a drawn band of a remote raster has no recorded minimum or maximum every band keeps the data type's range instead of all being stretched to the first band's.
- A VRT or mosaic build no longer loses its scratch directory to the staging sweep while it uploads overview files one after another; each upload now refreshes the directory first. A single upload that itself runs longer than four hours is still exposed.
- In the map builder, the map attribution now starts folded to its (i) button instead of open, and the button opens and folds it again; the viewer, embeds and other maps are unchanged. An open attribution that wraps over several lines is no longer covered by the floating legend or a toast, which sit above it. When the map is too short for the legend to fit between the zoom controls and the attribution, as with the attribute table docked, the legend folds to a toggle that opens it over the map, and the active filter chips are no longer clipped or covered. On a phone held sideways the mobile button column stops above the attribution button and scrolls instead of covering it.
- A map builder tab, MCP tool or API client editing a map's layers no longer silently replaces layer changes another session made since it read the map. `PATCH /maps/{id}/layers`, `POST /maps/{id}/layers`, `DELETE /maps/{id}/layers/{layer_id}` and `POST /maps/{id}/layers/bulk-delete` accept an optional `expected_updated_at` (in the body for the PATCH and bulk delete, as a query parameter for the add and the removal) and answer 409 `stale_write` when the map changed since; each now returns the map's new `updated_at` (the `X-GeoLens-Map-Updated-At` header on the add and the removal, an optional `updated_at` on the bulk delete). The builder sends it with these and with its map saves, visibility and group changes, and offers a reload when one is refused.
- A video URL in a feature popup now shows its address as a link under the player, so a video on another host, which the page policy blocks, can still be reached.
- The STAC import page now loads result thumbnails with no referrer, and `EGRESS.md` lists that browser request.
- A refresh, replacement, restore or database import that drops the column a dataset's row retention reads, or leaves it no longer a date or timestamp, now turns that dataset's retention off and records it in the dataset's change history and the audit log. The setting used to keep the column's name, so a column that later came back under it had its older rows deleted without anyone setting retention again.
- After an admin accepts a publish manifest replacement that was held for review, the account that submitted it can follow it to the end. The held job's status, from `GET /jobs/{job_id}` and `POST /jobs/status/`, names the job the accept queued in the new `accepted_by_job_id`. While that job is queued or running, the submitter applying the same entry again, in manifest version 1 or 2 and in a dry run, gets `skip` with that job's id (and `job_pending` true in version 2), as long as the entry, the manifest version and, in version 2, `public_fallback` are the ones it held and the submitter still owns the dataset. It used to answer that the key belongs to a dataset or apply you don't own. A changed entry, a dataset since transferred to someone else, and any other account are still refused that way.
- A map thumbnail or share image stored before 1.36 doesn't record the datasets it shows, so it kept being served after the map's layers changed. A one-off admin command, `python -m app.modules.catalog.maps.clear_unstamped_images` from `backend/` (single-organization mode only), clears every such image and deletes its stored object, so the map builder stores a new one the next time the map is opened; images stored by 1.36 are kept, and running it again changes nothing. It prints how many maps it checked and images it cleared, names any map it skipped because another change held it, and takes a `--dry-run` flag that counts what it would clear without writing anything.
- A full `PUT /maps/{id}` whose `layers` carries the id of a layer a publish manifest removed from the map now answers 409 with `detail.code` `stale_write`, naming the layers in `detail.layers`, and writes nothing, also when it sends an older `expected_updated_at`. It used to bring the layer back as a new layer without its manifest key, which later publishes never removed. Each map keeps the 200 most recent removed layer ids; a client that needs protection however many publishes came in between sends `expected_updated_at`. Removals made while a server still runs the previous release, during a rolling upgrade, are not recorded. Ids that name no layer the map had still create new layers. This changes the map `PUT` contract: such a save used to answer 200. A publish result's `removed_layers`, and its `A059` messages, now leave out a keyed layer the publish kept because its dataset is hidden from the publisher.
- An embedded map or story no longer shows the rest of the app inside the host page when a link, an error page's buttons or the session-expired prompt navigates away from the embed. In any frame, a same-site one included, a page other than a shared map or a story's embed page shows a notice instead, with a button back to the embed and a link that opens the page in a new tab. The error page in a frame offers Reload in place of Go back, which could move the host page's history.
- A `PUT /maps/{id}` that changes only `visibility` now waits for another save of the same map to finish and then writes its own visibility. When another publish committed while it waited, the map used to stay at that visibility while the response reported the one requested.
- `PATCH /maps/{id}/embed-tokens/{token_id}/` with a body that leaves out `allowed_origins` now leaves the token's origin restriction unchanged and records no update. It used to clear the restriction. Sending `null` or an empty list still clears it.
- In the map builder, a description saved while you left the map and came back before the save finished is no longer cleared by the next save of the blank field.
- `scripts/upgrade.sh` now stops before changing anything when the API, which migrates `DATABASE_URL_OVERRIDE` as it starts, would migrate a different database from the migrate step, including two external URLs that name different databases; it used to back up or confirm only one and let the API migrate the other with no backup. The rollback steps it prints, and those in `UPGRADING.md` and `RUNBOOK.md`, now clear an exported `GEOLENS_VERSION`, say to pin an exact version in place of `latest`, and remove the new release's `migrate`, `api`, `worker` and `backup` containers in the install's Compose project, exporting the `COMPOSE_PROJECT_NAME` the upgrade ran with, or unsetting it when it ran without one, before the restore, since `restore.sh` restarted them and their migrations moved the restored database forward again; they also say to stop any other writer before restoring an external database. When the migrate step and the API reach the same database name through different hosts or ports, the script says so without printing either.
- In the map builder, Ctrl+S or Cmd+S while another map is still loading no longer writes the previous map's name, description and other settings into it.
- Replacing the data of a dataset registered from a PostGIS table, view or materialized view, from a file or from a service, is now refused with 409 and code `registered_table_reupload_unsupported` before anything is staged or fetched. A refresh of a service binding left over such a table is refused the same way, and a replacement that is already queued, or that comes from a publish manifest, fails with the same code before anything is renamed. It used to rename the operator's table to a previous-version name and give the new data the original name, so other tools writing to that name wrote into GeoLens's copy. Change the data in the operator's table, or add the new data as a new dataset. The dataset page's Re-upload action is now disabled for such a dataset and says why; an analysis output GeoLens created can still be replaced. This changes the replacement contract: such a request used to be accepted.
- Restoring a kept version of a dataset whose live data is a table, view or materialized view the operator registered is now refused with 409 and code `registered_table_reupload_unsupported`, and a restore that is already queued fails with the same code before anything is renamed. The restore used to rename the operator's table to a previous-version name and put the kept copy under the original name. Two kinds of dataset meet this: a registered table that a file replaced before such replacements were refused, once a restore has put the operator's table back, and a dataset whose live data was restored from a version kept before versions recorded their source, which can't show that it wasn't a registered table. An operator can change the data in their table; for a dataset of the second kind, add the data as a new dataset. Restoring the version that holds the operator's table, while a kept copy is live, still puts that table back.
- A map's share link and embed now show the dashboard widgets that need no layer, such as Text, when the reader can see none of the map's layers or the map has none. `GET /maps/shared/{token}` used to leave out `dashboard_config` in that case, so the widgets showed only on the map's own page.
- A check that reads many datasets' audiences in one statement, such as whether a VRT or a shared map reaches past its datasets' audiences, now gives each dataset's `record_audience` predicate bind parameter names of its own and starts a new statement before PostgreSQL's limit of 32,767 parameters. With a permission extension whose predicate bound a per-dataset value under a fixed name, one dataset's value was used for every dataset in the batch, and a batch of large predicates could fail. A predicate that builds a CTE under a fixed name is still not supported, and one predicate that binds more than 32,767 values is not split, so a check that needs it fails. (thanks @orshih6 for their first contribution, #4417)

### Security
- In the map builder's share dialog, Regenerate on an embed token and Regenerate link now give the replacement embed token the allowed domains of the one they replace, and Regenerate link recreates the token for a fully public map whose token was locked to domains. Both used to mint it with no domain lock, so the new embed code could be framed by any site. Both read the map's embed tokens again first, so domains added in another tab carry over, and refuse with an error, revoking nothing, when they can't. A retry in the same dialog after a regenerate that failed past the revoke keeps the domains too; reloading the page in between still loses them.
- The problem reporter now removes the share token from a copied share-card link (`/api/maps/shared/<token>/card`) and an API key, whether sent in an `X-Api-Key` header or pasted on its own, from what it attaches and from the text typed into the report, before anything is sent to GitHub.
- After an admin corrects an `owner_map` entry for an ArcGIS group member, the next run of the ArcGIS migration removes the account the name used to resolve to from the GeoLens group, as well as adding the new one.
- An unsent problem report no longer carries over to the next account to sign in in the same tab. The report form now starts empty whenever a sign-in starts or ends, including a session whose profile hadn't loaded; a token refresh keeps the draft.
- Images in feature popups no longer send this site's address to the host they load from.
- Logs no longer carry the query, fragment or username and password of a URL a caller submitted for a URL import or a service probe or preview, where a signed link's credential, such as a `download_ticket=` value, used to survive whenever its parameter name wasn't one GeoLens knows to redact. The URL import's own log lines, the task queue's records of the download job, the service probe and preview log lines and the GDAL source and error text a preview logs now show scheme, host and path only; a link that can't be read safely shows as `<unparsable URL>`. A failed service request logs its HTTP status and the request URL cut the same way, not the error text, which can quote a redirect's URL. The job row still records the import's URL with its port and path. Audit rows keep the redacted URL with its query, as before.
- A file import whose PostgreSQL connection fails no longer writes the end of the database password to the worker log. When GDAL echoes the connection string it masks only the first word of a password that contains a space or a newline; the log now ends at `PG:***`, as service and database imports also do, and an export's error text is cut the same way.
- Under a permission extension that refuses someone a public, published dataset, such as an overlay that blocks anonymous reads or one that failed to start and denies everyone, that dataset's vector, cluster and raster tiles and its tile tokens now answer 404 to that caller, as the dataset's own page does, or 403 when the request carries signature parameters that don't verify, as for a dataset that doesn't exist. They used to be served to anyone, marked for shared caches. With any permission extension installed, a tile is marked for shared caches only when the extension would admit an anonymous caller, and never for a request made with an API key. For a tile requested with a tile token or an embed token, that answer is remembered for 30 seconds per dataset, so after an extension begins refusing anonymous readers such tiles can still be marked for shared caches for up to 30 seconds. A tile marked in that window, like one stored before the extension began refusing, stays in a shared cache until that cache lets it expire: the bundled nginx keeps raster tiles for up to an hour and serves them without checking the signature. Installs without a permission extension serve these tiles as before.
- After the set of datasets a map draws changes, its thumbnail and share image are each withheld until a new one is stored for it. That covers removing the last layer that draws a dataset by any route, a builder save that drops it, swapping a layer for one on another dataset, turning terrain off or changing its dataset, and deleting a dataset the map drew; adding a layer on a dataset the map didn't draw withholds them too. Removing or adding a layer on a dataset the map still draws changes nothing, and the images stay. A withheld image answers 404, map responses and lists show no URL for it, and a shared link shows the site card while the share image is withheld. A stored image used to stay readable by anyone who could read the map's remaining layers, so a picture of a removed private layer outlived it. The map builder stores both images when its owner or an admin saves the map, and the withheld ones when they open it; an image uploaded through the API is served on its own. Images stored before this release, or by an older server during a rolling upgrade, keep being served until they are replaced, unless the map's other image is withheld for a change to its datasets; when that other image is then stored again, the older one is cleared until a new one is stored for it too. A map's images are also withheld while a mosaic it draws has its tiles refused because the owner of one of its sources narrowed who can read it. An image upload now answers 409 `stale_write` when the set of datasets the map draws changes while it is stored; a client that wants a change to a layer on an already drawn dataset caught too sends `expected_updated_at`. This changes the map image contract: a stored image could always be read, and map responses always carried its URL.
- A map's thumbnail and share image are also withheld after a mosaic the map draws, as a layer or as terrain, gains or loses a source, until a new image is stored for the map.
- `POST /ai/generate-map/` and `POST /ai/generate-map/stream/` now require the `edit_metadata` permission, as `POST /maps/` does, besides `use_ai_chat`. A role given AI chat without it is refused with 403 before any AI provider call.
- A map's edit history (`GET /maps/{id}/history`) no longer shows a non-admin reader a dataset they can't read. A layer event loses the layer's name and id and `details.dataset_id`, and its summary reads "Added a layer", "Removed a layer" or "Changed a layer", when its dataset exists and is hidden from the reader or when no dataset can be determined for it; an event that doesn't record its dataset is judged by every dataset its layer drew, so a layer repointed to another dataset doesn't reveal the first. A terrain change leaves out a hidden DEM's `source_dataset_id`, and a reorder or style import leaves out the ids of layers judged hidden. Layer edits made through `PATCH /maps/{id}/layers` now record `dataset_id` in their details. A publish manifest dry run that keeps the map's styling (`A070`) quotes the latest edit as the same reader would see it in that history. Admins see every event as recorded, and events on a deleted dataset read as before. They used to show the hidden dataset's title and id.
- Refusing to delete a raster that mosaics use now names only the mosaics the caller can read, in the 409's `dependent_vrts` and message and in a bulk delete's message, and counts the rest, as in "and 2 others you can't see". Mosaics are named by their current titles, and if that lookup fails every one is counted. The 409 gains `hidden_vrt_count`. The delete dialog shows the readable mosaics' links and that count; it used to show a generic conflict message instead of the list. Every dependent mosaic still blocks the delete.
- An admin's publish key no longer reads the collection summaries (`GET /collections/datasets` and `GET /collections`) cached from the admin's own session, which roll up keywords, organizations and extents over datasets the key may not read. The cache now keeps one entry per user and role set.
- Changing a dataset's publication status through `PATCH /datasets/{id}/status/` or `PATCH /datasets/{id}/target-status/` now clears the catalog cache, so an unpublished record leaves anonymous search at once instead of up to 30 seconds later.
- The AI metadata summary, keyword and quality-statement drafts now send an analysis output's lineage sentence to the AI provider only when the caller can read every dataset that sentence can name, as the catalog shows it. It used to go to any reader of the output, with the title of a private mask or join layer in it.
- Single sign-on now refuses a sign-in whose identity provider sends no subject, or a blank one. Such sign-ins used to reach the account the first of them created or linked. A provider that never sends a subject can no longer be used to sign in; if one was ever configured, review the account its sign-ins shared. That account's link (stored under an empty subject, `None`, or `<tenant>:` for a Microsoft provider that accepts accounts from any directory) stays in place and no longer matches a sign-in without a subject.
- The problem reporter now also removes a share or embed token in a URL path that percent-encodes some of its characters; it used to keep the part after the first encoded character.

## [1.35.0] - 2026-11-28

1.35.0 adds one migration, 0108, which replaces the worker's job-fetch
function and changes no table. Instances still on 1.34.0 keep serving while it
runs. `EXTENSION_API_VERSION` moves from 26 to 28. Publish manifest version 2
is still a preview and may change in any release; version 1 is stable.

A dataset export's `where` filter now accepts one condition in a stated
filter language and answers 400 for anything else, with no deprecation
window; see Security below and `UPGRADING.md`.

### Added
- The `geolens-backup` image carries `init-db.sh` and the runtime-role reconciler, so a managed database can be bootstrapped from published images alone: `docker run --rm --entrypoint /scripts/init-db.sh ... geolens-backup`. See RUNBOOK.
- The catalog search results have a Comfortable / Compact toggle. Compact is one list under Name, Details and Updated heads, with a short row per result: type icon, title, key spec and updated time, the source when it fits beside the title, the status when a dataset isn't published, and an icon when its source is missing, unreachable or overdue for a refresh. Collection matches at the end of the first page sit under a Collections line. It shows 25 results per page, so `limit=25` is in the URL. Switching views stays on the page that holds the first result shown. The choice is remembered per browser, and Comfortable stays the default. A `limit` or `offset` in the URL always wins over the remembered view.
- Publish manifest version 2 (still a preview) writes its `maps` outside a dry run. A map key nobody uses creates a map owned by the caller; a key on the caller's own map updates it, and a key on someone else's map is `A050`, for an admin too, as for dataset keys. Layers are matched by their `key`, so a republished layer keeps its id, a new key adds a layer, and a keyed layer the manifest no longer lists is removed when the caller can read its dataset, while the dataset stays (info `A059`); one on a dataset the caller can't read is kept. Layers added in GeoLens keep their place and styling. Column names in a layer's styling, filter, labels, popup and saved heatmap and circle paint are rewritten from the uploaded file's names to the stored ones, and `min_zoom` and `max_zoom` become the layer's zoom range. A new map takes the manifest's styling. On a republish, `styling: "replace"` replaces the map's view, basemap, bookmarks and keyed layers' styling, `keep` keeps them and keeps keyed layers the manifest drops, and `replace_if_unedited`, the default, replaces them unless the map's styling was edited in GeoLens since the last publish that replaced it, answering info `A070` when it keeps them, which names the latest edit, who made it and when to a caller who can read the map's history. Every styling edit to a layer the manifest publishes counts, and edits to layers added in GeoLens don't. A settings save counts only when it moved the view, beyond the builder's 6-decimal rounding, or changed the basemap choice, and the publish sends a `view` or `basemap_style` that would overwrite it, and a bookmark edit counts when the publish sends `bookmarks`; notes, sharing and the basemap's appearance settings don't count. A kept publish also keeps the layers' order, and a keyed layer the manifest points at another dataset moves to it, keeping its id, key and place. It keeps its styling and dashboard widgets when they fit there: by the two datasets' sharing rules at the time of the publish, everyone who can read the new dataset can read the one it left, since styling can carry that dataset's values, such as its categories; the same geometry type, for a raster the same DEM kind and one band under a colormap, every column its styling, labels, popup, filter and widgets read, in the type family it had (number, text, date and time, boolean) and of a type each use needs (a number for a graduated style, heatmap weight, extrusion height or widget statistic, a date for a date chart, a sortable or listable column where a widget sorts or lists), each column it draws with in the new dataset's tiles where the old one's tiles carried it, and a layer filter and widget filters that still run on the new columns. Circle paint and a classification kept under a symbol, a classification and labels kept under a heatmap, symbol settings kept under any other mode, and a disabled popup's fields aren't judged. A layer hidden in GeoLens stays hidden when it takes the manifest's styling. A move that widens who reads the layer is refused with `A099` when the map's dashboard holds widgets this server can't read, such as ones a newer GeoLens saved, since it can't remove them, and a publish key can't store a thumbnail where the move cleared one. Otherwise that layer alone takes the manifest's styling, loses its widgets and answers warning `A073` naming what didn't fit. A kept publish checks the manifest's column names (`A062`, `A063`) only for layers that take its styling. A publish that moves any layer to another dataset clears the map's thumbnail and social card image, which may show the dataset it left. Name, description, visibility and new layers are applied in every mode. Each publish writes a block at the top of the map's notes above a `---` line: a "Published from" line and, when it applies the manifest's styling, the loss report, one line per item. A republish replaces the leading block only when it is exactly a block some publish of this map wrote, and never cuts or removes anything else; when the notes leave no room for the block, none is written, an earlier publish's block is removed if the notes start with one, the rest of the notes is untouched, and the map answers info `A071`. A `thumbnail` is stored with the thumbnail upload's checks once the map is written, when its styling is applied, and a publish that keeps the styling leaves the map's thumbnail as it is unless it moves a layer; one the storage step refuses or can't store, such as an invalid image or a publish key replacing an existing thumbnail, is warning `A072` and the map stays published. Each map is written in its own transaction under the same row lock builder saves take, so a map with an error writes nothing, and each apply records one `manifest.publish` entry in the map's history. Maps are applied after the request's `datasets`. A dry run answers for the whole publish, so a layer may name a dataset the same request publishes; an apply writes a layer only once its dataset's job is complete, and a layer, by dataset key or id, on a dataset the request creates, replaces or holds, or on one with a job still running, answers `A052`: send the maps again once the jobs finish. A dataset an entry leaves unchanged is judged as it is now in both runs.
- In publish manifest version 2 (still a preview), a map's `visibility` follows the dataset rules, in a dry run too: omitted, a new map is private and an existing one keeps its level; a refused `public` is error `A020`, or `internal` with warning `A020` under `public_fallback`. Public is refused while the server restricts it to admins, to a publish key, and for a map that would show a dataset that isn't public and published. A publish key can't widen a map: under `public_fallback` the map keeps its level with warning `A056`. Publishing a map needs the `edit_metadata` permission (`A003`). A layer whose dataset a map can't show, such as 3D Tiles or a point cloud, is an error, and a table without geometry is info `A032`. A symbol's icon and its categories' icons must be icon names: an expression is refused with `A099`, since the viewer draws icons by sprite name. Map results gain `visibility`, `styling` and `removed_layers`.
- A publish manifest version 2 (still a preview) can carry a map's bookmarks; a republish replaces them when it replaces the map's styling, and keeps them when it keeps it.
- A publish manifest version 2 response (still a preview) carries the links a desktop connector shows: each dataset result gains `visibility`, the level its entry publishes, and `links` (the dataset page, OGC items and the vector tile template, null while there is no dataset yet or the caller can't read it), each map result gains `groups` and `links.viewer`, and each removed layer gains `layer_id` and `link`. `/capabilities` reports `publish_contract` 2.
- Republishing a raster through the publish manifest, with a full key or signed in, replaces its data on the same dataset, as a raster re-upload does, instead of answering "Manifest raster updates are not supported". The dataset keeps its id, grants and map layers, its tiles refresh, and the entry's title, description, visibility, collection and the rest apply as they do on a vector update. A raster in a mosaic is replaced too, and the mosaic keeps reading the COG it was built from. A publish key is still refused, with `A054` in version 2, and nothing is queued, because a replaced raster can't be restored yet.
- A version 2 publish (still a preview) that makes a map public now returns its share link and embed code in `links.share` and `links.embed` the first time it creates the link, and null on later publishes, because share links are stored hashed. A public map whose link is missing, revoked or expired gets a new one on its next publish. Links are built only on a configured web app address, `PUBLIC_APP_URL` or a hosted tenant's own origin, never on the address the request reached. Without one, the map still publishes without a link and answers info `A074`; set `PUBLIC_APP_URL` or create the link in the web app.
- Publish manifest version 2 (still a preview) takes `groups` on each dataset and map: the ids of the groups to share it with, exactly, from the new `me.groups` list in `/capabilities` (the caller's groups, or every group for an admin; a publish key gets its owner's own groups). Omitted, an item keeps its groups; `[]` removes them. A private item with groups is restricted. Naming groups needs the `edit_metadata` permission, as the sharing routes do. A group that doesn't exist or that the caller isn't in (an admin may use any) is left off with warning `A058`, and the publish goes ahead. Datasets are shared when their job publishes them; a group the job can no longer share with becomes the job warning `manifest_groups_left_off`, and so does a group held back because the dataset was narrowed after the apply, or because it was removed from the dataset since (`reason: held_back`); the dataset keeps its groups. A replacement never publishes to a group its entry leaves out. When the entry names groups, the job checks the dataset's groups just before it commits, and if one outside the list is still there, for example because one of the owner's shared maps needs it, the group change was held back, or the submitter may no longer change groups, the job fails with that reason and the dataset keeps its earlier data and groups. A map is shared in the same transaction as the rest of its write, and a layer whose dataset the groups can't read stays hidden from them: a publish never widens a dataset it doesn't publish, and warns `A056` for each such layer, for an organization-wide map too. A dry run warns `A057` for each existing dataset or map that the request would make visible to more people, including a draft dataset the entry marks published; a dataset that stays a draft never warns. Dataset results gain `groups`, the names of the groups the dataset ends with, shown to its owner and admins only and empty for a dataset that ends private, and a result's `visibility` reads `restricted` when its groups make it so.
- Releases carry `install.sh.intoto.jsonl`, signed build provenance for `install.sh`. `SHA256SUMS` only shows that a download wasn't corrupted; `gh attestation verify install.sh --repo geolens-io/geolens --bundle install.sh.intoto.jsonl --source-ref refs/tags/vX.Y.Z --signer-workflow geolens-io/geolens/.github/workflows/publish.yml` shows the script came from that release tag. Earlier releases don't have the file, and a release whose attestation step failed is published without it; without the file the provenance can't be checked.
- `geolens apply` accepts manifest version 2 (preview). It uploads local files first, and reports maps, links and visibility. `geolens init --manifest-version 2` writes a version 2 template, and `geolens schema --manifest-version 2` prints its schema.

### Changed
- Embedded maps ask for Ctrl + scroll (Cmd on a Mac) or two fingers, so they no longer trap a host page's scrolling; opened directly, an embed behaves as before.
- The catalog's Type filter shows each type's icon, so the Compact view's icons have a key.
- `PUT /maps/{id}/thumbnail/` and `PUT /maps/{id}/og-image/` accept an optional `expected_updated_at` timestamp and reject stale uploads with 409 `stale_write`.
- The reload prompt shown after an upgrade now says the site was updated, instead of announcing a new version of GeoLens.
- `PUT /maps/{id}` with a view field or `basemap_style` waits at most two seconds for a map another change holds, then answers 409, as layer saves already do; it used to wait for the other change to finish.
- A collection's update time, shown on its search card and used by the Collections page's "Last updated" sort, now moves when datasets are added to or removed from it, and just after a member dataset is deleted.
- The sign-in page appears at once and only its form waits for the sign-in settings, where the whole page used to wait behind a spinner. The Sign In button stays enabled on an empty form, so the browser points at the missing field and autofilled credentials never sit beside a greyed-out button. The page's text is reworded in all five languages, and the line about a username and password no longer shows on an SSO-only instance. The globe in the brand panel draws land and faces the visitor's part of the world, worked out from the browser's time zone, so nothing is sent anywhere. It turns into place each time the page opens and stays still when the system asks for reduced motion.
- In publish manifest version 2 (still a preview), a publish key that asks for a wider Sharing level than a dataset or map has, public fallback included, no longer fails the entry or map: the item keeps its level, the publish goes ahead with warning `A056`, and accepting a held run does the same; the job that publishes it records the job warning `manifest_widening_kept`. A key that names `public` without `public_fallback` is still refused with error `A020`. A share a publish key may not make is held back whole, and the item keeps its groups. When that would leave a dataset or map a group the entry leaves out, the entry is refused with error `A056`, in a dry run too, and nothing is queued or written. A publish key may now call `PUT /datasets/{dataset_id}/groups/` and `PUT /maps/{map_id}/groups/`. Through those routes, as through a manifest, a publish key may change groups only where nobody new can read the item: sharing an existing private item with any group, including one it was shared with before it was made private, or adding a group to a restricted one, answers 403 `api_key_scope`.
- Overlay authors: `EXTENSION_API_VERSION` is now 28. `ProcessingPort.apply_manifest_maps` writes maps outside a dry run and takes `apply_manifest_maps(session, maps, user, *, dry_run, dataset_ids_by_key, pending_datasets, unsettled_dataset_ids, public_fallback, client, ip_address)`, where `pending_datasets` maps the key and the dataset id of each of the request's entries that change their dataset to the visibility and status the entry publishes, and `unsettled_dataset_ids` names the datasets a job is still replacing. `ProcessingPort` also gains the required `plan_manifest_groups`, `apply_manifest_groups` and `manifest_dataset_group_names` methods, which share a manifest's datasets with groups. An overlay that wraps the default port by delegation only needs to declare 28. `apply_manifest_maps` also takes part in minting a map's share link: a map result may carry `MINTED_SHARE_KEY`, and under `withholding_share_links` the method must mint no link and answer info `A074`. An overlay that implements the method itself must follow both, or it would mint links it can't return. Both live in `app.core.processing_port` and need no new version.
- Registering an existing table no longer rewrites every row to fill `geom_4326`. Registration adds it as a stored generated column with the same expression the fill used, so PostgreSQL derives it as rows are written: one table rewrite with no dead tuples, and later writes made outside GeoLens stay visible without a refresh. Feature edits on a registered table write `geom` only and let the column derive itself. Tables that already carry a plain `geom_4326` keep it unchanged. Tables whose `geom` is already a generated column get a plain `geom_4326` instead, filled once. Later writes made outside GeoLens reach that column only after a refresh, and feature edits on those tables also write `geom_4326` directly. For the table owner, the generated column changes four things: a write now fails when PostGIS cannot transform a coordinate ("Point outside of projection domain"), where it used to succeed and leave `geom_4326` stale; `ALTER COLUMN geom TYPE` and `DROP COLUMN geom` are refused until `geom_4326` is dropped first; GeoLens 1.34 and earlier cannot edit features on a table registered this way, so feature edits on it fail after a rollback to 1.34 or earlier, and while 1.34 instances are still serving during a rolling upgrade; and a COPY load that names `geom_4326` now fails ("Generated columns cannot be used in COPY"). `ogr2ogr -append` does this by default. Owners can set `PG_USE_COPY=NO` or leave the column out.
- A GeoJSON file that declares its CRS by link or URL (the form RFC 7946 removed) is now read as WGS 84, as it already was on servers without internet access. Reproject such a file, or give it a `name` CRS, before importing it.

### Fixed
- Saved map layers that read a column by its source name, or by a name that differs from the stored column only in case, are repaired to the stored name by a one-off admin command, `python -m app.modules.catalog.maps.repair_stored_layers` from `backend/`, which rewrites each stored vector layer against its dataset's recorded columns and prints what it changed and what it skipped. A layer that already reads the stored name is left alone, even when another column records that name as its source field, and the repair writes only the layer rows, so a map's `updated_at` does not move and a published map shows the repaired layer at once, with no republish needed. It takes a `--dry-run` flag that reports what it would change without writing anything, and each map it repairs records one `map.repair_stored_layers` audit event. The shared column-name resolver now also matches a stored column by a case variant when the column records a source name, so a publish manifest apply and an ArcGIS web map import resolve such a name to the stored column instead of keeping it and warning.
- `geolens logout` now ends the stored login's session on the server before it deletes the local credentials, so a saved refresh token can no longer be used after logging out. If the server cannot be reached, the local credentials are still deleted and the command warns that the session may still be active. API-key logins have no session and make no server call.
- A missing map or dataset now sets a "not found" browser tab title instead of the generic "Map" or "Dataset". The large "404" on the unknown-page screen and the back links on the missing-dataset and missing-collection pages now meet the contrast minimum; the back links are outline buttons beside Retry, which wrap onto a second line on a narrow screen.
- Going Back to the catalog, or using the skip link, no longer erases the router's history entry state, so Back from a page with unsaved work asks before dropping the draft, as it does elsewhere.
- Raster tiles with a percentile or standard-deviation stretch no longer draw with the wrong colors when one band has no usable range. The stretch now applies only when every band has one, and falls back to the default range otherwise.
- Exporting a dataset with a very long title, about 250 bytes or more, no longer fails in every format. The file is built under a fixed name and the title only names the download.
- A refresh that finds a registered table's `geom_4326` column missing, for example after `ogr2ogr -overwrite`, now adds it as a stored generated column, as registration does, so later writes to `geom` show without another refresh. A table whose `geom` is itself generated still gets a plain, filled column.
- A save that moves a map layer to another dataset that people who can't read the old dataset can read is now refused when the map's dashboard was saved by a newer GeoLens or holds widgets this server can't read. This server can't remove those widgets, which may name the old dataset's columns and hold its filter values, and kept them through the move. A builder save answers 409 and writes nothing; a publish manifest with `styling: "replace"` refuses that map with A099, in a dry run too, as a kept-styling move already did. A move that doesn't widen who reads the layer saves as before.
- A publish manifest entry that replaces a dataset from an HTTPS, storage or local source is now charged against the storage cap net of the bytes it replaces, as a re-upload is, so an account at its cap can replace a raster with a file no larger than the old one, unless a mosaic still reads its COG. A version 2 `upload:` source still isn't: its file is checked in full when it's uploaded, before the manifest is applied, so at the cap the upload itself is refused.
- Adding or removing a sharing group's member, or deleting the group, no longer fails with a 503 when a publish manifest job is sharing one of the group's datasets with groups at the same moment. When PostgreSQL stops the group change to break a deadlock, the change now runs once more after the job finishes; a second deadlock still answers 503, which is safe to retry.
- Filled buttons keep a visible edge in forced colors mode.
- Legend swatches keep their data colours in forced colors mode, so a legend category still matches the map.
- Forced colors mode keeps a dashed legend line dashed when its gaps are tight, and a large radius class's halo stays inside its legend cell.
- A by-reference raster layer's tile source now has a `minzoom` where the raster is about half a tile across, so a zoomed-out map no longer requests slow remote tiles that show a speck (a remote COG could take 20-30 s per tile). Managed rasters keep minzoom 0, and a layer's saved zoom range still draws.
- Semantic and hybrid search no longer fail with "Database unavailable" on a deep page. The vector candidate ids are bound as one array, so a window past 32,767 candidates runs.
- The dataset page's raster preview now floors its `minzoom` from the raster's tile token, so a by-reference raster no longer requests slow zoomed-out tiles there. The preview waits for the token before adding the source, uses `minzoom` 0 if the token fails, and re-adds the source when a replacement or refresh changes the floor.
- Map and viewer raster sources now floor their `minzoom` two zooms below the raster tile token's, so a by-reference raster no longer disappears at its fitted extent in a very small map. A layer with a saved zoom range and 3D terrain still use `minzoom` 0.
- A full `PUT /maps/{id}` that leaves the published layers' styling as it was no longer counts as a styling edit, so the next publish with the default styling policy (`replace_if_unedited`) replaces the styling instead of keeping it. Adding or removing a layer that has a manifest key, or changing one's styling, still counts.
- Adding, renaming, retyping or removing a layer column while a long read of the layer is running, such as an OGC items page or an export, now gives up after two seconds and answers 409 with code `catalog_lock_conflict`, which is safe to retry. It used to wait for the read to finish, and every other read of that layer queued behind it, which could use up the API's database connections.
- Renaming a layer column now renames it in the dataset's tile column list, and removing a column removes it from the list. A renamed column used to drop out of vector tiles, embedded reads and the dashboard and table column pickers, and a column added later under the old name was published in tiles though nobody chose it. A list set before this release may still name a column that was since renamed or removed; check the dataset's `tile_columns`.
- OGC API Records item pages no longer return more than `limit` items. A text search added up to five matching collections after a full page of datasets, so `?q=cambridge&limit=5` could return six features. On Records, datasets and collections now page as one sequence (datasets first), and `numberMatched` and the `next` link count both. The catalog's own search still shows up to five matching collections on its first page, and its `self`, `next` and `prev` links now page `/search/datasets/` instead of the Records route.
- The `style.json` export's tile URLs ask for the statically named columns its emitted layers read, so styles using `{name}` tokens, `["properties"]` reads, `let` variables and the other forms the publish dry run already checks keep their data-driven values below zoom 10. The tile server still decides which columns it returns.
- A vector tile URL that names many columns no longer gets a 414 from the bundled proxy, which left every layer of that dataset blank: the frontend's nginx now accepts a request line of up to 16 KiB, where it stopped at 8. A reverse proxy of your own in front of GeoLens, such as an ingress controller or a load balancer, needs the same limit for maps whose layers read many columns of one dataset. When a `style.json` export's column list still would not fit, the export leaves it out of that tile URL, so the tiles load and carry their attributes from zoom 10 up, or the dataset's `tile_columns` at every zoom, instead of failing.
- Hashed frontend assets send one `Cache-Control: public, max-age=31536000, immutable` header instead of two, and a path under `/raster-tiles/` that is not a tile now answers 404 instead of the app shell.
- The map viewer and the map builder now keep a tile URL's full column list up to the bundled proxy's 16 KiB request line, where they fell back at 8 KiB. Past that they keep the columns the styling and filters read, and only past that again do they leave the list out, so the tiles load and carry their attributes from zoom 10 up, or the dataset's `tile_columns` at every zoom, as the `style.json` export does.
- Sharing a public map whose link was revoked or had expired, without choosing an expiry, now gives it a new link that works. It used to bring the revoked link back with its old expiry, so the new link could answer 410 at once, and to keep returning an expired link that was still switched on. A live link keeps its expiry.
- A map save that narrows who can read the map (leaving public, or becoming restricted) and is then refused no longer breaks the map's embeds for five minutes. The embed tokens' revocation, which caches a denial that a rollback can't take back, now runs only once nothing else can refuse the save. The same holds for a publish manifest's map, including one that drops a layer's dataset, and for the maps a story shares when it is published or shared with groups.
- Three requests to the public standards routes that answered 500 are now refused or answered cleanly. A STAC `offset` above the 64-bit integer range, on `/stac/search` (GET and POST) and a collection's items, is a 400 like the OGC routes. An OGC or catalog feature id above the 32-bit range now reads the table, so a registered table with a 64-bit `gid` is found and an id that matches no row is a 404, including one beyond the 64-bit range. A STAC search `intersects` that isn't valid GeoJSON geometry, such as a `Point` with no coordinates, an unknown type or a `Feature`, is a 400. A `crs` member on `intersects` is ignored, since STAC `intersects` is always WGS 84; an empty one used to answer 500.
- A NUL byte (`%00`, or a JSON `\u0000` in a CQL2 filter) in a query parameter, and an `offset` above the 64-bit integer range on dataset search, OGC Records items, the collections list and the DCAT feeds, answered 500. Both are now refused before the database, as a 400 on the standards routes and a 422 on the others.
- Turning on "restrict public visibility to admins" now also stops a queued or running job from making a dataset public when the account it publishes for isn't an admin, whether it's an upload, a VRT, an accepted refresh run or a publish manifest entry. The worker checks just before it writes the dataset, so turning the setting on while a job is still staging or storing its data counts too. The job fails with the restriction's message, shown in the reader's language, and the dataset keeps its data and visibility; a version 2 manifest entry with `public_fallback` lands Organization with warning `A020`. A version 1 or non-manifest job republishing a dataset that is already public still runs; a version 2 entry is judged as if applied now, so it's refused, or lands Organization with `public_fallback`. An admin's commit of another user's upload is judged for the admin, who owns the result. The layers of a multi-layer upload are the uploader's, so while the restriction is on, an admin's commit of a non-admin's upload that carries public visibility fails for each layer.
- The map's zoom, compass and attribution icons show in Windows high contrast mode with the dark theme.
- Raster tiles no longer answer 500 for up to a minute after the raster's data is replaced. Each API process kept the old file's location for up to 60 seconds after the replace deleted the file. When the tile server now fails on a managed file, the tile proxy re-reads the dataset, checks access again and renders once more if the file changed. A replaced member of a mosaic isn't covered yet.
- On a large job queue, the worker's job fetch can no longer get a query plan that checks each waiting job without a lock against every other job. procrastinate 3.11 fixed this in its job-fetch function, and migration 0108 applies the fix to the queue schema, which GeoLens manages itself. The migration only replaces that function, so workers still on 1.34.0 keep fetching jobs while it runs.
- Deleting a user account no longer fails with a 503 when one of that user's datasets is being deleted, or the user is saving a map, at the same moment. When PostgreSQL stops the account delete to break a deadlock, the delete now tries again, up to three times in all. The other request can still be the one PostgreSQL stops, and then it fails as it did before.
- `scripts/upgrade.sh` now stops, before it changes anything, when it can't fetch the target release tag in a git checkout. It used to warn and upgrade under the old release's compose files, mounted scripts and `db/postgresql.conf`. Retry, or pass `--keep-current-files` to accept keeping the current files.
- Toggle groups (the list / grid switches, filter toggles) grow to 44 px on touch screens, like buttons, and show the selected option and keyboard focus in Windows high contrast mode.
- The map builder's Measure tool keeps drawing after a basemap switch. The switch used to wipe the measured line and points, and later clicks updated the distance without drawing anything until the tool was closed and opened again.
- Undo under an AI chat reply in the map builder now reverts only the layers that reply changed. It used to remove layers added by hand after the reply, add back layers deleted since as new layers with default styling, and undo hand edits and reordering on every other layer.
- A catalog link or reload that carries a page, such as `/?offset=10`, opens on that page. The search box used to send it back to the first page a moment after loading.
- A table whose row count is unknown no longer reads "0 rows" on its search result card, in the thumbnail, its accessible name or the generated description; the card shows the column count alone, or nothing. A table with zero rows still says so.
- OGC API collection metadata and the STAC collection extent now give `extent.temporal.interval` bounds as full RFC 3339 date-times in UTC, as the specifications require. An open end or start is `null` instead of `".."`, and a stored date becomes `YYYY-MM-DDT00:00:00Z` for a start and `YYYY-MM-DDT23:59:59Z` for an end, so the whole last day is inside the interval. This is a contract change for clients that read the old `".."` or bare-date values, and the STAC collection end bound moves from midnight to the end of its day.
- OGC API Features items now answer 400 for a malformed `datetime` (`garbage`, `2026-13-45T00:00:00Z`), as Records and STAC already did. A well-formed `datetime` still has no effect on a dataset without a temporal column.
- Raster tiles with an out-of-range zoom, column or row (`/tiles/2/9/9.png`, zoom 30) now answer 400 like vector tiles, instead of 200 with a blank image.
- The catalog search box placeholder is darker, so it meets the 4.5:1 contrast ratio on the light theme.
- A malformed CQL2-JSON filter (a member list that is not a list, a non-string property name, an integer literal past Python's digit limit, NOT or AND applied to a literal) now answers 400 on dataset search, OGC Records and the OGC Features items route instead of 500.
- A CQL2 filter on dataset search or OGC Records items whose literal does not fit the queryable (`title = 5`, `title like 5`, `title in [1,2]`, `updated = "x"`) now answers 400 with the mismatch named instead of 500.
- The first DCAT-US 3 feed request after a restart no longer takes tens of seconds: the schema check now settles plain ASCII IRIs with the fast URI grammar instead of the slow IRI parser (#4159).
- Adding datasets to a collection while a publish manifest replaces one of them no longer fails with a server error. The add now waits for the dataset before it takes the collection, the order the publish uses, so the two can't deadlock; a wait longer than two seconds answers 409, which is safe to retry. A dataset deleted while the add waits answers 404 instead of a server error.
- Saving a map that changes a layer on a dataset and adds another on it, from the builder, the maps API or a publish manifest, no longer deadlocks with a delete of that dataset and answers 503. A save that adds a layer, or points one at another dataset, now takes that dataset before it changes any layer, the order a dataset delete uses, so it waits for the delete and then answers 403 for the deleted dataset; a wait longer than two seconds answers 409, which is safe to retry. Adding a layer on a dataset deleted while the add waits answers 403 instead of a server error. A save that adds no layer still waits on no dataset change. A full replace that waited on a dataset while a delete of another dataset removed one of its layers answers 409, which is safe to retry. A layer change or reorder that names a layer such a delete removed after the save read the map answers 400, as a retry does, instead of a server error.
- A write to a row that another request deleted after this one read it, such as a map save whose layer a dataset delete removed mid-save, answers 409 `catalog_lock_conflict`, which is safe to retry, instead of a server error.
- A map thumbnail or social card upload that Pillow can't read, such as an image whose header declares dimensions too large to open, answers 400 instead of a server error. A PNG or JPEG is stored under the extension of its actual format rather than the one its declared media type gives.
- A collection in the catalog search results is dated by when it was last edited. Its card used to say "Updated" with the time the collection was created, because the search result carried no update time; it now does, as `updated`.
- Behind a transaction-mode connection pooler such as PgBouncer (`DB_USE_EXTERNAL_POOLER=true`), vector tile requests no longer leave the read-only `geolens_reader` role on a pooled server connection. API and worker requests that later got that connection failed with "permission denied for schema catalog", and the tile itself could run as the app login instead. A tile request now takes the role inside its own transaction, so the role ends with the request. The tile cache seeder (`python -m scripts.seed_tiles`) takes the role the same way for each tile it renders, and reads the catalog as the app login. It used to fail with "permission denied for schema catalog" wherever `geolens_reader` existed.
- Counts on the catalog search page, such as "32,186 features", the result total and the filter counts, are grouped for the reader's language instead of printed as "32186".
- Keyboard focus is visible in Windows high contrast mode. Most controls drew focus as a ring, which high contrast mode removes, so a focused button, field, tab, link or map control showed nothing; each now gets a 2 px outline there, in a colour from the high contrast theme.
- A version 2 publish manifest (still a preview) no longer loses the first uploads of a large or slow batch. With local or Azure storage a finished upload is staged on disk, where it expired after `PENDING_JOB_TIMEOUT_SECONDS` (an hour by default), so the apply could refuse a file that had uploaded fine. There a finished upload for a new dataset, or a URL import that has finished downloading, now stays on disk waiting to be committed for 24 hours, or `PENDING_JOB_TIMEOUT_SECONDS` plus an hour if that is longer, before the sweep cancels it. S3 storage holds both in the bucket and already used that cutoff. With local or Azure storage, a replacement of an existing dataset keeps the ordinary timeout. An upload that never finished still expires after `PENDING_JOB_TIMEOUT_SECONDS`. The apply's refusal for an expired upload now says to upload the file again and apply the manifest again with the new upload as the source.
- An account at its dataset cap can republish and replace its datasets through a publish manifest. The upload step used to refuse the file with 422 before the apply could tell an update from a new dataset. The dataset cap is now checked when a dataset is created, so a plain upload or URL import at the cap is accepted and refused with the same 422 at commit, after the file has been transferred. A service import at the cap is refused with that 422 at commit too, and `POST /jobs/{id}/retry` answers it for a failed import; both used to be accepted and to fail later in the job. A manifest dry run reports the cap for each entry it would create, as the apply does. The storage cap is still checked at upload.
- A publish manifest version 2 apply (still a preview) that moves a kept layer off a dataset whose job is still running now answers `A052` for that layer and writes nothing to the map until the job finishes. It used to judge the move on the dataset's sharing from before the job, which could replace the layer's styling and remove its dashboard widgets, and sending the maps again couldn't bring them back.
- Typing straight after opening an inline edit by keyboard no longer drops the first character. The editor now takes focus as soon as it opens, instead of one animation frame later.
- With the Map data table open, a tall legend in the viewer no longer runs down over the table. The legend's height now allows for the docked table. When the table leaves no room beside it the legend collapses, comes back when there is room, and can still be opened over the table with "Show legend".
- API startup no longer logs `SET LOCAL can only be used in transaction blocks` when `GEOLENS_RUNTIME_DB_ROLE` is set. The statement deadline is now skipped on the autocommit connection the runtime-role check uses.

### Security
- Deleting a dataset now clears the thumbnail and social card image of every map that drew it, as moving a layer to another dataset already does. A map's stored images go only to readers of every dataset the map shows, so once the deleted dataset's layer was gone, people who could read the map's other layers, or everyone who could read the map when it was the only layer, could fetch a picture of the deleted data. The clear runs after the delete commits, one map at a time; a map another change still holds once the delete has waited two seconds in all keeps its images and is logged as `map_images_after_dataset_delete_skipped`, and its next saved thumbnail replaces them.
- `scripts/upgrade.sh` now writes the pre-upgrade database backup with owner-only permissions: the `backups/pre-upgrade` directory is 0700 and the dump 0600, and a directory an earlier upgrade left more open is tightened. Before, any account running the upgrade under the usual umask 022 left the dump readable by every other local account on the host, where the install path is traversable (for example `/opt/geolens`, not under `/root`). The dump is the whole database, private catalog data and account details included, plus password and API key hashes that can be cracked offline and credentials encrypted with a key kept in `.env`. Existing installs keep the `scripts/upgrade.sh` they were installed with, because the upgrade never replaces itself. Before your next upgrade, run from the install directory (with `sudo` if an earlier upgrade ran as root): `mkdir -p backups/pre-upgrade && chmod 700 backups/pre-upgrade`, then `chmod 600 backups/pre-upgrade/*.dump` if any dumps are there.
- A map embedded with a domain-locked embed token can no longer be framed by other sites through an `et` parameter written another way in the embed URL. The framing check now reads the embed URL's query as the viewer page does, and refuses framing when `et` appears more than once or in different capitalization. The fix needs both the frontend and API images from this release.
- GDAL no longer makes outbound requests while reading uploaded files. A URL named inside a file, such as a GeoJSON CRS link or a GML schema include, was fetched from the API during preview and from the worker during import. Local-file GDAL runs now refuse every HTTP request, ignore the proxy variables in the environment and read no GDAL config file.
- A dataset export's `where` filter is refused with 400 when anything follows its condition or when it uses anything outside the supported filter language: comparisons (`=`, `<>`, `!=`, `<`, `<=`, `>`, `>=`), `AND`, `OR`, `NOT`, `IN`, `BETWEEN`, `LIKE`, `ILIKE` and `IS` in those spellings, a sign before a number, parentheses, and plain string and number literals. Column names are read as PostgreSQL reads them, so a mixed-case column needs double quotes, and the condition nests at most 16 levels deep once parentheses that group nothing are dropped. The export runs the validated condition as re-rendered by the server, never the caller's text.

## [1.34.0] - 2026-11-22

1.34.0 adds two migrations, and both only add. 0106 adds a nullable
`bookmarks` column to maps; 0107 adds a nullable `manifest_key` to maps and to
map layers, each with a partial unique index. Instances still on 1.33.0 keep
serving while they run. `EXTENSION_API_VERSION` moves from 23 to 26. Publish
manifest version 2 is a preview: nothing sends it yet, it may change in any
release, and its `maps` section is only checked in a dry run. Version 1 is
unchanged.

### Added
- A dataset made by an analysis shows a "Derived from" row in its Details list, linking the source dataset, naming the operation and linking a second input when there is one.
- Maps hold bookmarks: a name and an area, with an optional rotation and tilt, in display order. The maps API and the SDKs carry an optional `bookmarks` list (up to 100) on create and update, and the map and shared map responses always return one. The ArcGIS web map import carries a web map's bookmarks. The map builder has a Bookmarks panel to add the current view, rename, reorder and delete bookmarks, and the viewer, share links and embeds have a Bookmarks control that jumps to one.
- The publish manifest accepts `manifest_version: "2"`, which requires a `client` object naming the publishing app, and an `upload:<job_id>` source that names a file the caller uploaded with `POST /ingest/upload`. An upload source needs a `checksum`, the SHA-256 of the uploaded file, and apply refuses the entry when the file doesn't match it. The upload's own job becomes the import, and uploading the same file again for an unchanged entry answers `skip`. Version 2 is a preview and may change in any release until the desktop connectors ship; version 1 is stable.
- Manifest version 2 datasets take `visibility`, `collection` and `attributes`, and the request takes `public_fallback`. Visibility comes from the explicit field, never from the publication intent, which sets only the record status: a create without it is private, and an update without it keeps the current level. A refused `public` is error `A020` for that entry, or `internal` with warning `A020` when `public_fallback` is `"internal"`; a publish key's update that would publish a public dataset counts as a refused `public`. The restriction on public visibility applies only to an entry that names `public`. A `collection` by id or name is resolved before anything is queued, and a refusal is warning `A033`. `attributes` save per-column title, description and units by the column name in the uploaded file, and a name that matches no column is job warning `A092`. Each result gains `messages`, and a dry run warns `A053` when the dataset's features were edited since the last publish. Job status `warnings` gain the kinds `manifest_collection_refused`, `manifest_attribute_unmatched` and `manifest_public_fallback`, the last when public is refused as a job runs or is accepted and the entry's fallback shares it with the organization instead.
- Manifest version 2 takes `maps`, each with its layers, and a dry run checks them: a map key on a map the caller can't edit is `A050`, a layer whose dataset doesn't exist, hasn't finished publishing or can't be read is `A052`, unless the same request's `datasets` publishes that key, unknown `style_config` and `label_config` keys are dropped with `A062`, and a column the dataset lacks is `A063`. In version 2 `datasets` may be empty when `maps` isn't, and the response gains `maps`, one result per map with its `messages`. Maps aren't written yet: a request with maps that isn't a dry run is refused with 422 before anything is applied. Map and map layer keys are unique across the server and within their map; a duplicate starts without them and a transfer keeps them.

### Changed
- The PostGIS table name under a dataset's title shows only to signed-in users who can edit the dataset. The Details list still shows it to everyone.
- A dashboard panel says once at the top that its numbers follow the map view, instead of on every card. Where only some widgets follow the view, the others are labelled "Whole layer".
- The basemap switcher button has a visible border and a layers badge, and is 44 px wide on phones.
- The map engine moved from MapLibre GL JS 6.5 to 6.19. Labels in Devanagari, Khmer, Burmese and other complex scripts, and in Arabic and Hebrew, draw correctly, and globe and terrain camera, zoom and drag fixes land with it.
- Overlay authors: `EXTENSION_API_VERSION` is now 26. `ProcessingPort` gains the required `resolve_manifest_collection`, `add_dataset_to_manifest_collection`, `apply_manifest_attributes` and `apply_manifest_maps(session, maps, user, *, dry_run, dataset_ids_by_key, pending_dataset_keys)` methods, which the publish manifest calls, and `CatalogPort` the required `manifest_v2_reupload_task`, which queues a manifest version 2 replacement under a name earlier workers lack. An overlay that wraps the default port by delegation only needs to declare 26.
- A dashboard's category selector lists its first ten values and shows the rest from a "Show more" button under the list, in place of a scroll box that cut the list with nothing to say so. A picked value further down stays listed.

### Fixed
- Accepting a held publish manifest run that would make a dataset public checks "Restrict Public Visibility to Admins" as it is at the time. A non-admin's accept made after the restriction was turned on is refused with 403, leaving the dataset and the held run as they were.
- `/third-party-licenses.txt` now lists the libraries that MapLibre GL JS carries inside its own build (earcut, pbf, bidi-js and others). The notices used to cover only packages the app imports directly.
- The `style.json` export and the builder no longer read a column from a `literal` value or a `match` label, and an expression such as `["get", "radius", ["at", 0, ["literal", [{...}]]]]` no longer makes the export drop that layer's columns.
- `POST /ingest/commit-fan-out/{job_id}` refuses an upload that was already dispatched, through `POST /ingest/commit/{job_id}` or a publish manifest. It used to fan the upload out while the first import was already queued.
- `geolens arcgis migrate` no longer overwrites a dataset visibility you changed in GeoLens when it reruns an item that stopped before its handover, for service and file items. The state file records the visibility each import or later write gave a dataset; any other was set in GeoLens and is kept and noted, as an edited title is. Later refreshes keep it too and still refresh the data, where they used to list the item as not up to date and skip the refresh, so a kept visibility no longer holds back `--cutover`. Sharing doesn't undo it either: a dataset made private in GeoLens isn't given a restricted item's groups, and each run lists that sharing as owed. A dataset GeoLens already held takes the plan's title and visibility when it is first adopted, and keeps a title or visibility edited after that. The first metadata write on a dataset fills only empty fields, so an attribution, license or organization set in GeoLens before it is kept and noted. Where the state file has no record, from an older CLI, a visibility that differs from the plan's is kept.

## [1.33.0] - 2026-11-19

1.33.0 adds no migrations, so instances still on 1.32.0 keep serving through a
rolling upgrade. `EXTENSION_API_VERSION` stays 23. Upgrade the Python SDK to
1.33 before reading job status with it: the 1.32 SDK raises on the new
`zm_dropped` warning kind. The startup refusals for the published default
database password and a weak tile signing secret, which 1.32.0 announced for
this release, come with the first release on or after 2027-02-10 instead.

### Added
- Vector datasets export as KML and KMZ (`format=kml`, `format=kmz`), written by GDAL's LIBKML driver with attributes in `ExtendedData`. The output is always EPSG:4326 and a dataset stored in another CRS is reprojected; a `target_crs` other than `EPSG:4326` is refused with 400, as for GeoParquet. Map styling is not exported. Only columns named `name` and `description` become the placemark name and description; every other column, including ones named like KML elements such as `visibility` or `timestamp`, is written as an attribute, and array columns are written as text such as `(3:1,2,3)`. KML and KMZ also appear as download distributions on new datasets, and on existing ones after their next re-upload or refresh, and the export enum in the API and SDKs gains `kml` and `kmz`.
- The dataset page's Source tab has a Regenerate button on VRT mosaics and band stacks for owners and admins. It rebuilds the VRT and is disabled while a rebuild is running.
- A 422 refusing a dataset narrowing or unpublish because the owner's shared maps show it now carries top-level `code` of `dataset_in_shared_maps`, `action` and `shared_maps` beside `detail`, so a client can name the blocking maps without parsing the sentence; `ProblemDetail` declares `action` and `shared_maps` as optional members, present only on errors that carry them. The `detail` sentence is unchanged.
- Job status (`GET /jobs/{id}` and `POST /jobs/status/`) can return a new warning kind, `zm_dropped`, with `details.features` counting the source features whose Z or M values the 2D copy doesn't keep. The count is taken on the source just before and after the copy, so a row written while the copy runs can be counted. The import page shows it with the other data-loss warnings. A client that switches on `kind` should ignore kinds it doesn't know. The 1.32 Python SDK raises on a warning kind it doesn't know, so upgrade it to 1.33 before reading these jobs.

### Changed

- A WFS refresh, and a refresh of an OGC API Features collection read with a
  credential, now publishes without review when the staged row count equals
  the total the service states for the whole layer. A WFS refresh whose count
  fails the import's check fails with the same code as before (`wfs_short`,
  `arcgis_wfs_short` or `arcgis_wfs_repeated`). An OGC API Features refresh
  whose count differs fails with `source_count_mismatch`, which the UI now
  shows in the reader's language. Still held for review: a service that
  states no total, a WFS URL that limits or offsets the read (`MAXFEATURES`,
  `COUNT`, `STARTINDEX`), a WFS not served by ArcGIS that stages more
  features than its stated total, an OGC API Features collection read without
  a credential, and any collection ArcGIS serves, since its pages state no
  total for the whole collection.
- The CLI installs with typer 0.25 through 0.29. A bare `--token` on
  `geolens refresh` still prompts for the token.
- The bundled Titiler image moves from 2.4.0 to 2.4.1.
- REST contract: `MapLayerInput.sort_order` no longer defaults to 0 in the
  OpenAPI schema; it is optional and nullable. A layer sent without it is added
  after the map's other layers on `POST /maps/{id}/layers` and in `added` on
  `PATCH /maps/{id}/layers` (as before), and a full-save `PUT /maps/{id}` now
  uses the layer's position in the submitted list instead of storing 0. The
  generated Python SDK no longer sends 0 for an unset order. Callers that send a
  value are unaffected. The ArcGIS web map import response names its `layers`
  schema `ArcgisTranslatedLayer`; its fields are unchanged and `sort_order` stays a
  required integer there.

### Deprecated
- The two startup refusals that 1.32.0 announced for 1.33.0 are not in this release. A `POSTGRES_PASSWORD` of `geolens` and a `TILE_SIGNING_SECRET` shorter than 32 characters or equal to a known-public value still start with a warning. The first release on or after 2027-02-10 refuses to start with either, so change them before then; UPGRADING.md has the steps.

### Fixed
- Rendering an indexed-colour raster no longer stretches its class values before the colour table is applied, so 16-bit and other non-8-bit palette rasters keep their table colours in tiles and remote-COG quicklooks. A colormap chosen for the layer still replaces the table and is stretched as before. A remote COG imported before this release keeps the stretch; delete it and import it again to draw it from its colour table.
- DEM mosaics now build with bilinear resampling instead of nearest-neighbour, so a coarse fill member no longer repeats its pixels as blocks in the hillshade at close zoom. Categorical rasters still build with nearest, so their values stay exact. A mosaic built from elevation members gets bilinear at creation time, and an existing DEM mosaic picks it up when it is next rebuilt, so run Regenerate on it. A rebuild derives the choice from the current members, so a mixed mosaic keeps nearest.
- Reloading the app while the session refresh is rate-limited no longer sends a signed-in user to the sign-in page. The app resends the refresh up to twice, waiting for the server's `Retry-After` (at most 10 seconds) or 2 seconds, and shows the loading state on a signed-in page meanwhile. If the refresh is still refused, the session is kept and recovers in the background as before; only a refresh the server rejects signs the user out. A rate-limited refresh during a session is resent the same way, so the request behind it completes.
- A map builder save whose layer changes the server refused with 404, 405 or 501 no longer falls back to replacing the map's whole layer list, which deleted layers another session had added and overwrote its changes without a warning. The save now fails, keeps the unsaved changes and asks for a retry.
- A SQL Server table holding only points now imports and refreshes with geometry type `Point` instead of `MultiPoint`, so clients such as ArcGIS Online can cluster it. A table with a multipoint of two or more points, a line or a polygon is stored as before, and a table whose multipoints each hold one point becomes `Point` too. An existing point dataset becomes `Point` at its next refresh.
- A SQL Server table imported or refreshed through a database connection keeps its Z and M values when all its geometries share the same dimensions, so XYZ, XYM and XYZM tables are stored as such and a table of 3D points gets its `elev` column. They were dropped before. A table that mixes dimensions, or holds a curve whose Z or M doesn't survive linearization (M on a circular or compound curve, Z or M on a curve polygon), is stored in 2D, and the job reports how many features lost Z or M with the new `zm_dropped` warning. A measured table whose features cross the Web Mercator latitude limit drops its M, keeping any Z, and warns the same way instead of failing as a measured file does, so a table that imported before still imports and refreshes. A dataset imported earlier gains its Z and M at its next refresh, which publishes without a review.
- Deleting a dataset that one of its owner's shared maps shows is now refused with the same 422 a narrowing gets: `code` `dataset_in_shared_maps`, `action` `delete` and the blocking maps in `shared_maps`. The delete used to succeed and drop the layer from those maps. Bulk delete refuses such an item with `code` `dataset_in_shared_maps` and deletes the others. Layers in other users' maps still go with the dataset, and a COG a VRT uses keeps its 409.
- A map made public or internal, shared with a group, transferred or given an embed token while one of its datasets is being deleted, narrowed or unpublished now waits for that change and then runs its usual layer checks. If the map write goes first, the dataset change waits for it and then runs its own check against the map as shared, refusing with `dataset_in_shared_maps` when that check applies. Both writes used to succeed and could leave a shared map without its layer, or a new embed token scoped to a deleted dataset. The publication-status endpoints now make that refusal while holding the dataset's rows.
- A WFS import from a server other than ArcGIS is now checked against the total the server states for the layer (`resultType=hits`) and fails with `wfs_short` when it staged fewer features, so a server-side cap no longer passes for the whole layer. The total is read in the WFS version the capabilities negotiate, as GDAL reads it, under the type name the server advertises. Staging more than the total passes, since some servers state their cap rather than the layer size while GDAL pages past it, and a server that states no total is imported unchecked as before. A URL that narrows the import with `STARTINDEX`, `COUNT` or `MAXFEATURES` is imported unchecked too, except a WFS 1.x URL with only `MAXFEATURES`, whose limit caps the expected count. ArcGIS WFS imports keep their exact-count check.
- Deleting a dataset is now also refused while one of its owner's maps shows it and holds an active embed token, even when the map and the dataset are private: the embed would lose the layer. A revoked or expired token doesn't block, and narrowing or unpublishing a dataset an embed token serves is still allowed.
- A service import that fails because the server sent malformed XML or GML is no longer reported as an authentication failure. The check for a refused credential matched the XML parser's own wording, `not well-formed (invalid token)`. The job now shows the plain failure reason, and a service that answers "Invalid token" or "invalid credentials" is still reported as an authentication failure.
- `geolens arcgis migrate` no longer overwrites a dataset title you changed in GeoLens when it reruns an item that stopped before its handover, whether a later step failed, a sibling layer failed or the import was interrupted, for service and file items. Later refreshes keep that title too, and the run notes each title it keeps. The state file records the title each import gave its dataset; where it has no record, from an older CLI or because the title held a credential, a title that differs from the plan's is kept. Visibility still follows the plan.
- `PATCH /datasets/{id}/status/` and `/target-status/` now answer 409 with `code` `publication_status_changed` when another status change commits after the request has checked its transition and before it writes. Nothing is written and the workflow's `on_transition` is not called; retrying plans from the new status. Such a request used to apply its transition from the old status, which could skip a step the workflow requires and tell `on_transition` the wrong starting status.

## [1.32.0] - 2026-11-16

1.32.0 adds two migrations. 0104 adds the `map_author` API key scope and a
nullable `created_by_api_key_id` on maps; 0105 adds a nullable
`geometry_columns` to dataset versions. Instances still on 1.31.0 keep serving
while they run. `EXTENSION_API_VERSION` stays 23. UPGRADING.md covers the
database password and tile signing secret changes due in 1.33.0.

### Added
- `GET /collections/{id}/items` sends a weak `ETag` and `Cache-Control: no-cache` (`private, no-cache` when the request carries a credential), and answers a matching `If-None-Match` with 304 without running the feature query, so a client that re-reads an items URL on a timer, such as an ArcGIS Online GeoJSON layer with a refresh interval, stops downloading an unchanged page. The tag changes with the dataset's data, the query and the base URL of the links. A table registered in place, which its owner writes directly, gets no validator.
- `geolens arcgis inventory` and `geolens arcgis migrate` sign in through the browser with OAuth 2.0 (authorization code with PKCE) when you pass `--client-id` or set `GEOLENS_ARCGIS_CLIENT_ID` to the client ID of an OAuth 2.0 credentials item registered in your organization. Accounts that sign in with SAML or OpenID Connect, which can't use `--username`, can run an inventory and a migration this way. The portal sends the browser back to a listener on `127.0.0.1`, on a free port or the one `--redirect-port` names. The CLI renews the access token during the run and keeps the refresh token in the OS keyring (`credentials.toml` when there is no keyring), so the next run skips the browser. An inventory signed in this way records `auth.mode` as `oauth`. `geolens arcgis logout --portal-url <url> --client-id <id>` forgets a saved sign-in.
- `GET /maps/{map_id}/style.json?sprite=url` returns the style with `sprite` as a plain URL string, pointing at `/maps/sprites/geolens-prefixed`, a copy of the GeoLens sprite whose entries carry the `geolens:` prefix the style's icon names use, so clients that read only the string form, such as the ArcGIS vector tile layer in ArcGIS Online and the ArcGIS Maps SDK for JavaScript, can load it. Esri's layer drops a query string typed into the style URL, so pass it there as the layer's custom parameter (`customParameters: {sprite: "url"}`). Without the parameter the style is unchanged.
- `GET /datasets/{id}/export?format=csv&xy=true` adds WGS 84 `longitude` and `latitude` columns after the geometry for a point layer, filled for a point or a one-point multipoint and empty for a real multipoint or a null geometry, so tools that place CSV rows by coordinate columns can read a point export. It is ignored for other formats, for other geometry types, and for a dataset that already has a `longitude` or `latitude` column.
- A tab that is still running an older frontend than the server now shows a banner, "A new version of GeoLens is available", with a Reload button, so a reader isn't left with a stale bundle after an upgrade. It checks `/health` when the tab becomes visible and every 15 minutes while it is, never reloads on its own, and stays hidden when either version is unknown.
- A 409 answered because another request holds the story, map, map image, collection or dataset being written now carries a top-level `code` of `catalog_lock_conflict` beside `detail`, so a client can recognise it on every route; `ProblemDetail` declares `code` as an optional member, present only on errors that carry one. Existing `detail` values are unchanged.
- A dashboard widget on a layer can have its own filter, set under "Only count features where…" in the widget form with the layer filter editor, so a count such as trees planted since 2021 no longer needs a hidden copy of the layer. It applies on top of the layer's filter, the map view and readers' picks, for anonymous and embedded readers too, and an embed token still reads only the dataset's tile columns. A filtered widget is stored as a new widget version (`indicator:3`, `bar_chart:3`, and version 2 of the other layer widgets) that earlier clients keep in place without showing it.
- `TILE_RASTER_RATE_PER_MINUTE`, `TILE_RASTER_BURST`, `TILE_VECTOR_RATE_PER_MINUTE` and `TILE_VECTOR_BURST` set the frontend's per-address tile rate limits, which answer 429 when exceeded. The defaults are the previous fixed values (600 and 200 for raster tiles, 5400 and 720 for vector tiles), so raise them when many people share one address. Each must be a whole number from 1 to 1000000, or the frontend container stops at start.
- A raster imported from a remote COG through STAC import now gets the same 256 and 512 px quicklooks an uploaded raster has, drawn by Titiler through the raster relay, so its STAC item carries `thumbnail` and `overview` assets and its catalog card shows a picture. Titiler's reads for all of an import request's quicklooks stop 15 seconds after they start; writing the drawn images to GeoLens's own storage is not cut off by that limit. A draw that fails or runs out of time leaves the dataset without a quicklook, and the import still succeeds. A STAC refresh draws them for a dataset that has none, which is how existing remote COGs get them, and again when the asset moved; a moved asset that can't be drawn loses its old quicklook until a later refresh draws it.
- A new `map_author` API key scope reads what a `read_only` key reads, creates private maps, and on the maps that key created sets the camera, the basemap, and each layer's style and popup fields; it can't change any other map, delete anything, share a map or change its visibility. Maps record the key that created them.
- The MCP server gains `create_map`, `add_layer`, `update_layer_style`, `set_camera` and `set_basemap`, which create a private map and add, style and frame its layers when the server runs with a `map_author` API key. A layer takes a single colour, a colour per value of a text, boolean or integer column, or a colour per class of a numeric column (equal interval, quantile, natural breaks, standard deviation or your own breaks), written the way the map builder writes them, plus the fields its popup shows. With any other credential, a full or publish key or a token included, these tools write nothing and answer that a `map_author` key is needed; the read tools are unchanged.

### Changed
- Map thumbnails no longer carry the basemap and data credit line, which was
  unreadable at gallery size. The social card image and the PNG export still
  carry it, and a thumbnail saved earlier keeps its credit until the map is
  next saved.
- The dataset-page COPC viewer follows the hierarchy pages a file references, so large point clouds draw their deeper levels instead of stopping at the root page.
- A browser ArcGIS sign-in used by `geolens arcgis inventory` and
  `geolens arcgis migrate` now renews itself. Once its refresh token is past
  half of its lifetime, the next run exchanges it for a new one without the
  browser, so the sign-in stays valid as long as the CLI runs at least once
  within that lifetime (two weeks on ArcGIS Online's defaults).
- `geolens arcgis inventory` and `geolens arcgis migrate` now print
  `Signed in to <portal> as <username>` on stderr after a browser sign-in and at
  the start of a run that reuses a saved one.
- The share card for a map with no social card image now shows the site card
  instead of the map's thumbnail.
- GeoJSON and CSV exports are sent gzip-compressed when the client offers `Accept-Encoding: gzip` and sends no `Range` or `If-Range`. The compressed response carries its own weak `ETag` and `If-None-Match` is checked against the tag of the representation the request gets. A request with `Range`, `If-Range` or `If-Match` still gets the uncompressed file. A `HEAD` for a client that offers gzip omits `Content-Length`.
- A web page on another site can now read the public stories, maps and
  dataset rows without credentials: `GET /stories/`, `/stories/{id}`,
  `/maps/{id}`, `/maps/{id}/style.json`, `/datasets/{id}/rows/`,
  `/capabilities/` and the `/maps/sprites/geolens` sprite sheet that exported
  styles load answer an anonymous request with
  `Access-Control-Allow-Origin: *`, as the standards routes and search do, and
  the anonymous preflight for `POST /datasets/{id}/aggregate/` is answered
  instead of refused with `405`. These routes still return only what an
  anonymous caller could already read. A request that carries a cookie,
  `Authorization`, an embed token or `?embed_token=` keeps the
  `CORS_ALLOWED_ORIGINS` allowlist, and the write routes on the same paths get
  no wildcard. A read with an accepted `?api_key=` from an origin outside the
  allowlist is covered under Fixed; it gets the wildcard even when it also
  carries a cookie, because the cookie is dropped before the route runs. An
  allowed origin keeps the credentialed answer it got before. This changes the
  CORS contract: these routes used to send no CORS headers to an
  origin outside the allowlist.
- `geolens arcgis migrate --cutover` checks the inventory's freshness and unresolved plan owners before the run, and stops without importing or refreshing anything, printing only the refusal, when either fails without its `--accept-*` flag. The freshness check ignores portal items the plan skips and names the items that changed, apart from those created since the inventory.
- `geolens arcgis migrate` hands a migrated dataset or map to the new owner when `owner_map` or an item's `target.owner` is edited after the item was migrated, the same way it follows an ArcGIS owner change; a handover GeoLens refuses is still reported to do by hand.
- The default ceiling for the OGC API Features `limit` parameter is now 5,000 instead of 1,000. An instance where an admin already set `ogc_items_max_page_size` keeps its own value. Clients such as ArcGIS Online ask for up to 5,000 features per map tile and do not follow the `next` link, so the old ceiling drew only the first 1,000 features of a busy tile. The setting is on the admin Network tab.
- A point file (shapefile, GeoPackage, GeoJSON, FlatGeobuf and similar) now imports with geometry type `Point` instead of `MultiPoint`, so clients such as ArcGIS Online can cluster it. Existing datasets keep their type until their next re-upload.
- Histogram bin edges returned by `POST /datasets/{id}/aggregate` for a column that is not an integer type are now rounded numbers (a 1, 2 or 5 step times a power of ten, starting at a multiple of the step) instead of equal widths from the minimum, so counts per bin differ from before; the histogram widget shows the column's title under its axis.
- `GET /collections/{id}/items` now reads a page of large features from the database in batches whose estimated GeoJSON size is about 8 MB, estimated from each row's stored geometry and attributes and from the text of numeric and JSON values (a single feature larger than that is read whole), and streams it while the client reads it, so a page of large polygons holds `limit` features, like any other page that is not the last, without the server holding the whole page in memory. In the response, `links` now comes before `features` and `numberReturned` after them. A page that fits one batch is sent as before, with its `ETag` and `Content-Length`. A streamed page is sent with `Cache-Control: no-store` and no `ETag`, so a client re-reading it downloads it in full each time. The connection a streamed page reads from is held while the client downloads it, so the download is cut off after the database deadline for the request, 30 seconds for an anonymous caller (`DB_ANONYMOUS_READ_TIMEOUT_SECONDS`) and 300 seconds otherwise (`DB_STATEMENT_TIMEOUT_SECONDS`). A streamed page that fails or is cut off ends without closing the JSON document, so a client reports a parse error instead of reading a short page; a gzip-compressed one also ends without its gzip trailer, while an uncompressed one still ends as a complete HTTP 200.
- `geolens arcgis migrate` no longer creates an empty map for a web map with no layer it can carry: the item ends skipped with the layer types named, its loss report is still written, and a rerun creates the map once a layer can be carried; a new map takes the item's summary as its description (needs GeoLens 1.32 or newer).
- `geolens arcgis migrate` reports, per layer, the ArcGIS properties an import doesn't carry: time settings, subtypes (the subtype field arrives as a plain column), M values, time-only fields (they may arrive as text) and timestamp-offset fields (the instant arrives without its offset). `--cutover` refuses until `--accept-layer-property-loss` accepts them. The service probe's layer list gains the optional `time_fields`, `subtype_field`, `has_m`, `time_only_fields` and `timestamp_offset_fields`, read from the layer definitions it already fetches.
- `geolens arcgis migrate` tells layers whose time, subtype, M-value and time field settings couldn't be read apart from layers with none: each gets one note saying what is unknown, and `--cutover` asks about it with `--accept-layer-property-loss`. The service probe's layer list gains the optional `properties_read`.

### Deprecated
- A `POSTGRES_PASSWORD` of `geolens`, the database password earlier `.env.example` files shipped, is accepted with a startup warning until at least 2027-02-10; GeoLens 1.33.0 refuses to start with it. UPGRADING.md shows how to change it on a running install.
- A `TILE_SIGNING_SECRET` shorter than 32 characters or equal to a known-public value is accepted with a startup warning until at least 2027-02-10; GeoLens 1.33.0 refuses to start with it. A new value invalidates signed tile URLs already issued until the page reloads them. An unset `TILE_SIGNING_SECRET`, or one equal to `JWT_SECRET_KEY`, is not refused.

### Fixed
- The dataset page map moves to the new extent and draws its outline there after a re-upload, where it used to keep the old view until you reloaded. A refetch that returns the same extent leaves the view alone.
- The import review card for a CSV with detected longitude and latitude columns now reads "Point (from columns)" and the CRS the import will use (EPSG:4326), instead of "Non-spatial table" and "no CRS". It still says non-spatial when no geometry columns are detected or the table is set to import as non-spatial.
- A layer added through `PATCH /maps/{id}/layers` without a `sort_order` now takes the next draw order, the same as `POST`, instead of being stored at 0.
- `POST /maps/{id}/layers` without a `sort_order`, and every layer a `map_author` key adds, now answers 400 "Layer order exceeds maximum 32767" when the next draw order would pass the limit, instead of storing an order the map's next save rejects.
- The OGC API Features items endpoint accepts `startindex` as another name for `offset`. ArcGIS Online and the ArcGIS Maps SDK for JavaScript page a busy map tile with `startindex`, which the endpoint ignored, so every page repeated the first one, features past the first page of a tile never drew, and on a tile holding at least `limit` features the client kept requesting pages until the map was closed. A request that carries both gets `400` unless they are equal or `offset` is `0`. A collection column named `startindex` is now filtered with `filter=` (for example `filter=startindex = 3`) rather than as a bare query parameter.
- `geolens arcgis migrate` reruns keep the titles of datasets imported beside a refused layer when that layer later leaves the service.
- WFS probes, previews and count requests now ask for gzip and inflate it under the same byte cap the OGC API Features page walk uses. ArcGIS Online answers a repeated identity request with an empty HTTP 200, which a probe could read as an empty layer or a failed probe; the compressed answer is now read instead.
- ArcGIS web maps imported through `POST /maps/import/arcgis-webmap` or migrated by `geolens arcgis migrate`, and the `style.json` export, now stack layers the way they draw in GeoLens: the top layer in ArcGIS gets `sort_order` 0, and `style.json` lists the layer at `sort_order` 0 last, so MapLibre draws it on top. As in the map builder, `style.json` now lists every label after all layers' geometry, and when several layers draw one dataset, their shared tile source asks for the columns all of them use, not only those of the first layer. A plain MapLibre style imports its last layer on top; a style GeoLens exported keeps its saved order. Maps made before this fix keep the reversed order until their layers are reordered in the map builder. A map imported through the endpoint can also be deleted and imported again. A rerun of `geolens arcgis migrate` translates a map it created again, top layer first, when the web map changed in the portal since the last run or a layer is still owed, unless the map was edited in GeoLens since then; a migrated map deleted in GeoLens is not migrated again.
- A web map with more than 200 layers now keeps its top 200 when it is imported through `POST /maps/import/arcgis-webmap` or migrated by `geolens arcgis migrate`; the bottom layers are left out and each is reported as a `layer_cap` loss whose detail says so. It kept the bottom 200 before, leaving out the layers a reader sees first. A group cut by the limit keeps its upper members in its folder.
- The import wizard now says what to change when a service URL carries a credential in its query: remove it from the URL and paste it into the token field (the STAC form asks for a URL without one). It showed the generic "submitted values are invalid" message before.
- `geolens arcgis migrate` reruns retitle a dataset after its portal item is renamed, unless its title was edited in GeoLens, which is kept and noted like an edited summary.
- An item `geolens arcgis migrate` can't bring up to date because it changed in GeoLens is reported with what changed (its data, with feature counts, or its details), when, and when its portal item last changed, and how to keep the GeoLens version. A web map changed on both sides names both times.
- A refused `--cutover` run's report keeps the earlier marked cutover, with when it was made and the losses it accepted.
- `geolens arcgis inventory` records a notebook whose data ArcGIS Online refuses (HTTP 403) as unparsed instead of counting a failed read on every run.
- An item whose reused dataset GeoLens won't narrow, because its owner's shared maps show it, fails naming those maps and saying to unshare them or set the plan's `target.visibility` to the dataset's current one.
- `--start-fresh` help and the refusal that suggests it say that service layers the operator already holds are reused, while data files and web maps are imported again.
- An ArcGIS group member whom `owner_map` maps to a GeoLens name nobody has is no longer told to run `geolens admin users import --from-inventory`, which creates the ArcGIS name; the warning names the mapped user to create or the entry to change.
- Terrain-RGB tiles of a DEM are read with bilinear resampling for both overview reads and reprojection, where Titiler's nearest default repeated rows and columns and drew stripes under a hillshade. Categorical and photographic rasters are unchanged. Tiles already cached for a DEM are replaced within an hour.
- A GeoJSON export names its collection after the dataset title instead of the internal table reference `data.<table>`, so tools built on GDAL list the layer by the title.
- OGC API Features: the service probe, the credentialed endpoint check and the protected-collection read ask for `application/json` when they read a landing page, conformance or collection document, and keep `application/geo+json` for items. ArcGIS Online's OGC feature services answered the GeoJSON request with HTTP 400, so the probe reported "Couldn't detect service type".
- STAC items and OGC records of a mosaic now carry `thumbnail` and `overview` assets that link to the mosaic's quicklook, so STAC clients that show a picture per item no longer show a blank card for it. Existing mosaics get them with no action. A mosaic that reaches past one of its sources answers its quicklook link as it answers its tiles, and the link never becomes a signed storage URL.
- A token-protected OGC API Features import or preview that gets an ArcGIS error envelope (HTTP 200 with `{"error": {...}}`) in place of a collection document or items page now fails with `service_auth_refused` for token codes 498 and 499, or `service_error` otherwise, naming the service's error code, instead of reporting a description GeoLens couldn't read.
- A token-protected OGC API Features import of an ArcGIS Online collection larger than one page no longer fails as a malformed page. ArcGIS ends its page chain on a page without links whose `numberMatched` counts only the features from that page on; a later page that states it holds every remaining match is now read as the end of the collection.
- The showcase 3D Tiles dataset (Amsterdam Canal Buildings) now draws at ArcGIS Pro's first view; before, the scene stayed empty until the reader zoomed in. Its root tile declared a geometric error too small for Pro to load the buildings from a distance. Existing instances need that dataset deleted and re-seeded to pick up the rebuilt archive.
- A token-protected OGC API Features preview followed by an import of the same ArcGIS Online collection no longer fails. ArcGIS answers a repeat of an uncompressed request for the same items page with an empty HTTP 200 for minutes, so items pages are now requested with gzip and inflated under the same per-page cap; other encodings are still refused, and description documents are still read uncompressed. An empty items page fails with `service_empty_page` ("Retry in a few minutes") instead of a parse error.
- An OGC API Features import, preview or refresh from an ArcGIS `OGCFeatureServer` now reads every page of the collection, with or without a credential. GDAL kept only the last page of a collection that spans more than one (GDAL's page size is 1,000 features) and the import reported success, so re-run a refresh on datasets imported from ArcGIS OGC API Features. Other OGC API servers are still read by GDAL.
- GeoPackage exports now name their table after the dataset's table instead of `data.<table>`, which ArcGIS Pro could not open; a script that opens the layer by its old name must use the new one. A table whose name starts with `gpkg` or `sqlite_` is written as `export_<table>`.
- ArcGIS `WFSServer` imports no longer stop silently at 1,000 features. Some ArcGIS WFS services read `COUNT` as an end index, so GDAL's second page came back empty and the job reported success. Before an import GeoLens now sends one `STARTINDEX=1&COUNT=1` probe and turns GDAL's paging off unless it returns exactly one feature. Every ArcGIS WFS import is then checked against the service's `resultType=hits` total and fails when the counts differ: "The ArcGIS WFS returned N of M features" under a server-side cap, or "repeated features" when it returned more. The total is read in the WFS version the URL names or the service's capabilities settle on (`numberMatched`, or `numberOfFeatures` in 1.1). When the service won't give its total, the import fails and asks for a retry rather than importing an unchecked read. Other WFS servers are unchanged.
- ArcGIS OGC API Features and WFS layers reached through a redirect, a vanity path or a reverse proxy now get the same completeness checks as a URL that names the service. GeoLens recognises ArcGIS from what the service answers: the address a redirect ends on, the service's own links or operation endpoints, ArcGIS's `exceededTransferLimit` member on an items page, or the `ESRIGEOJSON` output format in WFS capabilities. Such a collection is read page by page instead of keeping only GDAL's last page, following the service's own links to its real host when the read carries no credential, and such a WFS import is held to the layer's total. To tell, an anonymous OGC API import or preview whose URL doesn't name the service reads the collection document and one feature from the items link it advertises, and a WFS import whose URL doesn't name it reads the capabilities once more. When those reads still fail after two retries, the import, refresh or preview stops with a reason instead of handing the source to GDAL unchecked.
- Raster tiles outside a raster's extent now answer 204 with the same `Cache-Control` as a tile with data (cacheable for public datasets, `private, no-store` otherwise), so a client that asks for each empty child of an empty parent no longer reaches the API every time.
- A dataset refresh whose token is refused while GeoLens reads an OGC API Features collection page by page, by an ArcGIS error 498/499 or an HTTP 401/403, now fails with `service_auth_refused` and is recorded as `credential_expired`, like the other token refusals, instead of `service_refresh_failed`.
- ArcGIS Online and other browser clients given the OGC API URL without its trailing slash (`/api`) can now read it directly. The redirect to `/api/` carried no `Access-Control-Allow-Origin`, so the browser refused it and ArcGIS Online fell back to its own proxy, which fails when that proxy can't reach the server.
- A private layer added to ArcGIS Pro through `/api/desktop` now loads again after the project is reopened. The desktop entry serves the OGC API itself, keeps its links under `/api/desktop` and challenges every request without a working API key, where it used to send a signed-in Pro to `/api/`, which answered anonymously. A project saved before this release keeps pointing at `/api` until its layers are added again through `/api/desktop`. Tile, STAC and Records asset links are not served under the entry and keep their `/api` address, so a client that sends its key only under `/api/desktop` cannot load a private one.
- An import or refresh that fails on an ArcGIS WFS count (`arcgis_wfs_count_unavailable`, `arcgis_wfs_short`, `arcgis_wfs_repeated`) or on an OGC API Features page read (`service_auth_refused`, `service_error`, `service_empty_page`) stores that code with its reason, so the job and refresh views show the failure in the reader's language.
- `HEAD` now answers on a map's `style.json`, a 3D Tiles dataset's files and `/api/health` with GET's status and headers; it returned 405.
- The point cloud viewer now recognises a geocentric coordinate system from the structure of its definition, not from words in its text, so unusual geocentric files keep the footprint view and projected ones with such words in a name load.
- A point cloud whose first loaded tile has only dark 16-bit colours no longer dims or saturates the whole cloud; tiles are redrawn once a later tile shows the real colour depth.
- A read whose API key travels in the URL as `?api_key=`, which is how ArcGIS Online Map Viewer passes a layer's key, is now readable from any web origin once the key is accepted, as a key sent in the `X-Api-Key` header already was. Such a key still authenticates only `GET` and `HEAD`, and an unknown, expired or revoked key gets no CORS headers.
- A CSV whose geometry is a WKT column of point values now imports as `Point` instead of `MultiPoint`. A column with multipoints or mixed geometry types is stored as before.
- `geolens arcgis migrate` now writes `story.md` for a StoryMap that was never published, from its draft resource, and saves a Feature Collection's JSON in the export folder (the plan now defaults it to `export_only`). `export/INDEX.md` no longer claims a `story.md` that is not there, says to upload a saved GeoPackage, KML, GeoTIFF or Excel file, to add a WFS or OGC API Features service by URL, and says when a web map was exported because its layers could not be read.
- Previewing a large WFS layer no longer reads the whole layer to compute an extent the preview never shows, or a count the service won't report, so a layer of more than 10,000 features previews in seconds and can be imported. The count comes from the service's `resultType=hits` answer and is left blank when the service gives none. A preview that still runs out of time still answers 502, now with the code `service_preview_timeout` and a message saying the layer was too slow instead of "the service may be unavailable", and is no longer retried under the unprefixed layer name.
- When two ArcGIS items import the same service layer, such as a hosted feature layer and an item added by its URL or by one of its layers' URLs, `geolens arcgis migrate` gives each shared layer one owner: the item that already imported it or has its import pending, else the hosted item, else the first in the plan. For a layer nobody holds yet, the owner runs first and alone sets the dataset's title, summary, keywords, collections, sharing and origin item, whatever the plan order. The other item never previews or writes that layer; it ends `exists` with a line naming the owner, repeats no attachment or relationship follow-ups, and reports an owner the plan no longer migrates instead of succeeding. A dataset that an earlier version let two items record is written by neither: both report it, `--cutover` refuses it whatever is accepted, and once the plan skips all but one, that item carries on with its own records. A rerun no longer repeats an item's "kept … edited in GeoLens" notes. The state file moves to version 7, which earlier versions of the CLI refuse.
- Replacing the data of a dataset whose geometry was built from the x and y columns, or a WKT column, of a CSV or spreadsheet builds it again from the same columns, read in the coordinate system the import used, so Replace data, `geolens replace` and `geolens arcgis migrate` reruns no longer refuse the file as having no geometry. A replacement that lacks one of those columns is refused with the column's name.
- Refreshing a STAC dataset whose remote COG was imported without a band count or data type now fills both in, along with nodata, from the same read, never overwrites stored values, and redraws the quicklooks of 8- and 16-bit unsigned rasters with them.
- `geolens arcgis migrate` no longer fails on every run for an ArcGIS item added by URL with no file: CSV, GeoJSON and KML items of that kind are exported as references whose index line names the URL, a web map no longer waits on items that make no dataset, a map that still waits says why, and no bundle holds an empty data file.
- `geolens arcgis migrate` skips a layer GeoLens can never import, such as one with multipatch geometry, with GeoLens's reason in the report instead of failing it on every run; other layers of the service still import, the run exits 0 when nothing else is wrong, and `--cutover` still lists the layer as not migrated.

### Security
- Python dependencies: dnspython 2.9.2 and opentelemetry-api 1.45.2, for CVE-2026-128089 and CVE-2026-126360, in the API image and the MCP server.
- `.env.example` and `.env.test.example` no longer set the database password to the published default `geolens`: `install.sh` and `make dev-init` generate one when they create `.env`, stop with a message when an existing `.env` leaves it empty, and `make env-test` copies the dev stack's. The API and worker log `postgres_password_published_default` at startup while `POSTGRES_PASSWORD` or a database URL override still signs in with it.
- An admin transfer of a map to another owner revokes the map's embed tokens, which served with the previous owner's rights, so they stop being accepted at once; the new owner mints a fresh one, and the `map.transfer_owner` audit entry counts the tokens revoked. Tile URLs already signed through such a token stop working within 60 seconds.
- While public visibility is restricted to admins, an embed token a non-admin minted on a private or internal map stops being accepted at once for tiles, features and the shared-map view, and is accepted again if the setting is turned off. Tile URLs already signed through such a token stop working within 60 seconds.
- With Valkey configured but unreachable, an AI request from a user under a daily token cap is refused with 429 instead of taking a per-worker in-flight slot, so the two-request limit can no longer be multiplied by the number of API workers. Deployments without Valkey keep per-process slots.
- After sign-up switches from admin approval to email verification, an account still waiting for approval can no longer request a verification link and activate itself; it stays pending until an administrator approves it.
- The bundled nginx edge answers 404 for `/api/tiles/raster-auth-check/`, an internal check the raster tile proxy runs in-process that returned a dataset's managed storage path to signed-in readers. Raster tiles are unaffected.
- OGC API, STAC and catalog search reads by a caller with no API key or sign-in, embed and share links included, now stop after 30 seconds of database time (`DB_ANONYMOUS_READ_TIMEOUT_SECONDS`, never more than `DB_STATEMENT_TIMEOUT_SECONDS`) and answer `503`, which a client can retry; signed-in callers and API keys keep the 300-second limit.
- The web server now caches, for 5 seconds, the story frame policy it asks the API for on every app page, so a burst of page loads makes one API request. A host removed from the approved story frame hosts can still be framed by pages loaded up to 5 seconds after the change.
- `install.sh` creates `.env` with mode 600 before any secret is written into it, and the installer and `upgrade.sh` keep the mode of an existing `.env`, including a read-only one, when they update a value instead of resetting it to the umask default.
- `SESSION_SECRET_KEY` gives the OAuth sign-in session cookie its own signing key, as `TILE_SIGNING_SECRET` does for tile URLs. Both stay optional and fall back to `JWT_SECRET_KEY`; `SESSION_SECRET_KEY` must be at least 32 characters and differ from the JWT secret and the tile key, or the API refuses to start. A production boot warns when it is unset, and when an existing `TILE_SIGNING_SECRET` is short or equals the JWT secret, which still boots. `install.sh` generates both for a new `.env` only.
- A tile URL signed through an embed token stops working within 60 seconds of the token being revoked, expiring, having its allowed origins changed or otherwise no longer being accepted, instead of lasting until its signature expired, up to 16 minutes later. A viewer's browser can still show vector tiles it already downloaded for the dataset's tile cache lifetime (one hour by default); raster tiles signed this way are never cached. URLs signed for signed-in users and public share links are unchanged. A URL signed before the upgrade carries no token binding and keeps its old lifetime, up to 16 minutes; this applies to the two entries above as well.
- `geolens arcgis migrate` no longer sends a token or password the run was given to GeoLens or writes it to its state file. A request that would carry one isn't sent: an item whose title, description, tags, layer names, map title or collection name holds one stops with a reason naming the field, and a run that would name a GeoLens group after an ArcGIS group title holding one stops before it imports anything. The state file is written with the credential masked, also when an earlier version wrote it there. The contents of a data file an item holds are still uploaded as they are and aren't checked, and text that only looks like a credential is copied as before.
- `geolens arcgis migrate` masks the tokens and passwords the run was given in what it prints, in text and `--json` output on stdout and stderr, so an item title, owner or group name or a warning that holds one no longer shows it in the terminal or a CI log. Text that only looks like a credential is printed as before.
- A map save that changes a layer's filter is refused with 422, naming the dashboard widgets on that layer, when the filter alone or together with a widget's own filter holds more values, text or nesting than the widget's requests can send. Such a filter used to save and leave those widgets showing an error. A layer filter the widget doesn't send, such as one on a column the dataset no longer has, is not counted. `PATCH /maps/{id}/layers` answers 403 to a filter change on a layer whose dataset the caller can't read. The map builder now also checks a widget without a filter of its own when its layer's filter changed.

## [1.31.0] - 2026-11-10

An instance on 1.30.1 moves to 1.31.0 with one additive migration (0103,
which allows the `database` source format), and releases back to 1.29.2 keep
serving while it runs. SQL Server import stays off until an operator sets
`DATABASE_SOURCES`. Overlays must declare `EXTENSION_API_VERSION` 23.

### Added
- The aggregate endpoint takes `blank_text_as_null` for `value_counts` and `group_by`, counting a text column's empty strings with its NULLs. Dashboard widgets use it, so a category stored as both reads as one "(no value)" row. Whitespace-only text keeps its own key.
- Database connections: an operator lists SQL Server databases in `DATABASE_SOURCES`, `GET /services/databases/{connection}/tables/` lists a connection's spatial tables and views with their geometry column, type and SRID for users who can create datasets, and `/capabilities/` names each connection and its database for those users. The API image now includes the FreeTDS ODBC driver (`tdsodbc`). The setting is refused in `multi_tenant` mode.
- Database import and refresh: `POST /services/databases/{connection}/imports/` copies one listed table or view into a new dataset as an ingest job, and the dataset's Refresh reads it again by connection name. The dataset's origin is `database`, with `source_format` `database`, no `source_url` and an `origin_uri` of `database://<connection>/<schema>.<table>`; the table's SRID is read from SQL Server, and a table with SRID 0 or no rows asks for `srid_override`. A second import of the same table by the same user answers 409 `duplicate_source`. A refresh is verified under the `database_single_read_v1` policy: a removed or retyped column and an empty read over a copy that has rows wait for review, and a refresh through a connection that is no longer configured fails naming it. The `OriginKind` request enum and refresh runs' `origin_kind` gain `database`.
- Add Data has a Database source when a connection is configured: pick a connection and a table, give a table without an SRID its CRS, and import. Each listed table now carries `importable`, and a name GeoLens can't import is shown but disabled. A database dataset's Source tab shows its connection and table, refreshes it, and can accept a refresh held for review. `geolens replace` refuses a database dataset, and the MCP client reports the `database` origin.

### Changed
- The backend image no longer installs the FastAPI CLI extras (`fastapi[standard]`): the `fastapi` command, Jinja2 and `pydantic-extra-types` are gone, and Uvicorn is a direct dependency. Operators building their own images should start the API with `uvicorn`, as the bundled Compose files do.
- Overlay authors: `EXTENSION_API_VERSION` is now 23. `CatalogPort` gains the
  required `queue_ingest_job()` and `refresh_database_task()`.
- The viewer legend describes a clustered layer as "Grouped into clusters as you zoom out" or "Shown as individual points" instead of "Server cluster", "Bounded cluster" and "Point fallback".

### Fixed
- Dashboards: an indicator's difference no longer shows decimals that the rounding of its value hides, so a value of 1,408 against a reference of 1,239 reads 169, not 169.38.
- Map viewer: with an AI provider configured, the "Ask AI" button no longer covers the expanded attribution; the attribution sits above it.
- A DEM dataset whose extent the reader cannot see now frames its preview to the bounds in its tile token instead of opening at world zoom and timing out; with no bounds either it shows "Preview unavailable" at once.
- Visiting `/stories` opens the Stories tab of the Maps page instead of a 404.
- A user can no longer end up with two copies of one service layer or database table. A second import while the first is still queued or running answers 409 `duplicate_source` with `existing_job_id` in place of `existing_dataset_id` and `existing_title`. Retrying a failed import answers the same 409 while the job's owner holds a copy of its source, and works again once that copy is deleted. An import that reaches publication after a copy was published, or a service re-upload that would bind a second dataset to a layer the owner already holds, fails with error code `duplicate_source`. An import an admin committed for another user now retries for the admin, as the commit did, and only that admin or a user who may manage others' jobs can retry it. A service URL counts as the same source whatever its trailing slash, letter case of scheme and host, or protocol parameters such as `SERVICE` and `REQUEST`.
- Collection records in search report their members' license, the shared one or `various`, instead of always `proprietary`.
- Map thumbnail and social-card images that no map names any more, left behind by an interrupted upload or a failed cleanup, are now deleted by the six-hourly image sweep once they are a day old.
- AI map generation, chat editing and metadata drafts answer an unexpected input error with a fixed message instead of the error's own text, which could name an internal endpoint. A request that would make a dataset, map or story public checks the current public-visibility restriction instead of a value cached for up to 30 seconds, and a story checks it while locked, so a restriction an admin turns on during the request still applies.

## [1.30.1] - 2026-11-08

An instance on 1.30.0 moves to 1.30.1 with no migration. A raster mosaic of
two or more files gets its own overview the next time it is rebuilt, if the
owner's storage cap and the server's scratch space allow it.

### Changed
- The demo seed (`scripts/seed-showcase.py`) adds a section built from the City of Cambridge, MA open data (PDDL) with a nine-chapter story, binds the USGS earthquake layer once, shows the 1.30 dashboard and story features, gives the showcase maps and stories one title style, fills the Matterhorn terrain south of the Swiss border with the Copernicus GLO-30 elevation model, and corrects written content, legends, credits and cameras across the showcase; `--refresh-services` re-pulls every service-bound dataset the seed account owns.

### Fixed
- A raster mosaic of two or more files now builds an overview of its own, as a mosaic with a file that lacks overviews already did. GDAL uses the files' own overviews only when the mosaic has one file, so low-zoom tiles read the full-resolution grid, which made them slow and could restart the tile server on a large mosaic. The overview is built when the mosaic is created or rebuilt, if the owner's storage cap and the server's scratch space allow it; otherwise the mosaic publishes without one, as before. Existing mosaics get it at their next rebuild.
- Collection thumbnails and the collection page's spatial extent map now zoom to a city-sized extent instead of showing a dot on a world map, the viewer legend shows a chevron while rows are cut off below the visible part of the panel, and a map card's title wraps to two lines instead of cutting a long name short beside its visibility badge.
- Dashboard widgets: pie slices, bars, table groups, category selector options and feature list titles show a column's value labels, such as a coded-value domain's descriptions, instead of the stored codes. The text alternatives show "Label (code)", and picks and filters still match the stored value (#3679).
- Stories and dashboard text: a wide code block scrolls inside its own shaded box instead of widening the whole chapter panel or widget.
- Stories: in the floating layout each scene centres in the part of the map the chapter panel leaves free, instead of partly under the panel.
- The story reader on a phone shows the cover, title and summary on the first chapter only, so later chapters keep the sheet for their text; the actions sit beside the chapter count on every chapter, and later chapters show a one-line title when the navigation bar doesn't. "Back to this chapter's view" no longer shows on arrival at a scene that asks for more pitch or zoom than the map allows, and the chapter navigation bar fades only the side that has more tabs hidden past it.
- A dataset bound to a service now reports source health "healthy" after a successful refresh, whether or not the data changed, instead of "unknown" until a probe runs. A STAC item refresh keeps the asset probe's verdict.
- A legend's size section takes the layer's size label when the layer is coloured by one column and sized by another, instead of showing the size column's name.
- Dashboards: a category stored as empty or space-only text reads "(no value)" in pie, bar, table, selector and feature list widgets instead of a blank label.
- Dashboard widgets: an indicator titled with its layer name no longer repeats it as a subtitle, pie slices the layer styles alike get distinct colours, a dashboard that hides its map is headed by the map name and description, sums and means of 1,000 or more print without decimals, and bar value labels no longer clip at the card edge.

## [1.30.0] - 2026-11-07

### Added
- Stories: the story list takes `search` and `published_only`, and each item reports its published `chapter_count`.
- MCP: list_stories, get_story and aggregate tools read published stories and run dataset aggregates.
- Stories: the Reader settings dialog sets the reader theme.
- Dashboards: bar charts by feature, by field or by date, layer colours on category bar charts, and histogram axis ticks.
- Dashboards: pie charts, with the layer's colours when grouped by its style column.
- Stories: an optional navigation bar listing the chapters, and a floating panel layout that puts the chapter text over a full-bleed map, placed left, right or centre.
- Stories: chapters can move the map with Fly, Glide or Cut, timed by the distance of the move, layers fade in and out, and a button returns a reader to the chapter's view.
- Dashboards can hide their map so the widgets fill the page, in the viewer, share links and embeds; the ArcGIS migration report points a dashboard without a map to this layout and names one with several maps.
- Stories and dashboards can be shown to readers in light or dark, or follow the reader's setting.
- Dashboards: an indicator can show the difference from a reference value the author enters.
- Stories: gallery and carousel blocks hold several images in one block.
- Tiles: `cols_only=true` makes a vector tile carry only the columns `cols=` names; the viewer and Builder use it and popups fetch the remaining fields on open.
- Stories: embed and video blocks from hosts an admin approves.
- Stories: scene transitions and reader settings (navigation bar, layout, theme) in the story document; the reader applies them in 1.30.
- Stories: a public story can be embedded in another site with an iframe snippet.
- Stories: a default transition in Reader settings; chapters can keep their own.
- The dashboard API accepts feature list, table and pie chart widgets, bar
  charts by feature, by fields or by date, and per-dashboard settings to hide
  the map and set a light or dark theme.
- A branding extension can set an accent colour, a logo and a font on story
  and dashboard pages, served as `reader_theme` on story and map responses.
  Without one the pages look as before.
- `POST /datasets/{id}/aggregate/` lists features a page at a time with the new
  `rows` operation, groups a date column by UTC day, week, month or year, and
  returns up to five statistics per group.
- `geolens arcgis migrate` runs as a GeoLens editor when the plan maps every
  item to that editor, so one ArcGIS user can move their own content without
  an admin. Nothing is transferred. A public item under
  `restrict_public_visibility` lands internal, collections are skipped without
  `manage_collections`, and an item shared only with ArcGIS groups goes to the
  matching groups the editor belongs to, or lands private. The report lists
  each. A plan that names another owner still needs an admin.
- `PUT /maps/{map_id}/groups/` takes an optional `expected_updated_at`; a map
  changed since that value answers `409` `stale_write` and nothing is written.
  The answer also carries the map's `updated_at` after the change.
- `PUT /maps/{map_id}` takes an optional `expected_updated_at`. When the map
  changed since that value, nothing is written and the answer is `409` with
  `detail.code` `stale_write`, as on `PATCH /maps/{map_id}`. Without it the
  save is unconditional, as before.
- `POST /maps/import/arcgis-webmap/` also returns `layer_sources` (the
  operational layer each translated layer came from), `view` (initial view and
  basemap) and `notes` (the loss report as the import writes it), on a dry run
  too. `geolens arcgis migrate` uses them to translate a web map the portal
  changed again into the same GeoLens map on a rerun, keeping its layer ids,
  unless the map was changed in GeoLens since the last run.
- Dashboards: a table widget shows statistics grouped by a category.
- Dashboards: a feature list widget lists a layer's features and zooms to one.

### Changed

- API reference: every operation has an action title ("Get the signed-in user") instead of one derived from its function name; generated SDK docstrings follow.
- Stories: a chapter on a different map loads that map ahead of time and crossfades to it.
- Stories: a gallery image opens full size in a dialog with its caption and Previous/Next, a carousel shows dots for its images, and the floating panel keeps a visible scrollbar.
- Dashboards: indicator comparisons read "above <label>" with the judgement carried by colour; charts and tables take two columns when the map is hidden.
- CI cancels merge-queue runs left behind when a queue entry is rebuilt, so superseded runs no longer hold runners.
- Jobs: the storage sweeps share one orphan-object scan.
- Overlay authors: `EXTENSION_API_VERSION` is now 22. `BrandingExtension`
  gains the required `get_reader_theme()`; return `None` for no theme.
- A map's `updated_at` now moves when only its layers or its groups change
  (a layer added, edited, reordered or removed, or a group shared or
  unshared), so the gallery's "last updated" order and an
  `expected_updated_at` see those edits. Thumbnail and preview captures
  still leave it alone.
- An ArcGIS layer that stores Z values keeps them on import and refresh: the
  query asks for `returnZ=true` and the staged table is 3D, while the map
  display copy stays 2D. A feature without Z in such a layer gets Z 0. Layers
  of geometry type multipatch are refused at preview with the 422 code
  `unsupported_geometry` instead of importing with guessed shapes.
- Vector and cluster tiles are cached for an hour by default
  (`TILE_CACHE_TTL=3600`, was 300 seconds), so crowded tiles are redrawn from
  the database a twelfth as often. Browsers get the same `max-age`. A
  replacement or feature edit still rolls the tile URLs and cache keys, and
  shared caches stay capped at 60 seconds. A value saved in Admin → Settings
  keeps applying; set `TILE_CACHE_TTL=300` for the old default.
- Dashboard aggregates, analysis previews and the SQL query endpoint answer
  `503` with `Retry-After` and the code `query_unavailable` when the database
  can't serve the query, for example when it runs out of memory or shared
  memory or loses a connection. They answered `500` before. Dashboard widgets
  retry after the `Retry-After`.
- A rerun of `geolens arcgis migrate` follows an ArcGIS owner change: the
  item's datasets and map go to the newly mapped GeoLens owner. When the plan
  sets the item's `target.owner`, that owner stays and the change is listed
  under `owner_conflicts`. An object transferred or changed in GeoLens since
  the last run keeps its owner and is reported, and `--cutover` refuses until
  `--accept-unresolved-users`. `--dry-run` lists the handovers a run would
  make. The migration state file is now version 6, which older CLIs refuse
  to read rather than rewrite without the owner it follows or a web map's
  unconfirmed save.

### Deprecated

- The `offset` query parameter on `GET /audit/datasets/{id}/column-ddl` and
  `GET /datasets/{id}/vrt/generations/`, an alias of `skip`, stays until at
  least 2027-02-05. Use `skip` instead.
- The `externalId` query parameter on `GET /collections/datasets/items` stays
  until at least 2027-02-05. Use `externalIds` instead.
- Sending an API key as the `?api_key=` query parameter stays supported until
  at least 2027-02-05. Send it in the `X-Api-Key` header, or as the password
  of an HTTP Basic login, instead.
- The `PUBLIC_BASE_URL` setting stays until at least 2027-02-05. Use
  `PUBLIC_API_URL` instead.

### Fixed

- Dashboards: the orange, teal and amber chart colours are darker in the light theme so bars, slices and legend swatches keep a 3:1 contrast against cards.
- Stories and maps: the coordinate readout moves clear of a floating chapter panel, the return-to-view button sits in the map area the panel leaves free, and a long map title truncates instead of running over the toolbar.
- Rasters: TiTiler refuses renders past its concurrency cap, and the tile proxy answers busy instead of queueing them.
- Rasters: a VRT mosaic over members without overviews gets an overview image, so low-zoom tiles stop reading every member at full size.
- DCAT-US validation now rejects malformed `date-time` and `iri` values instead of accepting them.
- DCAT-US raster tile distributions now point `accessURL` and the data service `endpointURL` at the dataset and carry the tile URL template in the description, because the template is not a valid IRI.
- The staged-file preview no longer holds a database connection while it
  downloads the file and runs GDAL, so slow previews no longer tie up the
  connection pool. The audit log and user CSV exports read in bounded batches
  and the audit export caps its query, so a large export no longer loads
  every row into memory before the first one is written.
- A map update or style import with a NaN or infinite center is now rejected with 422, and style export no longer fails on a map that already stores one.
- A STAC import no longer fails an item whose id or asset link is too long to store with raw database text: the item is refused with a message and the rest of the batch imports; any other failed item reports a localized error.
- The bundled database gets a 512 MB `/dev/shm` (`DB_SHM_SIZE`). Docker's
  64 MB default made parallel queries fail under concurrent dashboard load,
  and widgets answered 500. The space counts toward `DB_MEM_LIMIT`.
- Auth: a download token can no longer be issued for a session a password reset just revoked.
- A rerun of `geolens arcgis migrate` adopts a web map save whose answer was
  lost, or whose state write failed, when the map still holds exactly what the
  save sent, and reports it as a GeoLens edit otherwise.
- A rerun translates a web map again while a layer the portal dropped is still
  held by a map layer the run couldn't read, or while a layer's service isn't
  imported yet, and clears each once the save applies it.

### Security

- An API key, dataset key or admin-issued key created while the creator's
  password was being reset no longer stays usable after the reset.
- Deactivating or suspending a user now ends their sessions and retires their
  API keys, so reactivating the account no longer brings either back.

## [1.29.2] - 2026-11-01

An instance on 1.29.1 moves to 1.29.2 with no migration. The vector and
cluster tile caches start empty after the upgrade because their key format
changed.

### Security

- The bundled nginx refuses a path that repeats the `/api` prefix, so every
  edge rule for `/api/...` (the `/metrics` and internal-route blocks, the
  anonymous tile rate limits) also covers that spelling. `/metrics` answers 404
  to a request that came through a proxy (`Forwarded`, `X-Forwarded-For` or
  `X-Real-IP`); scrape the API directly, as the bundled Prometheus does.
- A verification link activates a pending sign-up only while self-registration
  is on and requires email verification. In admin-approval mode the link
  confirms the address and the account waits for an administrator; the
  verify-email page says so. Resend sends nothing in that mode.
- Creating an embed token follows the map's audience. With public visibility
  restricted to admins, a non-admin can't create one for a map that isn't
  public. A map shared with groups refuses new embed tokens (`409`), and a
  token on a map that becomes shared with groups stops working. Tokens a
  non-admin created before the restriction was turned on keep working; if you
  use that setting, review the embed tokens on maps that aren't public.
- `geolens apply` acts on a manifest key's existing dataset only for that
  dataset's owner, admins included. To re-apply over another user's dataset,
  transfer it first. A refused entry reads the same whether or not you can see
  the dataset.
- With a daily AI token cap set, a user can have two AI requests in flight; a
  third gets `429`. Concurrent requests could otherwise each spend past the cap.

### Changed

- A vector tile over its 50,000-feature limit keeps a sample spread across
  the tile, in a stable order, instead of the lowest feature ids, and carries
  `X-GeoLens-Tile-Sampled: true`. The viewer's Layers panel says "Showing a
  sample at this zoom" while such a tile is in view. Tiles under the limit are
  unchanged. Choosing the sample reads every row the tile covers, so drawing
  a crowded tile is slower than before. That happens whenever the tile isn't
  in the tile cache: on first view, after its cache entry expires
  (`TILE_CACHE_TTL`), after the dataset changes, and for each column set a map
  asks for. (#3576)
- The Builder's style editor notes when a point layer has more features than a
  tile holds and isn't clustered or zoom-limited, so readers see a sample
  zoomed out. (#3577)
- Each signed-in caller (JWT or API key) gets their own 10-a-second budget on
  the aggregate route that dashboard widgets call, instead of sharing one per
  client address. Anonymous and embed callers are still counted per address.
  (#3574)
- `scripts/seed-showcase.py` adds a Manhattan skyline story and dashboard map.
  (#3570, #3575)
- A breaking change to the REST API, the map and dashboard JSON that clients
  write, or a CLI command or flag now keeps the old form working for the later
  of the next minor release and 90 days. (#3573)

### Deprecated

- `POST /datasets/{id}/previous-version/restore`, `DELETE
  /datasets/{id}/previous-version` and the dataset detail's `previous_version`
  field, deprecated in 1.27.0, now stay until at least 2027-01-22. Use the
  `previous-versions` routes and field instead.

### Fixed

- Okta and other OIDC providers that return `email_verified` or the group
  claim only from UserInfo: sign-in reads the missing claims from UserInfo when
  its `sub` matches the ID token, so allowed-domain checks, linking by email
  and group-role mapping work. ID token values still win. (#3579)
- A dashboard widget whose view is too wide shows only "zoom in", without a
  Retry button or an empty value, and screen readers hear the same instead of
  a failure. (#3571)
- The committed OpenAPI document and the STAC `service-desc` carry the
  `servers: [{"url": "/api"}]` entry the live `/api/openapi.json` has, so
  request samples generated from them include the `/api` prefix. The
  TypeScript SDK's generated client defaults to that base URL;
  `createGeolensClient()` still sets its own. (#3588)
- The Publish API key scope says a replacement keeps the dataset's previous
  versions, not one previous version. (#3587)

## [1.29.1] - 2026-10-31

An instance on 1.29.0 moves to 1.29.1 with no migration.

### Changed

- A map's dashboard shows a placeholder in each widget card while the
  widget's chart code loads, instead of a line of text, and the panel starts
  loading that code as soon as it opens. (#3559)
- In the Builder, the Dashboard rail button of a map with widgets carries a
  dot, as Notes does, and its name reads "Dashboard (6 widgets)". The panel
  opens when such a map loads unless the author closed it on that map before,
  which the browser remembers per map. On a narrow screen, where rail panels
  open as a sheet, it stays closed. (#3559)
- Bar chart and histogram widgets draw the bars outside a Pick at 75%
  opacity instead of 35%, so they keep 3:1 contrast against the panel in
  light and dark themes. (#3559)

### Fixed

- The Table view of a map's Map data panel shows numbers as its List view
  does, rounded and with digit grouping, instead of the stored value such as
  `30.7199993133545`. (#3558)
- The group picker on a map's or story's Share panel named its list of chosen
  groups after a dataset, so screen readers announced the wrong thing. (#3557)
- A dataset with no summary no longer shows its title twice on search
  results, in a collection's Add Datasets picker or in the Builder's dataset
  picker; a dataset search card shows its generated description instead. The
  Builder's layer editor no longer repeats a vector layer's geometry type
  under its type badge. (#3561)
- Someone who can manage groups, opening a group picker before any group
  exists, is pointed at Admin > Groups instead of being told an administrator
  can add them to one. The group admin dialogs say groups share datasets,
  maps and stories, not only datasets, and the map share confirmation names a
  layer once when its dataset has the same title. (#3562)
- After a reader cleared a dashboard Pick with its chip, the bar they had
  clicked kept its outline, bold label and readout, so the chart looked
  filtered. Bar chart and histogram widgets now show the active bar only
  while the chart has focus, and the readout under them keeps its line, so
  the widgets below no longer shift when it clears. (#3565)

## [1.29.0] - 2026-10-31

### Added

- Story maps in the web app, on the stories API from 1.28.0. A story reads at
  `/stories/:id`: on a wide screen the chapters scroll beside a fixed map and
  the chapter in view sets the scene, and on a phone they become a stepper
  with arrow-key controls. Each chapter change is announced to screen
  readers, and camera moves jump instead of flying under reduced motion.
  Anyone who can read a story can open it, signed in or not; a chapter whose
  map the reader can't open shows its text with a notice. A story with no
  scenes reads as text only, without a map pane. (#3483, #3494)
- The Maps page has a Stories tab that lists the stories you can read, with
  New story, Edit, Duplicate and Delete where you're allowed to use them.
  (#3483)
- The story editor at `/stories/:id/edit` works on a draft that readers don't
  see until you publish it. Chapters hold Markdown text, written with a
  formatting toolbar and a preview, and an optional scene: a saved map, a
  camera taken from the map with "Use current view", and which of its layers
  show. "Edit map in Builder" opens a scene's map in a new tab, and layers
  added there appear when you come back. Publish names any map that keeps
  the story from reaching its audience, and Discard draft goes back to the
  published version. If the draft was saved somewhere else since you opened
  it, you can load that version or keep yours with "Overwrite with my
  version". Blocks are numbered per kind, such as "Text block 2" and "Image
  1". (#3483, #3494)
- `geolens apply` manifests accept GeoParquet (`.parquet`) vector sources, as
  upload and `geolens publish` already do, and `geolens scan` lists them.
  (#3501)
- Stories take images. Authors upload a PNG, JPEG or WebP into a chapter as an
  image block with alt text and an optional caption, or as the story's cover,
  which shows on its card, above its title and in its link preview. Save and
  Publish wait until every chapter image has alt text. The server re-encodes
  each upload as WebP at most 2400 px a side without its metadata, and readers
  get only the images the published story uses. Duplicating a story copies its
  images. The API adds `POST /stories/{id}/assets`, `GET
  /stories/{id}/assets/{asset_id}` and `cover_asset_id` on story summaries and
  updates, and chapters now accept `image` blocks. Additive, but a 1.28.0 API
  process refuses image blocks and `cover_asset_id`, so during a rolling
  upgrade they work once every process runs this release. (#3489)
- An image in a chapter can be marked decorative. Uploads keep a card size and
  a link-preview JPEG, which story cards and link previews use. Admins can cap
  story image storage per owner (`max_story_image_mb_per_user`, off by
  default), and a worker job removes image objects no story names.
  (Closes #3487, #3488)
- Stories take button and separator blocks. A button is a link styled as a
  button, with a label, an `http` or `https` address and an option to open a
  new tab, which carries `rel="noopener noreferrer"`. The server refuses any
  other scheme, `javascript:` and `data:` included, with a 422, and a stored
  address that isn't http or https shows its label as plain text. A separator
  is a thin line or a larger gap, announced to assistive technology as a
  separator. Chapters now accept `button` and `separator` blocks. Additive, but
  a 1.28.0 API process refuses both, so during a rolling upgrade they work once
  every process runs this release. (#3519)
- Map dashboards in the viewer. A map with a dashboard shows its widgets in a
  panel to the right of the map or below it, as the author chose, and always
  below on narrow screens. The panel appears on the map page, share links and
  embeds; readers can collapse it, and an embed can open it collapsed with
  `dashboard=collapsed`. Each widget applies its layer's saved filter, or says
  when it can't, and a widget set to follow the map view updates once the map
  stops moving. Widgets on a layer the reader turns off in the legend leave
  the panel. A widget without a title is named from what it shows, such as
  "Count by kind", with its layer name below. (#3484, #3493)
- The Builder can preview a map's Dashboard panel before saving, and the
  share panel can start an embed with the dashboard collapsed. (#3503)
- Dashboard authoring in the Builder. The Dashboard panel adds indicator, bar
  chart, histogram and category selector widgets, picks each one's layer,
  columns and scope, orders them, places the panel and previews each widget
  against the map. A save is held while a widget reads a column its layer
  lacks or isn't numeric, or follows the map view on a layer without geometry.
  A new bar chart or selector starts on a text column with few sampled values
  where the layer has one, rather than a nearly unique one such as a place name.
  (#3484, #3486)
- Readers can open a Map data panel under the map, with a Table of a layer's
  rows next to the List view. Rows follow the layer's filter and the
  dashboard's Picks, can be limited to the map view, and select their feature
  on the map and back. On a phone the panel docks under the map and expands to
  full screen. The Builder's attribute table follows map clicks the same way.
  (#3509, #3527)
- Linked dashboard widgets. Clicking a bar or a histogram bin, or choosing
  values in a category selector, filters that layer on the map and its other
  widgets until the reader clears it. Each filter shows as a chip that clears
  it, and the chips stay while the panel is collapsed. A filter applies on
  top of the layer's saved filter and is never saved. The widget a filter
  came from keeps showing every value, with the pick marked. Bars and bins
  take Enter or Space from the keyboard, widgets on a column the server can't
  filter by don't offer picks, and linking works on share links and in embeds.
  (#3486)
- Maps have a "Readers can open the attribute table" setting, on by default.
  While it's on, an embed token for the map can page its layers' rows through
  `GET /datasets/{id}/rows/`, inside the dataset's tile column allowlist when
  it has one. The rows route also accepts `gid` (one row) and `with_bbox`
  (each row's bounding box), and maps gain `show_attribute_table`. (#3505)
- The Maps page marks a map with a dashboard you can see with a Dashboard
  badge, in the list and grid views. (#3484)
- Stories can be shared with groups, as maps can. In a story's Details, the
  owner picks groups they belong to (an admin can pick any group). A private
  story shared with groups becomes restricted: once published, members of
  those groups can read it, its images included. Only the owner and admins see
  which groups a story is shared with, and a story with groups stays
  restricted when set to private. Publishing, or sharing a published story, is
  refused while a member of those groups can't open one of its maps. The
  refusal names the maps, and when they're all yours it offers "Share my maps",
  which shares them with the same groups first. Deleting a story's last group
  makes it private. The API adds `PUT /stories/{id}/groups/`, `confirm` on
  publish and `groups` on story drafts. (#3499)
- Deleting a map names the stories that use it, so the owner knows which
  chapters will lose their scene before confirming. Stories the owner can't
  read are counted without titles. The API adds `GET /maps/{id}/stories/`.
  (#3477)
- A Text widget for map dashboards: Markdown written in the Builder, shown
  beside the numbers for titles, notes on how to read the charts and source
  credits. It has no layer, so picks, the map view and hiding layers don't
  touch it, and it makes no data request. It renders with the story text
  block's sanitising: raw HTML and images never render, and only `http`,
  `https` and `mailto` links are kept, opened with
  `rel="noopener noreferrer nofollow"`. Its headings start one level below the
  widget's title. The source is capped at 20,000 characters. (#3513)

### Changed

- The SQL sandbox (`POST /api/query/`, the MCP `query` tool, AI chat) allows
  `ST_IsValid`, `ST_GeometryType`, `ST_NPoints`, `ST_AsText`, `ST_MakeEnvelope`,
  `ST_GeomFromText`, `ST_GeomFromGeoJSON`, `geography()`, `geometry()` and the
  `&&` operator, and a refusal names the function. The MCP `query` tool lists
  the allowed spatial functions. (#3502)
- `DashboardConfig` and `DashboardConfigInput` accept `markdown` widgets, which
  take no `layer_id` or `scope` and whose config is `{"text": "..."}` of at
  most 20,000 characters. A 1.28.0 server refuses them on save and keeps
  stored ones out of its responses. Additive. (#3513)
- Story text blocks now keep only `http`, `https` and `mailto` link targets;
  any other link, `irc`, `ircs` and `xmpp` included, reads as its text. (#3513)
- `DashboardConfig` and `DashboardConfigInput` accept `histogram` and
  `category_selector` widgets, whose schemas already existed. A 1.28.0 server
  refuses them on save and keeps stored ones out of its responses. Additive.
- The MCP server returns compact JSON. `search_datasets` returns a fixed set of
  fields per dataset, and `get_map` returns a summary of the map and its layers
  without styling, column info or sample values. (#3500)
- `DashboardConfig` gains `panel`, `right` or `bottom` (default `right`). A
  save may send it; leaving it out keeps the stored panel. GeoLens sends it
  only for a bottom panel, since a 1.28.0 server refuses the key. A 1.28.0
  server reads a stored bottom panel as right and drops it on its next save.
  (#3503)
- Builder map responses carry each column's title, semantic role and value
  labels, as shared map responses already did. `features.geojson` writes
  `timestamptz` values as UTC text, the same text the tiles carry. (#3507)
- `MapSummaryResponse` gains `has_dashboard`, true when the map shows you at
  least one dashboard widget. Additive. (#3484)
- A histogram widget on a whole-number column bins in whole numbers;
  `POST /datasets/{id}/aggregate` returns integer bin edges for integer columns
  whose values are within JavaScript's safe range, marks them with
  `whole_numbers: true`, may return fewer bins than asked for a short range,
  and its last bin can be narrower. (#3503, #3491)
- `SharedLayerResponse` gains `dataset_tile_columns`, the dataset's tile
  attribute allowlist as `MapLayerResponse` already reports it, so share links
  and embeds can tell which columns their tiles carry. Additive. (#3497)
- The story editor saves the draft on its own, two seconds after the last
  edit and when the tab is hidden, and the Save draft button is gone. Blocks
  can move up and down within a chapter, and an image upload keeps going when
  the author switches chapters. (#3498)
- Every feature read writes `timestamptz` values as UTC text, such as
  `2024-03-01T17:00:00+00:00`, whatever the database's `TimeZone`: OGC API
  Features items, `/datasets/{id}/features/` and `/datasets/{id}/features/{gid}`,
  the features that feature writes return, and related-record rows. These
  used the database session's time zone before, so they could disagree with
  tiles and aggregates. On a database set to UTC only two kinds of value
  read differently: a BC value now takes ISO 8601's signed year
  (`-0043-03-15T00:00:00+00:00` instead of `0044-03-15T00:00:00+00:00 BC`),
  and a value past year 9999 reads `infinity`. (#3531)

### Fixed

- `geolens arcgis migrate` now tells apart same-named layers of a service
  that report no layer id, tagging each with its position (`#2`) instead of
  giving two datasets one title. (#3495)
- The Builder and the legend no longer treat interval and point columns as
  numeric, so data-driven styles and heatmap weights no longer offer them.
  (#3490)
- A dashboard widget whose column isn't available to the reader says so
  instead of offering Retry, and a bar chart shows a clipped label in full on
  hover. (#3503)
- Raster tile renders take a slot from their own budget, as vector tiles do,
  so a burst above capacity gets a prompt 429 with `Retry-After` instead of
  queueing behind TiTiler, and the proxy retries only a failure that never
  reached TiTiler. An nginx rate limit on raster tiles answers 429 instead of
  503. (#3481, #3482)
- Dashboard widget legends, data tables, summaries and indicator labels now
  name a column by its attribute title, as the widget headings already do.
  (#3537)
- A dashboard Pick now filters a layer whose saved filter uses MapLibre's
  legacy syntax, Picks on a layer the reader hides step aside until it is shown
  again, and Pick chips use the column's attribute title. (#3507)
- Turning a Builder layer, group or several layers off and back on no longer
  leaves the map marked "Unsaved changes" when it matches the saved map, so
  leaving the page no longer asks for confirmation. (#3465)
- A `PUT /maps/{id}` that adds layers and saves a dashboard naming them in the
  same request now saves instead of refusing the widgets, and a refusal says
  why for each widget in a new `widgets` list (`{id, layer_id, reason}`),
  alongside `widget_ids`. A layer saved with
  its own paint no longer gets the default builder outline, and a fill outline
  follows a string `fill-outline-color` when no builder outline is set, in the
  app and in the exported style alike. The layer `layout` and `style_config`
  descriptions document the `_minzoom`/`_maxzoom` zoom range and the
  `legendLabel`, `colorLabel` and `sizeLabel` keys. (#3504)
- Saving a Builder map again after a save that stored its layers but failed
  on the map's other settings no longer warns that layers changed in another
  session when you had deleted a layer group. (#3474)
- A `bbox` query past the exact-count cap now reports the planner's estimate in
  `numberMatched` instead of the cap. A vector tile whose query times out answers
  503 without `Retry-After` instead of a retryable 429. A view-scope aggregate
  whose limited count probe runs out of time answers `too_wide` (the aggregate
  query itself timing out still answers `query_timeout`), and the verdict is
  cached. (#3510)
- Writing to a column added to a registered table after registration says to
  refresh the dataset. (#3510)
- A layer added or duplicated in the Builder while a save was still running
  is no longer added a second time by the next save, and a layer deleted
  during a save no longer makes the next save warn about changes from another
  session. (#3474)
- When the Builder has to save a map by replacing all of its layers (for
  example behind a proxy that blocks PATCH), a layer added while that save
  ran is now sent again by the next save instead of being lost, and a layer
  deleted while it ran no longer comes back. The Builder also picks up the
  layer ids the server stored, so later saves name the right layers. (#3475)

### Security

- Reads authorized by an embed token now stay inside the dataset's tile column allowlist, as its tiles already do. Datasets without an allowlist are unchanged.
- Python dependencies: joserfc 1.7.7, which authlib uses for OAuth sign-in, for
  CVE-2026-119283 and CVE-2026-119284, and pyasn1 0.6.5, used only through
  google-auth for the Vertex AI provider, for CVE-2026-119194 to
  CVE-2026-119197. (#3506, #3536)

### Upgrade notes

- Migration 0101 drops the four `catalog.datasets.previous_version_*` columns
  that 0088 emptied in 1.27. Neither 1.27 nor 1.28 reads them, so a rolling
  upgrade from 1.28 keeps working. Coming from 1.26, stop at 1.27.1 first, or
  use `scripts/upgrade.sh`, which stops `api` and `worker` before it migrates.
  (#3381, #3445)

## [1.28.0] - 2026-10-29

### Added

- The map builder opens a read-only attribute table for a layer, with the
  layer's filter applied. Clicking a row finds the feature on the map. (#3388)
- ArcGIS Pro can open private datasets through its Server Authentication
  login. Point an OGC API connection at `/api/desktop`, enter any username and
  an API key as the password, and save the login. The route answers `401`
  with a Basic challenge until a working key arrives, then redirects to the
  OGC API landing page at `/api/`. An API key now authenticates as the password
  of an HTTP Basic login on every route, for `GET`, `HEAD` and `OPTIONS` only;
  a Basic login on any other method, a malformed one or one whose password
  isn't a live key is answered `401` with a Basic challenge, so the client
  asks for a new login. Account passwords are never accepted
  this way. Before this release any Basic login was answered `401`, which
  broke every other connection Pro had open to the same server once it had
  sent one. (#3426)
- Stories backend. A story is a draft document of chapters; each chapter can
  hold a scene on a saved map (camera and layer visibility) and Markdown
  blocks. There is no web UI yet, so this release adds only the API.
  Editors save the whole draft against a revision (`PUT /stories/{id}/draft`);
  publishing and discarding each take that revision and answer 409
  `stale_revision` when it is out of date. Publishing checks that every map a
  scene uses reaches the story's audience and otherwise answers 409, naming the
  blocking maps the publisher can read and counting the rest. Every read
  resolves scene maps with the reader's own access, so a map the reader can't
  open drops out of the story, including after a map is narrowed. A story's
  visibility can always be narrowed; widening runs the same reach check.
  A document is capped at 2 MB. `restricted` visibility is refused on input
  until stories can be shared with groups. Migration 0095 adds the
  `catalog.stories` and `catalog.story_maps` tables. New audit actions are
  `story.create`, `story.update`, `story.publish`, `story.delete` and
  `story.duplicate`. The REST changes are listed under Changed. (#3451)
- `geolens arcgis migrate` is listed in `geolens arcgis --help`. With
  `inventory` and `plan` it moves an ArcGIS Online organization or a
  self-hosted ArcGIS portal into GeoLens: hosted layers and tables, CSV,
  GeoJSON, Shapefile and File Geodatabase items, and web maps, with their
  owners, folders and sharing. Items GeoLens can't host are saved as an
  export bundle. Reruns bring migrated items up to date, and `--cutover`
  lists what wouldn't carry over. Attachments aren't imported yet.
- `geolens arcgis migrate` carries ArcGIS sharing over. Private, organization
  and public items become private, internal and public; with
  `restrict_public_visibility` on, a public item whose owner isn't an admin
  becomes internal, and a run that can't read that setting stops. Items shared
  only with groups become `restricted` and are shared with GeoLens groups that
  migrate creates and fills from the members the inventory read, or with an
  existing group named exactly in `group_map.geolens_group`. Members resolve
  through `owner_map`, or to a same-named account whose email matches the
  inventory's; members who don't resolve, or whom GeoLens refused to add, stay
  pending for a rerun. The dry run and the report list the mapping. A rerun
  never overwrites a GeoLens edit when it shares a dataset with a new group.
  `--cutover` now reports under-sharing and pending members, and
  `--accept-under-sharing` accepts them. Plan files gain `restricted` and
  `group_map.geolens_group`, inventory files gain a top-level `groups` list
  with members. (#3450)
- A rerun of `geolens arcgis migrate` follows the plan's sharing. A migrated
  item gains the GeoLens groups its plan entry adds and loses the groups
  `migrate` itself added that the entry drops, while groups shared in GeoLens
  stay. A member `migrate` added to a group it created is removed once they
  leave the ArcGIS group. The state file is now version 4, which older CLIs
  refuse. (#3450, #3457)
- `geolens arcgis migrate` gives each web map it creates the ArcGIS item's
  thumbnail, so migrated maps no longer show a placeholder on the maps page
  until someone opens them in the Builder. A rerun adds one to a migrated map
  that has none and never replaces an existing thumbnail. A thumbnail that
  can't be read or uploaded is noted on the item and never fails it. (#3469)
- `geolens admin users import` creates users from a CSV or an ArcGIS
  inventory. Generated 72-character passwords are shown once, only with
  `--print-passwords`, including after a failure partway through. Rows that
  clash with existing accounts are reported. On an instance with an identity
  provider (OIDC, SAML or an extension) it creates nobody unless
  `--link-by-email` is given, which trusts the CSV's emails as verified.
  `--seed-csv` writes the rows for review. (#3450)
- A dataset's Data table sizes each column to its header and values instead
  of a fixed filter-box width, so more columns fit on screen, and its filter
  row is shorter and set in the body font. (#3429)
- A map can store a dashboard. `dashboard_config` on a map holds up to 50
  widgets of two types, `indicator` and `bar_chart`, each tied to one of the
  map's layers, and readers get only the widgets on layers they can read,
  share links and embed tokens included. There is no dashboard panel in the
  viewer or the Builder yet, and a Builder save leaves a stored dashboard as
  it is. Migration 0096 adds the nullable `catalog.maps.dashboard_config`
  column. (#3461)

### Changed

- `GET /maps/shared/{token}` returns `has_saved_view`, true when the map stores
  a center and zoom. This is an additive REST change. (#3411)
- `GET /datasets/{id}/rows/` takes an optional CQL2-JSON `filter` parameter,
  compiled with the same helpers the OGC items route uses and combined with the
  column filters, sort and keyset paging. A malformed filter or one naming an
  unknown column returns 400. The map builder uses it to open a read-only
  attribute table for a layer, with the layer's filter applied and a clicked
  row found on the map. (#3388)
- `GET /datasets/{id}/rows/` returns `total_kind`: `estimate` for an unfiltered
  request (the table's row estimate, as before), `exact` when a `filter[...]`
  matches 10,000 rows or fewer, and `at_least` when it matches more, in which
  case `approximate_total` is 10,000. The attribute table footer reads "of
  ~4,200 rows", "of 100 rows" or "of 10,000+ rows" to match. The new string is
  in all five locales. (#3396)
- `GET /maps/shared/{token}` includes `semantic_role` on each exposed column
  in `layers[].column_info` that has one. Additive. (#3397)
- The service probe's `LayerInfo` gains a `relationships` list (default
  empty): the service's relationship classes, each with its id, name, related
  layer, cardinality and role. Additive. (#3439)
- The new `/stories` routes are all additive: `GET` and `POST /stories/`,
  `GET` and `PATCH /stories/{id}`, `GET` and `PUT /stories/{id}/draft`,
  `POST /stories/{id}/publish`, `/discard` and `/duplicate`, and `DELETE
  /stories/{id}`. Publish-scoped API keys are refused on every story write.
  Making a story public follows `restrict_public_visibility`. (#3451)
- Importing an ArcGIS feature service layer now stores BigInteger fields as
  `bigint`, DateOnly fields as `date` and TimestampOffset fields as
  `timestamptz`, as a file geodatabase import does. Before, all three were
  stored as `text`. Values above 2^53 stay exact, and a column whose values
  don't convert stays text. The conversion runs on first import, on refresh and
  on re-upload, and the import preview now reports `Date` and `DateTime` for
  DateOnly and TimestampOffset fields. TimeOnly fields stay text, because the
  feature APIs and CQL2 don't support a time type yet. See Upgrade notes for
  datasets imported earlier. (#3444)
- Map popups and the accessible map data panel show years and identifiers
  without digit grouping: a "Year Built" of 1952 no longer reads "1,952", and a
  parcel number reads 30012. Other numbers keep their grouping. A field is
  ungrouped when its attribute metadata marks it `identifier` or `temporal`;
  ingest infers those roles, and an owner can change them. (#3397)
- The admin audit log uses one term per language in the sidebar, the page
  heading and the tab title ("Audit Log" in English, "Audit-Protokoll" in
  German, "Registro de auditoría" in Spanish). (#3409)
- `MapUpdate`, `MapResponse`, `SharedMapResponse` and `DuplicateMapResponse`
  gain `dashboard_config`. Additive; leaving it out of an update keeps the
  stored dashboard. (#3461)
- Map responses (`GET /maps/`, `GET /maps/{id}`, `GET /datasets/{id}/maps/`)
  leave `thumbnail_url`, and `og_image_url` on a map read, null for a reader
  the image routes would answer 404: one who can open the map but not every
  dataset it draws. Lists used to advertise a URL that then failed. (#3468)
- `geolens arcgis migrate` exit codes: a `--cutover` whose every failing check
  was accepted with its `--accept-*` flag exits 0 (it exited 1), and so does
  its `--dry-run`. `--dry-run --username` can now exit 3, when the portal
  refuses the password. (#3467)

### Fixed

- A map with layers and no saved view opened at the world view in the Builder
  and in the shared and embedded viewers. Both now open fitted to the visible
  layers, and opening such a map in the Builder leaves it with no unsaved
  changes. A `center` or `zoom` in a share link still sets the view. Going
  from one map to another inside the Builder now opens the next map the same
  way, at its saved view or fitted to its layers, instead of keeping the
  previous map's view. (#3411)
- Panning or zooming the Builder map with nothing else changed no longer asks
  before you leave the page. Save stays enabled and still stores the new view.
  Any other unsaved edit, with or without a pan, still asks. (#3411)
- A shared map saved at zoom 0 now opens at zoom 0 instead of zoom 2. (#3411)
- A zipped file geodatabase now imports whatever the zip is called. Only zips
  named `*.gdb.zip` or `*_gdb.zip` opened before; any other name, such as an
  ArcGIS Online export or `geolens arcgis migrate` naming the upload after the
  item title, failed with "Unable to preview file". The `.gdb` folder may also
  sit inside another folder or beside other files in the zip. (#3455)
- On a globe map, fitting the view to a single point often left the map where
  it was, and MapLibre logged "Map cannot fit within canvas". Zoom to layer on
  a one-point layer, a shared map's first view of one, the analysis preview
  and a row click in the attribute table now move the map. (#3454)
- The map's coordinate and zoom readout keeps updating during animated camera
  moves such as Zoom to layer. The Ask AI launcher no longer covers the
  dataset page's footer, and a search card whose details wrap no longer starts
  a line with a separator dot. (#3460)
- The dataset Data tab's Previous and Next buttons no longer sit under the
  Ask AI launcher. (#3470)
- A service refresh or file re-upload whose data matches the published
  version publishes nothing: no new version and no kept table copy. The run
  still succeeds, the dataset's refresh time moves, and the Source tab and
  re-upload dialog say the data was unchanged. Repeated `geolens arcgis
  migrate` reruns no longer pile up identical versions. (#3462)
- Choosing a layer in a multi-layer file's re-upload preview keeps the full
  layer list, and `geolens arcgis migrate` reruns of multi-layer files (such
  as zipped file geodatabases) check every layer again instead of reporting
  the item out of date. (#3473)
- A file geodatabase feature class whose rows hold circular arcs now imports.
  Polygon and polyline classes drawn or edited in ArcGIS Pro often have arc
  segments, and every such class failed with `ogr2ogr failed (exit 1)`. Arcs
  are densified to line segments on import. Layers that declare a curved
  geometry type, such as a GeoPackage `CurvePolygon` layer, are stored as
  before. (#3428)
- A file geodatabase upload no longer offers its `__ATTACH` and `__ATTACHREL`
  tables as layers, and no longer imports one of them when it is the first
  table listed. A geodatabase that holds only attachment tables still
  previews one of them. (#3438)
- Changing a dataset's visibility to Public on its Access tab now asks for
  confirmation first, from any current level. The dialog says anonymous users
  will reach the dataset's features through the OGC API, its map tiles, its
  downloads and its catalog record, and that groups it is shared with keep
  their access. Cancelling leaves the visibility as it was. Narrowing a
  dataset, or moving it to Internal or Private, applies without a prompt.
  (#3410)
- A numeric layer filter such as `n == 0` or `n < 3` no longer draws features
  whose value is null. MapLibre read a null as 0, so those rows matched. The
  filter now excludes null and missing values, and so do the table, analysis
  and OGC queries built from it, so they agree with the map. A `!=` filter on
  a numeric column also excludes nulls, as SQL does. Saved filters are
  rewritten when the map opens. (#3440)
- A filtered Data table reported the whole table's row estimate as its total:
  a filter matching 100 of 600 rows read "of ~600", and one matching nothing
  still said "~600". It now counts the matches; see `total_kind` under
  Changed. (#3396)
- A service dataset whose stored source URL ended in `/` was refused as
  `source_changed` on every scheduled refresh, after fetching the whole layer.
  The Source tab also hid "Review and retry" on those blocked runs. A trailing
  slash is now ignored when comparing a service's source. (#3392)
- The ArcGIS service import skipped row-bearing layers whose type was neither
  Feature Layer nor Table, such as an Oriented Imagery Layer, with a "not
  imported" note. Every layer the probe marks importable is imported now.
  (#3399)
- `geolens arcgis migrate` sends the ArcGIS item id and portal address when it
  imports an item, so a migrated dataset links back to its item and shows
  "Open in ArcGIS" on the Source tab. The server has accepted these fields
  since 1.27.0; the CLI never sent them. (#3395)
- A rerun of `geolens arcgis migrate` no longer probes an item's service before
  it retries a step the item still needs. When the state file records that an
  item's import stage finished, the rerun applies the plan's current title and
  visibility to the recorded datasets and goes straight to the item metadata,
  keywords and ownership transfer, so you can retry a failed metadata or
  transfer step while the service is unavailable or refuses the ArcGIS
  credential. A rerun of a non-public item whose import stage finished no
  longer needs an ArcGIS credential either; an item already brought up to
  date still refreshes from the source, and that refresh keeps demanding one.
  A plan whose service URL changed still falls back to the full
  probe and import, and the rerun imports no layer the recorded import didn't.
  (#3389)
- `geolens arcgis migrate` no longer draws web map layers in the default
  blue when their style lives on the service or uses Map Viewer symbols. A
  layer the web map leaves to its source takes the style saved on its layer
  item, or else the service layer's own renderer. The command reads the
  item's style from the portal, and reads a service layer only from the
  hosts it already trusts with the run's token: the organization's own
  service hosts and any named with `--trust-service-host`. CIM symbols, which
  Map Viewer and ArcGIS Pro save, are translated when they use a solid fill,
  a solid outline, a solid line or a single circle marker, so a classed
  layer keeps its class colours. Any other part of such a symbol is listed
  in the loss report. The field names a renderer, label, popup or layer
  filter uses now match the dataset's stored columns, so a field ArcGIS
  spells `REC_Score` reads the `rec_score` column instead of drawing every
  feature transparent; a field the dataset doesn't have is listed in the loss
  report. A renderer that can't be used is now reported as missing its field
  or as having no symbol that could be drawn, instead of "without a field or
  symbols". (#3456)
- `geolens arcgis migrate` run without its state file (lost, or a wrong
  `--state`) no longer imports everything a second time. When GeoLens already
  holds datasets migrated from the plan's items, the dry run and the run exit
  2 and name them; `--start-fresh` runs anyway. A collection whose name and
  prefixed name are both taken stops the run before any import, instead of
  failing each item with HTTP 409 after its layers were imported. A dry run
  that finds both of a group's names taken exits 2, as the run does. (#3458)
- A finished `export_only` item whose plan action changes to an import
  imports on the next rerun, instead of stopping with "nothing to replace".
  `migrate --dry-run --cutover` lists pending group members under
  `unresolved-users`, as the cutover does. (#3459)
- `geolens arcgis migrate` exports keep their file type (`data.csv`,
  `data.pdf`) instead of `data.bin`, and its StoryMap and Dashboard notes
  describe the stories and map dashboards GeoLens now has through its API. A
  dropped connection exits 4 with "Network error" in every command, `geolens
  login` included, instead of a traceback. `plan` and the inventory name
  groups whose members couldn't be read and say how many ids a cut list
  leaves out. (#3466)
- A `geolens arcgis migrate` run whose state recorded export bundles ended
  with `unexpected error: FileNotFoundError` when the `export/` folder next to
  the state file had been removed, after its items had already run. The
  folder is now created again before `export/INDEX.md` is written. (#3472)
- `geolens arcgis migrate --dry-run --username` signs in once, as the run
  does. A dry run shows an item set to `skip` as skipped instead of failed.
  "Brought N up to date" counts only the items it brought up to date, a state
  file from a newer CLI says to upgrade, and a refused empty `owner_map` entry
  names the matching GeoLens account. Members without an account print as one
  counted line, a rerun prints and reports the groups it shared an item with
  or took off it, and the loss report agrees with its counts ("1 field"). Map
  links in an exported `story.md` use the instance's `PUBLIC_APP_URL`. (#3467)
- The migration report lists each ArcGIS relationship class once, with its
  two layers and cardinality, as something GeoLens doesn't import. (#3439)
- The migration report no longer lists a CSV or GeoJSON item that a hosted
  layer supersedes under "Items GeoLens can't host". It appears under "Source
  files published as hosted layers", migrated with its layer. (#3437)
- `geolens arcgis inventory` follows one redirect on the portal's own host
  when it reads a Notebook item's data, so the notebook's dependencies are
  parsed. A redirect to another host is still refused. (#3441)
- A health-alert claim could be lost or overwritten when the cache failed
  during delivery, and a stalled SMTP server could hold the send open past its
  lease. The claim now changes state atomically under a short lease, and the
  SMTP send has a hard total deadline. (#3351)
- On a prebuilt-image install, a token-protected ArcGIS import (an
  organization-shared or private hosted layer) answered 503
  `credential_store_unavailable`, because the install ran without a shared
  cache. `install.sh` now turns on the bundled Valkey service (capped at 256
  MB) and sets `COMPOSE_PROFILES`, `VALKEY_PASSWORD` and `REDIS_URL` in `.env`.
  Values you already set are kept, and a re-run changes nothing. See Upgrade
  notes for installs made earlier. (#3443)

### Security

- Python dependencies: dnspython 2.9.0, for CVE-2026-114605 (a runtime
  dependency), and starlette 1.9.0, which percent-encodes `?`, `#`, `\` and a
  leading `//` in the request path and matches host names case-insensitively.
  (#3447, #3415)

### Upgrade notes

- Migration 0095 adds the stories tables. It only adds tables. (#3451)
- Migration 0096 adds the nullable `catalog.maps.dashboard_config` column. It
  only adds a column. (#3461)
- Datasets imported from an ArcGIS service before this release hold BigInteger,
  DateOnly and TimestampOffset fields as text. Their next refresh is held for
  review once, with the type changes listed; accepting it switches the columns
  to `bigint`, `date` and `timestamptz`. TimeOnly fields stay text. (#3444)
- Installs made before this release don't run the bundled cache. If you
  import or refresh token-protected services, add `cache` to the end of any
  existing `COMPOSE_PROFILES`, plus `VALKEY_PASSWORD=<openssl rand -hex 32>`
  and `REDIS_URL=redis://:<that password>@valkey:6379/0`, to `.env`, then run
  `docker compose up -d`; or re-run `install.sh`. Source builds and installs
  with their own cache set `REDIS_URL` to that cache. `UPGRADING.md` has the
  steps. (#3443)
- Overlay authors: `EXTENSION_API_VERSION` is now 20. `CacheProvider` gains
  required `compare_and_set` and `compare_and_delete` methods, which take a
  token and act only when it matches. A cache extension needs a release that
  implements both. (#3351)
- ArcGIS migration state files written by this release are version 4; an older
  CLI refuses them. Upgrade the CLI before resuming a migration on another
  machine. (#3450, #3457)

## [1.27.1] - 2026-10-24

Upgrade from 1.26 straight to 1.27.1 rather than 1.27.0. An instance already
on 1.27.0 moves to 1.27.1 with no migration.

### Fixed

- During a rolling upgrade from 1.26 to 1.27.0, api and worker processes still
  running 1.26 failed every dataset request and every job they picked up until
  they were replaced, because migration `0088_dataset_kept_versions` dropped
  four `catalog.datasets` columns they read. The migration now empties those
  columns and leaves them in place, so 1.26 processes keep working while the
  upgrade rolls out. A later release drops them. Databases already upgraded to
  1.27.0 have no such columns and need nothing. (#3380)

## [1.27.0] - 2026-10-24

### Added

- Sharing groups. Administrators create groups and manage their members under
  Admin > Groups, or through `/admin/groups/` (list, create, rename, delete,
  and add or remove members; names are unique). Owners and admins can share a
  dataset with groups from its Access tab or with `PUT /datasets/{id}/groups/`,
  and share a map from the builder's Share dialog ("Specific groups") or with
  `PUT /maps/{id}/groups/`. Both routes take `{"group_ids": [...]}`, up to 100,
  and set the full list. An owner can add only groups they belong to (403
  otherwise); an admin can add any group. `GET /groups/mine/` lists the
  caller's groups, and dataset and map detail return `groups` to the owner and
  admins only.
  A private dataset or map shared with a group becomes `restricted`: its owner,
  admins and the groups' members can read it, and a non-member still gets 404.
  A restricted item left with no group becomes private again. Internal and
  public items keep their audience and keep their groups stored. Every surface
  that checks dataset access admits group members, including OGC API, STAC,
  DCAT, search and tiles.
  Changes that would take access away from someone are refused with 422: adding
  a member, reactivating an account or sharing a dataset when a VRT would then
  reach someone who can't read one of its sources, and narrowing, unsharing or
  unpublishing a dataset when an internal, public or restricted map of the
  owner would lose a layer for its audience. The unpublish refusal reads
  `Cannot unpublish: dataset is used in shared maps: <names>` on the metadata
  PATCH and on `PATCH /datasets/{id}/status/` and `/target-status/`.
  Sharing a map with groups that can't read some of its layers answers 409 with
  `detail.code` `layers_hidden_from_groups`; repeat the request with `confirm:
  "share_datasets"` to share those datasets too, or `"map_only"` to share the
  map alone, and the web app asks which. Becoming restricted retires signed
  tile URLs and revokes a map's share link and embed tokens. The map contract
  changes are listed under Changed. (#3306, #3315, #3332, #3337, #3344,
  #3353, #3354, #3355, #3377, #3378)
- API keys can be created with a Publish scope, in Settings > API keys or with
  `scope: "publish"` on `POST /auth/api-keys` and `POST /admin/api-keys`. A
  publish key can read, upload and import, apply manifests, edit dataset
  metadata, create and import maps, and replace an uploaded dataset's data.
  A replacement keeps the data it replaces as a previous version, as a
  reupload in the app does, up to the instance's limit on kept versions.
  It can't update an existing map (`PUT /maps/{id}`; a republish creates a new
  map), delete anything, write features, reach admin or key routes, or replace
  a raster dataset or one bound to a service, STAC item or table, and it acts
  only on its owner's own objects even when the owner is an admin. It can't
  make anything public: a request for `public` visibility is refused even when
  the dataset already is, an update may keep or narrow a dataset's
  visibility but not widen it (a manifest re-apply keeps it), and an
  unpublished public dataset can't be published. Making data public takes a
  signed-in user or a full key. Its refusals are `403` with
  `detail.code == "api_key_scope"`. Downgrading past this release's migration
  needs every publish key revoked first (see `UPGRADING.md`). (#3230)
- A dataset now keeps its last three previous versions instead of one. An
  administrator sets the number under Settings, Storage
  (`previous_versions_kept`, 1 to 50). Lowering it drops the oldest versions at
  each dataset's next replacement or restore. The dataset detail lists them in
  `previous_versions`, newest first, and the version history offers Restore on
  each one. `POST /datasets/{id}/previous-versions/{version_number}/restore`
  restores any of them, and `DELETE
  /datasets/{id}/previous-versions/{version_number}` deletes one. The admin
  stats report their size in `previous_versions_bytes`, and
  `total_storage_bytes` now counts them. Three kept versions can add up to three
  copies of a dataset's size on top of its current one; set the limit to 1 to
  keep the earlier behaviour. (#3281, #3282)
- `POST /datasets/{id}/aggregate/` returns exact summaries of a layer's rows
  for widgets: `count`, `stats` (count, sum, avg, min, max of a numeric
  column), `value_counts`, `histogram` and `group_by`, over the whole layer or
  the current map view (`bbox`), with an optional CQL2-JSON `filter` checked as
  the OGC items `filter` is. Read-only and publish API keys can call it.
  (#3316)
- ArcGIS fields with a coded-value domain keep their labels. A status stored as
  1, 2, 3 reads "Active" and "Retired" in the feature popup and the Data tab.
  Labels sit in `attribute_metadata.value_labels` (the attribute PATCH accepts
  them); a refresh or re-upload follows the source's domains unless the owner
  edited the labels. The Data tab's column filter matches a label as well as
  the stored code, so `filter[column]` on `GET /datasets/{id}/rows/` finds
  rows by the text people see. (#3314, #3357)
- A dataset imported from ArcGIS keeps a link to its portal item. Service
  previews and vector file commits take optional `item_id` and `portal_url`,
  and the Source tab shows an "Open in ArcGIS" link to owners and admins. A
  bad value is dropped and reported in `origin_link_loss`; the import doesn't
  fail on it. (#3305)
- The ArcGIS service probe reports `has_attachments` per layer and table
  (`LayerInfo.has_attachments`, null when unknown). It costs one extra request
  to the service per probe. (#3299)
- `POST /maps/import/arcgis-webmap/` translates an ArcGIS web map into a new
  GeoLens map and returns the map, a loss report with stable codes and the
  layers it could not match. Simple, unique-value, class-breaks and heatmap
  renderers, scale ranges, definition expressions, labels, popups, groups, the
  basemap and the initial view are translated; the rest is listed as losses.
  It needs edit rights on the datasets it names and refuses publish keys and
  `restricted` visibility. (#3303)
- `geolens arcgis migrate <plan>` carries out a migration plan written by
  `geolens arcgis plan`. It runs the plan's items in dependency order, keeps
  progress in `arcgis-migration-state.json` beside the plan (mode 0600) so a
  rerun resumes, and maps ArcGIS owners to GeoLens users. It imports the
  layers and tables of service items (credential options `--token`,
  `--token-stdin`, `--username`, `--password-stdin`, `--allow-insecure-http`
  and `--trust-service-host`), data file items (CSV, GeoJSON, Shapefile and
  File Geodatabase, within the instance's upload limit) and web maps. It
  writes each item's summary, credits, license and organization onto its
  datasets as plain text, files datasets into collections named after the
  ArcGIS folder (`defaults.collection_from`), and saves an export bundle under
  `export/` for items GeoLens can't host, such as dashboards and StoryMaps
  (`--export-cap-mb`, default 200). After each run it writes
  `arcgis-migration-report.md` and `.json`, and failures show under `--quiet`.
  A retry keeps item metadata that someone edited in GeoLens. (#3244, #3253,
  #3258, #3275, #3279, #3280, #3284, #3285, #3320)
- `geolens arcgis migrate --cutover` marks the final run of a migration. It
  refuses while plan items aren't done or up to date, while the plan wasn't
  last merged from a complete `--scope org` inventory read by an organization
  administrator, while a migrated layer has (or may have) attachments, and
  while an item's owner doesn't resolve, unless each loss is accepted with
  `--accept-unfinished-items`, `--accept-incomplete-inventory`,
  `--accept-attachment-loss` or `--accept-unresolved-users`. (#3319)
- A vector dataset's OGC collection document (`GET /collections/{id}`) now has a
  `rel: "tiles"` link to its vector tile template, with `type`
  `application/vnd.mapbox-vector-tile` and `templated: true`. The tile token
  response (`GET /tiles/token/{id}/`) for a vector dataset also returns
  `tile_url_template`, a signed template relative to the API root. (#3241)
- `GET /tiles/clusters/{table_path}/{z}/{x}/{y}.pbf` takes an optional
  `filter` (CQL2-JSON over the dataset's attribute columns). The builder and
  viewer send the layer filter, so cluster bubbles on layers over 5,000 points
  count only the points the filter keeps. A geometry predicate or an unknown
  column answers 400. (#3243)
- A 3D Tiles dataset's page draws the tileset, and a COPC dataset's page draws
  its points. Both load their code on demand from the app's own origin and send
  the access token only to the dataset's own `/api/datasets/{id}/tiles3d/` and
  `/copc/` paths. Tilesets with content types the viewer can't draw keep the
  footprint-only page. (#3239, #3250)
- Ask AI can change how a layer is drawn, such as a heatmap, clusters or arrows,
  with a new `set_render_as` action. `ChatAction` gains `set_render_as` and the
  optional fields `render_as` and `height_column`. Modes the layer's geometry
  doesn't offer are refused. (#3190)
- `POST /jobs/status/` reports the status of up to 100 import jobs in one
  request, with the held refresh run for a replacement under review. Ids that
  don't exist and jobs you may not read both come back as `not_found`. API
  keys limited to read-only can call it. (#3225)
- A request that sends an API key in the `X-Api-Key` header can be read from
  any origin, so a browser app, a desktop app's web view or a notebook can call
  your instance with a pasted key and no `CORS_ALLOWED_ORIGINS` entry. Such a
  response carries `Access-Control-Allow-Origin: *` without
  `Access-Control-Allow-Credentials`, and only on routes that check the key; an
  invalid key's `401` is readable too. Cookies sent with the request are
  ignored. The sign-in, registration and session routes under `/api/auth/`,
  which read no key, refuse a keyed preflight. A
  request that also carries `Authorization`, an embed token, or `?api_key=` or
  `?embed_token=` in the URL keeps the old rule. A keyed answer lists
  `Authorization`, `X-Api-Key` and `X-Embed-Token` in `Vary` alongside
  `Origin`, and a keyed request refused by the rate or body-size limit gets a
  readable `429` or `413`. This changes the CORS contract: a keyed request
  from an origin outside the allowlist used to get no CORS headers at all.
  (#3248)
- Sharing a map (`POST /maps/{id}/share/`) now also returns `share_url_absolute`, a link on
  the public app URL that opens from another machine, and `viewer_url`, the map's page in
  the app. `GET /maps/{id}/share/` returns `viewer_url` too. `share_url` is unchanged.
  (#3246)
- `GET /capabilities/` describes the server for desktop and script clients:
  version, sign-in methods, basemaps, workflow statuses and rate limits, plus
  upload limits and the caller's permissions and API key scope when the request
  carries credentials. (#3219)
- Each column in a dataset's `column_info` now carries `source_name`, the field
  name in the file it was imported from (for example `POP 2020` for the stored
  `pop 2020`). It is `null` for datasets imported before this release and for
  columns that could not be matched. Re-uploading a file fills it in. (#3223)
- The web app serves the license notices for the code it bundles at
  `/third-party-licenses.txt`, linked from the footer as **Third-party licenses**.
  (#3273)
- The site banner accepts `[label](https://example.org/path)`, which renders the
  label as a link. Only `https://` targets become links. (#3231)

### Changed

- Maps have a fourth visibility, `restricted`: a private map shared with one or
  more sharing groups. Older clients reject a visibility value they don't know,
  so for one minor release a map response names `restricted` only to clients
  that send the request header `X-GeoLens-Map-Visibility: restricted`, and
  every map-returning endpoint answers with `Vary: X-GeoLens-Map-Visibility`.
  Other clients read a restricted map as `private`, and their
  `visibility=private` list filter also finds restricted maps. Writing `private`
  to a map that has groups keeps it restricted, so a client that reads it as
  private can't remove its groups by accident; remove them with `PUT
  /maps/{id}/groups/`. The web app, CLI, MCP server and both SDKs send the
  header. In the release after next, every client will see `restricted`. The
  CORS allow-lists carry the header. `PUT /maps/{id}` with `visibility:
  restricted` and no group answers 422. (#3354)
- Map write and management routes (`PUT`, `DELETE` and `PATCH /maps/{id}`,
  layer writes, history, share link, embed tokens, thumbnails and the rest)
  answer 404 instead of 403 for a map the caller can't read, so they no longer
  reveal that it exists. A caller who can read the map but doesn't own it still
  gets 403. A map's `forked_from_name` is sent only to callers who can read the
  source map; others get null and keep `forked_from_id`. Share links stay
  public-only, so the shared view, card and link preview answer 404 for a
  restricted map. (#3354)
- `GET /jobs/{id}`, `POST /jobs/{id}/retry` and `POST /jobs/{id}/cancel`
  answer 404 `Job not found` instead of 403 for another user's job the caller
  may not read or act on, so a job id no longer reveals that the job exists.
  `POST /jobs/status/` already reported such jobs as `not_found`. (#3349)
- Narrowing a dataset, removing one of its groups or unpublishing it is refused
  with 422 when an internal, public or restricted map of the owner would lose
  the layer for its audience. Restricted maps are counted now; internal and
  public maps were before. (#3355, #3378)
- Making a map public, adding a layer to a public map and importing an ArcGIS
  web map as public answer 400 for an unpublished dataset the caller can read,
  as they already did for a private one. `GET /maps/{id}/visibility-check/`
  lists it, and the share dialog asks for the dataset to be made public and
  published. (#3378)
- GeoLens no longer sends a service credential (token, username and password,
  or API key) to a plain `http://` service address. Probe, preview, import,
  re-upload and refresh requests that would do so, STAC requests included,
  answer 422 `credential_over_http`. A scheduled refresh of such a source fails
  with that code where an extension supplies its credential resolver. List intranet hosts without TLS in the new
  `SERVICE_CREDENTIALS_ALLOW_HTTP_HOSTS` setting to keep using them; see
  `UPGRADING.md`. (#3330)
- New API keys start with `glk_` and are 47 characters long, so a pasted key is
  recognisable to secret scanners, and the server redacts a `glk_` value
  wherever it appears in its logs. Keys created earlier keep working. A new
  key's fingerprint shows `glk_` and the next eight characters plus the last
  four. (#3251)
- Map label fonts are bundled with the frontend, so labels on blank and raster
  basemaps no longer fetch glyphs from `tiles.openfreemap.org`. The style JSON
  exported by `GET /maps/{map_id}/style.json` now points `glyphs` at your
  instance's `/fonts/` path, using the public app URL, or the host the request
  reached while that URL is still a loopback default such as
  `http://localhost:8080`. An install that serves the API from its own origin
  needs `PUBLIC_APP_URL` set for exported styles to find the fonts. The
  frontend image grows by 4.1 MB. (#3212)
- `GET /maps/{map_id}/style.json` now writes absolute URLs: vector tile and sprite URLs on
  the public API URL, raster tile URLs on the public app URL. They were root-relative paths
  (`/tiles/...`, `/maps/sprites/...`) that clients outside the app, such as QGIS, could not load.
  Re-importing an exported style is unaffected. (#3247)
- `geolens arcgis plan` run against a directory that already holds a plan now
  merges the new inventory into it instead of refusing. Values you edited
  stay, values you left alone take the new defaults, new portal items are
  added, and items gone from the portal are kept and marked `removed`, which
  `migrate` doesn't run again. Only a complete `--scope org` inventory read by
  an organization administrator marks items removed; any other inventory marks
  missing items `unlisted`, which stay pending and make `migrate` exit 1 until
  a merge lists them again or you set them to `skip`. The inventory now
  records the signed-in account's portal role as `auth.role`. `--force` still
  replaces the plan. Plans now use schema v2, which records each item's
  defaults; `migrate` reads v1 and v2 plans, but a reader that validates
  against the v1 schema rejects a v2 plan. (#3304)
- A rerun of `geolens arcgis migrate` now brings the items it migrated before
  up to date: it refreshes each service item's datasets with the run's ArcGIS
  credential, downloads each data file again and replaces its datasets,
  exports an archive-only item again when the portal changed it, and writes
  the item metadata again. A refresh that stops for review is reported
  with the command that accepts it and is never accepted for you. A dataset
  changed in GeoLens since the last run is reported and left alone, and each
  request carries the data revision the CLI recorded. Private items need an
  ArcGIS credential on every rerun, and the run exits 1 while any migrated
  item isn't up to date. Its state file is now version 2, which an earlier CLI
  refuses to read. (#3319)
- `GET /datasets/{id}` returns `data_revision` to the dataset's owner and
  admins (null for other readers). It counts writes to the dataset's features
  and columns. `POST /datasets/{id}/refresh` (service datasets) and
  `POST /datasets/{id}/reupload/{job_id}/commit` take an optional
  `expected_data_revision`; when it isn't the revision the run compares with,
  the run stops for review with `live_data_changed` instead of publishing. A
  refresh of anything but a service dataset answers 422 when it is set, and it
  can't be combined with `accept_blocked_run_id`. `PATCH /datasets/{id}` and
  `PATCH /maps/{id}` take an optional `expected_updated_at`; when the object's
  `updated_at` differs, nothing is written and the answer is 409 with
  `detail.code` `stale_write`. (#3319)
- With `--unmapped-owner`, an item whose plan owner isn't a GeoLens user yet,
  is inactive or has a role that can't receive it goes to that owner for now
  instead of stopping the run, and a later run hands it over. A name that
  matches no user was refused before. (#3319)
- Import and Register offer Internal between Private and Public, so a dataset
  can be shared with the whole team when it is imported. Private stays the
  default. (#3358)
- The embed legend opens by default when a layer draws colour classes, so
  category colours have a text key. `legend=true|false` still overrides, and the
  legend stays closed in embeds narrower than 500px. (#3300)
- Ask AI builds ramp colours with the style editor's ramps and no longer offers
  Cividis or PuOr, which the editor doesn't have. It no longer applies edits the
  builder ignores, such as `fill-extrusion-*` paint, and refuses a data-driven
  fill on an outline-only polygon, where it used to report them as done. (#3235)
- Feature `PUT`, `PATCH` and `DELETE` answer 404 only for a missing feature. A
  validation error whose text contains "not found", such as an unknown property
  named `not found`, now answers 400 instead of 404. (#3365)

### Deprecated

- `POST /datasets/{id}/previous-version/restore`, `DELETE
  /datasets/{id}/previous-version` and the dataset detail's `previous_version`
  field act on the newest kept version only. They keep working through the next
  minor release; use the `previous-versions` routes and field instead. (#3281)

### Fixed

- Restoring a retained dataset version preserves its columns' source field
  names, including columns dropped or spelled differently in a later upload.
  In-place column edits refresh the live version's snapshot, so renames keep
  their source names and re-added columns do not inherit a removed column's.
  Versions retained before this change still report unknown source names.
  (#3350)
- The api image no longer passes `UVICORN_MAX_REQUESTS` to a single uvicorn
  process, which exited at the limit and took its container down. As in
  `docker-compose.prod.yml`, the limit now applies only with `UVICORN_WORKERS`
  of 2 or more. (#3309)
- The api and worker start behind PgBouncer in transaction mode with
  `DB_USE_EXTERNAL_POOLER=true`. The job queue no longer sends its search path in
  the `options` startup parameter, which PgBouncer rejects; it sets it inside each
  transaction instead. (#3276)
- `PENDING_JOB_TIMEOUT_SECONDS`, `STAGING_ORPHAN_MIN_AGE_SECONDS` and the three
  `ANALYSIS_*` timeout and memory settings set in `.env` now reach the
  containers under both Compose files. They were ignored before. Defaults are
  unchanged. (#3209)
- `/health/ready` on the api and worker uses its own database connection, so an
  exhausted request pool no longer makes every replica unready at once. A log
  level changed in the admin UI reaches every replica within about 30 seconds,
  and a degraded-health alert goes out once per window across replicas. An alert
  that a channel failed to deliver is sent again after 60 seconds. (#3215, #3302)
- Plain-text files such as `llms.txt` are served as UTF-8, so browsers no longer show their
  em dashes and accented names as garbled characters. (#3273)
- OGC API Features `crs` and `bbox-crs` on `/collections/{id}/items`, and `crs` on a
  single feature, now answer 400 for anything but CRS84 (its `http://` and `https://`
  URIs or `[OGC:CRS84]`). They were ignored before, so `crs=EPSG:3857` returned
  CRS84 coordinates without saying so. `filter-crs` accepts the same spellings.
  (#3245)
- Importing world data no longer warns that the source's coordinates are wrong
  when only the poles were trimmed to the Web Mercator limit.
  `MercatorClipDetail` gains `polar_only`. (#3232)
- The backup service keeps the last dump that holds catalog records out of
  retention, so a restart after the database volume was lost no longer prunes
  the day's real dump in favour of an empty one. The marker is
  `/backups/.last-good-dump`. (#3224)
- A PostGIS refresh repair bounds its whole transaction on PostgreSQL 17 and
  later, so a registered table owned by another role isn't kept locked for
  several statement timeouts. (#3240)
- A held-back refresh no longer dates or marks drift on a dataset that was
  rebound to another source while the refresh waited. (#3342)
- A histogram over a range of adjacent doubles returns ordered bin edges.
  (#3327)
- `POST /maps/import` answers with only the layers the caller can read. (#3336)
- Editing a category colour in the map builder no longer resets the layer's catch-all colour to
  grey. A fallback colour set elsewhere, such as in imported style JSON, is kept. (#3249)
- Imported ArcGIS class colours and labels survive the style editor: numeric
  unique-value categories are kept as numbers, the graduated null colour is
  kept as `style_config.nullColor` (including across a colour, radius or width
  switch), and an imported style on an integer coded-value field opens with its
  column and labelled classes. A Single category beyond the double range stays
  text. (#3318, #3345, #3356)
- A new categorical style can start from an integer column. Categorical mode
  lists smallint, integer and bigint columns, matches their numeric codes, and
  shows each class as "Label (code)" when the column has value labels. (#3366)
- Cluster bubbles on layers of up to 5,000 points count only the points the layer
  filter keeps, and arrows on a line layer follow a data-driven line colour.
  (#3222, #3221)
- A server-clustered layer keeps its bubbles when its saved filter can't run on
  the cluster tile route: a literal that doesn't fit a known column's type or
  range, or a property outside the dataset's tile attribute allowlist. The
  bubbles then count all the layer's points, and individual points keep the
  filter. Map layers return the allowlist as `dataset_tile_columns`. (#3352)
- The map data panel says what to do when it stops at 100 features, and links
  each layer to its dataset's Data tab when every dataset in the map is public.
  (#3301)
- Feature popups show YouTube values as ordinary links, because the embed
  was blocked by the content security policy. (#3348)
- Import forms announce their errors to screen readers, and the service URL,
  file URL and token fields are tied to them. A probe of an unrecognised address
  shows a localized message. The Source tab's drift badge reads "Columns changed
  at last refresh", the public map viewer sets the page title to the map name,
  the admin Groups table fits a phone, and the builder's empty-state search says
  "Press Enter to search". (#3358)
- The "Create map with AI" progress label follows the interface language.
  (#3229)
- Three settings fields keep their help text announced while they show an
  error. (#3291)
- The message shown when an account is temporarily locked out of signing in now
  also names API keys as the way back in for scripts and desktop apps. (#3238)
- `geolens arcgis migrate` resumes a multi-layer file without duplicating
  datasets, resumes data file items without a new download, resets an item's
  layer pins when its service changes, reads more shapes of item HTML, adds
  the layer id to titles when layers share a name, and keeps rerun state honest
  for maps, web map layers and a lost refresh answer. (#3274, #3278, #3287,
  #3289, #3292, #3295, #3360)
- Pressing Enter on an image link, or on a link inside a rich-text value, in a
  feature popup opens the link instead of copying the property value. (#3367)
- The builder's layer stack and layer editor show a layer's full name on hover,
  and a category summary next to the name gives up its width first. (#3369)
- `EGRESS.md` lists the call that ArcGIS sign-in makes to the portal a user
  names, and GitHub sign-in's calls to `github.com` and `api.github.com`.
  (#3208, #3364)
- The restore steps in `RUNBOOK.md` stop the backup service before you pick a
  dump. It takes a dump each time it starts and keeps only the newest per day,
  so a restart mid-restore replaced that day's good dump with the broken state.
  (#3208)
- Both Compose files now pass `INGEST_JOBS_RETENTION_DAYS` and `ENV_ONLY_CONFIG`
  from `.env` to the worker, which reads both but never received them. (#3211)
- The small-DEM warning and the terrain tip in map settings no longer suggest
  draping a small DEM over a global one, which a map with one terrain source
  can't do. A showcase "The Matterhorn in 3D" map seeded before its camera was
  framed now opens on the Matterhorn instead of the whole world. (#3210)
- The AI chat logs a warning when it can't read the daily token cap partway
  through a stream. It still fails open there; the cap at the start of each
  request fails closed. (#3233)

### Security

- A GDAL service run that carries a credential is held to its source's scheme,
  host and port, so a redirect can't repeat an ArcGIS query token or a
  service-chosen credential header on another origin. A hop refused for leaving
  the origin gets its own job error. (#3330)
- ArcGIS reads that put the token in the query string (servers below 10.5.1 and
  the 499 and web-tier fallbacks) refuse any cross-origin redirect, even one
  that doesn't repeat the token. A service import whose count read is redirected
  to another origin now fails. A user-supplied URL that already holds
  `?token=` is refused on a cross-origin hop that repeats the token. (#3298)
- Pillow is raised to 13.0.0, which fixes eight CVEs, and certifi to 2026.10.19.
  (#3216)
- The `fflate` copy that loaders.gl pins in the frontend is raised to 0.7.5,
  which fixes an endless loop on a malformed ZIP64 archive. (#3324)

### Upgrade notes

- Migrations 0087 to 0094 run on upgrade. 0087 widens the API key scope check
  for Publish keys. 0088 moves each dataset's one kept previous version onto its
  version row and drops the four `datasets.previous_version_*` columns; its
  downgrade refuses while any dataset keeps more than one version. 0089, 0091,
  0092 and 0093 add the group tables, with tenant columns and policies that
  stay dormant on a single-organization install; 0091 and 0092 refuse to upgrade
  when a group member or grant pairs rows from different tenants. 0090 adds
  `attribute_metadata.value_labels`. 0093 allows `restricted` map visibility; its
  downgrade turns restricted maps private. 0094 adds a nullable
  `dataset_versions.column_info`. (#3230, #3281, #3306, #3314, #3315, #3337,
  #3350, #3354)
- Overlay authors: `EXTENSION_API_VERSION` is now 19. The permission methods
  keep their signatures, but `restricted` now also admits members of a group
  granted on the dataset. An extension that implements the `permission` slot
  needs a release that adds the group branch to `filter_visible`,
  `can_access_dataset` and `record_audience`. An overlay that declares no
  version still loads with a warning and denies group members. (#3315)
- Credentialed requests to `http://` service addresses stop working until the
  host is listed in `SERVICE_CREDENTIALS_ALLOW_HTTP_HOSTS`; deployments outside
  the bundled Compose files must pass the variable to both the api and worker
  containers. (#3330)

## [1.26.0] - 2026-10-18

### Added

- API keys can be created with an expiry from the web app. Both the key
  settings page and the admin user page now offer Never, 30 days, 90 days and
  1 year (the default stays Never), and each key in the list shows when it
  expires. A key past its expiry is marked Expired, because it no longer
  authenticates. The API already accepted `expires_at`, so nothing changes for
  API callers. (#3101)
- `POST /datasets/{dataset_id}/features/` also takes a GeoJSON
  FeatureCollection of up to 1,000 features and inserts them in one
  transaction. Either every feature is written or none is. A feature refused
  while writing gets the status a single create would, with `detail.code`
  `feature_refused` and `detail.index` naming it; one the schema refuses is
  named by its position under `features` in the 422. The 201 response is a
  FeatureCollection of the stored features in request order, each as a single
  create returns it, with `table_id` and `tile_cache_version` on the
  collection too. The batch rolls the tile cache once and writes one
  `feature.bulk_insert` audit entry. `Idempotency-Key` is refused with a
  FeatureCollection. A single Feature body gets the same request and response
  as before. In the generated SDKs the create call now takes
  `FeatureCreate | FeatureCollectionCreate` and returns a union of the two 201
  shapes, so TypeScript callers that read `id` from the result narrow it
  first. (#3106)
- The dataset page's Data tab can delete rows. When the table is editable,
  each row has a checkbox and the header selects the whole page; a Delete
  action asks for confirmation, stating the count, and deletes the selected
  rows in one request. There is no undo. Rows without a geometry, which the map
  can't select, can be deleted this way. The selection covers one page and
  clears when the page, sort or filter changes, or when the dataset's table is
  replaced. A table dataset without geometry stays read-only in the Data tab,
  since feature writes refuse it. (#3148)
- `POST /datasets/{dataset_id}/features/delete/` deletes up to 1,000 features
  by gid, sent as `{"gids": [...]}` with JSON integers, in one transaction.
  Either every listed feature is deleted or none is: a gid that doesn't exist
  gets a 404 with `detail.code` `feature_not_found` and the missing ids in
  `detail.gids`. It takes the checks and the optional `table_id` that a single
  `DELETE /datasets/{dataset_id}/features/{gid}` takes, so a stale `table_id`
  gets the same 409 `dataset_replaced`. It answers 200 with `deleted` and
  `tile_cache_version`, rolls the tile cache once and writes one
  `feature.bulk_delete` audit entry. A `dataset_write` key may call it on its
  own dataset; an append-only key can't. `GET /datasets/{dataset_id}/rows/`
  now returns the `table_id` its rows were read from. (#3148)
- `POST /datasets/{dataset_id}/features/dry-run/` checks a feature create
  without writing it, so an integration can verify a webhook destination
  without leaving a test feature behind. It takes the body the create route
  takes and runs every check that route runs, including write access, the
  dataset editing switch and the database's own column casts and constraints.
  A body the create would refuse is refused with the same status and body. A
  deferred constraint is checked too: a create that breaks one fails with a
  500 at commit, and the dry run answers 400. A body that passes gets 200 with
  the Feature, or a FeatureCollection of them, as it would be stored, without
  an `id`. The request stores no feature and leaves the catalog entry, the
  tile cache and the audit log as they were. Dry runs are available for
  datasets stored in an ordinary table that is not a partition, with no
  enabled user trigger or rule on INSERT, no CHECK constraint or outgoing
  foreign key, row security off, no expression or partial index, no generated
  column, the heap access method and built-in or extension index access
  methods, only built-in or extension column types with no user-defined cast
  to JSON, and no index operator class with a volatile function outside an
  installed extension, since those could run code a rollback can't undo. Any
  other dataset is refused with 409. The insert still runs column defaults,
  type input functions and index support functions, volatile defaults
  included, so a dry run can consume sequence values and stored ids may have
  gaps. A `dataset_write` key may dry-run its own dataset, as it may write it.
  The create route and its SDK methods are unchanged; the SDKs gain a separate
  dry-run method. (#3123)
- The Create Dataset dialog offers a Timestamp column type. It creates the
  same `timestamp with time zone` column as adding a timestamp column to an
  existing dataset, and `POST /datasets/create/` now accepts `timestamp` as a
  column type. (#3104)
- Dataset write keys: an API key bound to one dataset that can read and write
  that dataset's features and nothing else, so a webhook that edits a dataset
  no longer needs a key with its owner's full access. The key's feature writes
  go through even when the "Enable Dataset Editing" setting is off for the
  site; editing in the UI, full-access keys and signed-in callers still follow
  that setting. Editors mint, list and revoke these keys on the dataset's
  Access tab, or through `POST /datasets/{dataset_id}/api-keys`,
  `GET /datasets/{dataset_id}/api-keys` and
  `DELETE /datasets/{dataset_id}/api-keys/{key_id}`. The dataset's owner and
  admins see and can revoke every key bound to it; a key's creator can always
  revoke their own. A dataset write key must expire within 365 days and acts
  as the user who minted it, so it stops writing when that user loses edit
  rights on the dataset. Off that dataset's feature routes it is answered
  exactly as an invalid key. It can send a FeatureCollection to the create
  route like any other caller. Feature insert, bulk insert, update, replace
  and delete audit events made with any API key now record `api_key_id`. API
  key listings, including `/auth/api-keys/` and `/admin/api-keys/`, gain
  `dataset_id`, `scope` can now read `dataset_write`, and the key lists in
  Settings and on the admin user page mark these keys "One dataset". Migration 0084 adds
  `api_keys.dataset_id`; its downgrade refuses while an active dataset write
  key exists. (#3112)
- A feature dataset can keep only its last N days of rows, judged by one of
  its date or timestamp columns. Set it under Structure > Retention, or with
  `PUT /datasets/{id}/retention/`. An hourly worker run deletes older rows in
  batches, so a large backlog can take several runs. Each batch commits with
  the feature count and tile version updated and a `dataset.retention_prune`
  audit row of its count. A run that deleted rows then recomputes the
  extent, and a run cut short before that is finished by the next one. Rows
  with no value in the column are kept, and a timestamp without time zone is
  read as UTC. Retention is off by default. Saving a setting that would
  delete rows right away first shows how many and asks to confirm. While
  retention reads a column, the schema editor and the column routes refuse to
  rename, retype or remove it, or to give another column its name, with a 409
  `retention_column_in_use`; turn retention off or move it first.
  (#3110, #3150)
- Append-only dataset keys, for an integration that only adds features, such
  as a webhook posting device positions. Tick "Add features only" when
  creating a key on the dataset's Access tab, or send
  `"scope": "dataset_append"` to `POST /datasets/{dataset_id}/api-keys`. The
  key authenticates only `POST /datasets/{dataset_id}/features/` (with or
  without the trailing slash) on its dataset, for one feature or a
  FeatureCollection. Every other route,
  including the dataset's feature reads, exports, dry runs, updates and
  deletes, answers it as an invalid key, so a leaked key can't read the
  dataset back or rewrite it. Otherwise it follows the dataset write key's
  rules: it expires within 365 days, acts as the user who minted it and
  writes while dataset editing is off. Its creates, and their repeats, answer
  with each feature's `id`, a null `geometry`, empty `properties`, and null
  `table_id` and `tile_cache_version`, since a stored row can hold defaults
  and values the key didn't send. An `Idempotency-Key` sent with an
  append-only key only matches creates made with that same key, and a repeat
  through it applies nothing. A repeat whose feature was deleted or whose
  dataset's data was replaced gets 409 `feature_gone` without a tile version,
  and doesn't roll the tile cache. The create
  request gains an optional `scope` (`dataset_write`, the default, or
  `dataset_append`), `scope` in key listings can read `dataset_append`, and
  the key lists mark these keys "Add only" or "One dataset, add only".
  Migration 0086 widens the scope checks; its downgrade refuses while an
  active append-only key exists. (#3144)
- `GET /datasets/{dataset_id}/rows/` takes `sort` (a column name) and `order`
  (`asc` or `desc`) and sorts every row of the dataset, not only the loaded
  page. NULLs come last in both directions, ties break on `gid`, and `after`
  and `next_cursor` keep their meaning with or without a sort. A column the
  endpoint can't sort by answers 400 and an invalid `order` answers 422. The
  response gains `sortable_columns`, the columns that endpoint accepts for
  `sort`: integer, numeric, floating point, character, text, date, time,
  timestamp, interval, boolean, uuid, inet, cidr and bytea columns. A sort on
  a column with no index scans the table for every page. A sorted page
  continues after the cursor row's current value, so an edit to that row
  between two page loads can repeat or skip rows, and a page after a deleted
  cursor row is empty. The Data tab's column headers now sort through this
  parameter and offer a sort button only for the columns listed. Both SDKs
  gain the two parameters and the new response field. (#3143)
- The dataset page header has a Download menu with the dataset's export
  formats (CSV only for a table), next to the existing "Download COG" for
  rasters. (#3142)

### Fixed

- `Idempotency-Key` on a feature create accepts any visible ASCII character
  (`!` to `~`), up to 128 characters, instead of only letters, digits and
  `._:-`. Timestamps with `+00:00`, base64 values and the quoted form of the
  IETF draft no longer get a 422. The key is still compared exactly as sent.
  (#3116)
- Deleting a feature so that no remaining row has a geometry now clears the
  dataset's stored extent, even when rows without a geometry remain. The
  extent used to keep the deleted features' bounds, so spatial search and
  published bounds still matched them. (#3110)
- The dataset page header shows catalog status and visibility in one badge,
  such as "Catalog: Published · Private", so a published dataset that only
  some people can see no longer reads as public. (#3102)
- The dataset page no longer scrolls sideways on a phone-width screen. A long
  table name in the header and the URL in the "Connect with" code block now
  truncate, and their copy buttons stay visible. (#3108)
- A dataset made with Create Dataset accepts dates in feature writes. It
  stored its column types in upper case (`DATE`), which the write path didn't
  recognise, so `POST /datasets/{id}/features/` with a date value got a 400.
  (#3104)
- The Create Dataset dialog fits short windows. The title, column list and Add
  Column button scroll while the Cancel and Create Dataset buttons stay in view,
  and Add Column scrolls the new row into view and focuses its name field.
  (#3115)
- Closing the Create Dataset dialog with Escape, an outside click, the close
  button or the new Cancel button asks before throwing away what you entered.
  An empty form and a successful create still close straight away. (#3104)
- The documented `CSP_SCRIPT_SRC_EXTRA` value for Cloudflare Web Analytics is
  the host, `https://static.cloudflareinsights.com`. The 1.25.0 notes gave the
  file URL `https://static.cloudflareinsights.com/beacon.min.js`, but
  Cloudflare loads a versioned path under it, which a CSP source naming one
  file doesn't match, so the browser blocked the beacon and logged a CSP error
  on every page. Installs that set the file URL should switch to the host.
  (#3094)
- GeoParquet exports keep answering byte ranges with `206` after the cached
  export expires, as long as the data hasn't changed. A cached export is
  reused for a minute, and a ranged request that arrived after that and
  rebuilt it used to get the whole file back, so DuckDB `read_parquet` fell
  back to downloading the whole file instead of the footer and the columns a
  query names. A HEAD after the cache expires also reports the export's
  length and ETag again, without building it, when the stored copy is the
  only version that URL has served, since DuckDB reads ranges only after a
  HEAD gives it a length. GeoParquet exports now read rows in `gid` order, so
  unchanged data always produces the same file. (#3103)
- This applies only where the export's bytes can't change without its cache
  key changing: a GeoParquet export, with no `where` filter, of a table
  GeoLens owns. A registered PostGIS table can change outside GeoLens, a
  filter such as `event_date = 'today'` can select different rows as time
  passes, and the other formats are written by ogr2ogr, which reads rows in
  storage order. Those exports behave as before: a rebuild answers a range
  with the whole file, and a HEAD after the cache expires reports no length.
  A request whose `If-Range` names the current ETag still gets its range, and
  upgrading GeoLens starts every export cache afresh. (#3103)
- When the export cache can't store a build, the download it sends instead
  carries `Accept-Ranges: none` and no ETag, so clients don't try to resume
  it. (#3103)

- The Data tab scrolls in one box. The table used to sit inside two scroll
  boxes, so rows went blank past about the 25th when a page was scrolled to
  its end, the header scrolled away and the horizontal scrollbar sat below
  the visible area, out of reach on a table with many columns. The header
  stays pinned, and headers show the column name with a short type and the
  full type on hover. (#3143)
- `GET /datasets/{dataset_id}/rows/` answered 500 for a dataset with a `bit`
  or `bit varying` column, or a `bytea` value that isn't valid UTF-8. `bit`
  values now come back as text such as `"1010"`. `bytea` values come back as
  `\x` hex strings, the form the features API uses. A `bytea` value that
  happened to be valid UTF-8 used to come back decoded as text, so clients
  that read it that way need to decode the hex. (#3143)
- The dataset page header keeps its actions on one row beside the title when
  there is room, including with the chat panel open, and "Used in maps" shows
  full titles. Signed-out visitors no longer see "This section is
  read-only". "Re-Upload" reads "Re-upload". (#3142)
- The dataset map preview draws no extent outline for a dataset that spans
  the whole world, where it showed as vertical lines on each copy of the
  world. On a map 640px wide or less the attribution starts folded; it still
  includes the MapLibre credit. (#3142)
- The Metadata tab uses real plurals instead of "issue(s)", "warning(s)",
  "map(s)" and "attribute(s)", lists validation issues once instead of three
  times, shows "Not set" for an empty Update Frequency or Sensitivity, and
  shows the chosen Theme Categories as chips. The attribute-description
  warning counted too few attributes: it skipped any attribute with no
  semantic role, and now counts them. (#3142)
- The Source tab hides Last checked, Health, Freshness, Drift and the
  scheduled-sync card for a dataset with no remote source, such as an upload
  or a dataset drawn in the app. (#3142)
- The Access tab lists "Who can access this dataset" first and shows each
  download as one compact row. The separate "Download another format" picker
  is gone, and its DuckDB snippet sits under the GeoParquet row. A download
  saves under the dataset's name with the real extension, so a shapefile
  saves as `<title>.zip` instead of `Shapefile Download.shp`. (#3142)
- The Spanish admin status banner said "Todos los sistemas operativos" ("all
  operating systems") when every service was healthy. It now says "Todos los
  sistemas funcionan correctamente". (#3109)
- `scripts/seed-showcase.py` builds the Restless Earth map on a fresh
  install. Binding its earthquakes dataset to the USGS service ended with
  "Review the detected changes before publication", because the seed didn't
  echo the preview's `review_fingerprint`. It does now for that service
  re-bind. File replacements still wait for review. (#3099)
- The dataset page's Similar datasets list leaves out weak matches.
  `GET /datasets/{id}/related/` returns only neighbours with a similarity of
  0.5 or more, where it returned 0.3 or more. The response shape is
  unchanged. (#3147)
- On the Overview tab, Similar datasets and Used in maps moved from the
  sidebar to a full-width row below the summary and fields, so a long
  sidebar no longer leaves an empty band under the main column. (#3147)

### Security

- Anonymous raster tile and tile token requests can no longer tell a private
  dataset from one that doesn't exist. `GET /tiles/token/{dataset_id}/`
  answers 404 "Dataset not found" for a non-public dataset, where it answered
  401 "Authentication required", and `POST /tiles/tokens/` reports that id
  with the same "Dataset not found" error. Raster tiles answer 404 without
  signature parameters and 403 "Invalid or expired signature" with signature
  parameters that don't authorize, alike for a private raster, an unpublished
  one, a dataset that isn't a raster and an id that doesn't exist. An invalid
  embed token answers 403 for an id that doesn't exist too. A signed-in
  caller who can't read a dataset that isn't a raster, or has no image, gets
  the same 404 "Dataset not found" as for a missing id, where the raster route
  said "Not a raster dataset" or "No raster asset". A credential that doesn't
  resolve still answers 401. A tile signature with non-ASCII characters is
  refused like any other invalid signature on the vector, cluster and raster
  routes, where it failed with 500 for a dataset that exists. The raster tile
  route now documents its 403 response, so generated clients parse it. (#3105)
- A VRT's extent covers only the member rasters the requester can read.
  Every surface that showed or matched a VRT by its stored extent spanned all
  of its members, which showed where a member hidden from the requester lies,
  although the VRT's member list already left that member out. Dataset detail
  and lists, search, OGC API Records items and collection metadata, STAC
  items and collections, DCAT, DCAT-US and GeoDCAT-AP records and feeds,
  collection extents and map layers' `dataset_extent_bbox` now report the
  extent of the readable members, or none when no member is readable. For
  such a VRT, the raster block's `width`, `height` and `size_bytes` are null
  and OGC API Records and STAC items leave out `proj:shape`, since the
  full-mosaic size spans every member; resolution stays.
  Spatial filters (`bbox` and `geometry` in search, `bbox` and `intersects` in
  STAC, and CQL2 spatial predicates in OGC API Records) match a VRT by that
  same extent, so a box drawn only around a hidden member no longer finds it.
  A VRT with no readable member matches as an empty geometry, under `NOT` as
  well, and `geometry IS NULL` holds for it. Admins, and anyone who can read
  every member, see the full extent and size. A tile token for a VRT whose
  tiles are refused, because a member is no longer visible to everyone who
  can see the VRT, carries no `bounds`, with or without a stored raster
  asset. The AI assistant's dataset search, generated map
  viewports and metadata prompts leave VRT extents out. (#3107)
- A CQL2 filter on OGC API Records that uses the `geometry` queryable outside
  a spatial predicate or `IS NULL` (for example `geometry = POINT(1 2)`,
  `IN`, `BETWEEN` or `LIKE`) answers 400 "Invalid CQL2 expression" instead of
  comparing stored coordinates. (#3107)

### Upgrade notes

- Migrations 0084, 0085 and 0086 run on upgrade. 0084 adds nullable
  `api_keys.dataset_id`, 0085 adds three columns for dataset retention to
  `catalog.datasets` (nothing is deleted until a retention setting is saved),
  and 0086 widens the API key scope checks. All three are additive and none
  needs a backfill. 0085 gives up after 5 seconds waiting for its table lock
  rather than queueing behind other writes, so re-run the upgrade if it
  reports a lock timeout. The downgrades of 0084 and 0086 refuse while an
  active dataset write or append-only key exists. (#3112, #3110, #3144)
- `GET /datasets/{dataset_id}/rows/` returns `bytea` values as `\x` hex
  strings. A client that read a UTF-8 `bytea` value as text must decode the
  hex. (#3143)
- Anonymous requests for a non-public raster tile or tile token answer 404
  instead of 401. A client that read that 401 as a cue to sign in needs
  another signal, such as the dataset's own 404. Requests carrying an expired
  or invalid credential still answer 401. (#3105)
- Overlay authors: `EXTENSION_API_VERSION` is now 18. `ProcessingPort` gained
  the required `vrts_beyond_member_audience`, which the tile-token endpoints
  call once for all the mosaics they mint. (#3107)

## [1.25.1] - 2026-10-16

1.25.1 is the first release with API and worker container images for the
changes listed under 1.25.0. The 1.25.0 release published its Python and
TypeScript packages and its frontend and backup images, but the release scan
stopped its API and worker images. The packages in 1.25.1 match 1.25.0 apart
from the version number. Read the 1.25.0 upgrade notes when you move from
1.24.x.

### Fixed

- The release image scan follows the repository's Trivy ignore policy, which
  now accepts the GCP service-account secret rule inside the Anthropic SDK
  package only. Docstrings there show the example
  `{"type": "service_account"}`, which the rule matched in the API and worker
  images. The files hold no key material. (#3090)

## [1.25.0] - 2026-10-16

### Added

- `OPENAI_API_STYLE` picks the API the OpenAI-compatible provider uses:
  `chat_completions` (the default, which most compatible servers and
  gateways speak) or `responses`. Some OpenAI models, such as gpt-6.1-sol on
  Azure OpenAI, call function tools only through the Responses API. With
  `responses`, the tool loop, streamed chat and AI metadata drafts all run on
  `/v1/responses`, with nothing stored server side (`store` is false) and
  reasoning carried between rounds as encrypted content. Nothing runs from a
  reply that stopped early on either API: a truncated reply no longer applies
  a half-finished tool call, map spec or SQL statement, and map generation
  refuses it instead. A model that needs the Responses API but is configured
  for Chat Completions now fails with a message that names this setting, and
  the chat panels and the AI map dialog show a translated "ask an
  administrator to choose a different model" notice in all five locales.
  (#3077, #3057)
- `OPENAI_REASONING_EFFORT` sets the reasoning effort sent with OpenAI chat
  requests. A model that doesn't recognise it gets the request without it.
  (#3057)
- Claude can run on Microsoft Foundry, Amazon Bedrock and Google Vertex AI,
  or through a gateway. `ANTHROPIC_PLATFORM` takes `anthropic` (the default),
  `foundry`, `bedrock` or `vertex`; `ANTHROPIC_BASE_URL` points the default
  platform at a gateway that speaks the Messages API. Foundry reads
  `ANTHROPIC_FOUNDRY_API_KEY` and `ANTHROPIC_FOUNDRY_RESOURCE`. Bedrock reads
  `ANTHROPIC_BEDROCK_AWS_REGION` and then `ANTHROPIC_BEDROCK_API_KEY`, an
  `ANTHROPIC_BEDROCK_AWS_ACCESS_KEY_ID` and `_SECRET_ACCESS_KEY` pair, or the
  AWS default credential chain. Bedrock does not use the plain `AWS_*` names,
  because the S3 storage settings export those for GDAL; the default chain is
  refused while storage uses a static `S3_ACCESS_KEY_ID`. Vertex reads
  `CLOUD_ML_REGION`, `ANTHROPIC_VERTEX_PROJECT_ID` and Application Default
  Credentials (`GOOGLE_APPLICATION_CREDENTIALS`). A cloud platform with its
  settings counts as configured without `ANTHROPIC_API_KEY`. `LLM_MODEL` must
  then be the platform's own model ID, and the light model falls back to it;
  `LLM_MODEL_LIGHT` overrides the light model on any platform. Claude clients
  no longer follow redirects, so a gateway can't bounce the API key to
  another origin. `GET /admin/ai/api-key-status` gains the required
  `anthropic_platform` field, and `anthropic_configured` follows the selected
  platform. The new destinations are listed in `EGRESS.md`. (#3058)
- Dataset views are written to the audit log once per user and dataset every
  15 minutes instead of on every page load. This applies before any audit
  sink runs, so a SIEM sink receives the collapsed stream too. The new
  `audit_retention_days` setting (Settings > General) deletes audit rows
  older than that many days; the minimum is 90 and the field warns below 365.
  It is unset by default, which keeps every row. The worker prunes at start
  and then every six hours in batches of 5,000, under each tenant's context
  when a deployment hosts several tenants, and each batch writes an
  `audit.prune` event with its count and cutoff. Pruning doesn't archive, so
  export first if you need the rows. (#2981)
- Password sign-in is limited per account as well as per address. After 10
  failed sign-ins within an hour, `POST /auth/login` answers 429 with
  `Retry-After` and `detail.code` `login_throttled` for clients the account
  doesn't know, even with the right password. A browser that has signed in to
  the account before carries an HttpOnly `geolens_device_*` cookie (180 days,
  at most five per browser, cookie auth mode only) and keeps its own budget.
  Existing and unknown usernames get the same count, status and timing, and
  bearer tokens, API keys and refresh keep working. Each throttle writes one
  `user.login.throttled` audit row per window. To let an admin back in from a
  new browser, run `docker compose exec api /app/.venv/bin/python -m
  scripts.trust_login_device <username>` (with `--tenant <tenant id>` when
  the deployment hosts several tenants), which prints a single-use link, valid
  for 10 minutes, to a `/login/trust` confirmation page. Migration
  `0082_login_throttle` adds the two small tables behind it. (#2987)
- `POST /auth/change-password/` allows 10 failed current-password checks per
  account per hour and then answers 429 with `Retry-After` and
  `detail.code` `password_change_throttled`, even for a correct password. The
  budget is separate from sign-in, so failed sign-ins can't block a password
  change or the reverse. (#2990)
- `VALKEY_PASSWORD` protects the bundled Valkey in `docker-compose.prod.yml`.
  When it is set, Valkey requires it, the healthcheck authenticates, and the
  password stays off the process list. Put the same value in `REDIS_URL`
  (`redis://:<password>@valkey:6379/0`) and recreate valkey, api and worker
  together. The password may use letters, digits and `. _ ~ -` only, and
  Valkey refuses to start on anything else. Unset, nothing changes. (#3015)
- `CSP_SCRIPT_SRC_EXTRA` adds script sources to the frontend's
  Content-Security-Policy (see Changed). The entrypoint refuses to start if
  the value contains characters outside a source list. (#2979)
- Links to a public map shared in Slack, Teams, Discord, social posts and
  other chat tools show that map's own title, description and image instead
  of the generic site card. nginx sends known link-preview crawlers on
  `/maps/<id>` to `GET /maps/{id}/link-preview`, which is not in the OpenAPI
  schema. Crawlers are anonymous, so private, internal and missing maps all
  get the normal site card. Absolute URLs need `PUBLIC_APP_URL`. (#3053)
- The Add datasets panel on a collection lists the datasets you can add as
  soon as it opens, newest first, 20 at a time with Load more. The search box
  filters the list, each row has a labelled checkbox, and one button adds
  every checked dataset in batches of 100, keeping any that fail selected.
  The old 10-result cap is gone. (#3069)
- The viewer legend explains a server cluster layer's circles with a "Points
  per cluster" row that lists each colour and its range. (#3034)
- The nginx access log ends with `rt=` (request time) and `urt=` (upstream
  response time), so slow requests can be found at the edge. `/robots.txt` is
  a real file (`User-agent: *`, `Allow: /`) instead of the app shell. (#3022)
- The Python SDK's `GeolensClient` passes keyword options through to the
  generated client, such as `timeout=httpx.Timeout(30)`, `verify_ssl`,
  `headers` and `httpx_args`, and keeps them when `set_bearer_token` or
  `set_api_key` swaps the credential. Requests still have no timeout unless
  you set one. Both SDK READMEs gain install and error-handling sections; the
  TypeScript package is ESM only. (#3088)
- The frontend runs knip in CI as an unused-exports gate, and the exports it
  found are removed. Run `npm run knip` from `frontend/`. (#3079, #2943)

### Changed

- `OPENAI_MODEL` can now name current OpenAI models. Chat, SQL generation,
  metadata drafts and the admin probe used to fail with a 400 on models that
  reject `max_tokens`, reject any temperature but the default, or accept
  function tools only with `reasoning_effort: "none"`. A 400 that names one
  of those parameters now makes one adjusted retry per parameter, and the
  working shape is remembered in memory per base URL and model. The admin
  probe asks for 16 tokens instead of 1, because several current models
  reject a 1-token limit and were flagged as broken. `SSEErrorEvent` gains an
  optional `code`. (#3057)
- The default Claude models are now `claude-sonnet-5-5` for `LLM_MODEL`
  (was `claude-sonnet-5`) and `claude-haiku-5-5` for the light model (was
  `claude-haiku-4-5-20251001`). An install that sets `LLM_MODEL` keeps its
  value. (#3058)
- AI metadata drafts only state what the metadata supports. The summary
  prompt asks for what the features are, their attributes and the geographic
  scope from the extent, and gives a time period only when date fields or
  sample values show one. It names no publisher or audience the metadata
  doesn't state, and a single sentence on likely uses must end with
  "(inferred)". The keyword prompt follows the same rule and no longer
  invents a year. Claude metadata requests use structured outputs, falling
  back to the previous request on models and platforms that reject them.
  Sonnet 5.5, Opus 5.5 and Fable 5.1 reject the forced tool choice the old
  request used, so every draft on those models failed with a 400. (#3080)
- The frontend `Content-Security-Policy` no longer allows
  `https://static.cloudflareinsights.com`. `script-src` is `'self'
  'wasm-unsafe-eval'` unless `CSP_SCRIPT_SRC_EXTRA` adds more, and the CSP
  gains `form-action 'self'`. A Cloudflare-proxied install that uses Web
  Analytics sets `CSP_SCRIPT_SRC_EXTRA=https://static.cloudflareinsights.com`.
  `/env-config.js` and the raster tile location send the frame, content-type
  and referrer headers again, and proxied `/api/` responses no longer carry
  `X-Content-Type-Options` and `Referrer-Policy` twice. (#2979, #2933, #3041)
- A dataset owner can narrow their dataset's visibility while other users'
  public or internal maps use it. The refusal now covers only shared maps the
  owner created. Another user's map loses the layer, and nobody's map or
  token is rewritten. Public map thumbnails and social images are served with
  `public, no-cache` and an ETag, so a narrowing takes effect on the next
  request, and a matching `If-None-Match` gets a 304. (#2985)
- Backup retention counts days and weeks, not run counts.
  `BACKUP_RETENTION_DAILY` keeps the newest dump of each of that many most
  recent days that have a backup, and `BACKUP_RETENTION_WEEKLY` keeps the
  newest weekly dump of each of that many ISO weeks. Restarting the backup
  container no longer pushes whole days out of the window. A weekly entry is
  a hard link to the daily dump, so it takes no extra space, with a copy as
  the fallback when the filesystem refuses links. The backup healthcheck also
  checks `/backups/.last-offsite-success` when that file exists. (#3024)
- A re-upload or refresh replaces the dataset only if the person who started
  it can still write the dataset when it publishes. Otherwise the job ends
  `failed` with `write_access_revoked`, and the live data and the previous
  version stay as they were. The re-upload commit can answer 403 or 404 after
  the run is reserved, with nothing queued. (#3043)
- Dataset and map writes check the caller again after taking the row lock,
  so a caller who lost write access during the request no longer gets the
  write through. This covers metadata edits, feature and layer writes,
  deletes, ownership transfers, role changes and deactivation, share and
  embed token create, update and revoke, relationship create and delete,
  source-health updates, forced validation refresh, VRT regeneration and
  source changes, and manifest admission. Those writes can now answer 403 or
  404 from the lock step, and 409 when the map, collection or catalog rows
  stay held past the 2 second bound. Two relationship creates in opposite
  directions queue instead of deadlocking. (#3038, #3068)
- An uncached vector or cluster tile render waits up to 2 seconds for a free
  slot before answering 429 (with `Retry-After: 2`), where it used to answer
  at once. At most `2 * TILE_POOL_MAX_SIZE` requests wait; more are rejected
  immediately. A cold map with many layers no longer sheds its own tiles.
  (#3023)
- The global rate limit checks Valkey or Redis asynchronously, in a plain
  ASGI layer that replaces slowapi's middleware, instead of a blocking round
  trip on the event loop for every request. Limits, keys, exemptions, the
  in-memory fallback and the outage log lines are unchanged, and the old and
  new paths increment the same key, so a rolling deploy shares one bucket. A
  coroutine 429 handler is now awaited. Three more middlewares run as plain
  ASGI. (#3081)
- Search facets select their candidate datasets once instead of five times.
  Migration `0083_list_order_indexes` adds `ix_ingest_jobs_created_at_id`
  (`created_at DESC, id`) for the admin job list and widens
  `idx_records_created_at_desc` to `(created_at DESC, id DESC)` for the
  dataset list and DCAT feed. On 200,000 seeded jobs the admin job list drops
  from about 100 to 3 ms. The index build locks writes to those two tables
  while it runs. (#3075)
- The DCAT, DCAT-US and GeoDCAT-AP feeds build off the event loop, anonymous
  feed responses and the STAC landing page and collection list are cached for
  30 seconds, and export conversions (ogr2ogr and GeoParquet) are limited to
  four per process, answering 429 with `Retry-After` when full. A new public
  dataset appears in the feeds within 30 seconds. (#2946)
- Requests hold fewer pooled database connections. Search enrichment runs its
  two lookups one after the other on the request's session, so one search no
  longer takes three connections, and a failure there now returns an error
  instead of a silently emptier result. Map generation, chats, SQL
  generation, metadata drafts and semantic search release the connection
  while they wait on an AI or embedding provider. When a deployment hosts
  several tenants, a successful Host lookup is cached for 30 seconds. (#2948)
- Writing a single feature no longer scans the whole Redis keyspace to purge
  tiles. The tile cache key carries the dataset's tile cache version, which
  each write bumps. The in-memory tile cache (no `REDIS_URL`) is bounded to
  256 MB and the general in-memory cache to 64 MB, where both were bounded by
  entry count. (#2944)
- The map builder keeps tile tokens while the layer set changes, so removing
  a layer syncs at once. Dataset sync status polls every 10 seconds only
  while a run is going and every 60 seconds otherwise, and the first page
  load downloads the route's code while the session refresh runs. (#2941,
  #3071)
- The admin overview "Storage Used" adds raster, point cloud, 3D Tiles and
  other stored asset bytes to the vector table sizes, so an instance with
  gigabytes of COGs no longer reports a few megabytes. The description of
  `total_storage_bytes` changes with it. (#3017)
- `PATCH /datasets/{id}/target-status/` and `PATCH /datasets/{id}/status/`
  enforce the "Require metadata before publishing" setting when a dataset
  enters `published`, answering 422 `Cannot publish: <field>: <message>` as
  the metadata PATCH does. They set `published_at`, which datasets published
  this way never had. Datasets that are already published are not revalidated.
  (#2992)
- A rate-limited VRT dataset search says to try again shortly instead of
  "No matching datasets", and a map that is missing or not readable shows
  "Map not found" at once, without a retry. (#2978, #3016)
- Docker images and operations: the api and worker healthchecks run Python
  with `-B`, and the dev frontend healthcheck fails when the builder modules
  don't load (see Fixed). Compose files write `no-new-privileges=true`, and
  `db/postgresql.conf` turns on `log_lock_waits` and `track_io_timing`. The
  bundled Valkey image moves from 8.1.10 to 9.1.2, Titiler from 2.2.1 to
  2.4.0 (GDAL 3.12.4) and Azurite to 3.37.0. A dev `valkey_data` volume
  written by 8.1 loads under 9.1, but going back may not read a 9.x
  snapshot; it holds cache data only. (#3019, #3082, #3021, #3011, #3008)
- `scripts/upgrade.sh`, `scripts/lib/common.sh` and
  `scripts/check-demo-config.sh` accept a colon-separated `COMPOSE_FILE`, such
  as `docker-compose.prod.yml:backup-offsite-override.yml`. An install with
  overrides listed after the prod file is now treated as prebuilt, and the
  rollback hints carry every `-f`. (#3020)
- Dependencies: `anthropic` 1.15.0 (with the `vertex` extra), `openai` 3.29.0
  and `httpx2` 2.13.1 become direct requirements, and the `authlib` floor is
  1.8.0, which runs the OAuth client on httpx2 and is past CVE-2026-44681.
  httpx2 verifies TLS against the operating system trust store, where httpx
  used the certifi bundle. A private CA that was added only to certifi, for a
  self-hosted OpenAI-compatible endpoint or an identity provider, needs to be
  in the system store or `SSL_CERT_FILE`. The OAuth login client keeps its
  SSRF destination checks on httpx2. `structlog` 26, `python-slugify` 9,
  `redis` 8.1 and `pyarrow` majors come with this release. Every Redis client
  still speaks RESP2, so stores without `HELLO` keep working; add
  `?protocol=3` to `REDIS_URL` to opt into RESP3. The async Valkey clients now
  stop after a 5 s connect timeout instead of waiting on the OS.
  `geolens-mcp` requires `mcp>=2.3.0,<3`; its tool names, argument schemas
  and error messages are unchanged. (#3014,
  #3013, #3012)
- Settings > Permissions says what the export permission covers. (#2980)
- `RUNBOOK.md` creates the runtime database role without putting its password
  on the command line. (#3042)

### Fixed

- A float32 or float64 raster that is left on the default stretch already
  stretched over its data range. Signed integer rasters (`int8`, `int16`,
  `int32`) now do too, instead of rescaling from 0 to the type's maximum,
  which clipped negative values to black. Unsigned, multi-band and DEM
  rasters are unchanged. The first tile of a large raster waits on the
  statistics lookup. Percentile and stddev stretch bounds are percent-encoded
  at full precision, so a bound such as `1e+20` no longer reaches Titiler as
  `1e 20` and a narrow range no longer collapses to `0,0`. (#3028, #2926)
- Saving a map changes only what the caller can see. A full-replacement
  `PUT /maps/{id}` keeps stored layers whose dataset the caller can't read
  and a terrain binding to a DEM they can't read, and a layer reorder keeps
  hidden layers in place. Kept layers count toward the layer limit. `PUT` and
  `PATCH /maps/{id}/layers` responses leave unreadable layers and the hidden
  DEM's id out, as `GET` does. (#3045, #3036)
- Making a map public, or adding a layer to a public map, counts only the
  non-public datasets the caller can read. A layer on a dataset its owner can
  no longer read used to block publishing with a 400 that named the dataset.
  (#3051)
- Popups on a shared map that exposes a private dataset through an embed
  token or API key show attribute titles instead of humanized column names.
  `GET /maps/shared/{token}` adds an optional `title` to `column_info`
  entries that have one. (#3061)
- Datasets made by buffer, clip, intersect, dissolve and the other analysis
  operations get a quicklook, so their catalog card has a thumbnail and
  `GET /datasets/{id}/quicklook` no longer answers 404. The job watcher
  refreshes search once the thumbnail lands. (#3031)
- The re-upload service preview refuses ArcGIS group, raster and annotation
  layers with the 422 `unsupported_layer_type` the import preview gives,
  instead of going on to a GDAL preview. (#3030)
- A VRT's source count, which counts only members the viewer can read, is
  left out of the search card, dataset overview and stats bar when it is 0,
  instead of showing "0 sources" for a mosaic that renders. (#3027)
- Admin tables no longer jump back to page one when a search box's debounce
  settles untouched after you page forward. (#3048)
- The scheduled sync dialog stays inside the viewport and scrolls at 200%
  zoom. (#3062)
- `geolens arcgis inventory` renews a password-minted token when the portal
  rejects it with 498 or 499, so a large organization no longer stops partway
  with a partial report after an hour, and `--read-all-item-data` scans item
  data that is a JSON array. The scrubber masks only the secret in a URL
  parameter such as `?api-key=...&layer=2`, and no longer masks prose that
  starts with `Basic`, `Token` or `Digest`. (#3060, #3026)
- GeoParquet import keeps M values: ZM files land in a `GeometryZM` column
  instead of losing M. Record CQL2 `created` and `updated` literals such as
  `DATE('2026-03-10')` read as UTC, so the day no longer moves on a server
  with a non-UTC session time zone. (#3064)
- The api and worker containers' memory working set no longer climbs by
  about 10 MB an hour. The healthcheck was trying to write bytecode on a
  read-only filesystem every 10 seconds. (#3019)
- The dev frontend healthcheck fails when the builder modules don't load,
  such as stale `node_modules` or a missing `maplibre-gl`, where it used to
  pass on Vite's HTML shell. `frontend/scripts/dev-readiness.mjs` runs it.
  (#3082)
- The showcase seed carries the summaries, attribution and layer names that
  were corrected by hand on the demo, so a forced reseed no longer rebuilds
  them in their old state. (#3032)
- The restore round-trip CI job waits for the real Postgres server, not the
  init server that is about to shut down. (#3010)
- The AI chat can color points by a boolean column. It used to report the
  change while MapLibre rejected the paint ("Branch labels must be numbers or
  strings") and the layer kept its color; a boolean column is now matched on
  its "true" and "false" text. The layer style editor offers boolean columns
  for categorical styling the same way, and opening it no longer resets such
  a style to flat gray. (#3083)
- The builder shows "Basemap connection issue" only when a basemap source
  fails. A rejected style expression, a failing data layer or a terrain
  source used to raise it. (#3085)
- Map history reads "Changed visibility to public" instead of "Changed
  visibility to MapVisibility.public". (#3084)
- Import progress says "Importing 1 file" for a single file, in all five
  locales. (#3086)
- "Add AI metadata" on the import completion card opens the dataset's
  Metadata tab, where the AI drafting buttons are, instead of the dataset
  overview. (#3086)
- The copy button in the API key dialog has an accessible name, and the
  dialog says "will not be shown again" once. (#3086)
- Map popups keep a dark card in dark mode. They showed light text on a white
  card. (thanks @tofunori, #3066)

### Security

- Anonymous vector and cluster tile requests can no longer tell a private
  table from one that doesn't exist. Without signature parameters both answer
  404; with signature parameters that don't authorize, both answer 403
  "Invalid or expired signature". The "Signature required for non-public
  tiles" and "Scope mismatch" details are gone. Expired signatures still
  answer 403, so maps re-mint their tile URLs as before. (#3087)
- Table registration needs an administrator. `GET /ingest/discover/`,
  `POST /ingest/register/` and `POST /ingest/register/bulk/` require the
  `manage_settings` capability (`manage_tenants` when the deployment hosts
  several tenants)
  and answer 403 to anyone else, where `upload` was enough. The Register
  Table tab shows only to those users. Bulk registration takes at most 100
  tables per request (422 above that) and registers four at a time.
  (#2947)
- Bounded and validated inputs: the ArcGIS probe counts features for at most
  the first 100 layers under one shared deadline, and a malformed service
  document no longer fails the probe with a 500. Service previews refuse a
  layer name that starts with `-` (422). SVG icon uploads drop elements and
  attributes outside the SVG namespaces and refuse a root that isn't an SVG
  element. Presigned uploads answer 422 `filename_control_characters` for
  control characters in a filename. (#2947)
- An embed token serves a dataset only while the token's creator can read it,
  checked on every request: tiles, `features.geojson`, terrain, tile tokens
  (403 for the dataset) and the shared-map view (the layer is left out). It
  used to check once, when the token was minted. (#2988)
- VRT mosaics stay within their members' visibility. Create and add-source
  answer 422 when the VRT would reach people who can't read a member someone
  else owns, a visibility or publication change that widens it answers 422,
  and regeneration and both build tasks check the members again. Members the
  VRT's owner also owns are exempt, so existing public mosaics over their
  owner's private sources keep serving. Narrowing a VRT is always allowed.
  (#2950)
- Saving a map refuses a terrain DEM the caller can't read. `POST /maps/` and
  `PUT /maps/{id}` answer 403 "Cannot access the terrain dataset" before
  anything is written, and `POST /maps/import` drops that binding and imports
  the rest. A missing DEM is treated the same way. (#3052)
- `GET /maps/{id}` returns `notes` only to the map's owner or an admin;
  everyone else, including anonymous visitors to a public map, gets `null`,
  and a fork copies the notes only for the source's owner. Registration takes
  the same time whether or not a name is taken. `POST /auth/api-keys/` and
  `POST /admin/api-keys/` need a signed-in session and answer 403 to a
  request that presents an API key. A user-bound download token stops
  working after sign out everywhere or a password change. A saved search's
  `params` is capped at 64 KiB (422) and each user keeps at most 100 saved
  searches (409 for a new name past the cap). (#2949)
- The share viewer ignores `?api_key=` in the page URL, and
  `/maps/<id>?add_dataset=` no longer adds a layer when opened directly
  ("Add to map" and "Open in builder" pass the dataset in router state), API
  helpers percent-encode ids
  in request paths, and the login page checks its return path as the other
  sign-in paths do. (#2942)
- The per-account sign-in and current-password throttles described under
  Added also close online guessing against a single account from many
  addresses. (#2987, #2990)

### Upgrade notes

- Migrations 0082 (two login throttle tables) and 0083 run on upgrade. 0083
  builds one index and widens another on `ingest_jobs` and `records`, and
  writes to those tables wait while it runs. (#2987, #3075)
- `BACKUP_RETENTION_DAILY` and `BACKUP_RETENTION_WEEKLY` now count days and
  ISO weeks, not dumps. Check both values. (#3024)
- The default CSP no longer allows `https://static.cloudflareinsights.com`.
  Cloudflare Web Analytics users set
  `CSP_SCRIPT_SRC_EXTRA=https://static.cloudflareinsights.com`. (#2979)
- Outbound TLS from the AI providers and the OAuth client checks the
  operating system trust store instead of certifi. Add a private CA to the
  system store or point `SSL_CERT_FILE` at it. (#3014)
- Only administrators can discover and register database tables. Accounts
  with only `upload` now get 403. (#2947)
- After 10 failed sign-ins in an hour an account answers 429 to browsers it
  doesn't know. Shared service accounts should use API keys.
  `python -m scripts.trust_login_device <username>` lets an admin back in from
  a new browser. (#2987)
- Installs that don't set `LLM_MODEL` move to `claude-sonnet-5-5` and
  `claude-haiku-5-5`. (#3058)
- If you set `VALKEY_PASSWORD`, put the same password in `REDIS_URL` and
  recreate valkey, api and worker together. (#3015)
- Set `PUBLIC_APP_URL` for per-map link previews. (#3053)
- Unsigned anonymous requests for a non-public vector tile answer 404 instead
  of 403. (#3087)

### Internal

- `AGENTS.md` records the product commitments and the review rules, CI skips
  the push re-run of a commit the merge queue already tested, workflows set
  `persist-credentials: false` and job timeouts, and Dependabot gains
  security, minor and patch groups and coverage for `mcp/`. (#2996, #2995,
  #2994)
- Dependency refreshes without a changed requirement: backend lockfile pins,
  frontend runtime and tooling packages, GitHub Actions and the Node base
  image. (#2983, #3006, #2984, #3007, #3046, #2982)
- Test-only and cleanup changes: the publish manifest v2 contract schema and
  examples under `backend/tests/fixtures/`, SDK round-trip, PNG and
  timezone tests with a TypeScript SDK CI step, frontend alias-to-generated
  type refactors, dead code removal and flake fixes. (#3029, #3064, #3062,
  #3078, #3076, #3074, #3072, #3070, #3073, #2927, #3049, #3005, #2989, #2993,
  #2952, #3033, #2945, #2943)

## [1.24.0] - 2026-10-11

### Added

- Admins can transfer a dataset or a map to another user. `PATCH /datasets/{id}`
  accepts `owner_id`, and the new `PATCH /maps/{id}` takes `owner_id` as its
  only field. The new owner must be an active user whose role can create that
  kind of object (`upload` for datasets, `edit_metadata` for maps), so viewers
  can't receive either; an unknown, inactive or under-permissioned user, or
  `null`, answers 422 and nothing changes. The current owner and other editors
  get 403. Each transfer writes one `dataset.transfer_owner` or
  `map.transfer_owner` audit row with the previous and new owner, and the
  dataset change history shows "Owner changed". Transferring to the current
  owner is a no-op. A dataset transfer answers 409 `dataset_busy` while a
  refresh, re-upload or VRT regeneration is pending or running, and rolls the
  publication version, so signed tile URLs minted before it stop validating.
  A map transfer answers 422, listing the dataset ids, when the new owner
  can't read every dataset the map uses. Ownership is `created_by`, so the
  write gates, private visibility, provenance and quota usage move with it;
  grants, collections, existing embed and share tokens, API keys and job
  history stay as they are. There is no admin UI for transfers yet, and a
  transfer doesn't check the new owner's storage quota. (#2895)
- ArcGIS imports use each field's alias as the attribute title and its
  description as the attribute description, so `POP_2020` shows as
  "Population (2020 census)" when the service says so. An alias that only
  repeats the field name is ignored. Imports that skip the preview step,
  such as bulk and CLI imports, keep humanized titles. (#2899)
- Map popups label each row with the attribute's title from the dataset's
  attribute metadata, falling back to the humanized property key. (#2901)
- The ArcGIS service probe reports each layer's ArcGIS type
  (`source_layer_type`), its `parent_layer_id` and whether it is
  `importable`. The preview answers Group, Raster, Annotation, Topology and
  Utility Network layers with 422 `unsupported_layer_type` instead of making
  an empty dataset, and the service import form and the Re-Upload dialog show
  those layers disabled with the reason. (#2890)
- `EMAIL_VERIFICATION_REQUIRED`, `PASSWORD_LOGIN_ENABLED`, `LOGIN_RATE_LIMIT`
  (1 to 1000) and `ALLOWED_EMAIL_DOMAINS` (comma-separated) set those auth
  settings from the environment, with the previous defaults, and both compose
  files pass them to the api service. An invalid value stops boot with a line
  naming the variable. With `ENV_ONLY_CONFIG=true` the Auth tab shows them as
  env-managed. (#2892)
- `geolens arcgis inventory` writes schema version 2. Each item gains its
  descriptive metadata (snippet, description, tags, access and license text,
  extent, thumbnail path, spatial reference), its folder, its owner's name and
  email, and the groups it is shared with; `--no-groups` skips the group
  reads. With `-o`, each web map's and app's configuration is saved under
  `webmaps/` and `apps/` with mode 0600, after every credential-like key and
  string is masked. StoryMap, Hub, Notebook and Web Scene items are now read.
  A hosted view records its source service, a hosted layer the file it was
  published from and a survey form its results service, and every dependency
  says whether it is `external` to the organization. `--read-all-item-data`
  scans the remaining items for item references. A script that reads only an
  item's `id`, `type`, `title` and `class` keeps working, but a reader that
  validates against the v1 schema rejects a v2 report and needs updating.
  (#2888, #2904)
- `geolens arcgis plan <arcgis-inventory.json>` turns an inventory into an
  editable migration plan, `arcgis-migration-plan.json`. It reads only the
  inventory and contacts nothing. Each item gets a default action
  (`import_layers`, `import_file`, `import_map` or `export_only`), a target
  visibility, collection, groups, title and tags, and the items it depends
  on. The plan lists every owner, group and basemap for you to map to
  GeoLens users, collections and basemaps. Running it twice writes the same
  file, and it stops rather than overwrite a plan you edited unless you pass
  `--force`. The CLI README documents the inventory, the saved configuration
  files and the plan format. (#2910)
- The OpenAPI descriptions of a map layer's `style_config` and
  `label_config` list the keys the server accepts, and a test pins that
  vocabulary for desktop GIS plugins that publish maps. (#2905)

### Changed

- A re-upload or refresh keeps the title and description of an attribute
  nobody has edited. Before, it reset both to their defaults. (#2899)
- The review step of a service import is headed "Service preview". Its layer
  rows show the geometry and feature count, and repeat the layer name only
  when it differs from the title. Changing the service address to another
  origin now says that it reset the chosen authentication. On a dataset's
  Source tab the service URL row reads "Source URL (credentials removed)",
  and a PostGIS or STAC dataset whose health was never checked says the next
  refresh checks it. (#2886, #2887, #2894, #2903)

### Fixed

- Token refresh is limited to 30 a minute per session instead of 30 a minute
  per client address, with 300 a minute per address as a ceiling. Many people
  behind one office proxy no longer run out of budget together and land on a
  page that looks signed in without access. A refresh with a missing or
  invalid token still counts against the address. When a page load can't
  restore the session for a transient reason, a toast says so and offers
  "Try again". (#2891)
- With `ENV_ONLY_CONFIG=true` the Auth tab lets admins add, edit and delete
  SSO providers, which the API already allowed. While its settings cache is
  cold, the login rate limit uses `LOGIN_RATE_LIMIT` instead of a fixed 5 a
  minute. Nothing warms that cache in env-only mode, so an environment value
  was never enforced there. (#2892)
- The sign-in page shows "Need access? Contact a GeoLens administrator." only
  while sign-up is closed. (#2869)
- The maintenance commands in `RUNBOOK.md` and the scripts' usage text call
  `/app/.venv/bin/python` instead of `uv run`, which fails in the read-only
  production api container. (#2889)
- A float32 or float64 raster left on the default stretch now stretches over
  its data range, read from band statistics. It used to be rescaled from 0 to
  1, so an elevation raster such as ETOPO drew in black and white. Integer
  rasters render as before. A failed statistics lookup is retried
  after a minute instead of being kept, and a tile drawn without statistics,
  including a percentile or stddev stretch that fell back, is no longer stored
  by shared caches. Tiles cached before the upgrade keep their old look until
  they expire. (#2916)
- A DEM's preview on its dataset page draws as hillshade, as it does in the
  map builder, instead of showing its terrain-RGB tiles as a coloured image.
  (#2917)
- `/search?q=` links keep their query when they redirect to the home page.
  On a phone, the service import form keeps the service URL and its Clear
  button inside their cards. (#2918)
- Distinct values for a date, time or timestamp column come back as text in
  the form vector tiles use, instead of failing with a 500 error. (#2924)

## [1.23.1] - 2026-10-10

### Added

- `docker-compose.prod.yml` bundles an opt-in cache. Start it with
  `--profile cache` (or `COMPOSE_PROFILES=cache`) and set
  `REDIS_URL=redis://valkey:6379/0` so token-protected service imports, shared
  rate limits and tile content versions work on a single host. The valkey
  service now restarts with the host, takes a `VALKEY_MEM_LIMIT` (default
  256m) with a lower `VALKEY_MAXMEMORY` that evicts the soonest-expiring keys
  first, keeps nothing on disk and no longer publishes port 6379 on the host. The `cloud-dev`
  profile still starts it. An install that ran the old prod `valkey` service
  keeps its `<project>_valkey_data` volume, which may hold a snapshot with
  service credentials: remove the old container with
  `docker compose --profile cache rm -sf valkey`, then the volume with
  `docker volume rm <project>_valkey_data`. If you already upgraded, start the
  cache again afterwards with `docker compose --profile cache up -d valkey`.

### Fixed

- Sample values for a `timestamptz` column now use the same UTC text that
  vector tiles write (`2024-03-01T17:00:00+00:00`), so a category picked from
  the samples matches the features. Existing datasets keep their stored samples
  until their metadata is next refreshed.
- Single sign-on links an identity to an existing account by email only when
  that account is active and its own address is verified. A sign-in that
  resolves to an account that is pending, suspended or deactivated is refused
  with `error=account_inactive` before any session or sign-in code is issued,
  and it is recorded as `oauth.login.failure`. SAML reports the same refusal
  as `saml_failed`. An address an admin enters counts as verified, so the
  documented flow where an admin creates the account and the person's first
  sign-in links to it keeps working. Migration `0081` marks existing local
  accounts with an email and no self-registration record as verified. An
  account that signed up itself and was approved without verifying its
  address no longer links by email: the owner can verify the address, or an
  admin can set it. The sign-in page shows a specific message for each new
  error code. The sign-in code's lifetime is documented as two minutes, which
  is what it always was. (#2859, #2862)
- A password sign-up that activates through the email link now gets a role
  instead of none. The new auth setting `registration_default_role` (`viewer`
  by default, or `editor` or `admin`) sets it. `/auth/register` answers 403
  while password login is off, answers 422 for a sign-up without an email while
  an email-domain allowlist is set, and reads the registration switches
  without the cache. `/auth/config` reports `allow_signup=false` while
  password login is off. Creating or renaming a provider onto a slug another
  provider uses answers 409 instead of 500, and a provider's `default_role` and
  group role mapping values must be `viewer`, `editor` or `admin`. A user in
  several mapped groups gets the most privileged mapped role instead of the
  one the identity provider listed first. Providers already stored keep
  working until edited. (#2860)
- Admin > Settings > Auth describes what each setting does: new SSO accounts
  and email-verified password sign-ups are active right away, and approval
  applies to the rest. It adds a "Default role for new sign-ups" control and
  warns when sign-up is on with a public provider and no domain allowlist.
  Saving a sign-up default role or provider default role of admin, enabling
  sign-ups or widening the domain allowlist while a path grants admin, or
  saving a group mapped to admin asks for confirmation, as does resetting the
  domain list, email verification or password login. The register page shows
  its closed state while password login is off, and the provider dialog keeps
  the slug when editing and shows the server's error text. (#2861)

## [1.23.0] - 2026-10-09

### Added

- Builder analysis runs on what each layer shows. The panel sends the layer's
  filter with the preview and materialize requests, and the API applies it to
  the source layer and to the mask or join layer, so a buffer on a layer
  filtered down to 6 points makes 6 buffers. The request fields `filter`,
  `mask_filter` and `join_filter` take CQL2-JSON, are checked against the
  layer's live columns, and an invalid one answers 422. A filter the server
  can't apply the way the map does shows the panel's "analysis can't apply"
  message instead. The output's lineage records the source filter. (#2822,
  #2838)
- The History section of a dataset's Metadata tab has a Restore button on the
  version whose data GeoLens kept. It asks you to type the dataset name, then
  queues the restore described in 1.22.0. (#2812)
- `POST /services/stac/asset-sizes` looks up the size of the selected STAC
  assets whose catalog omits `file:size`, and the import review step shows
  them instead of "Size unavailable". The probe uses the same checked HTTP
  client as the other service imports. (#2698)
- A manifest apply that would queue a replacement already held for review
  reports `action: "blocked"` with the held job id, dataset id, `run_id` and
  `review_reasons`, and queues nothing. `geolens apply` counts blocked
  entries in its summary and prints a RUN ID column. (#2823)
- A service re-upload from the Re-Upload dialog gets the same review as a
  file replacement: the column diff, an empty result and the geometry
  contract. The service preview returns `review_reasons` and
  `review_fingerprint`, and a commit without the matching fingerprint ends
  `blocked` with `review_required`. (#2820)
- A replacement or refresh whose dataset received feature edits while it ran
  is held for review with the new reason `live_data_changed` instead of
  discarding the edits. A service re-upload from the dialog has no review
  step, so it fails with `live_data_changed` and leaves the live data alone.
  (#2745)
- Admin Jobs lists a held replacement as awaiting review rather than failed.
  The job list returns `review_state`, `status=awaiting_review` filters the
  waiting jobs, and the failed-jobs badge no longer counts them. (#2749)
- `POST /admin/backfill-embeddings/` takes `all_tenants`. When a deployment
  hosts several tenants and the settings page regenerates embeddings after a
  width or model change, it queues a run for every registered tenant, not
  only the caller's. The flag needs `manage_tenants` in that case. (#2816)
- Job status gains `quicklook_pending`, and OGC record properties gain
  `quicklook_version`. The Re-Upload dialog keeps polling until a redrawn
  quicklook lands, and search results refetch the image when its version
  changes. (#2680, #2757)
- Workflow transition refusals return a structured 422 `detail` with `code`,
  `message`, `current_stage`, `requested_stage` and `allowed_stages`, and the
  dataset page names the refused step and what is still open. (#2827, #2748)
- A relationship that points at a join column that no longer exists is
  marked `broken` in the relationship list, the dataset page shows a
  "Broken" badge with a hint to delete or recreate it, and the related-records
  read answers 409 `relationship_column_missing` instead of 503. If the
  column was dropped directly in the database, the first read confirms it
  against the live table and updates the stored column list. (#2817, #2837)
- The `geolens` CLI `scan` lists a GeoJSON or GeoPackage that shares a name
  with a shapefile, and treats `x.tif.aux.xml` as a sidecar of `x.tif`.
  (#2719)

### Changed

- Importing, re-uploading or refreshing a token-protected service now requires
  `REDIS_URL` to point at a Valkey or Redis instance that the API and the
  worker share. Without one, the import and re-upload doors answer 503
  `credential_store_unavailable` the way the refresh door already did, instead
  of sending the token to the worker in the job's queue arguments. The API
  logs `credential_store_not_configured` at startup when `REDIS_URL` is unset.
  Imports, re-uploads and refreshes that carry no token are unaffected.
  (#2818)
- Titiler now reads remote (STAC by-reference) rasters through an internal
  API route that checks every connection and redirect and serves only
  GeoTIFF or COG bytes, instead of fetching the remote URL itself. Titiler
  must be able to reach the API at `REMOTE_RASTER_RELAY_BASE_URL`, which
  defaults to `http://api:8000` and needs no change under either Compose
  file; set it for other deployments. Remote VRT assets and assets that are
  not GeoTIFF or COG are refused at STAC import, a remote raster can no
  longer be a VRT member, and a mosaic that names a remote member answers
  409 until it is rebuilt from managed rasters. (#2771)
- The browser keeps the access token in memory instead of `localStorage`. A
  reload gets it back from the refresh cookie before the first render, and
  tabs follow each other's sign-ins and sign-outs through a message that
  carries only a session id. A session that uses body tokens, which is the
  case when the API is on another origin or path, ends when the page
  reloads. Stored tokens from earlier releases are removed on first load.
  (#2819)
- Single sign-on on a same-origin deployment redirects with a one-time code,
  and the callback page exchanges it for the session cookie through the new
  `POST /auth/oauth/exchange/`, inside the same cross-tab lock as password
  sign-in and refresh. Deployments with the API on another origin keep
  fragment token delivery. (#2839)
- A sign-in, request or upload now finishes only inside the session it
  started in. If that session ended or was replaced, the work is dropped
  instead of refreshing, signing out or resending under the newer session. A
  sign-in whose profile request fails stays signed in. Uploads follow the
  same refresh rules as other requests. (#2739)
- Public vector tiles, cluster tiles and derived map images now send
  `s-maxage=60` or less, so a CDN or proxy that honors origin headers drops
  them within a minute of a dataset leaving public. Browsers keep their
  `max-age`. An edge rule that ignores origin `Cache-Control` keeps tiles for
  its own TTL. Private, signed and token-authorized responses are
  unchanged. (#2681)
- The SQL sandbox behind AI chat and `POST /api/query/` caps the bytes a
  result can return, counted in PostgreSQL before rows leave it, and weights
  array and other nested columns by their decoded size. Rows past the cap
  are dropped and the result is marked `truncated`; a first row over the cap
  is refused with `result_too_large`. Chat also caps the rows it passes to
  the model. (#2769, #2826)
- A refused workflow transition returns an object as its 422 `detail`
  instead of a sentence. `message` keeps the old wording. (#2827)
- Manifest source URIs accept only `s3://`, the one scheme apply can read,
  and `VrtCreateRequest.source_dataset_ids` requires 2 to 500 ids. The CLI
  help and bundled schema say the same. `GET /datasets/{id}/features.geojson`
  declares a FeatureCollection body, so the Python SDK returns it parsed.
  (#2814)
- The Python SDK sends real files for upload, re-upload and icon calls, which
  answered 422 before, and returns bytes for quicklook, thumbnail, social
  image, CSV and audit export, tile, icon and sprite routes. (#2735)
- A signed-in user without the export capability gets the same download of
  a public dataset that an anonymous visitor gets, on vector export, raster
  COG download and the STAC `data` asset. Non-public datasets still need the
  capability. (#2829)
- The shared map page no longer shows the app footer. "GeoLens" appears in
  the map's attribution control under the same edition rule the footer badge
  used, and "Map data" is a tab centered on the bottom edge. (#2653)
- MCP tool calls run in a worker thread, so a slow upstream request no longer
  stalls ping or cancellation. The advertised `limit`, `offset` and
  `row_limit` bounds are enforced, arguments outside the schema are
  rejected, and the search total counts datasets only. (#2715)
- `geolens publish --wait` and `analysis materialize --wait` report the job's
  terminal status in `--json` output, and `whoami --json` reports `roles`.
  (#2719)
- `scripts/restore.sh` fails on every nonzero `pg_restore` exit and leaves
  `api` and `worker` stopped, instead of treating an interrupted restore as
  warnings only. (#2708)
- `make migrate` runs the one-shot `migrate` service in the dev stack, and
  the dev worker mounts the checkout's migrations, so neither needs an image
  rebuild after a migration. The dev frontend container reinstalls its
  dependencies when `package-lock.json` changes. (#2774, #2706)
- The Valkey image is 8.1.10, up from 8.1.7. (#2738)
- Backend and frontend dependencies are refreshed, including werkzeug 3.1.9,
  mako 1.4.2, source-map-js 1.2.2, cryptography 50.0.2 and vitest 5.0.3.
  (#2676, #2677, #2691, #2693, #2695)

- Vector tiles now carry `timestamp with time zone` values as UTC text, for
  example `2024-03-01T17:00:00+00:00`, whatever the database's time zone.
  Map labels and popups show these values in UTC. The layer filter editor
  writes a value typed for such a column in the same form, reading a value
  with no offset as UTC, and builder analysis can now apply a filter that
  compares one. A saved filter or style that compares the old text form no
  longer matches; editing a filter's value in the editor converts it.
  Datasets with these columns get a new tile version on upgrade, so caches
  stop serving the old text. (#2849)

### Fixed

- Two tabs that finish signing in at nearly the same time no longer sign
  each other out. Each sign-in gets a number while it holds the cookie lock,
  the cross-tab notice carries it, and a tab ignores a notice that is not
  newer than a sign-in it already knows. A password login also cancels any
  refresh queued behind it. A notice from an older build still counts as
  newer. (#2847)
- Restoring a previous version now records the live version's row first and
  reinstates the version's source CRS, origin and dimensionality. The Source
  panel names the restored file, a drawn layer keeps the type its edits
  expect, and an empty unconstrained table keeps its dimensions. (#2688)
- The version history no longer presents current facts as the original
  upload's. A dataset replaced before its first version row was recorded
  shows those facts as unknown with a note. (#2758)
- Attempt staging tables left by killed ingests are dropped once the attempt
  is settled, and settling a lost worker frees the dataset for the next
  replacement in the same commit. (#2758)
- A replacement of a dataset with a generic geometry column no longer rescans
  geometry types while holding the live table locked. The scan before the
  lock records a witness, and the second scan runs only when GeoLens wrote
  to the table since. Owed publish follow-ups are held through a rollback. (#2686)
- Vector and cluster tiles work for tables with a mixed-case attribute
  column, such as registered tables and service imports that keep upstream
  casing. Tiles at z10 and above answered 503 before. The property keeps its
  stored name. (#2844)
- Date and datetime filters compare against explicit UTC midnights, so OGC
  Records, STAC, `date_from`/`date_to` and CQL2 date literals no longer move
  with the database session time zone. (#2744)
- AI-generated map specs are clamped to the ranges the map save API enforces,
  so a generated map can be saved. Creating a relationship checks that both
  join columns exist and answers 422 otherwise. `PATCH /admin/users/{id}`
  clears an email on an explicit null or blank value. (#2744)
- A CSV import stores numeric columns as numbers, matching the preview, for
  single imports and Import All with Defaults. The re-upload preview diffs
  the same types. (#2678)
- The 0077 downgrade drops each dataset's kept previous-version table unless
  a dataset in the same tenant uses the name, instead of keeping it because
  a same-named table exists in another tenant. (#2679)
- A Shapefile that declares a code page imports in that encoding, and a ZIP
  with the Shapefile set inside one folder opens. (#2752)
- A zip holding a CSV, GeoJSON or GeoPackage is recorded under that format
  instead of `shapefile`. (#2696)
- Z and M dimensions survive GeoParquet export and CSV WKT imports, and a
  CSV exported by GeoLens can be imported again. (#2737)
- A source that mixes geometry kinds is cataloged as `GEOMETRY` instead of
  the type of its first row. (#2749)
- Concurrent first vector imports into a database that `ogr2ogr` had never
  written to no longer fail on GDAL's metadata schema. (#2762)
- ArcGIS imports and refreshes refuse a server that can't page when the
  feature count is unknown, instead of publishing a truncated table. They
  record the order field they used, and a failed query reports the
  service's own error code and message. (#2684)
- A blank LLM model resolves against the settings an import would apply, and
  the audit of a cleared model override resolves against a locked snapshot
  of the provider settings. (#2697, #2815)
- A redrawn quicklook shows without a hard reload. Each redraw writes an
  image under its own key, and a sweep removes images no dataset points at.
  (#2680, #2757)
- After Back to Results in the STAC import, the form restores its date, area
  and cloud cover filters and the Load more button. (#2698)
- A failed URL import whose staged file is gone offers Start again with the
  File URL filled in, using a stored URL reduced to scheme, host and path.
  (#2700)
- Catalog geometry search and STAC `intersects` probe the spatial index once
  per piece of a search area that crosses the antimeridian, instead of
  scanning the whole latitude band. Results are unchanged. (#2699)
- Admin SAML: the provider list returns the stored entity IDs and SSO URL so
  Edit opens with values, a signing certificate that isn't X.509 is rejected
  with a field error, and malformed group-role mapping JSON shows an inline
  error. SAML sign-in buttons go to the SAML login route and appear only
  where SAML sign-in is available. (#2725, #2770, #2809, #2817)
- The viewer resets its basemap and drawings when the route switches to
  another map or share link, and layer visibility is tied to the map it was
  set on. (#2807, #2720)
- Cancelling the AI chat also stops its non-streaming retry. The search-area
  picker survives a basemap change, and a plain click on the dataset map
  finds related records. (#2720)
- Direct-POST uploads settle once on abort, inactivity timeout or network
  error, and can be cancelled. (#2808)
- Search, facet, map-list and GeoJSON reads cancel when superseded, GeoJSON
  reads always carry a 30 second deadline, and downloads share one save
  helper. (#2824)
- The catalog keeps a filter entry between 768 and 1023 px, admin pages no
  longer widen behind the sidebar, and the Published Maps filters and the
  attribute table pagination wrap at 320 px. The table-name copy button and
  footer links have 44 px targets on touch devices. (#2709, #2813)
- Closing a dialog without a trigger returns focus to the element that opened
  it. (#2760)
- The tablet layer style sheet no longer dims or blocks the map being styled.
  (#2811)
- Wording and layout: held replacements read as "held for review" in the
  Re-Upload dialog, Jobs and Sources, accepted runs introduce their reasons
  as accepted, the analysis empty state asks for a vector layer, empty
  catalog and map lists depend on the viewer, ArcGIS organization or portal
  URLs get a hint to paste a layer REST URL, admin pages show one title,
  the builder map name uses the room it has, and the opacity sliders explain
  how they combine. Validation messages name fields in plain language. (#2675,
  #2810, #2748, #2825, #2809)

### Upgrade notes

- Migrations 0078, 0079 and 0080 run on upgrade. 0078 adds nullable
  `original_srid`, `is_3d` and `n_dims` to dataset versions. 0079 adds
  `datasets.data_revision` and the refresh run's `data_revision_baseline`.
  0080 adds 1 to the tile version of every dataset with a
  `timestamp with time zone` column, so tile caches stop serving the old text.
  None needs a backfill, and runs admitted before 0079 are not compared for
  live-data changes.
- Set `REMOTE_RASTER_RELAY_BASE_URL` if Titiler reaches the API at an address
  other than `http://api:8000`, and make sure Titiler can connect to it. The
  default needs no change under either Compose file. Deployments that send
  Titiler's traffic through a forward proxy should add the API host to
  `NO_PROXY`. Templates for other deployments are in
  [geolens-deployments](https://github.com/geolens-io/geolens-deployments).
  (#2771)
- Set `REDIS_URL` to a shared Valkey or Redis instance before importing,
  re-uploading or refreshing a token-protected service. (#2818)
- Browser sessions on a deployment whose API is on another origin or path end
  when the page reloads. Same-origin deployments recover from the refresh
  cookie. (#2819)
- A CDN rule that overrides origin cache headers is not bounded by
  `s-maxage`. Public tiles stay cached for that rule's TTL. (#2681)
- Clients that read a refused workflow transition's 422 `detail` as a string
  must read `detail.message`. (#2827)
- Source-build installs keep their dev frontend volume in sync with the
  lockfile on start, so the first start after an upgrade can take a minute
  longer. See UPGRADING.md. (#2706)

### Known limitations

- A cached vector tile keeps a column that was dropped outside GeoLens until
  its cache entry expires. The relationship repair removes only the missing
  join column from the stored list. (#2837)
- Style categories picked from a timestamp-with-time-zone column's stored
  sample values still use the old text form, so they don't match the UTC tile
  text. (#2848)

## [1.22.0] - 2026-10-05

### Added

- A file replacement that needs review is held until a person has seen it,
  the same as a service refresh. When the new file would empty the dataset,
  drop or retype columns, or change the geometry type, SRID or coordinate
  dimension, the run ends `blocked` with `review_required`, the live data
  stays as it was, and the upload is kept. The re-upload dialog lists the
  reasons under the schema diff and releases the replacement when you
  confirm. A blocked run shows "Review and retry" on the Sources tab, which
  publishes the reviewed replacement without asking for a credential. The
  preview now names columns as the database will store them, so a source
  column called `geom` no longer shows as a removed and added pair. API
  clients that commit without a `review_fingerprint` from the preview are
  held when there is anything to review, and a manifest apply that removes a
  column ends `blocked`. (#2607)
- `geolens replace` prints the columns removed, retyped and added, the old
  and new row counts and each review reason before it asks. `replace`,
  `refresh` and `apply` accept `--wait` to follow a blocked run to its end,
  print why it is blocked with the `geolens refresh <dataset>
  --accept-blocked-run <run-id>` command that accepts it, and exit 6.
  `--yes` skips the prompt but acknowledges nothing, so a replacement that
  needs review still ends blocked. `geolens apply --wait` is new and adds a
  STATUS column; its `--json` results gain `final_status` and `run_id`.
  (#2629)
- GeoLens keeps the data a refresh or file replacement replaced. One
  previous version is kept per vector dataset, next to the live table.
  `POST /datasets/{id}/previous-version/restore` publishes it again as a new
  version through the normal replacement path, and the data it replaces
  becomes the new previous version, so a restore can be undone until the
  next replacement. `DELETE /datasets/{id}/previous-version` frees it. The
  dataset detail response gains `previous_version`, and a version records
  `restored_from_version`. A restore holds scheduled sync for that dataset
  until the hold is released; manual refresh still works. A replacement or
  restore is refused with the objects named when a view, foreign key or
  similar object depends on the live table, because it would keep serving
  the old rows. Rasters, mosaics, tilesets, point clouds, partitioned
  tables and registered PostGIS refreshes keep no previous version, so keep
  backups for those. The restore screen follows in a later release. (#2630)
- `geolens arcgis inventory` reads an ArcGIS Online organization or Portal
  for ArcGIS and reports which items import, which partly import, which have
  no GeoLens equivalent and which Esri is retiring. It runs on your machine,
  talks only to the portal URL you give it, needs no GeoLens instance and
  changes nothing. (#2614)
- Vector tiles of a non-public dataset load in desktop GIS clients such as
  QGIS with an API key (`X-Api-Key` or `?api_key=`) or a bearer token,
  when that user can see the dataset. A request with no credential still
  gets 403, a key without access gets 404, and a key or token that does not
  resolve gets 401 instead of being read as anonymous. (#2619)
- Settings changes to the embedding width or model ask for confirmation
  first, naming how many stored embeddings the change deletes, and a
  configuration import preview shows the same reasons. The confirmation can
  queue regeneration of the embeddings, on by default. A merge import that
  would delete embeddings needs a preview token. (#2575, #2598)
- The STAC import filters items by date range, area and, where the catalog
  supports it, maximum cloud cover, and a Load more control pages through
  the results. (#2581)
- A failed URL or service import that cannot be retried shows a Start again
  link that opens the import page on the matching tab, with a service URL
  prefilled and credentials never filled in. (#2582)
- `scripts/backfill-map-thumbnails.mjs --refresh <map-id>...` recaptures the
  thumbnails of the named maps even when one exists. (#2580)

### Changed

- Publish follow-ups are no longer lost when a worker dies at the wrong
  moment. The completion or failure notice, cache purges, quicklook, search
  embedding and usage event are recorded in the same transaction that ends
  the job and removed only once each has landed. A step that fails is
  retried by the stale-job sweep or worker recovery with a growing delay.
  (#2600)
- The extension API version is now 16, up from 14. Version 15 adds the
  required `CatalogPort.get_geometry_types` and
  `CatalogPort.stored_column_name` methods, and version 16 adds the required
  `CatalogPort.restore_previous_version_task`. An extension that replaces
  the `catalog_port` slot must implement all three before it re-pins.
  (#2607, #2630)
- Every file replacement now queues the `reupload_verified_file` task. A
  worker still running the previous release fails such a job as an unknown
  task without publishing it. `reupload_file` stays registered and runs the
  same verified path for jobs queued before the upgrade. (#2607)
- A service refresh is held for review when it changes the geometry family,
  SRID or coordinate dimension, not only attribute columns. A gain of
  dimensions never holds. (#2595)
- Dataset deletion and table discovery know about previous-version tables:
  deleting a dataset drops its kept table, and `<table>_previous_<id>` names
  are hidden from discovery and refused at registration. (#2630)
- The seed script retries transient download failures, prints the rerun
  command for a builder that still fails, and turns Semantic Search on after
  backfilling embeddings when nothing else has set it. (#2584)
- A blank LLM model resolves to the extension provider's own default model
  when the provider publishes one. (#2579)
- The 409 and 503 answers of `PUT /settings/`, `POST /settings/reset/` and
  `POST /config-ops/import/` are documented in OpenAPI. (#2571)
- The search page's Type filter shows the total that choosing All returns,
  collections included, through the new `numberMatchedAllTypes` field of
  `/search/datasets/`. (#2573)

### Fixed

- The idempotency key prune on `POST /datasets/{id}/features/` deleted every
  expired key instead of at most 100 per create when the planner chose a
  nested loop and re-ran its batch subquery for each candidate row, which
  stale table statistics trigger. The batch is now selected once, so a
  create trims one batch. (#2601, #2625)
- A feature added while a replacement is staging, or a column added to the
  dataset, is now seen by the review. The live table is held for the check
  and the swap, so such a change blocks the run instead of being dropped.
  A geometry type added to the live table in that window is compared too,
  and holds a point-only replacement for `geometry_type_changed`. (#2607,
  #2628)
- Accepting a blocked upload run no longer races the retention purge, which
  could delete the kept upload and leave the accepted replacement with no
  source. The acceptance now answers 422 `upload_unavailable` if the purge
  won. (#2631)
- Confirming the replacement preview now releases a replacement whose source
  columns collide after renaming, such as `geom` and `src_geom`, because the
  preview and the worker name stored columns the same way. (#2632)
- A publish notice that reached some channels and failed on others is
  retried on the failed channels only, with the same `notification_id`, so
  nobody is emailed twice. (#2608)
- GeoParquet exports keep the column types the table declares instead of
  widening integers to floats or decimals to the widest scale. (#2572)
- A search point or line exactly on longitude 180 or -180 matches the same
  items however its longitude is written. (#2576)
- An admin settings field no longer stays marked unsaved after the server
  accepts a normalized value. (#2578)
- `geolens arcgis inventory` reports a web map with no `baseMap` as an
  invalid item instead of a complete map. (#2623)
- `/maps` says "No matching maps" when a filter matches nothing. (#2617)
- After a restore, the dataset's Source panel names the restored file and its
  fingerprint instead of the replaced one, when the kept version came from an
  upload. (#2639, #2641)
- Import All with Defaults turns a CSV with latitude and longitude or WKT
  columns into a point layer, as a single import does, instead of a table
  without geometry. A `.3tz` or `.laz` dropped in the Geospatial files mode
  now gets a message naming the mode that imports it. (#2645, #2648)
- ArcGIS layers whose object ID field is not named `OBJECTID`, such as the
  `FID` on many ArcGIS Online layers, import and refresh. GeoLens orders by
  the field the layer reports, and sends no ordering to a layer that can't
  sort. An import or refresh from a server that can't page now fails with a
  message when the layer has more features than one request returns,
  instead of publishing a partial table. (#2643, #2647)
- Accessibility fixes from the WCAG 2.1 AA review of the public pages:
  status messages and landmarks, page titles on the shared map and embed,
  Escape and focus handling in the legend, a list structure and labeled
  pagination for search results, a visible focus ring on result cards, a
  sticky dataset tab bar with a correct scroll offset, reflow of the shared
  map at 320 px, wrapping legend labels, translated map controls, and
  screen reader announcements for map results after a catalog failure and
  for repeated empty user filters. (#2609, #2618, #2620, #2624)

### Upgrade notes

- Migration 0077 runs on upgrade. It adds nullable columns for the previous
  version and the scheduled refresh hold, `restored_from_version` on dataset
  versions, and widens the refresh run origin check to allow `restore`. It
  needs no backfill and can be rerun after an interruption.
- Rolling back past 1.22 can leave storage objects behind. The previous
  release's retention purge does not recognize the new follow-up record, so
  it can delete a job past retention (30 days by default) that still owes
  cleanup, and a superseded storage object such as a replaced COG or archive
  is then never deleted. No live dataset data is affected. After a rollback,
  run a storage orphan sweep to find and remove those objects. GeoLens does
  not ship one for this, so use your storage provider's tooling or an
  inventory diff against the catalog. (#2599)
- Rolling back across migration 0077 drops the kept previous-version tables,
  and the downgrade fails while a restore run exists.
- Custom clients that commit a file replacement without a `review_fingerprint`
  now end with a blocked run whenever the replacement needs review. Send the
  fingerprint from the preview response after a person has seen it.

### Known limitations

- A CDN that honors origin cache headers can keep serving a public vector
  tile for up to `max-age` after its dataset turns private. (#2611)
- A refresh of a dataset with a generic geometry column blocks tile and
  feature readers while it rescans geometry types under the publication
  lock. (#2627)
- Restoring the previous version of a layer created in GeoLens leaves it
  typed for edits, so a layer that took lines and polygons before the
  replacement now refuses them. (#2633)
- Restoring an empty, unconstrained previous version shows `is_3d` and
  `n_dims` as null even when the kept data was 3D. (#2634)
- The 0077 downgrade's ownership check is not scoped to the tenant, so a
  same-named table in another tenant can make it keep a retained table, which
  then shows up as registerable. Nothing is dropped that should not be.
  (#2636)
- Restoring the original import after its first replacement still names the
  replacing file in the Source panel, because the original import has no
  version record to restore it from. The restored data is correct. (#2649)
- After a restore, the dataset's source coordinate system still describes
  the replaced upload. (#2646)
- An ArcGIS server that can't page and doesn't return a feature count can
  still publish a partial table on a first import. (#2652)

## [1.21.1] - 2026-10-02

### Added

- 3D Tiles and COPC dataset pages show a map preview with the dataset's
  extent outlined whenever the dataset has an extent, so a reader can see
  where the data is. (#2465)
- Presigned S3 URLs can be signed against a separate public host. The new
  optional `S3_PUBLIC_ENDPOINT` setting names the address browsers and
  external clients reach, so presigned uploads, STAC asset links and COG
  download redirects work when `S3_ENDPOINT` is a container hostname or
  private address. Unset, nothing changes. (#2489)
- `backend/scripts/backfill_tileset_extents.py` fills in the extent of 3D
  Tiles datasets published before box and sphere bounding volumes were read.
  It supports `--dry-run`. (#2474)
- A periodic reconcile deletes `originals/` archives that no dataset or
  import job can still use, such as an archive write that landed after its
  dataset was deleted. It only removes prefixes older than a day and does
  nothing while the catalog holds no datasets. (#2510)
- Registering an existing PostGIS table that has no `gid` column now adds
  one, so the table's tiles, OGC items, rows table and feature editing work.
  A `gid` that is not an integer, can be NULL or is not unique is refused
  with a clear message, as are a table that other tables inherit from and a
  partitioned table without one, and the register form explains each case
  in all five languages. (#2535)

### Changed

- The extension API version is now 14, up from 12. Version 13 adds a required
  `CatalogPort.cog_may_be_read` method, which the replacement quota check
  asks whether a VRT may still read a mosaic member's COG. An extension
  that replaces the `catalog_port` slot without it fails every reupload
  request. (#2491) Version 14 makes `ProcessingPort.get_catalog_vocabulary`
  and `ProcessingPort.get_keywords_for_records` require the caller's `user`
  and `user_roles`, so an extension that implements either method must
  accept the new arguments. An extension upgrading from 12 needs both
  changes before it re-pins to 14. (#2522)
- GeoParquet exports are written in bounded batches instead of being built in
  memory. `json` and `jsonb` columns are now written as JSON text rather than
  inferred from decoded values, so numbers keep their digits and JSON `null`
  is the text `null`. Files have more row groups (at most 100,000 rows each),
  columns that fall back to text write arrays as JSON, and the timeout
  message now ends "the row source or the write is too slow". Exports that
  used to fail on an empty JSON object or an integer past the 64-bit range
  now succeed. (#2529)
- Embedding width changes are serialized. `PUT /settings`, a settings reset
  and a configuration import that change `embedding_model` or
  `embedding_dims` now run one at a time, and a second one answers 409
  "Another embedding configuration change is in progress" until the first
  finishes, even when it only repeats the current model. When rebuilding
  the vector column fails, a reset or import restores the previous width
  and model and answers 503, and the message says which other settings in
  the request were kept. In env-only mode these changes still answer 403.
  (#2527)
- The single-feature `GET`, the create, `PUT` and `PATCH` responses, and the
  `feature_changed` 409 carry an opaque `table_id`. The feature list and
  `features.geojson` responses do not. `PUT`, `PATCH` and `DELETE` on
  `/datasets/{id}/features/{gid}` accept it as an optional query parameter,
  and a write whose table was replaced since the editor read it is refused
  with 409 `dataset_replaced`. A retried create whose feature is gone is
  refused with 409 `feature_gone`, alongside the existing `feature_changed`.
  Writes without `table_id` behave as before. (#2528)
- `POST /datasets/{id}/features/` accepts optional `Idempotency-Key` and
  `Idempotency-Attempt` headers, so a retried create returns the stored
  feature instead of inserting a second one. A migration adds the table
  that records the keys. (#2519)
- The admin dataset list is no longer cached, so a list read right after an
  import completes includes the new dataset. (#2461)
- PostgreSQL 15 is now stated as the minimum version in the README and the
  migration docs. The baseline migration and migration 0050 refuse an older
  server up front instead of failing partway through. (#2512)
- The `cloud-dev` Compose profile pulls its MinIO server and client images
  from the maintained `pgsty` fork, pinned by tag and digest, because the
  previous `quay.io` images no longer allow anonymous pulls. `.env.example`
  now documents `S3_ADDRESSING_STYLE=path` for local MinIO. (#2490)
- The published 401 description on optional-auth routes now matches what each
  route accepts. Routes that take no embed token or signed tile template
  describe plain fail-closed behavior. (#2466)
- A public vector dataset's quicklook is revalidated by ETag with
  `Cache-Control: public, no-cache` instead of being cached for an hour, so
  a replaced image shows up right away. Raster quicklooks keep their hour of
  freshness. (#2534)
- Dependency updates: Vite 8.3.1, terra-draw 1.35, lucide-react 1.48,
  react-i18next 17.0.15, TanStack Query, procrastinate 3.10, PyJWT 2.15,
  Starlette, psycopg, sqlglot, boto3, azure-storage-blob, ruff, and the Node
  Alpine image, plus routine type and lint packages and the CodeQL and
  setup-uv actions. (#2436 to #2457)

### Fixed

- Resetting `embedding_dims` or importing a configuration that sets it now
  resizes the vector column, as `PUT /settings` already did. Before, the
  call answered 200 and left the column at the old width, and the
  embedding backfill then refused to run because the widths disagreed.
  Re-sending the current width repairs a column left at another one.
  (#2527)
- A retried feature create on the dataset map that the server refuses because
  the first attempt landed and the feature has since changed or gone no
  longer leaves the sketch stuck. The draft stays, tiles reload, a message
  explains what happened, and the next Save either updates the feature or
  creates it again. A Save from an editor opened before a reupload, or
  before a registered table was dropped and recreated, can no longer
  overwrite an unrelated row that reused the feature id. (#2519, #2528)
- The dataset map stays safe while feature writes are in flight. The session
  waits for every pending create, update and delete, Escape and the toolbar
  are ignored during a save, and a refused automatic save keeps the sketch
  as unsaved work instead of silently dropping it. When edit rights are
  lost mid-edit, unsaved work stays behind a notice with a Discard button
  instead of an invisible toolbar, and the confirmation no longer offers to
  continue editing. (#2481, #2486, #2500)
- Inline fields a viewer cannot edit show "Not set" when empty instead of an
  edit prompt such as "Add a description...". (#2500)
- The Ask AI launcher no longer covers the Save button of the pending-edits
  bar, and the dataset header actions wrap on phone widths. (#2511, #2498)
- Terrain no longer throws a `shaderPreludeCode` error on a cold load, because
  it is cleared before a fetched basemap style replaces the placeholder
  style. (#2462)
- Uploading a GeoPackage, COPC `.laz`, `.3tz`, FlatGeobuf or Parquet file
  that the browser gives no MIME type no longer fails with
  `SignatureDoesNotMatch` on S3 storage. The upload signs and sends one
  content type. (#2497)
- Ingesting a Cloud Optimized GeoTIFF without internal overviews no longer
  leaves a `tmp*.tif.ovr` file in the upload staging volume. (#2499)
- 3D Tiles datasets whose root bounding volume is a georeferenced `box` or
  `sphere` now get a spatial extent, so search no longer shows "No Extent".
  A volume that covers the globe gets the full extent, and a JSON integer
  too large for a float is refused as a bounding volume error instead of
  crashing. (#2472, #2477)
- OGC records for published rasters on S3 storage link their thumbnail and
  overview again, through the access-checked quicklook route. (#2476)
- `GET /datasets/` no longer answers 500 when a raster dataset stored a
  numeric band `nodata` value. (#2471)
- Switching the LLM provider to OpenAI-compatible with both provider keys set
  no longer breaks every AI feature. Model defaults follow the selected
  provider, an admin override still wins, and the AI status endpoint reports
  the model requests actually use. (#2507)
- With "Send Sample Values to LLM" turned off, sample values no longer reach
  the provider through metadata drafts, SQL schema context or map chat.
  Keyword suggestions no longer draw on private records the caller cannot
  read. (#2522)
- AI metadata prompts describe a dataset's extent as signed longitude and
  latitude ranges, so models no longer read the edges as hemispheres. Chat
  result tables show at most 12 significant digits instead of floating-point
  noise such as `491.9000000000001`, and the cell title keeps the exact
  value. (#2506, #2505)
- Metadata edits and re-embeds stay in order. The re-embed job is queued after
  the edit commits, and a stale vector no longer overwrites a record that
  changed while it was being embedded. (#2517)
- Reapplying a manifest now applies its title, summary, visibility and
  status, so a manifest asking for a draft no longer leaves a record public.
  Two commits of one upload no longer both dispatch, an accepted
  `srid_override` applies to native GDAL formats, and objects written by a
  failed VRT regeneration are cleaned up. (#2515)
- A replacement of a mosaic member near the storage cap is no longer admitted
  and then refused at publish, because the check no longer credits a COG that
  a VRT may still read. (#2491)
- A VRT regeneration whose commit acknowledgement was lost now always runs its
  catalog cache purge and embedding refresh, so the regenerated VRT no
  longer serves stale catalog results. (#2485)
- An archive that lands after its dataset was deleted is deleted by the
  stale-job sweep instead of staying in storage. (#2483)
- The Azure `originals/` reconcile resumes a listing from its continuation
  token, so orphans deeper than the first 100 pages are reached. (#2526)
- Five map and search fixes. A malformed SVG sprite path no
  longer hangs rendering, a failed vector search falls back to full text
  instead of failing the request, pagination links keep `sort_desc` and
  `spatial_predicate`, appending a layer respects the 200-layer limit, and
  map detail and `style.json` no longer return a terrain binding whose DEM
  the caller cannot see. (#2523)
- Embed origin allowlist changes take effect on the next request instead of
  after the cache expires. (#2516)
- Streamed request bodies over the size cap are rejected with 413 before any
  write happens. Password hashing no longer stalls other requests while it
  runs, and a user with two roles both granted on a restricted dataset no
  longer gets a 500. (#2514)
- A redirect's body is no longer read in full when a document fetch, URL
  import or reupload follows it. (#2520)
- STAC browsing and search read provider responses with a time and size
  limit, an ArcGIS sign-in settles within its time budget, a cancelled
  service preview stops its `ogrinfo` process, and a STAC request holds one
  database connection instead of three or four. Redirect bodies are also
  dropped on connect probes. (#2513)
- Maintenance scripts: `seed_tiles.py` writes cache entries under the key the
  tile route reads and no longer prints the Redis password, and the
  quicklook scripts exit with status 2 on deployments with per-tenant
  schemas, where they cannot work. Migration 0032's downgrade locks its
  tables before counting keys. (#2518, #2512)
- Vector dataset quicklooks are redrawn after a file re-upload, a conversion
  to a live service or a service refresh, instead of showing the old data.
  A redraw uses one database connection, a replacement is no longer held
  up by a slow image upload, and a redraw removes the image it uploaded if
  the dataset was deleted in the meantime. (#2534)
- Refreshing a registered PostGIS table restores its `gid`, and a refresh
  whose recreated `gid` cannot key features fails with
  `source_gid_unusable` instead of reporting a healthy table. The register
  form labels discovered tables with the data schema instead of `public`,
  and shows no row estimate for a table PostgreSQL has never analyzed
  instead of "-1". An analyzed empty table still shows 0. (#2535)
- FlatGeobuf exports keep features with null or empty geometry, retry
  without the spatial index when the driver refuses it, and log export
  failures. (#2533)
- Date-only values show that calendar day west of UTC, data vintage is edited
  as an ISO date and can be cleared, and short attribute tables no longer
  clip rows below the header. (#2531)
- Search area: the rectangle prompt describes the click-to-start,
  click-to-finish gesture in all five languages, a box with no area is
  ignored, the sheet stays exposed to assistive technology, and an area
  that crosses the antimeridian is shown and sent with longitudes inside
  180, including from the phone-width picker. Reopening the sheet draws the
  applied area, "Use current map extent" draws its rectangle, and an
  applied polygon reopens as itself and keeps its shape on Apply instead
  of turning into its bounding rectangle. (#2531)
- A polygon search area that crosses the antimeridian now matches records on
  both sides of it. Catalog search, its facets and STAC Item Search fold a
  geometry written with longitudes past 180 back into range before
  matching, where records past the seam never matched before. A search
  area spanning more than 8 world copies, or with a coordinate too large
  for a float, is refused with a 400. (#2537, #2556)
- The Semantic Search switch in AI settings now saves with the rest of the
  AI settings, counts as an unsaved change and is restored by Discard
  Changes, instead of saving the moment it is flipped. It is disabled when
  settings come from environment variables. Edits made while a save runs
  are kept, and the settings page keeps the form when a background refresh
  fails instead of dropping it. (#2553)
- The map builder's Add Data dialog no longer blocks the page behind it, so
  one click on the map or layer list works while it is open, and focus
  returns to where it was when the dialog closes. (#2554)
- The Render as buttons in the builder expose their selected state to
  assistive technology, and the notifications region label is translated in
  every language. (#2531)
- Importing: completed datasets are linked on the multi-file and STAC import
  completion screens, and virtual raster jobs get a label instead of their
  type token. (#2531)
- Dataset pages: the Source panel labels STAC, GeoTIFF and service types in
  all five languages, the tile token is refetched after a publish,
  unpublish or visibility change, a non-public dataset no longer offers an
  unsigned vector tiles URL. (#2531)
- The import preview shows a single-layer upload's own name as Layer Name
  instead of the staged file's job-id prefix, and keeps real layer names
  that merely end with the file name. A dataset that is not found stops
  retrying its dependent queries, the dataset map attribution stays clear
  of the basemap thumbnail on narrow maps, and 19 Spanish strings regain
  their accents. (#2532)
- Collection Add buttons are named after their dataset, the Create dataset
  link is hidden from users without `edit_metadata`, folder groups are kept
  out of analysis layer pickers, and the analysis panel notes that a
  layer's filter is ignored. (#2531)

### Security

- The MCP server requires PyJWT 2.15.0 or later, and the frontend lockfile
  moves `brace-expansion` and `undici` to patched releases, clearing
  published advisories. (#2493, #2484)

## [1.21.0] - 2026-09-28

### Added

- `/api/health/ready` is a readiness probe that checks only the database, so
  an orchestrator no longer takes every API replica out of service during a
  cache or object-store outage. `/api/health` remains the full dependency
  report. (#2150)
- ArcGIS refreshes can opt into exact object-ID coverage verification. Missing,
  duplicate, unexpected, or changing source IDs block publication; successful
  coverage verifies layer membership without claiming an atomic source
  snapshot. (#2104)
- Dataset Source panels support scheduled sync setup, UTC scheduling,
  write-only credential controls, and explicit verification before enabling a
  schedule. (#2104)
- 3D Tiles tilesets can now be imported and served. Uploading a `.zip` or
  `.3tz` archive, or importing one from a URL, validates its layout, every
  tile's content and every URI it points to before publishing it as a
  dataset: absolute or path-escaping URIs inside tile content are refused,
  and only stored or standard-deflate zip entries are read. A published
  tileset gets its own dataset page showing its version, geometric error,
  bounding volume, extent, recorded tile content types and required
  extensions, is served at a dedicated route with per-read authorization and
  revalidated caching, and is advertised in the dataset detail response, OGC
  records and the DCAT feeds. New settings `MAX_TILESET_UNPACKED_MB` and
  `MAX_TILESET_ENTRIES` bound how large an uploaded tileset can be. (#2187,
  #2194, #2212, #2223, #2232, #2250, #2254, #2256, #2259, #2260, #2267,
  #2375)
- COPC (`.laz`) point cloud files can now be imported and served. Uploading a
  file validates its header, its hierarchy and every point, decoded in a
  resource-bounded child process, before publishing it as a point cloud
  dataset. A published file is served whole or by byte range with per-read
  authorization, audit logging and per-client rate limits, and its dataset
  page shows point count, file size, point format, geographic bounds,
  horizontal and vertical CRS, and elevation range, with connection examples
  for QGIS, Potree and copc.js. (#2281, #2285, #2287, #2355, #2362, #2371,
  #2372)
- The Python SDK can download a COG through `geolens.cog_download` even when
  the server redirects to object storage, fetching the redirect target
  without forwarding GeoLens credentials to the storage host. (#2397)

### Changed

- The extension API version is now 12. Catalog extensions must supply a
  `scheduled_refresh_lifecycle` slot to run scheduled dispatch, and
  `ProcessingPort.build_gdal_source` gains required ArcGIS object-ID chunk
  support, including a keyword that forces the ESRIJSON driver when an
  object ID exceeds its range. (#2104)
- Catalog search separates map-title matches from dataset results, each with
  its own loading, retry and empty state, and groups specialized filters
  under an Advanced filters section while keeping active refinements
  visible. Dataset detail pages keep the full map on the Overview tab, add a
  collapsible compact preview on task tabs, and link Connect to the existing
  QGIS, Python and curl instructions. (#2106)
- Upload, presigned-upload, URL-import and re-upload refusals now carry a
  stable code alongside their message, so the import UI can show a properly
  translated explanation instead of a generic error for content the server
  rejected. (#2284)
- Jobs and their linked refresh runs, VRT regenerations and fan-out children
  left stale by a worker restart are now resolved during startup recovery
  instead of waiting for the next periodic sweep. (#2172)
- A stuck analysis job now fails after 5 minutes without a heartbeat instead
  of waiting for the general 60-minute timeout, and checking a job's status
  also settles its linked refresh run, VRT generation and fan-out state in
  the same pass. (#2182)
- Refreshing a registered PostGIS table now records whether its geometry is
  3D and its elevation range on every refresh instead of leaving those
  fields blank. Quality scoring for a re-upload or refresh now runs before
  the table swap instead of holding the live table locked while scoring, and
  a run that ends up blocked or rejected no longer runs a quality scan at
  all. (#2192)
- The admin job status field's published description now documents the
  `fanned_out` status, used when a multi-layer upload is split into
  independent per-layer jobs. (#2282)
- Dependency updates: React map tooling, jsdom, alembic, boto3,
  azure-storage-blob, urllib3, pyjwt, Node Alpine images, CodeQL actions, and
  routine backend and frontend packages. (#2102, #2121, #2125, #2129, #2130,
  #2131, #2132, #2136, #2138, #2139, #2140, #2141)
- A page of STAC items now resolves the caller's COG export permission once
  instead of once per raster item. Which items link a COG is unchanged.
  (#2293)

### Fixed

- `/api/health` reports the database as degraded when the catalog schema is
  missing. Its probe looked the table up but ignored the NULL PostgreSQL
  returns for a relation that is not there. (#2150)
- The web UI works on deployments served over plain HTTP. Imports, the map
  builder and AI chat generated ids with `crypto.randomUUID`, which browsers
  expose only on HTTPS or localhost, so dropping a file on the import page
  did nothing there. (#2149)
- Rasters uploaded before v1.3.0 now list their COG and quicklooks as STAC
  and OGC Records assets, as newer rasters do, and their COG counts toward
  the owner's storage quota. An upgrade migration adds the missing asset
  rows. Owners of older rasters will see their storage usage rise, and
  anyone it puts over the cap cannot upload until they free space. (#2279)
- Ingest publication is now resilient to a lost database acknowledgement.
  When a publish, VRT regeneration, or raster, 3D Tiles or point cloud
  commit's outcome cannot be confirmed right away, GeoLens now asks
  PostgreSQL for the transaction's real result instead of assuming failure,
  keeps every version of the data until the outcome is known, and finishes
  deferred steps (owner notifications, cache invalidation, embeddings, usage
  events) exactly once, even after a delay. This closes several related
  gaps: a re-upload's original file could be deleted before its archive copy
  finished; a replaced raster's superseded COG, or a superseded VRT, could
  be deleted while another VRT still needed it; staged uploads and archive
  attempts could be kept forever, or occasionally deleted before they were
  needed; and a re-upload could block the dataset's tile, feature and
  catalog requests for as long as the original file's archive took. A
  periodic sweep now also removes local staged uploads that no import job
  can still use. (#2181, #2189, #2191, #2199, #2249, #2255, #2264, #2339,
  #2354, #2359, #2386, #2392, #2393, #2401, #2404)
- A dataset replacement or refresh that fails, or one whose failure record is
  delayed by a lock or an interrupted transaction, now reliably sends its
  owner a failure notification, closing several gaps where a failed raster
  replacement, file or service replacement, PostGIS or STAC refresh, or
  rejected verification could complete or fail with nothing sent. A refresh
  whose dataset is deleted while it runs, or whose underlying STAC asset
  moved, now settles cleanly instead of being left stuck as running. (#2228,
  #2244, #2252, #2271, #2275)
- Map legends, layer icons, the style preview and exported PNGs now
  consistently match what the map itself draws. Legend classes are derived
  directly from each layer's paint instead of stored config, so a legend
  shows a layer's real breaks, its heatmap ramp and weighting column, an
  "Other" row for uncovered categorical values, and the outline a layer
  actually draws. Style, paint, zoom-range and opacity edits in the builder
  now apply immediately instead of waiting for the next render pass;
  switching a layer's render mode, or pasting a style that changes a
  layer's family (for example circle to heatmap), redraws it correctly; and
  a layer with a saved zoom range or a custom height column is no longer
  dropped by an edit. A clustered layer whose data is too large or fails to
  load is now labeled correctly instead of still reading as a cluster, and
  shared or embedded maps respect a dataset's extent for both vector and
  raster sources. The shared-map response now includes each layer's
  `dataset_extent_bbox`, as the builder's map response already did.
  (#2159, #2169, #2173, #2178, #2179, #2184, #2185, #2188, #2198, #2202,
  #2214, #2216, #2218, #2220, #2227, #2236, #2243, #2248)
- Refresh and replacement runs handle contention and edge cases more
  reliably: a failed credential check on the first page of a scheduled
  ArcGIS refresh now reports as an expired credential so an automation can
  pause, instead of a generic ingestion error (#2133); applying a manifest
  re-upload now creates its refresh run before the update is queued, so it
  appears in run history and is refused with a busy error instead of
  silently queuing a second update alongside it (#2160); refreshing or
  re-uploading a 3D point layer through a service connection no longer
  drops its elevation column or resets its recorded 3D metadata (#2161); a
  refresh run is now marked failed only when its job actually failed to
  start, not whenever an unrelated dispatch rollback runs afterward (#2165);
  accepting a blocked refresh no longer gets stuck if the accepting refresh
  is later cancelled or fails (#2168); when a STAC refresh is blocked
  because its source address is disallowed by GeoLens's outbound-address
  policy, the stored failure message now says so instead of showing a
  generic "try again" message (#2257); a refresh that ends blocked or
  rejected while another operation holds a lock on the same dataset now
  waits up to 60 seconds for that lock instead of failing after 2 seconds
  and losing the review outcome (#2183); and dataset and refresh conflicts
  from concurrent operations now all report one consistent conflict code,
  with affected jobs waiting briefly for a conflicting lock instead of
  failing immediately (#2206).
- STAC and OGC Records metadata for rasters is more accurate: ground sample
  distance is published in metres, as the specification requires, instead of
  the raster's native CRS units (#2330); `raster:bands` is built from a
  raster's actual stored band and statistics information and placed on the
  correct asset (#2335, #2351); band statistics for rasters with 10 or more
  bands are stored in the correct order (#2337); a raster's nodata value is
  now recorded correctly on import and refresh, with a scheduled refresh
  backfilling it for rasters imported before this fix (#2356); a raster's
  CRS facts are now derived once at ingest, so requests no longer parse
  stored CRS text (#2328); a remote COG's coordinate reference system must
  now be identified by an EPSG code or CRS84 before import or refresh
  (#2302); an asset with no known media type no longer breaks search, OGC
  record or STAC item responses (#2327); the DCAT feeds advertise a COG
  download for a public raster only when it actually has one (#2301); and
  STAC and OGC Records items for rasters stored locally, not in S3, now
  advertise COG and quicklook download links, which were previously listed
  only for S3-backed rasters (#2261).
- Tile and file serving is more reliable under load: a re-upload or refresh
  of a vector dataset without Valkey configured now serves the new tiles
  within 60 seconds instead of up to 5 minutes (#2305); editing a feature
  now reloads tiles using the edit's committed tile cache version, so every
  API worker in a multi-worker install picks up the change within its
  normal freshness window (#2321); raster tile requests now share the same
  bounded, cached metadata re-read vector tiles already use (#2322); tile
  rendering capacity is now bounded per API process, with the map client
  retrying a throttled request instead of leaving it blank (#2366); and the
  COG download route now answers a clean 404 or 503, instead of a truncated
  response, when the underlying file changes size or vanishes, closes its
  storage connection promptly on a client disconnect, and honors
  `If-None-Match` on non-GET/HEAD requests (#2315).
- Import handles edge cases more clearly: a file whose source has geometry
  but whose imported table ends up without one now fails with a message
  telling the user to check the file and re-upload, instead of an internal
  error (#2229); uploading a disallowed extension through the presigned
  (S3) upload door now returns a proper error instead of an unhandled
  server error, matching the direct upload door (#2241); the import form
  shows the server's actual refusal reason, such as an unsafe archive or a
  disallowed extension, instead of a generic "submitted values are invalid"
  message (#2268); STAC search results now flag items the import would
  refuse, such as an `s3://` address, a credentialed URL, or an address
  that is too long, and disable those items in the import form with the
  reason shown, instead of letting them fail after submission (#2309);
  re-upload schema previews now compare column types against what the
  import will actually store, instead of GDAL's raw type report, so an
  unchanged GeoJSON boolean or CSV column no longer falsely shows as a
  schema change (#2318); importing a CSV with X/Y coordinate columns into a
  self-hosted database on PostgreSQL 13 through 15 no longer fails, since
  the coordinate check no longer depends on a PostgreSQL 16-only function
  (#2396); and leaving the Upload tab while a commit is still pending no
  longer loses the result, letting a refused commit be retried with the
  same edited fields (#2400).
- The map builder's Share dialog now checks with the server before offering
  "Make public" on a map holding a non-public dataset; when the map cannot
  be made public yet, it names the blocking datasets and offers only
  Cancel, instead of offering an option the server would refuse. (#2308)
- Record-type and geometry handling is more consistent: raster datasets now
  return 404, instead of mismatched errors, from the vector tile, dataset
  rows, and column add/rename/retype/drop routes (#2170); registering or
  refreshing a table whose geometry column has no declared SRID is refused
  up front with a clear message, and bulk registration errors no longer
  leak raw database text (#2219); a measured (M-typed) geometry column is
  now cataloged by its base geometry type instead of failing to register
  (#2221); writing a geometry to a measured (M) layer's features fails
  immediately with a clear message instead of a generic database error
  partway through (#2226); and the dataset Overview page's Table Name row is
  no longer shown for raster, VRT and 3D Tiles datasets, whose table name is
  a synthetic identifier rather than a queryable table (#2235).
- Remaining English-only messages are now translated in all five locales:
  the upload dropzone's rejection reason and four smaller display issues
  (#2306); admin job status labels, including Cancelled and Fanned out, with
  matching Status filter options (#2307); fixed job failure reasons shown
  across the admin job list, import panel, analysis panel and re-upload
  dialog (#2312); and refresh run failure reasons on the source panel's
  refresh history (#2324).
- Each dataset's preview map is now rebuilt when navigating from one dataset
  to another, so returning to a previously viewed dataset no longer shows
  the wrong dataset's map or a blank preview (#2186). An unset line cap or
  join now consistently resolves to round instead of sometimes keeping
  stale rendering state (#2222). A finished analysis job's completion toast
  keeps a consistent label, placement and action based on where it is
  currently being viewed (#2346). Opening a map that does not exist, or
  that the signed-in user can no longer access, now shows a "Map not found"
  page instead of a retry prompt that could never succeed (#2349).
- The admin job list no longer includes internal bookkeeping fields, such as
  unpublished storage keys, staging paths and multipart upload ids, in a
  job's metadata (#2274). Dataset quicklook thumbnails for private,
  internal, restricted or draft datasets are no longer marked publicly
  cacheable, which could let a shared cache or CDN serve a private
  thumbnail to an unauthorized caller; self-hosted deployments with a
  caching proxy or CDN in front of the API should purge cached quicklook
  responses after upgrading (#2289).
- A worker restart no longer fails a queued URL import that was already
  marked running but still waiting in the queue past the stale-job timeout
  (#2157). Reading an uploaded raster's metadata could, in rare cases, hang
  indefinitely and freeze the whole server process if the file's coordinate
  reference system caused the underlying geospatial library to wait on an
  external file read; raster reads now run in a separate process that is
  killed if it does not finish in time (#2295). The child process used to
  decode untrusted point clouds and compare raster CRS text now keeps its
  timeout regardless of request size and caps how much it can write back
  (#2379).
- The Python SDK's anonymous-capable operations, such as dataset search and
  point cloud reads, now accept a client with no credentials instead of
  only a typed authenticated client a type checker would reject (#2378).
  Downloading a COG, an export file, or a 3D Tiles file through the SDK's
  simple call now returns the file's bytes instead of silently discarding
  them (#2382).
- The OAuth2 password flow's advertised token URL now correctly points at
  the proxied `/api/auth/login` path, instead of one that resolved to the
  frontend's own route when followed through the bundled reverse proxy.
  (#2341)
- Downloading a COG on an S3-backed install now follows the server's
  configured storage provider rather than a stale per-row tag, so a managed
  raster can be served as a redirect to object storage. This is opt-in
  through the new `S3_PRESIGNED_DOWNLOADS` setting, off by default; with it
  off, downloads stream through the API as they did before. (#2411)
- A batch of catalog, import, dataset, builder and admin UX fixes: a
  dataset's compact warning summary expands to full details instead of
  always showing everything; the import review keeps a single file's
  reviewed settings, and a failed job's retry controls stay visible, during
  a mixed batch; publishing a map now discloses that Public makes it
  visible to everyone and lists it in Maps; storage quota controls accept
  exact GiB and byte values; and creating, editing or deleting a map from
  the dataset page, an AI result or the import flow now consistently checks
  the caller's effective permissions and ownership. (#2409)
- Completed import jobs whose archive flags (`archive_pending` or
  `archive_failed`) had nothing left able to retry them, either because the
  job predates the retry mechanism or because its dataset was deleted or
  its staged upload path was never recorded, no longer stay flagged forever
  while holding their staged upload. They are now settled: confirmed once
  the archive is actually in storage, or marked with an `archive_review`
  reason an operator can see in Admin > Jobs, next to `archive_failed` in
  the job's metadata. RUNBOOK section 9 documents the retry schedule and
  the review reasons. (#2412)
- The TypeScript SDK now follows redirects itself instead of leaving them
  to `fetch`, so a hop to another origin, such as an S3 redirect, never
  carries GeoLens credentials or custom headers; only `Range` and
  conditional-request headers cross with it. In a browser, a credentialed
  GET or HEAD that redirects off the GeoLens origin now fails with the new
  `RedirectError` instead of silently following with those credentials
  attached; request a download token (`POST
  /auth/download-token/{dataset_id}`) for COG downloads instead. (#2414)
- When a VRT regeneration's publish commit lands but the worker's
  acknowledgement of it is lost, and the database confirms the commit
  landed, the regenerated VRT now purges the catalog cache and refreshes
  its search embedding, matching the normal path. Previously these two
  steps were skipped in that case, so a regenerated VRT could keep serving
  cached catalog responses and a stale embedding until an unrelated write
  refreshed them. (#2418)
- Deleting a dataset while its vector import is still archiving the
  original file now waits briefly, about 2 seconds, and returns 409 instead
  of succeeding and leaving the original behind with no dataset pointing at
  it. A bulk delete reports that item as a conflict, and retrying once the
  archive finishes deletes the dataset and its archive together. (#2420)
- A presigned upload is no longer deleted while it may be the only copy of
  an import's original file. A completed job that owed its archive but had
  no recorded staged-file path could previously have its presigned upload
  deleted in the same pass that flagged the archive for review, losing the
  only copy; the upload, and its later expiry sweep, now wait until the
  archive is confirmed or the dataset is deleted. (#2422)
- On an Azure-backed install, a published raster's STAC item and OGC
  record now link its COG and quicklook images to the routes that serve
  them. Previously an Azure-stored raster listed no data, thumbnail or
  overview asset at all, because the asset builder only knew how to link
  an S3 key, by presigning, or a local storage key, by route. (#2425)
- A VRT's reported member count, in its status, dataset detail and list,
  OGC record item and search results, now counts only the members the
  caller can read, matching the member list shown beside it, instead of the
  raw total. An administrator still sees the true count, and a generation
  history entry's member count stays visible only to the VRT's owner or an
  admin. (#2426)
- Adding a layer to an already-public map, or setting a map to Public while
  adding layers in the same request, is now refused with the same check
  used when first publishing a map, so those two paths can no longer leave
  a public map drawing a non-public dataset. A public map that already
  holds such a layer from before this fix now withholds its stored
  thumbnail and social-share image from any caller who cannot read every
  dataset it draws, a terrain elevation layer included; other callers get
  the same 404 as a map with no image, and the share card falls back to
  the site's default image. (#2424)
- Raster data files in STAC and records are linked only for callers who
  may download them. (#2415)
- The chat add-layer tool names a dataset only when the caller can read
  it. (#2421)
- Remote service imports and previews now send GDAL's HTTP requests
  through a proxy that checks every connection against the same address
  policy as the rest of the server, redirect hops included. A failed
  service import reports the exit code and a short cause instead of the
  service's own response text. The worker no longer applies environment
  proxy variables or a GDAL config file (`gdalrc`) to these imports.
  (#2427)
- A web page on another site can now read a public, published point cloud
  (COPC) file or 3D Tileset from the API without credentials, including by
  byte range and with conditional requests. Previously the files carried no
  CORS headers and the range preflight was refused unless the page's origin
  was added to `CORS_ALLOWED_ORIGINS`. Private datasets and credentialed
  requests still follow that allowlist. (#2434)
- A map's thumbnail and share image are no longer captured while its
  raster, hillshade, 3D terrain or raster basemap tiles are still loading,
  which could store a partly painted map. The builder now waits for those
  tiles to settle, and drops the capture if the map was edited, switched
  or saved again in the meantime. (#2435)

### Known limitations

- The optional `cloud-dev` Compose profile pins MinIO images
  (`quay.io/minio/minio`, `quay.io/minio/mc`) that can no longer be pulled
  anonymously, so `docker compose --profile cloud-dev up` fails on a
  machine without them cached (#2407). Default installs do not use the
  profile. A working alternative is to run an S3-compatible server
  separately and point GeoLens at it with `STORAGE_PROVIDER=s3`,
  `S3_ENDPOINT` (a full `http://` or `https://` URL), `S3_BUCKET`,
  `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY`. For MinIO, also set
  `S3_ADDRESSING_STYLE=path`; without it, raster tiles fail because TiTiler
  addresses the bucket as a subdomain of the endpoint. This was verified
  with `bitnamilegacy/minio` for uploads, COG downloads, and raster and
  vector tiles.
- Deleting a dataset while its import is still archiving the original file
  returns 409 for a few seconds instead of failing outright; retrying once
  the archive finishes succeeds. (#2412, #2420)
- Replacing a mosaic (VRT) member whose old COG is kept alive because
  another mosaic still reads it has two open quota gaps: the request-time
  quota check credits the old COG right away, so a replacement that passes
  near the cap can still be refused at publish once the file is actually
  kept; and a VRT registered between the replacement's reader check and
  its publish commit can push the owner slightly over their quota cap
  until the kept bytes are reclaimed. (#2403)
- Presigned S3 URLs, for STAC asset links and presigned uploads, are
  signed against `S3_ENDPOINT`, so a browser or external client cannot use
  them when that endpoint is a container hostname or a private address,
  such as `http://minio:9000` in the `cloud-dev` profile. The COG download
  route already avoids this by streaming or redirecting depending on
  whether presigned downloads are enabled; other presigned surfaces do not
  yet have that switch. (#2408)
- When a mosaic (VRT) member is replaced, the mosaic keeps drawing the
  member's old file until someone regenerates it, and the member's owner
  is charged for that kept file even when another user's mosaic is the one
  still reading it. Whether a replacement should automatically rebuild the
  mosaics that depend on it, and who should pay for a kept file another
  user's mosaic reads, are open product decisions. (#2376)
- Stale-job recovery still spreads its commit, counter and cleanup
  ordering across several callers, the sweep, the admin endpoint, the
  worker and single-job polling, instead of owning it in one module, so a
  new cleanup step needs coordinated edits in each caller. No incorrect
  behavior is known today; this is a maintenance and testing gap. (#2395)
- A VRT regeneration whose commit lands but whose acknowledgement is lost,
  and whose outcome the database probe then reads as inconclusive rather
  than confirmed, still skips purging the catalog cache and refreshing the
  search embedding; the regenerated VRT can serve cached responses and a
  stale embedding until an unrelated write refreshes them. The more common
  case, where the probe confirms the commit landed, is fixed. (#2417)
- If the worker's database connection drops while it is still writing an
  import's archived original to storage, the row lock holding back a
  concurrent dataset delete is released early. The delete can then commit
  and reap the dataset's prefix before the late write lands, leaving an
  orphaned file in storage with no dataset pointing at it. Reaching this
  needs a lost connection during the write and a delete in the same
  window. (#2419)
- On an S3-backed install, an OGC record for a published raster
  (`/collections/datasets/items/{id}` and OGC record search) has no
  thumbnail or overview asset, because the record builder does not pass
  the storage provider its asset resolver needs to presign one. STAC items
  are unaffected. (#2423)
- Operators still have no dedicated action to retry or release a job whose
  archive is held for review; recovery today needs a direct database
  query, documented in RUNBOOK section 9. (#2367)
- <!-- more known limitations added at release -->

## [1.20.0] - 2026-09-18

### Added

- Service refreshes verify source and fetched counts before publication and block
  empty replacements, unknown source counts, and destructive schema changes for
  review. A blocked run can be accepted once only when its source, schema, counts,
  attributes, and geometries match the reviewed result. Refresh history now exposes
  the verification evidence and supports links to older runs.
- Administrators can filter the user directory by one assigned role. The filter is applied before
  pagination, remains in the page URL, and returns to the first page when changed. Password reset
  is disabled with an explanation for identity-provider-only accounts, while local accounts that
  also have a linked identity provider remain eligible. (#2067)

### Changed

- The extension API version is now 10. Catalog extensions must provide
  `verified_refresh_service_task()` so older workers cannot process verified
  refreshes through the ordinary service-reupload task during a rolling deployment.
- Dependency updates: React 19.3, Vite 8.3, terra-draw 1.33, @vis.gl/react-maplibre 8.1.3,
  MapLibre style spec 26.4.2, lucide-react 1.44, react-i18next 17.0.13, Playwright 1.63,
  numpy 2.5.3, alembic 1.19.2, sse-starlette 3.4.11, boto3 1.43.92, and Node 26.8.2 in the
  container images. (#2072 to #2092)

### Fixed

- Large uploads through the production frontend are streamed to the API instead of being copied
  into the frontend container's 64 MiB temporary filesystem. The configured request-size limit
  still rejects oversized bodies, and the API retains its bounded upload staging behavior. (#2064)
- Reusing a rotated refresh credential after its concurrency grace period revokes that device's
  session family, including concurrent rotation branches, without ending sessions on other
  devices. A sign-in discarded after profile loading fails is revoked instead of remaining usable.
  (#2065)
- Late feature, attribute, schema, and metadata responses no longer overwrite newer edits after a
  dataset or account change. Saving a dataset flushes the active multiline metadata field, failed
  feature creation remains retryable, and record modification timestamps advance transactionally
  when record metadata changes. (#2066)
- Timestamp feature fields preserve unchanged database precision, convert browser-local values to
  explicit instants for timezone-aware columns, and retain wall-clock values for columns without
  timezones. Invalid daylight-saving gaps and non-finite numeric values are refused before they can
  be saved as a different value. (#2066)
- A stored browser session whose user record lacks its roles no longer crashes the page on
  reload; the session keeps its token and reloads the profile instead. (#2094, #2095)
- The admin configuration export screen states what the export leaves out: users and role
  memberships, linked sign-in identities, sessions, datasets and maps, and provider secrets and
  certificates. It links to the backup guide for recovering those. (#2097)
- The showcase seed script paces its job polling under the per-second rate limit and runs the
  map thumbnail backfill after a successful seed, so seeded galleries no longer show placeholder
  tiles. (#2093, #2096)

### Security

- The backend container image moves to Python 3.14.7 slim with its operating-system packages
  upgraded in a shared build stage, which removes three fixable critical advisories that Trivy
  reported against `perl-base`. The image build fails if that package falls below the patched
  version, and the container scan job now blocks on the patched stage. (#2061)

## [1.19.1] - 2026-09-12

### Fixed

- A token refresh that failed temporarily, because of a rate limit, a server error or a dropped
  connection, no longer signs the user out of every session. The local session is kept
  while refresh attempts back off for thirty seconds, and a refresh the server rejected ends only
  the local session. A failed sign-in or OAuth completion revokes the account's sessions only when
  the server rejected the credential; an OAuth callback that arrives with an incomplete fragment
  signs out locally without revoking anything. (#2038)
- Re-uploading a file with no geometry over a vector dataset, or refreshing it from a service
  layer that has none, is refused instead of silently turning the dataset into a table. The
  re-upload preview answers with the refusal, a commit that skipped the preview fails its job
  with the same message, and the dataset is left unchanged. The message says to import the file
  as a new dataset instead. (#2031)
- `srid_override` is refused when neither PROJ nor PostGIS knows the EPSG code, instead of being
  accepted and ignored in favor of the detected CRS. A manifest `metadata.crs` with such a code is
  reported for that entry, on a dry run too. (#2032)
- A re-upload preview of a Parquet file over the ingest ceiling reports the ceiling instead of a
  generic 422. (#2043)
- Manifest `metadata.license`, `metadata.organization` and `metadata.tags` are applied to the
  dataset record. Tags merge into the record's theme keywords, compared without regard to case,
  and a later apply never removes one. (#2039)
- The import batch summary counts every layer of a multi-layer fan-out, and each queued layer is
  tracked as its own entry. (#2034)
- The admin jobs list refetches every three seconds while a row is pending or running, so a
  retried job's status updates without a reload. (#2033)
- A job that failed with `internal_error` shows the same sentence in the UI as in the CLI. (#2035)
- Credentials in a URL of any scheme, such as `s3://`, `postgresql://` or `ftp://`, are redacted
  from logs and stored job messages, including a URL embedded in free text or carried inside the
  path, query or fragment of another URL. Before this only `http` and `https` URLs were redacted.
  (#2044)
- The embedding backfill estimate rates the last completed run against every record it walked,
  including the ones skipped for having no embeddable text, which is the population the estimate
  projects. (#2047)
- Under an external connection pooler, the SQL sandbox divides its four concurrent query slots by
  the number of API workers instead of admitting four per worker, and the new optional
  `SANDBOX_QUERY_SLOTS` states the per-process share outright when several API replicas share one
  pooler. (#2045)

### Changed

- The bundled production compose keeps its default of two API workers with no shared rate-limit
  store. The env template and the compose file now say that this counts rate limits per worker
  until `REDIS_URL` points at a shared Valkey or Redis, and the release smoke asserts the startup
  notice that reports it. (#2041)

## [1.19.0] - 2026-09-09

### Added

- A STAC catalog behind an API key can be imported and refreshed. The import and refresh dialogs
  accept a bearer token, a username and password, or an API key under a header name the provider
  chooses, and every read GeoLens makes against the catalog carries it. The credential reaches
  the catalog origin and nowhere else, so an address the catalog advertises on another host is
  read without it. A refresh of a catalog that has needed a credential before is refused up front
  when none is supplied, rather than dispatched to collect a 401. Tiles are still rendered by
  fetching the asset URL without a credential, so an asset that needs one of its own cannot yet
  be tiled, and a refresh reports it as inaccessible. (#1764)
- Simplified Chinese (zh) interface locale, contributed by @cloader, with the STAC-credential,
  URL-import and dataset-distribution strings brought to parity with the other locales. Browser
  language detection maps Simplified Chinese tags such as `zh-CN`, `zh-SG` and `zh-MY` to the new
  bundle by script, while Traditional Chinese tags keep the English fallback. (#1829)
- The admin AI settings panel shows an embedding backfill's progress while it runs, the last five
  runs with their outcome and record counts, and an estimate of how long a run will take before you
  start one, taken from the throughput of the last completed run. Both backfill buttons stay
  disabled while any run is in flight, including one another operator started. (#2025)

### Changed

- Importing a dataset from a file URL downloads in the background instead of holding the request
  open, so a large file or a slow origin is no longer bounded by the proxy read timeout. The
  import page shows the download as ordinary job progress with a cancel control, and
  `URL_IMPORT_FETCH_MAX_SECONDS` sets how long one download may run, defaulting to 30 minutes.
  The endpoint answers as soon as it has validated the request, so its response status is no
  longer always `pending`, and a job's step can now read `downloading`. (#1710)

### Fixed

- Tenant-ownership adoption no longer fails when a role that is a member of a gateway is dropped
  while the run is validating the cluster; the vanished member is skipped instead. (#1913)
- `make dev` preflight now judges a `.env` line whose key is empty or holds a tab the way docker
  compose loads it: a value compose cannot resolve is refused before the build instead of at
  compose load, and a multiline value under such a key no longer fails the check. (#1909)
- A raster replace or a dataset reupload that waited behind a feature edit, column change or
  tile-columns edit wrote back the tile cache version it had read before waiting, so the edit
  committed during the wait was served under a stale tile URL. Both worker swaps now roll the
  version atomically once they hold the catalog row, as the request side has since #1910. (#1911)
- A reupload could fail with a catalog-lock conflict instead of waiting when another operation
  briefly held the dataset's catalog row. The lock budget the table swap sets for its own DDL no
  longer carries over to the wait that follows it. (#1917)
- The import-commit and re-upload-commit doors accepted a service token containing control
  characters or whitespace when the job was an ArcGIS one, or one whose service type was not
  recorded. Both now answer 422 before anything is reserved or staged. WFS and OGC API Features
  commits already refused such a token at the door and are unchanged. (#1755)
- The import-commit door accepted a service token with no length limit of its own, while every
  other service door caps one at 1000 characters. An over-long token is now refused with 422
  before anything is reserved or staged. (#1923)
- The import endpoint published a `strict_cog` raster option no caller could set. The commit
  request body omitted the field, so it was dropped before the raster path ever read it and every
  import converted a non-COG GeoTIFF regardless of what was asked for. The field is now part of
  the published body, and sending `true` fails the job instead of rewriting the file. (#1949)
- Field and query descriptions in the API document, both SDKs and the generated TypeScript types
  cited internal tracker ids as the reason for a limit — "Phase 269 H-24" for a page size,
  "(PERF-N16)" for another — which no reader outside the project can resolve. Those descriptions
  now state the constraint itself. Route and model descriptions carried 47 more of these ids,
  among them security-finding ids published beside the auth, download-token and sharing
  endpoints; those are gone as well, and the sentences around them are otherwise unchanged.
  (#1946)
- A service token refused for control characters or whitespace now answers with the same
  `invalid_service_token` code the other credential refusals carry, so the app and the CLI show
  the token-specific message on every service door instead of a generic validation error. (#1924)
- A reupload whose table swap was finished but whose catalog row was held by another operation
  could wait indefinitely, leaving the dataset's table unreadable for as long as the hold lasted.
  That wait is now capped at 60 seconds, and a reupload that gives up reports lock contention and
  logs how long it waited, having rolled the swap back whole. (#1921)
- A raster replace could hang indefinitely in its final step when another operation held the
  dataset's catalog row. That wait is now capped at 30 seconds, and a replace that gives up
  reports lock contention and logs how long it waited, rather than heartbeating until the
  stale-job sweep reaps it. Waiting for storage-quota accounting stays uncapped, so a replace
  still queues behind another upload by the same owner instead of failing. (#1937)
- A VRT regeneration could hang indefinitely while publishing if a metadata edit held the
  dataset's catalog record. That wait is now capped at 15 seconds, and a regeneration that gives
  up logs how long it waited and whether the budget expired or it lost a deadlock. (#1938)
- The import-commit endpoint published its `token` field as a confirmation token from the preview
  step, with no length limit, while on a service import the server reads that field as the service
  credential and caps it at 1000 characters. The API document, both SDKs and the generated
  TypeScript types now describe and declare what the server reads. (#1931)
- A tile signature minted for a dataset now authorizes its vector and cluster tiles the way it
  already authorized its raster tiles, so a signed link to a dataset that is not yet published
  renders instead of answering 404 on two of the three tile routes. (#1928)
- Vector and cluster tile requests no longer queue without limit when every tile-pool connection
  is busy: a request that waits more than three seconds for one answers 429 with `Retry-After`
  instead of waiting for as long as the client allows. (#1926)
- A malformed vector-tile path now answers 400 however it is malformed. A path missing the `data.`
  prefix, or carrying an empty table name, previously answered 404, which read as a missing
  dataset rather than a bad request. (#1929)
- A file import, service import, reupload, raster import or VRT regeneration that failed while
  another operation held its job row hung there instead of recording the failure, with the
  heartbeat still reporting the job alive. That write is now capped at 10 seconds. A job whose
  write gives up still reports the error that actually failed the job, and the timeout is logged
  separately; the job row itself records nothing and is settled by the stale-job sweep once its
  heartbeat stops, with a refresh's history row closed by the refresh sweep instead. (#1950)
- Creating a layer now checks the geometry type against its allowlist in the service that builds
  the table, rather than only in the request schema. The one route that reaches that service was
  already covered, so nothing that used to work now fails, and no other caller can put an
  unchecked type into the table definition. (#1988)
- Switching tabs on a dataset page now navigates through the router, so the prompt that warns
  about unsaved metadata edits is reliably armed. The page changed tabs by writing the location
  hash directly, which left the guard attached to a navigation the router had not created, and it
  silently did nothing. (#1991)
- `scripts/init-db.sh` now runs against a managed PostgreSQL server as well as the bundled one,
  taking a host and port when either is set. Managed deployments had to paste equivalent SQL
  out of the documentation instead, and that copy had drifted: it omitted the `FOR ROLE` clause,
  which left newly ingested tables in the `data` schema unreadable by `geolens_reader` for anyone
  who adopted the opt-in runtime role. `pg_stat_statements` is now created only where the server
  offers it, so a provider that does not ship it no longer aborts the whole bootstrap. (#1992)
- Host-side database scripts ignore a `.psqlrc` in the invoking user's home directory. A config
  file that turns `ON_ERROR_STOP` off could otherwise let a failed statement pass, so the
  bootstrap, the test-database setup or the backup and restore round trip exited 0 as though it
  had succeeded. (#1995, #2009)
- `.env.example` no longer says that setting an Azure Blob Storage account URL on its own enables
  managed identity. The backend does not carry `azure-identity`, so that configuration
  authenticates anonymously and fails at the first object read rather than at boot. The block now
  documents the two forms the backend supports: a connection string, or an account URL paired
  with an account key. (#836)
- The container scan in the dependency-audit workflow reads the node, python and nginx image tags
  out of the Dockerfile when it runs. It kept its own copy of them, and Dependabot updates only
  the Dockerfile, so a base-image bump left the scan looking at the previous tag. (#1983)
- The frontend and TypeScript SDK dependency audits pass again: their `js-yaml` build dependency
  moved to 4.3.2, and the SDK's override now requires that release. (#1993)
- A query run through the SQL sandbox now reaches the database as the caller wrote it. Binding
  the schema it may read re-serialized the parsed statement, which normalized comments, `AS`
  clauses, `E'...'` literals and casts, and needed a token swap to carry the pgvector distance
  operator through. The rewrite now touches nothing but the schema names, and a statement ending
  in one or more semicolons is accepted instead of failing inside the row-limit wrapper. (#1892)
- A registered-table refresh, a STAC refresh or an analysis run that failed while another
  operation held its job row hung there instead of recording the failure, with the heartbeat
  still reporting the job alive. Those writes are now bounded the way the import, reupload and
  regeneration paths already were. (#1957)
- A VRT regeneration that failed wrote its raster asset and its job row in one transaction, so
  giving up on the job row discarded the asset write with it and left the VRT reporting a rebuild
  that had already ended. The asset settles first, on its own, and is released unless a live
  rebuild still owns it. (#1962)
- Adding a source to a VRT, removing one, or starting a regeneration while another of the three
  is already being admitted now answers 409 `dataset_busy`. Two concurrent calls could both stage
  a generation and both dispatch a rebuild. (#1955)
- Unpublishing a dataset, or making it private, now retires the tile links already handed out for
  it, on the raster, vector and cluster routes alike. A signed tile template minted while the
  dataset was public and published kept serving for the rest of its window. The application
  caches a dataset's metadata for a minute, so the change takes hold within that. Ordinary edits,
  reuploads and replaces leave live templates alone. (#1963)
- Saving a map lays out only as much of the credit line as the image can hold. The export band,
  the thumbnail and the social card each wrapped the whole credit set to discover it was too
  long, then searched for the longest prefix that fits, laying the set out again at every step. A
  map carrying many long attribution strings saves noticeably faster. Nothing changes about which
  credits are rendered, their order, or how the overflow marker counts them. (#1553)
- A task dispatch that fails because the queue is unreachable, or because the dispatch itself
  errors, writes a log record naming which of the two stages failed and the class of the error.
  The only trace before was a field in the 503 response body, which an operator reading server
  logs never sees. (#1755)
- A manifest apply whose quota check or dataset admission ran slowly could have its reservation
  reaped by the stale-job sweep partway through, which surfaced a completed download as a
  generic reservation-lost error. That step is now bounded inside the reservation's own lease,
  and a compare-and-swap that misses logs the row status it saw, so an operator can tell a sweep
  from a cancel. (#2017)
- A retried import is no longer failed a second time in the moment between the retry and the
  queue picking it up. The retry stamps the staging timestamp that both the five-minute stale
  sweep and the two-second status poll age from, which every other return to `pending` already
  did. (#1556)
- An embedding backfill interrupted at either end of its run, in the request that created it or
  in the worker's opening read, releases the single active-backfill slot straight away and
  records why it stopped, instead of holding the slot until the stale sweep. A run that never
  claimed its row says so, rather than reporting that it could not record its outcome. (#1556)
- A raster import that asked for `strict_cog` alongside a non-default `compression`, or alongside
  `resampling`, `nodata_override` or `srid_override`, passed the strict check and was then
  converted anyway. The commit is refused with 422 naming the options that clash, so strict mode
  either verifies the source untouched or fails the job. An explicit `compression` of `DEFLATE`
  is the default and is still accepted. `strict_cog` could not be set at all until #1949, so no
  caller depended on the old outcome. (#1961)
- A multi-layer import whose every layer failed to queue could be left with retry refused for
  good. When the dispatch ran past the five-minute grace for a fan-out with no children yet, the
  stale sweep settled the parent as interrupted before the import could undo its own transition.
  The undo then matched nothing and said nothing, and the job told the user to upload the file
  and pick its layers again. The undo reclaims that row now, and one that still matches nothing
  is logged. (#2016)
- A service import whose worker crashed mid-run left the raw service token in the queue row until
  a later sweep on the API side made the row terminal. The worker's stalled-queue sweep now
  clears the tokens of the rows it has just failed, in the same pass. A purge that fails is
  logged and leaves the row to the API-side backstop, as before. (#1755)
- A search spends one rate-limit token instead of two, as long as both of its requests reach the
  same API worker. The app fires the results and facets requests as an unordered pair on every
  query change and both draw on one bucket, so a user got half the configured searches a minute.
  The facets call now rides on the token its paired results call already paid for, while a
  facets-only caller is still charged. The pairing is held per process, so where more than one
  API worker runs, which is the default in the bundled production compose file, a pair that
  lands on two workers still spends a token each. Two overlapping identical queries also join
  one embedding call rather than each paying the provider, and the global per-address limit is
  charged once per request instead of twice. (#1903)
- A failed import or refresh no longer stores a raw database or driver exception as the reason it
  shows. A bounded catalog wait that expired put the SQL statement and its bound parameters into
  the text the reupload dialog renders. A reason the server did not compose is now stored as a
  generic internal-error code, with the detail left in the server log for that job, and a `PG:`
  connection string echoed back by GDAL has its password field redacted alongside the credentials
  the other scrubbers already caught. (#1953)
- The caches in front of the application key a tile response on the publication counter as well
  as the content version. #2005 stopped the application itself serving a tile to the holder of an
  old template, but an entry stored while the dataset was public and published stayed readable
  from cache. A URL emitted after the transition carries the new counter and so cannot read an
  entry cached before it; a URL someone copied beforehand still reads its own entry until the
  edge cache's lifetime elapses. The application's own vector and cluster cache is closed
  outright, since its key comes from the resolved row rather than from anything the caller sent.
  A CDN told to strip query strings still collapses the versions onto one entry, as it already
  does for the content version. (#2007)
- An ingest failure reason no longer exposes the server's staging path through a GDAL driver
  message. The reason is composed from the recognised failure class rather than trimmed out of
  the driver's own text, and a URL's query string is dropped whatever its parameter names are.
  An unrecognised local-file failure records the tool and its exit status, with the driver's full
  output kept in the structured logs. The CLI job views and the ingest-failure notification
  render the same sentence the web app shows, instead of the stored code. (#2010)
- Replacing a dataset with a file the server cannot read now answers the same 422 and the
  same message the import preview gives, instead of a generic server error. The reason
  recorded for such a file names the file that was uploaded, rather than reporting only the
  tool and its exit status. (#2036)
- Rate limits are counted in one store the whole deployment shares when `REDIS_URL` is set, instead
  of once per API worker, so a configured per-IP or per-user cap is the cap you get rather than that
  cap times the worker count. The paired search request the catalog page makes on every query change
  coordinates through the same store, so it spends one token whichever worker each half lands on. If
  the store becomes unreachable, limits fall back to per-worker counting rather than switching off,
  and a startup log names a deployment that runs several workers without a shared store. (#2018)

## [1.18.1] - 2026-09-05

Security release. Upgrade is a plain image pull; there are no migrations.

### Security

- Uploaded files and archive members that GDAL would treat as instructions rather than data
  (driver documents, and SQLite or GeoPackage schemas declaring virtual tables that reference
  external files) could make the ingest preview and import read local files on the worker or
  contact remote hosts, returning the contents to the uploader. Every local-upload GDAL subprocess
  now runs under an input-driver allowlist derived from the declared upload format, a shared
  safe-env helper that skips pointer-following and network drivers, and a content check that
  identifies archive members by their bytes; the structural test requires all three. Reported by
  the 2026-09-04 security audit. (#1846, GHSA-hrf5-v3cq-frx5)
- The job context Procrastinate attaches to worker log records carried service-import credentials
  in cleartext on installs without a credential store, because the log redactor only scrubbed the
  message string. Structured extras are now deep-redacted, every wire shape of a registered
  credential is scrubbed, and `credential_ref` joins the denylist. (#1844)
- The deprecated `?api_key=` query-string lane authorized every method; it now authenticates
  read-only requests only, as its documentation always said. Header keys are unchanged. (#1845)
- A CQL2 filter with a large IN list made the OGC Features items endpoint rename query binds in
  quadratic time on the event loop, so a handful of anonymous requests could stall the API. The
  rename is a single pass, the compiled bind count is capped, and the filtered items route carries
  its own 10 requests per second per IP limit. (#1845)
- `GET /jobs/by-dataset/{id}` and the VRT generations listing returned another user's job fields
  (error text, who triggered it, warnings) to any signed-in reader of a published dataset; both now
  apply the same provenance gate as the refresh-run history, and a structural test requires a
  disclosure predicate on every route whose response carries those fields. (#1860)
- Minting an embed token snapshotted a map's datasets without a visibility check, so an owner who
  had lost access to a dataset could still mint a long-lived capability for it. The mint now
  applies the same filter as map updates and refuses with 403, matching the map routes. (#1860)
- The OAuth sign-in exchanged tokens and fetched user info through a plain HTTP client rather than
  the redirect-revalidating one, and never validated the endpoints a provider's discovery document
  named. Every OAuth request now goes through the SSRF-safe transport with redirects off, the four
  discovered endpoints are validated before use, and a malformed discovered endpoint is refused
  with the same 503 as a private one instead of a 500. (#1861)
- Service probes reported a blocked redirect as an invalid credential and could echo the
  redirect's hostname, and the ArcGIS preview reported it as an ogrinfo failure; both now answer
  the fixed refusal with one audit row. Three JSON readers lacked the depth guard, so a nested body
  could turn a probe, a source-health check, or a sign-in into a 500. Table discovery listed
  attempt-scoped staging tables as registrable. (#1858)

### Fixed

- Corrupt, encrypted, or unsupported-compression archive members are refused with the same coded
  422 as other unsafe uploads instead of failing the job with an unhandled error. (#1846)
- Deeply nested CQL2 filters return a coded 400 instead of a 500. (#1845)
- A failed token refresh reported success and retried with the dead token, and a refresh that
  failed while another tab had already rotated the token logged the tab out; the AI chat transcript
  in the browser survived logout in the same tab; unsaved dataset metadata drafts, including text
  still open in an editor, followed navigation and could be saved onto the next dataset. (#1862)
- Login page keeps its branding and the site footer at every width and no longer flashes the
  community badge before the edition setting has loaded; the import dropzone headline no longer doubles its
  verb and the success count is pluralised; a map created from a dataset opens on that dataset,
  including when the map loads after the layer; Downloads offers an authenticated download per
  export format; qualitative colour palettes assign distinct colours per category. (#1863)

### Upgrade notes

- OAuth providers configured with explicit endpoint URLs and reachable only through an
  `HTTPS_PROXY` lose that egress: the token exchange and user-info requests now use the same
  connection-pinning transport as discovery, which cannot honour an environment proxy. Discovery-
  configured providers were already in this position. (#1861)
- The embed-token mint refuses a dataset the minter cannot see with 403 instead of 400. (#1860)

- Deployments whose custom clients sent an API key in the query string for mutating requests must
  move the key to the `X-Api-Key` header.
- `.xlsx` and `.kmz` uploads now meet the archive safety checks at preview time rather than only at
  commit; the checks are the same.

## [1.18.0] - 2026-09-04

### Added

- **WFS and OGC API Features service imports now accept a username and
  password, or an API key in a custom header, instead of only a bearer
  token.** The import wizard's Service tab and the dataset refresh dialog both
  offer a method select: none, bearer token, username and password, or a named
  header. The credential is not stored with the dataset: it is validated,
  carried to the worker for that one job, and a refresh still asks for it
  again rather than remembering it. Job arguments carrying it are purged by
  the existing cleanup sweep once the job reaches a terminal state, the same
  way a bearer token's arguments already were. On the backend, the same four
  entry points that already handled a bearer token (probe, preview, commit,
  refresh) now compose the credential into the request GDAL and the OGC client
  actually send, and it is redacted from logs the same way a bearer token
  already was. Operators: this release renames the ingest job queue these
  imports run on to `ingest-auth-v2`. If you ever need to roll back to a
  release before this one, follow the queue-draining steps in RUNBOOK.md's
  upgrade-and-rollback section (§10) first, or affected imports are left stuck
  rather than picked up by the older worker (#1770, #1756, #1760, #1834).

- **Sign in to ArcGIS Online or a Portal for ArcGIS deployment directly from
  the import wizard, instead of pasting a token.** For an ArcGIS FeatureServer
  or MapServer URL, the Service tab and the refresh dialog now offer a
  username-and-password sign-in alongside the existing token field. GeoLens
  exchanges the credentials for a short-lived token through the portal's own
  sign-in service; the password is held only for that one request and cleared
  the moment it settles, success or failure. Repeated sign-in attempts against
  one ArcGIS account, or from one GeoLens user, are rate-limited, since an
  unlimited retry here would let one GeoLens user lock a colleague out of
  their own ArcGIS account (#1757, #1758, #1759, #1820).

- **The CLI can replace an uploaded dataset's data directly.** `geolens
  replace <dataset-id> <file>` wraps the same reupload flow the web app's
  Re-upload dialog already uses: it uploads the file, previews the detected
  layer, SRID and feature count, and asks for confirmation before
  committing. `--layer` picks a layer out of a multi-layer file instead of
  silently taking the first one, `--srid` overrides the detected SRID, and
  `--wait` polls the job to a terminal state and exits non-zero on failure.
  It refuses a dataset bound to a service, a STAC item, or a registered
  table, the same way the web dialog does, and points at `geolens refresh`
  instead (#1767).

- **An admin can reset another user's password.** A "Reset password" action
  on the user row opens a one-field dialog. The login page already told a
  locked-out user to contact an administrator, but until now an
  administrator had no way to actually do it. The reset revokes the
  account's existing sessions, refresh tokens, and API keys, the same way a
  self-service password change already does, so a leaked old password stops
  working immediately. The action is also available on an admin's own row,
  since it is the only in-app way back for an admin who is signed in but
  has forgotten their password (#1741, #1772).

- **A manifest source can declare a checksum to force re-import when a file
  changes under a stable URL.** `geolens apply` fingerprints a manifest
  entry from its declared fields, so a source that always points at the
  same URL, an ETL job's `latest.gpkg`, say, classified as up to date
  forever once imported, with no way to force a refresh short of renaming
  the file. A new `checksum` field on the source now feeds into that
  fingerprint, so bumping it reclassifies the entry for re-import. The
  field is declared, not verified: GeoLens does not fetch the source to
  check the declared digest against the file's actual bytes (#1773).

### Changed

- **The refresh dialog's token hint no longer promises a credential is
  "never stored."** A crashed worker can leave a failed job's arguments
  briefly readable before the cleanup sweep runs, so the copy now says the
  credential is used for this refresh only and is not stored with the
  dataset (#1759).

- **The reported match count on a large feature or record listing can now be
  an estimate, not an exact count.** Native feature listing and OGC Features
  `numberMatched` count exactly up to 20,000 matching rows; past that, the
  response reports the database planner's row estimate instead of paying for
  an exact count on every page. A response carrying an estimate sets a new
  `X-GeoLens-Number-Matched: estimated` header, so a client that needs to know
  can check for it. This is not an OpenAPI or SDK change (`numberMatched`
  keeps its existing place in both response schemas), but it is a contract
  change API consumers should know about: pagination follows the rows GeoLens
  actually fetched, not the reported count, so a `next` link is still reliable
  even when the total beside it is approximate (#1799).

- **`GET /search/datasets/` now declares a raster dataset's projection, grid,
  band, and nodata metadata on its response schema.** `proj:code`,
  `proj:shape`, `raster:bands`, `res_x`, and `res_y` were already computed and
  written onto the response, but were absent from the declared response model,
  so FastAPI silently stripped them before a client ever saw them; every
  compatibility check the map builder's VRT creator ran against those fields,
  CRS, grid alignment, band count, dtype, and nodata, was dead code against
  the real endpoint. The fields are now declared and regenerated
  `backend/openapi.json`, both SDKs, and the frontend's generated API types
  (#1805).

- **Three more error responses are now declared in the OpenAPI contract, both
  SDKs, and the frontend's generated API types.** All three were already
  raised at runtime, only undocumented: 409 on `POST /admin/api-keys/` for a
  pending, suspended, or deactivated target user, and 412 on both `GET
  /datasets/{dataset_id}/export` and `GET /datasets/{dataset_id}/download/cog`
  for a failed conditional-request precondition. No behavior changed; a
  generated client can now see these outcomes in its own types (#1783).

- **A new `DB_STATEMENT_TIMEOUT_SECONDS` setting bounds how long a single
  database statement can run inside an API request, default 300 seconds, 0
  disables it.** Nothing bounded statement execution before this; only
  checkout from the connection pool was bounded, not the query itself. It
  applies to every API transaction (the worker keeps running unbounded, since
  it legitimately runs a single statement for minutes while indexing or
  reprojecting a freshly ingested table). Operators: a query that previously
  ran to completion no matter how long it took now fails after five minutes by
  default; raise or disable the setting if a workload genuinely needs longer
  (#1804).

- **A new `/health/live` endpoint answers the process's own liveness, separate
  from `/health`,** which still checks the database, object store, and cache
  and answers unhealthy if any of them is down. The shipped api container
  healthcheck and the compose healthcheck now target `/health/live`. Operators
  with their own orchestrator and a liveness probe pointed at `/health` should
  move it to `/health/live`: a database, MinIO, or Valkey outage should not
  restart-loop an otherwise healthy api pod, which is what pointing liveness
  at a dependency-readiness endpoint causes. Readiness checks should stay on
  `/health` (#1804).

### Removed

- **Two undocumented search compatibility forms are gone.** `?cql2_filter_lang=...`
  (an alternate spelling of the published `filter-lang` parameter) and a JSON
  `keywords` request body on `GET /search/datasets/` were kept working after
  #1666 corrected the published OpenAPI contract, so a client generated from
  the older contract would not silently break. Both were accepted but never
  published, and the deprecation window has passed since #1666 shipped in
  1.16.0. A client generated from a pre-1.16.0 contract must regenerate
  against the current one. (#1671)

### Fixed

- **Switching import tabs no longer strands an in-progress upload, STAC
  import, or service import.** None of the Upload, STAC, or Service tabs
  kept their work alive across a tab switch: unmounting the form left the
  server's job running with nothing in the UI able to reconnect to it. All
  three now adopt an in-flight or already-finished attempt on remount
  instead of starting a duplicate. The same lane also closed a related race
  on the Upload tab, where a file dropped while a background query was
  still loading could be silently discarded by a fast tab switch (#1763,
  #1834).

- **Refreshing a dataset that needs a credential now fails immediately with
  a clear reason, instead of accepting the request and failing later in the
  background.** A dataset imported with a service token carried no record
  on its own row that it needed one, so a credential-less refresh was
  accepted and then failed inside the worker with copy meant for the
  original import, not a refresh. The refusal now happens at the door
  (#1754).

- **Import job status reliability fixes.** A failed status check on the job
  progress view shown during an active import previously left it spinning
  forever instead of showing an error; it now shows the failure with a way to
  start over or retry. That view can also cancel the job directly now:
  cancellation was previously reachable only from the admin job list and a
  dataset's refresh history, not from the view a user is actually watching
  while the import runs. Cancelling a re-upload while its file is still
  downloading to staging is now honored immediately instead of being silently
  discarded: a lock held for the whole download made every cancel attempt
  during that window fail and roll back the cancellation already recorded, so
  the job ran on for minutes after the user asked it to stop. Client timeouts
  are also raised to match what the server can actually take: a dataset
  re-upload's request used to time out client-side at 30 seconds well before a
  large, up to 500 MB, transfer could finish, and a file or service-import
  preview could similarly be aborted while its 60- to 300-second backend
  operation was still running; both now use a timeout matched to the
  server-side budget. A multipart upload's individual part upload had no stall
  detection at all, so a part stuck on a half-open connection could hang
  forever; it now aborts once progress stalls, rather than waiting on a flat
  deadline that a slow-but-active transfer could miss. An upload abandoned at
  the preview step, the owner simply walks away, is now recorded as cancelled
  instead of failed, so it stops appearing in the admin failed-jobs list for
  work that was never actually attempted. `geolens publish --wait` now exits
  non-zero and reports the real outcome for a failed, cancelled, or timed-out
  job, instead of printing "Published:" regardless (#1774, #1777, #1800,
  #1803).

- **Dataset and OGC API correctness fixes.** The table browser and the OGC
  Features and native feature-list endpoints raised a 500 or 503 for a
  dataset whose column happened to share a name with a SQL keyword (`desc`,
  `order`, `user`, and similar, common in ogr2ogr output from DBF fields),
  and the same endpoints raised a 503 for any property filter on a
  non-text column. Both now work correctly. STAC and OGC `/collections`
  paginated listings had no defined row order beyond the page's own
  contents, so a harvesting client following `rel=next` links could see a
  row twice or miss one; results are now consistently ordered. An OGC
  Records `datetime=` filter also matched every record with no temporal
  extent regardless of the date queried; it now only matches when the
  record's own timestamp does (#1793, #1799).

- **A raster dataset's published STAC metadata now matches the STAC Raster
  Extension's own shape.** A locally ingested raster serialized its band
  nodata value as a numeric string instead of a number, and a remotely
  described Cloud-Optimized GeoTIFF could publish an empty `raster:bands` band
  object instead of omitting one GeoLens has no data for; both violate the
  extension's schema and could break a strict STAC consumer such as pystac or
  rio-stac reading the item (#1803).

- **Editing a feature with an unclosed polygon ring no longer poisons every
  later bounding-box read of the dataset.** The write path validated
  geometry with a library that silently repairs an unclosed ring, then
  stored the caller's original, unrepaired GeoJSON. Every later request
  whose bounding box touched that feature raised an unhandled server error,
  reaching anonymous viewers of public datasets too. Feature writes now
  store the repaired geometry (#1780).

- **Map builder save conflicts are handled correctly instead of silently
  overwriting another editor's changes.** A save that failed because
  someone else had changed the map's layers in the meantime was misread as
  an unsupported request and escalated to a full overwrite of the server's
  layer set, undoing the other editor's work. A stale save now refetches
  the map and retries with the reconciled layer list instead (#1794).

- **Three more map builder rendering bugs are fixed.** Deleting one of two
  layers that share a deduplicated data source left the deleted layer's map
  graphics behind: no stack row, no legend entry, unclickable, and still baked
  into any capture taken afterward. A layer styled with per-category icons
  rendered every feature with the fallback icon below zoom 10, snapping to the
  correct icon only once zoom 10 was reached. And a layout or visibility edit
  made during a basemap swap could be dropped entirely, or replayed out of
  order once the swap settled, so a toggle made and then reverted during the
  swap could still land on the map showing the wrong state (#1794).

- **Two line-drawing and editing bugs are fixed.** A line layer's gradient
  could be edited into a non-ascending stop order, which maplibre-gl rejects
  outright and drops the whole gradient expression rather than the one bad
  stop; stop positions are now kept strictly ascending as they are edited. And
  the undo history kept while drawing or editing a feature grew without any
  limit, so a long drag or a long editing session held an ever-growing stack
  of snapshots in memory; it is now capped (#1795).

- **Admin settings fixes.** The Appearance tab's "Show Powered by GeoLens"
  toggle sent the wrong settings key and always failed with a 400. Two
  metadata option lists, update frequency and sensitivity, offered values the
  database rejects outright, so picking one lost an entire batch of staged
  metadata edits to an unhandled server error with no indication which field
  caused it; both lists now only offer values the database accepts. Saving
  only the login page's privacy-policy link, with no other branding change
  alongside it, silently saved nothing while still reporting success, because
  the save helper only ever forwarded one of the two branding fields it
  declared (#1769, #1776, #1790).

- **Accessibility fixes across the admin console and map builder.** The
  destructive button and badge styles failed WCAG contrast in dark mode.
  Several controls, including role selects, basemap toggles, and filter
  inputs, had no accessible name for a screen reader. The admin API key
  list silently hid any key past the first 50 and could reorder between
  refreshes (#1782, #1805).

- **Drawing and search state no longer leak between users signing in and
  out in the same browser tab.** A logout followed by a login with no page
  reload could leave the previous user's in-progress edit target, selected
  feature, or typed search carried into the next signed-in session (#1761).

- **Raster tile and export reliability fixes.** A vector tile query with no
  defined row order beyond its feature cap could return a different result on
  every rebuild, so different app servers could serve inconsistent tiles for
  the same request; tile queries are now consistently ordered. The dataset
  export endpoint no longer holds a pooled database connection open for the
  full duration of the conversion, which could otherwise starve other requests
  during a large or slow export. Every export format, GeoParquet included, is
  now bounded to the same deadline as the edge proxy's read timeout, instead
  of a synchronous export running for up to an hour behind a ten-minute proxy
  window. The raster tile proxy had the same connection-pool problem on a
  smaller scale: it held its database connection open across up to three
  30-second attempts against Titiler, so an anonymous caller varying the tile
  cache-busting parameter could hold a connection for well over a minute and
  starve unrelated requests in the same worker; the connection is now released
  before that upstream call (#1781, #1785, #1791, #1804).

- **Two data-loss bugs in the raster and VRT publish path are fixed.** A lost
  commit acknowledgement or a cancellation during a raster replace or VRT
  publish could leave the terminal cleanup believing the publish had failed,
  so it deleted the storage objects the already-committed dataset row now
  pointed at, leaving the dataset naming bytes that no longer existed with no
  way in the product to restore them. Separately, on a local-storage install,
  a worker-side validation failure (a lowered upload size limit catching a
  file already queued, for example) deleted the user's only copy of the
  uploaded file instead of leaving it in place (#1784).

- **A registered PostGIS table now picks up writes made outside GeoLens
  again.** The render column GeoLens derives for a registered table was only
  ever written once, at registration. A row moved, deleted and reloaded, or
  reloaded wholesale by an owner's own ETL job, went invisible on every map,
  tile, export and query that reads that column, with no error anywhere.
  Refresh now re-derives it, so the fix arrives the next time the dataset is
  refreshed, including after the owner's tool drops and recreates the table
  outright (#1823).

- **Registering a PostGIS table whose geometry column is not named `geom`
  is now refused with a clear reason, instead of silently cataloguing it as
  a non-spatial table.** `ogr2ogr -f PostgreSQL` names its geometry column
  `wkb_geometry` by default, which made the most ordinary way of loading a
  table into the data schema produce a dataset that rendered nothing and
  explained nothing. GeoLens now looks for a geometry column under another
  name and, if it finds one, names it in the refusal and points at the fix
  (#1740).

- **Replacing a dataset's file can no longer silently overwrite a service or
  STAC binding that changed underneath it.** A replacement started against a
  dataset bound to an upload is refused up front if the dataset is bound to
  a remote source instead, but that check only ran once, before the file was
  staged. If the dataset's origin changed in the time it took a person to
  review and confirm the replacement, the commit went through anyway and
  silently rebound the dataset to the uploaded file. The commit now
  re-checks the origin immediately before it takes effect and refuses if it
  no longer matches what the client last saw (#1821).

- **The CLI stops looping between "logged in" and "please log in again"
  when the OS keyring refuses a write.** When a bearer token landed in the
  credentials file because the keyring write failed, a companion refresh
  token could still end up in the keyring, so the next command read half a
  session from each location and never converged. The refresh token now
  follows the bearer token to wherever it actually landed (#1815).

- **A refused service preview returns a clear, coded error instead of a
  generic server failure.** Preview requests that failed for a known reason,
  such as a cross-origin redirect, an SSRF refusal, or a malformed
  credential, could still fall through to a plain 500 if the failure didn't
  match one of the narrower cases already handled. Every documented refusal
  reason now maps to its own 4xx status and message (#1833).

- **Several map-editing bugs from an internal audit are fixed:** a layer
  saved at zero opacity came back fully opaque; `POST /maps/import` had no
  cap on the number of layers it would accept; a filter with no size cap
  could be stored and re-serialized on every read at several megabytes; a
  filter with no depth cap crashed the write with a 500 during validation,
  before it was ever saved; a layer's zoom range and popup configuration
  were both lost on export and re-import; and a deleted map's thumbnail and
  social-preview image were never removed from storage. The map gallery
  listing also no longer scans the entire layer table to compute per-map
  layer counts, which showed up as measurably slower gallery loads on
  catalogs with many maps and layers (#1801).

- **Backup and restore operational fixes.** Offsite S3 backup copies were
  never pruned, so a long-running instance with S3 backups enabled grew that
  bucket without bound; they now follow the same retention as local backups.
  The weekly database dump and the staging archives used during a restore
  are now written atomically (to a temporary name, then renamed on success),
  so a container killed mid-write can no longer leave a truncated file that
  the retention pruner or a later restore mistakes for a good backup
  (#1798).

- **`scripts/restore.sh` no longer restarts the api and worker against a
  database a failed restore left half-populated.** A hard `pg_restore` failure
  or a failed post-restore grant reconciliation left the database
  `--clean`-dropped and only partly repopulated, with no ACLs re-applied, but
  the script's cleanup step restarted the api and worker regardless, and their
  boot-time migration run then applied against that wreckage. The restart now
  runs only once `pg_restore` has succeeded (or exited with the expected
  `--clean --if-exists` warnings) and grant reconciliation has run and been
  verified; a failed restore leaves both services stopped with an explicit
  message instead (#1798).

- **Two more upgrade-safety fixes.** `scripts/upgrade.sh` now rebuilds the
  database image when its Dockerfile is synced from the release, so a release
  that bumps the PostGIS or pgvector base actually takes effect on upgrade
  instead of silently continuing to run the previous image, which could leave
  a migration depending on the newer base failing mid-run with no earlier
  warning. And a failure propagating a commercial extension's migration paths
  at boot now aborts the migration run instead of only logging the error and
  continuing, which previously let `alembic upgrade heads` report success
  while silently applying only the core schema and skipping the extension's
  own migrations (#1798).

- **CLI and TypeScript SDK reliability fixes from an internal audit.** CLI
  requests now time out instead of hanging indefinitely against an
  unresponsive host; `geolens login --api-key` now clears a stale session
  token instead of leaving it to silently outrank the new key; a stored
  refresh token is now used to renew an expired session on `geolens status` as
  well as `whoami`, instead of only the latter. On the TypeScript SDK side,
  `createGeolensClient()` now builds a client scoped to each call instead of
  reconfiguring one shared module-level client, so two concurrent callers, a
  client built per request in a Node server, say, no longer overwrite each
  other's base URL, bearer token, or API key on the object the first caller is
  still holding (#1802).

- **A WFS or OGC API Features header token outside the accepted character set
  is now refused before any credential is spent.** Import commit and reupload
  commit used to accept such a token, stash it as a single-use credential, and
  only have the worker refuse it once the request reached ogr2ogr, burning
  the credential for nothing; service preview used a weaker check and
  accepted a token commit would later reject. All three doors now return the
  same 422 the refresh door already gave, before anything is staged or spent
  (#1752).

- **The ArcGIS import preview now shows the layer's feature count**, the same
  number probe already reported but preview previously left blank.
  Separately, the GDAL bearer-token header file used during import now
  lives on a container-private tmpfs instead of an untracked spot in the
  system temp directory, so it disappears the moment the container
  restarts and is never archived by the job that backs up the staging
  volume. The worker clears any file a crashed run left behind at its own
  next boot; it runs no periodic sweep of its own, and the API's periodic
  sweep looks at its own container's tmpfs, not the worker's, so it cannot
  reach one (#1751).

- **Several small service-import fixes from an internal audit.** The service
  token field in the import wizard, the reupload dialog, and the refresh
  dialog no longer invites a password manager to offer to save it or fill in
  the signed-in admin's own password. An ArcGIS sign-in failure now shows the
  same clear message a WFS auth failure already did, instead of falling back
  to a generic "Access denied." The token help text no longer points at the
  ArcGIS `generateToken` HTML form, which no longer renders; it explains the
  API-key and `client=referer` alternatives instead. And a layer picker no
  longer collapses two same-named layers from one service into a single row
  (#1750).

- **The optional `cloud-dev` profile's Valkey cache now actually starts.** It
  tried to drop from root to its own user with a capability its own
  `cap_drop: [ALL]` had already removed, so it exited immediately on every
  install that enabled the profile, silently leaving `REDIS_URL` unset.
  Valkey now runs as its own user from the start, skipping the privilege drop
  it could never complete (#1747).

- **PostgreSQL's own log directory no longer grows without bound inside the
  data volume.** Log rotation was enabled with no filename pattern, rotation
  age, or truncate-on-rotation setting, so the collector rotated files but
  never reclaimed them. Logs now rotate daily, truncate on rotation, and are
  capped at 7 files regardless of volume; RUNBOOK.md's server-logs section
  describes the new bound (#1783).

- **A failed vector file import, service import, or VRT build now notifies
  the operator the same way a failed raster import or re-upload already
  did**, if `notify_on_ingest_failed` is on. The four ingest tasks had grown
  separate copies of the failure-write logic, and only the raster and
  re-upload copies ever sent the notification (#1784).

- **Two storage and database leaks from a hard worker crash are now cleaned
  up instead of surviving forever.** A raster or VRT ingest that wrote its
  COG, quicklooks, or VRT to object storage and was then killed before its
  terminal commit left those objects unreferenced by any row and unreachable
  by any existing sweep; the job row now records the keys it is about to
  write, and the periodic and startup recovery sweeps reap them once the job
  is confirmed not to have landed. A hard kill after an analysis
  `materialize` commit left the same gap for the output table it had just
  created; both sweeps now drop an output table nothing ever adopted (#1803).

- **Worker process metrics and a completed-job counter that had read zero
  since the initial release are fixed.** The worker never started the RSS
  and connection-pool metric collectors the API process already runs, even
  though it hosts GDAL/ogr2ogr and carries a much larger memory limit.
  Separately, `geolens_jobs_completed_total` was derived from counting rows
  in a status the worker's own retention setting deletes before they can be
  counted, so the metric, the matching RUNBOOK entry, and the "Job
  throughput" Grafana panel never moved. It is now incremented at the job's
  terminal transition instead. A finished queue job that failed, was
  cancelled, or was aborted was also never purged from the job-queue table;
  it now follows the same `INGEST_JOBS_RETENTION_DAYS` window the ingest-jobs
  mirror already uses (#1804).

- **Three admin-configurable settings that had no admin UI control now have
  one.** `semantic_search_rate_limit` and `basemap_proxy_rate_limit` had no
  environment-variable fallback at all, and `email_verification_required`'s
  own docstring claimed the admin UI was the only way to set it; all three
  are now exposed on their respective settings tabs. Separately, the SAML
  provider admin page was gated on a coarser permission check than the API
  behind it enforces, the same drift already corrected for the Settings tabs
  by an earlier fix; it now uses the same mode-aware check (#1805).

- **The map builder's Share panel now explains a refused public toggle.**
  Turning a map public while it still holds non-public dataset layers was
  refused by the API with a 400, but the panel could not parse the response
  and swallowed it, so the toggle appeared to do nothing. The refusal now
  renders as an inline message under the visibility control, names the
  datasets that block it, and is announced to screen readers; the duplicate
  generic error toast no longer also fires for the same failure (#1841).

### Security

- **The ArcGIS token GeoLens sends on its own probe, preview, count, and
  pagination requests now travels as an `X-Esri-Authorization: Bearer`
  header instead of a `?token=` query parameter,** so it no longer appears
  in a request URL or in the HTTP client's own request-log line, which
  redaction runs too late to see. Esri's own header name is used rather than
  the standard `Authorization`, because a portal behind a Web Adaptor with its
  own web-tier authentication (IWA or PKI) consumes the standard header before
  ArcGIS ever sees the request; if a portal still answers such a request with
  an HTTP 401 or 403, GeoLens retries once with the query form on the same
  origin.
  An ArcGIS Server older than 10.5.1, read from the service's own
  `currentVersion`, keeps the query form outright, since it does not read a
  bearer header at all. The GDAL fetch that pulls the feature data itself is
  unchanged and still uses the query form: the worker's header file only
  accepts a base64url-shaped token, which an ArcGIS token is not guaranteed
  to be, and that path was already redacted from job arguments and error
  text. A single function now builds the count-query URL everywhere it is
  needed, rather than three copies each composing it slightly differently.
  Also: an SSRF refusal encountered while probing an ArcGIS service now
  reaches the caller instead of degrading to a generic "unhealthy" answer,
  and the query-form fallback now registers its token with the log scrubber
  the same way the header form already did (#1840).

- **ArcGIS sign-in attempts are now counted before the credential is sent,
  not after.** A sign-in request cancelled mid-flight could previously go
  uncounted against the rate limit even though the password may already
  have reached ArcGIS, understating how many attempts were actually made
  against an account. This release adds migration `0058`, which adds a
  `user_scope` column to the sign-in attempt ledger; it runs automatically
  as part of the normal upgrade (#1820).

- **A service token could remain readable on a failed import or re-upload job
  row until the next cleanup sweep.** A worker that failed a job dispatched
  with a WFS, OGC API Features, or ArcGIS credential left the token in the
  job's stored arguments, since only a successful job's row was deleted. Both
  tasks now strip their own token on any terminal failure, and the periodic
  stale-job sweep strips it from any row a crashed worker left behind (#1753).

- **Two more sensitive query parameters are now redacted from logs and
  stored source URLs.** `authkey` (ArcGIS) and `maxar_api_key` (Maxar) join
  the existing `api_key` and `token` entries, closing a gap where either
  could appear in the clear in a stored service pointer or a composed GDAL
  query string (#1830).

- **`restore.sh`, `check-env.sh`, and `upgrade.sh` no longer read `.env` by
  shell-sourcing it.** Shell-sourcing runs the file as a script, so an
  operator-typed value containing a bare space, a backtick, or a `$(...)`
  sequence, an admin password prompt accepts any of those, ran as a command
  with the operator's own privileges instead of being read as a value. All
  three scripts now read only the keys they need through a dedicated parser.
  RUNBOOK.md's own restore and role-rotation instructions, which told an
  operator to source `.env` directly, are corrected to match (#1798).

- **The embed viewer no longer sends the signed-in user's session token
  with raster tile requests.** A bare embed link, no embed token, opened by
  a signed-in user on the same browser leaked that user's own bearer token
  to raster tile requests, defeating the anonymity an embed view is
  supposed to guarantee. The raw embed token is also now redacted from
  generated diagnostic reports (#1795).

- **A revoked embed token could still be served from cache for a request
  racing the revocation, or during a Redis outage.** A request that read the
  token as still active in the instant before a revocation committed could
  cache it again as valid, and a token cached during a Redis outage could
  survive a revocation issued once Redis recovered. Both are now fail-closed:
  a revocation now wins the race and survives an outage on either side. This
  release adds migration `0057`, which adds the revocation-tracking table
  backing this; it runs automatically as part of the normal upgrade (#1796).

- **A password over 72 bytes could crash the login endpoint, and the same
  input could crash-loop the API container on first boot.** bcrypt hashes
  at most 72 bytes and raises rather than truncating; `/auth/login` and the
  change-password endpoint took an unbounded password straight to the
  hasher, and an operator-generated `GEOLENS_ADMIN_PASSWORD` longer than 72
  bytes made the API container fail to start at all. An over-long password
  is now treated as a non-match rather than a crash, and the same bound is
  checked at boot for the admin password. The CSRF cookie also gained the
  same duplicate-cookie hardening its paired refresh-token cookie already
  had (#1796).

- **CORS could be tricked into trusting a client-controlled Host header.**
  When an incoming request's Origin failed the configured allowlist, both CORS
  resolvers fell back to reading the request's Host header instead of
  refusing, and the proxy forwards Host verbatim, so a request naming an
  arbitrary Host both failed and passed the allowlist check on the same call.
  The fallback no longer runs after an explicit rejection (#1796).

- **Two OAuth and SAML sign-in gaps closed.** Signing in through an OAuth or
  OIDC provider no longer creates an account while self-service registration
  is disabled: JIT provisioning never read the "Registration enabled" switch,
  so an operator who added a provider without also restricting it by email
  domain had, in effect, open signup, and any account at that identity
  provider could sign in and be created as a viewer, who can list and export
  every internal dataset. Existing users are unaffected. Separately, an
  installation using the group-role-mapping extension now re-evaluates an
  OAuth-mapped role on every login instead of binding it once at account
  creation. Before this, the mapping could only add a role, never take one
  away: removing someone from a mapped group at the identity provider now
  revokes the GeoLens role that membership had granted (#1796).

- **Service tokens no longer appear in plaintext in application logs.**
  httpx's own request logging and Procrastinate's worker job logging both
  wrote the composed request URL or job arguments at INFO, including the
  token, past the existing structured-log redaction, which only inspected
  known field keys rather than the rendered message text. Both loggers are
  now scrubbed (#1749).

- **Application error logs no longer leak query values or share-link tokens.**
  Database errors logged the full failing statement together with its bound
  parameters, which the existing log redaction could not see because it only
  inspects known field keys, not rendered text. A 500 or a database outage on
  a shared-map link also logged its share token in the clear, unlike the
  access log line beside it, which has redacted it since #821. Both are now
  redacted (#1804).

- **Vector tiles could return columns outside a dataset's declared column
  allowlist.** The `cols=` request parameter was documented as bounded by the
  dataset's `tile_columns` allowlist, but actually unioned any column past it,
  so a client could read a column the allowlist was meant to keep out of the
  tile. It now only ever narrows the projection the allowlist already permits.
  Operators with a narrow allowlist and a data-driven style keyed on a column
  outside it will need to add that column to the allowlist (#1804).

- **Dataset CSV downloads are hardened against spreadsheet formula
  execution.** An attribute value written by anyone with edit access to a
  public dataset reached an anonymous downloader's CSV file byte for byte;
  opening it in Excel or a similar tool could execute the value if it parsed
  as a formula. A cell that could be read as a formula is now escaped; an
  ordinary negative number is left alone (#1804).

- **Private Cloud-Optimized GeoTIFF downloads no longer stay valid for an hour
  after the token that authorized them expires.** The signed redirect for a
  COG download was valid for a flat hour regardless of the caller's own access
  token, so a private or internal dataset's download URL, once issued, kept
  working long after the short-lived token behind it should have. The signed
  URL's lifetime is now capped to what remains of the caller's own token
  (#1804).

- **The SQL sandbox closes several parsing edge cases that could bypass its
  access checks or leak a query in an error response.** A handful of
  PostgreSQL's built-in functions, `user`, `current_role`, and similar,
  parsed in a shape the access allowlist did not recognize as a function
  call, letting them slip past it. Some malformed SQL raised the wrong
  exception type and reached the client as a raw 500 with the full query
  logged. A query ending in a `--` comment could also be spliced with
  GeoLens's own row-limit wrapper in a way that broke the limit (#1797).

- **AI chat trust-boundary fixes.** The chat surface's `query_data` tool sat
  behind the same permission as the hardened raw-SQL endpoint but skipped its
  capacity limit, self-join cap, and row and column caps; it now shares all of
  them. Dataset content reaching the model, including sample values from
  another user's public dataset, and every tool result handed back to the
  model are now fenced as untrusted data with an explicit instruction that it
  cannot be treated as an instruction, closing a cross-user path into a
  prompt-injection surface (#1797).

- **AI chat quota and error-disclosure fixes.** A chat request that failed,
  timed out, or was cancelled after already spending provider tokens recorded
  no usage against the caller's daily AI token budget, so a caller who could
  reliably force one of those outcomes could exceed it for free; usage is now
  recorded on every exit path. Error responses also no longer leak raw
  exception text, including SQL statements and AI-provider connection details,
  to the browser (#1797).

- **Two raster and VRT worker hardening fixes close resource-exhaustion
  paths.** Generating a quicklook for a malformed or adversarially crafted
  Cloud-Optimized GeoTIFF could read an unbounded array into memory; the read
  is now clamped to a fixed multiple of the target size. A stalled remote
  raster source could hang a worker indefinitely during VRT metadata reads and
  quicklook rendering, a hazard reintroduced after an earlier fix; GDAL
  connect and read timeouts are applied again on those paths (#1803).

- **The admin-configurable global rate limit now actually limits by caller.**
  It was keyed by client IP and URL path rather than IP and endpoint, so a
  caller could multiply their effective budget by varying a path parameter, a
  dataset id or a tile coordinate, that the route table was supposed to fix in
  place, not the limiter (#1785).

- **Two more gaps let an anonymous caller cost more than the deployment's rate
  limits allow.** The `/api/tiles/raster-proxy/` URL answered every request
  with no rate limit at all, bypassing the one nginx enforced on the same
  handler's other URL spelling. And the vector tile `cols=` parameter fed
  unvalidated into the tile cache key, so a wide public table could be cached
  under an unbounded number of keys for the one set of bytes those requests
  actually returned, evicting legitimate tiles from the cache on a Valkey-less
  install (#1785).

## [1.17.0] - 2026-08-30

### Added

- **Cancel a running import or refresh.** Imports and dataset refreshes can now
  be cancelled while they are pending or in flight, from the refresh history on
  a dataset's source panel and from the admin job list. A cancelled run stops
  before anything reaches the live table: the finalize path is fenced on the
  job's attempt, so a worker that finishes after the cancel commits rolls its
  swap back rather than publishing data the user already walked away from.
  Existing data and version history are left untouched, and the cancel lands in
  the audit log. Asking twice is harmless. The job's owner can cancel, so can an
  admin, and so can the dataset's own owner, which means a stuck job can always
  be cleared by someone with a stake in the dataset (#1677, #1709).

- **Import a dataset from a file URL.** A new File URL tab on the import page
  takes an HTTP(S) link to a data file, fetches it server-side, and hands it to
  the same preview and commit pipeline an upload uses, layer picker and raster
  branch included. Plenty of public data is published as a stable link rather
  than a file you keep on disk. The URL goes through the same SSRF checks as
  every other outbound fetch and is re-checked on each redirect hop. The size cap
  is enforced per chunk as the body streams, so an origin that lies about its
  length, or simply never stops sending, cannot get past it. Once staged, the
  file faces the same extension, content-sniff and quota checks as a direct
  upload (#1705, #1708).

### Fixed

- **Published-package verification no longer races the release it verifies.**
  The workflow triggered off the SDK, CLI and MCP publishes, then polled five
  minutes for a GitHub Release and GHCR images that land much later: the release
  waits for the prod compose smoke to boot the published images and run the audit
  suite. On 1.16.0 the automatic attempts gave up more than two minutes before
  the release existed, so every release needed a manual rerun that then passed
  trivially. Each check now runs off the trigger that can actually satisfy it,
  and resolves the exact tag under test instead of falling back to `latest`
  (#1707).

## [1.16.1] - 2026-08-28

### Added

- **Instance setting to restrict public visibility to admins.** A new
  `restrict_public_visibility` setting (default off, General tab): when
  enabled, non-admin users can still create and edit content, but any request
  to mark a dataset, map, or import `public` is refused with a clear 403.
  Enforcement runs server-side through one shared gate at every
  visibility-writing surface — dataset metadata, map save, STAC import,
  ingest commit and fan-out, register, VRT create, and manifest apply — and a
  structural test walks the route table so a new visibility-accepting handler
  cannot ship ungated. The UI hides or disables the Public option for
  non-admins with a note. Existing public content is untouched. Built for
  open-SSO instances such as the public demo, where anonymous-facing search
  facets otherwise accumulate whatever visitors mark public (#1691, #1704).

- **STAC items now advertise their origin assets.** A dataset imported by
  reference from a remote STAC catalog stores the source item's data asset
  (the COG href) and serves it on GeoLens's own STAC items beside the tile
  asset, clearly roled `data` vs `visual`, so generic clients — stac-browser,
  the QGIS STAC plugin, rio-viz — can actually read pixels from items GeoLens
  republishes. A successful refresh repairs existing by-reference datasets
  idempotently, which doubles as the backfill (#1692, #1703).

### Fixed

- **PMTiles basemaps render again.** The shared tile request transform
  absolutified every URL that did not start with `http`, and MapLibre runs
  `transformRequest` before its custom-protocol dispatch, so a `pmtiles://`
  basemap source became `http://<origin>pmtiles://...` and never reached the
  protocol handler — every PMTiles basemap added in 1.16.0 failed to render
  with a "Failed to construct Request" error. Only site-relative paths are
  absolutified now; scheme-carrying and protocol-relative URLs pass through
  untouched (#1696).

- **Browsers can consume public exports cross-origin.** The export and COG
  download routes now answer CORS preflights and carry Access-Control
  headers: anonymous requests get the wildcard treatment with the range and
  conditional request headers allowed and `Content-Range`, `Accept-Ranges`,
  `Content-Length`, `ETag`, and `Content-Disposition` exposed, while origins
  listed in `CORS_ALLOWED_ORIGINS` keep the API middleware's explicit-origin
  credentialed policy untouched — the API stays authoritative and the edge
  only fills the anonymous gap. A browser page on another origin can now
  point the pmtiles protocol or DuckDB-WASM straight at a live export URL
  (#1698, #1701).

- **Exported map images derive attribution from MapLibre's live state.** The
  credit band in saved thumbnails and share images now reads the renderer's
  own used/usedForTerrain flags rather than approximating them from
  visibility and zoom, falling back to the previous model when those
  internals are unreachable. Deduplication and joining now match the
  on-screen control, and embedded object/embed/iframe/video markup in
  attribution HTML gets the same accessible-text treatment as images
  (#1553, #1702).

## [1.16.0] - 2026-08-27

### Added


- **Server-side CQL2 filtering on feature collections.** OGC API Features
  clients can now send `filter=` (with `filter-lang=cql2-text` or
  `cql2-json`) on `/collections/{id}/items` and the server evaluates it in
  SQL, ANDed with `bbox` and the property-filter extension. Until now a
  spec-driven client had to download every feature and filter locally. Each
  collection also gains a `/queryables` endpoint derived from the live
  database schema, published with `additionalProperties: false`, so the
  advertised property set always matches what filter validation accepts.
  The conformance document now declares Part 3 queryables/filter plus CQL2
  advanced comparison and basic spatial functions, which is exactly the set
  QGIS 3.44+ checks before pushing its filter expressions to the server
  instead of filtering client-side; a regression test pins that set so it
  cannot silently regress (#1674, #1680).

- **Four more upload formats: FlatGeobuf, KML, KMZ, and zipped File
  Geodatabase.** The GDAL build in the worker has read these all along — they
  were simply never on the accepted-extensions list, so an upload was refused
  at the door. `.fgb` uploads store `source_format = 'fgb'` (a new value in
  the `chk_datasets_source_format` constraint); `.kmz` is recorded as `kml`,
  one format in two containers; and a `.zip` is now recorded as `fgdb` rather
  than `shapefile` when it carries a `.gdb` directory, which also stops the
  Shapefile DBF field-name-truncation warning from firing on a File
  Geodatabase that has no DBF. Replace-in-place accepts the same four.
  Upload-time content checks came along: FlatGeobuf's 8-byte magic is
  verified directly (puremagic has no signature for it), a KMZ goes through
  the same zip-bomb checks as any other archive, and a `.kml` must at least
  open an XML tag.

- **PMTiles export.** Any vector dataset can be exported as a single
  PMTiles archive of MVT tiles and hosted from a static file server or
  object store, with no tile server involved. The tile pyramid's depth
  adapts to the dataset's extent (a citywide dataset gets street-level
  zoom 14, a global one stops at zoom 8) so archives stay a sensible size.
  The format appears everywhere other exports do: the export menu, DCAT
  distributions, and STAC/OGC assets, with existing datasets backfilled
  (#1686).

- **FlatGeobuf export.** The export menu, DCAT distributions, and STAC/OGC
  assets gain `fgb` alongside GeoPackage, GeoJSON, Shapefile, CSV, and
  GeoParquet, with a backfill for existing spatial datasets. Served as
  `application/vnd.flatgeobuf`, the vendor type the format's maintainers
  proposed (#1681).

- **PMTiles basemaps.** A basemap URL can now be a PMTiles archive, either
  `pmtiles://https://...` or a bare `https://....pmtiles`, such as a
  protomaps world build or a GeoLens PMTiles export. The admin settings
  form probes the archive header before saving and rejects a vector
  archive that has no style to render it with. Together with PMTiles
  export this closes the offline loop: export a dataset, drop the file
  behind any static host, and point a basemap at it, no tile server and
  no API key (#1688).

- **The CLI manifest accepts the new vector formats.** `geolens apply`
  manifests can now declare FlatGeobuf, KML, KMZ, and zipped File
  Geodatabase sources, the same four formats the upload doors accepted in
  this release, so scripted and version-controlled ingest is not weaker
  than the browser path (#1694).

- **A failed upload now leaves a trace, and a way to report it.** UploadForm
  calls the presign, PUT, direct-upload POST, preview/detection, commit, and
  commit-fan-out endpoints directly from a plain try/catch instead of through
  a TanStack mutation, so none of their failures ever reached the shared
  problem-reporter tap in main.tsx: a broken CSV just showed an error with
  nothing recorded anywhere a user could report. Each of those calls now
  reports its own failure into the same buffer (status, error text, and
  filename only, never the file body or a presigned URL's signature),
  including a 2xx response with a malformed JSON body and a preview rejection
  that isn't an `ApiError`, both of which used to fall through the reporting
  entirely. A failed file's row now also carries a "Report this problem"
  action that opens the reporter pre-scoped to Import / Ingestion. Also
  fixed: the error text on the first, or only, staged file in a batch was
  invisible, because its row started expanded by state even though
  upload-failed rows have no expand panel to show.

### Changed

- **Anonymous visitors can report problems too.** The in-app problem reporter
  (error-triggered floating button + wizard) was gated to signed-in users, but
  error capture already runs for everyone and the report itself is a prefilled
  GitHub issue that needs no GeoLens session. On a public instance most
  traffic browses anonymously, so a visitor who hit a broken map had no way to
  say so. The gate is removed; the button still appears only after an error is
  captured.
- **`https://` links in the site banner are clickable.** The admin-configured
  announcement banner rendered its text as plain escaped text, so a URL in it
  could only be retyped. Matched `https://` URLs now render as anchors
  (new tab, `rel="noopener noreferrer"`); everything else stays escaped text,
  so banner content still cannot inject markup.


- **Multi-layer files say what they contain.** A File Geodatabase or
  GeoPackage holds layers, not sheets; the import review now uses the
  right word for each container, shows an "N layers" badge, and "Import
  all" respects the layer selection instead of ignoring it (#1685).

### Security


- **Service tokens are leased, not stored, at every import door.** The
  refresh door has handed ArcGIS service tokens to the worker through a
  one-use Valkey lease since 1.13; the first-import and reupload doors
  still wrote the raw token into durable job-queue arguments, where a
  failed or queued job held it in plaintext until the retention purge,
  while the import UI promised tokens are "never stored". All three doors
  now behave the same way, keyed on what the install has: with a
  credential store configured the token is stashed under a one-use
  reference the worker consumes; if the stash fails the request is
  refused with a 503 rather than silently downgraded; and an install with
  no store configured keeps the previous durable-argument behavior, now
  logged. This also fixes a latent bug where an import with no run rows
  would lose its lease after 900 seconds (#1689).

### Fixed

- **A database hiccup no longer narrows which file types you can upload.**
  Both upload doors tolerate a failed settings lookup by falling back to a
  built-in extension list, and that list was frozen at the formats available
  when it was written. GeoParquet has been missing from it since GeoParquet
  import shipped, so during exactly the transient failure the fallback exists
  to survive, a `.parquet` upload was refused for a reason no operator had
  configured. Both fallbacks now read the configured default. A narrower list
  was never the safer one: the extension check gates nothing by itself, since
  content validation, the size limit, and the storage quota all still run.

- **The API contract now describes what the server actually accepts and
  returns.** Three things in the generated OpenAPI schema described FastAPI's
  defaults where the app overrides them, and anyone generating a client
  inherited all three. Validation failures were declared as
  `HTTPValidationError` on every operation with request validation, while the
  server has always answered `application/problem+json` with a `ProblemDetail`
  whose `detail` is a single string. `keywords` was declared as a JSON request
  body on a GET rather than the query parameter it is. And `filter-lang` was
  published under its internal name `cql2_filter_lang`, so a generated client
  sent a parameter the handler never read and its filter language was silently
  ignored. All three are corrected on `/search/datasets/` and
  `/collections/datasets/items` (#1666).

  SDK users: the generated surface changes shape — `body` becomes `keywords`,
  `cql2_filter_lang` becomes `filter_lang`, and `HTTPValidationError` is gone.
  Regenerating is the fix, and nothing needs it urgently: the server still
  accepts both the old `cql2_filter_lang` spelling and the old JSON-body
  `keywords`, so a client built against the previous contract keeps working
  unchanged. Neither legacy form is published, and both will be removed in a
  future release — a request body on a GET in particular is not reliably
  forwarded by proxies and CDNs.

- **A raster open-failure error no longer echoes the internal staging path.**
  Deferred from #1640, which fixed the vector side: when a corrupt or
  unopenable raster upload reached `rasterio.open`, `IngestJob.error_message`
  carried the raw rasterio message verbatim — e.g. `'<path>' not recognized
  as being in a supported file format.` — leaking the internal
  `/app/staging/<uuid>_...` path instead of the original upload filename.
  Any `RasterioIOError` raised by that open call (unrecognized format,
  corrupt/truncated IFD, missing file, ...) is now replaced with a short
  message built from the upload's original filename instead (e.g. `Could not
  open 'survey.tif' as a raster dataset — the file may be corrupt,
  incomplete, or not a valid GeoTIFF (.tif) file.`); the full rasterio
  message still reaches structured logs at error level, and a failure raised
  by anything other than the open call itself keeps its real message
  unchanged.


- **Refreshing a large ArcGIS layer pages like importing one.** Refresh
  performed a single unpaged fetch and trusted the server's paging
  metadata, exactly what the import path's guarded loop exists to
  distrust (servers that misreport pagination support, sparse object IDs,
  transfer limits). A short result could then swap in cleanly as a
  silently truncated dataset. Refresh now runs the same guarded
  `resultOffset` loop as import, and a connectivity probe failure now
  stamps `last_checked_at` so a failing source is visibly stale rather
  than frozen at its last success (#1678).

- **Exported map styles import back.** `GET /maps/{id}/style.json` emits
  `sprite` in MapLibre's array form, but import only accepted a string,
  so a style document GeoLens itself produced failed re-import with a
  422. Import accepts both forms now, a test pins the full
  export-import round trip, and the export operation's previously empty
  response schema now names the MapLibre Style Specification and the one
  guarantee beyond it (#1679).

- **A broken migration overlay now fails the migration run.** When an
  installed edition overlay's migration provider failed to load,
  `alembic upgrade heads` logged an error, skipped that overlay's entire
  revision chain, and exited 0, so a deployment pipeline gating on the
  exit code reported a partial schema as a successful migration. Both
  failure classes now raise; a Community install without overlays is
  unaffected (#1668).

- **Single-worker installs no longer restart on a request quota.**
  uvicorn's `--limit-max-requests` is a rolling worker recycle only when
  the multiprocess supervisor exists; with `UVICORN_WORKERS=1` (the
  documented small-VM tuning) hitting the limit exited the whole process,
  which surfaced as a clean unexplained container restart and a ~17
  second outage roughly every 13 hours under ordinary monitoring
  traffic. The flag is now applied only when there are at least two
  workers (#1687).

- **Container logs are bounded.** The production compose file pinned no
  log rotation, so a long-lived container's json-file log grew without
  limit. Every service now caps logs at three 50 MB files. Existing
  deployments pick this up on the next `docker compose up -d` after
  pulling the change; a plain restart is not enough (#1690).

- **Anonymous downloads work for public rasters, not just vectors.** A
  public, published vector dataset could be exported anonymously, but the
  COG download for an equally public raster answered 401 unless the
  caller first minted a download token, which broke "open this raster in
  QGIS" for exactly the datasets meant to be showcased. The route's
  access checks were already correct; the dependency above them refused
  anonymous requests before those checks ran. Anonymous requests now
  reach the same public-visibility gate the vector path uses (#1693).

## [1.15.1] - 2026-08-24

### Changed

- **An upload that was never started is now `cancelled`, not `failed`.** Ask
  for a presigned upload URL and walk away, and the job row sat `pending` until
  the stale sweep marked it failed with "pending too long (never queued)" — a
  state that reads, in the admin jobs list and in the failed-jobs count beside
  it, exactly like an ingest that broke. Nothing was ever attempted for those
  rows, so they now settle `cancelled` with "Abandoned: upload was never
  completed", at all three places that can settle them: the background sweep,
  the status poll, and a worker's startup recovery. Only that class moves.
  Every other never-queued job keeps reporting `failed` — including a service
  or URL import whose dispatch never landed, because retry is offered on failed
  jobs and taking that away would cost a recoverable job its recovery. The
  cleanup pass counts cancellations apart from failures, so an operator reading
  a sweep's audit entry sees what it actually did, and the import view stops
  polling a job once it settles cancelled instead of asking for its status
  every two seconds for the life of the tab. No schema change: `cancelled` was
  already a permitted job status (#1556).

### Fixed

- **GeoPackage exports are now byte-deterministic under load.** Two exports
  of unchanged data could still hash differently after `normalize_gpkg_timestamps`
  ran on both, because SQLite's own file-change-counter header fields
  (offsets 24–27 and 92–95) are incremented by transaction *count*, not by
  content, and ogr2ogr's write path can commit a different number of
  transactions between two otherwise-identical builds under CI load. That
  broke the export artifact cache's byte-determinism gate (#1532): a
  contested selection refuses every range request, so it silently disabled
  range-serving for the default export format whenever this fired. GPKG
  normalization now also stamps those two header fields with a value
  derived from the file's own normalized content, after the SQLite
  connection closes: identical exports still land on the identical value,
  but two exports of different data no longer collide on the same one
  (#1633).
- **Low-bit-depth rasters (NBITS < 8) no longer fail COG conversion.**
  LULC and palette rasters commonly pack 1/2/4-bit samples into a rasterio
  `uint8` container, via GDAL's `IMAGE_STRUCTURE` `NBITS` tag, which lives
  at the band level rather than the dataset level. The COG converter picked
  a `PREDICTOR` from the dtype string alone, so it handed `gdal_translate` a
  `PREDICTOR=2` the tool hard-refuses on anything outside 8/16/32/64-bit
  samples, failing the whole conversion step and the ingest job with it.
  This is what broke `Peshawar_City_LULC_2050.tif` on the demo.
  `convert_to_cog` now checks each band's actual bit width before deciding
  whether a predictor creation option is safe to pass.

- **A corrupt vector upload no longer shows a raw GDAL diagnostic dump.**
  When ogr2ogr or ogrinfo couldn't open an uploaded file — a corrupt or
  incomplete GeoPackage, Shapefile, or similar — the stored and displayed
  `IngestJob.error_message` was GDAL's raw stderr verbatim: either a 100+
  line driver enumeration or SQLite's own corrupt-database diagnostics,
  both including the internal staging file path. Both failure shapes are
  now recognized and replaced with a short message built from the original
  upload filename, e.g. "Could not open 'march.gpkg' as a spatial dataset —
  the file may be corrupt, incomplete, or not a valid GeoPackage (.gpkg)
  file."; the full stderr still reaches structured logs at error level, and
  every other ogr2ogr/ogrinfo failure keeps its real message unchanged
  (#1640).

## [1.15.0] - 2026-08-23

### Added

- **The MCP server is published to the official MCP Registry.** Each release
  now registers `geolens-mcp` in the community registry
  (`io.github.geolens-io/geolens`) alongside the PyPI publish, so MCP clients
  that browse the registry can find the GeoLens server without knowing the
  package name (#1623).

### Changed

- **The map engine is now maplibre-gl 6.5.0.** The frontend moved off the
  5.x line, whose last release was 5.24.0, onto v6. The upgrade is
  behaviour-preserving for saved maps: Mercator and terrain rendering are
  pixel-identical to 5.24.0, and globe maps differ only within tile-timing
  variance. Two internal migrations came with it. The tile worker is now
  registered explicitly, since v6 ships it as a separate ESM file instead of
  inlining it, and missing sprite images resolve through
  `setMissingStyleImageResolver` rather than a notify-only event, which
  removes the intermittently absent icon that the old listener could produce.
  A new smoke test asserts that vector tiles are actually requested, a
  property no existing test covered, so a dead tile worker can no longer pass
  the suite (#1624).

- **The layer opacity slider fades polygon and line layers as one surface.**
  A vector layer has two opacity controls: the Style Editor's per-feature
  `fill-opacity`/`line-opacity` and the master slider. The builder multiplied
  them into a single per-feature value, so wherever two features in the same
  layer overlapped the overlap drew darker, and a layer at 50% was never
  uniformly 50%. The master now drives maplibre-gl v6's `fill-layer-opacity`
  and `line-layer-opacity`, which composite the whole layer once after the
  per-feature pass; per-feature opacity is written as stored. Polygon outlines
  take the same route, so shared edges stop double-darkening. Point, cluster,
  heatmap and raster layers have no such property in v6 and keep the previous
  multiply (#1625).

### Fixed

- **Exported style.json honours the layer opacity slider.** The primary fill or
  line layer copied its paint through verbatim and never applied `layer.opacity`,
  while the outline, extrusion and icon companions did — so a layer faded in the
  builder rendered fully opaque in a shared or embedded style. The export now
  folds the master opacity into `fill-opacity`/`line-opacity` (multiplying a
  number, wrapping an expression) instead of emitting the v6 `-layer-opacity`
  keys, which every maplibre-gl before 6 rejects at load. The stored per-feature
  value travels in the layer metadata so importing a GeoLens export gives back
  both tiers unchanged, and a style authored for v6 with `fill-layer-opacity`
  imports onto the layer opacity instead of being dropped (#1626).

- **Object-valued feature properties render as JSON in the map popup.** A
  feature property holding an object or array (a JSON column, a nested
  attribute) rendered as the literal text `[object Object]` when clicked,
  while the accessible data panel already rendered the same value as JSON
  text. Both components now call one shared formatter, so an object or array
  property renders the same way in either place (#1627).

- **Editing an attribute cell no longer loses what you typed.** The dataset
  Data tab rebuilt its column definitions on every render, and because
  TanStack Table renders a column's `cell` function as a React component type,
  that rebuild remounted every cell instead of re-rendering it. An open cell
  editor was reset to the stored value, so a save started from a re-render —
  the map above finishing its load, a background query settling — wrote
  nothing and showed nothing: no update, no rejection message, the editor just
  closed. Column definitions are now stable, so an in-progress edit survives
  unrelated renders, and a value the backend or the type check rejects stays
  in the box to be corrected (#1628).

## [1.14.2] - 2026-08-21

### Added

- **S3 storage works without static keys.** With `STORAGE_PROVIDER=s3`, boot
  validation demanded `S3_ACCESS_KEY_ID`/`S3_SECRET_ACCESS_KEY` even when the
  environment carried ambient AWS credentials, so keyless setups — EKS with
  IRSA or Pod Identity, ECS task roles — could not start at all. The validator
  now accepts an ambient credential source (a web-identity role or a container
  credentials URI) in place of the static pair, while a half-configured pair
  is still rejected. The storage layer and GDAL already resolved the SDK
  default chain; the validator was the only thing in the way (#1616).

### Fixed

- **Vector ingest works against a TLS-verified database.** Under
  `DATABASE_SSL_MODE=verify-full`, the CA certificate reached asyncpg as an
  SSLContext but never reached ogr2ogr, whose libpq connection string carried
  no `sslrootcert` — so every vector ingest failed certificate verification
  while the rest of the app connected fine. The ogr2ogr and Procrastinate
  connection strings now carry the same TLS parameters as the API path, values
  are quoted and escaped per libpq rules, and percent-encoded credentials are
  decoded to match what SQLAlchemy sends (#1617).
- **The operator runbook covers managed-database and object-storage restore on
  Kubernetes.** The backup/restore runbook assumed the Docker Compose stack;
  restoring a chart deployment — RDS point-in-time restore, the Secret
  cutover, GitOps-owned releases, S3 object-version promotion, and the full
  managed-storage prefix layout — is now drilled and documented, including the
  recovery asymmetry table for what a database-only restore does and does not
  bring back (#1618).

### Security

- **CI dependency audit unblocked.** pip 26.1.2 — a transitive dependency of
  the audit tooling, not of GeoLens itself — matched the newly published
  PYSEC-2026-3721 advisory and failed every strict audit run; bumped to
  26.2.1 (#1619).

## [1.14.1] - 2026-08-20

### Added

- **The login privacy-policy link is now a per-instance setting.** Every
  self-hosted login and register page linked to getgeolens.com's privacy
  policy, which describes our data practices rather than the operator's. The
  link now comes from a `privacy_url` setting on the General tab (or the
  `PRIVACY_URL` environment variable) and stays hidden until one is set, so an
  instance never shows another operator's policy to its users by default
  (#1592).

### Fixed

- **Metric-buffer questions in chat stop failing at the sandbox.** Asking for a
  buffer in metres made the assistant reproduce a 3 000-character PostGIS
  expression character for character, and it got that wrong often enough that
  roughly every other such question came back as a refused query rather than an
  answer. The assistant now writes a short call and the server renders the
  expression itself, so the shape can no longer be wrong (#1589).
- **A bare `/api` no longer redirects to `http://<host>:8080/api/`.** The
  shipped nginx answered the slash redirect with an absolute `Location` built
  from the container port and plain http, which behind a TLS edge sent clients
  to an unreachable address. It now emits a relative `Location: /api/` (#1597).
- **Anonymous catalog search answers cross-origin browser requests.** The
  read-only `/search/datasets` and `/search/facets` routes sent no
  `Access-Control-Allow-Origin` to an origin outside the allow-list while the
  OGC Records and STAC routes did, so a static page could query the standards
  surface but not native search. They now get the same credential-free
  wildcard, with a preflight that advertises only the `GET` they answer; the
  authenticated saved-search routes are unchanged. Both CORS policies also
  expose `Retry-After` on a 429 and send `Vary: Origin`, so a cross-origin
  caller can read the retry window and a caching proxy in front of the API
  keys its entries by origin. The shipped nginx ignores that header on its
  raster-tile cache, whose CORS value is a static wildcard for every caller,
  so tiles stay one cache entry per tile instead of one per embedding site
  (#1596, #1602, #1605).
- **A force reseed no longer breaks the demo links the examples gallery
  depends on.** `scripts/seed-showcase.py` now pins the four externally
  linked showcase maps and the meteorites dataset: `--force` repairs the
  Sentinel map in place and keeps every pinned row's UUID and share links,
  `--prune`/`--prune-userdata` hard-keep them, and a new `--force-pinned`
  says exactly what it destroys before an operator uses it (#1607).
- **Default extension ports match their Protocol signatures.** Four default
  port methods and two default AI-provider stream methods had drifted from the
  parameter names their Protocols declare, so a keyword caller or an overlay
  forwarding by name hit a `TypeError` against the default. The signatures are
  now pinned by a structural test (#1590).
- **A falsy non-string sent for `public_app_url` or `public_api_url` is
  rejected instead of clearing the value.** JSON `false`, `0`, `[]` or `{}`
  silently cleared the configured URL; only `null` and an empty string clear it
  now, and anything else is a 422.

## [1.14.0] - 2026-08-18

### Added

- **Rendered map images carry attribution.** Exported PNGs, map thumbnails
  and social preview cards drew no credits at all, not the basemap's and not
  the datasets'. Every rendered image now carries the full credit set,
  wrapping to as many lines as it needs rather than truncating a provider
  name; credits that cannot be turned into text are counted in an explicit
  "+N more" marker rather than dropped, and nothing is ever painted outside
  the frame (#1486, #1541).
- **`HEAD`, byte ranges and conditional requests on the COG download.**
  `HEAD` returned 405, which left GDAL `/vsicurl/` unable to open a dataset
  without fetching it whole. The route now answers `HEAD` from object
  metadata on every backend, serves ranges bound to one representation
  through a strong ETag, honours `If-Match`, `If-None-Match` (including `*`
  on a row with no stored digest) and `If-Range`, and issues one object-store
  read per range instead of one per megabyte (#1528, #1540, #1554, #1574).
- **Dataset exports are served from a cached artifact.** Every request to
  `/datasets/{id}/export`, including every byte-range probe, used to run a
  fresh conversion, so one GDAL open cost roughly ten conversions and could
  splice two different artifacts under one URL while the data changed. The
  artifact is now built once per dataset, format, filter set and data
  version, and every range is a slice of that stored object under a strong
  ETag; a range against a stale artifact, or against a selection where two
  different artifacts are still live, gets a fresh full response, never a
  splice. A bare range that starts at byte 0 is honoured on the very first
  build too, because GDAL's first request is `Range: bytes=0-16383` and it
  gives up on a whole-body 200; that leading slice is refused only while a
  different artifact for the same selection was served within the last two
  freshness windows. `If-Match`, `If-None-Match` and `If-Range` are honoured
  on both the cached and the rebuilt path. Freshness is a fixed 60 s window plus the
  upload time, so a write that misses the cache-version bump costs at most
  that much staleness, never a wrong download; the cache holds at most
  8 GiB and reclaims after four hours. GeoPackage and zipped Shapefile
  exports are byte-deterministic for unchanged data (the per-conversion
  timestamps ogr2ogr stamped are normalized), so unchanged data hashes the
  same twice. The export and COG download routes are excluded from gzip in
  the app and in the bundled nginx, because a compressed 200 and a raw 206
  cannot share one validator (#1532, #1582, #1585).
- **A map thumbnail can be produced without a browser.** `scripts/` gains a
  backfill for maps a browser never opened, which on a seeded instance was
  every private map (#1501).
- **Cookie-mode auth headers are declared in the OpenAPI document.**
  `X-GeoLens-Auth-Mode` and `X-CSRF-Token` are now operation parameters on
  the login, refresh and logout routes rather than prose, so generated
  clients see them (#1498, #1496).

### Changed

- **An API key or token that cannot be resolved now returns 401 on every
  endpoint that reads credentials.** It used to get a 401 from the eight OGC
  and STAC detail routes and be discarded in silence by the other 58
  handlers, which answered 200 with the public subset. That response looks
  exactly like a catalog holding nothing more, so a client whose key expired
  overnight kept working against a quietly smaller view of the data. Which
  answer you got depended on which route you hit, so the behaviour could not
  be documented. Requests that send no credential are unaffected and still
  get the public view.

  Three cases sit outside the rule. `POST /auth/logout` accepts a dead access
  token, so a session whose token has already expired can still be cleared. A
  request that a capability authorized on its own is served and the unrelated
  dead credential is ignored rather than refused, so an embed viewer with a
  stale browser session still renders: a valid `X-Embed-Token`, or a valid
  signed tile template (`sig`, `exp`, `scope`). An invalid or missing one puts
  the request back under the rule. And a shared-map link that is unknown or
  revoked still answers 404 or 410 for every caller, because no credential
  could have made that link work (#1518, #1524, #401).
- **The admin embedding regenerate runs on the job queue.** A full
  regenerate used to run inside the HTTP request and outgrow the 600 s edge
  timeout at roughly 59,000 records, after which the operator saw a 504 while
  the server kept working, and a retry started a second concurrent
  regenerate. The endpoint now returns a job id immediately, the run happens
  on the queue, PostgreSQL enforces one active regenerate at a time, and the
  audit trail records exactly one terminal outcome per run whichever actor
  closes it (#1542, #1550, #1556, #1575).
- **Stored embeddings record the configuration that produced them.** Rows
  used to carry only the model name, so one model behind two endpoints, or
  at two widths, was two vector spaces under one label and semantic search
  could compare across them and return well-formed nonsense. Each stored
  vector now carries a fingerprint of the model, dimensions and endpoint
  that produced it; semantic search, related items, the non-force backfill
  and the admin coverage panel all filter on the live configuration's
  fingerprint, so rows from another configuration are invisible rather than
  wrong. Rows written before this release keep matching on model name alone
  until they are regenerated; upgrading changes nothing an operator sees and
  triggers no re-embed. Search's candidate scan uses pgvector's iterative
  scan so a catalog holding foreign rows cannot starve the live ones. Related
  items compare against the anchor record's own model and fingerprint, so a
  record embedded under an older configuration still finds its neighbours
  among rows of that same configuration, and a record with several stored
  vectors anchors on the one search would use (#1546, #1578, #1580, #1583).

  Overlay authors: `EXTENSION_API_VERSION` is now 9, bumped twice in this
  release. `CatalogPort` gained a required `resolve_embedding_config`,
  `generate_embedding` takes the resolved configuration as a pin,
  `get_record_embedding` returns the row's model and fingerprint alongside the
  vector, `get_embedding_distances` takes that pair as two required keyword-only
  arguments, and `get_nearest_record_ids` takes the caller's already-read
  anchor — the vector and that pair together, in one required `anchor` keyword —
  instead of reading one for itself.
- **A force embedding regenerate no longer deletes before it can finish.**
  It used to commit `DELETE` of every embedding before generating anything,
  so any abort after that point left the catalog with no vectors. Old rows
  are now replaced per batch inside the same transaction that writes the
  new ones, and vectors for records the run could not embed are reclaimed
  once at the end, against a database-clock cutoff taken before the run
  read its records, so a vector the ingest path wrote during the run
  survives it. The run's `created` count is the number of rows written
  (#1549, #1581, #1584).

### Fixed

- **The embed snippet boots and renders a map.** It could not start, and
  retried at roughly 60 requests a second while failing (#1515, #1520).
- **A domain-locked embed token delivers its layers.** Setting
  `allowed_origins` produced a token that returned zero layers and 403 on
  every tile, because the API compared against an origin browsers never send
  from a framed document. The lock is enforced by `frame-ancestors` at the
  document layer, as it always was; the API now accepts the deployment's own
  configured origin. Setting a lock while `PUBLIC_APP_URL` is unset or points
  at loopback is refused up front instead of failing on every later request,
  and every URL handed to someone else is built from the configured public
  origin rather than the admin's current hostname (#1531, #1548).
- **`PUBLIC_APP_URL` is validated the same way on both doors and both
  sides.** The environment path never ran the validator, so a value ending in
  `/api`, an IPv4-mapped IPv6 literal, or a loopback address other than
  `127.0.0.1` could reach the share panel and build links that could not
  open. Both the environment and the admin setting now apply one rule, the
  frontend applies the same rule, and dot segments in the path are resolved
  the way browsers resolve them before the `/api` check (#1555, #1576).
- **A missing raster dataset answers 404 instead of 204.** An absent dataset
  was indistinguishable from an empty tile (#1516, #1523).
- **`HEAD` on the dataset export route no longer returns 405**, which had
  hung GDAL (#1513, #1522).
- **A force embedding backfill can no longer delete vectors it cannot
  regenerate.** The model, its dimensions and its endpoint are resolved once
  and pinned for the run, verified past the settings cache before anything is
  deleted, and re-checked around every provider call so a change landing
  mid-run stops the run rather than writing vectors into a space the live
  search will not match (#1511, #1519, #1525, #1539).
- **A backfill stops when the embedding column moves by any route.** An
  admin width change was already caught through settings; a column altered
  by hand, restored from a dump, or left half-rebuilt now stops the run at
  the first batch and names the width, instead of retrying every record
  against a column that can never accept it. An already-wrong column is
  caught before the first batch is written, and one bad vector still costs
  one record rather than the run (#1533, #1579).
- **Changing the embedding model publishes its dimensions atomically.** A
  reader between the two writes saw a model paired with the previous model's
  width (#1529, #1538).
- **Settings cache keys for one save are evicted together**, closing a window
  where paired values could be read mismatched (#1543, #1547).
- **A failing backfill no longer costs more than a succeeding one.** Every
  failed record rendered a full traceback with the SQL parameters inline,
  which under the development log renderer cost close to a second per
  record; a per-record failure now logs one compact, credential-redacted
  line and the traceback once per exception type per run (#1544, #1577).
- **Browsing the catalog works in storage-denied browser contexts.** An
  unguarded `sessionStorage` read threw and left the landing page's browse
  action dead (#1527, #1535).
- **A rejected audit row can no longer destroy the caller's mutation.** Each
  audit sink runs in its own savepoint, so a row the database rejects rolls
  back alone (#1491, #1497).
- **The builder never persists a blank auto-captured thumbnail.** A capture
  taken before the first frame painted stored a solid fill; the crop is now
  measured before upload and a blank one is skipped (#1502, #1504).
- **Embedding coverage stats and Generate Missing agree with search.** Both
  are scoped to the active model, so a model swap no longer reports full
  coverage from rows search cannot use, and Generate Missing selects the
  records that actually lack a usable vector (#1503, #1505, #1506, #1510).
- **`seed-showcase.py --force` repairs the Matterhorn showcase** instead of
  dying on the manifest re-push (#1508, #1509).
- **The interactive latency alert no longer fires on bulk traffic** (#1517, #1521).
- **Release notes announce when they fall back to the commit log** instead of
  doing it silently (#1530, #1534).
- **Basemap attribution help text no longer calls the field optional** for
  XYZ tile providers that require credit (#1499).

### Internal

- A structural gate now fails the build on any unguarded
  `sessionStorage`/`localStorage` access under `frontend/src` (#1536, #1545).
- Removed a salted-hash seed that made a raster replace test flaky under
  `pytest-xdist` (#1526, #1537).
- An embedding backfill test asserted on the batch the anomalous record
  landed in, which on a shared worker database depends on how many records
  earlier tests left behind; it now asserts on the shape of the retry
  (#1587).
- Playwright refuses to run from a linked worktree without
  `E2E_ALLOW_WORKTREE=1`, because the dev stack always serves the main
  checkout (#1492).
- CI gates the committed README screenshot dimensions (#1500).

## [1.13.1] - 2026-08-14

### Added

- **Dataset attribution is persisted and displayed.** Attribution supplied
  at manifest ingest used to stop in the job metadata; it now lands on the
  record, comes back through the catalog API, and renders in the map's
  attribution control wherever the dataset is drawn (#1477, #1472).
- **Globe projection gets an atmosphere and a space background.** Maps
  saved with the globe projection render MapLibre's sky atmosphere and a
  deep-space backdrop behind the sphere, in both the builder and the
  viewer; mercator maps are unchanged (#1474, #1488).

### Fixed

- **Multi-color line symbology icons render again.** The layer list,
  sidebar, and legends drew a blank icon for every line layer with banded
  or graduated colors, because a zero-height bounding box disables the
  icon's gradient under the SVG default units. The gradient now uses
  user-space coordinates (#1494).
- **A logged exception can no longer pin the API event loop.** Production
  tracebacks are logged plain instead of through the rich renderer, which
  could spend minutes rendering a single traceback while the loop served
  nothing else (#1490).
- **Date fields in a dataset PATCH no longer 500 the request.** Audit
  details are serialized in JSON mode, so date-typed metadata fields
  write cleanly instead of failing the whole mutation (#1489, #1484).
- **Standards endpoints serve HEAD wherever the preflight advertises it.**
  A browser client that preflights a HEAD against a standards path was
  told it is allowed and then got a 405 (#1478, #1470).
- **DCAT feeds publish real raster access surfaces.** COG-backed rasters
  published a bare object-storage key as their distribution URL; raster
  and VRT datasets now list working access URLs (#1475, #1469).
- **Upgrades pull new images before stopping the app, and restore it if
  the upgrade fails.** The outage window no longer includes image
  download time, and a failed upgrade brings the previous release back
  up (#1476, #1467).

## [1.13.0] - 2026-08-13

### Security

- **Browser sessions now authenticate refresh with HttpOnly cookies and CSRF
  protection.** Refresh tokens move out of localStorage into an HttpOnly
  cookie scoped to the auth routes, with double-submit CSRF enforcement on
  the two routes where the cookie authenticates. The cookie flow is an
  explicit opt-in header, so CLI, SDK, and direct API consumers keep the
  byte-identical body-token contract. Logout is now a real server-side
  security event that revokes every refresh token and invalidates
  outstanding access JWTs (#1446, #1302).
- **Revocation gains a time-scoped horizon.** Refresh-token lookups and
  access-JWT validation refuse any credential issued at or before the
  user's last full revocation, an ordering-independent backstop layered on
  the existing `token_version` machinery. Logout, password change, and
  SAML-to-local conversion all stamp it (#1458, #1455).
- **The login/revocation serialization the horizon backstops is pinned by a
  deterministic test.** A login racing a logout either commits first and is
  revoked or completes wholly after it as a clean successor; the test
  forces the interleaving on observed lock state, never timers, so it
  cannot pass vacuously (#1460, #1459).
- **Tile serving refuses cached authorization for datasets that no longer
  exist.** The tile path re-checks dataset liveness before honoring a
  cached authorization decision (#1454, #1451).
- **Ingest can no longer resurrect a deleted dataset's tile cache by name.**
  Freed table names are retired in a persistent tombstone set consulted at
  registration and name generation (#1444, #1443).

### Changed

- **Deleting a registered dataset detaches it instead of dropping the
  table.** The catalog row, grants, tiles, and caches are removed while the
  operator's physical table survives; datasets GeoLens ingested itself are
  still dropped in full. The delete dialog says which will happen (#1453,
  #1452).
- **Tombstones now record what was freed.** Retirements carry the freed
  relation's oid and the prior owner; detaches that leave the table
  standing are recorded in a sibling `detached_relations` table, so future
  ownership-aware re-registration has the identity it needs (#1457, #1456).
- **The extension API version is now 7.** Overlay packages built against
  earlier versions must be rebuilt before deploying this release (#1444).
- **The admin data table is on react-table v9** (#1445, #1407).
- Dependency updates across the backend and frontend (#1447, #1448, #1449,
  #1450).

### Fixed

- **Raster tiles now send CORS headers.** External map clients that fetch
  tiles (MapLibre GL, the ArcGIS Maps SDK for JavaScript, OpenLayers) can
  consume GeoLens raster tiles cross-origin; out-of-extent empty tiles
  carry the same header, and the value is a static wildcard so tile caches
  can never replay a per-origin decision (#1465, #1464).
- **Auto-generated vector-tile distributions no longer claim OGC:WMTS.**
  The XYZ template is labeled `XYZ`, with payload semantics in `format`
  and `media_type`; a migration relabels existing auto-generated rows and
  leaves user-authored distributions untouched (#1466, #1463).

## [1.12.0] - 2026-08-12

### Added

- **Coding agents can now query dataset contents through the MCP server.**
  A hardened read-only SQL endpoint exposes the NL-to-SQL sandbox directly:
  queries run against the caller's RBAC-scoped table allowlist with the
  sandbox's statement validation, row, byte, and timeout caps, and the MCP
  server surfaces it as a `query` tool alongside the existing catalog reads
  (#1406).
- **Chat query results can be saved as datasets from the builder.** The
  result-preview overlay a chat query renders in the map builder now has a
  save path that materializes the preview into a real dataset (#1403).
- **Predicate chat queries offer a layer-filter follow-up.** When a chat
  answer is a predicate over a layer's features, the panel offers applying
  it as that layer's filter instead of leaving the answer stranded in the
  transcript (#1402).
- **Distributions can be reordered around a primary.** The dataset page's
  distributions list gains a set-primary control, and writing a new primary
  demotes the incumbent instead of leaving two rows both claiming it
  (#1399, #1393).
- **Source validation failures read as sentences.** The machine codes the
  source validator emits are mapped to user-facing strings in all four
  locales instead of leaking code identifiers into the UI (#1397).
- **The showcase seed gains a Hurricane Exposure map, and three global
  showcase maps render on the globe.** `seed-showcase.py` adds a seventh
  map joining hurricane tracks against coastal exposure, and the
  world-spanning showcase maps switch from mercator to globe projection
  (#1404).

### Changed

- **A raster CRS override now assigns the CRS instead of reprojecting to
  it.** Supplying an EPSG code at import or replace time relabels the raster
  in place: pixel values, the pixel grid and the corner coordinates all come
  through the conversion untouched, and only the CRS they are read under
  changes. That is what both documented uses of the field want — a file with
  no CRS has nothing to reproject from, and a file whose declared CRS is
  wrong reprojects from a wrong starting point and lands somewhere wrong.
  Two consequences: a dataset ingested with an override now sits where those
  coordinates put it in the CRS you named, and because the conversion no
  longer resamples, the uploaded file is deleted after a successful lossless
  ingest rather than kept as a second permanent copy. Deliberate
  reproject-at-ingest is not offered; rasters are reprojected at serve time
  and at export time (#1291).
- **A refresh run's `origin_kind` is documented as the door it executed
  through, not the dataset's origin.** The API description, both backend
  vocabularies, and the Source panel's run history now state the
  distinction explicitly; a run's kind and its dataset's origin can
  visibly disagree (a STAC-imported raster mid-replacement shows origin
  "stac" next to a run recorded "upload") and equality was never the
  contract (#1422).

### Fixed

- **A VRT's declared composition can no longer disagree with the served
  mosaic.** Adding or removing a VRT source stages the intended member set
  on the generation and applies it to the catalog in the same transaction
  that publishes the regenerated artifact. A worker death between accepting
  the mutation and finishing the build now leaves the catalog exactly as it
  was instead of describing sources the served VRT does not have. A
  mid-flight deletion of a staged source fails the run whole, and rolling
  deployments are fenced: an outdated worker refuses the staged job loudly
  instead of silently dropping the change (#1424).
- **VRT regeneration now invalidates tile caches.** The regeneration swap
  rolls the dataset's tile cache version the way every other refresh door
  already did, so a regeneration that changes the mosaic's shape stops
  serving pre-swap tiles from the URL-keyed and in-process caches until
  TTLs happen to expire (#1425).
- **Raster tile metadata stops going stale across API processes.** The
  per-process raster metadata cache keys on the tile URL's version
  parameter, so a raster replace, VRT regeneration, or source refresh is
  observed by every API worker immediately instead of after a
  sixty-second window. A request naming a future version cannot
  pre-poison the cache for the swap that later arrives (#1421).
- **Dataset pages notice refreshes started elsewhere.** Returning focus to
  an open dataset tab refetches the run history unconditionally, so a
  refresh dispatched by the CLI or another editor is observed and the
  page's caches roll instead of staying stale until remount (#1420).
- **Interrupted presigned uploads no longer strand objects.** Storage
  objects from presigned uploads whose tracking row never completed are
  reconciled against the tracking table and swept (#1401).
- **A reupload that removes geometry retires the synthetic geometry row**
  instead of leaving the dataset claiming a spatial column it no longer
  has (#1389).
- **VRT validation refuses sources whose pixel geometry was never
  measured** instead of composing them into a mosaic with undefined
  resolution (#1388).
- **Tenant-ownership adoption completes on the head schema.** The
  forward-only adoption path used by operators reaches the current schema
  without requiring an intermediate checkout (#1405).

## [1.11.1] - 2026-08-10

### Added

- **Raster replace is now reachable from the reupload dialog.** The
  in-place COG replacement that shipped in 1.11.0 gets its frontend door:
  the reupload dialog offers replace for raster datasets (#1362).
- **Remote rasters now report a measured resolution and rotation flag.**
  STAC-imported and refreshed raster assets read the affine transform from
  Titiler, so `res_x`/`res_y`/`is_rotated` are populated the same way a
  local upload populates them instead of staying blank (#1374, #1384).

### Fixed

- **Raster tiles stop serving stale imagery after a replace.** Tile URLs
  now carry the dataset's content version, so a raster replace, reupload,
  or source refresh rolls the shared nginx tile cache instead of serving
  the old pixels until the cache expired. A mismatched or duplicated
  version parameter is served uncached rather than rejected, so open tabs
  keep rendering (#1372).
- **Rotated rasters report their true pixel size.** Resolution was
  computed from the affine's axis components, understating a 30°-rotated
  raster by 13%; it now uses the pixel vector lengths on both ingest
  paths. Axis-aligned rasters are unaffected; a rotated raster's stored
  resolution corrects on its next ingest or refresh (#1384).
- **STAC `gsd` is published in metres, as the spec defines it.** Exports
  used to emit the raw CRS-unit value (degrees for EPSG:4326, feet for
  state-plane systems). Projected CRSs now convert through PROJ's
  metres-per-unit; geographic CRSs omit the field rather than publish an
  angular value as a length. The OGC Records surface is unchanged (#1384).
- **Reupload keeps geometry and record type honest.** Swapping a
  dataset's file derives the effective geometry and record type through
  a precedence of measured, declared, and stored values, so an empty or
  all-NULL-geometry file no longer reclassifies a still-spatial dataset
  as tabular (#1361, #1373).
- **User-authored distributions no longer hide the built-in export
  rows** on a record's distribution list (#1370).
- **CRS WKT is stored as WKT2:2019 at both raster ingest paths**, with a
  data migration converting existing WKT1 rows (#1376).
- **STAC assets keyed by an empty string are recovered after the item
  moves** instead of being reported unidentified (#1363).
- **ArcGIS imports request every field**, so service imports keep their
  full attribute set (#1368).
- **Vector tile purges after a reupload or PostGIS refresh now take
  effect.** The tile cache was only initialized in the API process, so the
  worker's post-swap purges silently evicted nothing and stale tiles could
  serve until the cache TTL expired; the cache is now initialized in the
  bootstrap both processes share (#1371).
- **Auto-generated distributions reconcile when a dataset's modality
  changes** (#1369).
- **A raster's origin carries its provenance hash from first ingest**
  instead of only gaining one after its first replace (#1360).
- **Single-dataset delete errors are sanitized** before reaching the
  client (#1358).

### Performance

- **Duplicate-source guards use an index** on the origin-reference keys
  they query instead of scanning (#1365).

### Operations

- **Migration 0041 is a data migration**: it rewrites stored WKT1 CRS
  definitions to WKT2:2019 in batches. Deploy logs report
  `converted to WKT2:2019: N row(s)`; the downgrade is a no-op.

## [1.11.0] - 2026-08-10

### Added

- **Datasets can now be refreshed from their source.** A dataset imported
  from a remote origin (an OGC/ArcGIS service, a STAC catalog, or a
  registered PostGIS table) can be re-pulled in place from the Source panel,
  the CLI (`geolens dataset refresh`), or `POST /datasets/{id}/refresh`.
  Refresh runs are durable rows with admission control: one run per dataset
  at a time, every attempt recorded with before/after counts and schema
  drift, and the dataset keeps serving its current data until the new data
  is ready (#1274, #1277, #1313, #1323, #1305).
- **STAC refreshes re-resolve moved items and assets.** A refresh re-reads
  the stored item document, follows the catalog to the asset's current
  location, and falls back to a collection-scoped search when the item URL
  itself is gone. Nothing is adopted unverified: the item must affirm the
  identity the import recorded, and a binding that predates identity
  tracking is refused with advice to re-import rather than guessed at.
  Imports now capture the item pointer, collection, and asset key so
  every future refresh has something to verify against (#1326).
- **Source health and freshness are visible everywhere datasets are.**
  STAC and service origins are probed for availability; dataset pages,
  search summaries, and the MCP server now surface health, freshness
  derived from the declared update frequency, and drift state, and the
  read-only Source panel shows the origin, storage mode, safe source
  pointer, and full refresh history (#1261, #1264, #1271, #1279, #1304,
  #1278, #1280).
- **A raster dataset's COG can be replaced in place** through the reupload
  door, preserving the dataset's identity, maps, and shares while swapping
  the underlying imagery (#1290).
- **Opt-in least-privilege database runtime role.** Setting
  `GEOLENS_RUNTIME_DB_ROLE` makes the API and worker connect under a role
  that owns no DDL, as defense in depth for self-hosted deployments
  (#1287).

### Fixed

- **VRT regeneration is visible and recoverable.** Generation timestamps
  now project into `last_refreshed_at`, and a recovery sweep reconciles
  regenerations whose worker died mid-flight instead of leaving them
  stranded (#1322).
- **STAC refresh refusals now explain themselves in the UI.** The refusal
  wordings introduced by the STAC door were missing from the frontend's
  error map, so a dataset imported before identity tracking showed a
  generic conflict message instead of the re-import instruction (#1333).
- **Duplicate-source detection keys on the canonical origin pair**, so a
  different spelling of the same asset URL can no longer slip past the
  guard or falsely block a distinct source (#1320).
- **Bulk delete no longer returns raw exception text** to the client
  (#1309).
- **Local object-storage listings are contained to their prefix** (#1307).
- **Stroke-only polygon styles render honest swatches** in the legend and
  layer panel instead of filled squares (#1310).
- **Generated SDK constructors keep a stable argument order.** The OpenAPI
  snapshot now serializes schema properties in declaration order, so
  regenerating an SDK cannot silently shift positional constructor
  arguments again (#1263).

### Security

- **Dataset provenance is projected owner-or-admin.** Anonymous and
  non-owner readers of a public dataset see the safe source pointer but
  not the structured origin binding, and refresh-run history hides who
  triggered each run (#1321).
- **Titiler now uses scoped object-store credentials** instead of the
  instance-wide MinIO/S3 identity (#1284).

### Operations

- **Protected service refreshes need a shared credential store.** Passing
  a service token to a refresh requires `REDIS_URL` (Valkey/Redis) so the
  credential can reach the worker without touching disk; deployments that
  only refresh public sources need no change.

## [1.10.0] - 2026-08-07

### Security

- **Password logins and dataset creation now write audit records, and the
  action registry can no longer drift silently from what's actually logged.**
  Failed and successful password-based logins, plus `dataset.create`, were
  gaps in audit coverage; a new registry test walks every `AuditEvent` call
  site (keyword or positional) and fails if it references an action that
  isn't declared (#1230).

### Fixed

- **A sweep restart no longer strands a presigned upload mid-transfer.**
  Lowering the presigned-URL timeout and restarting the sweep in the same
  window could orphan a job whose upload was still in flight; the sweep and
  the retry path now agree on the same margin, derived from S3's own
  single-PUT size ceiling rather than a client-declared file size (#1236).
- **A capped analysis preview now says so.** Previews that hit the row cap
  used to render like a failed query; the map now shows the partial result
  honestly, both in the preview list and as an on-map treatment, scoped to
  the bbox actually queried (#727).

### Changed

- **`/metrics` no longer resets when a worker recycles.** Multi-worker
  deployments (`UVICORN_WORKERS > 1`) previously served per-process counters
  that could step backward on scrape whenever a worker restarted, which twice
  produced false "site down" alerts in production. `/metrics` is now backed
  by prometheus_client's multiprocess mode: a `PROMETHEUS_MULTIPROC_DIR`
  tmpfs directory aggregates counters across workers, and a background sweep
  reclaims a recycled worker's files without racing an in-flight scrape
  (#1240, #651).
- **`quality_score_numeric` removed.** The column was never wired to
  anything; dropped via migration rather than carried forward unused (#1231).
- **Python SDK: `AnalysisPreviewRequest`'s positional constructor argument
  order shifted.** The new `bbox` field (#727) landed alphabetically before
  `distance_meters` in the regenerated model, so code calling
  `AnalysisPreviewRequest(operation, 500)` positionally now binds `500` to
  `bbox` instead of `distance_meters` and gets a 422 on the next request.
  Call with keyword arguments (`AnalysisPreviewRequest(operation=...,
  distance_meters=500)`) to avoid this and any similar future reordering;
  tracked for a permanent fix in #1257.

### Operations

- **New required-for-multiprocess env var: `PROMETHEUS_MULTIPROC_DIR`.**
  Set to a tmpfs-backed path in both the dev and prod Compose files. If you
  run a custom deployment with `UVICORN_WORKERS > 1`, set this to a writable,
  empty-on-boot directory or `/metrics` will serve single-process
  (non-aggregated) counters again. Recreating the `api` container to pick up
  this variable without also rebuilding the image will fail to boot: the
  entrypoint script that prepares the directory ships in the image, not the
  Compose file, so a deploy must rebuild/pull before it recreates.

## [1.9.0] - 2026-08-06

### Security

- **The presigned reupload door enforces the same completion contract as the
  upload door (#1207).** Dataset replacement via presigned upload now goes
  through the shared one-shot completion guard: a job whose bytes are already
  bound or whose status is terminal is refused with a clear restart hint
  instead of being silently re-completable. The frozen-copy discriminator keys
  off the `staging/` prefix, and a refused completion deletes both the frozen
  snapshot and the client-writable key.

### Fixed

- **A failed import keeps its source, so retry works.** Transient failures
  (an S3 blip during download, a mid-ingest error) no longer delete the
  staging object that `/jobs/{id}/retry` needs; only dataset-replacement
  jobs, which are never retryable, reap their source on failure. Terminal
  cleanup also drains through cancellation, so an interrupted worker cannot
  skip the sweep of a still-recreatable staging key (#1213).
- **A dropped connection during multipart completion no longer destroys the
  upload.** The assembled object is the record that assembly succeeded; it is
  now kept when the request is cancelled, so the client's natural retry
  completes instead of 502-looping until a full re-upload (#1233).
- **The stale-job sweep no longer races a finishing completion.** A job that
  bound its bytes moments before the sweep ran could be failed out from under
  a request that had just returned success; bound and unbound jobs now age on
  separate clocks, applied identically by the background sweep, the status
  poll, and worker startup recovery (#1234).
- **Presigned URLs expire exactly when their job does.** Part and PUT URLs
  used to carry fixed lifetimes measured from whenever they were signed; every
  URL is now signed against the job's deadline, computed inside the signing
  thread, and the new `PENDING_JOB_TIMEOUT_SECONDS` setting (61..604800)
  bounds both together (#1234, #1235).
- **Manifest sources declared under a `staging/`-shaped key are refused at
  declaration time** instead of being silently deleted after their first
  ingest by the staging sweep (#1216).

### Changed

- **react-router upgraded 7.18 -> 8.3** and the last `js-audit` allowlist
  entry removed — the advisory it waived (GHSA-qwww-vcr4-c8h2) no longer
  applies at 8.3.0 (#1205).

### Operations

- **Bundled MinIO aborts abandoned multipart uploads after 24 hours**
  (`MINIO_API_STALE_UPLOADS_EXPIRY`, operator-overridable), and RUNBOOK.md
  documents the equivalent AWS S3 lifecycle rule. Note for MinIO operators:
  S3 `AbortIncompleteMultipartUpload` lifecycle JSON is silently ignored by
  MinIO (minio/minio#19115) — the server-side stale-uploads sweep is the
  mechanism. The abort window must exceed the configured upload lifetime with
  headroom: if `PENDING_JOB_TIMEOUT_SECONDS` approaches or exceeds ~23 hours,
  raise the abort window above it (#1211).

## [1.8.0] - 2026-08-05

### Added

- **All four admin lists are sortable.** The Users list gained server-side
  sorting with clickable column headers (#1200), and Jobs, Audit Log, and
  Published Maps adopt the same pattern (#1204): closed-enum sort parameters
  (bad input is refused with a 422), NULLS LAST on nullable columns, and a
  stable tiebreak so paging never repeats a row. Sort state lives in the URL,
  so a sorted view can be bookmarked or shared.
- **Analysis results can be chained.** A materialized analysis output can be
  fed straight into another operation without leaving the builder (#1130).
- **The ephemeral analysis preview appears as a row in the layer stack**, so
  it can be toggled and inspected like any other layer while it exists (#1165).
- **Analysis-derived datasets surface inherited keywords** from their source
  datasets in catalog search and dataset detail (#1178).
- **A TITILER_WORKERS knob** sizes the raster tile sidecar's worker pool for
  larger deployments (#1197).

### Security

- **Presigned uploads get the same content validation as direct uploads
  (#1202).** The completion endpoint used to accept whatever bytes sat at the
  staging key; it now server-side copies the object to a frozen key no client
  URL has ever pointed at, and judges the frozen copy — size, quota, and the
  same content validation the direct door runs, returning the identical 422.
  Freezing first closes the swap window a still-valid presigned PUT URL
  otherwise has (upload clean bytes, complete, re-PUT garbage). Completion is
  one-shot and serialized per job, a failed completion is retryable without
  re-uploading, and staging objects are swept at job end plus once more after
  the URL expires, so a dead URL cannot leave bytes behind. The dataset
  **reupload** completion door has the same gaps and is NOT covered by this
  release; it is tracked as #1207.
- **URL credential redaction is bounded against quadratic backtracking
  (#1118)**, refuses unparsable authorities (#1162), and no longer raises on a
  malformed authority (#1131).
- **The titiler sidecar pins its GDAL rawband environment (#1197)** and is
  bumped 2.0.5 → 2.2.1 (#1198).
- Dependency advisories patched: cryptography, undici, brace-expansion
  (#1173), idna floors for CLI/SDK and cryptography 50 for MCP (#1179).
- The backend image ships a third-party NOTICE file (#1189).

### Fixed

- **Presigned uploads stamp raster metadata (#1196).** On S3 deployments every
  GeoTIFF uploaded through the browser fell through to the vector branch and
  failed at preview. This release also makes that path the validated one — see
  #1202 above.
- **Manifests accept extension-defined record statuses (#1201).**
  `record_status` is documented as extension-defined (#1194); the manifest
  layer now validates intent against the live extension's status order instead
  of a frozen four-value set, and the CLI schema follows.
- **The admin Jobs badge counts failed jobs, not all jobs (#1195).**
- **Keyword suggestions honor the counterfactual only for the record owner
  (#1184).**
- **The login page refreshes its provider list after admin OAuth/SAML changes
  (#1163).**
- **DEM terrain coverage is measured from the layer extent, not the token span
  (#1129)**, and small-DEM viewport coverage works across the antimeridian
  (#1124).
- **`dataset_extent_bbox` is served in the RFC 7946 spec form (#1125).**
- **Intersect carries JSON and XML overlay attributes through to the output
  (#1123).**

### Changed

- **Operators: API worker memory recycling guidance** is in the runbook
  (#1177) — the recommended mitigation for slow RSS growth under sustained
  raster proxy load (the #643 investigation continues).
- **The permission extension seam can answer who a record's audience is
  (#1126)**, groundwork for overlay-aware visibility guards.
- CI and local dev converge on Python 3.14 (#1168).

## [1.7.1] - 2026-08-02

### Fixed

- **Analysis provenance no longer names datasets the requester cannot see
  (#1103).** `lineage_summary` is now access-checked per requester on every
  read surface that serves it — dataset detail and lists, OGC records, STAC,
  and the three DCAT feeds, including the anonymous ones. A requester who can
  read every referenced dataset gets the stored sentence unchanged; anyone
  else gets a neutral placeholder rather than any part of the stored text.
- **Curved geometries work end to end (#1104).** `geom_4326` is now always
  linear: ingest densifies arcs in the source CRS before reprojecting,
  migration 0034 backfills existing rows for registered datasets, and
  registering a table with a pre-existing `geom_4326` linearizes it on the
  way in. Vector tiles, feature reads, and every analysis operation now work
  on MultiSurface/CompoundCurve sources; the curved original stays in `geom`.
  The migration skips columns it cannot rewrite (stored generated columns,
  legacy constraint declarations) and names each one in an operator warning
  instead of blocking the upgrade.
- **A malformed paint value can no longer break a shared map (#1069).**
  Legacy `stops` values are shape-checked at write time (422), and
  `GET /maps/{id}/style.json` drops a bad stored layer with a warning instead
  of failing the whole document. MapLibre expressions that merely contain a
  `stops` key as data are unaffected.
- **Dataset visibility changes are refused only when someone is actually
  stranded (#1073).** The guard now judges each shared audience on its own
  instead of over-refusing: narrowing visibility when every active user
  already holds a grant, or when no one else is active, goes through. Under a
  non-default permission extension the conservative refusal is kept, since
  the community query cannot see viewers an overlay admits.
- **Style copy/paste keeps fill-color and fill-pattern mutually exclusive
  (#923).** The paste merge resolves the fill pair through the same rule the
  editor applies, and the colour a pasted pattern displaces is stashed so a
  later switch back to "None" restores the pasted style's colour, not the
  target's old one.
- Registered tables with Socrata-style column names (`:id`) read correctly
  through feature endpoints, and registering a table whose generated
  `geom_4326` yields curved values is refused with the cause.

### Changed

- **The CLI can drive spatial joins (#1105).** `geolens analysis preview` and
  `materialize` gained `--join-dataset-id` and `--join-fields`, the
  `--operation` help lists every server operation (dissolve is
  materialize-only), and a missing `--join-dataset-id` fails fast with the
  server's wording. The CLI now requires the 1.7.0 SDK, the first whose
  analysis models carry the join fields.

## [1.7.0] - 2026-08-01

### Added

- **Four new analysis operations: spatial join, measure, select by location,
  and intersect.** They join buffer, centroid, clip, and dissolve in the
  builder's analysis panel: preview the result on the map, then materialize it
  as a new dataset. Spatial join and select by location match on intersection;
  measure adds computed `area_sqm` and `length_m` columns; intersect writes
  the pairwise overlay with attributes from both sides. (#1097)
- **Materialized analysis outputs record where they came from.** Each output
  dataset carries the operation, its parameters, and the source dataset ids it
  was derived from, visible in the dataset detail. (#1045)
- **An analysis job started in one tab is visible in all of them**, and its
  completion notifies once instead of once per tab. (#1043)
- **The CLI can run analyses**: `geolens analysis preview` and
  `geolens analysis materialize` drive buffer, centroid, clip, dissolve,
  measure, select by location, and intersect from scripts. Spatial join is
  not yet drivable from the CLI — it requires a join dataset the CLI has no
  flag for (#1105). (#1050)
- **Builder chat can clip a layer by another layer** ("clip roads to the city
  boundary") through the same analysis pipeline. (#1071)
- **API keys now carry a scope.** A key is minted as `full` or `read_only`;
  read-only keys can fetch data but not mutate it. Existing keys keep full
  access. (#1055)
- **Raster tiles work for API-key clients.** The tile template returned by the
  token endpoint is signed, so private rasters render outside a browser
  session (QGIS, scripts, embeds driven by a key). (#1059)
- **Datasets can be internal**: visible to any signed-in user without a
  per-user grant, sitting between private and public. Visibility is edited
  from the dataset's Access tab, and a change that would break a shared map
  is blocked with a message naming the map. (#1029, #976, #1056)
- **Fill patterns pick up the layer's fill color** instead of rendering only
  in their baked-in color, and the pattern shows on the legend chip and
  layer-list swatch. (#1091, #979)
- **Backups now capture cluster roles.** Each cycle writes a
  `globals-<timestamp>.sql` next to the dump (`pg_dumpall --globals-only`),
  which is what makes a restore onto a fresh cluster able to rebuild roles
  and their passwords. The backup service also warns at startup when offsite
  upload is disabled. (#1027, #1062)
- **Parquet ingest is bounded**: a file that expands past the total row or
  cell cap is refused up front instead of exhausting the worker. (#1038)

### Changed

- **Extents that cross the antimeridian are now served in RFC 7946 spec
  form** — a bbox with west > east (e.g. `[178, -19, -178, -17]` for Fiji)
  at the dataset and collection endpoints, instead of a flattened
  `[-180, …, 180]` span. Clients that assume west ≤ east need to handle the
  wrap. (#1040, #1060)
- **Antimeridian handling was reworked end to end**: ingest shifts 0..360
  sources into ±180 and reports Mercator-clamp drops in the job result
  (#899), crossing extents are stored as two rings (#901), extent rollups
  fold on the circle instead of across the globe (#925, #928, #980), exports
  filter a crossing bbox server-side (#898, #969), buffers project each
  component in its own planar projection and split output at ±180 (#883,
  #900, #990, #986), and COG/VRT bounds are normalized (#924).
- **Analysis is bounded under load**: a per-tenant cap on active materialize
  jobs (#1053), a global bound on concurrent previews (#1061), statement
  timeouts configurable via environment settings (#1057), materialize
  `work_mem` scoped to the session with a justified ceiling (#1048), and the
  per-user materialize slot held on a heartbeat lease so a dead worker frees
  it (#972).
- **A runaway query can no longer fill the database volume**: the bundled
  Postgres sets `temp_file_limit`, so a spill fails that query instead of
  the cluster. (#962)

### Removed

- **`GET /tiles/raster-auth-check/` is gone from the API contract and both
  SDKs.** It existed to answer an nginx `auth_request` subrequest back when
  nginx proxied raster tiles straight to Titiler. That topology was replaced by
  the api-side raster proxy, which enforces the same RBAC in-process, so the
  endpoint had no HTTP caller left. Anyone calling it directly should use the
  raster tile URL from `GET /tiles/token/{dataset_id}/` instead. (#957)

### Corrections

- **The 1.4.3 redirect mitigation for GDAL fetches did not work.** That
  release claimed raster preview and Titiler tile fetches "no longer follow
  HTTP redirects" via `GDAL_HTTP_FOLLOWLOCATION=NO`. The variable is not a
  GDAL configuration option and never had any effect: GDAL followed
  redirects with it set exactly as without, verified on GDAL 3.10.3 and
  3.12.1, and GDAL exposes no option that disables redirect-following. The
  inert variable has been removed everywhere so it cannot be mistaken for a
  defense. The protections that do apply are URL validation at the API
  layer (`validate_url_for_ssrf`, with per-redirect revalidation on httpx
  paths), the `CPL_VSIL_CURL_ALLOWED_EXTENSIONS` allow-list on GDAL
  fetches, and fetching only managed storage in the raster pipeline;
  deployments that need a hard redirect bound for user-supplied service
  URLs should enforce it with worker egress rules. (#937)

### Security

- **The SQL sandbox validator was tightened**: nested DML inside CTEs is
  rejected, `timeout_ms` is threaded through the execution wrapper (#1026),
  EXISTS subqueries are admitted rather than forcing raw-SQL fallbacks
  (#1024), and the canonical geodesic buffer template is matched whole
  (#1036).
- **A dataset owner setting restricted visibility no longer needs a grant to
  their own dataset** — the creator is exempt from the grant check that
  otherwise locks everyone out. (#970)

### Fixed

- **The style editor keeps fill color and fill pattern mutually exclusive in
  both directions** — picking one clears the other, instead of a pattern
  silently deleting the stored color. (#1022)
- **Clearing the builder actually clears it**: the style editor no longer
  resurrects the cleared layer's persisted state. (#1092)
- **The unsaved-changes flag tells the truth**: a style Revert that restores
  the saved state clears it, and four false-dirty verdicts in the clean-state
  recheck are fixed. (#988, #999)
- **Categorical styling reports the true category count** and scopes the
  color ramp correctly on mixed-geometry layers. (#1058)
- **Advanced JSON paint for symbol layers is validated as circle paint**
  (#977), its errors are announced to screen readers, and the style-editor
  selects have accessible names (#984). Per-value symbol icons are validated
  and empty entries dropped (#982).
- **Exports render a builtin fill pattern as a solid fill** instead of
  dropping the layer's styling. (#1054)
- **Map thumbnails update when the map changes** — the thumbnail carries its
  own timestamp instead of riding the map's. (#1052)
- **Tile tokens are re-minted when a backgrounded tab returns**, instead of
  after a burst of 403s, and raster tile auth failures surface instead of
  rendering blank. (#881, #897, #964)
- **Cluster popups report the real split zoom** (`expansion_zoom`), so
  click-to-expand lands where the cluster actually breaks apart. (#882)
- **Degree CRSs are classified from the stored WKT** rather than assuming
  only EPSG:4326 is geographic. (#963)
- **A single-point dataset gets a padded extent** instead of a zero-area
  ring that some consumers refused. (#1032)
- **Builder chat discloses when a preview is capped** and the total row
  count is unknown. (#1079)
- **The dev server answers CORS preflights behind a tunnel**, so remote
  development against the API works again. (#1102)

### Upgrade notes

- **Restart the backup container once after upgrading** (any full stack
  restart covers it). The backup daemon reads its entrypoint at container
  start, so an already-running daemon keeps the old cycle and will not
  produce the new `globals-*.sql` role dump until it restarts.
- Two endpoints changed shape as described above: antimeridian-crossing
  extent bboxes are now spec-form (west > east), and
  `GET /tiles/raster-auth-check/` is gone from the contract.

### Known issues

- Curved geometries (MultiSurface/CompoundCurve) break tiles, feature reads,
  and analysis operations; ingest-time normalization is planned. (#1104)
- `lineage_summary` on a materialized output can name a source layer the
  requester cannot see. (#1103)
- Intersect refuses layers with json/xml attribute columns instead of
  carrying them through the overlay. (#1099)
- Some frontend map surfaces still misrender a seam-crossing (west > east)
  extent; the dataset-preview guard is bypassed by large extents. (#903)
- Metrics report per-worker registries only; Prometheus multiprocess mode is
  not yet adopted. (#651)
- The CLI cannot run a spatial join (no flag for the required join dataset),
  and its analysis help text still lists only buffer, centroid, and clip.
  (#1105)

## [1.6.1] - 2026-07-29

### Added

- **Maps saved with a globe projection now render as globes everywhere.**
  The shared-map viewer, embeds, and dataset previews applied the default
  Mercator projection regardless of what the map was saved with; they now
  honor the saved projection. (#845)

### Security

- **API keys expire and go stale with their owner.** Keys now carry an
  expiry, are invalidated when the owner's key epoch rotates, and the
  deprecated query-parameter lane is scoped down. (#864)
- **react-router bumped to 7.18.2** for the upstream RSC CSRF backport.
- **Admin settings routes are gated mode-aware**, matching the backend's
  `require_settings_admin` — a route no longer renders for a role the API
  would reject. (#857)

### Fixed

- **Clusters no longer pile on top of each other.** The server-side cluster
  grid read the cluster radius in tile units instead of screen pixels,
  producing a grid roughly eight times finer than intended: overlapping
  cluster bubbles and single features leaking through at low zoom. The
  radius now converts to tile units correctly, the grid is anchored
  consistently across tiles, and each cluster is owned by exactly one
  tile. (#868)
- **A backup cycle no longer fails just because the instance was busy.**
  Anything writing to object storage while the backup archived it made tar
  report "file changed as we read it", and the cycle treated that warning
  as fatal: it deleted the (fully written) archive and left the backup
  container unhealthy under the new freshness probe. The warning now keeps
  the archive and the cycle; only a fatal tar error (exit 2+) fails it.
  (#843)
- **Silent frontend errors now reach the problem reporter.** Errors caught
  by boundary components used to disappear; they are included in problem
  reports, and the theme provider no longer throws when browser storage is
  blocked. (#818)
- **The builder's Ask-AI entry no longer flashes "unavailable" while
  permissions load** — it stays in a loading state until the answer is
  known. (#817)
- **Attribute tables no longer lock up with a screen reader attached.**
  Dynamic row measurement fed an accessibility-tree render loop; rows are
  fixed-height now. (#830)
- **Mid-edit admin settings survive a background refetch** instead of
  being clobbered by the incoming server state. (#823)
- **Exports validate their inputs**: a stray colon in a `where` filter or
  a bad layer name returns a clear 4xx instead of an ogr2ogr failure.
  (#832, #833)
- Assorted accessibility and UX follow-ups from the 1.6.0 pre-tag audit:
  keyboard and label fixes across admin and builder surfaces, plain layer
  names in Ask-AI suggestions, and a cleared token-refresh retry timer in
  the shared-map viewer's failure path. (#820, #831, #834)

## [1.6.0] - 2026-07-28

### Added

- **Cluster count labels can be turned off.** A "Show counts" toggle in the
  cluster style editor hides the numbers on cluster bubbles — they read as
  feature labels even with labels disabled — leaving size and color to carry
  magnitude. The count stays available in the cluster popup, and existing
  maps keep their counts. (#839)
- **Categorical layers are legible from the layer list.** A layer styled by
  category now shows its classes as distinct color bands instead of a single
  blurred gradient swatch, and the row names the styled column and class
  count (e.g. "fall · 2 categories"). (#840)

### Security

- **Map sharing surfaces are gated tighter.** The visibility-check
  endpoint now requires map ownership — its response names non-public
  dataset titles, which read access alone should not reveal — and
  creating or managing embed tokens requires the same `edit_metadata`
  capability as creating the share link the token accompanies.

### Fixed

- **Upgrading no longer reports a false "Upgrade FAILED".** The new backup
  freshness marker doesn't exist yet on a pre-upgrade install, and the
  upgrade script's 90-second health wait counted services still inside
  their declared start period as unhealthy — so any database that took
  longer than that to dump printed a failure banner and a rollback recipe
  while the stack was actually fine. Services still starting are now
  treated as converging.
- **A restored database keeps its read-only grants.** The single-server
  restore script granted the reader role before `pg_restore --clean`
  dropped and recreated the schema, silently revoking them again; tiles
  and sandbox queries then failed with permission errors. Grants now
  apply after the restore and are asserted before the script reports
  success.
- **A backup cycle whose staging archive fails is no longer reported as
  successful**, and several backup edge cases are closed: a zero-padded
  schedule minute never matching, a truncated dump left looking complete,
  blank S3 credentials counting as an upload, and a retention setting of
  0 deleting the dump it just wrote.
- **Layer rows are fully keyboard-operable.** Visibility eyes, group
  carets, inline delete confirms, and renames (including typing spaces
  and committing with Enter) now work from the keyboard on every row
  type, with focus returned where it was.
- **Raster tile errors are no longer misclassified as handled**, and an
  authentication failure that can't be recovered now surfaces the map's
  error state on the dataset preview and viewer instead of failing
  silently. Vector previews gained the same loading and error states
  rasters already had. A *recovering* session no longer trips that error
  state: every tile error in the burst that triggered a token re-mint
  used to count as a failed recovery, flashing "Preview unavailable"
  over a map that was about to render — errors now surface only if they
  persist after the re-mint had time to land.
- **Private raster layers render for signed-in users in the shared-map
  viewer**, which never attached the auth header raster tiles need
  (the builder and dataset preview already did).
- **Backups no longer accumulate orphaned temp files.** A dump
  interrupted mid-write left a `.dump.tmp` file no retention pass would
  ever delete; each cycle now clears leftovers at start.
- **Bulk delete announces the real count while deleting**, its
  confirmation prompt behaves as a proper dialog, selection no longer
  survives on rows hidden by search or a collapsed group, and a partial
  failure no longer discards layers added while the delete was in
  flight.
- **The Analysis panel keeps a drawing session intact**: Escape cancels
  the draw instead of closing the panel, converted buffer distances can
  no longer exceed the cap in the converted unit, Enter runs Preview,
  and the collision warning the backend already recorded is finally
  shown. Analysis jobs also record their completion time, so job lists
  and retention age on the right timestamp.
- **Switching a vector basemap to a raster one no longer stacks the old
  basemap on top** of the new one on dataset previews.
- **Clearing a max-zoom field no longer writes 0** (which hid the layer
  at every zoom), the last movement of an opacity slider isn't lost when
  the editor closes, Reset asks before destroying a configured style,
  and the "Reverse" ramp option actually reverses DEM and heatmap ramps.
- **Applying the Advanced JSON editor no longer resets the layer's zoom
  range.** Apply wrote the editor's copy of the layout back wholesale,
  and that copy has the zoom bounds stripped — so an Apply with no edits
  at all silently wiped a configured min/max zoom back to the defaults.
  (#770)
- **Folder groups no longer produce phantom legend entries**, on screen
  or in the PNG export. (#769)

### Changed

- **Crossing the public boundary on a shared map now asks first.** Making
  a map public shows which layers will stay hidden from the audience
  before committing, and leaving public warns that existing share links
  will stop working. Changes that don't cross that boundary keep their
  one-click behavior. (#778)
- **Admin AI status surfaces gate on the same capability the backend
  checks**, so operators who can read AI status always see the card, and
  users without that capability no longer fire requests the backend
  rejects. (#653)
- **The builder chat availability probe follows that same capability**:
  users who can read AI status get the detailed signal, everyone else
  with chat access uses the public one — previously the split keyed on
  the admin flag, which could probe an endpoint the backend rejects and
  skip users it would allow. Probes now also wait for the deployment
  mode to be known instead of guessing. The disabled-state Settings
  shortcut shows only for users who can open admin settings, and lands
  on the AI tab instead of General. (#815)
- **Feature popups open from the keyboard in the shared-map viewer**,
  matching the builder.
- **A cancelled or fenced-off analysis job cleans up its orphan output
  table** when no dataset adopted it — and never drops a table another
  actor did adopt.
- **The nightly CI run no longer gets cancelled by daily dependency
  merges**, and the runbook now states plainly that default local
  backups share the database host's disk, pointing at the offsite
  upload section. (#798)
- **The backup container reports unhealthy when backups stop
  succeeding**, not just when its loop dies — operators see a red
  container instead of discovering stale backups during a restore.
  Freshness is judged against the new `BACKUP_MAX_AGE_MINUTES` setting
  (default 1560 minutes = 26 hours, sized for the default daily
  schedule); operators on a non-daily `BACKUP_SCHEDULE` must set it to
  roughly 1.5× their backup interval. (#800)
- **Destructive confirms are consistently ordered** (safe action left,
  destructive right) across the builder, and revoking a share link asks
  first. (#809)
- **Builder accessibility batch**: accessible names on maps, sliders and
  rename inputs, live regions that announce reliably, translated drag
  announcements, and honest inline-confirm semantics. (#804, #810)
- **The Add Data dialog stays open across adds**, so several datasets
  can be added in one pass; the layer editor opens on the last added
  layer once the dialog closes instead of landing behind it. (#776)
- **The first-run empty state matches a stock install**: the copy no
  longer points at starter datasets and an Upload button a fresh
  install doesn't have, in all four languages. (#780)
- **Analysis correctness batch**: terminal job writes are fenced,
  renamed outputs surface correctly, the output size check measures the
  real output, the stack selection is honored, and a drawn clip mask
  survives a basemap style reload. (#802, #803, #807)
- **CI closes several audit gaps**: an aggregator check that fails when
  a required job fails instead of skipping, path filters that actually
  cover the files jobs read (including the root `package.json`, so a
  Playwright bump runs the suites again), and workflow hardening.

### Removed

- **The Demo Mode banner, in favor of the Site Banner.** The `demo_mode`
  setting showed one fixed "demo account" notice that the
  admin-configurable Site Banner (Settings → General) already covers,
  with custom text, a color choice, and per-session dismissal. A set
  `DEMO_MODE` environment variable is now ignored — deployments that
  relied on it should enable the Site Banner instead, which is now also
  configurable by environment (`BANNER_ENABLED`, `BANNER_TEXT`,
  `BANNER_COLOR`) so env-only deployments keep a banner path. The
  `/api/auth/config` response no longer includes the `demo_mode` field.

### Dependencies

- Routine runtime updates: anthropic, sqlglot, boto3, cachetools,
  prometheus-fastapi-instrumentator, and sse-starlette on the backend;
  the React and TanStack ecosystems, lucide-react, and Tailwind tooling
  on the frontend.

## [1.5.1] - 2026-07-27

### Security

- **Creating a dataset from an analysis now requires the `export`
  capability in addition to `upload`** — advisory `GHSA-8gvc-94m7-m462`
  (moderate): analysis materialize bypassed the export capability, enabling
  durable dataset copies that survive grant revocation. The download
  endpoints already enforced `export`; a materialized result is a
  caller-owned copy of the source's attributes, so the two paths now agree.
  Installations on the default role matrix are unaffected (editor and admin
  hold both capabilities); deployments that withhold `export` from a role
  should upgrade. Details:
  <https://github.com/geolens-io/geolens/security/advisories/GHSA-8gvc-94m7-m462>

### Fixed

- **Keyboard reorder works again on every stack row.** The shared drag grip
  set a key handler after spreading the dnd-kit listeners, which silently
  destroyed the keyboard drag activator on all rows — folder groups and the
  basemap group, which have no fallback, were pointer-only. The handlers are
  now composed, the row-level reorder mode exposes its armed state via
  `aria-pressed`, and arming, each successful move, and finishing are
  announced to screen readers like the pointer drag path already was. (#759)
- **A stale tracked analysis job no longer logs anonymous visitors out.** The
  job-status poll is now gated on having an auth token, so a persisted job id
  can't make a public page fire an authenticated request whose 401 ended the
  session. (#762)
- **Edits made while a save is in flight are no longer silently discarded.**
  Changing a layer, name, basemap, plugin, or any other map property during
  the save's network round-trip used to be absorbed into the saved baseline,
  overwritten on screen by the post-save refresh, and dropped from the
  unsaved-changes guard. The map now stays marked unsaved until those edits
  are actually saved. (#756)
- **The analysis completion notice no longer covers the panel's own "Add to
  map" button.** In the builder it now appears top-center, clear of the right
  rail; elsewhere it keeps the usual corner. (#725)
- **The viewer legend no longer runs down behind the Map data button and the
  basemap toggle.** Its height is capped against the map container instead of
  the browser window, so a tall legend scrolls internally above the
  bottom-left controls (embed pages included). (#731)
- **Four analysis errors now explain themselves.** "An analysis job is
  already running" no longer renders as generic rate-limit advice, and the
  vector-dataset, polygon-mask, and unknown-dissolve-column refusals surface
  their actual reason (translated) instead of "the submitted values are
  invalid". (#774)
- **Viewers are no longer offered Dissolve.** It is materialize-only and the
  creation controls are hidden without the upload permission, so picking it
  was a dead end whose hint named an invisible button. The clip mask picker
  also says "No polygon layers on this map" instead of showing a lone "None"
  entry. (#779)
- **Analysis outputs now keep every attribute column.** Columns whose names
  are not identifier-shaped (`Área`, `2020_pop`, `my field`) were silently
  dropped from buffer, centroid, and clip outputs; they are now carried
  through intact. (#763)
- **Dissolving by a non-groupable column is refused up front.** A `json`
  column (how nested GeoJSON attributes ingest) used to enqueue, wait out
  the queue, and fail with a generic database error; the request is now
  rejected immediately with the column named, and schema-shaped failures
  that do reach the worker report "a column can't be used for this
  operation" instead of "database error". (#766)

### Changed

- **The Analysis panel no longer loses its form to a panel switch.** Clicking
  Notes, History, or Ask AI (or crossing the mobile breakpoint) used to
  silently discard every field — including a hand-drawn clip mask and a typed
  dataset name. The form is now remembered per map for the session. (#757)
- **A stale analysis preview no longer outlives its inputs.** Changing the
  layer, operation, distance, unit, group-by field, or clip mask now clears
  the preview overlay and its result badge, and a preview response that
  arrives after its inputs changed is discarded instead of drawn and zoomed
  to. (#758)
- **A running analysis job stays visible after the panel closes.** Reopening
  the panel (or reloading) now restores the job's status line, explains a
  disabled Create button when another analysis is still running, and the
  mobile rail button shows the same running-job spinner the desktop rail has.
  (#760)
- **The post-run state resets when the inputs change.** After a successful
  run, switching the layer or operation cleared neither "Dataset created" nor
  the name field, so one more click created an identically-named dataset from
  different parameters. The run state and name now reset on any input change,
  and "Add to map" names the dataset it adds. (#764)

## [1.5.0] - 2026-07-26

### Added

- **Spatial analysis in the map builder: buffer, centroid, clip, and dissolve.**
  A new Analysis panel runs an operation against any vector layer. Buffer,
  centroid, and clip draw the result on the map as a preview, capped at 500
  features so it stays interactive; dissolve is materialize-only. **Create
  dataset** re-runs the same operation over every feature as a background job
  and registers the output as a new dataset, which then behaves like any other
  layer — styleable, exportable, and served through the OGC API endpoints.
  Buffer distances accept metres, kilometres, feet, or miles. Dissolve
  optionally groups by an attribute column.
- **Clip against another layer, not just a drawn area.** `mask_dataset_id` on
  the analysis endpoints clips a layer using the union of a polygon layer's
  geometries. The picker offers only polygonal layers; both the source and the
  mask dataset are access-checked independently.
- **Ask the assistant to run an analysis.** The chat assistant gained a
  `run_analysis` tool for buffer and centroid previews, so "buffer the fire
  hydrants by 100 m" produces a preview on the map. The tool returns only a
  summary to the model — counts and a bounding box, never geometry.
- **The OGC items page-size ceiling is administrator-configurable.** Admin →
  Settings → Network exposes **OGC Features Max Page Size**, the ceiling an
  over-maximum `limit` is clamped to on the per-dataset items route.
- **Analysis has blast-radius limits, and they explain themselves.** Dissolve
  (250,000 features), buffer (500,000), and clip-against-a-layer masks (1,000)
  are refused up front rather than accepted and left to exhaust the database.
  The refusal names the limit so it can be filtered down to.

### Changed

- **BREAKING (self-hosted): bundled database upgraded to PostgreSQL 18 +
  PostGIS 3.6** (from PostgreSQL 17 + PostGIS 3.5; GEOS 3.9 → 3.13, PROJ 7.2 →
  9.6, pgvector stays on 0.8.x). An existing PG 17 `pgdata` volume cannot be
  opened by PG 18 — the standard `scripts/upgrade.sh` flow does **not** apply
  to this release. Follow the dump → fresh volume → restore procedure in
  [RUNBOOK.md § 6](RUNBOOK.md#6-major-postgresql-version-upgrade-17--18).
  Managed/external-Postgres deployments: run your provider's PG 17 → 18
  upgrade, then deploy as usual (minimum supported external version remains
  PostgreSQL 13). Motivation: the upstream `postgis/postgis:17-3.5` image line
  is frozen on Debian bullseye (LTS ends 2026-08-31) at PostgreSQL 17.5, and
  GEOS 3.13 speeds up the analysis hot paths (dissolve/buffer/repair)
  1.5–2.3× in like-for-like benchmarks. The backup image's `pg_dump` moves to
  18 in lockstep (a v17 `pg_dump` cannot dump a PG 18 server).

- **Every backup verifies itself, and the RUNBOOK states the RPO.** Each cycle
  now reads its dump back end-to-end and discards it if unreadable, so a
  corrupt backup surfaces the night it happens rather than during a recovery.
  RUNBOOK § 1 states the default recovery point objective (up to 24 hours)
  outright instead of leaving it to be inferred from the cron schedule, and § 3
  is explicit that point-in-time recovery is a different mechanism rather than
  a finer setting — logical dumps cannot participate in WAL replay — including
  the failure mode a hand-rolled `archive_command` introduces.
- **`scripts/upgrade.sh` refuses to cross a PostgreSQL major version.** It now
  compares the running server's major against the one the target release
  bundles and stops **before** anything changes — no image pull, no version
  pin, no database write — printing the RUNBOOK § 6 procedure instead. This
  closes the gap where the one-command upgrade would otherwise leave an
  install silently on the old major, or crash-loop `db` against an
  incompatible data directory the moment that image was rebuilt.
  Deployments using an external database (`DATABASE_URL_OVERRIDE`) are
  unaffected — the check is skipped, since the bundled image's version says
  nothing about the database those installs actually use.

- **Analysis buffers accept feet, miles, and kilometres.** The buffer distance
  gains a unit picker instead of being metres-only; the conversion happens in
  the browser, so the API contract is unchanged.
- **A queued analysis job says so.** Analysis jobs are stamped `queued` when
  they are created, so a job waiting for a worker reads as queued instead of
  looking indistinguishable from a broken one. This matters more now that
  analysis is deliberately dispatched below uploads.
- **Clip-to-layer offers only polygon layers.** The mask picker filters to
  polygonal layers instead of letting the request fail server-side.
- **A capped preview points at Create dataset.** The truncation notice names
  the way to run the operation over every feature.
- **A wildcard CORS origin is now rejected at save time.** Responses carry
  `Access-Control-Allow-Credentials: true`, so the spec forbids `*` as the
  allow-origin value and the middleware treats a list containing `*` as "deny
  everything" — including any explicit origins listed alongside it. Saving `*`
  used to be accepted and then took the API down about 30 seconds later, once
  the middleware's cache refreshed. It now fails immediately with a 422 naming
  the correct form. **Upgrade note:** if `*` is already stored, cross-origin
  requests are *already* being denied — the new validator guards the write
  path, not the middleware, which has always turned an allowlist containing
  `*` into an empty set. Replace it with explicit origins to restore
  cross-origin access; Admin → Settings → Network will refuse to save the page
  until you do.
- **TiTiler's glibc malloc arenas are capped.** `MALLOC_ARENA_MAX` defaults to
  `2` for the `titiler` service, which slows resident-memory growth under
  sustained tile load. Override with `TITILER_MALLOC_ARENA_MAX`. This bounds
  arena-driven growth; it is not a fix for raster memory use in general.

### Fixed

- **Backup integrity checks now catch a truncated dump.** Both the pre-restore
  gate in `scripts/restore.sh` and the new per-cycle check validate the archive
  with `pg_restore -f /dev/null` instead of `--list`. A `-Fc` archive keeps its
  table of contents at the front, so `--list` accepts a dump truncated anywhere
  after it — the exact shape a disk filling mid-dump produces. This mattered
  most on restore, where the old check reported "validation passed" and then
  ran `--clean --if-exists`, dropping the live database before failing partway
  through repopulating it.
- **OGC: an over-maximum `limit` is clamped on the records collection.**
  `/collections/datasets/items` returned 400 for a `limit` above the page-size
  ceiling; OGC API Features Core `/req/core/fc-limit-response-1(C)` requires
  the server to use its maximum instead of erroring. It now clamps to 200 and
  echoes the applied value in the `self` link, matching the per-dataset items
  route and STAC item-search. `/search/datasets/`, which shares the same
  parameters and answered 422 for the same input, clamps identically — so
  clients no longer need per-route error handling.
- **Retrying a failed analysis job gives analysis advice.** Failed analysis
  jobs said "The source is no longer available. Start the import again" — copy
  written for imports, on a job that never was one.
- **Two analysis errors were untranslated.** A missing-layer error surfaced in
  English regardless of locale, and the panel's failure line concatenated the
  raw server message onto a translated prefix instead of using the existing
  template. The new dataset name field also enforces the server's length limit
  as you type rather than after submitting.
- **Drawing a clip area names its keyboard alternative.** The draw tool is
  pointer-only; the panel now points to clip-by-layer instead of leaving that
  to be discovered.
- **Drawing a clip area no longer opens a popup at every vertex.** Each click
  placed its vertex and then fell through to the map's own click handler, so
  drawing a mask over a layer with popups enabled left one popup behind per
  corner, the last of them sitting on top of the result. A draw mode now owns
  the pointer for as long as it runs, and any popup already open is dismissed
  when drawing starts.

## [1.4.13] - 2026-07-24

STAC conformance hardening: the STAC API now passes stac-api-validator for
the core, collections, and item-search conformance classes, and a CI gate
keeps it that way. Fresh installs with incomplete configuration now fail
loudly at boot instead of seeding a broken admin account.

### Added

- **STAC API conformance is verified in CI.** Every merge to main and a
  nightly run boot the full stack, seed a fixture catalog, and run
  stac-api-validator (v1.0.0 core, collections, and item-search classes)
  against it, so STAC regressions are caught before they ship.
- **Published images link back to the repository.** All published Docker
  images now carry the `org.opencontainers.image.source` label, so GHCR
  package pages link to the GeoLens repository.

### Changed

- **STAC collection licenses reflect their members.** A collection's
  `license` field aggregates from its member records (`various` when they
  mix) instead of hardcoding `proprietary`.
- **Empty STAC collections are hidden.** Collections with no visible STAC
  items no longer appear in the catalog with a fabricated global extent;
  they are omitted from listings and return 404 until they gain an item
  the requester can see.

### Fixed

- **STAC item-search conformance.** A `limit` above the maximum now clamps
  to 200 instead of returning an error; `bbox` and `intersects` together
  are rejected; inverted bounding boxes are rejected; open-ended datetime
  intervals and lowercase RFC 3339 forms are accepted while malformed
  datetimes are rejected; optional link fields are omitted instead of
  serialized as `null`; and the service description is served with its
  OpenAPI media type.
- **Empty admin credentials fail at boot.** The API refuses to start when
  `GEOLENS_ADMIN_USERNAME` or `GEOLENS_ADMIN_PASSWORD` is empty, instead of
  silently seeding an unusable admin account on a verbatim-template
  install. The error says exactly which variable to set.

## [1.4.12] - 2026-07-23

Launch-week hardening: cross-origin map embedding works again on every
production deployment, multi-tab sessions stop signing themselves out, and
the API gains memory observability plus a worker-recycling backstop.

### Added

- **Right-click context menus in the map builder.** Layers, groups, and
  basemaps in the layer stack expose their actions in a context menu with a
  unified grouping model; actions that don't apply are shown disabled with
  the reason instead of silently hidden.
- **"Test Connection" for AI providers.** Admin → Settings → AI can probe
  the configured inference and embeddings endpoints live on demand, with
  per-purpose results — a bad key or endpoint is visible to the operator
  before a user hits it.
- **API worker memory is observable and self-limiting.** Each API worker
  exports an RSS gauge (`geolens_worker_rss_bytes`), logs an hourly memory
  heartbeat, and warns at 60% of the container memory limit. Workers also
  recycle gracefully after `UVICORN_MAX_REQUESTS` requests (production
  compose default 10000; empty disables), so slow memory growth can no
  longer ride a single worker into the container OOM killer.
- **The audit log names things.** The admin audit-log viewer resolves
  resource IDs to current names instead of showing raw UUIDs.
- **Vite dev server behind a tunnel.** `FRONTEND_ALLOWED_HOSTS` allowlists
  tunnelled hostnames for the dev server. (thanks @giswqs for their first
  contribution, #619)

### Changed

- **The reference Prometheus alerts split interactive vs tile latency.**
  The bundled alert rules alert separately on interactive-request p95 and
  sustained tile latency, instead of one blended rule that reliably caught
  neither.
- **Updated dependencies.** anthropic 0.119, openai 2.48, boto3 1.43.55,
  tailwindcss 4.3.3, and refreshed nginx and postgres base images.

### Fixed

- **Cross-origin map embedding works again.** The `/m/` embed shell was
  served through the SPA fallback, which re-entered the root location and
  replaced each embed token's `frame-ancestors` policy with `SAMEORIGIN` —
  blocking token-scoped iframe embeds on every production deployment. The
  shell is now served in place, so the per-token frame policy reaches the
  browser.
- **Multi-tab sessions no longer sign themselves out.** Concurrent
  refresh-token rotation from two tabs invalidated one tab's session; a
  short rotation grace window (`REFRESH_ROTATION_GRACE_SECONDS`, default
  30) ends the strand. An expired session now also presents one global
  signed-out surface and re-mints tile auth once, instead of each map
  component failing separately.
- **SSO users are recorded as verified.** OAuth just-in-time provisioning
  dropped the identity provider's `email_verified` assertion, so every SSO
  user showed as unverified. New sign-ins persist the assertion, returning
  verified logins heal existing rows, and a migration backfills
  GitHub-linked accounts, whose provisioning path guarantees a verified
  email.
- **Ingest handles Socrata exports and 3D GeoParquet.** Colon-prefixed
  columns (`:id`, `:created_at`) in Socrata exports no longer collide with
  SQL bind parameters, and GeoParquet files with Z geometries load instead
  of failing against a 2D staging table. Dimension and Z metadata now also
  appear on the dataset detail page.
- **The map AI recovers from schema-invalid responses.** A model response
  that parses as JSON but fails schema validation now gets a repair round
  (with those tokens counted against the daily AI budget) instead of
  surfacing a raw validation error to the user.
- **Anonymous dataset pages stop spamming 401s.** The dataset detail page
  requested owner-only VRT status for every viewer, guaranteeing 401 noise
  on public raster datasets; the request is now gated to signed-in users.
  Stale cached app shells also self-heal with a one-shot reload when a
  hashed asset 404s after a deploy.
- **Job rows whose worker died mid-run are failed, not stuck.** A worker
  killed mid-job previously left its queue row running forever; those rows
  are now failed so the job can be retried.
- **Short search queries answer instantly.** Typeahead-length queries skip
  the semantic-embedding call entirely — no embedding-provider round-trip
  per keystroke.
- **OGC and STAC clients get a proper 401 on stale credentials.** Expired
  or revoked credentials on standards read paths now surface as 401 so
  clients re-authenticate, instead of being masked by a generic error.
- **Monitoring gauges zero out when a job queue drains.** Queue-depth
  gauges no longer hold their last value after the queue empties, ending a
  class of stale alerts.
- **The two dead API-docs links point somewhere real.** The frontend
  footer's API link targets the hosted API guide, and the OGC landing page
  omits its interactive-docs link in production, where those docs are
  disabled.

### Upgrade notes

- Database migration 0028 runs automatically on upgrade and backfills
  `email_verified` for GitHub-linked OAuth accounts.
- API workers now recycle after 10,000 requests by default in the
  production compose (`UVICORN_MAX_REQUESTS`). Recycling is graceful —
  in-flight requests complete — and setting the variable empty disables
  it. No operator action is required.

## [1.4.11] - 2026-07-19

### Fixed

- **Raster resolutions in geographic coordinate systems are reported honestly.**
  Resolution is stored in the dataset's own CRS units, but the catalog and
  search cards formatted every value as meters — so a 60-arc-second global DEM
  advertised a "2 cm" ground sample distance. Geographic datasets now render
  arc units alongside an approximate ground distance, e.g. `60″ (≈1.9 km)`, and
  sub-arcsecond imagery keeps meaningful precision instead of rounding to `0″`.
- **`geolens publish --tags` and `--collection` now apply.** Both flags were
  accepted and silently ignored. They are applied after the dataset commits,
  so a failure to tag or file the dataset reports which step failed and leaves
  the uploaded dataset in place rather than aborting before its URL is printed.
  The printed dataset URL also points at the web page instead of the JSON API.
- **The installer no longer probes ports it will not bind.** When `DB_PORT`,
  `API_PORT`, or `FRONTEND_PORT` was missing from `.env`, the installer
  defaulted only its own shell variables — so it health-checked and printed
  ports that differed from the ones Compose actually bound. The documented
  values are now persisted to `.env`, keeping the installer, Compose, and the
  printed URLs in agreement.

## [1.4.10] - 2026-07-19

### Added

- **Three deployment knobs for running GeoLens outside Docker Compose.** Each
  is a plain container environment variable with a byte-preserving default,
  so existing Compose deployments are unchanged:
  - GDAL now honors custom S3 endpoints. Reads against MinIO, R2, or any
    other non-AWS S3 backend derive `AWS_S3_ENDPOINT`, `AWS_HTTPS`, and
    `AWS_VIRTUAL_HOSTING` from the existing `S3_*` settings at api and worker
    start, and GDAL subprocesses inherit them. Explicit operator `AWS_*`
    environment — and ambient-credential setups — always wins.
  - `CLIENT_MAX_BODY_SIZE` replaces the frontend image's hardwired `500m`
    upload ceiling. Invalid values fail fast at boot with a clear error
    instead of crash-looping on an nginx config error.
  - `TRUSTED_PROXY_CIDRS` recovers the real client address from
    `X-Forwarded-For` behind a trusted load balancer, restoring accurate
    access logs and anonymous raster rate limiting. Left unset, the rendered
    configuration is equivalent to the previous overwrite behavior. Entries
    are charset-validated, so environment values cannot inject nginx
    directives.

### Fixed

- Dataset detail tabs are clickable again while the Ask AI panel is open. The
  fixed panel covered the Access tab at 1440px, and Structure as well at
  narrower widths; the page now reflows beside the panel.
- Popup custom fields appear as soon as they are configured. Editing a layer's
  popup fields rebuilt the tile request correctly, but maplibre-gl 5.x
  silently dropped the reload while the tile source was paused, so the map
  kept serving the pre-edit column set until a full page reload.
- Popup fields that are configured but null on the clicked feature render as
  `--` instead of vanishing, and the popup's empty state now reads "Zoom in to
  view attributes" when the dataset has columns that low zoom levels strip.

## [1.4.9] - 2026-07-18

### Changed

- **The frontend image can now front the API outside Docker Compose.** Its
  bundled nginx renders its proxy configuration at container start, taking
  the API upstream (`API_UPSTREAM`) and DNS resolver (`NGINX_RESOLVER`) from
  the environment instead of hardwiring Docker-only values. Compose
  deployments are unchanged (the defaults are identical); Kubernetes
  deployments set `API_UPSTREAM` to the api Service's fully qualified name —
  which the community Helm chart
  ([geolens-deployments](https://github.com/geolens-io/geolens-deployments)
  0.3.x) now does. Trailing slashes on `API_UPSTREAM` are stripped, and bare
  IPv6 resolvers are bracketed.
- The install script's ready banner now points at where the admin password
  was configured, and README/SECURITY polish landed alongside it (badge
  links, MCP server in the security-policy scope, an `/api/health` note).

### Fixed

- The public OpenAPI document no longer carries internal operation labels or
  compliance-implying wording.
- Post-1.4.8 audit follow-ups: geometry-only GeoParquet uploads fail with a
  clear ingestion error instead of publishing an empty dataset; primary-key
  rename migrations quote constraint identifiers; the admin sidebar clears
  the navbar on notched devices; the dataset Ask-AI button is no longer
  covered by the pending-edits bar; the public viewer's error page no longer
  overflows when the site banner is shown; Spanish AI-chat wording is
  consistent with the rest of the locale.

## [1.4.8] - 2026-07-18

### Added

- **Ask questions about a dataset in natural language, from its page.** The
  dataset page gains an AI chat panel that answers questions about that
  dataset — counts, statistics, attribute filters, and spatial analysis — and
  can hand a result straight into the map builder to visualize. It uses the
  same read-only, sandboxed NL→SQL path as the builder assistant and is
  scoped to the single dataset in view. Requires a configured AI provider.
- **GeoParquet files can be uploaded and ingested.** `.parquet` joins the
  accepted upload formats, so a GeoParquet dataset is added the same way as
  a GeoPackage, Shapefile, or GeoJSON. (Complements GeoParquet *export*,
  added in 1.4.6.)
- **Coding agents can work with a GeoLens instance through a Model Context
  Protocol (MCP) server.** The new `geolens-mcp` package exposes read-only
  tools — catalog search, dataset schema inspection, feature reads, and
  saved-map metadata — so assistants such as Claude Code, Cursor, and Codex
  can discover and read a catalog from inside a dev session. It authenticates
  with an existing API key (or runs anonymously against public data) and is
  scoped to exactly what that credential can see.
- **Site-wide announcement banner.** Administrators can show a banner across
  the app — enable/disable, message text, and color (info, warning, success,
  destructive) live in Admin → General settings. Disabled by default, and
  empty text means no banner, so existing deployments see no change.

### Changed

- **Accessibility and design-system pass.** A design audit closed contrast,
  color-token, and instrument-system findings across the frontend, including
  a dark-mode warning-text contrast fix.

### Fixed

- **Tile caches roll over after content edits, not only re-uploads.** A
  dedicated per-dataset cache-buster now advances on single-feature edits,
  column DDL, and tile-column changes, so CDN and browser caches stop
  serving stale tiles until max-age expiry.
- **Map builder correctness and polish.** Three builder-audit passes closed
  styling, filtering, viewer, and interaction findings, and adding a dataset
  to a brand-new map no longer leaves it looking unsaved before any edit.
- **Feature and schema editing hardening.** An editing audit tightened
  write-path validation and edit-flag enforcement across single-feature
  edits, column DDL, and record metadata updates.
- **The top navbar and admin sidebar stay pinned** while content scrolls,
  instead of scrolling away or overlapping one another.
- **Dataset quicklook thumbnails no longer crash their consumers on a
  cached 404 response.**
- **The OpenAPI document no longer contains unresolvable schema references.**
  GeoJSON response schemas on the feature and collection-items endpoints
  embedded `#/$defs/...` pointers that dangled at document scope, so strict
  OpenAPI consumers (documentation generators, reference bundlers) rejected
  the whole contract. Those schemas are now fully inlined, and a contract
  test guards every `$ref` in the exported document.

### Upgrade notes

- **PostgreSQL `max_connections` is raised to 80** in the bundled
  `db/postgresql.conf` to cover the API-side job-queue connector. Recreate
  or restart the `db` container after pulling so the new value takes
  effect.

## [1.4.7] - 2026-07-15

This release hardens the platform after a full portfolio audit — access
control, the extension boundary, containers, migrations, and the admin
control plane — and completes the internationalization pass across all four
locales.

### Added

- **Community administrators can download up to 100,000 audit events as CSV
  or JSON.** Share links can expire after 1, 7, 30, or 90 days, and
  non-expiring links remain available.

### Changed

- **Optional distributions now connect to GeoLens through typed extension
  interfaces.** Community images contain only the Apache-2.0 application, and
  the default single-tenant configuration does not load an extension.
- **An installed version covered by a valid commercial license keeps working
  after its maintenance date.** The date controls access to updates and
  support; it does not shut down the installation.
- **The AI assistant defaults to Anthropic's Claude Sonnet 5 model.**
  Deployments that set `LLM_MODEL` explicitly keep their configured model.
- **Updated dependencies across the backend and frontend**, including
  security releases of Pillow (12.3.0) and click (8.4.2).

### Fixed

- **Role-based grants on restricted records now take effect.** The visibility
  filter compared record identifiers against dataset identifiers, so a role
  grant could never surface a restricted record. The gap failed closed
  (nothing was over-exposed); granted users simply did not see the records
  they were entitled to.
- **Restored OGC API Features/Records, STAC, and DCAT conformance.**
  Conformance regressions found by the standards audit are fixed, and the
  suites gate CI again.
- **The published OpenAPI document matches runtime behavior again**, so
  generated SDKs and API clients reflect the deployed contract.
- **Accessibility and design-system fixes across the frontend**, from the
  frontend audit: keyboard navigation, contrast, and component-consistency
  issues.
- **Spanish, French, and German localizations are complete.** The
  internationalization audit closed the remaining untranslated and
  inconsistent strings in all four locales.
- **Workers with a commercial extension installed no longer refuse to
  boot.** The worker's startup assertion demanded extensions from a different
  distribution tier; each tier is now checked only for the extensions it
  actually provides.
- **Ingestion lifecycle hardening.** Stalled ingests are reaped reliably and
  ingest work is isolated per tenant context.

### Security

- **Admin control-plane governance and lifecycle hardened** following the
  admin audit, including tighter authorization on administrative operations.
- **Container images remediated against a Docker audit**, reducing the
  runtime attack surface of the published images.
- **Environment contracts aligned and validated**, so misconfigured
  deployments fail loudly at boot instead of running with silently ignored
  settings.
- **Migration rollback and online schema changes hardened**, with
  lock-sensitive steps bounded so they cannot stall a busy production
  database indefinitely.

### Upgrade notes

- **Database SSL modes now fail closed.** Undocumented `allow` and `verify-ca`
  values no longer boot; use `prefer` or `verify-full` before upgrading.
- **Back up before applying migrations `0018` through `0024`.** The standard
  `scripts/upgrade.sh` flow takes this backup automatically. The migrations add
  tenant identifiers, database roles, row security policies, and tenant data
  schema support. Default single-tenant deployments keep their current behavior
  and do not need an extension or commercial license.
- **Run these migrations with a database role that can create roles.** Managed
  PostgreSQL users may need a separate migration credential with `CREATEROLE`.
  Keep the API and worker on their existing least-privilege runtime credential.
  On a busy database, lock-sensitive steps stop after five seconds instead of
  waiting behind application traffic. Retry the migration during a quieter
  window if that happens.

## [1.4.6] - 2026-07-12

### Added

- **GeoParquet export.** Any spatial dataset can now be exported as GeoParquet
  (`GET /datasets/{id}/export?format=parquet`), and every spatial dataset now
  advertises a GeoParquet download in its DCAT distributions — including a
  backfill so existing datasets gain the distribution automatically.
- **AI-generated metadata on ingest.** Newly ingested datasets can have a
  summary and metadata drafted for them automatically, giving the catalog a
  head start on description quality.
- **`llms.txt`.** A machine-readable `llms.txt` now describes the API surface
  for LLM-based agents and crawlers.
- **Reference monitoring stack.** Ships a reference Prometheus + Grafana
  configuration so self-hosters can stand up metrics and dashboards without
  assembling them from scratch.

### Changed

- **The DCAT catalog is paginated.** Large catalogs no longer serialize every
  dataset into a single response.
- Clarified the distinction between `FRONTEND_TILE_BASE_URL` and
  `CDN_BASE_URL` for tile routing in the Compose documentation.

### Fixed

- **Feature and schema editing hardening.** A round of editing-correctness
  fixes: stricter validation on write paths, correct enforcement of
  per-dataset edit flags, and a clearer draft-editing experience.
- **The style editor no longer clobbers saved categorical symbology.** Opening
  the builder's style editor on a layer with categorical colors preserves the
  saved per-category styling.
- **The installer fails fast on terminal service states** instead of
  soft-passing a crashed or exited service as "still starting."

### Dependencies

- Bumped procrastinate (3.9.0), the SQLAlchemy ecosystem, the TanStack Query
  packages, pytest, `github/codeql-action`, and `docker/login-action`.

## [1.4.5] - 2026-07-11

### Security

- **AI-generated SQL runs under a stricter sandbox.** An explicit
  PostGIS/function allow-policy, rejection of recursive CTEs (at any nesting
  depth), set-generating and collection-amplifying functions, anchoring to
  data tables, a 10-second statement timeout, and a per-user execution lock.
- **Environment AI credentials and OAuth secrets bind to their configured
  destinations.** Operator-supplied keys can no longer be redirected to
  attacker-chosen endpoints via settings or config import; changing a
  provider origin or mode requires rotating the secret atomically, and
  provider fetches use SSRF-safe IP-pinned transports.
- **Feature writes and archive ingestion validate before parsing.** GeoJSON
  writes get a 1 MiB pre-parse cap plus depth/cardinality/coordinate
  validation, and ZIP/XLSX containers are preflighted before extraction.

### Changed

- **Hillshade shading and 3D terrain are now independent controls on a DEM
  layer.** The old either/or "render as" choice is gone: a DEM can paint
  hillshade (with an optional hypsometric elevation tint) and drive the 3D
  terrain mesh at the same time, from one layer. Terrain binds at the map
  level, so duplicating a DEM rendering can no longer accumulate extra
  terrain. Every DEM rendering is reachable in the layer stack, and a DEM
  that draws nothing says so with a "Not shown" badge.
- **Layer icons match everywhere.** The layer stack, the builder legend, and
  the shared-map legend now render the same type icon for every layer,
  including the DEM glyphs (hillshade, terrain, image).

### Fixed

- **Saving an unrelated layer change no longer erases DEM styling.** A
  partial layer update (for example toggling visibility) used to clear the
  layer's saved style metadata — hypsometric tint settings and render mode
  could vanish on the next save. Partial updates now leave untouched fields
  alone.
- **Hiding a DEM layer in the shared-map viewer hides all of it.** The
  legend's eye toggle used to leave the elevation tint painting, the 3D
  terrain mesh extruded, and a phantom legend entry behind; all three now
  follow the toggle, and re-showing the layer restores them.
- **3D terrain no longer intermittently fails to appear on load.** A terrain
  re-apply scheduled around a basemap style change could land mid-transition
  and be dropped silently, leaving a terrain-enabled map flat until an
  unrelated change; the re-apply now retries until the style settles.
- **Terrain status, legend entries, and the 3D mesh stay in lockstep** when
  the bound DEM layer is hidden, on both the builder and the shared-map
  viewer.
- **Maps with an inconsistent saved terrain configuration open normally**
  (terrain simply stays off) instead of failing to load.
- **The hypsometric elevation tint no longer paints areas outside the DEM's
  coverage.** Pixels beyond the data footprint used to render as a solid
  ramp-low band with a hard edge along the coverage boundary; they are now
  transparent.
- **Performance-profile follow-ups from the 2026-07-10 audit** landed:
  faster catalog search paging and reduced tile-request overhead on
  layer-heavy maps.

## [1.4.4] - 2026-07-10

### Changed

- **The "Powered by GeoLens" footer badge now links to getgeolens.com.**
- **Accessibility improvements across the interface.** Upload and export
  progress indicators announce themselves to screen readers, sortable table
  headers report their sort state, form-input borders meet the 3:1 contrast
  minimum, the destructive red is darkened in light mode so error badges and
  text meet the 4.5:1 minimum on tinted surfaces, and animations respect the
  reduced-motion preference.
- **Deleting a user now asks the administrator to type the username to
  confirm.**
- **Locale completeness checks now compare translated values and variables**,
  not just key presence, across all four languages.

### Fixed

- **Admin "Export emails (CSV)" downloads again.** The export opened a
  browser tab without credentials and showed an authentication error instead
  of the file; it now downloads through the authenticated path like the
  audit-log export.
- **Failed requests are easier to recover from.** Error panels gained a retry
  action, API requests time out instead of hanging indefinitely, and an
  in-flight upload can be aborted and retried.
- **Builder polish from the frontend audit.** Map label offsets apply
  correctly, raster styling inputs clamp when leaving the field instead of
  while typing, and a missing tile token surfaces as an error instead of
  rendering an empty layer.
- **A frontend audit pass closed 85 findings in total** across design-system
  consistency, interface resilience, and code health.

## [1.4.3] - 2026-07-10

### Security

- **Layer column changes now require write access.** The four layer-column
  endpoints gated schema-changing operations on read visibility; they now
  require dataset write access like every other mutation.
- **VRT ingestion rejects remote and virtual sources.** A crafted VRT file
  could reference URL or `/vsi`-prefixed sources and make the ingest worker
  fetch them. Source validation now walks the full XML and rejects both.
- **Raster preview and tile fetches no longer follow HTTP redirects.** Both
  the GDAL source-preview path and the bundled Titiler run with
  `GDAL_HTTP_FOLLOWLOCATION=NO`, so a redirect can no longer route an
  already-validated fetch to an internal address.
- **Search facets cap the geometry filter size.** The facets endpoint accepted
  unbounded geometry input that could pin PostGIS on a single request; input
  is now capped at 10,000 characters.

### Added

- **Six curated showcase maps.** The showcase seed now builds six themed maps
  (terrain, Sentinel-2 imagery, plate tectonics, and more) on a rebuilt
  Restless Earth dataset, replacing the older single-map demo seed.
- **Per-user daily AI token budget.** `MAX_AI_TOKENS_PER_USER_PER_DAY` caps
  what any one user can spend on AI calls per day; 0 keeps it unlimited.
- **Edition badge in the admin overview.** Administrators can see at a glance
  which edition a deployment runs.
- **`/api/health` reports the running version and build.** The health payload
  carries `version` and `build` fields so operators can verify what a
  deployment runs over HTTP; release images stamp the exact build commit.

### Changed

- **Unified interface design.** The UI moved to a single design language
  across the catalog, builder, viewer, and admin pages, including contrast
  fixes for accessibility.
- **Translation completeness.** Remaining hardcoded interface strings now go
  through the translation layer, and all four locales (en, es, fr, de) ship
  the full key set.
- **The installer waits longer and no longer cries wolf.** The startup health
  wait rose from 90 to 300 seconds, and a timeout now prints "still starting"
  guidance instead of failing the install while the stack is converging,
  which is common on Apple Silicon where the database image runs emulated.
  The installer also warns when Docker has less than about 8 GB of memory
  available.
- **Titiler updated to 2.0.5.**
- **A custom share-link expiration is now rejected with a validation error on
  the Community edition.** Setting `expires_at` on `POST /maps/{id}/share/`
  without the advanced-sharing entitlement returns 422 instead of 400, so it
  matches how embed tokens already report the same restriction.
- **The dataset rows endpoint returns 503 when the database is unavailable
  instead of an empty page.** An operational database failure (connection loss
  or statement timeout) on `GET /datasets/{id}/rows/` now returns 503 rather
  than a 200 with an empty result set that looked like the dataset had no rows.
  A dataset that is genuinely empty, or has no backing table, still returns 200.

### Fixed

- **Saving a map right after adding a layer no longer clears that layer's
  styling.**
- **Mixed-geometry datasets render fully.** Layers whose table mixes geometry
  families (points, lines, polygons) now render each family instead of
  drawing only one.
- **Files dropped during upload setup are no longer lost.** Dropping files
  onto the import dialog while it was still fetching its configuration
  silently discarded them; they now queue and validate once the
  configuration settles.
- **Anonymous viewers can load `features.geojson` on public datasets.**
- **PNG map exports draw their legend swatches.**
- **AI-assisted builder labels are readable, and active filters show a
  summary pill.**
- **The dataset-count quota is enforced atomically at record creation**, so
  concurrent uploads can no longer slip past the cap.
- **AI chat handles numeric query results reliably.** Provider calls
  serialize decimal values safely and return plain-text output.
- **The frontend container no longer crash-loops when `PUBLIC_APP_URL` is
  set.** The social-preview image rewrite ran at boot in a way the
  unprivileged nginx image could not execute.
- **Two map-builder audit passes** fixed styling, filtering, viewer, and
  export defects across the builder.
- **Interrupted exports clean up after themselves.** A failed export removes
  its temporary directory, and the boot-time sweeper only removes export
  staging entries older than an hour instead of everything it finds.
- **`ENVIRONMENT=production` in `.env` now reaches the containers.** Neither
  compose file passed the variable through, so an operator who set it still
  got the open posture: interactive docs exposed and the OAuth session cookie
  sent without the Secure flag. Both compose files now forward it, and an
  empty value keeps the old `LOG_JSON` fallback behavior.

## [1.4.2] - 2026-07-01

### Changed

- **Public API reference no longer lists the SAML-to-local conversion or
  audit-log-export operations.** Both endpoints are excluded from the published
  OpenAPI schema and the generated docs API reference. They still work at
  runtime for administrators; only their listing in the public schema is
  removed. The Python and TypeScript SDKs are regenerated to match.
- **The OpenAPI description drops the compliance-status wording for the OGC
  endpoints.** The published API summary now says the API implements the OGC
  API building blocks; formal conformance is reported by the `/conformance`
  endpoint itself.

### Fixed

- **New collections appear in the catalog immediately.** The collection
  create endpoint now invalidates the catalog list cache like every other
  collection mutation, so a just-created collection no longer looks like it
  silently failed until the cache expired.
- **The dataset page's AI metadata assist is easier to spot.** The Generate
  summary, keyword assist, lineage, and quality-statement buttons no longer
  use the lowest-emphasis styling that made them read as decorative.

## [1.4.1] - 2026-06-28

### Changed

- **Automated database backups now run by default.** The `backup` service
  (scheduled `pg_dump` + object-storage archive, with daily/weekly retention)
  previously required opting in via `--profile backup`; it now runs on every
  `docker compose up`. Configure schedule and retention with the `BACKUP_*`
  environment variables. Off-site S3 upload remains gated on
  `BACKUP_S3_ENABLED=true` and signs with AWS Signature V4 (Cloudflare R2,
  modern AWS S3, and MinIO compatible).
- **The map builder's AI assistant is available to anyone who can view a map.**
  Viewers — not just the map's owner — can now ask the assistant questions about
  a map's data (counts, statistics, spatial analysis). Using the AI to *edit* a
  map remains limited to the owner, and AI-suggested changes still only persist
  when the owner saves the map.
- **Custom share-link expiration is an advanced sharing control.**
  The backend now enforces the same edition gate the UI already applied; basic
  Community share/revoke is unchanged.
- **Vector tiles send an ETag.** Re-uploaded datasets now refresh in the map
  without waiting for the cache TTL to expire.
- **Editors with AI-chat permission can use builder chat.** Non-admin users
  granted `use_ai_chat` can now open the Map Builder AI assistant when AI is
  configured.

### Added

- **Color map clusters by size.** Clustered point layers in the Map Builder can
  now be colored by cluster size (point count) via a configurable step ramp —
  toggle "Color by cluster size" in the cluster style controls and tune the
  per-tier breakpoints. Default breakpoints are tuned to be visible on typical
  datasets.
- **Standalone `geolens-backup` image.** A multi-arch (amd64 + arm64)
  `geolens-backup` image is now published to GHCR alongside the api, worker, and
  frontend images, so prebuilt installs run backups without a local build.

### Security

- **Embed tokens are now revoked when sharing is withdrawn.** Revoking a share,
  switching a map from public to private, or removing the dataset an embed was
  scoped to now immediately invalidates the corresponding embed tokens (and
  their cached access), so copied iframe/tile URLs can no longer outlive the
  map's sharing state.
- **Per-token iframe domain enforcement on the embed shell.** Restricted embeds
  now serve a token-specific `Content-Security-Policy: frame-ancestors` so the
  embedded document itself is protected by the configured domain allowlist, not
  only the underlying data/tile calls. Unrestricted (Community) embeds remain
  openly frameable; normal app routes keep `SAMEORIGIN`.

### Fixed

- **AI assistant no longer fails with a generic error on maps you don't own.**
  Asking the builder's AI about a map you can view but not edit previously
  surfaced "Something went wrong. Please try again." with a retry that never
  worked; it now answers read-only questions, and genuine permission errors
  show a clear, non-retryable message instead of a blind retry.
- **Map Builder correctness fixes.** Bulk visibility/opacity on a multi-layer
  selection now matches single-layer behavior (companion outlines, labels,
  hypsometric relief, and clusters included); numeric-column filters now show a
  removable chip; per-sublayer basemap opacity now composes with the master
  opacity slider instead of overriding it; switching a line to data-driven color
  clears stale gradient state; adding a dataset while you have unsaved edits now
  appears immediately; a folder group's visibility toggle now hides/shows every
  child layer; and drag-to-add from the catalog handle works reliably on touch.
- **Exported MapLibre styles render correctly.** Style export now emits the
  matching vector `source-layer`, the `cols=` columns needed for low-zoom
  data-driven/label/filter styling, a valid `raster-dem` terrain source, and the
  DEM color-relief layer — so a downloaded style loads with features, labels,
  terrain, and hypsometric tint intact.
- **AI chat undo no longer reverts an unrelated edit.** Clicking Undo on a chat
  query answer can no longer roll back an earlier style change from a previous
  turn.
- **Map builder, admin console, and search polish.** The builder's layer editor
  panel no longer scrolls the whole page; the admin "Published Maps" page now
  lists published maps (it previously always read as empty) and the admin sidebar
  shows live counts; per-user storage usage is reported honestly against the
  configured quota; deactivating a user now surfaces the specific server message;
  the catalog search box reads "Search the catalog"; and the light/dark theme
  toggle now lives only in the top-bar menu.

## [1.4.0] - 2026-06-20

This release adds the demo front door, outbound notifications, and
email-verified signup.

### Added

- **Login-as-landing / demo front door.** The root URL can now serve the login
  page directly as the landing experience, making it easier to present a
  self-hosted instance as a gated demo without a separate marketing layer.
  Controlled by a per-deployment setting; existing installs retain the default
  catalog home.
- **Google Sign-in (Google OAuth provider).** Operators can now enable Google as
  a social sign-in provider through the admin OAuth-providers configuration.
  Configuring the provider ID + client credentials is all that is required; users
  then sign in via the standard OAuth flow.
- **Per-user storage and upload quotas.** Administrators can cap per-user file
  storage and upload usage via admin settings. Quotas are enforced at upload
  time (HTTP 413/422 when exceeded) and are DB-configurable without a restart.
  Quotas are an operator guardrail enforced at upload submission, not an atomic
  billing/security boundary (concurrent uploads may marginally overshoot the
  dataset-count cap; tracked as #302).
- **Outbound notification channels (SMTP email + webhook).** A new notification
  port lets operators configure one or more outbound sinks — SMTP email or an
  HTTPS webhook — for server-side events. Connection parameters (host, port,
  TLS, credentials, webhook URL + secret) are managed in admin Network settings,
  with a test-send button to confirm delivery before relying on them.
- **Event-driven notifications.** Operators can subscribe individual events —
  new-user signup, ingest complete, ingest failure, health alert — to the
  configured notification channels via per-event toggles in admin settings.
  Each event type can be enabled or disabled independently.
- **Email-verified self-serve registration (optional, default OFF).** A new
  `EMAIL_VERIFICATION_REQUIRED` setting (default disabled) enables operator-gated
  self-serve signup with an email-verification step. When enabled, new
  registrations receive a verification email; accounts are activated only after
  the link is clicked. Requires outbound SMTP to be configured. The setting is
  default-disabled and has no effect on installs that do not set it. Known
  limitation: when this mode is enabled with SMTP, self-serve signup is not
  username-enumeration-safe — the HTTP response is uniform but a verification
  email is delivered only for a new (available) username, so a registrant can
  infer username existence out-of-band (tracked as #267). It is rate-limited and
  disabled by default.

### Fixed

- OSS OAuth provider creation no longer fails with a 500 when SAML columns are
  absent from the baseline schema. Migration `0008` adds the necessary columns
  conditionally, resolving the error for fresh installs and existing deployments
  that lack those optional SAML columns.

### Upgrade notes

- **No breaking changes for self-hosted operators.** Pull the new images and run
  the standard upgrade. Schema changes since 1.3.0 are additive migrations
  (`0008`–`0009`). All new features that require configuration (Google sign-in,
  outbound notifications, email-verified signup) are default-disabled; no action
  is needed to preserve existing behavior.

## [1.3.0] - 2026-06-18

This release includes hardening work, map-builder authoring improvements, and
self-hosted release/upgrade updates.

### Added

- **Data-driven classification in the map builder.** Numeric layers can now be
  styled with Jenks natural-breaks, standard-deviation, and manual class
  breaks in addition to the existing equal-interval/quantile schemes, making it
  easier to produce defensible choropleths from your own attribute data.
- **Color-ramp controls for accessible cartography.** Ramps can be reversed in
  place, and the picker now includes color-vision-deficiency-safe (CVD-safe)
  palettes so maps remain legible for color-blind viewers.
- **Per-layer legend customization.** Each layer's legend title and entry
  labels can be overridden independently of the layer name, so published
  legends can use human-readable wording without renaming the underlying
  layer. (Additive migration `0004_add_maps_legend_title`.)
- **Layer search in the builder stack.** Large maps gain a search box to filter
  the layer list by name, plus zoom-to-layer and copy/paste-style and
  bulk-style actions to speed up authoring multi-layer maps.
- **Raster/DEM authoring fidelity.** Adding raster layers now surfaces real
  band labels and band-count metadata, and hillshade/DEM styling reflects the
  actual source instead of placeholder defaults.
- **GeoDCAT-AP discovery profile.** A new GeoDCAT-AP (EU/INSPIRE geospatial
  profile of DCAT-AP) serialization is available alongside DCAT-3 and DCAT-US,
  with catalog, per-dataset, and validation endpoints — broadening
  interoperability with European government data portals.
- **Conformant-by-filtering DCAT feeds + DCAT-3 validation.** The DCAT-3,
  DCAT-US, and GeoDCAT-AP catalog feeds now emit only records that pass that
  profile's validator, so the feeds stay conformant without forcing metadata at
  publish time; incomplete records are skipped rather than emitted
  non-conformant. A DCAT-3 validation endpoint joins the existing DCAT-US one,
  and `REQUIRE_METADATA_FOR_PUBLISH` remains the optional stricter publish gate
  for deployments that prefer enforcement.
- **Terrain guard rails for small-extent DEMs.** 3D terrain now masks
  raster-DEM nodata in the elevation encoding (no more boundary spikes from a
  `-9999` fill) and warns when the active DEM covers only a small slice of the
  viewport, with docs recommending draping a high-res DEM over a coarse global
  DEM for small areas.

### Fixed

- Removed redundant "create" buttons on the empty Collections and Maps pages —
  the empty state now shows a single primary call-to-action instead of three.
- DCAT-US `rights`/usage-constraints now serialize as a list per the schema
  (previously a bare string), so records carrying usage constraints validate
  and appear in the conformant feed.
- Map-builder rendering and persistence correctness fixes: layer style updates
  no longer clobber sibling fields on multi-field restores, disabled strokes no
  longer resurrect on a visibility toggle, empty-array filters no longer break
  rendering, and solid↔pattern fill transitions clean up stale paint keys.
- Numerous backend correctness and robustness fixes across config/settings
  handling, ingest and raster lifecycle, API error shapes, and the CLI/SDK
  round-trip, each landing with a regression test. Performance fixes to several
  hot paths (tile and query routes, AI token budgeting) reduce latency and
  resource use under load.
- Frontend cache, auth, and internationalization fixes: stale cache and auth
  state are cleared more reliably, and locale key-existence/parity is enforced
  so translated strings cannot silently fall back to keys.
- **Raster/COG ingestion restored.** A regression made every raster, COG, and
  VRT-mosaic ingest fail (the STAC `dataset_assets` write resolved its ORM via
  the wrong internal port), so newly uploaded rasters never completed. Fixed,
  with a regression test; the STAC `dataset_assets` table is now populated as
  intended.
- **Public/shared map viewer renders data on first load.** Maps opened via a
  shared link or direct URL — especially 3D-terrain maps — could appear with
  only the basemap (and terrain mesh) because the data layers raced the map's
  style load and were never added. The viewer now retries the layer sync once
  the style settles, so the hillshade relief and all data layers render on a
  cold page load just as they do in the builder.

### Security

This release continues the hardening work from the 1.2.x security advisories
(`GHSA-p23g-mvhj-jh3j` and `GHSA-p77j-g7h5-r2vw`) with additional
regression-covered fixes:

- **Cross-resource re-authorization.** Endpoints that return sub-resources or
  follow references now re-authorize the backing dataset/map rather than
  trusting the URL-level resource, closing several paths where a caller could
  read data from a resource they were not entitled to.
- **Tile and asset privacy and caching.** Private raster and vector tiles and
  derived assets are no longer served with shared-cache headers, so a CDN or
  bundled reverse proxy cannot retain and replay them to later unauthenticated
  requests.
- **Input hardening.** Tightened validation and bounds across request inputs,
  outbound-URL handling, and the AI subsystem to reduce the attack surface for
  malformed or hostile inputs.

### Changed

- **Default-preserving migrations.** Added reversible migrations `0005`–`0007`
  and supporting runtime paths. Self-hosted installs keep the same default
  behavior, require no new configuration, and serve datasets, tiles, and maps
  the same way as before.

### Upgrade notes

- **No breaking changes for self-hosted operators.** The standard prebuilt
  upgrade applies — pull the new images and run the usual upgrade path (see
  [UPGRADING.md](./UPGRADING.md)). All schema changes since 1.2.4 are additive,
  reversible migrations (`0004`–`0007`); no configuration is removed or made
  mandatory. The deployment groundwork is dormant in the default configuration,
  so no action is required to adopt it.

## [1.2.4] - 2026-06-11

### Security

- Record contact, keyword, and distribution sub-resources now re-authorize the
  backing dataset, so a private record's contact details and related metadata
  are no longer disclosed to authenticated users who cannot access that record.
- Private raster and vector tiles are no longer served with shared-cache
  headers. Tiles for non-public datasets are marked private so a shared cache
  (a CDN or the bundled reverse proxy) cannot retain and replay them to later
  unauthenticated requests, including unpublished public-dataset previews.
- The map visibility-check endpoint now authorizes read access to the map
  before reporting its non-public dataset names, so the titles of private
  datasets can no longer be enumerated through maps the caller cannot read.
- Outbound fetches of user-supplied URLs (service probes, STAC and OGC API
  sources, manifest downloads) now pin the validated IP address at connection
  time, closing a DNS-rebinding window where a hostname could resolve to a
  public address during validation and a private address at fetch time.
- The remote-service preview path now passes authorization tokens to GDAL
  through a private (0600) header file and rejects tokens containing control
  characters, preventing token disclosure through the process environment and
  HTTP header injection.
- The deployment's production security posture — API documentation exposure and
  the Secure flag on the OAuth session cookie — is now controlled by an explicit
  `ENVIRONMENT` setting instead of the `LOG_JSON` logging flag. Deployments that
  have not set `ENVIRONMENT` retain their previous behavior.
- The bundled reverse proxy now redacts the `api_key` query parameter from its
  access logs, so API keys passed in the query string are no longer written to
  logs in cleartext.
- The web application now ships a Content-Security-Policy restricting script
  sources, a defense-in-depth backstop against token exfiltration should a
  cross-site scripting issue ever be introduced.
- The STAC `POST /search` endpoint now caps the size of GeoJSON `intersects`
  geometries, matching the existing `GET` limit, to prevent an unauthenticated
  geometry-based denial of service.
- A fresh install now generates strong, unique database and admin passwords
  instead of keeping the published defaults, and no longer silently retains a
  default admin password on a headless (`curl | sh`) install.

### Fixed

- Database migrations upgrade cleanly on deployments of the core package; a
  migration-graph fork that caused `alembic upgrade head` to fail has been
  resolved.
- The background job queue now works on managed/external PostgreSQL configured
  via `DATABASE_URL_OVERRIDE`; the connection's schema search path was dropped,
  which broke job processing and data ingestion on those deployments.
- Admin-configured rate limits (login, global, semantic search, and basemap
  proxy) now take effect when changed, instead of being ignored until the
  service restarted.
- Automated off-site backups to S3-compatible storage now upload successfully;
  the request signature was computed incorrectly and every upload was rejected.

## [1.2.3] - 2026-06-10

### Security

- Map read endpoints, including anonymous and shared-map views, now re-authorize
  each layer's dataset. Layers backed by datasets the caller cannot access are
  omitted, and their signed vector-tile URLs no longer expose private tile data.
- OGC API – Records item lookup by `externalId` now enforces dataset visibility,
  so private catalog records are no longer disclosed to unauthenticated requests.
- Virtual raster (VRT) creation and source addition now authorize each source
  dataset against the caller, preventing one user from compositing another user's
  private raster into a VRT they own and reading its pixels back. VRT
  source-listing and status responses now omit members the caller cannot access.
- AI metadata-assist endpoints now authorize the requested dataset, preventing a
  user from generating drafts against another user's private dataset, which
  previously exposed that dataset's metadata, source, schema, and sample values.

## [1.2.0] - 2026-06-02

### Added

- Map plugins are the supported extension point for map-builder behavior.
- Share links support optional expiration timestamps and non-expiring links.
- Single-band raster styling now includes percentile and standard-deviation
  stretch controls.
- Layer labels expose clearer saved-state indicators in the map builder.

### Changed

- Renamed the legacy map-widget vocabulary to map plugins across API schemas,
  database columns, frontend labels, and generated SDK surfaces.
- Updated public package metadata to version `1.2.0` across the backend,
  frontend, CLI, and SDK packages.
- Simplified public documentation around installation, support routing, and
  release notes.

### Fixed

- Preserved map render-mode settings across save and reload.
- Improved share-link settings rendering for allowed origins, expiration
  presets, embeds, and exports.
- Tightened public docs examples so first-run API requests include an
  executable JWT minting flow.

### Removed

- Removed the dormant DEM contour-line control from the map builder.
- Removed public runbook stubs for deferred product surfaces.

## [1.1.0] - 2026-05-20

### Added — Map Builder API surface

- `GET /maps/` lists maps visible to the current user.
- `POST /maps/` creates a saved map.
- `GET /maps/{map_id}` returns a saved map and its metadata.
- `PUT /maps/{map_id}` updates map metadata and core view settings.
- `DELETE /maps/{map_id}` removes a saved map.
- `POST /maps/{map_id}/duplicate/` duplicates a saved map.
- `PATCH /maps/{map_id}/layers` reorders or updates map layers.
- `POST /maps/{map_id}/layers` adds a dataset layer to a map.
- `POST /maps/{map_id}/layers/bulk-delete` deletes multiple layers.
- `DELETE /maps/{map_id}/layers/{layer_id}` removes a single layer.
- `GET /maps/{map_id}/history` lists map revision history.
- `GET /maps/{map_id}/style.json` returns a MapLibre style document.
- `GET /maps/{map_id}/share/` returns the active share token hint.
- `POST /maps/{map_id}/share/` creates a share token.
- `PATCH /maps/{map_id}/share/` updates share-token expiration.
- `DELETE /maps/{map_id}/share/` revokes a share token.
- `GET /maps/{map_id}/thumbnail/` returns the saved thumbnail.
- `PUT /maps/{map_id}/thumbnail/` stores a map thumbnail.
- `POST /maps/import` imports a saved map payload.

### Changed

- `PUT /maps/{id}/thumbnail/` request body changed from `text/plain` to a
  structured payload so clients can validate thumbnail metadata consistently.

## [1.0.2] - 2026-05-05

### Fixed

- Hardened quickstart configuration examples and local development setup.
- Published packaging fixes for the install script, containers, CLI, and SDKs.
- Moved detailed product documentation to docs.getgeolens.com while keeping the
  repository README focused on orientation and local development.

## [1.0.1] - 2026-05-04

### Fixed

- Corrected release packaging metadata and generated SDK artifacts.
- Improved smoke-test coverage for the demo stack and CLI install path.

## [1.0.0] - 2026-05-03

### Added

- Initial public release of the GeoLens catalog, API, map builder, CLI, SDKs,
  Docker development stack, and public documentation entrypoints.

[Unreleased]: https://github.com/geolens-io/geolens/compare/v1.38.1...HEAD
[1.38.1]: https://github.com/geolens-io/geolens/compare/v1.38.0...v1.38.1
[1.38.0]: https://github.com/geolens-io/geolens/compare/v1.37.0...v1.38.0
[1.37.0]: https://github.com/geolens-io/geolens/compare/v1.36.0...v1.37.0
[1.36.0]: https://github.com/geolens-io/geolens/compare/v1.35.0...v1.36.0
[1.35.0]: https://github.com/geolens-io/geolens/compare/v1.34.0...v1.35.0
[1.34.0]: https://github.com/geolens-io/geolens/compare/v1.33.0...v1.34.0
[1.33.0]: https://github.com/geolens-io/geolens/compare/v1.32.0...v1.33.0
[1.32.0]: https://github.com/geolens-io/geolens/compare/v1.31.0...v1.32.0
[1.31.0]: https://github.com/geolens-io/geolens/compare/v1.30.1...v1.31.0
[1.30.1]: https://github.com/geolens-io/geolens/compare/v1.30.0...v1.30.1
[1.30.0]: https://github.com/geolens-io/geolens/compare/v1.29.2...v1.30.0
[1.29.2]: https://github.com/geolens-io/geolens/compare/v1.29.1...v1.29.2
[1.29.1]: https://github.com/geolens-io/geolens/compare/v1.29.0...v1.29.1
[1.29.0]: https://github.com/geolens-io/geolens/compare/v1.28.0...v1.29.0
[1.28.0]: https://github.com/geolens-io/geolens/compare/v1.27.1...v1.28.0
[1.27.1]: https://github.com/geolens-io/geolens/compare/v1.27.0...v1.27.1
[1.27.0]: https://github.com/geolens-io/geolens/compare/v1.26.0...v1.27.0
[1.26.0]: https://github.com/geolens-io/geolens/compare/v1.25.1...v1.26.0
[1.25.1]: https://github.com/geolens-io/geolens/compare/v1.25.0...v1.25.1
[1.25.0]: https://github.com/geolens-io/geolens/compare/v1.24.0...v1.25.0
[1.24.0]: https://github.com/geolens-io/geolens/compare/v1.23.1...v1.24.0
[1.23.1]: https://github.com/geolens-io/geolens/compare/v1.23.0...v1.23.1
[1.23.0]: https://github.com/geolens-io/geolens/compare/v1.22.0...v1.23.0
[1.22.0]: https://github.com/geolens-io/geolens/compare/v1.21.1...v1.22.0
[1.21.1]: https://github.com/geolens-io/geolens/compare/v1.21.0...v1.21.1
[1.21.0]: https://github.com/geolens-io/geolens/compare/v1.20.0...v1.21.0
[1.20.0]: https://github.com/geolens-io/geolens/compare/v1.19.1...v1.20.0
[1.19.1]: https://github.com/geolens-io/geolens/compare/v1.19.0...v1.19.1
[1.19.0]: https://github.com/geolens-io/geolens/compare/v1.18.1...v1.19.0
[1.18.1]: https://github.com/geolens-io/geolens/compare/v1.18.0...v1.18.1
[1.18.0]: https://github.com/geolens-io/geolens/compare/v1.17.0...v1.18.0
[1.17.0]: https://github.com/geolens-io/geolens/compare/v1.16.1...v1.17.0
[1.16.1]: https://github.com/geolens-io/geolens/compare/v1.16.0...v1.16.1
[1.16.0]: https://github.com/geolens-io/geolens/compare/v1.15.1...v1.16.0
[1.15.1]: https://github.com/geolens-io/geolens/compare/v1.15.0...v1.15.1
[1.15.0]: https://github.com/geolens-io/geolens/compare/v1.14.2...v1.15.0
[1.14.2]: https://github.com/geolens-io/geolens/compare/v1.14.1...v1.14.2
[1.14.1]: https://github.com/geolens-io/geolens/compare/v1.14.0...v1.14.1
[1.14.0]: https://github.com/geolens-io/geolens/compare/v1.13.1...v1.14.0
[1.13.1]: https://github.com/geolens-io/geolens/compare/v1.13.0...v1.13.1
[1.13.0]: https://github.com/geolens-io/geolens/compare/v1.12.0...v1.13.0
[1.12.0]: https://github.com/geolens-io/geolens/compare/v1.11.1...v1.12.0
[1.11.1]: https://github.com/geolens-io/geolens/compare/v1.11.0...v1.11.1
[1.11.0]: https://github.com/geolens-io/geolens/compare/v1.10.0...v1.11.0
[1.10.0]: https://github.com/geolens-io/geolens/compare/v1.9.0...v1.10.0
[1.9.0]: https://github.com/geolens-io/geolens/compare/v1.8.0...v1.9.0
[1.8.0]: https://github.com/geolens-io/geolens/compare/v1.7.1...v1.8.0
[1.7.1]: https://github.com/geolens-io/geolens/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/geolens-io/geolens/compare/v1.6.1...v1.7.0
[1.6.1]: https://github.com/geolens-io/geolens/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/geolens-io/geolens/compare/v1.5.1...v1.6.0
[1.5.1]: https://github.com/geolens-io/geolens/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/geolens-io/geolens/compare/v1.4.13...v1.5.0
[1.4.13]: https://github.com/geolens-io/geolens/compare/v1.4.12...v1.4.13
[1.4.12]: https://github.com/geolens-io/geolens/compare/v1.4.11...v1.4.12
[1.4.11]: https://github.com/geolens-io/geolens/compare/v1.4.10...v1.4.11
[1.4.10]: https://github.com/geolens-io/geolens/compare/v1.4.9...v1.4.10
[1.4.9]: https://github.com/geolens-io/geolens/compare/v1.4.8...v1.4.9
[1.4.8]: https://github.com/geolens-io/geolens/compare/v1.4.7...v1.4.8
[1.4.7]: https://github.com/geolens-io/geolens/compare/v1.4.6...v1.4.7
[1.4.6]: https://github.com/geolens-io/geolens/compare/v1.4.5...v1.4.6
[1.4.5]: https://github.com/geolens-io/geolens/compare/v1.4.4...v1.4.5
[1.4.4]: https://github.com/geolens-io/geolens/compare/v1.4.3...v1.4.4
[1.4.3]: https://github.com/geolens-io/geolens/compare/v1.4.2...v1.4.3
[1.4.2]: https://github.com/geolens-io/geolens/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/geolens-io/geolens/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/geolens-io/geolens/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/geolens-io/geolens/compare/v1.2.4...v1.3.0
[1.2.4]: https://github.com/geolens-io/geolens/compare/v1.2.3...v1.2.4
[1.2.3]: https://github.com/geolens-io/geolens/compare/v1.2.0...v1.2.3
[1.2.0]: https://github.com/geolens-io/geolens/releases/tag/v1.2.0
