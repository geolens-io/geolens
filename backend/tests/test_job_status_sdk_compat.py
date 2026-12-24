"""The Python SDK's job status models read a reply holding a field they don't know."""

from __future__ import annotations

import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.platform.jobs.schemas import JobStatusBatchEntry, JobStatusResponse

_SDK_PY_PATH = Path(__file__).resolve().parents[2] / "sdks" / "python"
# The api container mounts backend/ only; host and CI checkouts have the SDK.
if not (_SDK_PY_PATH / "geolens" / "auth.py").is_file():
    pytest.skip("geolens SDK source tree not present", allow_module_level=True)
if str(_SDK_PY_PATH) not in sys.path:
    sys.path.insert(0, str(_SDK_PY_PATH))

from geolens.models.job_status_batch_entry import (  # noqa: E402
    JobStatusBatchEntry as SdkJobStatusBatchEntry,
)
from geolens.models.job_status_response import (  # noqa: E402
    JobStatusResponse as SdkJobStatusResponse,
)

_PAUSED = {"column": "seen_at", "days": 30}


def _replies():
    job = JobStatusResponse(
        id=uuid.uuid4(),
        status="complete",
        dataset_id=uuid.uuid4(),
        source_filename="roads.geojson",
        error_message=None,
        can_retry=False,
        retry_reason=None,
        started_at=None,
        completed_at=None,
        created_at=datetime.now(timezone.utc),
        retention_paused=_PAUSED,
    )
    entry = JobStatusBatchEntry.model_validate(job)
    return [(SdkJobStatusResponse, job), (SdkJobStatusBatchEntry, entry)]


@pytest.mark.parametrize("model,reply", _replies(), ids=["single", "batch"])
def test_an_unknown_field_doesnt_break_a_job_reply(model, reply):
    body = reply.model_dump(mode="json")
    parsed = model.from_dict({**body, "a_later_field": _PAUSED})

    assert parsed.status == "complete"
    assert parsed.retention_paused.to_dict() == _PAUSED
