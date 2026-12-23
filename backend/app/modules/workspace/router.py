"""Administrator routes for workspace exports.

FastAPI reads declared bodies before dependencies run. Document the JSON
body separately so only an authorized request can make us buffer it.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from functools import partial
from typing import Annotated, Any, Literal

import structlog
from cachetools import LRUCache
from fastapi import APIRouter, Depends, Path, Request, Response, status
from fastapi.exceptions import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import release_for_wait, side_session
from app.core.db.sqlstate import is_lock_conflict
from app.core.db.tenant_session import defer_async_with_tenant
from app.core.dependencies import get_client_ip, get_db
from app.core.identity import Identity
from app.core.permissions import TRANSFER_WORKSPACE
from app.modules.audit.service import audit_emit_required
from app.modules.auth.permissions import caller_live, caller_revoked
from app.modules.workspace.access import (
    single_tenant_only,
    transfer_roles,
    workspace_administrator,
)
from app.modules.workspace.approval import refusal_error, review_transfer
from app.modules.workspace.cleanup import remove_export_files
from app.modules.workspace.export_jobs import run_workspace_export
from app.modules.workspace.export_request import (
    DownloadCounts,
    Estimate,
    UnknownSelection,
    add_export,
    estimate,
    policy_request,
    resolve_scope,
    settle_refused_export,
)
from app.modules.workspace.models import (
    ACTIVE_EXPORT_STATUSES,
    EXPORT_STATUSES,
    WorkspaceExport,
    WorkspaceExportFile,
)
from app.modules.workspace.package import ReportObject
from app.modules.workspace.server import last_export
from app.platform.audit import AuditEvent
from app.platform.binary_response import binary_response
from app.platform.extensions import (
    WorkspaceTransferRequest,
    get_workspace_transfer_policy,
)
from app.platform.http.stored_bytes import (
    StoredObjectMissing,
    StoredObjectUnreadable,
    discard_stored_bytes,
    evaluate_preconditions,
    serve_stored_bytes,
)
from app.platform.jobs import ledger
from app.platform.jobs.defer_guard import (
    defer_with_orphan_guard,
    make_ingest_job_failed_rollback,
)
from app.platform.jobs.ledger import Outcome
from app.platform.jobs.models import IngestJob
from app.platform.request_credential import api_key_credential, record_api_key
from app.platform.storage.provider import get_storage
from app.platform.storage.reap import PrefixDeleteError
from app.platform.storage.titiler_url import resolve_current_storage_key
from app.platform.write_fence import caller_admission
from app.processing.export.artifact_cache import strong_etag
from app.standards.ogc.errors import (
    ERROR_RESPONSES_AUTH,
    PRECONDITION_FAILED_RESPONSE,
    PROBLEM_RESPONSE,
    RATE_LIMIT_RESPONSE,
)

logger = structlog.stdlib.get_logger(__name__)

router = APIRouter(
    prefix="/admin/workspace/exports",
    tags=["Workspace"],
    dependencies=[Depends(single_tenant_only)],
    responses={
        **ERROR_RESPONSES_AUTH,
        400: {**PROBLEM_RESPONSE, "description": "Inactive user"},
    },
)
Administrator = Annotated[Identity, Depends(workspace_administrator)]

_TRANSFER_FORBIDDEN = {
    **PROBLEM_RESPONSE,
    "description": (
        "Access denied. A transfer policy refusal includes detail.code and "
        "detail.message, with Retry-After when the policy gives a retry time."
    ),
    "headers": RATE_LIMIT_RESPONSE["headers"],
}

# Positions are int4 in the database.
_MAX_POSITION = 2**31 - 1
_BODY_LIMIT = 1024 * 1024
_MAX_SELECTION = 10_000
_ACTIVE_INDEX = "uq_workspace_exports_active"
_LIVE_QUEUE_ROWS = text(
    "SELECT id FROM catalog.procrastinate_jobs"
    " WHERE args->>'job_id' = :job_id AND status IN ('todo', 'doing')"
)


def coded(code: int, error: str, message: str, **extra: Any) -> HTTPException:
    """An error answer in the workspace routes' ``{"code", "message"}`` shape."""
    return HTTPException(
        status_code=code, detail={"code": error, "message": message, **extra}
    )


def _not_found() -> HTTPException:
    return coded(
        status.HTTP_404_NOT_FOUND,
        "workspace_export_not_found",
        "There is no such workspace export.",
    )


def _wrong_status(current: str) -> HTTPException:
    return coded(
        status.HTTP_409_CONFLICT,
        "workspace_export_status",
        "The export can't take this request in its current status.",
        status=current,
    )


class _ExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid", title="WorkspaceExportRequest")
    selection: list[uuid.UUID] | None = Field(
        default=None, min_length=1, max_length=_MAX_SELECTION
    )
    include_originals: bool = True
    dry_run: bool = False


class WorkspaceExportCounts(BaseModel):
    datasets: int
    maps: int
    stories: int
    files: int
    bytes: int
    owned_by_others: int
    private_to_others: int


class WorkspaceExportEstimate(BaseModel):
    estimate: WorkspaceExportCounts


class WorkspaceExportResult(BaseModel):
    id: uuid.UUID
    status: str = Field(json_schema_extra={"enum": list(EXPORT_STATUSES)})


class WorkspaceExportStarted(WorkspaceExportEstimate):
    id: uuid.UUID
    status: Literal["queued"]
    job_id: uuid.UUID


class WorkspaceExportJob(BaseModel):
    id: uuid.UUID
    status: str
    progress: float | None
    current_step: str | None


class WorkspaceExportError(BaseModel):
    code: str | None
    message: str | None


class WorkspaceExportRefusal(BaseModel):
    code: str
    message: str
    retry_at: datetime | None


class WorkspaceExportStatus(WorkspaceExportResult):
    requested_by: uuid.UUID | None
    selection: list[uuid.UUID] | None
    include_originals: bool
    requested_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    failed_at: datetime | None
    downloaded_at: datetime | None = Field(
        description=(
            "Time the server first accepted a file or byte range (HTTP 200 or 206). "
            "Recorded before sending bytes, even if delivery later fails."
        )
    )
    expires_at: datetime | None
    job: WorkspaceExportJob | None
    error: WorkspaceExportError | None
    refusal: WorkspaceExportRefusal | None
    report: ReportObject | None
    files: int
    manifest_position: int | None
    package_id: str | None


async def _body(request: Request) -> _ExportBody:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _BODY_LIMIT:
            raise coded(
                status.HTTP_413_CONTENT_TOO_LARGE,
                "workspace_body_too_large",
                "The body is larger than 1 MiB.",
            )
        chunks.append(chunk)
    try:
        raw = json.loads(b"".join(chunks) or b"{}")
        return _ExportBody.model_validate(raw)
    except (ValueError, ValidationError):
        raise coded(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "workspace_body_invalid",
            "The body may hold selection, a list of ids, and include_originals "
            "and dry_run, both true or false.",
        ) from None


def _counts(cost: Estimate, requester: uuid.UUID) -> dict[str, int]:
    others = [private for owner, private in cost.owners if owner != requester]
    return {
        "datasets": cost.datasets,
        "maps": cost.maps,
        "stories": cost.stories,
        "files": cost.files,
        "bytes": cost.estimated_bytes,
        "owned_by_others": len(others),
        "private_to_others": sum(others),
    }


async def _active_export(db: AsyncSession) -> uuid.UUID | None:
    return await db.scalar(
        select(WorkspaceExport.id)
        .where(WorkspaceExport.status.in_(ACTIVE_EXPORT_STATUSES))
        .limit(1)
    )


def _active(active: uuid.UUID | None) -> HTTPException:
    """The 409 for a second export, naming the active one when it is known."""
    extra = {} if active is None else {"export_id": str(active)}
    return coded(
        status.HTTP_409_CONFLICT,
        "workspace_export_active",
        "Another workspace export is queued or running. Wait for it to end, "
        "or cancel it.",
        **extra,
    )


async def _recheck_caller(
    db: AsyncSession, caller: uuid.UUID, admission: Any, key_id: uuid.UUID | None
) -> frozenset[str]:
    """The caller's current roles, once the request has finished waiting."""
    if not await db.scalar(select(caller_live(db, caller, admission))):
        raise caller_revoked()
    roles = await transfer_roles(db, caller, key_id)
    if roles is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing permission: {TRANSFER_WORKSPACE}",
        )
    return roles


@router.post(
    "",
    summary="Estimate or start a workspace export",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra={
        "requestBody": {
            "required": False,
            "content": {
                "application/json": {"schema": _ExportBody.model_json_schema()}
            },
        }
    },
    response_model=None,
    responses={
        200: {"model": WorkspaceExportEstimate, "description": "Dry run estimate"},
        202: {"model": WorkspaceExportStarted, "description": "Export queued"},
        403: _TRANSFER_FORBIDDEN,
        409: {
            **PROBLEM_RESPONSE,
            "description": (
                "An export is queued or running (detail.code is workspace_export_active). "
                "When known, detail.export_id identifies that export."
            ),
        },
        413: {**PROBLEM_RESPONSE, "description": "The request body exceeds 1 MiB."},
        422: {
            **PROBLEM_RESPONSE,
            "description": (
                "Invalid body (detail.code is workspace_body_invalid) or unknown "
                "selection (workspace_selection_unknown). For an unknown selection, "
                "detail.ids lists the missing IDs."
            ),
        },
        503: {
            **PROBLEM_RESPONSE,
            "description": (
                "The database or job queue is unavailable. A queue failure "
                "sets detail.code to queue_unavailable."
            ),
        },
    },
)
async def start_export(
    request: Request,
    response: Response,
    user: Administrator,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Start an export of the chosen datasets, maps and stories, or of the
    whole workspace when ``selection`` is left out. ``dry_run`` answers with
    the estimate alone and starts nothing. The optional JSON body may be
    up to 1 MiB. An empty body requests a full export with originals.

    All workspace operations require an administrator with
    ``transfer_workspace``. API keys must have full scope and be sent in
    ``X-Api-Key``."""
    caller = user.id
    admission = caller_admission(user)
    key = api_key_credential(db)
    key_id = key.id if key is not None else None
    # No connection is held while the body arrives.
    await db.rollback()
    body = await _body(request)
    if not body.dry_run:
        active = await _active_export(db)
        if active is not None:
            raise _active(active)
    try:
        scope = await resolve_scope(db, body.selection)
    except UnknownSelection as exc:
        raise coded(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "workspace_selection_unknown",
            "Some selected ids name no dataset, map or story on this server.",
            ids=[str(value) for value in exc.ids],
        ) from None
    cost = await estimate(db, scope, include_originals=body.include_originals)
    counts = _counts(cost, caller)
    if body.dry_run:
        await _recheck_caller(db, caller, admission, key_id)
        await db.rollback()
        response.status_code = status.HTTP_200_OK
        return {"estimate": counts}

    export, job = add_export(
        db,
        requested_by=caller,
        api_key_id=key_id,
        selection=body.selection,
        include_originals=body.include_originals,
    )
    # Taken before the ask: a refusal expires every loaded object.
    export_id, job_id, attempt_id = export.id, job.id, job.attempt_id
    try:
        await db.flush([job])
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if _ACTIVE_INDEX in str(exc.orig):
            raise _active(await _active_export(db)) from None
        raise
    # The insert can wait for another start to finish.
    roles = await _recheck_caller(db, caller, admission, key_id)
    ask = await policy_request(db, export, cost, phase="request", roles=roles)
    ip_address = get_client_ip(request)
    refusal = await review_transfer(
        db,
        ask,
        ip_address=ip_address,
        after_refusal=partial(
            settle_refused_export,
            export_id=export_id,
            job_id=job_id,
            attempt_id=attempt_id,
        ),
    )
    if refusal is not None:
        raise refusal_error(refusal)
    details: dict[str, Any] = {"job_id": str(job_id), **counts}
    if key_id is not None:
        details["api_key_id"] = str(key_id)
    await audit_emit_required(
        db,
        AuditEvent(
            user_id=caller,
            action="workspace_export.requested",
            resource_type="workspace_export",
            resource_id=export_id,
            details=details,
            ip_address=ip_address,
        ),
    )
    await db.commit()

    async def _defer() -> None:
        await defer_async_with_tenant(
            run_workspace_export,
            export_id=str(export_id),
            job_id=str(job_id),
            attempt_id=str(attempt_id),
        )

    await defer_with_orphan_guard(
        _defer,
        rollback=make_ingest_job_failed_rollback(
            job,
            message_prefix="Failed to queue the workspace export",
            ip_address=ip_address,
        ),
        db=db,
        job=job,
    )
    return {
        "id": str(export_id),
        "status": "queued",
        "job_id": str(job_id),
        "estimate": counts,
    }


def _iso(value: Any) -> str | None:
    return None if value is None else value.isoformat()


@router.get(
    "/{export_id}",
    summary="Get the status of a workspace export",
    response_model=None,
    responses={200: {"model": WorkspaceExportStatus}},
)
async def get_export(
    export_id: uuid.UUID, user: Administrator, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    """Status, the job's progress, the report, and how many files there are.
    ``workspace.json`` is the last file, at ``manifest_position``, and its
    SHA-256 is ``package_id``."""
    row = await db.get(WorkspaceExport, export_id)
    if row is None:
        raise _not_found()
    job = None
    if row.job_id is not None:
        job = (
            await db.execute(
                select(
                    IngestJob.status, IngestJob.progress, IngestJob.current_step
                ).where(IngestJob.id == row.job_id)
            )
        ).one_or_none()
    count = await db.scalar(
        select(func.count()).where(WorkspaceExportFile.export_id == export_id)
    )
    package_id = None
    if count:
        package_id = await db.scalar(
            select(WorkspaceExportFile.sha256).where(
                WorkspaceExportFile.export_id == export_id,
                WorkspaceExportFile.position == count - 1,
            )
        )
    error = (
        {"code": row.error_code, "message": row.error_message}
        if row.error_code or row.error_message
        else None
    )
    return {
        "id": str(row.id),
        "status": row.status,
        "requested_by": None if row.requested_by is None else str(row.requested_by),
        "selection": row.selection,
        "include_originals": row.include_originals,
        "requested_at": _iso(row.requested_at),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
        "failed_at": _iso(row.failed_at),
        "downloaded_at": _iso(row.downloaded_at),
        "expires_at": _iso(row.expires_at),
        "job": None
        if job is None
        else {
            "id": str(row.job_id),
            "status": job.status,
            "progress": job.progress,
            "current_step": job.current_step,
        },
        "error": error,
        "refusal": row.refusal,
        "report": None if row.report is None else {"entries": row.report["entries"]},
        "files": count,
        "manifest_position": count - 1 if count else None,
        "package_id": package_id,
    }


class _PackageEstimate(DownloadCounts):
    selection: tuple[uuid.UUID, ...] | None


# The worker freezes counts with the ready package. Keep its selection
# (up to 10,000 ids) and counts, never the policy's answer.
_PACKAGE_ESTIMATES: LRUCache[tuple[uuid.UUID, uuid.UUID], _PackageEstimate] = LRUCache(
    maxsize=64
)


async def _package_estimate(
    db: AsyncSession, export_id: uuid.UUID, requester: uuid.UUID
) -> _PackageEstimate:
    key = (export_id, requester)
    known = _PACKAGE_ESTIMATES.get(key)
    if known is not None:
        return known
    selection, counts = (
        await db.execute(
            select(
                WorkspaceExport.selection,
                WorkspaceExport.report["download_counts"].label("counts"),
            ).where(WorkspaceExport.id == export_id)
        )
    ).one()
    if counts is None:
        raise coded(
            status.HTTP_410_GONE,
            "workspace_file_gone",
            "The export is missing its download counts. Run the export again.",
        )
    known = _PackageEstimate(
        selection=None
        if selection is None
        else tuple(uuid.UUID(value) for value in selection),
        **counts,
    )
    _PACKAGE_ESTIMATES[key] = known
    return known


async def _check_download(
    db: AsyncSession, export_id: uuid.UUID, caller: uuid.UUID
) -> bool:
    """Refuse unavailable exports, otherwise return whether this is the first download."""
    row = (
        await db.execute(
            select(
                WorkspaceExport.requested_by,
                WorkspaceExport.status,
                WorkspaceExport.downloaded_at,
                (WorkspaceExport.expires_at <= func.statement_timestamp()).label(
                    "expired"
                ),
            ).where(WorkspaceExport.id == export_id)
        )
    ).one_or_none()
    if row is None:
        raise _not_found()
    if row.requested_by is None or row.requested_by != caller:
        raise coded(
            status.HTTP_403_FORBIDDEN,
            "workspace_export_not_yours",
            "Only the administrator who asked for this export may download it.",
        )
    if row.status == "expired" or (row.status == "ready" and row.expired):
        raise coded(
            status.HTTP_410_GONE,
            "workspace_export_expired",
            "The export's files were deleted. Run the export again.",
        )
    if row.status != "ready":
        raise _wrong_status(row.status)
    return row.downloaded_at is None


async def _review_download(
    write: AsyncSession,
    export_id: uuid.UUID,
    user: Identity,
    ip_address: str | None,
) -> bool:
    """Judge the caller after the lock wait and return whether a first download is due."""
    caller = user.id
    admission = caller_admission(user)
    key = api_key_credential(write)
    key_id = None if key is None else key.id
    locked = await write.scalar(
        select(WorkspaceExport.id)
        .where(WorkspaceExport.id == export_id)
        .with_for_update()
    )
    if locked is None:
        raise _not_found()
    roles = await _recheck_caller(write, caller, admission, key_id)
    if get_workspace_transfer_policy() is not None:
        ask = WorkspaceTransferRequest(
            kind="export",
            phase="download",
            transfer_id=export_id,
            requester_id=caller,
            roles=roles,
            api_key_id=key_id,
            last_export=await last_export(write, other_than=export_id),
            **await _package_estimate(write, export_id, caller),
        )
        refusal = await review_transfer(write, ask, ip_address=ip_address)
        if refusal is not None:
            raise refusal_error(refusal)
        # The policy can take seconds, and access can end meanwhile.
        await _recheck_caller(write, caller, admission, key_id)
    # Expiry can pass during either the lock wait or the policy review.
    return await _check_download(write, export_id, caller)


_ETAG = {"ETag": {"schema": {"type": "string"}}}
_RANGE_HEADERS = {
    **_ETAG,
    "Accept-Ranges": {"schema": {"type": "string", "enum": ["bytes"]}},
}
_CONTENT_LENGTH = {"Content-Length": {"schema": {"type": "integer", "minimum": 0}}}


@router.get(
    "/{export_id}/files/{position}",
    summary="Download a file from a workspace export",
    response_class=Response,
    # A JSON response schema makes generated clients parse even partial files.
    responses={
        200: {
            **binary_response("Complete file", "application/octet-stream"),
            "headers": {**_RANGE_HEADERS, **_CONTENT_LENGTH},
        },
        206: {
            **binary_response("Requested byte range", "application/octet-stream"),
            "headers": {
                **_RANGE_HEADERS,
                **_CONTENT_LENGTH,
                "Content-Range": {
                    "schema": {"type": "string"},
                    "example": "bytes 0-9/20",
                },
            },
        },
        304: {
            "description": "If-None-Match matches the current file.",
            "headers": _RANGE_HEADERS,
        },
        403: _TRANSFER_FORBIDDEN,
        409: {
            **PROBLEM_RESPONSE,
            "description": "The export is not ready. See detail.status for its state.",
        },
        410: {
            **PROBLEM_RESPONSE,
            "description": (
                "Run the export again. The export expired (detail.code is "
                "workspace_export_expired) or a file or its download metadata "
                "is missing (workspace_file_gone)."
            ),
        },
        412: {**PRECONDITION_FAILED_RESPONSE, "headers": _ETAG},
        416: {
            **PROBLEM_RESPONSE,
            "description": "Invalid or unsatisfiable byte range.",
            "headers": {
                **_RANGE_HEADERS,
                "Content-Range": {
                    "schema": {"type": "string"},
                    "example": "bytes */20",
                },
            },
        },
        502: {**PROBLEM_RESPONSE, "description": "Storage could not read the file."},
    },
    openapi_extra={
        "parameters": [
            {"name": name, "in": "header", "schema": {"type": "string"}}
            for name in ("Range", "If-Range", "If-Match", "If-None-Match")
        ]
    },
)
async def download_file(
    request: Request,
    export_id: uuid.UUID,
    user: Administrator,
    position: Annotated[int, Path(ge=0, le=_MAX_POSITION)],
    db: AsyncSession = Depends(get_db),
) -> Response:
    """One file of a ready export, by its position in ``workspace.json``'s
    ``files``. Only the administrator who asked for the export may download
    it. The approval rule is asked before every request, ranges included.
    Complete files and byte ranges use ``application/octet-stream``, including
    JSON files. The ETag is the file's SHA-256. Use ``Range`` and ``If-Range``
    to resume a download."""
    caller = user.id
    await _check_download(db, export_id, caller)
    file = await db.get(WorkspaceExportFile, (export_id, position))
    if file is None:
        raise coded(
            status.HTTP_404_NOT_FOUND,
            "workspace_file_not_found",
            "The export has no file at this position.",
        )
    key = api_key_credential(db)
    ip_address = get_client_ip(request)
    await release_for_wait(db)

    # Prepare the first chunk without holding a connection. Even a conditional
    # request or a storage error must pass review before we return its result.
    response = refusal = None
    try:
        response = await _prepare_download(request, file)
    except HTTPException as exc:
        refusal = exc
    try:
        async with side_session(holding=db) as write:
            if key is not None:
                record_api_key(write, key)
            first = await _review_download(write, export_id, user, ip_address)
            if first and response is not None and response.status_code in (200, 206):
                await write.execute(
                    update(WorkspaceExport)
                    .where(WorkspaceExport.id == export_id)
                    .values(downloaded_at=func.statement_timestamp())
                )
                details: dict[str, Any] = {"position": position}
                if key is not None:
                    details["api_key_id"] = str(key.id)
                await audit_emit_required(
                    write,
                    AuditEvent(
                        user_id=caller,
                        action="workspace_export.downloaded",
                        resource_type="workspace_export",
                        resource_id=export_id,
                        details=details,
                        ip_address=ip_address,
                    ),
                )
            await write.commit()
    except BaseException:  # broad: Starlette never gets this stream to close
        if response is not None:
            await discard_stored_bytes(response)
        raise
    if refusal is not None:
        raise refusal
    return response


async def _prepare_download(request: Request, file: WorkspaceExportFile) -> Response:
    etag = strong_etag(file.sha256)
    try:
        not_modified = evaluate_preconditions(
            request, etag, changed_detail="The file has changed since that version"
        )
        if not_modified is not None:
            return not_modified
        return await serve_stored_bytes(
            request,
            get_storage(),
            resolve_current_storage_key(file.storage_key),
            total_bytes=file.size,
            media_type="application/octet-stream",
            etag=etag,
            headers={"Cache-Control": "private, no-store"},
            strict=True,
        )
    except StoredObjectMissing:
        raise coded(
            status.HTTP_410_GONE,
            "workspace_file_gone",
            "The file was removed from storage after the export, as when a "
            "raster is replaced. Run the export again.",
            position=file.position,
        ) from None
    except StoredObjectUnreadable:
        logger.warning(
            "workspace_export_file_unreadable",
            export_id=str(file.export_id),
            position=file.position,
        )
        raise coded(
            status.HTTP_502_BAD_GATEWAY,
            "workspace_storage_unavailable",
            "Storage didn't answer. Try again.",
        ) from None


@router.delete(
    "/{export_id}",
    summary="Cancel a workspace export or delete its files",
    response_model=None,
    responses={
        200: {"model": WorkspaceExportResult},
        409: {
            **PROBLEM_RESPONSE,
            "description": "Cancellation failed. See detail.status for the current state.",
        },
        502: {
            **PROBLEM_RESPONSE,
            "description": "Storage could not delete all the files. Retry the request.",
        },
    },
)
async def delete_export(
    request: Request,
    export_id: uuid.UUID,
    user: Administrator,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Cancel a queued or running export, or delete a finished one's files.
    The export's row stays, so its status and report remain readable."""
    caller = user.id
    row = (
        await db.execute(
            select(WorkspaceExport.status, WorkspaceExport.job_id).where(
                WorkspaceExport.id == export_id
            )
        )
    ).one_or_none()
    if row is None:
        raise _not_found()
    if row.status in ACTIVE_EXPORT_STATUSES:
        return await _cancel(db, export_id, row.job_id, caller)
    # No connection is held while storage is walked.
    await db.rollback()
    try:
        current = await remove_export_files(
            db,
            export_id,
            actor=caller,
            ip_address=get_client_ip(request),
            reason="deleted",
        )
    except PrefixDeleteError:
        await db.rollback()
        logger.warning(
            "workspace_export_delete_failed", export_id=str(export_id), exc_info=True
        )
        raise coded(
            status.HTTP_502_BAD_GATEWAY,
            "workspace_storage_unavailable",
            "Some of the export's files couldn't be deleted. Try again.",
        ) from None
    return {"id": str(export_id), "status": current}


async def _cancel(
    db: AsyncSession,
    export_id: uuid.UUID,
    job_id: uuid.UUID | None,
    actor: uuid.UUID,
) -> dict[str, Any]:
    """End the export's job through the ledger, whose hook settles the export
    in the same transaction."""
    job = None if job_id is None else await db.get(IngestJob, job_id)
    if job is None:
        await db.rollback()
        raise _wrong_status("queued")
    try:
        ended = await ledger.cancel(db, job, actor=actor)
    except DBAPIError as exc:
        # The job's own end holds the row: nothing was written.
        if not is_lock_conflict(exc):
            raise
        await db.rollback()
        ended = None
    if ended is None or ended.outcome is not Outcome.LANDED:
        await db.rollback()
        current = await db.scalar(
            select(WorkspaceExport.status).where(WorkspaceExport.id == export_id)
        )
        raise _wrong_status(current or "unknown")
    await db.commit()
    # The job also stops at its next check without this; aborting the queue
    # row only makes that sooner.
    try:
        from app.processing.ingest.tasks import task_app

        try:
            queue_ids = list(
                await db.scalars(_LIVE_QUEUE_ROWS, {"job_id": str(job_id)})
            )
        finally:
            await db.rollback()
        for queue_id in queue_ids:
            await task_app.job_manager.cancel_job_by_id_async(queue_id, abort=True)
    except Exception:  # broad: the cancel is already committed
        logger.warning("workspace_export_abort_failed", export_id=str(export_id))
    return {"id": str(export_id), "status": "cancelled"}
