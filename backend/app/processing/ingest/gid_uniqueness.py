"""Whether a view's ``gid`` names one row, and a one-off check of every registered view.

A table's ``gid`` is proven unique by its unique index before registration
accepts it. A view or materialized view has no index to prove it, so one
grouped query looks for a repeat instead, under a statement time limit.
Registration refuses a repeat, and a refresh or this command flags one on the
dataset as ``feature_id_issue``.

Run once, from ``backend/``::

    python -m app.processing.ingest.gid_uniqueness

It checks every dataset whose relation is a view or materialized view, sets
or clears ``feature_id_issue`` on each in a transaction of its own, and prints
what it found.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.feature_ids import FEATURE_IDS_REPEAT, FEATURE_IDS_UNVERIFIED
from app.core.db.sqlstate import sqlstate
from app.processing.ingest.metadata_sql import _qtable

# Long enough for a view of a few million rows; a slower one registers and is
# flagged as not verified rather than holding the request open.
CHECK_TIMEOUT_MS = 10_000

_STATEMENT_TIMEOUT_SQLSTATE = "57014"

_VIEW_KINDS = ("v", "m")


async def _relkind(
    session: AsyncSession, table_name: str, *, schema: str
) -> str | None:
    return await session.scalar(
        text(
            "SELECT relkind::text FROM pg_class WHERE oid = to_regclass("
            "format('%I.%I', CAST(:schema AS text), CAST(:table AS text)))"
        ),
        {"schema": schema, "table": table_name},
    )


async def feature_id_issue(
    session: AsyncSession, table_name: str, *, schema: str
) -> str | None:
    """The ``feature_id_issue`` code for this relation, or None when there is none.

    ``FEATURE_IDS_REPEAT`` when two rows of a view or materialized view share a
    ``gid``, ``FEATURE_IDS_UNVERIFIED`` when the check ran out of time. Tables
    are not checked. Leaves the session's transaction as it found it.
    """
    if await _relkind(session, table_name, schema=schema) not in _VIEW_KINDS:
        return None
    # Rolled back even on success: that also undoes the local time limit,
    # which would otherwise last until the caller's transaction ends.
    savepoint = await session.begin_nested()
    try:
        await session.execute(
            text(
                "SELECT set_config('statement_timeout', CASE WHEN setting::int "
                "BETWEEN 1 AND :ms_int THEN setting ELSE :ms END, true) "
                "FROM pg_settings WHERE name = 'statement_timeout'"
            ),
            {"ms": str(CHECK_TIMEOUT_MS), "ms_int": CHECK_TIMEOUT_MS},
        )
        repeated = (
            await session.execute(
                text(
                    # codeql[py/sql-injection] identifiers validated by _qtable (metadata_sql.py)
                    f"SELECT 1 FROM {_qtable(table_name, schema)} "
                    "GROUP BY gid HAVING count(*) > 1 LIMIT 1"
                )
            )
        ).first() is not None
    except DBAPIError as exc:
        if sqlstate(exc) != _STATEMENT_TIMEOUT_SQLSTATE:
            raise
        return FEATURE_IDS_UNVERIFIED
    finally:
        await savepoint.rollback()
    return FEATURE_IDS_REPEAT if repeated else None


@dataclass
class ViewCheckReport:
    """What :func:`check_registered_views` found, by dataset id."""

    unique: list[str] = field(default_factory=list)
    repeat: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def format(self) -> str:
        lines = [
            f"{len(self.unique)} view(s) with unique feature ids",
            f"{len(self.repeat)} view(s) whose feature ids repeat",
            f"{len(self.unverified)} view(s) too slow to check",
            f"{len(self.failed)} view(s) that could not be read",
        ]
        for label, ids in (
            ("repeat", self.repeat),
            ("not verified", self.unverified),
            ("could not be read", self.failed),
        ):
            lines.extend(f"  {label}: dataset {dataset_id}" for dataset_id in ids)
        return "\n".join(lines)


async def check_registered_views(
    session: AsyncSession, *, schema: str
) -> ViewCheckReport:
    """Set ``feature_id_issue`` on every dataset whose relation in ``schema`` is a view.

    Each dataset is checked and written in a transaction of its own, so one
    view that cannot be read leaves its flag as it was and the rest go on.
    """
    from app.platform.extensions import get_processing_port

    Dataset = get_processing_port().get_dataset_orm_class()
    rows = (
        await session.execute(
            text(
                "SELECT d.id, d.table_name FROM catalog.datasets d "
                "JOIN pg_class c ON c.oid = to_regclass("
                "format('%I.%I', CAST(:schema AS text), d.table_name)) "
                "WHERE c.relkind IN ('v', 'm') ORDER BY d.id"
            ),
            {"schema": schema},
        )
    ).all()
    await session.rollback()
    report = ViewCheckReport()
    for dataset_id, table_name in rows:
        try:
            issue = await feature_id_issue(session, table_name, schema=schema)
            await session.execute(
                update(Dataset)
                .where(Dataset.id == dataset_id)
                .values(feature_id_issue=issue)
            )
            await session.commit()
        except DBAPIError:
            await session.rollback()
            report.failed.append(str(dataset_id))
            continue
        bucket = {
            None: report.unique,
            FEATURE_IDS_REPEAT: report.repeat,
            FEATURE_IDS_UNVERIFIED: report.unverified,
        }[issue]
        bucket.append(str(dataset_id))
    return report


if __name__ == "__main__":
    import argparse
    import asyncio

    argparse.ArgumentParser(
        description=(
            "Check every registered view and materialized view for repeated "
            "feature ids, and flag the datasets that have them."
        )
    ).parse_args()

    async def _run() -> None:
        from app.core.db import async_session
        from app.core.db.tenant_schema import tenant_data_schema

        async with async_session() as session:
            report = await check_registered_views(
                session, schema=tenant_data_schema(None)
            )
        print(report.format())

    asyncio.run(_run())
