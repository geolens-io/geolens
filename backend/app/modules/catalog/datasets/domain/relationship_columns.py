"""Detection and reporting of relationship join columns that no longer exist."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, status
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import release_for_wait, side_session
from app.core.db.sqlstate import is_lock_conflict, sqlstate
from app.modules.audit.service import audit_emit_required
from app.modules.catalog.authorization import lock_dataset_rows_for_write
from app.modules.catalog.datasets.domain.models import (
    AttributeMetadata,
    Dataset,
    DatasetRelationship,
    Record,
)
from app.modules.catalog.features.service import feature_table_exists
from app.platform.cache.provider import get_tile_cache
from app.platform.cache.tiles import invalidate_catalog_cache
from app.platform.catalog_locks import (
    REQUEST_LOCK_TIMEOUT,
    CatalogLockConflict,
    bump_tile_cache_version_atomic,
)
from app.platform.extensions import get_catalog_port
from app.platform.retention_column import (
    RETENTION_COLUMN_MISSING,
    retention_cleared_event,
)
from app.platform.tile_columns import followed_tile_columns


# Columns every feature table has but column_info never lists.
_INTERNAL_COLUMNS = frozenset({"gid", "geom", "geom_4326"})


def _lacks_column(dataset: Dataset, column: str) -> bool:
    """True when the dataset's stored schema is known and lacks the column.

    A dataset with no stored schema is not reported missing: nothing says the
    column is gone.
    """
    if dataset.column_info is None or column in _INTERNAL_COLUMNS:
        return False
    return column not in {c["name"] for c in dataset.column_info}


def has_missing_column(
    source: Dataset, target: Dataset, rel: DatasetRelationship
) -> bool:
    """True when a stored schema is known and lacks a join column."""
    return _lacks_column(source, rel.source_column) or _lacks_column(
        target, rel.target_column
    )


def tables_unavailable_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="A related dataset table is temporarily unavailable",
    )


def is_undefined_column(exc: ProgrammingError) -> bool:
    return sqlstate(exc) == "42703"


def join_column_error(
    exc: ProgrammingError, dataset: Dataset, join_column: str
) -> HTTPException | None:
    """409 when an undefined column is the failed query's join column and the
    dataset's stored schema no longer has it.

    Other undefined columns (``gid``, a projected property, the other endpoint's
    column) are not fixed by editing the relationship, so they return ``None``
    and keep the caller's 503. The stored schema, not the localized server
    message, says which column is gone. A retry cannot fix a missing join
    column; the relationship has to be deleted or recreated.
    """
    if sqlstate(exc) != "42703" or not _lacks_column(dataset, join_column):
        return None
    return column_missing_error(join_column)


def column_missing_error(join_column: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "relationship_column_missing",
            "message": f"Relationship column {join_column!r} no longer exists in its dataset",
            "column": join_column,
        },
    )


async def refresh_dropped_join_column(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    table_name: str,
    join_column: str,
    may_repair: Callable[[AsyncSession, uuid.UUID], Awaitable[bool]] | None,
) -> HTTPException | None:
    """Return the permanent error when the live table lacks the join column.

    A column dropped directly in the database stays in ``column_info``, so the
    relationship list keeps reporting it healthy. The column leaves the stored
    list only when ``may_repair`` says the caller may modify the dataset; a
    read alone never writes the catalog. Returns ``None`` when the failure is
    not a dropped join column. A repair whose column carries the dataset's
    retention turns retention off with its audit row, in the same commit.

    The failed statement ended ``session``'s transaction, which is a read
    request's snapshot, so the live check and the repair run as one unit on a
    session of their own; ``may_repair`` is asked on that session.
    """
    if join_column in _INTERNAL_COLUMNS:
        return None
    await release_for_wait(session)
    async with side_session() as own:
        return await _check_and_repair(
            own, dataset_id, table_name, join_column, may_repair
        )


async def _check_and_repair(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    table_name: str,
    join_column: str,
    may_repair: Callable[[AsyncSession, uuid.UUID], Awaitable[bool]] | None,
) -> HTTPException | None:
    # A shared table lock first, as the replacement swap orders its locks: a
    # direct DROP or ALTER waits, so the existence check and the scan see one
    # table.
    lock_sql = (
        f"LOCK TABLE {get_catalog_port().quote_table(table_name)} IN ACCESS SHARE MODE"
    )
    try:
        await session.execute(
            text(f"SET LOCAL lock_timeout = '{REQUEST_LOCK_TIMEOUT}'")
        )
        # codeql[py/sql-injection]
        await session.execute(text(lock_sql))
    except DBAPIError as exc:
        # A missing table or a held lock is the retryable 503; anything else is not ours.
        if not (isinstance(exc, ProgrammingError) or is_lock_conflict(exc)):
            raise
        await session.rollback()
        return None
    if not await feature_table_exists(session, table_name):
        return None
    live = await get_catalog_port().get_column_info(session, table_name)
    if any(c["name"] == join_column for c in live):
        return None
    error = column_missing_error(join_column)
    if may_repair is None or not await may_repair(session, dataset_id):
        return error
    dataset = await session.get(Dataset, dataset_id)
    if dataset is None:
        return error
    try:
        await lock_dataset_rows_for_write(session, dataset)
    except CatalogLockConflict:
        return None
    except HTTPException:
        await session.rollback()
        return error
    # Only the confirmed-missing column leaves the stored list; other drift is
    # left to the paths that reconcile attribute metadata with the schema.
    stored, tile_columns, retention_column, retention_days = (
        await session.execute(
            select(
                Dataset.column_info,
                Dataset.tile_columns,
                Dataset.retention_column,
                Dataset.retention_days,
            ).where(Dataset.id == dataset_id)
        )
    ).one()
    retention_lost = retention_column == join_column
    values, record_values = _without_join_column(
        stored, tile_columns, join_column, retention_lost=retention_lost
    )
    columns_changed = stored is not None and any(
        c["name"] == join_column for c in stored
    )
    if record_values:
        await session.execute(
            update(Record).where(Record.id == dataset.record_id).values(**record_values)
        )
    if values:
        await session.execute(
            update(Dataset).where(Dataset.id == dataset_id).values(**values)
        )
    if columns_changed:
        # Tiles cached under the current version carry the dropped column. The
        # row is already locked above, so the roll adds no lock.
        await bump_tile_cache_version_atomic(
            session, dataset_cls=Dataset, dataset_id=dataset_id
        )
    await session.execute(
        update(AttributeMetadata)
        .where(
            AttributeMetadata.dataset_id == dataset_id,
            AttributeMetadata.field_name == join_column,
            AttributeMetadata.is_current.is_(True),
        )
        .values(is_current=False)
    )
    if retention_lost:
        await audit_emit_required(
            session,
            retention_cleared_event(
                dataset_id,
                column=join_column,
                days=retention_days,
                reason=RETENTION_COLUMN_MISSING,
            ),
        )
    await session.commit()
    await _purge_after_repair(
        table_name, columns_changed=columns_changed, retention_lost=retention_lost
    )
    return error


async def _purge_after_repair(
    table_name: str, *, columns_changed: bool, retention_lost: bool
) -> None:
    """Drop the cached tiles that carry a removed column, and the cached catalog
    responses that carry a cleared retention's record time and editor."""
    if columns_changed and (tile_cache := get_tile_cache()) is not None:
        await tile_cache.invalidate_table(table_name)
    if retention_lost:
        await invalidate_catalog_cache()


def _without_join_column(
    stored: list[dict] | None,
    tile_columns: list[str] | None,
    join_column: str,
    *,
    retention_lost: bool,
) -> tuple[dict, dict]:
    """The dataset and record values that take ``join_column`` off the stored schema.

    With ``retention_lost`` the retention fields and their column stamp are
    cleared together, and the record names no editor.
    """
    values: dict = {}
    record_values: dict = {}
    if stored is not None:
        kept = [c for c in stored if c["name"] != join_column]
        values["column_info"] = kept
        followed = followed_tile_columns(
            tile_columns,
            before=[c["name"] for c in stored],
            after=[c["name"] for c in kept],
        )
        if followed != tile_columns:
            values["tile_columns"] = followed
            record_values["updated_at"] = func.now()
    if retention_lost:
        values.update(
            retention_column=None,
            retention_days=None,
            retention_column_attnum=None,
            retention_column_type=None,
        )
        record_values.update(updated_at=func.now(), updated_by=None)
    return values, record_values
