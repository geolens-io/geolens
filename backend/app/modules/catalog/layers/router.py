"""FastAPI router for layer creation and column management endpoints."""

import uuid

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import AuditEvent, audit_emit
from app.core.db.sqlstate import is_operational, sqlstate
from app.core.identity import Identity
from app.core.record_types import capabilities
from app.core.upload_errors import refusal_detail
from app.modules.auth.dependencies import require_permission
from app.core.dependencies import get_db
from app.modules.catalog.authorization import (
    check_dataset_write_access,
    require_dataset_editing_enabled,
)
from app.modules.catalog.datasets.domain.service import get_dataset
from app.modules.catalog.write_recheck import expect_caller_row
from app.modules.catalog.features.retention import RetentionRefused
from app.modules.catalog.layers.schemas import (
    AddColumnRequest,
    AlterColumnTypeRequest,
    ColumnListResponse,
    ColumnReferencesResponse,
    CreateLayerRequest,
    CreateLayerResponse,
    RenameColumnRequest,
    RenameColumnResponse,
)
from app.modules.catalog.layers.service import (
    ColumnChanged,
    add_column,
    alter_column_type,
    column_version,
    count_maps_referencing_column,
    create_layer,
    drop_column,
    rename_column,
)
from app.platform.cache.provider import get_tile_cache
from app.platform.catalog_locks import record_live_data_write
from app.standards.ogc.errors import ERROR_RESPONSES_WRITE


async def _invalidate_tiles(table_name: str) -> None:
    """Purge the table's cached tiles; call it right after the DDL commits.

    Column DDL changes the attribute set embedded in vector tiles, and the
    purge also tells other tile workers to re-read their dataset snapshot.
    """
    tile_cache = get_tile_cache()
    if tile_cache is not None:
        await tile_cache.invalidate_table(table_name)


logger = structlog.stdlib.get_logger(__name__)


def _require_data_table(dataset) -> None:
    if not capabilities(dataset.record.record_type).feature_table:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This dataset has no data table",
        )


async def _raise_ddl_db_error(db: AsyncSession, exc: DBAPIError, action: str) -> None:
    """Roll back and map a DDL DB error to the right status. Never returns.

    Classified by SQLSTATE like the feature-write path: a bad request is a
    400, an outage a 503.
    """
    await db.rollback()
    if is_operational(exc):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable.",
        )
    # Log the SQLSTATE only; `exc.orig` would expose the driver message to the
    # caller.
    logger.warning(
        "layer.ddl failed", action=action, sqlstate=sqlstate(exc), exc_info=exc
    )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"{action} failed: the database rejected the change.",
    )


async def _raise_column_conflict(
    db: AsyncSession, exc: ColumnChanged | RetentionRefused
) -> None:
    """Roll back a refused column change. Never returns."""
    await db.rollback()
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT, detail=refusal_detail(exc)
    )


layers_router = APIRouter(
    prefix="/layers", tags=["Maps"], responses=ERROR_RESPONSES_WRITE
)


@layers_router.post(
    "/",
    response_model=CreateLayerResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an empty layer",
)
async def create_layer_endpoint(
    body: CreateLayerRequest,
    user: Identity = Depends(require_permission("create_layers")),
    db: AsyncSession = Depends(get_db),
) -> CreateLayerResponse:
    """Create a new empty spatial layer.

    Creates a PostGIS table with a typed geometry column, runs the full
    post-processing pipeline (geom_4326, spatial index, reader grants),
    and registers the layer as a catalog dataset.

    Requires editor or admin role.
    """
    expect_caller_row(db, user)
    try:
        dataset = await create_layer(
            db,
            body.title,
            body.geometry_type,
            user.id,
            columns=body.columns,
            description=body.summary,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    logger.info(
        "layer.create",
        table_name=dataset.table_name,
        user_id=str(user.id),
        geometry_type=body.geometry_type,
    )

    await db.commit()
    await db.refresh(dataset)

    return CreateLayerResponse(
        id=dataset.id,
        title=dataset.record.title,
        table_name=dataset.table_name,
        geometry_type=dataset.geometry_type,
        feature_count=dataset.feature_count or 0,
        visibility=dataset.record.visibility,
        created_at=dataset.record.created_at,
    )


@layers_router.post(
    "/{dataset_id}/columns/",
    response_model=ColumnListResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add a column",
)
async def add_column_endpoint(
    dataset_id: uuid.UUID,
    body: AddColumnRequest,
    user: Identity = Depends(require_permission("create_layers")),
    db: AsyncSession = Depends(get_db),
) -> ColumnListResponse:
    """Add a column to an existing layer."""
    dataset = await get_dataset(db, dataset_id)
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await require_dataset_editing_enabled(db)
    _require_data_table(dataset)

    try:
        columns = await add_column(db, dataset, body.column.name, body.column.type)
    except RetentionRefused as exc:
        await _raise_column_conflict(db, exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except DBAPIError as exc:
        await _raise_ddl_db_error(db, exc, "Add column")

    logger.info(
        "layer.add_column",
        table_name=dataset.table_name,
        column_name=body.column.name,
        column_type=body.column.type,
        user_id=str(user.id),
    )

    dataset.record.updated_by = user.id
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="layer.add_column",
            resource_type="dataset",
            resource_id=dataset_id,
            details={
                "column_name": body.column.name,
                "column_type": body.column.type,
            },
        ),
    )
    await record_live_data_write(db, dataset)
    await db.commit()
    await _invalidate_tiles(dataset.table_name)

    return ColumnListResponse(columns=columns)


@layers_router.patch(
    "/{dataset_id}/columns/{column_name}/name",
    response_model=RenameColumnResponse,
    summary="Rename a column",
)
async def rename_column_endpoint(
    dataset_id: uuid.UUID,
    column_name: str,
    body: RenameColumnRequest,
    user: Identity = Depends(require_permission("create_layers")),
    db: AsyncSession = Depends(get_db),
) -> RenameColumnResponse:
    """Rename a column on an existing layer.

    Saved maps with a layer on the dataset follow in the same transaction:
    styles, filters, labels and popups that read the column get the new name,
    whoever owns the map, and the map's version moves on. Nothing else in the
    map changes. A map whose dashboard reads the column, or with a layer that
    mentions the old name and can't be rewritten, is left whole and counted in
    `maps_not_updated`. Answers 409 while one of the maps is being saved.

    Restoring an older version of the dataset brings back that version's column
    names, and the maps keep the new one, so they no longer match. Renaming the
    column again is refused when the new name still has kept metadata, as it
    normally does. Restore the renamed version while it is kept, or pick the
    column again in each map.
    """
    dataset = await get_dataset(db, dataset_id)
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await require_dataset_editing_enabled(db)
    _require_data_table(dataset)

    try:
        columns, maps_updated, maps_not_updated = await rename_column(
            db, dataset, column_name, body.new_name, actor=user
        )
    except RetentionRefused as exc:
        await _raise_column_conflict(db, exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except DBAPIError as exc:
        await _raise_ddl_db_error(db, exc, "Rename column")

    logger.info(
        "layer.rename_column",
        table_name=dataset.table_name,
        old_name=column_name,
        new_name=body.new_name,
        user_id=str(user.id),
    )

    dataset.record.updated_by = user.id
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="layer.rename_column",
            resource_type="dataset",
            resource_id=dataset_id,
            details={
                "old_name": column_name,
                "new_name": body.new_name,
                "maps_updated": maps_updated,
                "maps_not_updated": maps_not_updated,
            },
        ),
    )
    await record_live_data_write(db, dataset)
    await db.commit()
    await _invalidate_tiles(dataset.table_name)
    return RenameColumnResponse(
        columns=columns,
        maps_updated=maps_updated,
        maps_not_updated=maps_not_updated,
    )


@layers_router.patch(
    "/{dataset_id}/columns/{column_name}/type",
    response_model=ColumnListResponse,
    summary="Change a column's type",
)
async def alter_column_type_endpoint(
    dataset_id: uuid.UUID,
    column_name: str,
    body: AlterColumnTypeRequest,
    user: Identity = Depends(require_permission("create_layers")),
    db: AsyncSession = Depends(get_db),
) -> ColumnListResponse:
    """Change a column's type on an existing layer.

    Postgres performs an implicit ``column::TYPE`` cast; values that cannot be
    cast cause the request to fail and roll back.
    """
    dataset = await get_dataset(db, dataset_id)
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await require_dataset_editing_enabled(db)
    _require_data_table(dataset)

    try:
        columns = await alter_column_type(db, dataset, column_name, body.new_type)
    except RetentionRefused as exc:
        await _raise_column_conflict(db, exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except DBAPIError as exc:
        # The shared classifier, as for add/rename/drop: a connection failure
        # during ALTER TYPE is a 503 and a failed cast ("abc" → integer) a 400.
        # A held table never gets here; the bounded lock answers 409.
        await _raise_ddl_db_error(db, exc, "Type change")

    logger.info(
        "layer.alter_column_type",
        table_name=dataset.table_name,
        column_name=column_name,
        new_type=body.new_type,
        user_id=str(user.id),
    )

    dataset.record.updated_by = user.id
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="layer.alter_column_type",
            resource_type="dataset",
            resource_id=dataset_id,
            details={"column_name": column_name, "new_type": body.new_type},
        ),
    )
    await record_live_data_write(db, dataset)
    await db.commit()
    await _invalidate_tiles(dataset.table_name)
    return ColumnListResponse(columns=columns)


@layers_router.delete(
    "/{dataset_id}/columns/{column_name}",
    response_model=ColumnListResponse,
    summary="Drop a column",
)
async def drop_column_endpoint(
    dataset_id: uuid.UUID,
    column_name: str,
    expected_column_version: str = Query(
        default=None,
        description=(
            "The column_version from the references preview. If the column or "
            "dataset changed, deletion fails with 409 and code column_changed. "
            "Omit to remove the column without checking its version."
        ),
    ),
    user: Identity = Depends(require_permission("create_layers")),
    db: AsyncSession = Depends(get_db),
) -> ColumnListResponse:
    """Remove a column from an existing layer."""
    dataset = await get_dataset(db, dataset_id)
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await require_dataset_editing_enabled(db)
    _require_data_table(dataset)

    try:
        columns = await drop_column(
            db, dataset, column_name, expected_column_version=expected_column_version
        )
    except (ColumnChanged, RetentionRefused) as exc:
        await _raise_column_conflict(db, exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except DBAPIError as exc:
        await _raise_ddl_db_error(db, exc, "Drop column")

    logger.info(
        "layer.drop_column",
        table_name=dataset.table_name,
        column_name=column_name,
        user_id=str(user.id),
    )

    dataset.record.updated_by = user.id
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="layer.drop_column",
            resource_type="dataset",
            resource_id=dataset_id,
            details={"column_name": column_name},
        ),
    )
    await record_live_data_write(db, dataset)
    await db.commit()
    await _invalidate_tiles(dataset.table_name)

    return ColumnListResponse(columns=columns)


@layers_router.get(
    "/{dataset_id}/columns/{column_name}/references",
    response_model=ColumnReferencesResponse,
    summary="Count maps that reference a column",
)
async def column_references_endpoint(
    dataset_id: uuid.UUID,
    column_name: str,
    user: Identity = Depends(require_permission("create_layers")),
    db: AsyncSession = Depends(get_db),
) -> ColumnReferencesResponse:
    """Count saved maps whose layer config references a column.

    The schema editor uses this count before a rename or drop. Map titles are
    omitted because they may belong to other users.
    """
    dataset = await get_dataset(db, dataset_id)
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)

    count = await count_maps_referencing_column(db, dataset_id, column_name)
    version = None
    if capabilities(dataset.record.record_type).feature_table:
        version = await column_version(db, dataset, column_name)
    return ColumnReferencesResponse(map_count=count, column_version=version)
