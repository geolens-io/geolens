"""Recover a multi-layer dispatch without submitting any more work."""

import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.jobs.models import IngestJob
from app.processing.ingest.schemas import FanOutCommitRequest, FanOutLayerResult


def _fingerprint(request: FanOutCommitRequest) -> str:
    return hashlib.sha256(request.model_dump_json().encode()).hexdigest()


def fan_out_batch(request: FanOutCommitRequest) -> dict[str, str]:
    """Identify one submission, including retries of an all-failed batch."""
    return {"id": str(uuid.uuid4()), "request": _fingerprint(request)}


async def replay_fan_out(
    db: AsyncSession, parent: IngestJob, request: FanOutCommitRequest
) -> list[FanOutLayerResult] | None:
    """Return the original child IDs only for the same upload and operation."""
    batch = (parent.user_metadata or {}).get("fan_out_batch")
    if not isinstance(batch, dict) or batch.get("request") != _fingerprint(request):
        return None

    # The parent claim and each child carry the same batch. An earlier
    # dispatch that failed before handoff has a different batch on this upload.
    metadata = IngestJob.user_metadata
    children = (
        await db.execute(
            select(
                IngestJob.id,
                IngestJob.status,
                IngestJob.started_at,
                metadata["layer_name"].astext.label("layer_name"),
            )
            .where(
                IngestJob.created_by == parent.created_by,
                metadata["fan_out_parent_id"].astext == str(parent.id),
                metadata["fan_out_batch"] == batch,
            )
            .order_by(IngestJob.created_at)
            .limit(len(request.layers) + 1)
        )
    ).all()
    if [child.layer_name for child in children] != [
        layer.layer_name for layer in request.layers
    ]:
        return None

    results = []
    for child in children:
        # Worker failures belong to the pollable job. Only a failure before
        # the claim represents a rejected dispatch.
        refused = child.status == "failed" and child.started_at is None
        results.append(
            FanOutLayerResult(
                layer_name=child.layer_name,
                new_job_id=None if refused else child.id,
                status="failed" if refused else "queued",
                error="queue_unavailable" if refused else None,
            )
        )
    return results
