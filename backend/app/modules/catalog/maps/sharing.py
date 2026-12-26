"""Stable map-owned query contracts for cross-domain sharing consumers.

Embed-token code uses these scalar/DTO helpers instead of importing catalog ORM
models. Keeping this module independent from the maps service facade also
prevents a maps-sharing/embed-token import cycle.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Literal, NamedTuple

from sqlalchemy import (
    Select,
    Text,
    Uuid,
    any_,
    cast,
    column,
    func,
    literal,
    or_,
    select,
    union,
    values,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.identity import Identity
from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY
from app.core.text import escape_ilike
from app.modules.auth.permissions import user_standing_columns
from app.modules.catalog.authorization import (
    ANONYMOUS_MAP_VISIBILITIES,
    RESTRICTED_MAP_VISIBILITY,
    _VRT_SOURCE_LINKS,
    apply_visibility_filter,
    get_user_roles,
    vrt_links_beyond_audience,
)
from app.modules.catalog.datasets.domain.models import Dataset, DatasetGrant, Record
from app.modules.catalog.link_preview import site_card_image_url
from app.modules.catalog.maps.models import Map, MapLayer
from app.core.public_urls import (
    get_public_api_url,
    join_public_url,
)

if TYPE_CHECKING:
    from starlette.requests import Request


class MapEmbedScope(NamedTuple):
    """Current layer snapshot and tenant binding for an embed token."""

    dataset_ids: tuple[uuid.UUID, ...]
    tenant_id: uuid.UUID | None


# The stamp a stored image's key carries: the datasets its map drew at
# upload, with the sources of each mosaic among them.
_FINGERPRINT_LENGTH = 16
_KEY_FINGERPRINT = re.compile(
    rf"-[0-9a-f]{{32}}-([0-9a-f]{{{_FINGERPRINT_LENGTH}}})\.[a-z]+$"
)


def image_fingerprint(
    dataset_ids: Iterable[uuid.UUID],
    source_digests: Mapping[uuid.UUID, str] | None = None,
) -> str:
    """A short, order-independent digest of a map's dataset set and, for each
    mosaic in it, the digest of its sources. A set with no mosaic hashes its
    ids alone."""
    parts = [",".join(sorted(str(dataset_id) for dataset_id in dataset_ids))]
    for mosaic, digest in sorted(
        (source_digests or {}).items(), key=lambda m: str(m[0])
    ):
        parts.append(f"{mosaic}:{digest}")
    joined = ";".join(parts)
    return hashlib.sha256(joined.encode()).hexdigest()[:_FINGERPRINT_LENGTH]


def captured_fingerprint(storage_key: str) -> str | None:
    """The fingerprint a stored image key carries; None for a key written
    before images were stamped."""
    match = _KEY_FINGERPRINT.search(storage_key)
    return match.group(1) if match else None


class _Drawn(NamedTuple):
    datasets: set[uuid.UUID]
    source_digests: dict[uuid.UUID, str]

    @property
    def fingerprint(self) -> str:
        return image_fingerprint(self.datasets, self.source_digests)


async def _datasets_drawn(
    session: AsyncSession, terrain_by_map: dict[uuid.UUID, object]
) -> dict[uuid.UUID, _Drawn]:
    """Each map's layer datasets plus its enabled terrain DEM, and an md5 of
    the sorted source ids of each mosaic among them, keyed by map id.

    A mosaic keeps its id when its sources change, so an image of it shows
    the sources it had when stored. A mosaic may have any number of sources,
    so they are digested in the database: one row per dataset a map draws.
    """
    drawn = {map_id: _Drawn(set(), {}) for map_id in terrain_by_map}
    shown = select(
        MapLayer.map_id.label("map_id"), MapLayer.dataset_id.label("dataset_id")
    ).where(MapLayer.map_id.in_(drawn))
    shown = shown.distinct()
    dems = []
    for map_id, terrain in terrain_by_map.items():
        terrain = terrain if isinstance(terrain, dict) else {}
        if terrain.get("enabled") and terrain.get("source_dataset_id"):
            dems.append((map_id, uuid.UUID(str(terrain["source_dataset_id"]))))
    if dems:
        dem_rows = values(
            column("map_id", Uuid), column("dataset_id", Uuid), name="dems"
        ).data(dems)
        shown = union(shown, select(dem_rows.c.map_id, dem_rows.c.dataset_id))
    shown_rows = shown.subquery()
    links = _VRT_SOURCE_LINKS
    # NULL for a dataset with no sources. Ordered as uuids, which is the order
    # of their text forms, whatever the database collation.
    digest = func.md5(
        func.string_agg(
            cast(links.c.source_dataset_id, Text),
            aggregate_order_by(literal(","), links.c.source_dataset_id),
        )
    )
    rows = await session.execute(
        select(shown_rows.c.map_id, shown_rows.c.dataset_id, digest)
        .select_from(
            shown_rows.outerjoin(
                links, links.c.vrt_dataset_id == shown_rows.c.dataset_id
            )
        )
        .group_by(shown_rows.c.map_id, shown_rows.c.dataset_id)
    )
    for map_id, dataset_id, sources in rows.all():
        drawn[map_id].datasets.add(dataset_id)
        if sources is not None:
            drawn[map_id].source_digests[dataset_id] = sources
    return drawn


async def current_image_fingerprint(session: AsyncSession, map_id: uuid.UUID) -> str:
    """The fingerprint of the datasets ``map_id`` draws now, with the
    sources of each mosaic among them.

    Reads terrain as a column, so an instance loaded earlier in the session
    can't stand in for the row.
    """
    terrain = await session.scalar(select(Map.terrain_config).where(Map.id == map_id))
    drawn = await _datasets_drawn(session, {map_id: terrain})
    return drawn[map_id].fingerprint


StoredImage = Literal["thumbnail_uri", "og_image_uri"]
_STORED_IMAGES: tuple[StoredImage, ...] = ("thumbnail_uri", "og_image_uri")


def _current_images(map_obj: Map, current: str) -> frozenset[str]:
    """The map's stored images whose key names its ``current`` fingerprint.

    A key stored before images were stamped passes too, unless the other
    image's stale stamp shows the set changed after it was stored.
    """
    stamps = {
        image: captured_fingerprint(key)
        for image in _STORED_IMAGES
        if (key := getattr(map_obj, image))
    }
    stale = any(stamp not in (None, current) for stamp in stamps.values())
    return frozenset(
        image
        for image, stamp in stamps.items()
        if stamp == current or (stamp is None and not stale)
    )


def may_be_shown(storage_key: str, current: str) -> bool:
    """Whether a reader may be shown the stored image on a map whose
    fingerprint is ``current``: one stamped with other datasets is withheld
    from everyone, and an unstamped one may still be shown."""
    return captured_fingerprint(storage_key) in (None, current)


def legacy_sibling_to_clear(
    replaced: str | None, sibling: str | None, current: str
) -> str | None:
    """The unstamped ``sibling`` key an upload over ``replaced`` clears, if any.

    A ``replaced`` key stamped with a set other than ``current`` shows the
    datasets changed since it was stored, so an unstamped sibling may show
    datasets the map no longer draws.
    """
    if not (replaced and sibling) or captured_fingerprint(sibling) is not None:
        return None
    return sibling if captured_fingerprint(replaced) not in (None, current) else None


async def _datasets_serving_images(
    session: AsyncSession, dataset_ids: set[uuid.UUID], user: Identity | None
) -> set[uuid.UUID]:
    """The ``dataset_ids`` ``user`` can read whose pixels are served now.

    A mosaic that reaches past one of its sources has its tiles refused for
    everyone (``check_vrt_serves``), so a picture of it is withheld too.
    """
    user_roles = await get_user_roles(session, user) if user is not None else set()
    stmt = (
        select(Dataset.id, Record.record_type)
        .join(Record, Dataset.record_id == Record.id)
        .where(Dataset.id.in_(dataset_ids))
    )
    stmt = apply_visibility_filter(stmt, user, user_roles, Record, DatasetGrant)
    rows = (await session.execute(stmt)).all()
    mosaics = {dataset_id for dataset_id, kind in rows if kind == "vrt_dataset"}
    refused = (
        {vrt for vrt, _ in await vrt_links_beyond_audience(session, mosaics)}
        if mosaics
        else set()
    )
    return {dataset_id for dataset_id, _ in rows} - refused


async def readable_stored_images(
    session: AsyncSession, map_obj: Map, user: Identity | None
) -> frozenset[str]:
    """Which of the map's stored images, by column, ``user`` may fetch."""
    readable = await readable_stored_images_by_map(session, [map_obj], user)
    return readable.get(map_obj.id, frozenset())


async def readable_stored_images_by_map(
    session: AsyncSession, maps: Sequence[Map], user: Identity | None
) -> dict[uuid.UUID, frozenset[str]]:
    """The stored images, by map id and column, that ``user`` may fetch.

    An image shows the datasets its map drew when it was stored, so each one
    is served only while the map draws that same set, terrain included, with
    the same sources in each mosaic, and ``user`` can read every dataset in it
    and every mosaic among them still serves its tiles. Maps with none are left out. A fixed number of queries
    answers a whole page of maps.
    """
    if not maps:
        return {}
    drawn = await _datasets_drawn(
        session, {map_obj.id: map_obj.terrain_config for map_obj in maps}
    )
    current = {
        map_obj.id: images
        for map_obj in maps
        if (images := _current_images(map_obj, drawn[map_obj.id].fingerprint))
    }
    dataset_ids = set().union(*(drawn[map_id].datasets for map_id in current))
    if not dataset_ids:
        return current
    readable = await _datasets_serving_images(session, dataset_ids, user)
    return {
        map_id: images
        for map_id, images in current.items()
        if drawn[map_id].datasets <= readable
    }


async def readable_thumbnail_urls(
    session: AsyncSession, maps: Sequence[Map], user: Identity | None
) -> dict[uuid.UUID, str]:
    """Thumbnail URLs, by map id, for the ``maps`` whose thumbnail ``user`` can fetch."""
    with_thumbnail = [map_obj for map_obj in maps if map_obj.thumbnail_uri]
    readable = await readable_stored_images_by_map(session, with_thumbnail, user)
    return {
        map_id: f"/maps/{map_id}/thumbnail/"
        for map_id, images in readable.items()
        if "thumbnail_uri" in images
    }


async def get_share_card_image_url(
    session: AsyncSession,
    request: "Request",
    map_obj: Map,
) -> str:
    """Resolve a card image against the correct public API or app root.

    Crawlers are anonymous, so the OG image is used only when the image
    routes would serve it to an anonymous caller. The thumbnail is never a
    card: it carries no basemap credit, and a card has no text beside it.
    """
    if "og_image_uri" in await readable_stored_images(session, map_obj, None):
        api_base = await get_public_api_url(session, request=request)
        return join_public_url(api_base, f"/maps/{map_obj.id}/og-image/")
    return await site_card_image_url(session, request)


async def get_map_embed_scope(
    session: AsyncSession, map_id: uuid.UUID
) -> MapEmbedScope | None:
    """Return the current dataset ids and tenant id for a map."""
    result = await session.execute(
        select(Map.tenant_id, MapLayer.dataset_id)
        .outerjoin(MapLayer, MapLayer.map_id == Map.id)
        .where(Map.id == map_id)
        .order_by(MapLayer.sort_order)
    )
    rows = result.all()
    if not rows:
        return None
    return MapEmbedScope(
        dataset_ids=tuple(row.dataset_id for row in rows if row.dataset_id is not None),
        tenant_id=rows[0].tenant_id,
    )


def _map_admits_embed_token(
    minter_id: uuid.UUID | ColumnElement | None,
) -> ColumnElement[bool]:
    """The map isn't restricted to its groups and, while public visibility is
    restricted to admins, is public or the token's minter is an admin now:
    the rule that refuses such a mint. Reads the setting as committed."""
    minter_roles = user_standing_columns(minter_id)[0]
    return (Map.visibility != RESTRICTED_MAP_VISIBILITY) & or_(
        ~RESTRICT_PUBLIC_VISIBILITY.committed_flag(),
        Map.visibility.in_(ANONYMOUS_MAP_VISIBILITIES),
        literal("admin") == any_(minter_roles),
    )


def on_maps_admitting_embed_token(
    stmt: Select, *, map_id: ColumnElement, minter_id: ColumnElement
) -> Select:
    """``stmt`` over embed tokens, less those their map no longer admits
    (``_map_admits_embed_token``)."""
    return stmt.join(Map, Map.id == map_id).where(_map_admits_embed_token(minter_id))


async def map_embeds_dataset(
    session: AsyncSession,
    map_id: uuid.UUID,
    dataset_id: uuid.UUID,
    *,
    minter_id: uuid.UUID | None,
) -> bool:
    """Whether a map's embed tokens may still serve a dataset: it is a live
    layer on a map that still admits the token (``_map_admits_embed_token``)."""
    result = await session.execute(
        select(MapLayer.id)
        .join(Map, Map.id == MapLayer.map_id)
        .where(
            MapLayer.map_id == map_id,
            MapLayer.dataset_id == dataset_id,
            _map_admits_embed_token(minter_id),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def map_admits_embed_token(
    session: AsyncSession, map_id: uuid.UUID, *, minter_id: uuid.UUID | None
) -> bool:
    """Whether the map still admits a token its ``minter_id`` minted."""
    result = await session.execute(
        select(Map.id).where(Map.id == map_id, _map_admits_embed_token(minter_id))
    )
    return result.scalar_one_or_none() is not None


async def map_shows_attribute_table(session: AsyncSession, map_id: uuid.UUID) -> bool:
    """Return whether a map's viewers offer its layers' attribute tables."""
    result = await session.execute(
        select(Map.show_attribute_table).where(Map.id == map_id)
    )
    return bool(result.scalar_one_or_none())


async def find_map_ids_by_name(session: AsyncSession, search: str) -> set[uuid.UUID]:
    """Resolve map ids matching a literal, case-insensitive name fragment."""
    pattern = f"%{escape_ilike(search)}%".lower()
    result = await session.execute(
        select(Map.id).where(func.lower(Map.name).like(pattern, escape="\\"))
    )
    return set(result.scalars().all())


async def get_map_names(
    session: AsyncSession, map_ids: set[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """Return map names for an embed-token administration page."""
    if not map_ids:
        return {}
    result = await session.execute(select(Map.id, Map.name).where(Map.id.in_(map_ids)))
    return {row.id: row.name for row in result.all()}
