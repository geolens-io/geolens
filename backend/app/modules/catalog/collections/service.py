"""Collection service layer: CRUD, dataset membership, visibility-aware
reads, and per-collection stats.

Write functions flush but never commit; callers own the commit boundary
so multiple calls can batch into one transaction.
"""

import time
import uuid
from collections.abc import Iterable
from typing import Any

import structlog

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.geo import rollup_bbox, rollup_bbox_columns
from app.core.identity import Identity
from app.core.temporal import rollup_temporal_columns
from app.core.text import escape_ilike
from app.modules.catalog.authorization import (
    apply_visibility_filter,
    get_user_roles,
    visible_extent_column,
)
from app.modules.catalog.collections.models import (
    COLLECTION_UPDATED_AT_ON_WRITE,
    Collection,
    CollectionDataset,
)
from app.modules.catalog.datasets.domain.models import Dataset, DatasetGrant, Record
from app.modules.catalog.write_recheck import admit_writer, recheck_admitted_writer
from app.platform.catalog_locks import bounded_row_lock


logger = structlog.stdlib.get_logger(__name__)

_UNSET = object()
_COLLECTION_BUSY = "Another change to this collection is in progress. Retry shortly."
# How long all the stamps after one delete request may wait, together: the
# request answers after them.
_MEMBER_DELETE_STAMP_BUDGET_S = 2.0


async def create_collection(
    session: AsyncSession,
    name: str,
    description: str | None,
    created_by: uuid.UUID,
) -> Collection:
    """Create a collection. Does NOT commit."""
    collection = Collection(
        name=name,
        description=description,
        created_by=created_by,
    )
    session.add(collection)
    await session.flush()
    return collection


async def update_collection(
    session: AsyncSession,
    collection_id: uuid.UUID,
    *,
    name: str | None = None,
    description: str | None | object = _UNSET,
) -> Collection:
    """Update supplied fields. An explicit null clears the description.

    Caller owns the commit boundary so the update batches with the audit-log
    write in the same transaction.
    """
    result = await session.execute(
        select(Collection)
        .where(Collection.id == collection_id)
        .execution_options(populate_existing=True)
    )
    collection = result.scalar_one_or_none()
    if collection is None:
        raise ValueError(f"Collection {collection_id} not found")

    if name is not None:
        collection.name = name
    if description is not _UNSET:
        collection.description = description

    await session.flush()
    return collection


async def delete_collection(
    session: AsyncSession,
    collection_id: uuid.UUID,
) -> str:
    """Delete collection by ID. CASCADE handles collection_datasets.

    Raise ValueError if not found. Return collection name for audit.
    Does NOT commit.
    """
    result = await session.execute(
        select(Collection).where(Collection.id == collection_id)
    )
    collection = result.scalar_one_or_none()
    if collection is None:
        raise ValueError(f"Collection {collection_id} not found")

    name = collection.name
    await session.delete(collection)
    return name


async def get_collection(
    session: AsyncSession,
    collection_id: uuid.UUID,
) -> Collection | None:
    """Fetch single collection by ID."""
    result = await session.execute(
        select(Collection).where(Collection.id == collection_id)
    )
    return result.scalar_one_or_none()


COLLECTION_WRITE_DENIED = (
    "Only the collection owner or an admin may modify this collection."
)


async def check_collection_ownership(
    session: AsyncSession,
    collection: Collection,
    user: Identity,
) -> None:
    """Verify the user owns the collection or is admin. Raises 403 otherwise.

    Only mutation (rename/delete/membership) is gated; reads stay open.
    Collections with no recorded owner (``created_by`` is NULL) are admin-only.
    ``lock_collection_for_write`` checks the caller again.
    """
    owner = collection.created_by is not None and collection.created_by == user.id
    if not owner and "admin" not in await get_user_roles(session, user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=COLLECTION_WRITE_DENIED
        )
    admit_writer(session, ("collection", collection.id), user)


async def lock_collection_for_write(
    session: AsyncSession, collection_id: uuid.UUID
) -> None:
    """Take the collection row before its membership rows, held through the
    caller's commit, and re-check the writer ``check_collection_ownership``
    admitted.

    Only the wait is bounded; one that outlasts the bound answers 409. The
    lock leaves the row's key shareable, so membership inserts still pass
    their foreign-key check.
    """
    await bounded_row_lock(
        session,
        select(Collection.id)
        .where(Collection.id == collection_id)
        .with_for_update(key_share=True),
        message=_COLLECTION_BUSY,
        detail=_COLLECTION_BUSY,
    )

    async def enforce(user: Identity, row: Any) -> None:
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found"
            )
        owner = row.created_by is not None and row.created_by == user.id
        if not owner and "admin" not in row.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=COLLECTION_WRITE_DENIED
            )

    await recheck_admitted_writer(
        session,
        ("collection", collection_id),
        (Collection.created_by,),
        Collection.id == collection_id,
        enforce,
    )


async def lock_datasets_for_membership(
    session: AsyncSession, dataset_ids: list[uuid.UUID]
) -> None:
    """Take ``KEY SHARE`` on the datasets a membership insert will reference,
    in id order, before ``lock_collection_for_write``.

    The insert's foreign-key check takes the same lock later. A manifest
    publish holds its dataset row and then locks the collection, so a writer
    that locked the collection first and then waited on the dataset would
    close a deadlock. Only the wait is bounded; one that outlasts the bound
    answers 409. A dataset deleted while the lock waited answers the 404 the
    access check gives, with the transaction rolled back.
    """
    locked = await bounded_row_lock(
        session,
        select(Dataset.id)
        .where(Dataset.id.in_(dataset_ids))
        .order_by(Dataset.id)
        .with_for_update(read=True, key_share=True),
        message=_COLLECTION_BUSY,
        detail=_COLLECTION_BUSY,
    )
    if set(locked.scalars()) != set(dataset_ids):
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
        )


async def list_collections(
    session: AsyncSession,
    skip: int = 0,
    limit: int = 50,
    *,
    search: str | None = None,
    sort_by: str = "created_at",
    sort_dir: str = "desc",
) -> tuple[list[Collection], int]:
    """Return a stable page and the total number of matching collections."""
    stmt = select(Collection)
    if search:
        stmt = stmt.where(
            Collection.name.ilike(f"%{escape_ilike(search)}%", escape="\\")
        )
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    column = {
        "created_at": Collection.created_at,
        "updated_at": Collection.updated_at,
        "name": func.lower(Collection.name),
    }[sort_by]
    order = (
        (column, Collection.id)
        if sort_dir == "asc"
        else (column.desc(), Collection.id.desc())
    )
    rows = await session.scalars(stmt.order_by(*order).offset(skip).limit(limit))
    return list(rows), total


async def add_datasets_to_collection(
    session: AsyncSession,
    collection_id: uuid.UUID,
    dataset_ids: list[uuid.UUID],
    added_by: uuid.UUID,
) -> int:
    """Insert CollectionDataset rows. Skip duplicates. Return count of newly added.

    Raise ValueError if collection not found. Does NOT commit.
    """
    collection = await get_collection(session, collection_id)
    if collection is None:
        raise ValueError(f"Collection {collection_id} not found")

    existing_result = await session.execute(
        select(CollectionDataset.dataset_id).where(
            CollectionDataset.collection_id == collection_id,
            CollectionDataset.dataset_id.in_(dataset_ids),
        )
    )
    existing_ids = {row[0] for row in existing_result.all()}

    # Dedupe request ids or a repeated pair violates the composite PK -> 500.
    new_ids = [did for did in dict.fromkeys(dataset_ids) if did not in existing_ids]
    for dataset_id in new_ids:
        session.add(
            CollectionDataset(
                collection_id=collection_id,
                dataset_id=dataset_id,
                added_by=added_by,
            )
        )
    added_count = len(new_ids)

    if added_count > 0:
        await session.flush()
        await _stamp_member_list_change(session, [collection_id])

    return added_count


async def remove_dataset_from_collection(
    session: AsyncSession,
    collection_id: uuid.UUID,
    dataset_id: uuid.UUID,
) -> bool:
    """Delete the CollectionDataset row. Return True if deleted, False if not found.

    Does NOT commit.
    """
    result = await session.execute(
        delete(CollectionDataset).where(
            CollectionDataset.collection_id == collection_id,
            CollectionDataset.dataset_id == dataset_id,
        )
    )
    if result.rowcount == 0:
        return False
    await _stamp_member_list_change(session, [collection_id])
    return True


async def get_dataset_collection_ids(
    session: AsyncSession, dataset_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """The ids of the collections a dataset is in, read without locking them."""
    result = await session.scalars(
        select(CollectionDataset.collection_id)
        .where(CollectionDataset.dataset_id == dataset_id)
        .order_by(CollectionDataset.collection_id)
    )
    return tuple(result)


async def stamp_collections_after_member_delete(
    session: AsyncSession, collection_ids: Iterable[uuid.UUID]
) -> int:
    """Move ``updated_at`` on the collections a deleted dataset was in, once
    the delete has committed, and return how many were stamped.

    Best effort: each collection is stamped and committed in a transaction of
    its own, so none holds two collection rows, and all of them share one
    wait budget; once it is spent, a collection that is held is skipped at
    once. A wait that outlasts the budget, or any other failure, is logged
    and that collection keeps its time. Call it last: a failure rolls the
    session back, which expires its instances.
    """
    deadline = time.monotonic() + _MEMBER_DELETE_STAMP_BUDGET_S
    stamped = 0
    for collection_id in collection_ids:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        try:
            await bounded_row_lock(
                session,
                update(Collection)
                .where(Collection.id == collection_id)
                .values(updated_at=COLLECTION_UPDATED_AT_ON_WRITE),
                message=_COLLECTION_BUSY,
                lock_timeout=f"{remaining_ms}ms",
                reset=False,
            )
            await session.commit()
            stamped += 1
        except Exception:  # broad: the delete has committed; a missed stamp only leaves an older update time
            await session.rollback()
            logger.warning(
                "collection_member_delete_stamp_skipped",
                collection_id=str(collection_id),
                exc_info=True,
            )
    return stamped


async def _stamp_member_list_change(
    session: AsyncSession, collection_ids: list[uuid.UUID]
) -> None:
    """Move ``updated_at`` on collections whose member list changed, with
    their rows already held by this transaction."""
    await session.execute(
        update(Collection)
        .where(Collection.id.in_(collection_ids))
        .values(updated_at=COLLECTION_UPDATED_AT_ON_WRITE)
    )


async def get_collection_datasets(
    session: AsyncSession,
    collection_id: uuid.UUID,
    user: Identity | None,
    user_roles: set[str],
    skip: int = 0,
    limit: int = 50,
) -> tuple[list[Dataset], int]:
    """Fetch datasets in a collection with RBAC visibility filtering.

    Returns (datasets, total). Ordered by sort_order then added_at.
    """
    base_stmt = (
        select(Dataset)
        .join(CollectionDataset, CollectionDataset.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(CollectionDataset.collection_id == collection_id)
    )
    filtered_stmt = apply_visibility_filter(
        base_stmt, user, user_roles, Record, DatasetGrant
    )

    count_stmt = select(func.count()).select_from(filtered_stmt.subquery())
    total_result = await session.execute(count_stmt)
    total = total_result.scalar_one()

    # sort_order and added_at both default/tie within a batch
    # INSERT, so OFFSET/LIMIT paging needs a third column; dataset_id is
    # unique per collection's rows.
    paginated_stmt = (
        filtered_stmt.options(joinedload(Dataset.record))
        .order_by(
            CollectionDataset.sort_order,
            CollectionDataset.added_at,
            CollectionDataset.dataset_id,
        )
        .offset(skip)
        .limit(limit)
    )
    result = await session.execute(paginated_stmt)
    datasets = list(result.scalars().all())

    return datasets, total


async def get_dataset_collections(
    session: AsyncSession,
    dataset_id: uuid.UUID,
) -> list[Collection]:
    """Reverse lookup -- which collections contain this dataset?

    No RBAC needed on collections themselves (organizational, not access-controlled).
    """
    stmt = (
        select(Collection)
        .join(CollectionDataset, CollectionDataset.collection_id == Collection.id)
        .where(CollectionDataset.dataset_id == dataset_id)
        .order_by(Collection.name, Collection.id)
        .limit(50)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def batch_collection_extents(
    session: AsyncSession,
    collection_ids: list[uuid.UUID],
    user: Identity | None,
    user_roles: set[str],
) -> dict[uuid.UUID, dict]:
    """Compute aggregated spatial and temporal extents for multiple collections in one query.

    Returns {collection_id: {"extent_bbox": [...] | None, "temporal_start": ..., "temporal_end": ...}}.
    Collections with zero visible datasets will not appear in the result dict.
    """
    if not collection_ids:
        return {}

    # Bbox aggregated in two longitude domains so a collection
    # spanning the antimeridian keeps the narrower range instead of folding
    # to a global bbox.
    stmt = (
        select(
            CollectionDataset.collection_id,
            *rollup_bbox_columns(visible_extent_column(user, user_roles)),
            *rollup_temporal_columns(Record.temporal_start, Record.temporal_end),
        )
        .select_from(Dataset)
        .join(CollectionDataset, CollectionDataset.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(CollectionDataset.collection_id.in_(collection_ids))
        .group_by(CollectionDataset.collection_id)
    )
    stmt = apply_visibility_filter(stmt, user, user_roles, Record, DatasetGrant)

    result = await session.execute(stmt)
    rows = result.all()

    extents: dict[uuid.UUID, dict] = {}
    for row in rows:
        extents[row.collection_id] = {
            # RFC 7946 §5.2 form (west > east on a crossing),
            # matching the sibling per-dataset extent_bbox so BBoxPreview's
            # crossing guard sees one contract from both fields.
            "extent_bbox": rollup_bbox(row[1:7]),
            "temporal_start": row.temporal_start,
            "temporal_end": row.temporal_end,
        }
    return extents


async def batch_collection_dataset_counts(
    session: AsyncSession,
    collection_ids: list[uuid.UUID],
    user: Identity | None,
    user_roles: set[str],
) -> dict[uuid.UUID, int]:
    """Count visible datasets for multiple collections in one query.

    Returns {collection_id: count}. Collections with zero visible datasets
    will not appear in the result dict.
    """
    if not collection_ids:
        return {}

    stmt = (
        select(
            CollectionDataset.collection_id,
            func.count().label("dataset_count"),
        )
        .select_from(Dataset)
        .join(CollectionDataset, CollectionDataset.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(CollectionDataset.collection_id.in_(collection_ids))
        .group_by(CollectionDataset.collection_id)
    )
    stmt = apply_visibility_filter(stmt, user, user_roles, Record, DatasetGrant)

    result = await session.execute(stmt)
    return {row.collection_id: row.dataset_count for row in result.all()}
