"""large-file paths must stay bounded and must not block the event loop.

`LocalStorageProvider.put()` called `data.read()` on the event-loop thread before its
thread handoff, so a COG, VRT, or archived original passed as an open file handle was
fully materialized as one `bytes` object — the raster, VRT, and original-file ingest
paths all do exactly that, and those artifacts can exceed the 2 GB container limit.
"""

import asyncio
import io
import os
import time
from pathlib import Path

import pytest

from app.platform.storage.local import LocalStorageProvider


class _RecordingReader:
    """Minimal file-like object that records every `read(size)` it is asked for.

    Deliberately not a `BufferedReader`: that would internally chunk a `read(-1)`
    into buffer-sized `readinto` calls and hide the whole-stream slurp this test
    exists to catch.
    """

    def __init__(self, total: int) -> None:
        self._remaining = total
        self.requested_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.requested_sizes.append(size)
        if size is None or size < 0:
            size = self._remaining
        n = min(size, self._remaining)
        self._remaining -= n
        return b"\x00" * n


async def test_put_streams_a_file_handle_in_bounded_chunks(tmp_path: Path) -> None:
    provider = LocalStorageProvider(str(tmp_path))
    total = 8 * 1024 * 1024  # 8 MiB
    reader = _RecordingReader(total)

    path = await provider.put("big.bin", reader)

    assert Path(path).stat().st_size == total
    assert -1 not in reader.requested_sizes, (
        "put() called read() with no size — the whole payload was materialized as "
        "one bytes object before the thread handoff"
    )
    assert max(reader.requested_sizes) <= 1024 * 1024
    assert len(reader.requested_sizes) > 1


async def test_put_still_accepts_raw_bytes(tmp_path: Path) -> None:
    provider = LocalStorageProvider(str(tmp_path))

    path = await provider.put("small.bin", b"hello")

    assert Path(path).read_bytes() == b"hello"


async def test_put_does_not_stall_the_event_loop(tmp_path: Path) -> None:
    """A concurrent ticker keeps ticking while a blocking read is in flight."""
    provider = LocalStorageProvider(str(tmp_path))
    ticks = 0
    stop = False

    async def _ticker() -> None:
        nonlocal ticks
        while not stop:
            ticks += 1
            # test-wait: ticker that counts how often the event loop runs during the put
            await asyncio.sleep(0.001)

    class _SlowReader:
        """Blocks inside read(), the way a real disk or network read would.

        Both access patterns take ~100ms in total: five 20ms sized reads, or one
        whole-stream `read(-1)`. Only the loop-thread variant starves the ticker.
        """

        def __init__(self) -> None:
            self._chunks = 5

        def read(self, size: int = -1) -> bytes:
            if size is None or size < 0:
                # test-wait: slow blocking read, stands in for a large source file
                time.sleep(0.02 * self._chunks)
                data = b"\x00" * (1024 * self._chunks)
                self._chunks = 0
                return data
            if self._chunks == 0:
                return b""
            self._chunks -= 1
            # test-wait: slow blocking read, stands in for a large source file
            time.sleep(0.02)
            return b"\x00" * 1024

    task = asyncio.create_task(_ticker())
    # test-wait: lets the ticker run while the copy thread works
    await asyncio.sleep(0.005)
    ticks_before = ticks

    await provider.put("slow.bin", _SlowReader())

    stop = True
    await task

    # ~100ms of blocking work against a 1ms ticker. Off the loop thread this yields
    # dozens of ticks; on it, essentially none. 10 is a wide margin against CI jitter.
    assert ticks - ticks_before >= 10, (
        f"the event loop ticked only {ticks - ticks_before} times during a ~100ms "
        "blocking read — put() is still reading on the loop thread"
    )


async def test_put_rejects_traversal_before_touching_the_filesystem(
    tmp_path: Path,
) -> None:
    """Containment still runs before the thread handoff."""
    provider = LocalStorageProvider(str(tmp_path))

    with pytest.raises(ValueError):
        await provider.put("../escape.bin", b"x")


async def test_cancelled_put_waits_for_the_copy_thread(tmp_path: Path) -> None:
    """Cancelling a put must not leave a thread reading `data`.

    `asyncio.to_thread` cannot cancel a running thread. Once `put()` reads from the
    caller's handle instead of a `bytes` snapshot, an early return would let the
    caller's `with open(...)` block close the file while `copyfileobj` is mid-read.
    """
    provider = LocalStorageProvider(str(tmp_path))

    class _SlowReader:
        def __init__(self) -> None:
            self.chunks = 4
            self.hit_eof = False
            self.closed = False
            self.read_after_close = False

        def read(self, size: int = -1) -> bytes:
            if self.closed:
                self.read_after_close = True
                raise ValueError("read of closed file")
            if self.chunks == 0:
                self.hit_eof = True
                return b""
            self.chunks -= 1
            # test-wait: slow blocking read the cancelled put must wait out
            time.sleep(0.03)
            return b"\x00" * 1024

        def close(self) -> None:
            self.closed = True

    reader = _SlowReader()
    task = asyncio.create_task(provider.put("cancelled.bin", reader))
    # test-wait: lets the copy thread get going before the cancel
    await asyncio.sleep(0.04)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The copy must have run to completion before `await task` returned. If it had
    # not, the caller (below) would close the handle out from under the thread.
    assert reader.hit_eof, (
        "put() returned while the copy thread was still reading the caller's handle"
    )

    reader.close()  # what the caller's `with open(...)` block does next
    # test-wait: gives a late read a chance to hit the closed handle
    await asyncio.sleep(0.1)
    assert not reader.read_after_close


async def test_cancelled_put_of_bytes_still_cancels(tmp_path: Path) -> None:
    """The bytes path owns its data, so cancellation stays plain cancellation."""
    provider = LocalStorageProvider(str(tmp_path))

    task = asyncio.create_task(provider.put("b.bin", b"x" * 1024))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_repeated_cancellation_still_drains_the_copy_thread(
    tmp_path: Path,
) -> None:
    """A second cancel during the drain must not abandon the thread.

    `asyncio.wait`/`asyncio.shield` are themselves cancellable, so a shutdown or outer
    timeout that cancels twice could return before `copyfileobj` releases the caller's
    handle. The drain absorbs repeated cancellations until the copy actually finishes.
    """
    provider = LocalStorageProvider(str(tmp_path))

    class _SlowReader:
        def __init__(self) -> None:
            self.chunks = 6
            self.hit_eof = False
            self.closed = False
            self.read_after_close = False

        def read(self, size: int = -1) -> bytes:
            if self.closed:
                self.read_after_close = True
                raise ValueError("read of closed file")
            if self.chunks == 0:
                self.hit_eof = True
                return b""
            self.chunks -= 1
            # test-wait: slow blocking read the cancelled put must wait out
            time.sleep(0.02)
            return b"\x00" * 1024

        def close(self) -> None:
            self.closed = True

    reader = _SlowReader()
    task = asyncio.create_task(provider.put("hammered.bin", reader))
    # test-wait: lets the copy thread get going before the repeated cancels
    await asyncio.sleep(0.03)

    # Hammer cancel() while the thread is still reading. A single-cancel drain would
    # be interrupted by one of these and return before the thread finishes.
    for _ in range(30):
        task.cancel()
        # test-wait: spaces the repeated cancels
        await asyncio.sleep(0.005)
        if task.done():
            break

    with pytest.raises(asyncio.CancelledError):
        await task

    assert reader.hit_eof, (
        "put() returned mid-copy under repeated cancellation; the thread was still "
        "reading the caller's handle"
    )
    reader.close()  # the caller's `with open(...)` block closes the handle next
    # test-wait: gives a late read a chance to hit the closed handle
    await asyncio.sleep(0.05)
    assert not reader.read_after_close


class _VanishingOnce(io.BytesIO):
    """Raises FileNotFoundError on its second read, once, as a lost folder would."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.reads = 0

    def read(self, size: int | None = -1) -> bytes:
        self.reads += 1
        if self.reads == 2:
            raise FileNotFoundError("the folder vanished")
        return super().read(size)


class _OneWay:
    """The same stream without seek, like an archive member."""

    def __init__(self, data: bytes) -> None:
        self._stream = _VanishingOnce(data)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)


async def test_a_retried_put_rewinds_a_seekable_stream(tmp_path: Path) -> None:
    """The retry writes a stream that can seek again from its start."""
    provider = LocalStorageProvider(str(tmp_path))
    payload = os.urandom(3 * 1024 * 1024)

    path = await provider.put("a/b.bin", _VanishingOnce(payload))

    assert Path(path).read_bytes() == payload


async def test_a_stream_that_cannot_rewind_is_not_retried(tmp_path: Path) -> None:
    """A part-read stream without seek fails the put rather than storing its tail."""
    provider = LocalStorageProvider(str(tmp_path))

    with pytest.raises(FileNotFoundError):
        await provider.put("a/b.bin", _OneWay(os.urandom(3 * 1024 * 1024)))

    assert list((tmp_path / "a").iterdir()) == []
