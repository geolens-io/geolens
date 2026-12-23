"""Audit event emission facade shared by core, modules, and extensions."""

from __future__ import annotations

import uuid
from asyncio import CancelledError
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

import anyio
import structlog
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import (
    is_snapshot_session,
    run_when_released,
    side_session,
)
from app.core.db.tenant_session import tenant_job_context
from app.core.logging_config import redact_nested
from app.platform.extensions import get_audit_sinks
from app.platform.extensions.defaults_extensions import DefaultAuditSink

if TYPE_CHECKING:
    from app.platform.extensions.protocols import AuditSink

logger = structlog.stdlib.get_logger(__name__)

_sink_failures = Counter(
    "geolens_audit_sink_failures_total",
    "Audit delivery failures by sink role",
    ["sink_role"],
)
# Export a zero baseline before the first failure so increase() can see it.
_sink_failures.labels("primary")
_sink_failures.labels("secondary")

_STREAM_OUTCOME_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class AuditEvent:
    """Immutable audit event passed to every registered AuditSink.

    ``user_id`` is nullable (FK ON DELETE SET NULL to catalog.users): used by
    SAML JIT-provisioning rows that pre-date user creation, and anonymous
    download rows where user_id=NULL rather than a fabricated actor.
    """

    user_id: uuid.UUID | None
    action: str
    resource_type: str
    resource_id: uuid.UUID | None = None
    details: dict | None = None
    ip_address: str | None = None


# The details key holding a feature edit's old and new property values. Only
# the dataset's owner and administrators may read them, so a reader drops the
# key unless it has decided otherwise.
PROPERTY_VALUES_KEY = "property_values"


def without_property_values(details: dict | None) -> dict | None:
    """``details`` without a feature edit's old and new property values."""
    if not isinstance(details, dict) or PROPERTY_VALUES_KEY not in details:
        return details
    return {key: value for key, value in details.items() if key != PROPERTY_VALUES_KEY}


def _event_fields(event: AuditEvent) -> dict:
    """Preserve evidence without exposing credentials nested in event details.

    Settings changes can carry API keys inside the old and new values.
    Redact them before passing the event to the logger so protection
    holds even when the standard log processors are disabled. Feature
    property values are dataset content, which logs never carry.
    """
    return {
        "action": event.action,
        "resource_type": event.resource_type,
        "resource_id": str(event.resource_id) if event.resource_id else None,
        "user_id": str(event.user_id) if event.user_id else None,
        "ip_address": event.ip_address,
        "details": redact_nested(without_property_values(event.details)),
    }


def report_audit_failure(
    event: AuditEvent,
    error: Exception | CancelledError,
    *,
    sink: AuditSink | None = None,
) -> None:
    """Report a failed sink, or a required audit insert when no sink is passed."""
    role = (
        "primary" if sink is None or isinstance(sink, DefaultAuditSink) else "secondary"
    )
    _sink_failures.labels(role).inc()
    # SQL exceptions and extension error messages may contain unredacted values.
    logger.error(
        "Audit sink raised" if sink is not None else "Required audit insert failed",
        sink=type(sink).__name__ if sink is not None else "audit_logs",
        sink_role=role,
        error_type=type(error).__name__,
        **_event_fields(event),
    )


def extension_audit_sinks() -> list["AuditSink"]:
    """Every registered sink except the one that writes ``audit_logs``.

    For a caller that has written that row itself and needs the other sinks
    to receive the same event.
    """
    return [
        sink for sink in get_audit_sinks() if not isinstance(sink, DefaultAuditSink)
    ]


async def audit_emit(
    session: AsyncSession,
    event: AuditEvent,
    *,
    sinks: Sequence["AuditSink"] | None = None,
) -> None:
    """Dispatch an audit event to every registered sink with failure isolation.

    ``sinks`` narrows the dispatch; by default every registered sink is used.

    An audit sink must never break the operation it records. The
    try/except alone is not enough — the default sink's ``emit()`` bottoms
    out in ``session.add()``, which cannot fail; the INSERT it stages runs
    at the CALLER's flush/commit, outside any guard here.

    Each sink runs inside its own SAVEPOINT, flushed there,
    so a bad audit row rolls back only itself. Fail-open and loud: failures
    are logged with the sink and event.

    Two consequences at the ~100 call sites: the caller's pending work is
    flushed here, so a staged mutation's IntegrityError raises at this
    call instead of at a later ``commit()``; and each event costs a
    SAVEPOINT / INSERT / RELEASE round trip.
    """
    sinks = get_audit_sinks() if sinks is None else list(sinks)
    if not sinks:
        return

    # A missing session is an audit-infrastructure fault that must not break
    # the caller (the OAuth generic-error path still needs its clean 302).
    # Logged at error because it should never happen in a wired-up app.
    if session is None:
        role = (
            "primary"
            if any(isinstance(s, DefaultAuditSink) for s in sinks)
            else "secondary"
        )
        _sink_failures.labels(role).inc()
        logger.error(
            "audit_emit called without a session; event dropped",
            sink_role=role,
            **_event_fields(event),
        )
        return

    if is_snapshot_session(session):
        # A read request's session can't write, so its events are written and
        # committed on a short session of their own: right away once the
        # request has released its connection, otherwise after it closes.
        async def emit_on_side_session() -> None:
            async with side_session() as side:
                await commit_audit_event(side, event, sinks=sinks)

        await run_when_released(session, emit_on_side_session)
        return
    # Flush the CALLER's work HERE, outside every guarded block below.
    # ``begin_nested()`` flushes the whole session as it takes its snapshot;
    # inside the try/except, a broken caller mutation would roll back with
    # the audit savepoint and be swallowed as an "audit failure", silently
    # discarding the edit. It also means the session is clean when each
    # savepoint opens, so anything pending inside one is the sink's own.
    await session.flush()

    for sink in sinks:
        try:
            await _emit_isolated(session, sink, event)
        except CancelledError as exc:
            report_audit_failure(event, exc, sink=sink)
            raise


async def commit_audit_event(
    session: AsyncSession,
    event: AuditEvent,
    *,
    sinks: Sequence[AuditSink] | None = None,
) -> None:
    """Dispatch and commit one event on a session owned solely by the audit writer."""
    if sinks is None:
        sinks = get_audit_sinks()
    participants = []
    processed = 0
    try:
        for sink in sinks:
            if await _emit_isolated(session, sink, event):
                participants.append(sink)
            processed += 1
        await session.commit()
    except (Exception, CancelledError) as exc:  # broad: the audit transaction failed
        # Cancellation loses both staged writes and pending deliveries. A
        # rejected savepoint already has its own failure report.
        pending = sinks[processed:]
        participants.extend(pending)
        if participants:
            role = (
                "primary"
                if any(isinstance(s, DefaultAuditSink) for s in participants)
                else "secondary"
            )
            _sink_failures.labels(role).inc()
            logger.error(
                "Audit dispatch interrupted"
                if pending
                else "Audit commit outcome unknown",
                sinks=[type(sink).__name__ for sink in participants],
                sink_role=role,
                error_type=type(exc).__name__,
                **_event_fields(event),
            )
        raise


async def _emit_isolated(
    session: AsyncSession, sink: AuditSink, event: AuditEvent
) -> bool:
    """Return whether the sink's savepoint reached the enclosing transaction."""
    try:
        async with session.begin_nested():
            # ``session.new`` and friends are IdentitySets built fresh on each
            # access, so these are snapshots, not live views.
            before_new = session.new
            before_dirty = session.dirty
            before_deleted = session.deleted

            await sink.emit(session, event)

            # Flush ONLY what this sink staged. A bare ``session.flush()`` here
            # would flush the entire session, which is the trap described above.
            staged = list(
                (session.new - before_new)
                | (session.dirty - before_dirty)
                | (session.deleted - before_deleted)
            )
            if staged:
                await session.flush(staged)
    except Exception as exc:  # broad: audit sinks must not break callers
        report_audit_failure(event, exc, sink=sink)
        return False
    return True


async def record_stream_outcome(
    event: AuditEvent,
    outcome: Literal["completed", "failed"],
    selected_rows: int,
    *,
    emit: Callable[[AuditEvent], Awaitable[None]],
    tenant_id: str | None,
    log: structlog.stdlib.BoundLogger,
) -> None:
    """Record how a streamed export ended. A failed emit is logged, never raised.

    ``event`` carries the export's base details, and its ``resource_id`` is
    the operation id. ``emit`` must open its own session: the request's is
    gone by now. ``log`` is the caller's logger, so a failure is logged under
    the route's own name.
    """
    details: dict[str, object] = {
        **(event.details or {}),
        "outcome": outcome,
        "selected_rows": selected_rows,
    }
    if outcome == "failed":
        details["error_code"] = "stream_failed"
    # AnyIO cancellation is level-triggered: an unshielded await after a client
    # disconnect is cancelled immediately. The shield is bounded so a broken
    # audit store cannot retain the response task indefinitely.
    with tenant_job_context(tenant_id):
        with anyio.move_on_after(_STREAM_OUTCOME_TIMEOUT_SECONDS, shield=True):
            try:
                await emit(replace(event, details=details))
            except Exception as exc:  # broad: stream may have sent bytes
                log.error(
                    f"Failed to persist {event.action.replace('.', ' ')} stream outcome",
                    error_type=type(exc).__name__,
                    operation_id=str(event.resource_id),
                    outcome=outcome,
                )
