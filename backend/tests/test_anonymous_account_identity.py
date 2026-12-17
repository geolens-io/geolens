"""Anonymous responses never name or identify the accounts behind public content."""

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from httpx import AsyncClient
from sqlalchemy import select, update

from app.modules.auth.models import User
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.maps.models import MapLayer
from app.modules.embed_tokens.service import create_embed_token
from app.processing.analysis.tasks import _materialize
from tests.factories import create_dataset, create_user
from tests.test_analysis_materialize import _create_job
from tests.test_analysis_preview import _create_polygon_dataset

_PARAM = re.compile(r"\{(\w+)(?::\w+)?\}")


@pytest.fixture
async def public_content(client: AsyncClient, admin_auth_header, test_db_session):
    """An editor's public dataset, map, share link, story and collection, and
    a public analysis output the editor made."""
    owner, owner_id = await create_user(client, admin_auth_header, "editor")
    owner_uuid = uuid.UUID(owner_id)
    username = await test_db_session.scalar(
        select(User.username).where(User.id == owner_uuid)
    )
    email = f"{username}@acct-identity.example.org"
    await test_db_session.execute(
        update(User).where(User.id == owner_uuid).values(email=email)
    )
    await test_db_session.commit()

    tag = uuid.uuid4().hex[:10]
    now = datetime.now(timezone.utc)
    dataset = await create_dataset(
        test_db_session,
        created_by=owner_uuid,
        updated_by=owner_uuid,
        created_at=now - timedelta(days=2),
        updated_at=now - timedelta(hours=1),
        name=f"Identity probe {tag}",
        source_organization="Typed Org",
    )

    created = await client.post(
        "/maps/", json={"name": f"Identity map {tag}"}, headers=owner
    )
    assert created.status_code == 201, created.text
    map_id = created.json()["id"]
    test_db_session.add(
        MapLayer(map_id=uuid.UUID(map_id), dataset_id=dataset.id, sort_order=0)
    )
    await test_db_session.commit()
    public = await client.put(
        f"/maps/{map_id}", json={"visibility": "public"}, headers=owner
    )
    assert public.status_code == 200, public.text
    shared = await client.post(f"/maps/{map_id}/share/", headers=owner)
    assert shared.status_code == 200, shared.text
    _token, embed_raw = await create_embed_token(
        test_db_session, uuid.UUID(map_id), owner_uuid
    )
    await test_db_session.commit()

    story = await client.post(
        "/stories/", json={"title": f"Identity story {tag}"}, headers=owner
    )
    assert story.status_code == 201, story.text
    story_id = story.json()["id"]
    publish = await client.post(
        f"/stories/{story_id}/publish",
        json={"revision": story.json()["revision"]},
        headers=owner,
    )
    assert publish.status_code == 200, publish.text
    made_public = await client.patch(
        f"/stories/{story_id}", json={"visibility": "public"}, headers=owner
    )
    assert made_public.status_code == 200, made_public.text

    collection = await client.post(
        "/catalog/collections/", json={"name": f"Identity coll {tag}"}, headers=owner
    )
    assert collection.status_code == 201, collection.text
    collection_id = collection.json()["id"]
    added = await client.post(
        f"/catalog/collections/{collection_id}/datasets/",
        json={"dataset_ids": [str(dataset.id)]},
        headers=owner,
    )
    assert added.status_code in (200, 201), added.text

    output = await _public_analysis_output(test_db_session, owner_uuid)

    return {
        "owner": owner,
        "output": str(output.id),
        "needles": (username, email, str(owner_uuid), owner_uuid.hex),
        "tag": tag,
        "embed": {"X-Embed-Token": embed_raw},
        "params": {
            "dataset_id": [str(dataset.id), str(output.id)],
            "record_id": [
                str(dataset.id),
                str(dataset.record_id),
                str(output.id),
                str(output.record_id),
            ],
            "item_id": [str(dataset.id), str(output.id)],
            "map_id": [map_id],
            "story_id": [story_id],
            "collection_id": [collection_id, str(dataset.id)],
            "token": [shared.json()["token"]],
        },
    }


async def _public_analysis_output(session, owner_id: uuid.UUID) -> Dataset:
    """Buffer a public source through the worker path and publish the output."""
    source = await _create_polygon_dataset(session, created_by=owner_id)
    job = await _create_job(session, owner_id)
    await _materialize(
        job_id=str(job.id),
        dataset_id=str(source.id),
        user_id=str(owner_id),
        operation="buffer",
        title=f"Buffered {uuid.uuid4().hex[:6]}",
        distance_meters=100,
    )
    await session.refresh(job)
    assert job.status == "complete", job.error_message
    output = await session.get(Dataset, job.dataset_id)
    record = await session.get(Record, output.record_id)
    record.visibility = "public"
    record.record_status = "published"
    await session.commit()
    return output


def _anonymous_get_urls(params: dict[str, list[str]], tag: str) -> list[str]:
    """Every GET route whose path parameters the seeded content fills, plus
    list and search routes narrowed to it."""
    from app.api.main import app

    urls: set[str] = set()
    for ctx in iter_route_contexts(app.routes):
        route = ctx.route
        if not isinstance(route, APIRoute) or "GET" not in (route.methods or ()):
            continue
        path = ctx.path or route.path
        if path.startswith("/admin"):
            continue
        names = _PARAM.findall(path)
        if any(name not in params for name in names):
            continue
        candidates = [path]
        for name in names:
            pattern = re.compile(r"\{" + name + r"(?::\w+)?\}")
            candidates = [
                pattern.sub(value, url, count=1)
                for url in candidates
                for value in params[name]
            ]
        urls.update(candidates)
    urls.update(
        {
            f"/search/datasets/?q={tag}",
            f"/collections/datasets/items?q={tag}",
            f"/maps/?search={tag}",
            f"/stories/?search={tag}",
            f"/catalog/collections/?search={tag}",
            f"/stac/search?q={tag}",
        }
    )
    return sorted(urls)


@pytest.mark.anyio
async def test_no_anonymous_route_names_the_account(
    client: AsyncClient, public_content
):
    needles = public_content["needles"]
    urls = _anonymous_get_urls(public_content["params"], public_content["tag"])
    ok: set[str] = set()
    leaks: list[str] = []
    for headers, label in ((None, "anonymous"), (public_content["embed"], "embed")):
        for url in urls:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                ok.add(url)
            leaked = [n for n in needles if n in resp.text]
            if leaked:
                leaks.append(f"{label} GET {url} -> {resp.status_code}: {leaked}")
    assert not leaks, "\n".join(leaks)

    params = public_content["params"]
    dataset_id, map_id = params["dataset_id"][0], params["map_id"][0]
    expected = {
        f"/datasets/{dataset_id}",
        f"/datasets/{dataset_id}/maps/",
        f"/maps/{map_id}",
        f"/maps/shared/{params['token'][0]}",
        f"/stories/{params['story_id'][0]}",
        f"/catalog/collections/{params['collection_id'][0]}",
        f"/catalog/collections/{params['collection_id'][0]}/datasets/",
        f"/search/datasets/?q={public_content['tag']}",
        f"/maps/?search={public_content['tag']}",
        f"/datasets/{public_content['output']}",
        f"/datasets/{public_content['output']}/dcat/",
        f"/datasets/{public_content['output']}/geodcat-ap",
        f"/collections/datasets/items/{public_content['output']}",
        "/datasets/dcat",
    }
    assert expected <= ok, f"not reached anonymously: {sorted(expected - ok)}"

    # The account's name finds none of its content for an anonymous reader;
    # the body echoes the query, so it is checked for the output instead.
    by_name = await client.get(f"/search/datasets/?q={needles[0]}")
    assert public_content["output"] not in by_name.text


@pytest.mark.anyio
async def test_signed_in_readers_still_see_the_account(
    client: AsyncClient, admin_auth_header, public_content
):
    username, _email, user_id, _hex = public_content["needles"]
    params = public_content["params"]
    viewer, _ = await create_user(client, admin_auth_header, "viewer")
    for headers in (public_content["owner"], viewer):
        dataset = (
            await client.get(f"/datasets/{params['dataset_id'][0]}", headers=headers)
        ).json()
        assert dataset["created_by"] == user_id
        assert dataset["updated_by"] == user_id
        assert dataset["created_by_display"] == username
        assert dataset["last_edited_by_display"] == username

        map_detail = (
            await client.get(f"/maps/{params['map_id'][0]}", headers=headers)
        ).json()
        assert map_detail["created_by"] == user_id
        assert map_detail["created_by_username"] == username

        maps = (
            await client.get(f"/maps/?search={public_content['tag']}", headers=headers)
        ).json()["maps"]
        assert [m["created_by_username"] for m in maps] == [username]

        used_in = (
            await client.get(
                f"/datasets/{params['dataset_id'][0]}/maps/", headers=headers
            )
        ).json()["maps"]
        assert [m["created_by_username"] for m in used_in] == [username]

        story = (
            await client.get(f"/stories/{params['story_id'][0]}", headers=headers)
        ).json()
        assert story["created_by"] == user_id

        collection = (
            await client.get(
                f"/catalog/collections/{params['collection_id'][0]}", headers=headers
            )
        ).json()
        assert collection["created_by"] == user_id

        search = (
            await client.get(
                f"/search/datasets/?q={public_content['tag']}", headers=headers
            )
        ).json()
        shown = {
            f["id"]: f["properties"].get("updated_by_display")
            for f in search["features"]
        }
        assert shown[params["dataset_id"][0]] == username


@pytest.mark.anyio
async def test_anonymous_dataset_keeps_typed_metadata(
    client: AsyncClient, public_content
):
    dataset = (
        await client.get(f"/datasets/{public_content['params']['dataset_id'][0]}")
    ).json()
    assert dataset["created_by"] is None
    assert dataset["updated_by"] is None
    assert dataset["created_by_display"] == "Restricted user"
    assert dataset["last_edited_by_display"] is None
    assert dataset["last_edited_at"] is not None
    assert dataset["source_organization"] == "Typed Org"


@pytest.mark.anyio
async def test_anonymous_reader_still_sees_a_system_creator(
    client: AsyncClient, admin_auth_header, test_db_session
):
    _headers, bot_id = await create_user(client, admin_auth_header, "editor")
    bot_uuid = uuid.UUID(bot_id)
    await test_db_session.execute(
        update(User)
        .where(User.id == bot_uuid)
        .values(username=f"import{uuid.uuid4().hex[:8]}-bot")
    )
    await test_db_session.commit()
    dataset = await create_dataset(
        test_db_session,
        created_by=bot_uuid,
        updated_by=bot_uuid,
        name=f"Bot probe {uuid.uuid4().hex[:8]}",
    )

    shown = (await client.get(f"/datasets/{dataset.id}")).json()
    assert shown["created_by_display"] == "System"
    assert shown["created_by"] is None
    assert shown["updated_by"] is None
    assert shown["last_edited_by_display"] is None
