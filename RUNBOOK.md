# GeoLens Operator Runbook — Day-2 Operations & Disaster Recovery

This is the canonical in-repo reference for day-2 operations: backup architecture,
restore procedures, monitoring, and incident response. An operator can recover a
GeoLens installation from a backup using this document alone, with no external
documentation.

> See [UPGRADING.md](UPGRADING.md) for the upgrade and rollback quick-reference.
> This document is the authoritative source for DR, restore, monitoring and
> incident response in both database modes.

---

## Table of Contents

1. [Backup architecture](#1-backup-architecture)
2. [Restore — bundled Postgres mode](#2-restore--bundled-postgres-mode)
3. [Restore — managed / external Postgres mode](#3-restore--managed--external-postgres-mode)
4. [Monitoring](#4-monitoring)
5. [Incident response — data loss](#5-incident-response--data-loss)
6. [Major PostgreSQL version upgrade (17 → 18)](#6-major-postgresql-version-upgrade-17--18)
7. [Schema rollback](#7-schema-rollback)
8. [Audit log retention](#8-audit-log-retention)
9. [Uploaded source-file retention](#9-uploaded-source-file-retention)
10. [Routine version upgrade: outage and rollback](#10-routine-version-upgrade-outage-and-rollback)
11. [Secret rotation](#11-secret-rotation)
12. [Password sign-in throttled for an account](#12-password-sign-in-throttled-for-an-account)
13. [Workspace exports](#13-workspace-exports)

---

## 1. Backup architecture

> **Recovery point objective: up to 24 hours.** The bundled backup is a nightly
> logical dump (`pg_dump`), so a failure restores to the last completed backup —
> at the default 02:00 schedule, a loss at 01:59 discards a full day of uploads,
> edits, and analysis outputs. There is no finer granularity available with this
> tooling: logical dumps cannot participate in WAL replay, so point-in-time
> recovery requires physical backup plus WAL archiving, which the bundled stack
> does **not** configure (see [§ 3](#optional-point-in-time-recovery-pitr-with-wal-archiving)).
> `BACKUP_SCHEDULE` only accepts a single fixed daily time (`M H * * *`), so
> this 24-hour floor cannot be shortened by changing it. For a tighter RPO,
> configure [PITR](#optional-point-in-time-recovery-pitr-with-wal-archiving)
> or use a managed database, where the provider's native PITR applies.
>
> **Dump and archive are not one snapshot.** The staging archive is taken after
> the dump finishes, so staged files can change in between. The dump is
> authoritative: after a restore, staging objects may lead or lag it by the
> archive window (dump start to the end of the tar). Three cases follow.
> A file missing from the archive leaves its dataset or import with a restored
> state that points at nothing, so audit the restored storage references and
> re-upload or restore each one. A file replaced in the window keeps its path
> but holds newer bytes than the dump describes, so re-upload any dataset or
> import that was being changed around the backup time. A file the catalog no
> longer references is orphan storage that costs only disk space. Keep it
> unless you have checked every table that stores paths under the staging
> volume (datasets, ingest jobs, map thumbnails, map icons and story images
> in `catalog.story_assets`). The application's own sweeps remove stale upload
> files, and a periodic sweep deletes story image objects that no
> `catalog.story_assets` row names once they are a day old. They do not remove
> every orphan.

### Automated backups are on by default

The `backup` service starts with the Compose stack and runs at container start
and then once a day, at 02:00 UTC unless `BACKUP_SCHEDULE` sets another time.
It saves only the bundled database. If your database is outside the stack, read
[Back up an external database](#back-up-an-external-database). Settings, destinations, retention
and offsite upload are documented in the
[Backups & Restore guide](https://docs.getgeolens.com/guides/admin/backups/).
This section keeps what that guide does not: the recovery limits above and the
caveats below.

The container starts as root only to give its files in `/backups` to uid 1001,
then runs every backup as that user, like the API and worker. Where only root can
write them, it logs a `WARNING:` line and keeps running backups as root until a
restart finds the storage fixed. If root can't write them either, it logs an
`ERROR:` line and exits, and Docker keeps restarting it.
See [Backups run without root](UPGRADING.md#backups-run-without-root) for the
files it changes and what to do.

**NFS exports that refuse root.** If you gave the files on a `root_squash` export
to uid 1001, use `docker compose exec -u 1001 backup ...` for the commands in this
runbook that touch `/backups`. Commands that mount the backup volume with
`docker run` are refused, so read or copy those files on the file server. Keep the
export directory itself at mode 0755, or the healthcheck fails. Everywhere else,
use the commands as printed: uid 1001 can't write files that belong to root.

### What each backup cycle captures

Each cycle writes a `.dump` and a `globals-*.sql` with matching timestamps, plus
a `staging-*.tar.gz` when the `upload_staging` volume holds files to keep.
Empty directories, cached downloads and temporary files alone do not require
an archive. A cached download cannot replace the last backup of your source
files. On S3 and Azure installations, backups still include local
manifest sources such as `seeds/parcels.geojson`. Keep these in a dedicated
subdirectory so their names cannot collide with temporary uploads or probes
in the staging root. Those temporary files can disappear between backups
without triggering a failure. A fresh install can take a complete backup
before its first upload.
The guide's
[Backup destinations](https://docs.getgeolens.com/guides/admin/backups/#backup-destinations)
section lists the file names and formats.

GeoLens reserves `workspace/exports/<uuid>/` and
`tenants/<tenant-id>/workspace/exports/<uuid>/` for workspace exports.
Move operator files such as manifest sources out of these directories before
using exports. Cleanup can remove the entire export directory, including
operator files.

The first local export creates `.geolens-workspace-volume-v1` in the
storage root. The worker appends `.geolens-v1-<volume-id>` to the storage
keys of files it generates locally. Package paths stay the same.

With local storage, the backup service checks for the generated files of
ready exports listed in the dump. It skips other generated files when the
live catalog identifies the export and tenant. If the export row is missing
or the catalog predates the export tables, a suffixed file stops the backup,
even after a switch to S3 or Azure. Unfinished files without a suffix can
enter the archive. Follow the
[restore checks](#reconcile-storage-after-restore-or-rollback) before restarting backups.

A staging archive can contain just the volume marker after exports expire.
To recognize an expired export in an older archive, the backup service
needs matching markers in the archive and on the volume, the same ID in
the file suffix and an expired catalog row for that export and tenant.
Treat older files without that evidence as missing until you account for
them. A marker alone cannot establish that you recovered the source files.

The backup service checks for missing files when staging is empty or
holds no durable files beyond the volume marker and generated files for
ready exports. Without the empty staging acknowledgment described below,
each check can read and decompress every retained daily and weekly staging
archive. With `BACKUP_S3_ENABLED=true`, this includes offsite copies as
well as local ones. Grant the backup role `s3:GetObject` on the offsite
archives and budget for download time and data transfer charges.

If the check finds missing files, the cycle fails. A corrupt or unreadable
archive also fails the cycle and suspends local and offsite pruning.
New dumps can still accumulate. Check free space while you restore access
or recover the damaged archive. Pruning resumes automatically once the
service can verify the history.

Retention keeps the latest dump with both globals and a staging archive in
each local and offsite tier. A newer dump without its files can still appear
in the listing. Check the timestamps of all three files before choosing a
restore point.

With `STORAGE_PROVIDER=local`, the dump and the list of expected files share a
PostgreSQL snapshot. The backup checks the archive for each key the catalog
stores for datasets, rasters, map images and icons, and story assets. If a
replacement or a deletion removes a key before the archive captures it, the
cycle fails. Retry after writes settle. The check covers only the paths recorded
directly in the catalog. For example, it checks the entry JSON for a 3D Tiles
dataset. You still need to verify the tiles it links to, the contents of
files replaced in place and any temporary ingest files.

If a readable archive lacks a catalog key, the failed cycle keeps it as
`partial-staging-<timestamp>.tar.gz` and uploads it when offsite backup is
enabled. It expires with its dump. Budget space and transfer for the entire
archive even on failed cycles. Retention still protects the last complete
set. Use that set for a full restore. To recover newer files, copy the partial
archive before the next rotation, list it with `tar tzf`, then extract the
needed paths into an empty directory and verify them before copying them
back. The restore script skips partial archives.

First check the volume mount and restore any missing files. If you deliberately
removed the last file or moved all objects to external storage, verify the new
storage and its backups before running
`docker compose exec backup touch /backups/.allow-empty-staging`
([with `-u 1001`](#automated-backups-are-on-by-default) on an NFS export that
refuses root).
This skips the history check until a verified archive contains other
durable files. The volume marker and generated files for ready exports
alone leave the acknowledgment in place. A missing file that the local
catalog references still fails the cycle.

The globals dump is the piece a database-only `pg_dump` can never give back, and
it is what makes the fresh-cluster role reconstruction in [§ 2](#role-reconstruction-after-a-fresh-cluster-restore)
work. It contains **role password verifiers**, so it is written mode `0600` and
must keep the same protection as the dump itself wherever it is copied. A
`pg_dumpall` failure fails the whole cycle: a backup set that cannot restore its
roles should not be reported as a good one.

A database backup (the `.dump` above) is the supported way to recover
identities. Users, their role memberships, and the links between accounts and
OAuth/OIDC providers all live in the database. The admin configuration export
(the Config Operations page, `/admin/config-ops`) is not a substitute. It
covers `PersistentConfig` settings and OAuth provider definitions only, with
client secrets redacted, so it cannot restore users, roles, linked accounts,
sessions, or provider secrets. Restoring that export in overwrite mode also
deletes every existing OAuth provider and, with it, every linked OAuth account
row (cascade delete) before re-creating the imported providers. Treat it as a
settings/provider replacement tool, not a backup.

### Retention

Retention keeps the newest dump of each of the last `BACKUP_RETENTION_DAILY`
days and `BACKUP_RETENTION_WEEKLY` ISO weeks, locally and, with offsite upload
on, in the S3 `backups/daily/` and `backups/weekly/` prefixes. Companions go
with their dump, and the newest complete set is always kept. So is the dump
named in `/backups/.last-good-dump`, which also holds a sample of up to 100 of
that dump's catalog record ids. A fully successful cycle moves the marker to
its own dump only when at least half of those records are still in the
database, so cycles over an emptied or re-created database cannot rotate the
last real backup out, even after new uploads. Each such cycle logs a warning
saying how many remain. The weekly tier and the offsite copy keep their newest
dump at or before the marked one, since a weekday dump, or one taken while
offsite upload was off, has no copy there. If you deleted most of the catalog
on purpose, release the old dump by deleting the marker
(`docker compose exec backup rm /backups/.last-good-dump`, or
[with `-u 1001`](#automated-backups-are-on-by-default) on an NFS export that
refuses root); the next cycle writes a new one. The guide's
[Retention policy](https://docs.getgeolens.com/guides/admin/backups/#retention-policy)
has the details.

### Offsite (S3) upload

> **Warning — single-disk exposure.** By default the `backup_data` volume lives
> on the same host (and usually the same disk) as the database volume. Losing
> that disk loses the data **and every backup of it** in one event. Treat the
> local dumps as a convenience tier only: enable the S3 offsite upload, or
> point `backup_data` at a different physical disk, before relying on this
> for disaster recovery.

Offsite upload is opt-in (`BACKUP_S3_ENABLED=true` plus the shared `S3_*`
settings; see the guide's
[Configuration](https://docs.getgeolens.com/guides/admin/backups/#configuration)
table). A failed upload is logged as `ERROR: S3 upload failed for <key>`. Missing
bucket or credential settings fail closed with `ERROR: BACKUP_S3_ENABLED=true but
S3_BUCKET is not set` (missing bucket), `ERROR: only one of S3_ACCESS_KEY_ID /
S3_SECRET_ACCESS_KEY is set` (half-configured pair, which fails even with
`AWS_USE_INSTANCE_PROFILE=true`), or `ERROR: BACKUP_S3_ENABLED=true but
S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY are not set` (no credential source and no
instance-profile opt-in); the retention-prune paths use the same prefixes. Any of
these fails the cycle (non-zero exit) **after** local retention pruning has run, so
the local dump is kept and pruned normally and the failure shows in the
container logs.

### Scope caveat

The `backup` service always dumps the bundled `db` container. It ignores
`DATABASE_URL_OVERRIDE`. After you switch to an external database, a backup
can report success even though it saved only the old database. As new dumps
arrive, the service deletes older ones.

The service checks local files against the bundled catalog. If an archive
is missing a file that the catalog lists, the service keeps the archive as
`partial-staging-<timestamp>.tar.gz`. A local workspace export known only to
the external database can stop the backup before it saves an archive.

Before you stop the service, set up backups of the external database and any
files in `upload_staging`. Verify that you can restore them. See
[Back up an external database](#back-up-an-external-database).

The staging archive captures the **local `upload_staging` Docker volume only**.
If your deployment offloads objects to an external S3/R2/GCS bucket, that bucket's
lifecycle policy is responsible for its own backup; GeoLens does not back up
external object stores.

Concretely, that means enabling **object versioning** on the bucket — it is the
only thing that makes an accidental delete or overwrite recoverable, and no
database backup substitutes for it. Versioning is an S3 (and GCS) capability;
**Cloudflare R2 does not implement it** — the bucket-versioning calls are
outside R2's S3 compatibility surface, and the
[version-promotion procedure](#restoring-an-object-version) below does not
apply there. On R2 the equivalent protection is a scheduled job that
*preserves* replaced and deleted objects instead of mirroring their removal —
a plain `rclone sync` would propagate the very deletion you need to survive at
its next run. Use the backup-dir form, which moves anything overwritten or
deleted into a dated archive prefix you can restore from:

```bash
rclone sync :s3:<bucket> :s3:<backup-bucket>/current \
  --backup-dir ":s3:<backup-bucket>/archive/$(date -u +%F)"
```

Uploaded raster datasets are the ones that
depend on it: a managed COG exists only in the bucket, so a database restore
brings the catalog row back while every tile fails. By-reference imports (STAC,
public COGs) keep serving from the upstream URL instead. See
[On Kubernetes](#on-kubernetes-the-community-helm-chart) for the measured
breakdown of what a database-only restore does and does not recover.

### Abandoned multipart uploads (bucket hygiene)

A client that starts a presigned multipart upload and walks away — never
completing, never aborting — leaves uploaded parts consuming bucket storage
indefinitely. Until `CompleteMultipartUpload` runs, no object exists at the
target key, so the application's staging sweeps cannot see the parts (they
enumerate objects), and the app itself only aborts an upload on an explicit
failed or empty completion. Cleaning these up is a bucket-level job.

Recommended policy: **abort incomplete multipart uploads after 1 day.**
That is sized for the default upload-job lifetime: `PENDING_JOB_TIMEOUT_SECONDS`
(default 3600 = 1h) bounds both how long a pending job stays alive and how
long its presigned part URLs remain valid, so with defaults nothing
legitimate is still uploading a day after initiation.

> **Coupling.** The abort deadline must stay at or above the configured
> upload lifetime plus headroom — that means both the AWS rule's
> `DaysAfterInitiation` and the MinIO expiry below. If you raise
> `PENDING_JOB_TIMEOUT_SECONDS` past ~23h (it accepts up to 7 days), raise
> them to match, or the bucket aborts parts of uploads that are still
> legitimately in flight.

**AWS S3** — apply an `AbortIncompleteMultipartUpload` lifecycle rule:

```bash
# WARNING: put-bucket-lifecycle-configuration REPLACES the bucket's entire
# lifecycle configuration. If the bucket already has rules, fetch them first
# and add this rule to the existing "Rules" list:
#   aws s3api get-bucket-lifecycle-configuration --bucket <your-bucket>
aws s3api put-bucket-lifecycle-configuration --bucket <your-bucket> \
  --lifecycle-configuration '{
    "Rules": [
      {
        "ID": "abort-abandoned-multipart-uploads",
        "Status": "Enabled",
        "Filter": {},
        "AbortIncompleteMultipartUpload": { "DaysAfterInitiation": 1 }
      }
    ]
  }'
```

**MinIO** — do NOT reach for `mc ilm` here. The `mc ilm rule add` command has
no abort-incomplete-multipart flag (verified against the `mc` release pinned
in `docker-compose.yml`, `RELEASE.2026-09-16T00-00-00Z`), and MinIO strips
`AbortIncompleteMultipartUpload` from lifecycle JSON supplied via
`mc ilm rule import` — the import reports success and the rule silently
disappears ([minio/minio#19115](https://github.com/minio/minio/issues/19115),
closed "working as intended"). MinIO's equivalent is the server-side
stale-uploads sweep in the `api` config subsystem: uploads idle past
`stale_uploads_expiry` (default `24h`) are aborted by a sweep that runs every
`stale_uploads_cleanup_interval` (default `6h`).

The bundled Compose files set both on the `minio` service with defaults of
`MINIO_API_STALE_UPLOADS_EXPIRY=24h` and
`MINIO_API_STALE_UPLOADS_CLEANUP_INTERVAL=6h`, so a cloud-dev or
self-hosted MinIO from this repo already aborts abandoned uploads after a
day. Both are overridable from `.env` (see `.env.example`); the expiry is
the knob to raise when `PENDING_JOB_TIMEOUT_SECONDS` exceeds ~23h, per the
coupling note above. For a MinIO you manage yourself:

```bash
mc admin config set <alias> api stale_uploads_expiry=24h stale_uploads_cleanup_interval=6h
# Verify (environment variables take precedence over config set):
mc admin config get <alias> api
```

---

## 2. Restore — bundled Postgres mode

Use this path when Postgres runs in the bundled `db` container (the default
self-hosted Docker Compose deployment).

### Single-tenant least-privilege database runtime role

For a fresh prebuilt install with the stock bundled database,
`scripts/install.sh` generates a separate password for `geolens_app`. The API
and worker use that login. The installer leaves the connection settings alone
when it finds an existing `.env`, cannot confirm a new database volume, or
detects custom database settings. Source builds and manual Compose installs
can use the six settings in `.env.example` before first boot. On an existing
volume, follow the adoption steps below.

If both `GEOLENS_RUNTIME_DB_ROLE` and `DATABASE_URL_OVERRIDE` are empty,
the API and worker use the bootstrap login for compatibility. Look for
`Single-tenant database runtime role guard is disabled` in their startup logs.
That warning also appears for a custom URL without a configured role. Check
`login_source` to distinguish `POSTGRES_USER` from `DATABASE_URL_OVERRIDE`
and verify the live sessions below. The multi-tenant role checks are unchanged.

1. `POSTGRES_USER` / `POSTGRES_PASSWORD` remain the bundled database bootstrap,
   reconciliation, backup, and restore identity. Do not put this credential in
   the steady-state app URL after adoption.
2. `MIGRATION_DATABASE_URL_OVERRIDE` carries the migration identity only to the
   ordered one-shot `migrate` service. `GEOLENS_MIGRATION_DB_ROLE` names that
   URL's login, defaults to `POSTGRES_USER` in bundled mode, and tells the role
   reconciler which object owner's default privileges to alter. If a custom
   migration URL targets the bundled `db` service, also set
   `GEOLENS_MIGRATION_DB_LOCAL=true`; leave it false for managed/external URLs
   so their cluster-global role name is never reconciled in the local database.
3. `DATABASE_URL_OVERRIDE` carries the dedicated runtime login to API and worker.
4. `GEOLENS_API_RUN_MIGRATIONS=false` prevents the API image's migration safety
   net from attempting extension/schema DDL with the runtime login.
5. API and worker bootstrap verify the exact live login named by
   `GEOLENS_RUNTIME_DB_ROLE` and refuse to start if it is superuser, can bypass
   RLS, create roles/databases, replicate, assume a powerful role, or create in
   `catalog`/`public`, or owns/can assume ownership of any database or schema.

The reconciler rejects `POSTGRES_USER`, `postgres`, every `pg_*` built-in, fixed
reader/writer/tile/tenant roles, and dynamic `geolens_{reader,writer}_t_*` names
as the runtime login before it opens a SQL connection; reusing one would demote
or over-privilege an existing security identity.

On a fresh bundled volume, `init-db.sh` creates extensions and schemas first,
then runs `scripts/lib/configure-runtime-db-role.sh`. The latter creates and
marks the login with
`geolens-managed-runtime-role:v2:database=<current-database>`, grants catalog
DML/sequence access (except that `catalog.alembic_version` is read-only), grants
CREATE plus relation ownership only in `data`, and grants SET access to
`geolens_reader`. The shared reader itself carries the cluster-global marker
`geolens-managed-reader-role:v1`; an unmarked role is accepted only when it has
the inert `NOLOGIN` shape created by migration 0007, owns no object, has no
configuration/comment, and is not a member of another role. Any same-named
login or administrative/unrelated role fails before `ALTER ROLE`. The runtime
role never receives blanket catalog-function execution: tenant provisioning
remains exclusive to `geolens_tenant_control`.
Functions and procedures in `data` follow the opposite ownership boundary:
they must be runtime-owned because the application can create them there. The
reconciler transfers routines owned by the current restore login or validated
migration owner, rejects every unrelated owner, revokes `PUBLIC EXECUTE`, and
then admits only the runtime. This prevents a `--no-owner --no-acl` restore from
turning a runtime-authored `SECURITY DEFINER` routine into a bootstrap-privilege
escalation path.
Catalog default grants are installed for the validated
`GEOLENS_MIGRATION_DB_ROLE`, so later Alembic objects remain usable even when a
managed provider admin performed reconciliation. The migrate service then
applies Alembic before API/worker connect. Because PostgreSQL roles are
cluster-global, the reconciler also revokes the database's default
`PUBLIC CONNECT` and explicitly grants connection access to the reconciler,
migration owner, and this database's runtime role. This prevents a runtime
login for a second database on the same cluster from connecting here and
assuming the shared `geolens_reader` role. Any additional login that needs this
database, such as a dedicated multi-tenant tile login, requires an explicit
`GRANT CONNECT ON DATABASE <database> TO <login>`; existing explicit grants
are preserved. Legacy reconciliation closes the same `PUBLIC CONNECT` boundary
and explicitly retains its reconciliation login; operators must explicitly
grant `CONNECT` to any separate legacy app or tile login first.
The admin embedding-dimension resize is the sole catalog-DDL exception: the
reconciler installs a bounded `SECURITY DEFINER` function, revokes its default
`PUBLIC` execute grant, and grants it only to the configured runtime role. The
runtime login never receives catalog ownership or general DDL privileges.

The single-tenant tile pool defaults to the application login. Each tile
transaction tries `SET LOCAL ROLE geolens_reader`. A failed switch logs a
warning and leaves the pool login in use. For a separate read-only pool,
provision a nonprivileged login with explicit database `CONNECT` and membership
in `geolens_reader`, then set `TILE_DATABASE_URL_OVERRIDE` to its URL. Verify
the role can read a tile source, cannot write to it and can switch to
`geolens_reader`. Repeat after a restore. The installer leaves this optional
login to the operator because it needs its own grants and password rotation.

#### Adopt the single-tenant runtime role on an existing install

`init-db.sh` never reruns on a non-empty PostgreSQL volume. Adoption is therefore
an explicit maintenance operation, not an Alembic migration or silent startup
privilege rewrite. Save a private copy of `.env` and verify a backup by
restoring it to an isolated cluster. Rehearse the steps there first. Replace
the sample database and migration names with the values for your deployment.

```bash
# 1. Generate a credential distinct from POSTGRES_PASSWORD.
openssl rand -hex 32

# 2. Put the generated value and the five companion settings in .env.
#    Use the actual existing POSTGRES_USER password in the migration URL.
GEOLENS_RUNTIME_DB_ROLE=geolens_app
GEOLENS_RUNTIME_DB_PASSWORD=paste_generated_hex_here
DATABASE_URL_OVERRIDE=postgresql://geolens_app:paste_generated_hex_here@db:5432/geolens
GEOLENS_MIGRATION_DB_ROLE=geolens
MIGRATION_DATABASE_URL_OVERRIDE=postgresql://geolens:paste_existing_postgres_password_here@db:5432/geolens
GEOLENS_API_RUN_MIGRATIONS=false
#    Percent-encode every character except letters, digits and - . _ ~ in a
#    password pasted into either URL (including $, which Compose interpolates);
#    a hex password needs none. Keep the runtime password to the generated hex
#    value: its raw copy in GEOLENS_RUNTIME_DB_PASSWORD is unquoted too.

# 3. Stop writers. Recreate only db so it receives the new env and read-only
#    reconciler mount; the named pgdata volume is preserved.
docker compose stop api worker
docker compose up -d --no-deps --force-recreate --wait db

# 4. Run the canonical idempotent grant/ownership reconciliation as
#    POSTGRES_USER inside db. It does not run any Alembic migration.
docker compose exec -T db /usr/local/bin/configure-runtime-db-role

# 5. Prove migrations still run with the separate privileged URL, then start.
docker compose run --rm --no-deps migrate
docker compose up -d
```

Each password now appears twice in `.env`. When you rotate `POSTGRES_PASSWORD`,
update `MIGRATION_DATABASE_URL_OVERRIDE` in the same edit. When you rotate the
runtime password, update `GEOLENS_RUNTIME_DB_PASSWORD` and
`DATABASE_URL_OVERRIDE` together, then rerun steps 3 and 4 and finish with the `docker compose up -d` from
step 5 to restart API and worker. `exec` uses the environment the `db` container
was created with, so step 3's recreate is what lets step 4 see the new password.

If the chosen login already exists, the command refuses to modify it unless it
has the durable GeoLens marker. This protects unrelated provider/admin roles
from password replacement or demotion. For a login previously dedicated to
GeoLens, verify that it is `LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEROLE
NOCREATEDB NOREPLICATION`, has no role memberships other than
`geolens_reader`, owns no database/schema or non-`data` user relation, and then
authorize exactly one adoption run:

```bash
docker compose exec -T \
  -e GEOLENS_RUNTIME_DB_ROLE_ADOPT_EXISTING=true \
  db /usr/local/bin/configure-runtime-db-role
```

The marker, password, runtime ownership transfers, and temporary SET authority
used for those transfers are committed atomically. Do not persist the adoption
flag; ordinary upgrades and restores prove ownership from the marker.

Changing `GEOLENS_RUNTIME_DB_ROLE` is also the supported role-name rotation
path. In the same transaction that prepares the replacement, the reconciler
finds every other role carrying this database's exact active marker, reassigns
its owned objects to the replacement, removes its current-database privileges
and default privileges, revokes its held role memberships and `CONNECT`, then
sets `NOLOGIN` and writes
`geolens-retired-runtime-role:v1:database=<current-database>`. Roles marked for
another database are never selected. If any ownership or membership operation
fails, the replacement and retirement both roll back. Selecting a same-database
retired role again performs the inverse rotation without the adoption flag, so
an operator can revert the role-name choice with a newly supplied password.

The reconciler deliberately does not require `pg_signal_backend`, which many
managed-provider admins lack. Existing sessions lose their direct ACLs and
memberships when the transaction commits, and `NOLOGIN` blocks new sessions.
Drain the old API/worker connection pools before rotation: PostgreSQL does not
automatically reset a session that had already completed `SET ROLE` before the
membership revocation. Start the replacement services only after reconciliation
succeeds and the old pools have exited.

PostgreSQL roles are cluster-global, so the marker binds a managed runtime role
to the database name that claimed it. A second live database cannot reuse that
role or rotate its password, even with the adoption flag. A same-name restore
continues to reconcile normally. For a database rename or a globals-backed
restore under a different name, first ensure the marker's old database no
longer exists, then perform one explicit adoption run to rebind the marker. If
the old database still exists, choose a different runtime role; the reconciler
will not treat adoption as a collision override. Legacy `v1` markers are
unscoped and therefore require the same one-time safe adoption as an unmarked
dedicated login.

Verify the runtime login from inside the `db` container. Compose gives that
service `GEOLENS_RUNTIME_DB_ROLE` and `GEOLENS_RUNTIME_DB_PASSWORD`, so the
password is read from the container's own environment and never appears in a
host command line or process listing:

```bash
docker compose exec -T db sh -c 'PGPASSWORD="$GEOLENS_RUNTIME_DB_PASSWORD" \
  psql -h 127.0.0.1 -U "$GEOLENS_RUNTIME_DB_ROLE" -d "$POSTGRES_DB" -c \
  "SELECT current_user, rolsuper, rolbypassrls, rolcreaterole,
          rolcreatedb, rolreplication
     FROM pg_roles WHERE rolname = current_user;"'
```

All five capability booleans must be `f`. Then confirm the application
connects as the runtime role. Once API and worker are up, every session other
than this query's own should belong to the runtime role:

```bash
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At' <<'SQL'
SELECT usename, count(*) FROM pg_stat_activity
 WHERE backend_type = 'client backend'
   AND datname = current_database() GROUP BY 1;
SQL
```

Expect the runtime role for API and worker. `POSTGRES_USER` should appear only
for this `psql` session and any maintenance client that is running, such as a
`pg_dump` from the `backup` service; a count above that, from a long-lived
API or worker connection, means the adoption has not taken effect. Also confirm API and worker are
healthy. Check for `Database runtime role verified` in both logs. Import a
small file, wait for its job to finish, read the dataset and render a tile.
Verify the next backup and test a restore before ending maintenance.

To roll back the login change, stop the API and worker. Restore all six
connection settings from the saved `.env` and recreate `db` with the same
volume so future restores see the original settings. Start the API and
worker and verify the live sessions again. If a migration failed, follow
section 10 before restarting writers. The legacy reconciler also revokes
database `CONNECT` from `PUBLIC`
because `geolens_reader` is cluster-global. Before running it with a managed
legacy app or tile login that differs from `POSTGRES_USER`, explicitly admit
each required login, for example `GRANT CONNECT ON DATABASE geolens TO
legacy_app`; the reconciler preserves named grants but cannot safely infer
which identities previously relied on `PUBLIC`. Leave the role in place during
rollback: dropping it before re-owning `data.*` relations is destructive and
unnecessary.

For a fresh install on managed PostgreSQL, run `scripts/init-db.sh` from the host with
`POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_DB`, `PGPASSWORD`
and the two `GEOLENS_RUNTIME_DB_*` variables exported. It is the same script the
bundled database runs on a fresh volume: it adds the host/port arguments only
when they are set, creates the extensions and schemas, and then chains to
`scripts/lib/configure-runtime-db-role.sh` itself, so there is no separate SQL
snippet to keep in step. It is idempotent, so re-running it is safe. Run it
before the first migration: migration `0001_baseline` verifies `postgis`,
`pg_trgm`, `vector` and `unaccent` and aborts if any is missing rather than
creating them.

The bundled database runs with `jit = off`. Other PostgreSQL servers have JIT on
by default, and compiling a large catalog search can then take seconds. Turn it
off for the GeoLens database with `ALTER DATABASE geolens SET jit = off;`, which
applies to new connections.

A deployment that only pulls images, such as an ECS task, has no checkout to run
the script from. The `geolens-backup` image has `psql` and carries `init-db.sh`
and the role reconciler at `/scripts`. Its entrypoint is the backup loop, so
override it:

```bash
# Export PGPASSWORD and GEOLENS_RUNTIME_DB_PASSWORD first; `-e NAME` without a
# value forwards them without putting the secrets in the command line.
docker run --rm --entrypoint /scripts/init-db.sh \
  -e POSTGRES_HOST=<host> -e POSTGRES_PORT=5432 \
  -e POSTGRES_USER=<admin> -e POSTGRES_DB=geolens -e PGPASSWORD \
  -e GEOLENS_RUNTIME_DB_ROLE=geolens_app -e GEOLENS_RUNTIME_DB_PASSWORD \
  -e GEOLENS_MIGRATION_DB_ROLE=<migration-login> \
  -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/certs/ca.pem -v /path/to/certs:/certs:ro \
  ghcr.io/geolens-io/geolens-backup:<version>
```

`GEOLENS_MIGRATION_DB_ROLE` is the username in `MIGRATION_DATABASE_URL_OVERRIDE`;
leave it out only when migrations run as the provider admin. `psql` itself reads
`PGSSLMODE` and `PGSSLROOTCERT`; drop them and the certificate mount for a
database that doesn't require TLS.

When `GEOLENS_MIGRATION_DB_ROLE` names a login other than the admin, that login
needs `USAGE, CREATE` on the `catalog` schema before the first run: the role
reconciler creates `catalog.alembic_version` as that login, and `init-db.sh`
creates `catalog` as the admin without granting it. Without the grant the run
stops with `permission denied for schema catalog`. Grant it as the admin, from
the same image if you have no other `psql` (the first statement covers a
database that has no `catalog` schema yet), with the same TLS options as the
bootstrap, then run the bootstrap; the `data` schema needs no grant:

```bash
docker run --rm --entrypoint psql -e PGPASSWORD \
  ghcr.io/geolens-io/geolens-backup:<version> \
  -X -v ON_ERROR_STOP=1 -h <host> -U <admin> -d geolens \
  -c 'CREATE SCHEMA IF NOT EXISTS catalog' \
  -c 'GRANT USAGE, CREATE ON SCHEMA catalog TO "<migration-login>"'
```

The grant is idempotent, and re-running the bootstrap after it changes nothing.

`postgis` and `vector` are not PostgreSQL "trusted" extensions, so the
connecting identity needs superuser-equivalent authority (`rds_superuser`,
`cloudsqlsuperuser`); `pg_trgm` and `unaccent` are trusted and need only CREATE
on the database. On Azure Flexible Server every one of them must first be
allowlisted in the `azure.extensions` server parameter, which no client-side SQL
can do for you. `pg_stat_statements` is optional and is skipped with a notice
where the provider does not ship it.

To reconcile roles and grants alone on an existing install, run
`scripts/lib/configure-runtime-db-role.sh` with the same variables. Also export
`GEOLENS_MIGRATION_DB_ROLE` as the username in
`MIGRATION_DATABASE_URL_OVERRIDE`; it may differ from the provider admin used by
the script. The provider credential must be able to create roles, change
relation ownership, alter default privileges for that migration owner, and
manage the target database's `CONNECT` ACL (normally by owning that database or
through equivalent provider authority). A role-name rotation additionally
requires SET/admin authority for each old and replacement runtime role plus
ADMIN OPTION on every role membership held by the old login; missing authority
fails the transaction rather than leaving a partially retired credential. When
the provider admin differs from `GEOLENS_MIGRATION_DB_ROLE`, it also needs SET
authority on that actual migration role; `INHERIT` and `ADMIN` are unnecessary.
The reconciler creates the bounded embedding `SECURITY DEFINER` function while
set to that owner, so the provider admin gains no direct catalog access. After
a `--no-owner` logical restore, an existing copy and its bounded
`catalog.record_embeddings` DDL target owned by the restore login are
transferred to the validated migration role before replacement; a third-party
owner fails closed. On PostgreSQL 18,
the provider admin also needs ADMIN OPTION on a pre-existing
`geolens_reader`; an admin that created it during initial reconciliation
already has PostgreSQL's automatic ADMIN-only membership. The reconciler uses
that authority to grant the runtime reader transition. It likewise preserves
the automatic ADMIN-only membership on a runtime role it creates, enables SET
through a separate grant only inside the reconciliation transaction, and
revokes that grant before commit so only the original SET=false ADMIN authority
remains. Where the admin holds ADMIN through another role, as on Amazon RDS,
PostgreSQL records that role (RDS records `rdsadmin`) as the grantor; the
script removes the grant with a plain `REVOKE` and puts back the options of any
membership its grant changed. If that fails, the script warns which membership
is left, prints the SQL to fix it, and commits anyway: the leftover lets a
privileged role act as the runtime role, never the reverse.

An install that ran an earlier version of this script on Amazon RDS with
PostgreSQL 16 or later kept that grant, and later runs don't report it. Before
PostgreSQL 16 the script's `REVOKE` removed it, and the query below fails for
lack of the option columns. List the runtime role's members:

```sql
SELECT pg_get_userbyid(member) AS member, pg_get_userbyid(grantor) AS grantor,
       admin_option, inherit_option, set_option
FROM pg_auth_members
WHERE roleid = 'geolens_app'::regrole;
```

If the master user appears with grantor `rdsadmin` and `set_option` true,
connect as the master user, run `REVOKE geolens_app FROM <master_user>;`, and
run the query again. Use your `GEOLENS_RUNTIME_DB_ROLE` in place of
`geolens_app`. If the `rdsadmin` row is still there, the master user can't
remove it: that takes `REVOKE geolens_app FROM <master_user> GRANTED BY
rdsadmin;` run by a role that can act as `rdsadmin`, which on RDS only the
provider can. The row lets the master user act as the runtime role and gives
the runtime role nothing, so it can stay until then.

Start runtime services only after the reconciliation script succeeds. Provider
snapshot/PITR restore normally preserves the database-scoped marker; a globals
backup preserves it as a role comment. After any logical restore, rerun the
same script before restarting writers, using the explicit rebind procedure
above if the restored database name changed. A logical dump does not carry the
database-level `PUBLIC CONNECT` revocation because GeoLens uses `--no-acl`; the
mandatory post-restore reconciliation reapplies that boundary.

A restored copy that points at live object storage runs its own sweeps
against it. The story image sweep deletes objects under `stories/assets/` that
the restored catalog doesn't name once they are a day old. Give a
restore-test instance its own storage, or keep its worker stopped.

### Canonical restore entry point

For a daily or weekly backup, check the restore target before stopping
anything. `restore.sh` takes `COMPOSE_FILE` and `POSTGRES_DB` from the
installation's `.env` when set there. Missing keys keep inherited values.
An empty or unset `POSTGRES_DB` defaults to `geolens`. A separate Compose
command can use an export ahead of `.env`.

Use the helper's project name, `--project-directory` (the install directory)
and ordered `-f` files for every Compose command. Verify that they select
the intended running `db` container. Its `POSTGRES_DB` and the helper's
`POSTGRES_DB` must both name the database you intend to replace. Stop if
anything differs or you can't verify it.

**Before restoring an upgraded installation**, check that
`./scripts/restore.sh` with no arguments prints a usage line that lists
`--keep-stopped`. `scripts/upgrade.sh` leaves the existing restore script in
place until you [close the upgrade](#close-the-upgrade), and an older script
refuses the option. Use the [staged helpers](UPGRADING.md#stage-the-upgrade-helpers)
instead, and don't drop the option. An older script can restart workers
without pausing row retention after a logical restore. For dumps that include migration 0114, this can delete rows from
a different table that inherited the saved table identifier.

Before restoring or rolling back the database, run `docker compose stop backup`.
The backup service takes a dump on startup. `restore.sh` stops the API and
worker but leaves backup alone. Stop other writers and keep separate copies
of the current catalog and storage.

Two upgrade procedures write to `backups/pre-upgrade/`. For a
`pre_pg18_*.dump` from the PostgreSQL 17 to 18 upgrade, follow
[§ 6](#6-major-postgresql-version-upgrade-17--18) to restore into a fresh
volume with the correct PostgreSQL major version. For a routine GeoLens
upgrade with `scripts/upgrade.sh`, follow [§ 10](#roll-back) using the
original dump, recorded revision and matching source release. If you can't
identify the dump or match its files, keep writers and backups stopped.

For a daily or weekly backup, confirm the source GeoLens release and the
release you intend to run before restoring. If the backup is older, check
the [upgrade notes](UPGRADING.md#notes-by-version) for every intervening
release and the target. Complete any prerequisites first. Stop if the backup
is newer than the target or you can't confirm a supported upgrade path.

For a dump with a staging archive you need to extract, follow the
[full restore procedure](#step-by-step-full-restore-db--object-storage).
For a database-only restore, substitute the path to your dump below. Keep
the existing files. After restoring, verify the catalog and finish any
separate bucket recovery. [Reconcile storage](#reconcile-storage-after-restore-or-rollback)
and [check the restored schema](#check-the-restored-schema) before running
the restart command printed by `restore.sh`. If you can't account for the
files the catalog needs, keep writers and backups stopped.

```bash
./scripts/restore.sh --keep-stopped './restore/geolens_<YYYYmmdd_HHMMSS>.dump'
```

`scripts/restore.sh` is the **canonical operator-facing restore entry point**. It:

1. Validates the dump with `pg_restore -f /dev/null` — reads every data block
   and aborts if the file is corrupt or truncated. (`--list` would only read the
   table of contents, which a truncated archive still passes.)
2. Reports any sibling `globals-<timestamp>.sql`, naming the roles it defines
   that the target cluster is missing. This happens **before** anything
   destructive, because replaying globals is a pre-restore step. It is a
   warning, not a gate: a same-cluster restore already has its roles.
3. Stops `api` and `worker` to prevent write conflicts. If either is still
   running afterwards (a `docker compose run` one-off survives the stop), or
   Compose cannot say, the script exits nonzero before creating anything. It
   refuses a `POSTGRES_DB` of `postgres`, `template0` or `template1` before
   this step, since it renames the target from the `postgres` database. Also
   before this step, it refuses when the database volume lacks room for a
   second copy of the database (at least twice the dump, and five times the
   dump when the dump is larger, as on a new install), plus as much again (up to `max_wal_size`) for WAL and
   a tenth for index builds. The need is an estimate: a check that can't run
   warns and goes on, `RESTORE_SKIP_DISK_CHECK=1` turns a refusal into a
   warning, and a `pg_wal` on a volume of its own isn't checked.
4. Creates a new, empty database, `<db>_restoring_<UTC timestamp>`, and copies
   onto it what lives on the database object rather than in the dump: owner,
   encoding and locale, tablespace, connection limit, comment, database grants,
   and `ALTER DATABASE` and `ALTER ROLE ... IN DATABASE` settings. Then it
   creates the required extensions and schemas there.
5. Runs `pg_restore --clean --if-exists --no-owner` into that new database.
   It assigns the restored database a fresh cache namespace. Redis and Valkey
   keep unrelated keys, and old entries expire normally. If rotation fails,
   the script stops before the swap. Dumps without the cache table get a
   namespace when you migrate them. AI request slots and health alert claims
   keep their existing Redis keys so replicas share them during an upgrade.
   For dumps that include migration 0114, it pauses row retention there
   before the swap. A logical restore can assign a table's old identifier
   to another table and renumber columns. Earlier dumps get the same
   protection when migration 0114 runs.
6. Swaps the restored database in. It first checks that `<db>` is still the
   database it started from, by OID. If not, it renames nothing, drops its
   copy and leaves `<db>` to whatever now holds it. It closes any session still open on the original (the backup
   service, a connection pooler, an operator's `psql`) and, in one
   transaction, renames the original to `<db>_before_restore_<UTC timestamp>`
   and the restored one to `<db>`.
7. Runs the same privileged role/grant reconciler as bootstrap. It re-applies
   `geolens_reader`; when `GEOLENS_RUNTIME_DB_ROLE` is set it also restores
   the database connection boundary, catalog runtime grants, and re-owns only
   `data.*` runtime relations. `--no-acl` dumps carry no grants and
   `--no-owner` makes the restore login own every restored relation, so this
   post-restore step is mandatory. It runs after the swap because the runtime
   role's marker names the database it serves.
8. After steps 5 to 7 succeed, the script restarts only the services that
   were running before the restore. With `--keep-stopped`, it leaves both
   `api` and `worker` stopped even on success.
   On any failure (a nonzero `pg_restore` exit, a killed or interrupted
   `docker compose exec`, a Docker CLI failure, a failed reconciliation or
   check, an interrupt or a closed terminal) the script leaves `api` and
   `worker` stopped, exits nonzero and puts the original back under `<db>`,
   exactly as it was before the run (if another session renamed the restored
   copy, the original may stay under its kept name, and the script prints
   that name). A second Ctrl-C while it does this doesn't stop it. What
   happens to the restored copy depends on how far the run got:
   - Before the swap, it drops the copy.
   - After the swap, a client may already have written to the copy under
     `<db>`, so the script renames it back to `<db>_restoring_<UTC timestamp>`,
     keeps it and prints the command that drops it.
   - A copy another session renamed, before or after the swap, is kept under
     that name, with no drop command.
   - If `CREATE DATABASE` itself fails or is interrupted, or succeeds but
     the script can't read the new database's OID, it drops nothing and
     prints no drop command, since the name may belong to another run.
     If a `<db>_restoring_<UTC timestamp>` database exists afterwards, check
     that it is empty and that no other restore is using it before you drop
     it.

   If putting the original back fails, the script looks up which database
   now holds which name and prints the next safe command. If that lookup
   fails or is interrupted, it prints only the OIDs of the original and the
   restored copy and the `psql` command to inspect them, and says to drop
   nothing until `<db>` names the original again.
9. Runs a post-restore row-count check (`catalog.records`, `catalog.datasets`).
10. Prints the name and size of the kept `<db>_before_restore_<UTC timestamp>`
    database and the command that drops it.
11. With `--keep-stopped`, prints an extraction command only for a sibling
    `staging-<timestamp>.tar.gz` matching the dump timestamp.

Every Compose command the script prints carries the same `-f` and
`--project-directory` arguments as its own Compose calls, so it works from any
directory. Run one restore of a database at a time: two at once can each take
the other's database for the original.

The restore needs free disk for a second copy of the database while it runs,
and the replaced database keeps that space until you drop it. Once the restored
data checks out:

```bash
docker compose exec -T db dropdb -U <POSTGRES_USER> <db>_before_restore_<timestamp>
```

**Never** use `psql < <dump>` on a custom-format (`-Fc`) dump file — it is binary,
not plain SQL, and will fail.

> **If `catalog.tenants` has rows, `restore.sh` is not the whole recipe.**
> Deployments with tenant isolation enabled follow the Cloud overlay's own
> restore runbook instead of this section.

### Check the restored schema

For a daily or weekly backup of bundled Postgres or a PostgreSQL 17 to 18
upgrade, keep all writers and backups stopped after restoring the database
and reconciling storage.
For a rollback, stay with the [rollback procedure](#roll-back).

Use the same Compose project and files as the restore. Verify that
`migrate`, `api` and `worker` all use the target GeoLens release. Check the
[database settings](UPGRADING.md#check-the-upgrade-database), including
overrides and poolers. All three services and tile reads must reach the
restored `POSTGRES_DB` in `db`. Check the stopped containers too.
`docker compose start` reuses their images and settings. Stop here if
anything differs or you can't verify it.

If your installation adds migration paths, follow your release's schema
check and migration procedure instead of the two command blocks below.

For stock GeoLens, compare the restored revision IDs with the target
release's Alembic heads.

```bash
docker compose exec -T db \
  sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version_num FROM catalog.alembic_version"' &&
docker compose run --rm --no-deps migrate uv run --no-dev alembic heads
```

If both checks succeed and the IDs match, return to the restart step.
For an older schema, proceed only if every restored revision is on the
target release's upgrade path. Run that release's migration service before
restarting. The worker never runs migrations and the API can skip them.

```bash
docker compose run --rm --no-deps migrate
```

Wait for exit status 0 and repeat the revision check. If any command
fails or the revisions still differ, keep writers and backups stopped.

### Pause row retention after a manual logical restore

If you restore a logical dump manually, run the following SQL as the database
owner after migrating through 0114 and before starting the API or workers.
Physical snapshots and point-in-time recovery preserve the identifiers
and need no such step.

```sql
UPDATE catalog.datasets
SET paused_retention = jsonb_build_object('column', retention_column, 'days', retention_days),
    retention_column = NULL, retention_days = NULL, retention_table_oid = NULL,
    retention_column_attnum = NULL, retention_column_type = NULL, retention_confirmation_id = NULL
WHERE retention_column IS NOT NULL;
```

After a logical restore, [review paused row retention](UPGRADING.md#review-paused-row-retention)
before resuming deletions.

### Role reconstruction after a fresh-cluster restore

PostgreSQL roles are cluster objects and are not included in a database-only
`pg_dump`. A same-cluster restore normally retains the roles themselves — but
not the ACLs on the schemas the restore recreates: those (including default
privileges) are not in the dump and must be re-granted after the restore,
which is why `restore.sh` re-applies the `geolens_reader` grants as a
post-restore step.

Nothing about roles travels inside a GeoLens dump: `scripts/backup-entrypoint.sh`
writes it `--no-owner --no-acl` and `scripts/restore.sh` replays it `--no-owner`.
A fresh cluster therefore needs both halves rebuilt — the role *definitions*
(step 1) and the *ownership and grants* on restored objects (step 2).
Step 1 comes before `restore.sh`, and step 2 is `restore.sh` itself.

**Step 1 — put the roles on the new cluster.**

Use the `globals-<timestamp>.sql` artifact that the backup cycle wrote next to
the dump you are restoring. It is captured automatically, from the source
cluster, at the moment of the dump — matching timestamps mean the roles and the
data belong to the same point in time.

Like the dump, it lives inside the `backup_data` volume, so copy it to the host
first (step 0 of [full restore](#step-by-step-full-restore-db--object-storage)
extracts all three artifacts together), then replay it **before** `pg_restore`:

```bash
# Load $POSTGRES_USER / $POSTGRES_DB through get_env_value, never by sourcing
# .env (a value with backticks or $(...) would execute). The assignment is
# guarded on the helper's exit status: it exits 1 for a key absent from .env,
# and an unguarded assignment would blank a value supplied via the environment.
# Command substitution strips one trailing newline from the value.
if _v="$(scripts/env-value.sh POSTGRES_USER)"; then POSTGRES_USER="$_v"; fi
if _v="$(scripts/env-value.sh POSTGRES_DB)"; then POSTGRES_DB="$_v"; fi

# On the new cluster, BEFORE pg_restore. Substitute the timestamp of the dump
# you are restoring; ./restore is where step 0 put the extracted artifacts.
docker compose exec -T db psql -U "$POSTGRES_USER" -d postgres \
  < ./restore/globals-<YYYYmmdd_HHMMSS>.sql
```

If the source cluster is still reachable and you would rather capture roles as
of now than as of the dump, take a fresh globals dump instead:

```bash
# umask 077 because --globals-only emits role password verifiers: under a
# default 022 umask this file lands world-readable. Store it with the same
# protection as the dump itself, or add --no-role-passwords and reset the login
# passwords during recovery instead.
(umask 077; docker compose exec -T db \
  pg_dumpall --globals-only -U "$POSTGRES_USER" > globals.sql)
```

For managed/external Postgres there is no `db` container to exec into: drop the
`docker compose exec -T db` prefix and pass the provider's `-h`, `-p`, and `-U`
to `pg_dumpall`/`psql` directly.

If no globals dump exists, create the five fixed NOLOGIN groups with the block
below, and do it now rather than later. Migration 0019 creates them in every
tenancy mode, and 0024's upgrade runs `ALTER FUNCTION … OWNER TO
geolens_tenant_provisioner`, so a dump whose schema is at 0019 through 0023
cannot migrate to head on a cluster without them. Skip this only when a globals
replay has already put the roles back. The block is idempotent, needs
CREATEROLE, and the attributes match what 0019 creates and validates:

```sql
DO $$
DECLARE
    group_name text;
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_roles WHERE rolname = 'geolens_tenant_provisioner'
    ) THEN
        CREATE ROLE geolens_tenant_provisioner
            NOLOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOINHERIT
            NOREPLICATION NOBYPASSRLS;
    END IF;
    FOREACH group_name IN ARRAY ARRAY[
        'geolens_tenant_control', 'geolens_tenant_writer',
        'geolens_tenant_sandbox', 'geolens_tile_gateway'
    ] LOOP
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = group_name) THEN
            EXECUTE format(
                'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                'NOINHERIT NOREPLICATION NOBYPASSRLS', group_name);
        END IF;
    END LOOP;
END
$$;
```

**Step 2 — restore the dump.**

If `TILE_DATABASE_URL_OVERRIDE` names a separate tile login, admit it to the
database first. The reconciler revokes `PUBLIC CONNECT` in every path,
and a new cluster has no named grant for that login. The revoke keeps explicit
per-login grants, so this one survives the restore. The login itself comes back
with the globals replay in step 1; without one, create it first as a plain
`LOGIN` role with the password in `TILE_DATABASE_URL_OVERRIDE`. `ON_ERROR_STOP`
makes a missing login fail here, before the restore. With
`$POSTGRES_USER` and `$POSTGRES_DB` set as in step 1:

```bash
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v db="$POSTGRES_DB" <<'SQL'
GRANT CONNECT ON DATABASE :"db" TO "<tile-login>";
SQL
```

Then run `scripts/restore.sh` as in
[Step-by-step: full restore](#step-by-step-full-restore-db--object-storage).
Step 7 of the [canonical entry point](#canonical-restore-entry-point) rebuilds
the grants and `data.*` ownership a restored dump lacks.

### Reconcile storage after restore or rollback

Keep backups and writers stopped. A database-only restore or rollback can
leave newer files in storage, including output from jobs missing from the
restored catalog. This also applies if the database has no export tables.

1. Compare the saved catalog and storage with the recovery point. Keep
   newer files and anything of uncertain ownership separately, outside the
   active volume or bucket. Preserve operator data. Before deleting a file,
   confirm the export ID, tenant and file ownership against the saved catalog.
2. If the matching staging archive contains the hidden volume marker,
   restore it even if it is the only file. Keep the original storage keys.
   If a local export file has a suffix but the marker is missing or
   mismatched, recover the marker from the original volume or its backup
   before restarting. Never invent an ID.
3. For a dump from a routine upgrade with `scripts/upgrade.sh`, use the
   [recovery set](UPGRADING.md#save-a-recovery-set) saved before the upgrade.
   `restore.sh` warns that such a dump has no archive beside it. If you took
   independent copies, use the recorded paths or snapshot IDs and the restore
   procedure you verified for that set.
   Check the files that live catalog items need at the recovery point.
   Recover missing or damaged files from the matching backup before proceeding.
4. For each ready export, verify file sizes and SHA-256 checksums against
   `catalog.workspace_export_files`, including originals outside the export
   directory. Recover missing or damaged files generated under
   `workspace/exports/<uuid>/` from the matching backup before proceeding.
   An export can still reference a file that someone later replaced or
   deleted. If only the export needs that version and the matching backup
   lacks it, record the export ID and missing file, treat the export as
   unusable and continue the restore. Never recover deliberately deleted data
   or overwrite a live file to repair a stale export.

If you changed `STORAGE_PROVIDER`, check both locations. Downloads and
cleanup use only the active provider. Recover bucket or container objects
from their separate backups and verify the copied keys on the active
provider. A staging backup can skip local export files left behind after
a switch. Keep the old volume and its marker until you verify recovery.

Return to your restore procedure to start the application. Once you verify
recovery, check your backups before discarding the saved copies. For external
Postgres, leave `backup` disabled and verify fresh snapshots and file backups.
For bundled Postgres, resume previously enabled backups with
`docker compose up -d backup`. Check the first new archive locally and
offsite if configured.

### Retry a failed archive copy

If a copy or validation fails and you created `./restore` for that attempt,
move the whole directory aside, including hidden files. The globals file
can contain role password verifiers. Keep the saved directory private.

```bash
saved=$(mktemp -d ./restore-attempt.XXXXXXXX) &&
mv ./restore "$saved/"
```

Stop if either command fails. Otherwise, repeat the copy step from the
start so it creates a fresh `./restore`.

### Empty the `upload_staging` volume

Empty the volume only when you have verified the matching staging archive.
For a database-only restore, leave the files in place. In a bundled restore,
wait for `restore.sh` to succeed. Until then the old database needs these files.

Stop every writer and the backup service with `docker compose stop api worker backup`.
Check that `project` names the right Compose project and that you have space for
a second copy. Create a fresh volume and record its name with the recovery set
before you copy any files. Keep it out of volume pruning.

```bash
docker volume inspect "${project:?}_upload_staging" >/dev/null &&
staging_copy="$(docker volume create --label "geolens.staging-backup=${project:?}")" &&
printf '%s\n' "${staging_copy:?}"
```

Copy the files and compare them before emptying the original volume.

```bash
docker volume inspect "${project:?}_upload_staging" "${staging_copy:?}" >/dev/null &&
docker run --rm -v "${project:?}_upload_staging:/from:ro" -v "${staging_copy:?}:/to" \
  alpine sh -ec 'mkdir /to/files
                 cp -a /from/. /to/files/
                 diff -r /from /to/files >/dev/null
                 sync
                 touch /to/complete
                 sync' &&
docker run --rm -v "${project:?}_upload_staging:/staging" \
  alpine find /staging -mindepth 1 -delete
```

If a command fails or you lose the terminal, keep both volumes and leave
the services stopped. Wait for any running copy or deletion to finish.
In a new shell, set `project` and `staging_copy` to the names you recorded.
Check both volumes read-only.
The marker records a successful comparison. A missing marker tells you
nothing about how much of the original remains.

```bash
docker volume inspect "${project:?}_upload_staging" "${staging_copy:?}" >/dev/null &&
docker run --rm -v "${project:?}_upload_staging:/staging:ro" -v "${staging_copy:?}:/copy:ro" \
  alpine sh -ec 'test -f /copy/complete
                 diff -r /staging /copy/files >/dev/null
                 echo "Marker present and files match."'
```

If the marker is present and the files match, run only the final deletion
command above. Otherwise, deletion may have started. Keep both volumes
and verify their contents against an independent backup before continuing.
If you're unsure which set is complete, stop. Never repeat the copy into
a volume you already used. Keep the old files until you verify recovery
and a new backup.

To go back to the old files, first verify the saved copy and preserve any
files you need from the current volume. This replaces everything in
`upload_staging`. Keep the services stopped.

```bash
docker volume inspect "${staging_copy:?}" "${project:?}_upload_staging" >/dev/null &&
docker run --rm -v "${staging_copy:?}:/from:ro" -v "${project:?}_upload_staging:/staging" \
  alpine sh -ec '[ -f /from/complete ] && [ -d /from/files ] || {
                   echo "Not a complete copy. upload_staging was not changed." >&2
                   exit 1
                 }
                 find /staging -mindepth 1 -delete
                 cp -a /from/files/. /staging/
                 diff -r /from/files /staging >/dev/null'
```

If the check or copy fails, keep both volumes. Verify their names and
contents before retrying.

The old files belong to the old database, so put that back too before you start
a service. `restore.sh` printed its name. With the default names:

```bash
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U geolens -d postgres <<'SQL'
BEGIN;
ALTER DATABASE geolens RENAME TO geolens_restored;
ALTER DATABASE "geolens_before_restore_<timestamp>" RENAME TO geolens;
COMMIT;
SQL
```

If it reports that a database is being accessed by other users, nothing was
renamed. Close the other connections, such as a pooler or `psql`, and run it
again.

### Step-by-step: full restore (DB + object storage)

For a pre-upgrade dump, [choose the procedure for that upgrade](#canonical-restore-entry-point)
instead. For a daily or weekly backup,
[check the restore helper and release compatibility](#canonical-restore-entry-point)
and run `docker compose stop backup` before copying the set. Keep a copy
of the current catalog and storage. Keep every API replica and worker
stopped through extraction. A backup can contain both a pending deletion
and the files it covers. A worker that starts
against an empty volume can mark the deletion complete, leaving those files
behind when you extract the archive.

If you [saved a recovery set](UPGRADING.md#save-a-recovery-set) with your own
tools, use its recorded restore procedure for the database and storage together.
Keep writers and backups stopped through
[reconciliation](#reconcile-storage-after-restore-or-rollback).
Skip the commands below that assume Compose backup filenames.

The default backup service writes to `/backups/daily` in the `backup_data`
volume. Set `project` to the Compose project name from `docker volume ls` and
`stamp` to the timestamp you chose in [Finding the dump to restore](#finding-the-dump-to-restore).
Stop if any command fails. Before repeating step 0,
[save the failed attempt](#retry-a-failed-archive-copy). Dump names start with
`POSTGRES_DB`, so change the `geolens_` prefix below if yours differs. If the
backup has no staging archive, [omit it from the copy](#2-select-the-newest-valid-dump)
only if you confirm that staging had no files to back up. If the archive
is unexpectedly missing, stop before changing the database or storage.
Keep writers and backups stopped until you find a complete set. For an
[NFS export that refuses root](#automated-backups-are-on-by-default), copy the
set to `./restore` from the file server instead.

```bash
# 0. Copy the complete backup set to the host.
project='<project>'
stamp='<YYYYmmdd_HHMMSS>'
# The globals file contains role password verifiers.
docker volume inspect "${project:?}_backup_data" >/dev/null &&
mkdir -m 700 ./restore &&
docker run --rm -e stamp="$stamp" -e owner="$(id -u):$(id -g)" \
  -v "${project:?}_backup_data:/backups:ro" \
  -v "$(pwd)/restore":/out \
  alpine sh -ec 'umask 077
                 cd /backups/daily
                 cp "geolens_${stamp}.dump" "staging-${stamp}.tar.gz" "globals-${stamp}.sql" /out/
                 chown "$owner" /out/*' &&
tar tzf "./restore/staging-${stamp}.tar.gz" >/dev/null
```

For a set saved from the Compose backup service before an upgrade, set
`project` and `stamp` as above and copy that set instead. Use its dump,
globals file and any staging archive together.

```bash
[ ! -e ./restore ] && cp -Rp "backups/recovery-${stamp:?}" ./restore
```

On a fresh cluster, [replay the globals dump](#role-reconstruction-after-a-fresh-cluster-restore)
before restoring the database.

If the set was complete without a staging archive, follow the
[database-only procedure](#canonical-restore-entry-point) instead of the
remaining steps. Keep the existing files and verify any separate bucket
recovery against the restored catalog. Do not empty `upload_staging`.

For a full restore, verify the archive with
`tar tzf "./restore/staging-${stamp:?}.tar.gz" >/dev/null` before proceeding.
Check the target volume name first. Docker can create a new volume if you
mistype it.

```bash
docker volume inspect "${project:?}_upload_staging" >/dev/null &&
./scripts/restore.sh --keep-stopped "./restore/geolens_${stamp:?}.dump"
```

If `restore.sh` fails, leave the files alone and follow its recovery message.
Keep services stopped until you confirm which database is active and that
its files match.

Once the database restore succeeds,
[empty the `upload_staging` volume](#empty-the-upload_staging-volume) and keep
the copy of its contents until you verify the restore. Extracting over existing
files can leave newer objects in the next backup even when the restored database
has no record of them. Then extract the matching archive. The command checks the
mounted volume for existing entries, including hidden files, before reading the
archive from the host.

```bash
docker run --rm -i -v "${project:?}_upload_staging:/staging" -w /staging alpine sh -ec '
  entries=$(find . -mindepth 1 -prune -print)
  [ -z "$entries" ] || { echo "upload_staging is not empty" >&2; exit 1; }
  tar xzf -
' \
  < "./restore/staging-${stamp:?}.tar.gz"
```

Verify the extracted files and finish any separate bucket recovery before
starting services. If the archive is missing or extraction fails, leave the
writers stopped. Use the matching archive from a complete backup set, or
[go back to the old files and database](#empty-the-upload_staging-volume).

After [reconciling storage](#reconcile-storage-after-restore-or-rollback),
[check the restored schema](#check-the-restored-schema). Only then
run the `docker compose start` command printed by
`restore.sh`. It lists only services that were running before the restore, and
prints no command if you had already stopped them; then run
`docker compose start` with the ones you normally run, such as `api worker`.
If Compose could not report the previous state, start only the services
you confirmed were running. On a fresh installation, bring up the stack with
`docker compose up -d api worker frontend`.

### Finding the dump to restore

```bash
# List available daily backups in the backup_data volume (newest first).
# Replace <project> with your Compose project name (see `docker volume ls`).
docker run --rm -v <project>_backup_data:/backups:ro alpine \
  ls -lt /backups/daily

# Validate a specific dump after copying it out of the volume (step 0 above).
# Omit the filename to read stdin — the literal `-` alias was never documented
# for pg_restore and PG 18 rejects it with `could not open input file "-"`,
# which reads like a corrupt backup when the dump is fine.
docker compose exec -T db \
  pg_restore --list < ./restore/geolens_<YYYYmmdd_HHMMSS>.dump | head -20
```

---

## 3. Restore — managed / external Postgres mode

Use this path when Postgres is provided by a cloud managed database service
(AWS RDS, Google Cloud SQL, Azure Database for PostgreSQL, or any other
external Postgres provider).

### How responsibility is divided

| Component | Recovery owner |
|---|---|
| Database | **Provider** — via native snapshot / PITR (not restore.sh) |
| Local files in `upload_staging` | **Operator**. Back up the volume separately and test the restore. |
| Object storage (S3 or Azure) | **Provider**, through bucket versioning or your own copy |

The `.dump` files of the backup container are **not** copies of an external
database. See [Back up an external database](#back-up-an-external-database).

**Do not run `restore.sh` when the database is external.** It restores into the
bundled `db` container, which the app no longer uses. Restore the database using
the provider's native tooling.

### Back up an external database

Turn on snapshots and point-in-time recovery at your provider. The `backup`
service can report success after dumping just the bundled database. Each
new dump counts toward the retention limit.

Before stopping the backup service, arrange a separate backup of any files
in `upload_staging` and verify that you can restore them. Keep backing up
the volume for as long as you store files there. The service checks staging
against the bundled catalog. If the external database is the only one that
knows about an export, the service can fail to archive it.

Before starting the stack against an external database, verify the new
backups. Use the installation's Compose project and file list.

1. Stop any existing `backup` container and confirm it stopped. Copy the
   old dumps to another machine. The folder holds data and password hashes.
   If you never ran bundled backups, skip to step 2. If you already use
   the override below, verify it in step 3.

   ```bash
   docker compose --project-directory . stop backup
   project='<project>'
   docker volume inspect "${project:?}_backup_data" >/dev/null &&
   mkdir -m 700 ./geolens-backups &&
   docker run --rm -e owner="$(id -u):$(id -g)" \
     -v "${project:?}_backup_data:/backups:ro" \
     -v "$(pwd)/geolens-backups:/out" \
     alpine sh -ec 'cp -a /backups/. /out/
                    chown -R "$owner" /out
                    chmod 700 /out'
   ```

2. Put `backup` in an inactive profile. `scripts/upgrade.sh` starts the
   whole stack, and `backup` takes a dump on startup. Scaling it to zero
   still leaves it on the helper's list of services that must be healthy.
   Save this override as `external-db.yml` in the install directory.

   ```yaml
   services:
     backup:
       profiles: ["bundled-backup"]
   ```

3. Append `:external-db.yml` to the full `COMPOSE_FILE` list in `.env`.
   For example, use `COMPOSE_FILE=docker-compose.prod.yml:external-db.yml`
   for prebuilt images without other overrides. For source builds, start
   the list with `docker-compose.yml`. Preserve existing overrides in order.
   Clear any conflicting shell export and include the override last if
   you pass explicit `-f` flags.

   ```bash
   unset COMPOSE_FILE
   docker compose --project-directory . config --services
   ```

   Before each start, upgrade, retry or rollback, check that the command
   succeeds and lists the expected services without `backup`. Check both
   releases before upgrading. Never enable `bundled-backup` or `*` in
   `COMPOSE_PROFILES` or `--profile`. Naming `backup` explicitly can start
   it even with the profile off. Ignore installer and upgrade prompts to
   restart it. Keep checking provider snapshots and file backups.

For a separate logical backup, run `pg_dump` in the bundled `db` container.
The container must be running and its client must be at least as new as
the source server's major version.

Set `db_host` to the provider's DNS name as seen from `db`. It must match
the server certificate. Set `provider_ca` to the absolute path of the
provider's public CA bundle on the host. Copy it into `db` and check that
the client can read it before supplying credentials. The backup service's
certificate mount doesn't reach `db`.

```bash
ca_dir=$(docker compose exec -T db sh -ec '
  umask 077
  dir=$(mktemp -d)
  cat > "$dir/ca.pem"
  test -s "$dir/ca.pem"
  test -r "$dir/ca.pem"
  printf "%s" "$dir"
' < "${provider_ca:?}")
```

Stop if any command fails. Before taking the dump, stop every writer,
including all API and worker replicas, tile seeders and any other clients
that change the database or files. Keep them stopped until you have the
dump, role information and matching copies of `upload_staging` and any
buckets. If a writer resumes early, take the whole set again.

Export `PGPASSWORD` in the same shell. Use the migration login if it can
read all the data, including runtime-owned tables. Otherwise use an
authorized backup login. Adjust the port, user and database name below.

```bash
(
  umask 077 &&
  export PGSSLMODE=verify-full PGSSLROOTCERT="${ca_dir:?}/ca.pem" &&
  TMP="$(mktemp geolens_external.dump.XXXXXX)" &&
  docker compose exec -T -e PGSSLMODE -e PGSSLROOTCERT -e PGPASSWORD db \
    pg_dump -h "${db_host:?}" -p 5432 -U geolens -Fc geolens > "$TMP" &&
  docker compose exec -T db pg_restore -f /dev/null < "$TMP" &&
  dump="geolens_external-$(date -u +%Y%m%d-%H%M%S).dump" &&
  test ! -e "$dump" && test ! -L "$dump" &&
  mv -n "$TMP" "$dump" && test ! -e "$TMP" &&
  echo "Verified dump: $dump"
)
```

Continue only after the verification message. The dump records object
owners and grants. Save role definitions, memberships and database grants
separately. Take the matching file backups before resuming writes.

Stop all writers, tile seeders and backups before restoring. Keep them
stopped until the checks below pass. Before supplying credentials to any
restore client, set `PGSSLMODE=verify-full` and `PGSSLROOTCERT` to the
destination provider's trusted CA file on that client. Use a hostname that
matches the destination certificate. For a container, copy the CA there
and pass both settings to each command, including `pg_restore`. Stop on
any certificate error.

1. Create an empty database from `template0` on a server at least as new
   as the `pg_dump` client. Skip `scripts/init-db.sh` and migrations before
   loading the dump. They can create schemas and tables that the archive
   needs to create.
2. Have your database administrator recreate the required roles, including
   all owners and grantees. Preserve role memberships and GeoLens role
   markers. Confirm the provider allows every archived extension, including
   `pg_stat_statements` if present.
3. Check the destination host and database name. Use `pg_restore` from
   the destination server's major version with `--exit-on-error`, `-h`
   for the host, `-d` for the empty database and the saved dump as its
   last argument. The restore login must be able to create the extensions,
   assign the original owners and restore grants. If the restore fails,
   fix the cause and retry in another empty database.
4. Restore database grants, including `CONNECT` for a separate tile login.
   Use the [runtime role settings](#single-tenant-least-privilege-database-runtime-role)
   for the restored database and run `scripts/lib/configure-runtime-db-role.sh`
   directly. Check the migration and runtime logins' ownership and access.

[Check the recovered database connections](#check-the-recovered-database-connections)
before running migrations. After migrations,
[pause row retention](#pause-row-retention-after-a-manual-logical-restore)
and [rotate the cache namespace](#rotate-the-cache-namespace-after-a-manual-restore).
A logical restore can reuse a table identifier and apply a deletion rule to
the wrong data. [Reconcile storage](#reconcile-storage-after-restore-or-rollback)
before restarting.

### Rotate the cache namespace after a manual restore

For a provider restore, clone or manual `pg_restore`, stop every API and worker
replica and tile seeder. After migrations, run this on the recovered database
before starting any of them. The bundled `restore.sh` does this automatically.

```sql
INSERT INTO catalog.cache_generations (name, generation)
VALUES ('deployment', (floor(random() * 4611686018427387904))::bigint)
ON CONFLICT (name) DO UPDATE SET generation = EXCLUDED.generation
RETURNING generation;
```

Wait for one returned row and a successful commit. A restored counter can
repeat an earlier version, so skipping rotation can serve another edit's
tiles or cached downloads. Purge affected public URLs from any external CDN
separately. Give a test restore its own object storage before running workers.

### Check the recovered database connections

Before running migrations or starting any service, check the effective
connections in the same shell and Compose project you'll use to restart.
Update the settings for the restored database. Check every Compose file
and override, including exported variables. Even an empty export overrides
the value in `.env`. Keep URLs and rendered configuration out of logs and
terminal output.

- Check `DATABASE_URL_OVERRIDE` for both `api` and `worker`. An empty value
  selects the bundled database. The shipped Compose files set `POSTGRES_HOST`
  themselves.
- Check `MIGRATION_DATABASE_URL_OVERRIDE` for `migrate` and
  `TILE_DATABASE_URL_OVERRIDE` for tile reads. Both default to the runtime
  connection when empty. The API can also run migrations on startup.

Confirm the host, port and database name for each connection against the
provider's recovery details. If you use a pooler, verify its destination
too. Stop if you can't confirm that all routes reach the recovered database.

Return to the procedure you were following. A rollback starts the previous
release with the worker stopped.

### Step-by-step: full restore (managed DB mode)

**Step 1: Restore the database from a provider snapshot or PITR.**

Stop the API, workers and tile seeders. Keep them stopped through step 2.
[Exclude the bundled backup service](#back-up-an-external-database) and
save a separate copy of the current catalog and storage.

| Provider | Documentation entry point |
|---|---|
| AWS RDS | Modify instance → Automated backups → Restore to point in time |
| Google Cloud SQL | Edit instance → Backups → Restore |
| Azure Database for PostgreSQL | Server → Backup → Restore |

Follow the provider console or CLI to restore the DB to the desired point in time.
After restoration, verify that the DB is reachable and extensions are present
(`postgis`, `vector`, `pg_trgm`, `unaccent`).

[Check the recovered database connections](#check-the-recovered-database-connections).
Run `docker compose run --rm --no-deps migrate` and wait for success. Then
[rotate the cache namespace](#rotate-the-cache-namespace-after-a-manual-restore)
on that database.

**Step 2: Restore the object-storage archive into the `upload_staging` volume.**

Recover any bucket files at the same point as the database. If you saved
staging with your own tools, restore it using the procedure you recorded.
If you have a matching Compose staging archive, follow the extraction steps below.
Otherwise, confirm you've recovered all required storage and
[reconcile storage with the restored catalog](#reconcile-storage-after-restore-or-rollback)
before step 3. Keep writers and backups stopped until the checks pass.

Choose the Compose staging archive for the recovery point. Set `project`
to the Compose project name and `stamp` to the archive timestamp. Copy the
archive from `backup_data` to a new directory on the host. Stop if any command
fails. Before repeating the copy,
[save the failed attempt](#retry-a-failed-archive-copy).

```bash
project='<project>'
stamp='<YYYYmmdd_HHMMSS>'
docker volume inspect "${project:?}_upload_staging" "${project:?}_backup_data" >/dev/null &&
mkdir -m 700 ./restore &&
docker run --rm -e stamp="${stamp:?}" -e owner="$(id -u):$(id -g)" \
  -v "${project:?}_backup_data:/backups:ro" \
  -v "$(pwd)/restore":/out \
  alpine sh -ec 'archive="staging-${stamp}.tar.gz"
                 cp "/backups/daily/$archive" /out/
                 chown "$owner" "/out/$archive"' &&
tar tzf "./restore/staging-${stamp}.tar.gz" >/dev/null
```

After the copy succeeds, [empty the volume](#empty-the-upload_staging-volume),
then run only the `docker run --rm -i` extraction command
in [the full restore procedure](#step-by-step-full-restore-db--object-storage).
Keep services stopped until extraction succeeds and you
[reconcile storage](#reconcile-storage-after-restore-or-rollback).

**Step 3: Boot the application against the recovered database.**

Use the same shell and Compose configuration you verified in step 1.
If either changed, recheck the destinations before starting services.

```bash
docker compose up -d api worker frontend
docker compose ps    # confirm api and worker are healthy
```

Raster mosaics and band stacks store the full path of their source files. If you
changed `STORAGE_PROVIDER` or the bucket name since the recovery point, run
**Regenerate** on the Source tab of each one.

### On Kubernetes (the community Helm chart)

Steps 2 and 3 above are Compose-shaped and do not apply. A chart deployment has
no `backup` container, no `backup_data` volume, and no Compose project — the
chart ships **no backup workload at all**, so the database backups are entirely
your provider's, and object storage is entirely your bucket's.

**Before anything else, stop the writers.** Scale the workloads to zero
*before* you initiate the restore, not at cutover:

```bash
kubectl -n <ns> scale deploy/<release>-api deploy/<release>-worker --replicas=0
# scale returns immediately; the pods are still draining and still writing.
# Wait only on the two you scaled — the release's frontend and titiler pods
# stay up, so an instance-wide selector would just time out.
kubectl -n <ns> wait --for=delete pod --timeout=180s \
  -l 'app.kubernetes.io/instance=<release>,app.kubernetes.io/component in (api,worker)'
```

Under Argo CD or Flux, a `kubectl scale` is drift the controller undoes on its
next sync — the writers come back mid-restore. Suspend the sync first
(`argocd app set <app> --sync-policy none`, then
`argocd app terminate-op <app>` — the policy change stops *future* syncs but
not one already running, which would still reapply the replica counts; or
`flux suspend hr <name> -n <ns>` —
it defaults to `flux-system`, not the release namespace), or set
the replica counts to zero in the source repository, and reverse whichever you
chose at the end.

Provisioning a restored instance takes ten minutes or more. Every write
accepted in that window — and any accepted after the point in time you are
restoring to — lands only on the incident-state database and is discarded when
you cut over. Quiescing first bounds the loss to what happened before you
noticed; quiescing at cutover silently extends it by the length of the
recovery. Keep them at zero until the new endpoint is verified.

What changes:

- **Step 1 is the same** and is the whole database recovery. Restoring an RDS
  instance to a point in time produces a **new endpoint**, so the recovery ends
  with re-pointing the release rather than editing `.env`:

  **Repoint every DSN, not just the runtime one.** Take the DSN you already
  have and replace only its host — do not retype it. Passwords are
  percent-encoded in a URI (see `.env.example`), so re-typing one containing
  `#`, `?`, `@`, `/` or `:` produces a URL the API rejects at boot instead of
  connecting to the restored instance:

  The workloads are already at zero from the step above — keep them there.
  Bringing them back before the endpoint changes would put pods on the
  incident-state database alongside pods on the restored one, splitting
  requests and queued jobs across two diverging databases.

  Change the endpoint **in whatever your deployment renders from** — the
  values file, the SOPS/sealed secret, the ExternalSecret. Patching only the
  live Secret is temporary: the next `helm upgrade` or GitOps reconciliation
  re-renders it and silently points the workloads back at the incident-state
  database. Swap the host in place rather than retyping the URI:

  ```bash
  # Update EVERY key holding a DSN, not just the obvious one. On the chart
  # that is DATABASE_URL_OVERRIDE and, if you set it, TILE_DATABASE_URL_OVERRIDE
  # — plus any DSN you pass through migrate.extraEnv or your own Secret. The
  # replacement below is a global host swap precisely so a key you forgot is
  # still caught; grep the result before applying it.
  #
  # (MIGRATION_DATABASE_URL_OVERRIDE is a Compose-only variable — docker-compose.yml
  # maps it into the migrate service. Nothing in the chart or the application
  # reads it, so it is not part of this path.)
  # Start from what the release is ACTUALLY running, not from a values file
  # that may be one of several, or missing --set overrides given at install
  # time. `helm get values` returns the complete user-supplied set.
  #
  # If the DSN lives in SOPS, a SealedSecret or an ExternalSecret, do NOT edit
  # the ciphertext — go through that tool (`sops values.enc.yaml`, re-seal, or
  # edit the upstream secret store) or the next reconciliation overwrites it.
  umask 077     # this file holds the DSN
  helm get values <release> -n <ns> -o yaml > deployed-values.yaml
  sed 's/<old-endpoint>/<restored-endpoint>/g' deployed-values.yaml > tmp \
    && mv tmp deployed-values.yaml
  # With secrets.existingSecret the DSN is NOT in the values — it is in your
  # Secret, and the grep below returns 0. Update that Secret's source and
  # re-apply it FIRST; the helm upgrade alone changes nothing, and the pods
  # would come back on the old endpoint. Controller-managed sources
  # (ExternalSecret, SealedSecret) reconcile asynchronously — an ExternalSecret
  # can be told to refresh now:
  #   kubectl -n <ns> annotate externalsecret <name> force-sync=$(date +%s) --overwrite
  # — so before the upgrade, whose migration hook reads this live Secret,
  # confirm the target Secret carries the restored endpoint in EVERY DSN key
  # it holds (TILE_DATABASE_URL_OVERRIDE and friends too, if you set them),
  # not just the obvious one. Print only the key and the host part — the full
  # DSN carries the password, and scrollback outlives the incident:
  #   kubectl -n <ns> get secret <name> -o json | jq -r \
  #     '.data | to_entries[] | select(.key | test("DATABASE_URL"))
  #      | "\(.key) \(.value | @base64d | sub("^.*@"; ""))"'
  grep -c '<restored-endpoint>' deployed-values.yaml    # 0 => the DSN is in the Secret

  # Before invoking the upgrade at all, prove the restored endpoint is the
  # database you intend — the pre-upgrade migration hook will run against it,
  # and a wrong-but-reachable host would receive the migration. Schema alone
  # cannot tell instances apart (the incident-state database is at the same
  # migration revision), so check identity by TIME: the restored instance has
  # no rows newer than the recovery point, while the incident-state one does.
  # From a debug pod (both tables live in the catalog schema):
  #   psql 'host=<restored-endpoint> ...' \
  #     -c 'select version_num from catalog.alembic_version' \
  #     -c 'select max(created_at) from catalog.ingest_jobs'  # must be <= $POINT
  # If nothing was written after $POINT the data cannot tell the two instances
  # apart — anchor identity on the endpoint itself: the host you install must
  # be exactly what the restore produced,
  #   aws rds describe-db-instances --db-instance-identifier <restored-id> \
  #     --query 'DBInstances[0].Endpoint.Address' --output text
  #
  # Pin the chart you are already running. Without --version, helm takes the
  # newest one in the repo and the recovery quietly becomes an app upgrade
  # too — new images and a migration hook, during an incident.
  # (-a: a release left in a pending/failed state by an interrupted operation
  # would otherwise not be listed, and CHART would come out empty.)
  CHART=$(helm list -a -n <ns> -o json | jq -r '.[] | select(.name=="<release>") | .chart | sub("^geolens-"; "")')
  # Keep the writers down through the upgrade: deployed-values.yaml carries the
  # ORIGINAL replica counts, so a plain upgrade would bring pods straight back
  # up against an endpoint nobody has verified yet.
  helm upgrade <release> geolens/geolens -n <ns> \
    -f deployed-values.yaml --version "$CHART" \
    --set api.replicas=0 --set worker.replicas=0
  ```

  With a chart-managed Secret, that `helm upgrade` is the whole cutover. With
  `secrets.existingSecret`, the Secret you updated above is, and the upgrade
  only re-renders the workloads around it.

  **If Argo CD or Flux owns the release, the `helm` commands above are not
  yours to run** — the controller holds the values and will revert anything you
  apply directly. The ordering and the reasoning are identical; only the thing
  you edit changes:

  1. Commit the chart version pinned to what is deployed, and both replica
     counts at zero, to the Application or HelmRelease manifest. The restored
     **endpoint** goes wherever the DSN actually lives — the same manifest for
     inline values, but the external provider (and a refresh of the
     ExternalSecret) when it is `secrets.existingSecret`-backed. Reconciling
     the manifest alone would apply the replica and version changes while
     leaving the live Secret on the incident-state database.
  2. With a provider-backed Secret, first wait until the target Secret decodes
     to the restored endpoint (the `kubectl get secret ... | base64 -d` check
     above) — provider refresh is asynchronous, and the sync's migration hook
     reads the live Secret. An ExternalSecret reconciles independently of the
     suspended sync, so the wait works as-is. A **SealedSecret that is itself
     deployed by the suspended app cannot land while sync is paused** — waiting
     on it would deadlock. Apply that one committed resource first
     (`argocd app sync <app> --resource bitnami.com:SealedSecret:<ns>/<name>`,
     or `kubectl apply` of the same manifest you committed), let the controller
     unseal it, and confirm the target Secret before going on. Before any
     reconcile, also validate the restored endpoint itself — the same psql
     schema-plus-recency check as the manual path, from a debug pod —
     because the resumed sync immediately runs the migration hook against
     whatever the Secret now says, and a wrong-but-reachable host would
     receive the migration. Then resume what you suspended:
     `flux resume hr <name> -n <ns>` — resuming reconciles, while
     `flux reconcile` alone refuses as long as `.spec.suspend` is set — or,
     for Argo CD, a one-shot `argocd app sync <app>` (a manual sync works
     while auto-sync is off; re-enable the sync policy at the end). When a
     Flux Kustomization delivers the HelmRelease manifest, reconcile that
     first (`flux reconcile kustomization <name> -n <ns>`) so the live
     HelmRelease already carries the committed zeros — resuming before the
     Kustomization has applied them reconciles the old spec and brings the
     writers back. Nothing
     lands while it is suspended — and because the manifest now says zero, this
     does not bring the writers back.
  3. Verify the endpoint, as below, with the database still quiet — and if the
     incident touched object storage, do the
     [object-version repair](#restoring-an-object-version) now, while the
     writers are still down.
  4. Commit the original replica counts and reconcile them — on Argo CD
     auto-sync is still off at this point, so re-enable the sync policy or run
     the one-shot `argocd app sync` again; on Flux the resumed HelmRelease
     picks the commit up. Then wait for both
     rollouts to finish (`kubectl -n <ns> rollout status deploy/<release>-api`
     and the worker equivalent) — a reconciled manifest says nothing about the
     pods actually becoming ready.

  Verify the endpoint before letting traffic back in — connect with `psql` from
  a debug pod, or check that the restored data is present. **If the incident
  touched object storage, do that repair now too**, while the writers are still
  down — see [object versions](#restoring-an-object-version) below. Restarting
  the api first means serving 500s from rasters you are about to fix, and
  re-ingesting or re-uploading against a half-restored bucket. Then, on the
  manual path, restore the replica counts that `deployed-values.yaml` already
  records (under GitOps this is step 4 above, not a `helm` command):

  ```bash
  helm upgrade <release> geolens/geolens -n <ns> \
    -f deployed-values.yaml --version "$CHART"
  kubectl -n <ns> rollout status deploy/<release>-api --timeout=300s
  kubectl -n <ns> rollout status deploy/<release>-worker --timeout=300s
  rm -f deployed-values.yaml     # it holds the DSN
  ```

  A `TILE_DATABASE_URL_OVERRIDE` left pointing at the old endpoint is the
  quiet one: the API reads the restored database while vector tiles keep
  serving from the incident-state instance, until that endpoint is deleted and
  they start failing instead.

  Point-in-time restore is not instant in either sense: the restorable window
  trails real time by several minutes, and provisioning the restored instance
  takes ~10-15 minutes. Both are on top of the time it takes to notice the
  incident.

- **Step 2 has no equivalent, and that is the part that bites.** With
  `storage.backend=s3` there is no `upload_staging` volume to archive; objects
  live in the bucket, which no GeoLens backup ever touched (see the
  [Scope caveat](#scope-caveat)). Restoring only the database recovers your
  catalog **asymmetrically**:

  | | recovered by a database-only restore? |
  |---|---|
  | Vector datasets | **Yes, fully.** Features live in PostGIS. A lost object costs the original upload file and the quicklook thumbnail, not the data. |
  | Raster datasets, uploaded | **No.** A managed COG — anything ingested through GeoLens, plus VRT artifacts — lives only in your bucket. The catalog row comes back reading `published`, and every tile request then fails with a 500. Nothing in the catalog marks it broken. |
  | Raster datasets, by reference | **Yes**, as far as GeoLens is concerned. STAC and public-COG imports keep the upstream asset URL (`storage_backend="remote"`) and are served from it, so a restore recovers a working pointer — provided the upstream asset still exists, which is somebody else's retention policy, not yours. |
  | Story images | **No.** Story rows come back, but the images live only in the bucket, so a lost object answers 404. |

  So protect the bucket *before* you need it — this is the step that has no
  GeoLens-side equivalent:

  ```bash
  # Non-AWS endpoint (self-hosted MinIO or similar): add
  # --endpoint-url <S3_ENDPOINT> to every aws command in this section,
  # or the commands silently target AWS instead of your object store.
  aws s3api put-bucket-versioning --bucket <bucket> \
    --versioning-configuration Status=Enabled
  ```

  Versioning is what makes an accidental delete or overwrite recoverable at
  all; add cross-region replication if the bucket itself is in scope for your
  DR plan. Verified by drill: with versioning off, deleting a raster's objects
  left a published dataset whose tiles returned 500, and nothing could bring
  them back.

  On **Azure Blob storage** — the application's other supported object store —
  none of the `aws s3api` commands apply. The equivalents are Azure-native:
  enable **blob versioning** and soft delete on the container, and promote a
  prior version by copying it over the current blob (`az storage blob copy
  start` with a version-id source). The selection logic below is identical:
  per key, the newest version at or before the recovery point, with the
  restored catalog arbitrating soft-deleted blobs the way it arbitrates
  delete markers.

  <a id="restoring-an-object-version"></a>
  **Enabling it is protection for next time, not a recovery.** If versioning was
  already on when the incident happened, the objects are still there but not
  *current* — a delete left a delete marker on top, an overwrite left the wrong
  version current — so the restored catalog still points at something
  unusable. Roll each affected prefix back to the version that was current at
  your database recovery point:

  ```bash
  # Where objects are namespaced per tenant, every prefix below sits under
  # tenants/<tenant-id>/. maps/icons/ is the deliberate exception and is
  # written at the bucket root in every mode: the icon catalog
  # (catalog.map_icon_assets) has no tenant_id and no RLS policy, so one set
  # of icons serves every tenant and one copy of the bytes has to be readable
  # from every tenant's request. Back it up once, restore it once.
  PREFIX=rasters/<dataset-id>/     # from the catalog row you restored
  # Repeat for every prefix the restored database still references — the
  # managed layout, in full:
  #   rasters/<dataset-id>/      managed COGs and VRT artifacts
  #   originals/<dataset-id>/    archived source uploads
  #   vectors/<dataset-id>/      vector quicklooks
  #   maps/thumbnails/ maps/og-images/   per-map images
  #   maps/icons/                bucket-root icon catalog, never under
  #                                tenants/ (see the note above)
  #   staging/                   in-flight uploads. Promote the keys from
  #                                SELECT tenant_id, file_path
  #                                FROM catalog.ingest_jobs
  #                                WHERE file_path LIKE 'staging/%'
  #                                  AND status IN ('pending','running','failed')
  #                                UNION
  #                                SELECT tenant_id, user_metadata->>'s3_key'
  #                                FROM catalog.ingest_jobs
  #                                WHERE user_metadata->>'s3_key' LIKE 'staging/%'
  #                                  AND status IN ('pending','running','failed');
  #                              The rows are LOGICAL keys — where tenant_id is
  #                              set, the object lives at
  #                              tenants/<tenant_id>/<key>.
  #                              (a presigned upload keeps its key in
  #                              user_metadata until the completion call sets
  #                              file_path) before the worker returns — retry
  #                              requires the staged object to exist
  POINT=2026-08-20T23:45:08Z       # the same timestamp you restored the DB to

  # What versions exist, and what is on top right now:
  aws s3api list-object-versions --bucket <bucket> --prefix "$PREFIX" \
    --query '{Versions: Versions[].[Key,VersionId,IsLatest,LastModified,Size,ETag],
              DeleteMarkers: DeleteMarkers[].[Key,VersionId,IsLatest,LastModified]}'

  # PROMOTE the version that was current at $POINT, whatever happened since.
  # Copying it back writes a NEW current version, which supersedes a delete
  # marker and an overwrite alike.
  # URL-encode <key> — and the versionId value — inside --copy-source:
  # originals/ keys keep the uploaded filename, which can carry spaces or
  # reserved characters. The destination --key stays literal.
  aws s3api copy-object --bucket <bucket> --key "<key>" \
    --copy-source "<bucket>/<key>?versionId=<version-id-current-at-POINT>"
  ```

  The listing interleaves every key under the prefix — a COG travels with its
  VRT artifacts and quicklook — so make this selection **per key**, for each
  key the restored catalog references. Pick that key's newest entry at or
  before `$POINT`, **counting delete markers as entries**. A real version there is the one to promote; anything newer belongs
  to writes the restore discarded. A delete marker there needs the restored
  catalog to arbitrate — deletion removes the objects *before* the database
  row, so a restore can land in that gap with the row back and a marker on top
  of its objects. If the restored catalog references the key, promote the
  newest real version older than the marker: the bytes belong with the row. If
  it does not, there is nothing to promote, and putting bytes back would
  resurrect data the restore deliberately dropped.

  Promote rather than just deleting the delete marker. Removing a marker makes
  the *immediately preceding* version current, which is the right one only if
  nothing else happened in between; after an overwrite followed by a delete it
  hands back the overwrite, silently pairing the recovered catalog with the
  wrong bytes. Copying the chosen version is correct in every case.

  `copy-object` is a single-part copy and fails above **5 GB**, which COGs
  reach easily. For those, round-trip the version instead — `aws s3 cp`
  multiparts automatically on the way back up:

  ```bash
  aws s3api get-object --bucket <bucket> --key "<key>" \
    --version-id <version-id-current-at-POINT> /tmp/restore.tif
  aws s3 cp /tmp/restore.tif "s3://<bucket>/<key>"
  ```

  While the writers are still down, confirm the promotion at the store:
  `aws s3api head-object --bucket <bucket> --key "<key>"` shows what is
  current now. The promoted copy is a **new** version, so its id will not
  match the one you copied from — compare `ContentLength` against the `Size`
  the listing above showed for the version you selected. `ETag` only
  corroborates when the source version's ETag carries no multipart `-N`
  suffix **and** the object is not SSE-KMS/SSE-C encrypted: a single-request
  copy of a multipart-uploaded version (managed COGs usually are) legitimately
  changes it, and encrypted objects' ETags are not content digests at all. The
  end-to-end check comes after the replicas return — re-request a tile, and it
  should stop returning 500.

  A lifecycle rule to expire noncurrent versions keeps the cost bounded, but
  **it must outlast the database recovery window, or it silently re-creates the
  same failure.** The two retentions have to be read together: restoring the
  database to a point 20 days back while noncurrent versions expire after 7
  leaves exactly the rasters that were deleted or overwritten in between
  pointing at versions AWS has already collected. Set the noncurrent expiry to
  at least your PITR window plus however long an incident realistically takes
  to notice and act on, and revisit it whenever either number moves — the pair
  is only as good as the shorter half.

  ```bash
  # WARNING: put-bucket-lifecycle-configuration REPLACES the bucket's entire
  # lifecycle configuration — including the abort-incomplete-multipart rule
  # recommended in § 1. Fetch what is there and merge, never post this rule
  # alone to a bucket that already has any:
  #   aws s3api get-bucket-lifecycle-configuration --bucket <bucket>
  #
  # 35-day PITR + a week of detection headroom.
  aws s3api put-bucket-lifecycle-configuration --bucket <bucket> \
    --lifecycle-configuration '{"Rules":[{"ID":"noncurrent-42d","Status":"Enabled",
      "Filter":{},"NoncurrentVersionExpiration":{"NoncurrentDays":42}}]}'
  ```

- **Step 3** becomes `kubectl -n <ns> get pods` plus a probe through the edge,
  e.g. `curl -sf https://<host>/api/health`.

### Optional: point-in-time recovery (PITR) with WAL archiving

PITR is a **different mechanism**, not a finer setting on the bundled backup.
`pg_dump` produces a logical dump, which does not contain the information WAL
replay needs — so no schedule change gets you recovery to an arbitrary moment.
You either run physical backup plus continuous WAL archiving, or your recovery
point is the last completed dump.

**Managed databases (recommended):** providers offer native PITR — enable it in
the provider console (see provider links above). Nothing changes in GeoLens.

**Self-hosted Docker (advanced, unsupported):** requires `wal_level = replica`,
`archive_mode = on`, a working `archive_command`, and a durable archive
destination. `scripts/restore.sh` carries a configuration outline in its
trailing comments, but this is a hand-rolled path we do not test or support.

> **Understand the failure mode before enabling it.** If `archive_command`
> starts failing — unreachable destination, full disk, bad permissions —
> PostgreSQL retains WAL segments until `pg_wal` exhausts the filesystem, at
> which point **the database stops accepting writes**. Continuous archiving
> trades a bounded data-loss risk for an availability risk that needs
> monitoring and alerting on archiver health. Do not enable it on an unattended
> single-host deployment without that in place; a nightly dump fails far more
> gracefully.

For production WAL management, use a purpose-built tool
([pgBackRest](https://pgbackrest.org/), [Barman](https://pgbarman.org/), or
[WAL-G](https://github.com/wal-g/wal-g)) rather than a hand-written
`archive_command`. See the PostgreSQL manual on
[continuous archiving and PITR](https://www.postgresql.org/docs/18/continuous-archiving.html).

---

## 4. Monitoring

GeoLens exports Prometheus metrics out of the box. Reference scrape config, alert
rules, and a Grafana dashboard ship in [`infra/monitoring/`](infra/monitoring/) —
point your monitoring stack at them, or use them as a base for an existing one.
The docs site covers the
[metrics endpoint](https://docs.getgeolens.com/guides/admin/infrastructure/#metrics-endpoint)
(series, scrape config, what is and is not exposed at the public edge) and the
[health endpoint](https://docs.getgeolens.com/guides/admin/infrastructure/#health-endpoint)
response.

**Liveness checks must target `/api/health/live`; readiness checks
`/api/health/ready`.** The three endpoints answer different questions and are
not interchangeable:

| Probe | Endpoint | Answers | Fails when |
|---|---|---|---|
| Liveness | `/api/health/live` | Is the process up and its event loop turning? | The API process is wedged or gone |
| Readiness | `/api/health/ready` | Can this process reach the database? | The database is unreachable or its catalog schema is missing |
| Dependency report | `/api/health` | Did every dependency answer? (JSON `status`, `version`, `build`, per-provider latencies) | The database, object store **or cache** is degraded |

Point an orchestrator's `livenessProbe`, an uptime monitor, and any
restart-on-failure check at `/api/health/live`. Pointing them at `/api/health`
restarts a container that is serving catalog reads perfectly well because
Valkey is down — the cache path is built to survive that, falling back to an
in-memory cache. Point a `readinessProbe` at `/api/health/ready`: on
`/api/health` a cache or object-store outage takes every replica out of
service at once, although neither is specific to one replica and the API
serves around the cache. Use `/api/health` for a dashboard or an alert, where
knowing a dependency is degraded is the point.

Two practical differences on top of that:

- `/api/health` is rate-limited to 60 requests/minute per IP (it probes
  dependencies on every call), which a one-second liveness probe exhausts on
  its own before any other traffic — and a probe answered `429` reads as a
  dead process. `/api/health/live` is exempt from the limiter: it touches
  nothing.
- `/api/health/live` and `/api/health/ready` are deliberately absent from the
  OpenAPI schema and the generated SDKs, like the worker's own probes. They
  are infrastructure surface, not API surface; call them with `curl`, not
  through a client. `/api/health/ready` falls only under the default
  per-client rate limit, which a probe interval never nears. In
  `multi_tenant` mode it resolves the tenant like `/api/health`, so give the
  probe a trusted `Host` header.

Behind the bundled Nginx all three live under `/api/`. A bare `/health` or
`/health/live` is not an API route there — the frontend SPA catch-all answers
it with HTML `200`, which an uptime monitor will happily (and wrongly) accept.
The bundled Compose healthchecks already probe `/health/live` inside the
container.

### Pending dataset storage cleanup

A dataset deletion records its cleanup in the same transaction. The API tries
to remove managed objects after commit. At startup and once a minute the
worker checks up to 50 due deletions per tenant. A failed or interrupted
attempt becomes eligible again five minutes after it started. A live reference
keeps the objects and the pending row.

The worker logs `dataset_storage_cleanup_pending` with the count, oldest age
in seconds and estimated bytes. The estimate sums known asset sizes at
deletion. It can omit unmeasured files and include files already removed
during a partial attempt. If the backlog grows, check worker health and
storage permissions. A `dataset_storage_cleanup_still_referenced` warning
means a catalog entry or job still refers to the dataset or its files.

### Metrics & alerting (Prometheus / Grafana)

The API and the worker each serve their own `/metrics` endpoint
(`http://api:8000/metrics` and `http://worker:8001/metrics` on the Compose
network). Scrape the API directly, not through a proxy: its `/metrics`
answers 404 to a request carrying `Forwarded`, `X-Forwarded-For` or
`X-Real-IP`, as the bundled nginx and most reverse proxies send them. The api
service runs multiple uvicorn workers in production and is
scraped correctly under that fan-out because `docker-compose.yml` and
`docker-compose.prod.yml` set `PROMETHEUS_MULTIPROC_DIR` for it by default. A
bespoke deployment that runs the api image outside these compose files with
`UVICORN_WORKERS>1` needs to set that same env var to a writable,
container-local directory, or every scrape reverts to seeing one arbitrary
worker.

`/metrics` has no authentication, and the header check only refuses requests
that come through a proxy: anyone who reaches the API port directly reads
`/metrics` without those headers. Keep the API port reachable only by your
proxy and your scrapers, by bind address or firewall (the bundled Compose
files bind it to `127.0.0.1`), and have a proxy of your own set one of those
headers on every request it passes to the API.

`infra/monitoring/prometheus.yml` already defines both scrape jobs
(`geolens-api`, `geolens-worker`) and loads `alerts.yml` as a rule file. Run
Prometheus on the Compose network so the `api` / `worker` hostnames resolve. Set
`project` to your Compose project name from `docker volume ls`:

```bash
project='<project>'
docker run --rm -d --name geolens-prometheus \
  --network "${project:?}_default" \
  -p 127.0.0.1:9090:9090 \
  -v "$PWD/infra/monitoring/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  -v "$PWD/infra/monitoring/alerts.yml:/etc/prometheus/alerts.yml:ro" \
  prom/prometheus:v3.6.0   # or a newer pinned tag
```

Then import `infra/monitoring/grafana-dashboard.json` into Grafana
(**Dashboards → Import**) and select your Prometheus data source when prompted.

Already running Prometheus/Grafana elsewhere? Copy the `scrape_configs` jobs and
the `rule_files` entry into your own config and import the dashboard JSON — the
targets just need network reach to `api:8000` and `worker:8001`.

The alert rules and their thresholds, which are tunable defaults, are in
[`infra/monitoring/alerts.yml`](infra/monitoring/alerts.yml).

`GeoLensTargetDown` reports a failed scrape per target. If DNS discovery drops
every worker for two minutes, `GeoLensWorkersMissing` fires even when the API
is healthy. Check `docker compose ps worker` and the `geolens-worker` job on
Prometheus's Targets page.

> Under an external pooler (`DB_USE_EXTERNAL_POOLER=true` → SQLAlchemy `NullPool`),
> the `geolens_db_pool_*` gauges are not emitted and `GeoLensDbPoolSaturated`
> never fires — pool health is the provider's responsibility there.

Feature and item collections, dataset exports and COG downloads return whatever
the caller asked for — `?limit=2000` on a feature collection is roughly 10MB — so
they get a mean-based bound of their own rather than counting toward the
interactive percentile, the same treatment `/tiles/*` gets.
`GeoLensApiBulkLatencyMean` reports which handler crossed the bound.

A vector tile whose query runs past the tile pool's 10-second command timeout
answers 503 without `Retry-After`, since a retry would repeat the same work, so
a burst of slow tile queries shows up in `GeoLensApiHigh5xxRate`. A tile that
can't get a pool connection in time still answers 429 with `Retry-After`.

To check the rules after editing them (`prom/prometheus` ships `promtool`):

```bash
docker run --rm -v "$PWD/infra/monitoring:/w" --entrypoint promtool \
  prom/prometheus:v3.6.0 check rules /w/alerts.yml
docker run --rm -v "$PWD/infra/monitoring:/w" --entrypoint promtool \
  prom/prometheus:v3.6.0 test rules /w/alerts.test.yml
```

`alerts.test.yml` replays each rule against synthetic series, including the
traffic shape that once made `GeoLensApiInteractiveLatencyP95` page three times
in a week. A threshold changed without a matching expectation there fails the
second command. CI runs both commands in the Monitoring Rules job, so you get
the same answer on a PR that touches `infra/monitoring/`.

### Sizing a deployment

The quick start allows 8 GB for installation. Production Compose sets memory
limits totaling 9.625 GiB across its long-running services, plus 256 MiB with
Valkey. Those limits are ceilings. PostgreSQL can run out of its own 2 GiB
while the host still has free memory. Each render can use several sorts and
parallel workers, each with its own memory allowance.

#### Staging example for an 8 GiB host

Start with one API process (`UVICORN_WORKERS=1`), `TILE_POOL_MAX_SIZE=4`,
one TiTiler worker and one background worker with `WORKER_CONCURRENCY=1`
on the default queues. Vector and cluster requests share four render slots.
Raster requests have four separate slots. Each group can queue eight more
requests for up to two seconds. Each API process also allows four
simultaneous export conversions.

Identical vector or cluster misses in one process share a render. Only the
first request needs a slot. Others can wait up to 15 seconds for its bytes,
allowing two seconds for admission, three for a tile pool connection and
ten for the tile query. A separate tenant limit adds up to two seconds.
A full queue or an expired wait returns 429 with `Retry-After: 2`.

Budget one primary key lookup in `catalog.app_settings` per vector or
cluster request that inherits the tile lifetime, even on a tile cache hit.
Each API process reads the committed setting directly, so setting it to
zero takes effect on the next lookup even if cache invalidation fails.
A dataset override or `ENV_ONLY_CONFIG=true` skips this lookup.

An ARM64 VM with four CPUs, 8 GiB and no swap used
`DB_MEM_LIMIT=2560m`, `WORKER_MEM_LIMIT=1536m`, `API_MEM_LIMIT=1g` and
`BACKUP_MEM_LIMIT=1g`. Including TiTiler (1 GiB), Valkey (256 MiB) and the
frontend (128 MiB), the limits total 7,552 MiB. If all services reach their
limits together, the remaining 640 MiB falls short of the trial's 768 MiB
host reserve. Test large raster imports separately before lowering the
worker limit from its 4 GiB default.

The test used synthetic data with 500,000 points, a 4096 × 4096 raster and
50,000 linked catalog records. Each run started during a 100,000-point
import. With the catalog search indexes in place, each cycle requested 12
distinct cold zoom-10 vector tiles alongside a search and a bounded GeoJSON
export, then 12 cold cluster tiles and one raster tile. Three runs without
backups completed all 3,375 requests in 277 seconds. Vector p95 ranged from
420 to 651 ms and search p95 from 890 to 1,019 ms. The measured 12.2
requests/s includes waits between bursts. This test didn't measure peak
throughput.

In three separate runs, a local backup overlapped the import and a burst of
four requests of each kind. All 60 requests succeeded. Each backup produced
a fresh dump in 14.4 to 15.3 seconds. These trials did not test restores. Across
the six runs, the VM had at least 4,002 MiB of headroom at each sample.
PostgreSQL peaked at 1,903 MiB and 30 clients including the observer. The
oldest sampled due or running task reached 2.7 seconds. Each run generated
47.4 to 50.1 MiB of WAL and took about three seconds to confirm an idle queue
and a ready API after the load stopped.

Smaller limits stopped three other backup trials before dump verification.
With two API processes, PostgreSQL twice exceeded the test threshold of 85%
of its 2 GiB limit. With one process and 2.5 GiB for PostgreSQL, the backup
container reached 87% of its 512 MiB limit and two cluster requests returned
429. These readings include inactive file cache. The monitor recorded no
out-of-memory kills or restarts.

#### Choosing a process count

Separate trials without the search indexes capped PostgreSQL and the worker
at 2 GiB each. The API container had 1 GiB for one process and 2 GiB for
two or four. These runs repeated bursts of distinct cold tiles for at least
90 seconds without a refusal. Connection estimates include the worker's
10 + 3 ORM pool and exclude extra clients.

| API processes | Render slots per process | API pool + overflow per process | Connections | Tiles per burst | Vector p95 |
|---|---|---|---|---|---|
| 1 | 4 | 10 + 3 | 47 | 12 | 407 ms |
| 2 | 4 | 10 + 3 | 72 | 12 | 1,257 ms |
| 4 | 2 | 2 + 1 | 74 | 4 | 206 ms |

With four processes, bursts of eight and twelve distinct tiles each drew
a 429 in the first cycle. Twelve simultaneous requests for the same cold
tile succeeded with both two and four processes, but each process rendered
its own copy. A single process refused five of 20 distinct cold requests
in each of two bursts, one vector and one cluster.

Set latency and 429 budgets before testing your densest map at low zoom
alongside an import, an export and a backup. Repeat with your actual cache
settings. A zero effective tile lifetime bypasses the vector and cluster
cache and sends `Cache-Control: no-store`. Stop the trial if the VM or any
service reaches 85% of its memory limit, or if available host memory drops
to 768 MiB. Sampling every 200 ms can miss spikes.
Alert on increases in the cgroup v2 `memory.events` counters `oom` and
`oom_kill`, and on database restarts. If you cross a threshold, schedule
backups apart from imports or use a larger host before adding processes.

#### Check connections before adding processes

Run this query against the target PostgreSQL cluster before deploying.
Replace the values with the proposed number of API processes across all
replicas, worker processes, concurrent imports per worker, API and worker
ORM pool sizes including overflow, tile pool size, notification listeners
and extra clients. For `listeners`, count one per worker across the deployment
plus one more for each single-tenant worker that consumes `ingest`. Use zero
when `DB_USE_EXTERNAL_POOLER=true` disables notifications.
If only `TILE_POOL_MIN_SIZE` is set, use the larger of that minimum and four.
Include other applications, monitoring, backups and any concurrent seed jobs
in the last number. The query adds two ordinary connections for operations.
Unlimited overflow (`DB_MAX_OVERFLOW=-1`) has no finite budget. With an
external pooler, count its server connections and any clients that bypass
it separately.

```sql
WITH proposed(api, workers, imports, api_orm, worker_orm, tiles, listeners, extra) AS (
    VALUES (2, 1, 1, 13, 13, 4, 2, 0)
), budget AS (
    SELECT api * (api_orm + tiles + 3 + 1 + 4)
         + workers * (worker_orm + 3 + 1 + imports) + listeners + 2 + extra AS needed,
           current_setting('max_connections')::int
         - current_setting('superuser_reserved_connections')::int
         - COALESCE(current_setting('reserved_connections', true)::int, 0) AS ordinary
    FROM proposed
)
SELECT needed, ordinary, ordinary - needed AS spare FROM budget;
```

Each API process allows three queue connections, one readiness probe and
four direct GDAL exports in addition to its pools. A worker allows three
queue connections, a probe and one direct GDAL client per import in addition
to its ORM pool and listeners. With the bundled settings, one, two and three
API processes need 47, 72 and 97 connections respectively. Only 77 of 80 slots
are available to ordinary roles. Check role and database limits too. If spare
capacity runs out, lower pool sizes or process counts and repeat the check.
Keep an admin connection available and verify that readiness probes still
succeed during the trial.

### API worker memory & recycling

Each API worker samples its own RSS from `/proc/self/status` every 60 seconds
and exports it as the Prometheus gauge `geolens_worker_rss_bytes` (labelled by
`pid`) on the API `/metrics` endpoint. The api service runs in
`prometheus_client` multiprocess mode (`PROMETHEUS_MULTIPROC_DIR`): every live
worker's gauge is present in a single scrape, and HTTP request
counters/histograms sum across workers instead of alternating between
per-process values. The structured log
lines the RSS sampler writes remain useful as a secondary signal independent
of scraping — a growth curve exists in `docker compose logs api` even if
`/metrics` is never scraped:

| Log message | Level | Meaning |
|---|---|---|
| `API worker memory` | INFO | Startup baseline, then an hourly heartbeat (`rss_mb`, `pid`) |
| `API worker memory above watermark` | WARNING | Worker RSS crossed 60% of the container memory limit (1200 MB fallback when no cgroup limit is readable); repeats at most every 5 minutes |

A steadily climbing `rss_mb` — or the watermark WARNING — means one worker is
heading for the container memory cap (`API_MEM_LIMIT`, default 2 GB). When it
gets there, the cgroup OOM killer terminates that worker and drops its in-flight
requests; the only trace outside these logs is host `dmesg`.

The backstop is bounded worker recycling via `UVICORN_MAX_REQUESTS`: when it is
set, the api command appends uvicorn's `--limit-max-requests` (wired in the
image CMD in `Dockerfile`; `docker-compose.prod.yml` does the same and defaults
the value to 10000). This applies to production deployments only — the
development `docker-compose.yml` overrides that command with a `--reload`
invocation that does not pass `--limit-max-requests`, so setting the variable
there has no effect. A worker exits gracefully after that many requests. With
more than one worker (the production Compose default is `UVICORN_WORKERS=2`)
the uvicorn supervisor respawns it in place, so slow growth cannot ride one
worker into the OOM killer. With a single worker there is no supervisor: the
process exits at the threshold and the container's restart policy
(`restart: unless-stopped` in `docker-compose.prod.yml`) restarts it, which is
a brief API outage per recycle — direct image deployments that keep the baked
`UVICORN_WORKERS=1` default must run under such a policy for recycling to be
safe. If the watermark WARNING still fires between recycles, lower the
value; the `UVICORN_MAX_REQUESTS` entry in `.env.example` documents the value
rules. Note that under production Compose an unset or empty value falls back
to the compose default of 10000 — disabling recycling there means editing the
`docker-compose.prod.yml` value, not blanking the variable (blanking works
only for direct image runs). Recycling caps the blast radius — it does not
explain what grows. That
investigation is tracked in #643.

### Repeated export conversions

A fresh cached export needs no conversion slot. After it expires, even a
conditional HEAD request can require a database query to verify the selection
before GeoLens can report a stored length or ETag. If all slots are busy,
retry GET or HEAD after the delay in the 429 response’s `Retry-After` header.

If logs show `export_cache_budget_exhausted`, downloads still work but repeat
requests can rebuild the file. The cache has an 8 GiB soft limit. Each
inventory scan stops at 1,000 objects or eight storage pages. If a complete
scan finds expired files and too little space, the same request can run
cleanup and scan again.

When a scan reaches either limit, each API process can use the last complete
cleanup pass to reserve up to 16 MiB and 1,000 new files for up to 15 minutes.
Concurrent processes can overshoot the byte limit.

Check for `export_cache_sweep_list_failed` if caching stops despite free space.
New builds trigger periodic cleanup. A cached file stays fresh for 60 seconds.
Cleanup keeps it for four hours to protect active downloads.

### Database temp-file ceiling (`temp_file_limit`)

The bundled Postgres config sets `temp_file_limit = 4GB` (`db/postgresql.conf`).
Temporary spill files (`pgsql_tmp`) live on the same volume as the database
itself, so an unbounded spill from a single runaway query — typically a large
analysis dissolve or buffer — could fill the data volume and stop the whole
cluster. The ceiling is a deliberate guard that converts that outage into one
failed query.

If you see this in the database logs or as a query error:

```
ERROR:  temporary file size exceeds "temp_file_limit" (4194304kB)
```

(SQLSTATE `53400`) — the guard worked as designed. The cluster keeps serving;
only the offending session failed. Two responses:

- **Filter the dataset**: the query genuinely needed more than 4GB of temp
  spill, which usually means the analysis input should be narrowed (smaller
  area of interest, fewer features) before rerunning.
- **Raise the ceiling**: if the disk has the headroom and the workload is
  legitimate, increase `temp_file_limit` in `db/postgresql.conf`, then
  **recreate** the db container:

  ```bash
  docker compose up -d --force-recreate --wait db
  ```

  Recreate, not `restart` and not `pg_reload_conf()`. `db/postgresql.conf` is
  bind-mounted as a single file, and most editors save by writing a new file
  and renaming it over the old one; the running container keeps resolving the
  inode it started with, so a reload re-reads the *old* contents and the
  change appears to do nothing. Recreating re-resolves the mount. (If you
  edited in place — `sed -i` does not qualify, it renames too — a reload is
  enough, from inside the container where Compose has already set the
  credentials; single quotes on purpose, so the variables expand in the
  container shell rather than on the host, where `.env` values are not
  exported.)

  ```bash
  docker compose exec db sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT pg_reload_conf();"'
  ```

  Verify either way with `SHOW temp_file_limit;`.

  `scripts/upgrade.sh` syncs `db/postgresql.conf` from the target release and
  recreates the db container when it changed, but only while the file still
  matches the release you are upgrading *from*. The comparison is on file
  contents, not on `git status`, so tuning you committed or staged counts as
  tuning: a customised config is never overwritten. The upgrade warns and
  leaves your version in place, so re-check it against the release after any
  upgrade that mentions a Postgres setting.

  Two cases where the upgrade will not do it for you, both needing the
  recreate command above by hand. The upgrader excludes itself from the
  release-file sync so it is never swapped under itself mid-run, so an install
  still running an upgrader from before this behaviour shipped skips the
  config sync entirely; it picks it up on the following upgrade. And a
  customised file is left alone by design. Either way, `SHOW
  temp_file_limit;` after an upgrade tells you whether the running cluster has
  the release's value.

  The limit is enforced **per process**, not per query: every session
  spilling at once gets the full ceiling, and a parallel query spills from
  each worker process separately (`max_parallel_workers_per_gather = 1` in
  the bundled config, so budget up to 2 processes per query). Size the
  ceiling against available disk headroom divided by the peak number of
  spilling processes — concurrent spill-heavy sessions times (1 + parallel
  workers per gather) — not against one query in isolation. In practice the
  per-user materialize cap allows one analysis job per user at a time, so
  the session count to budget for is the number of simultaneously active
  analysis users plus any ad-hoc sessions.

`log_temp_files = 64MB` logs every spill above 64MB, so temp-file pressure is
visible in the database logs before it reaches the ceiling — a rising number of
`temporary file:` log lines is the early-warning signal.

### Analysis output and free space

The 2 GiB output limit applies to each saved analysis. PostgreSQL checks the
size of the growing table, including TOAST, before each insert. One row can
take it over the limit. The worker checks again after the last insert and
after adding the second geometry column and indexes. If any check fails, the
transaction rolls back. Narrow the input layers or reduce the buffer distance
before retrying.

Check free space on the database host before running large jobs. Allow room
for concurrent outputs, table rewrites and index builds, plus WAL, temporary
files and recovery. The worker may run on another host and cannot reserve
that space. Use a separate volume or a storage quota if you need a hard
boundary. PostgreSQL's `temp_file_limit` covers query spills only.

### Backup service healthcheck

The `backup` service exposes a Docker **freshness** healthcheck:

```bash
docker compose ps backup    # Status column: healthy / unhealthy / starting
docker inspect --format '{{.State.Health.Status}}' $(docker compose ps -q backup)
```

`healthy` means a backup cycle **fully succeeded recently** — it is not a
liveness probe. The entrypoint touches `/backups/.last-success` only after
`pg_dump`, end-to-end verification (`pg_restore -f /dev/null`), the
object-storage staging archive (when staging holds files to keep), and the
S3 upload (when `BACKUP_S3_ENABLED=true`) all succeed. The healthcheck fails when
that marker is missing or older than `BACKUP_MAX_AGE_MINUTES` (default `1560`
minutes = 26 hours, the default daily schedule plus slack). A container whose
backups quietly stop succeeding therefore turns `unhealthy` roughly one missed
cycle later, and `docker compose ps` shows it — no monitoring stack required.

A cycle with `BACKUP_S3_ENABLED=true` also touches
`/backups/.last-offsite-success`. Once that marker exists, the healthcheck
holds it to the same `BACKUP_MAX_AGE_MINUTES`, even if offsite upload is later
switched off. A compose override that drops the offsite settings, or an `.env`
edit that loses them, then turns the service `unhealthy` instead of leaving it
quietly local-only. The container also logs a startup warning when it finds the
marker with offsite upload off. If you meant to turn offsite upload off, delete
the marker:

```bash
# On an NFS export that refuses root: docker compose exec -u 1001 backup ...
docker compose exec backup rm /backups/.last-offsite-success
```

The trade-off: a deliberate switch-off also reads as `unhealthy`, about a day
later, until you delete the marker. That is the price of catching an accidental
one. An `unhealthy` backup service blocks nothing (no other service waits on
it), and `scripts/upgrade.sh` lets it through while it is inside its start
period. Installs that never enabled offsite upload have no marker and see no
change.

Tuning and edge behavior:

- **Changed only the time of day?** `BACKUP_SCHEDULE` accepts a single fixed
  daily time only (`M H * * *`); every valid schedule runs once a day, so the
  default `BACKUP_MAX_AGE_MINUTES` already covers it and needs no adjustment.
- **First install / new volume:** no marker exists yet, so the service reports
  `starting` until the initial on-startup backup succeeds — seconds on a fresh
  database. If no backup succeeds within the 10-minute `start_period`, it turns
  `unhealthy` after three further failed probes (~90 s more).
- **Very large database:** an initial on-startup dump that outlasts
  `start_period` shows a transient `unhealthy`; it clears on the first probe
  after the cycle completes.
- An `unhealthy` backup service does not stop or restart anything — it is a
  signal. Read `docker compose logs backup` (log markers below) to find which
  step failed.

### Log markers

Follow backup logs:

```bash
docker compose logs -f backup
```

| Log message | Meaning |
|---|---|
| `Backup complete: <filename> (<size>)` | `pg_dump` succeeded; dump is in `/backups/daily/` |
| `Verified staging archive: staging-<ts>.tar.gz` | The archive passed verification and can accompany the dump. |
| `Keeping /backups/daily/partial-staging-<ts>.tar.gz for individual file recovery` | The archive failed the catalog check. Use it for [individual file recovery](#what-each-backup-cycle-captures). |
| `Backup cycle complete` | Full cycle (dump + staging + S3 if enabled) finished |
| `ERROR: S3 upload failed for <key>` | Offsite upload failed; cycle returns non-zero |
| `ERROR: object-storage archive failed — this cycle will be reported as failed` | Staging tar failed; the cycle fails and the service turns `unhealthy` at the next freshness probe |
| `ERROR: pg_dump failed` | DB dump failed; no artifacts written for this cycle |
| `ERROR: <filename> failed verification (pg_restore could not read it) — discarding the corrupt dump` | The new dump did not read back end-to-end; it was deleted and the cycle failed |
| `ERROR: BACKUP_RETENTION_DAILY='...' must be >= 1` (or `..._WEEKLY`, or the `is not a plain integer` variant) | The entrypoint refused to start: retention must be an integer of at least 1, because a retention of 0 would delete each backup the moment it is written |
| `ERROR: uid 1001 cannot create <path>` (or `cannot write <path>`) | The entrypoint refused to start: neither uid 1001 nor root can write the backup files. [Change their owner or mode, or the mount options](UPGRADING.md#backups-run-without-root) |
| `WARNING: uid 1001 cannot write <path>, so backups still run as root` (or `cannot create <path>`) | Backups work, but as root. [Fix the storage](UPGRADING.md#backups-run-without-root) and restart the service to drop root |

Every explicitly handled failure path logs an `ERROR:` marker, so one grep
catches those:

```bash
docker compose logs backup | grep 'ERROR:'
```

A few raw tool failures are not wrapped (for example `aws configure set` in
the entrypoint) and surface only as the tool's own stderr, with no `ERROR:`
marker. When a backup looks wrong but the grep comes back quiet, read the
unfiltered `docker compose logs backup`.

A backup container that exits immediately at startup (`docker compose ps backup`
shows it restarting) with the `must be >= 1` line has a retention
misconfiguration: fix `BACKUP_RETENTION_DAILY` / `BACKUP_RETENTION_WEEKLY` in
`.env` and run `docker compose up -d backup`. With an `ERROR: uid 1001 cannot` line, it
needs [another owner or mode for the backup files](UPGRADING.md#backups-run-without-root).

A healthy cycle produces at least `Backup complete` and `Backup cycle complete`.
Missing these messages at the expected schedule time indicates a missed backup.

### Where artifacts land

The `backup_data` named volume is mounted at `/backups` inside the container.
To inspect artifacts from the host:

```bash
# List current daily backups
# (on an NFS export that refuses root: docker compose exec -u 1001 backup ...)
docker compose exec backup ls -lh /backups/daily/

# Or access via a temporary container
docker run --rm -v <project>_backup_data:/backups alpine ls -lh /backups/daily/
```

### Detecting a failed offsite upload

When `BACKUP_S3_ENABLED=true`, search the logs for the failure marker:

```bash
docker compose logs backup | grep 'ERROR: S3 upload failed'
```

A failed S3 upload causes the backup cycle to exit non-zero (visible as an
`ERROR: backup S3 upload failed` log line). Investigate S3 credentials and
endpoint reachability before the next scheduled run.

### PostgreSQL server logs

`docker compose logs db` shows **nothing** by design: the shipped
`db/postgresql.conf` sets `logging_collector = on`, which routes all PostgreSQL
output — slow-query lines (`log_min_duration_statement = 1000`), `auto_explain`
plans, checkpoint activity — into daily-rotated files inside the pgdata volume.
The filename is keyed by day of week and each day's file is truncated on
rotation, so the directory holds at most 7 files regardless of volume.
Rotation is aligned to local midnight (not to process uptime), so an
ordinary restart — a daily deploy, a container recreate — still truncates on
schedule as long as the server is up at midnight. The one gap: PostgreSQL
only truncates on time-based rotation, never at server startup, so a crash
loop that never keeps the server running across a single midnight appends to
that weekday's file for as long as the loop lasts; the first midnight it
survives truncates that file back to empty. Read them with:

```bash
docker compose exec db sh -c 'ls -t "$PGDATA/log/"'
docker compose exec db sh -c 'tail -100 "$PGDATA/log/$(ls -t "$PGDATA/log/" | head -1)"'
```

An empty `docker compose logs db` does **not** mean there are no slow queries —
always check the collector files.

---

## 5. Incident response — data loss

For managed Postgres, [exclude the service](#back-up-an-external-database)
and go to step 1. For bundled Postgres,
[check the restore target](#canonical-restore-entry-point)
before stopping anything. Stop the backup service and keep it stopped
until the restored data checks out (step 2 says why).

```bash
docker compose stop backup
```

### 1. Assess scope

For managed Postgres, check the database and available recovery points
with your provider. Check for missing uploads, then follow the
[provider recovery steps](#step-by-step-full-restore-managed-db-mode).
Those steps cover local archives and separate bucket recovery. Resume at
[step 5](#5-verify-row-counts-and-application-boot).

For bundled Postgres, answer these questions before choosing a dump.

- Is the database intact? (`docker compose exec db psql -U geolens -c '\l'`)
- Are uploaded source files (in `upload_staging`) missing?
- What is the latest backup timestamp? (`docker run --rm -v <project>_backup_data:/backups:ro alpine sh -c 'ls -lt /backups/daily/*.dump' | head -5`, with your Compose project name from `docker volume ls` as `<project>`)

### 2. Select the newest valid dump

```bash
# List all daily dumps in the backup_data volume, newest first.
# Replace <project> with your Compose project name (see `docker volume ls`).
docker run --rm -v <project>_backup_data:/backups:ro \
  alpine sh -c 'ls -lt /backups/daily/*.dump'
```

Copy the backup set to the host using step 0 of the
[full restore procedure](#step-by-step-full-restore-db--object-storage).
If you confirmed that staging had no files to back up, omit the
`staging-${stamp}.tar.gz` argument to `cp` and the final `&& tar tzf` check.
If an expected archive is missing, stop before changing the database or
storage. Keep writers and backups stopped until you find a complete set.
On a fresh cluster, [replay the globals dump](#role-reconstruction-after-a-fresh-cluster-restore)
before restoring the database.

```bash
# Validate the candidate dump before restoring. Omit the filename to read
# stdin: PG 18 rejects the literal `-` with `could not open input file "-"`,
# which reads like a corrupt backup when the dump is fine.
# `-f /dev/null` reads every data block; `--list` alone would pass a dump
# truncated after its table of contents.
docker compose exec -T db \
  pg_restore -f /dev/null < "./restore/geolens_${stamp:?}.dump" \
  && echo "candidate dump reads end-to-end"
```

The backup service stays stopped because a day keeps only its newest dump. A
scheduled run, or the dump every start of the container takes at once, would
replace that day's good dump with a dump of the damaged or half-restored
database, and could prune files while you copy them. Retention keeps the dump named
in `/backups/.last-good-dump` until a database holding at least half of its
sampled catalog records replaces it, but a half-restored database can reach
that. `restore.sh` does not manage the backup service. Copy out that day's
whole backup set too if the one you plan to restore is older.

If the daily dump is corrupt, move `./restore` aside. Repeat step 2 with a
complete weekly set, using `/backups/weekly/` in place of `/backups/daily/`.
Never substitute an archive from another cycle.

For a dump under `backups/pre-upgrade/`, skip steps 3 and 4 and
[choose the procedure for that upgrade](#canonical-restore-entry-point).

### 3. Restore the database

If you only need the database or the set was complete without an archive,
use the [database-only procedure](#canonical-restore-entry-point). Preserve
the existing files and verify the catalog and any separate bucket recovery.
Complete the [schema check](#check-the-restored-schema) before restarting.
Resume at step 5.

For a full restore,
[check the restore helper and release compatibility](#canonical-restore-entry-point)
and use the project and timestamp from step 2. Leave `upload_staging` alone
until this command succeeds.

```bash
docker volume inspect "${project:?}_upload_staging" >/dev/null &&
./scripts/restore.sh --keep-stopped "./restore/geolens_${stamp:?}.dump"
```

### 4. Restore object storage

After the database restore succeeds, keep workers and the API stopped.
Proceed only with the verified staging archive from the same backup cycle.
[Empty the `upload_staging` volume](#empty-the-upload_staging-volume) and keep
the copy it makes. Then follow the
[full restore procedure](#step-by-step-full-restore-db--object-storage)
from archive extraction onward. Verify the restored files and
[check the restored schema](#check-the-restored-schema) before running the
restart command printed by `restore.sh`. If extraction fails, leave the
services stopped.

### 5. Verify row counts and application boot

For managed Postgres, run the SQL below in your provider's SQL console,
then run `docker compose ps` on the host. For bundled Postgres, run both
commands on the host.

```bash
# Quick row-count sanity check (restore.sh also runs this automatically)
docker compose exec db psql -U geolens -d geolens -c \
  "SELECT 'records' AS tbl, COUNT(*) FROM catalog.records
   UNION ALL SELECT 'datasets', COUNT(*) FROM catalog.datasets;"

# Confirm the stack is healthy
docker compose ps
```

For a full round-trip confidence check, the automated recovery test is at
`scripts/tests/test-backup-restore-roundtrip.sh`. Run it as a normal user, not
root, against a non-production stack to confirm the restore procedure from end to
end before trusting the data.

### 6. Post-incident notes

Record the incident timestamp, affected data range and recovery point.
For managed Postgres, verify new snapshots and file backups. For bundled
Postgres, check the backup service as follows.

- Confirm whether the S3 offsite copy covered the recovery window
  (`docker compose logs backup | grep 'S3 upload complete'`).
- If the backup cycle missed the recovery window, review `BACKUP_SCHEDULE` and
  whether any `ERROR: pg_dump failed` entries appear in the logs for that period.
- Re-enable the backup service once the restored data is verified:
  `docker compose up -d backup`. Unlike `start`, it also recreates the container
  after `--scale backup=0`, and it takes a dump as it starts.

---

## 6. Major PostgreSQL version upgrade (17 → 18)

GeoLens moved its bundled database image from PostgreSQL 17 + PostGIS 3.5 to
PostgreSQL 18 + PostGIS 3.6. **A PG 17 `pgdata` volume cannot be opened by a
PG 18 server** — the `db` container will refuse to start against the old
volume ("database files are incompatible with server"). Plan a maintenance
window; downtime is roughly proportional to database size (dump + restore).

The supported path for the bundled `db` container is **dump → fresh volume →
restore**, using the same shipped tooling as disaster recovery (section 2).
`pg_upgrade` is not practical here because the bundled image ships only one
set of server binaries.

### Bundled Postgres mode (default Compose deployment)

Read the [upgrade notes](UPGRADING.md#notes-by-version) for every release
you'll cross. If `catalog.tenants` has rows, follow the Cloud overlay's
restore runbook. Otherwise [save a recovery set](UPGRADING.md#save-a-recovery-set)
with the matching files and roles. Record the database owner, role
memberships and database privileges, including access for `PUBLIC`, while
you can still check them on PG 17. Keep these records with the recovery set.

Run each step separately and stop if any command fails. If you already
stopped the PG 17 stack after verifying the dump, keep that dump and
recovery set. Resume at step 2 with the old volume intact or at step 3
with a fresh PG 18 volume. Never take the pre-upgrade backup from a new
cluster.

**1. Save and verify a final PG 17 dump.** Keep all writers and the backup
service stopped. A write after the dump starts would be missing from the
restored database. Use a new filename outside backup rotation. A truncated
archive can still list its contents, so read it all before accepting it.
Keep the `DUMP` variable for the restore.

```bash
docker compose stop api worker backup &&
DUMP="./backups/pre-upgrade/pre_pg18_$(date +%Y%m%d_%H%M%S).dump" && (
  umask 077 &&
  set -C &&
  test ! -L ./backups && test ! -L ./backups/pre-upgrade &&
  mkdir -p ./backups/pre-upgrade &&
  test ! -e "$DUMP" && test ! -L "$DUMP" &&
  test ! -e "$DUMP.partial" && test ! -L "$DUMP.partial" &&
  docker compose exec -T db sh -c \
    'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$DUMP.partial" &&
  docker compose exec -T db pg_restore -f /dev/null < "$DUMP.partial" &&
  mv -n "$DUMP.partial" "$DUMP" &&
  test ! -e "$DUMP.partial" && test -f "$DUMP" && test ! -L "$DUMP" &&
  echo "pre-upgrade dump verified: $DUMP"
)
```

**2. Keep the PG 17 volume.** Continue only after the verification message.
Copy the verified dump to private storage outside the installation. Record
the exact GeoLens release, Compose project, database name and volume names.
Save the original Compose files, overrides and `.env` privately. Stop the old
stack with `docker compose down`. Leave all volumes in place.

For the bundled named volume, create a separate `pg18.yml` override.
Replace `example_pg18` with a name unique to this installation. Check
`docker volume ls` to confirm the name is unused.

```yaml
volumes:
  pgdata:
    name: example_pg18
```

Append `:pg18.yml` to the existing `COMPOSE_FILE` list in `.env`. If it
was unset, list the original Compose files first, including any overrides.
Check the effective configuration privately. The target `db` service
must mount the new volume at `/var/lib/postgresql`. The storage and backup
mounts must still point to the original data. If you use a bind mount or
an external volume, arrange fresh storage for PG 18 instead. Keep the new
settings for future starts.

**3. Prepare the new cluster.** Use the target release's files and version
pin in the original Compose project. [Verify the database settings](UPGRADING.md#check-the-upgrade-database)
before running migrations. For prebuilt images, run
`docker compose pull --ignore-buildable` and `docker compose build db`.
For a source build, run `docker compose build` to include the backup image.

Before starting `db`, [check the bind mounts](UPGRADING.md#unreadable-bind-mounts).
The PostgreSQL user must be able to read the configuration and run the
initialization scripts.

Keep the API, workers and backups stopped. A worker on an empty catalog
can delete story images from the existing storage. The backup service
would immediately dump the empty database. Start only the database and
run migrations to create the roles the dump needs.

```bash
docker compose up -d --wait db &&
docker compose run --rm --no-deps migrate
```

**4. Restore the verified PG 17 dump.** Wait for both commands to succeed.
[Check the restore target and helper](#canonical-restore-entry-point).
Set `helpers="$PWD/scripts"` if the installed script supports `--keep-stopped`.
Otherwise [stage the helpers](UPGRADING.md#stage-the-upgrade-helpers) and
use that `helpers` path. In a new shell, set `DUMP` to the `pre_pg18_` file
verified in step 1. Recover any missing roles the dump needs from the
saved set. Check each separate login against the PG 17 records and restore
only the memberships it needs. A separate tile login must be able to
assume `geolens_reader`.

Before running the helper, grant explicit `CONNECT` on the PG 18 database
to each separate login that needs it, including the one configured in
`TILE_DATABASE_URL_OVERRIDE`. See step 2 of
[role reconstruction](#role-reconstruction-after-a-fresh-cluster-restore).
The helper copies the new database's grants and revokes `CONNECT` from
`PUBLIC`.

```bash
"${helpers:?}/restore.sh" --keep-stopped "${DUMP:?}"
```

The restore replaces the database you just migrated with the older schema.
After a successful restore, [reconcile storage](#reconcile-storage-after-restore-or-rollback)
using the files saved with the dump. [Check the restored schema](#check-the-restored-schema)
and apply any pending migrations. Keep writers and backups stopped if any
check fails.

**5. Restart and verify.** Keep public access blocked. Once the files and
schema match, start the stack without workers or backups.

```bash
docker compose --project-directory . up -d --scale backup=0 --scale worker=0
```

Check that you can open a dataset and its files. If you use a separate
tile login, request an uncached vector tile for a known feature through
the API. Confirm that the tile query used that login on PG 18 and the
feature appears. [Check retention rules and queued jobs](#start-the-old-worker-last).
If a check fails, stop the API and leave workers and backups stopped
while you fix the problem or
[roll back](#rollback).

Once the checks pass, start the workers and backups at their configured
scale. A worker can run a queued job even if `--wait` later fails.

```bash
docker compose up -d --wait
docker compose exec -T db sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version()"'
```

Check `/api/health` on the installation's own URL. If `--wait` fails, check
`docker compose ps` and the backup logs. A large first backup can take
longer than the ten-minute health check grace period. Confirm the cycle
finished and the service is healthy before ending maintenance.

### Managed / external Postgres mode

Confirm that your provider supports the upgrade path to PG 18 and offers
compatible versions of `postgis`, `pg_trgm`, `unaccent` and `vector`.
[Verify the external database and file backups](#back-up-an-external-database)
and keep the bundled backup profile inactive. Stop writers and follow
your provider's upgrade procedure. On PG 18, use `\dx` in `psql` to check
that all four extensions are installed in the GeoLens database.
[Verify the database connections](#check-the-recovered-database-connections)
before starting the new GeoLens release and letting `migrate` run.

### Rollback

For bundled Postgres, stop all writers and backups. If any writer ran on
PG 18, save a separate copy of the database and storage and account for
later writes before rolling back. Run `docker compose down` with the PG 18
configuration. Keep both database volumes and the verified PG 17 dump.

Restore the previous release's checkout, Compose files and `.env`. Check the
project name and any shell overrides. For prebuilt images, pin
`GEOLENS_VERSION` to the exact previous release. Rebuild `db` from the PG 17
Dockerfile with `docker compose build db`, or run `docker compose build` for
a source installation.

Check the database name and the storage and backup mounts against your
records. If the PG 17 volume from step 2 is intact, verify that `db` mounts
that volume at `/var/lib/postgresql/data`. Start only the database with
`docker compose up -d --wait db`.

If the original volume is lost or damaged, keep only `db` running on
fresh PG 17 storage. Don't use the old `restore.sh`. It can restart stopped
API and worker containers even after a failed restore. Have the database
operator recover the original roles and memberships, then restore the
verified PG 17 dump with object ownership and grants intact.

The dump doesn't recreate the database itself. Restore its owner and
database grants from the original access records. Check `CONNECT` for
`PUBLIC` and each login, including any separate tile login. Revoke the
default `PUBLIC` access if the original database denied it. Check schema,
table and sequence owners, privileges and default grants, including
`USAGE` on `data` and `SELECT` on its tables for `geolens_reader`.
Test connections and permissions with the original logins, including any
separate runtime, migration, tile or backup login. Keep writers and backups
stopped if you can't establish or verify the original permissions.

For either volume, verify the server version and the previous release's
schema. Restore the matching files and check them against the catalog
before starting the application. If the newer backup service changed
file ownership, [return the backup files to their previous owners](UPGRADING.md#backups-run-without-root)
while the service is stopped. Start backups last. A PG 18 dump can't be
used for this rollback.

Pre-upgrade dumps are timestamped and accumulate in `./backups/pre-upgrade/`;
nothing prunes that directory, deliberately, so a retry can never destroy the
copy an earlier attempt verified. Delete them by hand once the upgrade has
been accepted.

---

## 7. Schema rollback

Rolling the schema back (`alembic downgrade`) is rare — the supported
recovery paths are restore-from-backup (§2/§3) and the upgrade rollback
quick-reference in UPGRADING.md. When you do downgrade, several migrations
refuse by design rather than discard state the re-upgrade cannot rebuild. The
two you are most likely to meet are documented in full below.

### Downgrading past `0030_records_spatial_extent_type` fails when antimeridian-crossing extents exist

Migration 0030 widened `catalog.records.spatial_extent` so a dataset footprint
that crosses the antimeridian (e.g. Fiji) is stored as a two-ring
MULTIPOLYGON instead of a globe-spanning `-180..180` box (the accompanying
CHECK constraint is `chk_records_spatial_extent_type`, allowing POLYGON or
MULTIPOLYGON). Its `downgrade()` **refuses rather than coerces**: if any
record holds a MULTIPOLYGON extent, the downgrade raises and leaves the
column alone. That refusal is data protection, not a broken migration — the
only POLYGON that contains a two-ring seam extent is `-180..180`, which would
silently re-register exactly the globe-spanning extent the migration exists
to eliminate.

Mid-rollback this surfaces as a `RuntimeError` from a failed
`alembic downgrade`, quoting the two statements below. Inspect the affected
records:

```sql
SELECT id, title, ST_AsText(spatial_extent) FROM catalog.records WHERE GeometryType(spatial_extent) = 'MULTIPOLYGON';
```

If proceeding is worth the loss, run the remediation and re-run the
downgrade:

```sql
UPDATE catalog.records SET spatial_extent = ST_Envelope(spatial_extent) WHERE GeometryType(spatial_extent) = 'MULTIPOLYGON';
```

**What is actually lost:** the remediation collapses **every** MULTIPOLYGON
extent, not only seam-crossing ones. Each affected record's extent widens to
its single-ring envelope: for a seam-crossing shape that envelope is the full
`-180..180` longitude span, so Pacific datasets go back to reporting a global
footprint in the catalog, OGC/STAC bboxes, and search-by-extent; a
non-crossing multipart extent loses its part structure and reports the
bounding box around all parts. Both persist until the schema is upgraded
again and the extents recomputed.

### Downgrading past `0029_api_key_hardening` fails when API keys carry expiry or revocation state

Migration 0029 added `api_keys.expires_at` (optional key expiry) and the
`key_epoch` pair that makes an epoch bump revoke previously minted keys. Its
`downgrade()` **refuses** rather than dropping them, because dropping them
fails in the unsafe direction: with no expiry column an already-expired key
resolves as a permanent one, and with no `key_epoch` pair a key revoked by an
epoch bump resolves again. Nothing errors when that happens — the schema is
valid and the deployment is quietly less secure than it looks.

It refuses when any `catalog.api_keys` row has a non-null `expires_at`, or any
`catalog.users` row has `key_epoch > 1`. The error message carries the counts
and the query below. List the keys that would come back live:

```sql
SELECT ak.id, ak.user_id, ak.expires_at, ak.key_epoch, u.key_epoch AS owner_epoch
FROM catalog.api_keys ak
JOIN catalog.users u ON u.id = ak.user_id
WHERE ak.expires_at IS NOT NULL OR ak.key_epoch <> u.key_epoch;
```

Revoking them is almost always what you want, rather than accepting their
resurrection. That, plus clearing the epoch state, lets the downgrade proceed:

```sql
DELETE FROM catalog.api_keys ak USING catalog.users u
WHERE ak.user_id = u.id
  AND (ak.expires_at IS NOT NULL OR ak.key_epoch <> u.key_epoch);
UPDATE catalog.users SET key_epoch = 1;
```

**What is actually lost:** the deleted keys, permanently. Their owners must
mint new ones, which is the correct outcome — an expired or revoked key should
not survive a schema rollback. What you avoid is the alternative, where those
same keys keep working and nobody is told.

Two further migrations refuse on downgrade for the same reason (blocking data
exists that the older schema cannot represent safely): `0010` while GitHub
OAuth providers exist, and `0005` while tenant-scoped data exists. Both print
their own remediation in the error message; neither is auto-coerced.

---

## 8. Audit log retention

GeoLens keeps committed rows in `catalog.audit_logs` indefinitely by default.
Ordinary events use best-effort delivery. Each sink gets its own savepoint.
A rejected primary insert can leave a successful operation without a row.
A failed extension can leave the primary row intact. Required events, including
`audit.prune`, share the operation's transaction. If their primary insert
fails, the operation rolls back. Extension delivery remains best effort.

The reference [Prometheus rules](infra/monitoring/alerts.yml) monitor
`geolens_audit_sink_failures_total` on API and worker processes. Route
`GeoLensPrimaryAuditFailed` to the on-call operator. Check logs with
`sink_role=primary` and reconcile the action and resource against committed
data. Route `GeoLensSecondaryAuditFailed` to the extension owner. Check
`sink_role=secondary` and the sink name before repairing or replaying a
delivery. An audit-only commit can fail after the database accepted the
write. For `Audit commit outcome unknown`, check for an existing row or
extension delivery before retrying. GeoLens does not replay these events.

Restrict fallback logs and copies to audit responders. They include actor IDs
and IP addresses even after nested credential fields are redacted. Production
Compose rotates container logs at 50 MB and keeps three files per container.
Collect them in protected storage before rotation if you need a longer record.
Set an explicit retention period and delete expired copies there separately.
The database retention setting has no effect on application logs.

Repeat views by a signed-in user within 15 minutes of their last
`dataset.view` for the same dataset produce no new row or extension event.
In Admin Settings > General, leave **Audit log retention (days)** empty to
keep rows or set `audit_retention_days` to at least 90. The worker runs every
six hours. It deletes expired rows of every action without archiving them,
so export what you need first. The field warns below 365 days.

Each nonempty batch commits a required `audit.prune` row alongside the
deletion. If a later batch fails, earlier batches stay committed. To reconcile
a run, sum the recorded counts for the same tenant and cutoff before those
events themselves age out.

```sql
SELECT tenant_id, details->>'cutoff' AS cutoff,
       sum((details->>'deleted')::bigint) AS deleted
FROM catalog.audit_logs
WHERE action = 'audit.prune'
GROUP BY tenant_id, details->>'cutoff';
```

Community also ships bounded CSV/JSON export
(`GET /admin/audit-logs/export/{format}`, capped at 100,000 rows per request).
For archive-then-delete, or a window the setting cannot express, apply it out
of band with `scripts/audit_retention.sh`. That script stays an operator-run
tool rather than an endpoint: an in-app delete-many endpoint is a new
destructive-write surface that needs access-control, RBAC and rate-limit
review, and a script an operator invokes deliberately is
the smaller, auditable surface for a table whose entire purpose is being an
audit trail.

### Deciding on a window

The setting is off by default; pick a retention period your compliance posture
requires (90/365 days are common). Whatever you pick, keep two things in
mind:
- `dataset.download_cog`, `feature.*`, and `dataset.view` rows are usually the
  bulk of the table on an active instance — high-frequency, low-value-per-row
  events. A shorter window for those and a longer one for account/security
  events (`user.login.*`, `user.logout`, `user.change_password`,
  `oauth_provider.*`) is a reasonable split if your regulatory requirement
  distinguishes between them. The script below has no per-action filter — it
  applies one window to every action — so a split like that still has to be
  done by hand.
- The export endpoint is the archive step. Deleting rows you have not
  exported is not "retention", it's data loss — always export the window you
  are about to delete first.

### Archive-then-delete by age

`scripts/audit_retention.sh` performs the whole procedure: it exports the
window through the API, verifies the archive, and only then deletes exactly
the rows it archived. Run it from the repository root.

```bash
export ADMIN_TOKEN=<an admin bearer token>

# Single-tenant deployment (see the confirmation note below):
./scripts/audit_retention.sh \
  --api-url https://<your-host>/api \
  --days 90 \
  --archive-dir /var/backups/geolens/audit-archives \
  --confirm-single-tenant "yes, this deployment has no per-tenant host routing"

# Per-tenant host routing: one run per tenant, against that tenant's host.
./scripts/audit_retention.sh \
  --api-url https://<tenant-host>/api \
  --days 90 \
  --archive-dir /var/backups/geolens/audit-archives \
  --tenant-slug <your-tenant-slug>
```

**Give `--archive-dir` a path outside the checkout**, alongside wherever §1
puts your database backups. The archives belong with your backups rather than
your source tree, and keeping them out of the working copy means no later
`git add .` can stage an export of usernames, IP addresses and activity. The
default is `./audit-archives`, which lands in the repository root when you run
the script from there; `.gitignore` covers that directory as a second line of
defence, but the directory you actually want is the one next to your backups.

`--help` lists every flag. The ones worth knowing before the first run:

| Flag | Effect |
| --- | --- |
| `--days N` / `--cutoff TS` | The retention boundary. Exactly one is required; there is no default window. |
| `--tenant-slug SLUG` / `--confirm-single-tenant PHRASE` | The scope. Exactly one is required. |
| `--dry-run` | Export and verify, then stop without deleting. Use it for the first run on any deployment. |
| `--archive-dir DIR` | Where archives land (default `./audit-archives`). Point it outside the checkout. |
| `--db-url URL` | External/managed Postgres (below). |
| `--batch-size N` | Rows per delete statement, default 5000. |
| `--max-rows N` | Rows per export call, default 100000. |
| `--vacuum` | `VACUUM (ANALYZE) catalog.audit_logs` after the delete. |

#### What it verifies before deleting anything

The script exits non-zero and deletes nothing if any of these fails:

- **The export request itself.** curl runs with `--fail`, so an expired token,
  a wrong host, or any 4xx/5xx aborts the run instead of saving the error body
  (e.g. `{"detail":"Not authenticated"}`) as if it were the archive.
- **The archive is a complete JSON array.** A 200 carrying a proxy error page,
  or a truncated stream, fails here rather than reporting a plausible row
  count. JSON is used rather than CSV because a CSV line count is not a row
  count: `resource_name` comes from user-supplied titles, which may contain
  literal newlines that the CSV writer preserves inside a quoted field.
- **The archive holds exactly as many rows as the database counts** for the
  identical window and scope, and no row whose timestamp falls outside that
  window.
- **The archive holds exactly the rows the delete would remove**, compared by
  audit-log id. Size and time range are not enough on their own: the export is
  scoped by the host it is called against, so pairing `--tenant-slug` with the
  wrong tenant's `--api-url` returns that tenant's rows, and if both tenants
  have the same number of rows in the window every other check passes while the
  archive describes the wrong history. If your server predates this check it
  will not send the id at all, and the script stops rather than guessing;
  upgrade the deployment.

The delete then removes only the ids that passed the identity check. An audit
row is stamped when its transaction starts, so a row can commit into the window
after its archive was verified. The script keeps such a row instead of deleting
it unarchived. After the delete it checks the window again. If rows remain, it
lists them and exits non-zero, with the verified rows already deleted and
archived. Run the script again to archive and delete the rest.

Two structural properties sit behind those checks:

- The cutoff is evaluated **once**, in the database, and every later step reuses
  that exact string. Nothing re-evaluates `now() - interval '90 days'`, so the
  count, the export and the delete cannot drift apart over the minutes a large
  run takes.
- Both window bounds are inclusive everywhere (`created_at >= date_from AND
  created_at <= date_to`), matching the export endpoint's own filters. There is
  no way to ask that endpoint for an exclusive bound, and a delete using `<`
  against an export using `<=` can discard a row that was never archived.

Archive filenames carry the scope, a UTC timestamp and the pid, and the script
refuses to write over a file that already exists — two tenants archived on the
same day, or the same tenant archived twice, cannot truncate each other's only
copy.

An archive is a verbatim dump of usernames, IP addresses and activity for the
whole window, so the script runs under `umask 077`: archives are created 0600
and an archive directory it creates is 0700. Under the usual 022 they would be
world-readable by every local account on the host. A directory that already
exists keeps whatever permissions you gave it, so check that one yourself.

Windows holding more than `--max-rows` rows are split automatically. Narrowing
`date_to` by hand does not work: the endpoint always returns the *newest* rows
in a range, so repeating the same call returns the same slice forever.
Consecutive sub-windows share their boundary instant, so a row on a boundary is
archived twice — harmless, and much safer than offsetting a bound by an epsilon,
which would drop that row from every export instead.

Timestamps are not unique, so a split can land in the middle of a group of rows
sharing one instant. When that happens the script backs off to the last distinct
timestamp before the group and exports what precedes it, rather than treating
the window as unsplittable. The only case it genuinely cannot split is a *single
instant* holding more rows than `--max-rows`, because no choice of bounds makes
that window exportable; the run stops and names the timestamp. Raise
`--max-rows` (up to 100000) or archive that instant by hand.

If you want a CSV copy for human review, export it separately *after* a run has
completed; never use CSV as the verification input.

#### Choosing a scope

**The script does not detect your deployment's tenancy mode, and neither
should you infer it.** An empty tenant slug is not evidence of a single-tenant
deployment; a mistyped slug or a failed lookup is exactly what turns into an
unscoped, cross-tenant delete. So the two scopes are separate flags with no
fallback between them, and `--tenant-slug` aborts if the slug resolves to
nothing.

`--confirm-single-tenant` takes the phrase verbatim:

```
yes, this deployment has no per-tenant host routing
```

An earlier revision of this procedure read `GEOLENS_TENANCY_MODE` from `.env`
instead. That value can be absent, injected by an orchestrator rather than
persisted to a file, or simply not read from wherever the running deployment
gets its configuration — any config-derived signal here can be missing, stale,
or wrong in a way a shell script cannot detect. The phrase has to be typed by
an operator who has personally confirmed it.

Running the unscoped mode on a deployment that *does* have per-tenant host
routing is the worst outcome available here, and the reason is the export, not
the delete: the export is always scoped to whichever tenant's host you call it
against, so an unscoped delete removes every other tenant's audit history that
the export never captured — permanent loss with no archive.

#### Connecting to the database

By default the script talks to the bundled `db` container through
`docker compose exec`, reading `POSTGRES_USER` / `POSTGRES_DB` from `.env` like
the other scripts here. On a managed or external Postgres (§3) there is no `db`
container, so use either:

```bash
# The whole URL in the environment, password included:
export GEOLENS_RETENTION_DB_URL="postgresql://user:pw@host:5432/geolens"
./scripts/audit_retention.sh ...

# ...or a password-free URL on the command line, with the password in the
# environment beside it:
export PGPASSWORD=...
./scripts/audit_retention.sh --db-url "postgresql://user@host:5432/geolens" ...

# ...or the standard libpq environment variables (setting PGHOST or PGSERVICE
# is what selects this mode):
export PGHOST=... PGPORT=5432 PGUSER=... PGDATABASE=geolens PGPASSWORD=...
./scripts/audit_retention.sh ...
```

**`--db-url` will not accept a password, and refuses rather than warning.**
Command lines are world-readable on most systems (`ps`,
`/proc/<pid>/cmdline`), so anything typed there is visible to every local
account for as long as the process runs — and this script runs for the whole
retention pass, longer than any command it spawns. Nothing can retract it
afterwards, so the password has to arrive by another route. The two above both
work; the error message names them if you forget.

That covers both places a libpq URL can carry one: `user:password@` and a
`?password=` query parameter. Supplying it in both is refused as well, because
libpq silently resolves that in favour of the query parameter and ignores the
other — so changing the wrong half would connect with the credential you
thought you had replaced.

Secrets in the command lines the script *does* control are handled for you: a
password from `GEOLENS_RETENTION_DB_URL` is moved into the environment before
`psql` is invoked, and the admin bearer token reaches `curl` through a `0600`
header file instead of `-H`.

A password inside either URL must be percent-encoded, as libpq requires
(`p@ss/word` becomes `p%40ss%2Fword`). The script decodes it before handing it
over; if the encoding is malformed it stops and tells you to use `PGPASSWORD`
instead, rather than guessing and connecting with a mangled password.

A SQLAlchemy driver suffix is stripped for you: `postgresql+asyncpg://` and
`postgresql+psycopg://` both become `postgresql://`, which is what libpq's URI
parser accepts.

Whichever credential you use must be able to see and modify rows across every
tenant — **not** the app's least-privilege runtime login. `catalog.audit_logs`
carries the `tenant_isolation` row-level security policy (migration 0022), and a
session without `BYPASSRLS` reads zero rows through it, so that credential would
count nothing, delete nothing, and report success. Use the same
privileged/migrator-class credential §2 calls out for schema changes, not the
steady-state `DATABASE_URL_OVERRIDE` your deployment authenticates with day to
day. Boot already refuses to start `GEOLENS_TENANCY_MODE=multi_tenant` with a
runtime role that *can* bypass RLS (`backend/app/core/db/rls.py`), by design, so
the two credentials really are different accounts.

The script enforces this per query rather than trusting you to get it right:
every statement it runs is preceded by `SET row_security = off`, which is a
no-op for a session that can bypass RLS and an error — "query would be affected
by row-level security policy" — for one that cannot. The run stops there. A
connectivity check could not have caught it, because `SELECT ... LIMIT 0`
succeeds for a login RLS reduces to nothing, which is exactly why the wrong
credential used to look like an empty retention window.

The export goes through the API, not a direct database connection, so this
choice does not affect it.

#### Scheduling and running cost

Run it from a low-traffic maintenance window. The table's only DELETE-supporting
index is `ix_catalog_audit_logs_created_action_resource`
(`created_at DESC, action, resource_type`), so an unbounded delete on a
multi-million-row table can hold locks and bloat the table; the script batches
at `--batch-size` rows per statement for that reason. Pass `--vacuum` if the run
removed a large fraction of the table — routine autovacuum handles smaller,
regular prunes on its own.

Requires `curl` and `jq` on the machine you run it from. Beyond that it depends
on how you connect: the bundled path needs `docker` and nothing else, because it
runs `psql` *inside* the db container, while the `--db-url`,
`GEOLENS_RETENTION_DB_URL` and `PG*` paths need a `psql` client on the host. A
Docker-only self-host does not need one installed.

**What is actually lost:** the deleted rows, permanently, including the
ability to answer "who did X on day Y" for anything older than the window.
That is the intended tradeoff of retention; keep the exported archive (offsite,
per §1's guidance on the primary backup) if you need to answer that question
later without re-enabling unbounded storage in the live table.

---

## 9. Uploaded source-file retention

When someone uploads a file, GeoLens keeps the uploaded bytes only as long as it
needs them to build the dataset. This section says what survives the ingest, so
you are not surprised later by what a restore does and does not contain.

### What is deleted, and when

| Upload | Where the data ends up | The uploaded file |
| --- | --- | --- |
| Vector (Shapefile, GPKG, GeoJSON, CSV, …) | PostGIS table | **Archived to `originals/`**, and the staging copy deleted once the archive is written |
| Vector replace (re-upload onto an existing vector dataset) | The dataset's table is swapped for the new one | **Archived to `originals/`**, and the staging copy deleted once the archive is written |
| Raster (GeoTIFF) | A Cloud-Optimized GeoTIFF in object storage | Deleted after a **lossless** conversion; archived to `originals/` otherwise |
| Raster replace (re-upload onto an existing raster dataset) | The dataset's COG is swapped for the new one | Deleted after a **lossless** conversion; archived to `originals/` otherwise |

Vector uploads are archived rather than discarded. After a vector import or
re-upload publishes, the file is copied to `originals/<dataset-id>/`, under a
name that starts with an import job's ID and ends with the uploaded filename.
The staging copy is removed only after the archive is written. If the copy
fails, the ingest still succeeds, because the data is already in PostGIS.
GeoLens then keeps the staging copy and retries the archive; [When a vector
archive fails](#when-a-vector-archive-fails) below covers the schedule and what
to do.

A raster dataset **is** its COG. When the conversion is lossless the converted
asset carries everything the upload did, and every re-processing case an
operator actually has — different overview levels, different compression,
different internal tiling — starts from the COG just as well as from the
original. Keeping a second copy of every raster ever uploaded bought nothing and
cost object storage forever, so in that case it is no longer kept
([ADR-002](.github/ADR-002.md) Decision 7).

### When the conversion is lossy, the upload is kept

One thing about a conversion can make the COG an unfaithful copy, and it causes
the upload to be kept.

**Compression.** The import form lets the uploader choose. Four options are
lossless — **DEFLATE** (the default), **LZW**, **ZSTD**, **LERC** — and two
discard image detail to save space: **JPEG** and **WEBP**.

LERC is lossless here because GeoLens never sets an error bound on it. LERC can
be tuned to throw away precision, but that is the GDAL creation option
`MAX_Z_ERROR`, its default is zero, and the conversion pipeline does not pass
it. So a LERC upload keeps its exact sample values and is treated like any other
lossless conversion.

Under a lossy codec the uploaded file is the only copy of the original samples
that will ever exist, so GeoLens keeps it.

**A CRS override is not lossy** (a behavior change).
Supplying an EPSG code at import time *assigns* that CRS: it relabels the raster
where it already sits and leaves every pixel value and every corner coordinate
alone. Only the meaning of those coordinates changes, which is the point — you
reach for the override when the file's own CRS is missing or wrong. So an
override under a lossless codec still deletes the upload, and it is safe to:
the COG holds your samples exactly, and a mistaken override is corrected by
assigning a different code over the same untouched pixels.

Earlier versions reprojected instead, which resampled every pixel onto a new
grid, and therefore kept the upload. If you are looking for a retained original
from one of those ingests, it is still where it always was.

### Where the kept original lives, and for how long

It is copied to `originals/<dataset-id>/<hash>` — the same place vector ingests
archive their sources. On an object-storage install that is a prefix in your
bucket; on a local install it is `originals/` inside the `upload_staging`
volume. One location, both shapes.

The `<hash>` is the first 32 characters of the uploaded file's SHA-256, and it
is the whole name: **no filename, no extension**. The object is identified by
its content and nothing else, so the same bytes are the same object however they
were named — upload `survey.tif` and `survey-final.tif` with identical content
and you get one stored copy, not two. That also means two uploads sharing a
filename cannot overwrite each other, which matters because a replacement is
archived before its swap commits: if the swap then fails, the dataset keeps
serving the previous raster, whose original must still be sitting there
untouched.

**To find out what a stored original was called**, read the dataset's asset
table rather than the object name — each kept original has a row whose
description is the filename it was uploaded under. Listing the `originals/`
prefix shows hashes by design; the names live where they cannot affect which
object is which.

That location is deliberate. The copy is **not** left under `staging/`, because
staging is for transient files and the retention purge is entitled to clean it:
the purge keeps only each dataset's most recent completed job, so a kept
original would have been deleted the next time that dataset was ingested or
replaced. Under `originals/` no purge touches it.

Its lifetime is therefore tied to the dataset, not to a job:

| Event | What happens to the kept original |
| --- | --- |
| The dataset is replaced again with a lossy conversion | The new original is kept alongside it. Every upload with distinct content persists, whatever it is called; re-uploading a byte-identical file rewrites the same object rather than adding a second copy. |
| The dataset is replaced with a **lossless** conversion | Nothing new is kept. Earlier originals stay — they are still the only copy of what those uploads contained. |
| The dataset is **deleted** | Removed with it. Deleting a raster dataset clears the whole `originals/<dataset-id>/` prefix, and the periodic sweep deletes one a late archive write left behind. |
| The `ingest_jobs` retention window passes | Nothing. This copy is not a job artifact. |

**It counts against the owner's storage quota.** Every kept original gets its
own row in the dataset's asset table, so `MAX_STORAGE_BYTES_PER_USER` sees
those bytes and a lossy replacement is admitted only if the COG *and* the
original fit. That includes superseded originals: the cap exists to bound your
storage by policy, so nothing that persists is left uncounted. Re-uploading a
byte-identical file does not double-count — it is the same object and the same
row.

Those rows are internal. They are not published as downloadable assets in
search or STAC responses, because the original is the higher-fidelity copy the
conversion deliberately replaced.

**If the archive cannot be written, the ingest fails.** A durable copy of the
original is a precondition of a lossy conversion, not a nice-to-have: the
conversion's success is what licenses deleting the uploaded file, so if the
detail the COG cannot carry is not yet safely stored, GeoLens refuses to
publish. The dataset keeps whatever it was serving, the uploaded file is
retained with the failed job, and the job's error says so. Retry once object
storage is healthy. That retention is the FAILED-job window —
`INGEST_JOBS_RETENTION_DAYS`, default 30 — not the permanent one, so do not
leave a failed lossy ingest sitting for a month before retrying it.

> **If you delete an original object by hand, its row stays.** There is no
> reconciliation between storage and the asset table, so the owner's usage will
> overstate by the size of whatever you removed until the dataset itself is
> deleted (which clears both). If you need the quota back immediately, delete
> the dataset rather than the object — or accept the overstatement until then.

The practical consequences:

- Expect storage for lossily-converted rasters to hold roughly the COG plus the
  original, not the COG alone. If storage growth surprises you, list the
  `originals/` prefix — that is usually where it is.
- Those originals are safe to delete yourself if you accept losing the only
  faithful copy. Nothing in GeoLens reads them; they exist so the choice stays
  yours.
- The sweep treats an `originals/<uuid>/` prefix with no dataset in this
  database as left over once its newest object is a day old, and deletes it
  unless a job can still write it. Don't point two installs at one bucket or
  storage directory, and expect a database restore to an earlier point to lose
  the originals of the datasets it discarded. On a versioned bucket those leave
  a delete marker the restore steps above can undo.
- If you want the smaller footprint and do not need the original, ingest with a
  lossless compression and no CRS override, and accept the larger COG.

Provenance is still recorded: the dataset's `source_filename` and the
`file_hash` in `origin_ref` identify exactly which bytes were ingested. What is
gone is the ability to hand those bytes back.

> **If your workflow depends on re-downloading the file a user uploaded,
> archive it before it reaches GeoLens.** GeoLens is a catalog, not an archive
> of submissions, and the download endpoints serve the COG, not the original.

### The other case where the original is kept

If COG conversion **fails**, the uploaded file is retained. At that point it is
the only copy in the system and it is what you need to diagnose the failure —
open it with `gdalinfo`, check the driver, check the CRS.

That retention is bounded, not permanent. The failed `ingest_jobs` row and its
staged file are removed by the periodic purge once the row is older than
`INGEST_JOBS_RETENTION_DAYS` (default 30; `0` disables the purge and keeps
everything). So the practical rule is: **you have the retention window to
retrieve a failed upload's source file, and after that it is gone.**

Failed uploads are visible on the admin Jobs page with their error message.
The files themselves live under `staging/<job-id>/` — in the `upload_staging`
volume on local storage, or under that prefix in your bucket on S3/MinIO.

### When a vector archive fails

When a new vector dataset publishes, GeoLens sets `archive_pending`.
Once the worker copies the original to storage, it can clear that flag
and remove the staged upload. Workspace exports still omit the original
until GeoLens confirms the copy and clears `publish_followups.archive_key`.

If the copy fails, GeoLens records `archive_failed` and an `archive_error`
message. In **Admin > Jobs**, expand the import job. **User Metadata**
shows `archive_failed`, `archive_review` if GeoLens stopped retrying (below)
and `archive_released` if an administrator released the upload. The query
below lists held jobs and shows `archive_error`. The Jobs page shows
neither `archive_pending` nor `archive_error`.

While `archive_pending` or `archive_failed` is set and the dataset still exists:

- the retention purge keeps the job, however old it is;
- the retention purge, the object-storage staging reconciliation and the local
  staging sweep all keep the file the job's `file_path` names.

**Retry schedule.** The stale-job sweep retries the archive. The API runs that
sweep every five minutes, and it also runs when a worker starts and when an
administrator calls `POST /api/jobs/cleanup/stale/`. The first retry is due
five minutes after a failed attempt. The delay then doubles (10, 20, 40, 80 and
160 minutes) until it reaches four hours, and from then on the archive is
retried every four hours. There is no attempt limit while the upload is there
to archive.

**An upload that has gone missing.** GeoLens keeps retrying for a day after an
attempt first finds the upload gone, so an upload that comes back in that time
is archived by the next attempt. When it is still gone after a day, the job
leaves the retry schedule and gets a review reason, described below:
`original_missing`, or `archive_unverified` when an object exists at the
archive key. An administrator can then retry or release it. An upload outside
the staging directory, which GeoLens never archives, gets `archive_unknown` the
same way.

Only a definite "not found" counts. A storage error, a refused permission, a
bucket that doesn't exist or a staging directory that isn't there leaves the
archive owed. An attempt that gets no answer doesn't restart the day; one that
finds the upload does. An empty staging directory, as an unmounted volume leaves, and
a wrong bucket that does exist still make every upload look missing, so check
both when a job stays owed. Until a job is up for review it can't be released,
and a release answers `archive_owed`.

A copy that runs while the upload is still being written, for example while
you copy a file back into place, is not taken for the archive: when the
file's size or modification time changes during the copy, the attempt fails
with `The staged upload changed while it was archived.`, the copy it wrote
is deleted, and the next attempt copies the file again, even when that
delete failed. A copy that starts after a partial file stopped growing
can't be caught this way, so put files back as described under Recovering.

Each retry first compares any object already at the archive key with the
staged upload. An object of the same size counts as the archive and nothing is
copied again; an object of any other size is replaced by a fresh copy. When the
staged upload can't be read, an existing object counts only if no attempt has
failed, because on a local install a copy that failed in an earlier version
could leave a truncated object behind. Once the archive is confirmed, the flags
come off and the staged upload is released: the follow-up deletes it, or the
retention purge and the staging sweeps do once no job still needs it, as with
one layer of a multi-layer upload.

Two more cases end another way:

- If the dataset was deleted, no archive is owed any more, because deleting a
  vector dataset clears its `originals/<dataset-id>/` prefix. The job stops
  holding its upload, a pending retry removes the flags, and the job ages out
  with retention like any other.
- If the job names no staged upload, nothing can be archived, and a missing
  path is not proof that the original was archived either. An archive in
  storage confirms the job only if no attempt has failed. Otherwise the job
  keeps its flags, leaves the retry schedule and gets a review reason,
  described below: `original_missing`, or `archive_unverified` when an object
  exists but an attempt had failed. If storage can't answer, the job stays on
  the retry schedule.

**Jobs flagged by earlier versions.** Earlier versions recorded
`archive_failed` without recording that the archive was still owed, so nothing
retried those jobs and retention kept their uploads indefinitely. Each sweep now
looks for complete jobs that ended more than a day ago and have a live dataset,
an archive flag, no recorded follow-ups and no review reason, and settles each
one:

- If the staged upload is a local file in the staging directory whose name
  starts with the job's ID (or, for a layer of a multi-layer upload, its parent
  job's ID), the archive key is `originals/<dataset-id>/<that file name>`, a
  name no other upload to that dataset uses. When the file is still there, the
  archive is owed again and follows the retry schedule above, which replaces a
  truncated object at the key. When only an archive exists at the key, it is
  owed again and confirmed if the job's archive never failed.
- Otherwise the job keeps its flags and its upload. GeoLens writes the reason
  to `archive_review` in the job's metadata, where the admin Jobs page shows
  it, and logs `archive_needs_review` once with the job ID, the dataset ID and
  the reason. GeoLens doesn't check the job again; an administrator retries
  or releases it, as described under Recovering.
  - `archive_unknown`: the job doesn't show where its original belongs. Every
    upload staged in object storage lands here: most earlier imports from
    object storage named the archive after a temporary download that no job
    records, and a job doesn't show which naming it used. So does a job from
    before jobs recorded an attempt ID, and one whose archive key storage
    would refuse, such as a file name containing `..`.
  - `original_missing`: the archive key is known, but neither the staged
    upload nor the archive exists. A job that names no staged upload gets this
    reason too.
  - `archive_unverified`: an object exists at the archive key, but the staged
    upload is gone and an earlier archive attempt failed, so GeoLens can't tell
    whether the object is complete. Compare it with any copy you hold before
    relying on it.
- If storage can't answer, the job is left for a later sweep. A staging
  directory GeoLens can't read counts as not answering. A volume that isn't
  mounted at all looks like an empty directory, so a missing mount marks jobs
  `original_missing`: check the mount before acting on that reason.

To list the jobs still holding an upload:

```bash
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT id, dataset_id, completed_at, file_path,
       user_metadata->>'archive_review' AS review,
       user_metadata->>'archive_error' AS archive_error,
       user_metadata->'publish_followups'->>'next_attempt_at' AS next_attempt_at
FROM catalog.ingest_jobs
WHERE status = 'complete'
  AND dataset_id IS NOT NULL
  AND (user_metadata->>'archive_failed' IS NOT NULL
       OR user_metadata->>'archive_pending' IS NOT NULL)
ORDER BY completed_at;
SQL
```

#### Recovering

1. Read `archive_error` from the query above for the cause, such as a storage
   credential or a full disk, and fix that first. Jobs on the retry schedule
   then archive and release themselves on their next due retry. An
   administrator's `POST /api/jobs/cleanup/stale/`, which also runs the rest of
   the stale-job cleanup, runs retries that are already due. It does not bring
   a later one forward, so a job on the four-hour interval can wait up to four
   hours.
2. Don't delete a held job's staged upload by hand. Until its archive exists it
   may be the only copy of what the user uploaded.
3. A job with an `archive_review` reason is held, with its upload, until an
   administrator acts on it. GeoLens does not retry or release it by itself.
   Open **Admin > Jobs**, expand the job's row and use **Retry archive** or
   **Release upload**, described below. To keep the original somewhere safe
   first, copy the file its `file_path` names: in the `upload_staging` volume
   on local storage, or that key in your bucket on object storage. Deleting
   the dataset also ends the hold, together with the dataset's data.
4. To put an original back for a retry, copy it into the staging directory
   under another name first, then rename it to the name `file_path` records.
   A rename within one volume is atomic, so the sweep and a retry never see a
   partial file under the recorded name.

#### Retrying or releasing a held job

Both actions need the `manage_users` permission (administrators by default)
and write access to the job's dataset. The dataset's owner can't take them,
because the hold protects the deployment's copy of the original rather than
the dataset. Both are recorded in the audit log, as `job.archive_retry` and
`job.archive_release`, with the job, the dataset, the review reason and the
uploaded file's name. The API routes are
`POST /api/admin/jobs/<job-id>/archive/retry` and
`POST /api/admin/jobs/<job-id>/archive/release`.

**Retry** applies the sweep's rule again, now. When the upload is back in the
staging directory under the name the job records, or a whole archive is at
its archive key, the archive is owed again and run at once. The job then
answers `archived`, or `owed` if the copy failed, in which case it follows the
retry schedule above and is no longer under review. An upload staged in object
storage can be retried the same way, once its key is back, when the job was
marked because that upload went missing. Otherwise nothing changes
and the job stays held with its reason. So the way out of `original_missing`
or `archive_unverified` is to put the original back at the job's `file_path`,
as step 4 above describes, and retry. The copy runs inside the request, so a
large file can outlast a proxy's timeout: the page then says the copy may
still be running, and the job's row shows the outcome once it finishes.

**Release** accepts that the original may be lost. The administrator types the
dataset's exact title. GeoLens then checks storage again:

- If a whole archive is at the job's archive key, it confirms the archive
  instead of releasing anything.
- If the upload is back where the job records it, so that a retry could
  archive it, the release is refused (`original_readable`). Retry instead.
- If the upload can be read but no retry can archive it (`archive_unknown`,
  for example an upload staged in object storage), the release is refused
  with `upload_readable`. The answer lists every readable copy (the local
  path, the staging key, the presigned upload the job owns), says for each
  whether the cleanup sweeps delete it, and carries a `token`. The dialog
  shows the list and asks for the title again, with a **Release and delete
  upload** button; through the API, send the token back as
  `"readable_upload_token"`. If any listed file changed in the meantime, the
  release is refused again with the current list. The token compares each
  file's size and modification time, so a replacement of the same size that
  keeps the old modification time passes it. Copy the upload first if
  you need it.
- If the staging directory or storage can't say whether a file is there,
  nothing changes (`archive_storage_unavailable`). Only an answer that the
  file doesn't exist counts as missing.

Before releasing an `original_missing` job, check that the upload staging
volume is mounted and readable. A volume that isn't mounted looks empty, so
GeoLens can't tell it from a missing file, and once released the file is
deleted when the volume comes back.

On S3, a missing bucket also answers "not found", so a wrong bucket name
makes every upload and archive look missing: check the bucket before
releasing. A bucket policy that doesn't grant `s3:ListBucket` answers 403
for a missing key instead of 404; GeoLens then reads every missing upload as
storage not answering, so those jobs can't be released until the policy
allows listing.

A release removes the job's archive flags and review reason, records
`archive_released` with the reason and whether the upload could still be
read, and changes nothing else about the dataset. Repeating it answers the
same. The request itself deletes nothing. From then on nothing keeps the
upload for this job, so:

- the local staging sweep, part of the five-minute stale-job sweep, deletes a
  local upload in the staging directory whose name starts with a job ID once
  the job ended more than `STAGING_ORPHAN_MIN_AGE_SECONDS` ago (default a day)
  and no other job still needs the file;
- the object-storage staging reconciliation in the same sweep deletes a
  `staging/` upload on the same terms;
- the presigned upload a job naming no upload owns is deleted by the job's
  owed upload delete at its next due retry (at most four hours away), or by
  the post-expiry sweep;
- the retention purge deletes the job after `INGEST_JOBS_RETENTION_DAYS`,
  unless it is its dataset's newest complete job, and deletes the job's staged
  upload with it.

Nothing under `originals/<dataset-id>/` is deleted, including an
`archive_unverified` object; it stays until the dataset is deleted. An upload
outside the staging directory is never deleted by these sweeps.

### Interaction with backups

§1's `staging-<timestamp>.tar.gz` archives the `upload_staging` volume. What
that does and does not recover depends on which case put the file there.

| Case | In the staging tar? |
| --- | --- |
| Failed upload, still inside the retention window | Yes |
| **Vector original, local storage** | **Yes** — archived under `originals/` in that volume |
| Vector original, object-storage install | No — in your bucket under `originals/` |
| Staged upload of a vector archive not yet confirmed, local storage | Yes, still in that volume |
| Staged upload of a vector archive not yet confirmed, object-storage install | No, it is in your bucket under `staging/<job-id>/` |
| **Retained original from a lossy ingest, local storage** | **Yes** — it lives under `originals/` inside that same volume |
| Retained original, object-storage install | No — it is in your bucket under `originals/`, covered by whatever backs up the bucket, not by this tar |
| Successfully ingested original from a **lossless** conversion | No — deleted before the backup ran |

The last row is the only one that is genuinely unrecoverable, and it is the
case where the COG carries the same samples anyway. Retained originals are
recoverable on a local install, so if you are restoring one and need the
pre-conversion files back, extract the staging archive as §2 describes and the
`originals/` tree comes with it.

---

## 10. Routine version upgrade: outage and rollback

[UPGRADING.md](UPGRADING.md) has the command. When an upgrade fails, check
which step `scripts/upgrade.sh` reached before restarting services.

For external Postgres, [check the backup profile](#back-up-an-external-database)
before any retry or restart, including after a successful migration.
Ignore any prompt to restart `backup`.

### What stops, and for how long

The outage starts when you stop `api` and `worker` to
[save a recovery set](UPGRADING.md#save-a-recovery-set). The instance answers
no API traffic until the new API is ready. Keep all writers stopped through
the copies and preparation. The helper stops both services again before the
database dump and starts them on the new version at the end.

That outage is deliberate. Data migrations backfill and rewrite existing rows,
and a one-shot backfill that runs while the previous release is still accepting
writes silently misses every row written behind it. Alembic will not re-run the
revision, so nothing repairs those rows later. Stopping the writers is
also what makes the pre-upgrade dump a snapshot with no lost writes: `pg_dump`
does not block writers, so anything acknowledged while it runs would be missing
from the file you would restore from.

The other services behave as follows:

| Service | During the outage |
| --- | --- |
| `db` | Up for the dump and the migrations. The script recreates it in between if its image or mounted files changed. |
| `valkey` | Up until the final start, which recreates it if its image changed. |
| `backup` | Stopped, if you [saved a recovery set](UPGRADING.md#save-a-recovery-set) first. The final start brings it back for bundled Postgres. |
| `frontend` | Up, still serving the previous release's UI shell. |
| `titiler` | Up, but it is only reachable through `api`, so raster tiles stop with it. |

In practice, a browser pointed at the instance still loads the page, and every
request behind that page fails until the new `api` is healthy.

Allow time for the following steps:

- Include the recovery copies and verification, helper preparation and release
  file sync. On a slow link, the image downloads and any database image build
  can take most of the window.
- The **bundled database dump** is a `pg_dump -Fc` of the whole
  database followed by a full read-back verification, so it takes longer than a
  plain `pg_dump`. If you need a number before announcing a maintenance window,
  time a `pg_dump -Fc` against a quiet instance and roughly double it.
- **Migrations** are usually seconds. A release that backfills a large table is
  the exception, and the release notes call those out.
- The **container swap** plus the health gate is seconds to a couple of minutes.

### What it does when it fails

| Failure | State it leaves behind |
| --- | --- |
| Release-file sync, image pull or database image build | The helper hasn't reached its restart handler. Writers you stopped for the recovery set stay down, even if the helper says it stopped nothing. This attempt ran no migrations and left the version pin unchanged. |
| Cannot stop the writers, read the source revision, verify the dump or recreate the database container | On a first attempt the script tries to restart the previous release and checks both writers for readiness. On a retry it leaves them stopped. If the stop failed, check their actual status. The script never restarts `backup` here. |
| Interrupted before the migration, for example with Ctrl-C during the dump | If you interrupt the first dump, the script tries to restart the previous release and checks both writers for readiness. This can take a few minutes. On a retry or once it has saved `rollback.txt`, the script leaves the writers stopped. It never restarts `backup` here. Ignore an incomplete dump. Keep the original dump named in the record. |
| Docker loses the migration result | The old pin stays in place. Both writers stay stopped. The lock blocks another run. Follow the printed checks in the original Compose project before clearing it. |
| Migration exits non-zero | Leaves both writers stopped, keeps the old pin and prints the rollback instructions. |
| Full stack startup fails or loses contact with Docker | The new pin and lock stay in place. Compose may have run `migrate` again or started writers. Check the latest migration and both writers before clearing the lock. |
| New version starts but never becomes healthy | Leaves the new containers and rollback record in place and prints the rollback instructions. Once `compose up -d` succeeds, a failed readiness check normally releases the lock. |

For the first three failures, [check whether any attempt ran a migration](#if-the-script-itself-dies-mid-way).
If one did or you aren't sure, keep the writers and `backup` stopped and follow
the recovery steps below.

If no attempt ran a migration, check whether any writer resumed. A failed
first dump can restart both writers even if you stopped them yourself.
For either database, if any writer resumed, stop all writers and
[save a fresh recovery set](UPGRADING.md#save-a-recovery-set) before retrying.
A new dump alone can refer to uploads missing from the earlier staging copy.
To put the upgrade off instead, [start any stopped writers](#if-the-script-itself-dies-mid-way)
on the previous release and [resume backups](#resume-backups-without-upgrading).

The script moves the `GEOLENS_VERSION` pin in `.env` only after Docker confirms
a successful migration. The old pin alone tells you nothing about the schema.
For example, on an upgrade from 1.35, migration 0110 can commit revision 0109
before 0113 refuses a duplicate username. The 1.35 images know only revisions
through 0108. Starting them on that database can put the API in a restart loop.

### Check the rollback record against the database

Before retrying, restoring or restarting writers, compare
`backups/pre-upgrade/rollback.txt` with the database that `migrate` and the
API actually used. Check the [database settings](UPGRADING.md#check-the-upgrade-database)
from that attempt. When the helper detects an external database, it records
`revision=external` and leaves `dump=` empty.

If the record disagrees, don't retry. Leave the record and all backups in
place. Keep writers stopped while the database operator verifies which databases
changed and the pre-upgrade recovery point for each. If Compose migrated an
external database but the record names a bundled dump, **do not run the
printed `restore.sh` command**. To [roll back](#roll-back), use the provider's
recovery point for the external database. Correct the settings before
another upgrade.

### If the script itself dies mid-way

The installer and upgrade helper share the lock at
`backups/pre-upgrade/in-progress`. If either leaves it behind, check the
original terminal and confirm that no installer, upgrade helper or Compose
command is still running for this directory. An installer started through a
pipe can appear as just `sh`.

For a prebuilt upgrade, run these checks from the install directory. Keep the same
[staged helpers](UPGRADING.md#stage-the-upgrade-helpers) throughout recovery.
Read `project=` in `backups/pre-upgrade/rollback.txt` and export that exact
`COMPOSE_PROJECT_NAME`. If the record is missing, identify the project from
the upgrade log or the containers' `com.docker.compose.project` labels.
Use `unset COMPOSE_PROJECT_NAME` only if the installation's default selects
the original project. Keep the upgrade's database overrides while checking
that attempt. If you've already restored an external database, keep writers
stopped and [check the recovered database connections](#check-the-recovered-database-connections)
before resuming the rollback. The commands below use the full `COMPOSE_FILE`
list from `.env`.

```bash
unset COMPOSE_FILE GEOLENS_VERSION
docker compose --project-directory . ps -a migrate api worker
docker compose --project-directory . images api worker
grep '^GEOLENS_VERSION=' .env
docker compose --project-directory . logs --tail 50 migrate
```

For either script, check the containers in the original Compose project.
Wait while `migrate` is running or `api` shows `health: starting`. A restarting
API can run migrations on each start. In that case, keep the lock unless
`migrate` exited with status 0 on this attempt and used the same database as
the API.

A first install may have stopped before creating any containers. Otherwise,
if the migration container is missing, ask the database operator to confirm
that the migration has ended. An unchanged revision cannot rule out a live
transaction.

If the attempt left a record, [check it against the database](#check-the-rollback-record-against-the-database).
Once those checks pass, run `rmdir backups/pre-upgrade/in-progress` from the
install directory if the lock remains. Leave `rollback.txt` and the original
backup in place. For a first install, [check for a partially initialized
database](UPGRADING.md#unreadable-bind-mounts) before retrying. For an
upgrade, keep the writers stopped until you know which recovery step applies.

**The migration never ran on any attempt.** Confirm the original schema is
intact. Find the exact source release in the record's `source=` field. If
there is no record, check every stopped API replica in the original project.
A one-off `docker compose run` container can use a different image. Read the
version only from containers marked `com.docker.compose.oneoff=False`.

```bash
(
  source_release=
  api_ids="$(docker compose --project-directory . ps -aq api)" || exit 1
  for id in $api_ids; do
    oneoff="$(docker inspect --format \
      '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$id")" || exit 1
    [ "$oneoff" != True ] || continue
    [ "$oneoff" = False ] || exit 1
    label="$(docker inspect --format \
      '{{index .Config.Labels "org.opencontainers.image.version"}}' "$id")" || exit 1
    version="${label#v}"
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 1
    [ "${source_release:-$version}" = "$version" ] || exit 1
    source_release="$version"
  done
  [ -n "$source_release" ] && printf '%s\n' "$source_release"
) || { echo 'Cannot establish one source release. Keep both writers stopped.' >&2; false; }
```

Missing or conflicting versions leave the source unknown. Keep both writers
stopped until you know the exact release. Set `GEOLENS_VERSION` in `.env`
to that release and enter the same version below, without a leading `v`.
The API can run migrations at startup, so a floating pin or an exported
target could change the database.
`--no-deps` skips the separate `migrate` service. If the attempt left a
rollback record, [archive it](#archive-the-rollback-record) before you start
the writers.

```bash
unset GEOLENS_VERSION COMPOSE_FILE
if read -r -p 'Exact source version (X.Y.Z) ' source_version &&
   [[ "$source_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  GEOLENS_VERSION="$source_version" docker compose --project-directory . up -d --no-deps api worker
else
  echo 'Keep both writers stopped until you know the exact source version.' >&2
fi
```

Before the next upgrade, stop all writers and
[save a fresh recovery set](UPGRADING.md#save-a-recovery-set) for the database
and storage together.

If you stopped `backup` and are not retrying now,
[resume backups](#resume-backups-without-upgrading) as well.

**The migration failed.** Read the logs. For a bundled database, check which
revisions committed using the database container's environment.

```bash
docker compose --project-directory . exec -T db \
  sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version_num FROM catalog.alembic_version"'
```

If `backups/pre-upgrade/rollback.txt` is missing, don't retry yet. Confirm
which helper ran. For 1.37 and earlier,
[check the schema and any later writes](#if-an-older-script-made-the-failed-attempt).

Keep all writers stopped between attempts. Leave `rollback.txt` in place and
preserve the original [recovery set](UPGRADING.md#save-a-recovery-set) through
every retry. Fix the cause and retry with the same staged helper and exact
target, or [roll back](#roll-back). The original backup lacks anything
written after it, so the helper refuses to retry while the API or worker
may be running. It then asks, on a terminal, whether every writer
has stayed stopped since the failed attempt. It can't check that itself. Count
scheduled worker jobs and other database clients as well as people. Answer
no if you restored the database or any writer ran, even if it has since
stopped. If anything was written, follow
[these steps](#if-anything-was-written-before-you-archived-the-record).
After a rollback, [archive the record](#archive-the-rollback-record) before
starting any writer.

For an external database, keep the original backup. On each retry run
`"${helpers:?}/upgrade.sh" --external-db-backup-taken "${target:?}"`.
For a bundled database, retry with `"${helpers:?}/upgrade.sh" "${target:?}"`.
The helper checks the original dump and writes a separate `_retry_` snapshot.
Even if the revision number did not advance, that snapshot could contain
changes the old version cannot read.

**The migration exited 0.** Confirm the exit belongs to this upgrade.
The full stack startup can launch `migrate` a second time. If that command
failed or was interrupted, check the most recent migration and both writers
before continuing. A matching version pin alone cannot confirm startup.
If the target version is already pinned, the helper refuses to rerun with an
open rollback record.
To finish, set `GEOLENS_VERSION` in `.env` to the exact target and start the
stack in the original project.

```bash
unset GEOLENS_VERSION
docker compose --project-directory . up -d
docker compose --project-directory . ps -a migrate api worker
```

#### Roll back

[Confirm the migration has stopped](#if-the-script-itself-dies-mid-way)
and use the [staged helpers](UPGRADING.md#stage-the-upgrade-helpers).
For external Postgres,
[keep the backup profile inactive](#back-up-an-external-database).
Omit `backup` from `rm` commands and `--scale backup=0` from `up` commands.
Keep `--scale worker=0` until you check the restored jobs and retention rules.
If an older helper left no record, use the
[older helper procedure](#if-an-older-script-made-the-failed-attempt) instead.

Check the project, source release and revision in the record saved before
the first migration attempt. [Verify the database](#check-the-rollback-record-against-the-database)
before choosing a backup. For the bundled database,
use the file named by `dump=` in the same directory and the matching
[recovery set](UPGRADING.md#save-a-recovery-set). If any writer ran since the
dump or external backup, [recover later writes](#if-anything-was-written-before-you-archived-the-record)
before restoring. Keep a copy of any account corrections you need to reapply.

```bash
cat backups/pre-upgrade/rollback.txt
```

If you already closed the upgrade, use its archived
`backups/pre-upgrade/rollback_<timestamp>.txt` instead. Check `source=` and
`target=`, since earlier upgrades leave the same kind of file.

Re-pin the previous `GEOLENS_VERSION` in `.env` and run `unset GEOLENS_VERSION`,
since Compose reads an exported value ahead of `.env`. If the pin was `latest`,
set the exact version you ran before (the upgrade script prints it): `latest` now
names the new release.
Remove the new release's containers with
`docker compose --project-directory . rm -sf migrate api worker backup`.
Otherwise a new-release container can migrate the restored data forward
again. Stop any remaining writers and save separate copies of the current
catalog and storage before restoring.

For the bundled database, set `dump` to the filename after `dump=` and run
`"${helpers:?}/restore.sh" --keep-stopped "backups/pre-upgrade/${dump:?}"`.
The staged script keeps the upgraded database as
`<db>_before_restore_<timestamp>` and prints the command to drop it.

For an external database, restore the last backup you took before the
attempt that created the record.
If the provider gave you a new endpoint, redirect all connections to it.
[Check the recovered database connections](#check-the-recovered-database-connections)
while the writers are stopped. Keep the previous release pinned and continue
here. `alembic downgrade` is not a supported rollback (§7).

After the restore succeeds,
[reconcile storage with the restored catalog](#reconcile-storage-after-restore-or-rollback).
While every writer is still stopped, [archive the rollback record](#archive-the-rollback-record).
Apply any setting the [upgrade guide](UPGRADING.md#rollback) lists for the old
release. Then start the previous release without its worker or backups:
`docker compose --project-directory . up -d --scale backup=0 --scale worker=0`.
[Check retention rules and queued jobs](#start-the-old-worker-last), then
start the worker with `docker compose --project-directory . up -d --scale backup=0`.
After you [close the upgrade](#close-the-upgrade), resume backups only
for bundled Postgres if previously enabled. The service takes a dump as
soon as you run `docker compose --project-directory . up -d backup`.

#### If an older script made the failed attempt

The upgrade helper in 1.37 and earlier saves no `rollback.txt`. It can
restart the old API and worker after a failed migration. The first backup
lacks any edits and job results saved since then. Retrying now with the
staged helper could make a partly migrated database your rollback point.

1. [Stage the helpers](UPGRADING.md#stage-the-upgrade-helpers). Before stopping
   or removing containers, [confirm the original Compose project](#if-the-script-itself-dies-mid-way)
   and file list. Verify the source and target releases and
   [database destinations](UPGRADING.md#check-the-upgrade-database) for every
   attempt. For bundled Postgres, also [check the restore target](#canonical-restore-entry-point).
   Wait for all migrations, including API startup migrations, to finish.
   Stop here if any check fails or the result is uncertain.
2. Set `GEOLENS_VERSION` in `.env` to the exact source release. Stop other
   writers and remove the containers that could migrate or change the data.
   For external Postgres, [exclude the service](#back-up-an-external-database)
   and omit `backup` from the command below.

   ```bash
   unset GEOLENS_VERSION
   docker compose --project-directory . rm -sf migrate api worker backup
   ```

3. Confirm every writer is stopped. Save separate copies of the live database
   and storage. Keep all earlier backups. If you can verify the original
   schema is intact and the database is healthy on the old release, keep
   the live database and its edits. Skip to step 6. An unchanged revision
   alone can't establish this.
4. If any writer ran after the first backup or you're unsure, **do not restore
   yet**. Use the [recovery checks for later writes](#if-anything-was-written-before-you-archived-the-record)
   to test copies in isolation with the worker stopped. Compare against the
   original release's schema. There is no record to archive. Stop until
   every later change is accounted for and you can replay any missing work.
5. Identify the verified backup from the first attempt that ran a migration.
   Check its schema in a separate restore if in doubt. For bundled Postgres,
   set `dump` to the filename in that attempt's log,
   `<db>_pre_<old>_to_<new>_<timestamp>.dump`.

   ```bash
   "${helpers:?}/restore.sh" --keep-stopped "backups/pre-upgrade/${dump:?}"
   ```

   For an external database, restore the matching provider backup instead.
   Point all connections at the recovered database and
   [check their destinations](#check-the-recovered-database-connections).
   For either database, [reconcile storage](#reconcile-storage-after-restore-or-rollback)
   and verify the recovered data before continuing.
6. [Block access](#close-the-upgrade) until you have replayed and verified
   any outstanding changes. To stay on the old release, resume the
   [rollback steps](UPGRADING.md#rollback) at `TILE_POOL_MAX_SIZE`.
   To retry, fix the failure and
   [save a fresh recovery set](UPGRADING.md#save-a-recovery-set) using
   **Independent copies** with all writers stopped. Run the staged upgrade
   helper. For an external database,
   [pass `--external-db-backup-taken`](UPGRADING.md#upgrade-with-an-external-database).
   The helper creates a new rollback record.

#### Resume backups without upgrading

For external Postgres, leave `backup` disabled and check your snapshots
and file backups. For bundled Postgres, restart `backup` once both writers
are ready if you aren't retrying now.
Set `source_version` to the exact release they run. `--no-deps`
matters because `backup` depends on `migrate`, which could migrate the
database. Keep `backup` stopped if any migration may have run.

```bash
GEOLENS_VERSION="${source_version:?}" docker compose --project-directory . up -d --no-deps backup
```

Wait for `Backup cycle complete` in its log.

#### Archive the rollback record

After a successful upgrade, [install the matching helpers](#close-the-upgrade)
before archiving. If a migration failed and every writer stayed stopped, keep
`rollback.txt` for the retry. It identifies the original dump. Once a writer
has run, returning to that dump discards what it wrote.

After a rollback, archive the record **before the first writer starts**,
even if you plan to try the same version again. The next attempt then takes a
new dump. Keep the dumps, since the archived record still names the original.
For an external database the helper takes no dump. Take a new backup with every
writer stopped before the next attempt, and don't reuse the earlier one.

```bash
mv -i backups/pre-upgrade/rollback.txt \
  "backups/pre-upgrade/rollback_$(date +%Y%m%d_%H%M%S).txt"
```

#### Start the old worker last

A restored database has the row retention rules and queued jobs it had before
the upgrade. Migration 0114 pauses those rules, but the restore undoes that.
A waiting retention job deletes expired rows as soon as the old worker starts,
without waiting for the next scheduled sweep. List both while the worker is
stopped. For an external database, run the SQL in your provider's console.

```bash
docker compose --project-directory . exec -T db \
  sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT id, table_name, retention_column, retention_days
FROM catalog.datasets WHERE retention_column IS NOT NULL;
SELECT id, queue_name, task_name, status, scheduled_at
FROM catalog.procrastinate_jobs WHERE status IN ('todo', 'doing') ORDER BY id;
SQL
```

If the first query reports that `retention_column` doesn't exist, the old
release has no row retention. Otherwise review each rule with the dataset's
owner in the UI or API. Turn off any rule that shouldn't run yet. That discards
its column and days, so note them first. Cancel imports that shouldn't run
again under **Admin > Jobs**. Start the worker once every remaining rule and
job may proceed.

### Close the upgrade

**GeoLens has no maintenance mode that blocks writes.** The upgrade helper ends
by starting the whole stack, so people can edit and the worker runs queued and
scheduled jobs before you have checked anything. A rollback has the same window
once the API is up. To check the result before people can edit, block access to
the app at your reverse proxy or firewall before you start, except from your own
address, and stop scripts and other database clients. That doesn't stop the
worker. A rollback after this point loses whatever was written since the dump,
unless you [recover it first](#if-anything-was-written-before-you-archived-the-record).

Check that both writers can reach the
database. Docker's health checks only test liveness. Both of the following
commands should print `200`.

```bash
docker compose --project-directory . exec -T api python -B -c \
  'import urllib.request; print(urllib.request.urlopen("http://localhost:8000/health/ready", timeout=3).status)'
docker compose --project-directory . exec -T worker python -B -c \
  'import urllib.request; print(urllib.request.urlopen("http://localhost:8001/health/ready", timeout=3).status)'
```

Check that you can open a dataset. Then install the staged helpers, so that
later restores and upgrades use a matching set. The upgrade helper goes last,
because the installer refuses the set while any of the three lacks its
compatibility marker. The marker can't tell one compatible release from another,
so if a command fails, run the block again until it succeeds. It does nothing if
you ran the upgrade from `scripts/`.

```bash
[ "${helpers:?}" -ef scripts ] || {
  install -m 644 "$helpers/lib/common.sh" scripts/lib/common.sh &&
    install -m 755 "$helpers/restore.sh" scripts/restore.sh &&
    install -m 755 "$helpers/upgrade.sh" scripts/upgrade.sh
}
```

After a rollback to 1.37 or earlier, backup storage that refuses `chown`, such as
an NFS export with `root_squash`, needs
[any previous owner you changed there back](UPGRADING.md#backups-run-without-root) before you start
backups again.

After an upgrade, [archive the record](#archive-the-rollback-record) now. After
a rollback you have already done so. Then reopen access. For external
Postgres, verify a fresh provider snapshot and matching file backups.
For bundled Postgres with backups enabled, check for a new dump, globals
file and any required staging archive. Keep the [recovery set](UPGRADING.md#save-a-recovery-set)
until then, and its ArcGIS state copies for as long as you might resume a
migration. After a rollback, resume only from a duplicate of the copy saved with
the restored database.

#### If anything was written before you archived the record

This covers edits, imports and worker jobs that ran after the dump named in
`rollback.txt`, or after your own backup of an external database. Neither has
them.

If the database is healthy on the old release and no newer migration has run
since those writes, archive the record. The next attempt takes a new dump. For
an external database, take a new backup yourself with every writer stopped.

Otherwise **do not restore any dump yet**.

1. Stop the API, worker, backup and every other writer.
2. Preserve what you have. Dump the live database to a new file. Keep every
   `<db>_before_restore_<timestamp>` database, every file in
   `backups/pre-upgrade/` and a separate copy of the uploaded files.
3. Find a candidate. It is usually the first `_retry_` file taken after the last
   write, since a later one can hold part of a migration. An earlier `_retry_`
   file is not a candidate. For an external database, use a backup or recovery
   point of your own from that time and go to step 4. If nothing was taken after
   the last write, as after a successful upgrade, go to step 6. For the bundled
   database, set `snapshot` to the file's name and read its revision.

   ```bash
   docker compose --project-directory . exec -T db \
     pg_restore -a -n catalog -t alembic_version -f - < "backups/pre-upgrade/${snapshot:?}"
   ```

   A revision that differs from `revision=` in the record rules the candidate
   out. A match doesn't prove that it holds the edits or that the old release
   can run on it.
4. Test the candidate away from this installation. Restore it into a separate
   install of the old release that has its own database and storage, and leave
   the worker stopped. Look for specific edits you know were made, and open the
   datasets they belong to.
5. If the test passes, compare the candidate with the dump from step 2 and note
   any later writes. Then use the candidate in place of the original dump and
   follow the rollback steps from the start.
6. If the test fails or there is no candidate, keep the live database in place
   and fix the problem on the current release if you can. To roll back anyway,
   first restore the dump from step 2 into a separate install of the release it
   came from, with the worker stopped, and export the datasets that changed.
   After the rollback, import them and redo by hand any changes to maps,
   permissions and settings.

### Upgrading past the header-auth job queue (v1.18.2)

v1.18.0 and v1.18.1 sent a WFS or OGC API Features import that carried a Basic
or named-header credential to a queue named `ingest-auth-v2`. Since v1.18.2 the
API no longer enqueues there, but the default `WORKER_QUEUES` still lists the
name so a worker drains what an older API left behind, and the worker logs a
warning at startup when an override omits it. The upgrade order is in the
[upgrade guide](https://docs.getgeolens.com/guides/quickstart/upgrade/#1182-header-auth-import-queue).

Rows can still be stranded on `ingest-auth-v2` by a worker that never lists
it: a rollback to a release before v1.18.0, or a `WORKER_QUEUES` override that
omits the name. They sit `todo` indefinitely. Count them:

```bash
docker compose -f docker-compose.prod.yml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT count(*) FROM catalog.procrastinate_jobs WHERE queue_name = 'ingest-auth-v2' AND status = 'todo';
SQL
```

(Procrastinate's jobs table lives under the `catalog` schema in this install,
`Settings.procrastinate_schema` in `core/config.py`, not the bare
`procrastinate_jobs` name Procrastinate's own docs default to.)

Then either run a worker that lists the queue until the count reaches zero, or
mark the rows `failed` and have the users resubmit:

```bash
docker compose -f docker-compose.prod.yml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
UPDATE catalog.procrastinate_jobs SET status = 'failed' WHERE queue_name = 'ingest-auth-v2' AND status = 'todo';
SQL
```

Three things to know before you run the UPDATE or read back what it did:

- Procrastinate's own `status`-change trigger
  (`procrastinate_trigger_function_status_events_update_v1`, in the installed
  package's `sql/schema.sql`) logs a direct `todo` → `failed` transition as a
  `cancelled` event in `procrastinate_events`, not a `failed` one — that table
  only ever records `failed` for a `doing` → `failed` transition, i.e. a job a
  worker actually picked up and then errored on. The row's own `status` column
  reads `failed` correctly; only the event-history label differs. Do not read
  an absence of `failed` events here as evidence the UPDATE did not land —
  check `status` on `procrastinate_jobs` directly.
- This does **not** immediately free the refresh/re-upload one-active-run
  admission those jobs were holding. `sweep_abandoned_refresh_runs`
  (`app/platform/refresh/service.py`) only cancels a `dataset_refresh_runs` row
  once its bound Procrastinate job is out of `todo`/`doing` **and** the row's
  `started_at` is older than `ABANDONED_RUN_CUTOFF_SECONDS` (3,600 seconds —
  same module) — a cutoff measured from when the run started, not from when
  you ran this UPDATE. The sweep itself runs every
  `CREDENTIAL_RENEWAL_INTERVAL_SECONDS` (300 seconds,
  `app/platform/refresh/credentials.py`) as a background task inside the API
  process, so once both conditions are met the admission clears within one
  sweep interval on its own — no separate reset command exists or is needed.
  A run still short of the one-hour mark shows as busy until it crosses it;
  that is the existing abandoned-run policy working as designed; it is not
  specific to this rollback.
- Failing these rows also lets `purge_terminal_job_tokens`
  (`app/platform/jobs/sweep.py`) strip the composed credential line out of
  `procrastinate_jobs.args`. That purge only ever touches a row whose
  `status` is NOT `todo`/`doing` (its own SQL reads
  `WHERE status NOT IN ('todo', 'doing') AND args ? 'token'`), so a job left
  queued indefinitely on a queue no worker lists keeps that credential
  sitting in the jobs table forever otherwise. It runs in the same background
  sweep cycle named above, so no separate step is needed beyond the UPDATE
  itself.

A row you fail this way does not resume on its own: the user who started the
import resubmits it.

---

### Other version-specific notes

The refresh-session migration 0061 (1.20.0) and the 3D Tiles extent backfill
(1.21.1) are covered in the
[upgrade guide's version-specific notes](https://docs.getgeolens.com/guides/quickstart/upgrade/#version-specific-notes).

## 11. Secret rotation

GeoLens has two independent secrets an operator ever rotates: `JWT_SECRET_KEY`,
which authenticates things the deployment issues and later verifies, and
`SECRET_ENCRYPTION_KEY`, which encrypts the secrets it stores. They invalidate
completely different things, so start from what happened.

| What happened | Rotate | Cost |
| --- | --- | --- |
| A JWT or `JWT_SECRET_KEY` itself leaked | `JWT_SECRET_KEY` | Every signed-in user is signed out. See "Rotating JWT_SECRET_KEY" for the rest. |
| The session cookie signing key leaked | `SESSION_SECRET_KEY` when set, otherwise `JWT_SECRET_KEY` | OAuth sign-ins in progress restart. Set the same new value on every API replica. Rotating `JWT_SECRET_KEY` instead also carries the costs in the first row. |
| The tile signing key leaked | `TILE_SIGNING_SECRET` when set, otherwise `JWT_SECRET_KEY` | Signed tile URLs fail until the page reloads them. Set the same new value on every API replica. Rotating `JWT_SECRET_KEY` instead also carries the costs in the first row. |
| A database dump or backup leaked, and the encryption key did not | `SECRET_ENCRYPTION_KEY`, if you cannot rule the key out | Nothing, once `rotate_secrets.py` has run. |
| `SECRET_ENCRYPTION_KEY` leaked, alone or with a dump | `SECRET_ENCRYPTION_KEY`, **and** every stored SSO secret at its identity provider | The key rotation costs nothing. Re-entering the provider secrets is the work. |
| An identity provider's client secret leaked | Neither. Rotate it at the identity provider and re-enter it in the admin UI. | Nothing. |

Rotating `SECRET_ENCRYPTION_KEY` re-encrypts what is stored. It does not undo a
disclosure: anyone who already holds both a dump and the old key holds the
plaintext, and only the identity provider can invalidate that. Treat a leaked
encryption key as a leak of every secret it protected.

`SECRET_ENCRYPTION_KEY` is optional, and unset on every install created before
it existed. **Set it before you ever need to rotate the JWT secret.** Unset,
stored SSO secrets are encrypted under a key derived from `JWT_SECRET_KEY`, and
rotating that key destroys them.

### Adopting SECRET_ENCRYPTION_KEY

Fresh installs get one from `scripts/install.sh`. On an existing install:

```bash
# 1. Generate a key. This is NOT the same shape as JWT_SECRET_KEY: it must be
#    url-safe base64 of 32 random bytes, not hex.
openssl rand -base64 32 | tr '+/' '-_'

# 2. Put it in .env as SECRET_ENCRYPTION_KEY and restart the API and worker.
#    Reads still fall back to the JWT-derived key, so nothing breaks here.
docker compose up -d api worker

# 3. Re-encrypt the stored rows under the new key. The script is
#    backend/scripts/rotate_secrets.py; the api container's working directory
#    is the backend, so it is addressed there as a module.
docker compose exec api /app/.venv/bin/python -m scripts.rotate_secrets --dry-run
docker compose exec api /app/.venv/bin/python -m scripts.rotate_secrets
```

The API can stay up for step 3. The script locks the provider rows for the
length of the sweep, so an admin saving a provider at that moment waits instead
of having the save overwritten.

Back the key up wherever you keep `.env`. Losing it is the same as losing the
stored secrets: they can only be re-entered, not recovered.

Step 3 is what decouples the two. Until it has run, rows written before step 2
are still readable only through `JWT_SECRET_KEY`.

### Rotating SECRET_ENCRYPTION_KEY

Generate a new key, move the current one to `SECRET_ENCRYPTION_KEY_PREVIOUS`,
put the new one in `SECRET_ENCRYPTION_KEY`, restart, then:

```bash
docker compose exec api /app/.venv/bin/python -m scripts.rotate_secrets
```

Remove `SECRET_ENCRYPTION_KEY_PREVIOUS` from `.env` and restart again. The API
refuses to boot with `SECRET_ENCRYPTION_KEY_PREVIOUS` set on its own, because
the newest key is the one every write uses and that must never be the key you
are retiring.

This rotation invalidates nothing. No session ends, no user notices.

If `rotate_secrets.py` reports rows it cannot decrypt, it has written nothing.
Either the key those rows were written under is missing from `.env`, or they
predate step 3 above and `JWT_SECRET_KEY` has changed since. Add the missing
key, or re-enter those providers' credentials in the admin UI under Settings >
Auth & Security, which rewrites them under the current key.

### Dedicated TILE_SIGNING_SECRET and SESSION_SECRET_KEY

Both are optional and fall back to `JWT_SECRET_KEY`. Setting either on a
running install changes the key it signs with: signed tile URLs minted before
the change stop verifying until the page reloads them, and OAuth sign-ins in
progress restart. `SESSION_SECRET_KEY` under 32 characters or equal to another key refuses to boot; a short or known-public `TILE_SIGNING_SECRET` still boots and warns in production until at least 2027-02-10, and the first release on or after that date refuses it; one equal to `JWT_SECRET_KEY` keeps warning. Use at least 32 characters (`openssl rand -hex 32`), a
different value for each, and the same value on every API replica. The
installer generates both only for a `.env` it creates.

### Rotating JWT_SECRET_KEY

```bash
# Generate a new value, replace JWT_SECRET_KEY in .env, then:
docker compose up -d api worker
```

Every access token and refresh token stops verifying at once, and so does the
session cookie unless `SESSION_SECRET_KEY` is set,
so every signed-in user is signed out and has to sign in again. That is the
point of the rotation, and it is immediate: there is no dual-key grace period.

Five other things are keyed off the same secret and change with it. None
require action, but each is worth knowing before an incident call:

- **Signed tile URLs** stop verifying unless `TILE_SIGNING_SECRET` is set,
  because they fall back to `JWT_SECRET_KEY`. Clients fetch fresh signed URLs
  on the next map load, so the effect is a burst of 403s, not a broken map.
- **Signed export job tokens** in flight stop verifying. The affected exports
  have to be re-requested.
- **ArcGIS sign-in rate-limit counters** are keyed by a digest derived from the
  secret, so existing per-account lockout counters reset to zero.
- **Password sign-in throttle counters and remembered browsers** reset the
  same way. Every browser is unknown again until its next sign-in, which
  matters only while an account is being throttled.
- **Config import preview tokens** stop verifying. Re-run the preview.

**If `SECRET_ENCRYPTION_KEY` is not set, this rotation also destroys every
stored SSO secret and SAML IdP certificate.** They were encrypted under a key
derived from the value you just replaced, and nothing re-encrypts them. SSO
logins fail with a decryption error at the token exchange.

To recover, open Settings > Auth & Security in the admin UI and, for each row
under OAuth Providers and SAML SSO, re-enter the client secret (and, for SAML,
the IdP signing certificate) from your identity provider and save. Saving
re-encrypts under the current key. Then set
`SECRET_ENCRYPTION_KEY` and run `rotate_secrets.py` as above so the next
rotation costs nothing.

If you still have the old `JWT_SECRET_KEY`, the cheaper recovery is to put it
back, set `SECRET_ENCRYPTION_KEY`, run `rotate_secrets.py`, and only then
rotate the JWT secret again.

---

## 12. Password sign-in throttled for an account

After 10 failed password sign-ins within an hour, an account refuses password
sign-in from clients it doesn't know, with HTTP 429 and a `Retry-After`
header, even when the password is right. The window slides, so it clears an
hour after the failures stop. Each browser that has signed in to the account
before has its own budget of 10 and keeps working. Each time a budget fills,
the audit log gets one `user.login.throttled` row.

Clients the account doesn't know include a new browser, a private window, an
SPA served from a different origin than the API, and password sign-in from
the CLI, the SDKs or scripts.

If you're locked out, try these ways back in, in order:

1. A browser you have signed in with before.
2. A session that is still signed in, in any browser or in the CLI.
3. SSO, if a provider is configured.
4. An API key, for automation and the CLI (`geolens login --api-key`).
5. Have a browser remembered from the host:

   ```bash
   docker compose exec api /app/.venv/bin/python -m scripts.trust_login_device <username>
   ```

   It prints a link that works once, within 10 minutes. Open it in the
   browser to remember and press the button on the page; opening the link
   alone changes nothing. The link only lets that browser try a password. It
   doesn't sign anyone in. A browser remembers at most 5 accounts; one
   already at that limit is refused, and the link still works in a private
   window.

---

## 13. Workspace exports

GeoLens writes a `geolens-workspace` package in format `1.0`, separate
from the publish manifest. Workspace import is disabled. Keep
[regular backups](#1-backup-architecture) for disaster recovery.

Use a single-tenant server and an administrator with **Export workspace**
(`transfer_workspace`) in Admin > Settings > Permissions. The ordinary
dataset export permission is separate. Sign in as that administrator or
send their full-scope API key in the `X-Api-Key` header. The worker
rechecks access at job start. If the server has an approval rule, it runs
on submission, at job start and on every download request, including ranges.

### Choose what to export

From a private directory, choose an unused output name. To export the whole
workspace, run `geolens workspace export catalog-copy`. To export a single
map and its data to an uncompressed ZIP, set `MAP_ID` to the map's UUID and
run `geolens workspace export map.zip --zip --map "${MAP_ID:?}"`.

Combine or repeat `--dataset`, `--map` and `--story` to select items. Stories
bring their maps, maps bring layer and terrain datasets, and mosaics bring
their members. Select both ends of a relationship to include it. Collections
list only the datasets in scope. Add `--no-originals` to skip archived uploads.

Check the estimated size and the counts of other people's items before
confirming. For unattended JSON output, `--json --yes` skips this check.

The package can contain private data, unpublished edits, group membership
and email addresses. It records owners and sharing without changing anyone's
access on the server. Anyone with the files can read them. Protect partial
downloads as well as the finished package. SHA-256 checksums detect damage.
The CLI neither signs nor encrypts the package.

### Plan space and check the result

The worker reads the catalog and local table rows at one PostgreSQL
snapshot. Large exports can delay vacuum cleanup. Leave room in
`UPLOAD_STAGING_DIR` for the largest Parquet file or tileset ZIP and in
server storage for all generated JSON, Parquet and tileset archives.
The estimate uses catalog sizes and can miss originals. On the client,
allow space for the full download plus a second copy if using `--zip`.
The CLI refuses an output folder that can't publish the package safely,
such as one on an exFAT disk on macOS, before it starts the export.

The manifest (`workspace.json`) lists up to 200,000 files. The manifest and
`report.json` can each reach 64 MiB. Each JSON file under `objects/` can
reach 10 MiB, with 128 MiB total for those files and the report. The
validator limits nesting to 64 levels. It rejects an estimated count over
2.5 million values per JSON file or 8 million across objects and report.

The worker also checks the catalog rows it keeps as it reads them. It stops
if those rows exceed 256 MiB as compact UTF-8 JSON or an estimated 16 million
values. The worker can use more than 256 MiB of memory. The catalog can
include data the package omits, such as a published story identical to its
draft. If the export fails with `too_large`, try smaller selections.

Check `report.json` for missing or unverified originals, shortened URLs,
omitted relationships and columns written as text. The worker exports
registered table rows to Parquet. Check for `rows_renumbered` before
relying on `gid`. For remote rasters, the package holds only a reference
to the data. It includes dashboard settings, story images and the published
story when it differs from the draft. Version history, saved searches,
audit and refresh logs, server settings, account passwords, API keys,
embed tokens and share links stay on the server.

Signed links and other URLs containing credentials can remain in the package
without an `address_shortened` entry in `report.json`. Before sharing it,
check story titles and summaries, dataset summaries, lineage, column
descriptions, contacts, map descriptions and notes, collections, translations,
and distribution titles and descriptions.

The report shows `original_pending` if the export omitted an original
while awaiting archive confirmation. For a new vector dataset, confirmation
usually takes five to ten minutes after publication. If you see
`original_pending` or `original_too_new`, start a fresh export with an
unused output name once GeoLens confirms the archive and the stored file
is more than a minute old. Resuming a download keeps the same snapshot.
If `original_pending` persists, see
[When a vector archive fails](#when-a-vector-archive-fails).

In `objects/datasets/<id>.json`, `files.original` gives the path to the
original in the package, or `null` if omitted. GeoLens doesn't save a
source checksum for the first upload of a vector dataset, so an included
original from that upload has `files.original_verified` set to `false` and
the report shows `original_unverified`. Before relying on that copy,
compare its SHA-256 checksum with that of the file you uploaded.

The database stores the manifest's `source.instance_id` on first use.
A clone restored from that database keeps the same ID, so lineage alone
can't distinguish the two servers.

### Read exported geometry

For the `catalog-copy` directory above, use `jq` to list geometry warnings
by dataset ID. Use the ID to match the rows in `data/<id>.parquet` with
the table description in `objects/datasets/<id>.json`.

```sh
jq -r '.entries[] | select(.kind == "dataset" and (.field == "geom" or .field == "srid"))
  | [.id, .field, .code] | @tsv' catalog-copy/report.json
```

The `geom` column holds the exact well-known binary (WKB) from PostGIS in
the stored coordinate reference system (CRS). GeoLens writes simple XY
and XYZ features as GeoParquet 1.1. Read `columns.geom.crs` from the
`geo` metadata. For plain Parquet, read the `geolens:geometry` metadata
instead. This JSON object has `encoding` set to `WKB` and a `crs` field.
Both formats store `crs` as PROJJSON when GeoLens can resolve the EPSG
definition and as null otherwise.

In the dataset JSON, `table.srid` is the source database's spatial
reference ID (SRID). The optional `table.epsg` matches `crs.id.code` in
the file when `crs.id.authority` is `EPSG`. A local alias for EPSG:4326
keeps its own `table.srid` and has `table.epsg` set to `4326`. GeoLens
omits `table.epsg` for nonspatial tables and when it can't resolve an
EPSG code.

| Field | Code | What to do |
|---|---|---|
| `geom` | `geometry_as_wkb` | A measure (M), curve or other unsupported type, even inside a collection, makes the whole file plain Parquet with no `geo` key. Decode `geom` with a WKB reader that supports those features. |
| `geom` | `mixed_dimensions` | Read each geometry's own dimensions. The dataset's `table.dimensions` lists all axes present across the rows. A 2D point stays 2D alongside a 3D point. |
| `srid` | `crs_not_epsg` | Look up `table.srid` in the source database's `spatial_ref_sys`. GeoLens kept the number but couldn't supply an EPSG definition. A local SRID can mean something different on another server. |
| `srid` | `crs_unknown` | Confirm the CRS with the data owner before plotting or reprojecting. Both `table.srid` and `crs` are null. Never assume EPSG:4326. |

WKB alone carries no SRID. If the catalog lacks one, GeoLens uses the
single positive SRID found in the rows. For an empty table or a column
containing only nulls, it uses the column's declared SRID if available.
Conflicting SRIDs stop the export with `mixed_srid`. Check the source rows
against the catalog before retrying.

### Run and monitor an export through the API

Paths are relative to the API root (`/api` behind the bundled proxy).
An authorized administrator can inspect or cancel another administrator's
export and delete its files. Only the requester can download them.

1. Send `POST /admin/workspace/exports` with `{"dry_run":true}` for an
   estimate (200). Omit `dry_run` to queue the job (202). An empty body
   exports everything with originals. The JSON body accepts up to 1 MiB.
   To narrow the scope, set `selection` to an array of 1 to 10,000 UUIDs.
   Set `include_originals` to `false` to leave out archived uploads.
2. Save the export `id` and the separate `job_id`. Poll
   `GET /admin/workspace/exports/{export_id}` for progress, the report
   and any `error` or `refusal`. Only one export can be queued or running
   at a time. A second start returns 409.
3. Once `ready`, fetch `GET /admin/workspace/exports/{export_id}/files/{position}`
   at `manifest_position` first. Verify the manifest's SHA-256 against
   `package_id`. Fetch the other files by their zero-based index in its
   `files` list and check each size and SHA-256. Preserve the original
   bytes, including JSON. Resume with `Range` and the strong ETag in
   `If-Range`. Disable compression on this route at any additional proxy.

For the first file or byte range the server accepts (HTTP 200 or 206),
it records `downloaded_at` and the download audit event before sending
any bytes. A failed storage read before the response starts, a failed
precondition or a 304 response leaves both unset. A transfer can still
stop partway through, so verify the size and checksum of each file.

If you send `If-None-Match` with the TypeScript SDK, leave `throwOnError`
off and check `notModified(result)` before handling `result.error`. A 304
means your copy is current. With `throwOnError` enabled, the SDK throws
an empty object for that response.

### Cancel, resume or clean up

- The CLI exits on Ctrl-C or after ten minutes waiting for a worker.
  In either case the server job continues. If it stays queued, check
  the [worker configuration](UPGRADING.md#workspace-exports). A worker
  must consume `ingest` to start its separate `workspace` consumer.
  To resume, keep `OUTPUT.partial` intact and repeat the same command
  against the same server.
  The file `OUTPUT.partial/.geolens-export.json` records the export ID.
- To cancel a queued or running job, send
  `DELETE /admin/workspace/exports/{export_id}`. The worker stops at its
  next check if it misses the abort. On 409, read the status again before
  retrying. The same request on a finished export deletes its files.
- If a worker dies during an export, the API marks the job as failed
  once more than an hour has passed since its last heartbeat (or its
  start if it never sent one). The API checks every five minutes.
  A later hourly cleanup on `ingest` removes the files. If no worker
  consumes that queue, the files can remain indefinitely.
  A failed job won't retry. Fix the reported cause, such as a table
  replacement during the export, and repeat the command for a new snapshot.
  The CLI can reuse downloaded files with matching checksums.
- The CLI requests deletion after a verified download unless you pass
  `--keep-on-server`. Ready exports expire after seven days. Download and
  verify the whole package before deleting or replacing source data. The
  server reads stored rasters and story images directly from live storage.
  If a file disappears or the export expires (410), run the command again
  for a new snapshot. A retry can't recover deleted data. If you selected
  a deleted dataset by ID, the server rejects that selection (422).
- An hourly task on `ingest` removes expired exports' files and retries
  cleanup after failed or cancelled jobs. If deletion returns 502,
  check storage access and retry the DELETE. Cleanup removes
  the export's own files and file list, leaving the live assets, status
  record and report in place.
