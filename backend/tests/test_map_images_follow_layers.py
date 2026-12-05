"""A map's stored images are served only while it draws the datasets they show."""

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import text, update

import app.modules.catalog.datasets.api.router as datasets_router
from app.modules.catalog.maps import sharing
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.maps.service_crud import new_map_asset_key
from app.modules.catalog.maps.sharing import (
    captured_fingerprint,
    current_image_fingerprint,
    image_fingerprint,
    readable_stored_images_by_map,
)
from app.platform.storage.provider import get_storage
from app.platform.storage.titiler_url import resolve_current_storage_key
from tests.factories import create_dataset, create_user, get_user_id
from tests.test_dataset_delete_shared_maps import _delete, _vector_dataset
from tests.test_embed_tokens import _cleanup_data_table
from tests.test_public_map_layer_datasets import (
    _image_data_uri,
    _public_map_with_layer,
    _store_images,
)
from tests.test_vrt_member_audience import _raster_auth_check, _servable_vrt
from tests.test_vrt_source_authz_1172 import (
    _create_raster_dataset,
    _link_source,
    _make_editor,
)

REMOVALS = ["delete_layer", "bulk_delete", "patch_removed", "put_layers"]


async def _add_layer_directly(session, map_id: str, dataset_id: uuid.UUID) -> None:
    """A layer the public-map check would refuse today, as older maps hold."""
    session.add(MapLayer(map_id=uuid.UUID(map_id), dataset_id=dataset_id, sort_order=9))
    await session.commit()


async def _public_map_drawing(client, admin_header, session, public_id, private_id):
    """A public map drawing ``public_id`` and ``private_id``, images stored."""
    map_id = await _public_map_with_layer(client, admin_header, public_id)
    await _add_layer_directly(session, map_id, private_id)
    await _store_images(client, admin_header, map_id)
    return map_id


async def _layer_id(client, admin_header, map_id: str, dataset_id) -> str:
    layers = (await client.get(f"/maps/{map_id}", headers=admin_header)).json()
    return next(
        layer["id"]
        for layer in layers["layers"]
        if layer["dataset_id"] == str(dataset_id)
    )


async def _anonymous_view(client: AsyncClient, map_id: str) -> dict:
    """What an anonymous reader is given of the map's stored images."""
    detail = await client.get(f"/maps/{map_id}")
    assert detail.status_code == 200, detail.text
    name = detail.json()["name"]
    listed = await client.get("/maps/", params={"search": name})
    [summary] = [m for m in listed.json()["maps"] if m["id"] == map_id]
    return {
        "thumbnail": (await client.get(f"/maps/{map_id}/thumbnail/")).status_code,
        "og-image": (await client.get(f"/maps/{map_id}/og-image/")).status_code,
        "urls": (detail.json()["thumbnail_url"], detail.json()["og_image_url"]),
        "listed": summary["thumbnail_url"],
    }


WITHHELD = {"thumbnail": 404, "og-image": 404, "urls": (None, None), "listed": None}


def _served(map_id: str) -> dict:
    return {
        "thumbnail": 200,
        "og-image": 200,
        "urls": (f"/maps/{map_id}/thumbnail/", f"/maps/{map_id}/og-image/"),
        "listed": f"/maps/{map_id}/thumbnail/",
    }


async def _share_token(client: AsyncClient, admin_header, map_id: str) -> str:
    """A share link token; only the request that creates it returns it whole."""
    shared = await client.post(f"/maps/{map_id}/share/", headers=admin_header)
    assert shared.status_code == 200, shared.text
    return shared.json()["token"]


async def _share_card_image(client: AsyncClient, token: str, map_id: str) -> bool:
    """Whether the map's share card points crawlers at its stored image."""
    card = await client.get(f"/maps/shared/{token}/card")
    assert card.status_code == 200, card.text
    assert 'property="og:title"' in card.text
    return f"/maps/{map_id}/og-image/" in card.text


async def _remove(client, admin_header, map_id: str, layer_id: str, keep_id, how):
    if how == "delete_layer":
        resp = await client.delete(
            f"/maps/{map_id}/layers/{layer_id}", headers=admin_header
        )
    elif how == "bulk_delete":
        resp = await client.post(
            f"/maps/{map_id}/layers/bulk-delete",
            json={"layer_ids": [layer_id]},
            headers=admin_header,
        )
    elif how == "patch_removed":
        resp = await client.patch(
            f"/maps/{map_id}/layers", json={"removed": [layer_id]}, headers=admin_header
        )
    else:
        resp = await client.put(
            f"/maps/{map_id}",
            json={"layers": [{"dataset_id": str(keep_id)}]},
            headers=admin_header,
        )
    assert resp.status_code in (200, 204), resp.text


@pytest.mark.parametrize("how", REMOVALS)
async def test_removing_a_layer_withholds_the_images_until_the_next_upload(
    client: AsyncClient, admin_auth_header: dict, test_db_session, how: str
):
    """Images captured with a private layer stay withheld from readers who
    can't read it after the layer goes, on every route that removes one, and
    a new upload is served again."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    private_ds = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    map_id = await _public_map_drawing(
        client, admin_auth_header, test_db_session, public_ds.id, private_ds.id
    )
    assert await _anonymous_view(client, map_id) == WITHHELD
    layer_id = await _layer_id(client, admin_auth_header, map_id, private_ds.id)
    token = await _share_token(client, admin_auth_header, map_id)

    await _remove(client, admin_auth_header, map_id, layer_id, public_ds.id, how)

    assert await _anonymous_view(client, map_id) == WITHHELD
    assert not await _share_card_image(client, token, map_id)
    owner = await client.get(f"/maps/{map_id}/thumbnail/", headers=admin_auth_header)
    assert owner.status_code == 404

    await _store_images(client, admin_auth_header, map_id)
    assert await _anonymous_view(client, map_id) == _served(map_id)
    assert await _share_card_image(client, token, map_id)


@pytest.mark.parametrize("fresh", ["thumbnail", "og-image"])
async def test_each_image_is_served_on_its_own_stamp(
    client: AsyncClient, admin_auth_header: dict, test_db_session, fresh: str
):
    """After a layer goes, the image stored again is served on its own while
    the other, which still shows the removed layer, stays withheld."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    private_ds = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    map_id = await _public_map_drawing(
        client, admin_auth_header, test_db_session, public_ds.id, private_ds.id
    )
    layer_id = await _layer_id(client, admin_auth_header, map_id, private_ds.id)
    token = await _share_token(client, admin_auth_header, map_id)
    await _remove(
        client, admin_auth_header, map_id, layer_id, public_ds.id, "delete_layer"
    )

    stored = await client.put(
        f"/maps/{map_id}/{fresh}/",
        json={"data_uri": _image_data_uri("PNG")},
        headers=admin_auth_header,
    )
    assert stored.status_code == 204, stored.text

    thumbnail_url = f"/maps/{map_id}/thumbnail/" if fresh == "thumbnail" else None
    og_image_url = f"/maps/{map_id}/og-image/" if fresh == "og-image" else None
    assert await _anonymous_view(client, map_id) == {
        "thumbnail": 200 if thumbnail_url else 404,
        "og-image": 200 if og_image_url else 404,
        "urls": (thumbnail_url, og_image_url),
        "listed": thumbnail_url,
    }
    assert await _share_card_image(client, token, map_id) == bool(og_image_url)


async def test_swapping_a_layer_for_another_withholds_the_images(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """Replacing a private layer with a public one keeps the set's size but
    not its datasets, so images that showed the private one stay withheld."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    swapped_in = await create_dataset(test_db_session, created_by=admin_id)
    private_ds = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    map_id = await _public_map_drawing(
        client, admin_auth_header, test_db_session, public_ds.id, private_ds.id
    )

    swapped = await client.put(
        f"/maps/{map_id}",
        json={
            "layers": [
                {"dataset_id": str(public_ds.id)},
                {"dataset_id": str(swapped_in.id)},
            ]
        },
        headers=admin_auth_header,
    )
    assert swapped.status_code == 200, swapped.text
    assert {layer["dataset_id"] for layer in swapped.json()["layers"]} == {
        str(public_ds.id),
        str(swapped_in.id),
    }

    assert await _anonymous_view(client, map_id) == WITHHELD
    owner = await client.get(f"/maps/{map_id}/og-image/", headers=admin_auth_header)
    assert owner.status_code == 404


async def test_removing_the_only_layer_withholds_the_images(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """A map left drawing nothing doesn't serve images that showed a layer."""
    admin_id = await get_user_id(test_db_session, "admin")
    private_ds = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    created = await client.post(
        "/maps/",
        json={"name": f"Only {uuid.uuid4().hex[:6]}"},
        headers=admin_auth_header,
    )
    map_id = created.json()["id"]
    published = await client.put(
        f"/maps/{map_id}", json={"visibility": "public"}, headers=admin_auth_header
    )
    assert published.status_code == 200, published.text
    await _add_layer_directly(test_db_session, map_id, private_ds.id)
    await _store_images(client, admin_auth_header, map_id)
    layer_id = await _layer_id(client, admin_auth_header, map_id, private_ds.id)

    removed = await client.delete(
        f"/maps/{map_id}/layers/{layer_id}", headers=admin_auth_header
    )
    assert removed.status_code == 204, removed.text

    assert await _anonymous_view(client, map_id) == WITHHELD


async def test_turning_terrain_off_withholds_images_that_showed_a_private_dem(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    private_dem = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    map_id = await _public_map_with_layer(client, admin_auth_header, public_ds.id)
    await test_db_session.execute(
        update(Map)
        .where(Map.id == uuid.UUID(map_id))
        .values(
            terrain_config={"enabled": True, "source_dataset_id": str(private_dem.id)}
        )
    )
    await test_db_session.commit()
    await _store_images(client, admin_auth_header, map_id)
    assert await _anonymous_view(client, map_id) == WITHHELD

    off = await client.put(
        f"/maps/{map_id}",
        json={"terrain_config": {"enabled": False}},
        headers=admin_auth_header,
    )
    assert off.status_code == 200, off.text

    assert await _anonymous_view(client, map_id) == WITHHELD


@pytest.mark.usefixtures("_init_tile_pool_for_tests")
async def test_a_deleted_dataset_withholds_images_even_when_the_clear_is_skipped(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    """The images of a map the post-delete clear never reached stay withheld."""

    async def skipped_clear(session, map_ids):
        return None

    monkeypatch.setattr(
        datasets_router, "clear_images_after_dataset_delete", skipped_clear
    )
    admin_id = await get_user_id(test_db_session, "admin")
    owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    private_ds = await _vector_dataset(test_db_session, owner_id, visibility="private")
    try:
        map_id = await _public_map_drawing(
            client, admin_auth_header, test_db_session, public_ds.id, private_ds.id
        )
        resp = await _delete(client, private_ds, owner_headers)
        assert resp.status_code == 204, resp.text

        stored = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()
        assert stored["layers"] and len(stored["layers"]) == 1
        assert await _anonymous_view(client, map_id) == WITHHELD
    finally:
        await _cleanup_data_table(test_db_session, private_ds.table_name)


async def _unstamp(session, map_id: str, *columns: str) -> None:
    """Rewrite the map's image keys in ``columns`` as keys stored before stamping."""
    row = await session.get(Map, uuid.UUID(map_id))
    await session.refresh(row)
    legacy = {
        column: getattr(row, column).replace(
            f"-{captured_fingerprint(getattr(row, column))}.", "."
        )
        for column in columns
    }
    await session.execute(update(Map).where(Map.id == row.id).values(**legacy))
    await session.commit()
    storage = get_storage()
    for key in legacy.values():
        assert captured_fingerprint(key) is None
        await storage.put(resolve_current_storage_key(key), b"\x89PNG")


async def test_an_image_stored_before_stamping_is_still_served(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """A key with no fingerprint passes on readability alone."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    other_ds = await create_dataset(test_db_session, created_by=admin_id)
    map_id = await _public_map_with_layer(client, admin_auth_header, public_ds.id)
    await _store_images(client, admin_auth_header, map_id)
    await _unstamp(test_db_session, map_id, "thumbnail_uri", "og_image_uri")

    added = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(other_ds.id)},
        headers=admin_auth_header,
    )
    assert added.status_code == 201, added.text

    assert await _anonymous_view(client, map_id) == _served(map_id)


@pytest.mark.parametrize("endpoint", ["thumbnail", "og-image"])
async def test_an_upload_whose_layers_change_under_it_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    monkeypatch,
    endpoint: str,
):
    """Layers that change between the key and the asset lock answer 409
    ``stale_write`` and leave neither a row nor an object behind."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    added_ds = await create_dataset(test_db_session, created_by=admin_id)
    map_id = await _public_map_with_layer(client, admin_auth_header, public_ds.id)

    storage = get_storage()
    real_put = storage.put
    written: list[str] = []
    upload_started = asyncio.Event()
    release_upload = asyncio.Event()

    async def held_put(key: str, data: bytes, *args, **kwargs):
        written.append(key)
        upload_started.set()
        await asyncio.wait_for(release_upload.wait(), timeout=20)
        return await real_put(key, data, *args, **kwargs)

    monkeypatch.setattr(storage, "put", held_put)
    upload = asyncio.create_task(
        client.put(
            f"/maps/{map_id}/{endpoint}/",
            json={"data_uri": _image_data_uri("PNG")},
            headers=admin_auth_header,
        )
    )
    try:
        await asyncio.wait_for(upload_started.wait(), timeout=20)
        added = await client.post(
            f"/maps/{map_id}/layers",
            json={"dataset_id": str(added_ds.id)},
            headers=admin_auth_header,
        )
        assert added.status_code == 201, added.text
    finally:
        release_upload.set()

    resp = await asyncio.wait_for(upload, timeout=20)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"
    stored = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()
    assert (stored["thumbnail_url"], stored["og_image_url"]) == (None, None)
    [physical_key] = written
    with pytest.raises(FileNotFoundError):
        await storage.get(physical_key)


def test_the_fingerprint_of_a_map_without_a_mosaic_is_unchanged():
    ids = [
        uuid.UUID("00000000-0000-4000-8000-000000000002"),
        uuid.UUID("00000000-0000-4000-8000-000000000001"),
    ]
    assert image_fingerprint(ids) == "e48e52a0f52956c3"
    assert image_fingerprint(ids, {}) == "e48e52a0f52956c3"
    assert image_fingerprint([]) == "e3b0c44298fc1c14"


def _sources_digest(sources) -> str:
    """A stand-in for the query's digest of a mosaic's sources: the same for
    the same set in any order, different for a different set."""
    return ",".join(sorted(str(source) for source in sources))


async def _query_digest(session, sources) -> str:
    """The digest the fingerprint query gives a mosaic's sources."""
    return (
        await session.execute(
            text("SELECT md5(:joined)"), {"joined": _sources_digest(sources)}
        )
    ).scalar_one()


def test_the_fingerprint_names_each_mosaics_sources():
    mosaic, a, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    both = image_fingerprint([mosaic], {mosaic: _sources_digest([a, b])})
    assert both == image_fingerprint([mosaic], {mosaic: _sources_digest([b, a])})
    assert both != image_fingerprint([mosaic], {mosaic: _sources_digest([a])})
    assert both != image_fingerprint([mosaic])


def test_the_fingerprint_ties_each_digest_to_its_mosaic():
    first, second, a, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    drawn = [first, second]
    stamp = image_fingerprint(
        drawn, {first: _sources_digest([a]), second: _sources_digest([b])}
    )
    assert stamp == image_fingerprint(
        drawn, {second: _sources_digest([b]), first: _sources_digest([a])}
    )
    assert stamp != image_fingerprint(
        drawn, {first: _sources_digest([b]), second: _sources_digest([a])}
    )


def test_the_fingerprint_names_a_set():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert image_fingerprint([a, b]) == image_fingerprint([b, a])
    assert image_fingerprint([a]) != image_fingerprint([a, b])
    assert image_fingerprint([]) not in {image_fingerprint([a]), image_fingerprint([b])}
    key = f"maps/thumbnails/{uuid.uuid4()}-{uuid.uuid4().hex}-{image_fingerprint([a])}.jpg"
    assert captured_fingerprint(key) == image_fingerprint([a])
    for legacy in (
        f"maps/thumbnails/{uuid.uuid4()}-{uuid.uuid4().hex}.jpg",
        f"maps/og-images/{uuid.uuid4()}.png",
    ):
        assert captured_fingerprint(legacy) is None


async def test_the_fingerprint_includes_enabled_terrain_only(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    layer_ds = await create_dataset(test_db_session, created_by=admin_id)
    dem = await create_dataset(test_db_session, created_by=admin_id)
    map_id = await _public_map_with_layer(client, admin_auth_header, layer_ds.id)

    async def fingerprint_with(terrain) -> str:
        await test_db_session.execute(
            update(Map)
            .where(Map.id == uuid.UUID(map_id))
            .values(terrain_config=terrain)
        )
        await test_db_session.commit()
        return await current_image_fingerprint(test_db_session, uuid.UUID(map_id))

    on = {"enabled": True, "source_dataset_id": str(dem.id)}
    assert await fingerprint_with(on) == image_fingerprint([layer_ds.id, dem.id])
    off = {"enabled": False, "source_dataset_id": str(dem.id)}
    assert await fingerprint_with(off) == image_fingerprint([layer_ds.id])


@pytest.mark.parametrize("unstamped", ["thumbnail_uri", "og_image_uri"])
async def test_an_unstamped_image_beside_a_stale_one_is_withheld(
    client: AsyncClient, admin_auth_header: dict, test_db_session, unstamped: str
):
    """A stale stamp on one image shows the layers changed after the other,
    unstamped, image was stored, so neither is served."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    private_ds = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    map_id = await _public_map_drawing(
        client, admin_auth_header, test_db_session, public_ds.id, private_ds.id
    )
    await _unstamp(test_db_session, map_id, unstamped)
    layer_id = await _layer_id(client, admin_auth_header, map_id, private_ds.id)
    token = await _share_token(client, admin_auth_header, map_id)

    await _remove(
        client, admin_auth_header, map_id, layer_id, public_ds.id, "delete_layer"
    )

    assert await _anonymous_view(client, map_id) == WITHHELD
    assert not await _share_card_image(client, token, map_id)


@pytest.mark.parametrize("unstamped", ["thumbnail_uri", "og_image_uri"])
async def test_an_unstamped_image_beside_a_current_one_is_served(
    client: AsyncClient, admin_auth_header: dict, test_db_session, unstamped: str
):
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    map_id = await _public_map_with_layer(client, admin_auth_header, public_ds.id)
    await _store_images(client, admin_auth_header, map_id)
    await _unstamp(test_db_session, map_id, unstamped)
    token = await _share_token(client, admin_auth_header, map_id)

    assert await _anonymous_view(client, map_id) == _served(map_id)
    assert await _share_card_image(client, token, map_id)


_ROUTES = {"thumbnail_uri": "thumbnail", "og_image_uri": "og-image"}


async def _stored_keys(session, map_id: str) -> dict[str, str | None]:
    row = await session.get(Map, uuid.UUID(map_id))
    await session.refresh(row)
    return {column: getattr(row, column) for column in _ROUTES}


@pytest.mark.parametrize("unstamped", ["thumbnail_uri", "og_image_uri"])
async def test_replacing_a_stale_image_clears_a_legacy_sibling(
    client: AsyncClient, admin_auth_header: dict, test_db_session, unstamped: str
):
    """Storing a fresh image over a stale one clears the unstamped other image,
    which shows the same removed layer, until a new one is stored for it."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    private_ds = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    map_id = await _public_map_drawing(
        client, admin_auth_header, test_db_session, public_ds.id, private_ds.id
    )
    await _unstamp(test_db_session, map_id, unstamped)
    legacy_key = (await _stored_keys(test_db_session, map_id))[unstamped]
    layer_id = await _layer_id(client, admin_auth_header, map_id, private_ds.id)
    token = await _share_token(client, admin_auth_header, map_id)
    await _remove(
        client, admin_auth_header, map_id, layer_id, public_ds.id, "delete_layer"
    )
    [(replaced, fresh)] = [(c, r) for c, r in _ROUTES.items() if c != unstamped]

    stored = await client.put(
        f"/maps/{map_id}/{fresh}/",
        json={"data_uri": _image_data_uri("PNG")},
        headers=admin_auth_header,
    )
    assert stored.status_code == 204, stored.text

    thumbnail_url = f"/maps/{map_id}/thumbnail/" if fresh == "thumbnail" else None
    og_image_url = f"/maps/{map_id}/og-image/" if fresh == "og-image" else None
    assert await _anonymous_view(client, map_id) == {
        "thumbnail": 200 if thumbnail_url else 404,
        "og-image": 200 if og_image_url else 404,
        "urls": (thumbnail_url, og_image_url),
        "listed": thumbnail_url,
    }
    assert await _share_card_image(client, token, map_id) == bool(og_image_url)
    keys = await _stored_keys(test_db_session, map_id)
    assert keys[unstamped] is None
    assert captured_fingerprint(keys[replaced]) is not None
    with pytest.raises(FileNotFoundError):
        await get_storage().get(resolve_current_storage_key(legacy_key))

    await _store_images(client, admin_auth_header, map_id)
    assert await _anonymous_view(client, map_id) == _served(map_id)


@pytest.mark.parametrize("replaced_key", ["current", "unstamped"])
async def test_replacing_a_current_or_unstamped_image_keeps_a_legacy_sibling(
    client: AsyncClient, admin_auth_header: dict, test_db_session, replaced_key: str
):
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    map_id = await _public_map_with_layer(client, admin_auth_header, public_ds.id)
    await _store_images(client, admin_auth_header, map_id)
    columns = ["thumbnail_uri"] + (["og_image_uri"] * (replaced_key == "unstamped"))
    await _unstamp(test_db_session, map_id, *columns)
    legacy_key = (await _stored_keys(test_db_session, map_id))["thumbnail_uri"]

    stored = await client.put(
        f"/maps/{map_id}/og-image/",
        json={"data_uri": _image_data_uri("PNG")},
        headers=admin_auth_header,
    )
    assert stored.status_code == 204, stored.text

    assert (await _stored_keys(test_db_session, map_id))["thumbnail_uri"] == legacy_key
    assert await _anonymous_view(client, map_id) == _served(map_id)


@pytest.mark.parametrize("sibling", ["current", "stale"])
async def test_replacing_a_stale_image_keeps_a_stamped_sibling(
    client: AsyncClient, admin_auth_header: dict, test_db_session, sibling: str
):
    """Only an unstamped sibling is cleared; a stamped one keeps its key and
    is served or withheld on its own stamp."""
    admin_id = await get_user_id(test_db_session, "admin")
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    private_ds = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    map_id = await _public_map_drawing(
        client, admin_auth_header, test_db_session, public_ds.id, private_ds.id
    )
    layer_id = await _layer_id(client, admin_auth_header, map_id, private_ds.id)
    await _remove(
        client, admin_auth_header, map_id, layer_id, public_ds.id, "delete_layer"
    )
    if sibling == "current":
        # Written directly: an upload here would itself replace the stale key.
        current = await current_image_fingerprint(test_db_session, uuid.UUID(map_id))
        fresh = new_map_asset_key(
            "maps/thumbnails", uuid.UUID(map_id), "png", fingerprint=current
        )
        await get_storage().put(resolve_current_storage_key(fresh), b"\x89PNG")
        await test_db_session.execute(
            update(Map).where(Map.id == uuid.UUID(map_id)).values(thumbnail_uri=fresh)
        )
        await test_db_session.commit()
    kept_key = (await _stored_keys(test_db_session, map_id))["thumbnail_uri"]

    stored = await client.put(
        f"/maps/{map_id}/og-image/",
        json={"data_uri": _image_data_uri("PNG")},
        headers=admin_auth_header,
    )
    assert stored.status_code == 204, stored.text

    assert (await _stored_keys(test_db_session, map_id))["thumbnail_uri"] == kept_key
    view = await _anonymous_view(client, map_id)
    assert view["og-image"] == 200
    assert view["thumbnail"] == (200 if sibling == "current" else 404)


async def test_a_mosaic_whose_source_narrows_withholds_the_images(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """Once a mosaic's tiles are refused because another owner narrowed one of
    its sources, the images captured from those tiles are withheld too."""
    admin_id = await get_user_id(test_db_session, "admin")
    editor_headers, editor_id = await _make_editor(client, admin_auth_header)
    source = await _create_raster_dataset(
        test_db_session, created_by=editor_id, visibility="public"
    )
    mosaic = await _servable_vrt(
        test_db_session, created_by=admin_id, visibility="public"
    )
    await _link_source(test_db_session, mosaic, source, 0)
    await test_db_session.commit()
    map_id = await _public_map_with_layer(client, admin_auth_header, mosaic)
    await _store_images(client, admin_auth_header, map_id)
    token = await _share_token(client, admin_auth_header, map_id)
    assert await _anonymous_view(client, map_id) == _served(map_id)

    narrowed = await client.patch(
        f"/datasets/{source}", json={"visibility": "private"}, headers=editor_headers
    )
    assert narrowed.status_code == 200, narrowed.text
    assert (await _raster_auth_check(client, mosaic)).status_code == 409

    assert await _anonymous_view(client, map_id) == WITHHELD
    assert not await _share_card_image(client, token, map_id)
    owner = await client.get(f"/maps/{map_id}/thumbnail/", headers=admin_auth_header)
    assert owner.status_code == 404


async def test_a_refused_mosaic_withholds_only_the_maps_in_a_batch_that_draw_it(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """In one batch, maps drawing a refused mosaic as a layer or as terrain
    lose their images while a map on other data keeps its own."""
    admin_id = await get_user_id(test_db_session, "admin")
    editor_headers, editor_id = await _make_editor(client, admin_auth_header)
    source = await _create_raster_dataset(
        test_db_session, created_by=editor_id, visibility="public"
    )
    mosaic = await _servable_vrt(
        test_db_session, created_by=admin_id, visibility="public"
    )
    await _link_source(test_db_session, mosaic, source, 0)
    public_ds = await create_dataset(test_db_session, created_by=admin_id)
    tag = uuid.uuid4().hex[:10]
    maps = {
        "layer": await _public_map_with_layer(client, admin_auth_header, mosaic),
        "terrain": await _public_map_with_layer(
            client, admin_auth_header, public_ds.id
        ),
        "plain": await _public_map_with_layer(client, admin_auth_header, public_ds.id),
    }
    await test_db_session.execute(
        update(Map)
        .where(Map.id == uuid.UUID(maps["terrain"]))
        .values(terrain_config={"enabled": True, "source_dataset_id": str(mosaic)})
    )
    await test_db_session.commit()
    for role, map_id in maps.items():
        renamed = await client.put(
            f"/maps/{map_id}", json={"name": f"{tag} {role}"}, headers=admin_auth_header
        )
        assert renamed.status_code == 200, renamed.text
        await _store_images(client, admin_auth_header, map_id)

    async def listed() -> dict[str, str | None]:
        page = await client.get("/maps/", params={"search": tag})
        return {m["id"]: m["thumbnail_url"] for m in page.json()["maps"]}

    assert await listed() == {m: f"/maps/{m}/thumbnail/" for m in maps.values()}

    narrowed = await client.patch(
        f"/datasets/{source}", json={"visibility": "private"}, headers=editor_headers
    )
    assert narrowed.status_code == 200, narrowed.text

    plain = maps["plain"]
    assert await listed() == {
        maps["layer"]: None,
        maps["terrain"]: None,
        plain: f"/maps/{plain}/thumbnail/",
    }
    rows = [await test_db_session.get(Map, uuid.UUID(m)) for m in maps.values()]
    for row in rows:
        await test_db_session.refresh(row)
    assert await readable_stored_images_by_map(test_db_session, rows, None) == {
        uuid.UUID(plain): frozenset({"thumbnail_uri", "og_image_uri"})
    }


async def _unlink_source(session, mosaic: uuid.UUID, source: uuid.UUID) -> None:
    await session.execute(
        text(
            "DELETE FROM catalog.vrt_source_links "
            "WHERE vrt_dataset_id = :vrt AND source_dataset_id = :src"
        ),
        {"vrt": str(mosaic), "src": str(source)},
    )
    await session.commit()


async def test_a_mosaic_that_drops_a_narrowed_source_still_withholds_the_images(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """Images captured while a mosaic had other sources are withheld until
    the map is saved again, and served once the same sources are back."""
    admin_id = await get_user_id(test_db_session, "admin")
    editor_headers, editor_id = await _make_editor(client, admin_auth_header)
    kept = await _create_raster_dataset(
        test_db_session, created_by=admin_id, visibility="public"
    )
    narrowed = await _create_raster_dataset(
        test_db_session, created_by=editor_id, visibility="public"
    )
    mosaic = await _servable_vrt(
        test_db_session, created_by=admin_id, visibility="public"
    )
    await _link_source(test_db_session, mosaic, kept, 0)
    await _link_source(test_db_session, mosaic, narrowed, 1)
    map_id = await _public_map_with_layer(client, admin_auth_header, mosaic)
    await _store_images(client, admin_auth_header, map_id)
    assert await _anonymous_view(client, map_id) == _served(map_id)

    private = await client.patch(
        f"/datasets/{narrowed}", json={"visibility": "private"}, headers=editor_headers
    )
    assert private.status_code == 200, private.text
    assert await _anonymous_view(client, map_id) == WITHHELD

    await _unlink_source(test_db_session, mosaic, narrowed)
    assert (await _raster_auth_check(client, mosaic)).status_code != 409
    assert await _anonymous_view(client, map_id) == WITHHELD
    owner = await client.get(f"/maps/{map_id}/thumbnail/", headers=admin_auth_header)
    assert owner.status_code == 404

    await _link_source(test_db_session, mosaic, narrowed, 1)
    public = await client.patch(
        f"/datasets/{narrowed}", json={"visibility": "public"}, headers=editor_headers
    )
    assert public.status_code == 200, public.text
    assert await _anonymous_view(client, map_id) == _served(map_id)


async def test_the_fingerprint_follows_a_terrain_mosaics_sources(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    layer_ds = await create_dataset(test_db_session, created_by=admin_id)
    source = await _create_raster_dataset(
        test_db_session, created_by=admin_id, visibility="public"
    )
    mosaic = await _servable_vrt(
        test_db_session, created_by=admin_id, visibility="public"
    )
    await _link_source(test_db_session, mosaic, source, 0)
    map_id = uuid.UUID(
        await _public_map_with_layer(client, admin_auth_header, layer_ds.id)
    )
    await test_db_session.execute(
        update(Map)
        .where(Map.id == map_id)
        .values(terrain_config={"enabled": True, "source_dataset_id": str(mosaic)})
    )
    await test_db_session.commit()

    linked = await current_image_fingerprint(test_db_session, map_id)
    assert linked == image_fingerprint(
        [layer_ds.id, mosaic], {mosaic: await _query_digest(test_db_session, [source])}
    )
    await _unlink_source(test_db_session, mosaic, source)
    assert await current_image_fingerprint(test_db_session, map_id) == (
        image_fingerprint([layer_ds.id, mosaic])
    )


async def test_the_fingerprint_reads_one_row_per_drawn_dataset(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    admin_id = await get_user_id(test_db_session, "admin")
    layer_ds = await create_dataset(test_db_session, created_by=admin_id)
    sources = [
        await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )
        for _ in range(3)
    ]
    mosaic = await _servable_vrt(
        test_db_session, created_by=admin_id, visibility="public"
    )
    for position, source in enumerate(reversed(sorted(sources, key=str))):
        await _link_source(test_db_session, mosaic, source, position)
    map_id = uuid.UUID(
        await _public_map_with_layer(client, admin_auth_header, layer_ds.id)
    )
    await _add_layer_directly(test_db_session, str(map_id), mosaic)

    read: list[int] = []
    execute = test_db_session.execute

    async def counting(statement, *args, **kwargs):
        result = (await execute(statement, *args, **kwargs)).all()
        read.append(len(result))
        return _Rows(result)

    digest = await _query_digest(test_db_session, sources)
    monkeypatch.setattr(test_db_session, "execute", counting)
    drawn = await sharing._datasets_drawn(test_db_session, {map_id: None})

    assert read == [2]
    assert drawn[map_id].fingerprint == image_fingerprint(
        [layer_ds.id, mosaic], {mosaic: digest}
    )


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows
