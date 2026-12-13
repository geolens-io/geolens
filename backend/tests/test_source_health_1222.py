"""On-demand origin health probes for STAC and service datasets (#1222).

Six properties this suite exists to hold:

1. ``missing`` means the origin answered authoritatively that the resource
   is gone. Everything else that fails is ``inaccessible``. The 401/403 case
   is pinned on its own because collapsing it is the easy mistake: an
   upstream that newly requires auth answers just like one that deleted the
   file, and calling that ``missing`` sends an operator to re-import data
   that is still sitting there.
2. ``last_checked_at`` is written on FAILURE, not only on success. That is
   the whole meaning of the column ("last time GeoLens contacted the origin
   at all"), it is the case an operator most needs dated, and it is the one
   an implementation drifts away from first because the happy path is what
   gets clicked.
3. ``source_health_detail`` only ever holds a member of the closed
   ``DETAIL_CODES`` vocabulary. The field is served on every dataset read, so
   the guarantee has to be structural: the test enumerates the codes rather
   than spot-checking for the absence of a URL, because "no URL in this
   particular string" is not the same claim as "no provider text can ever
   land here".
4. Probing is owner-or-admin, in both directions. A non-owner who can READ
   the dataset must not be able to make GeoLens issue outbound requests on
   its origin, and the owner must still be able to. A refusal assertion alone
   cannot notice that the guard started rejecting valid callers.
5. Readers still get the stored state, from ``GET /datasets/{id}``. That is
   why point 4 costs them nothing, and it is worth pinning here so nobody
   "fixes" the authorization by adding a second read endpoint.
6. Origins with nothing to contact 409 rather than reporting a health state.
   "Nothing to probe" and "probe could not tell" must stay distinguishable;
   collapsing them is exactly what the NULL-means-unknown rule forbids.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from httpx import AsyncClient

from app.modules.catalog.sources.adapters.stac import self_link_href
from app.platform.origin_probe import (
    AUTH_REQUIRED,
    BLOCKED_BY_POLICY,
    DETAIL_CODES,
    HEALTHY,
    INACCESSIBLE,
    ITEM_WITHDRAWN,
    MAX_DOCUMENT_BYTES,
    MISSING,
    NETWORK_ERROR,
    NOT_FOUND,
    SERVER_ERROR,
    TIMEOUT,
    UNAUTHORIZED,
    UNEXPECTED_STATUS,
    fetch_json_document,
    probe_arcgis_origin,
    probe_remote_uri,
    remote_asset_exists,
)
from app.platform.security import SSRFError, SSRFResolutionError
from app.platform.dataset_origin import build_origin_ref
from tests.factories import create_dataset as _create_dataset, get_user_id

pytestmark = pytest.mark.anyio

_ASSET = "https://origin.test/tiles/scene.tif"
_ITEM = "https://origin.test/collections/c/items/scene"


# ---------------------------------------------------------------------------
# Transport doubles
# ---------------------------------------------------------------------------


def _client_factory(handler, recorded: list[httpx.Request]):
    """A stand-in for ``make_safe_client`` backed by ``httpx.MockTransport``.

    The real client is exercised end to end apart from its transport, so the
    ranged-GET shape, the streaming context manager, and the status handling
    are the production ones. ``handler`` receives the request and either
    returns a response or raises, which is how the failure branches are
    driven without a real socket.
    """

    def factory(timeout: float = 10.0, **_kwargs) -> httpx.AsyncClient:
        async def _handle(request: httpx.Request) -> httpx.Response:
            recorded.append(request)
            return handler(request)

        return httpx.AsyncClient(
            transport=httpx.MockTransport(_handle), timeout=timeout
        )

    return factory


def _status_map(mapping: dict[str, int], default: int = 200):
    """Handler answering each URL with a fixed status and an empty body."""

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(mapping.get(str(request.url), default))

    return _handler


def _json_body(payload, status: int = 200):
    """Handler answering every URL with one JSON document.

    The ArcGIS branch reads the body, so ``_status_map``'s empty response is
    not a usable double for it — an empty body parses as neither an error
    envelope nor a layer document.
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    return _handler


def _raising(exc_factory):
    def _handler(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    return _handler


@pytest.fixture
def probe_transport(monkeypatch):
    """Install a mock transport for the probe and hand back the request log.

    Yields an ``(install, recorded)`` pair: call ``install(handler)`` with a
    request handler, then read ``recorded`` to assert on what went out.
    """
    recorded: list[httpx.Request] = []

    def install(handler) -> None:
        monkeypatch.setattr(
            "app.platform.origin_probe.make_safe_client",
            _client_factory(handler, recorded),
        )

    return install, recorded


# ---------------------------------------------------------------------------
# The probe primitive
# ---------------------------------------------------------------------------


class TestProbeStatusMapping:
    @pytest.mark.parametrize("code", [200, 206, 304])
    async def test_sub_400_is_healthy_with_no_detail(
        self, probe_transport, code: int
    ) -> None:
        install, _ = probe_transport
        install(_status_map({}, default=code))
        result = await probe_remote_uri(_ASSET)
        assert result.health == HEALTHY
        assert result.detail is None
        assert result.ok is True

    @pytest.mark.parametrize("code", [404, 410])
    async def test_gone_statuses_are_missing(self, probe_transport, code: int) -> None:
        install, _ = probe_transport
        install(_status_map({}, default=code))
        result = await probe_remote_uri(_ASSET)
        assert result.health == MISSING
        assert result.detail == NOT_FOUND
        assert result.ok is False

    @pytest.mark.parametrize("code", [401, 403])
    async def test_denied_statuses_are_inaccessible_not_missing(
        self, probe_transport, code: int
    ) -> None:
        """The distinction this whole vocabulary exists for.

        An upstream that added authentication has not deleted anything.
        Reporting ``missing`` here tells an operator to replace data that is
        still there, which is a worse error than saying "could not tell".
        """
        install, _ = probe_transport
        install(_status_map({}, default=code))
        result = await probe_remote_uri(_ASSET)
        assert result.health == INACCESSIBLE
        assert result.detail == UNAUTHORIZED

    @pytest.mark.parametrize(
        ("code", "expected_detail"),
        [
            (500, SERVER_ERROR),
            (503, SERVER_ERROR),
            (400, UNEXPECTED_STATUS),
            (418, UNEXPECTED_STATUS),
            (429, UNEXPECTED_STATUS),
        ],
    )
    async def test_other_error_statuses_are_inaccessible(
        self, probe_transport, code: int, expected_detail: str
    ) -> None:
        install, _ = probe_transport
        install(_status_map({}, default=code))
        result = await probe_remote_uri(_ASSET)
        assert result.health == INACCESSIBLE
        assert result.detail == expected_detail

    @pytest.mark.parametrize(
        ("exc_factory", "expected_detail"),
        [
            (lambda req: httpx.ReadTimeout("boom", request=req), TIMEOUT),
            (lambda req: httpx.ConnectTimeout("boom", request=req), TIMEOUT),
            (lambda req: httpx.ConnectError("boom", request=req), NETWORK_ERROR),
            (lambda req: httpx.RemoteProtocolError("boom", request=req), NETWORK_ERROR),
            (lambda req: SSRFError("private range"), BLOCKED_BY_POLICY),
            # NXDOMAIN is a property of the ORIGIN, not a
            # policy refusal — an expired domain must read network_error or
            # an operator goes auditing egress policy for a dead hostname.
            (lambda req: SSRFResolutionError("no such host"), NETWORK_ERROR),
        ],
    )
    async def test_transport_failures_classify_into_the_vocabulary(
        self, probe_transport, exc_factory, expected_detail: str
    ) -> None:
        """SSRFError is checked first because it is a ValueError.

        It arrives from two places: the guard transport at connect time, and
        the redirect-revalidation hook mid-chain. Either way the answer is
        that GeoLens refused to look, which is not the same as the network
        failing.
        """
        install, _ = probe_transport
        install(_raising(exc_factory))
        result = await probe_remote_uri(_ASSET)
        assert result.health == INACCESSIBLE
        assert result.detail == expected_detail

    async def test_stalled_resolution_is_cut_off_by_the_outer_deadline(
        self, monkeypatch
    ) -> None:
        """The guard transport resolves DNS before
        httpx's phase timeouts apply, so a stalling resolver would hold the
        probe far beyond the advertised bound without the outer deadline."""

        class _StalledClient:
            async def __aenter__(self):
                # test-wait: stands in for a stalling DNS resolver; the outer deadline cuts it
                await asyncio.sleep(30)
                return self

            async def __aexit__(self, *_args):
                return None

        monkeypatch.setattr(
            "app.platform.origin_probe.make_safe_client",
            lambda **_: _StalledClient(),
        )
        import time

        start = time.monotonic()
        result = await probe_remote_uri(_ASSET, timeout=0.1)
        assert time.monotonic() - start < 5
        assert result.health == INACCESSIBLE
        assert result.detail == TIMEOUT

    def test_failure_classification_tracks_contact_honestly(self) -> None:
        """The SSRF shapes report contact from whether a
        response hop arrived before the failure — a public origin redirecting
        to a blocked target WAS contacted; a first-hop refusal was not. Wire
        attempts (timeout, connect failure) always count."""
        from app.platform.origin_probe import _classify_failure

        assert _classify_failure(SSRFError("x"), responded=False) == (
            BLOCKED_BY_POLICY,
            False,
        )
        assert _classify_failure(SSRFError("x"), responded=True) == (
            BLOCKED_BY_POLICY,
            True,
        )
        assert _classify_failure(SSRFResolutionError("x"), responded=False) == (
            NETWORK_ERROR,
            False,
        )
        assert _classify_failure(SSRFResolutionError("x"), responded=True) == (
            NETWORK_ERROR,
            True,
        )
        assert _classify_failure(httpx.ConnectTimeout("x"), responded=False) == (
            TIMEOUT,
            True,
        )
        assert _classify_failure(httpx.ConnectError("x"), responded=False) == (
            NETWORK_ERROR,
            True,
        )
        # The outer deadline can expire during DNS, before any packet.
        assert _classify_failure(TimeoutError(), responded=False) == (
            TIMEOUT,
            False,
        )
        assert _classify_failure(TimeoutError(), responded=True) == (
            TIMEOUT,
            True,
        )
        # Request-construction failures never put a packet on the wire.
        assert _classify_failure(httpx.InvalidURL("x"), responded=False) == (
            NETWORK_ERROR,
            False,
        )
        assert _classify_failure(httpx.UnsupportedProtocol("x"), responded=False) == (
            NETWORK_ERROR,
            False,
        )

    @pytest.mark.parametrize(
        "handler",
        [
            _status_map({}, default=404),
            _status_map({}, default=403),
            _status_map({}, default=500),
            _status_map({}, default=418),
            _raising(lambda req: httpx.ReadTimeout("boom", request=req)),
            _raising(
                lambda req: httpx.ConnectError(
                    "failed connecting to https://origin.test/x?token=super-secret",
                    request=req,
                )
            ),
        ],
    )
    async def test_every_failure_detail_is_a_closed_vocabulary_code(
        self, probe_transport, handler
    ) -> None:
        """The redaction guarantee, stated as a closed set rather than a scan.

        Asserting "the URL is not in this string" would pass for any wording
        that happens not to include it today. Asserting membership in
        DETAIL_CODES is the property that actually holds: nothing the origin
        sent can be a member, so nothing the origin sent can be persisted.
        """
        install, _ = probe_transport
        install(handler)
        result = await probe_remote_uri(
            "https://origin.test/scene.tif?token=super-secret-value"
        )
        assert result.detail in DETAIL_CODES
        assert "super-secret-value" not in result.detail
        assert "origin.test" not in result.detail

    async def test_probe_is_a_bounded_ranged_get(self, probe_transport) -> None:
        install, recorded = probe_transport
        install(_status_map({}, default=206))
        await probe_remote_uri(_ASSET)
        assert len(recorded) == 1
        assert recorded[0].method == "GET"
        assert str(recorded[0].url) == _ASSET
        assert recorded[0].headers["Range"] == "bytes=0-0"

    @pytest.mark.parametrize(
        ("code", "expected"), [(206, True), (404, False), (403, False), (500, False)]
    )
    async def test_remote_asset_exists_is_the_boolean_projection(
        self, probe_transport, code: int, expected: bool
    ) -> None:
        """The VRT flow's contract, unchanged by the extraction.

        ``_remote_asset_exists`` returned ``status_code < 400``; every value
        the richer probe reports maps back onto that same line.
        """
        install, _ = probe_transport
        install(_status_map({}, default=code))
        assert await remote_asset_exists(_ASSET) is expected


# ---------------------------------------------------------------------------
# STAC item href capture (the reserved origin_ref key, #1261 follow-up)
# ---------------------------------------------------------------------------


_SEARCH_URL = "https://origin.test/stac/search"


class TestStacItemHrefCapture:
    def test_self_link_is_picked_out_of_the_item_links(self) -> None:
        feature = {
            "links": [
                {"rel": "collection", "href": "https://origin.test/collections/c"},
                {"rel": "self", "href": _ITEM},
            ]
        }
        assert self_link_href(feature, _SEARCH_URL) == _ITEM

    def test_relative_self_link_resolves_against_the_search_url(self) -> None:
        """A relative self href is legal STAC. Dropping it
        left item_href unwritten, so health reported healthy off the asset
        even after the item was withdrawn."""
        feature = {"links": [{"rel": "self", "href": "/collections/c/items/scene"}]}
        assert (
            self_link_href(feature, _SEARCH_URL)
            == "https://origin.test/collections/c/items/scene"
        )

    @pytest.mark.parametrize(
        "links",
        [
            [],
            [{"rel": "parent", "href": "https://origin.test/x"}],
            # Non-HTTP self links are dropped: the probe would have nothing
            # safe to fetch, and a stored value the probe must then
            # special-case is worse than an absent one.
            [{"rel": "self", "href": "s3://bucket/items/scene.json"}],
            [{"rel": "self"}],
            [{"rel": "self", "href": "   "}],
            ["not-a-dict"],
            # A signed self link is dropped at capture, not passed on: the
            # import validator refuses credentialed URLs outright, so
            # surfacing one would 422 the caller's whole batch over a field
            # they never asked for.
            [{"rel": "self", "href": "https://origin.test/items/x?token=abc"}],
            [{"rel": "self", "href": "https://user:pw@origin.test/items/x"}],
            # Credential checks run on the RESOLVED value, so a relative href
            # cannot smuggle userinfo past them either.
            [{"rel": "self", "href": "//user:pw@origin.test/items/x"}],
            # A malformed href raises inside urljoin; one broken link must
            # not 502 the whole search result set (fix #1271 review).
            [{"rel": "self", "href": "http://[bad"}],
            # Rejected by the same HttpUrl validator the import model runs,
            # so surfacing them would 422 the batch downstream. The capture
            # runs the REAL validator rather than approximating it, so
            # whatever import accepts, capture surfaces — and vice versa.
            [{"rel": "self", "href": "https://origin.test:bad/items/x"}],
            [{"rel": "self", "href": "https://exa mple.com/items/x"}],
            # Longer than StacImportItem.item_href's 4096 cap: surfacing it
            # would 422 the import batch downstream.
            [{"rel": "self", "href": "https://origin.test/" + "a" * 4100}],
        ],
    )
    def test_unusable_self_links_yield_none(self, links: list) -> None:
        assert self_link_href({"links": links}, _SEARCH_URL) is None

    def test_missing_links_key_yields_none(self) -> None:
        assert self_link_href({}, _SEARCH_URL) is None

    @pytest.mark.parametrize("links", [1, "self", {"rel": "self"}, None])
    def test_non_list_links_value_yields_none(self, links) -> None:
        """A malformed scalar links value costs only this optional field,
        never a 502 for the whole search (fix #1271 review)."""
        assert self_link_href({"links": links}, _SEARCH_URL) is None


class TestPinnedUrlRestoration:
    """The SSRF transport pins the request URL to the
    validated IP for the duration of the connect, and must restore it after.
    A pinned URL that outlives the hop leaks the IP into relative-redirect
    resolution (next hop connects to the IP with SNI set to the IP — TLS
    failure), into resp.url, and into any item_href derived from it."""

    async def test_pinned_url_is_restored_after_the_hop(self, monkeypatch) -> None:
        from app.platform import security

        async def fake_resolve(host: str, port) -> str:
            return "93.184.216.34"

        monkeypatch.setattr(security, "_resolve_and_validate", fake_resolve)

        seen: dict[str, str] = {}

        async def fake_send(self, request: httpx.Request) -> httpx.Response:
            seen["connect_host"] = request.url.host
            return httpx.Response(200, request=request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_send)

        transport = security._SSRFGuardTransport()
        request = httpx.Request("POST", "https://origin.test:8443/stac/search")
        await transport.handle_async_request(request)

        # The connection itself went to the validated IP...
        assert seen["connect_host"] == "93.184.216.34"
        # ...but nothing downstream of the hop can see the mutation: a
        # relative Location resolves against the logical URL, and SNI on the
        # next hop is set from a hostname, not an IP.
        assert request.url.host == "origin.test"
        assert str(request.url) == "https://origin.test:8443/stac/search"
        assert request.extensions["sni_hostname"] == "origin.test"

    async def test_url_is_restored_even_when_the_connect_fails(
        self, monkeypatch
    ) -> None:
        from app.platform import security

        async def fake_resolve(host: str, port) -> str:
            return "93.184.216.34"

        monkeypatch.setattr(security, "_resolve_and_validate", fake_resolve)

        async def fake_send(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom", request=request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_send)

        transport = security._SSRFGuardTransport()
        request = httpx.Request("GET", "https://origin.test/wfs")
        with pytest.raises(httpx.ConnectError):
            await transport.handle_async_request(request)
        assert request.url.host == "origin.test"

    def test_item_href_is_an_accepted_origin_ref_key(self) -> None:
        ref = build_origin_ref(
            "stac", item_href=_ITEM, asset_href=_ASSET, collection_id="c"
        )
        assert ref == {
            "kind": "stac",
            "asset_href": _ASSET,
            "collection_id": "c",
            "item_href": _ITEM,
        }

    async def test_import_records_the_item_href_when_search_supplied_one(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ) -> None:
        """End to end: search surfaces it, the request echoes it, import stores it.

        Without this the key stays permanently unwritten — which is exactly
        the state #1261 shipped and this issue was asked to close.
        """
        from unittest.mock import patch

        from app.modules.catalog.datasets.domain.models import Dataset

        item_id = f"href-{uuid.uuid4().hex[:8]}"
        with patch("app.modules.catalog.sources.stac_router.validate_url_for_ssrf"):
            resp = await client.post(
                "/services/stac/import",
                json={
                    "url": "https://origin.test/v1",
                    "items": [
                        {
                            "id": item_id,
                            "collection": "scenes",
                            "title": "Item href capture",
                            "data_asset_href": f"https://origin.test/{item_id}.tif",
                            "item_href": f"https://origin.test/items/{item_id}",
                            "bbox": [-1, -1, 1, 1],
                            "epsg": 4326,
                            "keywords": [],
                        }
                    ],
                    "visibility": "private",
                },
                headers=admin_auth_header,
            )
        assert resp.status_code == 200, resp.text
        dataset_id = resp.json()["results"][0]["dataset_id"]
        assert dataset_id is not None

        dataset = await test_db_session.get(Dataset, uuid.UUID(dataset_id))
        await test_db_session.refresh(dataset)
        assert dataset.origin_ref["item_href"] == f"https://origin.test/items/{item_id}"
        assert dataset.origin_ref["asset_href"] == f"https://origin.test/{item_id}.tif"

    async def test_import_without_an_item_href_still_succeeds(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ) -> None:
        """The admission half: catalogs with no rel=self link must still import.

        ``item_href`` is optional on purpose. A validator that ran on an
        explicit ``None`` would have rejected every one of these.
        """
        from unittest.mock import patch

        from app.modules.catalog.datasets.domain.models import Dataset

        item_id = f"nohref-{uuid.uuid4().hex[:8]}"
        with patch("app.modules.catalog.sources.stac_router.validate_url_for_ssrf"):
            resp = await client.post(
                "/services/stac/import",
                json={
                    "url": "https://origin.test/v1",
                    "items": [
                        {
                            "id": item_id,
                            "collection": "scenes",
                            "title": "No item href",
                            "data_asset_href": f"https://origin.test/{item_id}.tif",
                            "item_href": None,
                            "bbox": [-1, -1, 1, 1],
                            "epsg": 4326,
                            "keywords": [],
                        }
                    ],
                    "visibility": "private",
                },
                headers=admin_auth_header,
            )
        assert resp.status_code == 200, resp.text
        dataset_id = resp.json()["results"][0]["dataset_id"]
        dataset = await test_db_session.get(Dataset, uuid.UUID(dataset_id))
        await test_db_session.refresh(dataset)
        assert "item_href" not in dataset.origin_ref

    async def test_a_credentialed_item_href_is_refused_at_the_api(
        self, client: AsyncClient, admin_auth_header: dict
    ) -> None:
        """The other half of the split: capture drops, the API still refuses.

        A hand-crafted client can still try, and a signed URL must never land
        in ``origin_ref`` (ADR-002 invariant 4).
        """
        from unittest.mock import patch

        with patch("app.modules.catalog.sources.stac_router.validate_url_for_ssrf"):
            resp = await client.post(
                "/services/stac/import",
                json={
                    "url": "https://origin.test/v1",
                    "items": [
                        {
                            "id": "signed-item",
                            "collection": "scenes",
                            "title": "Signed item href",
                            "data_asset_href": "https://origin.test/signed.tif",
                            "item_href": "https://origin.test/items/x?token=abc",
                            "keywords": [],
                        }
                    ],
                    "visibility": "private",
                },
                headers=admin_auth_header,
            )
        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# The endpoint
# ---------------------------------------------------------------------------


async def _stac_dataset(
    session,
    *,
    created_by: uuid.UUID,
    asset_uri: str | None = _ASSET,
    item_href: str | None = None,
    visibility: str = "public",
) -> object:
    """A standalone STAC dataset with a remote raster asset, like import makes."""
    from app.processing.raster.models import RasterAsset

    dataset = await _create_dataset(
        session,
        created_by=created_by,
        name=f"STAC Origin {uuid.uuid4().hex[:6]}",
        source_format="stac",
        visibility=visibility,
    )
    dataset.record.record_type = "raster_dataset"
    dataset.origin_uri = asset_uri
    dataset.origin_ref = build_origin_ref(
        "stac", asset_href=asset_uri, item_href=item_href, collection_id="scenes"
    )
    if asset_uri is not None:
        session.add(
            RasterAsset(
                dataset_id=dataset.id,
                asset_uri=asset_uri,
                storage_backend="remote",
                cog_status="verified",
            )
        )
    await session.commit()
    return dataset


async def _service_dataset(
    session,
    *,
    created_by: uuid.UUID,
    origin_uri: str | None = "https://origin.test/FeatureServer/0",
    visibility: str = "public",
    service_type: str = "arcgis_featureserver",
    service_url: str | None = "https://origin.test/FeatureServer",
    layer_id: str | None = "0",
) -> object:
    dataset = await _create_dataset(
        session,
        created_by=created_by,
        name=f"Service Origin {uuid.uuid4().hex[:6]}",
        source_format=service_type,
        visibility=visibility,
    )
    dataset.origin_uri = origin_uri
    dataset.origin_ref = build_origin_ref(
        "service",
        service_type=service_type,
        url=service_url if origin_uri else None,
        layer_id=layer_id if origin_uri else None,
    )
    await session.commit()
    return dataset


class TestStacOriginProbe:
    async def test_live_asset_is_healthy_and_persisted(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, recorded = probe_transport
        install(_status_map({_ASSET: 206}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(test_db_session, created_by=admin_id)

        before = datetime.now(timezone.utc)
        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["source_health"] == HEALTHY
        assert body["source_health_detail"] is None
        assert body["origin"] == "stac"
        assert [str(r.url) for r in recorded] == [_ASSET]

        await test_db_session.refresh(dataset)
        assert dataset.source_health == HEALTHY
        assert dataset.source_health_detail is None
        assert dataset.last_checked_at is not None
        assert dataset.last_checked_at >= before - timedelta(seconds=5)

    async def test_dead_upstream_is_reported_without_a_tile_request(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """The acceptance criterion, stated as the issue states it."""
        install, _ = probe_transport
        install(_status_map({_ASSET: 404}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == MISSING

        await test_db_session.refresh(dataset)
        assert dataset.source_health == MISSING
        assert dataset.source_health_detail == NOT_FOUND

    async def test_unreachable_origin_still_stamps_last_checked_at(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """The failure half of ``last_checked_at``'s contract.

        A success-only writer passes every happy-path test and leaves the
        column silent in exactly the situation someone is investigating.
        """
        install, _ = probe_transport
        install(_raising(lambda req: httpx.ConnectTimeout("no route", request=req)))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(test_db_session, created_by=admin_id)
        assert dataset.last_checked_at is None

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == INACCESSIBLE
        assert resp.json()["source_health_detail"] == TIMEOUT
        assert resp.json()["last_checked_at"] is not None

        await test_db_session.refresh(dataset)
        assert dataset.last_checked_at is not None
        assert dataset.source_health == INACCESSIBLE

    async def test_persisted_detail_is_always_a_vocabulary_code(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """The column-level statement of the redaction guarantee."""
        install, _ = probe_transport
        install(
            _raising(
                lambda req: httpx.ConnectError(
                    "failed connecting to https://origin.test/x?token=leak", request=req
                )
            )
        )
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text

        await test_db_session.refresh(dataset)
        assert dataset.source_health_detail in DETAIL_CODES
        assert dataset.source_health_detail == NETWORK_ERROR

    async def test_withdrawn_item_outranks_a_still_served_asset(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """The state an asset-only probe cannot see.

        The publisher pulled the item; the bucket still serves the bytes.
        Reporting ``healthy`` here would hide a catalog entry that no longer
        exists upstream and can never be refreshed.
        """
        install, recorded = probe_transport
        install(_status_map({_ASSET: 200, _ITEM: 404}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(
            test_db_session, created_by=admin_id, item_href=_ITEM
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["source_health"] == MISSING
        assert body["source_health_detail"] == ITEM_WITHDRAWN
        assert {str(r.url) for r in recorded} == {_ASSET, _ITEM}

    async def test_an_unreachable_item_does_not_count_as_withdrawn(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """The same 401-is-not-404 rule, one level up.

        A 403 on the item document says GeoLens lost access to the catalog,
        not that the publisher withdrew the item. The asset is serving, so
        the dataset is healthy.
        """
        install, _ = probe_transport
        install(_status_map({_ASSET: 200, _ITEM: 403}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(
            test_db_session, created_by=admin_id, item_href=_ITEM
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == HEALTHY

    async def test_live_item_leaves_the_asset_verdict_standing(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """The other direction: a healthy item cannot mask a deleted asset."""
        install, _ = probe_transport
        install(_status_map({_ASSET: 404, _ITEM: 200}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(
            test_db_session, created_by=admin_id, item_href=_ITEM
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == MISSING
        assert resp.json()["source_health_detail"] == NOT_FOUND


class TestArcgisAuthEnvelope:
    """ArcGIS puts an auth refusal inside an HTTP 200.

    A status-code probe reads 499 "Token Required" as healthy, so an org-only
    layer that GeoLens can no longer read reports as fine. The health VALUE
    stays ``inaccessible`` — the column's CHECK constraint pins three values
    and a fourth would cost a migration — and the new information rides on
    the detail code, which is a code and not a sentence for the same reason
    every other one is.
    """

    _LAYER_URI = "https://origin.test/FeatureServer/0"

    async def test_the_new_code_is_in_the_closed_vocabulary(self) -> None:
        assert AUTH_REQUIRED in DETAIL_CODES

    @pytest.mark.parametrize("code", [498, 499])
    async def test_an_auth_envelope_inside_a_200_is_inaccessible(
        self, probe_transport, code: int
    ) -> None:
        install, _ = probe_transport
        install(_json_body({"error": {"code": code, "message": "Token Required"}}))
        result = await probe_arcgis_origin(self._LAYER_URI)
        assert result.health == INACCESSIBLE
        assert result.detail == AUTH_REQUIRED
        assert result.ok is False

    async def test_a_public_layer_document_does_not_clear_a_gated_query(
        self, probe_transport
    ) -> None:
        """The exact deployment the old target missed.

        Serving layer metadata anonymously while requiring a token to run a
        query is an ordinary ArcGIS configuration. The old probe read the
        document, saw a healthy 200, and dispatched a refresh that the worker
        could only fail — the metadata endpoint is not the one it reads.
        """
        install, recorded = probe_transport

        def _public_metadata_gated_query(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/query"):
                return httpx.Response(
                    200, json={"error": {"code": 499, "message": "Token Required"}}
                )
            return httpx.Response(200, json={"id": 0, "name": "roads"})

        install(_public_metadata_gated_query)
        result = await probe_arcgis_origin(self._LAYER_URI)

        assert result.health == INACCESSIBLE
        assert result.detail == AUTH_REQUIRED
        # And it never asked the endpoint that would have lied to it.
        assert [r.url.path.endswith("/query") for r in recorded] == [True]

    async def test_a_healthy_count_answer_probes_the_query_operation(
        self, probe_transport
    ) -> None:
        """The probe asks what the WORKER asks.

        ``build_gdal_source`` composes ``<layer>/query?...`` and that is what
        ogr2ogr fetches. A service that serves the layer DOCUMENT publicly and
        gates ``/query`` is an ordinary deployment, and probing the document
        would clear it and hand it to the worker to fail on.
        """
        install, recorded = probe_transport
        install(_json_body({"count": 4127}))
        result = await probe_arcgis_origin(self._LAYER_URI)
        assert result.health == HEALTHY
        assert result.detail is None
        assert len(recorded) == 1
        assert recorded[0].url.path.endswith("/query")
        assert recorded[0].url.params["returnCountOnly"] == "true"
        assert recorded[0].url.params["where"] == "1=1"
        assert recorded[0].url.params["f"] == "json"
        # Token-less by construction: the door only probes when the request
        # carried no token, and the health endpoint never has one.
        assert "token" not in recorded[0].url.params

    @pytest.mark.parametrize(
        "stored",
        ["?f=html", "/", "/query", "#frag"],
        ids=["query_string", "trailing_slash", "already_query", "fragment"],
    )
    async def test_a_stored_pointer_is_normalized_before_the_query_is_composed(
        self, probe_transport, stored: str
    ) -> None:
        """``origin_uri`` is provenance, not a curated endpoint.

        It can arrive with a query string, a fragment, a trailing slash, or an
        already-appended ``/query``. Every one of those has to compose to the
        same endpoint rather than to ``.../0?f=html/query?...``.
        """
        install, recorded = probe_transport
        install(_json_body({"count": 1}))
        await probe_arcgis_origin(f"{self._LAYER_URI}{stored}")
        assert str(recorded[0].url).startswith(f"{self._LAYER_URI}/query?")
        assert recorded[0].url.params.get_list("f") == ["json"]
        assert recorded[0].url.params["returnCountOnly"] == "true"

    @pytest.mark.parametrize(
        ("code", "detail"),
        [
            (400, UNEXPECTED_STATUS),
            (401, UNAUTHORIZED),
            (403, UNAUTHORIZED),
            (404, UNEXPECTED_STATUS),
            (500, SERVER_ERROR),
            ("500", UNEXPECTED_STATUS),
            ([], UNEXPECTED_STATUS),
            (None, UNEXPECTED_STATUS),
        ],
    )
    async def test_any_other_envelope_is_inaccessible_and_never_missing(
        self, probe_transport, code, detail
    ) -> None:
        """A removed service answers 404 and a removed layer 400, both inside
        a 200. The 400 is also a malformed query's code, so neither is read as
        proof that the data is gone."""
        install, _ = probe_transport
        install(_json_body({"error": {"code": code, "message": "x"}}))
        result = await probe_arcgis_origin(self._LAYER_URI)
        assert (result.health, result.detail) == (INACCESSIBLE, detail)

    async def test_a_transport_verdict_still_wins(self, probe_transport) -> None:
        """A 404 is still ``missing``; the envelope check runs after the status."""
        install, _ = probe_transport
        install(_status_map({}, default=404))
        result = await probe_arcgis_origin(self._LAYER_URI)
        assert result.health == MISSING
        assert result.detail == NOT_FOUND

    async def test_a_non_json_body_is_no_longer_called_healthy(
        self, probe_transport
    ) -> None:
        """The accepted behavior change, pinned.

        A FeatureServer answering ``?f=json`` with HTML is broken, and the
        honest verdict is the new one rather than the ranged GET's ``healthy``.
        """
        install, _ = probe_transport

        def _html(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>login</html>")

        install(_html)
        result = await probe_arcgis_origin(self._LAYER_URI)
        assert result.health == INACCESSIBLE
        assert result.detail == UNEXPECTED_STATUS

    def _oversized_document(self) -> dict:
        """A VALID ArcGIS document that runs past ``MAX_DOCUMENT_BYTES``.

        Shaped as a layer with a long field list and coded-value domains,
        because that is the real thing that gets there. The probe asks
        ``/query`` now (fix #1746), whose answer is a single count
        and could never be this big — which is exactly why an oversized body
        cannot be an auth envelope either, and is read as reachable.
        """
        return {
            "id": 0,
            "name": "roads",
            "type": "Feature Layer",
            "fields": [
                {
                    "name": f"field_{i}",
                    "alias": f"Field number {i}",
                    "type": "esriFieldTypeString",
                    "domain": {
                        "type": "codedValue",
                        "name": f"domain_{i}",
                        "codedValues": [
                            {"name": f"coded value number {j}", "code": j}
                            for j in range(60)
                        ],
                    },
                }
                for i in range(1200)
            ],
        }

    async def test_a_body_too_large_to_parse_is_reachable_not_inaccessible(
        self, probe_transport
    ) -> None:
        """The false negative that mirrors the bug.

        ``fetch_json_document`` stops reading at ``MAX_DOCUMENT_BYTES``, a cap
        sized for STAC item documents. A real ArcGIS layer with a long field
        list runs past it, and before this the probe reported that layer
        ``inaccessible`` — a healthy HTTP 200 called unreachable because it
        answered at length.

        An auth envelope is a few hundred bytes, so a body too big to parse
        cannot be one. That is the whole argument, and it is arithmetic rather
        than a guess.
        """
        payload = self._oversized_document()
        # Positive control on the fixture: if this stops exceeding the cap,
        # the test below would pass while exercising nothing.
        assert len(json.dumps(payload).encode()) > MAX_DOCUMENT_BYTES

        install, recorded = probe_transport
        install(_json_body(payload))
        result = await probe_arcgis_origin(self._LAYER_URI)

        assert result.health == HEALTHY
        assert result.detail is None
        assert result.ok is True
        assert len(recorded) == 1

    async def test_the_size_cap_still_stands_for_everyone_else(
        self, probe_transport
    ) -> None:
        """The limit is not raised, only read differently by one caller.

        STAC re-resolution needs the body it asked for, so an oversized item
        document is still a verdict it cannot act on. Only the ArcGIS probe,
        which reads the body for one specific small thing, resolves a hit cap
        in the origin's favour.
        """
        install, _ = probe_transport
        install(_json_body(self._oversized_document()))
        result, body, _url = await fetch_json_document(_ITEM)

        assert result.health == INACCESSIBLE
        assert result.detail == UNEXPECTED_STATUS
        assert body is None
        # The internal signal the ArcGIS probe reads. Not a detail code: the
        # persisted vocabulary is a wire contract, and this is not on it.
        assert result.oversized is True
        assert result.detail in DETAIL_CODES

    async def test_an_unreadable_body_is_not_confused_with_an_oversized_one(
        self, probe_transport
    ) -> None:
        """Same verdict, different fact, and the ArcGIS probe needs the split.

        A short HTML error page is still ``inaccessible`` for ArcGIS: it fits
        inside the cap, so it COULD have carried an envelope and did not.
        """
        install, _ = probe_transport

        def _html(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>login</html>")

        install(_html)
        result, _body, _url = await fetch_json_document(_ITEM)
        assert result.oversized is False

        install(_html)
        arcgis = await probe_arcgis_origin(self._LAYER_URI)
        assert arcgis.health == INACCESSIBLE
        assert arcgis.detail == UNEXPECTED_STATUS

    async def test_end_to_end_an_oversized_layer_reports_healthy(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, _ = probe_transport
        install(_json_body(self._oversized_document()))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["source_health"] == HEALTHY
        assert body["source_health_detail"] is None

        await test_db_session.refresh(dataset)
        assert dataset.source_health == HEALTHY
        assert dataset.source_health_detail is None

    async def test_end_to_end_persists_auth_required_and_leaks_nothing(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, _ = probe_transport
        install(_json_body({"error": {"code": 499, "message": "Token Required"}}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["origin"] == "service"
        assert body["source_health"] == INACCESSIBLE
        assert body["source_health_detail"] == AUTH_REQUIRED
        # The closed vocabulary is the leak guarantee: no provider text.
        assert "Token Required" not in resp.text

        await test_db_session.refresh(dataset)
        assert dataset.source_health == INACCESSIBLE
        assert dataset.source_health_detail in DETAIL_CODES
        assert dataset.source_health_detail == AUTH_REQUIRED


class TestAJsonDepthBombIsAVerdictNotACrash:
    """A balanced nesting 300,000 deep costs two bytes a level, so the document
    is ~600 KB and passes ``fetch_json_document``'s own 2 MiB cap with room to
    spare. ``json.loads`` answers ``RecursionError``, a ``RuntimeError``
    subclass, so it was caught neither by the parse's ``except ValueError``
    nor by the broad transport handler above it, which has already returned by
    the time the parse runs. ``POST /datasets/{id}/source-health/`` answered
    500 and wrote neither a verdict nor ``last_checked_at``, which is the one
    thing an operator most needs dated after a failed probe.
    """

    _BOMB = b"[" * 300_000 + b"]" * 300_000

    def _bomb_handler(self, _request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=self._BOMB)

    def test_the_premise(self) -> None:
        """The bomb is under the cap, and the decoder does raise on it.

        Without this, a future Python whose decoder stops recursing would let
        the two tests below pass while exercising nothing.
        """
        assert len(self._BOMB) < MAX_DOCUMENT_BYTES
        with pytest.raises(RecursionError):
            json.loads(self._BOMB)

    async def test_the_document_read_reports_unexpected_status(
        self, probe_transport
    ) -> None:
        install, _ = probe_transport
        install(self._bomb_handler)

        result, body, _url = await fetch_json_document(_ITEM)

        assert result.health == INACCESSIBLE
        assert result.detail == UNEXPECTED_STATUS
        assert result.detail in DETAIL_CODES
        assert body is None
        # Not the oversized signal: this body fits, it just cannot be read.
        assert result.oversized is False

    async def test_end_to_end_the_health_door_persists_a_verdict(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, _ = probe_transport
        install(self._bomb_handler)
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["source_health"] == INACCESSIBLE
        assert body["source_health_detail"] == UNEXPECTED_STATUS

        await test_db_session.refresh(dataset)
        assert dataset.source_health == INACCESSIBLE
        assert dataset.source_health_detail in DETAIL_CODES
        # The origin answered, so the contact clock is stamped.
        assert dataset.last_checked_at is not None


class TestServiceOriginProbe:
    async def test_reachable_service_endpoint_is_healthy(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, recorded = probe_transport
        # The ArcGIS branch reads the body, so the double has to
        # answer with a real document rather than an empty 200. And the thing asked is the
        # count query, so that is what comes back.
        install(_json_body({"count": 4127}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["origin"] == "service"
        assert resp.json()["source_health"] == HEALTHY
        # Bounded: one request, to the operation the worker depends on. The
        # enriched origin_uri identifies the layer; the probe composes the
        # `/query` from it. Asked as JSON rather than as a ranged GET, because
        # the error envelope only exists in the JSON representation.
        assert len(recorded) == 1
        assert (
            str(recorded[0].url) == "https://origin.test/FeatureServer/0/query"
            "?where=1%3D1&returnCountOnly=true&f=json"
        )
        assert "Range" not in recorded[0].headers

    async def test_mid_probe_rebind_discards_the_stale_verdict(
        self, client, admin_auth_header, test_db_session, monkeypatch
    ) -> None:
        """The probe awaits a third-party host, and a
        reupload can commit a new origin binding in that window. The old
        origin's verdict must not land on the new binding — for a service
        replaced by an upload it would stick forever, since uploads 409."""
        from app.modules.catalog.datasets.api import router_health
        from app.platform.origin_probe import OriginProbeResult
        from app.platform.dataset_origin import KEEP, SourceBinding, restamp

        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        async def rebind_then_report_healthy(*_args, **_kwargs) -> OriginProbeResult:
            restamp(
                dataset,
                SourceBinding.upload("gpkg", filename="roads.gpkg"),
                contacted_at=None,
                refreshed_at=KEEP,
            )
            await test_db_session.commit()
            return OriginProbeResult(HEALTHY, None)

        # Every service origin now goes through the one helper
        # that picks a probe by service type, so this patches that rather than
        # a specific probe and keeps asserting the rebind property.
        monkeypatch.setattr(
            router_health, "probe_service_origin", rebind_then_report_healthy
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "origin_changed"

        # The rebound row keeps the NULL probe state the rebind gave it.
        await test_db_session.refresh(dataset)
        assert dataset.source_health is None
        assert dataset.last_checked_at is None

    async def test_wfs_probe_targets_the_canonical_service_url(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """WFS addresses layers by typename, so the
        enriched ``<base>/<layer name>`` origin_uri is provenance, not an
        endpoint — and the base alone is not enough either, since many
        servers 4xx a request without the capabilities parameters. The probe
        must ask the same question the import adapter asks."""
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(
            test_db_session,
            created_by=admin_id,
            service_type="wfs",
            origin_uri="https://origin.test/wfs/topp:roads",
            service_url="https://origin.test/wfs",
            layer_id="topp:roads",
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == HEALTHY
        assert len(recorded) == 1
        assert (
            str(recorded[0].url)
            == "https://origin.test/wfs?service=WFS&request=GetCapabilities"
        )
        # Still the ranged GET. Only the ArcGIS branch moved to a
        # body-reading fetch; a WFS origin has no error envelope to read.
        assert recorded[0].headers["Range"] == "bytes=0-0"

    async def test_a_many_param_service_url_still_probes_not_a_500(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """`build_capabilities_url`
        (`adapters/wfs.py`) is reached here via `origin_probe.py::service_
        probe_target`, with NO surrounding `except ValueError` anywhere on
        this path -- unlike `probe_wfs`'s own caller (`_header_auth_probe`
        in `probe.py`), which does catch it. An earlier change bounded this function's
        query parse with `max_num_fields`, reasoning every caller degraded
        the refusal gracefully; it checked one caller and this route was the
        one it missed, so a many-param `origin_ref.url` (schema-capped at
        2048 chars, well under the field count that reasoning bound at)
        would have reached this route as a raw 500 rather than the healthy
        (or unhealthy) probe result an ordinary URL gets. Counterfactual:
        restoring the earlier `max_num_fields=MAX_QUERY_FIELDS` at
        `build_capabilities_url` turns this into a 500.
        """
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        many_params = "&".join(f"a{n}=1" for n in range(257))
        dataset = await _service_dataset(
            test_db_session,
            created_by=admin_id,
            service_type="wfs",
            origin_uri="https://origin.test/wfs/topp:roads",
            service_url=f"https://origin.test/wfs?{many_params}",
            layer_id="topp:roads",
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == HEALTHY
        assert len(recorded) == 1
        # Not vacuous: proves `build_capabilities_url` actually ran on this
        # many-param URL, so a future refactor that stops calling it (or
        # calls it differently) cannot leave this passing on an unrelated
        # code path that never reached the fixed function at all.
        assert "service=WFS" in str(recorded[0].url)
        assert "request=GetCapabilities" in str(recorded[0].url)

    async def test_legacy_wfs_row_without_a_base_url_refuses_to_probe(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """Migration 0036's legacy branch leaves
        origin_ref.url unset when the service base is not derivable. The only
        value on hand is the enriched non-endpoint, and probing it would
        persist a false result — refuse instead, like every pointerless row."""
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(
            test_db_session,
            created_by=admin_id,
            service_type="wfs",
            origin_uri="https://origin.test/wfs/topp:roads",
            service_url=None,
            layer_id=None,
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "origin_pointer_missing"
        assert recorded == []

    async def test_ogcapi_probe_targets_the_canonical_service_url(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(
            test_db_session,
            created_by=admin_id,
            service_type="ogcapi_features",
            origin_uri="https://origin.test/ogc/roads",
            service_url="https://origin.test/ogc",
            layer_id="roads",
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == HEALTHY
        assert len(recorded) == 1
        assert str(recorded[0].url) == "https://origin.test/ogc"

    async def test_gone_service_endpoint_is_missing(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, _ = probe_transport
        install(_status_map({}, default=410))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == MISSING
        assert resp.json()["source_health_detail"] == NOT_FOUND

    async def test_service_behind_new_auth_is_inaccessible(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, _ = probe_transport
        install(_status_map({}, default=401))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == INACCESSIBLE
        assert resp.json()["source_health_detail"] == UNAUTHORIZED


class TestNotApplicableOrigins:
    async def test_upload_origin_is_409_and_writes_nothing(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name=f"Uploaded {uuid.uuid4().hex[:6]}",
            source_format="gpkg",
        )
        await test_db_session.commit()

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "health_check_not_applicable"
        assert resp.json()["detail"]["origin"] == "upload"
        assert recorded == []

        await test_db_session.refresh(dataset)
        assert dataset.last_checked_at is None
        assert dataset.source_health is None

    async def test_policy_blocked_probe_keeps_the_prior_contact_time(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """An SSRF refusal happens before any packet goes
        out, so it must not advance the contact clock — stamping it would
        overwrite a real earlier contact time with a policy-check time. The
        verdict itself still persists: "policy now blocks this origin" is
        true state."""
        install, _ = probe_transport
        install(_raising(lambda req: SSRFError("resolves to private range")))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)
        earlier = datetime(2026, 8, 1, tzinfo=timezone.utc)
        dataset.last_checked_at = earlier
        await test_db_session.commit()

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == INACCESSIBLE
        assert resp.json()["source_health_detail"] == BLOCKED_BY_POLICY
        assert resp.json()["last_checked_at"] == earlier.isoformat().replace(
            "+00:00", "Z"
        )

        await test_db_session.refresh(dataset)
        assert dataset.last_checked_at == earlier
        assert dataset.source_health == INACCESSIBLE
        assert dataset.source_health_detail == BLOCKED_BY_POLICY

    async def test_successful_probe_invalidates_the_dataset_list_cache(
        self, client, admin_auth_header, test_db_session, probe_transport, monkeypatch
    ) -> None:
        """GET /datasets/ caches these fields for 60s;
        every other dataset mutation invalidates, and a probe that skipped it
        left the list serving the pre-probe state after the probe response
        already showed the update."""
        from unittest.mock import AsyncMock

        from app.modules.catalog.datasets.api import router_health

        install, _ = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(test_db_session, created_by=admin_id)

        spy = AsyncMock()
        monkeypatch.setattr(router_health, "invalidate_catalog_cache", spy)

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text
        spy.assert_awaited_once()

    async def test_probeable_origin_without_a_pointer_is_409(
        self, client, admin_auth_header, test_db_session, probe_transport
    ) -> None:
        """Nothing was contacted, so ``last_checked_at`` must stay NULL.

        Reporting ``inaccessible`` instead would date a conversation that
        never happened.
        """
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _service_dataset(
            test_db_session, created_by=admin_id, origin_uri=None
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "origin_pointer_missing"
        assert recorded == []

        await test_db_session.refresh(dataset)
        assert dataset.last_checked_at is None

    async def test_unknown_dataset_is_404(
        self, client, admin_auth_header, probe_transport
    ) -> None:
        install, _ = probe_transport
        install(_status_map({}, default=200))
        resp = await client.post(
            f"/datasets/{uuid.uuid4()}/source-health/", headers=admin_auth_header
        )
        assert resp.status_code == 404


class TestAccessControl:
    """Probing is a mutation, so it is owner-or-admin, not a visibility read."""

    async def test_anonymous_caller_is_rejected(
        self, client, test_db_session, probe_transport
    ) -> None:
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        resp = await client.post(f"/datasets/{dataset.id}/source-health/")
        assert resp.status_code == 401
        # The probe must not fire before the guard decides.
        assert recorded == []

        await test_db_session.refresh(dataset)
        assert dataset.last_checked_at is None

    async def test_a_reader_who_is_not_the_owner_cannot_probe(
        self, client, test_db_session, editor_auth_header, probe_transport
    ) -> None:
        """The amplification surface, closed.

        This caller can READ the dataset: it is public and published. What
        they must not be able to do is make GeoLens issue outbound requests
        at the origin, repeatedly, on a row they do not own.
        """
        install, recorded = probe_transport
        install(_status_map({}, default=200))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(
            test_db_session, created_by=admin_id, visibility="public"
        )

        readable = await client.get(
            f"/datasets/{dataset.id}", headers=editor_auth_header
        )
        assert readable.status_code == 200, "precondition: this caller can read it"

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=editor_auth_header
        )
        assert resp.status_code == 403, resp.text
        assert recorded == []

        await test_db_session.refresh(dataset)
        assert dataset.last_checked_at is None

    async def test_the_owner_can_probe_their_own_dataset(
        self, client, test_db_session, editor_auth_header, probe_transport
    ) -> None:
        """The admission half.

        A guard that started refusing every non-admin would make the refusal
        test above pass more emphatically and nothing else would notice.
        """
        install, _ = probe_transport
        install(_status_map({_ASSET: 200}))
        me = await client.get("/auth/me", headers=editor_auth_header)
        assert me.status_code == 200, me.text
        dataset = await _stac_dataset(
            test_db_session, created_by=uuid.UUID(me.json()["id"])
        )

        resp = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=editor_auth_header
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["source_health"] == HEALTHY

    async def test_readers_still_get_the_stored_state_from_the_dataset_read(
        self,
        client,
        admin_auth_header,
        editor_auth_header,
        test_db_session,
        probe_transport,
    ) -> None:
        """Why closing the write path costs readers nothing.

        The health fields have been on DatasetResponse since #1218, so no
        second GET endpoint is needed and none should be added.
        """
        install, _ = probe_transport
        install(_status_map({_ASSET: 404}))
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await _stac_dataset(test_db_session, created_by=admin_id)

        probed = await client.post(
            f"/datasets/{dataset.id}/source-health/", headers=admin_auth_header
        )
        assert probed.status_code == 200, probed.text

        read = await client.get(f"/datasets/{dataset.id}", headers=editor_auth_header)
        assert read.status_code == 200, read.text
        body = read.json()
        assert body["source_health"] == MISSING
        assert body["source_health_detail"] == NOT_FOUND
        assert body["last_checked_at"] is not None
