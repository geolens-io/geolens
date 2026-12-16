"""Retry committed dataset deletes without keeping a DB connection during storage I/O."""

import uuid
from datetime import timedelta

import structlog
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.tenant_session import current_tenant_var
from app.core.pointcloud import pointcloud_prefix
from app.core.record_types import DATASET_RECORD_TYPES
from app.core.tenancy import is_multi_tenant
from app.core.tiles3d import tileset_prefix
from app.platform.jobs.models import DatasetStorageCleanup as Cleanup
from app.platform.jobs.originals_reconcile import dataset_or_job_references_id

log = structlog.get_logger()

FILE_PREFIXES = {
    "tiles3d_dataset": tileset_prefix,
    "pointcloud_dataset": pointcloud_prefix,
}


def managed_prefixes(dataset_id: uuid.UUID, record_type: str) -> tuple[str, ...]:
    """Derive paths from the UUID. A pending row never supplies a storage key."""
    if record_type not in DATASET_RECORD_TYPES:
        raise ValueError("Unsupported dataset type for storage cleanup")
    originals = f"originals/{dataset_id}/"
    if record_type in FILE_PREFIXES:
        return FILE_PREFIXES[record_type](dataset_id), originals
    if record_type == "vrt_dataset":
        return (f"rasters/{dataset_id}/",)
    if record_type == "raster_dataset":
        return f"rasters/{dataset_id}/", originals
    return originals, f"vectors/{dataset_id}/"


async def queue_storage_cleanup(
    db: AsyncSession, dataset_id: uuid.UUID, record_type: str
) -> tuple[str, ...]:
    """Save the intent and measured asset bytes before the delete cascades."""
    prefixes = managed_prefixes(dataset_id, record_type)
    await db.execute(
        text("""
            INSERT INTO catalog.dataset_storage_cleanup
                (dataset_id, record_type, estimated_bytes)
            SELECT :id, :record_type, coalesce(sum(size_bytes), 0)
            FROM catalog.dataset_assets
            WHERE dataset_id = :id AND href LIKE ANY(CAST(:patterns AS text[]))
        """),
        {
            "id": dataset_id,
            "record_type": record_type,
            "patterns": [p + "%" for p in prefixes],
        },
    )
    return prefixes


def _tenant_scope():
    tenant_id = current_tenant_var.get()
    if is_multi_tenant() and not tenant_id:
        raise RuntimeError("Storage cleanup requires tenant context")
    return Cleanup.tenant_id == (uuid.UUID(tenant_id) if tenant_id else None)


async def _referenced(
    db: AsyncSession, dataset_id: uuid.UUID, prefixes: tuple[str, ...]
) -> bool:
    if await dataset_or_job_references_id(db, dataset_id):
        return True
    return bool(
        await db.scalar(
            text("""
            SELECT EXISTS (
                SELECT FROM catalog.dataset_assets WHERE href LIKE ANY(CAST(:patterns AS text[]))
                UNION ALL
                SELECT FROM catalog.datasets WHERE quicklook_256_uri LIKE ANY(CAST(:patterns AS text[]))
                UNION ALL
                SELECT FROM catalog.raster_assets
                WHERE asset_uri LIKE ANY(CAST(:patterns AS text[]))
                   OR quicklook_256_uri LIKE ANY(CAST(:patterns AS text[]))
                   OR quicklook_512_uri LIKE ANY(CAST(:patterns AS text[]))
            )
        """),
            {"patterns": [p + "%" for p in prefixes]},
        )
    )


async def reap_dataset_storage(dataset_id: uuid.UUID) -> None:
    """Claim a committed intent. A crash or partial failure leaves it due again."""
    from app.core.db import async_session
    from app.modules.catalog.datasets.domain.service import reap_managed_storage

    scope = _tenant_scope()
    async with async_session() as db:
        claimed = (
            await db.execute(
                update(Cleanup)
                .where(
                    scope,
                    Cleanup.dataset_id == dataset_id,
                    Cleanup.retry_at <= func.now(),
                )
                .values(retry_at=func.now() + timedelta(minutes=5))
                .returning(Cleanup.record_type, Cleanup.retry_at)
            )
        ).one_or_none()
        if claimed is None:
            return
        prefixes = managed_prefixes(dataset_id, claimed.record_type)
        referenced = await _referenced(db, dataset_id, prefixes)
        await db.commit()
    if referenced:
        log.warning("dataset_storage_cleanup_still_referenced")
        return

    await reap_managed_storage(list(prefixes), current_tenant_var.get())

    async with async_session() as db:
        await db.execute(
            delete(Cleanup).where(
                scope,
                Cleanup.dataset_id == dataset_id,
                Cleanup.retry_at == claimed.retry_at,
            )
        )
        await db.commit()


async def sweep_deleted_storage() -> None:
    """Try the oldest due rows first and report the backlog without identifiers."""
    from app.core.db import async_session

    scope = _tenant_scope()
    async with async_session() as db:
        count, size, age = (
            await db.execute(
                select(
                    func.count(),
                    func.sum(Cleanup.estimated_bytes),
                    func.now() - func.min(Cleanup.created_at),
                ).where(scope)
            )
        ).one()
        if not count:
            return
        log.info(
            "dataset_storage_cleanup_pending",
            count=count,
            estimated_bytes=int(size),
            oldest_seconds=int(age.total_seconds()),
        )
        ids = (
            await db.scalars(
                select(Cleanup.dataset_id)
                .where(scope, Cleanup.retry_at <= func.now())
                .order_by(Cleanup.retry_at)
                .limit(50)
            )
        ).all()
    for dataset_id in ids:
        try:
            await reap_dataset_storage(dataset_id)
        except (
            Exception
        ) as exc:  # broad: a failed check or delete must not strand the rest
            log.warning("dataset_storage_cleanup_failed", error_type=type(exc).__name__)
