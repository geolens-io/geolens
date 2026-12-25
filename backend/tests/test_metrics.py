"""Tests for the Prometheus metrics module."""

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prometheus_client import Counter, Gauge
from prometheus_fastapi_instrumentator import Instrumentator

from app.observability.metrics import (
    _consolidate_dead_cumulative_metric_files,
    _sweep_dead_worker_metrics_once,
    shutdown_worker_metrics,
)
from app.observability.metrics.instrumentator import create_instrumentator
from app.observability.metrics.jobs import (
    _refresh_job_metrics,
    jobs_active,
    jobs_completed_total,
    jobs_failed_total,
    jobs_queue_depth,
)
from app.observability.metrics.pool import (
    _refresh_pool_metrics,
    db_pool_checkedout,
    db_pool_checkedin,
    db_pool_overflow,
    db_pool_size,
)


def test_create_instrumentator_returns_instrumentator():
    """Instrumentator factory returns configured instance."""
    inst = create_instrumentator()
    assert isinstance(inst, Instrumentator)
    # excluded_handlers are compiled regex patterns
    handler_patterns = [p.pattern for p in inst.excluded_handlers]
    assert "/metrics" in handler_patterns
    assert "/health" in handler_patterns


def test_job_metrics_registered():
    """Job metrics are proper Prometheus types with correct names."""
    assert isinstance(jobs_queue_depth, Gauge)
    assert isinstance(jobs_active, Gauge)
    assert isinstance(jobs_completed_total, Counter)
    assert isinstance(jobs_failed_total, Counter)

    assert "geolens_jobs_queue_depth" in jobs_queue_depth._name
    assert "geolens_jobs_active" in jobs_active._name
    # Counter._name strips _total suffix; check the base name
    assert "geolens_jobs_completed" in jobs_completed_total._name
    assert "geolens_jobs_failed" in jobs_failed_total._name


def test_pool_metrics_registered():
    """Pool metrics are all Gauge instances."""
    assert isinstance(db_pool_checkedout, Gauge)
    assert isinstance(db_pool_checkedin, Gauge)
    assert isinstance(db_pool_overflow, Gauge)
    assert isinstance(db_pool_size, Gauge)


@pytest.mark.asyncio
async def test_refresh_job_metrics_handles_db_error():
    """Job metrics collector swallows database errors without raising."""
    mock_engine = MagicMock()
    mock_conn = MagicMock()
    mock_conn.execute = AsyncMock(side_effect=Exception("connection refused"))
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_engine.connect = MagicMock(return_value=mock_conn)

    with patch("app.core.db.engine", mock_engine):
        # Should not raise
        await _refresh_job_metrics()


def _mock_engine_returning(rows):
    result = MagicMock()
    result.fetchall.return_value = rows
    mock_conn = MagicMock()
    mock_conn.execute = AsyncMock(return_value=result)
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_engine = MagicMock()
    mock_engine.connect = MagicMock(return_value=mock_conn)
    return mock_engine


@pytest.mark.asyncio
async def test_refresh_job_metrics_zeroes_drained_queues():
    """A queue whose todo/doing rows vanish reads 0, not its last value."""
    rows = [("todo", "q655", 7), ("doing", "q655", 2)]
    with patch("app.core.db.engine", _mock_engine_returning(rows)):
        await _refresh_job_metrics()
    assert jobs_queue_depth.labels(queue="q655")._value.get() == 7.0
    assert jobs_active.labels(queue="q655")._value.get() == 2.0

    with patch("app.core.db.engine", _mock_engine_returning([])):
        await _refresh_job_metrics()
    assert jobs_queue_depth.labels(queue="q655")._value.get() == 0.0
    assert jobs_active.labels(queue="q655")._value.get() == 0.0


@pytest.mark.asyncio
async def test_refresh_pool_metrics_skips_non_queuepool():
    """Pool metrics collector skips when pool is not QueuePool."""
    mock_pool = MagicMock(spec=[])  # Empty spec -- not a QueuePool
    mock_engine = MagicMock()
    mock_engine.pool = mock_pool

    mock_settings = MagicMock()
    mock_settings.db_use_external_pooler = False

    with (
        patch("app.core.db.engine", mock_engine),
        patch("app.core.config.settings", mock_settings),
    ):
        await _refresh_pool_metrics()

    # Pool gauges should remain at their default (0)
    assert db_pool_checkedout._value.get() == 0.0
    assert db_pool_checkedin._value.get() == 0.0


# ---------------------------------------------------------------------------
# Multiprocess mode (fix #1240, #651)
#
# prometheus_client picks its value-storage backend (plain in-memory vs
# mmap-file-per-process) at the FIRST import of `prometheus_client.values` in
# a given interpreter, based on whether PROMETHEUS_MULTIPROC_DIR is already
# set. Every other test in this module has already imported prometheus_client
# in-process without that env var, so setting it here would do nothing --
# these tests spawn a fresh subprocess per simulated worker instead, which is
# the only way to exercise the real multiprocess write path.
# ---------------------------------------------------------------------------

_BACKEND_ROOT = Path(__file__).resolve().parent.parent


def _run_multiprocess_writer(multiproc_dir: str, script: str, *args: str) -> None:
    """Run `script` in a fresh subprocess with PROMETHEUS_MULTIPROC_DIR set.

    cwd=_BACKEND_ROOT so `import app...` inside the script resolves the same
    way it does for `uv run pytest` from backend/.
    """
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}
    result = subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=str(_BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"multiprocess writer subprocess failed:\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


@pytest.mark.parametrize(
    "module", ["app.platform.audit", "app.observability.metrics.refresh"]
)
def test_a_metric_module_imports_when_the_metrics_folder_is_missing(
    tmp_path: Path, module: str
) -> None:
    """Importing a module that creates metrics creates the metrics folder."""
    folder = tmp_path / "missing" / "metrics"
    _run_multiprocess_writer(str(folder), f"import {module}")
    assert list(folder.glob("*.db"))


_HTTP_HISTOGRAM_WRITER = """
import sys
from prometheus_client import Histogram

requests = int(sys.argv[1])
# Same name prometheus_fastapi_instrumentator's default instrumentation uses
# -- the exact metric behind the #1240 demo alert (see the diagnostic query
# in that issue: sum(http_request_duration_seconds_count{...})).
h = Histogram("http_request_duration_seconds", "request duration", ["handler"])
for _ in range(requests):
    h.labels(handler="/tiles/{z}/{x}/{y}").observe(0.05)
"""


def test_multiprocess_histogram_sums_across_simulated_workers(tmp_path):
    """A scrape must see the fleet's counter, not one worker's.

    Two subprocesses simulate two uvicorn workers recording HTTP requests
    against the SAME histogram name under one PROMETHEUS_MULTIPROC_DIR (7
    requests, then 3). Without merging, a scrape lands on whichever worker
    answers -- 7 or 3, sawtoothing between the two on successive scrapes,
    which Prometheus reads as a counter reset. Merging via
    multiprocess.MultiProcessCollector must report the true total, 10, and
    that total must be stable (idempotent) across repeated reads without new
    writes -- the monotonicity rate() depends on.
    """
    multiproc_dir = str(tmp_path)
    _run_multiprocess_writer(multiproc_dir, _HTTP_HISTOGRAM_WRITER, "7")
    _run_multiprocess_writer(multiproc_dir, _HTTP_HISTOGRAM_WRITER, "3")

    from prometheus_client import CollectorRegistry, multiprocess

    def _scrape_count() -> float:
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry, path=multiproc_dir)
        families = {f.name: f for f in registry.collect()}
        counts = [
            s.value
            for s in families["http_request_duration_seconds"].samples
            if s.name == "http_request_duration_seconds_count"
        ]
        return sum(counts)

    first_scrape = _scrape_count()
    assert first_scrape == 10.0
    assert first_scrape not in (7.0, 3.0)

    # A second scrape with no new writes must read the same total -- the
    # multiprocess files are additive state, not consumed by reading them.
    assert _scrape_count() == first_scrape


# Uses the real production Gauge (not a synthetic stand-in) so this test
# actually exercises memory.py's multiprocess_mode="liveall" declaration --
# a synthetic Gauge would default to "all" and miss the exact bug a
# review found (see test_..._cleaned_up_after_shutdown below).
_RSS_GAUGE_WRITER = """
import os
from app.observability.metrics.memory import worker_rss_bytes

worker_rss_bytes.labels(pid=str(os.getpid())).set(int(os.environ["_TEST_RSS_BYTES"]))
"""

# Same Gauge, but calls shutdown_worker_metrics() immediately after writing
# a value -- simulates a worker recycled under UVICORN_MAX_REQUESTS.
_RSS_GAUGE_WRITER_THEN_SHUTDOWN = """
import os
from app.observability.metrics import shutdown_worker_metrics
from app.observability.metrics.memory import worker_rss_bytes

worker_rss_bytes.labels(pid=str(os.getpid())).set(int(os.environ["_TEST_RSS_BYTES"]))
shutdown_worker_metrics()
"""


def test_multiprocess_rss_gauge_shows_every_live_worker(tmp_path):
    """`geolens_worker_rss_bytes` shows every live pid
    in one scrape, not whichever single worker answered it.
    """
    multiproc_dir = str(tmp_path)
    env_base = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    values = (100 * 1024 * 1024, 150 * 1024 * 1024)
    for rss_bytes in values:
        result = subprocess.run(
            [sys.executable, "-c", _RSS_GAUGE_WRITER],
            cwd=str(_BACKEND_ROOT),
            env={**env_base, "_TEST_RSS_BYTES": str(rss_bytes)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

    from prometheus_client import CollectorRegistry, multiprocess

    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=multiproc_dir)
    families = {f.name: f for f in registry.collect()}
    samples = [
        s
        for s in families["geolens_worker_rss_bytes"].samples
        if s.name == "geolens_worker_rss_bytes"
    ]

    # Two distinct worker processes, both visible in the one merged scrape.
    assert {s.labels["pid"] for s in samples}.__len__() == 2
    assert sorted(s.value for s in samples) == sorted(values)


def test_multiprocess_rss_gauge_series_cleaned_up_after_shutdown(tmp_path):
    """A recycled worker's RSS series must
    actually disappear once shutdown_worker_metrics() marks it dead.

    prometheus_client's mark_process_dead() only unlinks mmap files for
    Gauges declared with a "live*" multiprocess_mode -- the default "all"
    keeps a dead pid's last value forever. worker_rss_bytes declares
    "liveall" specifically so this cleanup works; a regression back to the
    default would make this assertion fail (samples would still show the
    recycled worker's stale value).
    """
    multiproc_dir = str(tmp_path)
    env_base = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    # Worker A: recycled (writes a value, then shuts down cleanly).
    result_a = subprocess.run(
        [sys.executable, "-c", _RSS_GAUGE_WRITER_THEN_SHUTDOWN],
        cwd=str(_BACKEND_ROOT),
        env={**env_base, "_TEST_RSS_BYTES": str(100 * 1024 * 1024)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result_a.returncode == 0, result_a.stderr

    # Worker B: still alive (no shutdown call).
    result_b = subprocess.run(
        [sys.executable, "-c", _RSS_GAUGE_WRITER],
        cwd=str(_BACKEND_ROOT),
        env={**env_base, "_TEST_RSS_BYTES": str(150 * 1024 * 1024)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result_b.returncode == 0, result_b.stderr

    from prometheus_client import CollectorRegistry, multiprocess

    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=multiproc_dir)
    families = {f.name: f for f in registry.collect()}
    samples = [
        s
        for s in families["geolens_worker_rss_bytes"].samples
        if s.name == "geolens_worker_rss_bytes"
    ]

    # Only worker B's value survives -- worker A's recycled series is gone,
    # not merely stale.
    assert [s.value for s in samples] == [150 * 1024 * 1024]


_POOL_GAUGE_WRITER = """
import sys
from app.observability.metrics.pool import db_pool_checkedout

db_pool_checkedout.set(float(sys.argv[1]))
"""


def test_multiprocess_pool_gauge_uses_livesum_not_per_pid(tmp_path):
    """pool.py gauges declare multiprocess_mode='livesum' so a
    scrape keeps returning ONE series -- the fleet total across live workers
    -- instead of the default 'all' mode auto-labelling by pid and silently
    multiplying the metric's cardinality (which would break any existing
    alert/dashboard expression reading the bare metric name, e.g.
    GeoLensDbPoolSaturated in infra/monitoring/alerts.yml).
    """
    assert db_pool_checkedout._multiprocess_mode == "livesum"
    assert db_pool_checkedin._multiprocess_mode == "livesum"
    assert db_pool_overflow._multiprocess_mode == "livesum"
    assert db_pool_size._multiprocess_mode == "livesum"

    multiproc_dir = str(tmp_path)
    # Two workers each report their own connection pool's checked-out count.
    _run_multiprocess_writer(multiproc_dir, _POOL_GAUGE_WRITER, "3")
    _run_multiprocess_writer(multiproc_dir, _POOL_GAUGE_WRITER, "5")

    from prometheus_client import CollectorRegistry, multiprocess

    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=multiproc_dir)
    families = {f.name: f for f in registry.collect()}
    samples = [
        s
        for s in families["geolens_db_pool_checkedout"].samples
        if s.name == "geolens_db_pool_checkedout"
    ]

    # One series (no pid label), summed across the two simulated workers.
    assert len(samples) == 1
    assert samples[0].value == 8.0
    assert "pid" not in samples[0].labels


_LIVEALL_RSS_WRITER = """
import os
import sys
import time
from app.observability.metrics.memory import worker_rss_bytes

worker_rss_bytes.labels(pid=str(os.getpid())).set(int(os.environ["_TEST_RSS_BYTES"]))
print(os.getpid(), flush=True)
if os.environ.get("_TEST_STAY_ALIVE"):
    time.sleep(10)
"""


def test_sweep_dead_worker_metrics_reaps_only_dead_pids(tmp_path):
    """A worker that's OOM-killed/SIGKILLed
    never runs shutdown_worker_metrics() (it dies mid-request, not at a
    lifespan boundary), so its series would otherwise linger until the whole
    container restarts. The periodic sweep must reap ONLY pids that are no
    longer running -- a still-alive sibling's series must survive the same
    pass, or the sweep would be indistinguishable from just deleting
    everything on a timer.
    """
    multiproc_dir = str(tmp_path)
    env_base = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    # "Dead" worker: writes a value and exits normally with no graceful
    # shutdown call -- from the sweep's point of view this is indistinguishable
    # from a SIGKILL, since both just leave a file behind for a pid that no
    # longer exists.
    dead = subprocess.run(
        [sys.executable, "-c", _LIVEALL_RSS_WRITER],
        cwd=str(_BACKEND_ROOT),
        env={**env_base, "_TEST_RSS_BYTES": str(111 * 1024 * 1024)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert dead.returncode == 0, dead.stderr
    dead_pid = int(dead.stdout.strip())

    # "Alive" worker: kept running past the sweep so its series can be
    # asserted untouched.
    alive_proc = subprocess.Popen(
        [sys.executable, "-c", _LIVEALL_RSS_WRITER],
        cwd=str(_BACKEND_ROOT),
        env={
            **env_base,
            "_TEST_RSS_BYTES": str(222 * 1024 * 1024),
            "_TEST_STAY_ALIVE": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        alive_pid = int(alive_proc.stdout.readline().strip())

        with patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": multiproc_dir}):
            _sweep_dead_worker_metrics_once()

        from prometheus_client import CollectorRegistry, multiprocess

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry, path=multiproc_dir)
        families = {f.name: f for f in registry.collect()}
        samples = [
            s
            for s in families["geolens_worker_rss_bytes"].samples
            if s.name == "geolens_worker_rss_bytes"
        ]
        pids_present = {int(s.labels["pid"]) for s in samples}

        assert dead_pid not in pids_present
        assert alive_pid in pids_present
    finally:
        alive_proc.terminate()
        alive_proc.wait(timeout=10)


_COUNTER_HISTOGRAM_WRITER = """
import sys
from prometheus_client import Counter, Histogram

n = int(sys.argv[1])
c = Counter("test_consolidate_requests_total", "reqs", ["handler"])
h = Histogram("test_consolidate_duration_seconds", "dur", ["handler"])
for _ in range(n):
    c.labels(handler="/tiles").inc()
    h.labels(handler="/tiles").observe(0.05)
"""


def _scrape_consolidate_metrics(multiproc_dir: str):
    from prometheus_client import CollectorRegistry, multiprocess

    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=multiproc_dir)
    return {f.name: f for f in registry.collect()}


def test_consolidate_dead_counter_and_histogram_files_preserves_totals(tmp_path):
    """mark_process_dead() deliberately
    never removes counter_<pid>.db / histogram_<pid>.db (their cumulative
    values still need to count toward the total), so under
    UVICORN_MAX_REQUESTS recycling those files would otherwise accumulate
    without bound across a long-running container's lifetime. The
    consolidation sweep must fold three dead workers' files into ONE
    archive file per metric type while leaving the scraped total and
    histogram shape byte-for-byte the same as before consolidation --
    exercising the real binary mmap read/write round trip
    (MmapedDict.read_all_values_from_file / write_value), not a mock.
    """
    multiproc_dir = str(tmp_path)
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    # Three "dead" workers (write, then exit -- no graceful shutdown call).
    for n in (5, 3, 7):
        result = subprocess.run(
            [sys.executable, "-c", _COUNTER_HISTOGRAM_WRITER, str(n)],
            cwd=str(_BACKEND_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

    assert len(list(tmp_path.glob("counter_*.db"))) == 3
    assert len(list(tmp_path.glob("histogram_*.db"))) == 3

    before = _scrape_consolidate_metrics(multiproc_dir)
    total_before = sum(
        s.value
        for s in before["test_consolidate_requests"].samples
        if s.name == "test_consolidate_requests_total"
    )
    count_before = sum(
        s.value
        for s in before["test_consolidate_duration_seconds"].samples
        if s.name == "test_consolidate_duration_seconds_count"
    )
    sum_before = sum(
        s.value
        for s in before["test_consolidate_duration_seconds"].samples
        if s.name == "test_consolidate_duration_seconds_sum"
    )
    assert total_before == 15.0
    assert count_before == 15.0

    with patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": multiproc_dir}):
        _consolidate_dead_cumulative_metric_files()

    # File count is now bounded regardless of how many workers died.
    assert list(tmp_path.glob("counter_*.db")) == [tmp_path / "counter_archived.db"]
    assert list(tmp_path.glob("histogram_*.db")) == [tmp_path / "histogram_archived.db"]

    after = _scrape_consolidate_metrics(multiproc_dir)
    total_after = sum(
        s.value
        for s in after["test_consolidate_requests"].samples
        if s.name == "test_consolidate_requests_total"
    )
    count_after = sum(
        s.value
        for s in after["test_consolidate_duration_seconds"].samples
        if s.name == "test_consolidate_duration_seconds_count"
    )
    sum_after = sum(
        s.value
        for s in after["test_consolidate_duration_seconds"].samples
        if s.name == "test_consolidate_duration_seconds_sum"
    )
    assert total_after == total_before
    assert count_after == count_before
    assert sum_after == sum_before

    # Idempotent: a second pass with nothing new to consolidate must not
    # change the totals (proves the archive file is never mistaken for a
    # dead worker's own file and folded into itself).
    with patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": multiproc_dir}):
        _consolidate_dead_cumulative_metric_files()
    still = _scrape_consolidate_metrics(multiproc_dir)
    total_still = sum(
        s.value
        for s in still["test_consolidate_requests"].samples
        if s.name == "test_consolidate_requests_total"
    )
    assert total_still == total_before


_SUMMARY_WRITER = """
import sys
from prometheus_client import Summary

s = Summary("test_consolidate_size_bytes", "size", ["handler"])
for v in sys.argv[1:]:
    s.labels(handler="/tiles").observe(float(v))
"""


def test_consolidate_dead_summary_files_preserves_totals(tmp_path):
    """The sweep only folded counter_*.db
    and histogram_*.db into an archive -- summary_*.db (written by
    prometheus_fastapi_instrumentator's default http_request_size_bytes /
    http_response_size_bytes Summary metrics) was left out, so every
    recycled worker under UVICORN_MAX_REQUESTS still left one behind
    forever. A Summary's raw mmap entries are a plain (name, labels)
    count/sum pair with no bucket-style "le" reconstruction like a
    histogram needs, so MultiProcessCollector's own accumulation sums them
    exactly like a Counter's -- the SAME additive read-modify-write this
    module already does for counter/histogram covers summary too once its
    prefix is included; this proves that empirically (real subprocess
    workers, real mmap files), not just by re-stating the reasoning.
    """
    multiproc_dir = str(tmp_path)
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    # Three "dead" workers observing different request sizes.
    for values in (("100", "200"), ("50",), ("10", "20", "30")):
        result = subprocess.run(
            [sys.executable, "-c", _SUMMARY_WRITER, *values],
            cwd=str(_BACKEND_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

    assert len(list(tmp_path.glob("summary_*.db"))) == 3

    before = _scrape_consolidate_metrics(multiproc_dir)
    count_before = sum(
        s.value
        for s in before["test_consolidate_size_bytes"].samples
        if s.name == "test_consolidate_size_bytes_count"
    )
    sum_before = sum(
        s.value
        for s in before["test_consolidate_size_bytes"].samples
        if s.name == "test_consolidate_size_bytes_sum"
    )
    assert count_before == 6.0
    assert sum_before == 410.0

    with patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": multiproc_dir}):
        _consolidate_dead_cumulative_metric_files()

    # File count is now bounded regardless of how many workers died.
    assert list(tmp_path.glob("summary_*.db")) == [tmp_path / "summary_archived.db"]

    after = _scrape_consolidate_metrics(multiproc_dir)
    count_after = sum(
        s.value
        for s in after["test_consolidate_size_bytes"].samples
        if s.name == "test_consolidate_size_bytes_count"
    )
    sum_after = sum(
        s.value
        for s in after["test_consolidate_size_bytes"].samples
        if s.name == "test_consolidate_size_bytes_sum"
    )
    assert count_after == count_before
    assert sum_after == sum_before


def test_consolidate_dead_counter_files_is_race_safe_across_workers(tmp_path):
    """Every live worker runs this sweep, so
    two workers can race to consolidate the same dead pid's file in the same
    pass. The os.rename() mutual-exclusion step must let only one of them
    fold that file's value into the archive -- concurrent consolidation
    calls must never double-count.

    Forces genuine simultaneity (not just "launched close together", which
    process-startup jitter alone could make sequential in practice and would
    let a broken, unsynchronized implementation pass by accident): each
    subprocess writes a ready-marker as soon as it starts, then busy-polls
    for a go-file the test only creates once BOTH markers exist, so both
    processes call the consolidation function within microseconds of each
    other.
    """
    multiproc_dir = str(tmp_path)
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    result = subprocess.run(
        [sys.executable, "-c", _COUNTER_HISTOGRAM_WRITER, "10"],
        cwd=str(_BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr

    ready_a, ready_b = tmp_path / "ready_a", tmp_path / "ready_b"
    go = tmp_path / "go"
    sweep_script = f"""
import os
import time

ready = {{"a": {str(ready_a)!r}, "b": {str(ready_b)!r}}}[__import__("sys").argv[1]]
open(ready, "w").close()

deadline = time.monotonic() + 10
while not os.path.exists({str(go)!r}):
    if time.monotonic() > deadline:
        raise TimeoutError("go file never appeared")
    time.sleep(0.001)

os.environ["PROMETHEUS_MULTIPROC_DIR"] = {multiproc_dir!r}
from app.observability.metrics import _consolidate_dead_cumulative_metric_files

_consolidate_dead_cumulative_metric_files()
"""
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", sweep_script, label],
            cwd=str(_BACKEND_ROOT),
            env=env,
            stderr=subprocess.PIPE,
            text=True,
        )
        for label in ("a", "b")
    ]

    deadline = time.monotonic() + 10
    while not (ready_a.exists() and ready_b.exists()):
        assert time.monotonic() < deadline, "sweeper subprocesses never became ready"
        # test-wait: poll interval until both sweeper subprocesses report ready
        time.sleep(0.001)
    go.touch()

    for p in procs:
        stderr = p.communicate(timeout=30)[1]
        assert p.returncode == 0, stderr

    after = _scrape_consolidate_metrics(multiproc_dir)
    total_after = sum(
        s.value
        for s in after["test_consolidate_requests"].samples
        if s.name == "test_consolidate_requests_total"
    )
    assert total_after == 10.0


def test_consolidate_archive_writes_are_serialized_across_workers(tmp_path):
    """The os.rename() claim step only
    guarantees a given dead pid's SOURCE file is read by one worker -- it
    says nothing about the SHARED "<type>_archived.db" two workers both
    write into. Two dead workers here get DIFFERENT counter values (10 and
    7), so two concurrent sweepers each claim a DIFFERENT source file (no
    rename collision at all) and then both try to fold their value into the
    same archive entry. Without serializing that merge, "read current, add,
    write" from two processes is a classic lost-update race: whichever
    write lands last silently overwrites the other's contribution, and the
    archive permanently under-counts (17 becomes 10 or 7, never a crash or
    an obviously-wrong value, which is what makes this bug class dangerous).
    The fix serializes the merge with fcntl.flock() on a dedicated lock
    file; this asserts the SUM survives, not just that both processes exit
    cleanly.
    """
    multiproc_dir = str(tmp_path)
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    # Two dead workers, deliberately different values so a lost update is
    # distinguishable from a correct merge (10, 7, or 17 are all different).
    for n in (10, 7):
        result = subprocess.run(
            [sys.executable, "-c", _COUNTER_HISTOGRAM_WRITER, str(n)],
            cwd=str(_BACKEND_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
    assert len(list(tmp_path.glob("counter_*.db"))) == 2

    ready_a, ready_b = tmp_path / "ready2_a", tmp_path / "ready2_b"
    go = tmp_path / "go2"
    sweep_script = f"""
import os
import time

ready = {{"a": {str(ready_a)!r}, "b": {str(ready_b)!r}}}[__import__("sys").argv[1]]
open(ready, "w").close()

deadline = time.monotonic() + 10
while not os.path.exists({str(go)!r}):
    if time.monotonic() > deadline:
        raise TimeoutError("go file never appeared")
    time.sleep(0.001)

os.environ["PROMETHEUS_MULTIPROC_DIR"] = {multiproc_dir!r}
from app.observability.metrics import _consolidate_dead_cumulative_metric_files

_consolidate_dead_cumulative_metric_files()
"""
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", sweep_script, label],
            cwd=str(_BACKEND_ROOT),
            env=env,
            stderr=subprocess.PIPE,
            text=True,
        )
        for label in ("a", "b")
    ]

    deadline = time.monotonic() + 10
    while not (ready_a.exists() and ready_b.exists()):
        assert time.monotonic() < deadline, "sweeper subprocesses never became ready"
        # test-wait: poll interval until both sweeper subprocesses report ready
        time.sleep(0.001)
    go.touch()

    for p in procs:
        stderr = p.communicate(timeout=30)[1]
        assert p.returncode == 0, stderr

    # Both dead files consolidated into one archive, and its value is the
    # SUM of both -- not whichever write happened to land last.
    assert list(tmp_path.glob("counter_*.db")) == [tmp_path / "counter_archived.db"]
    after = _scrape_consolidate_metrics(multiproc_dir)
    total_after = sum(
        s.value
        for s in after["test_consolidate_requests"].samples
        if s.name == "test_consolidate_requests_total"
    )
    assert total_after == 17.0


# Shared prelude for the two subprocesses below. Every ordering
# event goes to ONE append-only file via a single O_APPEND os.write (atomic
# for a short line), and every event is emitted while its process is inside
# the lock state that event names -- so the file's line order IS the lock's
# acquisition order, with no wall-clock reading involved anywhere.
_LOCK_ORDER_PRELUDE = """
import os
import time


def _ev(log_path, name):
    fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (name + "\\n").encode())
    finally:
        os.close(fd)


def _await_marker(marker_path):
    deadline = time.monotonic() + 30
    while not os.path.exists(marker_path):
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for " + marker_path)
        time.sleep(0.001)


def _read_events(log_path):
    try:
        with open(log_path) as f:
            return f.read().split()
    except FileNotFoundError:
        return []


def _await_event(log_path, name):
    deadline = time.monotonic() + 30
    while name not in _read_events(log_path):
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for event " + name)
        time.sleep(0.001)


def _lock_identity(fd):
    st = os.fstat(fd.fileno() if hasattr(fd, "fileno") else fd)
    return "{}:{}".format(st.st_dev, st.st_ino)


def _tagged_value(log_path, tag):
    for event in _read_events(log_path):
        if event.startswith(tag):
            return event[len(tag) :]
    return None
"""

# Events the sweep can only emit once it is PAST
# the exclusive lock. "sweep_lock_attempt" is deliberately not in this set --
# it is emitted before the blocking flock() call, so it is expected to appear
# while the scrape still holds the shared lock. That is the handshake.
_POST_LOCK_SWEEP_EVENTS = ("sweep_lock_acquired", "sweep_rename")


def test_sweep_waits_for_inflight_scrape_before_renaming(tmp_path):
    """MultiProcessCollector.collect() globs
    "*.db" and then opens each matched path one by one; it tolerates a path
    disappearing between those two steps only for gauge_live*.db (an
    explicit except-continue in prometheus_client's own code, because
    mark_process_dead() is expected to race a scrape). For
    counter_*.db/histogram_*.db it re-raises FileNotFoundError, so this
    function's os.rename() claim step must never fire while a scrape holds
    the shared (reader) lock on the same PROMETHEUS_MULTIPROC_DIR.

    Asserts on RECORDED LOCK ORDER, never on wall-clock floats.
    The first version of this test compared time.time() captured by the
    scrape process just AFTER its LOCK_UN against time.time() captured by
    the sweep process after its whole pass. Neither reading is causally
    ordered against the other -- both are taken after the release, so the
    comparison measures which process the OS scheduler ran first, not
    whether the lock excluded the sweep. On an idle machine the sweep's
    ~10ms of file work made it look reliable; on a loaded runner it lost by
    1.3ms (#1295), and inserting a 20ms sleep into the scrape AFTER its
    unlock -- a change that cannot touch the lock protocol at all -- flips
    it every single run.

    What this version asserts instead: an append-only event log written by
    both processes, where each event is emitted while its process is inside
    the lock state it names. "scrape_pre_unlock" is written while the scrape
    still holds the shared lock, so it happens-before the release;
    "sweep_lock_acquired" and "sweep_rename" are written after the sweep's
    exclusive acquire, which the kernel cannot grant until that release. So
    the log order is fixed by the lock, not by the scheduler. If the
    exclusive/shared flock pairing stops excluding the sweep -- the exact
    gap that once existed -- the rename lands DURING the scrape's hold and
    appears before "scrape_pre_unlock"; verified by re-running this same
    ordering with the sweep's flock stubbed out, which inverts the log every
    run.

    The two sides synchronize on the sweep's
    LOCK ATTEMPT, and the verdict is then decided synchronously -- there is
    no interval anywhere whose expiry is read as proof that the lock held.
    The scrape makes two synchronous checks, both while holding the shared
    lock:

    1. Before the sweeper is released to run at all, a non-blocking LOCK_EX
       probe on a SECOND descriptor for the lock path is refused. flock
       locks are per open file description, so a second descriptor conflicts
       with this process's own shared lock even within one process (the same
       property that makes the same-process deadlock possible).
       Running it before the sweeper starts is what makes it unambiguous:
       nothing else holds anything, so the refusal is attributable to this
       scrape's own shared lock and to nothing else.
    2. The sweeper emits "sweep_lock_attempt" immediately before the real
       flock(LOCK_EX) call, and the scrape blocks until it sees that event,
       then checks that the (device, inode) the sweep is locking equals the
       one it just proved exclusive-hostile. A sweep blocking on some other
       file would be excluded by nothing, and no amount of waiting would
       reveal it.

    Together: the sweep is inside a blocking LOCK_EX on a lock that refuses
    exclusive acquisition for as long as this scrape holds it, so it cannot
    reach its rename before the release below.

    Every timeout in this test fails closed. If the production code stopped
    taking an exclusive lock -- removed, or downgraded to a shared one --
    "sweep_lock_attempt" never arrives and the scrape fails waiting for it,
    rather than sailing past on an expired window. Earlier revisions of this
    test used such a window in two places and both were shown to false-pass:
    a stall before the lock call and a stall between the call
    returning and its acquired event being written.

    The rename event is recorded by wrapping os.rename in the sweeper
    subprocess, so it observes the real production claim step inside
    _consolidate_dead_cumulative_metric_files(), not a stand-in for it.
    """
    multiproc_dir = str(tmp_path)
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir}

    result = subprocess.run(
        [sys.executable, "-c", _COUNTER_HISTOGRAM_WRITER, "10"],
        cwd=str(_BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr

    order_log = tmp_path / "lock_order.log"
    holding_marker = tmp_path / "scrape_holding"

    fake_scrape_script = f"""
{_LOCK_ORDER_PRELUDE}
import fcntl

from app.observability.metrics import _sweep_lock_path

_LOCK_PATH = _sweep_lock_path({multiproc_dir!r})
_ORDER_LOG = {str(order_log)!r}

with open(_LOCK_PATH, "a+b") as lock_file:
    fcntl.flock(lock_file, fcntl.LOCK_SH)
    _ev(_ORDER_LOG, "scrape_acquired")
    _ev(_ORDER_LOG, "scrape_lock_identity=" + _lock_identity(lock_file))

    # Check 1, run BEFORE the sweeper is released below: exclusive access to
    # this lock is denied while this shared lock is held. flock locks are per
    # open file description, so a second descriptor on the same path
    # conflicts with this process's own shared lock (the same property that
    # makes the same-process deadlock possible). The sweeper is still
    # parked on the holding marker at this point, so a refusal here can only
    # come from this process's own shared lock -- it is unambiguous, and it
    # is synchronous: no interval is being read as proof of anything.
    with open(_LOCK_PATH, "a+b") as probe_file:
        try:
            fcntl.flock(probe_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _ev(_ORDER_LOG, "scrape_probe_denied")
        else:
            fcntl.flock(probe_file, fcntl.LOCK_UN)
            raise AssertionError(
                "exclusive lock was GRANTED while this scrape held a shared "
                "lock and nothing else was running -- the sweep/scrape lock "
                "excludes nothing"
            )

    open({str(holding_marker)!r}, "w").close()
    # Handshake, not a timing window: block until the sweep says it is
    # entering the production flock(LOCK_EX) call. Nothing below depends on
    # how long the sweeper took to get here, or on whether it was descheduled
    # on the way -- this waits for the lock attempt itself. If the production
    # code stopped taking an exclusive lock at all, this event never arrives
    # and this wait fails; every timeout in this test fails closed.
    _await_event(_ORDER_LOG, "sweep_lock_attempt")

    # Check 2: the sweep is blocking on the SAME lock this scrape holds and
    # just proved exclusive-hostile. A sweep blocking on some other file
    # would be excluded by nothing, and no amount of waiting would reveal it.
    _sweep_identity = _tagged_value(_ORDER_LOG, "sweep_lock_identity=")
    if _sweep_identity != _lock_identity(lock_file):
        raise AssertionError(
            "sweep locked a different file: "
            + repr(_sweep_identity)
            + " != "
            + repr(_lock_identity(lock_file))
        )

    # Still holding the shared lock here: this event happens-before the
    # release below, and therefore before any post-lock sweep event.
    _ev(_ORDER_LOG, "scrape_pre_unlock")
    fcntl.flock(lock_file, fcntl.LOCK_UN)
"""
    sweeper_script = f"""
{_LOCK_ORDER_PRELUDE}
import fcntl

os.environ["PROMETHEUS_MULTIPROC_DIR"] = {multiproc_dir!r}
from app.observability.metrics import _consolidate_dead_cumulative_metric_files

_ORDER_LOG = {str(order_log)!r}

# The production function does its own `import fcntl` / uses module-level
# `os` inside the function body, so both resolve to these patched modules.
_real_flock = fcntl.flock


def _recording_flock(fd, operation):
    if operation == fcntl.LOCK_EX:
        # Emitted immediately before the real blocking call, together with
        # the identity of the file actually being locked, so the scrape can
        # synchronize on the lock attempt itself rather than on a clock.
        _ev(_ORDER_LOG, "sweep_lock_identity=" + _lock_identity(fd))
        _ev(_ORDER_LOG, "sweep_lock_attempt")
    result = _real_flock(fd, operation)
    if operation == fcntl.LOCK_EX:
        _ev(_ORDER_LOG, "sweep_lock_acquired")
    return result


fcntl.flock = _recording_flock

_real_rename = os.rename


def _recording_rename(*args, **kwargs):
    _ev(_ORDER_LOG, "sweep_rename")
    return _real_rename(*args, **kwargs)


os.rename = _recording_rename

_await_marker({str(holding_marker)!r})

_consolidate_dead_cumulative_metric_files()
"""
    scrape_proc = subprocess.Popen(
        [sys.executable, "-c", fake_scrape_script],
        cwd=str(_BACKEND_ROOT),
        env=env,
        stderr=subprocess.PIPE,
        text=True,
    )
    sweep_proc = subprocess.Popen(
        [sys.executable, "-c", sweeper_script],
        cwd=str(_BACKEND_ROOT),
        env=env,
        stderr=subprocess.PIPE,
        text=True,
    )
    scrape_stderr = scrape_proc.communicate(timeout=60)[1]
    assert scrape_proc.returncode == 0, scrape_stderr
    sweep_stderr = sweep_proc.communicate(timeout=60)[1]
    assert sweep_proc.returncode == 0, sweep_stderr

    events = order_log.read_text().split()
    # Not vacuous: the scrape really did wait for the sweep's lock attempt
    # (rather than for a clock), it really ran the exclusive-access probe and
    # was really refused, the sweep really took the exclusive lock and really
    # renamed the dead pid's file, and the consolidation landed.
    assert events[:1] == ["scrape_acquired"], events
    assert "sweep_lock_attempt" in events, events
    assert "scrape_probe_denied" in events, events
    assert "scrape_pre_unlock" in events, events
    assert "sweep_lock_acquired" in events, events
    assert "sweep_rename" in events, events
    assert list(tmp_path.glob("counter_*.db")) == [tmp_path / "counter_archived.db"]

    # Both sides locked the same (device, inode), so the exclusion the probe
    # observed is the one the sweep is actually waiting on.
    identities = {e.split("=", 1)[1] for e in events if "_lock_identity=" in e}
    assert len(identities) == 1, events

    pre_unlock_index = events.index("scrape_pre_unlock")
    raced = [
        f"{name}@{i}"
        for i, name in enumerate(events)
        if name in _POST_LOCK_SWEEP_EVENTS and i < pre_unlock_index
    ]
    assert not raced, (
        f"sweep events {raced} landed while the scrape still held the shared "
        f"lock (full order: {events}) -- the sweep's rename raced an "
        f"in-flight scrape"
    )


_METRICS_ENDPOINT_CONCURRENT_SWEEP_SCRIPT = """
import asyncio
import fcntl
import os
import sys
import time

multiproc_dir = sys.argv[1]
os.environ["PROMETHEUS_MULTIPROC_DIR"] = multiproc_dir

from prometheus_client import Counter

from app.observability.metrics import _sweep_lock_path, init_metrics

c = Counter("test_consolidate_requests_total", "reqs", ["handler"])
c.labels(handler="/tiles").inc(5)


async def main():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    app = FastAPI(root_path=sys.argv[3])
    init_metrics(app)

    order = []
    release_event = asyncio.Event()

    def hold_writer_lock():
        with open(_sweep_lock_path(multiproc_dir), "a+b") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            order.append("writer_acquired")
            loop.call_soon_threadsafe(release_event.set)
            time.sleep(0.3)
            order.append("writer_released")
            fcntl.flock(lock_file, fcntl.LOCK_UN)

    loop = asyncio.get_event_loop()
    writer_future = loop.run_in_executor(None, hold_writer_lock)
    await release_event.wait()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(sys.argv[2])
    order.append("scrape_completed")
    await writer_future

    assert resp.status_code == 200, resp.status_code
    assert 'test_consolidate_requests_total{handler="/tiles"} 5.0' in resp.text
    # The scrape's shared-lock wait genuinely blocked until the writer let go.
    assert order == ["writer_acquired", "writer_released", "scrape_completed"], order


asyncio.run(main())
"""


@pytest.mark.parametrize(
    ("path", "root_path"),
    [("/metrics", ""), ("/metrics", "/api"), ("/api/metrics", "/api")],
)
def test_metrics_endpoint_survives_concurrent_sweep(tmp_path, path, root_path):
    """The reported symptom end to end --
    a real GET /metrics request, under either spelling the app routes with
    a root_path, issued while the sweep holds the exclusive
    lock and is mid-rename, must wait and then succeed (200, correct data),
    never surface a FileNotFoundError-driven 500. Exercises the actual
    middleware wired into init_metrics(), not just the raw lock file.

    Runs in a subprocess, not in-process --
    init_metrics() -> Instrumentator().instrument(app) registers
    http_requests_inprogress on prometheus_client's process-global default
    CollectorRegistry with no override, and other tests/fixtures in the same
    pytest session (conftest importing app.api.main, which calls
    init_metrics() itself at module import time) already register that same
    collector, so a second in-process registration raised "Duplicated
    timeseries in CollectorRegistry" under the full suite even though this
    test passed in isolation. A subprocess gets its own fresh interpreter
    and registry, matching every other test in this file that touches real
    prometheus_client global state.
    """
    multiproc_dir = str(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _METRICS_ENDPOINT_CONCURRENT_SWEEP_SCRIPT,
            multiproc_dir,
            path,
            root_path,
        ],
        cwd=str(_BACKEND_ROOT),
        env={**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


_SAME_PROCESS_SWEEP_DURING_SCRAPE_SCRIPT = """
import asyncio
import fcntl
import os
import sys
import time

multiproc_dir = sys.argv[1]
os.environ["PROMETHEUS_MULTIPROC_DIR"] = multiproc_dir

from app.observability.metrics import (
    _consolidate_dead_cumulative_metric_files,
    _sweep_lock_path,
)

HOLD_SECONDS = 0.5


async def mimic_scrape_middleware():
    # Mirrors the real /metrics middleware exactly: non-blocking poll to
    # acquire the shared lock, then await something dispatched to a thread
    # pool (standing in for call_next() dispatching the sync
    # instrumentator handler), then release.
    lock_path = _sweep_lock_path(multiproc_dir)
    with open(lock_path, "a+b") as lock_file:
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.005)
        try:
            await asyncio.to_thread(time.sleep, HOLD_SECONDS)
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


async def sweep_via_to_thread():
    # Exactly what sweep_dead_worker_metrics()'s loop body does per pass.
    await asyncio.to_thread(_consolidate_dead_cumulative_metric_files)


async def main():
    scrape_task = asyncio.create_task(mimic_scrape_middleware())
    # Give the scrape a head start so it reliably holds the shared lock
    # before the sweep attempts its exclusive one -- this is the exact
    # ordering that deadlocked pre-fix (an earlier version called
    # _consolidate_dead_cumulative_metric_files() directly on the loop
    # instead of via to_thread).
    await asyncio.sleep(0.05)
    await asyncio.gather(scrape_task, sweep_via_to_thread())


asyncio.run(main())
"""


def test_same_process_sweep_during_scrape_does_not_deadlock(tmp_path):
    """flock() locks are per OPEN FILE
    DESCRIPTION, not per-process -- a blocking fcntl.flock(LOCK_EX) call
    made directly on a worker's event loop thread, while that SAME
    worker's /metrics scrape middleware holds the shared lock via a
    DIFFERENT file descriptor and is awaiting a thread-pool-dispatched
    handler, cannot ever succeed: releasing the shared lock requires the
    scrape's call_next() to resume, which requires the event loop to run,
    which is exactly what the blocking exclusive-lock wait has frozen. This
    is a same-process deadlock, invisible to the uvicorn supervisor -- the
    worker just stops answering every request, not only /metrics.

    The existing tests (test_metrics_endpoint_survives_concurrent_sweep,
    test_sweep_waits_for_inflight_scrape_before_renaming) don't catch this:
    their "writer" side already runs its blocking flock() via
    loop.run_in_executor()/a separate process, so they never exercised a
    sweep call made directly on the SAME event loop the scrape's middleware
    is using -- which is exactly how the bug originally shipped.

    Runs the exact ordering that deadlocked before this fix (verified with
    a throwaway script pre-fix: the subprocess had to be killed by its
    outer timeout, never reaching completion) inside a subprocess with a
    bounded timeout, since a real deadlock freezes the event loop itself --
    no in-process asyncio-level timeout (asyncio.wait_for etc.) can recover
    from that, only an external kill can. A subprocess.TimeoutExpired here
    IS a regression: it means the deadlock came back.
    """
    multiproc_dir = str(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _SAME_PROCESS_SWEEP_DURING_SCRAPE_SCRIPT,
            multiproc_dir,
        ],
        cwd=str(_BACKEND_ROOT),
        env={**os.environ, "PROMETHEUS_MULTIPROC_DIR": multiproc_dir},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_shutdown_worker_metrics_marks_process_dead_when_multiprocess_active():
    """A recycled worker (UVICORN_MAX_REQUESTS, #643) must
    drop its own multiprocess files on shutdown, or a respawn leaves a stale
    series that keeps being summed into every future scrape.
    """
    with (
        patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": "/tmp/whatever"}),
        patch("prometheus_client.multiprocess.mark_process_dead") as mock_mark,
    ):
        shutdown_worker_metrics()
    mock_mark.assert_called_once_with(os.getpid())


def test_shutdown_worker_metrics_noop_without_multiprocess_dir():
    """A deployment that runs the api image directly, outside either compose
    file, without setting PROMETHEUS_MULTIPROC_DIR itself, has no such var --
    shutdown must not try to mark anything dead (mark_process_dead requires
    the directory to exist and would raise otherwise).
    """
    env_without_var = {
        k: v for k, v in os.environ.items() if k != "PROMETHEUS_MULTIPROC_DIR"
    }
    with (
        patch.dict(os.environ, env_without_var, clear=True),
        patch("prometheus_client.multiprocess.mark_process_dead") as mock_mark,
    ):
        shutdown_worker_metrics()
    mock_mark.assert_not_called()


def test_pool_overflow_counts_only_connections_above_each_workers_base(tmp_path):
    from prometheus_client import CollectorRegistry, multiprocess

    writer = """
import asyncio
import sqlite3
import sys
from unittest.mock import patch
from sqlalchemy.pool import QueuePool
from app.observability.metrics.pool import _refresh_pool_metrics

pool = QueuePool(lambda: sqlite3.connect(":memory:"), pool_size=10)
connections = [pool.connect() for _ in range(int(sys.argv[1]))]
with patch("app.core.db.engine") as engine, patch("app.core.config.settings") as settings:
    engine.pool = pool
    settings.db_use_external_pooler = False
    asyncio.run(_refresh_pool_metrics())
for connection in connections:
    connection.close()
pool.dispose()
"""
    for checked_out in ("12", "1"):
        _run_multiprocess_writer(str(tmp_path), writer, checked_out)
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=str(tmp_path))
    assert registry.get_sample_value("geolens_db_pool_checkedout") == 13
    assert registry.get_sample_value("geolens_db_pool_overflow") == 2


def test_tile_counters_stay_bounded_across_table_churn_and_worker_recycling(
    tmp_path, monkeypatch
):
    from prometheus_client import CollectorRegistry, multiprocess

    writer = """
import asyncio
import sys
from app.platform.cache.tile_cache import InMemoryTileCacheProvider

async def cycle():
    cache = InMemoryTileCacheProvider()
    for i in range(int(sys.argv[1]), int(sys.argv[1]) + 5000):
        table = f"roads_{i}"
        assert await cache.get(table, 0, 0, 0) is None
        await cache.set(table, 0, 0, 0, b"tile")
        assert await cache.get(table, 0, 0, 0) == b"tile"
        assert await cache.invalidate_table(table)
        assert await cache.get(table, 0, 0, 0, record_metrics=False) is None

asyncio.run(cycle())
"""
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))

    def scrape():
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry, path=str(tmp_path))
        samples = [
            sample
            for family in registry.collect()
            for sample in family.samples
            if sample.name.startswith("geolens_tile_cache_")
        ]
        assert len(samples) == 2
        assert all(s.labels == {"provider": "in_memory"} for s in samples)
        return {sample.name: sample.value for sample in samples}

    for start in (0, 5000):
        _run_multiprocess_writer(str(tmp_path), writer, str(start))
        expected = {
            "geolens_tile_cache_hits_total": start + 5000,
            "geolens_tile_cache_misses_total": start + 5000,
        }
        assert scrape() == expected
        assert scrape() == expected
        _consolidate_dead_cumulative_metric_files()
        assert scrape() == expected
