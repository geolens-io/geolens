"""Take readers away from a publish's maps before its datasets are changed.

A dataset can't be narrowed while one of its owner's shared maps shows it to
the readers it would lose. A publish that narrows such a map too therefore
writes the map's sharing first, in a transaction of its own. Whatever fails
after that leaves the map with fewer readers than before, never with more, and
the shared-map guard judges the datasets on the maps as they are stored.

Lowering a map can't be undone, since it ends the map's share links. The
publish is therefore run dry first, and only the maps it would then publish
are lowered.
"""

from __future__ import annotations

import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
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
    listed,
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
from app.modules.catalog.maps.service_history import record_map_history_event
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


async def _datasets_to_narrow(
    session: AsyncSession,
    map_id: uuid.UUID,
    user: Identity,
    entries: Mapping[uuid.UUID, EntrySharing],
) -> list[tuple[str, str]]:
    """The title and level of each dataset of the caller's on the map that
    ``entries`` would still take readers away from. Another owner's dataset
    is never narrowed by the caller's entry, and must not shape the answer."""
    rows = await session.execute(
        select(Dataset.id, Record.title, Record.visibility)
        .join(Record, Record.id == Dataset.record_id)
        .join(MapLayer, MapLayer.dataset_id == Dataset.id)
        .where(
            MapLayer.map_id == map_id,
            Dataset.id.in_(sorted(entries)),
            Record.created_by == user.id,
        )
        .distinct()
        .order_by(Record.title, Dataset.id)
    )
    found = []
    for dataset_id, title, now in rows.all():
        entry = entries[dataset_id]
        level = entry.visibility or now
        loses = VISIBILITY_ORDER.index(level) < VISIBILITY_ORDER.index(now)
        if not loses and entry.group_ids is not None:
            granted = await session.scalars(
                select(DatasetGroupGrant.group_id).where(
                    DatasetGroupGrant.dataset_id == dataset_id
                )
            )
            loses = bool(set(granted) - set(entry.group_ids))
        if loses:
            found.append((title, now))
    return found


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
    if not await _datasets_to_narrow(session, map_obj.id, user, entries):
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
    with, so the links it closes are revoked and it is audited alike. The
    map's history gets one change of level, from the first to the last."""
    before = plan.map_obj.visibility
    map_obj = plan.map_obj
    if plan.write_visibility not in (None, before):
        map_obj = (
            await apply_map_update(
                session,
                map_obj,
                MapUpdate(visibility=plan.write_visibility),
                user,
                record_history=False,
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
            record_level=False,
        )
    if map_obj.visibility != before:
        await record_map_history_event(
            session,
            map_id=map_obj.id,
            actor=user,
            target_type="map",
            target_id=map_obj.id,
            target_name=map_obj.name,
            action="map.visibility_update",
            summary=f"Changed visibility to {map_obj.visibility}",
            details={
                "field": "visibility",
                "previous": before,
                "current": map_obj.visibility,
            },
        )


def _readers(sharing: PlannedSharing, group_names: list[str]) -> str:
    """Who reads a map lowered to ``sharing``, in words. An admin may lower
    somebody else's map, so nobody is addressed."""
    if sharing.visibility not in ("private", RESTRICTED_MAP_VISIBILITY):
        return audience_phrase(sharing.visibility)
    if sharing.visibility == RESTRICTED_MAP_VISIBILITY and group_names:
        groups = audience_phrase(sharing.visibility, group_names)
        return f"only {groups}, its owner and administrators"
    return "only its owner and administrators"


async def _lowered_first(
    session: AsyncSession,
    entry: Any,
    plan: _Narrowing,
    user: Identity,
    entries: Mapping[uuid.UUID, EntrySharing],
) -> dict[str, Any]:
    """Info A077, for a map whose own publish then writes nothing. Read after
    the datasets were published, to name those that keep their old level."""
    waiting = await _datasets_to_narrow(session, plan.map_id, user, entries)
    text = (
        f"Fewer people can see the map {short(entry.name)!r} now. It is "
        f"{plan.sharing.visibility.capitalize()}: "
        f"{_readers(plan.sharing, plan.group_names)}. The rest of the map was "
        "not updated."
    )
    fix = "Publish the map again."
    if waiting:
        fix = "Publish again once the datasets are ready."
        names = listed([f"{title} ({now.capitalize()})" for title, now in waiting])
        text += f" Datasets still shared as before: {names}."
    return message(SHARING_LOWERED_FIRST, "info", text, fix=fix)


async def _narrow_one(
    session: AsyncSession,
    entry: Any,
    user: Identity,
    entries: Mapping[uuid.UUID, EntrySharing],
    *,
    write: bool,
    ip_address: str | None,
) -> _Narrowing | None:
    """Plan one map and, with ``write``, write and commit its sharing. Ends
    the transaction either way. A map that can't be narrowed is left as it
    is, and then blocks its datasets as any other shared map does."""
    try:
        if write:
            await _lock_map_key(session, entry.key)
            await lock_entry_groups(session, entry)
        plan = await _plan(session, entry, user, entries, lock=write)
        if plan is not None and write:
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
    publishable: Callable[[], Awaitable[Collection[str]]],
    dry_run: bool,
    ip_address: str | None,
) -> AsyncIterator[dict[str, dict[str, Any]]]:
    """Run a publish's dataset entries inside the block, with the maps it
    takes readers away from narrowed before them. ``entries`` holds, by
    dataset id, the sharing each entry names for its dataset.

    ``publishable`` runs the whole publish dry and returns the keys of the
    maps it would write; no other map is narrowed. An apply then commits each
    map's sharing. A dry run writes nothing, and the shared-map guard judges
    those maps as planned inside the block. The dict it yields holds, once
    the block ends, by map key the message a map's result carries when its
    own publish writes nothing."""
    planned: dict[str, _Narrowing] = {}
    by_key = {entry.key: entry for entry in maps}

    async def narrow(entry: Any, *, write: bool) -> None:
        plan = await _narrow_one(
            session, entry, user, entries, write=write, ip_address=ip_address
        )
        if plan is not None:
            planned[entry.key] = plan

    def judged() -> dict[uuid.UUID, PlannedSharing]:
        return {plan.map_id: plan.sharing for plan in planned.values()}

    for entry in maps if await _may_edit_maps(session, user) else ():
        await narrow(entry, write=False)
    # A map left out blocks its datasets again, which can fail another map.
    while planned:
        with judging_maps_as(session, judged()):
            passing = await publishable()
        if planned.keys() <= set(passing):
            break
        planned = {key: plan for key, plan in planned.items() if key in passing}
    if not dry_run:
        wanted, planned = list(planned), {}
        for key in wanted:
            await narrow(by_key[key], write=True)
    notes: dict[str, dict[str, Any]] = {}
    with judging_maps_as(session, judged() if dry_run else {}):
        yield notes
    if dry_run:
        return
    for key, plan in planned.items():
        try:
            notes[key] = await _lowered_first(session, by_key[key], plan, user, entries)
        except Exception:  # broad: the datasets' results must still reach the caller
            await session.rollback()
            log.exception("manifest_map_narrowing_note_failed", map_key=key)
