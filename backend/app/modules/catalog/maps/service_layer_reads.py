"""Record what each map editor saw across full and partial responses."""

import uuid
from collections.abc import Collection
from datetime import datetime

from sqlalchemy import and_, case, literal, literal_column, or_, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY, UUID, Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import release_for_wait, side_session
from app.modules.catalog.maps.models import NEXT_MAP_VERSION, Map, MapLayerRead
from app.modules.catalog.maps.schemas import MapResponse
from app.platform.catalog_locks import bounded_row_lock
from app.platform.write_fence import UncheckedWrite, write_scope


_MAP_BUSY = "Another change to this map is in progress. Retry shortly."


async def touch_map(session: AsyncSession, map_id: uuid.UUID) -> datetime:
    """Advance and return the map version for a change to its layers."""
    result = await session.execute(
        update(Map)
        .where(Map.id == map_id)
        .values(updated_at=NEXT_MAP_VERSION)
        .returning(Map.updated_at)
        .execution_options(synchronize_session=False)
    )
    return result.scalar_one()


async def record_partial_response(
    session: AsyncSession,
    map_id: uuid.UUID,
    expected: datetime | None,
    *,
    updated_at: datetime | None = None,
    added: uuid.UUID | None = None,
    removed: Collection[uuid.UUID] = (),
) -> None:
    """Carry a view forward only from the version the writer supplied.

    The database's current version can belong to another tab or API key.
    Group sharing supplies the final map timestamp. Layer edits advance it
    here. A no-op can also return a timestamp without showing any layers.
    """
    scope = write_scope(session)
    if not scope.holds("maps", [map_id]) or scope.caller_id is None:
        raise UncheckedWrite("A partial response requires the writer and the map lock.")
    if added or removed:
        updated_at = await touch_map(session, map_id)
    version = (
        updated_at or select(Map.updated_at).where(Map.id == map_id).scalar_subquery()
    )
    statement = insert(MapLayerRead).values(
        map_id=map_id,
        editor_id=scope.caller_id,
        map_version=version,
        layer_ids=[added] if added else [],
        saw_dem=False,
        partial=True,
    )
    old = MapLayerRead
    new = statement.excluded
    matches = literal(False) if expected is None else old.map_version == expected
    carried = old.layer_ids
    if added:
        carried = old.layer_ids + new.layer_ids
    elif removed:
        carried = text(
            "ARRAY(SELECT unnest(map_layer_reads.layer_ids) "
            "EXCEPT SELECT unnest(CAST(:removed AS uuid[])))"
        ).bindparams(removed=list(removed))
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[old.map_id, old.editor_id],
            set_={
                "map_version": new.map_version,
                "layer_ids": case((matches, carried), else_=new.layer_ids),
                "saw_dem": and_(matches, old.saw_dem),
                "partial": True,
            },
            # A checked no-op keeps the original view. Without a base, even
            # the same timestamp must no longer stand for another tab's read.
            where=old.map_version <= new.map_version
            if expected is None
            else old.map_version < new.map_version,
        )
    )


def _saw_dem(response: MapResponse) -> bool:
    return bool(response.terrain_config and response.terrain_config.source_dataset_id)


async def remember_map_write(
    db: AsyncSession, response: MapResponse, editor_id: uuid.UUID
) -> None:
    """Record the editor's view before the transaction releases the map."""
    scope = write_scope(db)
    if not scope.holds("maps", [response.id]) or scope.caller_id != editor_id:
        raise UncheckedWrite(
            "Recording a map response requires the admitted writer and the map lock."
        )
    if response.id in scope.created_maps and response.created_by != editor_id:
        raise UncheckedWrite("A new map's first view belongs to its creator.")
    statement = insert(MapLayerRead).values(
        map_id=response.id,
        editor_id=editor_id,
        map_version=response.updated_at,
        layer_ids=[layer.id for layer in response.layers],
        saw_dem=_saw_dem(response),
        partial=False,
    )
    await db.execute(_merge_read(statement))


async def remember_layer_read(
    db: AsyncSession, response: MapResponse, editor_id: uuid.UUID
) -> None:
    """Record the snapshot before sending it, only if that version still exists."""
    ids = literal([layer.id for layer in response.layers], ARRAY(UUID()))
    saw_dem = literal(_saw_dem(response))
    # A same-version view can only shrink. If it already fits, skip both
    # the parent's key lock and the upsert's lock on the editor's row.
    old = MapLayerRead
    covered = select(old.map_id).where(
        old.map_id == Map.id,
        old.editor_id == editor_id,
        old.map_version == Map.updated_at,
        old.layer_ids.contained_by(ids),
        or_(~old.saw_dem, saw_dem),
    )
    source = select(
        Map.id,
        literal(editor_id),
        Map.updated_at,
        ids,
        saw_dem,
        literal(False),
    ).where(
        Map.id == response.id, Map.updated_at == response.updated_at, ~covered.exists()
    )
    # Hold the parent's key before touching its child, in delete order.
    statement = insert(MapLayerRead).from_select(
        ["map_id", "editor_id", "map_version", "layer_ids", "saw_dem", "partial"],
        source.with_for_update(read=True, key_share=True),
    )
    # A deferred write can lose a race with the save it protects.
    await release_for_wait(db)
    async with side_session(holding=db) as side:
        await bounded_row_lock(
            side, _merge_read(statement), message=_MAP_BUSY, reset=False
        )
        await side.commit()


def _merge_read(statement: Insert) -> Insert:
    """Intersect views from tabs with the same timestamp. A late read cannot
    replace a newer one, even if the editor gets a grant in the meantime."""
    new = statement.excluded
    old = MapLayerRead
    newer = new.map_version > old.map_version
    common = literal_column(
        "ARRAY(SELECT unnest(map_layer_reads.layer_ids) INTERSECT SELECT unnest(excluded.layer_ids))"
    )
    return statement.on_conflict_do_update(
        index_elements=[old.map_id, old.editor_id],
        set_={
            "map_version": new.map_version,
            "layer_ids": case((newer, new.layer_ids), else_=common),
            "saw_dem": case((newer, new.saw_dem), else_=and_(old.saw_dem, new.saw_dem)),
            "partial": case((newer, new.partial), else_=old.partial),
        },
        where=or_(
            newer,
            and_(
                old.map_version == new.map_version,
                or_(
                    ~old.layer_ids.contained_by(new.layer_ids),
                    and_(old.saw_dem, ~new.saw_dem),
                ),
            ),
        ),
    )
