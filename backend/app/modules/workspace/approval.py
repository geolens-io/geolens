"""Asks the registered workspace transfer policy, and records its refusals."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import structlog
from fastapi import HTTPException, status
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.modules.audit.service import audit_emit_required
from app.platform.audit import AuditEvent, report_audit_failure
from app.platform.extensions import (
    WorkspaceTransferPolicy,
    WorkspaceTransferRefusal,
    WorkspaceTransferRequest,
    get_workspace_transfer_policy,
)

logger = structlog.stdlib.get_logger(__name__)

APPROVAL_TIMEOUT_SECONDS = 10
APPROVAL_UNAVAILABLE = "approval_unavailable"

_UNAVAILABLE_MESSAGE = (
    "This server's approval rule didn't give a valid answer, so the transfer "
    "was refused. Try again later, or look in the server log for the cause."
)

# Set on a session's ``info`` while a policy holds it. Its value is the list
# the commit block adds each attempted commit to.
_ASKING = "workspace_transfer_policy_commits"

# The same value for as long as one database transaction lasts. It moves when
# a policy ends the transaction with a statement the session can't see.
_TRANSACTION_START = text("SELECT transaction_timestamp()")


@event.listens_for(Session, "before_commit")
def _refuse_policy_commit(session: Session) -> None:
    commits = session.info.get(_ASKING)
    # A savepoint release fires this too, and a policy may use savepoints.
    if commits is None or session.in_nested_transaction():
        return
    commits.append(True)
    raise RuntimeError("A workspace transfer policy can't commit; core commits.")


async def review_transfer(
    db: AsyncSession,
    request: WorkspaceTransferRequest,
    *,
    ip_address: str | None = None,
    after_refusal: Callable[[AsyncSession, WorkspaceTransferRefusal], Awaitable[None]]
    | None = None,
) -> WorkspaceTransferRefusal | None:
    """Ask the registered policy about one stage; None means go ahead.

    The caller flushes the transfer's row first, so ``db`` is in a transaction
    the policy can refer to it from. Allowed, that transaction is still open:
    the caller adds its audit row and commits, which keeps the policy's writes.

    Refused, everything since the transaction began is rolled back. When the
    policy failed, the session's connection is dropped instead, which also
    drops a query or session setting the policy left on it. The refusal is
    then audited in a transaction of its own, which ``after_refusal`` may write
    to, and committed. A failure there loses that record and is reported like
    any lost audit row; the stage stays refused. When the audit row alone
    fails, ``after_refusal`` still runs and commits.

    The caller must not hold session-level state on ``db`` across the call,
    such as a session advisory lock, a plain ``SET`` or a temporary table: a
    policy that doesn't answer drops the connection, and that state with it.

    The rollback expires every ORM object on ``db``, and dropping the
    connection detaches them, so after a refusal neither the caller nor
    ``after_refusal`` may read one it loaded before. Take what you need from
    ``request``.
    """
    policy = get_workspace_transfer_policy()
    if policy is None:
        return None
    if not db.in_transaction():
        raise RuntimeError("Flush the transfer's row before asking the policy.")

    refusal = await _ask(db, policy, request)
    if refusal is None:
        return None

    if refusal.code == APPROVAL_UNAVAILABLE:
        await db.invalidate()
    else:
        await db.rollback()
    audit_event = _refused_event(request, refusal, ip_address)
    audited = True
    try:
        await audit_emit_required(db, audit_event)
    except Exception:  # broad: already reported, and the stage stays refused
        audited = False
        await db.rollback()
    try:
        if after_refusal is not None:
            await after_refusal(db, refusal)
        await db.commit()
    except asyncio.CancelledError as exc:
        if audited:
            report_audit_failure(audit_event, exc)
        raise
    except Exception as exc:  # broad: any failure here leaves the stage refused
        if audited:
            report_audit_failure(audit_event, exc)
        else:
            logger.error(
                "workspace_transfer_after_refusal_failed",
                stage=request.stage,
                transfer_id=str(request.transfer_id),
                failure=type(exc).__name__,
            )
        await db.rollback()
    return refusal


async def _ask(
    db: AsyncSession,
    policy: WorkspaceTransferPolicy,
    request: WorkspaceTransferRequest,
) -> WorkspaceTransferRefusal | None:
    """The policy's answer, or the ``approval_unavailable`` refusal when it
    failed, was slow, or didn't leave the transaction as it found it."""
    started = await db.scalar(_TRANSACTION_START)
    task = asyncio.current_task()
    assert task is not None
    cancellations = task.cancelling()

    commits: list[bool] = []
    db.info[_ASKING] = commits
    answer: object = None
    failure: str | None = None
    limit = asyncio.timeout(APPROVAL_TIMEOUT_SECONDS)
    try:
        async with limit:
            answer = await policy.review(db, request)
            # Anything the policy left pending fails here, as its fault, and
            # not at the caller's commit. A transaction the policy ended, seen
            # by the session or not, starts again here with a new timestamp.
            await db.flush()
            if await db.scalar(_TRANSACTION_START) != started:
                failure = "transaction_ended"
    except (Exception, asyncio.CancelledError) as exc:  # broad: any failure refuses
        if task.cancelling() > cancellations:
            raise
        failure = type(exc).__name__
    finally:
        db.info.pop(_ASKING, None)
    if task.cancelling() > cancellations:
        # The policy swallowed a cancellation that was meant for the caller.
        raise asyncio.CancelledError

    if commits:
        failure = "commit_attempted"
    elif limit.expired():
        # Also true when the policy swallowed the cancellation and answered.
        failure = "timed_out"
    elif failure is None:
        if answer is None or isinstance(answer, WorkspaceTransferRefusal):
            return answer
        failure = "invalid_answer"

    # The exception's own text may hold values the log must not.
    logger.error(
        "workspace_transfer_policy_failed",
        policy=type(policy).__name__,
        stage=request.stage,
        transfer_id=str(request.transfer_id),
        failure=failure,
    )
    return WorkspaceTransferRefusal(APPROVAL_UNAVAILABLE, _UNAVAILABLE_MESSAGE)


def _refused_event(
    request: WorkspaceTransferRequest,
    refusal: WorkspaceTransferRefusal,
    ip_address: str | None,
) -> AuditEvent:
    details = {"stage": request.stage, "code": refusal.code}
    if request.api_key_id is not None:
        details["api_key_id"] = str(request.api_key_id)
    if request.kind == "export":
        return AuditEvent(
            user_id=request.requester_id,
            action="workspace_export.refused",
            resource_type="workspace_export",
            resource_id=request.transfer_id,
            details=details,
            ip_address=ip_address,
        )
    return AuditEvent(
        user_id=request.requester_id,
        action="workspace_import.refused",
        resource_type="workspace_import",
        resource_id=request.transfer_id,
        details=details,
        ip_address=ip_address,
    )


def refusal_error(refusal: WorkspaceTransferRefusal) -> HTTPException:
    """The 403 a refused request gets."""
    headers = None
    if refusal.retry_at is not None:
        wait = (refusal.retry_at - datetime.now(timezone.utc)).total_seconds()
        headers = {"Retry-After": str(max(0, math.ceil(wait)))}
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": refusal.code, "message": refusal.message},
        headers=headers,
    )
