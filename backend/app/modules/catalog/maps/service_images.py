"""Storing a map's images, and clearing those of maps whose layers changed under them."""

import base64
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import structlog
from fastapi import HTTPException, status
from PIL import UnidentifiedImageError
from sqlalchemy import Row, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.maps.service_crud import (
    check_map_ownership,
    discard_map_asset_objects,
    get_map,
    lock_map_for_asset_write,
    new_map_asset_key,
)
from app.modules.catalog.maps.service_layers import touch_map
from app.modules.catalog.maps.sharing import (
    current_image_fingerprint,
    legacy_sibling_to_clear,
    may_be_shown,
)
from app.modules.catalog.write_recheck import (
    refuse_stale_write,
    stale_write_error,
    system_write,
)
from app.platform.request_credential import is_publish_key, refuse_publish_key
from app.platform.storage.publication import asset_publication as map_asset_publication
from app.platform.storage.titiler_url import (
    resolve_current_storage_key as _map_asset_storage_key,
)

logger = structlog.stdlib.get_logger(__name__)

_DATASET_DELETE_MAP_BUDGET_S = 2.0


async def _record_image_capture(
    db: AsyncSession, map_id: uuid.UUID, **image_columns: str | None
) -> None:
    """Persist a captured map image without marking the map edited.

    ``updated_at`` is the edit timestamp and ``thumbnail_updated_at`` the
    thumbnail cache version, so a lazy backfill must not bump the former and
    reorder the gallery.

    Setting ``updated_at`` to its own value suppresses its
    ``onupdate=func.now()``; dropping the assignment isn't enough, since any
    row update bumps it.

    ``synchronize_session=False``: both callers return 204 and never read the
    ORM object back.

    Does not commit: callers commit so each can mark its publication first.
    """
    await db.execute(
        update(Map)
        .where(Map.id == map_id)
        .values(
            thumbnail_updated_at=datetime.now(UTC),
            updated_at=Map.updated_at,
            **image_columns,
        )
        .execution_options(synchronize_session=False)
    )


@dataclass(frozen=True)
class _MapImageKind:
    """What differs between the thumbnail and social-card uploads."""

    storage_prefix: str
    uri_field: str
    sibling_field: str
    label: str
    publish_key_target: str


# Pillow names a JPEG that carries a multi-picture segment MPO.
_MAP_IMAGE_EXTENSIONS = {"PNG": "png", "JPEG": "jpg", "MPO": "jpg"}

_MAP_IMAGE_KINDS = {
    "thumbnail": _MapImageKind(
        storage_prefix="maps/thumbnails",
        uri_field="thumbnail_uri",
        sibling_field="og_image_uri",
        label="Thumbnail",
        publish_key_target="thumbnail",
    ),
    "og_image": _MapImageKind(
        storage_prefix="maps/og-images",
        uri_field="og_image_uri",
        sibling_field="thumbnail_uri",
        label="OG image",
        publish_key_target="preview image",
    ),
}


async def store_map_image(
    db: AsyncSession,
    map_id: uuid.UUID,
    data_uri: str,
    kind: Literal["thumbnail", "og_image"],
    user: Identity,
    *,
    expected_updated_at: datetime | None = None,
) -> None:
    """Decode, verify and store one map image, then point the map at it.

    With ``expected_updated_at``, a map written since that value, read under
    the asset lock, is refused with 409 ``stale_write`` and nothing is stored.
    So is an upload whose map changed the datasets it draws meanwhile.

    Shared by the thumbnail and social-card uploads: data-URI parse, base64,
    image verification, storage write and publication all behave the same;
    only the key prefix, the map column and the wording differ per kind.
    """
    from app.modules.catalog.stories.images import verify_image_bytes
    from app.platform.storage.provider import get_storage

    spec = _MAP_IMAGE_KINDS[kind]

    map_obj = await get_map(db, map_id)
    if map_obj is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Map not found",
        )
    await check_map_ownership(map_obj, user, db)
    stored_key = getattr(map_obj, spec.uri_field)
    # A publish key may give a card its picture back, not replace one in use.
    if (
        stored_key
        and is_publish_key(db)
        and may_be_shown(stored_key, await current_image_fingerprint(db, map_id))
    ):
        refuse_publish_key(
            db, f"A publish key can't replace a map's {spec.publish_key_target}"
        )

    if not data_uri.startswith("data:image/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must be a data:image/ URI",
        )
    # Format: data:image/jpeg;base64,<payload>
    if ";base64," not in data_uri:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must be a base64-encoded data URI",
        )
    try:
        header, encoded = data_uri.split(",", 1)
        image_bytes = base64.b64decode(encoded)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid data URI or base64 encoding",
        )

    # Image.verify() rejects random bytes, truncated images and unreadable
    # headers before anything is stored. It runs on the story decode threads,
    # never on the event loop.
    try:
        image_format = await verify_image_bytes(image_bytes)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        logger.warning(
            f"{kind}_upload_invalid_image",
            map_id=str(map_id),
            byte_length=len(image_bytes),
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{spec.label} payload is not a valid image",
        )

    # PNG and JPEG are stored under the extension of the format the bytes
    # carry; any other format keeps the one its declared media type gives.
    ext = _MAP_IMAGE_EXTENSIONS.get(
        image_format or "", "jpg" if "jpeg" in header else "png"
    )
    # A fresh key per write, never one of two names per map. It records the
    # datasets and mosaic sources drawn now; the read gate withholds it on change.
    fingerprint = await current_image_fingerprint(db, map_id)
    storage_key = new_map_asset_key(
        spec.storage_prefix, map_id, ext, fingerprint=fingerprint
    )

    storage = get_storage()
    # Object and row publish together: a failure in the update/commit would
    # leave the image with nothing pointing at it, and since keys are never
    # reused, every retry would add another.
    async with map_asset_publication() as publication:
        physical_key = _map_asset_storage_key(storage_key)
        # Recorded before the write, since a PUT can land and still fail the
        # client. Rollback removes what this request wrote or no-ops.
        publication.record(physical_key)
        try:
            await storage.put(physical_key, image_bytes)
        except Exception:  # broad: storage backend (S3/MinIO/local) can throw varied SDK/I/O errors; map to 502
            logger.exception(f"{kind}_upload_failed", map_id=str(map_id))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"{spec.label} storage unavailable",
            )

        # The previous-key read and new-key write happen under the row lock,
        # so two overlapping uploads can't each delete the object the other is
        # about to point at. Taken after the storage write: holding it across
        # the PUT would let a stalled backend block every other writer.
        locked = await lock_map_for_asset_write(db, map_id)
        refuse_stale_write(locked.updated_at, expected_updated_at)
        if await current_image_fingerprint(db, map_id) != fingerprint:
            raise stale_write_error()
        previous_key = getattr(locked, spec.uri_field)
        if previous_key and may_be_shown(previous_key, fingerprint):
            refuse_publish_key(
                db, f"A publish key can't replace a map's {spec.publish_key_target}"
            )

        # Once this image is fresh, nothing else would withhold an unstamped
        # sibling that may show the layers the replaced one did.
        cleared = legacy_sibling_to_clear(
            previous_key, getattr(locked, spec.sibling_field), fingerprint
        )
        columns = {spec.uri_field: storage_key}
        if cleared:
            columns[spec.sibling_field] = None
        await _record_image_capture(db, map_id, **columns)
        # Commit is the boundary, marked before it —
        # an outcome that never comes back deletes nothing.
        publication.committing()
        await db.commit()
        publication.settled()

    await discard_map_asset_objects(
        db, map_id, [key for key in (previous_key, cleared) if key != storage_key]
    )


async def clear_map_images(
    session: AsyncSession,
    map_id: uuid.UUID,
    locked: Row,
    images: Iterable[str] = ("thumbnail_uri", "og_image_uri"),
) -> list[str]:
    """Point the map at none of ``images`` (both by default) without marking
    it edited. ``locked`` is the row ``lock_map_for_asset_write`` returned in
    this transaction. Does not commit.

    For a map whose layers no longer show a dataset its images may show,
    while readers are authorized against the datasets it shows now.
    Returns the keys the map pointed at, which the caller passes to
    ``discard_map_asset_objects`` once it has committed.
    """
    cleared = {image: None for image in images if getattr(locked, image)}
    if cleared:
        await session.execute(
            update(Map)
            .where(Map.id == map_id)
            .values(
                thumbnail_updated_at=datetime.now(UTC),
                updated_at=Map.updated_at,
                **cleared,
            )
        )
    return [getattr(locked, image) for image in cleared]


async def map_ids_drawing_dataset(
    session: AsyncSession, dataset_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """The ids of the maps with a layer on the dataset, read without locking them."""
    result = await session.scalars(
        select(MapLayer.map_id)
        .where(MapLayer.dataset_id == dataset_id)
        .distinct()
        .order_by(MapLayer.map_id)
    )
    return tuple(result)


async def touch_maps_after_dataset_delete(
    session: AsyncSession, map_ids: Iterable[uuid.UUID]
) -> int:
    """Move the version of each map that drew a deleted dataset and clear its
    stored images, once the delete has committed, and return how many maps
    had images cleared.

    The cascade took the map's layers without touching the map row, so a
    write naming the version read before the delete would still pass. Best
    effort: each map is written and committed in a transaction of its own,
    and all of them share one wait budget; once it is spent, a map that is
    held is skipped at once. A skipped or failed map is logged and keeps its
    version and images. Taking these rows inside the delete would deadlock
    with a builder save, which holds the map and then waits on the dataset.
    Call it last: a failure rolls the session back, which expires its
    instances.
    """
    ids = sorted(set(map_ids))
    if not ids:
        return 0
    deadline = time.monotonic() + _DATASET_DELETE_MAP_BUDGET_S
    cleared: list[tuple[uuid.UUID, list[str]]] = []
    for map_id in ids:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        try:
            with system_write(session, "maps a committed dataset delete left stale"):
                locked = await lock_map_for_asset_write(
                    session, map_id, lock_timeout=f"{remaining_ms}ms"
                )
                keys = await clear_map_images(session, map_id, locked)
                await touch_map(session, map_id)
                await session.commit()
        except Exception as exc:  # broad: the delete has committed; leave this map
            await session.rollback()
            if (
                isinstance(exc, HTTPException)
                and exc.status_code == status.HTTP_404_NOT_FOUND
            ):
                # Deleted since the dataset delete read its id.
                logger.info("map_after_dataset_delete_gone", map_id=str(map_id))
            else:
                logger.warning(
                    "map_after_dataset_delete_skipped",
                    map_id=str(map_id),
                    exc_info=True,
                )
            continue
        if keys:
            cleared.append((map_id, keys))
    # Storage last, so no object round trip delays another map's write.
    for map_id, keys in cleared:
        await discard_map_asset_objects(session, map_id, keys)
    return len(cleared)
