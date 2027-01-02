"""Bound analysis output in the same transaction that builds it."""

from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.compiled_cache import UNCACHED
from app.platform.analysis_sql import binds_referenced_by


def output_size_error(operation: str, limit: int) -> ValueError:
    advice = (
        "Reduce the buffer distance or run it on a smaller dataset."
        if operation == "buffer"
        else "Run it on a smaller dataset or area."
    )
    return ValueError(
        f"The analysis output exceeded the {limit // 1024**3} GB size limit. {advice}"
    )


async def create_bounded_output(
    session: AsyncSession,
    out_ref: str,
    select_sql: str,
    binds: list[Any],
    *,
    schema: str,
    operation: str,
    limit: int,
) -> None:
    """Stop inserting as soon as the preceding row pushed storage over budget.

    A PostgreSQL CHECK sees the relation including its TOAST table as it grows.
    A wide or highly replicated result can overshoot by one row, regardless of
    estimates or compression. No constraint survives the build transaction.
    """
    params = binds_referenced_by(select_sql, binds)
    await session.execute(
        text(f"CREATE TABLE {out_ref} AS {select_sql} WITH NO DATA").bindparams(
            *params
        ),
        execution_options=UNCACHED,
    )
    # Before indexing, a fresh heap with no external values needs only
    # its small auxiliary forks and the empty TOAST index. Reserve half
    # the budget for those. Use the exact check for small budgets, once
    # the heap reaches that threshold or as soon as a value spills.
    check = f"pg_total_relation_size(tableoid) <= {limit}"
    if limit >= 1024**2:
        toast = await session.scalar(
            text(
                "SELECT c.reltoastrelid FROM pg_class c"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = :schema AND c.oid = to_regclass(:ref)"
            ).bindparams(schema=schema, ref=out_ref)
        )
        if toast:
            check = (
                f"CASE WHEN pg_relation_size({int(toast)}::regclass) = 0"
                f" AND pg_relation_size(tableoid) < {limit // 2}"
                f" THEN true ELSE {check} END"
            )
    await session.execute(
        text(
            f"ALTER TABLE {out_ref} ADD CONSTRAINT analysis_output_budget CHECK ({check})"
        )
    )
    try:
        await session.execute(
            text(f"INSERT INTO {out_ref} {select_sql}").bindparams(*params),  # noqa: S608
            execution_options=UNCACHED,
        )
    except IntegrityError as exc:
        if (
            getattr(exc.orig.__cause__, "constraint_name", None)
            != "analysis_output_budget"
        ):
            raise
        raise output_size_error(operation, limit) from None
    await session.execute(
        text(f"ALTER TABLE {out_ref} DROP CONSTRAINT analysis_output_budget")
    )
