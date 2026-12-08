"""Threaded I/O must finish before cancellation returns.

`run_in_thread_draining` backs the local-storage copy, the manifest HTTP download, and
the shapefile export zip. `asyncio.to_thread` cannot stop a running thread, so returning
on cancellation while the thread still owns a file descriptor races the caller's
close/unlink and truncates the artifact. These tests pin the drain directly, so they
cover all three call sites.
"""

import asyncio
import time

import pytest

from app.core.async_io import run_in_thread_draining


async def test_returns_the_thread_result() -> None:
    assert await run_in_thread_draining(lambda: 21 * 2) == 42


async def test_propagates_the_thread_exception() -> None:
    def _boom() -> None:
        raise OSError("No space left on device")

    with pytest.raises(OSError, match="No space left"):
        await run_in_thread_draining(_boom)


async def test_single_cancellation_drains_the_thread() -> None:
    state = {"done": False}

    def _slow() -> None:
        # test-wait: thread work that outlasts the cancel; the drain must wait for it
        time.sleep(0.1)
        state["done"] = True

    task = asyncio.create_task(run_in_thread_draining(_slow))
    # test-wait: lets the worker thread start before the task is cancelled
    await asyncio.sleep(0.02)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert state["done"], "returned before the thread finished"


async def test_repeated_cancellation_still_drains_the_thread() -> None:
    """A second cancel (shutdown after a timeout) must not abandon the thread."""
    state = {"done": False}

    def _slow() -> None:
        # test-wait: thread work that outlasts repeated cancels; the drain must wait for it
        time.sleep(0.15)
        state["done"] = True

    task = asyncio.create_task(run_in_thread_draining(_slow))
    # test-wait: lets the worker thread start before the first cancel
    await asyncio.sleep(0.02)

    for _ in range(30):
        task.cancel()
        # test-wait: spaces out the repeated cancels
        await asyncio.sleep(0.005)
        if task.done():
            break

    with pytest.raises(asyncio.CancelledError):
        await task

    assert state["done"], "hammered cancellation returned before the thread finished"


async def test_cancellation_does_not_leak_the_thread_exception() -> None:
    """If the drained thread raised, its exception is retrieved, not re-raised.

    The caller asked to cancel; that is what they get. A leaked exception would show up
    as an "exception was never retrieved" warning at GC.
    """

    def _slow_then_raise() -> None:
        # test-wait: thread work that outlasts the cancel and then raises
        time.sleep(0.08)
        raise OSError("write failed during shutdown")

    task = asyncio.create_task(run_in_thread_draining(_slow_then_raise))
    # test-wait: lets the worker thread start before the task is cancelled
    await asyncio.sleep(0.02)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("helper", ["thread", "awaitable", "capture"])
async def test_a_cancelled_anyio_scope_waits_without_spinning(monkeypatch, helper):
    """Inside a cancelled AnyIO scope the drain sleeps until the work ends."""
    import threading

    import anyio

    from app.core import async_io

    started, release = threading.Event(), threading.Event()
    finished = {"thread": False}

    def work() -> int:
        started.set()
        release.wait()
        finished["thread"] = True
        return 1

    wakeups = 0
    real_wait = asyncio.wait

    async def counting_wait(*args, **kwargs):
        nonlocal wakeups
        wakeups += 1
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(async_io.asyncio, "wait", counting_wait)
    drains = {
        "thread": lambda: async_io.run_in_thread_draining(work),
        "awaitable": lambda: async_io.await_draining(asyncio.to_thread(work)),
        "capture": lambda: async_io.run_in_thread_draining_capture_cancel(work),
    }
    scope = anyio.CancelScope()

    async def drain() -> None:
        with scope:
            await drains[helper]()

    task = asyncio.create_task(drain())
    try:
        await asyncio.to_thread(started.wait)
        scope.cancel()
        for _ in range(200):
            await asyncio.sleep(0)
    finally:
        release.set()
    await task
    assert finished["thread"]
    assert wakeups < 10
