"""The worker's Procrastinate loops: how many start, and how they stop together.

The fake app's loop behaves like Procrastinate's: a cancel starts its drain,
and a second cancel breaks it. A test opens the gate that lets a drain end, so
each order is forced and not timed.
"""

import asyncio
import os
import signal
import threading
import uuid
from collections import defaultdict
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import structlog
from procrastinate import App

from app.core.config import settings
from app.platform.jobs import worker as worker_module
from app.platform.jobs.queue_connector import make_queue_connector
from app.platform.jobs.worker import run_worker_loops, stalled_worker_seconds
from tests.test_worker import _run_worker_main

LOOPS = [{"queues": ["ingest"]}, {"queues": ["workspace"]}]


async def _until(condition) -> None:
    async with asyncio.timeout(60):
        while not condition():
            # test-wait: poll interval while waiting for the condition
            await asyncio.sleep(0.01)


async def _settle() -> None:
    """Let a cancel that was already requested reach its task."""
    for _ in range(50):
        await asyncio.sleep(0)


class FakeApp:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.handlers: list[bool] = []
        self.cut_short: list[str] = []
        self.end: dict[str, asyncio.Event] = defaultdict(asyncio.Event)
        self.error: dict[str, Exception] = {}
        self.drained: dict[str, asyncio.Event] = defaultdict(asyncio.Event)

    async def run_worker_async(self, **options) -> None:
        name = options["queues"][0]
        self.handlers.append(options["install_signal_handlers"])
        self.events.append(f"{name} started")
        try:
            await self.end[name].wait()
        except asyncio.CancelledError:
            self.events.append(f"{name} draining")
            try:
                await self.drained[name].wait()
            except asyncio.CancelledError:
                self.cut_short.append(name)
                raise
            self.events.append(f"{name} stopped")
            raise
        self.events.append(f"{name} ended")
        if name in self.error:
            raise self.error[name]

    def saw(self, *events: str) -> bool:
        return set(events) <= set(self.events)

    def open_gates(self) -> None:
        self.drained["ingest"].set()
        self.drained["workspace"].set()


@pytest.fixture
async def app():
    """A fake whose loops end with the test, so a failed one can't hang the run."""
    fake = FakeApp()
    yield fake
    fake.open_gates()
    for name in ("ingest", "workspace"):
        fake.end[name].set()
    await _settle()


@pytest.fixture
def escaped_signals():
    """Signals no loop handled. Without this they would kill the test process."""
    assert threading.current_thread() is threading.main_thread()
    escaped: list[int] = []

    def record(signum, _frame) -> None:
        escaped.append(signum)

    previous = signal.signal(signal.SIGTERM, record)
    yield escaped
    signal.signal(signal.SIGTERM, previous)


async def _send_sigterm(escaped: list[int]) -> None:
    ours = signal.getsignal(signal.SIGTERM)
    os.kill(os.getpid(), signal.SIGTERM)
    # A handled signal puts the previous handler back, and an unhandled one is
    # recorded by it.
    await _until(lambda: escaped or signal.getsignal(signal.SIGTERM) is not ours)
    await _settle()


async def _started(app: FakeApp) -> asyncio.Task:
    task = asyncio.create_task(run_worker_loops(app, LOOPS))
    await _until(lambda: app.saw("ingest started", "workspace started"))
    return task


def _main_settings(queues: str):
    return [
        patch.object(settings, "worker_queues", queues),
        patch.object(settings, "worker_concurrency", 3),
        patch.object(settings, "worker_shutdown_timeout", 45),
        patch.object(settings, "db_use_external_pooler", True),
    ]


def _transfers_on():
    return patch.object(worker_module, "WORKSPACE_TRANSFER_ENABLED", True)


# --- What main() starts ---


async def test_main_starts_only_todays_loop_while_transfers_are_off():
    task_app = await _run_worker_main(
        patch.object(worker_module, "WORKSPACE_TRANSFER_ENABLED", False),
        *_main_settings("ingest,raster"),
    )

    assert task_app.run_worker_async.await_args_list == [
        call(
            queues=["ingest", "raster"],
            concurrency=3,
            listen_notify=False,
            install_signal_handlers=True,
            delete_jobs="successful",
            shutdown_graceful_timeout=45,
            stalled_worker_timeout=stalled_worker_seconds(),
        )
    ]


async def test_main_adds_a_transfer_loop_with_the_same_windows():
    with patch.object(worker_module, "stalled_worker_seconds", return_value=4321):
        task_app = await _run_worker_main(
            _transfers_on(), *_main_settings("ingest,raster")
        )

    shared = dict(
        listen_notify=False,
        install_signal_handlers=False,
        delete_jobs="successful",
        shutdown_graceful_timeout=45,
        stalled_worker_timeout=4321,
    )
    assert task_app.run_worker_async.await_args_list == [
        call(queues=["ingest", "raster"], concurrency=3, **shared),
        call(queues=["workspace"], concurrency=1, name="workspace", **shared),
    ]


async def test_a_worker_without_ingest_gets_no_transfer_loop():
    task_app = await _run_worker_main(_transfers_on(), *_main_settings("raster"))

    assert [c.kwargs["queues"] for c in task_app.run_worker_async.await_args_list] == [
        ["raster"]
    ]


# --- How several loops stop ---


async def test_one_sigterm_drains_both_loops_at_once(app, escaped_signals):
    previous = signal.getsignal(signal.SIGTERM)
    task = await _started(app)
    assert app.handlers == [False, False]

    await _send_sigterm(escaped_signals)
    # Both gates are still shut, so both drains are open at the same time.
    await _until(lambda: app.saw("ingest draining", "workspace draining"))
    assert signal.getsignal(signal.SIGTERM) is previous
    app.open_gates()
    async with asyncio.timeout(60):
        await task

    assert escaped_signals == []
    assert app.cut_short == []
    assert app.saw("ingest stopped", "workspace stopped")


async def test_a_later_stop_or_cancel_leaves_a_running_drain_alone(
    app, escaped_signals
):
    task = await _started(app)
    await _send_sigterm(escaped_signals)
    await _until(lambda: app.saw("ingest draining", "workspace draining"))

    # The first loop to end makes the supervisor stop the rest again.
    app.drained["ingest"].set()
    await _until(lambda: app.saw("ingest stopped"))
    await _settle()
    assert app.cut_short == []

    for _ in range(2):
        task.cancel()
        await _settle()
        assert app.cut_short == []
        assert not task.done(), "returned while a loop was still draining"

    app.open_gates()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(60):
            await task
    assert app.cut_short == []
    assert app.saw("workspace stopped")


async def test_a_cancel_before_any_stop_drains_both_loops(app):
    task = await _started(app)

    task.cancel()
    await _until(lambda: app.saw("ingest draining", "workspace draining"))
    assert not task.done()
    app.open_gates()

    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(60):
            await task
    assert app.cut_short == []
    assert app.saw("ingest stopped", "workspace stopped")


@pytest.mark.parametrize(
    ("ends", "other"), [("ingest", "workspace"), ("workspace", "ingest")]
)
async def test_a_loop_that_returns_stops_the_other(app, ends, other):
    task = await _started(app)

    app.end[ends].set()
    await _until(lambda: app.saw(f"{other} draining"))
    assert not task.done()
    app.open_gates()
    async with asyncio.timeout(60):
        await task

    assert app.events[-3:] == [f"{ends} ended", f"{other} draining", f"{other} stopped"]


async def test_sigterm_during_the_drain_after_a_loop_returned(app, escaped_signals):
    task = await _started(app)
    app.end["ingest"].set()
    await _until(lambda: app.saw("workspace draining"))

    await _send_sigterm(escaped_signals)
    assert escaped_signals == [], "SIGTERM would have killed the draining worker"
    assert app.cut_short == []
    app.open_gates()
    async with asyncio.timeout(60):
        await task

    assert app.saw("workspace stopped")
    assert app.cut_short == []


@pytest.mark.parametrize(
    ("fails", "other"), [("ingest", "workspace"), ("workspace", "ingest")]
)
async def test_a_loop_error_is_raised_after_the_other_stopped(app, fails, other):
    app.error[fails] = RuntimeError(f"{fails} failed")
    task = await _started(app)

    app.end[fails].set()
    await _until(lambda: app.saw(f"{other} draining"))
    assert not task.done()
    app.open_gates()
    with pytest.raises(RuntimeError, match=f"{fails} failed"):
        async with asyncio.timeout(60):
            await task

    assert app.saw(f"{other} stopped")
    assert app.cut_short == []


async def test_a_second_loop_error_is_logged_and_the_first_is_raised():
    class FailingApp:
        async def run_worker_async(self, **options) -> None:
            if options["queues"] == ["ingest"]:
                raise RuntimeError("first failed")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise RuntimeError("second failed") from None

    with structlog.testing.capture_logs() as captured:
        with pytest.raises(RuntimeError, match="first failed"):
            async with asyncio.timeout(60):
                await run_worker_loops(FailingApp(), LOOPS)

    logged = [e for e in captured if e["event"] == "worker_loop_failed"]
    assert len(logged) == 1
    assert str(logged[0]["exc_info"]) == "second failed"


@pytest.mark.parametrize("how", ["signal", "cancel during the drain", "loop error"])
async def test_the_refresh_lifecycle_stops_after_both_loops(app, how, escaped_signals):
    """Lifecycle work uses the queue connection, and so do the drains."""
    connection = AsyncMock()
    connection.__aexit__.side_effect = lambda *_: app.events.append("queue closed")
    task_app = MagicMock(run_worker_async=app.run_worker_async)
    task_app.open_async.return_value = connection
    connection.__aexit__.return_value = False

    class Lifecycle:
        async def start(self, *, task_app) -> None:
            app.events.append("lifecycle started")

        async def stop(self) -> None:
            app.events.append("lifecycle stopped")

    main = asyncio.create_task(
        _run_worker_main(
            _transfers_on(),
            *_main_settings("ingest"),
            patch("app.processing.ingest.tasks.task_app", task_app),
            patch(
                "app.platform.extensions.get_scheduled_refresh_lifecycle",
                return_value=Lifecycle(),
            ),
        )
    )
    await _until(lambda: app.saw("ingest started", "workspace started"))

    raised: type[BaseException] | None = None
    if how == "loop error":
        raised = RuntimeError
        app.error["ingest"] = RuntimeError("ingest failed")
        app.end["ingest"].set()
        await _until(lambda: app.saw("workspace draining"))
    else:
        await _send_sigterm(escaped_signals)
        await _until(lambda: app.saw("ingest draining", "workspace draining"))
        if how == "cancel during the drain":
            raised = asyncio.CancelledError
            main.cancel()
            await _settle()
            main.cancel()
    await _settle()
    assert "lifecycle stopped" not in app.events

    app.open_gates()
    await _until(main.done)
    if raised is None:
        main.result()
    else:
        with pytest.raises(raised):
            main.result()

    assert app.events[0] == "lifecycle started"
    assert app.events[-2:] == ["lifecycle stopped", "queue closed"]
    assert app.cut_short == []


# --- The real Procrastinate, on the test database ---


async def test_an_ingest_job_runs_beside_a_transfer_and_both_loops_drain(
    test_db_session, monkeypatch, escaped_signals
):
    monkeypatch.setattr(settings, "postgres_db", settings.postgres_db_test)
    monkeypatch.setattr(settings, "database_url_override", None)
    # Queue names of its own, so it can't take another test's jobs. Short, since
    # each is part of a notification channel's 63 bytes.
    suffix = uuid.uuid4().hex[:8]
    ingest, workspace = f"ingest-{suffix}", f"workspace-{suffix}"
    transferring, finish_transfer = asyncio.Event(), asyncio.Event()
    imported = asyncio.Event()
    outcome: list[str] = []
    app = App(connector=make_queue_connector())

    @app.task(name=f"transfer-{suffix}", queue=workspace)
    async def transfer() -> None:
        transferring.set()
        try:
            await finish_transfer.wait()
        except asyncio.CancelledError:
            outcome.append("cut short")
            raise
        outcome.append("finished")

    @app.task(name=f"import-{suffix}", queue=ingest)
    async def import_file() -> None:
        imported.set()

    async def rows(sql: str, **params) -> list[dict]:
        return list(await app.connector.execute_query_all_async(sql, **params))

    async def worker_ids() -> set[int]:
        return {r["id"] for r in await rows("SELECT id FROM procrastinate_workers")}

    shared = dict(
        concurrency=1,
        delete_jobs="successful",
        shutdown_graceful_timeout=120,
        stalled_worker_timeout=3600,
    )
    async with app.open_async():
        before = await worker_ids()
        loops = asyncio.create_task(
            run_worker_loops(
                app,
                [
                    dict(shared, queues=[ingest]),
                    dict(shared, queues=[workspace], name="workspace"),
                ],
            )
        )
        try:
            async with asyncio.timeout(60):
                await transfer.defer_async()
                await transferring.wait()
                await import_file.defer_async()
                await imported.wait()
            assert outcome == []

            await _send_sigterm(escaped_signals)
            assert escaped_signals == []
            # The idle loop leaves first. The transfer must outlive that.
            async with asyncio.timeout(60):
                while len(await worker_ids() - before) > 1:
                    # test-wait: poll interval until the idle loop unregisters
                    await asyncio.sleep(0.05)
            await _settle()
            assert outcome == []
            assert not loops.done()
        except BaseException:
            loops.cancel()
            raise
        finally:
            finish_transfer.set()
            await asyncio.wait([loops], timeout=120)

        assert loops.done() and loops.exception() is None
        assert outcome == ["finished"]
        assert await worker_ids() == before
        left = await rows(
            "SELECT queue_name, status::text FROM procrastinate_jobs "
            "WHERE queue_name = ANY(%(queues)s)",
            queues=[ingest, workspace],
        )
        # delete_jobs="successful" clears both rows once they are finished.
        assert left == []
