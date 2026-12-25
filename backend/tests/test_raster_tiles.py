"""Integration tests for raster tile auth-check endpoint and raster token branch.

Tests:
  - GET /tiles/raster-auth-check/?dataset_id=... (nginx auth_request target)
  - GET /tiles/token/{dataset_id}/ raster branch

Requirements:
  - Docker database must be running (docker compose up db)
  - Alembic migrations must be applied
"""

import time
import uuid
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.geo import wkt_crs_facts
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.processing.raster.models import RasterAsset
from app.processing.tiles.router import (
    _dem_nodata_param,
    _raster_maxzoom_from_metadata,
)

from tests.conftest import get_auth_header
from tests.factories import create_raster_dataset, get_user_id


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_admin_id(session) -> uuid.UUID:
    return await get_user_id(session, "admin")


async def _create_raster_dataset(
    session,
    *,
    created_by: uuid.UUID,
    visibility: str = "public",
    record_status: str = "published",
    record_type: str = "raster_dataset",
    with_asset: bool = True,
    is_dem: bool = False,
    nodata: str | None = None,
    dtype: str | None = None,
    band_count: int | None = None,
    band_info: list | None = None,
    storage_backend: str = "local",
) -> tuple[Record, Dataset, RasterAsset | None]:
    """Create a Record + Dataset (+ optional RasterAsset) for raster tests."""
    dataset = await create_raster_dataset(
        session,
        created_by=created_by,
        name=f"Raster Tile Test {uuid.uuid4().hex[:6]}",
        description="Dataset for raster tile tests",
        theme_category=["test"],
        visibility=visibility,
        record_status=record_status,
        record_type=record_type,
        table_name=f"raster_tile_test_{uuid.uuid4().hex[:8]}",
        source_filename="test.tif",
    )
    record = await session.get(Record, dataset.record_id)

    raster_asset = None
    if with_asset:
        raster_asset = RasterAsset(
            dataset_id=dataset.id,
            asset_uri=f"rasters/{dataset.id}/abc123/source.cog.tif",
            storage_backend=storage_backend,
            is_dem=is_dem,
            band_info=band_info,
            nodata=nodata,
            dtype=dtype,
            band_count=band_count,
        )
        session.add(raster_asset)
        await session.commit()
        await session.refresh(raster_asset)

    return record, dataset, raster_asset


async def _create_vector_dataset(
    session,
    *,
    created_by: uuid.UUID,
    visibility: str = "public",
    record_status: str = "published",
) -> tuple[Record, Dataset]:
    """Create a vector Record + Dataset for contrast tests."""
    record = Record(
        title=f"Vector Tile Test {uuid.uuid4().hex[:6]}",
        summary="Dataset for vector tile contrast tests",
        theme_category=["test"],
        visibility=visibility,
        record_status=record_status,
        record_type="vector_dataset",
        created_by=created_by,
    )
    session.add(record)
    await session.flush()

    dataset = Dataset(
        record_id=record.id,
        table_name=f"vector_tile_test_{uuid.uuid4().hex[:8]}",
        source_format="geojson",
        source_filename="test.geojson",
    )
    session.add(dataset)
    await session.flush()
    await session.commit()
    await session.refresh(dataset)
    return record, dataset


class TestRasterTokenZoomMetadata:
    """Pure unit tests for raster token zoom-range derivation."""

    def test_derives_maxzoom_from_meter_resolution(self):
        asset = RasterAsset(
            dataset_id=uuid.uuid4(),
            asset_uri="rasters/test/dem.tif",
            storage_backend="local",
            epsg=3857,
            res_x=1.39,
            res_y=1.39,
        )

        assert _raster_maxzoom_from_metadata(asset, None) == 17

    def test_derives_maxzoom_from_naip_resolution(self):
        asset = RasterAsset(
            dataset_id=uuid.uuid4(),
            asset_uri="rasters/test/naip.tif",
            storage_backend="local",
            epsg=3857,
            res_x=0.6,
            res_y=0.6,
        )

        assert _raster_maxzoom_from_metadata(asset, None) == 18

    def test_falls_back_to_legacy_maxzoom_without_metadata(self):
        assert _raster_maxzoom_from_metadata(None, None) == 18

    # The degrees-vs-metres decision was `epsg == 4326`, so every
    # other geographic CRS had its degree resolutions read as metres and
    # derived maxzoom 22 instead of 7 (measured on the live ETOPO 9518
    # dataset). Fixtures mirror that raster: 21600x10800 at 1/60 degree.

    _ETOPO_BOUNDS = [-180.0, -90.0, 180.0, 90.0]
    _ETOPO_RES = 1.0 / 60.0

    def _etopo_asset(self, *, epsg: int | None, crs_wkt: str | None) -> RasterAsset:
        return RasterAsset(
            dataset_id=uuid.uuid4(),
            asset_uri="rasters/test/etopo.tif",
            storage_backend="local",
            epsg=epsg,
            crs_wkt=crs_wkt,
            **wkt_crs_facts(crs_wkt),
            res_x=self._ETOPO_RES,
            res_y=self._ETOPO_RES,
            width=21600,
            height=10800,
        )

    def test_epsg_4326_without_wkt_still_reads_degrees(self):
        asset = self._etopo_asset(epsg=4326, crs_wkt=None)
        assert _raster_maxzoom_from_metadata(asset, self._ETOPO_BOUNDS) == 7

    @pytest.mark.parametrize(
        ("epsg", "crs_wkt"),
        [
            (
                4326,
                'GEOGCRS["WGS 84",DATUM["World Geodetic System 1984",'
                'ELLIPSOID["WGS 84",6378137,298.257223563]],CS[ellipsoidal,2],'
                'AXIS["latitude",north],AXIS["longitude",east],'
                'ANGLEUNIT["degree",0.0174532925199433]]',
            ),
            (
                4269,
                'GEOGCS["NAD83",DATUM["North_American_Datum_1983",'
                'SPHEROID["GRS 1980",6378137,298.257222101]],'
                'UNIT["degree",0.0174532925199433]]',
            ),
            (
                4258,
                'GEOGCS["ETRS89",DATUM["European_Terrestrial_Reference_System_1989",'
                'SPHEROID["GRS 1980",6378137,298.257222101]],'
                'UNIT["degree",0.0174532925199433]]',
            ),
            (
                4979,
                'GEOGCRS["WGS 84",DATUM["World Geodetic System 1984",'
                'ELLIPSOID["WGS 84",6378137,298.257223563]],CS[ellipsoidal,3],'
                'AXIS["latitude",north],AXIS["longitude",east],'
                'AXIS["ellipsoidal height",up],'
                'ANGLEUNIT["degree",0.0174532925199433]]',
            ),
            (
                7912,
                'GEOGCRS["ITRF2014",DYNAMIC[FRAMEEPOCH[2010]],'
                'DATUM["International Terrestrial Reference Frame 2014",'
                'ELLIPSOID["GRS 1980",6378137,298.257222101]],CS[ellipsoidal,3],'
                'AXIS["latitude",north],AXIS["longitude",east],'
                'AXIS["ellipsoidal height",up],'
                'ANGLEUNIT["degree",0.0174532925199433]]',
            ),
            (
                # WKT2:2015 spelling — GEODCRS with an
                # ellipsoidal CS, the form rasterio still emits.
                4269,
                'GEODCRS["NAD83",DATUM["North American Datum 1983",'
                'ELLIPSOID["GRS 1980",6378137,298.257222101]],'
                "CS[ellipsoidal,2],"
                'AXIS["geodetic latitude (Lat)",north],'
                'AXIS["geodetic longitude (Lon)",east],'
                'ANGLEUNIT["degree",0.0174532925199433]]',
            ),
            (
                # EPSG:9518-style compound: geographic horizontal + vertical.
                # This is the live ETOPO repro that derived maxzoom 22.
                9518,
                'COMPOUNDCRS["WGS 84 + EGM2008 height",'
                'GEOGCRS["WGS 84",DATUM["World Geodetic System 1984",'
                'ELLIPSOID["WGS 84",6378137,298.257223563]],CS[ellipsoidal,2],'
                'AXIS["latitude",north],AXIS["longitude",east],'
                'ANGLEUNIT["degree",0.0174532925199433]],'
                'VERTCRS["EGM2008 height",VDATUM["EGM2008 geoid"],'
                'CS[vertical,1],AXIS["gravity-related height",up],'
                'LENGTHUNIT["metre",1]]]',
            ),
        ],
    )
    def test_geographic_crs_derives_same_maxzoom_as_4326(self, epsg, crs_wkt):
        # Every wrong answer here is a plausible integer, so assert the exact
        # value the 4326 path derives, not merely "not 22".
        asset = self._etopo_asset(epsg=epsg, crs_wkt=crs_wkt)
        assert _raster_maxzoom_from_metadata(asset, self._ETOPO_BOUNDS) == 7

    def test_grads_geographic_crs_falls_back_to_bounds_estimate(self):
        # A grads GEOGCS (NTF Paris family) is geographic but its
        # stored resolution is neither metres nor degrees. Pinned behavior:
        # skip the stored resolution and use the bounds/width estimate, which
        # for this global fixture also lands on 7 (vs 22 if the grads value
        # were read as metres).
        grads_wkt = (
            'GEOGCS["NTF (Paris)",DATUM["Nouvelle_Triangulation_Francaise_Paris",'
            'SPHEROID["Clarke 1880 (IGN)",6378249.2,293.4660212936265]],'
            'PRIMEM["Paris",2.33722917],UNIT["grad",0.01570796326794897]]'
        )
        asset = self._etopo_asset(epsg=4807, crs_wkt=grads_wkt)
        assert _raster_maxzoom_from_metadata(asset, self._ETOPO_BOUNDS) == 7

    def test_projected_meter_crs_with_wkt_unchanged(self):
        # 3857 and friends keep reading res_x/res_y as metres.
        wkt = (
            'PROJCS["WGS 84 / Pseudo-Mercator",GEOGCS["WGS 84",'
            'DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],'
            'UNIT["degree",0.0174532925199433]],'
            'PROJECTION["Mercator_1SP"],UNIT["metre",1]]'
        )
        asset = RasterAsset(
            dataset_id=uuid.uuid4(),
            asset_uri="rasters/test/dem.tif",
            storage_backend="local",
            epsg=3857,
            crs_wkt=wkt,
            **wkt_crs_facts(wkt),
            res_x=1.39,
            res_y=1.39,
        )
        assert _raster_maxzoom_from_metadata(asset, None) == 17


# ---------------------------------------------------------------------------
# Auth-check endpoint tests
# ---------------------------------------------------------------------------


class TestRasterAuthCheck:
    """Tests for GET /tiles/raster-auth-check/?dataset_id=..."""

    async def test_auth_check_returns_open_path_for_public_raster(
        self, client: AsyncClient, test_db_session
    ):
        """Public raster dataset, no auth -> 200 with X-GeoLens-Asset-OpenPath header."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 200
        open_path = resp.headers.get("x-geolens-asset-openpath")
        assert open_path is not None
        assert asset.asset_uri in open_path
        # Path should use the configured staging dir (overridden to tmp in tests)
        assert open_path.endswith(asset.asset_uri)
        assert resp.headers.get("x-geolens-cache-status") == "public"

    async def test_auth_check_mismatched_tile_version_is_not_cacheable(
        self, client: AsyncClient, test_db_session
    ):
        """tile_cache_version is advertised in public URLs
        and increments predictably, so a caller could pre-warm the NEXT
        version's nginx cache key with pre-replace bytes. A `v` that does not
        match the dataset's current version must therefore never produce a
        cacheable response — it still serves, but as private."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        current = str(dataset.tile_cache_version)

        # Matching v: cacheable, exactly like an unversioned request.
        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id), "v": current},
        )
        assert resp.status_code == 200
        assert resp.headers.get("x-geolens-cache-status") == "public"

        # Future/wrong v: served, but never cached under the wrong key.
        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id), "v": "999"},
        )
        assert resp.status_code == 200
        assert resp.headers.get("x-geolens-cache-status") == "private"

        # Duplicate v — nginx keys on the FIRST value,
        # Starlette's .get() would return the LAST, so a naive check passes
        # while nginx caches under the future key. Exactly one v is required.
        resp = await client.get(
            f"/tiles/raster-auth-check/?dataset_id={dataset.id}&v=999&v={current}",
        )
        assert resp.status_code == 200
        assert resp.headers.get("x-geolens-cache-status") == "private"

        # nginx matches the param NAME case-insensitively
        # ($arg_v sees V=999); an exact-case backend check would miss it.
        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id), "V": "999"},
        )
        assert resp.status_code == 200
        assert resp.headers.get("x-geolens-cache-status") == "private"

        # No v (copied connect URLs): unchanged legacy behavior.
        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 200
        assert resp.headers.get("x-geolens-cache-status") == "public"

    async def test_auth_check_returns_open_path_for_authenticated_user(
        self, client: AsyncClient, test_db_session
    ):
        """Private raster, valid JWT for owner -> 200 with X-GeoLens-Asset-OpenPath."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )

        auth_header = await get_auth_header(
            client,
            settings.geolens_admin_username,
            settings.geolens_admin_password.get_secret_value(),
        )
        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
            headers=auth_header,
        )
        assert resp.status_code == 200
        open_path = resp.headers.get("x-geolens-asset-openpath")
        assert open_path is not None
        assert open_path.endswith(asset.asset_uri)
        assert resp.headers.get("x-geolens-cache-status") == "private"

    async def test_auth_check_owner_of_restricted_raster_keeps_access(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        viewer_auth_header: dict,
        test_db_session,
    ):
        """The raster auth gate mirrors can_access_dataset, so the
        creator exemption applies here too — a non-admin owner of a restricted
        raster gets 200, while another authenticated non-grantee stays 404."""
        from tests.conftest import _create_test_user

        owner_headers, owner_id = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        record, dataset, asset = await _create_raster_dataset(
            test_db_session,
            created_by=uuid.UUID(owner_id),
            visibility="restricted",
        )

        as_owner = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
            headers=owner_headers,
        )
        assert as_owner.status_code == 200
        assert as_owner.headers.get("x-geolens-asset-openpath") is not None

        as_other = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
            headers=viewer_auth_header,
        )
        assert as_other.status_code == 404

    async def test_auth_check_overlay_denying_creator_wins(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        monkeypatch,
    ):
        """The raster gate consults the permission
        extension rather than hard-coding an owner short-circuit, so an
        overlay policy that deliberately denies a dataset's creator
        (revoked clearance, ABAC) is enforced here too."""
        from tests.conftest import _create_test_user

        import app.platform.extensions as extensions

        owner_headers, owner_id = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        record, dataset, asset = await _create_raster_dataset(
            test_db_session,
            created_by=uuid.UUID(owner_id),
            visibility="restricted",
        )

        class _DenyEveryone:
            async def can_access_dataset(self, *args, **kwargs):
                return False

        monkeypatch.setitem(extensions._extensions, "permission", _DenyEveryone())
        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
            headers=owner_headers,
        )
        assert resp.status_code == 404

    async def test_auth_check_404_for_unauthenticated_private(
        self, client: AsyncClient, test_db_session
    ):
        """Private raster, no auth -> 404, as for a missing dataset."""
        admin_id = await _get_admin_id(test_db_session)
        await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )
        # Use a fresh private dataset
        record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 404

    async def test_auth_check_404_for_nonexistent_dataset(
        self, client: AsyncClient, test_db_session
    ):
        """Random UUID -> 404."""
        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(uuid.uuid4())},
        )
        assert resp.status_code == 404

    async def test_auth_check_404_for_vector_dataset(
        self, client: AsyncClient, test_db_session
    ):
        """Vector dataset ID -> 404 (not a raster dataset)."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset = await _create_vector_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 404

    async def test_auth_check_404_for_no_raster_asset(
        self, client: AsyncClient, test_db_session
    ):
        """Raster record type but no raster_assets row -> 404."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, _ = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public", with_asset=False
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 404

    async def test_auth_check_403_for_invalid_embed_token(
        self, client: AsyncClient, test_db_session
    ):
        """X-Embed-Token header with invalid token -> 403."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
            headers={"X-Embed-Token": "invalid_token_xyz"},
        )
        assert resp.status_code == 403

    async def test_auth_check_blocks_unpublished_for_non_owner(
        self, client: AsyncClient, test_db_session, admin_auth_header: dict
    ):
        """Draft raster, different user -> 404."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="public",
            record_status="draft",
        )

        # Create a non-owner user
        unique = uuid.uuid4().hex[:8]
        username = f"viewer_{unique}"
        password = "TestPass1234!"
        resp = await client.post(
            "/admin/users/",
            json={"username": username, "password": password, "role": "viewer"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201
        viewer_header = await get_auth_header(client, username, password)

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
            headers=viewer_header,
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Issue #186: DEM nodata masking in terrainrgb encoding
# ---------------------------------------------------------------------------


class TestDemNodataParamUnit:
    """Pure unit tests for the DEM nodata resolution helper (#186)."""

    def test_recorded_integer_nodata_preferred(self):
        assert _dem_nodata_param("-32768") == "-32768"

    def test_recorded_float_nodata_kept_as_float(self):
        assert _dem_nodata_param("-9999.5") == "-9999.5"

    def test_integral_float_recorded_emits_integer_literal(self):
        # "-9999.0" should normalize to "-9999" for a clean URL.
        assert _dem_nodata_param("-9999.0") == "-9999"

    def test_missing_nodata_falls_back_to_default_sentinel(self):
        assert _dem_nodata_param(None) == "-9999"
        assert _dem_nodata_param("") == "-9999"
        assert _dem_nodata_param("   ") == "-9999"

    def test_non_numeric_nodata_returns_none(self):
        # "nan"/garbage → rely on the COG's internal mask, inject nothing.
        assert _dem_nodata_param("nan") is None
        assert _dem_nodata_param("not-a-number") is None
        assert _dem_nodata_param("inf") is None


class TestDemTerrainNodataAuthCheck:
    """raster_auth_check emits a nodata= mask in DEM terrainrgb render params (#186)."""

    async def test_dem_with_recorded_nodata_emits_masked_render_params(
        self, client: AsyncClient, test_db_session
    ):
        """DEM with recorded nodata -> terrainrgb render params include that nodata."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="public",
            is_dem=True,
            nodata="-9999",
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 200
        render_params = resp.headers.get("x-geolens-render-params", "")
        assert "algorithm=terrainrgb" in render_params
        # The headline #186 fix: nodata pixels are masked, not encoded as elevation.
        assert "nodata=-9999" in render_params

    async def test_dem_without_recorded_nodata_falls_back_to_sentinel(
        self, client: AsyncClient, test_db_session
    ):
        """DEM with NULL nodata -> render params fall back to the -9999 sentinel."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="public",
            is_dem=True,
            nodata=None,
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 200
        render_params = resp.headers.get("x-geolens-render-params", "")
        assert "algorithm=terrainrgb" in render_params
        assert "nodata=-9999" in render_params

    async def test_non_dem_raster_has_no_nodata_terrainrgb_params(
        self, client: AsyncClient, test_db_session
    ):
        """A non-DEM raster must NOT get terrainrgb/nodata masking."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="public",
            is_dem=False,
            nodata="0",
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )
        assert resp.status_code == 200
        render_params = resp.headers.get("x-geolens-render-params", "")
        assert "algorithm=terrainrgb" not in render_params


class TestDemTerrainResamplingAuthCheck:
    """Titiler reads elevation with nearest unless told otherwise, which repeats
    rows and columns and shows as stripes under a hillshade."""

    async def _render_params(self, client, session, **raster) -> list[str]:
        admin_id = await _get_admin_id(session)
        _, dataset, _ = await _create_raster_dataset(
            session, created_by=admin_id, visibility="public", **raster
        )
        resp = await client.get(
            "/tiles/raster-auth-check/", params={"dataset_id": str(dataset.id)}
        )
        assert resp.status_code == 200
        return resp.headers["x-geolens-render-params"].split("&")

    async def test_dem_decimates_and_warps_with_bilinear(
        self, client: AsyncClient, test_db_session
    ):
        params = await self._render_params(
            client, test_db_session, is_dem=True, nodata="-9999"
        )
        assert "resampling=bilinear" in params
        assert "reproject=bilinear" in params

    async def test_non_dem_raster_keeps_titiler_default_resampling(
        self, client: AsyncClient, test_db_session
    ):
        params = await self._render_params(client, test_db_session, is_dem=False)
        assert not [p for p in params if p.startswith(("resampling=", "reproject="))]


class TestDefaultRescaleAuthCheck:
    """raster_auth_check names the dtype of a raster whose default rescale is
    the data range, and leaves the others on the dtype rescale."""

    async def _headers(self, client, session, **raster):
        admin_id = await _get_admin_id(session)
        _, dataset, _ = await _create_raster_dataset(
            session, created_by=admin_id, **{"band_count": 1, **raster}
        )
        resp = await client.get(
            "/tiles/raster-auth-check/", params={"dataset_id": str(dataset.id)}
        )
        assert resp.status_code == 200
        return resp.headers

    @pytest.mark.parametrize("dtype", ["float32", "float64"])
    async def test_float_raster_is_flagged_and_keeps_the_dtype_fallback(
        self, client: AsyncClient, test_db_session, dtype
    ):
        headers = await self._headers(client, test_db_session, dtype=dtype)
        assert headers.get("x-geolens-data-range-default") == dtype
        assert headers["x-geolens-render-params"] == "rescale=0,1.0"

    @pytest.mark.parametrize("band_count", [1, 3, 5])
    @pytest.mark.parametrize("dtype", ["uint16", "uint32", "int8", "int16", "int32"])
    async def test_integer_raster_is_flagged_and_keeps_the_dtype_fallback(
        self, client: AsyncClient, test_db_session, dtype, band_count
    ):
        headers = await self._headers(
            client, test_db_session, dtype=dtype, band_count=band_count
        )
        assert headers.get("x-geolens-data-range-default") == dtype
        assert "rescale=0," in headers["x-geolens-render-params"]

    async def test_single_band_uint8_is_flagged(
        self, client: AsyncClient, test_db_session
    ):
        headers = await self._headers(
            client, test_db_session, dtype="uint8", band_info=[{"color_interp": "gray"}]
        )
        assert headers.get("x-geolens-data-range-default") == "uint8"
        assert headers["x-geolens-render-params"] == ""

    @pytest.mark.parametrize(
        "raster",
        [
            pytest.param(
                {
                    "dtype": "uint8",
                    "band_count": 3,
                    "band_info": [{"color_interp": "red"}],
                },
                id="rgb",
            ),
            pytest.param(
                {
                    "dtype": "uint8",
                    "band_count": 4,
                    "band_info": [{"color_interp": "red"}],
                },
                id="rgba",
            ),
            pytest.param(
                {"dtype": "uint8", "band_info": [{"color_interp": "palette"}]},
                id="colour-table",
            ),
            pytest.param(
                {"dtype": "uint8", "band_info": None}, id="colour-table-unknown"
            ),
            pytest.param({"dtype": None}, id="dtype-unknown"),
            pytest.param(
                {"dtype": "uint16", "storage_backend": "remote"}, id="remote-unsigned"
            ),
            pytest.param(
                {"dtype": "int16", "band_count": 3, "storage_backend": "remote"},
                id="remote-multiband",
            ),
        ],
    )
    async def test_other_rasters_are_not_flagged(
        self, client: AsyncClient, test_db_session, raster
    ):
        headers = await self._headers(client, test_db_session, **raster)
        assert "x-geolens-data-range-default" not in headers

    @pytest.mark.parametrize("dtype", ["float32", "int16", "uint16"])
    async def test_dem_is_not_flagged(
        self, client: AsyncClient, test_db_session, dtype
    ):
        headers = await self._headers(client, test_db_session, dtype=dtype, is_dem=True)
        assert "x-geolens-data-range-default" not in headers
        assert headers["x-geolens-render-params"].startswith("algorithm=terrainrgb")


async def test_a_stored_uint16_raster_is_rendered_over_its_data_range(
    client: AsyncClient, test_db_session, monkeypatch
):
    """The stored dtype and band count reach Titiler as each band's data range."""
    from app.processing.tiles import router as tiles_router

    _, dataset, asset = await _create_raster_dataset(
        test_db_session,
        created_by=await _get_admin_id(test_db_session),
        dtype="uint16",
        band_count=5,
    )
    band = {"min": 0, "percentile_2": 200, "percentile_98": 4100}
    stats = {f"b{i}": {**band, "max": 5000 + i} for i in (1, 2, 3)}
    urls: list[str] = []

    async def fake_get(url: str):
        urls.append(url)
        if "/statistics" in url:
            return httpx.Response(200, json=stats)
        return httpx.Response(
            200, content=b"png", headers={"content-type": "image/png"}
        )

    monkeypatch.setattr(tiles_router, "_titiler_client", MagicMock(get=fake_get))
    resp = await client.get(f"/tiles/raster-proxy/{dataset.id}/0/0/0.png")

    assert resp.status_code == 200, resp.text
    tile_query = parse_qs(urlsplit(urls[-1]).query)
    assert tile_query["url"][0].endswith(asset.asset_uri)
    assert tile_query["bidx"] == ["1", "2", "3"]
    assert tile_query["rescale"] == ["0,5001", "0,5002", "0,5003"]


class TestPaletteRasterAuthCheck:
    """A raster with a colour table is flagged, so the tile proxy can leave
    its class ids unscaled; the render defaults stay for a named colormap."""

    async def _headers(self, client, session, **raster):
        admin_id = await _get_admin_id(session)
        _, dataset, _ = await _create_raster_dataset(
            session, created_by=admin_id, band_count=1, dtype="uint16", **raster
        )
        resp = await client.get(
            "/tiles/raster-auth-check/", params={"dataset_id": str(dataset.id)}
        )
        assert resp.status_code == 200
        return resp.headers

    @pytest.mark.parametrize("storage_backend", ["local", "remote"])
    async def test_palette_raster_is_flagged(
        self, client: AsyncClient, test_db_session, storage_backend
    ):
        headers = await self._headers(
            client,
            test_db_session,
            storage_backend=storage_backend,
            band_info=[{"min": 1, "max": 3, "mean": 2, "color_interp": "palette"}],
        )
        assert headers["x-geolens-palette"] == "1"
        assert headers["x-geolens-render-params"].startswith("rescale=")

    async def test_remote_palette_raster_without_statistics_keeps_the_dtype_rescale(
        self, client: AsyncClient, test_db_session
    ):
        """A named colormap still needs it; the proxy drops it for the table."""
        headers = await self._headers(
            client,
            test_db_session,
            storage_backend="remote",
            band_info=[{"color_interp": "palette"}],
        )
        assert headers["x-geolens-palette"] == "1"
        assert headers["x-geolens-render-params"] == "rescale=0,65535"

    async def test_plain_raster_is_not_flagged(
        self, client: AsyncClient, test_db_session
    ):
        headers = await self._headers(
            client,
            test_db_session,
            band_info=[{"index": 1, "dtype": "uint16", "color_interp": "gray"}],
        )
        assert headers["x-geolens-render-params"] == "rescale=0,65535"
        assert "x-geolens-palette" not in headers


_B1 = {"min": 10, "max": 200, "mean": 90}
_B2 = {"min": 20, "max": 300, "mean": 95}
_B3 = {"min": 30, "max": 400, "mean": 99}
_B4 = {"min": 40, "max": 500, "mean": 99}
_NO_RANGE = {"mean": 99}


class TestRemoteStatisticsRescaleAuthCheck:
    """A remote raster with statistics draws the bands a local one would, each
    rescaled to its own data range, or all of them to the dtype range."""

    async def _render_params(self, client, session, band_info):
        admin_id = await _get_admin_id(session)
        _, dataset, _ = await _create_raster_dataset(
            session,
            created_by=admin_id,
            storage_backend="remote",
            dtype="uint16",
            band_count=len(band_info),
            band_info=band_info,
        )
        resp = await client.get(
            "/tiles/raster-auth-check/", params={"dataset_id": str(dataset.id)}
        )
        assert resp.status_code == 200
        return resp.headers["x-geolens-render-params"]

    @pytest.mark.parametrize(
        ("band_info", "expected"),
        [
            ([_B1], "rescale=10,200"),
            ([_B1, _B2], "bidx=1&rescale=10,200"),
            (
                [_B1, _B2, _B3],
                "bidx=1&bidx=2&bidx=3&rescale=10,200&rescale=20,300&rescale=30,400",
            ),
            (
                [_B1, _B2, _B3, _B4],
                "bidx=1&bidx=2&bidx=3&rescale=10,200&rescale=20,300&rescale=30,400",
            ),
        ],
        ids=["one-band", "two-bands", "three-bands", "four-bands"],
    )
    async def test_drawn_bands_are_selected_and_rescaled_to_their_ranges(
        self, client: AsyncClient, test_db_session, band_info, expected
    ):
        """Two bands draw the first alone; the second would be read as alpha."""
        assert await self._render_params(client, test_db_session, band_info) == expected

    @pytest.mark.parametrize(
        ("band_info", "expected"),
        [
            ([_NO_RANGE], "rescale=0,65535"),
            ([_NO_RANGE, _B2], "bidx=1&rescale=0,65535"),
            (
                [_B1, _NO_RANGE, _B3],
                "bidx=1&bidx=2&bidx=3&rescale=10,200&rescale=0,65535&rescale=30,400",
            ),
            (
                [_B1, _B2, {"min": 30}],
                "bidx=1&bidx=2&bidx=3&rescale=10,200&rescale=20,300&rescale=0,65535",
            ),
            (
                [_B1, _B2, {"max": 400}, _B4],
                "bidx=1&bidx=2&bidx=3&rescale=10,200&rescale=20,300&rescale=0,65535",
            ),
        ],
        ids=[
            "one-band-no-min",
            "two-bands-first-no-min",
            "three-bands-second-no-min",
            "three-bands-third-no-max",
            "four-bands-third-no-min",
        ],
    )
    async def test_a_drawn_band_without_a_range_takes_the_dtype_range_alone(
        self, client: AsyncClient, test_db_session, band_info, expected
    ):
        """Every drawn band gets a value, since a shorter list stretches them all to the first."""
        assert await self._render_params(client, test_db_session, band_info) == expected

    @pytest.mark.parametrize(
        ("band_info", "expected"),
        [
            ([_B1, _NO_RANGE], "bidx=1&rescale=10,200"),
            (
                [_B1, _B2, _B3, _NO_RANGE],
                "bidx=1&bidx=2&bidx=3&rescale=10,200&rescale=20,300&rescale=30,400",
            ),
        ],
        ids=["two-bands-second-no-min", "four-bands-fourth-no-min"],
    )
    async def test_a_band_that_is_not_drawn_needs_no_range(
        self, client: AsyncClient, test_db_session, band_info, expected
    ):
        assert await self._render_params(client, test_db_session, band_info) == expected


# ---------------------------------------------------------------------------
# RBAC regression: inline raster auth vs check_dataset_access
# ---------------------------------------------------------------------------


class TestRasterAuthRbacParity:
    """Verify the inline RBAC in raster_auth_check mirrors check_dataset_access."""

    async def test_private_dataset_non_owner_blocked_by_both_paths(
        self, client: AsyncClient, test_db_session
    ):
        """Private dataset: non-owner viewer is blocked by raster auth (inline RBAC)
        AND by the token endpoint (check_dataset_access). Both must agree."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )

        admin_auth_header = await get_auth_header(
            client,
            settings.geolens_admin_username,
            settings.geolens_admin_password.get_secret_value(),
        )
        username = f"rbac_parity_{uuid.uuid4().hex[:6]}"
        password = "TestPass1234!"
        resp = await client.post(
            "/admin/users/",
            json={"username": username, "password": password, "role": "viewer"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201
        viewer_header = await get_auth_header(client, username, password)

        # Path A: inline RBAC in raster-auth-check
        auth_check_resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
            headers=viewer_header,
        )

        # Path B: check_dataset_access in token endpoint
        token_resp = await client.get(
            f"/tiles/token/{dataset.id}/",
            headers=viewer_header,
        )

        # Both must block the non-owner viewer
        assert auth_check_resp.status_code in (403, 404), (
            f"raster-auth-check returned {auth_check_resp.status_code}, expected 403/404"
        )
        assert token_resp.status_code in (403, 404), (
            f"token endpoint returned {token_resp.status_code}, expected 403/404"
        )

    async def test_public_dataset_accessible_by_both_paths(
        self, client: AsyncClient, test_db_session
    ):
        """Public dataset: unauthenticated access succeeds on both paths."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        # Path A: raster-auth-check (no auth)
        auth_check_resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id)},
        )

        # Path B: token endpoint (no auth)
        token_resp = await client.get(f"/tiles/token/{dataset.id}/")

        # Both must allow access
        assert auth_check_resp.status_code == 200
        assert token_resp.status_code == 200


# ---------------------------------------------------------------------------
# Token endpoint tests
# ---------------------------------------------------------------------------


class TestRasterTokenEndpoint:
    """Tests for GET /tiles/token/{dataset_id}/ raster branch."""

    async def test_raster_token_returns_kind_raster(
        self, client: AsyncClient, test_db_session
    ):
        """Raster dataset -> response has kind=raster, tile_url, bounds, zoom, etc."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        resp = await client.get(f"/tiles/token/{dataset.id}/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["kind"] == "raster"
        assert "tile_url" in data
        assert "{z}" in data["tile_url"]
        assert "{x}" in data["tile_url"]
        assert "{y}" in data["tile_url"]
        assert str(dataset.id) in data["tile_url"]
        assert "bounds" in data
        assert "minzoom" in data
        assert "maxzoom" in data
        assert "tile_size" in data
        assert "format" in data
        assert data["tile_size"] == 256
        assert data["format"] == "png"

    async def test_raster_token_url_carries_credentials_and_versions(
        self, client: AsyncClient, test_db_session
    ):
        from urllib.parse import parse_qs

        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        async def check_template():
            resp = await client.get(f"/tiles/token/{dataset.id}/")
            assert resp.status_code == 200
            data = resp.json()
            path, query_string = data["tile_url"].split("?", 1)
            assert path == f"/raster-tiles/{dataset.id}/tiles/{{z}}/{{x}}/{{y}}.png"
            assert parse_qs(query_string) == {
                "sig": [data["sig"]],
                "exp": [str(data["exp"])],
                "scope": [data["scope"]],
                "v": [str(dataset.tile_cache_version)],
                "pv": [str(dataset.publication_version)],
            }

        await check_template()
        dataset.bump_tile_cache_version()
        await test_db_session.commit()
        await check_template()

    async def test_raster_token_derives_maxzoom_from_raster_metadata(
        self, client: AsyncClient, test_db_session
    ):
        """Raster token source maxzoom follows native COG resolution."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )
        assert asset is not None
        asset.epsg = 3857
        asset.res_x = 1.39
        asset.res_y = 1.39
        await test_db_session.commit()

        resp = await client.get(f"/tiles/token/{dataset.id}/")
        assert resp.status_code == 200
        data = resp.json()

        assert data["maxzoom"] == 17

    async def test_raster_batch_token_derives_maxzoom_from_raster_metadata(
        self, client: AsyncClient, test_db_session
    ):
        """Batch token endpoint uses the same raster metadata zoom path."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )
        assert asset is not None
        asset.epsg = 3857
        asset.res_x = 0.6
        asset.res_y = 0.6
        await test_db_session.commit()

        resp = await client.post(
            "/tiles/tokens/", json={"dataset_ids": [str(dataset.id)]}
        )
        assert resp.status_code == 200
        data = resp.json()["tokens"][str(dataset.id)]

        assert data["kind"] == "raster"
        assert data["maxzoom"] == 18

    async def test_raster_token_no_credentials_in_response(
        self, client: AsyncClient, test_db_session
    ):
        """Raster token response body contains no COG path, no asset_uri, no titiler URL."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        resp = await client.get(f"/tiles/token/{dataset.id}/")
        assert resp.status_code == 200
        body = resp.text
        # Must not leak internal paths in response body
        assert "titiler" not in body.lower()
        assert "/vsis3" not in body
        assert "source.cog.tif" not in body
        assert "asset_uri" not in body

    async def test_vector_token_returns_kind_vector(
        self, client: AsyncClient, test_db_session
    ):
        """Vector dataset -> existing response fields + kind=vector."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset = await _create_vector_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        resp = await client.get(f"/tiles/token/{dataset.id}/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["kind"] == "vector"
        # Original fields still present
        assert "sig" in data
        assert "exp" in data
        assert "scope" in data
        assert "expires_in" in data

    async def test_raster_token_404_for_private_unauthenticated(
        self, client: AsyncClient, test_db_session
    ):
        """Private raster, no auth -> 404, as for a missing dataset."""
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )

        resp = await client.get(f"/tiles/token/{dataset.id}/")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# _band_stats_cache LRUCache unit tests
# ---------------------------------------------------------------------------


def test_band_stats_cache_eviction():
    """LRU eviction: inserting maxsize+1 entries causes the oldest to be evicted."""
    from cachetools import LRUCache

    # Mirror the same maxsize as router.py
    cache: LRUCache[str, list[dict] | None] = LRUCache(maxsize=256)
    for i in range(257):
        cache[f"path-{i}"] = [{"b1": i}]

    assert len(cache) == 256
    # path-0 (oldest insertion) should have been evicted
    assert "path-0" not in cache
    # path-256 (most recent insertion) should still be present
    assert "path-256" in cache


@pytest.mark.asyncio
async def test_band_stats_cache_hit(monkeypatch):
    """Cached path: _titiler_client.get called exactly once across two calls."""
    monkeypatch.setattr(
        "app.platform.storage.titiler_url._managed_prefix", lambda: "/data/"
    )
    from app.processing.tiles.router import _band_stats_cache, _fetch_band_statistics

    _band_stats_cache.clear()

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "b1": {
            "percentile_2": 10.0,
            "percentile_98": 250.0,
            "mean": 130.0,
            "std": 40.0,
            "min": 0.0,
            "max": 255.0,
        }
    }
    mock_get = AsyncMock(return_value=mock_response)
    monkeypatch.setattr("app.processing.tiles.router._titiler_client.get", mock_get)

    path = "/data/cache-hit-test.tif"
    # _fetch_band_statistics now requires pmin/pmax for cache-key isolation
    result1 = await _fetch_band_statistics(path, 2.0, 98.0)
    result2 = await _fetch_band_statistics(path, 2.0, 98.0)

    assert mock_get.call_count == 1, "Second call must be served from cache"
    assert result1 == result2
    assert result1 is not None


@pytest.mark.parametrize(
    ("bands", "n_bands", "expected"),
    [
        ([{"min": -4200.5, "max": 8848.25}], 1, ["rescale=-4200.5,8848.25"]),
        (
            [{"min": 0.0, "max": 0.5}, {"min": 1.0, "max": 2.0}] * 2,
            3,
            ["rescale=0.0,0.5", "rescale=1.0,2.0", "rescale=0.0,0.5"],
        ),
        ([{"min": 5.0, "max": 5.0}], 1, []),
        ([{"min": 0.0, "max": 1.0}], 3, []),
        ([{"min": 1.0}], 1, []),
        ([{"min": -1.5, "max": 1e20}], 1, ["rescale=-1.5,1e%2B20"]),
    ],
)
def test_data_range_rescale(bands, n_bands, expected):
    from app.processing.tiles.router import _data_range_rescale

    assert _data_range_rescale(bands, n_bands) == expected


@pytest.mark.parametrize(
    ("stretch", "band", "expected"),
    [
        (
            "percentile",
            {"percentile_2": -1.5, "percentile_98": 1e20},
            ["rescale=-1.5,1e%2B20"],
        ),
        (
            "percentile",
            {"percentile_2": 1e-05, "percentile_98": 2e-05},
            ["rescale=1e-05,2e-05"],
        ),
        (
            "stddev",
            {"mean": 1e20, "std": 1e19, "min": 0.0, "max": 5e20},
            ["rescale=8e%2B19,1.2e%2B20"],
        ),
    ],
)
def test_stretch_rescale_keeps_extreme_bounds_intact(stretch, band, expected):
    from app.processing.tiles.router import _compute_stretch_rescale

    assert (
        _compute_stretch_rescale([band], stretch, 1, pmin=2.0, pmax=98.0, sigma=2.0)
        == expected
    )


@pytest.mark.parametrize("stretch", ["percentile", "stddev"])
def test_stretch_rescale_is_empty_unless_every_band_has_a_range(stretch):
    from app.processing.tiles.router import _compute_stretch_rescale

    good = {"percentile_2": 10, "percentile_98": 200, "mean": 50, "std": 20}
    flat = {"percentile_2": 0, "percentile_98": 0, "mean": 5, "std": 0}

    def rescale(bands, n):
        return _compute_stretch_rescale(
            bands, stretch, n, pmin=2.0, pmax=98.0, sigma=2.0
        )

    assert rescale([good, flat, good], 3) == []
    assert rescale([good, good], 3) == []
    assert len(rescale([good, good, good], 3)) == 3


@pytest.mark.asyncio
async def test_concurrent_band_stats_lookups_share_one_titiler_call(monkeypatch):
    """Tiles that miss the cache together trigger a single statistics scan."""
    import asyncio

    monkeypatch.setattr(
        "app.platform.storage.titiler_url._managed_prefix", lambda: "/data/"
    )
    from app.processing.tiles import router as tiles_router

    tiles_router._band_stats_cache.clear()
    tiles_router._band_stats_failures.clear()
    ok = MagicMock()
    ok.status_code = 200
    ok.json.return_value = {"b1": {"min": 0.0, "max": 9.0}}

    async def slow_get(_url):
        # test-wait: yields so concurrent band-stats callers overlap
        await asyncio.sleep(0.01)
        return ok

    mock_get = AsyncMock(side_effect=slow_get)
    monkeypatch.setattr("app.processing.tiles.router._titiler_client.get", mock_get)

    results = await asyncio.gather(
        *[
            tiles_router._fetch_band_statistics("/data/herd.tif", 2.0, 98.0)
            for _ in range(5)
        ],
    )
    assert all(r == [{"min": 0.0, "max": 9.0}] for r in results)
    assert mock_get.call_count == 1
    assert not tiles_router._band_stats_inflight


@pytest.mark.asyncio
async def test_band_stats_failure_is_reused_then_retried_after_ttl(monkeypatch):
    """A failed lookup is reused within the TTL and retried once it expires."""
    monkeypatch.setattr(
        "app.platform.storage.titiler_url._managed_prefix", lambda: "/data/"
    )
    from cachetools import TTLCache

    from app.processing.tiles import router as tiles_router

    now = [0.0]
    monkeypatch.setattr(
        tiles_router,
        "_band_stats_failures",
        TTLCache(
            maxsize=8, ttl=tiles_router._BAND_STATS_FAILURE_TTL_S, timer=lambda: now[0]
        ),
    )
    tiles_router._band_stats_cache.clear()

    ok = MagicMock()
    ok.status_code = 200
    ok.json.return_value = {"b1": {"min": 0.0, "max": 9.0}}
    mock_get = AsyncMock(side_effect=[httpx.TimeoutException("timeout"), ok])
    monkeypatch.setattr("app.processing.tiles.router._titiler_client.get", mock_get)

    path = "/data/timeout-test.tif"
    assert await tiles_router._fetch_band_statistics(path, 2.0, 98.0) is None
    assert await tiles_router._fetch_band_statistics(path, 2.0, 98.0) is None
    assert mock_get.call_count == 1, "failure must be reused within the TTL"

    now[0] = tiles_router._BAND_STATS_FAILURE_TTL_S + 1
    result = await tiles_router._fetch_band_statistics(path, 2.0, 98.0)
    assert result == [{"min": 0.0, "max": 9.0}]
    assert mock_get.call_count == 2, "failure must be retried after the TTL"


# ---------------------------------------------------------------------------
# Signed raster tile templates
# ---------------------------------------------------------------------------


class TestSignedRasterTileTemplate:
    """The raster token used to carry no signature at all.

    A client following the API contract literally received an *unauthenticated*
    template for a private raster: MapLibre issues the tile image requests and
    attaches no ``X-Api-Key``, so an API-key-only client could not render one.
    """

    @staticmethod
    def _signed_params(token: dict) -> dict:
        return {"sig": token["sig"], "exp": token["exp"], "scope": token["scope"]}

    async def test_raster_token_mints_a_self_sufficient_signed_template(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """The template carries its own credentials and expires."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )

        resp = await client.get(
            f"/tiles/token/{dataset.id}/", headers=admin_auth_header
        )
        assert resp.status_code == 200
        token = resp.json()

        assert token["kind"] == "raster"
        assert token["scope"] == f"{dataset.id}:p0"
        assert token["expires_in"] > 0
        # The signature travels in the URL, because MapLibre never sends headers.
        assert f"sig={token['sig']}" in token["tile_url"]
        assert f"exp={token['exp']}" in token["tile_url"]
        # ...and the placeholders survive the query string.
        assert "{z}" in token["tile_url"] and "{y}" in token["tile_url"]

    async def test_a_signed_template_renders_a_private_raster_without_a_header(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """The whole point: no Authorization, no X-Api-Key, still authorized."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )
        token = (
            await client.get(f"/tiles/token/{dataset.id}/", headers=admin_auth_header)
        ).json()

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id), **self._signed_params(token)},
        )

        assert resp.status_code == 200
        assert asset.asset_uri in resp.headers["x-geolens-asset-openpath"]

    async def test_an_unsigned_request_for_a_private_raster_is_still_refused(
        self, client: AsyncClient, test_db_session
    ):
        """The signed branch is additive; it does not open the unsigned path."""
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )

        resp = await client.get(
            "/tiles/raster-auth-check/", params={"dataset_id": str(dataset.id)}
        )

        assert resp.status_code == 404

    async def test_a_tampered_signature_falls_through_to_normal_auth(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )
        token = (
            await client.get(f"/tiles/token/{dataset.id}/", headers=admin_auth_header)
        ).json()
        params = self._signed_params(token)
        params["sig"] = "0" * len(params["sig"])

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id), **params},
        )

        # An unusable signature falls through to the normal branches, which
        # refuse an anonymous caller with signature parameters as they would
        # for a missing dataset.
        assert resp.status_code == 403

    async def test_a_signature_minted_for_another_dataset_does_not_authorize(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """The scope binds the token to one dataset, so it cannot be replayed.

        This is the check that makes the id-based scope meaningful: without it a
        token for any raster the caller can read would open every other one.
        """
        admin_id = await _get_admin_id(test_db_session)
        _r1, mine, _a1 = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )
        _r2, other, _a2 = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )
        token = (
            await client.get(f"/tiles/token/{mine.id}/", headers=admin_auth_header)
        ).json()

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(other.id), **self._signed_params(token)},
        )

        assert resp.status_code == 403

    async def test_an_expired_signature_does_not_authorize(
        self, client: AsyncClient, test_db_session
    ):
        from app.core.tile_scope import tile_signature_scope
        from app.processing.tiles.signing import generate_tile_signature

        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )
        scope = tile_signature_scope(str(dataset.id), 0)
        expired = int(time.time()) - 60

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={
                "dataset_id": str(dataset.id),
                "sig": generate_tile_signature(scope, expired),
                "exp": expired,
                "scope": scope,
            },
        )

        assert resp.status_code == 403

    async def test_a_non_numeric_exp_does_not_500(
        self, client: AsyncClient, test_db_session
    ):
        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={
                "dataset_id": str(dataset.id),
                "sig": "abc",
                "exp": "not-a-number",
                "scope": "whatever",
            },
        )

        assert resp.status_code == 403

    async def test_a_signed_template_renders_an_unpublished_public_draft(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """The draft-preview case.

        A public-but-unpublished raster is an owner/admin preview, and the mint
        endpoint issues a template for it. Gating the signature branch on
        ``visibility != "public"`` sent that template to the unpublished branch,
        which 404s a headerless caller — so the advertised self-sufficient
        template could not render a case it was minted for.
        """
        admin_id = await _get_admin_id(test_db_session)
        record, dataset, _asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )
        record.record_status = "draft"
        await test_db_session.commit()
        token = (
            await client.get(f"/tiles/token/{dataset.id}/", headers=admin_auth_header)
        ).json()

        # Without the signature this same caller is anonymous, so it 404s.
        bare = await client.get(
            "/tiles/raster-auth-check/", params={"dataset_id": str(dataset.id)}
        )
        assert bare.status_code == 404

        signed = await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(dataset.id), **self._signed_params(token)},
        )
        assert signed.status_code == 200

    async def test_an_expired_signature_does_not_break_a_signed_in_session(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """The signature is additive, never a restriction.

        MapLibre keeps requesting the URL it was handed, so a preemptive refusal
        403'd an in-app map holding a valid session the moment its 15-minute
        template aged out. An unusable signature must fall through to the
        credentials the caller actually has.
        """
        from app.core.tile_scope import tile_signature_scope
        from app.processing.tiles.signing import generate_tile_signature

        admin_id = await _get_admin_id(test_db_session)
        _record, dataset, asset = await _create_raster_dataset(
            test_db_session, created_by=admin_id, visibility="private"
        )
        scope = tile_signature_scope(str(dataset.id), 0)
        expired = int(time.time()) - 60

        resp = await client.get(
            "/tiles/raster-auth-check/",
            params={
                "dataset_id": str(dataset.id),
                "sig": generate_tile_signature(scope, expired),
                "exp": expired,
                "scope": scope,
            },
            headers=admin_auth_header,
        )

        assert resp.status_code == 200
        assert asset.asset_uri in resp.headers["x-geolens-asset-openpath"]


class TestRasterMinzoom:
    """A by-reference raster's source floor follows its Web Mercator size, so a
    zoomed-out view stops requesting tiles that show a speck."""

    @staticmethod
    def _asset(storage_backend="remote"):
        from types import SimpleNamespace

        return SimpleNamespace(storage_backend=storage_backend)

    @staticmethod
    def _minzoom(asset, bounds, maxzoom=14, **kwargs):
        from app.processing.tiles.router import _raster_minzoom_from_metadata

        return _raster_minzoom_from_metadata(asset, bounds, maxzoom, **kwargs)

    # A 110 km Sentinel-2 scene near 41 N: 1.31 degrees wide, 0.99 tall.
    SENTINEL = [-74.65, 40.5, -73.34, 41.49]

    def test_a_sentinel_scene_floors_at_seven(self):
        assert self._minzoom(self._asset(), self.SENTINEL) == 7

    def test_the_same_ground_size_floors_lower_near_the_pole(self):
        # 110 km at 80 N spans ~6.3 degrees of longitude and ~1 of latitude.
        polar = [10.0, 80.0, 16.3, 81.0]
        equator = [10.0, 0.0, 11.0, 1.0]
        assert self._minzoom(self._asset(), equator) == 7
        assert self._minzoom(self._asset(), polar) == 4

    def test_a_whole_world_extent_gets_zero(self):
        assert self._minzoom(self._asset(), [-180, -85, 180, 85]) == 0

    def test_a_seam_crossing_extent_uses_its_honest_width(self):
        spanned = [-180.0, 10.0, 180.0, 11.0]
        assert self._minzoom(self._asset(), spanned) == 0
        assert self._minzoom(self._asset(), spanned, lon_span=2.0) == 6

    def test_the_floor_never_exceeds_maxzoom(self):
        assert self._minzoom(self._asset(), self.SENTINEL, maxzoom=3) == 3

    @pytest.mark.parametrize("bounds", [None, [1, 1, 1, 1], [0, 0, 1]])
    def test_missing_or_degenerate_bounds_give_zero(self, bounds):
        assert self._minzoom(self._asset(), bounds) == 0

    @pytest.mark.parametrize("backend", ["local", "s3"])
    def test_managed_rasters_keep_minzoom_zero(self, backend):
        assert self._minzoom(self._asset(backend), self.SENTINEL) == 0

    def test_no_asset_gives_zero(self):
        assert self._minzoom(None, self.SENTINEL) == 0


def test_tile_rescale_matches_remote_quicklook_per_band():
    from app.platform.storage.remote_quicklook import _render_query
    from app.processing.tiles.router import _data_range_rescale

    band_info = [
        {"min": 10.0, "max": 900.0},
        {"min": 7.0, "max": 7.0},
        {"min": 0.0, "max": 4000.0},
    ]
    preview = [
        v
        for k, v in _render_query(
            {"band_count": 3, "dtype": "uint16", "band_info": band_info}
        )
        if k == "rescale"
    ]
    tiles = _data_range_rescale(band_info, 3, "uint16")

    assert [t.removeprefix("rescale=") for t in tiles] == preview
    assert preview[1] == "0,65535"


def test_tile_rescale_float_band_without_range_keeps_dtype_rescale():
    from app.processing.tiles.router import _data_range_rescale

    bands = [
        {"min": 0.0, "max": 1.0},
        {"min": 2.0, "max": 2.0},
        {"min": 0.0, "max": 3.0},
    ]
    assert _data_range_rescale(bands, 3, "float32") == []


def test_tile_rescale_uint8_band_without_range_keeps_no_rescale():
    from app.platform.storage.remote_quicklook import _render_query
    from app.processing.tiles.router import _data_range_rescale

    band_info = [
        {"min": 10, "max": 200},
        {"min": 7, "max": 7},
        {"min": 30, "max": 180},
    ]
    described = {"band_count": 3, "dtype": "uint8", "band_info": band_info}
    assert not [k for k, _ in _render_query(described) if k == "rescale"]
    assert _data_range_rescale(band_info, 3, "uint8") == []
