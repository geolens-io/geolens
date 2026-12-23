"""Facts about this server that exports and imports both need."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models import AppSetting
from app.modules.workspace.models import WorkspaceExport
from app.platform.extensions import LastWorkspaceExport

INSTANCE_ID_KEY = "workspace_instance_id"


async def read_instance_id(session: AsyncSession) -> uuid.UUID | None:
    """The random id this server writes into its packages, or None before its first export."""
    value = await session.scalar(
        select(AppSetting.value).where(AppSetting.key == INSTANCE_ID_KEY)
    )
    return None if value is None else uuid.UUID(value["id"])


async def last_export(
    session: AsyncSession, *, other_than: uuid.UUID
) -> LastWorkspaceExport | None:
    """The latest export that started here, by anyone, other than ``other_than``."""
    row = (
        await session.execute(
            select(
                WorkspaceExport.started_at,
                WorkspaceExport.finished_at,
                WorkspaceExport.failed_at,
            )
            .where(
                WorkspaceExport.started_at.is_not(None),
                WorkspaceExport.id != other_than,
            )
            .order_by(WorkspaceExport.started_at.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return LastWorkspaceExport(
        started_at=row.started_at,
        finished_at=row.finished_at,
        failed_at=row.failed_at,
    )


async def ensure_instance_id(session: AsyncSession) -> uuid.UUID:
    """This server's id, made on first use. Does not commit."""
    await session.execute(
        insert(AppSetting)
        .values(key=INSTANCE_ID_KEY, value={"id": str(uuid.uuid4())})
        .on_conflict_do_nothing()
    )
    stored = await session.scalars(
        select(AppSetting.value).where(AppSetting.key == INSTANCE_ID_KEY)
    )
    return uuid.UUID(stored.one()["id"])
