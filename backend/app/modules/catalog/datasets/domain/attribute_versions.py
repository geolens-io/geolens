"""Optimistic checks for edits to the catalog's field metadata."""

import hashlib
import json
import uuid

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var
from app.core.db.sqlstate import TABLE_ABSENT, sqlstate
from app.core.record_types import capabilities
from app.modules.catalog.datasets.domain.models import AttributeMetadata, Dataset
from app.platform.catalog_locks import (
    REQUEST_LOCK_TIMEOUT,
    CatalogLockConflict,
    lock_row_in_savepoint,
)
from app.platform.extensions import get_catalog_port


async def attribute_versions(
    db: AsyncSession, dataset_id: uuid.UUID, attribute_id: uuid.UUID | None = None
) -> dict[uuid.UUID, str]:
    """Return opaque versions of current attributes in one batch.

    A replacement can reuse every metadata value, and a registered relation
    can be rebuilt without a dataset version. Include the physical column when
    one exists. Only the catalog metadata row needs an xmin, even for a view.
    """
    # Binding the tenant schema selects its data reader for the statement.
    # That role has no catalog grants, so resolve the namespace separately.
    namespace_oid = await db.scalar(
        text("SELECT oid FROM pg_namespace WHERE nspname = :schema"),
        {"schema": tenant_data_schema(current_tenant_var.get())},
    )
    rows = await db.execute(
        text(
            "SELECT m.id, m.field_name, m.xmin::text, d.current_version, "
            "a.attrelid, a.attnum, a.atttypid, a.atttypmod "
            "FROM catalog.attribute_metadata m "
            "JOIN catalog.datasets d ON d.id = m.dataset_id "
            "LEFT JOIN pg_class c ON c.relnamespace = :namespace_oid AND c.relname = d.table_name "
            "LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = m.field_name "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "WHERE m.dataset_id = :dataset_id AND m.is_current "
            "AND (CAST(:attribute_id AS uuid) IS NULL OR m.id = :attribute_id)"
        ),
        {
            "namespace_oid": namespace_oid,
            "dataset_id": dataset_id,
            "attribute_id": attribute_id,
        },
    )
    return {
        key: hashlib.sha256(
            json.dumps((str(dataset_id), str(key), *identity)).encode()
        ).hexdigest()
        for key, *identity in rows
    }


async def hold_attribute_table(db: AsyncSession, dataset: Dataset) -> None:
    """Hold any physical relation before the catalog locks for a conditional write."""
    if not capabilities(dataset.record.record_type).feature_table:
        return
    table = get_catalog_port().quote_table(dataset.table_name)
    try:
        # A constant-false read takes ACCESS SHARE even on relations that
        # reject LOCK TABLE, without planning a scan of a foreign table.
        held = await lock_row_in_savepoint(
            db,
            # codeql[py/sql-injection] quote_table validates both identifiers
            text(f"SELECT FROM {table} WHERE false"),
            lock_timeout=REQUEST_LOCK_TIMEOUT,
        )
    except DBAPIError as exc:
        if sqlstate(exc) not in TABLE_ABSENT:
            raise
        # A field can have only catalog metadata. A disappeared column
        # changes the version compared under the catalog locks.
        return
    if not held:
        raise CatalogLockConflict("Another operation is changing this dataset's table.")


async def lock_attribute(
    db: AsyncSession, dataset_id: uuid.UUID, attribute_id: uuid.UUID
) -> AttributeMetadata | None:
    """Reload the field after the caller has locked the dataset and record."""
    return await db.scalar(
        select(AttributeMetadata)
        .where(
            AttributeMetadata.id == attribute_id,
            AttributeMetadata.dataset_id == dataset_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
