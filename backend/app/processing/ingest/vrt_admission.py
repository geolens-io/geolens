"""Staging a VRT membership change for its regeneration."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.core.permissions import UPLOAD
from app.platform.extensions import get_processing_port
from app.platform.jobs.models import ADMITTED_CAPABILITY_METADATA_KEY
from app.processing.ingest.service import create_ingest_job


async def stage_vrt_change(
    db: AsyncSession,
    vrt_asset: Any,
    vrt_dataset: Any,
    source_ids: list[str],
    user: Identity,
    lock_rows: Callable[..., Awaitable[None]],
    added_source: uuid.UUID | None = None,
) -> tuple[Any, Any]:
    """Take the VRT's catalog rows through ``lock_rows``, judge ``user``
    again, and stage ``source_ids`` followed by ``added_source`` as
    ``stage_vrt_regeneration`` does. Returns its ``(job, generation)``.

    Raises what a new request would get: 401 for an account, session or key
    that ended, the VRT's own refusal, and 404 for an ``added_source`` the
    caller can no longer read. Does not commit.
    """
    from app.processing.raster.models import RasterAsset

    port = get_processing_port()
    # The job references the caller's account, which an account change takes first.
    await port.recheck_after_locks(db, user, references_caller=True)
    await lock_rows(db, vrt_dataset, raster_asset_cls=RasterAsset)
    if added_source:
        # Its extent lands on the VRT, so reading it is judged again too.
        await port.recheck_after_locks(
            db, user, dataset_reads=[added_source], unreadable_is_missing=True
        )
        source_ids = [*source_ids, str(added_source)]
    else:
        await port.recheck_after_locks(db, user)
    return await stage_vrt_regeneration(db, vrt_asset, vrt_dataset.id, source_ids, user)


async def stage_vrt_regeneration(
    db: AsyncSession,
    vrt_asset: Any,
    dataset_id: uuid.UUID,
    staged_source_ids: list[str],
    user: Identity,
) -> tuple[Any, Any]:
    """Stage ``staged_source_ids`` on a pending generation, mark the VRT
    regenerating and create the job that rebuilds it, recording that it was
    admitted under ``upload``, which both source doors require. Returns
    ``(job, generation)``.

    Call holding the VRT's catalog rows. Does not commit.
    """
    from app.processing.raster.models import VrtGeneration

    generation = VrtGeneration(
        vrt_dataset_id=dataset_id,
        status="pending",
        started_at=datetime.now(timezone.utc),
        source_count=len(staged_source_ids),
        staged_source_ids=staged_source_ids,
        triggered_by=str(user.id),
    )
    db.add(generation)
    await db.flush()
    vrt_asset.status = "regenerating"
    vrt_asset.current_generation_id = generation.id

    job = await create_ingest_job(db, "vrt_regenerate", "", user.id)
    job.dataset_id = dataset_id
    job.user_metadata = {ADMITTED_CAPABILITY_METADATA_KEY: UPLOAD}
    return job, generation
