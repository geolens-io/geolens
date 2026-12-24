"""Every map and sharing write route judges its caller again after its locks.

One case per route: an admin acts on another account's map or dataset, and
loses the admin role at the moment the write is judged after its locks (the
``_before_recheck`` seam). Each write is refused as a new request by that
account would be, and leaves the catalog as it was.

Requirements: the docker database must be running with migrations applied.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as db_module
import app.processing.ingest.router as ingest_router
from app.modules.auth.models import User
from app.modules.catalog import write_recheck
from app.modules.catalog.datasets.domain.models import DatasetGroupGrant
from app.modules.catalog.maps.models import (
    Map,
    MapGroupGrant,
    MapLayer,
    MapShareToken,
)
from app.modules.embed_tokens.models import EmbedToken
from app.platform.cache import revocation
from app.platform.write_fence import system_write
from app.processing.raster.models import RasterAsset, VrtGeneration
from tests.factories import create_dataset
from tests.test_dataset_group_grants import _new_group
from tests.test_maps_import_arcgis import _body as _arcgis_body
from tests.test_maps_import_arcgis import _webmap
from tests.test_map_share_waits_on_dataset_change import _until_blocked
from tests.test_maps_og_image import _valid_png_data_uri
from tests.test_vrt_source_authz_1172 import (
    _create_raster_dataset,
    _create_vrt_dataset,
    _link_source,
)
from tests.write_recheck_races import (  # noqa: F401 - fixtures
    _deactivate,
    _demote_to_viewer,
    at_recheck,
    people,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures(
        "fenced_test_sessions", "_init_tile_pool_for_tests", "clean_tables"
    ),
]

_STYLE = {"version": 8, "sources": {}, "layers": []}

# Route handler -> the request that reaches it, built from the staged rows.
ROUTE_CASES: dict[str, Any] = {
    "create_map_endpoint": lambda s: ("POST", "/maps/", {"name": "Second"}),
    "update_map_endpoint": lambda s: ("PUT", f"/maps/{s['map']}", {"name": "Renamed"}),
    "patch_map_endpoint": lambda s: (
        "PATCH",
        f"/maps/{s['map']}",
        {"owner_id": str(s["target"])},
    ),
    "delete_map_endpoint": lambda s: ("DELETE", f"/maps/{s['map']}", None),
    "duplicate_map_endpoint": lambda s: ("POST", f"/maps/{s['map']}/duplicate/", None),
    "import_map_style_endpoint": lambda s: ("POST", "/maps/import", _STYLE),
    "import_arcgis_webmap_endpoint": lambda s: (
        "POST",
        "/maps/import/arcgis-webmap/",
        _arcgis_body(_webmap()),
    ),
    "add_layer_endpoint": lambda s: (
        "POST",
        f"/maps/{s['map']}/layers",
        {"dataset_id": str(s["other_dataset"])},
    ),
    "patch_map_layers_endpoint": lambda s: (
        "PATCH",
        f"/maps/{s['map']}/layers",
        {"added": [{"dataset_id": str(s["other_dataset"])}]},
    ),
    "remove_layer_endpoint": lambda s: (
        "DELETE",
        f"/maps/{s['map']}/layers/{s['layer']}",
        None,
    ),
    "bulk_delete_layers_endpoint": lambda s: (
        "POST",
        f"/maps/{s['map']}/layers/bulk-delete",
        {"layer_ids": [s["layer"]]},
    ),
    "upload_thumbnail": lambda s: (
        "PUT",
        f"/maps/{s['map']}/thumbnail/",
        {"data_uri": _valid_png_data_uri()},
    ),
    "upload_og_image": lambda s: (
        "PUT",
        f"/maps/{s['map']}/og-image/",
        {"data_uri": _valid_png_data_uri()},
    ),
    "set_map_groups_endpoint": lambda s: (
        "PUT",
        f"/maps/{s['map']}/groups/",
        {"group_ids": [s["group"]]},
    ),
    "share_map_endpoint": lambda s: ("POST", f"/maps/{s['bare_map']}/share/", {}),
    "update_map_share_token_endpoint": lambda s: (
        "PATCH",
        f"/maps/{s['map']}/share/",
        {"expires_in_days": 1},
    ),
    "rotate_map_share_endpoint": lambda s: (
        "POST",
        f"/maps/{s['map']}/share/rotate/",
        None,
    ),
    "revoke_map_share_endpoint": lambda s: ("DELETE", f"/maps/{s['map']}/share/", None),
    "create_embed_token_endpoint": lambda s: (
        "POST",
        f"/maps/{s['bare_map']}/embed-tokens/",
        {"name": "embed"},
    ),
    "update_embed_token_endpoint": lambda s: (
        "PATCH",
        f"/maps/{s['map']}/embed-tokens/{s['embed_token']}/",
        {"allowed_origins": None},
    ),
    "rotate_embed_token_endpoint": lambda s: (
        "POST",
        f"/maps/{s['map']}/embed-tokens/{s['embed_token']}/rotate/",
        None,
    ),
    "revoke_embed_token_endpoint": lambda s: (
        "DELETE",
        f"/maps/{s['map']}/embed-tokens/{s['embed_token']}/",
        None,
    ),
    "bulk_revoke": lambda s: (
        "POST",
        "/admin/embed-tokens/bulk-revoke/",
        {"token_ids": [s["embed_token"]]},
    ),
    "set_dataset_groups_endpoint": lambda s: (
        "PUT",
        f"/datasets/{s['dataset']}/groups/",
        {"group_ids": [s["group"]]},
    ),
    "regenerate_vrt_endpoint": lambda s: (
        "POST",
        f"/datasets/{s['vrt']}/vrt/regenerate/",
        None,
    ),
    "add_vrt_source": lambda s: (
        "POST",
        f"/ingest/vrt/{s['vrt']}/sources/",
        {"source_dataset_id": str(s["spare_source"])},
    ),
    "remove_vrt_source": lambda s: (
        "DELETE",
        f"/ingest/vrt/{s['vrt']}/sources/{s['sources'][0]}/",
        None,
    ),
}


# What the caller loses when the write is judged again, and the refusal a new
# request by them would get. Losing the admin role is the default: 403.
_LOSSES: dict[str, tuple[Any, int]] = {
    # Any account that can read a map may copy it, whatever its role.
    "duplicate_map_endpoint": (_deactivate, 401),
    # A private VRT is hidden from an account that is no longer an admin.
    "regenerate_vrt_endpoint": (_demote_to_viewer, 404),
}


async def _ok(response, *statuses: int) -> dict:
    assert response.status_code in (statuses or (200, 201)), response.text
    return response.json()


@pytest.fixture
async def stage(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    people: dict,  # noqa: F811
) -> dict:
    """The owner's public map with a layer, a share link and an embed token,
    a second map with a layer and no links, a private dataset and a VRT of
    theirs, and a group nobody is in."""
    owner_headers, owner_id = people["owner"]
    dataset = await create_dataset(
        test_db_session, created_by=owner_id, visibility="public"
    )
    other = await create_dataset(
        test_db_session, created_by=owner_id, visibility="public"
    )
    private = await create_dataset(
        test_db_session, created_by=owner_id, visibility="private"
    )
    staged: dict = {
        "target": people["target"],
        "other_dataset": other.id,
        "dataset": private.id,
        "group": await _new_group(client, admin_auth_header, []),
    }
    for key in ("map", "bare_map"):
        created = await _ok(
            await client.post(
                "/maps/", json={"name": f"m-{key}"}, headers=owner_headers
            )
        )
        layer = await _ok(
            await client.post(
                f"/maps/{created['id']}/layers",
                json={"dataset_id": str(dataset.id)},
                headers=owner_headers,
            )
        )
        await _ok(
            await client.put(
                f"/maps/{created['id']}",
                json={"visibility": "public"},
                headers=admin_auth_header,
            )
        )
        staged[key] = created["id"]
        staged.setdefault("layer", layer["id"])
    await _ok(
        await client.post(
            f"/maps/{staged['map']}/share/", json={}, headers=owner_headers
        )
    )
    token = await _ok(
        await client.post(
            f"/maps/{staged['map']}/embed-tokens/",
            json={"name": "embed"},
            headers=owner_headers,
        )
    )
    staged["embed_token"] = token["id"]
    staged["vrt"] = await _create_vrt_dataset(test_db_session, created_by=owner_id)
    staged["sources"] = [
        await _create_raster_dataset(test_db_session, created_by=owner_id)
        for _ in range(3)
    ]
    for position, source_id in enumerate(staged["sources"]):
        await _link_source(test_db_session, staged["vrt"], source_id, position)
    staged["spare_source"] = await _create_raster_dataset(
        test_db_session, created_by=owner_id
    )
    return staged


async def _catalog() -> list:
    """Every row a map or sharing write can change, as committed."""
    watched = [
        select(
            Map.id,
            Map.name,
            Map.visibility,
            Map.created_by,
            Map.thumbnail_uri,
            Map.og_image_uri,
            Map.updated_at,
        ).order_by(Map.id),
        select(MapLayer.id, MapLayer.map_id, MapLayer.dataset_id).order_by(MapLayer.id),
        select(MapGroupGrant.map_id, MapGroupGrant.group_id),
        select(DatasetGroupGrant.dataset_id, DatasetGroupGrant.group_id),
        select(
            MapShareToken.id, MapShareToken.is_active, MapShareToken.expires_at
        ).order_by(MapShareToken.id),
        select(
            EmbedToken.id, EmbedToken.is_active, EmbedToken.allowed_origins
        ).order_by(EmbedToken.id),
        select(RasterAsset.dataset_id, RasterAsset.status).order_by(
            RasterAsset.dataset_id
        ),
        select(VrtGeneration.id),
    ]
    async with db_module.async_session() as session:
        return [(await session.execute(query)).all() for query in watched]


@pytest.mark.parametrize("route", sorted(ROUTE_CASES))
async def test_a_caller_demoted_when_the_write_is_judged_again_is_refused(
    client: AsyncClient,
    people: dict,  # noqa: F811
    stage: dict,
    at_recheck,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    admin_headers, admin_id = people["admin"]
    method, url, body = ROUTE_CASES[route](stage)

    async def no_source_errors(*args, **kwargs):
        return []

    # The staged rasters have no files to compare; the write is what's judged.
    monkeypatch.setattr(ingest_router, "validate_sources_async", no_source_errors)
    before = await _catalog()
    loss, refusal = _LOSSES.get(route, (_demote_to_viewer, 403))
    judged = at_recheck(loss(admin_id))

    response = await client.request(method, url, json=body, headers=admin_headers)

    assert judged(), "the write was never judged after its locks"
    assert response.status_code == refusal, response.text
    assert await _catalog() == before


# Each embed token write, on the staged map's token, and the rows it changes
# besides its map: the token, and the revocation generation it advances. A
# mint held its map's tokens before it was first judged after its locks.
_EMBED_WRITES = {
    **{
        name: ROUTE_CASES[name]
        for name in (
            "update_embed_token_endpoint",
            "rotate_embed_token_endpoint",
            "rotate_map_share_endpoint",
            "revoke_embed_token_endpoint",
            "bulk_revoke",
        )
    },
    "create_embed_token_endpoint": lambda s: (
        "POST",
        f"/maps/{s['map']}/embed-tokens/",
        {"name": "replacement"},
    ),
}
_EMBED_WAITS = [
    (route, held)
    for route in sorted(_EMBED_WRITES)
    for held in ("token", "generation")
    if (route, held) != ("create_embed_token_endpoint", "token")
]


@pytest.mark.parametrize(("route", "held"), _EMBED_WAITS)
async def test_an_embed_token_write_is_judged_after_it_waits_on_a_row_it_changes(
    client: AsyncClient,
    people: dict,  # noqa: F811
    stage: dict,
    route: str,
    held: str,
) -> None:
    admin_headers, admin_id = people["admin"]
    method, url, body = _EMBED_WRITES[route](stage)
    before = await _catalog()
    row = (
        select(EmbedToken.id)
        .where(EmbedToken.id == uuid.UUID(stage["embed_token"]))
        .with_for_update()
        if held == "token"
        else sa.text(f"SELECT 1 FROM {revocation._TABLE} FOR UPDATE")
    )

    async with db_module.async_session() as holder:
        await holder.execute(row)
        write = asyncio.create_task(
            client.request(method, url, json=body, headers=admin_headers)
        )
        try:
            await _until_blocked(holder, write)
            await holder.execute(_deactivate(admin_id))
        finally:
            await holder.commit()
        response = await write

    assert response.status_code == 401, response.text
    assert await _catalog() == before


@pytest.mark.parametrize(
    ("route", "account"),
    [
        ("create_embed_token_endpoint", "admin"),
        ("rotate_map_share_endpoint", "admin"),
        ("rotate_embed_token_endpoint", "owner"),
        ("rotate_map_share_endpoint", "owner"),
    ],
)
async def test_a_replacing_mint_waits_for_its_accounts_before_the_generation(
    client: AsyncClient,
    people: dict,  # noqa: F811
    stage: dict,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    account: str,
) -> None:
    """Every embed token revocation advances one generation row, so a mint
    holds it only once it has nothing else to wait for: neither its caller's
    account nor, in an admin's rotation, that of the owner whose token it
    stays."""
    admin_headers, _ = people["admin"]
    _, held_id = people[account]
    method, url, body = _EMBED_WRITES[route](stage)
    # The test holds the account for as long as it looks at the generation.
    monkeypatch.setattr(write_recheck, "REQUEST_LOCK_TIMEOUT", "60s")

    async with db_module.async_session() as holder:
        await holder.execute(
            select(User.id).where(User.id == held_id).with_for_update()
        )
        mint = asyncio.create_task(
            client.request(method, url, json=body, headers=admin_headers)
        )
        try:
            await _until_blocked(holder, mint)
            async with db_module.async_session() as revoker:
                await revoker.execute(
                    sa.text(f"SELECT 1 FROM {revocation._TABLE} FOR UPDATE NOWAIT")
                )
        finally:
            await holder.commit()
        response = await mint

    assert response.status_code in (200, 201), response.text


@pytest.mark.parametrize(
    "route", ["rotate_embed_token_endpoint", "rotate_map_share_endpoint"]
)
async def test_a_rotation_that_cannot_get_its_kept_creators_account_answers_409(
    client: AsyncClient,
    people: dict,  # noqa: F811
    stage: dict,
    route: str,
) -> None:
    admin_headers, _ = people["admin"]
    _, owner_id = people["owner"]
    method, url, body = ROUTE_CASES[route](stage)
    before = await _catalog()

    async with db_module.async_session() as holder:
        await holder.execute(
            select(User.id).where(User.id == owner_id).with_for_update()
        )
        response = await asyncio.wait_for(
            client.request(method, url, json=body, headers=admin_headers), 30
        )

    assert response.status_code == 409, response.text
    assert write_recheck.ACCOUNT_BUSY in response.text
    assert await _catalog() == before


async def _active_tokens(map_id: str) -> list:
    """The id and origins of each active embed token of the map, as committed."""
    async with db_module.async_session() as session:
        rows = await session.execute(
            select(EmbedToken.id, EmbedToken.allowed_origins).where(
                EmbedToken.map_id == uuid.UUID(map_id),
                EmbedToken.is_active.is_(True),
            )
        )
        return rows.all()


@pytest.mark.usefixtures("enterprise_edition")
@pytest.mark.parametrize(
    "route", ["rotate_embed_token_endpoint", "rotate_map_share_endpoint"]
)
async def test_a_rotation_keeps_origins_committed_while_it_waits_on_the_map(
    client: AsyncClient,
    people: dict,  # noqa: F811
    stage: dict,
    route: str,
) -> None:
    owner_headers, _ = people["owner"]
    method, url, body = ROUTE_CASES[route](stage)
    origins = ["https://added-elsewhere.example"]

    async with db_module.async_session() as holder:
        await holder.execute(
            select(Map.id)
            .where(Map.id == uuid.UUID(stage["map"]))
            .with_for_update(key_share=True)
        )
        with system_write(holder, "a test's stand-in for another tab"):
            await holder.execute(
                sa.update(EmbedToken)
                .where(EmbedToken.id == uuid.UUID(stage["embed_token"]))
                .values(allowed_origins=origins)
            )
        rotation = asyncio.create_task(
            client.request(method, url, json=body, headers=owner_headers)
        )
        try:
            await _until_blocked(holder, rotation)
        finally:
            await holder.commit()
        response = await rotation

    rotated = await _ok(response)
    token = rotated.get("embed_token", rotated)
    assert token["allowed_origins"] == origins
    assert await _active_tokens(stage["map"]) == [(uuid.UUID(token["id"]), origins)]


@pytest.mark.usefixtures("enterprise_edition")
async def test_two_rotations_of_one_embed_token_leave_one_with_its_origins(
    client: AsyncClient,
    people: dict,  # noqa: F811
    stage: dict,
) -> None:
    owner_headers, _ = people["owner"]
    origins = ["https://allowed.example"]
    await _ok(
        await client.patch(
            f"/maps/{stage['map']}/embed-tokens/{stage['embed_token']}/",
            json={"allowed_origins": origins},
            headers=owner_headers,
        )
    )
    method, url, body = ROUTE_CASES["rotate_embed_token_endpoint"](stage)

    async with db_module.async_session() as holder:
        # Both are admitted and wait here before either replaces the token.
        await holder.execute(
            select(Map.id)
            .where(Map.id == uuid.UUID(stage["map"]))
            .with_for_update(key_share=True)
        )
        rotations = [
            asyncio.create_task(
                client.request(method, url, json=body, headers=owner_headers)
            )
            for _ in range(2)
        ]
        try:
            await _until_blocked(holder, rotations[0])
        finally:
            await holder.commit()
        responses = await asyncio.gather(*rotations)

    won, lost = sorted(responses, key=lambda response: response.status_code)
    assert won.status_code == 201, won.text
    # Past the bound on its wait for the map, the second answers 409 instead.
    assert lost.status_code in (404, 409), lost.text
    assert await _active_tokens(stage["map"]) == [
        (uuid.UUID(won.json()["id"]), origins)
    ]


async def test_the_same_writes_go_through_for_an_admin_who_keeps_the_role(
    client: AsyncClient,
    people: dict,  # noqa: F811
    stage: dict,
) -> None:
    """The cases above reach their writes: without the demotion one of each
    kind is accepted."""
    admin_headers, _ = people["admin"]
    for route in (
        "add_layer_endpoint",
        "set_map_groups_endpoint",
        "share_map_endpoint",
    ):
        method, url, body = ROUTE_CASES[route](stage)
        response = await client.request(method, url, json=body, headers=admin_headers)
        assert response.status_code in (200, 201), (route, response.text)
