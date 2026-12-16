"""The reupload swap's table install and its lock-timeout budget."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from app.processing.ingest.catalog_projection import Measurement


def _is_lock_timeout_error(exc: BaseException) -> bool:
    """Detect PostgreSQL lock_timeout (SQLSTATE 55P03) across asyncpg + SQLAlchemy wrapping.

    asyncpg raises ``asyncpg.exceptions.LockNotAvailableError``; SQLAlchemy
    wraps it in ``DBAPIError`` with ``.orig`` pointing at the original
    asyncpg exception. Both shapes are checked so behavior is identical
    wherever the exception bubbles up from.

    Gates the swap's single retry in ``install_candidate_table``. Returns
    False for any other exception class or SQLSTATE so real errors (e.g.
    23505 unique violation) still propagate immediately.
    """
    # Direct asyncpg exception
    try:
        from asyncpg.exceptions import LockNotAvailableError

        if isinstance(exc, LockNotAvailableError):
            return True
    except ImportError:
        pass

    # SQLAlchemy-wrapped: check the underlying .orig for SQLSTATE 55P03
    orig = getattr(exc, "orig", None)
    if orig is not None:
        sqlstate = getattr(orig, "sqlstate", None)
        if sqlstate == "55P03":
            return True

    return False


# The AccessExclusiveLock budget the reupload swap DDL spends: first attempt,
# the single retry, and the pause between them.
_SWAP_FIRST_TIMEOUT = "5s"
_SWAP_RETRY_TIMEOUT = "15s"
_SWAP_RETRY_SLEEP_MS = 200


async def _install_reupload_table(
    session, *, dataset, staging_table: str, measurement: "Measurement"
) -> str | None:
    """Install the staging table and return the locked outgoing table's kept name."""
    return await install_candidate_table(
        session, dataset=dataset, candidate=staging_table, measurement=measurement
    )


async def install_candidate_table(
    session,
    *,
    dataset,
    candidate: str,
    measurement: "Measurement",
    restoring: int | None = None,
) -> str | None:
    """Install ``candidate`` and return the old table's new name if the swap kept it.

    ``restoring`` is the kept version ``candidate`` holds when the swap
    publishes it again. Past ``PREVIOUS_VERSIONS_KEPT`` kept versions, the
    oldest are dropped. The renames run on their own lock budget in the
    caller's transaction, which keeps its ``lock_timeout`` afterwards.
    """
    from sqlalchemy import text

    from app.platform.jobs.heartbeat import previous_version_table
    from app.processing.ingest.metadata import _qtable
    from app.platform.dataset_origin import geolens_owns_live_relation
    from app.processing.ingest.previous_version import (
        forget_kept_versions,
        kept_tables_to_drop,
        refuse_dependent_relations,
        require_free_previous_version_name,
        require_unclaimed_previous_version_name,
    )
    from app.processing.ingest.tasks_common import (
        _current_tenant_schema,
        rename_pkey_to_match_table,
    )

    table_name = dataset.table_name
    keep = previous_version_table(table_name, dataset.id, dataset.current_version)

    # Tenant schema for this ingest: same schema for every table renamed
    # (the RENAMEs must stay intra-schema so they are atomic DDL).
    _tenant_schema = _current_tenant_schema()

    def _q(name: str) -> str:
        return _qtable(name, schema=_tenant_schema)

    if restoring is not None:
        await require_unclaimed_previous_version_name(session, dataset, candidate)

    # Resolve live_exists once — independent of lock contention; this
    # SELECT does not need the AccessExclusiveLock we're about to acquire.
    live_exists_result = await session.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            "WHERE table_schema=:schema AND table_name=:tn)"
        ),
        {"schema": _tenant_schema, "tn": table_name},
    )
    live_exists = live_exists_result.scalar()
    live_partitioned = await session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = :tn AND c.relkind = 'p')"
        ),
        {"schema": _tenant_schema, "tn": table_name},
    )
    # A partitioned table's partitions would keep their own names under the
    # renamed parent, where discovery lists them and registration accepts
    # them, so a replacement drops one GeoLens made rather than keeping it.
    # A registered one and its partitions are the operator's, and are kept.
    keeps_live = live_exists and not (
        live_partitioned
        and restoring is None
        and await geolens_owns_live_relation(session, dataset, schema=_tenant_schema)
    )
    if keeps_live:
        await require_free_previous_version_name(
            session, dataset, keep, schema=_tenant_schema
        )

    dropped, detached, vacant = await kept_tables_to_drop(
        session, dataset, keeping=keeps_live, restoring=restoring
    )
    await forget_kept_versions(session, dataset, detached, vacant=vacant)
    locked = (table_name, *([candidate] if restoring is not None else []), *dropped)

    # The swap DDL runs in SAVEPOINTs with a single retry on lock_timeout.
    # Autovacuum can hold AccessExclusiveLock long enough to collide with the
    # 5s default; 15s on retry plus a 200ms sleep gives it a chance to clear
    # without surfacing the failure to the user. Beyond the single retry the
    # error surfaces so ops can investigate.

    async def _swap_with_timeout(timeout_str: str) -> None:
        """Run SET LOCAL lock_timeout and the swap's DDL.

        The ``SET LOCAL`` outlives a released savepoint, so the caller restores
        the previous value once the swap is done. Each table's primary key is
        renamed as the table is, since the next rename needs the name it held.
        """
        await session.execute(text(f"SET LOCAL lock_timeout = '{timeout_str}'"))
        await refuse_dependent_relations(session, locked, schema=_tenant_schema)
        for table in dropped:
            await session.execute(text(f"DROP TABLE IF EXISTS {_q(table)}"))
        if keeps_live:
            await session.execute(
                text(f'ALTER TABLE {_q(table_name)} RENAME TO "{keep}"')
            )
            await rename_pkey_to_match_table(session, keep)
        elif live_exists:
            await session.execute(text(f"DROP TABLE {_q(table_name)}"))
        await session.execute(
            text(f'ALTER TABLE {_q(candidate)} RENAME TO "{table_name}"')
        )
        await rename_pkey_to_match_table(session, table_name)

    # A `SET LOCAL` survives RELEASE SAVEPOINT, so the DDL budget below
    # outlives its savepoint and would clamp every later wait in this
    # transaction. What is in effect now is put back after the swap.
    pre_swap_lock_timeout = await session.scalar(
        text("SELECT current_setting('lock_timeout')")
    )

    try:
        async with session.begin_nested():
            await _swap_with_timeout(_SWAP_FIRST_TIMEOUT)
    except Exception as first_exc:  # broad: catch any swap failure to inspect for lock-timeout before re-raising
        if not _is_lock_timeout_error(first_exc):
            raise

        structlog.get_logger().warning(
            "reupload_swap_lock_contention",
            dataset_id=str(dataset.id),
            table_name=table_name,
            attempt=1,
            first_timeout_seconds=5,
            retry_timeout_seconds=15,
            sleep_ms=_SWAP_RETRY_SLEEP_MS,
            hint=(
                "AccessExclusiveLock contention on first swap attempt — "
                "likely autovacuum collision; retrying once with longer "
                "timeout. Correlate with pg_stat_activity / pg_stat_user_tables."
            ),
        )
        await asyncio.sleep(_SWAP_RETRY_SLEEP_MS / 1000.0)

        # Retry inside its own SAVEPOINT so a second failure surfaces cleanly.
        async with session.begin_nested():
            await _swap_with_timeout(_SWAP_RETRY_TIMEOUT)

        structlog.get_logger().info(
            "reupload_swap_retry_succeeded",
            dataset_id=str(dataset.id),
            table_name=table_name,
            attempt=2,
            retry_timeout_seconds=15,
        )

    # The DDL budget ends here. `set_config(..., true)` is `SET LOCAL` taking a
    # bind parameter.
    await session.execute(
        text("SELECT set_config('lock_timeout', :value, true)"),
        {"value": pre_swap_lock_timeout},
    )

    # A re-ingest must repair a missing index to avoid full scans for tiles.
    if measurement.geometry_type is not None:
        from app.processing.ingest.metadata import ensure_geom_4326_gist_index

        await ensure_geom_4326_gist_index(session, table_name, schema=_tenant_schema)
    return keep if keeps_live else None
