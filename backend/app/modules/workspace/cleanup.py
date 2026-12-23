"""Deleting the files of workspace exports: one export on request, and a
periodic sweep of those past ``expires_at``.

An export's file rows can name live rasters, story images and icons of the
catalog, so only keys under the export's own prefix are deleted, never a key a
file row names. The export's row stays, so ``last_export`` and the status stay
readable.

Lives under ``modules/`` because it writes audit rows; the worker finds the
periodic task through ``task_app.import_paths``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing

import structlog
from sqlalchemy import Uuid, any_, bindparam, delete, func, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import WORKSPACE_TRANSFER_ENABLED
from app.core.tenancy import is_multi_tenant
from app.modules.workspace.export_files import delete_export_prefix, export_prefix
from app.modules.workspace.models import WorkspaceExport, WorkspaceExportFile
from app.modules.workspace.package import _FOLDERS
from app.platform.audit import AuditEvent, audit_emit
from app.platform.storage.local import LocalStorageProvider
from app.platform.storage.provider import get_storage
from app.platform.storage.titiler_url import resolve_current_storage_key
from app.processing.ingest.tasks import task_app

logger = structlog.stdlib.get_logger(__name__)

EXPORTS_PREFIX = "workspace/exports/"
_EXPORT_DIRS = (
    "data",
    "files",
    *(f"objects/{name}" for name in _FOLDERS),
    "objects",
    "",
)


async def remove_export_files(
    db: AsyncSession,
    export_id: uuid.UUID,
    *,
    actor: uuid.UUID | None,
    ip_address: str | None,
    reason: str,
    expired_only: bool = False,
) -> str | None:
    """Delete everything under the export's prefix, then its file rows, and
    mark a ``ready`` export ``expired``. Returns the export's status after.

    ``expired_only`` leaves an export whose ``expires_at`` hasn't passed.
    Storage goes first: if it fails, ``PrefixDeleteError`` leaves the rows,
    and asking again finishes the job. Commits.
    """
    if expired_only:
        due = await db.scalar(
            select(WorkspaceExport.id).where(
                WorkspaceExport.id == export_id,
                WorkspaceExport.status == "ready",
                WorkspaceExport.expires_at <= func.now(),
            )
        )
        await db.rollback()
        if due is None:
            return None
    await delete_export_prefix(export_id)
    await db.execute(
        delete(WorkspaceExportFile).where(WorkspaceExportFile.export_id == export_id)
    )
    expired = (
        await db.execute(
            update(WorkspaceExport)
            .where(WorkspaceExport.id == export_id, WorkspaceExport.status == "ready")
            .values(status="expired")
            .returning(WorkspaceExport.id)
            .execution_options(synchronize_session=False)
        )
    ).first()
    if expired is not None:
        await audit_emit(
            db,
            AuditEvent(
                user_id=actor,
                action="workspace_export.expired",
                resource_type="workspace_export",
                resource_id=export_id,
                details={"reason": reason},
                ip_address=ip_address,
            ),
        )
    current = await db.scalar(
        select(WorkspaceExport.status).where(WorkspaceExport.id == export_id)
    )
    await db.commit()
    return current


async def _export_folder_names() -> AsyncIterator[str]:
    """List the first path components under the exports prefix."""
    from app.platform.storage.s3 import S3StorageProvider

    physical = resolve_current_storage_key(EXPORTS_PREFIX)
    storage = get_storage()
    if isinstance(storage, LocalStorageProvider):
        async for name in storage.iter_child_directories(physical):
            yield name
        return
    if not isinstance(storage, S3StorageProvider):
        # Azure can restart from the first page for every folder jump.
        previous = None
        async for page in storage.iter_object_pages(physical):
            for entry in page:
                head = entry.key[len(physical) :].split("/", 1)[0]
                if head != previous:
                    yield head
                    previous = head
        return

    seen: set[str] = set()
    after: str | None = None
    while True:
        head = None
        async with aclosing(
            storage.iter_object_pages(physical, start_after=after)
        ) as pages:
            async for page in pages:
                if page:
                    head = page[0].key[len(physical) :].split("/", 1)[0]
                    break
        if head is None or head in seen:
            return
        seen.add(head)
        yield head
        # Package paths are ASCII, so every key in the folder sorts below this.
        after = f"{physical}{head}/\U0010ffff"


async def _ids_in_storage() -> set[uuid.UUID]:
    """The exports that may have files under their prefix."""
    found: set[uuid.UUID] = set()
    async for head in _export_folder_names():
        try:
            export_id = uuid.UUID(head)
        except ValueError:
            continue
        if str(export_id) == head:
            found.add(export_id)
    return found


async def sweep_exports() -> None:
    """Expire due exports and remove leftovers only for known terminal exports."""
    from app.core.db import async_session

    async with async_session() as db:
        due = list(
            await db.scalars(
                select(WorkspaceExport.id)
                .where(
                    WorkspaceExport.status == "ready",
                    WorkspaceExport.expires_at <= func.now(),
                )
                .order_by(WorkspaceExport.expires_at)
            )
        )
        await db.rollback()
        for export_id in due:
            try:
                await remove_export_files(
                    db,
                    export_id,
                    actor=None,
                    ip_address=None,
                    reason="expired",
                    expired_only=True,
                )
            except Exception as exc:  # broad: one export must not stop the rest
                await db.rollback()
                logger.warning(
                    "workspace_export_expiry_failed",
                    export_id=str(export_id),
                    failure=type(exc).__name__,
                )

        stored = await _ids_in_storage()
        if not stored:
            return
        stored_ids = bindparam("stored_ids", list(stored), type_=ARRAY(Uuid))
        terminal = sorted(
            await db.scalars(
                select(WorkspaceExport.id).where(
                    WorkspaceExport.id == any_(stored_ids),
                    WorkspaceExport.status.in_(
                        ("failed", "refused", "cancelled", "expired")
                    ),
                )
            )
        )
        await db.rollback()
        storage = get_storage()
        for export_id in terminal:
            try:
                await delete_export_prefix(export_id)
                if isinstance(storage, LocalStorageProvider):
                    physical = resolve_current_storage_key(export_prefix(export_id))
                    await storage.remove_empty_directories(
                        physical + name for name in _EXPORT_DIRS
                    )
            except Exception as exc:  # broad: the next sweep tries again
                logger.warning(
                    "workspace_export_leftovers_failed",
                    export_id=str(export_id),
                    failure=type(exc).__name__,
                )


@task_app.periodic(cron="41 * * * *", periodic_id="workspace-export-cleanup")
@task_app.task(
    queue="ingest",
    retry=0,
    # queueing_lock keeps one run waiting; lock keeps two from running at once.
    queueing_lock="workspace-export-cleanup",
    lock="workspace-export-cleanup",
)
async def clean_up_workspace_exports(timestamp: int | None = None) -> None:
    """Delete the files of expired workspace exports. Does nothing while
    workspace transfer is off, or in ``multi_tenant`` mode, which it refuses."""
    if not WORKSPACE_TRANSFER_ENABLED or is_multi_tenant():
        return
    await sweep_exports()
