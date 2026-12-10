"""Map layer access checks and mutation helpers."""

import uuid
from collections.abc import Collection, Iterable
from datetime import datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.auth.permissions import caller_revoked
from app.modules.catalog.authorization import apply_visibility_filter, get_user_roles
from app.modules.catalog.datasets.domain.models import Dataset, DatasetGrant, Record
from app.modules.catalog.maps.author_key import (
    NOT_ITS_MAP,
    map_author_key_id,
    map_author_may_change,
)
from app.modules.catalog.maps.models import NEXT_MAP_VERSION, Map, MapLayer
from app.modules.catalog.maps.schemas import (
    _MAX_LAYERS_PER_MAP,
    MapLayerInput,
    check_sort_order,
    split_legacy_builder_paint,
)
from app.modules.catalog.maps.service_shared import (
    _infer_layer_type,
    generate_default_style,
    get_dataset_meta,
    normalize_dem_style_config,
)
from app.modules.catalog.write_recheck import (
    admit_writer,
    expect_dataset_read,
    expect_map_edit,
    recheck_admitted_writer,
    recheck_after_locks,
    refuse_stale_write,
    write_scope,
)
from app.platform.catalog_locks import CatalogLockConflict, bounded_row_lock
from app.platform.request_credential import api_key_scope_refusal

MAP_WRITE_DENIED = "Not authorized to modify this map"


_MAP_BUSY = "Another change to this map is in progress. Retry shortly."

DATASET_BUSY = "A dataset on this map is being changed. Retry shortly."


async def bulk_check_dataset_access(
    session: AsyncSession,
    dataset_ids: list[uuid.UUID],
    user: Identity,
    user_roles: set[str],
) -> set[uuid.UUID]:
    """Return the subset of dataset_ids the user can access. Single round-trip.

    Routes through apply_visibility_filter, not an inline policy mirror, so an
    overlay permission extension's decision, creator exemption included, is
    honored on map-attach paths. An id matching no dataset is never reported
    accessible.
    """
    if not dataset_ids:
        return set()

    stmt = (
        select(Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(Dataset.id.in_(dataset_ids))
    )
    stmt = apply_visibility_filter(stmt, user, user_roles, Record, DatasetGrant)
    result = await session.execute(stmt)
    return {row[0] for row in result}


async def terrain_dataset_ids_visible_to(
    session: AsyncSession,
    terrain_config: Any,
    layer_dataset_ids: Iterable[uuid.UUID],
    user: Identity | None,
) -> set[str]:
    """Dataset ids a terrain binding may name in a read by ``user``.

    The visible layers count, and so does a DEM outside them that the caller can
    see or that no longer exists, which the builder shows as a missing source.
    Only a DEM that exists and is hidden from the caller is left out.
    """
    allowed = {str(dataset_id) for dataset_id in layer_dataset_ids}
    source_id = (
        terrain_config.get("source_dataset_id")
        if isinstance(terrain_config, dict)
        else None
    )
    if source_id is None or str(source_id) in allowed:
        return allowed
    try:
        dem_id = uuid.UUID(str(source_id))
    except ValueError:
        return allowed | {str(source_id)}
    user_roles = await get_user_roles(session, user) if user is not None else set()
    visible = apply_visibility_filter(
        select(Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(Dataset.id == dem_id),
        user,
        user_roles,
        Record,
        DatasetGrant,
    )
    if (await session.execute(visible)).first() is not None or (
        await session.execute(select(Dataset.id).where(Dataset.id == dem_id))
    ).first() is None:
        allowed.add(str(source_id))
    return allowed


_LAYER_LOCK_TIMEOUT = "2s"


async def lock_map_layers(session: AsyncSession, map_id: uuid.UUID) -> None:
    """Serialize the writers that change one map's layers or the tokens that
    share it.

    Take it before reading the layers a write will count or reconcile, and hold
    it through the caller's commit: a writer that counted first would otherwise
    insert on a stale count after another admitted its layer. Only the wait for
    this lock is bounded; a wait that outlasts the bound answers 409. The lock
    leaves the map's key shareable, so a layer delete holding its rows can still
    insert the history event that references the map. Re-checks the writer
    ``check_map_ownership`` admitted, so a write that leaves the map row itself
    unchanged takes it before its first write too. A transaction that holds
    the row already takes nothing.
    """
    scope = write_scope(session)
    if scope.holds("maps", [map_id]):
        return
    await bounded_row_lock(
        session,
        select(Map.id).where(Map.id == map_id).with_for_update(key_share=True),
        message=_MAP_BUSY,
        detail=_MAP_BUSY,
        lock_timeout=_LAYER_LOCK_TIMEOUT,
    )
    scope.hold("maps", [map_id])
    await recheck_map_ownership(session, map_id)


async def lock_new_layer_datasets(
    session: AsyncSession,
    dataset_ids: Collection[uuid.UUID],
    *,
    moved_from: Collection[uuid.UUID] = (),
) -> set[uuid.UUID]:
    """Take ``FOR KEY SHARE`` on the datasets a write is about to insert or
    repoint a layer onto, and on the datasets ``moved_from`` its repointed
    layers leave, in one id order, and return those of ``dataset_ids`` that
    no longer exist.

    Call holding the map row and before writing any layer row. A dataset
    delete takes the dataset row before the layer rows it cascades into, and
    the new layer's foreign key check would otherwise wait for that delete
    while holding layer rows it needs. A move is judged on both datasets'
    audiences (``stranding_moves``), and a visibility change holds its
    dataset's row, so the judgement sees that change or the change waits for
    the save. A lost wait answers 409.
    """
    wanted = set(dataset_ids)
    if not wanted:
        return set()
    return wanted - await lock_layer_move_ends(session, wanted | set(moved_from))


async def lock_layer_move_ends(
    session: AsyncSession,
    dataset_ids: Collection[uuid.UUID],
    *,
    read_layers: Collection[MapLayer] = (),
) -> set[uuid.UUID]:
    """Take ``FOR KEY SHARE`` on ``dataset_ids`` in id order, as every save
    takes its datasets, and return those that exist. A lost wait answers
    409, and so does a map whose layers are no longer ``read_layers``, as
    the caller read them before the wait: the map row the caller holds
    stops every layer write but a dataset delete's cascade. Datasets the
    transaction holds already are not taken again."""
    if not dataset_ids:
        return set()
    wanted = set(dataset_ids)
    scope = write_scope(session)
    if scope.holds("datasets", wanted):
        found = wanted
    else:
        locked = await bounded_row_lock(
            session,
            select(Dataset.id)
            .where(Dataset.id.in_(wanted))
            .order_by(Dataset.id)
            .with_for_update(read=True, key_share=True),
            message=DATASET_BUSY,
        )
        found = set(locked.scalars())
        scope.hold("datasets", found)
    if read_layers:
        [map_id] = {layer.map_id for layer in read_layers}
        now = await session.scalars(
            select(MapLayer.id).where(MapLayer.map_id == map_id)
        )
        if set(now) != {layer.id for layer in read_layers}:
            raise CatalogLockConflict(DATASET_BUSY)
    return found


async def lock_maps_for_admin_write(
    session: AsyncSession, map_ids: Iterable[uuid.UUID], user: Identity
) -> None:
    """Take each map's row with ``lock_map_layers``, in map id order, for an
    admin write to the tokens that share them, and re-check ``user`` under
    each: still active, an admin or the map's owner, and still granted the
    capabilities ``require_permission`` admitted the request under."""
    for map_id in sorted(set(map_ids)):
        admit_writer(session, ("map", map_id), user)
        expect_map_edit(session, user, map_id)
        await lock_map_layers(session, map_id)
    await recheck_after_locks(session)


def refuse_map_edit(
    session: AsyncSession, user_id: uuid.UUID, roles: Collection[str], row: Any
) -> None:
    """The refusal ``check_map_ownership`` gives a caller holding ``roles``
    for the map ``row`` (its ``created_by`` and ``created_by_api_key_id``;
    None for a map that is gone): 404, 403, or 403 ``api_key_scope`` for a
    map_author key on a map it did not create."""
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Map not found"
        )
    if row.created_by != user_id and "admin" not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=MAP_WRITE_DENIED
        )
    if not map_author_may_change(
        session, user_id, row.created_by, row.created_by_api_key_id
    ):
        raise api_key_scope_refusal(NOT_ITS_MAP)


async def recheck_map_ownership(session: AsyncSession, map_id: uuid.UUID) -> None:
    """Re-run ``check_map_ownership`` for the writer it admitted, against the
    owner and roles as committed now. Call holding the map row lock."""

    async def enforce(user: Identity, row: Any) -> None:
        if row is not None and not row.active:
            raise caller_revoked()
        refuse_map_edit(session, user.id, row.roles if row is not None else (), row)

    await recheck_admitted_writer(
        session,
        ("map", map_id),
        (Map.created_by, Map.created_by_api_key_id),
        Map.id == map_id,
        enforce,
    )


async def _admit_layer(
    session: AsyncSession, map_id: uuid.UUID, expected_updated_at: datetime | None
) -> None:
    """Refuse a stale append (``refuse_stale_map``) and one past the per-map
    layer limit.

    Maps already over the limit can still shrink: only additions come through
    here.
    """
    await lock_map_layers(session, map_id)
    await refuse_stale_map(session, map_id, expected_updated_at)
    layer_count = (
        await session.execute(
            select(func.count()).select_from(MapLayer).where(MapLayer.map_id == map_id)
        )
    ).scalar_one()
    if layer_count >= _MAX_LAYERS_PER_MAP:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"A map holds at most {_MAX_LAYERS_PER_MAP} layers",
        )


async def refuse_stale_map(
    session: AsyncSession, map_id: uuid.UUID, expected: datetime | None
) -> None:
    """409 ``stale_write`` when the map's committed ``updated_at`` isn't
    *expected*; nothing when *expected* is None. Call holding
    ``lock_map_layers``, before the first write."""
    if expected is None:
        return
    refuse_stale_write(await map_updated_at(session, map_id), expected)


async def map_updated_at(session: AsyncSession, map_id: uuid.UUID) -> datetime:
    """The map's ``updated_at`` as stored now, ``touch_map`` included."""
    return (
        await session.execute(select(Map.updated_at).where(Map.id == map_id))
    ).scalar_one()


async def touch_map(session: AsyncSession, map_id: uuid.UUID) -> None:
    """Advance the map's ``updated_at`` for a change to its layers, which
    leaves the map row as it was, so a reader comparing ``updated_at`` and a
    write naming ``expected_updated_at`` both see the change."""
    await session.execute(
        update(Map)
        .where(Map.id == map_id)
        .values(updated_at=NEXT_MAP_VERSION)
        .execution_options(synchronize_session=False)
    )


def _cannot_access_dataset(dataset_ids: set[uuid.UUID]) -> Exception:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="Cannot access this dataset"
    )


async def add_layer(
    session: AsyncSession,
    map_id: uuid.UUID,
    body: MapLayerInput,
    *,
    user: Identity,
    expected_updated_at: datetime | None = None,
) -> MapLayer:
    """Add a layer to a map for ``user``. Applies default style if
    paint/layout is None.

    Raises 409 ``stale_write`` when the map changed since
    ``expected_updated_at``, 422 when the map is at its layer limit, and 403
    when the dataset is gone, or ``user`` can no longer read it, once the add
    holds it; the add is judged again there (``recheck_after_locks``). Does
    NOT commit.
    """
    meta = await get_dataset_meta(session, body.dataset_id)
    record_type = meta.record_type if meta else None
    geometry_type = meta.geometry_type if meta else None

    # Asked even when the caller names a layer type, so a dataset that cannot
    # be a layer is refused either way.
    dataset_layer_type = _infer_layer_type(record_type)
    resolved_layer_type = body.layer_type or dataset_layer_type

    paint = body.paint
    layout = body.layout
    style_config = body.style_config
    # Raster layers use empty paint/layout (no vector style defaults)
    if resolved_layer_type == "raster_geolens":
        if paint is None:
            paint = {}
        if layout is None:
            layout = {}
    elif paint is None or layout is None:
        defaults = generate_default_style(geometry_type)
        if paint is None:
            paint = defaults["paint"]
        if layout is None:
            layout = defaults["layout"]
        if style_config is None:
            style_config = defaults.get("style_config")

    paint, style_config = split_legacy_builder_paint(paint, style_config)
    style_config = normalize_dem_style_config(
        style_config,
        is_dem=meta.is_dem if meta else None,
    )
    await _admit_layer(session, map_id, expected_updated_at)
    if await lock_new_layer_datasets(session, [body.dataset_id]):
        raise _cannot_access_dataset({body.dataset_id})
    # The layer's response carries the dataset's columns and sample values.
    expect_dataset_read(session, user, [body.dataset_id], _cannot_access_dataset)
    await recheck_after_locks(session)
    sort_order = body.sort_order
    if body.sort_order is None or map_author_key_id(session) is not None:
        result = await session.execute(
            select(MapLayer.sort_order)
            .where(MapLayer.map_id == map_id)
            .order_by(MapLayer.sort_order.desc())
            .limit(1)
        )
        highest_sort_order = result.scalar_one_or_none()
        sort_order = 0 if highest_sort_order is None else highest_sort_order + 1
        try:
            check_sort_order(sort_order)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    layer = MapLayer(
        map_id=map_id,
        dataset_id=body.dataset_id,
        sort_order=sort_order,
        visible=body.visible,
        opacity=body.opacity,
        paint=paint,
        layout=layout,
        layer_type=resolved_layer_type,
        # Dialog-added layers POST no display_name; persist the dataset title
        # so API consumers don't see null.
        display_name=body.display_name or (meta.title if meta else None),
        filter=body.filter,
        label_config=body.label_config,
        popup_config=body.popup_config.model_dump() if body.popup_config else None,
        style_config=style_config,
        show_in_legend=body.show_in_legend,
    )
    session.add(layer)
    await touch_map(session, map_id)
    await session.flush()
    return layer


async def remove_layer(
    session: AsyncSession,
    layer_id: uuid.UUID,
    *,
    map_id: uuid.UUID,
    expected_updated_at: datetime | None = None,
) -> bool:
    """Delete a map layer by ID. Returns True if deleted, False if not found.

    Raises 409 ``stale_write`` when the map changed since
    ``expected_updated_at``."""
    await lock_map_layers(session, map_id)
    await refuse_stale_map(session, map_id, expected_updated_at)
    await recheck_after_locks(session)
    result = await session.execute(
        delete(MapLayer).where(MapLayer.id == layer_id, MapLayer.map_id == map_id)
    )
    # SQLAlchemy CursorResult exposes rowcount for DML; the async Result
    # type stub is less specific so mypy can't narrow it here.
    removed = result.rowcount > 0  # type: ignore[attr-defined]
    if removed:
        await touch_map(session, map_id)
    return removed


async def remove_layers_bulk(
    session: AsyncSession,
    layer_ids: list[uuid.UUID],
    map_id: uuid.UUID,
    *,
    expected_updated_at: datetime | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Batch-delete multiple layers from a map in a single transaction.

    One SELECT to discover existing ids, then one DELETE. Returns
    (deleted_ids, failed_pairs); failed_pairs entries are
    (layer_id_str, "not_found"). Raises 409 ``stale_write`` when the map
    changed since ``expected_updated_at``. Does NOT commit — caller commits so
    audit/history can share the transaction.
    """
    if not layer_ids:
        return [], []

    await lock_map_layers(session, map_id)
    await refuse_stale_map(session, map_id, expected_updated_at)
    await recheck_after_locks(session)
    existing_result = await session.execute(
        select(MapLayer.id).where(
            MapLayer.map_id == map_id,
            MapLayer.id.in_(layer_ids),
        )
    )
    existing_ids: set[uuid.UUID] = set(existing_result.scalars().all())

    failed_pairs: list[tuple[str, str]] = [
        (str(lid), "not_found") for lid in layer_ids if lid not in existing_ids
    ]

    if not existing_ids:
        return [], failed_pairs

    await session.execute(
        delete(MapLayer).where(
            MapLayer.map_id == map_id,
            MapLayer.id.in_(existing_ids),
        )
    )
    await touch_map(session, map_id)

    deleted_ids = [str(lid) for lid in layer_ids if lid in existing_ids]
    return deleted_ids, failed_pairs
