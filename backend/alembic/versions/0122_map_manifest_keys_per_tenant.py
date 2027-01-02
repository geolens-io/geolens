"""Make a map's manifest key unique per tenant.

Two partial indexes replace the server-wide one. Single-tenant rows carry no
tenant, so there the key stays unique across the server.
"""

import sqlalchemy as sa
from alembic import op

revision = "0122_map_manifest_keys_per_tenant"
down_revision = "0121_workspace_export_history"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    # Dropped first, which takes the strongest lock before the builds need a
    # weaker one. The swap commits as a whole, so no writer sees neither rule.
    op.drop_index("uq_maps_manifest_key", table_name="maps", schema="catalog")
    op.create_index(
        "uq_maps_manifest_key_global",
        "maps",
        ["manifest_key"],
        unique=True,
        schema="catalog",
        postgresql_where=sa.text("tenant_id IS NULL AND manifest_key IS NOT NULL"),
    )
    op.create_index(
        "uq_maps_manifest_key_tenant",
        "maps",
        ["tenant_id", "manifest_key"],
        unique=True,
        schema="catalog",
        postgresql_where=sa.text("tenant_id IS NOT NULL AND manifest_key IS NOT NULL"),
    )


def downgrade() -> None:
    """Restore the server-wide index.

    Fails, and changes nothing, once two tenants' maps share a key: the older
    schema can't hold both. Clear or rename one of the keys first.
    """
    op.execute(_LOCK_TIMEOUT)
    op.drop_index("uq_maps_manifest_key_tenant", table_name="maps", schema="catalog")
    op.drop_index("uq_maps_manifest_key_global", table_name="maps", schema="catalog")
    op.create_index(
        "uq_maps_manifest_key",
        "maps",
        ["manifest_key"],
        unique=True,
        schema="catalog",
        postgresql_where=sa.text("manifest_key IS NOT NULL"),
    )
