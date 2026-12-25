"""Map sharing, public viewer, and dataset-in-use helpers."""

import hashlib
import math
import secrets
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, status
from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    any_,
    bindparam,
    cast,
    column,
    exists,
    func,
    literal,
    nulls_last,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.geo import extent_to_bbox
from app.core.identity import Identity
from app.core.record_types import RASTER_FAMILY_RECORD_TYPES
from app.core.tile_scope import tile_template_query, versioned_raster_tile_template
from app.core.text import escape_ilike
from app.modules.auth.models import User
from app.modules.catalog.authorization import (
    ANONYMOUS_MAP_VISIBILITIES,
    RESTRICTED_MAP_VISIBILITY,
    SIGNED_IN_MAP_VISIBILITIES,
    _own_binds,
    map_group_member,
    answers_audience_questions,
    apply_map_visibility_filter,
    apply_visibility_filter,
    audience_admits,
    readable_columns,
    visible_extent_column,
)
from app.modules.catalog.datasets.domain.models import (
    AttributeMetadata,
    Dataset,
    DatasetGrant,
    Record,
)
from app.modules.catalog.maps.models import (
    Map,
    MapLayer,
    MapShareToken,
)
from app.modules.catalog.maps.planned_sharing import planned_maps, planned_reach
from app.modules.catalog.maps.sharing import readable_thumbnail_urls
from app.modules.catalog.maps.sharing_policy import (
    ShareExpirationPresetDays,
    resolve_share_expiration as _resolve_share_expiration,
)
from app.modules.catalog.maps.service_crud import maps_with_dashboards
from app.modules.catalog.maps.service_layers import (
    lock_map_layers,
    lock_maps_for_admin_write,
)
from app.modules.catalog.maps.service_shared import (
    LayerRow,
    _extract_dem_vertical_units,
    map_creator_fields,
    readable_dataset_ids,
)
from app.modules.catalog.write_recheck import recheck_after_locks
from app.modules.catalog.maps.dashboard import render_dashboard
from app.modules.catalog.maps.style_json import project_terrain_config
from app.modules.embed_tokens.service import (
    list_embed_tokens,
    resolve_embed_scope_for_map,
)
from app.modules.embed_tokens.sharing import (
    active_embed_count_subquery,
    get_active_allowed_origins,
)
from app.platform.epoch_units import epoch_units_apply
from app.platform.extensions import (
    RecordAudience,
    RecordAudienceQuery,
    get_catalog_port,
    get_permission_extension,
)

if TYPE_CHECKING:
    from fastapi import Request


async def validate_public_visibility(
    session: AsyncSession, map_id: uuid.UUID, reader: Identity
) -> list[str]:
    """Return names of this map's non-public datasets that ``reader`` can read.

    Empty = OK to publish. A dataset map reads hide from the reader doesn't
    count: public reads leave its layer out as well.
    """
    stmt = (
        select(Record.title, Dataset.id)
        .select_from(MapLayer)
        .join(Dataset, MapLayer.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(MapLayer.map_id == map_id)
        .where(or_(Record.visibility != "public", Record.record_status != "published"))
    )
    rows = (await session.execute(stmt)).all()
    readable = await readable_dataset_ids(session, {row[1] for row in rows}, reader)
    return [row[0] for row in rows if row[1] in readable]


async def _reject_non_public_datasets(
    db: AsyncSession, map_obj: Map, reader: Identity
) -> None:
    """Raise 400 when a public map has a non-public dataset ``reader`` can read.

    Publishing runs the same check, but a map that is already public only
    meets it again when its layers change.
    """
    if map_obj.visibility != "public":
        return
    non_public = await validate_public_visibility(db, map_obj.id, reader)
    if non_public:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "A public map can't contain non-public datasets",
                "datasets": ", ".join(non_public),
            },
        )


async def _lost_readers(
    session: AsyncSession,
    before: RecordAudience,
    after: RecordAudience,
    regrant: Callable[[], Awaitable[object]] | None = None,
) -> ColumnElement[bool]:
    """A predicate over ``User``: an active account this change cuts out.

    A narrower audience isn't someone losing access, so this names who stands
    in the cut part (both narrowing directions need that).

    The before/after difference, not a hand-excluded named slice, makes
    exclusions follow the authority's policy rather than a hardcoded "admin"
    bypass.

    Authentication is checked against the map's audience, not the dataset's:
    pending, suspended and deactivated accounts aren't in it, mirroring
    `auth/dependencies.py`'s check on both columns.

    ``IS NOT false``/``IS NOT true``: a NULL in a WHERE would silently drop
    accounts the authority can't classify.

    ``regrant`` changes the dataset's grants between the two reads, so the
    readers before it are kept by id.
    """
    active = and_(User.is_active.is_(True), User.status == "active")
    if regrant is None:
        kept = _own_binds(before.users, "before_").is_not(False)
    else:
        readers = list(
            await session.scalars(
                select(User.id).where(active).where(before.users.is_not(False))
            )
        )
        await regrant()
        ids = bindparam("readers", readers, type_=ARRAY(PG_UUID(as_uuid=True)))
        kept = User.id == any_(ids)
    return and_(active, kept, _own_binds(after.users, "after_").is_not(True))


def _stated(group_ids: Collection[uuid.UUID] | None) -> frozenset[uuid.UUID] | None:
    return None if group_ids is None else frozenset(group_ids)


async def find_maps_broken_by_dataset_visibility(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    *,
    old_visibility: str,
    new_visibility: str,
    record_status: str,
    new_record_status: str | None = None,
    record_id: uuid.UUID,
    owner_id: uuid.UUID | None,
    regrant: Callable[[], Awaitable[object]] | None = None,
    group_ids: Collection[uuid.UUID] | None = None,
    group_ids_before: Collection[uuid.UUID] | None = None,
) -> list[dict[str, str]]:
    """Ids and names of the owner's shared maps that work at ``old_visibility`` and
    ``record_status`` and would not at ``new_visibility`` and
    ``new_record_status`` (default: unchanged). A restricted map counts when a
    member of one of its groups would lose the layer.

    Only maps the dataset's owner (``owner_id``) created count, and only while
    the owner can read the dataset. Other users' maps lose the layer instead,
    since every map read authorizes each layer against the dataset.

    The audiences come from the permission authority, so an overlay's own
    policy decides who would be stranded. An authority that can't answer
    (:func:`answers_audience_questions`) gets all of the owner's shared maps,
    unless only the status of an unpublished record changes.

    ``regrant``, when given, changes the dataset's grants as well. It runs at
    most once, between reading who could read before and after; a caller
    runs it if this didn't. ``group_ids`` instead states the group grants the
    change leaves, and ``group_ids_before`` those it starts from (None reads
    the stored ones), which are judged without being written.

    Inside ``judging_maps_as``, a publish's dry run, the maps it names are
    judged at the sharing planned for them.
    """
    planned = planned_maps(session)
    stmt = (
        select(Map.id, Map.name)
        .select_from(MapLayer)
        .join(Map, MapLayer.map_id == Map.id)
        .where(MapLayer.dataset_id == dataset_id)
        .where(Map.created_by == owner_id)
        .where(
            Map.visibility.in_((*SIGNED_IN_MAP_VISIBILITIES, RESTRICTED_MAP_VISIBILITY))
        )
    )
    if planned:
        stmt = stmt.where(
            Map.id.not_in(
                [i for i, sharing in planned.items() if sharing.visibility == "private"]
            )
        )
    new_record_status = new_record_status or record_status
    permission = get_permission_extension()
    answers = answers_audience_questions(permission)
    # A no-op change strands nobody for any authority, and a round-tripped
    # record resubmits the same visibility. Without an answer, only a status
    # change that leaves published is taken to narrow.
    same_grants = (
        old_visibility == new_visibility
        and regrant is None
        and _stated(group_ids) == _stated(group_ids_before)
    )
    strands_nobody = same_grants and (
        record_status == new_record_status
        or (not answers and record_status != "published")
    )
    if (
        strands_nobody
        or owner_id is None
        or (await session.execute(stmt.limit(1))).first() is None
    ):
        return []
    if answers:
        query = RecordAudienceQuery(
            dataset_id=dataset_id,
            record_id=record_id,
            owner_id=owner_id,
            visibility=old_visibility,
            record_status=record_status,
            group_ids=_stated(group_ids_before),
        )
        before = await permission.record_audience(query, User, grant_cls=DatasetGrant)
        after = await permission.record_audience(
            replace(
                query,
                visibility=new_visibility,
                record_status=new_record_status,
                group_ids=_stated(group_ids),
            ),
            User,
            grant_cls=DatasetGrant,
        )
        # Asked per audience: a public map losing a public dataset strands
        # anonymous visitors even when an internal map's viewers all hold grants.
        lost = await _lost_readers(session, before, after, regrant)
        signed_in_stranded = await session.scalar(select(exists().where(lost)))
        anonymous_stranded = before.includes_anonymous and not after.includes_anonymous
        # Who a map reaches is core's rule, not the permission seam's, and a
        # private map reaches nobody beyond its owner, so it is never stranded.
        if signed_in_stranded:
            member_lost = (
                select(User.id).where(lost).where(map_group_member(Map.id, User.id))
            ).exists()
            reached = or_(
                Map.visibility.in_(SIGNED_IN_MAP_VISIBILITIES),
                and_(Map.visibility == RESTRICTED_MAP_VISIBILITY, member_lost),
            )
        elif anonymous_stranded:
            reached = Map.visibility.in_(ANONYMOUS_MAP_VISIBILITIES)
        else:
            return []
        if planned:
            # A planned map is never public, so only signed-in readers count.
            reached = or_(
                and_(Map.id.not_in(list(planned)), reached),
                planned_reach(planned, select(User.id).where(lost), User.id),
            )
        admitted = replace(before, users=_own_binds(before.users, "admits_"))
        stmt = stmt.where(audience_admits(admitted, owner_id)).where(reached)
    result = await session.execute(stmt)
    return [{"id": str(map_id), "name": name} for map_id, name in result.all()]


async def find_embedded_maps_using_dataset(
    session: AsyncSession, dataset_id: uuid.UUID, *, owner_id: uuid.UUID | None
) -> list[dict[str, str]]:
    """Ids and names of the owner's maps that show the dataset and hold an
    active, unexpired embed token whose scope includes it. Deleting the dataset
    strands them whatever its visibility: a token also serves private datasets."""
    if owner_id is None:
        return []
    stmt = (
        select(Map.id, Map.name)
        .select_from(MapLayer)
        .join(Map, MapLayer.map_id == Map.id)
        .where(MapLayer.dataset_id == dataset_id)
        .where(Map.created_by == owner_id)
        .distinct()
    )
    now = datetime.now(timezone.utc)
    return [
        {"id": str(map_id), "name": name}
        for map_id, name in (await session.execute(stmt)).all()
        if any(
            token.is_active
            and token.expires_at > now
            and str(dataset_id) in (token.scoped_dataset_ids or [])
            for token in await list_embed_tokens(session, map_id)
        )
    ]


async def create_share_token(
    session: AsyncSession,
    map_id: uuid.UUID,
    created_by: uuid.UUID,
    expires_at: datetime | None = None,
    expires_in_days: ShareExpirationPresetDays | int | None = None,
) -> MapShareToken:
    """Create a share token for a map. Does NOT commit.

    A live link is reused, under its token and expiry. A revoked or expired
    one gets a new token, and an expiry that has passed is cleared unless the
    call sets one. The raw token of a new or replaced link is left on the
    returned object as ``_raw_token``.
    """
    resolved_expiration = _resolve_share_expiration(expires_at, expires_in_days)
    await lock_map_layers(session, map_id)
    await recheck_after_locks(session)
    # Read under the lock: a change to private may have committed since the
    # caller's own check.
    visibility = await session.scalar(select(Map.visibility).where(Map.id == map_id))
    visible_creator_id = await session.scalar(
        select(User.id).where(User.id == created_by)
    )
    if visibility is None or visible_creator_id is None:
        raise ValueError("Map not found")
    if visibility not in ANONYMOUS_MAP_VISIBILITIES:
        raise ValueError("Map must be public before sharing")

    existing = await session.execute(
        select(MapShareToken)
        .join(Map, MapShareToken.map_id == Map.id)
        .where(MapShareToken.map_id == map_id)
    )
    token_obj = existing.scalar_one_or_none()
    if token_obj is not None:
        requested = expires_at is not None or expires_in_days is not None
        # Judged on the stored expiry: a new one must not revive a lapsed token.
        lapsed = token_obj.expires_at is not None and token_obj.expires_at < (
            datetime.now(timezone.utc)
        )
        if requested:
            token_obj.expires_at = resolved_expiration
        if not token_obj.is_active or lapsed:
            # A link that isn't live is replaced, never revived under its old
            # token or with an expiry that has already passed.
            if lapsed and not requested:
                token_obj.expires_at = None
            token_obj.is_active = True
            # 32 bytes (256 bits), as for embed tokens. Existing 16-byte
            # tokens still validate: the lookup is by sha256 hash.
            raw_token = secrets.token_urlsafe(32)
            token_obj.token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            token_obj.token_hint = raw_token[:8]
            token_obj._raw_token = raw_token  # transient, not persisted
        return token_obj
    raw_token = secrets.token_urlsafe(32)
    token_obj = MapShareToken(
        map_id=map_id,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        token_hint=raw_token[:8],
        created_by=visible_creator_id,
        expires_at=resolved_expiration,
    )
    token_obj._raw_token = raw_token  # transient, not persisted
    session.add(token_obj)
    await session.flush()
    return token_obj


async def update_share_token(
    session: AsyncSession,
    map_id: uuid.UUID,
    expires_at: datetime | None,
    expires_in_days: ShareExpirationPresetDays | int | None = None,
) -> MapShareToken | None:
    """Update expiration on the active share token for a map. Returns None if no active token."""
    resolved_expiration = _resolve_share_expiration(expires_at, expires_in_days)
    await lock_map_layers(session, map_id)
    await recheck_after_locks(session)
    result = await session.execute(
        select(MapShareToken)
        .join(Map, MapShareToken.map_id == Map.id)
        .where(
            MapShareToken.map_id == map_id,
            MapShareToken.is_active.is_(True),
        )
    )
    token_obj = result.scalar_one_or_none()
    if token_obj is None:
        return None
    token_obj.expires_at = resolved_expiration
    return token_obj


async def get_active_share_token(
    session: AsyncSession,
    map_id: uuid.UUID,
) -> MapShareToken | None:
    """Return the active share token for a map, or None if no active token exists."""
    result = await session.execute(
        select(MapShareToken)
        .join(Map, MapShareToken.map_id == Map.id)
        .where(
            MapShareToken.map_id == map_id,
            MapShareToken.is_active.is_(True),
        )
    )
    return result.scalar_one_or_none()


async def _validate_share_token(
    session: AsyncSession,
    token: str,
) -> MapShareToken | None | str:
    """Look up and validate a share token.

    Returns the MapShareToken on success, ``"expired"`` if revoked/expired,
    or ``None`` if the token does not exist.
    """
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    result = await session.execute(
        select(MapShareToken)
        .join(Map, MapShareToken.map_id == Map.id)
        .where(MapShareToken.token_hash == token_hash)
    )
    token_obj = result.scalar_one_or_none()
    if token_obj is None:
        return None
    if not token_obj.is_active:
        return "expired"
    if token_obj.expires_at is not None and token_obj.expires_at < datetime.now(
        timezone.utc
    ):
        return "expired"
    return token_obj


# Per dataset, the most value-label JSON (as PostgreSQL writes it) a shared map
# carries. A dataset whose exposed columns hold more than this gets none, so a
# very wide coded domain cannot inflate every embed load; the popup then shows
# the raw codes.
SHARED_VALUE_LABELS_MAX_BYTES = 64 * 1024


def _exposed_pairs(pairs: list[tuple[uuid.UUID, str]]):
    """The (dataset, field) pairs as one relation, from two array parameters.

    Two bind parameters whatever the number of pairs, so a map with many wide
    layers stays under the driver's parameter limit.
    """
    return (
        func.unnest(
            literal([dataset_id for dataset_id, _ in pairs], ARRAY(PG_UUID)),
            literal([name for _, name in pairs], ARRAY(Text)),
        )
        .table_valued(column("dataset_id", PG_UUID), column("field_name", Text))
        .render_derived()
    )


async def _attribute_display_by_dataset(
    session: AsyncSession, exposed: dict[uuid.UUID, set[str]]
) -> dict[uuid.UUID, dict[str, dict]]:
    """Current titles, roles and value labels of the exposed columns, by dataset.

    ``exposed`` holds the column names each authorized dataset's layers show.
    The labels' size is measured in SQL first, and only a dataset within
    ``SHARED_VALUE_LABELS_MAX_BYTES`` has its labels read; an oversized one
    keeps its titles.
    """
    pairs = [
        (dataset_id, name) for dataset_id, names in exposed.items() for name in names
    ]
    if not pairs:
        return {}
    exposed_pairs = _exposed_pairs(pairs)
    in_scope = (
        AttributeMetadata.dataset_id == exposed_pairs.c.dataset_id,
        AttributeMetadata.field_name == exposed_pairs.c.field_name,
        AttributeMetadata.is_current.is_(True),
    )
    rows = await session.execute(
        select(
            AttributeMetadata.dataset_id,
            AttributeMetadata.field_name,
            AttributeMetadata.title,
            AttributeMetadata.semantic_role,
            AttributeMetadata.units,
            AttributeMetadata.data_type,
            func.coalesce(
                func.octet_length(cast(AttributeMetadata.value_labels, Text)), 0
            ),
        ).where(
            *in_scope,
            or_(
                and_(
                    AttributeMetadata.title.is_not(None),
                    AttributeMetadata.title != "",
                ),
                AttributeMetadata.semantic_role.is_not(None),
                AttributeMetadata.value_labels.is_not(None),
            ),
        )
    )
    display: dict[uuid.UUID, dict[str, dict]] = {}
    label_bytes: dict[uuid.UUID, int] = {}
    labelled: set[tuple[uuid.UUID, str]] = set()
    for dataset_id, field_name, title, role, units, data_type, size in rows.all():
        if title:
            display.setdefault(dataset_id, {}).setdefault(field_name, {})["title"] = (
                title
            )
        if role:
            # The popup reads a year or an id without digit grouping.
            display.setdefault(dataset_id, {}).setdefault(field_name, {})[
                "semantic_role"
            ] = role
            if epoch_units_apply(data_type, role, units):
                # Other units are free text and stay out of a public response.
                display[dataset_id][field_name]["units"] = units
        if size:
            labelled.add((dataset_id, field_name))
            label_bytes[dataset_id] = label_bytes.get(dataset_id, 0) + size
    within_budget = [
        pair
        for pair in labelled
        if label_bytes[pair[0]] <= SHARED_VALUE_LABELS_MAX_BYTES
    ]
    if within_budget:
        readable = _exposed_pairs(within_budget)
        label_rows = await session.execute(
            select(
                AttributeMetadata.dataset_id,
                AttributeMetadata.field_name,
                AttributeMetadata.value_labels,
            ).where(
                AttributeMetadata.dataset_id == readable.c.dataset_id,
                AttributeMetadata.field_name == readable.c.field_name,
                AttributeMetadata.is_current.is_(True),
                AttributeMetadata.value_labels.is_not(None),
            )
        )
        for dataset_id, field_name, value_labels in label_rows.all():
            if value_labels:
                display.setdefault(dataset_id, {}).setdefault(field_name, {})[
                    "value_labels"
                ] = value_labels
    return display


def _column_info_with_display(
    column_info: list | None, display: dict[str, dict] | None
) -> list | None:
    """Attach each exposed column's title, role and labels; others add nothing."""
    if not column_info or not display:
        return column_info
    return [
        {**col, **display[col["name"]]}
        if isinstance(col, dict) and col.get("name") in display
        else col
        for col in column_info
    ]


async def with_attribute_display(
    session: AsyncSession, layer_rows: list[LayerRow]
) -> list[LayerRow]:
    """``layer_rows`` with each column's current attribute title, role and
    value labels, as a shared map's layers carry them."""
    exposed: dict[uuid.UUID, set[str]] = {}
    for row in layer_rows:
        exposed.setdefault(row.layer.dataset_id, set()).update(
            col["name"]
            for col in row.column_info or []
            if isinstance(col, dict) and isinstance(col.get("name"), str)
        )
    display = await _attribute_display_by_dataset(session, exposed)
    return [
        row._replace(
            column_info=_column_info_with_display(
                row.column_info, display.get(row.layer.dataset_id)
            )
        )
        for row in layer_rows
    ]


def _shared_camera(map_obj: Map) -> dict[str, Any]:
    """The stored center and zoom, or world defaults for a map without them.

    A stored 0 is a real view (the equator, zoom 0), so only None or a
    non-finite center falls back.
    """
    center_ok = (
        map_obj.center_lng is not None
        and map_obj.center_lat is not None
        and math.isfinite(map_obj.center_lng)
        and math.isfinite(map_obj.center_lat)
    )
    return {
        "center_lng": map_obj.center_lng if center_ok else 0.0,
        "center_lat": map_obj.center_lat if center_ok else 0.0,
        "zoom": 2.0 if map_obj.zoom is None else map_obj.zoom,
        "has_saved_view": center_ok and map_obj.zoom is not None,
    }


def _build_shared_layer_dict(
    layer: MapLayer,
    ds_name: str | None,
    ds_geom_type: str | None,
    ds_table_name: str | None,
    ds_column_info: list | None,
    ds_visibility: str | None,
    ds_record_type: str | None,
    ds_is_3d: bool | None,
    ds_feature_count: int | None,
    ds_is_dem: bool | None,
    ds_dem_vertical_units: str | None,
    ds_tile_version: int | None,
    ds_publication_version: int | None,
    ds_attribution: str | None,
    ds_extent: object | None,
    ds_tile_columns: list[str] | None = None,
) -> tuple[dict, bool]:
    """Build a shared-layer response dict from a joined layer row.

    Returns ``(layer_dict, is_non_public)``.
    """
    is_public = ds_visibility == "public"
    if ds_record_type in RASTER_FAMILY_RECORD_TYPES:
        tile_url = versioned_raster_tile_template(
            layer.dataset_id, ds_tile_version, ds_publication_version
        )
    else:
        # No `/tiles/public/...` route exists: the single `/tiles` catch-all
        # does its own auth check (visibility + HMAC-or-anonymous), so every
        # consumer uses one URL. This template is unsigned, so `pv` alone
        # carries the publication counter a shared cache keys on.
        tile_url = f"/tiles/data.{ds_table_name}/{{z}}/{{x}}/{{y}}.pbf" + (
            tile_template_query(None, ds_publication_version)
        )
    return {
        "id": str(layer.id),
        "dataset_id": str(layer.dataset_id),
        "dataset_name": ds_name,
        "display_name": layer.display_name,
        "table_name": ds_table_name,
        "geometry_type": ds_geom_type,
        "column_info": ds_column_info,
        "sort_order": layer.sort_order,
        "visible": layer.visible,
        "opacity": layer.opacity,
        "paint": layer.paint,
        "layout": layer.layout,
        "layer_type": layer.layer_type or "vector_geolens",
        "dataset_record_type": ds_record_type,
        "filter": layer.filter,
        "label_config": layer.label_config,
        "popup_config": layer.popup_config,
        "style_config": layer.style_config,
        "show_in_legend": layer.show_in_legend,
        "tile_url": tile_url,
        "is_dem": bool(ds_is_dem) if ds_is_dem else None,
        "dem_vertical_units": ds_dem_vertical_units,
        "is_3d": bool(ds_is_3d) if ds_is_3d else None,
        "feature_count": ds_feature_count,
        # `_v=` cache-buster input.
        "tile_version": ds_tile_version,
        # Credit line for the attribution control. Not gated on `is_public`:
        # a layer reaching this builder is already authorized, and the
        # source's display obligation applies regardless.
        "dataset_attribution": ds_attribution,
        # Not gated on `is_public`, for the same reason as dataset_attribution.
        "dataset_extent_bbox": extent_to_bbox(ds_extent),
        "dataset_tile_columns": ds_tile_columns,
    }, not is_public


async def get_shared_map(
    session: AsyncSession,
    token: str,
    user: Identity | None = None,
    user_roles: set[str] | None = None,
    embed_token: str | None = None,
    request: "Request | None" = None,
) -> tuple[dict, list[dict], list[str] | None, bool] | str | None:
    """Fetch a shared map by token.

    Returns (map_dict, layers, allowed_origins, embed_authorized) on
    success; "expired" if expired/revoked; None if not found.
    ``embed_authorized`` is True only when ``embed_token`` resolved to a
    non-empty scope (#1518 fail-closed rule). ``allowed_origins`` is the
    active EmbedToken.allowed_origins (None and [] distinguish no token from
    no origins); callers emit a CSP frame-ancestors header from it.

    Visibility: anonymous sees public datasets only; authenticated sees what
    ``apply_visibility_filter()`` allows. A valid ``embed_token`` additionally
    includes layers in its scoped snapshot, since embed tokens are a
    private-dataset capability.

    Tile URLs: vector uses /tiles/data.{table_name}/...; raster uses
    /raster-tiles/{dataset_id}/tiles/... (separate router).
    """
    if user_roles is None:
        user_roles = set()

    token_obj = await _validate_share_token(session, token)
    if token_obj is None:
        return None
    if isinstance(token_obj, str):
        return token_obj  # "expired"

    embed_scope: set[uuid.UUID] = set()
    if embed_token:
        embed_scope = await resolve_embed_scope_for_map(
            session, embed_token, token_obj.map_id, request
        )

    # The router emits a per-token frame-ancestors CSP header from these
    # origins. The query lives behind the embed-tokens seam.
    allowed_origins: list[str] | None = await get_active_allowed_origins(
        session, token_obj.map_id
    )

    RasterAsset = get_catalog_port().raster_asset_orm_class()

    # Read wide map fields once in the request snapshot, including when no
    # layers are visible. Private builder notes never cross the connection.
    map_stmt = (
        select(Map)
        .where(Map.id == token_obj.map_id)
        .options(
            load_only(
                Map.name,
                Map.description,
                Map.center_lng,
                Map.center_lat,
                Map.zoom,
                Map.bearing,
                Map.pitch,
                Map.basemap_style,
                Map.show_basemap_labels,
                Map.show_attribute_table,
                Map.basemap_config,
                Map.terrain_config,
                Map.dashboard_config,
                Map.bookmarks,
                Map.legend_title,
                raiseload=True,
            )
        )
    )
    map_row = await session.scalar(apply_map_visibility_filter(map_stmt, None, False))
    if map_row is None:
        return None

    base_stmt = (
        select(
            MapLayer,
            Record.title,
            Dataset.geometry_type,
            Dataset.table_name,
            Dataset.column_info,
            Record.visibility,
            Record.record_type,
            Dataset.is_3d,
            Dataset.feature_count,
            RasterAsset.is_dem,
            RasterAsset.band_info,
            # tile_version reads the dedicated URL cache-buster: current_version
            # only changes on reupload, so feature edits and column DDL would
            # never roll the _v= param (stale CDN/browser tiles).
            Dataset.tile_cache_version,
            Dataset.publication_version,
            Record.attribution,
            visible_extent_column(user, user_roles),
            Dataset.tile_columns,
        )
        .join(Map, Map.id == MapLayer.map_id)
        .join(Dataset, MapLayer.dataset_id == Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .outerjoin(RasterAsset, RasterAsset.dataset_id == Dataset.id)
        .where(MapLayer.map_id == token_obj.map_id)
        .order_by(MapLayer.sort_order, MapLayer.id)  # Deterministic tie-break
    )
    base_stmt = apply_map_visibility_filter(base_stmt, None, False)
    stmt = apply_visibility_filter(base_stmt, user, user_roles, Record, DatasetGrant)
    layer_result = await session.execute(stmt)
    layer_rows = list(layer_result.all())

    # All layers of a readable dataset are already present. Only a dataset
    # admitted solely by the token needs its columns restricted.
    embed_only = embed_scope - {row[0].dataset_id for row in layer_rows}
    if embed_only:
        embed_stmt = base_stmt.where(Dataset.id.in_(embed_only))
        layer_rows.extend((await session.execute(embed_stmt)).all())
        layer_rows.sort(key=lambda row: (row[0].sort_order, row[0].id))

    has_non_public = False
    layers = []
    visible_dataset_ids: set[str] = set()
    column_info_by_layer: dict[uuid.UUID, list | None] = {}
    exposed: dict[uuid.UUID, set[str]] = {}
    for row in layer_rows:
        layer = row[0]
        columns = row.column_info
        allowed = readable_columns(row, embed_authorized=layer.dataset_id in embed_only)
        if allowed is not None:
            names = set(allowed)
            columns = [
                c
                for c in columns or []
                if isinstance(c, dict) and c.get("name") in names
            ]
        column_info_by_layer[layer.id] = columns
        exposed.setdefault(layer.dataset_id, set()).update(
            col["name"]
            for col in columns or []
            if isinstance(col, dict) and isinstance(col.get("name"), str)
        )
    attribute_display = await _attribute_display_by_dataset(session, exposed)
    for (
        layer,
        ds_name,
        ds_geom_type,
        ds_table_name,
        _ds_column_info,
        ds_visibility,
        ds_record_type,
        ds_is_3d,
        ds_feature_count,
        ds_is_dem,
        ds_band_info,
        ds_tile_version,
        ds_publication_version,
        ds_attribution,
        ds_extent,
        ds_tile_columns,
    ) in layer_rows:
        layer_dict, is_non_public = _build_shared_layer_dict(
            layer,
            ds_name,
            ds_geom_type,
            ds_table_name,
            _column_info_with_display(
                column_info_by_layer[layer.id],
                attribute_display.get(layer.dataset_id),
            ),
            ds_visibility,
            ds_record_type,
            ds_is_3d,
            ds_feature_count,
            ds_is_dem,
            _extract_dem_vertical_units(ds_band_info),
            ds_tile_version,
            ds_publication_version,
            ds_attribution,
            ds_extent,
            ds_tile_columns,
        )
        if is_non_public:
            has_non_public = True
        # Every layer_row already passed authorization (filter or embed
        # scope); this tracks dataset ids to strip a terrain binding whose DEM
        # is absent.
        visible_dataset_ids.add(str(layer.dataset_id))
        layers.append(layer_dict)

    terrain_config = project_terrain_config(map_row.terrain_config, visible_dataset_ids)
    map_data = {
        "name": map_row.name,
        "description": map_row.description,
        **_shared_camera(map_row),
        "bearing": map_row.bearing,
        "pitch": map_row.pitch,
        "basemap_style": map_row.basemap_style,
        "show_basemap_labels": map_row.show_basemap_labels,
        "show_attribute_table": map_row.show_attribute_table,
        "basemap_config": map_row.basemap_config,
        "terrain_config": terrain_config,
        "dashboard_config": render_dashboard(
            map_row.dashboard_config, [layer["id"] for layer in layers]
        ),
        "bookmarks": map_row.bookmarks or [],
        "has_non_public_layers": has_non_public,
        "legend_title": map_row.legend_title,
    }

    return map_data, layers, allowed_origins, bool(embed_scope)


# Nullable sort fields: `creator` is null on a deleted owner (SET NULL),
# `expires_at` for a missing/never-expiring link (outer join). Postgres
# puts NULLs first on DESC, which would top a descending "Expires" view.
_NULLABLE_SHARE_TOKEN_SORT_FIELDS = frozenset({"creator", "expires_at"})


def _share_token_ordering(
    sort: str, order: str, *, share: Any, embed_count: Any
) -> list[Any]:
    """Resolve a published-maps sort key/direction pair to ORDER BY clauses.

    Inner half of a two-layer allowlist; the outer half is the
    ShareTokenSortField Literal in admin/schemas.py, enforced by FastAPI at
    the boundary. A dict lookup, so a caller-supplied string never reaches SQL
    as text, and an unmapped key raises rather than silently degrading.

    `share`/`embed_count` are per-call constructs (an alias over a DISTINCT ON
    subquery, a COALESCE over an aggregate), so they are passed in.
    """
    columns = {
        "map_name": Map.name,
        "created_at": Map.created_at,
        "creator": User.username,
        "expires_at": share.expires_at,
        # The COALESCE'd count the cell renders: the raw aggregate is NULL
        # with no active token, which would sort those maps at an end. Range
        # is 0 or 1 (uq_embed_tokens_one_active_per_map).
        "embed_token_count": embed_count,
    }
    column = columns.get(sort)
    if column is None:
        raise ValueError(f"Unsupported sort field: {sort!r}")
    if order not in ("asc", "desc"):
        raise ValueError(f"Unsupported sort order: {order!r}")

    clause = column.desc() if order == "desc" else column.asc()
    if sort in _NULLABLE_SHARE_TOKEN_SORT_FIELDS:
        clause = nulls_last(clause)

    # Map.id is the unique tiebreak: every sortable column admits duplicates,
    # and OFFSET paging over a non-unique key can return a row on two
    # consecutive pages.
    return [clause, Map.id]


async def list_share_tokens(
    session: AsyncSession,
    skip: int = 0,
    limit: int = 50,
    search: str | None = None,
    status_filter: str | None = None,
    sort: str = "created_at",
    order: str = "desc",
) -> tuple[list[dict], int]:
    """List published (``visibility='public'``) maps, and every other map an
    active embed token still opens, with their latest share-link status and
    active embed-token count, for the admin "Published Maps" view.

    Every public map appears even without a share link: the query is keyed on
    ``Map``, LEFT JOINed to the latest share token per map. Maps without a
    link carry null ``id``/``token``/``is_active``, but ``created_at`` and
    ``created_by`` are still the map's.

    ``sort`` must be a key of the _share_token_ordering allowlist, ``order``
    asc/desc; anything else raises ValueError. Link status is not sortable:
    it's derived in Python from is_active/expires_at against now(), which the
    listing has no CASE for.
    """
    from sqlalchemy.orm import aliased
    from sqlalchemy.sql import ColumnElement

    # Most-recent share token per map (DISTINCT ON map_id, preferring an
    # active token, then newest). map_id has no unique constraint, so a map
    # may have several historical tokens.
    latest_token_sub = (
        select(MapShareToken)
        .order_by(
            MapShareToken.map_id,
            MapShareToken.is_active.desc(),
            MapShareToken.created_at.desc(),
        )
        .distinct(MapShareToken.map_id)
        .subquery()
    )
    share = aliased(MapShareToken, latest_token_sub)

    embed_count_sub = active_embed_count_subquery()
    # Shared by the SELECT list and the ORDER BY, so the displayed number is
    # the one ordered by.
    embed_count = func.coalesce(embed_count_sub.c.embed_count, 0)

    # Scope to maps that open without an account; the status filter narrows on
    # the joined share-link state.
    conditions: list[ColumnElement[bool]] = [
        or_(Map.visibility.in_(ANONYMOUS_MAP_VISIBILITIES), embed_count > 0)
    ]
    if search:
        # lower() column + pattern to hit ix_maps_name_trgm (on lower(name)).
        conditions.append(
            func.lower(Map.name).like(f"%{escape_ilike(search)}%".lower(), escape="\\")
        )
    if status_filter == "active":
        conditions.append(share.is_active.is_(True))
        conditions.append(
            or_(
                share.expires_at.is_(None),
                share.expires_at > func.now(),
            )
        )
    elif status_filter == "expired":
        conditions.append(share.is_active.is_(True))
        conditions.append(share.expires_at <= func.now())
    elif status_filter == "revoked":
        conditions.append(share.is_active.is_(False))

    count_stmt = (
        select(func.count())
        .select_from(Map)
        .outerjoin(share, share.map_id == Map.id)
        .outerjoin(embed_count_sub, embed_count_sub.c.map_id == Map.id)
    )
    for cond in conditions:
        count_stmt = count_stmt.where(cond)
    total = (await session.execute(count_stmt)).scalar_one()

    stmt = (
        select(
            share.id.label("token_id"),
            share.token_hint.label("token_hint"),
            share.is_active.label("is_active"),
            share.expires_at.label("expires_at"),
            Map.id.label("map_id"),
            Map.name.label("map_name"),
            Map.created_at.label("map_created_at"),
            embed_count.label("embed_token_count"),
            User.username.label("creator_username"),
        )
        .select_from(Map)
        .outerjoin(share, share.map_id == Map.id)
        .outerjoin(User, Map.created_by == User.id)
        .outerjoin(embed_count_sub, embed_count_sub.c.map_id == Map.id)
        .order_by(
            *_share_token_ordering(sort, order, share=share, embed_count=embed_count)
        )
        .offset(skip)
        .limit(limit)
    )
    for cond in conditions:
        stmt = stmt.where(cond)
    result = await session.execute(stmt)
    rows = result.all()

    tokens = []
    for row in rows:
        tokens.append(
            {
                "id": row.token_id,
                "map_id": row.map_id,
                "map_name": row.map_name,
                "token": row.token_hint,
                "is_active": row.is_active,
                "expires_at": row.expires_at,
                "created_at": row.map_created_at,
                "created_by": row.creator_username,
                "embed_token_count": row.embed_token_count,
            }
        )
    return tokens, total


async def revoke_share_token(
    session: AsyncSession,
    token_id: uuid.UUID,
    *,
    actor: Identity | None = None,
) -> MapShareToken | None:
    """Soft-revoke a share token by setting is_active=False. Returns token if found, None otherwise.

    With ``actor``, an admin acting on someone else's map, the map's row is
    taken first and ``actor`` re-checked under it, before the token changes.
    """
    result = await session.execute(
        select(MapShareToken)
        .join(Map, MapShareToken.map_id == Map.id)
        .where(MapShareToken.id == token_id)
    )
    token_obj = result.scalar_one_or_none()
    if token_obj is None:
        return None
    if actor is not None:
        await lock_maps_for_admin_write(session, [token_obj.map_id], actor)
    token_obj.is_active = False
    return token_obj


async def get_maps_for_dataset(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    user: Identity | None = None,
    user_roles: set[str] | None = None,
    skip: int = 0,
    limit: int = 50,
) -> tuple[list[dict], int]:
    """Return maps containing a given dataset, filtered by RBAC visibility.

    - Admins see all maps.
    - Authenticated users see own + internal + public + restricted to their groups.
    - Anonymous (user is None) see public only.
    """
    user_id = user.id if user is not None else None
    if user_roles is None:
        user_roles = set()

    is_admin = "admin" in user_roles

    layer_count_sq = (
        select(
            MapLayer.map_id,
            func.count(MapLayer.id).label("layer_count"),
        )
        .group_by(MapLayer.map_id)
        .subquery()
    )

    stmt = (
        select(
            Map,
            func.coalesce(layer_count_sq.c.layer_count, 0).label("layer_count"),
            User.username.label("created_by_username"),
        )
        .join(MapLayer, Map.id == MapLayer.map_id)
        .outerjoin(layer_count_sq, Map.id == layer_count_sq.c.map_id)
        .outerjoin(User, Map.created_by == User.id)
        .where(MapLayer.dataset_id == dataset_id)
        .distinct(Map.id)
        .order_by(Map.id, Map.updated_at.desc())
    )

    # Same RBAC filter as list_maps.
    stmt = apply_map_visibility_filter(stmt, user_id, is_admin)

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await session.execute(count_stmt)).scalar() or 0

    stmt = stmt.offset(skip).limit(limit)
    result = await session.execute(stmt)
    rows = result.all()
    page = [row[0] for row in rows]
    thumbnail_urls = await readable_thumbnail_urls(session, page, user)
    dashboards = await maps_with_dashboards(session, page, user, user_roles)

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
                "layer_count": row[1],
                "has_dashboard": map_obj.id in dashboards,
                **map_creator_fields(map_obj, row[2], user),
                "created_at": map_obj.created_at,
                "updated_at": map_obj.updated_at,
            }
        )

    return maps, total


async def revoke_share_token_by_map(
    session: AsyncSession,
    map_id: uuid.UUID,
) -> bool:
    """Revoke all share tokens for a map. Returns True if any were revoked.

    Takes the map row lock first, so a caller that revokes the map's embed
    tokens afterwards does so only once the writer is re-checked.
    """
    await lock_map_layers(session, map_id)
    await recheck_after_locks(session)
    result = await session.execute(
        select(MapShareToken)
        .join(Map, MapShareToken.map_id == Map.id)
        .where(
            MapShareToken.map_id == map_id,
            MapShareToken.is_active.is_(True),
        )
    )
    tokens = result.scalars().all()
    if not tokens:
        return False
    for t in tokens:
        t.is_active = False
    return True
