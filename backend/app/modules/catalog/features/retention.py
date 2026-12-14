"""Delete a feature dataset's rows once they fall out of its retention window.

A dataset with retention keeps the rows whose retention column is no older
than its last ``retention_days`` days; a row where that column is null is
kept. A run deletes older rows in batches of ``BATCH_ROWS`` by ascending gid.
Each batch commits with the feature count lowered by what it deleted, the tile
cache version and data revision rolled, and an audit row recording it, so no
transaction holds a large share of a table's row locks and a committed batch
is current for tiles, exports and the count. The batch also marks the
dataset ``retention_settle_pending``, and the run that deleted then
recomputes the extent and derived geometry type and clears the mark. A run
cut short before that leaves the mark set, and the next run settles every
marked dataset, retention on or off, so the repair survives the setting
being cleared. A timestamp without time zone is read as UTC.

Each delete checks the saved table OID, column number and base type while
holding the table against DDL. A mismatch pauses retention until the owner
or an admin saves the setting again.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import structlog
from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.sqlstate import TABLE_ABSENT, WRONG_OBJECT_TYPE, sqlstate
from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var
from app.core.record_types import capabilities
from app.core.upload_errors import CodedRefusal
from app.modules.audit.service import AuditEvent, audit_emit_required
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.datasets.domain.schemas import DatasetRetention
from app.modules.catalog.datasets.domain.service import get_dataset
from app.modules.catalog.features.idempotency import held_table_oid
from app.modules.catalog.features.service import refresh_dataset_metadata
from app.platform.cache.tiles import invalidate_catalog_cache
from app.platform.catalog_locks import (
    WORKER_LOCK_TIMEOUT,
    CatalogLockConflict,
    bounded_row_lock,
    lock_catalog_rows,
    record_live_data_write,
    worker_lock_budget,
)
from app.platform.extensions import get_catalog_port
from app.platform.retention_column import (
    RETENTION_COLUMN_MISSING,
    RETENTION_COLUMN_NOT_TEMPORAL,
    TEMPORAL_TYPES,
    RetentionColumnIdentity,
    column_identity,
    paused_retention_values,
    retention_cleared_event,
    retention_identity_loss,
    stored_identity,
)
from app.platform.sql_text import quote_ident_for_text

logger = structlog.get_logger(__name__)

BATCH_ROWS = 5000
# Per dataset per run; a larger backlog drains over later runs.
RUN_BATCHES = 20
SETTLE_ATTEMPTS = 3

# The name is spliced into SQL, quoted, so only plain names qualify.
_PLAIN_COLUMN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_GID_FLOOR = -(2**63)

# What would make a delete reach past the rows a batch picked, or skip them,
# or change rows behind the batch's count. tgtype bit 8 is DELETE.
_RELATION_FACTS = text(
    "SELECT c.relkind::text AS kind, "
    "EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhparent = c.oid) AS inherited, "
    "EXISTS (SELECT 1 FROM pg_constraint f WHERE f.contype = 'f' "
    "AND f.confrelid = c.oid) AS referenced, "
    "EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = c.oid "
    "AND NOT t.tgisinternal AND t.tgenabled IN ('O', 'A') "
    "AND t.tgtype & 8 = 8) AS delete_trigger, "
    "EXISTS (SELECT 1 FROM pg_rewrite r WHERE r.ev_class = c.oid "
    "AND r.ev_type = '4') AS delete_rule, "
    # The batch pages on gid, so it must be an integer, a domain's base included.
    "(WITH RECURSIVE base(oid, typtype, typbasetype) AS ("
    "SELECT t.oid, t.typtype, t.typbasetype FROM pg_attribute a "
    "JOIN pg_type t ON t.oid = a.atttypid WHERE a.attrelid = c.oid "
    "AND a.attname = 'gid' AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION ALL SELECT t.oid, t.typtype, t.typbasetype FROM pg_type t "
    "JOIN base b ON t.oid = b.typbasetype WHERE b.typtype = 'd') "
    "SELECT oid::regtype::text FROM base WHERE typtype <> 'd') AS gid_type "
    "FROM pg_class c WHERE c.oid = to_regclass(format("
    "'%I.%I', CAST(:schema AS text), CAST(:table AS text)))"
)


class RetentionRefused(CodedRefusal):
    """A retention setting the dataset cannot take, with a stable ``code``."""


class _BatchStale(Exception):
    """The dataset, its table or its setting changed before the batch's lock."""


@dataclass(frozen=True)
class _Rule:
    table_name: str
    column: str
    days: int
    identity: RetentionColumnIdentity | None
    confirmation_id: uuid.UUID | None


def _rule(dataset) -> _Rule:
    return _Rule(
        dataset.table_name,
        dataset.retention_column,
        dataset.retention_days,
        stored_identity(dataset),
        dataset.retention_confirmation_id,
    )


class _ColumnUnusable(Exception):
    """A mismatch observed for a particular confirmation of a rule."""

    def __init__(self, rule: _Rule, reason: str):
        super().__init__(reason)
        self.rule = rule
        self.reason = reason


@dataclass(frozen=True)
class _Window:
    rule: _Rule
    cutoff: datetime | date


def _has_features(record_type: str | None, geometry_type: str | None) -> bool:
    return capabilities(record_type).feature_table and geometry_type is not None


def is_feature_dataset(dataset: Dataset) -> bool:
    """Whether the dataset has a feature table with geometry, as feature writes need."""
    return _has_features(dataset.record.record_type, dataset.geometry_type)


async def _locked_state(session: AsyncSession, dataset_id: uuid.UUID):
    """The dataset's table, setting and modality, read under its catalog lock."""
    return (
        await session.execute(
            select(
                Dataset.table_name,
                Dataset.retention_column,
                Dataset.retention_days,
                Dataset.retention_table_oid,
                Dataset.retention_column_attnum,
                Dataset.retention_column_type,
                Dataset.retention_confirmation_id,
                Dataset.geometry_type,
                Record.record_type,
            )
            .join(Record, Record.id == Dataset.record_id)
            .where(Dataset.id == dataset_id)
        )
    ).one_or_none()


async def live_identity(
    session: AsyncSession, table_name: str, column: str
) -> RetentionColumnIdentity | None:
    """The identity of ``column`` in the dataset's live table, None when absent."""
    if not _PLAIN_COLUMN.match(column):
        return None
    return await column_identity(
        session,
        schema=tenant_data_schema(current_tenant_var.get()),
        table=table_name,
        column=column,
    )


async def _relation_facts(session: AsyncSession, table_name: str):
    return (
        await session.execute(
            _RELATION_FACTS,
            {
                "schema": tenant_data_schema(current_tenant_var.get()),
                "table": table_name,
            },
        )
    ).one_or_none()


def _unsupported_relation() -> RetentionRefused:
    return RetentionRefused(
        "Retention needs the dataset's data in a plain table; this dataset "
        "reads it from a view, a partitioned table or another relation.",
        code="retention_unsupported_relation",
    )


async def relation_kind_refusal(
    session: AsyncSession, table_name: str
) -> RetentionRefused | None:
    """Refuse a relation that is no plain table, before anything locks it.

    ``LOCK TABLE`` itself fails on a foreign table or a materialized view.
    """
    facts = await _relation_facts(session, table_name)
    return _unsupported_relation() if facts is None or facts.kind != "r" else None


async def unsupported_table(
    session: AsyncSession, table_name: str
) -> RetentionRefused | None:
    """Why retention can't delete from the dataset's live relation, or None.

    Only a plain table with an integer gid qualifies whose deletes remove
    exactly the rows asked for: no inheritance children, no foreign key
    pointing at it, no enabled DELETE trigger of any timing or level and no
    DELETE rule.
    """
    facts = await _relation_facts(session, table_name)
    if facts is None or facts.kind != "r":
        return _unsupported_relation()
    if facts.gid_type not in {"smallint", "integer", "bigint"}:
        return RetentionRefused(
            "Retention pages through a table by its integer gid column, which "
            "this table no longer has.",
            code="retention_gid_unusable",
        )
    if facts.inherited:
        return RetentionRefused(
            "Retention can't run on a table that other tables inherit from.",
            code="retention_has_children",
        )
    if facts.referenced:
        return RetentionRefused(
            "Retention can't run on a table that a foreign key references; "
            "deleting its rows would also change the rows that point at them.",
            code="retention_referenced",
        )
    if facts.delete_trigger:
        return RetentionRefused(
            "Retention can't run on a table with a DELETE trigger, which can "
            "keep rows a delete asks for or change rows behind its count.",
            code="retention_delete_trigger",
        )
    if facts.delete_rule:
        return RetentionRefused(
            "Retention can't run on a table with a DELETE rule.",
            code="retention_delete_rule",
        )
    return None


async def hold_table_for_setting(session: AsyncSession, table_name: str) -> None:
    """Hold the table through preview or save, refusing a missing relation."""
    quoted = get_catalog_port().quote_table(table_name)
    try:
        await bounded_row_lock(
            session,
            # codeql[py/sql-injection] table via quote_table; the mode is a literal
            text(f"LOCK TABLE ONLY {quoted} IN ROW EXCLUSIVE MODE"),
            message="Another operation is changing this dataset's table.",
            reset=False,
        )
    except DBAPIError as exc:
        if sqlstate(exc) not in TABLE_ABSENT | {WRONG_OBJECT_TYPE}:
            raise
        await session.rollback()
        raise _unsupported_relation() from exc


async def refuse_retention_column_change(
    session: AsyncSession, dataset: Dataset, *columns: str
) -> None:
    """Refuse a column change that touches the name the dataset's retention reads.

    ``columns`` are every name the change touches: the column changed, and for
    a rename or an add, the name it gives. Call it after the column's ALTER:
    that lock waits out a save holding the table and blocks a later one until
    commit, so the setting read here stays current until the change commits.
    """
    stored = await session.scalar(
        select(Dataset.retention_column).where(Dataset.id == dataset.id)
    )
    if stored is not None and stored in columns:
        raise RetentionRefused(
            f"Retention deletes rows by column {stored!r}. Turn retention off "
            "or move it to another column before changing that column or "
            "giving another column its name.",
            code="retention_column_in_use",
            values={"column": stored},
        )


def cutoff_for(now: datetime, days: int, type_name: str) -> datetime | date:
    """The value a row's column must be older than to be deleted."""
    instant = now.astimezone(timezone.utc) - timedelta(days=days)
    if type_name == "date":
        return instant.date()
    if type_name == "timestamp without time zone":
        return instant.replace(tzinfo=None)
    return instant


async def check_retention(
    session: AsyncSession, dataset: Dataset, retention: DatasetRetention
) -> tuple[datetime | date, RetentionColumnIdentity]:
    """Refuse a setting the dataset can't take.

    Returns its cutoff as of now and the identity of the column it names,
    for the save to stamp the setting with.
    """
    if not is_feature_dataset(dataset):
        raise RetentionRefused(
            "Retention applies only to datasets with features.",
            code="retention_not_feature_dataset",
        )
    refusal = await unsupported_table(session, dataset.table_name)
    if refusal is not None:
        raise refusal
    identity = await live_identity(session, dataset.table_name, retention.column)
    if identity is None:
        raise RetentionRefused(
            f"Column {retention.column!r} does not exist.",
            code=RETENTION_COLUMN_MISSING,
            values={"column": retention.column},
        )
    type_name = identity.type_name
    if type_name not in TEMPORAL_TYPES:
        raise RetentionRefused(
            f"Column {retention.column!r} is {type_name}; retention needs a "
            "date or timestamp column.",
            code=RETENTION_COLUMN_NOT_TEMPORAL,
            values={"column": retention.column},
        )
    return cutoff_for(datetime.now(timezone.utc), retention.days, type_name), identity


async def count_rows_past(
    session: AsyncSession, table_name: str, column: str, cutoff: datetime | date
) -> int:
    """Rows whose ``column`` is older than ``cutoff``. The caller checked ``column``."""
    quoted = get_catalog_port().quote_table(table_name)
    sql = f"SELECT count(*) FROM ONLY {quoted} WHERE {quote_ident_for_text(column)} < :cutoff"
    # codeql[py/sql-injection] column matched _PLAIN_COLUMN, exists in the table and is quoted by quote_ident_for_text; table via quote_table; cutoff is bound
    return await session.scalar(text(sql), {"cutoff": cutoff})


async def _window(
    session: AsyncSession, dataset_id: uuid.UUID, now: datetime
) -> tuple[Dataset, _Window] | None:
    """The dataset and its retention as stored now, or None when nothing is due.

    Raises ``_ColumnUnusable`` when the table has no date or timestamp column
    by the stored name, or the column there is not the one the setting was
    stamped on.
    """
    dataset = await get_dataset(session, dataset_id)
    if dataset is None or dataset.retention_column is None:
        return None
    if dataset.retention_days is None or not is_feature_dataset(dataset):
        return None
    rule = _rule(dataset)
    identity = await live_identity(session, rule.table_name, rule.column)
    loss = retention_identity_loss(rule.identity, identity)
    if loss is not None or identity is None:
        facts = await _relation_facts(session, rule.table_name)
        if facts is None and identity is None:
            # An absent table may simply be offline. A missing column on a
            # present table is evidence that the binding was lost.
            return None
        if facts is not None and facts.kind != "r":
            loss = "retention_table_replaced"
        logger.warning(
            "dataset_retention_column_unusable",
            dataset_id=str(dataset_id),
            column=rule.column,
            column_type=None if identity is None else identity.type_name,
            reason=loss,
        )
        raise _ColumnUnusable(rule, loss or RETENTION_COLUMN_MISSING)
    return dataset, _Window(rule, cutoff_for(now, rule.days, identity.type_name))


async def _hold_live_window(session: AsyncSession, window: _Window) -> None:
    """Recheck the identity and delete restrictions under a lock that blocks DDL."""
    rule = window.rule
    facts = await _relation_facts(session, rule.table_name)
    if facts is None:
        raise _BatchStale("table_or_column_changed")
    if facts.kind != "r":
        raise _ColumnUnusable(rule, "retention_table_replaced")
    quoted = get_catalog_port().quote_table(rule.table_name)
    try:
        async with worker_lock_budget(session):
            # codeql[py/sql-injection] table via quote_table; the mode is a literal
            await session.execute(text(f"LOCK TABLE {quoted} IN ROW EXCLUSIVE MODE"))
    except DBAPIError as exc:
        if sqlstate(exc) in TABLE_ABSENT:
            raise _BatchStale("table_or_column_changed") from exc
        if sqlstate(exc) != WRONG_OBJECT_TYPE:
            raise
        raise _ColumnUnusable(rule, "retention_table_replaced") from exc
    identity = await live_identity(session, rule.table_name, rule.column)
    loss = retention_identity_loss(rule.identity, identity)
    if loss is not None:
        raise _ColumnUnusable(rule, loss)
    if await unsupported_table(session, rule.table_name) is not None:
        raise _BatchStale("table_or_column_changed")


async def _delete_batch(
    session: AsyncSession, window: _Window, after: int, limit: int
) -> list[int]:
    quoted = get_catalog_port().quote_table(window.rule.table_name)
    column = quote_ident_for_text(window.rule.column)
    # MATERIALIZED picks the batch once; an IN subquery a nested loop rescans
    # would lock and delete a fresh batch per outer row. The delete matches the
    # locked rows themselves by ctid, since a registered table can hold one gid
    # twice; locked rows cannot move before the delete. ONLY keeps an
    # inheritance child attached mid-batch out of it.
    sql = (
        f"WITH batch AS MATERIALIZED (SELECT ctid FROM ONLY {quoted} "
        f"WHERE {column} < :cutoff "
        "AND (gid >= CAST(:after AS bigint) OR gid IS NULL) "
        "ORDER BY gid NULLS FIRST LIMIT :limit FOR UPDATE SKIP LOCKED) "
        f"DELETE FROM ONLY {quoted} WHERE ctid IN "
        f"(SELECT ctid FROM batch) AND {column} < :cutoff RETURNING gid"
    )
    params = {"cutoff": window.cutoff, "after": after, "limit": limit}
    async with worker_lock_budget(session):
        # codeql[py/sql-injection] column matched _PLAIN_COLUMN, exists in the table and is quoted by quote_ident_for_text; table via quote_table; values are bound
        result = await session.execute(text(sql), params)
    # One gid per deleted row, repeats and NULLs included. The caller pages
    # from the largest gid inclusively, so expired rows sharing it are picked
    # up next batch; rows without a gid come first in every batch.
    return list(result.scalars())


async def _record_batch(
    session: AsyncSession, dataset: Dataset, window: _Window, deleted: int
) -> None:
    """Settle a batch's deletion in its own transaction, after the table work.

    The catalog rows are taken after the delete, the order every feature
    write uses, and the count moves by what was deleted rather than by a
    recount of the table. Raises ``_BatchStale``, for the caller to roll the
    delete back, when the dataset is gone, no longer names the table and
    setting the delete used, or no longer has features.
    """
    await lock_catalog_rows(
        session,
        dataset_cls=Dataset,
        record_cls=Record,
        dataset_id=dataset.id,
        record_id=dataset.record_id,
        lock_timeout=WORKER_LOCK_TIMEOUT,
    )
    stored = await _locked_state(session, dataset.id)
    if (
        stored is None
        or _rule(stored) != window.rule
        or not _has_features(stored.record_type, stored.geometry_type)
    ):
        raise _BatchStale
    await session.execute(
        update(Dataset)
        .where(Dataset.id == dataset.id)
        .values(
            feature_count=case(
                (Dataset.feature_count.is_(None), None),
                else_=func.greatest(Dataset.feature_count - deleted, 0),
            ),
            retention_settle_pending=True,
        )
        .execution_options(synchronize_session=False)
    )
    # The record carries the dataset's modification time, which a batch that
    # changes no record column would otherwise leave behind; its trigger
    # supplies a monotonic wall time. No user made this edit.
    await session.execute(
        update(Record)
        .where(Record.id == dataset.record_id)
        .values(updated_at=func.now(), updated_by=None)
        .execution_options(synchronize_session=False)
    )
    if await record_live_data_write(session, dataset) is None:
        raise _BatchStale
    await audit_emit_required(
        session,
        AuditEvent(
            user_id=None,
            action="dataset.retention_prune",
            resource_type="dataset",
            resource_id=dataset.id,
            details={
                "deleted": deleted,
                "column": window.rule.column,
                "retention_days": window.rule.days,
                "cutoff": window.cutoff.isoformat(),
            },
        ),
    )


async def _settle(dataset_id: uuid.UUID) -> None:
    """Recompute count, extent and derived geometry type, and clear the mark.

    The table is held first, then the catalog rows, the order column DDL,
    deletion and replacement take them, so settlement waits on a held table
    without holding the pair. A batch committing meanwhile either finishes
    before the recount, which then sees it, or waits for the rows and marks
    the dataset again. A dataset replaced by one without features has no
    spatial metadata to recompute, so only the mark is cleared.
    """
    from app.core.db import async_session

    for attempt in range(SETTLE_ATTEMPTS):
        async with async_session() as session:
            dataset = await get_dataset(session, dataset_id)
            if dataset is None:
                return
            try:
                async with worker_lock_budget(session):
                    await held_table_oid(session, dataset.table_name)
                await lock_catalog_rows(
                    session,
                    dataset_cls=Dataset,
                    record_cls=Record,
                    dataset_id=dataset.id,
                    record_id=dataset.record_id,
                    lock_timeout=WORKER_LOCK_TIMEOUT,
                )
                stored = await _locked_state(session, dataset_id)
                if stored is not None and _has_features(
                    stored.record_type, stored.geometry_type
                ):
                    await refresh_dataset_metadata(session, dataset)
            except CatalogLockConflict:
                if attempt + 1 == SETTLE_ATTEMPTS:
                    raise
                continue
            await session.execute(
                update(Dataset)
                .where(Dataset.id == dataset_id)
                .values(retention_settle_pending=False)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return


async def _loss_under_lock(
    session: AsyncSession,
    rule: _Rule,
    facts,
    observed: _ColumnUnusable | None,
) -> str | None:
    # A type can change back without changing the OID or attnum. A save of
    # even the identical rule gets a fresh confirmation and supersedes the loss.
    if observed is not None and observed.rule == rule:
        return observed.reason
    current = await _relation_facts(session, rule.table_name)
    if current is None:
        return None
    if current.kind != "r":
        return "retention_table_replaced"
    if facts is None or facts.kind != "r":
        # A table returned while we waited. Retry with its lock next run.
        return None
    return retention_identity_loss(
        rule.identity,
        await live_identity(session, rule.table_name, rule.column),
    )


async def _turn_off_lost_retention(
    dataset_id: uuid.UUID,
    observed: _ColumnUnusable | None = None,
) -> str | None:
    """Pause a lost setting and audit it in the same transaction.

    Hold the data table before the catalog rows. Apply the observed loss
    only to the same confirmation and judge a newer setting afresh.
    """
    from app.core.db import async_session

    async with async_session() as session:
        dataset = await get_dataset(session, dataset_id)
        if dataset is None or dataset.retention_column is None:
            return None
        table_name = dataset.table_name
        facts = await _relation_facts(session, table_name)
        if facts is None and observed is None:
            return None
        # Never read through a replacement view or a foreign table to pause a rule.
        if facts is not None and facts.kind == "r":
            async with worker_lock_budget(session):
                await held_table_oid(session, table_name)
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=WORKER_LOCK_TIMEOUT,
        )
        stored = await _locked_state(session, dataset_id)
        if (
            stored is None
            or stored.table_name != table_name
            or stored.retention_column is None
            or not _has_features(stored.record_type, stored.geometry_type)
        ):
            return None
        reason = await _loss_under_lock(session, _rule(stored), facts, observed)
        if reason is None:
            return None
        await session.execute(
            update(Dataset)
            .where(Dataset.id == dataset_id)
            .values(
                **paused_retention_values(
                    stored.retention_column, stored.retention_days
                )
            )
            .execution_options(synchronize_session=False)
        )
        # The record carries the dataset's modification time, as a retention
        # save advances it. No user made this edit.
        await session.execute(
            update(Record)
            .where(Record.id == dataset.record_id)
            .values(updated_at=func.now(), updated_by=None)
            .execution_options(synchronize_session=False)
        )
        lost = {
            "column": stored.retention_column,
            "days": stored.retention_days,
            "reason": reason,
        }
        await audit_emit_required(session, retention_cleared_event(dataset_id, **lost))
        await session.commit()
    logger.warning("dataset_retention_turned_off", dataset_id=str(dataset_id), **lost)
    await invalidate_catalog_cache()
    return reason


async def prune_dataset(
    dataset_id: uuid.UUID,
    *,
    now: datetime,
    batch_rows: int = BATCH_ROWS,
    max_batches: int = RUN_BATCHES,
    settle_pending: bool = False,
) -> int:
    """Delete up to ``max_batches`` batches of the dataset's expired rows.

    Each batch re-reads the setting, so turning retention off stops a run
    after the batch in flight, and a batch whose dataset or setting changed
    before its lock deletes nothing and ends the dataset's run. Rows another
    transaction holds are skipped until a later run. A retention column the
    table no longer has as the stamped date or timestamp column ends the run
    and pauses retention in its own transaction after the batch ends. A
    turn-off that fails is logged and left for the next run. The dataset is
    settled when this run deleted rows or ``settle_pending`` says an earlier
    one did not settle. Returns the number deleted.
    """
    from app.core.db import async_session

    deleted = 0
    after = _GID_FLOOR
    try:
        for _ in range(max_batches):
            try:
                async with async_session() as session:
                    due = await _window(session, dataset_id, now)
                    if due is None:
                        break
                    dataset, window = due
                    await _hold_live_window(session, window)
                    gids = await _delete_batch(session, window, after, batch_rows)
                    if gids:
                        await _record_batch(session, dataset, window, len(gids))
                    await session.commit()
            except _ColumnUnusable as observed:
                try:
                    await _turn_off_lost_retention(dataset_id, observed)
                except Exception:  # broad: the batches already committed still count
                    logger.warning(
                        "dataset_retention_failed",
                        dataset_id=str(dataset_id),
                        deleted=deleted,
                        exc_info=True,
                    )
                break
            except _BatchStale as stale:
                logger.warning(
                    "dataset_retention_batch_rolled_back",
                    dataset_id=str(dataset_id),
                    reason=str(stale) or "dataset_or_setting_changed",
                )
                break
            if gids:
                deleted += len(gids)
                after = max((gid for gid in gids if gid is not None), default=after)
            if len(gids) < batch_rows:
                break
    finally:
        # Also after a failed batch, for the batches already committed.
        if deleted or settle_pending:
            await _settle(dataset_id)
    return deleted


async def prune_expired_rows(
    *,
    now: datetime | None = None,
    batch_rows: int = BATCH_ROWS,
    max_batches: int = RUN_BATCHES,
) -> dict[uuid.UUID, int]:
    """Run retention for every dataset in the current tenant scope that has it.

    A dataset whose retention was cleared after an unsettled batch is only
    settled. Returns the number of rows deleted per dataset that lost any.
    """
    from app.core.db import async_session

    now = now or datetime.now(timezone.utc)
    async with async_session() as session:
        due = (
            await session.execute(
                select(Dataset.id, Dataset.retention_settle_pending)
                .where(
                    or_(
                        Dataset.retention_days.is_not(None),
                        Dataset.retention_settle_pending,
                    )
                )
                .order_by(Dataset.id)
            )
        ).all()
    pruned: dict[uuid.UUID, int] = {}
    # A raised run may have committed a batch first; a settle-only run changes
    # the extent and count without deleting anything.
    may_have_changed = False
    for dataset_id, settle_pending in due:
        may_have_changed = may_have_changed or settle_pending
        try:
            deleted = await prune_dataset(
                dataset_id,
                now=now,
                batch_rows=batch_rows,
                max_batches=max_batches,
                settle_pending=settle_pending,
            )
        except Exception:  # broad: one dataset's failure must not stop the rest
            logger.warning(
                "dataset_retention_failed", dataset_id=str(dataset_id), exc_info=True
            )
            may_have_changed = True
            continue
        if deleted:
            pruned[dataset_id] = deleted
    if pruned or may_have_changed:
        await invalidate_catalog_cache()
    if pruned:
        logger.info(
            "dataset_retention_run",
            datasets=len(pruned),
            deleted=sum(pruned.values()),
        )
    return pruned
