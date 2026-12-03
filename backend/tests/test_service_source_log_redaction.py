"""Service probe and preview log a URL as scheme, host and path, never its query."""

import json

import httpx
import pytest
import structlog
from httpx import AsyncClient

from app.modules.catalog.sources import preview
from app.platform.security import SSRFError

_SECRET = "tkt-5ecret"
_URL = f"https://gis.example.test/arcgis/rest/services/Roads/FeatureServer?ticket={_SECRET}"
_OGC_URL = f"https://gis.example.test/ogc?ticket={_SECRET}"
_WFS_URL = f"https://gis.example.test/geoserver/wfs?ticket={_SECRET}"


@pytest.fixture
def refused(monkeypatch) -> None:
    async def _validate(url):
        raise SSRFError("URLs targeting private/internal networks are not allowed")

    monkeypatch.setattr(
        "app.modules.catalog.sources.router.validate_url_for_ssrf", _validate
    )


@pytest.mark.parametrize(
    ("path", "body", "event"),
    [
        ("/services/probe/", {"url": _URL}, "SSRF blocked"),
        (
            "/services/preview/",
            {"url": _URL, "service_type": "wfs", "layer_name": "roads"},
            "SSRF blocked for preview",
        ),
    ],
)
async def test_a_refused_service_url_is_logged_without_its_query(
    client: AsyncClient, admin_auth_header: dict, refused, path, body, event
):
    with structlog.testing.capture_logs() as logs:
        resp = await client.post(path, json=body, headers=admin_auth_header)
    assert resp.status_code == 400, resp.text

    [logged] = [log for log in logs if log["event"] == event]
    assert logged["url"] == (
        "https://gis.example.test/arcgis/rest/services/Roads/FeatureServer"
    )
    assert _SECRET not in repr(logs)


_LANDING = json.dumps(
    {"conformsTo": ["http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/core"]}
).encode()


async def _ogc_read(_client, url, **_kwargs):
    if "collections" in url:
        return json.dumps({"collections": [{"id": "roads"}]}).encode(), url
    return _LANDING, url


def _no_service(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404)


@pytest.mark.parametrize(
    ("url", "ogc_read", "events"),
    [
        pytest.param(
            _OGC_URL,
            _ogc_read,
            {"Trying all probes", "OGC API probe succeeded", "Probe success"},
            id="ogcapi-found",
        ),
        pytest.param(
            _WFS_URL,
            None,
            {"URL pattern matches WFS", "Trying all probes"},
            id="wfs-not-found",
        ),
    ],
)
async def test_a_probe_past_the_ssrf_check_logs_no_query(
    client: AsyncClient, admin_auth_header: dict, monkeypatch, url, ogc_read, events
):
    async def _accept(url):
        return None

    def _client(**_kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(_no_service))

    monkeypatch.setattr(
        "app.modules.catalog.sources.router.validate_url_for_ssrf", _accept
    )
    monkeypatch.setattr(
        "app.modules.catalog.sources.adapters.ogcapi.validate_url_for_ssrf", _accept
    )
    monkeypatch.setattr("app.modules.catalog.sources.router.make_safe_client", _client)
    if ogc_read is not None:
        monkeypatch.setattr(
            "app.modules.catalog.sources.adapters.ogcapi.bounded_probe_read", ogc_read
        )

    with structlog.testing.capture_logs() as logs:
        await client.post(
            "/services/probe/", json={"url": url}, headers=admin_auth_header
        )

    assert events <= {log["event"] for log in logs}
    assert _SECRET not in repr(logs)


class _Proc:
    def __init__(self, returncode: int, stdout: bytes, stderr: bytes) -> None:
        self.returncode = returncode
        self._out = (stdout, stderr)

    async def communicate(self):
        return self._out


_LAYER = {
    "layers": [
        {
            "name": "roads",
            "featureCount": 1,
            "fields": [{"name": "name", "type": "String"}],
            "features": [{"properties": {"name": "a"}}],
            "geometryFields": [{"type": "LineString"}],
        }
    ]
}


@pytest.mark.parametrize(
    ("proc", "raises"),
    [
        pytest.param(_Proc(0, json.dumps(_LAYER).encode(), b""), False, id="complete"),
        pytest.param(
            _Proc(
                1,
                b"",
                f"ERROR 1: HTTP error code : 500 for {_WFS_URL}&SERVICE=WFS".encode(),
            ),
            True,
            id="failed",
        ),
    ],
)
async def test_a_preview_logs_its_gdal_source_and_stderr_without_the_query(
    monkeypatch, proc, raises
):
    async def _spawn(*args, **kwargs):
        return proc

    async def _no_hits(*args, **kwargs):
        return None

    monkeypatch.setattr(preview.asyncio, "create_subprocess_exec", _spawn)
    monkeypatch.setattr(preview, "_wfs_hits", _no_hits)

    with structlog.testing.capture_logs() as logs:
        try:
            await preview.run_service_preview(f"WFS:{_WFS_URL}", "roads")
        except preview.IngestionError:
            assert raises
        else:
            assert not raises

    sources = [log["gdal_source"] for log in logs if "gdal_source" in log]
    assert len(sources) >= 2
    assert set(sources) == {"WFS:https://gis.example.test/geoserver/wfs"}
    assert _SECRET not in repr(logs)


def _redirect_to_signed_404(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/signed":
        return httpx.Response(404, json={"error": "gone"})
    return httpx.Response(
        302, headers={"Location": f"/signed?download_ticket={_SECRET}"}
    )


def _redirecting_client(**_kwargs) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_to_signed_404), follow_redirects=True
    )


async def test_a_redirected_arcgis_preview_failure_logs_status_and_cut_url(
    client: AsyncClient, admin_auth_header: dict, monkeypatch
):
    async def _accept(url):
        return None

    monkeypatch.setattr(
        "app.modules.catalog.sources.router.validate_url_for_ssrf", _accept
    )
    monkeypatch.setattr(
        "app.modules.catalog.sources.router.make_safe_client", _redirecting_client
    )
    body = {
        "url": "https://gis.example.test/arcgis/rest/services/Roads/FeatureServer/0",
        "service_type": "ArcGIS FeatureServer",
        "layer_name": "roads",
    }

    with structlog.testing.capture_logs() as logs:
        await client.post("/services/preview/", json=body, headers=admin_auth_header)

    [failed] = [log for log in logs if log["event"] == "ArcGIS preview failed"]
    assert failed["error"] == "HTTP 404 for https://gis.example.test/signed"
    assert _SECRET not in repr(logs)


async def test_a_redirected_collection_crs_fetch_failure_logs_status_and_cut_url(
    monkeypatch,
):
    from app.modules.catalog.sources import router

    monkeypatch.setattr(router, "make_safe_client", _redirecting_client)

    with structlog.testing.capture_logs() as logs:
        srid = await router._fetch_ogcapi_collection_srid(
            "https://gis.example.test/ogc", "roads", None
        )

    assert srid is None
    [failed] = [log for log in logs if "CRS fallback" in log["event"]]
    assert failed["error"] == "HTTP 404 for https://gis.example.test/signed"
    assert _SECRET not in repr(logs)
