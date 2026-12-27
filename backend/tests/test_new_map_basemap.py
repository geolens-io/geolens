"""A map made without a basemap starts on the first one that is switched on."""

import secrets
import uuid

import pytest
from httpx import AsyncClient

from app.core.persistent_config import BASEMAPS
from app.modules.catalog.maps.models import Map
from app.modules.settings.basemaps import enabled_basemap_ids
from app.platform.extensions import get_processing_port
from app.processing.ai.schemas import LLMMapSpec
from app.processing.ai.service import _get_available_basemaps, _validate_and_persist_map
from tests.test_manifest_maps_apply import _admin, _apply, _dataset, _layer, _map

_KEYED_URL = "https://tiles.example.com/{z}/{x}/{y}?k={api_key}"


@pytest.fixture
def basemaps(monkeypatch):
    def configure(*entries: tuple) -> None:
        stored = [
            {
                "id": id_,
                "label": id_,
                "enabled": enabled,
                "is_preset": False,
                "url": provider[0]
                if provider
                else f"https://tiles.example.com/styles/{id_}",
                "api_key": provider[1] if len(provider) > 1 else None,
            }
            for id_, enabled, *provider in entries
        ]

        async def get(_db):
            return stored

        monkeypatch.setattr(BASEMAPS, "get", get)

    configure(
        ("custom-keyless", True, _KEYED_URL),
        ("openfreemap-positron", False),
        ("openfreemap-dark", True),
        ("custom-keyed", True, _KEYED_URL, secrets.token_urlsafe()),
        ("openfreemap-bright", True),
    )
    return configure


async def _create(client: AsyncClient, headers: dict, path: str, body: dict) -> dict:
    response = await client.post(path, json=body, headers=headers)
    assert response.status_code == 201, response.text
    map_id = (response.json().get("map") or response.json())["id"]
    detail = await client.get(f"/maps/{map_id}", headers=headers)
    return detail.json()


@pytest.mark.usefixtures("basemaps")
async def test_a_created_map_starts_on_the_first_enabled_basemap(
    client: AsyncClient, admin_auth_header: dict
):
    created = await _create(client, admin_auth_header, "/maps/", {"name": "New"})
    assert created["basemap_style"] == "openfreemap-dark"


@pytest.mark.usefixtures("basemaps")
@pytest.mark.parametrize(
    ("named", "stored"),
    [
        (None, "openfreemap-dark"),
        ("openfreemap-bright", "openfreemap-bright"),
        ("openfreemap-positron", "openfreemap-positron"),
    ],
)
async def test_an_imported_style_keeps_only_a_basemap_it_names(
    client: AsyncClient, admin_auth_header: dict, named: str | None, stored: str
):
    metadata = {} if named is None else {"geolens": {"basemap_style": named}}
    style = {"version": 8, "name": "S", "sources": {}, "layers": []}
    created = await _create(
        client, admin_auth_header, "/maps/import", {**style, "metadata": metadata}
    )
    assert created["basemap_style"] == stored


@pytest.mark.usefixtures("basemaps", "clean_tables")
@pytest.mark.parametrize(
    ("fields", "stored"),
    [
        ({}, "openfreemap-dark"),
        ({"basemap_style": "openfreemap-bright"}, "openfreemap-bright"),
    ],
)
async def test_a_published_map_starts_on_the_first_enabled_basemap(
    test_db_session, fields: dict, stored: str
):
    admin = await _admin(test_db_session)
    dataset_id = await _dataset(test_db_session, admin.id)
    entry = _map("m", _layer("parks", dataset_id=str(dataset_id)), **fields)
    [result] = (await _apply(test_db_session, admin, entry)).maps
    map_obj = await test_db_session.get(Map, result.map_id)
    assert map_obj.basemap_style == stored


async def test_with_every_basemap_off_a_map_keeps_the_column_default(
    client: AsyncClient, admin_auth_header: dict, basemaps
):
    basemaps(("openfreemap-dark", False), ("openfreemap-positron", False))
    created = await _create(client, admin_auth_header, "/maps/", {"name": "New"})
    assert created["basemap_style"] == "openfreemap-positron"


@pytest.mark.usefixtures("basemaps", "clean_tables")
@pytest.mark.parametrize(
    ("requested", "stored"),
    [
        ("openfreemap-positron", "openfreemap-dark"),
        ("openfreemap-bright", "openfreemap-bright"),
    ],
)
async def test_a_generated_map_chooses_among_the_enabled_basemaps(
    test_db_session, requested: str, stored: str
):
    picker = await enabled_basemap_ids(test_db_session)
    assert picker == ["openfreemap-dark", "custom-keyed", "openfreemap-bright"]
    offered = await _get_available_basemaps(test_db_session)
    assert offered == picker

    admin = await _admin(test_db_session)
    spec = LLMMapSpec(name="Generated", layers=[], basemap_style=requested)
    result = await _validate_and_persist_map(
        test_db_session,
        admin,
        {"admin"},
        spec,
        basemap_ids=offered,
        port=get_processing_port(),
    )
    saved = await test_db_session.get(
        Map, uuid.UUID(result["map_id"]), populate_existing=True
    )
    assert saved.basemap_style == stored


async def test_no_basemaps_for_picker_or_generator(test_db_session, basemaps):
    basemaps()
    assert await enabled_basemap_ids(test_db_session) == []
    assert await _get_available_basemaps(test_db_session) in (None, [])
