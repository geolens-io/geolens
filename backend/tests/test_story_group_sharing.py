"""Owners and admins share stories with sharing groups through
PUT /stories/{id}/groups/."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import Uuid, delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from fastapi import HTTPException

from app.modules.auth import groups as group_service
from app.modules.auth.models import User
from app.modules.auth.service import get_user_identity
from app.modules.catalog.authorization import check_map_access, groups_lacking_maps
from app.modules.catalog.group_access import change_group_access
from app.modules.catalog.maps.models import Map
from app.modules.catalog.maps.service import HiddenDataset, datasets_hidden_in_maps
from app.modules.embed_tokens.models import EmbedToken
from app.modules.embed_tokens.service import create_embed_token
from app.modules.catalog.stories.groups import unshare_group_stories
from app.modules.catalog.stories.models import Story, StoryGroupGrant
from tests.factories import create_dataset, create_user
from tests.test_audience_batches import _FixedBindName, _Recording
from tests.test_dataset_group_grants import _new_group
from tests.test_map_group_sharing import _blocked_or_done
from tests.test_map_link_preview_3018 import public_app_url  # noqa: F401
from tests.test_stories import _restrict_public_visibility  # noqa: F401
from tests.test_stories import (
    _chapter,
    _detail,
    _map,
    _publish,
    _saved,
    _set_map_visibility,
    _story,
)
from tests.test_story_assets import _image, _image_block, _uploaded

pytestmark = pytest.mark.anyio


def test_published_sdk_group_arguments_keep_their_meaning(monkeypatch):
    sdk = Path(__file__).resolve().parents[2] / "sdks" / "python"
    if not (sdk / "geolens").is_dir():
        pytest.skip("The API container mounts only the backend.")
    monkeypatch.syspath_prepend(str(sdk))
    from geolens.models.story_groups_response import StoryGroupsResponse
    from geolens.models.story_groups_update import StoryGroupsUpdate

    group_id, map_id = uuid.uuid4(), uuid.uuid4()
    request = StoryGroupsUpdate([group_id], "share_maps").to_dict()
    assert request == {"group_ids": [str(group_id)], "confirm": "share_maps"}
    response = StoryGroupsResponse("restricted", [], [map_id]).to_dict()
    assert response["shared_map_ids"] == [str(map_id)]
    assert "story" not in response


async def _share(client: AsyncClient, story_id, group_ids: list[str], headers, **extra):
    return await client.put(
        f"/stories/{story_id}/groups/",
        json={"group_ids": group_ids, **extra},
        headers=headers,
    )


async def _stored(session, model, row_id) -> str:
    session.expire_all()
    return await session.scalar(
        select(model.visibility).where(model.id == uuid.UUID(str(row_id)))
    )


async def _listed(client: AsyncClient, headers) -> set[str]:
    resp = await client.get("/stories/?limit=200", headers=headers)
    assert resp.status_code == 200, resp.text
    return {story["id"] for story in resp.json()["stories"]}


@pytest.fixture
async def owned(client: AsyncClient, admin_auth_header: dict):
    """A private story, published with a cover and an image, owned by an
    editor who is in group ``mine`` with another editor; ``other`` is a group
    the owner isn't in, and ``outsider`` is in no group."""
    owner, owner_id = await create_user(client, admin_auth_header, "editor")
    member, member_id = await create_user(client, admin_auth_header, "editor")
    outsider, _ = await create_user(client, admin_auth_header, "editor")
    story = await _story(client, owner)
    image = await _uploaded(client, owner, story["id"])
    cover = await _uploaded(client, owner, story["id"])
    await _saved(client, owner, story, [_chapter(blocks=[_image_block(image["id"])])])
    patched = await client.patch(
        f"/stories/{story['id']}", json={"cover_asset_id": cover["id"]}, headers=owner
    )
    assert patched.status_code == 200, patched.text
    assert (await _publish(client, owner, story["id"])).status_code == 200
    return {
        "story": story["id"],
        "images": [image["id"], cover["id"]],
        "owner": owner,
        "owner_id": owner_id,
        "member": member,
        "member_id": member_id,
        "outsider": outsider,
        "mine": await _new_group(client, admin_auth_header, [owner_id, member_id]),
        "other": await _new_group(client, admin_auth_header, []),
    }


async def _reads(client: AsyncClient, owned, headers) -> dict[str, object]:
    story_id = owned["story"]
    return {
        "story": (
            await client.get(f"/stories/{story_id}", headers=headers)
        ).status_code,
        "listed": story_id in await _listed(client, headers),
        "images": [
            (await _image(client, headers, story_id, asset_id)).status_code
            for asset_id in owned["images"]
        ],
    }


_READER = {"story": 200, "listed": True, "images": [200, 200]}
_STRANGER = {"story": 404, "listed": False, "images": [404, 404]}


async def test_members_read_the_story_its_listing_and_images_and_others_get_404(
    client: AsyncClient, owned, test_db_session
):
    assert await _reads(client, owned, owned["member"]) == _STRANGER

    shared = await _share(client, owned["story"], [owned["mine"]], owned["owner"])

    assert shared.status_code == 200, shared.text
    assert shared.json() == {
        "visibility": "restricted",
        "groups": [{"id": owned["mine"], "name": shared.json()["groups"][0]["name"]}],
        "shared_map_ids": [],
        "hidden_datasets": [],
    }
    assert await _stored(test_db_session, Story, owned["story"]) == "restricted"
    assert await _reads(client, owned, owned["member"]) == _READER
    assert await _reads(client, owned, owned["outsider"]) == _STRANGER
    assert await _reads(client, owned, {}) == _STRANGER

    unshared = await _share(client, owned["story"], [], owned["owner"])

    assert unshared.json()["visibility"] == "private"
    assert await _reads(client, owned, owned["member"]) == _STRANGER


async def test_combined_save_shares_only_the_revised_details(
    client: AsyncClient, owned
):
    owner, story = owned["owner"], owned["story"]
    url = f"/stories/{story}"
    before = await client.patch(url, json={"summary": "Confidential"}, headers=owner)
    assert before.status_code == 200, before.text

    details = {"summary": "For members", "cover_asset_id": str(uuid.uuid4())}
    refused = await _share(client, story, [owned["mine"]], owner, details=details)
    assert refused.status_code == 422, refused.text
    assert _detail(refused)["code"] == "story_assets_not_found"
    assert await _reads(client, owned, owned["member"]) == _STRANGER
    assert (await client.get(url, headers=owner)).json() == before.json()

    details["cover_asset_id"] = None
    saved = await _share(client, story, [owned["mine"]], owner, details=details)
    assert saved.status_code == 200, saved.text
    assert saved.json()["story"] == (await client.get(url, headers=owner)).json()
    assert (
        saved.json()["story"]["visibility"]
        == saved.json()["visibility"]
        == "restricted"
    )
    read = await client.get(url, headers=owned["member"])
    assert read.status_code == 200
    assert read.json()["summary"] == "For members"
    assert read.json()["cover_asset_id"] is None
    assert (
        await _image(client, owned["member"], story, owned["images"][1])
    ).status_code == 404


async def test_combined_save_keeps_private_details_from_the_previous_group(
    client: AsyncClient, owned
):
    owner, story = owned["owner"], owned["story"]
    url = f"/stories/{story}"
    assert (await _share(client, story, [owned["mine"]], owner)).is_success
    before = await client.get(url, headers=owned["member"])
    assert before.status_code == 200

    details = {"visibility": "private", "summary": "Confidential", "title": "New"}
    refused = await _share(client, story, [owned["other"]], owner, details=details)
    assert refused.status_code == 403, refused.text
    assert (await client.get(url, headers=owned["member"])).json() == before.json()

    saved = await _share(client, story, [], owner, details=details)
    assert saved.status_code == 200, saved.text
    assert saved.json()["groups"] == []
    assert (
        saved.json()["story"]["visibility"] == saved.json()["visibility"] == "private"
    )
    assert await _reads(client, owned, owned["member"]) == _STRANGER
    read = (await client.get(url, headers=owner)).json()
    assert read["summary"] == "Confidential"
    assert read["title"] == "New"


@pytest.mark.parametrize("adding", [True, False], ids=["grant", "revoke"])
async def test_a_late_failure_rolls_back_both_parts_of_a_combined_save(
    client: AsyncClient, owned, adding
):
    owner, story = owned["owner"], owned["story"]
    groups = [owned["mine"]]
    if not adding:
        assert (await _share(client, story, groups, owner)).is_success
    url = f"/stories/{story}"
    before = await client.get(url, headers=owner)

    # Rendering the saved document can fail after both writes have flushed.
    with patch(
        "app.modules.catalog.stories.router.render_for",
        side_effect=HTTPException(status_code=409, detail="Rendering refused"),
    ):
        refused = await _share(
            client,
            story,
            groups if adding else [],
            owner,
            details={"summary": "For the new audience"},
        )
    assert refused.status_code == 409, refused.text
    assert (await client.get(url, headers=owner)).json() == before.json()
    member = await client.get(url, headers=owned["member"])
    if adding:
        assert member.status_code == 404
    else:
        assert member.status_code == 200
        assert member.json()["summary"] == before.json()["summary"]


@pytest.mark.usefixtures("_restrict_public_visibility")
async def test_combined_save_enforces_the_public_visibility_policy(
    client: AsyncClient, owned
):
    refused = await _share(
        client,
        owned["story"],
        [owned["mine"]],
        owned["owner"],
        details={"visibility": "public"},
    )
    assert refused.status_code == 403, refused.text
    assert await _reads(client, owned, owned["member"]) == _STRANGER


async def test_leaving_the_group_ends_a_members_read(
    client: AsyncClient, admin_auth_header: dict, owned
):
    assert (
        await _share(client, owned["story"], [owned["mine"]], owned["owner"])
    ).is_success
    assert await _reads(client, owned, owned["member"]) == _READER

    removed = await client.delete(
        f"/admin/groups/{owned['mine']}/members/{owned['member_id']}",
        headers=admin_auth_header,
    )

    assert removed.status_code == 204, removed.text
    assert await _reads(client, owned, owned["member"]) == _STRANGER


async def test_an_unpublished_restricted_story_stays_with_its_editors(
    client: AsyncClient, owned
):
    story = await _story(client, owned["owner"])
    shared = await _share(client, story["id"], [owned["mine"]], owned["owner"])

    assert shared.json()["visibility"] == "restricted"
    member_read = await client.get(f"/stories/{story['id']}", headers=owned["member"])
    assert member_read.status_code == 404


async def test_an_owner_shares_only_with_their_own_groups_and_an_admin_with_any(
    client: AsyncClient, admin_auth_header: dict, owned, test_db_session
):
    refused = await _share(client, owned["story"], [owned["other"]], owned["owner"])

    assert refused.status_code == 403, refused.text
    assert await _stored(test_db_session, Story, owned["story"]) == "private"

    by_admin = await _share(client, owned["story"], [owned["other"]], admin_auth_header)

    assert by_admin.status_code == 200, by_admin.text
    assert [g["id"] for g in by_admin.json()["groups"]] == [owned["other"]]


async def test_a_reader_cannot_change_the_groups_and_a_stranger_gets_404(
    client: AsyncClient, owned
):
    assert (
        await _share(client, owned["story"], [owned["mine"]], owned["owner"])
    ).is_success

    reader = await _share(client, owned["story"], [], owned["member"])
    stranger = await _share(client, owned["story"], [], owned["outsider"])
    unknown = await _share(client, owned["story"], [str(uuid.uuid4())], owned["owner"])

    assert reader.status_code == 403, reader.text
    assert stranger.status_code == 404, stranger.text
    assert unknown.status_code == 404, unknown.text


async def test_only_the_owner_and_admins_see_the_groups(
    client: AsyncClient, admin_auth_header: dict, owned
):
    assert (
        await _share(client, owned["story"], [owned["mine"]], owned["owner"])
    ).is_success
    url = f"/stories/{owned['story']}"

    owner_draft = await client.get(f"{url}/draft", headers=owned["owner"])
    admin_draft = await client.get(f"{url}/draft", headers=admin_auth_header)
    member_read = await client.get(url, headers=owned["member"])
    member_draft = await client.get(f"{url}/draft", headers=owned["member"])

    assert [g["id"] for g in owner_draft.json()["groups"]] == [owned["mine"]]
    assert [g["id"] for g in admin_draft.json()["groups"]] == [owned["mine"]]
    assert "groups" not in member_read.json()
    assert member_draft.status_code == 403


async def test_making_a_shared_story_private_keeps_it_restricted(
    client: AsyncClient, owned
):
    url = f"/stories/{owned['story']}"
    internal = await client.patch(
        url, json={"visibility": "internal"}, headers=owned["owner"]
    )
    assert internal.status_code == 200, internal.text

    shared = await _share(client, owned["story"], [owned["mine"]], owned["owner"])

    assert shared.json()["visibility"] == "internal"
    assert (await client.get(url, headers=owned["outsider"])).status_code == 200

    narrowed = await client.patch(
        url, json={"visibility": "private"}, headers=owned["owner"]
    )

    assert narrowed.json()["visibility"] == "restricted"
    assert (await client.get(url, headers=owned["member"])).status_code == 200
    assert (await client.get(url, headers=owned["outsider"])).status_code == 404


@pytest.mark.parametrize(
    ("second_group", "after", "member_reads"),
    [(False, "private", _STRANGER), (True, "restricted", _READER)],
    ids=["its-only-group", "one-of-two-groups"],
)
async def test_deleting_a_group_makes_the_story_private_only_when_it_was_the_last(
    client: AsyncClient,
    admin_auth_header: dict,
    owned,
    test_db_session,
    second_group,
    after,
    member_reads,
):
    groups = [owned["mine"]]
    if second_group:
        groups.append(await _new_group(client, admin_auth_header, [owned["member_id"]]))
    shared = await _share(client, owned["story"], groups, admin_auth_header)
    assert shared.status_code == 200, shared.text

    deleted = await client.delete(
        f"/admin/groups/{owned['mine']}", headers=admin_auth_header
    )

    assert deleted.status_code == 204, deleted.text
    assert await _stored(test_db_session, Story, owned["story"]) == after
    assert await _reads(client, owned, owned["member"]) == member_reads
    draft = await client.get(f"/stories/{owned['story']}/draft", headers=owned["owner"])
    assert [g["id"] for g in draft.json()["groups"]] == groups[1:]


async def test_deleting_a_storys_last_two_groups_at_once_leaves_it_private(
    client: AsyncClient, admin_auth_header: dict, owned, test_db_session
):
    second = await _new_group(client, admin_auth_header, [owned["member_id"]])
    shared = await _share(
        client, owned["story"], [owned["mine"], second], admin_auth_header
    )
    assert shared.status_code == 200, shared.text
    factory = async_sessionmaker(test_db_session.bind, expire_on_commit=False)

    async def delete(session, group_id: str) -> None:
        group_id = uuid.UUID(group_id)

        async def change():
            await unshare_group_stories(session, group_id)
            return await group_service.delete_group(session, group_id, id_limit=10)

        await change_group_access(session, group_id, change, narrowing=True)

    async with factory() as first, factory() as other:
        await delete(first, owned["mine"])
        deleting = asyncio.create_task(delete(other, second))
        await _blocked_or_done(first, deleting)
        await first.commit()
        await deleting
        await other.commit()

    assert await _stored(test_db_session, Story, owned["story"]) == "private"


@pytest.fixture
async def scened(client: AsyncClient, admin_auth_header: dict, owned):
    """``owned`` with a draft whose scene is on the owner's private map."""
    owner = owned["owner"]
    draft = (await client.get(f"/stories/{owned['story']}/draft", headers=owner)).json()
    mine = await _map(client, owner)
    owned["map"] = mine
    await _saved(client, owner, draft, [_chapter(mine)])
    return owned


async def test_sharing_a_published_story_past_a_scene_map_is_refused_naming_it(
    client: AsyncClient, scened, test_db_session
):
    owner = scened["owner"]
    assert (await _publish(client, owner, scened["story"])).status_code == 200

    refused = await _share(client, scened["story"], [scened["mine"]], owner)

    assert refused.status_code == 409, refused.text
    detail = _detail(refused)
    assert detail["code"] == "maps_narrower_than_story"
    assert detail["maps"] == [
        {"id": scened["map"], "name": detail["maps"][0]["name"], "can_share": True}
    ]
    assert detail["unreadable_maps"] == 0
    assert await _stored(test_db_session, Story, scened["story"]) == "private"
    assert await _stored(test_db_session, Map, scened["map"]) == "private"

    confirmed = await _share(
        client, scened["story"], [scened["mine"]], owner, confirm="share_maps"
    )

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["shared_map_ids"] == [scened["map"]]
    assert await _stored(test_db_session, Map, scened["map"]) == "restricted"
    read = await client.get(f"/stories/{scened['story']}", headers=scened["member"])
    assert read.json()["document"]["chapters"][0]["scene_hidden"] is False


async def test_group_confirmation_rechecks_maps_after_waiting_for_a_map(
    client: AsyncClient, scened, test_db_session
):
    owner, story, map_id = scened["owner"], scened["story"], scened["map"]
    groups = [scened["mine"]]
    assert (await _publish(client, owner, story)).status_code == 200
    preview = await _share(client, story, groups, owner)
    assert preview.status_code == 409
    assert [entry["id"] for entry in _detail(preview)["maps"]] == [map_id]

    factory = async_sessionmaker(test_db_session.bind, expire_on_commit=False)
    async with factory() as other:
        await other.execute(
            update(Map).where(Map.id == uuid.UUID(map_id)).values(visibility="internal")
        )
        confirming = asyncio.create_task(
            _share(
                client,
                story,
                groups,
                owner,
                confirm="share_maps",
                confirmed_map_ids=[map_id],
            )
        )
        await _blocked_or_done(other, confirming)
        await other.commit()
        refused = await confirming

    assert refused.status_code == 409, refused.text
    assert _detail(refused)["maps"] == []
    assert _detail(refused)["unreadable_maps"] == 0
    assert await _stored(test_db_session, Story, story) == "private"
    assert await _stored(test_db_session, Map, map_id) == "internal"


async def test_combined_save_checks_maps_for_the_final_audience(
    client: AsyncClient, scened, test_db_session
):
    owner, story = scened["owner"], scened["story"]
    url = f"/stories/{story}"
    groups = [scened["mine"]]
    before = await _publish(client, owner, story)
    assert before.status_code == 200
    details = {"summary": "For members", "visibility": "internal"}

    refused = await _share(
        client, story, groups, owner, details=details, confirm="share_maps"
    )
    assert refused.status_code == 409, refused.text
    assert _detail(refused)["maps"][0]["can_share"] is False
    assert await _stored(test_db_session, Map, scened["map"]) == "private"
    assert (await client.get(url, headers=owner)).json() == before.json()
    assert (await client.get(url, headers=scened["member"])).status_code == 404

    details["visibility"] = "private"
    blocked = await _share(client, story, groups, owner, details=details)
    assert blocked.status_code == 409, blocked.text
    assert _detail(blocked)["maps"][0]["can_share"] is True
    assert (await client.get(url, headers=owner)).json() == before.json()

    missing_ids = await _share(
        client, story, groups, owner, details=details, confirm="share_maps"
    )
    assert missing_ids.status_code == 409
    assert _detail(missing_ids) == _detail(blocked)
    assert (await client.get(url, headers=owner)).json() == before.json()
    assert await _stored(test_db_session, Map, scened["map"]) == "private"

    saved = await _share(
        client,
        story,
        groups,
        owner,
        details=details,
        confirm="share_maps",
        confirmed_map_ids=[scened["map"]],
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["shared_map_ids"] == [scened["map"]]
    assert saved.json()["story"]["visibility"] == "restricted"
    member = await client.get(url, headers=scened["member"])
    assert member.json()["summary"] == "For members"
    assert member.json()["document"]["chapters"][0]["scene_hidden"] is False


@pytest.mark.parametrize("change", ["added", "swapped", "cleared", "unreadable"])
async def test_combined_save_requires_review_of_changed_maps(
    client: AsyncClient, scened, test_db_session, change
):
    owner, story, first = scened["owner"], scened["story"], scened["map"]
    url = f"/stories/{story}"
    groups = [scened["mine"]]
    details = {"summary": "For members"}
    assert (await _publish(client, owner, story)).status_code == 200
    preview = await _share(client, story, groups, owner, details=details)
    assert preview.status_code == 409
    reviewed = [entry["id"] for entry in _detail(preview)["maps"]]
    assert reviewed == [first]

    unreadable = change == "unreadable"
    second = (
        await _map(client, scened["outsider"], "internal")
        if unreadable
        else await _map(client, owner)
    )
    maps = {
        "added": [first, second],
        "swapped": [second],
        "cleared": [],
        "unreadable": [first, second],
    }[change]
    draft = (await client.get(f"{url}/draft", headers=owner)).json()
    await _saved(client, owner, draft, [_chapter(m) for m in maps] or [_chapter()])
    assert (await _publish(client, owner, story)).status_code == 200
    if unreadable:
        await _set_map_visibility(client, scened["outsider"], second, "private")
    before = (await client.get(url, headers=owner)).json()

    refused = await _share(
        client,
        story,
        groups,
        owner,
        details=details,
        confirm="share_maps",
        confirmed_map_ids=reviewed,
    )
    assert refused.status_code == 409, refused.text
    current = _detail(refused)
    assert current["code"] == "maps_narrower_than_story"
    assert current["unreadable_maps"] == int(unreadable)
    visible = [entry["id"] for entry in current["maps"]]
    assert visible == ([first] if unreadable else sorted(maps))
    assert (await client.get(url, headers=owner)).json() == before
    assert (await client.get(url, headers=scened["member"])).status_code == 404
    for map_id in (first, second):
        assert await _stored(test_db_session, Map, map_id) == "private"

    if not unreadable:
        retry = (
            {"confirm": "share_maps", "confirmed_map_ids": visible[::-1]}
            if visible
            else {}
        )
        saved = await _share(client, story, groups, owner, details=details, **retry)
        assert saved.status_code == 200, saved.text
        assert sorted(saved.json()["shared_map_ids"]) == visible
        assert saved.json()["story"]["summary"] == details["summary"]


async def test_combined_save_can_pull_back_a_story_after_a_map_narrows(
    client: AsyncClient, scened, admin_auth_header: dict
):
    owner, story = scened["owner"], scened["story"]
    url = f"/stories/{story}"
    await _set_map_visibility(client, owner, scened["map"], "internal")
    assert (await _publish(client, owner, story)).status_code == 200
    widened = await _share(
        client,
        story,
        [scened["mine"], scened["other"]],
        admin_auth_header,
        details={"visibility": "internal"},
    )
    assert widened.status_code == 200, widened.text
    assert widened.json()["story"]["visibility"] == "internal"
    assert (await client.get(url, headers=scened["outsider"])).status_code == 200

    await _set_map_visibility(client, owner, scened["map"], "private")
    saved = await _share(
        client,
        story,
        [scened["mine"]],
        owner,
        details={"visibility": "private", "summary": "For members"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["story"]["visibility"] == "restricted"
    assert saved.json()["shared_map_ids"] == []
    assert (await client.get(url, headers=scened["outsider"])).status_code == 404
    member = await client.get(url, headers=scened["member"])
    assert member.json()["summary"] == "For members"
    assert member.json()["document"]["chapters"][0]["scene_hidden"] is True


class _StoryLayers(_Recording):
    """Return the visible layers and their records without creating 40,000 datasets."""

    info: dict = {}

    def __init__(self, rows, missing=None):
        super().__init__()
        self.rows = rows
        self.missing = missing

    def _record(self, statement):
        super()._record(statement)
        parameters = len(self.params[-1])
        trips = len(self.params)
        assert parameters <= 32_767
        assert trips <= 10
        return self

    async def execute(self, statement):
        self._record(statement)
        if "title" in statement.selected_columns:
            return SimpleNamespace(all=lambda: self.rows)
        if self.missing and self.missing[1] in self.params[-1].values():
            assert isinstance(statement.selected_columns[1].type, Uuid)
            return SimpleNamespace(all=lambda: [self.missing])
        return self

    async def scalars(self, statement):
        self._record(statement)
        return []


async def test_full_story_layer_warnings_bound_parameters_and_round_trips():
    from asyncpg.pgproto.pgproto import UUID as DriverUUID

    from app.modules.catalog.maps.schemas import _MAX_LAYERS_PER_MAP
    from app.modules.catalog.stories.schemas import MAX_STORY_CHAPTERS

    actor = User(id=uuid.uuid4())
    maps = {uuid.uuid4() for _ in range(MAX_STORY_CHAPTERS)}
    groups = {uuid.uuid4() for _ in range(100)}
    rows = [
        SimpleNamespace(
            # SQLAlchemy infers a different bind type for the driver's UUID subclass.
            id=DriverUUID(str(uuid.uuid4())),
            record_id=uuid.uuid4(),
            created_by=actor.id,
            title=str(i),
            visibility="private" if i < 501 else "internal",
            record_status="published",
        )
        for i in range(len(maps) * _MAX_LAYERS_PER_MAP)
    ]
    # The last private record requires a second batch. The remaining records
    # admit every account under the default policy.
    group = next(iter(groups))
    last = rows[500]
    db = _StoryLayers(rows, missing=(group, last.id))
    assert await datasets_hidden_in_maps(db, maps, groups, actor) == [
        HiddenDataset(last.id, last.title, [group])
    ]


async def test_story_audience_batches_keep_distinct_owner_binds(monkeypatch):
    from app.modules.catalog import authorization

    monkeypatch.setattr(authorization, "get_permission_extension", _FixedBindName)
    rows = [
        SimpleNamespace(
            id=uuid.uuid4(),
            record_id=uuid.uuid4(),
            created_by=uuid.uuid4(),
            title=title,
            visibility="internal",
            record_status="published",
        )
        for title in ("A", "B")
    ]
    db = _StoryLayers(rows)
    await authorization.groups_lacking_datasets(
        db, {row.id for row in rows}, {uuid.uuid4()}
    )
    assert all(row.created_by in db.params[-1].values() for row in rows)


@pytest.mark.parametrize("published", [True, False])
async def test_the_answer_names_the_datasets_the_new_groups_cannot_read(
    client: AsyncClient, admin_auth_header, scened, test_db_session, published: bool
):
    owner, mine = scened["owner"], scened["mine"]
    owner_id = uuid.UUID(scened["owner_id"])
    titles = ["B private parcels", "A private roads", "Internal rivers", "Unreadable"]
    datasets = [
        await create_dataset(
            test_db_session,
            created_by=owner_id,
            name=title,
            visibility="internal" if title == "Internal rivers" else "private",
        )
        for title in titles
    ]
    await test_db_session.commit()
    for dataset in (*datasets, datasets[0]):
        added = await client.post(
            f"/maps/{scened['map']}/layers",
            json={"dataset_id": str(dataset.id)},
            headers=owner,
        )
        assert added.status_code == 201, added.text
    # Now someone else's: the author can't read it, so nothing names it.
    datasets[3].record.created_by = uuid.UUID(scened["member_id"])
    await test_db_session.commit()
    story_id = scened["story"]
    if published:
        assert (await _publish(client, owner, story_id)).status_code == 200
    else:
        draft = (await client.get(f"/stories/{story_id}/draft", headers=owner)).json()
        fresh = await _story(client, owner)
        await _saved(client, owner, fresh, draft["document"]["chapters"])
        story_id = fresh["id"]

    shared = await _share(client, story_id, [mine], owner, confirm="share_maps")

    assert shared.status_code == 200, shared.text
    assert shared.json()["hidden_datasets"] == [
        {"dataset_id": str(row.id), "title": title, "group_ids": [mine]}
        for row, title in ((datasets[1], titles[1]), (datasets[0], titles[0]))
    ]

    # A group that was there already isn't new, and a wider story has no new readers.
    empty = await _new_group(client, admin_auth_header, [])
    again = await _share(client, story_id, [mine, empty], admin_auth_header)
    assert again.json()["hidden_datasets"] == []


async def test_the_answer_says_nothing_about_a_map_the_author_can_no_longer_open(
    client: AsyncClient, owned, test_db_session
):
    owner = owned["owner"]
    dataset = await create_dataset(
        test_db_session,
        created_by=uuid.UUID(owned["owner_id"]),
        name="Private parcels",
        visibility="private",
    )
    await test_db_session.commit()
    lost = await _map(client, owner)
    added = await client.post(
        f"/maps/{lost}/layers", json={"dataset_id": str(dataset.id)}, headers=owner
    )
    assert added.status_code == 201, added.text
    draft = await _story(client, owner)
    await _saved(client, owner, draft, [_chapter(lost)])
    await test_db_session.execute(
        update(Map)
        .where(Map.id == uuid.UUID(lost))
        .values(created_by=uuid.UUID(owned["member_id"]))
    )
    await test_db_session.commit()

    shared = await _share(client, draft["id"], [owned["mine"]], owner)

    assert shared.status_code == 200, shared.text
    assert shared.json()["hidden_datasets"] == []


async def test_publishing_a_restricted_story_past_a_scene_map_is_refused_until_shared(
    client: AsyncClient, scened, test_db_session
):
    owner = scened["owner"]
    shared = await _share(client, scened["story"], [scened["mine"]], owner)
    assert shared.status_code == 200, shared.text

    refused = await _publish(client, owner, scened["story"])

    assert refused.status_code == 409, refused.text
    detail = _detail(refused)
    assert [(m["id"], m["can_share"]) for m in detail["maps"]] == [
        (scened["map"], True)
    ]
    member_read = await client.get(
        f"/stories/{scened['story']}", headers=scened["member"]
    )
    assert member_read.json()["document"]["chapters"][0]["scene"] is None

    draft = (
        await client.get(f"/stories/{scened['story']}/draft", headers=owner)
    ).json()
    published = await client.post(
        f"/stories/{scened['story']}/publish",
        json={"revision": draft["revision"], "confirm": "share_maps"},
        headers=owner,
    )

    assert published.status_code == 200, published.text
    assert await _stored(test_db_session, Map, scened["map"]) == "restricted"
    member_read = await client.get(
        f"/stories/{scened['story']}", headers=scened["member"]
    )
    assert (
        member_read.json()["document"]["chapters"][0]["scene"]["map_id"]
        == (scened["map"])
    )


async def test_a_map_the_author_does_not_own_is_named_and_not_shared(
    client: AsyncClient, admin_auth_header: dict, scened, test_db_session
):
    owner = scened["owner"]
    theirs = await _map(client, admin_auth_header)
    await _set_reader(client, admin_auth_header, theirs, scened["owner_id"])
    draft = (
        await client.get(f"/stories/{scened['story']}/draft", headers=owner)
    ).json()
    await _saved(client, owner, draft, [_chapter(scened["map"]), _chapter(theirs)])
    assert (await _share(client, scened["story"], [scened["mine"]], owner)).is_success

    draft = (
        await client.get(f"/stories/{scened['story']}/draft", headers=owner)
    ).json()
    refused = await client.post(
        f"/stories/{scened['story']}/publish",
        json={"revision": draft["revision"], "confirm": "share_maps"},
        headers=owner,
    )

    assert refused.status_code == 409, refused.text
    assert sorted(
        (m["id"], m["can_share"]) for m in _detail(refused)["maps"]
    ) == sorted([(scened["map"], True), (theirs, False)])
    # Nothing is shared while a map the author can't fix still blocks.
    assert await _stored(test_db_session, Map, scened["map"]) == "private"


async def _set_reader(client, admin, map_id, user_id) -> None:
    """Let ``user_id`` read the admin's ``map_id`` through a group of their own."""
    group = await _new_group(client, admin, [user_id])
    shared = await client.put(
        f"/maps/{map_id}/groups/", json={"group_ids": [group]}, headers=admin
    )
    assert shared.status_code == 200, shared.text


async def test_a_blocking_map_the_publisher_cannot_read_is_counted_not_named(
    client: AsyncClient, owned
):
    owner, theirs = owned["owner"], await _map(client, owned["outsider"], "internal")
    story = await _story(client, owner)
    await _saved(client, owner, story, [_chapter(theirs)])
    assert (await _publish(client, owner, story["id"])).status_code == 200
    narrowed = await client.put(
        f"/maps/{theirs}", json={"visibility": "private"}, headers=owned["outsider"]
    )
    assert narrowed.status_code == 200, narrowed.text

    refused = await _share(
        client, story["id"], [owned["mine"]], owner, confirm="share_maps"
    )

    assert refused.status_code == 409, refused.text
    assert _detail(refused)["maps"] == []
    assert _detail(refused)["unreadable_maps"] == 1


@pytest.mark.usefixtures("public_app_url")
async def test_group_names_stay_out_of_the_link_preview(
    client: AsyncClient, admin_auth_header: dict, owned
):
    name = f"Secret planning {uuid.uuid4().hex[:6]}"
    renamed = await client.patch(
        f"/admin/groups/{owned['mine']}", json={"name": name}, headers=admin_auth_header
    )
    assert renamed.status_code == 200, renamed.text
    url = f"/stories/{owned['story']}"
    public = await client.patch(
        url, json={"visibility": "public"}, headers=owned["owner"]
    )
    assert public.status_code == 200, public.text
    assert (
        await _share(client, owned["story"], [owned["mine"]], owned["owner"])
    ).is_success

    preview = await client.get(f"{url}/link-preview")
    listing = await client.get("/stories/?limit=200")
    read = await client.get(url)

    assert preview.status_code == 200, preview.text
    for body in (preview.text, listing.text, read.text):
        assert name not in body


async def test_sharing_a_private_map_from_a_publish_revokes_its_embed_token(
    client: AsyncClient, scened, test_db_session
):
    owner_id = uuid.UUID(scened["owner_id"])
    dataset = await create_dataset(test_db_session, created_by=owner_id)
    await test_db_session.commit()
    added = await client.post(
        f"/maps/{scened['map']}/layers",
        json={"dataset_id": str(dataset.id)},
        headers=scened["owner"],
    )
    assert added.status_code == 201, added.text
    token, _ = await create_embed_token(
        test_db_session, uuid.UUID(scened["map"]), owner_id
    )
    token_id = token.id
    await test_db_session.commit()
    shared = await _share(client, scened["story"], [scened["mine"]], scened["owner"])
    assert shared.status_code == 200, shared.text
    draft = (
        await client.get(f"/stories/{scened['story']}/draft", headers=scened["owner"])
    ).json()

    published = await client.post(
        f"/stories/{scened['story']}/publish",
        json={"revision": draft["revision"], "confirm": "share_maps"},
        headers=scened["owner"],
    )

    assert published.status_code == 200, published.text
    test_db_session.expire_all()
    assert not await test_db_session.scalar(
        select(EmbedToken.is_active).where(EmbedToken.id == token_id)
    )


async def test_a_lacking_group_the_publisher_is_not_in_cannot_be_shared(
    client: AsyncClient, admin_auth_header: dict, scened
):
    theirs = await _new_group(client, admin_auth_header, [scened["member_id"]])
    # Unpublished, so the admin's share isn't reach-checked yet.
    story = await _story(client, scened["owner"])
    await _saved(client, scened["owner"], story, [_chapter(scened["map"])])
    assert (await _share(client, story["id"], [theirs], admin_auth_header)).is_success

    refused = await _publish(client, scened["owner"], story["id"])

    assert refused.status_code == 409, refused.text
    assert [(m["id"], m["can_share"]) for m in _detail(refused)["maps"]] == [
        (scened["map"], False)
    ]


async def test_an_owner_who_left_a_group_keeps_its_grant(
    client: AsyncClient, admin_auth_header: dict, owned
):
    assert (
        await _share(client, owned["story"], [owned["mine"]], owned["owner"])
    ).is_success
    left = await client.delete(
        f"/admin/groups/{owned['mine']}/members/{owned['owner_id']}",
        headers=admin_auth_header,
    )
    assert left.status_code == 204, left.text
    another = await _new_group(client, admin_auth_header, [owned["owner_id"]])

    kept = await _share(
        client, owned["story"], [owned["mine"], another], owned["owner"]
    )

    assert kept.status_code == 200, kept.text
    assert {g["id"] for g in kept.json()["groups"]} == {owned["mine"], another}


async def test_a_never_published_restricted_story_stays_hidden_from_members(
    client: AsyncClient, admin_auth_header: dict, owned
):
    owner, member = owned["owner"], owned["member"]
    outsider_map = await _map(client, owned["outsider"], "internal")
    member_map = await _map(client, member, "internal")
    story = await _story(client, owner, title=f"Unpublished {uuid.uuid4().hex[:6]}")
    cover = await _uploaded(client, owner, story["id"])
    patched = await client.patch(
        f"/stories/{story['id']}", json={"cover_asset_id": cover["id"]}, headers=owner
    )
    assert patched.status_code == 200, patched.text
    await _saved(client, owner, story, [_chapter(member_map), _chapter(outsider_map)])
    assert (await _share(client, story["id"], [owned["mine"]], owner)).is_success

    async def map_stories(map_id, headers) -> dict:
        resp = await client.get(f"/maps/{map_id}/stories/", headers=headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    assert story["id"] not in await _listed(client, member)
    assert (await _image(client, member, story["id"], cover["id"])).status_code == 404
    assert await map_stories(member_map, member) == {"stories": [], "hidden_count": 1}
    assert await map_stories(outsider_map, owned["outsider"]) == {
        "stories": [],
        "hidden_count": 1,
    }

    assert (await _publish(client, owner, story["id"])).status_code == 200

    assert story["id"] in await _listed(client, member)
    assert (await map_stories(member_map, member))["stories"] == [
        {"id": story["id"], "title": story["title"]}
    ]


@pytest.fixture
async def kinds(client: AsyncClient, admin_auth_header: dict):
    """A map owner and one editor of each kind the map audience tells apart."""
    owner, owner_id = await create_user(client, admin_auth_header, "editor")
    _, admin_id = await create_user(client, admin_auth_header, "admin")
    _, plain_id = await create_user(client, admin_auth_header, "editor")
    _, granted_id = await create_user(client, admin_auth_header, "editor")
    return {
        "headers": owner,
        "owner_id": owner_id,
        "map_group": await _new_group(
            client, admin_auth_header, [owner_id, granted_id]
        ),
        "members": {
            "owner": owner_id,
            "admin": admin_id,
            "plain": plain_id,
            "granted": granted_id,
        },
    }


@pytest.mark.parametrize("visibility", ["private", "restricted", "internal", "public"])
async def test_groups_lacking_maps_agrees_with_the_map_guard(
    client: AsyncClient, admin_auth_header: dict, kinds, test_db_session, visibility
):
    map_id = await _map(client, kinds["headers"])
    if visibility == "restricted":
        shared = await client.put(
            f"/maps/{map_id}/groups/",
            json={"group_ids": [kinds["map_group"]]},
            headers=kinds["headers"],
        )
        assert shared.status_code == 200, shared.text
    elif visibility != "private":
        made = await client.put(
            f"/maps/{map_id}", json={"visibility": visibility}, headers=kinds["headers"]
        )
        assert made.status_code == 200, made.text
    map_obj = await test_db_session.get(Map, uuid.UUID(map_id))

    for kind, user_id in kinds["members"].items():
        group = uuid.UUID(await _new_group(client, admin_auth_header, [user_id]))
        lacking = await groups_lacking_maps(test_db_session, {map_obj.id}, {group})
        identity = await get_user_identity(test_db_session, uuid.UUID(user_id))
        try:
            await check_map_access(test_db_session, map_obj, identity)
            reads = True
        except HTTPException:
            reads = False
        assert (group in lacking.get(map_obj.id, set())) is not reads, kind


@pytest.mark.parametrize("status", ["pending", "suspended", "deactivated"])
async def test_a_member_who_cannot_sign_in_does_not_lack_a_map(
    client: AsyncClient, admin_auth_header: dict, kinds, test_db_session, status
):
    map_id = uuid.UUID(await _map(client, kinds["headers"]))
    user_id = uuid.UUID(kinds["members"]["plain"])
    group = uuid.UUID(await _new_group(client, admin_auth_header, [str(user_id)]))
    assert await groups_lacking_maps(test_db_session, {map_id}, {group}) == {
        map_id: {group}
    }
    # The schema keeps is_active equal to status = 'active'.
    user = await test_db_session.get(User, user_id)
    user.status, user.is_active = status, False
    await test_db_session.commit()

    assert await groups_lacking_maps(test_db_session, {map_id}, {group}) == {}


async def test_a_stale_group_list_is_refused_and_a_removed_group_stays_out(
    client: AsyncClient, admin_auth_header: dict, owned
):
    """An admin takes a group out while the owner still has the old list open."""
    item, mine, owner = owned["story"], owned["mine"], owned["owner"]
    second = await _new_group(client, admin_auth_header, [owned["owner_id"]])
    third = await _new_group(client, admin_auth_header, [owned["owner_id"]])
    shared = await _share(client, item, [mine, second], owner)
    assert shared.status_code == 200, shared.text
    removed = await _share(client, item, [second], admin_auth_header)
    assert removed.status_code == 200, removed.text

    stale = await _share(
        client, item, [mine, second, third], owner, expected_group_ids=[mine, second]
    )

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "stale_write"
    member_read = await client.get(f"/stories/{item}", headers=owned["member"])
    assert member_read.status_code == 404

    # Read again, the owner's own change goes through; the order doesn't count.
    retried = await _share(
        client, item, [second, third], owner, expected_group_ids=[second]
    )
    assert retried.status_code == 200, retried.text
    reordered = await _share(
        client, item, [second], owner, expected_group_ids=[third, second]
    )
    assert reordered.status_code == 200, reordered.text
    assert [g["id"] for g in reordered.json()["groups"]] == [second]

    # A caller that names no expected groups replaces them as before.
    plain = await _share(client, item, [mine], owner)
    assert plain.status_code == 200, plain.text
    assert [g["id"] for g in plain.json()["groups"]] == [mine]


async def test_a_deleted_group_is_stale_when_kept_and_unknown_when_added(
    client: AsyncClient, admin_auth_header: dict, owned
):
    item, mine, owner = owned["story"], owned["mine"], owned["owner"]
    second = await _new_group(client, admin_auth_header, [owned["owner_id"]])
    shared = await _share(client, item, [mine], owner)
    assert shared.status_code == 200, shared.text
    deleted = await client.delete(f"/admin/groups/{mine}", headers=admin_auth_header)
    assert deleted.status_code == 204, deleted.text

    stale = await _share(client, item, [mine, second], owner, expected_group_ids=[mine])

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "stale_write"
    refreshed = await client.get(f"/stories/{item}/draft", headers=owner)
    assert refreshed.json()["groups"] == []
    unknown = await _share(client, item, [mine, second], owner, expected_group_ids=[])
    assert unknown.status_code == 404, unknown.text
    assert unknown.json()["detail"]["group_ids"] == [mine]
    retried = await _share(client, item, [second], owner, expected_group_ids=[])
    assert retried.status_code == 200, retried.text
    assert [g["id"] for g in retried.json()["groups"]] == [second]


async def test_a_group_save_that_expects_another_visibility_is_refused(
    client: AsyncClient, admin_auth_header: dict, owned
):
    """An admin closes a story without groups while its owner, who still sees
    it internal, adds one."""
    item, mine, owner = owned["story"], owned["mine"], owned["owner"]
    url = f"/stories/{item}"
    for visibility, headers in (("internal", owner), ("private", admin_auth_header)):
        changed = await client.patch(
            url, json={"visibility": visibility}, headers=headers
        )
        assert changed.json()["visibility"] == visibility, changed.text

    stale = await _share(
        client,
        item,
        [mine],
        owner,
        expected_group_ids=[],
        expected_visibility="internal",
    )

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "stale_write"
    assert (await client.get(url, headers=owned["member"])).status_code == 404

    retried = await _share(
        client,
        item,
        [mine],
        owner,
        expected_group_ids=[],
        expected_visibility="private",
    )
    assert retried.status_code == 200, retried.text
    assert (await client.get(url, headers=owned["member"])).status_code == 200


@pytest.mark.parametrize("change", ["groups", "visibility"])
async def test_expected_sharing_is_compared_once_the_row_is_locked(
    client: AsyncClient, owned, test_db_session, change
):
    item, mine, owner = owned["story"], owned["mine"], owned["owner"]
    assert (await _share(client, item, [mine], owner)).status_code == 200
    factory = async_sessionmaker(test_db_session.bind, expire_on_commit=False)
    async with factory() as holder:
        await holder.execute(
            select(Story.id).where(Story.id == uuid.UUID(str(item))).with_for_update()
        )
        story_id = uuid.UUID(str(item))
        await holder.execute(
            delete(StoryGroupGrant).where(StoryGroupGrant.story_id == story_id)
            if change == "groups"
            else update(Story).where(Story.id == story_id).values(visibility="public")
        )
        saving = asyncio.create_task(
            _share(
                client,
                item,
                [mine],
                owner,
                expected_group_ids=[mine],
                expected_visibility="restricted",
            )
        )
        await _blocked_or_done(holder, saving)
        assert not saving.done()
        await holder.commit()
        refused = await saving

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "stale_write"
