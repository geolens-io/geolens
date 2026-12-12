"""A dataset's response links its data, and its page has a preview for crawlers."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain.models import RecordDistribution
from tests.factories import (
    create_dataset,
    create_raster_dataset,
    create_roleless_user,
    get_user_id,
)
from tests.test_map_link_preview_3018 import (
    APP_URL,
    _meta,
    public_app_url,  # noqa: F401 - pytest fixture
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("public_app_url")]


def _by_rel(links: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for link in links:
        grouped.setdefault(link["rel"], []).append(link)
    return grouped


async def test_a_vector_dataset_links_its_downloads_features_and_tiles(
    client: AsyncClient, test_db_session: AsyncSession
) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(
        test_db_session, created_by=admin_id, visibility="public"
    )
    test_db_session.add_all(
        RecordDistribution(
            record_id=dataset.record_id,
            distribution_type=kind,
            format=fmt,
            url=url,
            title=title,
            media_type=media_type,
        )
        for kind, fmt, url, title, media_type in (
            (
                "download",
                "gpkg",
                f"/datasets/{dataset.id}/export?format=gpkg",
                "GeoPackage Download",
                "application/geopackage+sqlite3",
            ),
            (
                "ogc_features",
                "geojson",
                f"/collections/{dataset.id}/items",
                "OGC API Features",
                "application/geo+json",
            ),
            (
                "vector_tiles",
                "pbf",
                f"/tiles/data.{dataset.table_name}/{{z}}/{{x}}/{{y}}.pbf",
                "Vector Tiles",
                "application/vnd.mapbox-vector-tile",
            ),
            (
                "api",
                "json",
                "https://example.org/api",
                "Publisher's API",
                None,
            ),
            # An object-storage key, which no reader can open.
            ("download", "cog", "rasters/private/key.tif", "Stored file", None),
        )
    )
    await test_db_session.commit()

    detail = (await client.get(f"/datasets/{dataset.id}")).json()
    record = (await client.get(f"/collections/datasets/items/{dataset.id}")).json()
    collection = (await client.get(f"/collections/{dataset.id}")).json()

    links = _by_rel(detail["links"])
    api = f"{APP_URL}/api"
    assert links["enclosure"] == [
        {
            "rel": "enclosure",
            "href": f"{api}/datasets/{dataset.id}/export?format=gpkg",
            "type": "application/geopackage+sqlite3",
            "title": "GeoPackage Download",
        }
    ]
    assert [link["href"] for link in links["items"]] == [
        f"{api}/collections/{dataset.id}/items"
    ]
    assert links["tiles"][0]["templated"] is True
    assert f"&_v={dataset.tile_cache_version}" in links["tiles"][0]["href"]
    assert (
        _by_rel(collection["links"])["tiles"][0]["href"] == (links["tiles"][0]["href"])
    )
    assert links["related"][0]["href"] == "https://example.org/api"
    assert links["alternate"][0]["href"] == (
        f"{api}/collections/datasets/items/{dataset.id}"
    )
    assert links["collection"][0]["href"] == f"{api}/collections/{dataset.id}"
    # The same entries the catalog record lists.
    assert {d["url"] for d in record["properties"]["distributions"]} == {
        link["href"]
        for rel in ("enclosure", "items", "tiles", "related")
        for link in links[rel]
    }


async def test_a_raster_dataset_links_its_tiles(
    client: AsyncClient, test_db_session: AsyncSession
) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_raster_dataset(
        test_db_session, created_by=admin_id, visibility="public"
    )
    await test_db_session.commit()

    links = _by_rel((await client.get(f"/datasets/{dataset.id}")).json()["links"])

    assert links["tiles"][0]["href"].startswith(f"{APP_URL}/raster-tiles/{dataset.id}/")
    assert "items" not in links
    # No file is stored for it, so there is nothing to download.
    assert await _downloads(client, dataset.id, {}) == [[], []]


async def _downloads(
    client: AsyncClient, dataset_id: uuid.UUID, headers: dict
) -> list[list[str]]:
    """The bulk downloads the detail and collection responses each link."""
    linked = []
    for path in (f"/datasets/{dataset_id}", f"/collections/{dataset_id}"):
        resp = await client.get(path, headers=headers)
        assert resp.status_code == 200, resp.text
        linked.append(
            [x["href"] for x in resp.json()["links"] if x["rel"] == "enclosure"]
        )
    return linked


async def test_a_raster_links_its_cog_to_whoever_may_download_it(
    client: AsyncClient,
    admin_auth_header: dict,
    viewer_auth_header: dict,
    test_db_session: AsyncSession,
) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    public, internal, imported, mosaic = [
        await create_raster_dataset(
            test_db_session,
            created_by=admin_id,
            visibility=visibility,
            record_type=record_type,
            source_format=source_format,
            create_raster_asset=True,
        )
        for visibility, record_type, source_format in (
            ("public", "raster_dataset", "geotiff"),
            ("internal", "raster_dataset", "geotiff"),
            ("public", "raster_dataset", "stac"),
            ("public", "vrt_dataset", "geotiff"),
        )
    ]
    roleless, _ = await create_roleless_user(client, admin_auth_header, test_db_session)
    await test_db_session.commit()

    def cog(dataset) -> list[str]:
        return [f"{APP_URL}/api/datasets/{dataset.id}/download/cog"]

    assert await _downloads(client, public.id, {}) == [cog(public)] * 2
    assert await _downloads(client, internal.id, viewer_auth_header) == (
        [cog(internal)] * 2
    )
    # May read the dataset but lacks the export capability.
    assert await _downloads(client, internal.id, roleless) == [[], []]
    # The file stays at the STAC catalog.
    assert await _downloads(client, imported.id, viewer_auth_header) == [[], []]
    # A mosaic has no single file.
    assert await _downloads(client, mosaic.id, viewer_auth_header) == [[], []]


async def test_an_export_is_linked_only_to_whoever_may_run_it(
    client: AsyncClient,
    admin_auth_header: dict,
    viewer_auth_header: dict,
    test_db_session: AsyncSession,
) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(
        test_db_session, created_by=admin_id, visibility="internal"
    )
    export = f"/datasets/{dataset.id}/export?format=gpkg"
    elsewhere = "https://example.org/wells.gpkg"
    test_db_session.add_all(
        RecordDistribution(
            record_id=dataset.record_id,
            distribution_type="download",
            format="gpkg",
            url=url,
        )
        for url in (export, elsewhere)
    )
    roleless, _ = await create_roleless_user(client, admin_auth_header, test_db_session)
    await test_db_session.commit()

    for linked in await _downloads(client, dataset.id, viewer_auth_header):
        assert set(linked) == {f"{APP_URL}/api{export}", elsewhere}
    assert (await client.get(export, headers=roleless)).status_code == 403
    assert await _downloads(client, dataset.id, roleless) == [[elsewhere]] * 2


async def test_a_public_dataset_page_gets_its_own_escaped_tags(
    client: AsyncClient, test_db_session: AsyncSession
) -> None:
    title = 'Wells <script>alert("x")</script>'
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(
        test_db_session, created_by=admin_id, name=title, visibility="public"
    )
    await test_db_session.commit()

    resp = await client.get(f"/datasets/{dataset.id}/link-preview")

    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    assert "<script>" not in resp.text
    assert _meta(resp.text, "property", "og:title") == title
    assert _meta(resp.text, "property", "og:url") == f"{APP_URL}/datasets/{dataset.id}"
    assert _meta(resp.text, "property", "og:image") == f"{APP_URL}/og-image.png"


async def test_a_private_dataset_looks_like_a_missing_one_even_to_its_owner(
    client: AsyncClient, admin_auth_header: dict, test_db_session: AsyncSession
) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    await test_db_session.commit()

    private = await client.get(
        f"/datasets/{dataset.id}/link-preview", headers=admin_auth_header
    )
    missing = await client.get(f"/datasets/{uuid.uuid4()}/link-preview")

    assert private.status_code == missing.status_code == 404
    assert private.json()["detail"] == missing.json()["detail"]
