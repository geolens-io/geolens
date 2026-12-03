"""Whether a view's ``gid`` names one row each, and a one-off check of every registered view.

A table's ``gid`` is proven NOT NULL and unique by its constraints before
registration accepts it. A view, materialized view or foreign table has none
to prove it, so one grouped query looks for a repeated or missing ``gid``
instead, under a statement time limit. Registration refuses one, and a
refresh or this command flags it on the dataset as ``feature_id_issue``.

Run once, from ``backend/``, in a single-organization deployment::

    python -m app.processing.ingest.gid_uniqueness

It checks every dataset whose relation is one of those kinds, sets or clears
``feature_id_issue`` on each in a transaction of its own, and prints what it
found. A relation it cannot read, or that is gone, keeps its flag, and the
command then exits with status 1.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any

import structlog
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.feature_ids import FEATURE_IDS_REPEAT, FEATURE_IDS_UNVERIFIED
from app.core.db.sqlstate import sqlstate
from app.platform.catalog_locks import CatalogLockConflict, bounded_row_lock
from app.processing.ingest.metadata_sql import _qtable

# Long enough for a view of a few million rows; a slower one registers and is
# flagged as not verified rather than holding the request open.
CHECK_TIMEOUT_MS = 10_000

_STATEMENT_TIMEOUT_SQLSTATE = "57014"

# One dataset row held by another transaction must not stall the whole run.
UPDATE_LOCK_TIMEOUT = "5s"

logger = structlog.get_logger(__name__)

_VIEW_KINDS = ("v", "m", "f")

# Never stored: the relation's kind could not be read, so whatever flag the
# dataset carries is left as it is.
FEATURE_IDS_UNKNOWN = "unknown"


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


async def _scan(
    session: AsyncSession,
    table_name: str,
    *,
    schema: str,
    errors_unverified: bool = False,
) -> tuple[str | None, str | None]:
    """The relation's kind and its ``feature_id_issue`` code, from one lookup.

    A view whose scan times out is unverified, as is one whose scan fails when
    ``errors_unverified``; any other error raises. Everything runs in a
    savepoint that is rolled back even on success, so a failed statement
    leaves the caller's transaction usable and the local time limit ends with it.
    """
    kind = None
    savepoint = await session.begin_nested()
    try:
        kind = await _relkind(session, table_name, schema=schema)
        if kind not in _VIEW_KINDS:
            return kind, None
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
                    "GROUP BY gid HAVING count(*) > 1 OR gid IS NULL LIMIT 1"
                )
            )
        ).first() is not None
    except DBAPIError as exc:
        timed_out = sqlstate(exc) == _STATEMENT_TIMEOUT_SQLSTATE
        if kind not in _VIEW_KINDS or not (timed_out or errors_unverified):
            raise
        if not timed_out:
            logger.warning("feature id check failed", table=table_name, exc_info=True)
        return kind, FEATURE_IDS_UNVERIFIED
    finally:
        await savepoint.rollback()
    return kind, FEATURE_IDS_REPEAT if repeated else None


async def feature_id_issue(
    session: AsyncSession, table_name: str, *, schema: str
) -> str | None:
    """The ``feature_id_issue`` code for this relation, or None when there is none.

    ``FEATURE_IDS_REPEAT`` when two rows of a view, materialized view or
    foreign table share a ``gid`` or a row has none, ``FEATURE_IDS_UNVERIFIED``
    when the check ran out of time. Tables are not checked. Leaves the
    session's transaction as it found it, also when it raises.
    """
    return (await _scan(session, table_name, schema=schema))[1]


async def recheck_feature_id_issue(
    session: AsyncSession, table_name: str, *, schema: str
) -> str | None:
    """:func:`feature_id_issue` for a relation already served, which never raises.

    A view whose scan fails is unverified. ``FEATURE_IDS_UNKNOWN`` when the
    relation's kind could not be read, for :func:`store_feature_id_issue`.
    """
    try:
        return (
            await _scan(session, table_name, schema=schema, errors_unverified=True)
        )[1]
    except DBAPIError:
        logger.warning(
            "feature id check could not read the relation",
            table=table_name,
            exc_info=True,
        )
        return FEATURE_IDS_UNKNOWN


async def store_feature_id_issue(
    session: AsyncSession, dataset: Any, issue: str | None
) -> None:
    """Write ``issue`` to the dataset's row; ``FEATURE_IDS_UNKNOWN`` leaves it as it is.

    An UPDATE, not an attribute set: a flag committed since the dataset was
    loaded is not in memory, so setting the loaded value would write nothing.
    """
    from app.platform.extensions import get_processing_port

    if issue == FEATURE_IDS_UNKNOWN:
        return
    Dataset = get_processing_port().get_dataset_orm_class()
    await session.execute(
        update(Dataset).where(Dataset.id == dataset.id).values(feature_id_issue=issue)
    )


@dataclass
class ViewCheckReport:
    """What :func:`check_registered_views` found, by dataset id."""

    unique: list[str] = field(default_factory=list)
    repeat: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)

    def format(self) -> str:
        lines = [
            f"{len(self.unique)} view(s) with unique feature ids",
            f"{len(self.repeat)} view(s) with a repeated or missing feature id",
            f"{len(self.unverified)} view(s) too slow to check",
            f"{len(self.failed)} view(s) that could not be read",
            f"{len(self.changed)} view(s) republished during the check",
        ]
        for label, ids in (
            ("repeat", self.repeat),
            ("not verified", self.unverified),
            ("could not be read", self.failed),
            ("republished during the check", self.changed),
        ):
            lines.extend(f"  {label}: dataset {dataset_id}" for dataset_id in ids)
        return "\n".join(lines)


async def check_registered_views(
    session: AsyncSession, *, schema: str
) -> ViewCheckReport:
    """Set ``feature_id_issue`` on every dataset whose relation in ``schema`` is a view.

    Each dataset is checked and written in a transaction of its own, so one
    view that cannot be read, that was dropped or changed since the listing,
    or whose dataset row stays locked, leaves its flag as it was and the rest
    go on. A dataset republished between its scan and the write keeps the flag
    the publication gave it.
    """
    from app.platform.extensions import get_processing_port

    Dataset = get_processing_port().get_dataset_orm_class()
    rows = (
        await session.execute(
            text(
                "SELECT d.id, d.table_name FROM catalog.datasets d "
                "JOIN pg_class c ON c.oid = to_regclass("
                "format('%I.%I', CAST(:schema AS text), d.table_name)) "
                "WHERE c.relkind IN ('v', 'm', 'f') ORDER BY d.id"
            ),
            {"schema": schema},
        )
    ).all()
    await session.rollback()
    report = ViewCheckReport()
    for dataset_id, table_name in rows:
        try:
            # Every publication that can change the relation bumps it.
            tiles = await session.scalar(
                select(Dataset.tile_cache_version).where(Dataset.id == dataset_id)
            )
            kind, issue = await _scan(session, table_name, schema=schema)
            if kind not in _VIEW_KINDS:
                await session.rollback()
                report.failed.append(str(dataset_id))
                continue
            written = (
                await bounded_row_lock(
                    session,
                    update(Dataset)
                    .where(
                        Dataset.id == dataset_id,
                        Dataset.table_name == table_name,
                        Dataset.tile_cache_version == tiles,
                    )
                    .values(feature_id_issue=issue)
                    .returning(Dataset.id)
                    .execution_options(synchronize_session=False),
                    message="The dataset row stayed locked.",
                    lock_timeout=UPDATE_LOCK_TIMEOUT,
                )
            ).scalar()
            await session.commit()
            if written is None:
                report.changed.append(str(dataset_id))
                continue
        except (DBAPIError, CatalogLockConflict):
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


def main(argv: list[str] | None = None) -> int:
    """Run the check over the deployment's data schema and print the report."""
    import argparse
    import asyncio

    from app.core.tenancy import is_multi_tenant

    argparse.ArgumentParser(
        description=(
            "Check every registered view, materialized view and foreign table "
            "for repeated or missing feature ids, and flag the datasets that "
            "have them."
        )
    ).parse_args(argv)
    if is_multi_tenant():
        print(
            "This command needs a tenant id in multi-tenant mode, which it "
            "does not support yet.",
            file=sys.stderr,
        )
        return 2

    async def _run() -> ViewCheckReport:
        from app.core.db import async_session
        from app.core.db.tenant_schema import tenant_data_schema

        async with async_session() as session:
            report = await check_registered_views(
                session, schema=tenant_data_schema(None)
            )
        print(report.format())
        return report

    report = asyncio.run(_run())
    return 1 if report.failed or report.changed else 0


if __name__ == "__main__":
    sys.exit(main())
