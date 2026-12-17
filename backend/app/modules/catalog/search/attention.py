"""The catalog's "Needs attention" filter and the reasons each result is listed.

A dataset needs attention when its caller may edit it and its source is
missing or inaccessible, overdue for a refresh, or its latest refresh run
ended failed or blocked. The filter only narrows a statement that already
carries the caller's visibility filter.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.catalog.authorization import dataset_write_clause
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.datasets.domain.source_freshness import (
    OVERDUE,
    source_freshness_sql,
)
from app.modules.catalog.search.schemas import AttentionReason
from app.platform.refresh.models import DatasetRefreshRun

_HEALTH_REASONS: dict[str, AttentionReason] = {
    "missing": "source_missing",
    "inaccessible": "source_inaccessible",
}
_RUN_REASONS: dict[str, AttentionReason] = {
    "failed": "refresh_failed",
    "blocked": "refresh_blocked",
}


def _latest_run_status() -> ColumnElement[str | None]:
    """The status of the dataset's newest refresh run, per row of ``Dataset``.

    Ordered like the refresh history, so "latest" means the run the Source
    panel shows first. The limit lets the planner read one row from the
    ``(dataset_id, started_at)`` index per dataset.
    """
    return (
        select(DatasetRefreshRun.status)
        .where(DatasetRefreshRun.dataset_id == Dataset.id)
        .order_by(DatasetRefreshRun.started_at.desc(), DatasetRefreshRun.id.desc())
        .limit(1)
        .correlate(Dataset)
        .scalar_subquery()
    )


def _source_freshness() -> ColumnElement[str]:
    return source_freshness_sql(
        Dataset.last_refreshed_at,
        Record.update_frequency,
        Dataset.source_format,
        Record.record_type,
        func.now(),
    )


def needs_attention_clause(
    user: Identity | None, user_roles: set[str]
) -> ColumnElement[bool]:
    """Datasets the caller may edit that have at least one reason listed.

    For a statement over ``Dataset`` joined to ``Record`` that already carries
    the caller's visibility filter.
    """
    return and_(
        dataset_write_clause(user, user_roles, Record),
        or_(
            Dataset.source_health.in_(tuple(_HEALTH_REASONS)),
            _source_freshness() == OVERDUE,
            _latest_run_status().in_(tuple(_RUN_REASONS)),
        ),
    )


async def attach_attention_reasons(
    session: AsyncSession, datasets: Sequence[Dataset]
) -> None:
    """Set ``_attention_reasons`` on each dataset for the record serializer.

    One query for the page, using the same expressions as the filter, so a
    listed dataset always names the reason it was listed.
    """
    if not datasets:
        return
    rows = await session.execute(
        select(
            Dataset.id,
            Dataset.source_health,
            _source_freshness(),
            _latest_run_status(),
        )
        .join(Record, Dataset.record_id == Record.id)
        .where(Dataset.id.in_([dataset.id for dataset in datasets]))
    )
    reasons_by_id: dict[uuid.UUID, list[AttentionReason]] = {}
    for dataset_id, health, freshness, run_status in rows:
        reasons: list[AttentionReason] = []
        if health in _HEALTH_REASONS:
            reasons.append(_HEALTH_REASONS[health])
        if freshness == OVERDUE:
            reasons.append("source_overdue")
        if run_status in _RUN_REASONS:
            reasons.append(_RUN_REASONS[run_status])
        reasons_by_id[dataset_id] = reasons
    for dataset in datasets:
        setattr(dataset, "_attention_reasons", reasons_by_id.get(dataset.id, []))
