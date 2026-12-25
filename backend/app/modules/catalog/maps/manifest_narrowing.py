"""Take readers away from a publish's maps before its datasets are changed.

A dataset can't be narrowed while one of its owner's shared maps shows it to
the readers it would lose. A publish that narrows such a map too therefore
writes the map's sharing first, in a transaction of its own. Whatever fails
after that leaves the map with fewer readers than before, never with more, and
the shared-map guard judges the datasets on the maps as they are stored.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.core.processing_port import EntrySharing
from app.modules.catalog.authorization import (
    RESTRICTED_MAP_VISIBILITY,
    get_user_roles,
)
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
)
from app.modules.catalog.group_sharing import SharePlan
from app.modules.catalog.maps.manifest_apply import (
    _lock_map_key,
    _may_edit_maps,
    _writable_map,
)
from app.modules.catalog.maps.manifest_messages import (
    SHARING_LOWERED_FIRST,
    message,
    short,
)
from app.modules.catalog.maps.manifest_sharing import (
    group_messages,
    lock_entry_groups,
    plan_map_groups,
    share_map,
    with_groups,
)
from app.modules.catalog.maps.manifest_visibility import judge_visibility
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.maps.planned_sharing import PlannedSharing, judging_maps_as
from app.modules.catalog.maps.schemas import MapUpdate
from app.modules.catalog.maps.service_links import links_retired_last
from app.modules.catalog.maps.service_update import apply_map_update
from app.platform.catalog_locks import CatalogLockConflict
from app.platform.record_audience import (
    VISIBILITY_ORDER,
    audience_phrase,
    widens_audience,
)
from app.platform.request_credential import is_publish_key

log = structlog.get_logger()


@dataclass(frozen=True)
class _Narrowing:
    # Read before the transaction ends, which expires the map.
    map_id: uuid.UUID
    map_obj: Map
    # None keeps the map's.
    write_visibility: str | None
    share: SharePlan | None
    is_admin: bool
    sharing: PlannedSharing
    group_names: list[str]


async def _shows_a_narrowed_dataset(
    session: AsyncSession,
    map_id: uuid.UUID,
    user: Identity,
    entries: Mapping[uuid.UUID, EntrySharing],
) -> bool:
    """Whether the map shows a dataset of the caller's that ``entries`` take
    readers away from. Another owner's dataset is never narrowed by the
    caller's entry, and must not shape the answer."""
    rows = await session.execute(
        select(Dataset.id, Record.visibility)
        .join(Record, Record.id == Dataset.record_id)
        .join(MapLayer, MapLayer.dataset_id == Dataset.id)
        .where(
            MapLayer.map_id == map_id,
            Dataset.id.in_(sorted(entries)),
            Record.created_by == user.id,
        )
        .distinct()
    )
    for dataset_id, now in rows.all():
        entry = entries[dataset_id]
        level = entry.visibility or now
        if VISIBILITY_ORDER.index(level) < VISIBILITY_ORDER.index(now):
            return True
        if entry.group_ids is None:
            continue
        granted = await session.scalars(
            select(DatasetGroupGrant.group_id).where(
                DatasetGroupGrant.dataset_id == dataset_id
            )
        )
        if set(granted) - set(entry.group_ids):
            return True
    return False


async def _plan(
    session: AsyncSession,
    entry: Any,
    user: Identity,
    entries: Mapping[uuid.UUID, EntrySharing],
    *,
    lock: bool,
) -> _Narrowing | None:
    """The sharing ``entry`` leaves its map with when that only takes readers
    away and one of the datasets needs it, else None: also for a map the
    caller can't write, and for sharing the map's own apply would refuse."""
    # A public level never takes readers away by itself.
    if entry.visibility == "public":
        return None
    map_obj, writable = await _writable_map(session, entry.key, user, lock=lock)
    if map_obj is None or not writable or map_obj.visibility == "private":
        return None
    if not await _shows_a_narrowed_dataset(session, map_obj.id, user, entries):
        return None
    now = map_obj.visibility
    is_key = is_publish_key(session)
    write_visibility, messages = judge_visibility(
        entry,
        now,
        False,
        public_fallback=None,
        may_set_public=False,
        is_key=is_key,
    )
    level = write_visibility or now
    is_admin = "admin" in await get_user_roles(session, user)
    groups, share = await plan_map_groups(
        session,
        entry,
        map_obj,
        user,
        is_admin=is_admin,
        is_key=is_key,
        level=level,
    )
    messages = [*messages, *group_messages(entry, share)]
    if any(m["severity"] == "error" for m in messages):
        return None
    visibility = with_groups(level, groups)
    group_ids = frozenset(group.id for group in groups)
    if widens_audience(
        now, visibility, added_groups=bool(share is not None and share.added)
    ):
        return None
    if visibility == now and not (
        now == RESTRICTED_MAP_VISIBILITY
        and share is not None
        and share.granted - group_ids
    ):
        return None
    return _Narrowing(
        map_obj.id,
        map_obj,
        write_visibility,
        share,
        is_admin,
        PlannedSharing(visibility, group_ids),
        [group.name for group in groups],
    )


async def _narrow(
    session: AsyncSession, plan: _Narrowing, user: Identity, ip_address: str | None
) -> None:
    """Write the planned sharing through the paths a map's apply writes it
    with, so the links it closes are revoked and it is audited alike."""
    before = plan.map_obj.visibility
    map_obj = plan.map_obj
    if plan.write_visibility not in (None, before):
        map_obj = (
            await apply_map_update(
                session,
                map_obj,
                MapUpdate(visibility=plan.write_visibility),
                user,
                record_history=True,
                ip_address=ip_address,
            )
        )[0]
    if plan.share is not None:
        await share_map(
            session,
            map_obj,
            plan.share,
            user,
            is_admin=plan.is_admin,
            ip_address=ip_address,
            audience_before=before,
        )


def _lowered_first(entry: Any, plan: _Narrowing, *, dry_run: bool) -> dict[str, Any]:
    """Info A077, for a map whose own publish then writes nothing."""
    audience = audience_phrase(plan.sharing.visibility, plan.group_names)
    name = short(entry.name)
    return message(
        SHARING_LOWERED_FIRST,
        "info",
        f"This publish would still lower the Sharing level of the map {name!r} "
        "before it changes the datasets, which leaves the map visible to "
        f"{audience}."
        if dry_run
        else f"This publish lowered the Sharing level of the map {name!r} before "
        "it changed the datasets, which left the map visible to "
        f"{audience}. Nothing else of the map changed.",
    )


async def _narrow_one(
    session: AsyncSession,
    entry: Any,
    user: Identity,
    entries: Mapping[uuid.UUID, EntrySharing],
    *,
    dry_run: bool,
    ip_address: str | None,
) -> _Narrowing | None:
    """Plan one map and, outside a dry run, write and commit its sharing.
    Ends the transaction either way. A map that can't be narrowed is left as
    it is, and then blocks its datasets as any other shared map does."""
    try:
        if not dry_run:
            await _lock_map_key(session, entry.key)
            await lock_entry_groups(session, entry)
        plan = await _plan(session, entry, user, entries, lock=not dry_run)
        if plan is not None and not dry_run:
            async with links_retired_last(session):
                await _narrow(session, plan, user, ip_address)
        await session.commit()
        return plan
    except (HTTPException, CatalogLockConflict):
        # The map's own apply meets the same refusal and reports it.
        await session.rollback()
    except Exception:  # broad: the datasets and maps are still judged on their own
        await session.rollback()
        log.exception("manifest_map_narrowing_failed", map_key=entry.key)
    return None


@asynccontextmanager
async def maps_narrowed_first(
    session: AsyncSession,
    maps: Sequence[Any],
    user: Identity,
    entries: Mapping[uuid.UUID, EntrySharing],
    *,
    dry_run: bool,
    ip_address: str | None,
) -> AsyncIterator[dict[str, dict[str, Any]]]:
    """Run a publish's dataset entries inside the block, with the maps it
    takes readers away from narrowed before them. ``entries`` holds, by
    dataset id, the sharing each entry names for its dataset.

    An apply commits each map's sharing on entry. A dry run writes nothing,
    and the shared-map guard judges those maps as planned inside the block.
    Yields, by map key, the message a map's result carries when its own
    publish writes nothing."""
    planned: dict[uuid.UUID, PlannedSharing] = {}
    notes: dict[str, dict[str, Any]] = {}
    may_edit = await _may_edit_maps(session, user)
    for entry in maps if may_edit else ():
        plan = await _narrow_one(
            session, entry, user, entries, dry_run=dry_run, ip_address=ip_address
        )
        if plan is not None:
            notes[entry.key] = _lowered_first(entry, plan, dry_run=dry_run)
            planned[plan.map_id] = plan.sharing
    with judging_maps_as(session, planned if dry_run else {}):
        yield notes
