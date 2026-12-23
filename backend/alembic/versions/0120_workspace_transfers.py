"""Workspace exports and imports: one row per transfer, per file and per object.

Additive: five new tables that a release without the feature never reads.

Each table has a stamped ``tenant_id`` and a fail-closed policy that stay
dormant until ``apply_tenancy_rls()`` enables them in multi-tenant mode. File
and item rows take their tenant from their transfer.

Revision ID: 0120_workspace_transfers
Revises: 0119_lineage_drop_account_name
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0120_workspace_transfers"
down_revision = "0119_lineage_drop_account_name"
branch_labels = None
depends_on = None

_TABLES = (
    "workspace_exports",
    "workspace_imports",
    "workspace_export_files",
    "workspace_import_files",
    "workspace_import_items",
)
_SHA256 = "~ '^[0-9a-f]{64}$'"
_STAMP_TRIGGER = "trg_stamp_current_tenant_on_insert"
# PostgreSQL fires same-event triggers in name order, so the validator sees
# the tenant the stamp trigger set.
_PARENT_TRIGGER = "trg_validate_workspace_transfer_tenant"
# One row per tenant. A null tenant counts as one tenant, where a plain unique
# index would let null rows repeat.
_TENANT_KEY = "COALESCE(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid)"


def _time(name: str, *, now: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=not now,
        server_default=sa.func.now() if now else None,
    )


def _json(name: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(), nullable=True)


def _transfer_columns() -> list[sa.Column]:
    return [
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column(
            "job_id",
            sa.UUID(),
            sa.ForeignKey("catalog.ingest_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "requested_by",
            sa.UUID(),
            sa.ForeignKey("catalog.users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        # No foreign key: a deleted key must not turn into the null that means
        # a signed-in session.
        sa.Column("api_key_id", sa.UUID(), nullable=True),
        sa.Column("tenant_id", sa.UUID(), nullable=True),
    ]


def _file_columns(table: str) -> list[sa.schema.SchemaItem]:
    return [
        sa.Column("position", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=True),
        sa.CheckConstraint("position >= 0", name=f"chk_{table}_position"),
        sa.CheckConstraint("size >= 0", name=f"chk_{table}_size"),
        sa.CheckConstraint(f"sha256 {_SHA256}", name=f"chk_{table}_sha256"),
    ]


def _index_transfers(table: str, active: str) -> None:
    for column in ("job_id", "requested_by"):
        op.create_index(f"ix_{table}_{column}", table, [column], schema="catalog")
    op.create_index(
        f"uq_{table}_active",
        table,
        [sa.text(_TENANT_KEY)],
        unique=True,
        schema="catalog",
        postgresql_where=sa.text(f"status IN ({active})"),
    )


def _tenant_boundary(table: str) -> None:
    op.execute(
        f"CREATE POLICY tenant_isolation_{table} ON catalog.{table} "
        "USING (tenant_id = current_setting('app.current_tenant')::uuid) "
        "WITH CHECK (tenant_id = current_setting('app.current_tenant')::uuid)"
    )
    op.execute(
        f"CREATE TRIGGER {_STAMP_TRIGGER} BEFORE INSERT ON catalog.{table} "
        "FOR EACH ROW EXECUTE FUNCTION catalog.stamp_current_tenant_on_insert()"
    )


def _child_tenant(kind: str, *tables: str) -> None:
    """Hold rows of ``tables`` to the tenant of their export or import."""
    function = f"catalog.enforce_workspace_{kind}_tenant"
    # SECURITY INVOKER: under RLS another tenant's transfer is invisible here
    # and reads as missing; the explicit comparison covers a role that
    # bypasses RLS.
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {function}()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path = pg_catalog, catalog
        AS $$
        DECLARE
            transfer_tenant uuid;
        BEGIN
            SELECT tenant_id INTO transfer_tenant
            FROM catalog.workspace_{kind}s
            WHERE id = NEW.{kind}_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Workspace {kind} % does not exist', NEW.{kind}_id
                    USING ERRCODE = '23503';
            END IF;

            IF NEW.tenant_id IS NULL THEN
                NEW.tenant_id := transfer_tenant;
            ELSIF NEW.tenant_id IS DISTINCT FROM transfer_tenant THEN
                RAISE EXCEPTION 'Row tenant does not match workspace {kind} tenant'
                    USING ERRCODE = '42501';
            END IF;

            RETURN NEW;
        END;
        $$
        """
    )
    for table in tables:
        op.execute(
            f"CREATE TRIGGER {_PARENT_TRIGGER} "
            f"BEFORE INSERT OR UPDATE OF {kind}_id, tenant_id ON catalog.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()"
        )


def upgrade() -> None:
    # The foreign keys lock users and ingest_jobs against writes.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "workspace_exports",
        *_transfer_columns(),
        _json("selection"),
        sa.Column(
            "include_originals", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column("status", sa.Text(), nullable=False),
        _json("report"),
        _json("refusal"),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        _time("requested_at", now=True),
        _time("started_at"),
        _time("finished_at"),
        _time("failed_at"),
        _time("downloaded_at"),
        _time("expires_at"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'ready', 'failed', 'cancelled', "
            "'refused', 'expired')",
            name="chk_workspace_exports_status",
        ),
        schema="catalog",
    )
    _index_transfers("workspace_exports", "'queued', 'running'")

    op.create_table(
        "workspace_imports",
        *_transfer_columns(),
        sa.Column("package_digest", sa.Text(), nullable=False),
        sa.Column("run", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("source_instance", sa.UUID(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("format_version", sa.Text(), nullable=False),
        _json("mapping"),
        sa.Column("plan_digest", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        _json("report"),
        _json("refusal"),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        _time("created_at", now=True),
        _time("updated_at", now=True),
        _time("started_at"),
        _time("finished_at"),
        sa.CheckConstraint(
            f"package_digest {_SHA256}", name="chk_workspace_imports_package_digest"
        ),
        sa.CheckConstraint("run >= 1", name="chk_workspace_imports_run"),
        sa.CheckConstraint(
            "status IN ('uploading', 'planning', 'planned', 'accepted', 'queued', "
            "'running', 'incomplete', 'complete', 'refused', 'discarding', "
            "'discarded')",
            name="chk_workspace_imports_status",
        ),
        schema="catalog",
    )
    op.create_index(
        "uq_workspace_imports_package_digest_run",
        "workspace_imports",
        [sa.text(_TENANT_KEY), "package_digest", "run"],
        unique=True,
        schema="catalog",
    )
    _index_transfers(
        "workspace_imports", "'planning', 'queued', 'running', 'discarding'"
    )

    op.create_table(
        "workspace_export_files",
        sa.Column(
            "export_id",
            sa.UUID(),
            sa.ForeignKey("catalog.workspace_exports.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        *_file_columns("workspace_export_files"),
        sa.Column("storage_key", sa.Text(), nullable=False),
        schema="catalog",
    )

    op.create_table(
        "workspace_import_files",
        sa.Column(
            "import_id",
            sa.UUID(),
            sa.ForeignKey("catalog.workspace_imports.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        *_file_columns("workspace_import_files"),
        sa.Column("part_size", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "part_size > 0", name="chk_workspace_import_files_part_size"
        ),
        sa.UniqueConstraint(
            "import_id", "path", name="uq_workspace_import_files_import_id_path"
        ),
        schema="catalog",
    )

    op.create_table(
        "workspace_import_items",
        sa.Column(
            "import_id",
            sa.UUID(),
            sa.ForeignKey("catalog.workspace_imports.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("kind", sa.Text(), primary_key=True),
        sa.Column("source_id", sa.UUID(), primary_key=True),
        sa.Column("target_id", sa.UUID(), nullable=True),
        sa.Column("creates", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("name", sa.Text(), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "storage_keys",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        _json("intended"),
        _json("lineage"),
        _json("authorship"),
        _json("target_stamp"),
        sa.Column("tenant_id", sa.UUID(), nullable=True),
        _time("finished_at"),
        sa.CheckConstraint(
            "kind IN ('group', 'icon', 'dataset', 'relationship', 'collection', "
            "'map', 'layer', 'story', 'story_image')",
            name="chk_workspace_import_items_kind",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'done', 'held', 'omitted', 'blocked', 'failed', "
            "'discarded', 'kept')",
            name="chk_workspace_import_items_status",
        ),
        schema="catalog",
    )
    op.create_index(
        "uq_workspace_import_items_created_target",
        "workspace_import_items",
        ["target_id"],
        unique=True,
        schema="catalog",
        postgresql_where=sa.text("creates AND target_id IS NOT NULL"),
    )

    for table in _TABLES:
        _tenant_boundary(table)
    _child_tenant("export", "workspace_export_files")
    _child_tenant("import", "workspace_import_files", "workspace_import_items")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in reversed(_TABLES):
        op.drop_table(table, schema="catalog")
    for kind in ("export", "import"):
        op.execute(f"DROP FUNCTION IF EXISTS catalog.enforce_workspace_{kind}_tenant()")
