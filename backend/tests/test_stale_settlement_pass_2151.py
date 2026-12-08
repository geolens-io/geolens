"""Every caller of the stale-job settlement pass settles the same rows, once, through the job ledger."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.models import AuditLog
from app.platform.jobs import ledger
from app.platform.jobs import router as router_module
from app.platform.jobs import sweep as sweep_module
from app.platform.jobs import worker as worker_module
from app.platform.jobs.ledger import LinkedOwner
from app.platform.jobs.models import (
    COMMIT_ATTEMPTED_METADATA_KEY,
    FAN_OUT_INTERRUPTED_METADATA_KEY,
    IngestJob,
)
from app.platform.jobs.sweep import (
    ABANDONED_UPLOAD_MESSAGE,
    FAN_OUT_CHILDLESS_GRACE_SECONDS,
    FAN_OUT_DISPATCH_INTERRUPTED_MESSAGE,
    JOB_TIMEOUT_SECONDS,
    STALE_PENDING_BOUND_MESSAGE,
    STALE_PENDING_UNBOUND_MESSAGE,
    stale_pending_cutoff_seconds,
)
from app.platform.refresh.service import (
    ABANDONED_ERROR_CODE,
    ABANDONED_RUN_CUTOFF_SECONDS,
    create_pending_run,
)
from tests.factories import create_dataset, get_user_id
from app.processing.ingest.manifest_reservation import (
    MANIFEST_STAGE_DOWNLOADING,
    MANIFEST_STAGE_METADATA_KEY,
)
from tests.stale_settlers import EVERY_SETTLER, RESERVATION_SETTLERS, STALE_SETTLERS
from tests.test_vrt_stale_sweep_gap002 import _make_vrt_with_generation
from tests.test_worker_startup_recovery_2145 import _queue_todo_entry

pytestmark = pytest.mark.anyio

_REQUEST = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
_STALE_RUNNING = f"Stale: running for over {JOB_TIMEOUT_SECONDS // 60} minutes"


def _ago(seconds: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


async def _add(session: AsyncSession, **columns) -> IngestJob:
    job = IngestJob(**{"source_filename": "settle.geojson", **columns})
    session.add(job)
    await session.commit()
    return job


async def _stale_running(session: AsyncSession, **columns) -> IngestJob:
    return await _add(
        session,
        status="running",
        started_at=_ago(JOB_TIMEOUT_SECONDS + 60),
        **columns,
    )


async def _stale_pending(
    session: AsyncSession, *, bound: bool, stamped: bool = True
) -> IngestJob:
    age = stale_pending_cutoff_seconds(completion_bound=bound) + 60
    return await _add(
        session,
        status="pending",
        file_path="staging/settle/frozen/roads.geojson" if bound else "",
        created_at=_ago(age),
        user_metadata=(
            {COMMIT_ATTEMPTED_METADATA_KEY: _ago(age).isoformat()} if stamped else {}
        ),
    )


async def _stale_refresh(session: AsyncSession):
    """A dispatched refresh job past the pending cutoff, and its abandoned run."""
    admin_id = await get_user_id(session, "admin")
    dataset = await create_dataset(
        session, created_by=admin_id, name=f"settle-{uuid.uuid4().hex[:8]}"
    )
    age = (
        max(
            stale_pending_cutoff_seconds(completion_bound=False),
            ABANDONED_RUN_CUTOFF_SECONDS,
        )
        + 60
    )
    job = await _add(
        session,
        status="pending",
        file_path="",
        dataset_id=dataset.id,
        created_by=admin_id,
        created_at=_ago(age),
        user_metadata={
            "reupload": True,
            "dataset_id": str(dataset.id),
            COMMIT_ATTEMPTED_METADATA_KEY: _ago(age).isoformat(),
        },
    )
    run = await create_pending_run(
        session,
        dataset_id=dataset.id,
        origin_kind="upload",
        trigger="manual",
        triggered_by=admin_id,
        ingest_job_id=job.id,
        feature_count_before=dataset.feature_count,
    )
    run.started_at = _ago(age)
    await session.commit()
    return job, run


async def _stale_vrt(session: AsyncSession):
    """A VRT regeneration job whose worker died, with its dead generation."""
    admin_id = await get_user_id(session, "admin")
    source = await create_dataset(
        session, created_by=admin_id, name=f"settle-{uuid.uuid4().hex[:8]}"
    )
    vrt_dataset, generation, asset = await _make_vrt_with_generation(
        session,
        admin_id=admin_id,
        built_from_dataset_ids=[source.id],
        linked_dataset_ids=[source.id],
    )
    job = await _stale_running(
        session,
        source_filename="vrt_regenerate",
        dataset_id=vrt_dataset.id,
        created_by=admin_id,
    )
    return job, generation, asset


async def _poll(session: AsyncSession, job: IngestJob) -> None:
    owner = SimpleNamespace(id=job.created_by)
    await router_module.get_job_status(job.id, _REQUEST, owner, session)


@EVERY_SETTLER
async def test_every_caller_settles_the_same_rows(test_db_session, settle) -> None:
    """Every caller leaves one fixture set in the same state."""
    session = test_db_session
    queued = await _stale_running(session)
    await _queue_todo_entry(session, queued.id)
    jobs = {
        "stale running": await _stale_running(session),
        "queued running": queued,
        "live running": await _add(
            session,
            status="running",
            started_at=_ago(JOB_TIMEOUT_SECONDS + 60),
            heartbeat_at=_ago(30),
        ),
        "dispatched pending": await _stale_pending(session, bound=False),
        "abandoned upload": await _stale_pending(session, bound=False, stamped=False),
        "bound pending": await _stale_pending(session, bound=True, stamped=False),
        "dispatched bound pending": await _stale_pending(session, bound=True),
        "young pending": await _add(session, status="pending", file_path=""),
        "childless fan-out": await _add(
            session,
            status="fanned_out",
            completed_at=_ago(FAN_OUT_CHILDLESS_GRACE_SECONDS + 60),
        ),
    }
    jobs["refresh"], run = await _stale_refresh(session)
    jobs["vrt regeneration"], generation, asset = await _stale_vrt(session)

    await settle(session, *jobs.values())

    for row in (*jobs.values(), run, generation, asset):
        await session.refresh(row)
    assert {
        name: (job.status, job.error_message, job.error_code)
        for name, job in jobs.items()
    } == {
        "stale running": ("failed", _STALE_RUNNING, "worker_lost"),
        "queued running": ("running", None, None),
        "live running": ("running", None, None),
        "dispatched pending": (
            "failed",
            STALE_PENDING_UNBOUND_MESSAGE,
            "stale_never_queued",
        ),
        "abandoned upload": (
            "cancelled",
            ABANDONED_UPLOAD_MESSAGE,
            "upload_abandoned",
        ),
        "bound pending": (
            "failed",
            STALE_PENDING_BOUND_MESSAGE,
            "stale_never_committed",
        ),
        "dispatched bound pending": (
            "failed",
            STALE_PENDING_UNBOUND_MESSAGE,
            "stale_never_queued",
        ),
        "young pending": ("pending", None, None),
        "childless fan-out": (
            "failed",
            FAN_OUT_DISPATCH_INTERRUPTED_MESSAGE,
            "dispatch_interrupted",
        ),
        "refresh": ("failed", STALE_PENDING_UNBOUND_MESSAGE, "stale_never_queued"),
        "vrt regeneration": ("failed", _STALE_RUNNING, "worker_lost"),
    }
    assert (run.status, run.error_code) == ("cancelled", ABANDONED_ERROR_CODE)
    assert (generation.status, asset.status) == ("failed", "ready")


@EVERY_SETTLER
async def test_an_analysis_job_past_its_lease_is_failed(
    test_db_session, settle
) -> None:
    """An analysis job 301 s past its heartbeat is failed under the analysis lease."""
    job = await _add(
        test_db_session,
        status="running",
        started_at=_ago(JOB_TIMEOUT_SECONDS),
        heartbeat_at=_ago(301),
        user_metadata={"analysis": {"operation": "buffer"}},
    )

    await settle(test_db_session, job)

    await test_db_session.refresh(job)
    assert (job.status, job.error_message) == (
        "failed",
        "Stale: running for over 5 minutes",
    )


@EVERY_SETTLER
async def test_an_analysis_job_inside_its_lease_is_left_running(
    test_db_session, settle
) -> None:
    """An analysis job well inside its 300 s lease stays running."""
    job = await _add(
        test_db_session,
        status="running",
        started_at=_ago(JOB_TIMEOUT_SECONDS),
        heartbeat_at=_ago(240),
        user_metadata={"analysis": {"operation": "buffer"}},
    )

    await settle(test_db_session, job)

    await test_db_session.refresh(job)
    assert job.status == "running"


@EVERY_SETTLER
async def test_every_caller_restores_a_dead_vrt_regeneration(
    test_db_session, settle
) -> None:
    """A dead VRT job's generation is failed and its asset restored."""
    job, generation, asset = await _stale_vrt(test_db_session)

    await settle(test_db_session, job)

    for row in (job, generation, asset):
        await test_db_session.refresh(row)
    assert (job.status, generation.status, asset.status) == (
        "failed",
        "failed",
        "ready",
    )
    assert asset.current_generation_id is None


@EVERY_SETTLER
async def test_every_caller_cancels_a_stale_jobs_abandoned_run(
    test_db_session, settle
) -> None:
    """A stale refresh job is failed and its abandoned run cancelled."""
    job, run = await _stale_refresh(test_db_session)

    await settle(test_db_session, job)

    await test_db_session.refresh(job)
    await test_db_session.refresh(run)
    assert job.status == "failed"
    assert (run.status, run.error_code) == ("cancelled", ABANDONED_ERROR_CODE)


@EVERY_SETTLER
async def test_every_caller_fails_a_childless_fan_out_parent(
    test_db_session, settle
) -> None:
    """A fan-out parent with no child past the grace is failed with its marker."""
    parent = await _add(
        test_db_session,
        status="fanned_out",
        completed_at=_ago(FAN_OUT_CHILDLESS_GRACE_SECONDS + 60),
    )

    await settle(test_db_session, parent)

    await test_db_session.refresh(parent)
    assert parent.status == "failed"
    assert (parent.user_metadata or {}).get(FAN_OUT_INTERRUPTED_METADATA_KEY) is True


async def _record_poll(session: AsyncSession, job: IngestJob) -> tuple[list[str], int]:
    """Poll ``job`` and return the statements it issued and the commits it made."""
    import app.core.db as core_db

    engine = core_db.engine.sync_engine
    statements: list[str] = []
    commits: list[object] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        # A transaction's `SET LOCAL` setup is the engine's, not the poll's.
        if not statement.lstrip().upper().startswith("SET "):
            statements.append(statement)

    def record_commit(conn) -> None:
        commits.append(conn)

    event.listen(engine, "before_cursor_execute", record)
    event.listen(engine, "commit", record_commit)
    try:
        await _poll(session, job)
    finally:
        event.remove(engine, "before_cursor_execute", record)
        event.remove(engine, "commit", record_commit)
    return statements, len(commits)


async def test_polling_a_healthy_job_runs_only_its_read(test_db_session) -> None:
    """A poll of a job the pass would leave alone issues one statement."""
    healthy = [
        await _add(
            test_db_session,
            status="running",
            started_at=_ago(JOB_TIMEOUT_SECONDS + 60),
            heartbeat_at=_ago(30),
        ),
        await _add(
            test_db_session,
            status="running",
            started_at=_ago(120),
            heartbeat_at=_ago(30),
            user_metadata={"analysis": {"operation": "buffer"}},
        ),
        await _add(test_db_session, status="pending", file_path=""),
        await _add(
            test_db_session,
            status="pending",
            file_path="staging/settle/frozen/roads.geojson",
            created_at=_ago(stale_pending_cutoff_seconds(completion_bound=False) + 60),
        ),
        await _add(test_db_session, status="fanned_out", completed_at=_ago(10)),
        await _add(test_db_session, status="complete", completed_at=_ago(10)),
    ]
    stale = await _stale_running(test_db_session)

    for job in healthy:
        status = job.status
        statements, commits = await _record_poll(test_db_session, job)
        assert len(statements) == 1, (status, statements)
        assert statements[0].lstrip().upper().startswith("SELECT"), (status, statements)
        assert commits == 0, status
    # The recorder sees a settling poll, so its silence above is not blindness.
    statements, commits = await _record_poll(test_db_session, stale)
    assert len(statements) > 2
    assert commits == 1


@pytest.mark.parametrize("held_by", ["todo pending", "todo running", "child"])
async def test_polling_a_stale_job_something_holds_runs_one_read_more(
    test_db_session, held_by
) -> None:
    """A poll of a stale job its queue or children hold reads it, checks, and stops."""
    if held_by == "child":
        job = await _add(
            test_db_session,
            status="fanned_out",
            completed_at=_ago(FAN_OUT_CHILDLESS_GRACE_SECONDS + 60),
        )
        await _add(
            test_db_session,
            status="running",
            started_at=_ago(30),
            heartbeat_at=_ago(30),
            user_metadata={"fan_out_parent_id": str(job.id)},
        )
    else:
        job = (
            await _stale_pending(test_db_session, bound=False)
            if held_by == "todo pending"
            else await _stale_running(test_db_session)
        )
        await _queue_todo_entry(test_db_session, job.id)
    status = job.status

    statements, commits = await _record_poll(test_db_session, job)

    assert len(statements) == 2, statements
    assert commits == 0
    await test_db_session.refresh(job)
    assert job.status == status


async def test_a_poll_settles_only_its_own_job(test_db_session) -> None:
    """A poll's pass leaves every other job, refresh run and VRT generation alone."""
    polled = await _stale_running(test_db_session)
    other_job, other_run = await _stale_refresh(test_db_session)
    vrt_job, generation, asset = await _stale_vrt(test_db_session)

    await _poll(test_db_session, polled)

    for row in (polled, other_job, other_run, vrt_job, generation, asset):
        await test_db_session.refresh(row)
    assert polled.status == "failed"
    assert (other_job.status, other_run.status) == ("pending", "pending")
    assert (vrt_job.status, generation.status, asset.status) == (
        "running",
        "running",
        "regenerating",
    )


@STALE_SETTLERS
async def test_a_running_job_with_a_fresh_heartbeat_is_left_alone(
    test_db_session, settle
) -> None:
    """A job whose worker still renews its lease stays running, however old."""
    job = await _add(
        test_db_session,
        status="running",
        started_at=_ago(JOB_TIMEOUT_SECONDS + 60),
        heartbeat_at=_ago(30),
    )

    await settle(test_db_session)

    await test_db_session.refresh(job)
    assert job.status == "running"
    assert job.completed_at is None


async def test_recovery_logs_each_job_it_settles(test_db_session) -> None:
    """Recovery names every job it settles in its own log line."""
    running = await _stale_running(test_db_session)
    pending = await _stale_pending(test_db_session, bound=False)

    with patch.object(worker_module, "log") as log:
        await worker_module.recover_stale_jobs()

    logged = {
        call.kwargs.get("job_id"): (call.args[0], call.kwargs.get("status"))
        for call in log.warning.call_args_list
    }
    assert logged[str(running.id)] == ("Recovered stale running job", None)
    assert logged[str(pending.id)] == ("Recovered orphaned pending job", "failed")


async def _a_settler_waits_on_a_row_lock(observer: AsyncSession) -> bool:
    waiting = await observer.scalar(
        text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() "
            "AND state = 'active' "
            "AND wait_event_type = 'Lock' "
            "AND query ILIKE '%ingest_jobs%'"
        )
    )
    # Activity is snapshotted per transaction, so each poll needs a new one.
    await observer.rollback()
    return waiting > 0


def _settled_ids(outcome) -> set:
    return set(outcome._settled_running_ids) | {
        job_id for job_id, _status in outcome._settled_pending
    }


def _hold_the_first_caller(monkeypatch, outcomes, holding, release) -> None:
    """Make the first caller of the pass hold its settled rows until released."""
    real_settle = sweep_module.settle_stale_jobs

    async def settle_and_hold_the_first_caller(db, now, **scope):
        outcome = await real_settle(db, now, **scope)
        outcomes.append(outcome)
        if len(outcomes) == 1:
            holding.set()
            with anyio.fail_after(30):
                await release.wait()
        return outcome

    for module in (sweep_module, router_module):
        monkeypatch.setattr(
            module, "settle_stale_jobs", settle_and_hold_the_first_caller
        )


async def _lifespan_sweep() -> None:
    from app.core.db import async_session

    async with async_session() as session:
        await sweep_module.fail_stale_jobs(session)


@pytest.mark.parametrize("first", ["recovery", "sweep"])
@pytest.mark.parametrize("stale", ["pending", "running"])
async def test_a_concurrent_sweep_and_recovery_settle_each_row_once(
    test_db_session, monkeypatch, first, stale
) -> None:
    """Recovery and the sweep running at once settle every stale row exactly once."""
    # Settle this database's leftovers first, so no other row is contended.
    await sweep_module.fail_stale_jobs(test_db_session)
    if stale == "pending":
        jobs = [
            await _stale_pending(test_db_session, bound=False),
            await _stale_pending(test_db_session, bound=True),
        ]
    else:
        jobs = [await _stale_running(test_db_session)]
    job_ids = {job.id for job in jobs}

    outcomes = []
    first_holds_its_rows = anyio.Event()
    release = anyio.Event()
    _hold_the_first_caller(monkeypatch, outcomes, first_holds_its_rows, release)
    callers = {
        "recovery": worker_module.recover_stale_jobs,
        "sweep": _lifespan_sweep,
    }
    second = "sweep" if first == "recovery" else "recovery"

    async with anyio.create_task_group() as tg:
        tg.start_soon(callers[first])
        with anyio.fail_after(30):
            await first_holds_its_rows.wait()
        tg.start_soon(callers[second])
        with anyio.fail_after(30):
            if stale == "pending":
                # The second caller's UPDATE blocks on a row the first holds.
                while not await _a_settler_waits_on_a_row_lock(test_db_session):
                    # test-wait: poll interval until the second caller waits on the first's row lock
                    await anyio.sleep(0.05)
            else:
                # SKIP LOCKED: the second caller passes the held row by.
                while len(outcomes) < 2:
                    # test-wait: poll interval until both settlement outcomes are recorded
                    await anyio.sleep(0.05)
        release.set()

    held, other = outcomes
    assert job_ids <= _settled_ids(held)
    assert not job_ids & _settled_ids(other)
    for job in jobs:
        await test_db_session.refresh(job)
        assert job.status == "failed"


@pytest.mark.parametrize("first", ["poll", "sweep"])
async def test_a_concurrent_poll_and_sweep_settle_a_stale_job_once(
    test_db_session, monkeypatch, first
) -> None:
    """A poll and the sweep at once write a stale job, and its run, once."""
    from app.core.db import async_session

    await sweep_module.fail_stale_jobs(test_db_session)
    job, run = await _stale_refresh(test_db_session)
    # Read up front: the lock watcher's rollbacks expire every loaded row.
    job_id, dataset_id, owner = job.id, job.dataset_id, job.created_by

    outcomes = []
    first_holds_its_rows = anyio.Event()
    release = anyio.Event()
    _hold_the_first_caller(monkeypatch, outcomes, first_holds_its_rows, release)

    async def job_status_poll() -> None:
        async with async_session() as session:
            await router_module.get_job_status(
                job_id, _REQUEST, SimpleNamespace(id=owner), session
            )

    callers = {"poll": job_status_poll, "sweep": _lifespan_sweep}
    second = "sweep" if first == "poll" else "poll"

    async with anyio.create_task_group() as tg:
        tg.start_soon(callers[first])
        with anyio.fail_after(30):
            await first_holds_its_rows.wait()
        tg.start_soon(callers[second])
        with anyio.fail_after(30):
            # The second caller's UPDATE blocks on the job row the first holds.
            while not await _a_settler_waits_on_a_row_lock(test_db_session):
                # test-wait: poll interval until the second caller waits on the job row
                await anyio.sleep(0.05)
        release.set()

    held, other = outcomes
    assert job_id in _settled_ids(held)
    assert job_id not in _settled_ids(other)
    abandoned_events = await test_db_session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action == "refresh.abandoned",
            AuditLog.resource_id == dataset_id,
        )
    )
    assert abandoned_events == 1
    await test_db_session.refresh(run)
    assert (run.status, run.error_code) == ("cancelled", ABANDONED_ERROR_CODE)


async def _reservation(session: AsyncSession, *, age: float) -> IngestJob:
    """A manifest apply's downloading reservation, last alive ``age`` seconds ago."""
    return await _add(
        session,
        status="running",
        started_at=_ago(age),
        created_by=await get_user_id(session, "admin"),
        user_metadata={
            "manifest_key": f"settle-{uuid.uuid4().hex[:8]}",
            MANIFEST_STAGE_METADATA_KEY: MANIFEST_STAGE_DOWNLOADING,
        },
    )


@RESERVATION_SETTLERS
async def test_every_caller_settles_a_manifest_reservation_alike(
    test_db_session, settle
) -> None:
    """Every caller, manifest expiry included, fails a lapsed reservation alike and keeps a live one."""
    lapsed = await _reservation(test_db_session, age=JOB_TIMEOUT_SECONDS + 60)
    live = await _reservation(test_db_session, age=JOB_TIMEOUT_SECONDS - 60)

    await settle(test_db_session, lapsed, live)

    await test_db_session.refresh(lapsed)
    await test_db_session.refresh(live)
    assert (lapsed.status, lapsed.error_message) == ("failed", _STALE_RUNNING)
    # The stage marker stays on a settled row; the in-flight read skips it.
    assert lapsed.user_metadata[MANIFEST_STAGE_METADATA_KEY] == (
        MANIFEST_STAGE_DOWNLOADING
    )
    assert (live.status, live.error_message) == ("running", None)


def _record_ends(monkeypatch) -> dict:
    """Add an owner that records every end the ledger hands its owners."""
    ends: dict = {}

    async def _record(session, end) -> None:
        ends[end.job_id] = (end.transition, end.status, end.code, end.reason)

    monkeypatch.setattr(
        ledger, "_OWNERS", {**ledger._OWNERS, "recorder": LinkedOwner(_record)}
    )
    return ends


async def test_each_stale_class_ends_through_the_ledger(
    test_db_session, monkeypatch
) -> None:
    """Each stale class ends through the ledger, which hands its owners the class's code and reason."""
    ends = _record_ends(monkeypatch)
    jobs = {
        "stale running": await _stale_running(test_db_session),
        "live running": await _add(
            test_db_session,
            status="running",
            started_at=_ago(JOB_TIMEOUT_SECONDS + 60),
            heartbeat_at=_ago(30),
        ),
        "dispatched pending": await _stale_pending(test_db_session, bound=False),
        "abandoned upload": await _stale_pending(
            test_db_session, bound=False, stamped=False
        ),
        "bound pending": await _stale_pending(
            test_db_session, bound=True, stamped=False
        ),
        "dispatched bound pending": await _stale_pending(test_db_session, bound=True),
        "young pending": await _add(test_db_session, status="pending", file_path=""),
        "childless fan-out": await _add(
            test_db_session,
            status="fanned_out",
            completed_at=_ago(FAN_OUT_CHILDLESS_GRACE_SECONDS + 60),
        ),
    }

    await sweep_module.fail_stale_jobs(test_db_session)

    stale_end = "settle_stale"
    assert {name: ends.get(job.id) for name, job in jobs.items()} == {
        "stale running": (stale_end, "failed", "worker_lost", _STALE_RUNNING),
        "live running": None,
        "dispatched pending": (
            stale_end,
            "failed",
            "never_started",
            STALE_PENDING_UNBOUND_MESSAGE,
        ),
        "abandoned upload": (
            stale_end,
            "cancelled",
            "never_started",
            ABANDONED_UPLOAD_MESSAGE,
        ),
        "bound pending": (
            stale_end,
            "failed",
            "never_started",
            STALE_PENDING_BOUND_MESSAGE,
        ),
        "dispatched bound pending": (
            stale_end,
            "failed",
            "never_started",
            STALE_PENDING_UNBOUND_MESSAGE,
        ),
        "young pending": None,
        "childless fan-out": (
            stale_end,
            "failed",
            "dispatch_interrupted",
            FAN_OUT_DISPATCH_INTERRUPTED_MESSAGE,
        ),
    }


@pytest.mark.parametrize("moved", ["claimed", "retried", "restaged"])
async def test_a_row_that_moves_under_the_pass_is_left_alone(
    test_db_session, monkeypatch, moved
) -> None:
    """A stale row claimed, re-attempted or restaged after the pass read it ends nothing."""
    ends = _record_ends(monkeypatch)
    job = await _stale_pending(test_db_session, bound=False)
    job_id, attempt_id = job.id, job.attempt_id
    change = {
        "claimed": {"status": "running", "started_at": _ago(0)},
        "retried": {"attempt_id": uuid.uuid4()},
        "restaged": {
            "user_metadata": {**job.user_metadata, "staged_at": _ago(0).isoformat()}
        },
    }[moved]
    end_stale = sweep_module.end_stale

    async def _moved_first(session, target_id, *args, **kwargs):
        if target_id == job_id:
            from app.core.db import async_session

            async with async_session() as other:
                await other.execute(
                    update(IngestJob).where(IngestJob.id == job_id).values(**change)
                )
                await other.commit()
        return await end_stale(session, target_id, *args, **kwargs)

    monkeypatch.setattr(sweep_module, "end_stale", _moved_first)
    outcome = await sweep_module.settle_stale_jobs(
        test_db_session, datetime.now(timezone.utc), job_ids=(job_id,)
    )
    await test_db_session.commit()

    assert job_id not in ends
    assert (outcome.pending_failed, outcome.pending_cancelled) == (0, 0)
    row = (
        await test_db_session.execute(
            select(
                IngestJob.status, IngestJob.attempt_id, IngestJob.error_message
            ).where(IngestJob.id == job_id)
        )
    ).one()
    expected_attempt = change.get("attempt_id", attempt_id)
    assert tuple(row) == (change.get("status", "pending"), expected_attempt, None)


async def test_a_raising_hook_rolls_back_its_row_and_stops_the_pass(
    test_db_session, monkeypatch
) -> None:
    """A hook that raises undoes its own row's end and stops the pass, so its caller commits nothing."""
    age = stale_pending_cutoff_seconds(completion_bound=False) + 60
    oldest, refused, newest = [
        await _add(
            test_db_session,
            status="pending",
            file_path="",
            created_at=_ago(age + offset),
            user_metadata={COMMIT_ATTEMPTED_METADATA_KEY: _ago(age).isoformat()},
        )
        for offset in (20, 10, 0)
    ]
    ids = [oldest.id, refused.id, newest.id]

    async def _refuse(session, end) -> None:
        if end.job_id == ids[1]:
            raise RuntimeError("linked row refused")

    monkeypatch.setattr(
        ledger, "_OWNERS", {**ledger._OWNERS, "refuses": LinkedOwner(_refuse)}
    )

    async def _statuses() -> list[str]:
        rows = await test_db_session.execute(
            select(IngestJob.id, IngestJob.status).where(IngestJob.id.in_(ids))
        )
        found = dict(rows.all())
        return [found[job_id] for job_id in ids]

    with pytest.raises(RuntimeError, match="linked row refused"):
        await sweep_module.settle_stale_jobs(
            test_db_session, datetime.now(timezone.utc), job_ids=ids
        )
    # Inside the pass's transaction: the rows before it ended, its own did
    # not, and the pass stopped before the rows after it.
    assert await _statuses() == ["failed", "pending", "pending"]
    await test_db_session.rollback()

    with pytest.raises(RuntimeError, match="linked row refused"):
        await sweep_module.fail_stale_jobs(test_db_session)
    await test_db_session.rollback()
    assert await _statuses() == ["pending", "pending", "pending"]
