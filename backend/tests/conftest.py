import asyncio
import logging
import os
import re
import sys
import time
import uuid
import tempfile
import zipfile
from contextlib import ExitStack, asynccontextmanager, contextmanager
from unittest.mock import patch

import asyncpg.exceptions
import pytest
import sqlalchemy
import structlog
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError, OperationalError, InvalidRequestError
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.modules.auth.models import Role, User, UserRole
from app.modules.auth.providers.local import hash_password
from app.modules.catalog.maps.models import Map, MapLayer
from app.platform.write_fence import write_scope
from app.modules.embed_tokens.service import create_embed_token
from app.platform.cache import init_cache
from app.core.config import Settings, settings
from app.core.db.read_snapshot import request_session, run_deferred

from tests.factories import create_user, get_user_id

# Register the multi_tenant_rls fixture so multi-tenant tests can request it
# from any test file without an explicit import. The fixture lives in
# tests/fixtures/multi_tenant_harness.py and is surfaced here via pytest_plugins.
pytest_plugins = ["tests.fixtures.multi_tenant_harness"]

# Captured at module load (and refreshed in pytest_configure) so any test that
# reads it does not race the fixture body's mutation. Defaults to "master" when
# pytest-xdist is not active (sequential `pytest` or `pytest -x` runs).
_WORKER_ID = os.environ.get("PYTEST_XDIST_WORKER", "master")


def _derive_test_pool_sizing() -> tuple[int, int]:
    """Return (pool_size, max_overflow) sized to live within Postgres max_connections.

    Sequential runs get a (5, 2) pool because some request handlers need more
    than one concurrent connection within a single test. Under pytest-xdist the
    return value is a sentinel; the engine uses NullPool so workers hold no idle
    connections.
    """
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "master")
    if worker_id == "master":
        return (5, 2)
    # Under xdist: use (1, 0) as a sentinel; the engine creation switches to
    # NullPool which has no persistent idle connections. Connections are only
    # open during active DB operations, minimising the concurrent-connection
    # fan-out across 16 workers against max_connections=30.
    return (1, 0)


def _alembic_config_for(database_url: str):
    """The repository's Alembic config pointed at ``database_url``."""
    from alembic.config import Config as AlembicConfig

    config = AlembicConfig("alembic.ini")
    # Alembic stores options through ConfigParser interpolation, so a
    # percent-encoded password character would otherwise fail to parse and put
    # the URL in the error.
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return config


def _make_test_async_engine(test_database_url: str):
    """Create the async test engine for this worker.

    xdist workers (PYTEST_XDIST_WORKER != 'master') use NullPool — no idle
    connections persist between tests, keeping concurrent connection count within
    max_connections=30 when 16 workers run simultaneously.

    Sequential mode uses the historical (5, 2) QueuePool so request handlers that
    need multiple concurrent DB connections within a single test still work.

    This helper is extracted for direct testability (see test_conftest_pool_sizing.py
    test_xdist_engine_uses_nullpool / test_sequential_engine_uses_queuepool).
    """
    is_xdist = os.environ.get("PYTEST_XDIST_WORKER", "master") != "master"
    if is_xdist:
        # Wrap NullPool engine in _RetryingAsyncEngine
        # so direct engine.connect() / engine.dispose() calls retry on
        # transient contention. See class docstring above.
        return _RetryingAsyncEngine(
            create_async_engine(test_database_url, poolclass=NullPool, echo=False)
        )
    pool_size, max_overflow = _derive_test_pool_sizing()
    # Same wrap for QueuePool sequential branch —
    # symmetric coverage across both pool types.
    return _RetryingAsyncEngine(
        create_async_engine(
            test_database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=30,
            echo=False,
        )
    )


def pytest_configure(config):
    """Re-capture the pytest-xdist worker id under config-time hooks.

    pytest-xdist injects ``config.workerinput['workerid']`` (e.g. ``"gw0"``)
    when running parallel workers. Mirror it back into the module-level
    ``_WORKER_ID`` constant + ``PYTEST_XDIST_WORKER`` env var so the
    test-DB naming helper sees a stable value regardless of whether the
    plugin set the env var itself.
    """
    global _WORKER_ID
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        worker_id = workerinput.get("workerid", "master")
        _WORKER_ID = worker_id
        # Mirror into env so any subprocess (or late import) also sees it.
        os.environ["PYTEST_XDIST_WORKER"] = worker_id


# Tenancy test files that mutate or assert state which is GLOBAL beyond a single
# test. Co-locating every such module onto ONE xdist worker (via --dist loadgroup,
# set in pyproject addopts) ensures mutations cannot overlap each other or a
# global-state observer running on another worker:
#
#   1. PROCESS-GLOBAL (per worker): set os.environ["GEOLENS_TENANCY_MODE"]=multi_tenant,
#      rebuild app.core.config.settings, importlib.reload(app.core.tenancy), or apply
#      FORCE RLS on the shared per-worker DB. (The settings/mode leak is ALSO defended
#      at the root by the autouse _restore_process_global_config fixture above; this
#      grouping additionally contains the per-worker DB RLS state.)
#   2. CLUSTER-GLOBAL (whole Postgres instance): GRANT/REVOKE privileges to/from the
#      shared ``geolens_reader`` role. Roles — and the pg_shdepend shared-dependency
#      catalog that GRANT/REVOKE touches — are cluster-wide, NOT per-database. So two
#      workers each GRANT/REVOKE-ing geolens_reader against their OWN per-worker test
#      DB still contend on the same shared catalog tuples and intermittently fail with
#      "tuple concurrently updated". GRANT/REVOKE run in autocommit (harness) AND
#      inside transactions (per-file table grants), so a uniform retry is impractical;
#      co-locating all role-mutating modules onto one worker serializes them cleanly.
#
# Combined with each file's try/finally restore teardown, this is deterministic.
# (v1042 Pytest Parallel Isolation fix.)
_TENANCY_GLOBAL_STATE_MODULES = {
    # (1) process-global tenancy-mode / settings / per-worker-DB RLS mutators
    "test_dp01_ingest_write_path",
    "test_dp01_tenant_schema_helpers",
    "test_dp02_read_path_binding",
    "test_dp03_cross_tenant_privilege_gate",
    "test_dp04_data_plane_structural_gate",
    "test_dp05_shard_routing_pgbouncer",
    "test_dp_single_tenant_byte_identical",
    "test_dormant_tenancy_migration_roundtrip",
    "test_dormant_tenancy_schema",
    "test_arcgis_signin_tenancy",
    "test_audit_job_tenant_isolation",
    "test_audit_prune_tenancy",
    "test_entitlement_port",
    "test_extension_api_version",
    "test_gate01_cross_tenant_isolation",
    "test_iso05_db_privilege_guc_survival",
    "test_iso_single_tenant_byte_identical",
    "test_oauth_account_tenant_isolation",
    "test_tenancy_mode",
    "test_tenant_rls_migration",
    "test_tenant_job_recovery",
    "test_tenant_session_guc",
    # #1010: multi_tenant harness (1) PLUS per-tenant reader/writer role
    # CREATE/DROP (2) — it belongs to both categories below.
    "test_tenant_attribution_materialize",
    # (2) cluster-global geolens_reader role GRANT/REVOKE mutators — must not run
    #     concurrently with each other or the group above (pg_shdepend contention).
    "test_analysis_materialize",  # register_existing_table → grant_reader_access
    "test_registered_delete_detach_1452",  # same: registers real tables
    "test_register_geom_column_name_1737",  # same: its accept-case registers
    "test_register_without_gid",  # same: registers real tables
    "test_registered_geom_4326_rederive_1738",  # same: registers, and REVOKEs
    "test_register_generated_geom_4326_3533",  # same: registers real tables
    "test_replacement_post_commit",  # staging and the PostGIS repair grant the reader
    "test_replacement_preamble",  # same: it drives the same replacements
    "test_publication_settlement",  # service staging grants the reader
    "test_embed_tokens",
    "test_features_crud",
    "test_features_geojson_z",
    "test_ogc_features",
    "test_rls_drift_gate",
    "test_rls_leak_lint",
    "test_vrt_stale_sweep_gap002",
    "test_retained_cog_reclaim_hosted",  # same harness and reader grants
    "test_staging_pipeline_tables",  # stages real tables, which grants the reader
}


# Modules that read the app's SHARED async engine via get_db() (e.g. persistent
# config DB reads) and so are corrupted by the tenancy group's raw asyncpg.connect
# event-loop churn when they happen to land on the SAME xdist worker. Grouping the
# tenancy mutators onto one worker (above) is not enough on its own: these
# config-reading suites are otherwise UNGROUPED, so loadgroup can still schedule
# them onto the tenancy worker, where a pooled async-engine connection ends up
# bound to a dead loop -> "got Future attached to a different loop". Pinning them
# into their OWN distinct group keeps them on a SEPARATE worker from the tenancy
# mutators (different group name => never co-located under loadgroup), so the
# shared async engine they use is never touched by the raw-asyncpg tenancy tests.
# (v1042 Pytest Parallel Isolation fix — test_1181/test_1183 victims.)
_CONFIG_SHARED_ENGINE_MODULES = {
    "test_1181_config_correctness",
    "test_1183_s3_spool_upload",
}

# Modules whose tests drive the app's SHARED async engine (app.core.db.session.engine)
# through pooled code paths — e.g. assert_schema_in_sync() and
# recover_stale_jobs() — AND run under -n 4, where pytest-asyncio (strict mode) gives
# each test its OWN event loop. The app engine uses a QueuePool by default, so a
# pooled asyncpg connection binds to the first loop that uses it; a later test on the
# SAME xdist worker (a fresh loop) that checks out that pooled connection raises
# "got Future attached to a different loop". Co-location grouping does NOT help here
# (the leak is intra-worker, across loops). Disposing the pool after each such test
# forces a fresh per-loop connection. (v1043 Pytest Parallel Isolation fix.)
_DISPOSE_SHARED_ENGINE_MODULES = {
    "test_worker",
    "test_schema_skew_guard",
    # validate_embed_token_access's usage-bump opens its own side
    # session via app.core.db.async_session (the shared pooled engine)
    # instead of committing the caller's session. TestEmbedTokenTenantPinning
    # exercises that cache-miss path from tests that otherwise stay entirely
    # on their own raw, per-test create_async_engine(...NullPool...)
    # instances (deliberately, for tenant-RLS isolation) — so this module now
    # ALSO binds a shared-engine connection to a test-scoped event loop, the
    # same hazard the two modules above guard against. The BEFORE-dispose on
    # test_embed_token_expiry_cache (the observed victim, downstream of
    # WHICHEVER embed-token suite ran before it in file order) is the
    # general-purpose half of the same fix: every embed-token test module
    # now calls the cache-miss bump path routinely, so pollution is no
    # longer traceable to one deterministic source module.
    "test_embed_tokens",
    "test_embed_token_expiry_cache",
    # The scan's advisory lock opens its own shared-engine session, without a
    # test session fixture to repoint the pool first.
    "test_orphan_scan_guard",
}


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Co-locate global-state-mutating tenancy tests onto a single xdist worker.

    Tags every test in a _TENANCY_GLOBAL_STATE_MODULES file with the
    ``xdist_group("tenancy_global_state")`` marker. With ``--dist loadgroup``
    (pyproject addopts), pytest-xdist schedules all same-group items on one
    worker, so the GEOLENS_TENANCY_MODE / FORCE-RLS mutations these tests make
    can never interleave with unrelated tests on other workers.

    Separately, tags the config-correctness / s3-spool suites into a DISTINCT
    ``config_shared_engine`` group. A different group name means loadgroup keeps
    them off the tenancy worker, so the tenancy tests' raw asyncpg event-loop
    churn can't poison the shared async engine these suites read through get_db().

    ``tryfirst=True`` is load-bearing: xdist's own ``pytest_collection_modifyitems``
    (xdist/remote.py) reads the ``xdist_group`` marker to build the per-item
    group suffix used by the loadgroup scheduler. This hook must add the marker
    BEFORE xdist's hook reads it, or the items are scheduled ungrouped.
    """
    for item in items:
        module = getattr(item, "module", None)
        if module is None:
            continue
        module_name = module.__name__.rsplit(".", 1)[-1]
        if module_name in _TENANCY_GLOBAL_STATE_MODULES:
            item.add_marker(pytest.mark.xdist_group("tenancy_global_state"))
        elif module_name in _CONFIG_SHARED_ENGINE_MODULES:
            item.add_marker(pytest.mark.xdist_group("config_shared_engine"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Leave ``app.core.db`` on the production engine and factory, and the app
    without dependency overrides, after every test.

    Autouse fixtures create ``monkeypatch`` before ``client``, so a test that
    patches the façade or an override under ``client`` has monkeypatch's undo
    reinstate it after ``client`` restored the original.
    """
    try:
        return (yield)
    finally:
        import app.core.db as db_module
        from app.api.main import app
        from app.core.db import session

        db_module.engine = session.engine
        db_module.async_session = session.async_session
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _reset_readiness_engine():
    """The readiness engine pools a connection bound to the loop that used it;
    tests each get their own loop, so drop it after every test."""
    yield
    from app.observability.health import service

    if service._readiness_engine is not None:
        service._readiness_engine.sync_engine.dispose()
        service._readiness_engine = None


@pytest.fixture(autouse=True)
def _dispose_shared_app_engine_after_test(request):
    """Clear the app's shared async-engine pool BEFORE AND AFTER each test in the
    modules listed in ``_DISPOSE_SHARED_ENGINE_MODULES`` (see that set for the why).

    Sync fixture so it is safe for both sync and async tests under pytest-asyncio
    strict mode. ``sync_engine.dispose()`` empties the connection pool
    synchronously.

    The AFTER-dispose stops THIS test from leaking a loop-bound pooled connection
    to a later test on the same xdist worker. But an after-only dispose scoped to
    these two modules cannot protect the FIRST DB-touching test in the module from
    a connection left in the pool by whatever test ran before it on the worker —
    that prior test can live in ANY module, so its dispose never fired. Without a
    BEFORE-dispose, ``get_current_heads()`` / ``recover_stale_jobs()`` can check
    out that stale connection and raise "got Future attached to a different loop"
    (the -n4 flake this guards against). Under xdist each worker runs serially, so
    the pool is idle at test start and the pre-dispose is safe.
    """

    def _dispose():
        try:
            from app.core.db.session import engine

            engine.sync_engine.dispose()
        except Exception:  # broad: best-effort pool cleanup; never fail setup/teardown
            pass

    module = getattr(request.node, "module", None)
    name = module.__name__.rsplit(".", 1)[-1] if module else ""
    in_scope = name in _DISPOSE_SHARED_ENGINE_MODULES

    if in_scope:
        _dispose()
    yield
    if in_scope:
        _dispose()


def _repoint_stale_settings(original, skip_modules=None) -> None:
    """Point every app-module attribute holding another ``Settings`` at ``original``.

    Modules named in ``skip_modules`` are not checked.
    """
    # A test that reloads app.core.config leaves a new Settings class behind it.
    settings_classes = (Settings, sys.modules["app.core.config"].Settings)
    for name, module in list(sys.modules.items()):
        if not name.startswith("app.") or (skip_modules and name in skip_modules):
            continue
        for attr, value in list(getattr(module, "__dict__", {}).items()):
            if isinstance(value, settings_classes) and value is not original:
                setattr(module, attr, original)


@pytest.fixture(autouse=True)
def _restore_process_global_config():
    """Put the config singleton and the tenancy-mode env var back after each test.

    Tenancy tests rebind ``app.core.config.settings`` to a fresh ``Settings()`` and
    set ``GEOLENS_TENANCY_MODE`` to reach the multi_tenant paths, and both are global
    to the xdist worker. A fresh ``Settings()`` lacks the per-worker
    ``postgres_db_test`` name set on the original at session setup, and a leaked
    multi_tenant mode changes RLS, schema and migration behaviour for later tests.
    App modules bind the singleton when imported, under ``settings`` or another
    name, so a module that bound a test's object keeps it; those bindings are
    pointed back too.

    ``monkeypatch.setattr(settings, ...)`` changes attributes on the singleton itself
    and monkeypatch undoes it; nothing here interferes with that.
    """
    import app.core.config as cfg_mod

    original_settings = cfg_mod.settings
    modules_before = set(sys.modules)
    _MODE_KEY = "GEOLENS_TENANCY_MODE"
    _mode_was_set = _MODE_KEY in os.environ
    _original_mode = os.environ.get(_MODE_KEY)
    try:
        yield
    finally:
        rebound = cfg_mod.settings is not original_settings
        cfg_mod.settings = original_settings
        # A test that put the singleton back itself leaves only its new imports to check.
        _repoint_stale_settings(original_settings, None if rebound else modules_before)
        if _mode_was_set:
            os.environ[_MODE_KEY] = _original_mode  # type: ignore[assignment]
        else:
            os.environ.pop(_MODE_KEY, None)


_UNCLAMPED_STRUCTLOG_CONFIGURE = structlog.configure


def _configure_without_caching(*args, **kwargs):
    """``structlog.configure()`` with ``cache_logger_on_first_use`` forced off.

    Installed process-wide below. This is the primary fix for the freeze class
    (#1066 / PR #1127 codex P1); the per-test clears in the guard are a
    backstop, not the mechanism.

    ``setup_logging()`` sets the flag True unconditionally
    (``app/core/logging_config.py:82``), so clearing it around each test cannot
    hold: a test that imports an entrypoint, or calls ``setup_logging()``
    directly, re-arms it MID-BODY. A ``BoundLoggerLazyProxy`` that emits while
    it is armed replaces its own ``bind`` with a closure over the processor
    list in force at that moment (``structlog/_config.py``), and no later
    restore can thaw it.

    That freeze is only half of the failure. Measured on structlog 25.5.0:

        frozen proxy, processor list kept as the same object -> captured 1
        frozen proxy, processor list REBOUND to a copy       -> captured 0
        unfrozen proxy, list rebound                         -> captured 1

    ``capture_logs()`` clears and extends the live list in place precisely "to
    not break references held by bound loggers", so a freeze alone no longer
    blinds it the way the older notes at ``test_tile_signing.py:648-656`` and
    ``test_sec025_sandbox_allowlist.py:52-71`` describe. Blindness now needs a
    freeze AND a processor-list identity change, and ``setup_logging()`` builds
    a fresh list on every call, so a second call after a freeze supplies one.
    Keeping the proxy unfrozen makes the whole conjunction unreachable: an
    unfrozen proxy re-binds per call and survives any list rebind.

    Clamping here rather than in ``setup_logging()`` keeps production code
    test-unaware, which ``backend/app/`` is throughout (no PYTEST/sys.modules
    branch anywhere in it). Clamping ``structlog.configure`` rather than
    wrapping ``setup_logging`` keys the invariant off the resolved STATE at the
    single choke point instead of chasing call paths: ``logging_config.py`` is
    the only non-test writer of the flag and reaches structlog by module
    attribute lookup at call time, so this intercepts it whatever the import
    order, including the import that happens during collection.
    """
    kwargs["cache_logger_on_first_use"] = False
    return _UNCLAMPED_STRUCTLOG_CONFIGURE(*args, **kwargs)


# Module level, so it is in force before the test modules are imported and
# therefore before app/api/main.py's import-time setup_logging() call.
structlog.configure = _configure_without_caching


def _install_stdout_safe_structlog_baseline():
    """Route the session's structlog baseline through stdlib, off ``sys.stdout``.

    structlog's UNCONFIGURED default is ``PrintLoggerFactory(file=None)`` plus
    ``ConsoleRenderer``, and ``PrintLogger(None)`` resolves ``sys.stdout`` when
    the logger is CONSTRUCTED, which for an uncached proxy is every call. So
    the out-of-the-box baseline writes application log lines to whatever
    ``sys.stdout`` happens to be at emission time.

    In a test process stdout belongs to the code under test.
    ``tests/test_cli_round_trip.py`` runs a CLI through click's ``CliRunner``
    and parses its stdout as JSON; a console-rendered line landing there fails
    as ``JSONDecodeError: Extra data: line 1 column 5 (char 4)``, because the
    timestamp's ``2026`` parses as a JSON number and the rest is trailing junk.

    The guard below made that reachable and this is where it gets paid for. The
    app configures structlog at import (stdlib routing, off stdout), the guard
    faithfully restores the arrival snapshot, and the arrival snapshot is the
    stdout-writing default — so from the second test onward the process sits in
    a state it would never otherwise be in. Caching previously hid it: a frozen
    proxy kept the ONE ``PrintLogger`` it built at freeze time, so later
    emissions went wherever that first one pointed rather than into the
    CliRunner buffer of the moment. Removing the freeze (correctly) removed the
    accident that was covering this.

    Fixing it by rebasing the BASELINE rather than by loosening the restore
    keeps the ABSOLUTE/RELATIVE split intact: the floor is established once,
    before any snapshot is taken, and the guard stays perfectly faithful to it.
    "Application logs never reach stdout" is an absolute the whole session
    needs, exactly like the caching flag, not something each stdout-parsing
    module should have to defend for itself.

    stdlib routing is also what ``setup_logging()`` installs, so the baseline
    now matches production instead of diverging from it.
    """
    structlog.configure(logger_factory=structlog.stdlib.LoggerFactory())


_install_stdout_safe_structlog_baseline()


# Every logger setup_logging() reaches, read off app/core/logging_config.py:283-304.
# "" is the root logger. tests/_logging_state.py keeps the same list for the
# per-test helper; both are derived from that source, not from each other.
#
# httpx/httpcore (set to WARNING there) are listed so this guard can undo a
# direct setup_logging() call that would otherwise leave them pinned at WARNING
# for the rest of the worker.
_LOGGING_MUTATED_LOGGERS = (
    "",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "httpx",
    "httpcore",
    "httpx2",
    "httpcore2",
)


def _is_pytest_owned_handler(handler: logging.Handler) -> bool:
    """True for the capture handlers pytest attaches and detaches per phase.

    pytest's live handlers (``LogCaptureHandler``, the live-log handlers) are
    all defined under ``_pytest``; nothing a test or the app installs is. The
    module of the handler's CLASS is the discriminator, so this reads pytest's
    surface without importing its internals.
    """
    return type(handler).__module__.split(".")[0] == "_pytest"


@contextmanager
def _global_logging_repair():
    """Repair process-global logging config leaked inside the window.

    Logging is the seam ``_restore_process_global_config`` above does not cover,
    and it is the one seam where a leak makes a SECURITY assertion pass
    vacuously — a disconnected tripwire and a working one look identical from
    the outside. Three recurrences (#1066):

      * ``test_tile_signing.py:648-656`` — neither ``caplog`` nor
        ``capture_logs()`` reliably sees the tile logger, worked around per
        call site.
      * #1024's EXISTS negative controls went red on main, fixed in #1063.
      * #1064 / #1065 — three SMTP/webhook credential-leak assertions that had
        never been able to fail. Injecting a real password leak made the old
        assertion report ``CAPLOG_RECORDS: 0`` and PASS.

    What closes the freeze class is ``_configure_without_caching`` above, not
    this fixture. Read its docstring first; the flag clears here are a backstop
    for the case where something bypasses that clamp. What this fixture owns is
    everything else ``setup_logging()`` moves. Measured across one leaking test
    with the guard off:

      1. structlog config — the processor chain, factory and wrapper. Restored
         faithfully; a blanket ``structlog.reset_defaults()`` would drop
         ``_redact_sensitive_fields`` and the stdlib routing that later tests
         rely on (caught on #1065). The processor LIST OBJECT is restored by
         identity rather than replaced, because bound loggers hold references
         to it.
      2. stdlib loggers — root level 30 -> 10, and ``uvicorn.access.propagate``
         True -> False. Both survive into every later test on the worker.

    Only the caching flag is normalised to a fixed value. Everything else is
    restored RELATIVE to the snapshot this test arrived with, because the app
    legitimately owns that state. Collection imports ``app/api/main.py``, whose
    module-level ``setup_logging()`` call leaves ``uvicorn.access.propagate``
    False and root at LOG_LEVEL before any test runs, and forcing those back
    would fight the app rather than the leak.

    Every branch is conditional, so the fixture does nothing at all for a test
    that never touches logging: ``get_config()`` already equals the wanted
    mapping, so ``configure()`` is not called and ``structlog.is_configured()``
    is left as it was.

    Handlers are restored to the baseline plus whatever pytest currently owns.
    Assigning the snapshot verbatim is wrong in one direction: pytest adds and
    removes its own ``LogCaptureHandler``s around each phase, and on the first
    test of a worker the session-scoped migration's ``fileConfig()`` clears
    them mid-setup, so the setup-time snapshot can legitimately be SHORTER than
    the teardown-time list, and restoring it flat would strip pytest's live
    capture handlers from a test that leaked nothing. Keying off "a saved
    handler went missing" instead is wrong in the other direction, which is
    what ``_is_pytest_owned_handler`` exists to settle; see the comment at the
    restore itself.

    Does not configure logging during setup, only after ``yield``: pytest swaps
    ``sys.stdout``/``sys.stderr`` for the call phase only, so a handler built in
    fixture setup binds to a stream nothing is capturing and every write fails
    with ``--- Logging error ---``. Tests that legitimately call
    ``setup_logging()`` mid-body are unaffected while they run; see
    ``tests/_logging_state.py``, which owns the different job of leaving no
    trace, where this owns repairing a leak that is already there.

    Split out of the autouse fixture below so the guard's contract can be
    driven directly by a test. Reaching for the fixture's underlying function
    instead would mean depending on a private pytest attribute — pytest 9
    replaced ``__pytest_wrapped__`` with ``FixtureFunctionDefinition``, so that
    test would have rotted at the next bump.
    """
    saved_loggers = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).propagate,
            logging.getLogger(name).level,
        )
        for name in _LOGGING_MUTATED_LOGGERS
    }
    saved_structlog = dict(structlog.get_config())
    # The processor list is restored by IDENTITY, not by value. get_config()
    # hands back the live list, and a frozen bound logger holds a reference to
    # that exact object, so handing structlog a copy is what actually blinds a
    # later capture_logs() (measured above). Keep the object; snapshot its
    # contents separately so a test mutating the chain in place cannot edit the
    # snapshot too.
    saved_processors_list = saved_structlog["processors"]
    saved_processors = list(saved_processors_list)
    # Backstop only; _configure_without_caching above is what keeps this False.
    # Retained because it is the one thing that still repairs the flag if the
    # clamp is ever bypassed, and clearing on the way in as well as out costs
    # a comparison. Flipping the flag creates no handler, so this does not trip
    # the setup-phase stream problem described above.
    if structlog.get_config()["cache_logger_on_first_use"]:
        structlog.configure(cache_logger_on_first_use=False)
    try:
        yield
    finally:
        if list(saved_processors_list) != saved_processors:
            saved_processors_list[:] = saved_processors
        wanted = {
            **saved_structlog,
            "processors": saved_processors_list,
            "cache_logger_on_first_use": False,
        }
        if structlog.get_config() != wanted:
            structlog.configure(**wanted)
        for name, (handlers, propagate, level) in saved_loggers.items():
            logger = logging.getLogger(name)
            if logger.handlers != handlers:
                # Put the baseline back and re-add only the capture handlers
                # pytest itself attaches and detaches around each phase. Using
                # "did a saved handler go missing" as the sole leak signal has
                # a hole: pytest reattaches the SAME handler objects for the
                # teardown phase before this finalizer runs, so in a run whose
                # snapshot held only those handlers, every saved handler is
                # present again and a StreamHandler the test installed rides
                # along into later tests (PR #1127 codex P2). Ownership is the
                # discriminator that closes it — pytest's live handlers are
                # defined in _pytest, ours never are.
                logger.handlers[:] = handlers + [
                    h
                    for h in logger.handlers
                    if h not in handlers and _is_pytest_owned_handler(h)
                ]
            if logger.propagate != propagate:
                logger.propagate = propagate
            if logger.level != level:
                logger.setLevel(level)


@pytest.fixture(autouse=True)
def _restore_global_logging_config():
    """Run ``_global_logging_repair()`` around every test; see it for the why."""
    with _global_logging_repair():
        yield


@pytest.fixture(autouse=True)
def _restore_tile_cache():
    """Put the tile cache singleton back after each test.

    ``bootstrap()`` installs one, and a cache left in the worker makes a later
    test's dataset delete roll purge generations that test never set up.
    """
    from app.platform.cache import provider

    before = provider._tile_cache
    yield
    provider._tile_cache = before


@pytest.fixture(autouse=True)
def _reset_credential_registry():
    """Start and end every test with an empty credential-secret registry.

    A sync test registers in the main thread's context, which every later test copies.
    """
    from app.core.service_tokens import reset_registered_credential_secrets

    reset_registered_credential_secrets()
    yield
    reset_registered_credential_secrets()


@pytest.fixture(autouse=True)
def _clear_tenant_host_cache():
    """Start every test with no cached tenant Host resolutions."""
    from app.api.middleware.tenant_context import _tenant_host_cache_clear

    _tenant_host_cache_clear()
    yield
    _tenant_host_cache_clear()


@pytest.fixture(autouse=True)
def _enable_dataset_editing(monkeypatch):
    """Turn on the `enable_dataset_editing` flag for the whole suite.

    Dataset editing (feature writes + column DDL) is now enforced
    server-side and defaults OFF. The suite exercises those writes throughout, so
    swap the persistent-config flag for an always-on stub. The guard re-imports
    `ENABLE_DATASET_EDITING` from the module on each call, so replacing the module
    attribute is picked up and the guard's real branch still runs. Tests that
    assert the DISABLED path re-patch it with an always-off stub in their own body.
    """
    import app.core.persistent_config as pc

    class _AlwaysOn:
        async def get(self, _db):
            return True

    monkeypatch.setattr(pc, "ENABLE_DATASET_EDITING", _AlwaysOn())


@pytest.fixture(autouse=True)
def _titiler_refuses_quicklook_draws(monkeypatch):
    """Answer every remote-quicklook Titiler read with 503.

    Keeps a test that stubs ``fetch_cog_info`` from reaching a live Titiler,
    and through its relay the asset's origin. A test that draws a quicklook
    installs its own transport over this one.
    """
    from types import SimpleNamespace

    import httpx

    def _client(*args, **kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503))
        )

    monkeypatch.setattr(
        "app.platform.storage.remote_quicklook.httpx",
        SimpleNamespace(
            AsyncClient=_client, Timeout=httpx.Timeout, HTTPError=httpx.HTTPError
        ),
    )


# Shared test geometries
EMPTY_FEATURE_COLLECTION = {
    "type": "FeatureCollection",
    "features": [],
}

POINT_GEOJSON = {
    "type": "Point",
    "coordinates": [-73.9857, 40.7484],
}

POLYGON_GEOJSON = {
    "type": "Polygon",
    "coordinates": [
        [[-74.0, 40.7], [-73.9, 40.7], [-73.9, 40.8], [-74.0, 40.8], [-74.0, 40.7]]
    ],
}


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture
def community_edition(monkeypatch):
    from app.core.edition import init_edition

    monkeypatch.delenv("GEOLENS_EDITION", raising=False)
    init_edition([])
    yield
    init_edition([])


@pytest.fixture
def enterprise_edition(monkeypatch):
    from app.core.edition import init_edition

    monkeypatch.delenv("GEOLENS_EDITION", raising=False)
    init_edition(["enterprise"])
    yield
    init_edition([])


@pytest.fixture
def zip_member_reads(monkeypatch) -> list[str]:
    """The names of the archive members ``zipfile`` decompresses from, in order."""
    reads: list[str] = []
    read = zipfile.ZipExtFile._read1

    def spy(self, n):
        reads.append(self.name)
        return read(self, n)

    monkeypatch.setattr(zipfile.ZipExtFile, "_read1", spy)
    return reads


def _quote_database_identifier(db_name: str) -> str:
    return '"' + db_name.replace('"', '""') + '"'


def _worker_test_database_name(base_name: str) -> str:
    """Compose a per-worker, per-session test DB name within PG's 63-char limit.

    Layout: ``{safe_base}_{worker_id}_{8-hex-uuid}``

    The worker_id is read fresh from the ``PYTEST_XDIST_WORKER`` env var so
    callers (e.g. the regression test) can manipulate the value via
    ``monkeypatch`` without relying on module-load-time capture. When the
    env var is unset (sequential pytest, ``-x``, IDE runners), the worker_id
    defaults to ``"master"`` — this gives the legacy single-session DB its
    own non-empty namespace token, preventing collisions with concurrent
    xdist runs against the same Postgres server.
    """
    suffix = uuid.uuid4().hex[:8]
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "master")
    return f"{_worker_test_database_stem(base_name, worker_id)}_{worker_id}_{suffix}"


def _worker_test_database_stem(base_name: str, worker_id: str) -> str:
    """The base-name part of a generated name, cut to leave room for the suffix."""
    # Reserve space for `_{worker_id}_{8 hex}` in the 63-char identifier budget.
    max_base_len = 63 - (len(worker_id) + 8 + 2)
    safe_base = (base_name or "geolens_test")[:max_base_len].rstrip("_")
    return safe_base or "geolens"


def _is_generated_test_database_name(name: str, base_name: str) -> bool:
    """True when `_worker_test_database_name(base_name)` could have produced ``name``."""
    match = re.fullmatch(r"(.+)_(master|gw[0-9]+)_[0-9a-f]{8}", name)
    return bool(match) and match.group(1) == _worker_test_database_stem(
        base_name, match.group(2)
    )


def _drop_test_database_if_exists(db_name: str) -> None:
    teardown_engine = sqlalchemy.create_engine(
        settings.database_url_sync, isolation_level="AUTOCOMMIT"
    )
    try:
        with teardown_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db_name AND pid <> pg_backend_pid()"
                ),
                {"db_name": db_name},
            )
            conn.execute(
                text(f"DROP DATABASE IF EXISTS {_quote_database_identifier(db_name)}")
            )
    except Exception:
        pass
    finally:
        teardown_engine.dispose()


_ORPHAN_TEST_DB_MIN_AGE_SECONDS = 24 * 60 * 60


def _prune_orphaned_test_databases(
    conn,
    *,
    base_name: str,
    min_age_seconds: float = _ORPHAN_TEST_DB_MIN_AGE_SECONDS,
) -> list[str]:
    """Drop the per-session test databases that killed runs left behind.

    A database qualifies when its name is one `_worker_test_database_name`
    could generate from ``base_name``, nobody is
    connected to it, and its ``PG_VERSION`` file is older than
    ``min_age_seconds``. Age is the real guard: under NullPool a live run can
    hold no connection between tests, and a stuck run can last hours.

    ``conn`` must be an AUTOCOMMIT connection. Returns the names dropped; a
    DROP that fails (someone connected meanwhile, a peer dropped it first) is
    skipped.
    """
    candidates = (
        conn.execute(
            text(
                "SELECT d.datname FROM pg_database AS d "
                "WHERE d.datname ~ '_(master|gw[0-9]+)_[0-9a-f]{8}$' "
                "AND d.datname <> current_database() "
                "AND NOT d.datistemplate "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM pg_stat_activity AS a WHERE a.datid = d.oid"
                ") "
                "AND (pg_stat_file('base/' || d.oid || '/PG_VERSION', true)).modification"
                "  < now() - :min_age * interval '1 second'"
            ),
            {"min_age": float(min_age_seconds)},
        )
        .scalars()
        .all()
    )
    dropped = []
    for name in candidates:
        if not _is_generated_test_database_name(name, base_name):
            continue
        try:
            conn.execute(
                text(f"DROP DATABASE IF EXISTS {_quote_database_identifier(name)}")
            )
        except SQLAlchemyError:
            continue
        dropped.append(name)
    return dropped


def _prune_orphaned_test_databases_best_effort(base_name: str) -> None:
    engine = sqlalchemy.create_engine(
        settings.database_url_sync, isolation_level="AUTOCOMMIT"
    )
    try:
        with engine.connect() as conn:
            _prune_orphaned_test_databases(conn, base_name=base_name)
    except Exception:  # broad: housekeeping only; a role without pg_stat_file or an unreachable server must not stop the run
        pass
    finally:
        engine.dispose()


# Retry budget for transient "too many clients already" contention during
# per-worker test-DB CREATE. See `_create_test_db_with_retry`.
_CREATE_DB_RETRY_BACKOFFS = (1.0, 2.0, 4.0)


def _create_test_db_with_retry(
    make_engine_fn,
    quoted_db_name: str,
    sleep_fn=time.sleep,
    backoffs=_CREATE_DB_RETRY_BACKOFFS,
) -> None:
    """DROP + CREATE the per-worker test DB, with retry on transient contention.

    Args:
        make_engine_fn: Zero-arg callable returning a fresh sync SQLAlchemy
            engine bound to the main DB at AUTOCOMMIT. The caller is
            responsible for the engine's lifecycle on the first attempt; this
            helper disposes and recreates the engine on retries so each
            attempt opens a fresh connection (avoids reusing a connection
            that was rejected by Postgres).
        quoted_db_name: Already-quoted-and-escaped identifier (the output of
            `_quote_database_identifier(db_name)`). Pre-quoting keeps this
            helper SQL-injection-safe at the call site.
        sleep_fn: Injected for testability. Production passes `time.sleep`;
            the regression pin patches this to a no-op so retries do not
            actually wait.
        backoffs: Tuple of per-attempt sleep durations (seconds) between
            failed attempts. Length determines retry budget. The default
            ``(1.0, 2.0, 4.0)`` waits up to 7s: every worker creates its
            database as the session starts, so connections refused in that
            burst get time to free up, and a server that stays saturated
            still fails setup within seconds.

    Raises:
        OperationalError: If every attempt raises an OperationalError whose
            message contains ``"too many clients already"``. Re-raised so
            setup fails with it instead of running the worker's tests
            without a database.
        OperationalError: Re-raised immediately for any other OperationalError
            (DNS failure, refused connection, authentication, etc.) — the
            caller decides whether to translate that into a `pytest.skip` or
            propagate it.

    The helper opens a context-managed connection per attempt and disposes
    the engine before retrying so the connection pool does not hold any
    rejected connection past the failure point.
    """
    last_exc: OperationalError | None = None
    # Budget = 1 initial attempt + len(backoffs) retries.
    attempt_budget = 1 + len(backoffs)
    for attempt in range(attempt_budget):
        engine = make_engine_fn()
        try:
            with engine.connect() as conn:
                conn.execute(text(f"DROP DATABASE IF EXISTS {quoted_db_name}"))
                conn.execute(text(f"CREATE DATABASE {quoted_db_name}"))
            return
        except OperationalError as e:
            last_exc = e
            # Only retry transient connection-contention errors. Other
            # OperationalError shapes (unreachable host, auth, etc.) propagate
            # immediately so the caller can route them to pytest.skip().
            if "too many clients already" not in str(e).lower():
                raise
            # Exhausted budget — re-raise to fail loudly, NOT silent-swallow.
            if attempt == attempt_budget - 1:
                raise
            sleep_fn(backoffs[attempt])
        finally:
            engine.dispose()
    # Unreachable — the loop either returns or raises. Defensive raise.
    if last_exc is not None:  # pragma: no cover
        raise last_exc


# Retry budget for "too many clients already" when a fixture opens a
# connection: the init lock, `_ensure_roles_and_admin`, the tile pool and the
# test engine. Same 7s ceiling and reason as `_CREATE_DB_RETRY_BACKOFFS`.
_SETUP_PHASE_RETRY_BACKOFFS = (1.0, 2.0, 4.0)


# Exception classes that signal transient connection contention worth
# retrying. The async session-factory path can surface the contention as
# EITHER:
#   - `sqlalchemy.exc.OperationalError` (when SQLAlchemy wraps the DBAPI
#     error via its async dialect translation layer), OR
#   - the raw `asyncpg.exceptions.TooManyConnectionsError` /
#     `CannotConnectNowError` (when the asyncpg connection error escapes
#     through the greenlet boundary before SQLAlchemy translates it —
#     observed in 188 setup-phase failures even with
#     SQLAlchemy 2.x's async dialect).
# Catching BOTH the SQLAlchemy wrapper AND the raw asyncpg classes is
# required for the retry path to actually fire in practice — initial
# Measurement showed retry coverage of only ~42% (188 → 109)
# when only `OperationalError` was caught, because the majority of
# contention failures surface as raw asyncpg exceptions through the
# `bind.connect()` → `greenlet_spawn` → asyncpg connection_class path.
_TRANSIENT_CONTENTION_EXCEPTIONS = (
    OperationalError,
    asyncpg.exceptions.TooManyConnectionsError,
    asyncpg.exceptions.CannotConnectNowError,
)


async def _run_with_too_many_clients_retry(
    coro_fn,
    sleep_fn=asyncio.sleep,
    backoffs=_SETUP_PHASE_RETRY_BACKOFFS,
):
    """Run an async fixture-setup callable with retry on transient contention.

    The async twin of `_create_test_db_with_retry`: a fixture's first
    connection, such as the one `_ensure_roles_and_admin` opens for every
    `client`, can be refused with "too many clients already" while other
    workers hold connections. ``coro_fn`` is retried on
    ``_TRANSIENT_CONTENTION_EXCEPTIONS`` and the last error is re-raised
    once the budget is spent. The asyncpg classes are in that tuple because
    most refusals escape through ``greenlet_spawn`` before SQLAlchemy wraps
    them in ``OperationalError``.

    Args:
        coro_fn: Zero-arg async callable that performs the DB-touching
            setup work (e.g., ``lambda: _ensure_roles_and_admin(factory)``).
            Called fresh on each attempt so the underlying asyncpg
            connection is re-acquired rather than reusing a rejected
            connection.
        sleep_fn: Async sleep injected for testability. Production passes
            ``asyncio.sleep``; the regression pin patches this to a no-op
            so retries do not actually wait.
        backoffs: Tuple of per-attempt sleep durations (seconds) between
            failed attempts. Length determines retry budget. The default
            is ``_SETUP_PHASE_RETRY_BACKOFFS``, up to 7s.

    Raises:
        Exception: If every attempt raises one of
            ``_TRANSIENT_CONTENTION_EXCEPTIONS`` whose message contains
            ``"too many clients already"``, the last exception is re-raised
            so the fixture fails with it.
        Exception: Re-raised immediately for any ``OperationalError`` whose
            message does NOT contain ``"too many clients already"`` (DNS
            failure, refused connection, authentication, etc.).
        Exception: Any other exception propagates on the first attempt.
    """
    last_exc: BaseException | None = None
    attempt_budget = 1 + len(backoffs)
    for attempt in range(attempt_budget):
        try:
            return await coro_fn()
        except _TRANSIENT_CONTENTION_EXCEPTIONS as e:
            last_exc = e
            # `OperationalError` may carry shapes OTHER than connection
            # contention (e.g., DNS failure, refused connection, auth).
            # Those propagate immediately. The asyncpg-native classes in
            # the tuple (`TooManyConnectionsError`,
            # `CannotConnectNowError`) are unambiguously contention by
            # construction, so the substring check is a no-op for them
            # (asyncpg's own exception name + message both contain the
            # canonical "too many clients already" substring or the
            # equivalent connect-now phrasing).
            if (
                isinstance(e, OperationalError)
                and "too many clients already" not in str(e).lower()
            ):
                raise
            # Exhausted budget — re-raise loudly, NOT silent-swallow.
            if attempt == attempt_budget - 1:
                raise
            await sleep_fn(backoffs[attempt])
    # Defensive — the loop either returns or raises.
    if last_exc is not None:  # pragma: no cover
        raise last_exc


@pytest.fixture
async def _init_tile_pool_for_tests(request):
    """Initialize a real asyncpg pool pointing at the test database for tile tests.

    The test client uses ASGITransport which does not run the app lifespan, so
    tile-serving tests that reach the tile pool directly must create it
    manually. Non-autouse — consumers opt in via
    ``@pytest.mark.usefixtures("_init_tile_pool_for_tests")`` (applied at class
    or module scope; a module-level ``pytestmark`` gives every test in a file
    the fixture, mirroring what ``autouse=True`` would do for that one module).

    The ``request``-based guard below exists for the module-scoped consumer
    (test_embed_tokens.py): it skips pool creation for tests that request none
    of the DB-facing fixtures, so unit tests in that file never pay for a live
    asyncpg connection they don't need. For every other consumer the guard is
    a no-op in practice — each test reached via ``usefixtures`` already
    requests ``client`` and/or ``test_db_session``.
    """
    db_fixtures = {
        "admin_auth_header",
        "clean_tables",
        "cleanup_data_tables",
        "client",
        "editor_auth_header",
        "test_db_session",
        "viewer_auth_header",
    }
    if not db_fixtures.intersection(request.fixturenames):
        yield
        return

    import app.processing.tiles.pool as pool_module

    dsn = settings.test_database_url.replace("postgresql+asyncpg://", "postgresql://")
    pool = await _run_with_too_many_clients_retry(
        lambda: asyncpg.create_pool(dsn=dsn, min_size=1, max_size=3, command_timeout=10)
    )
    pool_module._tile_pool = pool
    yield
    await pool.close()
    pool_module._tile_pool = None


# Retry budget for "too many clients already" when a test's request opens a
# session (`override_get_db` -> `test_session_factory()`). One test can make
# several requests, each with its own connection, so waits here add up; it is
# kept to 1.5s, where the setup-phase budget allows 7s.
_IN_TEST_RETRY_BACKOFFS = (0.5, 1.0)


@asynccontextmanager
async def _acquire_test_session_with_retry(
    session_factory,
    sleep_fn=asyncio.sleep,
    backoffs=_IN_TEST_RETRY_BACKOFFS,
):
    """Async-context-manager wrapper for retrying ``test_session_factory()``
    acquisition during in-test request handling.

    Wrapping ``_ensure_roles_and_admin`` closed setup-phase contention
    (188 -> 47 failures), but in-test connection contention (87 -> 172 -> 137
    failures) remained above the 30 threshold. The failure shape: tests internally
    open multiple DB connections within their body (multiple
    ``TestClient.post(...)`` calls), each triggering a fresh
    ``override_get_db`` -> ``test_session_factory()`` connection acquisition
    that races the ``max_connections=30`` ceiling.

    IMPORTANT — lazy-connection contract: SQLAlchemy + asyncpg + NullPool defer the actual
    asyncpg connection acquisition until the FIRST query is executed
    against the session (``await session.execute(...)``). The session
    object itself can be created and ``__aenter__``-ed cheaply without
    touching the pool. This means a naive retry around ``__aenter__``
    alone provides ZERO coverage for the in-test contention surface
    (the connection error fires later, inside the request handler, after
    the session has been yielded and the retry envelope has exited).

    Measurement confirmed this: wrapping only ``__aenter__`` reduced the
    in-test failures from 137 -> 135 (0 effective coverage).
    The fix: eagerly trigger asyncpg connection acquisition INSIDE the
    retry envelope by issuing a cheap ``SELECT 1`` after the session is
    created. If the warm-up query raises a transient contention
    exception, dispose the session and retry. Once the warm-up succeeds,
    the underlying asyncpg connection is established and pooled into
    the session's connection slot, so the subsequent yield to the FastAPI
    request handler executes against an already-acquired connection.

    The retry exception family is the same as the setup-phase helper
    (``_TRANSIENT_CONTENTION_EXCEPTIONS``: SQLAlchemy-wrapped OperationalError
    + raw ``asyncpg.exceptions.TooManyConnectionsError`` /
    ``CannotConnectNowError``). Non-contention OperationalError shapes
    (DNS, auth, refused-connection) propagate immediately so the test
    fails loudly rather than retrying a non-transient failure.

    Args:
        session_factory: Zero-arg callable returning an async session
            context manager (typically ``test_session_factory`` from the
            `client` fixture closure). Called fresh on each attempt.
        sleep_fn: Async sleep injected for testability. Production passes
            ``asyncio.sleep``; the regression pin patches this to a no-op.
        backoffs: Tuple of per-attempt sleep durations (seconds). Default
            ``(0.5, 1.0)`` = 1.5s total wait budget — bounded for in-test
            latency.

    Yields:
        The async session with its asyncpg connection already established
        (warm-up query succeeded), ready for FastAPI dependency-injection
        consumption.

    Raises:
        Exception: If every attempt raises one of
            ``_TRANSIENT_CONTENTION_EXCEPTIONS`` matching the contention
            substring (``"too many clients already"``) or is unambiguously
            asyncpg-contention, the last exception is re-raised so the
            caller surfaces the contention loudly as a test error (NOT
            swallowed). Same loud-fail contract as
            ``_run_with_too_many_clients_retry``.
        Exception: Re-raised immediately for any ``OperationalError``
            whose message does NOT contain ``"too many clients already"``
            (non-contention shapes propagate so the caller can route them
            appropriately).
    """
    last_exc: BaseException | None = None
    attempt_budget = 1 + len(backoffs)
    for attempt in range(attempt_budget):
        cm = session_factory()
        session = None
        try:
            session = await cm.__aenter__()
            # Eagerly trigger asyncpg connection acquisition. Under NullPool,
            # the session object alone does not hold a connection — the
            # asyncpg `_connect_addr` is invoked lazily on the first query.
            # By issuing a cheap `SELECT 1` here, any transient
            # `TooManyConnectionsError` is raised INSIDE this retry
            # envelope (where we can catch and retry) rather than later
            # inside the request handler (outside the envelope, surfacing
            # as a hard test-body failure). See lazy-connection contract
            # in the docstring above.
            await session.execute(text("SELECT 1"))
        except _TRANSIENT_CONTENTION_EXCEPTIONS as e:
            last_exc = e
            # The warm-up failed — decide retry vs. propagate. Only call
            # __aexit__ when __aenter__ succeeded (i.e. session is not None).
            # Per PEP 343 the context-manager protocol forbids calling
            # __aexit__ if __aenter__ raised; the previous unconditional call
            # was undefined behaviour, masked by a broad except.
            if session is not None:
                try:
                    await cm.__aexit__(type(e), e, e.__traceback__)
                except Exception:
                    # Disposal during a failed warm-up may itself raise on the
                    # contention path; ignore so the original exception is the
                    # one surfaced/retried.
                    pass
            # Non-contention OperationalError shapes propagate immediately.
            # Raw asyncpg classes (TooManyConnectionsError, CannotConnectNowError)
            # are unambiguously contention so the substring guard is a no-op
            # for them (their type alone qualifies for retry).
            if (
                isinstance(e, OperationalError)
                and "too many clients already" not in str(e).lower()
            ):
                raise
            # Exhausted budget — re-raise loudly, NOT silent-swallow.
            if attempt == attempt_budget - 1:
                raise
            await sleep_fn(backoffs[attempt])
            continue
        # Warm-up succeeded — yield to caller, then teardown via __aexit__.
        try:
            yield session
        except BaseException:
            # Pass exception info to the underlying context manager so it
            # can roll back / clean up appropriately. Re-raise after.
            import sys

            await cm.__aexit__(*sys.exc_info())
            raise
        else:
            await cm.__aexit__(None, None, None)
        return
    # Defensive — the loop either returns or raises.
    if last_exc is not None:  # pragma: no cover
        raise last_exc


# Engine-level retry envelope. Co-located with the in-test, session-factory,
# and engine retry helpers so the three retry tiers (setup-phase / in-test /
# engine-layer) are visually adjacent.


def _invoke_sleep_in_sync_context(sleep_fn, seconds):
    """Invoke a ``sleep_fn`` from a synchronous context.

    The async retry helpers (`_run_with_too_many_clients_retry`,
    `_acquire_test_session_with_retry`) accept an async ``sleep_fn``
    (default `asyncio.sleep`) and `await` it. But `engine.connect()` is
    synchronous in SQLAlchemy 2.x — it returns the AsyncConnection
    proxy without performing any I/O — so the retry loop around it is
    a sync loop. This helper bridges the two:

    - If ``sleep_fn`` is the production ``asyncio.sleep`` reference
      specifically: use ``time.sleep`` for the actual blocking delay.
      Load-bearing
      rationale: ``asyncio.run(asyncio.sleep(seconds))`` was
      empirically tested and produced
      658 ``RuntimeError: asyncio.run() cannot be called from a
      running event loop`` cascade failures across `pytest -n auto`,
      because the load-bearing production caller path
      (``_install_dbapi_connect_retry._retry_do_connect``, invoked
      via SQLAlchemy's ``do_connect`` event handler from inside
      ``greenlet_spawn``) DOES have a running event loop in the
      calling thread — the greenlet yielded into it. The blocking
      ``time.sleep`` here is load-bearing for sync-context
      compatibility. Documented mitigation: the engine-wrapper
      retry budget is bounded by ``_SETUP_PHASE_RETRY_BACKOFFS =
      (1.0, 2.0, 4.0)`` (7s total) and the 3 ``_init_tile_pool_*``
      fixture sites that bypassed this surface entirely are now
      wrapped via ``_run_with_too_many_clients_retry``, so the cascade
      source is closed at its actual source-of-record, not at this helper.
    - If ``sleep_fn`` is some OTHER async coroutine function (test
      injection like ``async def fake_sleep(s): sleep_calls.append(s)``):
      use ``asyncio.run`` to actually execute the body so the closure
      observes the call. Tests calling `wrapper.connect()` are
      synchronous (no surrounding event loop), so `asyncio.run` is
      safe.
    - If ``sleep_fn`` is a regular synchronous function: call directly.

    This is intentionally NOT exposed as part of the helper public
    surface — it is an implementation detail of
    `_RetryingAsyncEngine.connect()`.
    """
    if sleep_fn is asyncio.sleep:
        # asyncio.run(asyncio.sleep(seconds)) fails here with a RuntimeError
        # cascade across `pytest -n auto`: the production caller
        # `_retry_do_connect` is invoked via SQLAlchemy's `do_connect` event
        # handler from INSIDE `greenlet_spawn`, where the asyncio loop in the
        # calling thread IS running (the greenlet just yielded into it).
        # asyncio.run() refuses to nest inside a running loop, so time.sleep
        # is the correct primitive for this sync-context bridge. Loop
        # starvation is bounded structurally: (a) the canonical 7s budget
        # `_SETUP_PHASE_RETRY_BACKOFFS = (1.0, 2.0, 4.0)` caps the window,
        # (b) the `_init_tile_pool_for_tests` fixtures go through
        # `_run_with_too_many_clients_retry`, so they no longer bypass the
        # engine-wrapper layer.
        # test-wait: sync-context back-off between setup retries; asyncio.run cannot nest here
        time.sleep(seconds)
    elif asyncio.iscoroutinefunction(sleep_fn):
        # Test-injected async sleep: drive it via asyncio.run so the
        # body executes and any closure capture is observed. The test
        # pins call `wrapper.connect()` from sync context with no
        # surrounding event loop, so asyncio.run is safe.
        asyncio.run(sleep_fn(seconds))
    else:
        # Plain synchronous sleep_fn.
        sleep_fn(seconds)


def _install_dbapi_connect_retry(sync_engine, sleep_fn, backoffs):
    """Install a ``do_connect`` event handler on ``sync_engine`` that
    retries the DBAPI connect call on transient contention.

    This intercepts the LOAD-BEARING surface for the post-commit residual
    that the session-factory wrapper could not close: SQLAlchemy session machinery
    routes `bind.connect()` through `sync_engine.dialect.connect(*cargs,
    **cparams)`, which under asyncpg ultimately invokes
    `asyncpg.connect(...)`. The `do_connect` event fires BEFORE
    `dialect.connect()` and accepts an Optional[DBAPIConnection] return
    value — if non-None, SQLAlchemy uses the returned connection
    instead of calling `dialect.connect()` itself.

    The handler wraps the entire `dialect.connect()` call (which
    internally drives `asyncpg.connect()` through the
    `AsyncAdapt_asyncpg_dbapi` shim) in a retry loop. On transient
    contention exceptions from the `_TRANSIENT_CONTENTION_EXCEPTIONS`
    tuple, the loop sleeps via the budget and retries up to
    `1 + len(backoffs)` total attempts. Non-contention `OperationalError`
    shapes propagate immediately.

    Returns:
        The registered ``_retry_do_connect`` handler function. The caller
        (``_RetryingAsyncEngine.__init__``) stores this reference so
        ``_RetryingAsyncEngine.dispose()`` can ``event.remove(sync_engine,
        "do_connect", <handler>)`` it on teardown, preventing listener
        stacking if a future refactor wraps a shared engine multiple
        times.
    """
    from sqlalchemy import event

    @event.listens_for(sync_engine, "do_connect")
    def _retry_do_connect(dialect, conn_rec, cargs, cparams):
        last_exc: BaseException | None = None
        attempt_budget = 1 + len(backoffs)
        for attempt in range(attempt_budget):
            try:
                # Call dialect.connect() directly to obtain the DBAPI
                # connection. Returning a non-None DBAPI connection from
                # the event handler causes SQLAlchemy to skip its own
                # `dialect.connect()` invocation, so this is THE call.
                return dialect.connect(*cargs, **cparams)
            except _TRANSIENT_CONTENTION_EXCEPTIONS as e:
                last_exc = e
                if (
                    isinstance(e, OperationalError)
                    and "too many clients already" not in str(e).lower()
                ):
                    raise
                if attempt == attempt_budget - 1:
                    raise
                _invoke_sleep_in_sync_context(sleep_fn, backoffs[attempt])
        if last_exc is not None:  # pragma: no cover
            raise last_exc

    return _retry_do_connect


class _RetryingAsyncEngine:
    """``AsyncEngine`` wrapper that retries connections refused as too many clients.

    Tests open connections after a session commits, outside the session
    factory's retry, and under xdist the server can refuse them with "too
    many clients already". ``connect()``, ``dispose()`` and the DBAPI connect
    behind session binds retry on ``_TRANSIENT_CONTENTION_EXCEPTIONS`` with
    ``backoffs``, which defaults to the setup budget because fixtures use
    this engine too, and re-raise the last error once it is spent.

    ``pool`` and ``sync_engine`` return the wrapped engine's, so the pool
    class tests and ``async_sessionmaker`` see the real engine. Everything
    else is delegated through ``__getattr__``.
    """

    def __init__(
        self,
        underlying,
        sleep_fn=asyncio.sleep,
        backoffs=_SETUP_PHASE_RETRY_BACKOFFS,
    ):
        # Use object.__setattr__ to avoid recursing through __getattr__ /
        # __setattr__ during initial assignment.
        object.__setattr__(self, "_underlying", underlying)
        object.__setattr__(self, "_sleep_fn", sleep_fn)
        object.__setattr__(self, "_backoffs", backoffs)
        # Install retry-wrapped DBAPI connect via the `do_connect` dialect
        # event on the underlying sync engine. This is the load-bearing
        # interception point: SQLAlchemy's session machinery calls
        # `dialect.connect(*cargs, **cparams)` to acquire fresh asyncpg
        # connections (e.g., during post-commit `bind.connect()`). The
        # event handler returns a DBAPIConnection from within a retry
        # loop, so transient `TooManyConnectionsError` /
        # `CannotConnectNowError` are retried at the lowest layer —
        # subsuming the post-commit residual that the session-factory
        # wrapper could not reach.
        try:
            sync_engine = underlying.sync_engine
        except AttributeError:
            # Test doubles may not expose sync_engine; the .connect() /
            # .dispose() retry wrappers above still apply.
            # Pre-initialize listener refs
            # to None so dispose() can no-op cleanly.
            object.__setattr__(self, "_sync_engine", None)
            object.__setattr__(self, "_do_connect_handler", None)
            return
        try:
            handler = _install_dbapi_connect_retry(
                sync_engine, sleep_fn=sleep_fn, backoffs=backoffs
            )
        except (TypeError, AttributeError, InvalidRequestError):
            # Narrowed from `except Exception` to avoid a silent-swallow
            # anti-pattern. Test doubles (MagicMock sync_engine) cannot
            # accept `event.listens_for` — SQLAlchemy raises one of three
            # documented event-API failure shapes:
            #   1. TypeError — when SQLAlchemy probes `.dispatch.listeners`
            #      on a non-Event-API object.
            #   2. AttributeError — when the probe itself fails (no
            #      `.dispatch` attribute at all).
            #   3. sqlalchemy.exc.InvalidRequestError — when
            #      `_EventKey._resolve()` (`sqlalchemy/event/api.py:34`)
            #      cannot find the named event on the target (the actual
            #      shape raised against MagicMock in current SQLAlchemy
            #      2.x: "No such event 'do_connect' for target ...").
            # Narrowing the catch to these three documented failure modes
            # ensures future SQLAlchemy event-API changes (e.g., a new
            # exception class indicating a real install regression)
            # surface as loud-fails instead of being silently swallowed.
            # The .connect() / .dispose() retry wrappers above still
            # apply for test-double surfaces. Production engines DO
            # accept the event hook because they are real SQLAlchemy
            # Engine instances.
            handler = None
        # Store the handler ref + sync
        # engine ref so `dispose()` can `event.remove(...)` the listener
        # and prevent stacking when a shared engine is wrapped multiple
        # times. `handler` is None when install was silently skipped per
        # narrow-catch above; dispose() must guard against this.
        object.__setattr__(self, "_sync_engine", sync_engine)
        object.__setattr__(self, "_do_connect_handler", handler)

    def connect(self):
        """Retry-protected version of ``underlying.connect()``.

        IMPORTANT (SQLAlchemy 2.x async-engine semantics):
        ``AsyncEngine.connect()`` is itself SYNCHRONOUS — it just constructs
        an ``AsyncConnection`` proxy object without performing any database
        I/O. The actual connection acquisition happens later, inside the
        ``async with ... as conn`` block (i.e., during the connection's
        ``__aenter__`` / ``start()``). This means the contention exception
        from asyncpg is raised on ``await conn.start()``, NOT on the
        ``connect()`` call itself in normal production usage.

        The retry-budget loop here covers fake/test engines that DO
        raise contention exceptions on the synchronous ``connect()``
        call itself (the regression-pin model). In production, where
        the contention surfaces on ``__aenter__``, this wrapper does
        not currently retry — production retry coverage for the
        post-commit residual is provided primarily by the
        ``engine.dispose()`` retry (called explicitly during fixture
        teardown) and by the additive defense the wrapper provides
        for any direct ``engine.connect()`` usage that bypasses
        session machinery.

        Sync-context retry sleep handling: when the injected
        ``sleep_fn`` is an async coroutine function (the default
        ``asyncio.sleep`` or test-injected ``async def fake_sleep``),
        we cannot ``await`` it from this sync context. We call
        ``_invoke_sleep_in_sync_context`` to (a) call the async sleep
        function so test pins recording into the closure capture the
        call, and (b) fall back to ``time.sleep`` for production.
        """
        last_exc: BaseException | None = None
        attempt_budget = 1 + len(self._backoffs)
        for attempt in range(attempt_budget):
            try:
                return self._underlying.connect()
            except _TRANSIENT_CONTENTION_EXCEPTIONS as e:
                last_exc = e
                if (
                    isinstance(e, OperationalError)
                    and "too many clients already" not in str(e).lower()
                ):
                    raise
                if attempt == attempt_budget - 1:
                    raise
                _invoke_sleep_in_sync_context(self._sleep_fn, self._backoffs[attempt])
        if last_exc is not None:  # pragma: no cover
            raise last_exc

    async def dispose(self):
        """Retry-protected version of ``underlying.dispose()``.

        `dispose()` is called at `client` fixture teardown
        (`conftest.py:959` `await test_engine.dispose()`). While dispose
        does not acquire NEW connections (it releases existing ones),
        the asyncpg cleanup path can surface transient errors if the
        worker is racing the connection ceiling at the moment of
        dispose. Symmetric with `connect()` retry coverage.

        Before delegating to the
        underlying dispose, remove the `do_connect` event listener
        registered by `_install_dbapi_connect_retry` in `__init__`.
        Without removal, a future refactor wrapping the SAME shared
        sync engine multiple times would stack listeners — every
        `do_connect` event would fire each registered handler in turn,
        compounding the retry budget and silently degrading the
        production-effective retry contract. Removal happens BEFORE
        the retry loop so the listener is gone even if the underlying
        dispose retries / exhausts the budget. Guards against
        ``_do_connect_handler is None`` (install caught) and
        ``_sync_engine is None`` (test double without sync_engine
        accessor) so the no-listener path is a clean no-op.
        """
        from sqlalchemy import event

        # Remove the do_connect listener exactly once, before
        # the underlying dispose runs. Idempotent via the None guard:
        # repeated dispose() calls do not re-attempt removal because
        # we clear the refs after a successful remove.
        if self._do_connect_handler is not None and self._sync_engine is not None:
            try:
                event.remove(
                    self._sync_engine,
                    "do_connect",
                    self._do_connect_handler,
                )
            except Exception:
                # Conservative narrow: if SQLAlchemy refuses the remove
                # (e.g., already-removed by a sibling dispose, or test
                # double mutates between install + remove), do not block
                # the underlying dispose. The latent risk
                # guarded against is "future refactor wraps a shared
                # engine multiple times" — which would manifest as
                # listener-count > 1 on re-install, not as a remove
                # failure. Caught broadly here BUT immediately reset
                # to None below so subsequent dispose() calls don't
                # re-attempt the remove and produce noisy duplicates.
                pass
            # Reset refs so repeat-dispose is a clean no-op and the
            # wrapper does not retain a stale handler reference that
            # could be mistakenly re-used.
            object.__setattr__(self, "_do_connect_handler", None)

        last_exc: BaseException | None = None
        attempt_budget = 1 + len(self._backoffs)
        for attempt in range(attempt_budget):
            try:
                return await self._underlying.dispose()
            except _TRANSIENT_CONTENTION_EXCEPTIONS as e:
                last_exc = e
                if (
                    isinstance(e, OperationalError)
                    and "too many clients already" not in str(e).lower()
                ):
                    raise
                if attempt == attempt_budget - 1:
                    raise
                await self._sleep_fn(self._backoffs[attempt])
        if last_exc is not None:  # pragma: no cover
            raise last_exc

    @property
    def pool(self):
        """The underlying engine's pool, whose class the pool sizing tests check."""
        return self._underlying.pool

    @property
    def sync_engine(self):
        """Pass-through accessor used by `async_sessionmaker` via
        ``engine._get_sync_engine_or_connection`` (module-level function
        in `sqlalchemy.ext.asyncio.engine`). Without this, sessions
        constructed from the wrapped engine would fail with
        ``ArgumentError: AsyncEngine expected``.
        """
        return self._underlying.sync_engine

    def __getattr__(self, name):
        """Delegate all other attribute access to the underlying engine.

        Note: this method is only invoked for attributes NOT found via
        normal lookup, so `connect`, `dispose`, `pool`, `sync_engine`,
        `_underlying`, `_sleep_fn`, `_backoffs` are all reached directly
        WITHOUT going through __getattr__. Everything else (e.g.,
        `begin`, `raw_connection`, `url`, `name`) is delegated.
        """
        return getattr(self._underlying, name)


# Fixtures whose setup needs a reachable Postgres. When the database is
# unreachable, only tests that request one of these (directly or transitively) are
# skipped — pure unit, schema, AST, and architecture tests still execute.
#
# `client` is the root of the DB fixture graph; the rest are listed because a test
# can reach them without naming `client`, and `request.fixturenames` already carries
# the transitive closure.
_DB_FIXTURE_NAMES = frozenset(
    {
        "client",
        "test_db_session",
        "clean_tables",
        "admin_auth_header",
        "editor_auth_header",
        "viewer_auth_header",
    }
)

# Set by `_test_db_lifecycle` when the Postgres host cannot be reached at all.
_db_unavailable_reason: str | None = None


@pytest.fixture(autouse=True)
def _skip_if_db_unavailable(request):
    """Skip DB-backed tests — and only those — when Postgres is unreachable.

    `_test_db_lifecycle` must not call `pytest.skip()` from session-scoped
    autouse setup: that skips every collected item, so a targeted run of
    `test_layering.py` would exit 0 with nothing executed and the architecture
    gates could report green while asserting nothing.
    """
    if _db_unavailable_reason is None:
        return
    if _DB_FIXTURE_NAMES.isdisjoint(request.fixturenames):
        return
    pytest.skip(f"Postgres unreachable: {_db_unavailable_reason}")


def _reraise_if_saturated(error: SQLAlchemyError) -> None:
    """Re-raise ``error`` when the server refused a connection as "too many clients already"."""
    if "too many clients already" in str(error).lower():
        raise error


_CLUSTER_INIT_LOCK_KEY = 861501
_CLUSTER_INIT_LOCK_POLL_SECONDS = 0.2
# Well above sixteen workers' inits run one after another, at about 5 s each.
_CLUSTER_INIT_LOCK_WAIT_SECONDS = 300.0


@contextmanager
def _cluster_init_lock(
    sleep_fn=time.sleep,
    backoffs=_SETUP_PHASE_RETRY_BACKOFFS,
    wait_seconds=_CLUSTER_INIT_LOCK_WAIT_SECONDS,
    key=_CLUSTER_INIT_LOCK_KEY,
):
    """Hold the lock that lets one worker at a time create server-wide roles.

    Each worker's init and migrations create and grant roles that belong to
    the whole server, and two workers doing that at once on a fresh server
    collide on pg_authid. Advisory locks are scoped to one database, so the
    lock is taken in the database every worker connects to for CREATE
    DATABASE. Held in the worker's own database, it would also stall the
    CREATE INDEX CONCURRENTLY its migrations run.

    A waiting worker holds no connection: it polls with a fresh one and raises
    ``TimeoutError`` after ``wait_seconds``. A connection refused for "too many
    clients already" is retried on the ``backoffs`` budget, then re-raised.
    """
    engine = sqlalchemy.create_engine(settings.database_url_sync, poolclass=NullPool)
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            for attempt in range(1 + len(backoffs)):
                try:
                    conn = engine.connect()
                    break
                except OperationalError as e:
                    if "too many clients already" not in str(e).lower():
                        raise
                    if attempt == len(backoffs):
                        raise
                    sleep_fn(backoffs[attempt])
            with conn, conn.begin():
                taken = conn.execute(
                    text("SELECT pg_try_advisory_xact_lock(:key)"),
                    {"key": key},
                ).scalar()
                if taken:
                    yield
                    return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"waited {wait_seconds:.0f}s for the database init lock "
                    f"({key}) another worker holds"
                )
            sleep_fn(_CLUSTER_INIT_LOCK_POLL_SECONDS)
    finally:
        engine.dispose()


@pytest.fixture(autouse=True, scope="session")
def _test_db_lifecycle():
    """Create, migrate, and tear down the test database once per session.

    Uses sync SQLAlchemy because CREATE/DROP DATABASE require AUTOCOMMIT
    isolation which is simpler with the synchronous driver.

    When the database host is unreachable (e.g. a pure unit-test run outside
    Docker), DB setup is skipped and `_db_unavailable_reason` is recorded;
    `_skip_if_db_unavailable` then skips the DB-backed tests individually and
    everything else runs normally.
    """
    # geolens_admin_username has no default (app/core/config.py) and this
    # fixture seeds the ONE fixture admin user under whatever it resolves to
    # (see _ensure_roles_and_admin below). Roughly 1,160 call sites across the
    # suite assume that username is literally "admin" — ~1,082 through
    # tests/factories.get_user_id(session, "admin") and ~79 that query the
    # "admin" literal directly. If the env ever resolves it to something else,
    # every one of those call sites fails individually with NoResultFound,
    # scattered across the whole suite with no shared root cause. Assert it
    # once, loudly, here instead.
    assert settings.geolens_admin_username == "admin", (
        "settings.geolens_admin_username must be 'admin' -- tests/factories."
        "get_user_id and ~1,160 other call sites hardcode that username for "
        "the fixture-seeded admin user. Check GEOLENS_ADMIN_USERNAME in the "
        "test environment."
    )
    global _db_unavailable_reason
    original_test_db_name = settings.postgres_db_test
    db_name = _worker_test_database_name(original_test_db_name)
    settings.postgres_db_test = db_name
    # Also export the per-worker name via the env var so that ANY in-test
    # ``Settings()`` rebuild (the tenancy tests call ``_reload_settings()`` to flip
    # GEOLENS_TENANCY_MODE) re-reads the per-worker suffix instead of reverting to
    # the bare ``geolens_test`` default. Without this, ``settings.test_database_url``
    # after a reload points at a non-existent DB -> InvalidCatalogNameError.
    _original_pg_db_test_env = os.environ.get("POSTGRES_DB_TEST")
    os.environ["POSTGRES_DB_TEST"] = db_name
    should_drop_db = False

    init_lock = ExitStack()
    try:
        # --- Setup: create test database ---
        # Saturation is retried and then fails setup, so a worker never runs
        # without its database; an unreachable host skips only DB-backed tests.
        quoted_db_name = _quote_database_identifier(db_name)

        # One worker is enough, and spares the server a burst of identical scans.
        if os.environ.get("PYTEST_XDIST_WORKER", "master") in ("master", "gw0"):
            _prune_orphaned_test_databases_best_effort(original_test_db_name)

        def _open_dev_engine():
            return sqlalchemy.create_engine(
                settings.database_url_sync, isolation_level="AUTOCOMMIT"
            )

        try:
            _create_test_db_with_retry(_open_dev_engine, quoted_db_name)
            should_drop_db = True
        except OperationalError as e:
            err_msg = str(e).lower()
            if "too many clients already" in err_msg:
                # Retry budget exhausted: fail loudly so CI surfaces the real
                # saturation, instead of masking it as 407 downstream
                # InvalidCatalogNameError on this worker's tests.
                raise
            # Truly unreachable host (DNS failure, refused connection, auth
            # error, etc.). Record it and hand control back: the per-test
            # `_skip_if_db_unavailable` fixture skips only the DB-backed tests,
            # so pure unit-test runs outside Docker still execute.
            _db_unavailable_reason = str(e)
            yield
            return

        # --- Init: extensions, schemas, roles ---
        # Held until the migrations finish, since they create server-wide roles too.
        init_lock.enter_context(_cluster_init_lock())
        test_engine_sync = sqlalchemy.create_engine(settings.test_database_url_sync)
        try:
            with test_engine_sync.connect() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS unaccent"))
                conn.execute(text("CREATE SCHEMA IF NOT EXISTS catalog"))
                conn.execute(text("CREATE SCHEMA IF NOT EXISTS data"))

                # Idempotent role grants
                conn.execute(
                    text(
                        "DO $$ BEGIN "
                        "IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'geolens_reader') THEN "
                        "CREATE ROLE geolens_reader NOLOGIN; "
                        "END IF; END $$"
                    )
                )
                conn.execute(text("GRANT USAGE ON SCHEMA data TO geolens_reader"))
                conn.execute(
                    text("GRANT SELECT ON ALL TABLES IN SCHEMA data TO geolens_reader")
                )
                conn.execute(
                    text(
                        "ALTER DEFAULT PRIVILEGES IN SCHEMA data "
                        "GRANT SELECT ON TABLES TO geolens_reader"
                    )
                )

                # Per-tenant test schemas + roles for multi_tenant tests.
                # Single_tenant block above (data / geolens_reader) is unchanged.
                _TENANT_TEST_IDS = [
                    "00000000_0000_0000_0000_000000000001",
                    "00000000_0000_0000_0000_000000000002",
                ]
                for _tid in _TENANT_TEST_IDS:
                    _schema = f"data_t_{_tid}"
                    _role = f"geolens_reader_t_{_tid}"
                    conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {_schema}"))
                    conn.execute(
                        text(
                            f"DO $$ BEGIN "
                            f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{_role}') THEN "
                            f"CREATE ROLE {_role} NOLOGIN; "
                            f"END IF; END $$"
                        )
                    )
                    conn.execute(text(f"GRANT USAGE ON SCHEMA {_schema} TO {_role}"))
                    conn.execute(
                        text(
                            f"GRANT SELECT ON ALL TABLES IN SCHEMA {_schema} TO {_role}"
                        )
                    )
                    conn.execute(
                        text(
                            f"ALTER DEFAULT PRIVILEGES IN SCHEMA {_schema} "
                            f"GRANT SELECT ON TABLES TO {_role}"
                        )
                    )
                conn.commit()
        except SQLAlchemyError as e:
            test_engine_sync.dispose()
            _reraise_if_saturated(e)
            # DB is reachable but missing required extensions (for example pgvector).
            # Let DB-light tests run; DB-backed tests will fail when they request DB fixtures.
            init_lock.close()
            _drop_test_database_if_exists(db_name)
            should_drop_db = False
            yield
            return
        test_engine_sync.dispose()

        # --- Migrate: run alembic against the test database ---
        from alembic import command

        alembic_cfg = _alembic_config_for(settings.test_database_url)
        # Pre-set version_locations from the geolens.migrations entry-point group
        # before invoking command.upgrade. The env.py also performs this discovery,
        # but ScriptDirectory is constructed before env.py runs and caches the
        # version_locations from the cfg at construction time -- so an env.py-time
        # mutation does not propagate to the upgrade walk. Setting here ensures
        # enterprise branch heads (e.g. e002_add_saml_columns) participate in
        # `heads` (plural) discovery alongside the core head.
        import pathlib as _pathlib
        from importlib.metadata import entry_points as _entry_points

        _enterprise_paths: list[str] = []
        for _ep in _entry_points(group="geolens.migrations"):
            try:
                _fn = _ep.load()
                if callable(_fn):
                    for _p in _fn():
                        if _pathlib.Path(_p).is_dir():
                            _enterprise_paths.append(_p)
            except Exception:
                pass  # Non-fatal; core migrations still run.
        if _enterprise_paths:
            _base_versions = (
                alembic_cfg.get_main_option("version_locations") or "alembic/versions"
            )
            alembic_cfg.set_main_option(
                "version_locations",
                _base_versions + " " + " ".join(_enterprise_paths),
            )

        # Use "heads" (plural) so any enterprise migration branches discovered
        # above are upgraded alongside core. With community-only installs, "heads"
        # behaves identically to "head" because there is only one head; with
        # enterprise installed, this picks up the enterprise branch.
        command.upgrade(alembic_cfg, "heads")
        init_lock.close()

        # The four SAML columns on catalog.oauth_providers are now created by core
        # migration 0008_oauth_saml_columns (ADD COLUMN IF NOT EXISTS), so the
        # migration-built test schema above already has them — no test-side bridge
        # needed. (Previously a community-only "SAML column bridge" added them here,
        # which masked the fact that OSS OAuth-provider creation was broken in
        # production: SQLAlchemy includes the deferred columns in INSERTs, so seeding
        # an OAuthProvider hit UndefinedColumnError on any community DB lacking them.
        # With 0008 the columns exist for real and these tests genuinely exercise the
        # migration-built schema.) 0008 is idempotent, so enterprise's
        # e002_add_saml_columns remains a no-op-compatible overlap.

        yield

    finally:
        init_lock.close()
        if should_drop_db:
            # --- Teardown: drop the test database ---
            #
            # Ordering invariant:
            #   1. pg_terminate_backend() to all sessions on the test DB
            #   2. SHORT SLEEP — let libpq drain the killed connection state.
            #      pg_terminate_backend is asynchronous from libpq's POV: the
            #      SQL call returns true as soon as the backend receives
            #      SIGTERM, NOT after the connection is fully reaped from
            #      pg_stat_activity. Without this beat, a follow-up DROP can
            #      race the still-shutting-down session and surface as
            #      "database is being accessed by other users" or, in the
            #      next pytest run, an InvalidCatalogNameError when the
            #      stale connection is briefly visible.
            #   3. DROP DATABASE IF EXISTS
            teardown_engine = sqlalchemy.create_engine(
                settings.database_url_sync, isolation_level="AUTOCOMMIT"
            )
            try:
                with teardown_engine.connect() as conn:
                    # Terminate active connections before dropping
                    conn.execute(
                        text(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = :db_name AND pid <> pg_backend_pid()"
                        ),
                        {"db_name": db_name},
                    )
                    # 50ms is empirically sufficient for asyncpg-driven
                    # connection kills on a local PG instance; remote/CI
                    # deployments may need more, but the next run's
                    # `DROP DATABASE IF EXISTS` is idempotent so a stale
                    # connection only delays cleanup, never breaks it.
                    # test-wait: lets killed asyncpg backends exit before the DROP DATABASE below
                    time.sleep(0.05)
                    conn.execute(
                        text(
                            f"DROP DATABASE IF EXISTS {_quote_database_identifier(db_name)}"
                        )
                    )
            finally:
                teardown_engine.dispose()
        settings.postgres_db_test = original_test_db_name
        if _original_pg_db_test_env is None:
            os.environ.pop("POSTGRES_DB_TEST", None)
        else:
            os.environ["POSTGRES_DB_TEST"] = _original_pg_db_test_env


_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SQLALCHEMY_DIR = os.path.dirname(sqlalchemy.__file__)
_session_init = AsyncSession.__init__
_fence_test_sessions = False


def _leave_test_sessions_unfenced(self, *args, **kwargs):
    """Run the write fence as production does, except on a session a test
    opens itself, on any factory.

    Test code writes fixture rows for no caller, so its own sessions are left
    unfenced; a write a guard recorded a caller for is still judged on them.
    A session the app opens, for a request or a worker task, stays fenced,
    and so does every session of a test that asks for
    ``fenced_test_sessions``.
    """
    _session_init(self, *args, **kwargs)
    if _fence_test_sessions:
        return
    frame = sys._getframe(1)
    while frame is not None and frame.f_code.co_filename.startswith(_SQLALCHEMY_DIR):
        frame = frame.f_back
    if frame is not None and os.path.abspath(frame.f_code.co_filename).startswith(
        _TESTS_DIR
    ):
        write_scope(self).fenced = False


AsyncSession.__init__ = _leave_test_sessions_unfenced


@pytest.fixture
def fenced_test_sessions():
    """Fence the sessions the test opens too, as the app's own are, so app
    code the test calls on them meets the fence. Fixture rows on a fenced
    table are then written inside ``system_write``. Name it before the
    fixtures that open sessions."""
    global _fence_test_sessions
    _fence_test_sessions = True
    yield
    _fence_test_sessions = False


# FastAPI caches each dependency callable it resolves (a process-wide LRU of
# 4096). A closure per test would keep thousands of test engines alive in a
# worker and lengthen every later full GC pass, so tests share this override.
_client_session_factory: async_sessionmaker | None = None


async def _override_get_db(request: Request = None):
    factory = _client_session_factory
    opened = None
    try:
        async with _acquire_test_session_with_retry(
            lambda: request_session(factory, request)
        ) as session:
            opened = session
            yield session
    finally:
        if opened is not None:
            await run_deferred(opened)


@pytest.fixture
async def client(tmp_path):
    """Create an async test client with a dedicated database engine.

    Overrides both the get_db dependency AND the database module's engine/session
    so that the lifespan seed functions and request handlers all use the same
    test engine. This prevents asyncpg pool state conflicts.
    """
    import app.core.db as db_module
    import app.platform.storage.provider as storage_provider_module
    from app.api.main import app
    from app.core.runtime.staging import redirect_tempfile_to_staging

    global _client_session_factory
    original_upload_staging_dir = settings.upload_staging_dir
    original_tempdir = tempfile.tempdir
    original_engine = db_module.engine
    original_session = db_module.async_session
    original_storage = storage_provider_module._storage
    test_engine = None
    try:
        settings.upload_staging_dir = str(tmp_path / "staging")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        redirect_tempfile_to_staging(staging_dir)

        # Pool sizing is derived per pytest-xdist worker via _derive_test_pool_sizing().
        # The baseline connection budget is tight:
        # max_connections=30 (db/postgresql.conf:11)
        #   API+worker services: 8 persistent idle connections to the main DB
        #   Postgres background: 5 connections
        #   Available for test workers: 30 − 13 = 17 connections
        # Under -n auto (16 workers), any pool that holds idle connections will
        # consume the entire budget, leaving no room for setup-phase engines.
        # NullPool (xdist mode) avoids idle-connection overhead — connections are
        # opened only during active DB operations and closed immediately when released.
        # Sequential mode (worker_id=master) keeps the historical (5, 2) QueuePool
        # for request handlers that need concurrent DB conns within a single test.
        # Engine-creation logic is extracted to _make_test_async_engine() so the
        # NullPool-vs-QueuePool branch is directly testable (see test_conftest_pool_sizing.py).
        test_engine = _make_test_async_engine(settings.test_database_url)
        test_session_factory = async_sessionmaker(test_engine, expire_on_commit=False)

        # Patch the database module so lifespan seed functions use our engine
        db_module.engine = test_engine
        db_module.async_session = test_session_factory

        # The health service late-binds engine from app.core.db, so
        # the db_module patch above covers it — no per-module re-point needed.

        # Override the get_db dependency
        from app.core.dependencies import get_db

        # Wrap the per-request session-factory acquisition with `_acquire_test_session_with_retry` so transient
        # `asyncpg.TooManyConnectionsError` / `OperationalError("too many clients
        # already")` raised inside `__aenter__` is retried with bounded backoff
        # (0.5 + 1.0 = 1.5s budget) before failing loudly. Distinct from
        # The setup-phase wrap of `_ensure_roles_and_admin` is separate: this one
        # fires per-request inside the test body (e.g., when a test issues
        # multiple sequential `TestClient.post(...)` calls), so the budget is
        # intentionally tighter than the setup-phase 7s window.
        _client_session_factory = test_session_factory
        app.dependency_overrides[get_db] = _override_get_db

        # Initialize singleton cache provider for settings reads/writes in request paths.
        # Lifespan is not guaranteed in this ASGITransport test setup.
        init_cache()
        from app.platform.storage.local import LocalStorageProvider

        storage_provider_module._storage = LocalStorageProvider(
            base_dir=str(staging_dir)
        )
        structlog.contextvars.bind_contextvars(service="api")

        # Disable rate limiter during tests
        from app.platform.ratelimit import limiter

        limiter.enabled = False

        # Ensure roles and admin user exist before tests.
        #
        # This is the FIRST async-session connection acquisition under the test_engine, and under -n auto
        # it surfaced 188 of 365 residual failures as
        # `asyncpg.TooManyConnectionsError: sorry, too many clients already`
        # during fixture setup.
        # Wrap with `_run_with_too_many_clients_retry` so transient
        # connection-contention is retried with bounded backoff
        # (1.0 + 2.0 + 4.0 = 7s) before failing loudly. The retry budget is
        # the SAME shape as `_create_test_db_with_retry`, so both setup-phase
        # contention sites use a consistent retry contract.
        await _run_with_too_many_clients_retry(
            lambda: _ensure_roles_and_admin(test_session_factory)
        )

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()
        _client_session_factory = None
        db_module.engine = original_engine
        db_module.async_session = original_session
        storage_provider_module._storage = original_storage
        settings.upload_staging_dir = original_upload_staging_dir
        tempfile.tempdir = original_tempdir
        if test_engine is not None:
            await test_engine.dispose()


async def _ensure_roles_and_admin(session_factory: async_sessionmaker) -> None:
    """Seed roles and ensure the admin user exists."""
    # Seed roles
    async with session_factory() as session:
        for role_data in [
            {"name": "admin", "description": "Full system access"},
            {"name": "editor", "description": "Can create and edit datasets"},
            {"name": "viewer", "description": "Read-only access to permitted datasets"},
        ]:
            result = await session.execute(
                select(Role).where(Role.name == role_data["name"])
            )
            if result.scalar_one_or_none() is None:
                session.add(Role(**role_data))
        await session.commit()

    # Ensure admin user exists
    async with session_factory() as session:
        result = await session.execute(
            select(User).where(User.username == settings.geolens_admin_username)
        )
        admin = result.scalar_one_or_none()

        if admin is None:
            admin_user = User(
                username=settings.geolens_admin_username,
                password_hash=hash_password(
                    settings.geolens_admin_password.get_secret_value()
                ),
                is_active=True,
            )
            session.add(admin_user)
            await session.flush()

            role_result = await session.execute(
                select(Role).where(Role.name == "admin")
            )
            admin_role = role_result.scalar_one()
            session.add(UserRole(user_id=admin_user.id, role_id=admin_role.id))
            await session.commit()
        elif not admin.is_active:
            # Re-activate admin if a previous test deactivated it
            admin.is_active = True
            # Reset password to known value
            admin.password_hash = hash_password(
                settings.geolens_admin_password.get_secret_value()
            )
            await session.commit()


async def get_auth_header(
    client: AsyncClient, username: str, password: str
) -> dict[str, str]:
    """Log in via POST /auth/login and return an Authorization header dict."""
    resp = await client.post(
        "/auth/login",
        data={"username": username, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {username}: {resp.text}"
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


# Re-exported so the ~25 `from tests.conftest import _create_test_user` sites
# across the suite keep working unchanged; the implementation lives in
# tests/factories.py as create_user.
_create_test_user = create_user


@pytest.fixture
async def admin_auth_header(client: AsyncClient) -> dict[str, str]:
    """Return auth headers for the seeded admin user."""
    return await get_auth_header(
        client,
        settings.geolens_admin_username,
        settings.geolens_admin_password.get_secret_value(),
    )


@pytest.fixture
def embed_headers(test_db_session):
    """Build X-Embed-Token headers for an admin's public map of the datasets."""

    async def _headers(*dataset_ids: uuid.UUID) -> dict[str, str]:
        admin_id = await get_user_id(test_db_session, "admin")
        map_obj = Map(
            name=f"Embed {uuid.uuid4().hex[:6]}",
            visibility="public",
            created_by=admin_id,
        )
        test_db_session.add(map_obj)
        await test_db_session.flush()
        test_db_session.add_all(
            MapLayer(map_id=map_obj.id, dataset_id=dataset_id, sort_order=order)
            for order, dataset_id in enumerate(dataset_ids)
        )
        await test_db_session.commit()
        _token, raw = await create_embed_token(test_db_session, map_obj.id, admin_id)
        await test_db_session.commit()
        return {"X-Embed-Token": raw}

    return _headers


@pytest.fixture
async def editor_auth_header(
    client: AsyncClient, admin_auth_header: dict
) -> dict[str, str]:
    """Create an editor user and return their auth headers."""
    headers, _ = await _create_test_user(client, admin_auth_header, "editor")
    return headers


@pytest.fixture
async def viewer_auth_header(
    client: AsyncClient, admin_auth_header: dict
) -> dict[str, str]:
    """Create a viewer user and return their auth headers."""
    headers, _ = await _create_test_user(client, admin_auth_header, "viewer")
    return headers


@pytest.fixture
async def test_db_session(client: AsyncClient):
    """Yield an async session from the test engine for direct DB operations.

    Uses the same session factory that the client fixture patches into the app,
    so records inserted here are visible to request handlers.

    Wraps the session acquisition with `_acquire_test_session_with_retry`.
    `override_get_db` alone did not cover the in-test failures: 66 of them
    route through this fixture (tests that combine `test_db_session` for
    direct DB writes with `client` for HTTP requests open >=2 distinct
    asyncpg connections per test body). The contention surface is identical
    to `override_get_db` (same lazy-connection failure pattern under
    NullPool), so the same retry helper applies.
    """
    import app.core.db as db_module

    async with _acquire_test_session_with_retry(db_module.async_session) as session:
        yield session


# ---------------------------------------------------------------------------
# Isolation note (tech debt)
# ---------------------------------------------------------------------------
#
# The current fixture model creates a single test database per pytest-xdist
# WORKER per session and shares it across all tests on that worker. Isolation
# is enforced by:
#   1. Unique names (uuid4 suffixes + worker_id) in test data factories
#   2. Per-test cleanup via explicit DELETE / DROP TABLE in test teardown
#   3. Session-scoped roles and admin seeded once via _ensure_roles_and_admin
#
# A transaction-rollback-per-test model would be safer but is incompatible
# with the way request handlers call ``await session.commit()`` under the
# HTTP test client. Moving to per-test rollback requires either:
#   (a) Wrapping every request in a SAVEPOINT and intercepting handler commits
#       via a custom AsyncSession subclass, or
#   (b) TRUNCATE CASCADE on all user-level tables between tests.
#
# Both are large changes deferred to a dedicated PR. The opt-in ``clean_tables``
# fixture below is provided for tests that need extra determinism today.
#
# Concurrent pytest sessions AND parallel pytest-xdist workers are isolated by
# suffixing the configured ``POSTGRES_DB_TEST`` base name with the worker_id
# (``"master"`` when xdist is inactive, ``"gw0"`` / ``"gw1"`` / ... under
# ``-n auto``) plus an 8-char uuid hex. Each run drops only its own physical
# database during teardown, so background runs, interactive runs, and parallel
# xdist workers can target the same Postgres server without cross-contamination


@pytest.fixture(autouse=True)
def _point_ogr2ogr_at_test_db(request, monkeypatch):
    """Redirect ``ogr2ogr``'s PG connection string to the test database.

    ``app.ingest.ogr.build_pg_conn_str()`` defaults to the dev/prod
    settings. Any test that invokes ``run_ogr2ogr`` /
    ``run_ogr2ogr_service`` without this redirect would write to the
    wrong database and collide with non-test data. The original fixture
    lived locally in ``test_ingest_column_preservation.py`` —
    lifting it to ``conftest.py`` behind the ``requires_ogr2ogr`` marker
    means any future test that opts in automatically inherits the
    safety redirect.

    Opt-in: only tests marked with ``@pytest.mark.requires_ogr2ogr``
    (or a class-level ``pytestmark``) trigger the monkeypatch. All
    other tests are unaffected.

    A module-scope ``from app.processing.ingest.ogr import build_pg_conn_str``
    in the export wrapper would hold its OWN binding, and patching only the
    ingest module would leave ``run_ogr2ogr_export`` reading the dev/prod
    database. The wrapper therefore late-binds at call scope (enforced by
    test_layering.py), so the origin-module patch below is the single binding.
    """
    if "requires_ogr2ogr" not in request.keywords:
        return

    from app.core.config import settings as _settings
    from app.processing.ingest import ogr as _ogr

    def _test_pg_conn_str() -> str:
        return (
            f"PG:host={_settings.postgres_host} "
            f"port={_settings.postgres_port} "
            f"dbname={_settings.postgres_db_test} "
            f"user={_settings.postgres_user} "
            f"password={_settings.postgres_password.get_secret_value()}"
        )

    monkeypatch.setattr(_ogr, "build_pg_conn_str", _test_pg_conn_str)


@pytest.fixture
def stac_visibility_force_5xx(monkeypatch):
    """Force apply_visibility_filter to raise RuntimeError on every call.

    Monkeypatches ``app.modules.catalog.authorization.apply_visibility_filter``
    so that STAC item-read and search endpoints exercise the 5xx error path
    without requiring the database to fail.  Yields a ``SimpleNamespace(active=True)``
    handle so tests can assert the patch is in effect.

    Scoped to function level (default); ``monkeypatch`` auto-unwinds at teardown,
    so no production code path is affected outside the requesting test.

    Usage::

        def test_no_leak(client, stac_visibility_force_5xx):
            assert stac_visibility_force_5xx.active
            resp = client.get("/stac/items/...")
            assert resp.status_code >= 500

    Pattern mirrors ``monkeypatch.setattr(_ogr, "build_pg_conn_str", ...)`` above.
    """
    import types as _types
    import app.modules.catalog.authorization as _authorization
    import app.standards.stac.router as _stac_router

    def _force_raise(stmt, user, user_roles, record_cls, grant_cls=None):
        raise RuntimeError("forced 5xx for SEC-FU-01 regression test")

    # Patch the canonical module so direct imports from authorization also see the stub.
    monkeypatch.setattr(_authorization, "apply_visibility_filter", _force_raise)
    # Also patch the name already bound in the STAC router module's namespace,
    # because ``from app.modules.catalog.authorization import apply_visibility_filter``
    # creates a separate binding that a pure module-level patch would not reach.
    monkeypatch.setattr(_stac_router, "apply_visibility_filter", _force_raise)

    yield _types.SimpleNamespace(active=True)


@pytest.fixture
def saml_overlay_registered():
    """Programmatically register EnterpriseSamlExtension into the live extension
    registry for the duration of a single test. Restores prior state on
    teardown so other tests that expect community edition still see their
    default.

    The ``geolens_enterprise`` import is deferred (inside the fixture body)
    so test collection does not require the enterprise package to be
    installed -- collection still succeeds in community-only environments;
    tests that request this fixture are skipped when the overlay is absent.
    """
    from app.platform.extensions import _extensions, _routers

    saved_ext = dict(_extensions)
    saved_routers = list(_routers)
    try:
        # Deferred import so collection does not require the enterprise package
        saml_module = pytest.importorskip(
            "geolens_enterprise.auth.saml",
            reason="geolens_enterprise package is not installed",
        )
        saml_router_module = pytest.importorskip(
            "geolens_enterprise.auth.saml.router",
            reason="geolens_enterprise package is not installed",
        )

        ext = saml_module.EnterpriseSamlExtension()
        _extensions["auth"] = ext
        _extensions["identity"] = ext
        _routers.append(saml_router_module.router)
        yield ext
    finally:
        _extensions.clear()
        _extensions.update(saved_ext)
        _routers.clear()
        _routers.extend(saved_routers)


@pytest.fixture
async def clean_tables(test_db_session):
    """Opt-in fixture: truncate user-level tables after the test.

    Use this fixture in tests that need the test database reset to a known
    state afterwards (e.g., tests that assert on list sizes or cross-cutting
    counts). It runs TRUNCATE CASCADE on mutable tables in the ``catalog``
    and ``data`` schemas, leaving roles/admin seeded by the session fixture
    intact.

    Example::

        async def test_list_all_datasets(client, admin_auth_header, clean_tables):
            ...  # after this test, tables are truncated
    """
    yield
    await truncate_catalog_tables(test_db_session)


_TRUNCATED_CATALOG_TABLES = [
    "catalog.datasets",
    "catalog.records",
    "catalog.collections",
    "catalog.maps",
    "catalog.map_share_tokens",
    "catalog.api_keys",
]


async def truncate_catalog_tables(session, lock_timeout: str = "10s") -> None:
    """Empty the mutable catalog tables through ``session``.

    A failed test can leave the session in an aborted transaction, so it is
    rolled back first. A blocked or failed truncate raises: rows left behind
    must not pass silently into later tests.
    """
    await session.rollback()
    try:
        await session.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))
        for table in _TRUNCATED_CATALOG_TABLES:
            await session.execute(text(f"TRUNCATE TABLE {table} CASCADE"))
        await session.commit()
    except Exception:  # broad: roll back the session, then re-raise
        await session.rollback()
        raise


@pytest.fixture(autouse=True)
def _relax_login_throttle(request, monkeypatch):
    """Keep the per-account password throttles out of tests that aren't about them.

    Tests across the suite fail sign-ins against shared usernames such as
    admin, and the ledger outlives a test. Raising the limit in this process
    only leaves other workers, and the throttles' own tests, untouched.
    """
    if request.module.__name__.rpartition(".")[2] not in {
        "test_login_throttle",
        "test_password_change_throttle",
    }:
        from app.modules.auth import login_throttle

        monkeypatch.setattr(login_throttle, "LOGIN_FAILURE_LIMIT", 1_000_000)
    yield


@pytest.fixture(autouse=True)
def reset_limiter_storage() -> None:
    """Clear per-IP rate-limit counters between tests.

    The limiter is set to enabled=False by the session-scoped `client` fixture
    so tests that do not opt into rate-limiting are unaffected. This fixture
    only resets the in-memory counter storage so that state from one test
    (or one xdist worker's prior test) does not bleed into the next test.
    Called for every test function to ensure determinism under `pytest -n 4`.
    """
    try:
        from app.platform.ratelimit import limiter

        limiter._storage.reset()
    except Exception:
        # Defensive: if the storage object lacks reset (backend swap), log and
        # continue — never crash the entire suite on a cleanup step.
        import structlog

        structlog.get_logger(__name__).warning(
            "reset_limiter_storage: could not reset limiter storage"
        )
    yield


# ---------------------------------------------------------------------------
# Extension registry reset (app.platform.extensions)
# ---------------------------------------------------------------------------


def _reset_registry() -> None:
    """Clear all four extension-registry globals between tests.

    ``app.platform.extensions`` tracks loaded overlay state in four module
    globals: ``_extensions``, ``_routers``, ``_loaded``, ``_slot_owners``.
    Per-file copies of this reset used to clear only the subset that file's
    own tests happened to populate (``_extensions``/``_loaded`` alone in
    most files; some also cleared ``_slot_owners``; the worker-bootstrap
    files cleared all four). Clearing all four unconditionally is a
    superset — globals a given file's tests never touch are a no-op to
    clear — and it closes the latent cross-test pollution a partial reset
    invites the moment a file starts exercising a slot its own copy-pasted
    subset didn't anticipate.
    """
    import app.platform.extensions as ext_mod

    ext_mod._extensions.clear()
    ext_mod._routers.clear()
    ext_mod._loaded = False
    ext_mod._slot_owners.clear()


@pytest.fixture
def _clean_registry():
    """Reset the extension registry AND isolate from discovered entry points.

    Non-autouse — consumers opt in via
    ``@pytest.mark.usefixtures("_clean_registry")`` (module-level
    ``pytestmark`` in files that want it for every test, mirroring what
    ``autouse=True`` would do for that one module).

    The enterprise overlay is editable-installable in the backend test venv;
    that install adds ``geolens.extensions`` entry points which would
    otherwise pollute the registry whenever a test calls
    ``load_extensions()``. Patching ``entry_points`` to default-empty gives
    each test a known-empty discovery surface; a test can still opt in to
    its own mock entry points via ``with patch(...)``.
    """
    _reset_registry()
    with patch("app.platform.extensions.entry_points", return_value=[]):
        yield
    _reset_registry()


@pytest.fixture(autouse=True)
def stub_endpoint_check(request, monkeypatch):
    """Neutralise the advertised-endpoint check for tests about something else.

    Every credentialed WFS or OGC API preview
    and worker run now reads the service's own description first, because GDAL
    applies the header file to the operation endpoints that description
    advertises. That is a network call on paths which previously made none, and
    it fails closed, so a suite that stubs the subprocess but not the network
    would fail on the check rather than on the thing it is testing.

    A class that IS testing the check sets ``uses_the_real_endpoint_check`` and
    gets the real one. Everything else is stubbed, and it lives here rather
    than in the four suites that first needed it so a suite added later cannot
    reach for a real service description by forgetting to opt in.
    """
    if getattr(request.cls, "uses_the_real_endpoint_check", False):
        return

    async def _noop(*_args, **_kwargs):
        return None

    for module in (
        "app.modules.catalog.sources.preview",
        "app.modules.catalog.sources.router",
        "app.processing.ingest.ogr",
    ):
        monkeypatch.setattr(
            f"{module}.assert_endpoints_stay_on_origin", _noop, raising=True
        )
