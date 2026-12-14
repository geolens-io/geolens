"""Recover a multi-layer dispatch without submitting any more work."""

import hashlib
import uuid

import structlog
from pydantic import ValidationError
from sqlalchemy import bindparam, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.jobs.models import IngestJob
from app.processing.ingest.schemas import FanOutCommitRequest, FanOutLayerResult


def _fingerprint(request: FanOutCommitRequest) -> str:
    return hashlib.sha256(request.model_dump_json().encode()).hexdigest()


def fan_out_batch(request: FanOutCommitRequest) -> dict[str, str]:
    """Identify one submission, including retries of an all-failed batch."""
    return {"id": str(uuid.uuid4()), "request": _fingerprint(request)}


async def record_fan_out(
    db: AsyncSession,
    parent_id: uuid.UUID,
    attempt_id: uuid.UUID | None,
    batch: dict[str, str],
    results: list[FanOutLayerResult],
) -> None:
    """Save the ordered dispatch decisions, even for layers without a child row."""
    receipt = {
        **batch,
        "results": [result.model_dump(mode="json") for result in results],
    }
    metadata = IngestJob.user_metadata
    statement = (
        update(IngestJob)
        .where(
            IngestJob.id == parent_id,
            IngestJob.status == "fanned_out",
            IngestJob.attempt_id == attempt_id,
            metadata["fan_out_batch"] == batch,
        )
        .values(
            user_metadata=metadata.op("||", return_type=JSONB)(
                bindparam("receipt", {"fan_out_batch": receipt}, type_=JSONB)
            )
        )
        .returning(IngestJob.id)
        .execution_options(synchronize_session=False)
    )
    try:
        matched = await db.scalar(statement)
        await db.commit()
    except (SQLAlchemyError, TimeoutError) as exc:
        # Accepted children are already durable. Preserve their IDs in the
        # response even if this batch cannot be replayed.
        await db.rollback()
        structlog.get_logger().warning(
            "fan_out_receipt_failed", job_id=str(parent_id), cause=type(exc).__name__
        )
        return
    if matched is None:
        structlog.get_logger().warning("fan_out_receipt_missed", job_id=str(parent_id))


def replay_fan_out(
    parent: IngestJob, request: FanOutCommitRequest
) -> list[FanOutLayerResult] | None:
    """Return a completed dispatch for the same upload and operation."""
    batch = (parent.user_metadata or {}).get("fan_out_batch")
    if not isinstance(batch, dict) or batch.get("request") != _fingerprint(request):
        return None
    saved = batch.get("results")
    if not isinstance(saved, list) or len(saved) != len(request.layers):
        return None
    try:
        return [FanOutLayerResult.model_validate(result) for result in saved]
    except ValidationError:
        return None
