"""An embed token serves a dataset only while the token's creator can read it,
and a rotation by someone else leaves it that creator's."""

import asyncio
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from httpx import AsyncClient, Response

import app.core.db as db_module
from app.modules.auth.models import Role, User, UserRole
from app.modules.catalog.datasets.domain.models import DatasetGrant, Record
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.embed_tokens.models import EmbedToken
from app.modules.embed_tokens.service import EMBED_MINTER_GONE
from tests.factories import create_dataset, create_user, get_user_id
from tests.test_embed_tokens import _cleanup_data_table, _create_data_table
from tests.test_map_share_waits_on_dataset_change import _until_blocked

pytestmark = pytest.mark.usefixtures("_init_tile_pool_for_tests")


@pytest.fixture
async def data_table(test_db_session):
    table = f"embed_reader_{uuid.uuid4().hex[:8]}"
    await _create_data_table(test_db_session, table)
    yield table
    await _cleanup_data_table(test_db_session, table)


@pytest.fixture
async def second_table(test_db_session):
    table = f"embed_reader_{uuid.uuid4().hex[:8]}"
    await _create_data_table(test_db_session, table)
    yield table
    await _cleanup_data_table(test_db_session, table)


async def _dataset(session, owner_id, table, *, visibility):
    return await create_dataset(
        session,
        created_by=uuid.UUID(str(owner_id)),
        table_name=table,
        visibility=visibility,
        geometry_type="Point",
        feature_count=1,
    )


async def _embedded_map(
    client, session, headers, map_owner_id, *dataset_ids
) -> tuple[uuid.UUID, dict, str]:
    """A public map holding the datasets, with an embed token and a share
    link made as ``headers``: the map's id, the embed token as created and
    the raw share token."""
    map_obj = Map(
        name=f"Embed {uuid.uuid4().hex[:6]}",
        visibility="public",
        created_by=uuid.UUID(str(map_owner_id)),
    )
    session.add(map_obj)
    await session.flush()
    for order, dataset_id in enumerate(dataset_ids):
        session.add(
            MapLayer(map_id=map_obj.id, dataset_id=dataset_id, sort_order=order)
        )
    await session.commit()
    resp = await client.post(
        f"/maps/{map_obj.id}/embed-tokens/", json={}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    share = await client.post(f"/maps/{map_obj.id}/share/", headers=headers)
    assert share.status_code in (200, 201), share.text
    return map_obj.id, resp.json(), share.json()["token"]


async def _embed(
    client, session, headers, map_owner_id, *dataset_ids
) -> tuple[str, str]:
    """A public map holding the dataset; returns its embed token and share token."""
    _, token, share = await _embedded_map(
        client, session, headers, map_owner_id, *dataset_ids
    )
    return token["raw_token"], share


async def _shared_layer_ids(client, share_token, raw_token) -> set[str]:
    resp = await client.get(
        f"/maps/shared/{share_token}", headers={"X-Embed-Token": raw_token}
    )
    assert resp.status_code == 200, resp.text
    return {layer["dataset_id"] for layer in resp.json()["layers"]}


async def _tile_status(client, table, raw_token) -> int:
    resp = await client.get(
        f"/tiles/data.{table}/0/0/0.pbf", headers={"X-Embed-Token": raw_token}
    )
    return resp.status_code


async def _features_status(client, dataset_id, raw_token) -> int:
    resp = await client.get(
        f"/datasets/{dataset_id}/features.geojson",
        headers={"X-Embed-Token": raw_token},
    )
    return resp.status_code


ROTATIONS = ["embed-tokens/{token_id}/rotate/", "share/rotate/"]


async def _rotation(client, map_id, token_id, headers, route=ROTATIONS[0]) -> Response:
    """The answer to a rotation of the map's embed token through ``route``."""
    return await client.post(
        f"/maps/{map_id}/{route.format(token_id=token_id)}", headers=headers
    )


def _rotated(resp: Response) -> dict:
    """The embed token a rotation through either route answered with."""
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    return body["embed_token"] if "embed_token" in body else body


async def _active_tokens(session, map_id) -> list:
    """The id and creator of each active embed token of the map, as committed."""
    rows = await session.execute(
        sa.select(EmbedToken.id, EmbedToken.created_by).where(
            EmbedToken.map_id == map_id, EmbedToken.is_active.is_(True)
        )
    )
    await session.rollback()
    return [(str(token_id), creator) for token_id, creator in rows]


async def _set_sign_in(session, user_id, allowed: bool) -> None:
    await session.execute(
        sa.update(User)
        .where(User.id == uuid.UUID(str(user_id)))
        .values(
            status="active" if allowed else "suspended",
            is_active=allowed,
        )
    )
    await session.commit()


async def _add_layer(session, map_id, dataset_id) -> None:
    session.add(MapLayer(map_id=map_id, dataset_id=dataset_id, sort_order=9))
    await session.commit()


async def _make_private(session, dataset) -> None:
    await session.execute(
        sa.update(Record)
        .where(Record.id == dataset.record_id)
        .values(visibility="private")
    )
    await session.commit()


async def test_a_third_party_embed_stops_when_the_creators_grant_is_revoked(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    admin_id = await get_user_id(test_db_session, "admin")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "editor")
    dataset = await _dataset(
        test_db_session, admin_id, data_table, visibility="restricted"
    )
    role = Role(name=f"embed-grant-{uuid.uuid4().hex[:8]}")
    test_db_session.add(role)
    await test_db_session.flush()
    test_db_session.add(UserRole(user_id=uuid.UUID(creator_id), role_id=role.id))
    test_db_session.add(DatasetGrant(dataset_id=dataset.id, role_id=role.id))
    await test_db_session.commit()
    raw, share = await _embed(
        client, test_db_session, creator_headers, creator_id, dataset.id
    )
    assert await _tile_status(client, data_table, raw) in (200, 204)
    assert str(dataset.id) in await _shared_layer_ids(client, share, raw)

    await test_db_session.execute(
        sa.delete(DatasetGrant).where(DatasetGrant.role_id == role.id)
    )
    await test_db_session.commit()

    assert await _tile_status(client, data_table, raw) == 403
    assert str(dataset.id) not in await _shared_layer_ids(client, share, raw)


async def test_a_third_party_embed_stops_when_the_dataset_is_unpublished(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "editor")
    dataset = await _dataset(test_db_session, owner_id, data_table, visibility="public")
    raw, share = await _embed(
        client, test_db_session, creator_headers, creator_id, dataset.id
    )
    assert await _tile_status(client, data_table, raw) in (200, 204)

    await test_db_session.execute(
        sa.update(Record)
        .where(Record.id == dataset.record_id)
        .values(record_status="draft")
    )
    await test_db_session.commit()

    assert await _tile_status(client, data_table, raw) == 403


async def test_an_embed_stops_when_its_creator_is_deactivated(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    creator_headers, creator_id = await create_user(client, admin_auth_header, "editor")
    dataset = await _dataset(
        test_db_session, creator_id, data_table, visibility="private"
    )
    raw, share = await _embed(
        client, test_db_session, creator_headers, creator_id, dataset.id
    )
    assert await _tile_status(client, data_table, raw) in (200, 204)

    await test_db_session.execute(
        sa.update(User)
        .where(User.id == uuid.UUID(creator_id))
        .values(status="suspended", is_active=False)
    )
    await test_db_session.commit()

    assert await _tile_status(client, data_table, raw) == 403


async def test_an_owner_minted_embed_of_a_private_dataset_still_serves(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
    dataset = await _dataset(
        test_db_session, owner_id, data_table, visibility="private"
    )
    raw, share = await _embed(
        client, test_db_session, owner_headers, owner_id, dataset.id
    )

    assert await _tile_status(client, data_table, raw) in (200, 204)
    resp = await client.get(
        f"/datasets/{dataset.id}/features.geojson",
        headers={"X-Embed-Token": raw},
    )
    assert resp.status_code == 200, resp.text


async def test_an_admin_minted_embed_serves_while_its_creator_is_an_admin(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    admin_headers, admin_id = await create_user(client, admin_auth_header, "admin")
    _, owner_id = await create_user(client, admin_auth_header, "editor")
    dataset = await _dataset(
        test_db_session, owner_id, data_table, visibility="private"
    )
    raw, share = await _embed(
        client, test_db_session, admin_headers, owner_id, dataset.id
    )
    assert await _tile_status(client, data_table, raw) in (200, 204)

    await test_db_session.execute(
        sa.delete(UserRole).where(UserRole.user_id == uuid.UUID(admin_id))
    )
    await test_db_session.commit()

    assert await _tile_status(client, data_table, raw) == 403


async def test_a_private_flip_stops_that_dataset_while_other_layers_serve(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    data_table,
    second_table,
):
    _, owner_id = await create_user(client, admin_auth_header, "editor")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "editor")
    flipped = await _dataset(test_db_session, owner_id, data_table, visibility="public")
    kept = await _dataset(test_db_session, owner_id, second_table, visibility="public")
    raw, share = await _embed(
        client, test_db_session, creator_headers, creator_id, flipped.id, kept.id
    )
    assert await _tile_status(client, data_table, raw) in (200, 204)

    await test_db_session.execute(
        sa.update(Record)
        .where(Record.id == flipped.record_id)
        .values(visibility="private")
    )
    await test_db_session.commit()

    assert await _tile_status(client, data_table, raw) == 403
    assert await _tile_status(client, second_table, raw) in (200, 204)
    assert await _shared_layer_ids(client, share, raw) == {str(kept.id)}


async def test_an_embed_whose_creator_was_deleted_serves_nothing(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    admin_id = await get_user_id(test_db_session, "admin")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "admin")
    dataset = await _dataset(test_db_session, admin_id, data_table, visibility="public")
    raw, _ = await _embed(
        client, test_db_session, creator_headers, admin_id, dataset.id
    )
    assert await _tile_status(client, data_table, raw) in (200, 204)

    deleted = await client.delete(
        f"/admin/users/{creator_id}", headers=admin_auth_header
    )
    assert deleted.status_code == 204, deleted.text

    assert await _tile_status(client, data_table, raw) == 403


@pytest.mark.parametrize("route", ROTATIONS)
async def test_an_admins_rotation_reads_no_more_than_the_tokens_creator_can(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    data_table,
    second_table,
    route: str,
):
    """The map's owner lost a layer's dataset after minting. An admin can
    read it, and the token an admin rotates still can't."""
    _, lender_id = await create_user(client, admin_auth_header, "editor")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "editor")
    lent = await _dataset(test_db_session, lender_id, data_table, visibility="internal")
    own = await _dataset(
        test_db_session, creator_id, second_table, visibility="private"
    )
    map_id, old, share = await _embedded_map(
        client, test_db_session, creator_headers, creator_id, lent.id, own.id
    )
    assert await _tile_status(client, data_table, old["raw_token"]) in (200, 204)
    await _make_private(test_db_session, lent)
    assert await _tile_status(client, data_table, old["raw_token"]) == 403

    resp = await _rotation(client, map_id, old["id"], admin_auth_header, route)

    raw = _rotated(resp)["raw_token"]
    share = resp.json().get("token", share)
    assert raw != old["raw_token"]
    assert await _tile_status(client, data_table, raw) == 403
    assert await _features_status(client, lent.id, raw) == 404
    assert await _shared_layer_ids(client, share, raw) == {str(own.id)}
    assert await _tile_status(client, second_table, raw) in (200, 204)
    assert await _features_status(client, own.id, raw) == 200
    assert await _tile_status(client, second_table, old["raw_token"]) == 403


@pytest.mark.parametrize("route", ROTATIONS)
async def test_an_owners_rotation_of_an_admins_token_keeps_its_layers_and_creator(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    data_table,
    second_table,
    route: str,
):
    """What the owner gets is the admin's token again: no layer added since,
    and nothing at all once it covers a dataset the owner can't read."""
    owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
    _, lender_id = await create_user(client, admin_auth_header, "editor")
    covered = await _dataset(
        test_db_session, lender_id, data_table, visibility="internal"
    )
    added = await _dataset(
        test_db_session, owner_id, second_table, visibility="private"
    )
    map_id, old, _ = await _embedded_map(
        client, test_db_session, admin_auth_header, owner_id, covered.id
    )
    await _add_layer(test_db_session, map_id, added.id)

    new = _rotated(await _rotation(client, map_id, old["id"], owner_headers, route))

    assert new["scoped_dataset_ids"] == [str(covered.id)]
    assert await _tile_status(client, second_table, new["raw_token"]) == 403
    assert await _tile_status(client, data_table, new["raw_token"]) in (200, 204)
    assert await _tile_status(client, data_table, old["raw_token"]) == 403
    # Still judged on the admin, as the replaced token was.
    await _make_private(test_db_session, covered)
    assert await _tile_status(client, data_table, new["raw_token"]) in (200, 204)

    refused = await _rotation(client, map_id, new["id"], owner_headers, route)

    assert refused.status_code == 403, refused.text
    assert "cannot access" in refused.json()["detail"]["message"]
    assert await _tile_status(client, data_table, new["raw_token"]) in (200, 204)


@pytest.mark.parametrize("route", ROTATIONS)
@pytest.mark.parametrize("gone", ["deactivated", "deleted"])
async def test_a_rotation_is_refused_for_a_token_whose_creator_is_gone(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    data_table,
    gone: str,
    route: str,
):
    """Neither as the admin who asks, which would read what the creator no
    longer can, nor as the creator, which would read nothing."""
    admin_id = await get_user_id(test_db_session, "admin")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "admin")
    dataset = await _dataset(
        test_db_session, admin_id, data_table, visibility="private"
    )
    map_id, old, share = await _embedded_map(
        client, test_db_session, creator_headers, admin_id, dataset.id
    )
    assert await _tile_status(client, data_table, old["raw_token"]) in (200, 204)
    if gone == "deleted":
        deleted = await client.delete(
            f"/admin/users/{creator_id}", headers=admin_auth_header
        )
        assert deleted.status_code == 204, deleted.text
    else:
        await _set_sign_in(test_db_session, creator_id, False)
    assert await _tile_status(client, data_table, old["raw_token"]) == 403

    refused = await _rotation(client, map_id, old["id"], admin_auth_header, route)

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == EMBED_MINTER_GONE
    kept = None if gone == "deleted" else uuid.UUID(creator_id)
    assert await _active_tokens(test_db_session, map_id) == [(old["id"], kept)]
    assert (await client.get(f"/maps/shared/{share}")).status_code == 200
    if gone == "deactivated":
        await _set_sign_in(test_db_session, creator_id, True)
        assert await _tile_status(client, data_table, old["raw_token"]) in (200, 204)
        new = _rotated(
            await _rotation(client, map_id, old["id"], admin_auth_header, route)
        )
        assert await _tile_status(client, data_table, new["raw_token"]) in (200, 204)
        assert await _tile_status(client, data_table, old["raw_token"]) == 403


@pytest.mark.parametrize("route", ROTATIONS)
async def test_a_gone_creator_is_refused_before_a_token_with_no_layer_left(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    data_table,
    second_table,
    route: str,
):
    admin_id = await get_user_id(test_db_session, "admin")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "admin")
    covered = await _dataset(
        test_db_session, admin_id, data_table, visibility="private"
    )
    other = await _dataset(
        test_db_session, admin_id, second_table, visibility="private"
    )
    map_id, old, share = await _embedded_map(
        client, test_db_session, creator_headers, admin_id, covered.id
    )
    await test_db_session.execute(
        sa.update(MapLayer).where(MapLayer.map_id == map_id).values(dataset_id=other.id)
    )
    await test_db_session.commit()
    await _set_sign_in(test_db_session, creator_id, False)

    refused = await _rotation(client, map_id, old["id"], admin_auth_header, route)

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == EMBED_MINTER_GONE
    kept = [(old["id"], uuid.UUID(creator_id))]
    assert await _active_tokens(test_db_session, map_id) == kept
    assert (await client.get(f"/maps/shared/{share}")).status_code == 200

    await _set_sign_in(test_db_session, creator_id, True)
    empty = await _rotation(client, map_id, old["id"], admin_auth_header, route)

    assert empty.status_code == 400, empty.text
    assert empty.json()["detail"] == "Map has no layers to scope"
    assert await _active_tokens(test_db_session, map_id) == kept


async def test_a_creator_deleted_while_the_rotation_waits_is_refused_too(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    """The rotation read the token before its creator's delete committed."""
    admin_id = await get_user_id(test_db_session, "admin")
    creator_headers, creator_id = await create_user(client, admin_auth_header, "admin")
    dataset = await _dataset(
        test_db_session, admin_id, data_table, visibility="private"
    )
    map_id, old, _ = await _embedded_map(
        client, test_db_session, creator_headers, admin_id, dataset.id
    )

    async with db_module.async_session() as holder:
        await holder.execute(
            sa.select(EmbedToken.id)
            .where(EmbedToken.id == uuid.UUID(old["id"]))
            .with_for_update()
        )
        rotation = asyncio.create_task(
            _rotation(client, map_id, old["id"], admin_auth_header)
        )
        try:
            await _until_blocked(holder, rotation)
            await holder.execute(
                sa.delete(User).where(User.id == uuid.UUID(creator_id))
            )
        finally:
            await holder.commit()
        refused = await rotation

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == EMBED_MINTER_GONE
    assert await _active_tokens(test_db_session, map_id) == [(old["id"], None)]


async def test_a_rotation_that_waited_for_the_token_keeps_its_committed_name(
    client: AsyncClient, admin_auth_header: dict, test_db_session, data_table
):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _dataset(
        test_db_session, admin_id, data_table, visibility="private"
    )
    map_id, old, _ = await _embedded_map(
        client, test_db_session, admin_auth_header, admin_id, dataset.id
    )

    async with db_module.async_session() as holder:
        await holder.execute(
            sa.update(EmbedToken)
            .where(EmbedToken.id == uuid.UUID(old["id"]))
            .values(name="Renamed meanwhile")
        )
        rotation = asyncio.create_task(
            _rotation(client, map_id, old["id"], admin_auth_header)
        )
        try:
            await _until_blocked(holder, rotation)
        finally:
            await holder.commit()
        new = _rotated(await rotation)

    assert new["name"] == "Renamed meanwhile"


async def test_the_frontend_maps_the_gone_creator_refusal():
    """The dialog shows the way out only for a detail its error map knows."""
    error_map = (
        Path(__file__)
        .resolve()
        .parents[2]
        .joinpath("frontend", "src", "lib", "error-map.ts")
    )
    if not error_map.is_file():
        pytest.skip("frontend tree not present in this checkout")
    assert f"'{EMBED_MINTER_GONE}':" in error_map.read_text(encoding="utf-8")


async def test_a_creators_own_rotation_covers_the_layers_the_map_has_now(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    data_table,
    second_table,
):
    owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
    first = await _dataset(test_db_session, owner_id, data_table, visibility="private")
    added = await _dataset(
        test_db_session, owner_id, second_table, visibility="private"
    )
    map_id, old, _ = await _embedded_map(
        client, test_db_session, owner_headers, owner_id, first.id
    )
    await _add_layer(test_db_session, map_id, added.id)
    assert await _tile_status(client, second_table, old["raw_token"]) == 403

    new = _rotated(await _rotation(client, map_id, old["id"], owner_headers))

    assert new["scoped_dataset_ids"] == [str(first.id), str(added.id)]
    assert await _tile_status(client, data_table, new["raw_token"]) in (200, 204)
    assert await _tile_status(client, second_table, new["raw_token"]) in (200, 204)
    assert await _tile_status(client, data_table, old["raw_token"]) == 403
