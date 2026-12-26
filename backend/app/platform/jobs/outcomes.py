"""Read the outcomes a worker stored in a job's ``user_metadata``."""

from typing import TypeVar

import structlog
from pydantic import BaseModel, ValidationError

from app.platform.jobs.models import IngestJob

_Outcome = TypeVar("_Outcome", bound=BaseModel)


def stored_outcome(job: IngestJob, key: str, model: type[_Outcome]) -> _Outcome | None:
    """The outcome under ``key``, or None when it is absent or malformed."""
    stored = (job.user_metadata or {}).get(key)
    if stored is None:
        return None
    try:
        return model.model_validate(stored)
    except ValidationError as exc:
        structlog.get_logger().warning(
            "Dropping malformed job outcome",
            job_id=str(job.id),
            outcome=key,
            # The input names a column or a layer.
            errors=exc.errors(include_input=False, include_url=False),
        )
        return None
