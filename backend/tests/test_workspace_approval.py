"""What the workspace transfer policy can decide, and what a broken one leaves.

Every case runs on a real database with the transfer's row already flushed and
a table whose rows refer to it, as a policy's own table would.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.core.db as db_module
from app.core.config import settings
from app.modules.audit.models import AuditLog
from app.modules.workspace import approval
from app.modules.workspace.approval import (
    APPROVAL_UNAVAILABLE,
    refusal_error,
    review_transfer,
)
from app.modules.workspace.models import WorkspaceExport
from app.platform.extensions import (
    LastWorkspaceExport,
    WorkspaceTransferPolicy,
    WorkspaceTransferRefusal,
    WorkspaceTransferRequest,
    _extensions,
    get_workspace_transfer_policy,
)
from tests.factories import get_user_id

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("workspace_export")]

_NOT_APPROVED = WorkspaceTransferRefusal("not_approved", "Ask for an approval first.")
_LONG = 30


def _request(transfer_id: uuid.UUID, requester_id: uuid.UUID, **changes):
    return WorkspaceTransferRequest(
        **{
            "kind": "export",
            "phase": "request",
            "transfer_id": transfer_id,
            "requester_id": requester_id,
            "roles": frozenset({"admin"}),
            "api_key_id": None,
            "selection": None,
            "datasets": 1,
            "maps": 0,
            "stories": 0,
            "files": 1,
            "estimated_bytes": 10,
            "owned_by_others": 0,
            "private_to_others": 0,
            "last_export": None,
            **changes,
        }
    )


class _Policy:
    """Writes its own row for the transfer, then does what the test asks."""

    def __init__(self, then):
        self.then = then
        self.asked: list[WorkspaceTransferRequest] = []

    async def review(self, db, request):
        self.asked.append(request)
        await _note(db, request.transfer_id)
        return await self.then(db)


async def _note(db, export_id: uuid.UUID, note: str = "policy") -> None:
    await db.execute(
        text(
            "INSERT INTO public.workspace_approval_notes (export_id, note) "
            "VALUES (:export_id, :note)"
        ),
        {"export_id": export_id, "note": note},
    )


@pytest.fixture
async def transfer(test_db_session):
    """``(db, request)``: a session of its own with a flushed export row, and
    the request a policy would see for it."""
    admin_id = await get_user_id(test_db_session, "admin")
    await test_db_session.execute(
        text(
            "CREATE TABLE public.workspace_approval_notes ("
            "export_id uuid NOT NULL REFERENCES catalog.workspace_exports (id), "
            "note text NOT NULL UNIQUE DEFERRABLE INITIALLY DEFERRED)"
        )
    )
    await test_db_session.commit()
    try:
        async with db_module.async_session() as db:
            export = WorkspaceExport(requested_by=admin_id, status="queued")
            db.add(export)
            await db.flush()
            yield db, _request(export.id, admin_id)
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(
            text("DROP TABLE public.workspace_approval_notes")
        )
        await test_db_session.execute(delete(WorkspaceExport))
        await test_db_session.commit()


def _register(monkeypatch, policy) -> None:
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)


async def _left(session, transfer_id: uuid.UUID) -> tuple[int, int]:
    """How many export rows and policy notes another session sees."""
    await session.rollback()
    return (
        await session.scalar(
            select(func.count())
            .select_from(WorkspaceExport)
            .where(WorkspaceExport.id == transfer_id)
        ),
        await session.scalar(
            text("SELECT count(*) FROM public.workspace_approval_notes")
        ),
    )


async def _audited(session, transfer_id: uuid.UUID) -> list[tuple]:
    await session.rollback()
    rows = await session.execute(
        select(
            AuditLog.action, AuditLog.resource_type, AuditLog.user_id, AuditLog.details
        ).where(AuditLog.resource_id == transfer_id)
    )
    return [tuple(row) for row in rows]


async def _allows(db):
    return None


async def _refuses(db):
    return _NOT_APPROVED


async def _raises(db):
    raise ValueError("the policy broke")


async def _sleeps(db):
    # test-wait: outlives the patched approval limit, which is what ends it
    await asyncio.sleep(_LONG)


async def _sleeps_in_sql(db):
    await db.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": _LONG})


async def _swallows_the_timeout(db):
    try:
        await _sleeps(db)
    except asyncio.CancelledError:
        return None


async def _swallows_the_timeout_in_sql(db):
    try:
        await _sleeps_in_sql(db)
    except (asyncio.CancelledError, DBAPIError):
        return None


async def _leaves_its_query_running(db):
    async def lookup():
        # The shield hands a failure nobody awaits to the loop, which fails the
        # test, and this query is meant to fail once the connection is dropped.
        with contextlib.suppress(DBAPIError):
            # test-wait: still running on the connection when the limit refuses
            await db.execute(text("SELECT pg_sleep(2)"))

    await asyncio.shield(asyncio.create_task(lookup()))


async def _swallows_a_failed_statement(db):
    try:
        await db.execute(text("SELECT 1 / 0"))
    except DBAPIError:
        return None


async def _leaves_a_row_that_cannot_be_written(db):
    db.add(WorkspaceExport(status="no such status"))


async def _commits(db):
    await db.commit()


async def _commits_and_swallows_the_error(db):
    try:
        await db.commit()
    except RuntimeError:
        return None


async def _commits_from_a_savepoint(db):
    await db.begin_nested()
    try:
        await db.commit()
    except RuntimeError:
        return None


async def _rolls_back(db):
    await db.rollback()


async def _rolls_back_and_reads_on(db):
    await db.rollback()
    await db.execute(text("SELECT 1"))


async def _closes(db):
    await db.close()


async def _returns_true(db):
    return True


_SLOW = (
    _sleeps,
    _sleeps_in_sql,
    _swallows_the_timeout,
    _swallows_the_timeout_in_sql,
    _leaves_its_query_running,
)
_BROKEN = (
    _raises,
    *_SLOW,
    _swallows_a_failed_statement,
    _leaves_a_row_that_cannot_be_written,
    _commits,
    _commits_and_swallows_the_error,
    _commits_from_a_savepoint,
    _rolls_back,
    _rolls_back_and_reads_on,
    _closes,
    _returns_true,
)


async def test_without_a_policy_the_session_is_left_alone(transfer):
    db, request = transfer
    assert get_workspace_transfer_policy() is None
    before = db.sync_session.get_transaction()
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert await review_transfer(db, request) is None
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert statements == []
    assert db.sync_session.get_transaction() is before


async def test_an_allowed_stage_keeps_the_row_and_the_policys_write(
    transfer, test_db_session, monkeypatch
):
    db, request = transfer
    policy = _Policy(_allows)
    _register(monkeypatch, policy)
    assert isinstance(policy, WorkspaceTransferPolicy)
    before = db.sync_session.get_transaction()

    assert await review_transfer(db, request) is None

    assert policy.asked == [request]
    assert db.sync_session.get_transaction() is before
    assert await _left(test_db_session, request.transfer_id) == (0, 0)
    await db.commit()
    assert await _left(test_db_session, request.transfer_id) == (1, 1)
    assert await _audited(test_db_session, request.transfer_id) == []


async def test_a_policy_may_use_savepoints(transfer, test_db_session, monkeypatch):
    db, request = transfer

    async def uses_savepoints(db):
        async with db.begin_nested():
            await _note(db, request.transfer_id, "kept")
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(text("SELECT 1 / 0"))

    _register(monkeypatch, _Policy(uses_savepoints))

    assert await review_transfer(db, request) is None
    await db.commit()
    assert await _left(test_db_session, request.transfer_id) == (1, 2)


async def test_a_failed_commit_takes_the_policys_write_with_it(
    transfer, test_db_session, monkeypatch
):
    db, request = transfer
    _register(monkeypatch, _Policy(_allows))

    assert await review_transfer(db, request) is None
    # The unique rule is deferred, so it is the commit itself that fails.
    await _note(db, request.transfer_id)
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()

    assert await _left(test_db_session, request.transfer_id) == (0, 0)


@pytest.mark.parametrize(
    ("then", "code"),
    [(_refuses, "not_approved"), *((then, APPROVAL_UNAVAILABLE) for then in _BROKEN)],
)
async def test_a_refused_stage_leaves_only_its_audit_row(
    transfer, test_db_session, monkeypatch, then, code
):
    db, request = transfer
    _register(monkeypatch, _Policy(then))
    if then in _SLOW:
        monkeypatch.setattr(approval, "APPROVAL_TIMEOUT_SECONDS", 0.3)

    refusal = await review_transfer(db, request)

    assert refusal is not None and refusal.code == code
    assert await db.scalar(text("SELECT 1")) == 1
    assert approval._ASKING not in db.info
    assert await _left(test_db_session, request.transfer_id) == (0, 0)
    assert await _audited(test_db_session, request.transfer_id) == [
        (
            "workspace_export.refused",
            "workspace_export",
            request.requester_id,
            {"stage": "export.request", "code": code},
        )
    ]


async def test_a_query_left_running_costs_only_its_own_connection(
    transfer, test_db_session, monkeypatch
):
    fixture_db, request = transfer
    # Its queued export would hold the one-active index against this one.
    await fixture_db.rollback()
    engine = create_async_engine(
        settings.test_database_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=10,
        pool_pre_ping=True,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    _register(monkeypatch, _Policy(_leaves_its_query_running))
    monkeypatch.setattr(approval, "APPROVAL_TIMEOUT_SECONDS", 0.3)
    try:
        async with sessions() as db:
            export = WorkspaceExport(requested_by=request.requester_id, status="queued")
            db.add(export)
            await db.flush()
            export_id = export.id
            refusal = await review_transfer(
                db, _request(export_id, export.requested_by)
            )
        async with sessions() as db:
            assert await db.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()

    assert refusal is not None and refusal.code == APPROVAL_UNAVAILABLE
    assert len(await _audited(test_db_session, export_id)) == 1


async def _commits_in_sql(db):
    await db.execute(text("COMMIT"))


async def _commits_the_connection(db):
    await (await db.connection()).commit()


async def _commits_the_root_under_a_savepoint(db):
    root = db.get_transaction()
    await db.begin_nested()
    await root.commit()


@pytest.mark.parametrize(
    "then",
    [_commits_in_sql, _commits_the_connection, _commits_the_root_under_a_savepoint],
)
async def test_a_commit_the_session_lets_through_is_refused(
    transfer, test_db_session, monkeypatch, then
):
    """What it committed can't be undone, but the stage must not go ahead."""
    db, request = transfer
    _register(monkeypatch, _Policy(then))

    refusal = await review_transfer(db, request)

    assert refusal is not None and refusal.code == APPROVAL_UNAVAILABLE
    assert approval._ASKING not in db.info
    assert await _left(test_db_session, request.transfer_id) == (1, 1)
    assert len(await _audited(test_db_session, request.transfer_id)) == 1


async def test_an_import_is_audited_as_one_with_its_key(
    transfer, test_db_session, monkeypatch
):
    db, request = transfer
    import_id, key_id = uuid.uuid4(), uuid.uuid4()

    class Refuses:
        async def review(self, db, request):
            return _NOT_APPROVED

    _register(monkeypatch, Refuses())

    await review_transfer(
        db,
        _request(
            import_id,
            request.requester_id,
            kind="import",
            phase="start",
            api_key_id=key_id,
        ),
    )

    assert await _audited(test_db_session, import_id) == [
        (
            "workspace_import.refused",
            "workspace_import",
            request.requester_id,
            {
                "stage": "import.start",
                "code": "not_approved",
                "api_key_id": str(key_id),
            },
        )
    ]


async def test_what_follows_a_refusal_commits_with_its_audit_row(
    transfer, test_db_session, monkeypatch
):
    db, request = transfer
    _register(monkeypatch, _Policy(_refuses))
    given: list[WorkspaceTransferRefusal] = []

    async def after_refusal(db, refusal):
        given.append(refusal)
        db.add(
            WorkspaceExport(
                id=request.transfer_id, status="refused", error_code=refusal.code
            )
        )

    refusal = await review_transfer(db, request, after_refusal=after_refusal)

    assert given == [refusal] == [_NOT_APPROVED]
    assert await _left(test_db_session, request.transfer_id) == (1, 0)
    assert len(await _audited(test_db_session, request.transfer_id)) == 1


@pytest.mark.parametrize("fails_at", ["the callback", "the commit", "the audit row"])
async def test_a_refusal_that_cannot_be_recorded_still_refuses(
    transfer, test_db_session, monkeypatch, fails_at
):
    db, request = transfer
    _register(monkeypatch, _Policy(_refuses))
    reported: list[str] = []

    def report(audit_event, error, **_):
        reported.append(type(error).__name__)

    monkeypatch.setattr(approval, "report_audit_failure", report)
    monkeypatch.setattr("app.modules.audit.service.report_audit_failure", report)
    if fails_at == "the audit row":
        request = _request(request.transfer_id, uuid.uuid4())

    async def after_refusal(db, refusal):
        if fails_at == "the callback":
            raise ValueError("the callback broke")
        if fails_at == "the commit":
            db.add(WorkspaceExport(status="no such status"))

    assert (
        await review_transfer(db, request, after_refusal=after_refusal) == _NOT_APPROVED
    )

    assert len(reported) == 1
    assert await db.scalar(text("SELECT 1")) == 1
    assert await _left(test_db_session, request.transfer_id) == (0, 0)
    assert await _audited(test_db_session, request.transfer_id) == []


async def test_what_follows_a_refusal_commits_when_its_audit_row_fails(
    transfer, test_db_session, monkeypatch
):
    db, request = transfer
    _register(monkeypatch, _Policy(_refuses))
    # No such user, so the audit row can't be written.
    request = _request(request.transfer_id, uuid.uuid4())

    async def after_refusal(db, refusal):
        db.add(
            WorkspaceExport(
                id=request.transfer_id, status="refused", error_code=refusal.code
            )
        )

    assert (
        await review_transfer(db, request, after_refusal=after_refusal) == _NOT_APPROVED
    )

    assert await _left(test_db_session, request.transfer_id) == (1, 0)
    assert await _audited(test_db_session, request.transfer_id) == []


@pytest.mark.parametrize("swallowed", [False, True], ids=["passed on", "swallowed"])
async def test_a_cancellation_from_outside_propagates(
    transfer, test_db_session, monkeypatch, swallowed
):
    db, request = transfer
    waiting = asyncio.Event()

    async def waits(db):
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not swallowed:
                raise

    _register(monkeypatch, _Policy(waits))
    asking = asyncio.create_task(review_transfer(db, request))
    await waiting.wait()
    asking.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asking

    assert approval._ASKING not in db.info
    await db.rollback()
    assert await _left(test_db_session, request.transfer_id) == (0, 0)
    assert await _audited(test_db_session, request.transfer_id) == []


async def test_a_policys_own_cancelled_task_is_its_failure(
    transfer, test_db_session, monkeypatch
):
    """Nobody cancelled the caller, so the stage is refused and audited."""
    db, request = transfer

    async def awaits_a_cancelled_task(db):
        lookup = asyncio.create_task(asyncio.Event().wait())
        lookup.cancel()
        await lookup

    _register(monkeypatch, _Policy(awaits_a_cancelled_task))

    refusal = await review_transfer(db, request)

    assert refusal is not None and refusal.code == APPROVAL_UNAVAILABLE
    assert len(await _audited(test_db_session, request.transfer_id)) == 1


async def test_asking_outside_a_transaction_is_an_error(transfer, monkeypatch):
    _db, request = transfer
    policy = _Policy(_allows)
    _register(monkeypatch, policy)

    async with db_module.async_session() as fresh:
        with pytest.raises(RuntimeError, match="Flush"):
            await review_transfer(fresh, request)

    assert policy.asked == []


def test_a_request_names_its_stage_and_an_import_has_no_download():
    ids = uuid.uuid4(), uuid.uuid4()
    last = LastWorkspaceExport(started_at=datetime.now(timezone.utc))

    assert _request(*ids, last_export=last).stage == "export.request"
    assert _request(*ids, kind="import", phase="start").stage == "import.start"
    with pytest.raises(ValueError, match="download"):
        _request(*ids, kind="import", phase="download")


@pytest.mark.parametrize(
    "fields",
    [
        {"code": "Not-Approved"},
        {"code": ""},
        {"code": "a" * 65},
        {"code": "approved\n"},
        {"message": ""},
        {"message": "x" * 501},
        {"retry_at": datetime(2026, 1, 1)},
    ],
)
def test_a_malformed_refusal_cannot_be_built(fields):
    with pytest.raises(ValueError):
        WorkspaceTransferRefusal(**{"code": "wait", "message": "Wait.", **fields})


def test_a_refused_request_answers_403_with_a_retry_time():
    plain = refusal_error(_NOT_APPROVED)

    assert (plain.status_code, plain.headers) == (403, None)
    assert plain.detail == {
        "code": "not_approved",
        "message": "Ask for an approval first.",
    }

    def retry_after(**ahead) -> int:
        when = datetime.now(timezone.utc) + timedelta(**ahead)
        error = refusal_error(WorkspaceTransferRefusal("wait", "Wait.", when))
        return int(error.headers["Retry-After"])

    assert 3590 <= retry_after(hours=1) <= 3600
    assert retry_after(milliseconds=-1) == 0
    assert retry_after(days=-1) == 0
