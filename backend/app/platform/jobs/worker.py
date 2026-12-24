"""Standalone Procrastinate worker module.

Runs the worker loop with a co-located health server, job metrics collector,
stale job recovery, and graceful shutdown via Procrastinate's native
shutdown_graceful_timeout parameter.

Usage:
    python -m app.worker
"""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import structlog
import uvicorn
from sqlalchemy import func, select, text

from app.core.config import settings
from app.core.logging_config import setup_logging
from app.core.runtime.gdal_env import configure_gdal_s3_env
from app.core.runtime.staging import (
    ensure_staging_ready,
    redirect_tempfile_to_staging,
    sweep_orphaned_exports,
    sweep_stale_gdal_header_files,
)

# Redirect stdlib tempfile to the staging volume BEFORE any task module is
# imported, or the COG sanity check in tasks_raster reads the worker's small
# `/tmp` tmpfs and rejects rasters that fit fine on the staging volume.
redirect_tempfile_to_staging(settings.upload_staging_dir)

# Before any GDAL/rasterio use — /vsis3/ reads need the custom
# S3 endpoint derived into AWS_* env, and GDAL subprocesses inherit os.environ.
configure_gdal_s3_env(settings)

setup_logging(
    json_logs=settings.log_json,
    log_level=settings.log_level,
)
structlog.contextvars.bind_contextvars(service="worker")
log = structlog.get_logger()


# Stable app-unique integer used for the PostgreSQL advisory lock that
# prevents concurrent stale-job recovery across multiple worker processes.
RECOVERY_LOCK_KEY = 224_001


async def _recover_stale_jobs_for_current_scope() -> None:
    """Settle stale jobs once, before this worker takes its first delivery.

    Runs the lifespan sweep's settlement pass (``settle_stale_jobs``) and the
    same post-commit artifact reap. The retention purge and the staging
    housekeeping stay with the sweep. A worker that fails to take the
    advisory lock skips recovery.
    """
    from app.core.db import async_session
    from app.platform.jobs.sweep import (
        _reap_committed_staged_paths,
        collect_unreaped_artifacts,
        publish_refresh_reconciliation,
        settle_stale_jobs,
    )

    async with async_session() as session:
        # The lock only keeps two workers' recoveries apart. The lifespan
        # sweep never takes it; the pass's own row locks keep the two from
        # settling one row twice. Released when the transaction ends.
        lock_result = await session.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"),
            {"key": RECOVERY_LOCK_KEY},
        )
        if not lock_result.scalar():
            log.info("Stale job recovery skipped — another worker holds the lock")
            return

        outcome = await settle_stale_jobs(session, datetime.now(timezone.utc))
        outcome = await collect_unreaped_artifacts(session, outcome)
        await session.commit()

    publish_refresh_reconciliation(outcome)
    # Only after the commit: a reap before it could delete an artifact that a
    # rolled-back settlement still owns.
    outcome = await _reap_committed_staged_paths(outcome)
    from app.processing.ingest.publish_followups import run_owed_publish_followups

    await run_owed_publish_followups()
    for job_id in outcome._settled_running_ids:
        log.warning("Recovered stale running job", job_id=str(job_id))
    for job_id, status in outcome._settled_pending:
        log.warning("Recovered orphaned pending job", job_id=str(job_id), status=status)
    if outcome.total_affected or outcome._refresh_runs_reconciled:
        log.info(
            "Stale job recovery complete",
            running_recovered=outcome.running_failed,
            pending_recovered=len(outcome._settled_pending),
            vrt_assets_recovered=outcome.vrt_assets_recovered,
            vrt_gens_failed=outcome.vrt_generations_failed,
            refresh_runs_reconciled=outcome._refresh_runs_reconciled,
        )


# A worker killed mid-job leaves its queue row in `doing` forever.
# Procrastinate tracks worker heartbeats, so "this worker is gone" can be
# read rather than guessed. The window is deliberately generous, since
# waiting costs a stale metric but being wrong fails live work. Covers the
# final heartbeat interval (10s default) plus the unregister that follows
# the graceful wait.
_STALLED_SHUTDOWN_MARGIN_SECONDS = 60


def stalled_worker_seconds() -> int:
    """Heartbeat silence after which a worker counts as dead.

    Floored at ``JOB_TIMEOUT_SECONDS`` (60 min), the threshold the
    ingest_jobs stale sweep uses.

    This sweep is global, so a threshold derived from THIS
    process's config would let a general worker fail a split-queue raster
    worker's live job. Past the hour the reaper has already failed the
    user-facing ingest_jobs row, so failing the queue row too is consistent
    — no fleet-wide config coordination needed.

    Still maxed against the local graceful window. A worker on procrastinate
    3.11 stops its heartbeat BEFORE waiting ``shutdown_graceful_timeout``;
    3.12 keeps it going until the drain ends. The two can run side by side
    during a rolling upgrade, so a longer configured window would otherwise
    get the 3.11 worker's long jobs swept out from under it.
    """
    from app.platform.jobs.router import JOB_TIMEOUT_SECONDS

    return max(
        JOB_TIMEOUT_SECONDS,
        settings.worker_shutdown_timeout + _STALLED_SHUTDOWN_MARGIN_SECONDS,
    )


# A startup-only sweep is always one restart behind — under
# `restart: unless-stopped` a crashed worker is back in seconds while its
# last heartbeat is still fresh, so the startup pass skips the row it
# exists to reap. Sweeping on an interval fails a stranded job ~1 cycle
# after it goes stale.
STALLED_QUEUE_SWEEP_INTERVAL_SECONDS = 60


async def _ingest_jobs_still_leasing(jobs: list) -> set[str]:
    """Of ``jobs``, the ingest_jobs ids whose row is provably still working.

    The worker heartbeat and the ingest task's own lease are
    INDEPENDENT signals — a worker on procrastinate 3.11 stops the heartbeat
    before waiting out ``shutdown_graceful_timeout`` (3.12 keeps it going
    until the drain ends), while ``maintain_ingest_job_heartbeat`` keeps
    renewing the lease. So a silent worker doesn't imply dead work; trust the
    row's own fresh lease over any timeout. The threshold is the backstop for
    jobs with no lease to read (non-ingest tasks carry no ``job_id``).

    Grouped by tenant, since ``ingest_jobs`` is FORCE-RLS
    scoped — an un-tenanted SELECT sees nothing and every hosted lease would
    read as dead, the exact failure this guard exists to prevent.
    """
    import uuid as uuid_mod

    # tenant_id (None in single-tenant) -> ingest_jobs ids deferred under it.
    by_tenant: dict[str | None, set[uuid_mod.UUID]] = {}
    for job in jobs:
        # NB: the DB column is `args`, but Job.from_row maps it to `task_kwargs`.
        kwargs = getattr(job, "task_kwargs", None)
        if not isinstance(kwargs, dict):
            continue
        raw = kwargs.get("job_id")
        if not raw:
            continue
        try:
            job_uuid = uuid_mod.UUID(str(raw))
        except ValueError:  # not an ingest task's job_id — no lease to read
            continue
        tenant = kwargs.get("tenant_id")
        by_tenant.setdefault(str(tenant) if tenant else None, set()).add(job_uuid)
    if not by_tenant:
        return set()

    from app.core.db.tenant_session import tenant_job_context

    alive: set[str] = set()
    for tenant_id, ids in by_tenant.items():
        try:
            if tenant_id is None:
                alive |= await _leasing_ingest_job_ids(ids)
            else:
                with tenant_job_context(tenant_id):
                    alive |= await _leasing_ingest_job_ids(ids)
        except Exception:  # broad: one tenant's lookup must not strand the rest
            # Liveness unknown → treat as alive. An unreaped row is a stale
            # metric; a wrongly reaped one is lost work.
            log.warning(
                "Lease lookup failed — leaving those queue jobs alone this cycle",
                tenant_id=tenant_id,
                exc_info=True,
            )
            alive |= {str(i) for i in ids}
    return alive


async def _leasing_ingest_job_ids(ids: set) -> set[str]:
    """Ids among ``ids`` whose ingest_jobs row is ``running`` on a fresh lease."""
    from app.core.db import async_session
    from app.platform.jobs.models import IngestJob
    from app.platform.jobs.router import JOB_TIMEOUT_SECONDS

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=JOB_TIMEOUT_SECONDS)
    async with async_session() as session:
        rows = await session.execute(
            select(IngestJob.id).where(
                IngestJob.id.in_(ids),
                IngestJob.status == "running",
                func.coalesce(IngestJob.heartbeat_at, IngestJob.started_at) >= cutoff,
            )
        )
        return {str(row[0]) for row in rows.all()}


async def _purge_stalled_queue_row_tokens(job_ids: list) -> None:
    """Drop the service tokens of the rows this sweep just failed. Never raises.

    A crashed worker never reaches
    ``purge_token_on_failure``, so this transition is the first moment its
    token is provably dead weight. Without it the row waits for
    ``purge_terminal_job_tokens``, a whole API sweeper cadence later.
    """
    if not job_ids:
        return
    from app.core.db import async_session
    from app.platform.jobs.sweep import purge_queue_row_args

    try:
        async with async_session() as session:
            await purge_queue_row_args(session, job_ids)
    except Exception:  # broad: the periodic backstop still covers these rows
        log.warning(
            "Stalled queue token purge failed", job_count=len(job_ids), exc_info=True
        )


async def fail_stalled_queue_jobs() -> int:
    """Fail procrastinate rows whose worker died mid-job. Returns the count.

    The ingest_jobs stale sweep gives the user a verdict but never
    transitions the queue row, so without this queue depth would count
    phantom in-flight work per worker kill. Fail rather than requeue: ingest
    tasks are not idempotency-audited.

    Caller must hold an open connector. Runs once per process, not once per
    tenant — procrastinate's queue tables aren't RLS-partitioned.
    """
    from procrastinate.jobs import Status

    from app.processing.ingest.tasks import task_app

    manager = task_app.job_manager
    # One value for both calls in this sweep AND for run_worker_async's
    # stalled_worker_timeout — see that call site for why they must agree.
    seconds = stalled_worker_seconds()
    stalled = list(await manager.get_stalled_jobs(seconds_since_heartbeat=seconds))
    alive = await _ingest_jobs_still_leasing(stalled)
    failed = 0
    failed_ids: list = []
    for job in stalled:
        if job.id is None:  # unpersisted job — nothing to transition
            continue
        kwargs = job.task_kwargs if isinstance(job.task_kwargs, dict) else {}
        if str(kwargs.get("job_id")) in alive:
            log.info(
                "Skipping stalled queue job — its ingest job is still leasing",
                procrastinate_job_id=job.id,
                ingest_job_id=str(kwargs.get("job_id")),
            )
            continue
        await manager.finish_job_by_id_async(
            job_id=job.id, status=Status.FAILED, delete_job=False
        )
        # This path calls `finish_job_by_id_async` directly, bypassing the
        # counting wrapper, so it counts here, after the await. `getattr`:
        # an attribute read outside count_failed_job's guard could abort the
        # rest of the sweep.
        count_failed_job(getattr(job, "queue", None))
        failed += 1
        failed_ids.append(job.id)
        log.warning(
            "Failed stalled queue job — its worker stopped heartbeating",
            procrastinate_job_id=job.id,
            task_name=job.task_name,
        )
    await _purge_stalled_queue_row_tokens(failed_ids)
    # Drop the dead workers' rows too, so the heartbeat table doesn't grow one
    # tombstone per killed worker.
    pruned = await manager.prune_stalled_workers(seconds_since_heartbeat=seconds)
    if failed or pruned:
        log.info(
            "Stalled queue sweep complete",
            jobs_failed=failed,
            jobs_skipped_alive=len(stalled) - failed,
            workers_pruned=len(pruned),
        )
    return failed


async def _sweep_stalled_queue_safely() -> None:
    """Run one sweep; never let a failure block startup or kill the loop."""
    try:
        await fail_stalled_queue_jobs()
    except Exception:  # broad: best-effort housekeeping, never fatal to the worker
        log.warning("Stalled queue sweep failed", exc_info=True)


async def run_stalled_queue_sweeps() -> None:
    """Sweep stalled queue rows on an interval for the life of the worker.

    Sleeps first: the caller runs the startup pass itself, and re-sweeping
    immediately would find nothing new.
    """
    while True:
        await asyncio.sleep(STALLED_QUEUE_SWEEP_INTERVAL_SECONDS)
        await _sweep_stalled_queue_safely()


async def _registered_tenant_ids_for_recovery() -> list[str]:
    """Read the global tenant registry without touching an RLS child table."""
    from app.core.db import async_session

    async with async_session() as session:
        result = await session.execute(
            text("SELECT id FROM catalog.tenants ORDER BY id")
        )
        return [str(tenant_id) for tenant_id in result.scalars()]


async def run_storage_cleanup() -> None:
    """Run on startup and every minute, independent of queue progress."""
    from app.core.db.tenant_session import tenant_job_context
    from app.core.tenancy import is_multi_tenant
    from app.platform.jobs.deleted_storage import sweep_deleted_storage

    while True:
        try:
            tenants = (
                await _registered_tenant_ids_for_recovery()
                if is_multi_tenant()
                else [None]
            )
            for tenant in tenants:
                try:
                    with tenant_job_context(tenant):
                        await sweep_deleted_storage()
                except Exception as exc:  # broad: isolate failures to this tenant
                    log.warning(
                        "dataset_storage_cleanup_sweep_failed",
                        error_type=type(exc).__name__,
                    )
        except Exception as exc:  # broad: a registry outage must not stop future passes
            log.warning(
                "dataset_storage_cleanup_registry_failed", error_type=type(exc).__name__
            )
        await asyncio.sleep(60)


async def recover_stale_jobs() -> None:
    """Recover stale jobs once globally or once per hosted tenant.

    Single-tenant mode makes one direct recovery call. In hosted mode
    ``ingest_jobs`` is FORCE-RLS protected, so each recovery must run with an
    active tenant GUC. A failure is isolated to that tenant and is logged
    before recovery continues for the rest of the fleet.
    """
    from app.core.db.tenant_session import tenant_job_context
    from app.core.tenancy import is_multi_tenant

    if not is_multi_tenant():
        await _recover_stale_jobs_for_current_scope()
        return

    for tenant_id in await _registered_tenant_ids_for_recovery():
        try:
            with tenant_job_context(tenant_id):
                await _recover_stale_jobs_for_current_scope()
        except Exception as exc:  # broad: startup recovery continues per tenant
            log.warning(
                "Stale job recovery failed for tenant",
                tenant_id=tenant_id,
                error=str(exc),
                exc_info=True,
            )


_OUTCOME_COUNTERS_ATTR = "_geolens_job_outcome_counters_installed"


def install_job_outcome_counters(task_app) -> None:
    """Count a job's outcome once its terminal row is written, not before.

    A ``GROUP BY status`` poll over ``procrastinate_jobs`` can't supply the
    completed/failed counters: this worker runs ``delete_jobs="successful"``,
    so no ``succeeded`` row (or its cascade-deleted events) ever survives
    for the poll to see. The only place the transition is observable is
    inside the process that performs it — the failed-delta arithmetic would
    break the same way once ``purge_expired_terminal_jobs`` deletes rows.

    Hangs off the JOB MANAGER, not worker middleware —
    Procrastinate runs middleware before ``_persist_job_status``, so it
    would count a completion whose terminal row was never written. Wrapping
    ``finish_job`` counts strictly after the row lands, and leaves both
    counters untouched on exception.

    Wrapping ``finish_job`` also avoids re-deriving Procrastinate's own
    outcome: a retry goes through ``retry_job`` instead (not a failure), and
    an abort is counted as neither.

    Idempotent via a sentinel on the manager, so a re-entrant call can't
    stack wrappers and double count.
    """
    from procrastinate.jobs import Status

    manager = task_app.job_manager
    # `is True`, not truthiness — a test double/proxy answering every
    # attribute would otherwise report itself already installed.
    if getattr(manager, _OUTCOME_COUNTERS_ATTR, False) is True:
        return
    original_finish_job = manager.finish_job

    async def _finish_job_and_count(*args, **kwargs):
        await original_finish_job(*args, **kwargs)
        # Only after the await: a persistence failure raises above this line
        # and neither counter moves.
        try:
            job = kwargs.get("job") if "job" in kwargs else (args[0] if args else None)
            status = (
                kwargs.get("status")
                if "status" in kwargs
                else (args[1] if len(args) > 1 else None)
            )
            queue = getattr(job, "queue", None)
            if status == Status.SUCCEEDED:
                count_completed_job(queue)
            elif status == Status.FAILED:
                count_failed_job(queue)
        except Exception:  # broad: the terminal row is already written
            # Reading the job/status must not undo a persisted outcome.
            log.warning("Failed to count a job outcome", exc_info=True)

    manager.finish_job = _finish_job_and_count
    setattr(manager, _OUTCOME_COUNTERS_ATTR, True)


def count_completed_job(queue: str | None) -> None:
    """Record one completed job on *queue*.

    Never let a metrics failure change a job's outcome: a Prometheus registry
    problem costs a log line rather than a re-run of a finished ingest.
    """
    try:
        from app.observability.metrics.jobs import jobs_completed_total

        jobs_completed_total.labels(queue=queue or "default").inc()
    except Exception:  # broad: a metrics failure must never change an outcome
        log.warning("Failed to count a completed job", exc_info=True)


def count_failed_job(queue: str | None) -> None:
    """Record one terminal failure on *queue*.

    The single place the failed counter moves, so the
    manager wrapper and the stalled-job sweep cannot drift apart.
    """
    try:
        from app.observability.metrics.jobs import jobs_failed_total

        jobs_failed_total.labels(queue=queue or "default").inc()
    except Exception:  # broad: a metrics failure must never change an outcome
        log.warning("Failed to count a failed job", exc_info=True)


# Six hours is well under the shortest sensible
# INGEST_JOBS_RETENTION_DAYS and keeps the delete's cost off the hot path.
TERMINAL_JOB_PURGE_INTERVAL_SECONDS = 6 * 3600


async def purge_expired_terminal_jobs() -> None:
    """Age out failed, cancelled and aborted queue rows and their events.

    Only successful jobs clear themselves (``delete_jobs="successful"``
    plus cascade-deleted events); every failure/cancellation/abort would
    otherwise leave rows forever, and the mirror row ages out on
    ``INGEST_JOBS_RETENTION_DAYS`` separately, leaving them unattributable.

    Keyed to the same ``INGEST_JOBS_RETENTION_DAYS`` so the queue row and
    its mirror age out together. 0 disables it.

    One unfiltered call, not one per queue: the status and age rules are the
    same for every queue, so N per-queue calls would only repeat the query.

    Caller must hold an open connector.
    """
    from app.processing.ingest.tasks import task_app

    days = settings.ingest_jobs_retention_days
    if days <= 0:
        return
    await task_app.job_manager.delete_old_jobs(
        nb_hours=days * 24,
        include_failed=True,
        include_cancelled=True,
        include_aborted=True,
    )
    log.info("Purged expired terminal queue jobs", retention_days=days)


async def _purge_terminal_jobs_safely() -> None:
    """Run one purge; never let a failure kill the loop or block startup."""
    try:
        await purge_expired_terminal_jobs()
    except Exception:  # broad: best-effort housekeeping, never fatal to the worker
        log.warning("Terminal queue job purge failed", exc_info=True)


async def run_terminal_job_purges() -> None:
    """Purge terminal queue rows on an interval for the life of the worker.

    Sleeps first, like ``run_stalled_queue_sweeps``: the caller runs the
    startup pass itself.
    """
    while True:
        await asyncio.sleep(TERMINAL_JOB_PURGE_INTERVAL_SECONDS)
        await _purge_terminal_jobs_safely()


# Scheduled refreshes use an immutable short claim deadline rather than the
# hour-long generic ingest timeout. This neutral core sweep releases the
# active-run reservation if an optional overlay scheduler enqueued work that no
# live subscriber ever claims.
SCHEDULED_REFRESH_EXPIRY_SWEEP_INTERVAL_SECONDS = 60


async def _expire_unclaimed_scheduled_refreshes_safely() -> None:
    """Settle expired pending scheduled runs without depending on an overlay."""
    from app.core.db import async_session
    from app.platform.refresh.service import expire_unclaimed_admitted_runs

    try:
        async with async_session() as session:
            expired = await expire_unclaimed_admitted_runs(session)
            await session.commit()
        if expired:
            log.warning(
                "scheduled_refresh_claims_expired",
                count=len(expired),
                run_ids=[str(run_id) for run_id in expired],
            )
    except Exception:  # broad: a recovery sweep must not take down the job worker
        log.exception("scheduled_refresh_expiry_sweep_failed")


async def _queue_crs_facts_repair_safely() -> None:
    """Queue one CRS facts repair now rather than wait for its periodic slot."""
    from procrastinate.exceptions import AlreadyEnqueued

    from app.processing.ingest.tasks_crs_facts import repair_crs_facts

    try:
        await repair_crs_facts.defer_async()
    except AlreadyEnqueued:
        pass
    except Exception:  # broad: the periodic run still fills these rows
        log.warning("crs_facts_repair_queue_failed", exc_info=True)


async def run_scheduled_refresh_expiry_sweeps() -> None:
    """Sweep expired unclaimed scheduled admissions for the worker lifetime."""
    while True:
        await asyncio.sleep(SCHEDULED_REFRESH_EXPIRY_SWEEP_INTERVAL_SECONDS)
        await _expire_unclaimed_scheduled_refreshes_safely()


async def run_health_server() -> None:
    """Run the worker health server on port 8001."""
    config = uvicorn.Config(
        "app.observability.health.worker:app",
        host="0.0.0.0",
        port=8001,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    await server.serve()


async def run_worker_loops(task_app, loops: list[dict[str, Any]]) -> None:
    """Run one Procrastinate loop per options dict until one of them returns.

    With several, the first to return or fail stops the others. They drain
    together, and the first error is raised once all have ended. A loop can
    stop without an error, as when its heartbeat fails, so the process must
    exit then too or that loop's queues would go unserved.
    """
    if len(loops) == 1:
        await task_app.run_worker_async(**loops[0], install_signal_handlers=True)
        return

    from procrastinate import signals

    tasks = [
        asyncio.create_task(
            task_app.run_worker_async(**options, install_signal_handlers=False)
        )
        for options in loops
    ]
    stopping = False

    def stop() -> None:
        # One cancel starts a loop's graceful stop. A second would break its
        # drain and leave the queue row `doing`.
        nonlocal stopping
        if not stopping:
            stopping = True
            for task in tasks:
                task.cancel()

    ended_first: set[asyncio.Task[None]] = set()
    cancelled: asyncio.CancelledError | None = None
    # One handler for all loops: with one each, the last installed replaces
    # the rest. It stays through the drain, because a signal may arrive after
    # a loop ended on its own.
    with signals.on_stop(stop):
        try:
            ended_first, _ = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError as exc:
            cancelled = exc
        stop()
        # `asyncio.wait`, since cancelling `gather` cancels its children. A
        # cancel can't cut this short either: the caller closes the queue
        # connection the drains still need.
        while pending := [task for task in tasks if not task.done()]:
            try:
                await asyncio.wait(pending)
            except asyncio.CancelledError as exc:
                cancelled = exc

    errors = [
        error
        for task in dict.fromkeys([*ended_first, *tasks])
        if not task.cancelled() and (error := task.exception()) is not None
    ]
    # Only the first can be raised; the rest would otherwise vanish.
    for error in errors[1:]:
        log.error("worker_loop_failed", exc_info=error)
    if errors:
        raise errors[0]
    if cancelled is not None:
        raise cancelled


async def main() -> None:
    """Worker entrypoint: init, recovery, health server, metrics, worker loop."""
    # Import all ORM models so the SQLAlchemy mapper registry is complete
    # before any task or relationship tries to resolve string references.
    import app.modules.auth.models  # noqa: F401
    import app.modules.audit.models  # noqa: F401
    import app.modules.catalog.datasets.domain.models  # noqa: F401
    import app.modules.catalog.collections.models  # noqa: F401
    import app.processing.embeddings.models  # noqa: F401

    from app.core.tenancy import is_multi_tenant
    from app.observability.metrics.jobs import update_job_metrics
    from app.observability.metrics.memory import update_memory_metrics
    from app.observability.metrics.pool import update_pool_metrics
    from app.platform.jobs.audit_retention import run_audit_log_prunes
    from app.platform.refresh.credentials import renew_credentials_periodically
    from app.platform.extensions import get_scheduled_refresh_lifecycle
    from app.platform.extensions.scheduled_refresh import (
        supervised_scheduled_refresh_lifecycle,
    )
    from app.processing.ingest.tasks import task_app

    # Fail closed if the schema heads are skewed from this image's
    # migration scripts. The worker doesn't run migrations itself
    # (depends_on: migrate); mirrors the API lifespan guard.
    from app.core.db.schema_skew import assert_schema_in_sync

    await assert_schema_in_sync()

    ensure_staging_ready(settings.upload_staging_dir)
    ensure_staging_ready(Path(settings.upload_staging_dir) / "exports")

    # Only entries older than EXPORTS_SWEEP_AGE_SECONDS, so in-flight exports
    # survive a rolling restart.
    exports_dir = Path(settings.upload_staging_dir) / "exports"
    sweep_orphaned_exports(exports_dir)

    # Reclaim GDAL bearer-header tempfiles a SIGKILL/OOM left on the
    # container tmpfs (see gdal_header_dir()); boot is the only hook.
    sweep_stale_gdal_header_files()

    # bootstrap(app=None) is worker mode, skipping router/billing. Runs
    # before run_worker_async so overlay ports are registered before any task
    # uses them; assert_enterprise_ports_resolved then fails loud if a port
    # the edition requires is still its community default.
    from app.platform.extensions.bootstrap import (
        bootstrap,
        assert_enterprise_ports_resolved,
    )

    await bootstrap(app=None)

    assert_enterprise_ports_resolved()

    # Only after bootstrap applies tenancy RLS; earlier, an unqualified
    # startup sweep could cross tenants.
    await recover_stale_jobs()

    storage_cleanup_task = asyncio.create_task(run_storage_cleanup())
    health_task = asyncio.create_task(run_health_server())
    metrics_task = asyncio.create_task(update_job_metrics())

    # The same two collectors the API lifespan starts: this process hosts
    # GDAL/OGR at a 4 GB mem_limit, where an OOM kill leaves no other trace,
    # and the pool gauge lets GeoLensDbPoolSaturated fire for its engine.
    memory_metrics_task = asyncio.create_task(update_memory_metrics())
    pool_metrics_task = asyncio.create_task(update_pool_metrics())

    # The worker hosts credential renewal too, since this process's liveness
    # gates the CLAIM: an API-only sweeper would leave a healthy worker unable
    # to claim a credential the API's downtime expired. EXPIRE is idempotent,
    # so the two hosts overlapping is cheap.
    credential_renewal_task = asyncio.create_task(renew_credentials_periodically())
    from app.core.persistent_config import run_log_level_sync

    log_level_task = asyncio.create_task(run_log_level_sync())

    try:
        shutdown_timeout = settings.worker_shutdown_timeout
        # Concurrency above 1, so one long COG conversion doesn't
        # head-of-line-block every queued upload. Both knobs are
        # env-configurable; a second worker can pin WORKER_QUEUES=raster.
        queues = [q.strip() for q in settings.worker_queues.split(",") if q.strip()]
        # "ingest-auth-v2" is consumer-only this release; an override
        # that omits it strands what a v1.18.0/1.18.1 API queued there (RUNBOOK 10).
        if "ingest-auth-v2" not in queues:
            log.warning(
                "worker_queue_missing_drain_queue",
                configured_queues=queues,
                missing_queue="ingest-auth-v2",
                message=(
                    "This worker does not list ingest-auth-v2, so a credentialed "
                    "import a v1.18.0 or v1.18.1 API queued there stays todo. Add "
                    "the queue to WORKER_QUEUES until the count in RUNBOOK 10 is 0."
                ),
            )
        async with task_app.open_async():
            # The only place a job outcome is observable, since
            # delete_jobs="successful" removes a row before any poll sees
            # it. Installed after the connector opens, before the worker
            # starts, so no job can finish outside the wrapper.
            install_job_outcome_counters(task_app)
            # Inside the connector context and before the worker
            # registers, so this process's own heartbeat can never be in the
            # window it sweeps. Clears rows stranded before it existed; the
            # loop below owns rows that go stale while it runs.
            await _sweep_stalled_queue_safely()
            # At startup too: the loop below sleeps before its first
            # purge, so a worker that restarts often would never run one.
            await _purge_terminal_jobs_safely()
            await _expire_unclaimed_scheduled_refreshes_safely()
            await _queue_crs_facts_repair_safely()
            sweep_task = asyncio.create_task(run_stalled_queue_sweeps())
            purge_task = asyncio.create_task(run_terminal_job_purges())
            audit_prune_task = asyncio.create_task(run_audit_log_prunes())
            scheduled_expiry_task = asyncio.create_task(
                run_scheduled_refresh_expiry_sweeps()
            )
            try:
                lifecycle = get_scheduled_refresh_lifecycle()
                async with supervised_scheduled_refresh_lifecycle(
                    lifecycle, task_app=task_app
                ):
                    shared: dict[str, Any] = dict(
                        listen_notify=not settings.db_use_external_pooler,
                        delete_jobs="successful",
                        shutdown_graceful_timeout=shutdown_timeout,
                        # MUST match the sweep's own window: worker_id is
                        # ON DELETE SET NULL, and select_stalled_jobs_by_heartbeat
                        # treats a NULL worker_id as stalled OUTRIGHT, so at the
                        # 30s default a merely-stalled live worker gets pruned
                        # and its in-flight jobs fail. Equal windows mean NULL
                        # worker_id can only be a genuinely dead worker.
                        stalled_worker_timeout=stalled_worker_seconds(),
                    )
                    loops = [
                        dict(
                            shared,
                            queues=queues,
                            concurrency=settings.worker_concurrency,
                        )
                    ]
                    # An hour-long transfer would hold the import loop's slot.
                    # Tied to `ingest`, so split queues get it in one worker.
                    if "ingest" in queues and not is_multi_tenant():
                        loops.append(
                            dict(
                                shared,
                                queues=["workspace"],
                                concurrency=1,
                                name="workspace",
                            )
                        )
                    await run_worker_loops(task_app, loops)
            finally:
                # Cancel inside the connector context — a sweep mid-query when
                # the pool closes would raise on the way out.
                sweep_task.cancel()
                purge_task.cancel()
                audit_prune_task.cancel()
                scheduled_expiry_task.cancel()
                await asyncio.gather(
                    sweep_task,
                    purge_task,
                    audit_prune_task,
                    scheduled_expiry_task,
                    return_exceptions=True,
                )
    finally:
        metrics_task.cancel()
        memory_metrics_task.cancel()
        pool_metrics_task.cancel()
        credential_renewal_task.cancel()
        log_level_task.cancel()
        storage_cleanup_task.cancel()
        health_task.cancel()
        try:
            await asyncio.gather(
                metrics_task,
                memory_metrics_task,
                pool_metrics_task,
                credential_renewal_task,
                log_level_task,
                storage_cleanup_task,
                health_task,
                return_exceptions=True,
            )
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    asyncio.run(main())
