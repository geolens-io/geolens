# Backend scripts

One-shot maintenance scripts for the GeoLens backend. Each script is
meant to be run from `backend/` as the working directory.

## Installed-overlay migration verification

**Script:** `verify_overlay_migrations.py`

Validates the current core migration chain against any real overlay already
installed through the public `geolens.migrations` entry-point contract. It
fails when no overlay is installed, runs `alembic upgrade heads`, proves every
discovered core and overlay head landed, checks the co-owned OAuth/SAML schema,
and finishes with `alembic check`.

Run it from an overlay-owned CI job or a locally built image that already
contains the overlay:

```bash
cd backend
uv run --no-sync python scripts/verify_overlay_migrations.py
```

The verifier never imports or checks out a private package by name. Public core
CI therefore self-tests the verifier with an in-repository fixture, while the
private overlay's own CI supplies the real installed package and database.

## Alembic clean-DB upgrade test

**Script:** `test_alembic_upgrade_clean_db.sh`

The test builds the [database image](../../db/Dockerfile) and starts two
temporary PostgreSQL clusters. On the first, it runs the migration chain
with a legacy tenant table and checks the resulting schema against the
models with `alembic check`.

The second cluster starts without the source roles. The test replays the
role definitions and memberships without passwords. It withholds
`geolens_tenant_provisioner` to verify that a strict restore fails, then
restores the same dump with the role present. It checks that the tenant
writer still owns the table and the tile login can read the feature
through the tenant reader. Neither the login nor any role it can switch to
may insert, update, delete or truncate, even on a single column.

### Prerequisites

- A local Docker daemon with enough memory for both test databases.
- `uv` installed (alembic runs through `uv run --no-dev`).
- No other process listening on port `54399` (override with
  `ALEMBIC_TEST_DB_PORT` if the default collides). The script refuses
  to start if the port is busy. A stale container or local postgres
  on that port would silently mask migration failures.

### Usage

```bash
cd backend && ./scripts/test_alembic_upgrade_clean_db.sh
```

The script exits nonzero on failure. It removes both test containers
on exit, including after `INT` or `TERM`. Only the source cluster publishes
a port, on loopback.

#### Env overrides

| Variable                | Default | Purpose                              |
| ----------------------- | ------- | ------------------------------------ |
| `ALEMBIC_TEST_DB_PORT`  | `54399` | Host port for the throwaway DB       |
| `ALEMBIC_TEST_TIMEOUT`  | `60`    | DB-readiness poll timeout in seconds |

### When to run

- Before cutting a release, after the last migration has landed.
- When adding a new migration: a local smoke run before pushing the PR.
- Suspected migration-chain rot (e.g. an out-of-order `down_revision`
  that the linkage check missed because both sides referenced the same
  revision).

### Limitations

The fixture covers one tenant and a database dump. It doesn't test
application startup, password recovery or object storage. Use the
[restore procedure](../../RUNBOOK.md#step-by-step-full-restore-db--object-storage)
to rehearse recovery with matching files and credentials.

## Stored-secret re-encryption

**Script:** `rotate_secrets.py`

The operator procedure for `rotate_secrets.py`, which re-encrypts stored OAuth and IdP secrets under the newest `SECRET_ENCRYPTION_KEY`, is [RUNBOOK.md section 11](../../RUNBOOK.md#11-secret-rotation).
