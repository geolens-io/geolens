"""Admin actions on a published job whose archive is held for review."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_client_ip, get_db
from app.core.identity import Identity
from app.modules.auth.dependencies import require_permission
from app.platform.jobs.archive_hold import (
    admitted_job,
    release_held_archive,
    retry_held_archive,
)
from app.platform.jobs.schemas import ArchiveHoldResponse, ArchiveReleaseRequest
from app.standards.ogc.errors import CONFLICT_RESPONSE, NOT_FOUND_RESPONSE

router = APIRouter()

_RESPONSES = {404: NOT_FOUND_RESPONSE, 409: CONFLICT_RESPONSE}


@router.post(
    "/jobs/{job_id}/archive/retry",
    response_model=ArchiveHoldResponse,
    responses=_RESPONSES,
    summary="Retry the archive of a job held for review",
)
async def retry_job_archive(
    job_id: uuid.UUID,
    request: Request,
    user: Identity = Depends(require_permission("manage_users")),
    db: AsyncSession = Depends(get_db),
) -> ArchiveHoldResponse:
    """Owe the archive of a job held for review again, and try it now.

    Only when the job's row names the archive key and its staged upload, or a
    whole archive, is there; otherwise the job stays held, unchanged. Answers
    the job's archive state, with `already` true when nothing changed: a job
    no longer held answers `not_held` or `released`, and one whose archive is
    owed answers `owed`. After the archive runs the job answers `archived`, or
    `owed` when the copy failed; 404 when the job or its dataset went
    meanwhile. A store that can't answer gets 503
    `archive_storage_unavailable`.
    """
    job, dataset = await admitted_job(db, job_id, user)
    return await retry_held_archive(db, job, dataset, user, get_client_ip(request))


@router.post(
    "/jobs/{job_id}/archive/release",
    response_model=ArchiveHoldResponse,
    responses=_RESPONSES,
    summary="Release the staged upload of a job held for review",
)
async def release_job_archive(
    job_id: uuid.UUID,
    body: ArchiveReleaseRequest,
    request: Request,
    user: Identity = Depends(require_permission("manage_users")),
    db: AsyncSession = Depends(get_db),
) -> ArchiveHoldResponse:
    """Accept that a held job's original may be lost, and stop keeping its upload.

    `confirm_title` must be the dataset's title (400 `title_mismatch`). The
    request deletes nothing and changes nothing else about the dataset. Once
    it commits, the stale-job sweep and the retention purge stop keeping the
    job's staged upload and delete it as they would any other job's. Audited
    as `job.archive_release`.

    Storage is checked first. A whole archive under the job's key is
    confirmed instead, answering `archived`. An upload a retry could archive
    gets 409 `original_readable`. Any other upload storage can still read
    gets 409 `upload_readable` with its `locations`, each saying whether the
    cleanup sweeps delete it, and a `token`; send that token back as
    `readable_upload_token` to release it. A token that no longer matches the
    files gets 409 `upload_readable` again. A job not held for review answers its
    state with `already` true, or 409 `archive_owed` while its archive is
    owed. A store or filesystem that can't say whether a file is there gets
    503 `archive_storage_unavailable`; a staging volume that isn't mounted
    looks empty, so check the mount before releasing an `original_missing`
    job.
    """
    job, dataset = await admitted_job(db, job_id, user)
    return await release_held_archive(
        db,
        job,
        dataset,
        user,
        body.confirm_title,
        get_client_ip(request),
        readable_upload_token=body.readable_upload_token,
    )
