"""Map CRUD, listing, update, delete, and duplicate helpers."""

import re
import uuid
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import cast

import structlog
from fastapi import HTTPException, status
from sqlalchemy import Row, Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer

from app.core.identity import Identity
from app.modules.auth.models import User
from app.modules.catalog.authorization import (
    apply_map_visibility_filter,
    apply_visibility_filter,
    check_map_access,
)
from app.modules.catalog.datasets.domain.models import Dataset, DatasetGrant, Record
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.maps.dashboard import (
    DashboardConfigInput,
    drop_repointed,
    fork_dashboard,
    merge_dashboard,
    shows_widgets,
)
from app.modules.catalog.maps.dashboard_moves import (
    STRANDED_WIDGETS,
    stranding_moves,
)
from app.modules.catalog.maps.dashboard_filters import (
    refuse_layer_filter_past_limits,
    widget_filter_refusals,
)
from app.modules.catalog.maps.service_diff import _replace_layers
from app.modules.catalog.maps.service_layer_revision import (
    LayerRevision,
    stored_layers,
    with_created_layer_ids,
)
from app.modules.catalog.maps.removed_layer_ids import refuse_removed_layer_ids
from app.modules.catalog.maps.sharing import readable_thumbnail_urls
from app.modules.catalog.maps.service_layers import (
    MAP_WRITE_DENIED,
    _MAP_BUSY,
    bulk_check_dataset_access,
    lock_layer_move_ends,
    lock_map_layers,
    recheck_map_ownership,
    terrain_dataset_ids_visible_to,
    touch_map,
)
from app.modules.catalog.write_recheck import (
    admit_writer,
    expect_caller_row,
    expect_dataset_read,
    expect_map_edit,
    expect_map_read,
    recheck_after_locks,
    refuse_stale_write,
    write_scope,
)
from app.core.text import escape_ilike
from app.modules.catalog.maps.style_json import project_terrain_config
from app.modules.catalog.maps.service_shared import (
    LayerRow,
    _fetch_layer_rows_ordered,
    _resolve_save_response_metadata,
    map_creator_fields,
)
from app.modules.settings.basemaps import enabled_basemap_ids
from app.platform.catalog_locks import REQUEST_LOCK_TIMEOUT, bounded_row_lock

logger = structlog.stdlib.get_logger(__name__)

_COPY_SUFFIX_RE = re.compile(r"\s*\(copy(?:\s+(\d+))?\)\s*$")
_UNSET = object()


_ASSETS_BUSY = "Another write to this map's assets is in progress. Retry shortly."


def new_map_asset_key(
    prefix: str, map_id: uuid.UUID, ext: str, *, fingerprint: str | None = None
) -> str:
    """A storage key for one map image that no later upload can reuse.

    A reused key (``{prefix}/{map_id}.{ext}``) lets a race outlive the row
    lock: request A re-reads a committed key as dead, request B writes and
    commits that same name, then A's delete removes the object B just
    published (404). A random component per write closes this: once the row
    moves off a key, nothing can move it back.

    The extension stays last: ``get_thumbnail``/``get_og_image`` pick the
    media type with ``endswith(".jpg")``. Unversioned keys already stored keep
    working since the row holds the key verbatim. A ``fingerprint`` of the
    datasets the image shows goes between the random part and the extension.
    """
    stamp = f"-{fingerprint}" if fingerprint else ""
    return f"{prefix}/{map_id}-{uuid.uuid4().hex}{stamp}.{ext}"


async def lock_map_for_asset_write(
    session: AsyncSession,
    map_id: uuid.UUID,
    *,
    lock_timeout: str = REQUEST_LOCK_TIMEOUT,
) -> Row:
    """Take the row lock that serializes one map's asset replacements.

    Callers take it after validating the payload, so no decode or image
    verification runs under the lock. Re-checks the writer
    ``check_map_ownership`` admitted, and judges the write again
    (``recheck_after_locks``): it is the last row an asset write or a delete
    waits on.

    Overlapping uploads can race their cleanup and strand the row on an
    object the other just deleted (404 on read). Held through the caller's
    commit; ``discard_map_asset_objects`` re-reads the committed row as the
    other half, since a lock can't outlive the commit that releases it.
    Raises 404 centrally so all three callers agree, and selects columns (not
    ``Map``) so a stale identity-mapped instance can't shadow a fresh commit.

    The wait is bounded, since a degraded storage backend could otherwise
    queue every writer behind this lock; a lost wait answers 409.
    """
    result = await bounded_row_lock(
        session,
        select(Map.thumbnail_uri, Map.og_image_uri, Map.updated_at)
        .where(Map.id == map_id)
        .with_for_update(),
        message=_ASSETS_BUSY,
        detail={"code": "map_asset_write_locked", "message": _ASSETS_BUSY},
        lock_timeout=lock_timeout,
        reset=False,
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Map not found",
        )
    write_scope(session).hold("maps", [map_id])
    await recheck_map_ownership(session, map_id)
    await recheck_after_locks(session)
    return row


async def _live_map_asset_keys(
    session: AsyncSession, map_id: uuid.UUID
) -> frozenset[str]:
    """The asset keys the map row points at right now, as committed.

    Read after the caller's commit, so it starts a fresh transaction and sees
    whatever another request committed in the meantime. An empty set is the
    right answer for a deleted map: nothing references its objects any more.
    """
    result = await session.execute(
        select(Map.thumbnail_uri, Map.og_image_uri).where(Map.id == map_id)
    )
    row = result.one_or_none()
    return frozenset(key for key in (row or ()) if key)


async def discard_map_asset_objects(
    session: AsyncSession,
    map_id: uuid.UUID,
    storage_keys: Iterable[str | None],
) -> None:
    """Remove obsolete thumbnail and OG-image objects after commit, best effort.

    Callers hold lock_map_for_asset_write through commit. Re-read the committed
    row before deleting, and rely on unique upload keys because the read and
    delete are not atomic. A failed liveness read skips cleanup to protect live
    objects; storage failures must not fail an already-committed request.
    """
    from app.platform.storage.reap import delete_objects_best_effort
    from app.platform.storage.titiler_url import resolve_current_storage_key

    candidates = {key for key in storage_keys if key}
    if not candidates:
        return
    try:
        live = await _live_map_asset_keys(session, map_id)
    except Exception:  # broad: any failure of the post-commit read
        # The read runs after commit, so a transient failure shouldn't 500 an
        # already-succeeded request. Skip the deletes: an orphan costs less
        # than deleting a live object.
        logger.warning(
            "map_asset_liveness_read_failed", map_id=str(map_id), exc_info=True
        )
        # A failed statement leaves the transaction aborted for whatever the
        # caller runs next on this session; this read is all it holds.
        await session.rollback()
        return

    await delete_objects_best_effort(
        [resolve_current_storage_key(key) for key in sorted(candidates - live)],
        "map_asset_object_delete_failed",
    )
    for key in sorted(candidates & live):
        logger.info("map_asset_object_delete_skipped_still_referenced", storage_key=key)


async def check_map_ownership(
    map_obj: Map, user: Identity, db: AsyncSession
) -> set[str]:
    """Verify user owns the map or is admin and return the user's roles.

    Raises 404 when the user can't read the map, like a missing one, and 403
    when they read it but neither own it nor are admin. The map row locks
    check the caller again; see ``recheck_map_ownership``.
    """
    roles = await check_map_access(db, map_obj, user)
    if map_obj.created_by != user.id and "admin" not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=MAP_WRITE_DENIED
        )
    admit_writer(db, ("map", map_obj.id), user)
    expect_map_edit(db, user, map_obj.id)
    return roles


async def create_map(
    session: AsyncSession,
    name: str,
    description: str | None,
    created_by: uuid.UUID,
    notes: str | None = None,
    terrain_config: dict | None = None,
    basemap_config: dict | None = None,
    bookmarks: list[dict] | None = None,
    created_by_api_key_id: uuid.UUID | None = None,
    manifest_key: str | None = None,
) -> Map:
    """Create a map. Judges the write again first (``recheck_after_locks``),
    so the caller records what it admitted, the owner's account row
    (``expect_caller_row``) included, before calling. Does NOT commit.

    The map starts on the first basemap that is switched on."""
    basemap_ids = await enabled_basemap_ids(session)
    await recheck_after_locks(session)
    map_obj = Map(
        # None leaves the column default.
        basemap_style=basemap_ids[0] if basemap_ids else None,
        name=name,
        description=description,
        notes=notes,
        terrain_config=terrain_config,
        basemap_config=basemap_config,
        bookmarks=bookmarks,
        created_by=created_by,
        created_by_api_key_id=created_by_api_key_id,
        manifest_key=manifest_key,
    )
    session.add(map_obj)
    await session.flush()
    return map_obj


async def get_map(
    session: AsyncSession,
    map_id: uuid.UUID,
) -> Map | None:
    """Fetch single map by ID."""
    result = await session.execute(select(Map).where(Map.id == map_id))
    return result.scalar_one_or_none()


async def get_map_with_layers(
    session: AsyncSession,
    map_id: uuid.UUID,
) -> tuple[Map | None, list[LayerRow], str | None, str | None]:
    """Fetch map and its layers with dataset info, forked_from_name, and owner_username.

    Returns (map, layer_rows, forked_from_name, owner_username), or
    (None, [], None, None) if not found. One Map+ForkedMap+User LEFT JOIN
    keeps GET /maps/{id} at 2 queries; the save path uses helpers because
    map_obj is already in-session.
    """
    ForkedMap = aliased(Map)
    map_stmt = (
        select(
            Map,
            ForkedMap.name.label("forked_from_name"),
            User.username.label("owner_username"),
        )
        .outerjoin(ForkedMap, Map.forked_from == ForkedMap.id)
        .outerjoin(User, Map.created_by == User.id)
        .where(Map.id == map_id)
    )
    map_row = (await session.execute(map_stmt)).one_or_none()
    if map_row is None:
        return None, [], None, None
    map_obj, forked_from_name, owner_username = map_row
    layer_rows = await _fetch_layer_rows_ordered(session, map_id)
    return map_obj, layer_rows, forked_from_name, owner_username


async def _visible_layer_ids(
    session: AsyncSession,
    map_ids: Sequence[uuid.UUID],
    user: Identity | None,
    user_roles: set[str],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """The ids of the layers map reads show ``user``, by map, for one page of maps.

    A query keyed by page IDs bounds work at every offset and uses the
    map_layers.map_id index without reading unrelated maps.
    """
    if not map_ids:
        return {}
    stmt = (
        select(MapLayer.map_id, MapLayer.id)
        .join(Dataset, MapLayer.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(MapLayer.map_id.in_(map_ids))
    )
    stmt = apply_visibility_filter(stmt, user, user_roles, Record, DatasetGrant)
    shown: dict[uuid.UUID, list[uuid.UUID]] = {}
    for map_id, layer_id in (await session.execute(stmt)).all():
        shown.setdefault(map_id, []).append(layer_id)
    return shown


async def maps_with_dashboards(
    session: AsyncSession,
    maps: Sequence[Map],
    user: Identity | None,
    user_roles: set[str] | None,
    shown: dict[uuid.UUID, list[uuid.UUID]] | None = None,
) -> set[uuid.UUID]:
    """The ids of the maps that show ``user`` at least one dashboard widget.

    ``shown`` is the layers the caller sees by map, when the caller has read
    them already; otherwise they are read here for the maps with a dashboard.
    """
    with_config = [m for m in maps if m.dashboard_config is not None]
    if shown is None:
        shown = await _visible_layer_ids(
            session, [m.id for m in with_config], user, user_roles or set()
        )
    return {
        m.id
        for m in with_config
        if shows_widgets(m.dashboard_config, shown.get(m.id, []))
    }


async def list_maps(
    session: AsyncSession,
    skip: int = 0,
    limit: int = 20,
    user: Identity | None = None,
    user_roles: set[str] | None = None,
    search: str | None = None,
    sort_by: str = "updated_at",
    sort_dir: str = "desc",
    visibilities: Sequence[str] | None = None,
    owned_only: bool = False,
) -> tuple[list[dict], int]:
    """List maps with layer counts, filtered by visibility rules.

    - Admins can see every map; explicit filters still apply.
    - Authenticated non-admin users see: their own maps + all internal + all public,
      and restricted maps shared with one of their groups.
    - If user_roles is omitted, treats user as non-admin.
    - search: ILIKE filter on name and description.
    - sort_by: name, created_at, updated_at (default). Unknown values fall back to updated_at.
    - sort_dir: asc or desc.
    - visibilities: additional filter on Map.visibility (additive on top of RBAC).
    - owned_only: restrict to the caller's maps; anonymous callers get no maps.
    - layer_count counts only the layers whose dataset map reads show the caller,
      and has_dashboard is true when such a read shows a dashboard widget.

    Returns (list of dicts with map fields + layer_count + created_by_username, total);
    the creator is null for an anonymous caller (``map_creator_fields``).
    """
    user_id = user.id if user is not None else None
    if owned_only and user_id is None:
        return [], 0
    if user_roles is None:
        user_roles = set()

    is_admin = "admin" in user_roles

    def _apply_vis_filter(stmt: Select) -> Select:
        return apply_map_visibility_filter(stmt, user_id, is_admin)

    def _apply_extra_filters(stmt: Select) -> Select:
        if owned_only:
            stmt = stmt.where(Map.created_by == user_id)
        if search:
            # escape_ilike() escapes \, % and _ (backslash first, or later
            # replacements double-escape). Lowercase both column and pattern
            # to match the functional trigram indexes (ix_maps_name_trgm,
            # ix_maps_description_trgm); a bare ILIKE on the raw column falls
            # back to a Seq Scan.
            pattern = f"%{escape_ilike(search)}%".lower()
            stmt = stmt.where(
                or_(
                    func.lower(Map.name).like(pattern, escape="\\"),
                    func.lower(func.coalesce(Map.description, "")).like(
                        pattern, escape="\\"
                    ),
                )
            )
        if visibilities:
            stmt = stmt.where(Map.visibility.in_(visibilities))
        return stmt

    sort_column_map = {
        "name": Map.name,
        "created_at": Map.created_at,
        "updated_at": Map.updated_at,
    }
    col = sort_column_map.get(sort_by, Map.updated_at)
    order_clause = col.asc() if sort_dir == "asc" else col.desc()

    count_base = select(func.count()).select_from(Map)
    count_base = _apply_vis_filter(count_base)
    count_base = _apply_extra_filters(count_base)
    total_result = await session.execute(count_base)
    total = total_result.scalar_one()

    # Paginated maps with author username. The layers the caller sees are
    # fetched separately, scoped to this page — see _visible_layer_ids.
    stmt = (
        select(
            Map,
            User.username.label("created_by_username"),
        )
        .outerjoin(User, Map.created_by == User.id)
        # Cards never read these; notes alone can hold 50,000 characters.
        .options(
            defer(Map.notes),
            defer(Map.bookmarks),
            defer(Map.basemap_config),
            defer(Map.plugins),
        )
        # Batch-seeded rows share a server-default timestamp; add a
        # unique tiebreaker so pagination is stable.
        .order_by(order_clause, Map.id)
        .offset(skip)
        .limit(limit)
    )
    stmt = _apply_vis_filter(stmt)
    stmt = _apply_extra_filters(stmt)

    result = await session.execute(stmt)
    rows = result.all()
    page = [row[0] for row in rows]
    shown = await _visible_layer_ids(session, [m.id for m in page], user, user_roles)
    dashboards = await maps_with_dashboards(session, page, user, user_roles, shown)
    thumbnail_urls = await readable_thumbnail_urls(session, page, user)

    maps = []
    for row in rows:
        map_obj = row[0]
        maps.append(
            {
                "id": map_obj.id,
                "name": map_obj.name,
                "description": map_obj.description,
                "visibility": map_obj.visibility,
                "thumbnail_url": thumbnail_urls.get(map_obj.id),
                "thumbnail_updated_at": map_obj.thumbnail_updated_at,
                "layer_count": len(shown.get(map_obj.id, [])),
                "has_dashboard": map_obj.id in dashboards,
                **map_creator_fields(map_obj, row[1], user),
                "created_at": map_obj.created_at,
                "updated_at": map_obj.updated_at,
            }
        )

    return maps, total


def _set_sent(map_obj: Map, **fields: object) -> None:
    """Set each field whose value is not ``_UNSET``; ``None`` is a value."""
    for key, value in fields.items():
        if value is not _UNSET:
            setattr(map_obj, key, value)


async def update_map(
    session: AsyncSession,
    map_id: uuid.UUID,
    *,
    name: str | None = None,
    description: str | None = None,
    notes: str | None | object = _UNSET,
    center_lng: float | None = None,
    center_lat: float | None = None,
    zoom: float | None = None,
    bearing: float | None = None,
    pitch: float | None = None,
    basemap_style: str | None = None,
    show_basemap_labels: bool | None = None,
    show_attribute_table: bool | None = None,
    basemap_config: dict | None | object = _UNSET,
    terrain_config: dict | None | object = _UNSET,
    dashboard_config: dict | None | object = _UNSET,
    bookmarks: list[dict] | None | object = _UNSET,
    visibility: str | None = None,
    plugins: list[str] | None | object = _UNSET,
    legend_title: str | None | object = _UNSET,
    layers: list[dict] | None = None,
    user: Identity | None = None,
    expected_updated_at: datetime | None = None,
    expected_layer_ids: Collection[uuid.UUID] | None = None,
    expected_terrain_dataset_id: uuid.UUID | None = None,
    keep_layer_ids: Sequence[uuid.UUID] = (),
    keep_widgets_of: Collection[uuid.UUID] = (),
) -> tuple[Map, list[LayerRow], str | None, str | None]:
    """Update map fields. If 'layers' key present, replace all layers.

    ``user`` is the caller the save acts for (None reads as anonymous), and a
    ``layers`` replacement needs one, or raises ``TypeError``. The save is
    judged again once it holds the map row and the datasets it waits on
    (``recheck_after_locks``): the caller's right to edit the map and to read
    each dataset it names. Layers
    whose dataset map reads hide from it, and those in ``keep_layer_ids``,
    survive a replacement, and a stored
    terrain binding to a DEM hidden from it survives a request naming no DEM.
    A ``dashboard_config`` is checked against the layers the map has after the
    save (``merge_dashboard``), and a layer filter the save changes against the
    widgets on its layer (``refuse_layer_filter_past_limits``). A layer the
    replacement moves to another dataset loses its widgets, unless it is in
    ``keep_widgets_of``, for a caller that checked they fit the new dataset.

    A ``visibility`` goes through ``prepare_map_visibility``, which may make it
    restricted or raise ``RestrictedWithoutGroupsError``. A save that narrows
    the map revokes its links (``retire_map_links``) after every check that
    can refuse it.

    With ``expected_updated_at``, the map is locked first and a map changed
    since that value raises 409 ``stale_write`` before anything is written.
    So does a ``layers`` id a publish removed (``refuse_removed_layer_ids``),
    and a save with ``layers`` or ``dashboard_config`` whose
    ``expected_layer_ids`` aren't the stored layers ``user`` can read
    (``_replace_layers``, ``_saved_dashboard``).

    Raises ValueError if not found. Returns the same tuple as
    ``get_map_with_layers``. The caller commits.
    """
    if layers is not None and user is None:
        raise TypeError("A layer replacement needs the caller it acts for")
    if user is not None:
        expect_map_edit(session, user, map_id)
    await lock_map_layers(session, map_id)
    # The caller loaded this map before any lock; the merges below need the
    # stored values as they are now, not the identity map's copy.
    result = await session.execute(
        select(Map).where(Map.id == map_id).execution_options(populate_existing=True)
    )
    map_obj = result.scalar_one_or_none()
    if map_obj is None:
        raise ValueError(f"Map {map_id} not found")
    # First, so a stale save that sends a removed layer learns which.
    if layers is not None:
        await refuse_removed_layer_ids(session, map_id, layers)
    refuse_stale_write(map_obj.updated_at, expected_updated_at)
    revision = await LayerRevision.for_save(
        session,
        map_obj,
        user,
        expected_layer_ids,
        expected_updated_at,
        check_terrain=terrain_config is not _UNSET,
    )
    stored_visibility = None
    if visibility is not None:
        from app.modules.catalog.maps.service_groups import prepare_map_visibility

        stored_visibility, visibility = await prepare_map_visibility(
            session, map_id, visibility
        )
    await recheck_after_locks(session)

    # Update scalar fields (skip None values, except explicit notes=null which
    # clears private builder notes, and explicit plugins=null which restores
    # client-default plugin behavior).
    scalar_fields = {
        "name": name,
        "description": description,
        "center_lng": center_lng,
        "center_lat": center_lat,
        "zoom": zoom,
        "bearing": bearing,
        "pitch": pitch,
        "basemap_style": basemap_style,
        "show_basemap_labels": show_basemap_labels,
        "show_attribute_table": show_attribute_table,
        "visibility": visibility,
    }
    for key, value in scalar_fields.items():
        if value is not None:
            setattr(map_obj, key, value)
    _set_sent(
        map_obj,
        notes=notes,
        basemap_config=basemap_config,
        plugins=plugins,
        # An empty list reads as no bookmarks, as a map that never had any.
        bookmarks=bookmarks or None if bookmarks is not _UNSET else _UNSET,
    )
    if legend_title is not _UNSET:
        # Treat empty/whitespace-only titles as "no custom title" so the
        # legend falls back to the default heading on the read path.
        title = cast(str | None, legend_title)
        map_obj.legend_title = title.strip() if title and title.strip() else None

    # Replace layers if provided
    before: dict[uuid.UUID, tuple[uuid.UUID, object]] | None = None
    if layers is not None:
        before = {}
        if map_obj.dashboard_config is not None or isinstance(dashboard_config, dict):
            before = await stored_layers(session, map_id)
        created_ids = await _replace_layers(
            session, map_id, layers, user, revision, keep_layer_ids
        )
        await touch_map(session, map_id)
        dashboard_config = with_created_layer_ids(dashboard_config, created_ids)
    if dashboard_config is not _UNSET or before:
        map_obj.dashboard_config = await _saved_dashboard(
            session, map_obj, dashboard_config, user, before, revision, keep_widgets_of
        )
    if terrain_config is not _UNSET and not await revision.keeps_hidden_terrain(
        session,
        map_obj.terrain_config,
        terrain_config,
        user,
        expected_terrain_dataset_id,
    ):
        map_obj.terrain_config = cast(dict | None, terrain_config)

    await session.flush()
    if stored_visibility is not None and visibility is not None:
        from app.modules.catalog.maps.service_links import retire_map_links

        # After every refusal, so a refused save has revoked nothing.
        await retire_map_links(session, map_id, stored_visibility, visibility)
    # One LEFT JOIN reads forked_name, owner_username and the DB-side
    # updated_at, so no ``session.refresh(map_obj)`` is needed.
    layer_rows = await _fetch_layer_rows_ordered(session, map_obj.id)
    forked_name, owner_username, db_updated_at = await _resolve_save_response_metadata(
        session, map_obj
    )
    if db_updated_at is not None:
        map_obj.updated_at = db_updated_at
    return map_obj, layer_rows, forked_name, owner_username


async def _saved_dashboard(
    session: AsyncSession,
    map_obj: Map,
    sent: object,
    user: Identity | None,
    before: dict[uuid.UUID, tuple[uuid.UUID, object]] | None,
    revision: LayerRevision,
    keep_widgets_of: Collection[uuid.UUID] = (),
) -> dict | None:
    """The dashboard after a save that sent one (``sent`` is a dict or None),
    or that replaced the layers (``sent`` is ``_UNSET``).

    Widgets stay on layers hidden during the replacement even if a grant
    has since made them readable. A dashboard-only save checks its own
    ``expected_layer_ids`` against the same read that protects hidden widgets.

    ``before`` holds each layer's dataset and filter before a replacement, and
    is None when the save left the layers alone. Widgets on a layer moved to
    another dataset are dropped unless the layer is in ``keep_widgets_of``;
    a move whose widgets can't be dropped and that widens who reads the
    layer (``stranding_moves``) raises 409.
    """
    layers = list(
        (
            await session.scalars(select(MapLayer).where(MapLayer.map_id == map_obj.id))
        ).all()
    )
    stored_layers = before or {}
    moves = {
        layer.id: (stored_layers[layer.id][0], layer.dataset_id)
        for layer in layers
        if layer.id in stored_layers
        and stored_layers[layer.id][0] != layer.dataset_id
        and layer.id not in keep_widgets_of
    }
    if await stranding_moves(session, map_obj.dashboard_config, moves.values()):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=STRANDED_WIDGETS
        )
    repointed = set(moves)
    saved = drop_repointed(map_obj.dashboard_config, repointed)
    if sent is not _UNSET:
        config = None if sent is None else DashboardConfigInput.model_validate(sent)
        hidden = await revision.check(
            session, layers, user, after_replacement=before is not None
        )
        saved = merge_dashboard(
            config,
            saved,
            layer_ids={layer.id for layer in layers},
            hidden_layer_ids=hidden,
            filter_refusals=await widget_filter_refusals(
                session, config, layers, hidden, saved, before
            ),
        )
        # A replacement already accounted for every original layer, including
        # those moved to another dataset and those whose widgets stay hidden.
        if before is None:
            revision.check_dashboard(map_obj.dashboard_config, saved, layers, config)
    if before is not None:
        await refuse_layer_filter_past_limits(session, saved, layers, before)
    return saved


async def delete_map(
    session: AsyncSession,
    map_id: uuid.UUID,
) -> str:
    """Delete map by ID. CASCADE handles map_layers cleanup.

    Raises ValueError if not found. Returns map name for audit.
    Does NOT commit.
    """
    result = await session.execute(select(Map).where(Map.id == map_id))
    map_obj = result.scalar_one_or_none()
    if map_obj is None:
        raise ValueError(f"Map {map_id} not found")

    name = map_obj.name
    await session.delete(map_obj)
    await session.flush()
    return name


async def _generate_fork_name(
    session: AsyncSession, source_name: str, user_id: uuid.UUID
) -> str:
    """Generate a collision-safe fork name.

    Strips existing '(copy)' / '(copy N)' suffix to avoid chaining, then
    finds the next available numeric suffix scoped to the user's maps.
    """
    base = _COPY_SUFFIX_RE.sub("", source_name).rstrip()

    # Find existing copies owned by this user
    result = await session.execute(
        select(Map.name).where(
            Map.created_by == user_id,
            Map.name.like(f"{base} (copy%"),
        )
    )
    existing_names = {row[0] for row in result.all()}

    candidate = f"{base} (copy)"
    if candidate not in existing_names:
        return candidate

    n = 2
    while True:
        candidate = f"{base} (copy {n})"
        if candidate not in existing_names:
            return candidate
        n += 1


async def duplicate_map(
    session: AsyncSession,
    map_id: uuid.UUID,
    user: Identity,
) -> tuple[Map, list[LayerRow], str | None, str | None, int]:
    """Deep-copy a map with RBAC-filtered layers. The copy is judged again
    once it holds the source map's key and the datasets its layers reference
    (``recheck_after_locks``); a source held by another write for the request
    budget answers 409. Does NOT commit.

    Returns the 4-tuple shape from ``get_map_with_layers`` plus
    ``excluded_layer_count`` appended:
    ``(new_map, layer_rows, forked_from_name, owner_username,
       excluded_layer_count)``. Built from in-session ORM state so callers
    don't need a post-save re-fetch.
    """
    source = await get_map(session, map_id)
    if source is None:
        raise ValueError(f"Map {map_id} not found")

    user_roles = await check_map_access(session, source, user)
    expect_map_read(session, user, source.id)
    expect_caller_row(session, user)
    # The copy's `forked_from` key waits on an asset write or a delete that
    # holds the source's row, so the key is taken here, ahead of the datasets
    # as every map write takes them. A source deleted meanwhile is judged gone.
    await bounded_row_lock(
        session,
        select(Map.id)
        .where(Map.id == source.id)
        .with_for_update(read=True, key_share=True),
        message=_MAP_BUSY,
        lock_timeout=REQUEST_LOCK_TIMEOUT,
    )

    fork_name = await _generate_fork_name(session, source.name, user.id)

    # Copy layers, filtering by RBAC
    layers_result = await session.execute(
        select(MapLayer)
        .where(MapLayer.map_id == map_id)
        .order_by(MapLayer.sort_order, MapLayer.id)  # Deterministic tie-break
    )
    layers = layers_result.scalars().all()

    # Bulk-fetch dataset visibility info to avoid N+1 queries
    layer_dataset_ids = list({layer.dataset_id for layer in layers})
    accessible_ids = await bulk_check_dataset_access(
        session, layer_dataset_ids, user, user_roles
    )

    # The copies' foreign keys wait on a change to these datasets, so they are
    # taken first and the copy is judged after the wait. One deleted
    # meanwhile is left out like one the caller can't read.
    accessible_ids &= await lock_layer_move_ends(session, accessible_ids)
    # A column rename holds these datasets while it rewrites the layers, so
    # they are read again after the wait, with the map they belong to.
    reread = await session.execute(
        select(MapLayer, Map)
        .join(Map, Map.id == MapLayer.map_id)
        .where(MapLayer.map_id == map_id)
        .order_by(MapLayer.sort_order, MapLayer.id)
        .execution_options(populate_existing=True)
    )
    layers = [layer for layer, _ in reread.all()]
    expect_dataset_read(session, user, accessible_ids)
    await recheck_after_locks(session)
    # The DEM's row is not held, so it is read once the copy has nothing left
    # to wait on.
    terrain_config = project_terrain_config(
        source.terrain_config,
        await terrain_dataset_ids_visible_to(
            session, source.terrain_config, accessible_ids, user
        ),
    )
    copied_layers = {
        layer.id: uuid.uuid4() for layer in layers if layer.dataset_id in accessible_ids
    }
    new_map = Map(
        name=fork_name,
        description=source.description,
        # Notes are private to the source's owner, so only the owner's fork keeps them.
        notes=source.notes if source.created_by == user.id else None,
        center_lng=source.center_lng,
        center_lat=source.center_lat,
        zoom=source.zoom,
        bearing=source.bearing,
        pitch=source.pitch,
        basemap_style=source.basemap_style,
        show_basemap_labels=source.show_basemap_labels,
        show_attribute_table=source.show_attribute_table,
        basemap_config=source.basemap_config,
        # The fork's owner may not see the source's DEM, and every later read of
        # the fork would return the id stored here.
        terrain_config=terrain_config,
        # Widgets follow their layers, so one on a layer the fork skips goes too.
        dashboard_config=fork_dashboard(source.dashboard_config, copied_layers),
        bookmarks=source.bookmarks,
        plugins=source.plugins,
        legend_title=source.legend_title,
        thumbnail_uri=None,
        visibility="private",
        forked_from=source.id,
        created_by=user.id,
    )
    session.add(new_map)
    await session.flush()

    excluded_count = 0
    for layer in layers:
        if layer.id not in copied_layers:
            excluded_count += 1
            continue
        new_layer = MapLayer(
            id=copied_layers[layer.id],
            map_id=new_map.id,
            dataset_id=layer.dataset_id,
            sort_order=layer.sort_order,
            visible=layer.visible,
            opacity=layer.opacity,
            paint=layer.paint,
            layout=layer.layout,
            layer_type=layer.layer_type,
            display_name=layer.display_name,
            filter=layer.filter,
            label_config=layer.label_config,
            popup_config=layer.popup_config,
            style_config=layer.style_config,
            show_in_legend=layer.show_in_legend,
        )
        session.add(new_layer)

    await session.flush()
    layer_rows = await _fetch_layer_rows_ordered(session, new_map.id)
    forked_name, owner_username, _ = await _resolve_save_response_metadata(
        session, new_map
    )
    return new_map, layer_rows, forked_name, owner_username, excluded_count
