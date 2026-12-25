# Upgrading GeoLens

An upgrade pulls the new images, backs up the database, runs the migrations
(fail-closed), and brings the stack up behind a health gate. A failure before
the migrations leaves the database untouched; fix it and re-run. If you need to
roll back after the migrations ran, re-pin the old version and restore the
pre-upgrade dump, or your own backup of an external database. The
[upgrade guide](https://docs.getgeolens.com/guides/quickstart/upgrade/) has the
full procedure, the manual and source-build flows, and the notes for each release.

> **Major PostgreSQL upgrades are a special case.** A release that moves the
> bundled PostgreSQL to a new major version cannot be applied with an image
> pull: the old `pgdata` volume will not open. Follow
> [RUNBOOK.md § 6](RUNBOOK.md#6-major-postgresql-version-upgrade-17--18)
> instead. `scripts/upgrade.sh` compares the running server's major with the
> target release's and stops before changing anything when they differ.

Upgrades keep the existing database login. To switch the API and worker to
the dedicated login used by new bundled prebuilt installs, schedule a separate
maintenance window and follow the [runtime role adoption steps](RUNBOOK.md#adopt-the-single-tenant-runtime-role-on-an-existing-install).

## Which install do you have?

```bash
grep -E '^(COMPOSE_FILE|GEOLENS_VERSION)=' .env
```

- **Prebuilt images:** `COMPOSE_FILE=docker-compose.prod.yml` and a pinned
  `GEOLENS_VERSION`. `scripts/upgrade.sh` automates this path.
- **Source build:** `COMPOSE_FILE=docker-compose.yml` (or unset) and no
  `GEOLENS_VERSION`. `scripts/upgrade.sh` does not modify it. Update the
  checkout and rebuild, following the guide's
  [source-build steps](https://docs.getgeolens.com/guides/quickstart/upgrade/#source-build-upgrade-alternative).

### Unreadable bind mounts

If the database logs show `Permission denied` for `/etc/postgresql/custom.conf`
or `/docker-entrypoint-initdb.d/10-init.sh`, check the host files. A checkout
made under `umask 077` can leave them readable only by the host user. The
installer leaves existing checkouts alone. A prebuilt upgrade sets permissions
when Git replaces a mounted file. It keeps local changes to
`db/postgresql.conf` and `scripts/init-db.sh`. Check unchanged files by hand.

For a private checkout, verify that the paths below are unmodified release
files, contain no local secrets and have no symlinks in their paths. Set
`db/postgresql.conf` to mode `0644` and both `scripts/init-db.sh` and
`scripts/lib/configure-runtime-db-role.sh` (if present) to `0755`. Keep
`.env` at `0600`. For a source build, the container users also need read
access to the tracked files in `backend/app`, `backend/alembic` and
`frontend`. They need to traverse the mounted directories, including
`scripts`. Give the backup container read and execute access to
`scripts/backup-entrypoint.sh` (mode `0755`). Avoid recursive permission changes.

Check the [startup lock and migration status](RUNBOOK.md#if-the-script-itself-dies-mid-way)
before retrying. PostgreSQL skips initialization scripts when the data
directory already contains a cluster. If the first startup failed during
initialization, preserve the volume. For a disposable first install, start
again in a fresh directory with a distinct Compose project name and new
volumes. If the volume may contain data, have the database operator verify
the schemas, extensions and roles before restarting the application.

## Upgrade

If an earlier build marked migration 0114 complete,
[check row retention](#review-paused-row-retention) before running or
retrying the upgrade.

Before upgrading, move any operator files, such as manifest sources, out of
`workspace/exports/<uuid>/` and `tenants/<id>/workspace/exports/<uuid>/`.
GeoLens reserves these paths for workspace exports. Deleting an export, or
cleaning up one that failed, was cancelled or expired, can delete the entire
directory, including your files. When the live catalog identifies the export
and tenant, [local backups](RUNBOOK.md#what-each-backup-cycle-captures) skip
files with generated names such as `workspace.json` unless the dump lists them
as part of a ready export.

If you registered foreign tables, views that call functions with restricted
access, or views whose rows depend on `current_user`,
[prepare them for `geolens_reader`](#exports-read-as-geolens_reader) before
upgrading.

Before upgrading to 1.38, pause new credentialed service imports, re-uploads
and manual refreshes. Let those jobs finish before starting the upgrade.
Queued jobs survive in PostgreSQL, but their one-time credentials sit in the
shared cache. Recreating the bundled Valkey clears them. In any other cache
they expire after 15 minutes with no worker running. If a job reports that its
credential expired or a refresh records `credential_expired`, start the
operation again with a valid service credential.

If you run the scheduled `backup` service, [save a recovery set](#save-a-recovery-set)
and leave the service stopped. The helper starts it after the migration
succeeds. If the upgrade fails or you put it off, nothing restarts it for you.
Follow the [recovery steps](RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback)
to resume backups. After a restore,
[reconcile storage](RUNBOOK.md#reconcile-storage-after-restore-or-rollback) first.

After upgrading, check that a matching dump and globals file, any required
file archive, and `/backups/.last-success` are all newer than the new backup
container's start time. Docker can report the service healthy using the old
marker.

If you use `BACKUP_S3_ENABLED=true`, check that the backup role has
`s3:GetObject` on `backups/daily/staging-*.tar.gz` and
`backups/weekly/staging-*.tar.gz`. The backup service can read all those
archives to [check for missing files](RUNBOOK.md#what-each-backup-cycle-captures).
An unreadable archive fails that check.

If you moved every file to object storage, or deleted the last one, and an older
staging archive is still kept, backups fail until you confirm it. Verify the new
storage and its backups, then run
`docker compose exec backup touch /backups/.allow-empty-staging`. If backups run
as uid 1001 on an [NFS export](#backups-run-without-root) that refuses root, use
`exec -u 1001`.

### Workspace exports

Before stopping services or running migrations, [cancel any queued or
running workspace export](RUNBOOK.md#13-workspace-exports) and wait for the
worker to stop reading. A running export holds a PostgreSQL snapshot and
can block a schema change. Stopping the CLI leaves the job on the server.

Migration `0120_workspace_transfers` adds the transfer tables. On a rolling
upgrade, migrate before starting the new workers. Update all workers that
consume `ingest` before accepting exports. Older workers can't run the
cleanup task on that queue. Wait until all API replicas and the frontend
proxy are current before using the new CLI command. An older API returns
404. The new proxy explicitly disables compression for export downloads
to preserve byte ranges. Disable compression on this route at any other proxy.

If you run the backup service, replace it with the new version before the
first local export. Older versions can archive unfinished exports.

Check that the worker can create hard links and run `fsync` on files and
directories in `upload_staging`. Reserve `.geolens-workspace-volume-v1` in
the volume root. Preserve this hidden file when moving storage and follow the
[restore checks](RUNBOOK.md#reconcile-storage-after-restore-or-rollback)
if you change providers.

Each single-tenant worker that consumes `ingest` starts a separate
`workspace` queue consumer with one slot, in addition to
`WORKER_CONCURRENCY`. Keep `ingest` on at least one worker. **Do not add
`workspace` to `WORKER_QUEUES`.** Budget one extra PostgreSQL listener
connection per such worker unless `DB_USE_EXTERNAL_POOLER=true` disables
notifications. Allow pool capacity for the export itself, including the
snapshot, table reader and concurrent schema checks.

Review **Export workspace** in Admin > Settings > Permissions. The new
`transfer_workspace` permission defaults to on for administrators, even
with a saved matrix that lacks the entry. GeoLens ignores stored grants
to other roles and rejects them on save. Remove those grants from any
configuration you plan to import.

### Save a recovery set

The dump that `scripts/upgrade.sh` takes covers the database only. Backup
rotation keeps one set per day, so the first backup after the upgrade replaces
any earlier set from that day. Before the first attempt, copy a complete set
out of the backup volume.

1. Stop ArcGIS migrations. Pause uploads, imports and refreshes until you
   finish the upgrade, and let running jobs finish. The upgrade reopens the app
   as soon as it succeeds. To check it first, [block access](RUNBOOK.md#close-the-upgrade)
   at your proxy or firewall.
2. Restart the backup service, which takes a backup at once, and follow its
   log.

   ```bash
   docker compose --project-directory . restart backup
   docker compose --project-directory . logs --since 1m --follow backup
   ```

   Once that cycle prints `Backup cycle complete`, press Ctrl+C and run
   `docker compose --project-directory . stop backup`.
3. Copy that cycle's dump, globals file and staging archive with step 0 of the
   [full restore](RUNBOOK.md#step-by-step-full-restore-db--object-storage). The
   three names carry the same timestamp, which you set as `stamp`. The cycle can
   finish without an archive when uploads live in a bucket or there are none
   yet. Then copy the set
   [without one](RUNBOOK.md#2-select-the-newest-valid-dump).
4. Copy the state file of every ArcGIS migration into `./restore` as well.
   Give each copy a name that identifies its plan.
5. In the same shell, move the set to a private directory that rotation can't
   reach.

```bash
[ ! -e "backups/recovery-${stamp:?}" ] && mkdir -p backups &&
  mv ./restore "backups/recovery-$stamp"
```

For an external database or a storage bucket, record the matching recovery
point with your provider. If you don't run the backup service, copy the
`upload_staging` volume with your own tools while the API and worker are
stopped. Keep the set until you have verified the upgrade or rollback and a
newer backup. Keep the ArcGIS state copies for as long as you might resume a
migration.

### Stage the upgrade helpers

For older installs, including 1.37 and earlier, get a trusted copy of
the release containing these instructions in a separate directory.
Follow that copy's `UPGRADING.md` and `RUNBOOK.md` from here on. The upgrade
doesn't replace the ones in your installation, and an older runbook can send you
to the wrong dump.

```bash
# target is the exact version, without the leading v. release_dir must not exist yet.
target='<X.Y.Z>'
release_dir="$HOME/geolens-release-$target"
git clone --depth 1 --branch "v$target" \
  https://github.com/geolens-io/geolens.git "$release_dir"
```

Run the staged helper directly. The installed helper doesn't update
itself. The installer only offers an upgrade if it recognizes an executable
helper that records the rollback and keeps writers stopped during restore.
It also refuses to restart or hand off an upgrade while the lock or
rollback record exists. Follow
[the recovery steps](RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback)
if a previous attempt left either one behind. If an attempt with the
installed 1.37 helper or an older one failed during the migration, it left no
record. Stage the helpers below, then
[restore its dump](RUNBOOK.md#if-an-older-script-made-the-failed-attempt)
before you run them.

From the install directory, with `release_dir` still set to that absolute path,
stage the helpers. Copy all three files together. The private directory must
sit beside `scripts/` so that the helpers find the installation's `.env` and
the release sync can replace `scripts/lib` without changing the staged copy.

```bash
helpers="$(mktemp -d "$PWD/.upgrade.XXXXXX")" &&
  mkdir "$helpers/lib" &&
  cp "${release_dir:?}/scripts/upgrade.sh" "$release_dir/scripts/restore.sh" "$helpers/" &&
  cp "$release_dir/scripts/lib/common.sh" "$helpers/lib/" &&
  chmod 700 "$helpers/upgrade.sh" "$helpers/restore.sh" &&
  printf 'Staged helpers in %s\n' "$helpers"
```

Continue only if the command prints the directory. Keep that path through
all retries and any rollback. In a new shell, set `helpers` to it and `target`
to the same version again.
[Closing the upgrade](RUNBOOK.md#close-the-upgrade) installs these three files
in `scripts/`. Until then the installed `restore.sh` can be a version that
refuses `--keep-stopped`. **Never drop that option to get past the error.**
An older script can restart the worker before the files are back and let it
delete rows under a restored retention rule.
For a bundled database run the following command.

```bash
"$helpers/upgrade.sh" "${target:?}"
```

For an external database, first follow the backup procedure below and pass
`--external-db-backup-taken` to the same helper. If the installed scripts
already match this release, you can use `./scripts/upgrade.sh` instead and
set `helpers="$PWD/scripts"` for the rollback commands.

Without a version, the script uses `curl` to look up the latest stable
GitHub Release. If the lookup fails, pass a version you have verified.
For an internal mirror, set `GEOLENS_REPO_URL` to its Git URL. The script
then uses the mirror's highest `vX.Y.Z` tag unless you pass a version.

In a git checkout the script first fetches the target release tag so the
compose files and mounted scripts match it. If that fetch fails, the script
stops before changing anything; retry once the network is back. To upgrade with
the compose files, scripts and `db/postgresql.conf` already on disk instead, add
`--keep-current-files` (`"$helpers/upgrade.sh" --keep-current-files "${target:?}"`) and
review those files against the release afterwards.

The script pulls the images while the app keeps serving, stops `api` and
`worker`, takes a verified `pg_dump -Fc` to
`backups/pre-upgrade/<db>_pre_<old>_to_<new>_<timestamp>.dump`, runs the
migrations, pins the new `GEOLENS_VERSION` in `.env`, and starts the stack. Those
last steps are an outage. [RUNBOOK.md § 10](RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback)
covers how long it lasts and what to do if the script dies part-way.

Keep `backups/pre-upgrade/rollback.txt` and the original dump through all
retries. The record identifies the source release and database revision.
If the migration fails or Docker loses its exit status, the script leaves
both writers stopped. Follow [the recovery steps](RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback)
before retrying. [Archive the record](RUNBOOK.md#archive-the-rollback-record)
once you have verified a successful upgrade. After a rollback, archive it before
you start any writer.

That dump reads only `POSTGRES_DB` in the bundled `db` container. When
`MIGRATION_DATABASE_URL_OVERRIDE` or `DATABASE_URL_OVERRIDE`, from your shell or
`.env`, points the migration at another server or database, the script takes no
dump and stops before changing anything. Stop `api` and `worker`, back that
database up (or rely on your provider's point-in-time recovery), then rerun with
`"$helpers/upgrade.sh" --external-db-backup-taken "${target:?}"`. If an attempt
stops before any migration runs, the script can start the writers again. Stop
them and take a new backup before you rerun. A rollback restores the last backup
taken before the attempt that created `rollback.txt`. The API
also migrates `DATABASE_URL_OVERRIDE` when it starts, unless
`GEOLENS_API_RUN_MIGRATIONS=false` or `GEOLENS_RUNTIME_DB_ROLE` is set, so the
script stops when that names a different database from the migration URL. When
both name the same database through different hosts or ports, such as a pooler
and a direct connection, it says so without printing either: if they are in
fact two databases, both are migrated, and `GEOLENS_API_RUN_MIGRATIONS=false`
leaves the migration to the migrate step. The script does not see these variables when a Compose
override file sets them.

**Rolling upgrades with raster workers.** Pause raster replacements, including
local uploads, presigned upload requests and retries for manifest replacements.
Let existing worker jobs finish, including cleanup, and take all old API
instances and workers out of service. Before resuming replacements, verify
that every serving API instance and worker is running the new version. An
old worker can delete an original file that a newer worker has just archived.
The standard `scripts/upgrade.sh` procedure already stops the API and worker.

Older API versions cannot tell which raster a pending upload was credited
against. If you need to roll back, follow the [pre-upgrade restore procedure](#rollback).

Catalog storage quota is separate from temporary staging usage. Concurrent
retries can use extra staging space until cleanup. See the runbook for
[abandoned multipart upload cleanup](RUNBOOK.md#abandoned-multipart-uploads-bucket-hygiene).

**Open dataset edits.** Ask editors to finish or copy unsaved drafts somewhere
they can recover them before closing or reloading old tabs. Once every API
instance and the web app are upgraded, have editors reload the app and reopen
the dataset before resuming edits. If a version check returns 409, keep the
draft and review the current feature, field metadata or column preview before
deciding whether to retry.

The 1.38 API offers optional version checks for feature updates and deletes
(including batch deletes), field metadata updates and resets, and column
deletion using the version from its references preview. Update API clients to
send the version from the read the edit is based on. A request that omits the
version can still overwrite a newer edit, reset field metadata or delete a
feature or column. An API instance older than 1.38 ignores the version and
reports success, so pause competing edits until every instance is upgraded.

**Open map drafts.** Before the upgrade, ask editors to finish any open map edits. For drafts
that span the upgrade, reopen the map after all API instances have upgraded
and check the layers before saving. Older API instances cannot record which
layers an editor saw. A client that sends only `expected_updated_at` can get
409 `stale_write` when the server cannot tell whether a missing layer was
visible. If access changed without a change to the map timestamp, reopening
the map can still leave that conflict in place.

Review the latest map before retrying. Use a client that sends all layer IDs
from that read in `expected_layer_ids`, including any you intend to remove.
To remove only a layer, you can also list its ID in `removed` on
`PATCH /api/maps/{map_id}/layers`. To clear terrain, send the source dataset
ID from the latest read in `expected_terrain_dataset_id`.

If you monitor tile cache hits or misses, remove `table_name` filters and
groupings from custom dashboards and alerts before rollout. The counter names
stay the same. A query like `sum(rate(geolens_tile_cache_hits_total[30m]))`
includes both versions. Older samples have no `provider` label. After the
last API process restarts, wait for the longest query window to pass before
filtering or grouping by `provider` (`redis` or `in_memory`). For the example
above, wait 30 minutes. Reimport the [Grafana dashboard](infra/monitoring/grafana-dashboard.json)
for the new lookup rate panel. The ratio panels show no data when traffic stops.

For table-level diagnostics, temporarily set **Log Level** to `DEBUG` under
**Admin > Settings > General** and save. On installations that already use
`ENV_ONLY_CONFIG=true`, set `LOG_LEVEL=DEBUG` and recreate the API containers.
Look for `tile_cache_lookup` in the API logs, then restore the previous log
level. The logs sample 1% of lookups with a table name matching
`[a-z][a-z0-9_]{0,62}`. They omit names starting with an underscore, including
those generated from dataset titles that start with a digit.

Datasets keep their last three previous versions by default, where earlier
releases kept one, so the database can grow to about three times a replaced
dataset's size per dataset. Set **Previous versions kept per dataset** to 1
under Settings > Storage, or send `{"settings": {"previous_versions_kept": 1}}`
to `PUT /settings/` as an admin, to keep the earlier behaviour.

GeoLens no longer sends a service credential (an ArcGIS token, a username and
password, or an API key) to a plain `http://` service address. Probing,
previewing, importing and refreshing such a service with a credential now
fails with `credential_over_http`, and that includes refreshes of datasets you
imported earlier. Move the service to `https://` where you can. For intranet
services without TLS, list their hosts in `SERVICE_CREDENTIALS_ALLOW_HTTP_HOSTS`
in `.env` (comma-separated, `host` or `host:port`) and restart `api` and
`worker`. Deployments that don't use the bundled Compose files, such as Helm
charts and the cloud templates, must pass the variable to both the api and
worker containers.

Importing, re-uploading or refreshing a service that needs a token (an
org-shared or private ArcGIS layer, for example) needs a shared cache, and
without it those requests fail with `credential_store_unavailable` (503).
`install.sh` now enables the bundled Valkey on prebuilt-image installs
(`COMPOSE_FILE=docker-compose.prod.yml`). An install made earlier doesn't have
it: add `cache` to the end of any existing `COMPOSE_PROFILES` list (don't
replace it), plus `VALKEY_PASSWORD=<openssl rand -hex 32>` and
`REDIS_URL=redis://:<that password>@valkey:6379/0`, to `.env`, then run
`docker compose up -d`. Re-running `install.sh` sets the same values when they
are missing. Source builds and installs with their own cache set `REDIS_URL` to
that cache instead, and need no bundled service.

ArcGIS service datasets with BigInteger, DateOnly or TimestampOffset fields
imported earlier hold those fields as text. Their next refresh is held for
review once, with the type changes listed. Accept it to switch to bigint,
date and timestamptz columns. TimeOnly fields stay text.

ArcGIS web maps imported or migrated with `geolens arcgis migrate` before this
release stack their layers upside down: the layer that draws at the bottom in
ArcGIS draws on top in GeoLens. The upgrade doesn't change them. Reorder their
layers in the map builder. A map imported through
`POST /maps/import/arcgis-webmap` can instead be deleted and imported again.
A rerun of `geolens arcgis migrate` translates a map it created again, in the
new order, when the web map changed in the portal since the last run or a
layer is still owed, as long as the map wasn't edited in GeoLens since then;
otherwise it leaves the layers as they are. Don't delete a migrated map to
redo it: a rerun reports it as gone and doesn't create it again. A
`style.json` exported earlier lists layers in the reverse of their draw order;
export it again.

Before upgrading the server or the CLI, stop ArcGIS migrations and copy each
state file into the [recovery set](#save-a-recovery-set). Use the path you
passed to `--state`, or the default `arcgis-migration-state.json` next to the
plan. Which file to resume with depends on the database. While it still holds
what the newer CLI wrote, use the latest state file and a CLI that can read it,
because an older copy can repeat those writes. After restoring the pre-upgrade
database, resume with a duplicate of the copy saved with it. A newer file lists
items the restored database doesn't have, and a rerun won't create them again.
See [Resuming and reports](cli/README.md#resuming-and-reports).

The default number of simultaneous tile renders falls from ten to four per
API process for each of the separate vector and raster budgets. An explicit
`TILE_POOL_MAX_SIZE` still sets both limits. If you set only
`TILE_POOL_MIN_SIZE` to a value from five through ten, the pool keeps that
many connections and admits four renders at a time. Count those connections
when [sizing the deployment](RUNBOOK.md#sizing-a-deployment). To use the
smaller pool, remove the minimum override or set it to four or less.

Every existing map starts with "Readers can open the attribute table" on. While
it is on, the map's embed tokens can page its layers' rows through
`GET /datasets/{id}/rows/`, within each dataset's `tile_columns` allowlist
when it has one. To
turn it off, clear the setting under Settings > Readers in the map builder, or
send `show_attribute_table: false` in `PUT /maps/{id}`. To limit the columns,
set `tile_columns` with `PATCH /datasets/{id}`.

Migration 0101 drops the four `catalog.datasets.previous_version_*` columns,
which have been empty since 1.27. Neither 1.27 nor 1.28 reads them, so a
rolling upgrade from 1.28 keeps working. Coming from 1.26, use
`scripts/upgrade.sh`, which stops `api` and `worker` before it migrates, or
upgrade to 1.27.1 first.

During a rolling upgrade to 1.30, an instance still on 1.29 hides a scene saved
with a `transition` until it is upgraded; the stored scene is kept. A draft
saved through a 1.29 instance drops the story's reader settings (navigation,
layout, theme), so set them again once every instance is on 1.30. Chapters,
blocks and scenes without a transition are kept.

Migrations 0104 and 0105 add nullable columns and widen the API key scope
check, and 1.31 reads none of them, so a rolling upgrade from 1.31 keeps
working. A `map_author` key is refused by an instance still on 1.31.

From 1.32, an admin transfer of a map revokes that map's embed tokens, and
while public visibility is restricted to admins, embed tokens a non-admin
minted on a private or internal map stop working. Mint new ones as the new
owner or an admin where a map needs them. Reads by a caller with no sign-in or
API key (OGC API, STAC, catalog search) now stop after 30 seconds of database
time and answer 503; set `DB_ANONYMOUS_READ_TIMEOUT_SECONDS` to change it.

`SESSION_SECRET_KEY` is a new optional signing key for the OAuth sign-in
session cookie. Unset, it falls back to `JWT_SECRET_KEY`. If you set it, use at
least 32 characters that differ from the JWT secret and the tile signing key,
or the API refuses to start, and use the same value on every API replica. New installs get one generated; an
existing `.env` keeps what it has. `install.sh` and `upgrade.sh` now keep the
mode of an existing `.env` and create a new one with mode 600.

During a rolling upgrade to 1.32, an instance still on 1.31 answers 403 to a
tile URL that a 1.32 instance signed for an embedded map. Embedded maps can
miss tiles until every instance is on 1.32, and a map opened during the upgrade
recovers on reload. After a rollback to 1.31 the same happens for up to 16
minutes, until the URLs signed by 1.32 expire. Single-instance installs are not
affected.

1.33 has no migrations. Upgrade the Python SDK to 1.33 before you read job
status with it: a SQL Server import or refresh can now report a `zm_dropped`
warning, and the 1.32 SDK raises on a warning kind it doesn't know. A SQL
Server dataset imported earlier gains its Z and M values, and a point table
its `Point` type, at its next refresh, which publishes without a review. A
remote COG with a colour table imported before 1.33 keeps its stretched
rendering; delete it and import it again to draw it from the table. The new
import is a new dataset, so add it back to the maps that showed the old one:
the delete is refused while one of your own shared maps shows it, and it
removes the layer from other users' maps. An
existing DEM mosaic keeps nearest-neighbour resampling until you run
**Regenerate** on its Source tab.

1.34 runs two migrations that only add nullable columns and two partial
indexes, so instances still on 1.33 keep serving while they run. A map update
that leaves out `bookmarks`, as a 1.33 SDK or client sends it, keeps the
bookmarks the map has. Publish manifest version 2 is a preview: finish
upgrading every worker before you send a version 2 publish. During a rolling
upgrade a version 2 job waits for an upgraded worker, and a worker still on
1.33 that takes it first leaves it to fail at the stale-job sweep. To publish
again after that, upload the file again and apply with the new
`upload:<job_id>`, because the first upload is used up. Version 1 manifests
are not affected. Overlay authors: `EXTENSION_API_VERSION` is 26.

1.35 runs one migration, 0108, which replaces the worker's job-fetch function
in place with the body procrastinate 3.11 ships. Its signature and result are
unchanged, so workers still on 1.34 keep fetching jobs while it runs.
Finish upgrading every worker before you republish a raster through a publish
manifest, version 1 or 2, or send a version 2 publish that names `groups`. A
1.34 worker doesn't know the raster replacement job, so the job is left to
fail at the stale-job sweep and the dataset's publish run stays held until
then. A 1.34 worker that takes a version 2 job ignores its groups: the dataset
publishes without being shared, and a replacement whose entry drops a group
(`groups: []`) still reaches the groups the dataset has. A manifest raster
republish replaces the raster, and the old one can't be restored.

Upgrade the Python SDK and CLI to 1.35 before you read the status of a version
2 job with them: the job can now report a `manifest_groups_left_off` or
`manifest_widening_kept` warning, and the 1.34 SDK raises on a warning kind it
doesn't know.

A finished upload that nothing has claimed yet now waits 24 hours, or
`PENDING_JOB_TIMEOUT_SECONDS` plus an hour if that is longer, before the stale
sweep cancels it, when its file is staged on disk. That is every upload unless
storage is S3, which holds the file in the bucket and already used that cutoff.
It includes a file uploaded for a publish manifest that hasn't been applied
yet, even when the manifest will replace an existing dataset, and a URL import
that has finished downloading. On disk, a file sent to an existing dataset's own
replace upload is held by that dataset from the start and keeps the ordinary
timeout. The staging directory can hold unclaimed files for that long. An API
instance or worker still on 1.34 cancels a finished upload after
`PENDING_JOB_TIMEOUT_SECONDS` itself, an hour by default, so finish upgrading
every instance, API and worker, before you upload a large version 2 batch.

A plain upload or URL import at the account's dataset cap is now accepted and
refused at commit, with the same 422, where it used to be refused at upload.

A dataset export's `where` filter now accepts one condition in a stated
filter language, and anything else answers 400: comparisons, `AND`, `OR`,
`NOT`, `IN`, `BETWEEN`, `LIKE`, `ILIKE` and `IS`, column names, plain string
and number literals, and parentheses. Check saved export links and scripts
before you upgrade. Text after the condition is refused, and so are function
calls, the symbolic pattern operators (`~~`, `~~*`; write `LIKE` and
`ILIKE`), a chained comparison such as `a < b = c`, and a condition nested
more than 16 levels deep. A mixed-case column needs double quotes, and so
does a column named with a reserved word such as `"order"`. There is no
deprecation window, because the old reading can't be kept safely.

A table registered on 1.35 gets `geom_4326` as a stored generated column, and
1.34 can't edit its features. A refresh on 1.35 does the same for a registered
table whose `geom_4326` column is missing. Finish upgrading every instance
before you register tables or refresh such a table, and expect feature edits
on them to fail after a rollback to 1.34.

If a reverse proxy of your own sits in front of GeoLens, such as an ingress
controller or a load balancer, let it accept a request line of 16 KiB
(`large_client_header_buffers 4 16k;` in nginx). The bundled frontend proxy
now does. A map whose layers read many columns of one dataset asks for vector
tiles with a URL longer than the usual 8 KiB default, and a proxy that refuses
it leaves those layers blank.

In 1.35, overlay authors: `EXTENSION_API_VERSION` is 28. `ProcessingPort` gains
required methods, and `apply_manifest_maps` takes new arguments and can return
a minted share link under `MINTED_SHARE_KEY`; see the changelog.

1.36 runs three migrations, 0109 to 0111, which add columns and a check
constraint and change nothing that exists, so instances still on 1.35 keep
serving while they run. A layer a publish manifest removes from a map while a
1.35 instance runs the publish isn't recorded, so a full map save that still
sends that layer brings it back as before.

From 1.36, an enabled generic OIDC provider needs a discovery URL or an
authorization endpoint. One saved earlier with neither no longer shows on the
sign-in page, and a configuration export that holds it no longer imports: the
import answers 422, and an overwrite restore is refused as a whole. Before you
upgrade, check the Auth tab of the admin settings for such a provider, and give
it a discovery URL or its endpoints, or turn it off.

From 1.36, a map's thumbnail and share image are withheld once the datasets
the map draws change. An image stored before 1.36, or by an instance still on
1.35 during a rolling upgrade, doesn't record its datasets and keeps being
served. Once every instance is on 1.36, clear those images once:

```bash
docker compose exec api /app/.venv/bin/python -m app.modules.catalog.maps.clear_unstamped_images
```

The map builder stores a new image the next time someone who can edit the map
opens it. Until then a map whose thumbnail was cleared shows a placeholder in
the map gallery, and a shared link to a map whose share image was cleared
previews with the site's card image. After running the command, reload the
app and open your public maps in the builder once; a page that has already
tried to capture an image for a map may not try again. Images stored by 1.36
are kept, so the command is safe to run again; add `--dry-run` to count what
it would clear first. A map that another change holds is named and skipped:
run the command again to clear it.

After upgrading to 1.36, run this once in a single-organization deployment:

```bash
docker compose exec api /app/.venv/bin/python -m scripts.repair_restored_bindings
```

A table you registered, replaced from a file and then restored to its
registered version on 1.35 or earlier is still bound as an upload, so OGC,
aggregate and export reads treat it as a copy GeoLens made. The command binds
each such dataset as registered again when its version rows and the restore's
audit entry agree, leaves any other dataset as it is, and prints how many
datasets it checked, repaired and skipped, by reason. An analysis result
restored the same way is bound as a table GeoLens made, so deleting it drops
the table instead of leaving it in place. Each repair records a
`dataset.binding_repair` audit event. It is safe to run again. It exits with
status 1 when another change held a dataset or changed its binding during the
run (`locked`, `changed`); run it again to pick those up. It also exits with
status 1 when a dataset's repair failed (`error`). It goes on to the other
datasets. A rerun may fail on that one again, so check the logged exception
for that dataset's id first.

Some skips need you to decide:

- `restore_audit_missing`: the restore's audit entry is gone, which an audit
  retention setting can cause.
- `restored_version_unrecorded`: the version the dataset was restored from
  doesn't record whether it came from a registration. Versions kept before
  1.27, and rows an earlier migration wrote, look like this.

  For either, open the dataset's version history. If the version it was
  restored from is a table you registered, you can leave the dataset as it is,
  read as a copy, or delete it and register the table again. The delete leaves
  your table in place, but it also discards the dataset's metadata, map layers,
  collection memberships, shares and kept versions, and the new dataset gets a
  new id.
- `relation_missing`: nothing holds the dataset's table name any more. Delete
  the dataset, or put the table back and run the command again.
- `binding_not_upload`: a registered table replaced from a service URL or a
  database import and then restored keeps that binding. The command leaves it
  as it is.

A dataset replaced on 1.22 kept the version it replaced, usually its first
import, with no record of where that version came from, and the upgrade to
1.27 recorded it that way. GeoLens can't tell such a version of an upload from
one of a table you registered. Restoring it leaves the dataset's table looking
like one you registered: replacing the dataset's data is refused with
`registered_table_reupload_unsupported`, and deleting the dataset leaves the
table in the database. An upload's version kept on 1.23 or later records its
format and restores as an upload.

From 1.37, if such a dataset is an upload, you can tell GeoLens so, and from
1.38 also if it is a copy of a service. First check that a GeoLens import
created its table: you didn't create that table in the database and register
it. GeoLens can't check this for you. Then, for an upload, run:

```bash
docker compose exec api /app/.venv/bin/python -m scripts.repair_restored_bindings --as-upload <dataset_id>
```

The command prints what it would change and changes nothing. A dry run that
passes means only that nothing GeoLens recorded contradicts an upload. Run it
again with `--apply` to record the dataset's live data as an upload. For
data restored from version 1, from 1.38 it records the upload format that
the dataset's one `dataset.create` audit event names, if it names one.
Otherwise it records the one the dataset carries, which is the format of the
file that replaced the version, not necessarily the one first uploaded. From
then on GeoLens treats the table as its own:

- replacing the dataset's data is accepted and keeps the table as a previous
  version;
- deleting the dataset drops the table;
- restoring another kept version over the table is no longer refused;
- once that version is kept, retention pruning or deleting the version drops
  its table.

If the table was in fact one you registered, a delete drops it, and a
replacement keeps it only until pruning or a version delete drops it.

For a dataset copied from a WFS, OGC API Features or ArcGIS feature service,
run the same command with `--as-service <dataset_id>` instead. It records the
dataset's service type, and it also refuses unless the dataset still records
the service it was copied from, with a URL and a layer, and that service's
type is the dataset's format. From then on a refresh from the service keeps
the table as a previous version, as a replacement does.

The command refuses, with the reason, and exits with status 1 when:

- the dataset isn't bound as an upload, or for `--as-service` as a service
  copy;
- for `--as-service`, the service it records is missing, lacks a URL or a
  layer, or is of another type than the dataset's format;
- its live data wasn't restored from a kept version;
- the version it was restored from records a format, or GeoLens recorded it
  from the dataset, as it records a registered table's version;
- from 1.38, the version it was restored from is version 1, and a
  `dataset.create` audit event of the dataset records no format, as a
  registration does. An analysis output's event records none either, and
  GeoLens made its table, so it isn't refused. When there is no single event
  with a format to check, the command says so;
- the version it was restored from has no row at all. An upload or service
  copy replaced on 1.22 and restored before 1.27 is in this state; see below;
- nothing holds the dataset's table name, or a view or foreign table does.

Each change records a `dataset.binding_repair` audit event, and running it
again changes nothing.

A version the upgrade recorded this way that is still kept, and was never
restored, has the same gap: deleting the dataset, pruning or deleting that
version leaves its table in the database. Version 1 holds the data the dataset
was created with, and the dataset's `dataset.create` audit event records the
format of that import, or none for a registration. From 1.38, to record
those formats, run:

```bash
docker compose exec api /app/.venv/bin/python -m scripts.repair_restored_bindings --kept-versions
```

It lists each such kept version it would stamp with a format, and each it
leaves, with the reason, and changes nothing. Run it again with `--apply` to
record the formats. It stamps only a kept version 1 whose dataset has exactly
one `dataset.create` event, that event names a format, and whose kept table is
a table. It leaves the rest:

- `registered_at_creation`: an event records no format, as a registration
  does, so the kept table is yours, and a delete leaves it, as it should;
- `create_audit_missing`, `create_audit_repeated`,
  `create_audit_unrecorded`: no single event says how the dataset was created,
  which audit retention, or a dataset created before 1.10, leaves. If you know
  a GeoLens import created that version, drop its table yourself after
  deleting the dataset or the version. The command prints each table's name,
  and the `dataset.delete` audit event lists it under `detached_relations`
  (`dataset.previous_version_detached` names it for a version delete or
  pruning);
- `analysis_output`: an analysis created the dataset, so GeoLens made the
  kept table, but a kept version has no format that says so. Drop the table
  yourself after deleting the dataset or the version, as above;
- `restored_copy`: the kept version was itself restored from a version the
  upgrade recorded this way, or from one with no row. The command doesn't
  stamp it. If a GeoLens import created that data, drop its table yourself
  after deleting the dataset or the version, as above;
- `not_first_version`: nothing on record says where a later version came
  from;
- `relation_missing`, `relation_not_table`: nothing, or a view or foreign
  table, holds the kept name.

Each stamp records a `dataset.binding_repair` audit event. It exits with
status 1 when another change held a dataset or changed its kept version during
the run (`locked`, `changed`), or when a stamp failed (`error`); run it again
to pick those up. Running it again changes nothing it already stamped.

An upload or service copy replaced on 1.22 and restored before 1.27 has no row
for the version it was restored from, so `--as-upload` and `--as-service`
refuse it as `chain_broken`, and
nothing GeoLens checks tells its table from one you registered. You can check
it by hand in `psql`. First see which version the live data was restored from,
and how the dataset was created:

```sql
SELECT v.version_number, v.restored_from_version, v.source_format
FROM catalog.datasets d
JOIN catalog.dataset_versions v
  ON v.dataset_id = d.id AND v.version_number = d.current_version
WHERE d.id = '<dataset_id>';

SELECT created_at, details->>'source_format' AS created_as
FROM catalog.audit_logs
WHERE action = 'dataset.create' AND resource_id = '<dataset_id>';
```

If the live row records no format, was restored from version 1, and the one
`dataset.create` event names a format such as `geojson` or `wfs`, a GeoLens
import created that data. If an event names no format, the dataset was
registered: leave it as it is. If there is no event, GeoLens has no record,
and only you know whether you created the table in the database.

For a file import, take a backup, make sure no import, refresh or restore of the
dataset is running, and record the format the `dataset.create` event names on
its live version with the statement below. It checks the same things itself, so it changes nothing
unless the live row has no format, was restored from version 1, no row for
version 1 exists, and the dataset has exactly one `dataset.create` event and
that event names a file format. It records a `dataset.binding_repair` audit event,
as the commands do. When the event names a service (`wfs`,
`arcgis_featureserver` or `ogcapi_features`), the statement changes nothing,
and neither command applies: both refuse a dataset whose version 1 has no
row. Leave it as it is, or import the service again as a new
dataset. GeoLens made the old table, so drop it yourself after deleting the
old dataset, as above.

```sql
WITH created AS (
  SELECT min(a.details->>'source_format') AS source_format
  FROM catalog.audit_logs a
  WHERE a.action = 'dataset.create' AND a.resource_type = 'dataset'
    AND a.resource_id = '<dataset_id>'
  HAVING count(*) = 1 AND count(*) FILTER (
    WHERE jsonb_typeof(a.details->'source_format') = 'string'
      AND a.details->>'source_format' NOT IN ('', 'wfs',
        'arcgis_featureserver', 'ogcapi_features', 'created', 'stac', 'database')
  ) = 1
), recorded AS (
  UPDATE catalog.dataset_versions v SET source_format = c.source_format
  FROM catalog.datasets d, created c
  WHERE d.id = '<dataset_id>' AND v.dataset_id = d.id
    AND v.version_number = d.current_version AND v.source_format IS NULL
    AND v.restored_from_version = 1 AND d.source_format IS NOT NULL
    AND NOT EXISTS (
      SELECT 1 FROM catalog.dataset_versions o
      WHERE o.dataset_id = d.id AND o.version_number = 1
    )
  RETURNING v.dataset_id, v.version_number, d.table_name, v.source_format
)
INSERT INTO catalog.audit_logs
  (id, action, resource_type, resource_id, details, created_at)
SELECT gen_random_uuid(), 'dataset.binding_repair', 'dataset', dataset_id,
  jsonb_build_object(
    'relation', 'data.' || table_name, 'version_number', version_number,
    'restored_from_version', 1, 'recorded_format', source_format
  ),
  now()
FROM recorded;
```

It should report `INSERT 0 1`; `INSERT 0 0` means a check failed and nothing
changed. From then on GeoLens treats the table as its own, as after
`--as-upload`. The statement covers only data restored straight from version
1: for data restored from a restore, such as version 5 from version 3 from
version 1, it also reports `INSERT 0 0`, and the dataset stays as it is, so
deleting it leaves its table in the database.

From 1.36, registering a view, materialized view or foreign table whose `gid`
repeats, or is missing on a row, is refused, and a refresh flags such a
dataset. Views registered earlier are checked only at their next refresh. Check
them all once, in a single-organization deployment:

```bash
docker compose exec api /app/.venv/bin/python -m app.processing.ingest.gid_uniqueness
```

The command flags each dataset whose view has a repeated or missing `gid`, or
that it couldn't check within 10 seconds, clears the flag on the others, and
prints a count of each with the ids of the flagged datasets. A flagged dataset
shows a warning on its page, and one whose ids repeat refuses feature edits
with 409. Give such a view a `gid` of its own on every row that doesn't change,
such as its base table's key, then refresh the dataset. The command exits with
status 1 when it couldn't read a view, or its dataset row stayed locked, or
the dataset was republished during the check; run it again for those.
A dataset whose view was already dropped before the command started is not
checked, listed or counted, so exit status 0 doesn't show that every registered
dataset was checked.

`MAX_RASTER_UNCOMPRESSED_MB` is new, default 20480. A raster whose width,
height, bands and data type come to more than that many megabytes
uncompressed is refused with `raster_too_large` when it is previewed, imported
or used to replace a dataset, and a VRT mosaic whose half-resolution overview
would be over it is built without that overview. The api and the worker both
read it; the bundled Compose files pass it to both, and Helm charts and other
deployments must do the same. If you raised `UPLOAD_MAX_SIZE_MB` well past its
default, raise this too.

An account can now run at most two file or service previews at once, and a
third answers 429 with `Retry-After`. With `REDIS_URL` set, every API worker
shares the count. Without it each API worker process counts on its own, so an
account can run two previews per process. While the cache doesn't answer,
previews run without the limit.

From 1.36, `scripts/restore.sh` restores into a new database and swaps it in
only once the restore succeeds, keeping the database it replaced as
`<db>_before_restore_<timestamp>`. A restore with that script needs free disk
for a second copy of the database. The release sync leaves the installed
`restore.sh` in place. Use the [staged copy](#stage-the-upgrade-helpers) for rollback.

From 1.36, overlay authors: `EXTENSION_API_VERSION` is 29. `ProcessingPort` gains the
required `manifest_publication_refusal`, `apply_manifest_maps` takes
`pending_datasets` in a new shape, and `plan_manifest_groups` and
`RecordAudienceQuery` gain optional members; see the changelog.

From 1.37, a GET or HEAD request runs in one read-only database transaction
that reads a single snapshot (`REPEATABLE READ, READ ONLY`). Migration 0112
adds the `catalog.cache_generations` table; it only adds, so instances still on
1.36 keep serving while it runs. Overlay authors: this change moves
`EXTENSION_API_VERSION` to 30, and the write recheck below moves it to 31.
Code that writes on the request session during a GET, such as an identity
extension that provisions a user or a status route that marks a stale job,
now fails with PostgreSQL's "cannot execute ... in a read-only transaction",
and a commit on that session raises `SnapshotSessionError`. Move the write to a
session of its own. For a write the response doesn't need,
`run_when_released(db, work)` from `app.core.db.read_snapshot` runs `work`
once the request has closed its session, and `work` opens `side_session()`
for the write; `audit_emit` already does this for audit rows. A GET that
has to read its own write back keeps the earlier `READ COMMITTED` session by
declaring `dependencies=[Depends(read_committed_session)]` on the route, from
the same module.
`ProcessingPort` gains the required `refresh_caller`, and `search_datasets`
gains the optional keyword `embedding`.

Also from 1.37, a map, layer or sharing write is judged again once it has
waited on the rows it changes. A caller whose account, session or API key
ended before the change applied gets 401 where 1.36 answered 403, and one
whose permission was withdrawn by then gets 403 `Missing permission` where
the write used to go ahead. A dataset, record, collection or story write,
such as a feature or column edit, a reupload, a VRT change, a metadata or
keyword change or a collection's membership, gets the same 401 when its
caller's account, session or API key ended while it waited for its rows;
1.36 answered 403 for an ended account and let the write go ahead for an
ended session or key. A map copy answers 409
`Another change to this map is in progress. Retry shortly.` when its source
map is held for two seconds by a delete or ownership transfer of that map,
or by a write or clearing of its thumbnail or share image; saves of the
source map and its layers do not hold a copy up. Overlay authors:
`EXTENSION_API_VERSION` is 31, and `ProcessingPort` gains the required
`recheck_after_locks`, which takes `session`, `user` and the keyword-only
`dataset_reads=()`, `references_caller=False` and
`unreadable_is_missing=False`. Core passes each keyword by name and only
where it applies: AI map generation passes `dataset_reads` and
`references_caller`, a VRT source change passes `references_caller`, and
adding a VRT source also passes `dataset_reads` and `unreadable_is_missing`.
A port that leaves a keyword out answers 500 on the routes that pass it.
Code that writes a map, its layers, share or embed tokens, a group grant or
a record's visibility on any session (request, worker, task or script) for
no caller wraps the write in `system_write` from `app.platform.write_fence`.
A write that inserts a row referencing its caller answers 409
`This account is being changed. Retry shortly.` when the caller's account
stays held by another change past the request's lock wait.

From 1.37, user names and emails are unique regardless of letter case.
Migration 0113 adds four unique indexes on `catalog.users` and changes no
account. The 1.36 API already enforces these rules. Before 1.36, simultaneous
sign-ups could store names or emails that differ only in case, such as
`Alice` and `alice`. Neither account can sign in. The migration lists these
accounts and stops without changing them. Earlier migrations may already
have committed. Keep the writers stopped, fix the duplicates as
described below and retry the same target version. You can check for
duplicates before upgrading with the query in the next section.

If you ran `configure-runtime-db-role.sh` before 1.37 on Amazon RDS with
PostgreSQL 16 or later, the master user may still be a member of the runtime
role. `RUNBOOK.md` has the query that finds the membership and the `REVOKE` to
run once.

From 1.37, `TITILER_MALLOC_ARENA_MAX` is no longer read, and TiTiler runs with
no glibc arena cap. Remove it from `.env`. To keep a cap, set
`MALLOC_ARENA_MAX` on the `titiler` service in a Compose override file. When
`.env` sets `COMPOSE_FILE`, as a prebuilt install's does, add the override to
that list after the base file, separated by a colon, or Compose ignores it.

1.38 runs eight migrations, 0114 to 0121. 0114 pauses
[row retention](#review-paused-row-retention) and 0119 removes account names
from [analysis lineage](#lineage-of-analysis-outputs). The others add tables and
indexes, and 0115 replaces two search indexes.

In a rolling upgrade, stop every 1.37 worker before the migrations. Running
instances of the 1.37 API can keep serving during them, but don't restart one:
by default it runs Alembic first and won't start on the newer schema. Replace
them all before you resume raster replacements, dataset edits or retention
changes.

If a migration stops, earlier ones may already have been applied. Keep the
workers stopped, fix the cause and retry the same version. If you used
`scripts/upgrade.sh`, keep the API stopped too and follow the
[recovery steps](RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback)
before you retry.

Let running imports and analyses finish before you upgrade. The 1.37
containers are still killed at once when they stop, which leaves their jobs
marked as running until recovery finds them. From 1.38, `docker compose stop`
and `docker compose restart api worker` give the API and worker up to 30 seconds
to finish, and Compose waits 35 before it kills them. `docker compose restart`
without service names stops the database at the same moment, so a running job can
still fail. Use `docker compose stop` and then `docker compose start` for the
whole stack. The API, worker and migrate containers have the
`KILL` capability for this. If your override file starts the API or worker with
its own `sh -c`, begin that command with `exec`.

The backup service now writes its files as uid 1001, not root. You don't need to
act before the upgrade. On storage that uid 1001 can't write, such as some SMB
shares, exFAT disks and NFS exports, backups keep running as root and the log
says what to change. If your backups live in a host directory, read
[Backups run without root](#backups-run-without-root).

The bundled database runs with `jit = off`. If you run your own PostgreSQL, turn
JIT off for the GeoLens database, because compiling a large catalog search can
take seconds: `ALTER DATABASE geolens SET jit = off;`, with your database's
name. It applies to new connections.

The 1.38 CLI refuses an instance URL that contains a username, a password or an
unusable port, or names no host, and a token or API key with surrounding
whitespace or non-ASCII characters. An empty `--token` or `--api-key` is refused too, where it used to
prompt. A `config.toml` that isn't valid stops commands that need the saved
instance, and `geolens login` no longer replaces it. The MCP server refuses the
same addresses in `GEOLENS_INSTANCE`. The CLI now reads `config.toml` and a
`refresh --auth-file` as UTF-8, so save a file in another encoding, such as
Windows ANSI, again as UTF-8. Check scripts and saved logins.

If you publish the same version 2 manifest on a schedule, the first run after
the upgrade undoes sharing changes made in GeoLens on datasets whose entries
name `visibility` or `groups`. That can remove people's access or give it back.
It never gives access back on a dataset whose data was changed in GeoLens since
its last publish: such an entry only takes access away, and warning `A053` says
that narrower sharing was kept. Run the manifest with `dry_run` first. Affected
datasets answer `update`, and warning `A057` marks the ones more people could
open. To manage sharing in GeoLens, leave both fields out of the entry.
`visibility: private` without `groups` also ends a group share made in GeoLens.

Sharing that can't be put back stays as it is. The entry answers `skip` with a
warning: `A056` when one of the owner's shared maps needs the access or a publish
key may not add a group the entry names, and `A020` when the caller can't make
the dataset public. If a map in the same manifest gives up the access, run the
manifest again to finish. A repeated entry can also fail with `dataset_busy`, in
the entry's `errors`, while a refresh is running or another change holds the
dataset. A scheduled publish that always passed can fail this way; run it again
later.

When the CLI can't read a server reply, some commands now exit 5 instead of
1 or 4. A script that retries on 4 or 5 should run these commands with
`--json` and check `status` first: `unreadable` means the work may have
started. `geolens admin users import` has no `status`: check `unconfirmed`,
which names the user who may already exist. The 1.38.0 changelog lists the
other exception.

## Exports read as geolens_reader

On a single-tenant server, releases after 1.38.0 read the table behind a dataset
export as `geolens_reader` instead of the application's database login. Every
install has this role, and GeoLens grants it each table it creates or registers.
Three kinds of registered dataset can need a step from you, best done before you
upgrade. Foreign tables and views that call restricted functions fail to export
until the role has the access described below. Views whose rows depend on
`current_user` still export, with no error or warning, but the file can hold
fewer rows, other rows or none.

Run the SQL in the GeoLens database as a superuser. On a managed database, use
the owner of the object instead: the foreign server for a user mapping, the view
or table for a change to it, or the database, schema, table or function for a
grant. Map tiles and AI queries read as `geolens_reader` too, so map it to a
remote account that can only read, and grant it only functions that are safe for
them to run.

**Foreign tables.** A registered foreign table, a table with a foreign partition
or inheritance child, or a `security_invoker` view over either needs a user
mapping on the foreign table's server that `geolens_reader` can use: its own, or
else the one for `PUBLIC`. With `postgres_fdw`, that mapping normally needs a
password. Any other view uses its owner's mapping and needs nothing. This lists
the foreign tables whose server has no mapping for the role and no `PUBLIC`
mapping with a password:

```sql
SELECT f.ftrelid::regclass AS foreign_table, s.srvname AS server
FROM pg_foreign_table AS f
JOIN pg_foreign_server AS s ON s.oid = f.ftserver
WHERE NOT EXISTS (
    SELECT FROM pg_user_mappings AS m
    WHERE m.srvid = s.oid AND (
        m.umuser = 'geolens_reader'::regrole
        OR (m.umuser = 0 AND EXISTS (
            SELECT FROM unnest(m.umoptions) AS o WHERE o LIKE 'password=%'
        ))
    )
);
```

A listed server that uses another wrapper may work as it is. The query doesn't
check the role's own mapping for a password, because PostgreSQL can hide that
mapping's options from you. If a table that isn't listed fails the read under
"To check a dataset" below because a password is required, drop the role's
mapping on its server and create it again as below.

Before you create a mapping, check that the role carries GeoLens's mark, which
installs older than 1.11 can lack:

```sql
SELECT shobj_description('geolens_reader'::regrole, 'pg_authid');
```

If this doesn't return `geolens-managed-reader-role:v1`, mark the role first. An
unmarked role that has a mapping makes `scripts/restore.sh` fail.

1. Step 3 revokes `CONNECT` on the database from `PUBLIC`. Grant it by name to
   every login except `POSTGRES_USER` that uses the database, such as a separate
   tile login:

   ```sql
   GRANT CONNECT ON DATABASE <database> TO <login>;
   ```

2. Step 3 refuses an unmarked role that already has a mapping. List any mappings,
   note their options, which you may need a superuser to see, and drop them:

   ```sql
   SELECT srvname, umoptions FROM pg_user_mappings WHERE usename = 'geolens_reader';
   ```

   ```sql
   DROP USER MAPPING FOR geolens_reader SERVER "<server>";
   ```

3. Run `docker compose exec -T db /usr/local/bin/configure-runtime-db-role`, or
   [reconcile an external database](RUNBOOK.md#adopt-the-single-tenant-runtime-role-on-an-existing-install).
   Releases before 1.11 don't have this command, so there do these steps after
   the upgrade.

Then create a mapping for each server, the dropped ones included. `postgres_fdw`
normally needs a password here, because `geolens_reader` isn't a superuser:

```sql
CREATE USER MAPPING FOR geolens_reader SERVER "<server>"
    OPTIONS (user '<remote user>', password '<remote password>');
```

**Views that call restricted functions.** PostgreSQL checks `EXECUTE` against the
role that reads a view, not against the view's owner. If you revoked it from
`PUBLIC` for a function that a registered view calls, grant it to the role. With
the [dedicated runtime login](RUNBOOK.md#adopt-the-single-tenant-runtime-role-on-an-existing-install),
that applies to every function in the `data` schema.

```sql
GRANT EXECUTE ON FUNCTION <schema>.<function>(<argument types>) TO geolens_reader;
```

A function that isn't `SECURITY DEFINER` and reads tables outside `data` also
needs `SELECT` on them, and `USAGE` on their schema, for the role.

**Views whose rows depend on `current_user`.** An export reads the view as
`geolens_reader`, so a condition on `current_user` sees that name instead of the
login's. `current_role` and `user` are the same value. The export succeeds and
logs no warning, but the file can hold fewer rows, other rows or none. Change the
view's condition, or the table it looks the role up in, so that it admits
`geolens_reader`. Map tiles and AI queries read as this role too, so they then
get the same rows. This lists the views to check, in every schema, because a
view in `data` can read one elsewhere:

```sql
SELECT c.oid::regclass AS view_name
FROM pg_class AS c
WHERE c.relkind = 'v'
  AND c.relnamespace NOT IN (
      'pg_catalog'::regnamespace, 'information_schema'::regnamespace
  )
  AND pg_get_viewdef(c.oid) ~ '\m(CURRENT_USER|CURRENT_ROLE|USER)\M';
```

It misses a role check inside a function that a view calls, such as
`pg_has_role` without a user name.

**After a restore.** Repeat the grants to `geolens_reader`: the scheduled and
pre-upgrade backups leave grants out, and `scripts/restore.sh` gives back only
the role's access to the tables in `data`. User mappings come back with the dump,
but without their options if the login that takes the backup isn't a superuser.
Drop those and create them again.

**To check a dataset,** read a row the way an export does. If you aren't a
superuser, connect as the application's login, which is the user in
`DATABASE_URL_OVERRIDE`, or `POSTGRES_USER` if that is empty:

```sql
BEGIN;
SET LOCAL ROLE geolens_reader;
SET LOCAL row_security = off;
SELECT * FROM data.<table> LIMIT 1;
ROLLBACK;
```

An error about a row-level security policy means that the dataset's exports fall
back to the login, as described below.

Even without an error, the role can read other rows than the login, for example
when a view's rows depend on `current_user`. Compare the number of rows as the
role with the number as the login, which is `<login>` here:

```sql
BEGIN;
SET LOCAL ROLE geolens_reader;
SELECT count(*) FROM data.<table>;
SET LOCAL ROLE "<login>";
SELECT count(*) FROM data.<table>;
ROLLBACK;
```

If the numbers differ, a view whose rows depend on `current_user` needs its step
above. For a foreign table, check what the role's remote account can read. Equal
numbers can still be different rows, so read a view's condition too.

GeoLens still exports as the login, and logs the warning
`export_reader_unavailable`, when the role can't be used. Its `check` field says
why:

- `role`: the role is missing or the login can't switch to it.
- `select`: the role has no `SELECT` on the table, or on a table that a
  `security_invoker` view reads.
- `row_security`: row-level security applies to the role there and could hide
  rows from the file.
- `temporary`: for a KML or KMZ export, the role can't create temporary views in
  this database.

An export fails if row-level security is enabled on its table while it runs. The
next one falls back as above.

GDAL keeps layer metadata from some imports made before 1.23 in the
`ogr_system_tables` schema, which `geolens_reader` can't read. GeoPackage,
FlatGeobuf and GeoJSON exports of those datasets no longer carry it. The rows and
columns are the same.

On a single-tenant server behind PgBouncer in transaction mode, every format but
GeoParquet needs PgBouncer 1.20 or later. Behind RDS Proxy, which may refuse the
startup option they send, those formats aren't covered.

## PostgreSQL 18.7 in the bundled database

From 1.38 the bundled database runs PostgreSQL 18.7 or later. This is a minor
update, so the data volume opens as it is, with no dump and restore.
`scripts/upgrade.sh` rebuilds the `db` image while the app is still serving,
and restarts the database once during the outage, after the pre-upgrade
backup. If the build would install an older server, the script stops before
anything is stopped. If you edited `db/Dockerfile`, the script keeps your
copy: merge the release's change, then run
`docker compose build db && docker compose up -d --force-recreate db`. A
source build needs the same two commands. The steps the script prints for a
source build stop the api and worker first, so if that build fails, they stay
stopped until you fix the package mirror and build again. An external
database is yours to update.

PostgreSQL 18.7 fixes several bugs that could corrupt indexes. GeoLens creates
none of the index kinds the release notes say to rebuild: `gist_trgm_ops`
indexes and B-tree indexes on `bpchar` columns. If you added any yourself,
`REINDEX` them. Catalog search uses GIN indexes, which a fixed `VACUUM` bug could
damage. If a search misses records you know match, or returns ones that
don't, rebuild them without blocking writes:

```bash
docker compose exec -T db sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "REINDEX SCHEMA CONCURRENTLY catalog"'
```

GeoLens backups use `pg_dump` and are not affected by the incremental backup
fixes in this release. If you also take incremental backups with
`pg_basebackup`, take a new full backup after the upgrade.

## Lineage of analysis outputs

Stop all workers before migration 0119 and keep them stopped until you
replace them. Older workers still write the account name into new lineage
sentences. `scripts/upgrade.sh` already stops the API and worker.

Migration 0119 removes the account name only from lineage sentences that
still match the generated text. It must see every row, so PostgreSQL stops it
if row security applies to the migration role on `catalog.records`, even when
the policies would allow every row. Keep the policies in place and migrate as
a superuser, a role with `BYPASSRLS`, or the table owner if the table doesn't
force row security. The role must also be able to alter the table, because the
migration pauses the `updated_at` trigger. To check first, run this as the
migration role. It must return `f`:

```sql
SELECT row_security_active('catalog.records');
```

Sentences that someone edited by hand keep the name. To find them after the
upgrade, run this with a role that can read every row, and correct any that
still name an account. A dataset title containing the same words also matches.

```sql
SELECT id, title, lineage_summary
FROM catalog.records
WHERE derived_from IS NOT NULL AND lineage_summary LIKE '%, created by %';
```

If an earlier development build ran 0119 while row security applied to its
migration role, some generated sentences may still name the account. Alembic
won't run 0119 again, so use the same query. Do not downgrade or edit
`catalog.alembic_version` to rerun the migration.

## Review paused row retention

Before migration 0114, stop all workers. Older workers can delete rows by
column name alone. Keep them stopped until you replace them, and wait until
all API instances run the new version before saving retention settings.
`scripts/upgrade.sh` already stops the API and worker.

Run 0114 with a migration role that can update all of `catalog.datasets`.
If row-level security applies to that role, PostgreSQL stops the migration
before Alembic marks it complete. Keep workers stopped and retry with the
authorized migration account. Leave the row security policies in place.

The old worker keeps deleting expired rows until it stops, and the upgrade
can't bring those rows back. If any must survive, turn off the rule or
[save a recovery set](#save-a-recovery-set) before the next sweep.

Migration 0114 pauses every existing row retention policy. The old setting
names a date column but cannot identify which table and column the owner
chose. On each affected dataset, an owner or admin with `edit_metadata`
can check the date column and days under **Structure → Retention**, then
choose **Save** to resume or **Turn off** to discard the setting. Review
the count of expired rows before confirming a save. Rows can accumulate
while retention is paused.

If an earlier build marked 0114 complete, Alembic skips it on retry.
Leave the revision in place. Before listing affected datasets, stop every
older API instance and worker that uses this catalog. Keep them stopped
until their replacements start. An older API can still save a rule by
column name, and an older worker can act on it.

Have a database administrator run this transaction on the catalog database
and record the dataset and tenant IDs it returns.

```sql
BEGIN READ ONLY;
SET LOCAL row_security = off;
SELECT id, tenant_id
FROM catalog.datasets
WHERE retention_column IS NOT NULL AND retention_table_oid IS NULL;
COMMIT;
```

PostgreSQL refuses the query if row-level security applies to the account,
including a table owner subject to forced row-level security. If it fails,
repeat the whole transaction with an authorized account that can read
every dataset. Continue only after the query succeeds.

For a prebuilt install retrying an open upgrade, follow the
[recovery steps](RUNBOOK.md#10-routine-version-upgrade-outage-and-rollback).
The staged upgrade helper recognizes the matching rollback record and can
run with the API and workers stopped. It starts their replacements after
migration. Without an open upgrade, use the manual upgrade procedure for
this recovery. On a fresh attempt the helper can restart the old writers
if the backup fails.

Upgraded workers skip deletion for rules without a table identity. Once
all API instances run the new version, review each recorded dataset in the
UI or API and turn the rule off or save it again.

A managed re-upload or refresh carries an active policy forward only if
GeoLens can verify the outgoing column and the new table keeps its name
and base type. A replacement that meets both conditions still pauses the
policy when its data holds a row older than the retention window, because
nobody has seen how many of the new rows the policy would delete. A file
re-upload, a re-upload from a service and a publish from the CLI or a
desktop connector all count as replacements. If one of these runs on a
schedule and sends rows older than the window, it pauses the policy on every
run and old rows accumulate. Send only rows inside the window, or save the
policy again after each run. The job's `retention_paused` field reports a policy
its run paused because of older rows, and the CLI prints it with `--wait`. It is
null for every other pause, such as a date column that was recreated or changed
type. It is also null when the policy was already paused, so a second publish of
old rows reports nothing. The dataset page keeps a notice up for owners and
admins until the policy is saved again or turned off, whatever paused it.
To catch every pause, check `paused_retention` on the dataset after each run.
A file that matches the current table of a dataset imported from a file replaces
nothing, and an unchanged manifest entry is skipped, so the policy stays on and
keeps deleting expired rows.

A refresh of a service or database dataset reads the dataset's own source
again and keeps the policy whatever the age of its rows. A refresh that
detects an incompatible column pauses the policy even if the old type
returns before the refresh finishes. Restoring a previous version also
pauses retention because someone could have changed the archived table.
Check the date column and save again to resume.

Before a logical database restore, use the [staged helpers](#stage-the-upgrade-helpers)
or the copies that [closing the upgrade](RUNBOOK.md#close-the-upgrade) installs.
`scripts/upgrade.sh` leaves the old restore script in place. Older scripts
can restart workers with retention still active. Follow
[the restore procedure](RUNBOOK.md#canonical-restore-entry-point).

## Feature edit values in the audit log

From 1.38, each feature edit's audit entry keeps the old and new value of
every property it changed, up to 1 KB each. Only the dataset's owner and
administrators can read them. Audit retention is off by default, so these
values are kept with the rest of the audit log until an administrator sets
**Audit Log Retention (days)** (`audit_retention_days`) under Settings →
General. They stay after the feature, its dataset or the editing account is
deleted, and after row retention removes the feature. Set audit retention if
you rely on row retention to bound personal data. An extension audit sink
receives the values too.

## Accounts whose names differ only in case

The 1.37 upgrade stops when two accounts have user names or emails that differ
only in letter case. It prints each set with the accounts' ids, spellings and
creation times, oldest first. GeoLens never picks which account keeps a name,
because it can't tell which one the person uses.

To find them before you upgrade, or after an upgrade stopped:

```bash
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT 'username' AS field, tenant_id, lower(username) AS name,
       array_agg(id ORDER BY created_at) AS ids,
       array_agg(username ORDER BY created_at) AS spellings,
       array_agg(created_at ORDER BY created_at) AS created
FROM catalog.users
GROUP BY tenant_id, lower(username) HAVING count(*) > 1
UNION ALL
SELECT 'email', tenant_id, lower(email),
       array_agg(id ORDER BY created_at),
       array_agg(email ORDER BY created_at),
       array_agg(created_at ORDER BY created_at)
FROM catalog.users
WHERE email IS NOT NULL
GROUP BY tenant_id, lower(email) HAVING count(*) > 1;
SQL
```

No rows means the upgrade won't stop for this. For each set, decide which
account keeps the name, usually the one its person signs in with, and change
the others. Use SQL if the upgrade has already stopped the API. The admin
page is an option when you check before upgrading.

- **Email.** With 1.36 running, open the account on the admin Users page and
  give it a different email, or clear it. Or use SQL:
  `UPDATE catalog.users SET email = 'alice.old@example.com' WHERE id = '<id>';`
- **User name.** Admins can't change a user name in the app, so use SQL, with
  a name no other account uses in any case:
  `UPDATE catalog.users SET username = 'alice-2' WHERE id = '<id>';`
  Tell that person their new user name. Their sessions and API keys keep
  working.
- **An account nobody uses.** Keep it, with what it owns. With 1.36 running,
  deactivate it on the admin Users page, which also ends its sessions and API
  keys, then give it a name that marks it with the SQL above, such as
  `alice-unused-1`. Deleting it instead leaves its datasets and jobs with no
  owner. An account still waiting for approval can't be deactivated: leave it
  pending and give it a name that marks it with the SQL above.

Run the query again until it returns no rows, then run the upgrade again.

While the upgrade checks for these sets and builds the new indexes it locks
the accounts table, so sign-ups and changes to accounts wait until it
finishes. If it can't take the lock within five seconds, this revision stops
before it creates the indexes. Retry when the deployment is quieter.

## Check reader privileges on tenant sequences

If `catalog.tenants` has rows, check reader privileges even if you never ran
the tenant ownership adoption command. An earlier migration could also give
tenant readers permission to advance sequences. An upgrade alone leaves
those grants in place. Single-organization installations need no action.

From the backend environment, connect to the intended database with the
migration login and run `python -m app.core.db.tenant_adoption`. Review all
reported differences before running `python -m app.core.db.tenant_adoption --apply`.
It removes reader grants on sequences as part of the full ownership repair.
Run the check again without `--apply` to verify the result.

## Change the published default database password

Earlier `.env.example` files set `POSTGRES_PASSWORD=geolens`. An install whose
database was created from such a file, without `install.sh` generating a value,
still uses that published password. Its API and worker log
`postgres_password_published_default` at startup, and the first release on or
after 2027-02-10 refuses to start with it. The value that matters is `POSTGRES_PASSWORD` in `.env`. This
check from your install directory finds the line as earlier templates wrote it,
bare or quoted, and not other spellings such as an `export` prefix:

```bash
grep -Eqx "POSTGRES_PASSWORD=[\"']?geolens[\"']?" .env && echo "change it"
```

To change it on a running Compose install:

```bash
# 1. Set a new password on the database role. \password prompts for it and
#    sends it hashed, so it stays out of shell history and the server log.
#    Generate one first with `openssl rand -hex 24`.
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
#    At the psql prompt run \password, enter the new value twice, then \q.

# 2. Set POSTGRES_PASSWORD in .env to the same value. Then change the password
#    inside every URL override in .env that signs in as this role, such as
#    DATABASE_URL_OVERRIDE, TILE_DATABASE_URL_OVERRIDE or
#    MIGRATION_DATABASE_URL_OVERRIDE. Leave the URL of another role alone
#    unless its password is also `geolens`: the startup warning reads
#    DATABASE_URL_OVERRIDE and TILE_DATABASE_URL_OVERRIDE as well. Give that
#    role a new password with `\password <role>` (step 1 without a name
#    changes only the role you signed in as) and put the new value in its URL.

# 3. Recreate the services that read it: db, migrate, api, worker and backup.
docker compose up -d
```

`docker compose restart` keeps each container's old environment, so use
`up -d`. With the
[least-privilege runtime role](RUNBOOK.md#single-tenant-least-privilege-database-runtime-role)
in use, `POSTGRES_PASSWORD` belongs to the bootstrap login and the API and
worker don't see it, so they don't log the warning; change it the same way.

## Replace a weak TILE_SIGNING_SECRET

A `TILE_SIGNING_SECRET` shorter than 32 characters or equal to a known-public
value logs `tile_signing_secret_weak` at startup, and the first release on or
after 2027-02-10 refuses to start with it. An unset value, or one equal to
`JWT_SECRET_KEY`, is not refused. Set a new value from `openssl rand -hex 32` in
`.env`, the same on every API replica, then run `docker compose up -d api worker`.
Signed tile URLs issued under the old key stop verifying until the page reloads
them.

## Check the frontend URL settings

From 1.38 the frontend container refuses to start when one of
`FRONTEND_API_BASE_URL`, `FRONTEND_TILE_BASE_URL` or `PUBLIC_APP_URL` in `.env`
(the container's `API_BASE_URL`, `TILE_BASE_URL` and `PUBLIC_APP_URL`) fails a
check of its scheme, host and characters. Each must start with `http://` or
`https://` (in any letter case) and have a host or, for the first two, be a
path that starts with a single `/`, such as `/api`. Unset or empty, each works
as before. Each may use only letters, digits and
`: / . - _ ~ % @ [ ] ! $ ' ( ) * + , ; =`; the paths of the first two may also
hold `&`, but `PUBLIC_APP_URL` may not. Nothing else is checked: a malformed
port, as in `https://maps.example.com:port`, still passes. The log names the
setting and what it accepts, but not the value, which can hold a password:

```bash
docker compose logs frontend | grep 'ERROR:'
```

The frontend reads `PUBLIC_APP_URL` from its own container environment, even
when the API uses a Public App URL saved under **Admin > Settings > General**,
so a refused value in `.env` stops the frontend whatever the saved setting
holds. When you correct the path of `PUBLIC_APP_URL`, keep its scheme, host and
port, so existing domain-locked embeds, which accept requests from that origin,
keep working. Avoid a literal `*` in the replacement path when you use
domain-locked embeds, because it can stop them from working. Avoid a
replacement path that ends in `/api` or `/api/`, such as
`https://maps.example.com/maps/api`: the frontend starts with it, but the API
and the web app both treat it as the API base rather than the app and do not
use it for share and embed links. Keep the old path working too until you have
updated and tested existing share links and iframe snippets, which include the
path even when the origin stays the same. If the API URL is derived from
`PUBLIC_APP_URL` because no Public API URL is set, keep the previous API
address working and set Public API URL to the previous API base URL, without
the OAuth callback suffix, or update and test the OAuth callback before
switching.

In `FRONTEND_API_BASE_URL` and `FRONTEND_TILE_BASE_URL`, keep `&` as it is,
since `%26` can reach a different route, and percent-encode any character
outside that list in a path. For share and embed links to work, choose a
`PUBLIC_APP_URL` whose path needs no percent-encoding. In
all three, drop a query string or fragment, and remove double quotes or spaces
that ended up inside the value. Then run `docker compose up -d frontend`.

## Backups run without root

From 1.38 the backup container starts as root only to hand over its files, then
runs every backup as uid 1001, like the API and worker. Its root file system is
read-only. Update the Compose file together with the image. Under an older
Compose file, the new image logs a `WARNING:` and keeps running backups as root.
Those backups can still fail on private files of the API and worker.

Each start gives uid and gid 1001 the backup directory itself, `daily/` and
`weekly/` with their contents, and the hidden files `.last-success`,
`.last-offsite-success`, `.last-good-dump` and `.allow-empty-staging`. Their
modes and modification times stay the same. Any other file in the volume keeps
its owner.

Storage can refuse the change. If uid 1001 can't write the files afterwards but
root can, the container puts the previous owners back and keeps running backups
as root, as 1.37 did. It logs a `WARNING:` line that names the path. Every start
tries again, so once you fix the storage, `docker compose restart backup` is
enough to drop root:

- On an NFS export with `root_squash`, stop the backup service and give the files
  listed above to `1001:1001` on the file server. Keep the export directory
  itself at mode 0755, because the healthcheck still runs as root. At 0700,
  backups succeed but the service turns `unhealthy`, and `scripts/upgrade.sh` can
  report a failed upgrade. From then on, add `-u 1001` to the `docker compose exec
  backup` commands that touch `/backups`. Commands that mount the volume with
  `docker run` are refused too, so read or copy those files on the file server.
  Everywhere else, use the commands as printed. An earlier image or Compose file
  needs the previous owner back, set on the file server: the command below can't
  do it.
- An SMB share or an exFAT disk has no owners to change: every file gets the one
  its mount options name, or root. Stop the backup service and mount the storage
  with `uid=1001,gid=1001`, for example in `/etc/fstab`. If a Docker volume mounts
  the share through `driver_opts`, change the options there. Docker applies them
  only to a new volume, so remove the backup container and the old volume, then
  run `docker compose up -d backup`. That deletes no files on the share. To go
  back to an earlier Compose file, restore the previous mount options.

If root can't write the files either, the container logs an `ERROR:` line that
names the path and keeps restarting. Then `scripts/upgrade.sh` can report a failed
upgrade and print the rollback steps. If `docker compose ps` shows only `backup`
failing, don't roll back: change the owner or mode as that line says and run
`docker compose restart backup`.

If `backup_data` is a host directory, the host account with uid 1001 can read,
change or delete the backups and the success markers wherever it can reach that
directory. The backups hold every row and the role password verifiers, so close
a parent directory to that account.

A private file that root created in `upload_staging`, for example through
`docker compose exec api`, now fails the backup. Restart the API to give it to
uid 1001. On an NFS export with `root_squash`, the restart can't change the owner
and doesn't say so: give the file to `1001:1001` on the file server.

To go back to the Compose files of 1.37 or earlier, under which backups can again
fail on private files of the API and worker, first stop the backup service and
return its files to root. Set `project` to the Compose project name from
`docker volume ls`. If your Compose files mount another volume or a host
directory on `/backups`, use that instead.

```bash
project='<project>'
docker volume inspect "${project:?}_backup_data" &&
docker run --rm -v "${project:?}_backup_data:/backups" -w /backups alpine sh -ec '
  chown -h root:root .
  chown -hR root:root daily weekly
  for marker in .last-success .last-offsite-success .last-good-dump .allow-empty-staging; do
    [ ! -e "$marker" ] || chown -h root:root "$marker"
  done'
```

## Rollback

Rollback is re-pinning the previous version and restoring the pre-upgrade dump.
Migrations move forward only, and `alembic downgrade` is **not** a supported
rollback. For an external database, the upgrade script takes no dump.
Use your own pre-upgrade backup in step 3.

Confirm the migration has stopped before removing containers or restoring
data. Use the same [staged helpers](#stage-the-upgrade-helpers) as the upgrade.
An older installed `scripts/restore.sh` can overwrite your live database.
For the bundled database, use the original `dump=` filename from
`backups/pre-upgrade/rollback.txt`. A newer `_retry_` snapshot may contain
revisions the old release cannot read.

The restore removes everything written since that dump from the live database.
That includes edits made after a successful upgrade or an earlier rollback,
and the results of scheduled worker jobs. If any writer has run since,
[recover those writes](RUNBOOK.md#if-anything-was-written-before-you-archived-the-record)
before restoring anything. Have editors save their drafts outside the app.

Run these from the install directory with the Compose files the install uses
(`-f` flags, or `COMPOSE_FILE` in `.env`). `--project-directory .` keeps Compose
on the install's project when `COMPOSE_FILE` lists a file in another directory,
as `scripts/upgrade.sh` does. Export the `COMPOSE_PROJECT_NAME` the upgrade ran
with, or `unset COMPOSE_PROJECT_NAME` if it ran without one, so a value left in
your shell doesn't pick another project; the rollback the script prints carries
all of this.

```bash
# 1. Set GEOLENS_VERSION in .env back to the version you upgraded from. Compose
#    reads an exported value ahead of .env, so clear it in this shell.
unset GEOLENS_VERSION
unset COMPOSE_FILE  # use the complete file list in .env

# 2. Remove the new release's migrate, api, worker and backup containers.
#    Starting these containers could migrate the restored data forward
#    again or take a backup before the files match the database.
docker compose --project-directory . rm -sf migrate api worker backup
```

Stop any remaining writers. Save separate copies of the current catalog
and storage before restoring.

For step 3 on a bundled database, set `dump` to the original filename after
`dump=` in `rollback.txt` and run the staged restore helper.

```bash
"${helpers:?}/restore.sh" --keep-stopped "backups/pre-upgrade/${dump:?}"
```

For an external database, restore your own backup instead.

For step 4, wait for the restore to succeed, then
[reconcile storage with the restored catalog](RUNBOOK.md#reconcile-storage-after-restore-or-rollback).
While every writer is still stopped, [archive the rollback record](RUNBOOK.md#archive-the-rollback-record),
even if you plan to try the same version again. Otherwise a later upgrade could
return to this dump and lose the edits made in between.

Unless you set your own `TILE_POOL_MAX_SIZE`, add `TILE_POOL_MAX_SIZE=10` to
`.env` for the rollback and remove it before you upgrade again. The 1.38 Compose
file sizes Titiler for four renders per API process and the old API sends up to
ten, so heavy raster use can return 429 without it.

The backup image from 1.37 or earlier works under the 1.38 Compose file as it is,
except on a [`root_squash` export](#backups-run-without-root) whose files you
gave to uid 1001. If you also go
back to the earlier Compose file, as a source build does, that image can't write
the files of uid 1001. With the backup service stopped,
[return them to root](#backups-run-without-root) before you start it again.

To resume an ArcGIS migration against the restored database, use a duplicate of
the state file you saved with it. The newer file lists items that database
doesn't have.

Start the previous version without its worker or backups.

```bash
docker compose --project-directory . up -d --scale backup=0 --scale worker=0
```

For step 5, [check retention rules and queued jobs](RUNBOOK.md#start-the-old-worker-last)
before starting the worker. The restored database has the rules and jobs from
before the upgrade, and the old worker acts on them as soon as it starts.

```bash
docker compose --project-directory . up -d --scale backup=0
```

For step 6, [close the upgrade](RUNBOOK.md#close-the-upgrade). GeoLens can't
block writes for you while you check it.

The backup service takes a dump on startup. Once those checks pass, resume
backups with `docker compose --project-directory . up -d backup` if previously
enabled.

Have everyone reload the app before they save. The old release ignores the
version checks from 1.38, so a tab left open can still overwrite field metadata
or delete a column.

If `.env` said `GEOLENS_VERSION=latest` before the upgrade, `scripts/upgrade.sh`
reads the release the running api image reports and prints it in step 1. When it
can't read one it asks for it, or stops before changing anything if it has no
terminal. Done by hand, `latest` now names the new release: set the exact
version you ran before in step 1.

`restore.sh` takes a custom-format (`-Fc`) dump; never feed one to `psql`.

Since 1.36, `restore.sh` never restores over the upgraded database. It restores into a new
one, swaps it in once the restore succeeds, and then reapplies and checks the
database grants. If anything fails, it puts the upgraded database back under
its name, exactly as it was; a copy that was already swapped in is kept, with
the command to drop it, since a client may have written to it. If putting the
upgraded database back fails too, the script prints what to run next
(RUNBOOK.md, "Canonical restore entry point", step 8). The upgraded database stays as `<db>_before_restore_<timestamp>`, so the
restore needs free disk for a second copy of the database, and that copy keeps
its space until you drop it. The script checks for that space, plus room for
WAL and index builds, before it stops anything, and refuses with both sizes
when the volume is short. Once the previous version runs on the restored
data, drop it with the command `restore.sh` prints:

```bash
docker compose --project-directory . exec -T db dropdb -U <POSTGRES_USER> <db>_before_restore_<timestamp>
```

Before 1.36, `restore.sh` overwrites the database in place. A failed restore
can leave a mix of old and new data. Use the staged helper for the swap and
keep the original dump until you verify the previous release.

If you downgrade the schema anyway, the downgrade of
`0087_publish_api_keys` stops while any active API key has the Publish scope,
because the older schema could only keep it as a full-access key. Revoke those
keys in Settings > API keys (or as an admin), then run the downgrade again.
Revoke them too before you start an older image against the newer schema with
`GEOLENS_API_RUN_MIGRATIONS=false`: an older image doesn't know the Publish
scope and treats those keys as full-access keys.

The downgrade of `0104_map_author_api_keys` stops the same way while any active
API key has the Map author scope, and drops the record of which key created
each map. An older image refuses Map author keys on every request.

The downgrade of `0088_dataset_kept_versions` stops while any dataset keeps more
than one previous version. The downgrade of the `restricted` map visibility
migration turns restricted maps private, and the downgrade of
`0089_sharing_groups` drops every sharing group and membership. The downgrade
of `story_group_grants` turns restricted stories private, and the downgrade of
`map_show_attribute_table` drops the `show_attribute_table` column from maps.

## Backups and disaster recovery

Migration 0116 adds pending dataset cleanup and a deployment cache namespace.
Start the upgraded worker to retry interrupted deletions. Before downgrading
past 0116, let the worker drain `catalog.dataset_storage_cleanup` or the
downgrade will discard pending retries. After a manual database restore,
[rotate the cache namespace](RUNBOOK.md#rotate-the-cache-namespace-after-a-manual-restore)
before restarting the API and workers. For a [full restore](RUNBOOK.md#step-by-step-full-restore-db--object-storage)
with bundled Postgres, run `scripts/restore.sh --keep-stopped <dump-file>`
and restore the files before starting either service.

The `backup` service runs by default. The
[Backups & Restore guide](https://docs.getgeolens.com/guides/admin/backups/)
covers its settings, retention, offsite upload and routine restores.
[RUNBOOK.md](RUNBOOK.md) is the reference for disaster recovery, managed
Postgres, monitoring and incident response; its
[full restore](RUNBOOK.md#step-by-step-full-restore-db--object-storage)
restores the database, the object-storage archive and the cluster roles
together.
