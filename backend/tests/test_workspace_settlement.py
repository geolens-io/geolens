"""An ended job frees the workspace transfer it worked on, and the tables hold
the rules the transfers rely on."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

import app.core.db as db_module
from app.modules.audit.models import AuditLog
from app.modules.auth.models import User
from app.modules.workspace.models import (
    WorkspaceExport,
    WorkspaceExportFile,
    WorkspaceImport,
    WorkspaceImportFile,
    WorkspaceImportItem,
)
from app.platform.extensions import _extensions
from app.platform.jobs.ledger import Outcome, abort, cancel
from app.platform.jobs.models import (
    COMMIT_ATTEMPTED_METADATA_KEY,
    WORKSPACE_TRANSFER_METADATA_KEY,
    IngestJob,
)
from app.platform.jobs.sweep import (
    JOB_TIMEOUT_SECONDS,
    fail_stale_jobs,
    settle_stale_jobs,
)
from tests.factories import get_user_id

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("workspace_export")]

_JOB_FILENAME = "workspace-settlement"
_DIGEST = "a" * 64
_ENDS = ("cancel", "abort", "sweep")


@pytest.fixture(autouse=True)
async def _leave_no_transfers(test_db_session):
    """One transfer left active would refuse the next test's."""
    yield
    await test_db_session.rollback()
    for model in (WorkspaceExport, WorkspaceImport):
        await test_db_session.execute(delete(model))
    await test_db_session.execute(
        delete(IngestJob).where(IngestJob.source_filename == _JOB_FILENAME)
    )
    await test_db_session.commit()


async def _job(session, *, status: str, marked: bool = True, **columns) -> IngestJob:
    """A job old enough for the stale sweep, whatever its status."""
    old = datetime.now(timezone.utc) - timedelta(seconds=10 * JOB_TIMEOUT_SECONDS)
    metadata = {COMMIT_ATTEMPTED_METADATA_KEY: old.isoformat()}
    if marked:
        metadata[WORKSPACE_TRANSFER_METADATA_KEY] = True
    job = IngestJob(
        source_filename=_JOB_FILENAME,
        file_path="",
        status=status,
        attempt_id=uuid.uuid4(),
        created_at=old,
        started_at=old if status == "running" else None,
        user_metadata=metadata,
        **columns,
    )
    session.add(job)
    await session.commit()
    return job


async def _end(session, how: str, job: IngestJob) -> uuid.UUID | None:
    """End ``job`` through the ledger; returns who the end is attributed to."""
    actor = None
    if how == "cancel":
        actor = await get_user_id(session, "admin")
        ended = await cancel(session, job, actor=actor)
        assert ended.outcome is Outcome.LANDED
    elif how == "abort":
        outcome = await abort(
            session,
            job,
            code="dispatch_failed",
            reason="Failed to queue the transfer",
            expect=job.status,
        )
        assert outcome is Outcome.LANDED
    else:
        await fail_stale_jobs(session, commit=False)
    await session.commit()
    session.expire_all()
    await session.refresh(job)
    assert job.status in ("cancelled", "failed")
    return actor


def _import(**columns) -> WorkspaceImport:
    return WorkspaceImport(
        **{"package_digest": _DIGEST, "format_version": "1.0", **columns}
    )


async def _audited(session, transfer_id: uuid.UUID) -> list[tuple]:
    rows = await session.execute(
        select(
            AuditLog.action, AuditLog.resource_type, AuditLog.user_id, AuditLog.details
        ).where(AuditLog.resource_id == transfer_id)
    )
    return [tuple(row) for row in rows]


@pytest.mark.parametrize("how", _ENDS)
@pytest.mark.parametrize("status", ["queued", "running"])
async def test_an_ended_job_ends_its_export(test_db_session, status, how):
    session = test_db_session
    job = await _job(session, status="running" if status == "running" else "pending")
    export = WorkspaceExport(
        job_id=job.id,
        status=status,
        started_at=job.started_at,
    )
    session.add(export)
    await session.commit()

    actor = await _end(session, how, job)

    await session.refresh(export)
    cancelled = how == "cancel"
    assert export.status == ("cancelled" if cancelled else "failed")
    assert (export.failed_at is None) == (cancelled and status == "queued")
    assert export.error_code and export.error_message == job.error_message
    assert export.job_id == job.id
    assert await _audited(session, export.id) == [
        (
            "workspace_export.failed",
            "workspace_export",
            actor,
            {"code": export.error_code},
        )
    ]
    session.add(WorkspaceExport(status="queued"))
    await session.commit()


@pytest.mark.parametrize("how", _ENDS)
@pytest.mark.parametrize(
    ("status", "becomes"),
    [
        ("planning", "uploading"),
        ("queued", "incomplete"),
        ("running", "incomplete"),
        ("discarding", "discarding"),
    ],
)
async def test_an_ended_job_frees_its_import(test_db_session, status, becomes, how):
    session = test_db_session
    job = await _job(session, status="pending" if status == "queued" else "running")
    transfer = _import(job_id=job.id, status=status)
    session.add(transfer)
    await session.commit()

    actor = await _end(session, how, job)

    await session.refresh(transfer)
    assert transfer.status == becomes
    assert transfer.job_id == (None if status == "discarding" else job.id)
    assert transfer.error_code and transfer.error_message == job.error_message
    assert await _audited(session, transfer.id) == (
        [
            (
                "workspace_import.failed",
                "workspace_import",
                actor,
                {"code": transfer.error_code},
            )
        ]
        if becomes == "incomplete"
        else []
    )
    if becomes != "discarding":
        session.add(_import(run=2, status="planning"))
        await session.commit()


@pytest.mark.parametrize("status", ["ready", "refused", "expired"])
async def test_a_settled_export_is_left_as_it_is(test_db_session, status):
    session = test_db_session
    job = await _job(session, status="running")
    export = WorkspaceExport(job_id=job.id, status=status)
    session.add(export)
    await session.commit()

    await _end(session, "abort", job)

    await session.refresh(export)
    assert (export.status, export.error_code) == (status, None)
    assert await _audited(session, export.id) == []


async def test_an_old_job_leaves_the_import_a_newer_job_owns(test_db_session):
    session = test_db_session
    old = await _job(session, status="running")
    newer_id = (await _job(session, status="running")).id
    transfer = _import(job_id=newer_id, status="running")
    session.add(transfer)
    await session.commit()

    await _end(session, "abort", old)

    await session.refresh(transfer)
    assert (transfer.status, transfer.job_id, transfer.error_code) == (
        "running",
        newer_id,
        None,
    )
    assert await _audited(session, transfer.id) == []


@pytest.mark.parametrize(
    "status", ["uploading", "planned", "accepted", "incomplete", "complete"]
)
async def test_a_settled_import_is_left_as_it_is(test_db_session, status):
    session = test_db_session
    job = await _job(session, status="running")
    transfer = _import(job_id=job.id, status=status)
    session.add(transfer)
    await session.commit()

    await _end(session, "abort", job)

    await session.refresh(transfer)
    assert (transfer.status, transfer.error_code) == (status, None)
    assert await _audited(session, transfer.id) == []


_ORPHANED = ("completed", "failed", "purged", "unmarked")
_LONG_AGO = timedelta(hours=2)


async def _orphan(session, kind: str, how: str, *, changed: datetime | None = None):
    """An active transfer, changed at ``changed``, whose job ended ``how`` and
    didn't settle it."""
    changed = changed or datetime.now(timezone.utc) - _LONG_AGO
    status = {"completed": "complete", "unmarked": "running"}.get(how, "failed")
    job = await _job(session, status=status, marked=how != "unmarked")
    if kind == "export":
        transfer = WorkspaceExport(
            job_id=job.id, status="running", requested_at=changed, started_at=changed
        )
    else:
        transfer = _import(job_id=job.id, status="running", updated_at=changed)
    session.add(transfer)
    await session.commit()
    if how == "purged":
        await session.execute(delete(IngestJob).where(IngestJob.id == job.id))
        await session.commit()
    return transfer, job


async def _next_is_accepted(session, kind: str) -> None:
    session.add(
        WorkspaceExport(status="queued")
        if kind == "export"
        else _import(run=2, status="planning")
    )
    await session.commit()


@pytest.mark.parametrize("how", _ORPHANED)
@pytest.mark.parametrize("kind", ["export", "import"])
async def test_the_sweep_ends_a_transfer_its_job_left_active(
    test_db_session, kind, how
):
    session = test_db_session
    transfer, _job_row = await _orphan(session, kind, how)

    await fail_stale_jobs(session, commit=False)
    await session.commit()

    await session.refresh(transfer)
    assert transfer.status == ("failed" if kind == "export" else "incomplete")
    assert transfer.error_code == "transfer_orphaned"
    assert transfer.error_message
    if kind == "export":
        assert transfer.failed_at is not None
    assert await _audited(session, transfer.id) == [
        (
            f"workspace_{kind}.failed",
            f"workspace_{kind}",
            None,
            {"code": "transfer_orphaned"},
        )
    ]
    await _next_is_accepted(session, kind)


@pytest.mark.parametrize("kind", ["export", "import"])
async def test_the_sweep_waits_out_the_grace_period(test_db_session, kind):
    session = test_db_session
    transfer, _job_row = await _orphan(
        session, kind, "completed", changed=datetime.now(timezone.utc)
    )

    await fail_stale_jobs(session, commit=False)
    await session.commit()

    await session.refresh(transfer)
    assert (transfer.status, transfer.error_code) == ("running", None)


async def test_an_export_ages_from_when_it_started(test_db_session):
    session = test_db_session
    transfer, _job_row = await _orphan(session, "export", "completed")
    transfer.started_at = datetime.now(timezone.utc)
    await session.commit()

    await fail_stale_jobs(session, commit=False)
    await session.commit()

    await session.refresh(transfer)
    assert (transfer.status, transfer.error_code) == ("running", None)


@pytest.mark.parametrize("kind", ["export", "import"])
async def test_the_sweep_leaves_a_transfer_whose_job_is_alive(test_db_session, kind):
    session = test_db_session
    now = datetime.now(timezone.utc)
    job = IngestJob(
        source_filename=_JOB_FILENAME,
        file_path="",
        status="running",
        attempt_id=uuid.uuid4(),
        started_at=now,
        heartbeat_at=now,
        user_metadata={WORKSPACE_TRANSFER_METADATA_KEY: True},
    )
    session.add(job)
    await session.commit()
    old = now - _LONG_AGO
    transfer = (
        WorkspaceExport(
            job_id=job.id, status="running", requested_at=old, started_at=old
        )
        if kind == "export"
        else _import(job_id=job.id, status="running", updated_at=old)
    )
    session.add(transfer)
    await session.commit()

    await fail_stale_jobs(session, commit=False)
    await session.commit()

    await session.refresh(transfer)
    assert (transfer.status, transfer.error_code) == ("running", None)


async def test_the_sweep_leaves_a_discard_without_a_job(test_db_session):
    session = test_db_session
    transfer = _import(
        status="discarding", updated_at=datetime.now(timezone.utc) - _LONG_AGO
    )
    session.add(transfer)
    await session.commit()

    await fail_stale_jobs(session, commit=False)
    await session.commit()

    await session.refresh(transfer)
    assert (transfer.status, transfer.error_code) == ("discarding", None)


async def test_a_sweep_of_some_jobs_ends_only_their_transfers(test_db_session):
    session = test_db_session
    transfer, job = await _orphan(session, "export", "completed")
    other = await _job(session, status="complete")

    await settle_stale_jobs(session, datetime.now(timezone.utc), job_ids=[other.id])
    await session.commit()
    await session.refresh(transfer)
    assert transfer.status == "running"

    await settle_stale_jobs(session, datetime.now(timezone.utc), job_ids=[job.id])
    await session.commit()
    await session.refresh(transfer)
    assert transfer.status == "failed"


async def test_a_job_without_the_key_costs_no_workspace_query(test_db_session):
    session = test_db_session
    job = await _job(session, status="running", marked=False)
    export = WorkspaceExport(job_id=job.id, status="running")
    session.add(export)
    await session.commit()
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        await _end(session, "abort", job)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert any("ingest_jobs" in statement for statement in statements)
    assert [s for s in statements if "workspace_" in s] == []
    await session.refresh(export)
    assert export.status == "running"


@pytest.mark.parametrize("how", _ENDS)
async def test_a_marked_job_without_a_transfer_still_ends(test_db_session, how):
    other = WorkspaceExport(status="queued")
    test_db_session.add(other)
    job = await _job(test_db_session, status="running")

    await _end(test_db_session, how, job)

    await test_db_session.refresh(other)
    assert other.status == "queued"


@pytest.mark.parametrize("how", _ENDS)
async def test_a_failing_audit_sink_does_not_stop_the_end(
    test_db_session, monkeypatch, how
):
    class Broken:
        async def emit(self, session, event) -> None:
            await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setitem(_extensions, "audit_sinks", [Broken()])
    session = test_db_session
    job = await _job(session, status="running")
    export = WorkspaceExport(job_id=job.id, status="running", started_at=job.started_at)
    session.add(export)
    await session.commit()

    await _end(session, how, job)

    await session.refresh(export)
    assert export.status in ("cancelled", "failed")
    assert await _audited(session, export.id) == []


async def test_the_retry_route_names_the_workspace_command(
    client, admin_auth_header, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    job = await _job(test_db_session, status="failed", created_by=admin_id)

    response = await client.post(f"/jobs/{job.id}/retry", headers=admin_auth_header)

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Workspace transfers cannot be replayed as imports. Run the geolens "
        "workspace command again."
    )


async def _refused(session, constraint: str, *rows) -> None:
    with pytest.raises(IntegrityError, match=constraint):
        async with session.begin_nested():
            session.add_all(rows)


async def test_one_export_and_one_import_can_be_active(test_db_session):
    session = test_db_session
    session.add_all([WorkspaceExport(status="queued"), WorkspaceExport(status="ready")])
    session.add_all([_import(status="planning"), _import(run=2, status="uploading")])
    await session.flush()

    for status in ("queued", "running"):
        await _refused(
            session, "uq_workspace_exports_active", WorkspaceExport(status=status)
        )
    for status in ("planning", "queued", "running", "discarding"):
        await _refused(
            session, "uq_workspace_imports_active", _import(run=3, status=status)
        )


async def test_a_package_has_each_run_once(test_db_session):
    test_db_session.add(_import(status="complete"))
    await test_db_session.flush()

    await _refused(
        test_db_session,
        "uq_workspace_imports_package_digest_run",
        _import(status="uploading"),
    )


def _item(import_id: uuid.UUID, kind: str = "group", **columns) -> WorkspaceImportItem:
    return WorkspaceImportItem(
        import_id=import_id, kind=kind, source_id=uuid.uuid4(), **columns
    )


def _file(import_id: uuid.UUID, position: int, path: str) -> WorkspaceImportFile:
    return WorkspaceImportFile(
        import_id=import_id, position=position, path=path, size=1, sha256=_DIGEST
    )


async def test_a_created_target_and_a_path_are_unique(test_db_session):
    session = test_db_session
    first, second = _import(status="complete"), _import(run=2, status="uploading")
    session.add_all([first, second])
    await session.flush()
    created, mapped = uuid.uuid4(), uuid.uuid4()
    session.add_all(
        [
            _item(first.id, "map", target_id=created),
            _item(first.id, target_id=mapped, creates=False),
            _item(first.id, target_id=mapped, creates=False),
            _item(first.id),
            _item(first.id),
            _file(first.id, 0, "workspace.json"),
            _file(second.id, 0, "workspace.json"),
        ]
    )
    await session.flush()

    await _refused(
        session,
        "uq_workspace_import_items_created_target",
        _item(second.id, "map", target_id=created),
    )
    await _refused(
        session,
        "uq_workspace_import_files_import_id_path",
        _file(first.id, 1, "workspace.json"),
    )


async def test_each_tenant_has_its_own_active_transfer_and_runs(test_db_session):
    session = test_db_session
    tenant = uuid.uuid4()
    for tenant_id in (None, tenant, uuid.uuid4()):
        session.add_all(
            [
                WorkspaceExport(status="queued", tenant_id=tenant_id),
                _import(status="planning", tenant_id=tenant_id),
            ]
        )
    await session.flush()

    await _refused(
        session,
        "uq_workspace_exports_active",
        WorkspaceExport(status="running", tenant_id=tenant),
    )
    await _refused(
        session,
        "uq_workspace_imports_active",
        _import(run=2, status="running", tenant_id=tenant),
    )
    await _refused(
        session,
        "uq_workspace_imports_package_digest_run",
        _import(status="complete", tenant_id=tenant),
    )


def _rows_of(export: WorkspaceExport, opened: WorkspaceImport) -> list:
    return [
        WorkspaceExportFile(
            export_id=export.id,
            position=0,
            path="workspace.json",
            storage_key="rasters/live.tif",
            size=1,
            sha256=_DIGEST,
        ),
        _file(opened.id, 0, "workspace.json"),
        _item(opened.id),
    ]


@pytest.mark.parametrize("tenant_id", [None, uuid.UUID(int=1)], ids=["null", "set"])
async def test_a_row_takes_its_transfers_tenant_and_no_other(
    test_db_session, tenant_id
):
    session = test_db_session
    export = WorkspaceExport(status="ready", tenant_id=tenant_id)
    opened = _import(status="complete", tenant_id=tenant_id)
    session.add_all([export, opened])
    await session.flush()

    for row in _rows_of(export, opened):
        row.tenant_id = uuid.UUID(int=2)
        with pytest.raises(DBAPIError, match="tenant does not match workspace"):
            async with session.begin_nested():
                session.add(row)

    rows = _rows_of(export, opened)
    session.add_all(rows)
    await session.flush()
    for row in rows:
        await session.refresh(row)
        assert row.tenant_id == tenant_id
        with pytest.raises(DBAPIError, match="tenant does not match workspace"):
            async with session.begin_nested():
                await session.execute(
                    update(type(row)).values(tenant_id=uuid.UUID(int=2))
                )


async def test_a_transfer_outlives_its_job_and_its_requester(test_db_session):
    session = test_db_session
    user = User(username=f"transfer-{uuid.uuid4().hex[:8]}", password_hash="x")
    session.add(user)
    job = await _job(session, status="complete")
    key_id = uuid.uuid4()
    owned = {"job_id": job.id, "requested_by": user.id, "api_key_id": key_id}
    rows = [
        WorkspaceExport(status="ready", **owned),
        _import(status="complete", **owned),
    ]
    session.add_all(rows)
    await session.commit()

    await session.execute(delete(IngestJob).where(IngestJob.id == job.id))
    await session.execute(delete(User).where(User.id == user.id))
    await session.commit()

    for row in rows:
        await session.refresh(row)
        assert (row.job_id, row.requested_by, row.api_key_id) == (None, None, key_id)


async def test_deleting_a_transfer_takes_its_rows(test_db_session):
    session = test_db_session
    export, opened = WorkspaceExport(status="ready"), _import(status="complete")
    session.add_all([export, opened])
    await session.flush()
    session.add_all(_rows_of(export, opened))
    await session.commit()

    for model in (WorkspaceExport, WorkspaceImport):
        await session.execute(delete(model))
    await session.commit()

    for model in (WorkspaceExportFile, WorkspaceImportFile, WorkspaceImportItem):
        assert (await session.execute(select(model))).all() == []
