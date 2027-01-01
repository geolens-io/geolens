"""SQL sandbox module.

Provides safe SQL validation, RBAC table access control, and execution
for LLM-generated queries. The public API is validate_and_execute().

Usage:
    from app.platform.sandbox import validate_and_execute, SandboxResult, SandboxError

    result = await validate_and_execute(sql, db, user)
"""

from __future__ import annotations

import asyncio
import contextlib

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.platform.sandbox.executor import (
    DEFAULT_MAX_RESULT_BYTES,
    DEFAULT_TIMEOUT_MS,
    execute_safe,
    raise_if_unavailable,
)
from app.platform.sandbox.schemas import SandboxError, SandboxResult
from app.platform.sandbox.validator import (
    _folded_identifier as folded_identifier,
    build_table_allowlist,
    check_table_access,
    validate_sql,
)

logger = structlog.stdlib.get_logger(__name__)

__all__ = ["validate_and_execute", "SandboxResult", "SandboxError", "folded_identifier"]


async def validate_and_execute(
    sql: str,
    db: AsyncSession,
    user: Identity | None,
    *,
    row_limit: int = 1000,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    restrict_tables: frozenset[str] | None = None,
    max_table_repeats: int | None = None,
    require_reader_role: bool = False,
    release_session: bool = False,
    capacity_semaphore: asyncio.Semaphore | None = None,
    extra_blocked_functions: frozenset[str] | None = None,
    max_values_rows: int | None = None,
    max_output_columns: int | None = None,
    max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
) -> SandboxResult:
    """Validate and safely execute a SQL query.

    Pipeline:
        1. Parse and validate SQL (single SELECT only)
        2. Build RBAC table allowlist for user
        3. Check all referenced tables are accessible
        4. Execute in READ ONLY transaction with timeout and row limit

    Args:
        sql: Raw SQL string from user/LLM.
        db: Async database session.
        user: Current user (None for anonymous).
        row_limit: Maximum rows to return (default 1000).
        timeout_ms: Statement timeout in milliseconds, applied as SET LOCAL
            statement_timeout on the execution connection (default 10000).
        restrict_tables: Optional scope narrowing: when set, the effective
            allowlist is the INTERSECTION of the user's RBAC allowlist with
            this set — it can only narrow access, never widen it (used by
            dataset-scoped chat, so generated SQL cannot reach other tables
            the user happens to be able to see).
        max_table_repeats: when set, reject any statement whose
            transitive self-join FAN-OUT (through the CTE dependency graph)
            exceeds this. Guards e.g.
            ``FROM data.foo a CROSS JOIN data.foo b CROSS JOIN data.foo c``,
            which passes every per-table check while its cost grows with the
            table's size to the power of the fan-out — the outer LIMIT bounds
            rows returned, not work performed. Costing the graph, not
            per-name reference counts, catches a CTE chain that keeps every
            counter at the cap while multiplying one table far past it. None
            (no cap) for AI chat.
        require_reader_role: fail closed if the restricted reader role
            cannot be bound in single-tenant mode (see execute_safe).
        release_session: close the caller's request session
            AFTER the RBAC allowlist query and BEFORE execute_safe, so its
            pool slot is freed while the sandbox query runs on its own
            connection — without this each in-flight query holds two pool
            slots and a handful of users exhaust it. Only safe when the
            caller reads nothing from ``db`` afterwards.
        capacity_semaphore: a GLOBAL fail-fast bound on
            concurrent sandbox executions, on top of the per-user advisory
            lock (which only stops one user stacking queries, not N distinct
            users each holding a connection). At capacity the query is
            refused with ``query_at_capacity`` rather than queued.
        max_result_bytes: cap on the result's text-form size, enforced in the
            database (see execute_safe). On by default for both surfaces.

    Returns:
        SandboxResult with query results.

    Raises:
        SandboxError: On validation failure, access denial, timeout, or execution error.
    """
    try:
        # Phase 1: Validate SQL structure
        validated = validate_sql(
            sql,
            extra_blocked_functions=extra_blocked_functions,
            max_values_rows=max_values_rows,
            max_output_columns=max_output_columns,
        )
        real_tables = {
            (schema, name)
            for schema, name in validated.tables
            if schema or name not in validated.cte_names
        }
        if not real_tables:
            raise SandboxError(
                "invalid_query", "Query must reference an accessible dataset"
            )

        # Fan-out cap, checked before the RBAC query so a rejected statement
        # costs no DB round-trip. The message echoes no table names.
        if (
            max_table_repeats is not None
            and validated.max_table_fanout > max_table_repeats
        ):
            logger.info(
                "sandbox.table_fanout_cap",
                sql=sql,
                fanout=validated.max_table_fanout,
                cap=max_table_repeats,
            )
            raise SandboxError(
                "invalid_query",
                "Query references the same table too many times",
            )

        # Global fail-fast capacity bound. `.locked()` then `async with` is
        # atomic (no await between, acquiring a free
        # semaphore doesn't yield), so this is check-then-act only in
        # appearance. Acquired BEFORE phase 2: the RBAC allowlist query is
        # itself pooled DB work, so N concurrent calls from one user could
        # drain the pool before this bound or the advisory lock rejected the
        # excess. SQL validation and the fan-out cap above are CPU-only, so
        # a malformed query is still rejected without consuming a slot.
        if capacity_semaphore is not None and capacity_semaphore.locked():
            raise SandboxError(
                "query_at_capacity",
                "The server is running its maximum number of queries. "
                "Try again in a moment.",
            )

        concurrency_key = str(user.id) if user is not None else "anonymous"
        async with capacity_semaphore or contextlib.nullcontext():
            # Phase 2: Build RBAC allowlist
            allowed_tables = await build_table_allowlist(db, user, queryable_only=True)
            if restrict_tables is not None:
                allowed_tables = allowed_tables & restrict_tables

            # Phase 3: validated.tables already excludes lexically in-scope
            # CTE references, so pass no CTE skip set here — a flat name
            # match would re-admit an out-of-scope name (e.g. pg_user) that
            # a same-named inner CTE happens to define.
            check_table_access(validated.tables, allowed_tables, cte_names=set())

            # Free the request session's pooled connection before the sandbox
            # opens its own, so an in-flight query holds
            # one pool slot, not two. ``close()``, not ``rollback()``:
            # rollback keeps the connection bound to the session, and
            # execute_safe reusing it for its advisory-lock transaction then
            # raises MissingGreenlet under the async pool.
            if release_session:
                await db.close()

            # Phase 4: Execute safely
            return await execute_safe(
                db,
                validated.sql,
                row_limit=row_limit,
                timeout_ms=timeout_ms,
                concurrency_key=concurrency_key,
                require_reader_role=require_reader_role,
                max_result_bytes=max_result_bytes,
                as_written=True,
                approved_tables={name for _schema, name in validated.tables},
            )

    except SandboxError:
        raise

    except RecursionError:
        logger.info("sandbox.nested_too_deeply")
        raise SandboxError("invalid_query", "Query is nested too deeply") from None

    except Exception as exc:  # broad: sandbox boundary, map to SandboxError
        logger.warning(
            "sandbox.unexpected_error",
            sql=sql,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        raise_if_unavailable(exc)
        raise SandboxError("query_failed", "Query failed") from exc
