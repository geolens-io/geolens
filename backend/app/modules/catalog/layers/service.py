"""Layer creation orchestration service.

Creates an empty PostGIS table with typed geometry column, runs the full
ingestion post-processing pipeline, and registers the layer as a catalog dataset.
"""

import hashlib
import json
import uuid

import structlog
from sqlalchemy import exists, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import Executable

from app.core.db.sqlstate import TABLE_ABSENT, sqlstate
from app.core.db.tenant_schema import tenant_data_schema, tenant_reader_role
from app.core.db.tenant_session import current_tenant_var
from app.core.identity import Identity
from app.core.text import escape_ilike
from app.modules.catalog.collections.models import DatasetVersion
from app.modules.catalog.datasets.domain.models import (
    AttributeMetadata,
    Dataset,
    DatasetRelationship,
)
from app.modules.catalog.datasets.domain.service import (
    create_dataset,
    sample_example_values,
)
from app.modules.catalog.layers.schemas import (
    ALLOWED_COLUMN_TYPES,
    ALLOWED_GEOMETRY_TYPES,
    COLUMN_NAME_RE,
    RESERVED_COLUMNS,
)
from app.modules.catalog.maps.service import (
    lock_maps_on_dataset,
    rename_column_on_maps,
)
from app.platform.catalog_locks import bounded_row_lock
from app.platform.extensions import get_catalog_port
from app.platform.sql_text import quote_ident_for_text
from app.platform.tile_columns import followed_tile_columns
from app.modules.catalog.features.retention import refuse_retention_column_change
from app.modules.catalog.features.service import lock_catalog_rows_for_write

logger = structlog.stdlib.get_logger(__name__)


async def _keep_source_names(
    session: AsyncSession,
    dataset: Dataset,
    column_info: list[dict],
    renamed: dict[str, str] | None = None,
) -> list[dict]:
    """``column_info`` re-read from the database, with each column's source name.

    The re-read knows only the stored columns; ``renamed`` maps an old column
    name to its new one so a renamed column keeps the name it was imported as.
    Called with the catalog rows held, after reloading ``dataset.column_info``,
    so a concurrent column edit's names are not overwritten from a stale copy.
    Refreshes the live version's snapshot if its row has already been recorded.
    """
    await session.refresh(dataset, ["column_info", "current_version", "sample_values"])
    source_names = {
        (renamed or {}).get(c["name"], c["name"]): c.get("source_name")
        for c in dataset.column_info or []
    }
    column_info = [
        {**c, "source_name": source_names.get(c["name"])} for c in column_info
    ]
    await session.execute(
        update(DatasetVersion)
        .where(
            DatasetVersion.dataset_id == dataset.id,
            DatasetVersion.version_number == dataset.current_version,
        )
        .values(column_info=column_info)
    )
    return column_info


_TABLE_BUSY = "Another operation is using this layer's table. Try again shortly."
_JOINS_BUSY = (
    "Another operation is using this layer's relationships. Try again shortly."
)


async def _alter_data_table(session: AsyncSession, alter: Executable) -> None:
    """Run column DDL, giving up on the data table's lock after the request budget.

    The ALTER queues for ACCESS EXCLUSIVE behind any open reader, such as a
    streamed OGC page or an export, and every later read of the layer queues
    behind the ALTER, each holding a pooled connection. A timeout rolls back
    and raises ``CatalogLockConflict``, answered 409.
    """
    await bounded_row_lock(session, alter, message=_TABLE_BUSY)


async def _follow_column_change(
    session: AsyncSession,
    dataset: Dataset,
    column_info: list[dict],
    old: str | None,
    new: str | None,
) -> bool:
    """Keep the tile allowlist, relationship joins and paused retention rule on
    the column ``old`` became.

    ``old`` None is an add and ``new`` None a drop. A rename moves the column's
    allowlist entry, joins and paused rule to ``new``; a drop removes the entry,
    a join on it then reads as broken, and a paused rule keeps the old name for
    the reviewer. Called with the catalog rows held; returns
    whether the allowlist changed.
    """
    after = {c["name"] for c in column_info}
    before = (after - {new}) | ({old} if old is not None else set())
    renamed = {old: new} if old is not None and new is not None else None
    await session.refresh(dataset, ["tile_columns", "paused_retention"])
    kept = followed_tile_columns(
        dataset.tile_columns, before=before, after=after, renamed=renamed
    )
    if renamed:
        await _follow_join_columns(session, dataset.record_id, old, new)
        paused = dataset.paused_retention
        if paused and paused["column"] == old:
            dataset.paused_retention = {**paused, "column": new}
    if kept == dataset.tile_columns:
        return False
    dataset.tile_columns = kept
    return True


async def _follow_join_columns(
    session: AsyncSession, record_id: uuid.UUID, old: str, new: str
) -> None:
    """Point the relationship joins on this dataset's column ``old`` at ``new``.

    A source join the rename would make a duplicate of an existing one keeps
    ``old``, and reads as broken. The rows are locked first, in id order, so two
    renames on datasets joined both ways queue instead of deadlocking; a wait
    past the request budget answers 409.
    """
    other = aliased(DatasetRelationship)
    rel = DatasetRelationship
    await bounded_row_lock(
        session,
        select(rel.id)
        .where(
            or_(
                (rel.source_dataset_id == record_id) & (rel.source_column == old),
                (rel.target_dataset_id == record_id) & (rel.target_column == old),
            )
        )
        .order_by(rel.id)
        .with_for_update(),
        message=_JOINS_BUSY,
    )
    await session.execute(
        update(rel)
        .where(
            rel.source_dataset_id == record_id,
            rel.source_column == old,
            ~exists().where(
                other.source_dataset_id == record_id,
                other.target_dataset_id == rel.target_dataset_id,
                other.source_column == new,
            ),
        )
        .values(source_column=new)
    )
    await session.execute(
        update(rel)
        .where(rel.target_dataset_id == record_id, rel.target_column == old)
        .values(target_column=new)
    )


async def _compute_quality_detail(
    session: AsyncSession, dataset: Dataset, column_info: list[dict]
) -> object:
    """The quality score for a schema change, WITHOUT storing it.

    Column DDL recomputes quality_detail the way reupload does, so
    attribute_completeness doesn't go stale. Returns rather than assigns so the
    caller can run it before taking the catalog rows; `no_autoflush` because
    those rows aren't held yet.
    """
    with session.no_autoflush:
        return await get_catalog_port().compute_quality_score(
            session,
            dataset.table_name,
            column_info,
            dataset,
        )


async def create_layer(
    session: AsyncSession,
    name: str,
    geometry_type: str,
    created_by: uuid.UUID,
    *,
    columns: list | None = None,
    description: str | None = None,
) -> Dataset:
    """Create an empty spatial layer with full post-processing, mirroring the
    ingest pipeline (tasks.py): table + geom_4326 + index, reader grant,
    column info, catalog dataset record, quality score.

    Returns the created Dataset record.
    """
    table_name, collision_warning = await get_catalog_port().generate_table_name(
        name, session
    )
    if collision_warning:
        logger.info("layer.table_name_collision", warning=collision_warning)

    tenant_id = current_tenant_var.get()
    data_schema = tenant_data_schema(tenant_id)
    reader_role = tenant_reader_role(tenant_id)
    table_ref = get_catalog_port().quote_table(table_name, schema=data_schema)

    # Checked HERE, not only in the request schema. This value is
    # interpolated into DDL, and the schema validator only guards the one route
    # that reaches this function today. Case-insensitive because direct callers
    # pass the PostGIS spelling ("POINT") while the route passes the schema's
    # ("Point"); both reach the same six tokens.
    if geometry_type.upper() not in {t.upper() for t in ALLOWED_GEOMETRY_TYPES}:
        raise ValueError(f"Geometry type {geometry_type!r} is not allowed.")

    col_defs = "gid SERIAL PRIMARY KEY, geom geometry({geom_type}, 4326)".format(
        geom_type=geometry_type,
    )
    if columns:
        seen_columns: set[str] = set()
        for col in columns:
            if not COLUMN_NAME_RE.match(col.name):
                raise ValueError(f"Invalid column name: {col.name!r}")
            if col.name in seen_columns:
                raise ValueError(f"Column {col.name!r} is defined more than once.")
            seen_columns.add(col.name)
            pg_type = ALLOWED_COLUMN_TYPES[col.type]
            col_defs += f", {quote_ident_for_text(col.name)} {pg_type}"

    ddl = f"CREATE TABLE {table_ref} ({col_defs})"
    # codeql[py/sql-injection] geometry_type is allowlisted above; column names match COLUMN_NAME_RE and types come from ALLOWED_COLUMN_TYPES; table via quote_table
    await session.execute(text(ddl))

    # Adds geom_4326 and its index; source is already 4326, so the copy needs
    # no ST_Transform.
    await get_catalog_port().add_4326_column(
        session, table_name, 4326, schema=data_schema
    )

    await get_catalog_port().grant_reader_access(
        session,
        table_name,
        schema=data_schema,
        role=reader_role,
    )

    column_info = await get_catalog_port().get_column_info(
        session, table_name, schema=data_schema
    )

    from app.modules.catalog.datasets.domain.schemas import IngestionResult

    dataset = await create_dataset(
        session,
        table_name=table_name,
        title=name,
        created_by=created_by,
        summary=description,
        visibility="private",
        ingestion=IngestionResult(
            srid=4326,
            geometry_type=geometry_type.upper(),
            feature_count=0,
            column_info=column_info,
            source_format="created",
        ),
    )

    quality_score = await get_catalog_port().compute_quality_score(
        session,
        table_name,
        column_info,
        dataset,
        schema=data_schema,
    )
    dataset.quality_detail = quality_score
    await session.flush()

    return dataset


async def column_version(
    session: AsyncSession, dataset: Dataset, column_name: str
) -> str | None:
    """Bind a drop preview to the physical column and all live data edits."""
    if not COLUMN_NAME_RE.fullmatch(column_name) or column_name in RESERVED_COLUMNS:
        return None
    # Binding the tenant schema selects its reader, which has no catalog
    # grants. Resolve the namespace before reading the dataset revision.
    namespace_oid = await session.scalar(
        text("SELECT oid FROM pg_namespace WHERE nspname = :schema"),
        {"schema": tenant_data_schema(current_tenant_var.get())},
    )
    # A domain change can preserve the base type, and a scale change can
    # round stored values without changing the declared type OID.
    result = await session.execute(
        text(
            "SELECT a.attrelid, a.attnum, a.atttypid, a.atttypmod, d.data_revision "
            "FROM catalog.datasets d "
            "JOIN pg_class c ON c.relnamespace = :namespace_oid AND c.relname = d.table_name "
            "JOIN pg_attribute a ON a.attrelid = c.oid "
            "WHERE d.id = :dataset_id AND d.table_name = :table "
            "AND a.attname = :column AND a.attnum > 0 AND NOT a.attisdropped"
        ),
        {
            "namespace_oid": namespace_oid,
            "dataset_id": dataset.id,
            "table": dataset.table_name,
            "column": column_name,
        },
    )
    identity = result.one_or_none()
    if identity is None:
        return None
    binding = (str(dataset.id), dataset.table_name, column_name, *identity)
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()


async def count_maps_referencing_column(
    session: AsyncSession, dataset_id: uuid.UUID, column_name: str
) -> int:
    """Count distinct saved maps that reference the column.

    The count is approximate. It includes quoted names in this dataset's
    layer and dashboard widget settings, plus {column} placeholders in
    popup titles, label text and icon names.
    """
    if not COLUMN_NAME_RE.match(column_name):
        return 0
    pattern = f'%"{escape_ilike(column_name)}"%'
    result = await session.execute(
        text(
            "SELECT COUNT(DISTINCT map_id) FROM ("
            "SELECT map_id FROM catalog.map_layers "
            "WHERE dataset_id = :ds AND ("
            "COALESCE(style_config::text, '') LIKE :pat ESCAPE '\\' "
            "OR COALESCE(paint::text, '') LIKE :pat ESCAPE '\\' "
            "OR COALESCE(layout::text, '') LIKE :pat ESCAPE '\\' "
            "OR COALESCE(\"filter\"::text, '') LIKE :pat ESCAPE '\\' "
            "OR COALESCE(label_config::text, '') LIKE :pat ESCAPE '\\' "
            "OR COALESCE(popup_config::text, '') LIKE :pat ESCAPE '\\' "
            "OR (jsonb_typeof(popup_config -> 'expression') = 'string' "
            "AND strpos(popup_config ->> 'expression', :token) > 0) "
            "OR (jsonb_typeof(layout -> 'text-field') = 'string' "
            "AND strpos(layout ->> 'text-field', :token) > 0) "
            "OR (jsonb_typeof(layout -> 'icon-image') = 'string' "
            "AND strpos(layout ->> 'icon-image', :token) > 0)) "
            "UNION "
            "SELECT m.id FROM catalog.maps m "
            "JOIN catalog.map_layers ml ON ml.map_id = m.id AND ml.dataset_id = :ds "
            "CROSS JOIN LATERAL jsonb_array_elements("
            "CASE WHEN jsonb_typeof(m.dashboard_config -> 'widgets') = 'array' "
            "THEN m.dashboard_config -> 'widgets' ELSE '[]'::jsonb END) AS w "
            "WHERE w ->> 'layer_id' = ml.id::text "
            "AND w::text LIKE :pat ESCAPE '\\'"
            ") AS refs(map_id)"
        ).bindparams(ds=dataset_id, pat=pattern, token=f"{{{column_name}}}")
    )
    return int(result.scalar_one())


async def add_column(
    session: AsyncSession,
    dataset: Dataset,
    column_name: str,
    column_type: str,
) -> list[dict]:
    """Add a column to an existing layer's PostGIS table.

    Validates the table name, column name, and column type before executing
    ALTER TABLE. Refreshes column_info from information_schema afterwards.
    """
    get_catalog_port().validate_table_name(dataset.table_name)

    if not COLUMN_NAME_RE.match(column_name):
        raise ValueError(
            f"Column name {column_name!r} must start with a lowercase letter "
            "and contain only lowercase letters, digits, and underscores "
            "(max 63 chars)."
        )
    if column_name in RESERVED_COLUMNS:
        raise ValueError(f"Column name {column_name!r} is reserved and cannot be used.")

    if column_type not in ALLOWED_COLUMN_TYPES:
        raise ValueError(
            f"Column type {column_type!r} is not allowed. "
            f"Allowed types: {sorted(ALLOWED_COLUMN_TYPES.keys())}"
        )

    existing_names = {c["name"] for c in (dataset.column_info or [])}
    if column_name in existing_names:
        raise ValueError(f"Column {column_name!r} already exists on this layer.")

    pg_type = ALLOWED_COLUMN_TYPES[column_type]

    table_ref = get_catalog_port().quote_table(dataset.table_name)
    ddl = f"ALTER TABLE {table_ref} ADD COLUMN {quote_ident_for_text(column_name)} {pg_type}"
    # codeql[py/sql-injection] column matches COLUMN_NAME_RE, is not reserved, and is quoted by quote_ident_for_text; pg_type comes from ALLOWED_COLUMN_TYPES; table via quote_table
    await _alter_data_table(session, text(ddl))
    await refuse_retention_column_change(session, dataset, column_name)

    column_info = await get_catalog_port().get_column_info(session, dataset.table_name)
    # Scan, then lock, then assign — the scan needs neither
    # catalog row, and the lock must follow the ALTER since the reupload swap
    # takes its data-table ACCESS EXCLUSIVE before its catalog rows.
    quality_detail = await _compute_quality_detail(session, dataset, column_info)
    await lock_catalog_rows_for_write(session, dataset)
    column_info = await _keep_source_names(session, dataset, column_info)
    dataset.column_info = column_info
    dataset.quality_detail = quality_detail
    if await _follow_column_change(session, dataset, column_info, None, column_name):
        # Advance the metadata token even for the record's last editor, so a
        # conditional metadata save holding the old list is refused.
        dataset.record.updated_at = func.now()

    # (dataset_id, field_name) is unique, so re-adding a
    # previously dropped name must revive the historical is_current=False row
    # instead of inserting a duplicate (UniqueViolation -> 500).
    new_col = next((c for c in column_info if c["name"] == column_name), None)
    if new_col:
        data_type = new_col.get("type", "")
        result = await session.execute(
            select(AttributeMetadata).where(
                AttributeMetadata.dataset_id == dataset.id,
                AttributeMetadata.field_name == column_name,
            )
        )
        am = result.scalar_one_or_none()
        if am is None:
            am = AttributeMetadata(
                dataset_id=dataset.id,
                field_name=column_name,
                title=get_catalog_port().humanize_column_name(column_name),
            )
            session.add(am)
        am.data_type = data_type
        # The revive path (drop → re-add the same name) must not overwrite
        # user-customized inferred fields with fresh inference while
        # user_modified_fields still claims the customization. Honor it.
        user_modified = set(am.user_modified_fields or [])
        if "units" not in user_modified:
            am.units = get_catalog_port().infer_units(column_name)
        if "semantic_role" not in user_modified:
            am.semantic_role = get_catalog_port().infer_semantic_role(
                column_name, data_type
            )
        if "domain_type" not in user_modified:
            am.domain_type = get_catalog_port().infer_domain_type(data_type)
        am.ordinal_position = new_col.get("ordinal_position")
        am.is_nullable = new_col.get("is_nullable")
        am.is_current = True

    await session.flush()

    return column_info


async def rename_column(
    session: AsyncSession,
    dataset: Dataset,
    column_name: str,
    new_name: str,
    *,
    actor: Identity,
) -> tuple[list[dict], int, int]:
    """Rename a column on an existing layer's PostGIS table, and in the saved
    maps that read it.

    Returns the columns, how many maps were rewritten and how many still use
    the old name (``rename_column_on_maps``).

    Validates names, rejects reserved columns, and ensures the destination
    name is not already in use. Refreshes ``column_info`` and migrates the
    matching ``AttributeMetadata`` row to the new name afterwards.

    Names retained by removed attribute metadata cannot be rename targets;
    preserving both histories requires distinct names.
    """
    get_catalog_port().validate_table_name(dataset.table_name)

    if not COLUMN_NAME_RE.match(column_name):
        raise ValueError(f"Column name {column_name!r} is not a valid column name.")
    if not COLUMN_NAME_RE.match(new_name):
        raise ValueError(f"Column name {new_name!r} is not a valid column name.")
    if column_name in RESERVED_COLUMNS:
        raise ValueError(f"Column {column_name!r} is reserved and cannot be renamed.")
    if new_name in RESERVED_COLUMNS:
        raise ValueError(f"Column {new_name!r} is reserved and cannot be used.")
    if column_name == new_name:
        raise ValueError("New column name must differ from the current name.")

    existing_names = {c["name"] for c in (dataset.column_info or [])}
    if column_name not in existing_names:
        raise ValueError(f"Column {column_name!r} does not exist on this layer.")
    if new_name in existing_names:
        raise ValueError(f"Column {new_name!r} already exists on this layer.")

    retained_attribute = await session.scalar(
        select(AttributeMetadata.id).where(
            AttributeMetadata.dataset_id == dataset.id,
            AttributeMetadata.field_name == new_name,
            AttributeMetadata.is_current.is_(False),
        )
    )
    if retained_attribute is not None:
        raise ValueError(
            f"Column name {new_name!r} has retained metadata from a removed column. "
            "Choose a different name to preserve that metadata."
        )

    table_ref = get_catalog_port().quote_table(dataset.table_name)
    ddl = f"ALTER TABLE {table_ref} RENAME COLUMN {quote_ident_for_text(column_name)} TO {quote_ident_for_text(new_name)}"
    # codeql[py/sql-injection] both names match COLUMN_NAME_RE, are not reserved, and are quoted by quote_ident_for_text; the old one exists on the layer; table via quote_table
    await _alter_data_table(session, text(ddl))
    await refuse_retention_column_change(session, dataset, column_name, new_name)

    column_info = await get_catalog_port().get_column_info(session, dataset.table_name)
    # Lock follows the ALTER — the reupload swap takes its
    # data-table ACCESS EXCLUSIVE before its catalog rows.
    held = await lock_maps_on_dataset(session, dataset.id)
    await lock_catalog_rows_for_write(session, dataset)
    column_info = await _keep_source_names(
        session, dataset, column_info, {column_name: new_name}
    )
    dataset.column_info = column_info
    if await _follow_column_change(
        session, dataset, column_info, column_name, new_name
    ):
        # Advance the metadata token even for the record's last editor, so a
        # conditional metadata save holding the old list is refused.
        dataset.record.updated_at = func.now()

    # Keep the cached sample-values snapshot keyed by the new
    # name; the builder reads this dict and an old-name entry looks like an
    # empty column after a rename.
    if dataset.sample_values and column_name in dataset.sample_values:
        samples = dict(dataset.sample_values)
        samples[new_name] = samples.pop(column_name)
        dataset.sample_values = samples

    # Migrate in place so attribute history follows the rename, not orphaned.
    result = await session.execute(
        select(AttributeMetadata).where(
            AttributeMetadata.dataset_id == dataset.id,
            AttributeMetadata.field_name == column_name,
            AttributeMetadata.is_current.is_(True),
        )
    )
    am = result.scalar_one_or_none()
    if am:
        port = get_catalog_port()
        if "title" not in (am.user_modified_fields or []) and am.title == (
            port.humanize_column_name(column_name)
        ):
            am.title = port.humanize_column_name(new_name)
        am.field_name = new_name

    await session.flush()
    updated, left = await rename_column_on_maps(
        session, dataset.id, column_name, new_name, held=held, actor=actor
    )
    await session.flush()
    return column_info, updated, left


async def alter_column_type(
    session: AsyncSession,
    dataset: Dataset,
    column_name: str,
    new_type: str,
) -> list[dict]:
    """Change a column's type on an existing layer's PostGIS table.

    Uses ``ALTER COLUMN ... TYPE ... USING column::TYPE`` so PostgreSQL applies
    the standard cast — incompatible existing values raise the underlying
    Postgres error and abort the transaction.
    """
    get_catalog_port().validate_table_name(dataset.table_name)

    if not COLUMN_NAME_RE.match(column_name):
        raise ValueError(f"Column name {column_name!r} is not a valid column name.")
    if column_name in RESERVED_COLUMNS:
        raise ValueError(
            f"Column {column_name!r} is reserved and its type cannot be altered."
        )
    if new_type not in ALLOWED_COLUMN_TYPES:
        raise ValueError(
            f"Column type {new_type!r} is not allowed. "
            f"Allowed types: {sorted(ALLOWED_COLUMN_TYPES.keys())}"
        )

    existing = {c["name"]: c for c in (dataset.column_info or [])}
    if column_name not in existing:
        raise ValueError(f"Column {column_name!r} does not exist on this layer.")

    # The retype can rewrite the table, and a failing cast would hide the
    # conflict, so refuse early too; the check after the ALTER still holds.
    await refuse_retention_column_change(session, dataset, column_name)
    pg_type = ALLOWED_COLUMN_TYPES[new_type]
    table_ref = get_catalog_port().quote_table(dataset.table_name)
    ddl = (
        f"ALTER TABLE {table_ref} ALTER COLUMN {quote_ident_for_text(column_name)} TYPE {pg_type} "
        f"USING {quote_ident_for_text(column_name)}::{pg_type}"
    )
    # codeql[py/sql-injection] column exists on the layer and is quoted by quote_ident_for_text; pg_type comes from ALLOWED_COLUMN_TYPES; table via quote_table
    await _alter_data_table(session, text(ddl))
    await refuse_retention_column_change(session, dataset, column_name)

    column_info = await get_catalog_port().get_column_info(session, dataset.table_name)
    # Scan, then lock, then assign — the scan needs neither
    # catalog row, and the lock must follow the ALTER since the reupload swap
    # takes its data-table ACCESS EXCLUSIVE before its catalog rows.
    quality_detail = await _compute_quality_detail(session, dataset, column_info)
    new_col = next((c for c in column_info if c["name"] == column_name), None)
    samples = await sample_example_values(
        session, dataset.table_name, column_name, (new_col or {}).get("type")
    )
    await lock_catalog_rows_for_write(session, dataset)
    column_info = await _keep_source_names(session, dataset, column_info)
    dataset.column_info = column_info
    dataset.quality_detail = quality_detail
    if dataset.sample_values is not None:
        kept = {k: v for k, v in dataset.sample_values.items() if k != column_name}
        dataset.sample_values = {**kept, column_name: samples} if samples else kept

    # Refresh AttributeMetadata.data_type so quality metrics + UI labels match.
    result = await session.execute(
        select(AttributeMetadata).where(
            AttributeMetadata.dataset_id == dataset.id,
            AttributeMetadata.field_name == column_name,
            AttributeMetadata.is_current.is_(True),
        )
    )
    am = result.scalar_one_or_none()
    if am:
        am.example_values = samples
        if new_col:
            am.data_type = new_col.get("type", am.data_type)
            if "domain_type" not in (am.user_modified_fields or []):
                am.domain_type = get_catalog_port().infer_domain_type(am.data_type)

    await session.flush()
    return column_info


class ColumnChanged(ValueError):
    """The column or dataset no longer matches the drop preview."""

    code = "column_changed"

    def __init__(self) -> None:
        super().__init__(
            "The column or dataset changed. Review the latest data before removing the column."
        )


async def _check_drop_version(
    session: AsyncSession, dataset: Dataset, column_name: str, expected: str
) -> None:
    # Take the ALTER's lock before comparing. This waits out replacements and
    # live edits (including their revision bumps) without holding catalog rows.
    table = get_catalog_port().quote_table(dataset.table_name)
    try:
        await bounded_row_lock(
            session,
            # codeql[py/sql-injection] table via quote_table
            text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"),
            message=_TABLE_BUSY,
        )
    except DBAPIError as exc:
        if sqlstate(exc) not in TABLE_ABSENT:
            raise
        raise ColumnChanged() from exc
    if await column_version(session, dataset, column_name) != expected:
        raise ColumnChanged()


async def drop_column(
    session: AsyncSession,
    dataset: Dataset,
    column_name: str,
    *,
    expected_column_version: str | None = None,
) -> list[dict]:
    """Drop a column from an existing layer's PostGIS table.

    Validates the table name, column name (rejects reserved columns),
    and verifies the column exists before executing ALTER TABLE.
    Refreshes column_info from information_schema afterwards.
    """
    get_catalog_port().validate_table_name(dataset.table_name)

    if not COLUMN_NAME_RE.match(column_name):
        raise ValueError(f"Column name {column_name!r} is not a valid column name.")

    if column_name in RESERVED_COLUMNS:
        raise ValueError(f"Column {column_name!r} is reserved and cannot be removed.")

    existing_names = {c["name"] for c in (dataset.column_info or [])}
    if column_name not in existing_names:
        if expected_column_version is not None:
            raise ColumnChanged()
        raise ValueError(f"Column {column_name!r} does not exist on this layer.")

    if expected_column_version is not None:
        await _check_drop_version(
            session, dataset, column_name, expected_column_version
        )

    table_ref = get_catalog_port().quote_table(dataset.table_name)
    ddl = f"ALTER TABLE {table_ref} DROP COLUMN {quote_ident_for_text(column_name)}"
    # codeql[py/sql-injection] column matches COLUMN_NAME_RE, is not reserved, exists on the layer, and is quoted by quote_ident_for_text; table via quote_table
    await _alter_data_table(session, text(ddl))
    await refuse_retention_column_change(session, dataset, column_name)

    column_info = await get_catalog_port().get_column_info(session, dataset.table_name)
    # Scan, then lock, then assign — the scan needs neither
    # catalog row, and the lock must follow the ALTER since the reupload swap
    # takes its data-table ACCESS EXCLUSIVE before its catalog rows.
    quality_detail = await _compute_quality_detail(session, dataset, column_info)
    await lock_catalog_rows_for_write(session, dataset)
    column_info = await _keep_source_names(session, dataset, column_info)
    dataset.column_info = column_info
    dataset.quality_detail = quality_detail
    if await _follow_column_change(session, dataset, column_info, column_name, None):
        # Advance the metadata token even for the record's last editor, so a
        # conditional metadata save holding the old list is refused.
        dataset.record.updated_at = func.now()

    # Drop the removed column's cached sample values too.
    if dataset.sample_values and column_name in dataset.sample_values:
        samples = dict(dataset.sample_values)
        samples.pop(column_name)
        dataset.sample_values = samples

    # Filter on is_current like rename/alter do — a
    # drop→re-add→drop of the same name leaves historical rows, and an
    # unfiltered scalar_one_or_none() would raise MultipleResultsFound (500).
    result = await session.execute(
        select(AttributeMetadata).where(
            AttributeMetadata.dataset_id == dataset.id,
            AttributeMetadata.field_name == column_name,
            AttributeMetadata.is_current.is_(True),
        )
    )
    am = result.scalar_one_or_none()
    if am:
        am.is_current = False

    await session.flush()

    return column_info
