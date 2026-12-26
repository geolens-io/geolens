"""Sharing a story with sharing groups."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_client_ip, get_db
from app.core.identity import Identity
from app.modules.audit.service import AuditEvent, audit_emit
from app.modules.auth.dependencies import require_permission
from app.modules.catalog.authorization import check_public_visibility_allowed
from app.modules.catalog.group_sharing import GroupNotJoinedError, UnknownGroupsError
from app.modules.catalog.stories.groups import (
    audit_shared_maps,
    lock_story_groups,
    set_story_groups,
    story_groups,
)
from app.modules.catalog.stories.router import save_story_details
from app.modules.catalog.stories.schemas import (
    StoryGroupsResponse,
    StoryGroupsUpdate,
    StoryHiddenDataset,
)
from app.modules.catalog.stories.service import (
    STORY_NOT_FOUND,
    StoryReachError,
    check_story_ownership,
    get_story,
    lock_story,
    reach_conflict,
)
from app.standards.ogc.errors import (
    CONFLICT_RESPONSE,
    ERROR_RESPONSES_WRITE,
    FORBIDDEN_RESPONSE,
)

router = APIRouter(prefix="/stories", tags=["Stories"], responses=ERROR_RESPONSES_WRITE)

_CONFLICT = {
    **CONFLICT_RESPONSE,
    "description": (
        "Maps the published story uses that some new readers can't read "
        "(`detail.code` `maps_narrower_than_story`, the maps under "
        "`detail.maps`), a changed set of confirmed maps, a change to the "
        "expected groups or visibility (`stale_write`), or another change "
        "holding the story's lock (no `detail.code`)."
    ),
}


@router.put(
    "/{story_id}/groups",
    response_model=StoryGroupsResponse,
    include_in_schema=False,
    summary="Set the sharing groups for a story",
)
@router.put(
    "/{story_id}/groups/",
    response_model=StoryGroupsResponse,
    responses={403: FORBIDDEN_RESPONSE, 409: _CONFLICT},
    summary="Set the sharing groups for a story",
)
async def set_story_groups_endpoint(
    story_id: uuid.UUID,
    body: StoryGroupsUpdate,
    request: Request,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> StoryGroupsResponse:
    """Share a story with exactly these sharing groups (owner or admin).

    An owner may add only groups they belong to (403); an admin may add any.
    A private story shared with a group becomes restricted, and once
    published its members can read it; a restricted one left with no group
    becomes private. Internal and public stories keep their audience. 404 for
    an unknown group.

    Optional `details` apply as in PATCH, together with the group changes.
    The server checks the resulting audience and saves both changes or neither.

    If the current groups differ from `expected_group_ids` or the visibility
    differs from `expected_visibility`, the server returns 409 `stale_write`
    without saving changes. Both checks are optional.

    409 `maps_narrower_than_story` when the published story uses maps some
    new reader can't read. `detail.maps` names the ones you can read, each
    with `can_share`, and `detail.unreadable_maps` counts the rest. Only
    restricted stories can use `confirm` to share maps with groups. Widening
    to internal or public requires maps that already reach that audience.

    Retry with `confirm` set to `share_maps` and `confirmed_map_ids` set to
    the IDs from `detail.maps`. Group-only requests may omit the IDs for
    compatibility. If the maps change, review the new 409 response. When
    no maps remain, retry without confirmation.
    """
    story = await get_story(db, story_id)
    if story is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=STORY_NOT_FOUND
        )
    await check_story_ownership(db, story, user)
    try:
        await lock_story_groups(db, story, body.group_ids)
    except UnknownGroupsError as exc:
        exc.refuse_if_stale(body.expected_group_ids)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "message": "Group not found",
                "group_ids": [str(group_id) for group_id in exc.group_ids],
            },
        )
    story, roles = await lock_story(db, story_id, user)
    requested = None
    if body.details is not None:
        if body.details.visibility is not None:
            requested = body.details.visibility.value
        await check_public_visibility_allowed(db, user, requested, user_roles=roles)
    # Only a group-only request can come from a client predating map IDs.
    reviewed = None
    if body.confirm and (
        body.details is not None or body.confirmed_map_ids is not None
    ):
        reviewed = set(body.confirmed_map_ids or ())
    try:
        result = await set_story_groups(
            db,
            story,
            body.group_ids,
            actor=user,
            roles=roles,
            confirm=body.confirm,
            confirmed_map_ids=reviewed,
            requested_visibility=requested,
            expected_group_ids=body.expected_group_ids,
            expected_visibility=body.expected_visibility,
        )
    except StoryReachError as exc:
        raise reach_conflict(exc) from exc
    except GroupNotJoinedError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can share a story only with groups you belong to.",
        )
    await audit_shared_maps(
        db, result.shared_maps, user, get_client_ip(request), story_id
    )
    if result.previous is not None:
        await audit_emit(
            db,
            AuditEvent(
                user_id=user.id,
                action="story.update",
                resource_type="story",
                resource_id=story_id,
                details={
                    "changed_fields": ["groups"],
                    "group_ids": sorted(str(group_id) for group_id in body.group_ids),
                    "visibility": story.visibility,
                },
                ip_address=get_client_ip(request),
            ),
        )
    updated = None
    if body.details is not None:
        updated = await save_story_details(
            db, story, body.details, user, roles, request
        )
    response = StoryGroupsResponse(
        story=updated,
        visibility=story.visibility,
        groups=await story_groups(db, story_id),
        shared_map_ids=[map_.id for map_ in result.shared_maps],
        hidden_datasets=[
            StoryHiddenDataset(
                dataset_id=hidden.id, title=hidden.title, group_ids=hidden.group_ids
            )
            for hidden in result.hidden_datasets
        ],
    )
    await db.commit()
    return response
