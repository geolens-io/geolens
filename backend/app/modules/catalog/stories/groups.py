"""Sharing a story with groups.

A private story shared with a group becomes restricted: once published, the
group's members read it besides its owner and admins. A restricted story left
with no group is private again. Internal and public stories keep their
audience; their grants take effect once the story narrows to private. Each
scene's map stays behind its own guard, and a story can't newly reach a group
some of whose members can't read a map its published scenes use.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal, TypeVar

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.auth.schemas import GroupRef
from app.modules.catalog.authorization import groups_lacking_maps
from app.modules.catalog.group_sharing import (
    group_refs,
    lock_groups,
    lock_share_groups,
    refuse_changed_share,
    refuse_unjoined_groups,
    unshare_sole_group_items,
    write_group_grants,
)
from app.modules.catalog.maps.models import MapGroupGrant
from app.modules.catalog.maps.service import (
    HiddenDataset,
    check_map_ownership,
    datasets_hidden_in_maps,
    get_map,
    links_retired_last,
    lock_map_layers,
    record_map_groups_change,
    set_map_groups,
)
from app.modules.catalog.stories.models import Story, StoryGroupGrant
from app.modules.catalog.stories.service import (
    RESTRICTED_STORY_VISIBILITY,
    StoryReachError,
    check_visibility_change,
    grouped_visibility,
    readable_map_ids,
    refuse_blocking_maps,
    scene_map_ids,
    story_grants,
    story_group_ids,
)
from app.modules.catalog.write_recheck import (
    hold_caller_row,
    recheck_after_locks,
    write_scope,
)

T = TypeVar("T")


@dataclass
class SharedMap:
    """A map shared with a story's groups on the way."""

    id: uuid.UUID
    name: str
    previous: str
    visibility: str
    group_ids: list[uuid.UUID]


@dataclass
class StoryShareResult:
    # The story's previous visibility, or None when its grants didn't change.
    previous: str | None
    shared_maps: list[SharedMap] = field(default_factory=list)
    # Datasets in the story's maps that some group added here can't read.
    hidden_datasets: list[HiddenDataset] = field(default_factory=list)


async def story_groups(db: AsyncSession, story_id: uuid.UUID) -> list[GroupRef]:
    """The groups a story is shared with, by name."""
    return await group_refs(db, story_grants(story_id))


async def lock_story_groups(
    db: AsyncSession, story: Story, wanted: Iterable[uuid.UUID] = ()
) -> None:
    """Lock ``wanted`` and the story's groups against deletion.

    Call before ``lock_story``, the order a group deletion takes them. Raises
    ``UnknownGroupsError`` for a wanted group that doesn't exist or belongs to
    another tenant.
    """
    await lock_share_groups(db, set(wanted), story_grants(story.id), story.tenant_id)


async def story_visibility_for(
    db: AsyncSession, story_id: uuid.UUID, requested: str
) -> str:
    """The visibility a write of ``requested`` gives the story; see
    ``grouped_visibility``."""
    has_groups = await db.scalar(
        select(exists().where(StoryGroupGrant.story_id == story_id))
    )
    return grouped_visibility(requested, bool(has_groups))


async def unshare_group_stories(db: AsyncSession, group_id: uuid.UUID) -> None:
    """Make private the restricted stories ``group_id`` is the last group of; see
    ``unshare_sole_group_items``."""
    await unshare_sole_group_items(db, Story, StoryGroupGrant, "story_id", group_id)


async def audit_shared_maps(
    db: AsyncSession,
    shared: list[SharedMap],
    actor: Identity,
    ip_address: str | None,
    story_id: uuid.UUID,
) -> None:
    """Record each map a story write shared with its groups, as sharing the
    map itself does."""
    for map_ in shared:
        await record_map_groups_change(
            db,
            map_.id,
            map_.name,
            previous=map_.previous,
            group_ids=map_.group_ids,
            actor=actor,
            visibility=map_.visibility,
            ip_address=ip_address,
            details={"shared_with_story": str(story_id)},
        )


async def share_blocking_maps(
    db: AsyncSession, exc: StoryReachError, actor: Identity
) -> list[SharedMap]:
    """Share each map ``exc`` names with the groups that lack it, keeping the
    map's other groups, through the map sharing path and its guards. A
    private map becomes restricted; layers the groups can't read stay hidden
    from them. A map deleted since is skipped."""
    shared = []
    for blocking in sorted(exc.maps, key=lambda m: str(m.id)):
        map_obj = await get_map(db, blocking.id)
        if map_obj is None:
            continue
        roles = await check_map_ownership(map_obj, actor, db)
        result = await set_map_groups(
            db,
            map_obj,
            exc.lacking.get(blocking.id, ()),
            actor=actor,
            is_admin="admin" in roles,
            confirm="map_only",
            keep_current=True,
        )
        if result.previous is not None:
            shared.append(
                SharedMap(
                    map_obj.id,
                    map_obj.name,
                    result.previous,
                    map_obj.visibility,
                    result.group_ids,
                )
            )
    return shared


async def sharing_blocking_maps(
    db: AsyncSession,
    attempt: Callable[[], Awaitable[T]],
    actor: Identity,
    confirm: Literal["share_maps"] | None,
    *,
    confirmed_map_ids: set[uuid.UUID] | None = None,
) -> tuple[T, list[SharedMap]]:
    """Run ``attempt``; when it raises ``StoryReachError`` and ``confirm`` is
    ``share_maps``, share the blocking maps and run it again.

    Shares nothing, and re-raises, unless every blocking map is named and
    ``can_share``, and any supplied IDs match that set. Does not commit.
    If the second attempt fails, the maps remain unshared and their links
    stay valid.
    """
    try:
        return await attempt(), []
    except StoryReachError as exc:
        fixable = (
            confirm == "share_maps"
            and not exc.unreadable
            and exc.maps
            and all(blocking.can_share for blocking in exc.maps)
            and (
                confirmed_map_ids is None
                or confirmed_map_ids == {blocking.id for blocking in exc.maps}
            )
        )
        if not fixable:
            raise
        reach = exc
    async with links_retired_last(db):
        shared = await share_blocking_maps(db, reach, actor)
        return await attempt(), shared


async def set_story_groups(
    db: AsyncSession,
    story: Story,
    group_ids: Iterable[uuid.UUID],
    *,
    actor: Identity,
    roles: set[str],
    requested_visibility: str | None = None,
    confirm: Literal["share_maps"] | None = None,
    confirmed_map_ids: set[uuid.UUID] | None = None,
    expected_group_ids: Iterable[uuid.UUID] | None = None,
    expected_visibility: str | None = None,
) -> StoryShareResult:
    """Share ``story`` with exactly ``group_ids``.

    Call holding ``lock_story_groups`` for ``group_ids`` and then
    ``lock_story``, with the roles that returned. Raises
    409 ``stale_write`` when the story's groups or visibility aren't the
    expected ones,
    ``GroupNotJoinedError`` when a non-admin adds a group they aren't in, and
    ``StoryReachError`` when the published story would newly reach groups
    some of whose members can't read a map it uses, unless ``confirm`` shares
    those maps (``sharing_blocking_maps``). Does not commit.
    """
    write_scope(db).act_as(actor)
    wanted = set(group_ids)
    current = await story_group_ids(db, story.id)
    refuse_changed_share(
        current,
        story.visibility,
        expected_group_ids=expected_group_ids,
        expected_visibility=expected_visibility,
    )
    added, removed = wanted - current, current - wanted
    await refuse_unjoined_groups(db, added, actor, is_admin="admin" in roles)
    previous = story.visibility
    visibility = grouped_visibility(requested_visibility or previous, bool(wanted))

    result = StoryShareResult(previous=previous if added or removed else None)
    if visibility != RESTRICTED_STORY_VISIBILITY:
        await check_visibility_change(db, story, visibility, actor, roles)
    elif story.published is not None and added:
        # Retained groups could already read the story, including when
        # narrowing an internal or public story whose maps have changed.
        map_ids = scene_map_ids(story.published)
        if confirmed_map_ids:
            # A map outside the preview can narrow while a reviewed map is
            # locked. Hold all scene maps in ID order before checking the set.
            await hold_caller_row(db, actor)
            await lock_groups(
                db,
                set(),
                select(MapGroupGrant.group_id).where(MapGroupGrant.map_id.in_(map_ids)),
            )
            for map_id in sorted(map_ids):
                await lock_map_layers(db, map_id)

        async def admit() -> None:
            lacking = await groups_lacking_maps(db, map_ids, added)
            await refuse_blocking_maps(db, set(), lacking, actor, roles)

        _, result.shared_maps = await sharing_blocking_maps(
            db, admit, actor, confirm, confirmed_map_ids=confirmed_map_ids
        )

    if confirmed_map_ids and not result.shared_maps:
        raise StoryReachError([], 0, {})
    await recheck_after_locks(db)
    if not (added or removed) and visibility == previous:
        return result
    await write_group_grants(
        db,
        StoryGroupGrant,
        "story_id",
        story.id,
        added=added,
        removed=removed,
        actor=actor,
    )
    story.visibility = visibility
    await db.flush()
    if visibility == RESTRICTED_STORY_VISIBILITY:
        # A story that was never published will show the maps of its draft. A
        # draft keeps scenes on maps its author can no longer open, and the
        # answer must not say what those draw.
        shown = await readable_map_ids(
            db,
            scene_map_ids(story.published or story.draft),
            actor.id,
            "admin" in roles,
        )
        result.hidden_datasets = await datasets_hidden_in_maps(db, shown, added, actor)
    return result
