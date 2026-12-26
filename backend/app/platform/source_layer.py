"""Which layer of a file a dataset's data came from, and which one replaces it."""

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.jobs.models import IngestJob, published_more_than_sharing


async def recorded_source_layer(
    session: AsyncSession, dataset_id: uuid.UUID
) -> str | None:
    """The layer the dataset's live data was read from, or None when unknown.

    Read from the last completed job that brought in data. A restore names no
    layer, so what came before it doesn't count.
    """
    return await session.scalar(
        select(
            func.coalesce(
                IngestJob.source_layer,
                func.nullif(IngestJob.user_metadata["layer_name"].astext, ""),
            )
        )
        .where(
            IngestJob.dataset_id == dataset_id,
            IngestJob.status == "complete",
            published_more_than_sharing(),
        )
        .order_by(IngestJob.completed_at.desc())
        .limit(1)
    )


def same_layer(layers: Sequence[Any] | None, recorded: str | None) -> str | None:
    """``recorded`` when a file's ``all_layers`` has that layer with features.

    An unknown count passes. A name two layers share doesn't, since GDAL would
    open the first of them.
    """
    counts = [
        layer.get("feature_count")
        for layer in layers or ()
        if layer.get("name") == recorded
    ]
    return recorded if recorded and len(counts) == 1 and counts[0] != 0 else None
