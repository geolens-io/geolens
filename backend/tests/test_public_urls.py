import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from app.core import public_urls
from tests.repo_paths import repo_root


@pytest.fixture(autouse=True)
def _reset_public_url_cache():
    """Reset the module-global URL cache around every test in this file.

    The cache short-circuits past AsyncMock dbs when populated by a prior test
    (audit 20260425 cluster 6), and conversely poisons later tests if this file
    leaves mock data behind. Reset both before and after to keep tests hermetic.
    """
    public_urls._PUBLIC_URL_CACHE = None
    yield
    public_urls._PUBLIC_URL_CACHE = None


def _make_request(
    *,
    headers: dict[str, str] | None = None,
    scheme: str = "https",
    netloc: str = "catalog.example.com",
    root_path: str = "",
    tenant_id: str | None = None,
    tenant_origin: str | None = None,
):
    return SimpleNamespace(
        headers=headers or {},
        url=SimpleNamespace(scheme=scheme, netloc=netloc),
        scope={"root_path": root_path, "scheme": scheme},
        state=SimpleNamespace(
            tenant_id=tenant_id,
            tenant_public_origin=tenant_origin,
        ),
    )


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("https://catalog.example.com/", "https://catalog.example.com"),
        (" https://catalog.example.com/base/ ", "https://catalog.example.com/base"),
    ],
)
def test_normalize_public_url_strips_blank_values(
    raw_url: str | None, expected: str | None
) -> None:
    assert public_urls.normalize_public_url(raw_url) == expected


def test_api_suffix_helpers_preserve_existing_path_prefixes() -> None:
    assert (
        public_urls.append_api_suffix("https://catalog.example.com/geolens")
        == "https://catalog.example.com/geolens/api"
    )
    assert (
        public_urls.strip_api_suffix("https://catalog.example.com/geolens/api")
        == "https://catalog.example.com/geolens"
    )
    assert (
        public_urls.join_public_url("https://catalog.example.com/geolens/", "records")
        == "https://catalog.example.com/geolens/records"
    )


def test_request_origin_prefers_origin_then_referer_then_forwarded_host() -> None:
    assert (
        public_urls._request_origin_decision(
            _make_request(headers={"origin": " https://catalog.example.com/ "})
        )[0]
        == "https://catalog.example.com"
    )
    assert (
        public_urls._request_origin_decision(
            _make_request(
                headers={"referer": "https://catalog.example.com/search?q=roads"}
            )
        )[0]
        == "https://catalog.example.com"
    )
    assert (
        public_urls._request_origin_decision(
            _make_request(
                headers={
                    "x-forwarded-proto": "http",
                    "x-forwarded-host": "forwarded.example.com:8443",
                }
            )
        )[0]
        == "http://forwarded.example.com:8443"
    )


def test_request_origin_takes_the_first_element_of_chained_proxy_headers() -> None:
    request = _make_request(
        headers={
            "x-forwarded-proto": "https, http",
            "x-forwarded-host": "public.example.com, internal.local:8080",
        }
    )

    assert (
        public_urls._request_origin_decision(request)[0] == "https://public.example.com"
    )


def test_request_origin_ignores_an_empty_trailing_element() -> None:
    request = _make_request(
        headers={
            "x-forwarded-proto": "https, ",
            "x-forwarded-host": "maps.example.com, ",
        },
        scheme="http",
    )

    assert (
        public_urls._request_origin_decision(request)[0] == "https://maps.example.com"
    )


@pytest.mark.parametrize(
    "proto", [", https", "javascript", "https://attacker.example/?"]
)
def test_request_origin_falls_back_to_the_request_scheme_for_a_malformed_proto(
    proto: str,
) -> None:
    request = _make_request(
        headers={"x-forwarded-proto": proto, "x-forwarded-host": "maps.example.com"},
        scheme="http",
    )

    assert public_urls._request_origin_decision(request)[0] == "http://maps.example.com"


def test_request_origin_falls_back_when_the_first_forwarded_host_is_empty() -> None:
    request = _make_request(
        headers={"x-forwarded-host": ", maps.example.com"}, netloc="catalog.internal"
    )

    assert public_urls._request_origin_decision(request) == (None, False)
    assert (
        public_urls.resolve_public_api_url(None, None, None, request=request)
        == "https://catalog.internal"
    )


def test_request_origin_returns_none_without_host() -> None:
    assert (
        public_urls._request_origin_decision(
            _make_request(headers={}, netloc="", scheme="https")
        )[0]
        is None
    )


def test_resolve_public_api_url_prefers_explicit_configuration() -> None:
    assert (
        public_urls.resolve_public_api_url(
            "https://app.example.com",
            "https://api.example.com/",
            "https://legacy.example.com/api",
        )
        == "https://api.example.com"
    )
    assert (
        public_urls.resolve_public_api_url(
            None,
            None,
            "https://legacy.example.com/api/",
        )
        == "https://legacy.example.com/api"
    )
    assert (
        public_urls.resolve_public_api_url(
            "https://catalog.example.com/geolens/",
            None,
            None,
        )
        == "https://catalog.example.com/geolens/api"
    )


def test_resolve_public_api_url_uses_request_context_before_defaults() -> None:
    assert (
        public_urls.resolve_public_api_url(
            None,
            None,
            None,
            request=_make_request(
                headers={"origin": "https://catalog.example.com"},
                root_path="/proxy/api",
            ),
        )
        == "https://catalog.example.com/proxy/api"
    )
    assert (
        public_urls.resolve_public_api_url(
            None,
            None,
            None,
            request=_make_request(headers={}, netloc="catalog.example.com:8443"),
        )
        == "https://catalog.example.com:8443"
    )
    assert (
        public_urls.resolve_public_api_url(
            None,
            None,
            None,
            request=_make_request(headers={}, scheme="http", netloc="api:8000"),
        )
        == "http://localhost:8000"
    )


def test_resolve_public_app_url_prefers_configured_urls_and_request_origin() -> None:
    assert (
        public_urls.resolve_public_app_url(
            "https://catalog.example.com/",
            None,
            None,
        )
        == "https://catalog.example.com"
    )
    assert (
        public_urls.resolve_public_app_url(
            None,
            "https://catalog.example.com/api",
            None,
        )
        == "https://catalog.example.com"
    )
    assert (
        public_urls.resolve_public_app_url(
            None,
            None,
            None,
            request=_make_request(headers={"host": "catalog.example.com:8080"}),
        )
        == "https://catalog.example.com:8080"
    )
    assert (
        public_urls.resolve_public_app_url(
            None,
            "https://api-gateway.example.com/service",
            None,
        )
        == "https://api-gateway.example.com/service"
    )
    assert (
        public_urls.resolve_public_app_url(
            None,
            None,
            None,
            request=_make_request(headers={}, scheme="http", netloc="backend:8000"),
        )
        == "http://localhost:8080"
    )


def test_get_env_public_api_url_uses_current_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        public_urls.settings,
        "public_app_url",
        "https://catalog.example.com",
        raising=False,
    )
    monkeypatch.setattr(public_urls.settings, "public_api_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_base_url", None, raising=False)

    assert public_urls.get_env_public_api_url() == "https://catalog.example.com/api"


@pytest.mark.anyio
async def test_load_public_url_overrides_unwraps_json_values() -> None:
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(
        all=lambda: [
            (public_urls.PUBLIC_APP_URL_KEY, {"v": "https://catalog.example.com"}),
            (public_urls.PUBLIC_API_URL_KEY, "https://catalog.example.com/api"),
            (public_urls.LEGACY_PUBLIC_API_URL_KEY, None),
        ]
    )

    overrides = await public_urls._load_public_url_overrides(db)

    assert overrides == {
        public_urls.PUBLIC_APP_URL_KEY: "https://catalog.example.com",
        public_urls.PUBLIC_API_URL_KEY: "https://catalog.example.com/api",
        public_urls.LEGACY_PUBLIC_API_URL_KEY: None,
    }


@pytest.mark.anyio
async def test_get_public_urls_uses_db_overrides_when_env_only_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = AsyncMock(
        return_value={public_urls.PUBLIC_APP_URL_KEY: "https://catalog.example.com/"}
    )
    # _is_env_only() now reads settings.env_only_config;
    # patch the Settings attribute directly instead of mutating os.environ.
    monkeypatch.setattr(public_urls.settings, "env_only_config", False, raising=False)
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)
    monkeypatch.setattr(public_urls.settings, "public_app_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_api_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_base_url", None, raising=False)

    app_url, api_url = await public_urls.get_public_urls(AsyncMock())

    assert (app_url, api_url) == (
        "https://catalog.example.com",
        "https://catalog.example.com/api",
    )
    loader.assert_awaited_once()


@pytest.mark.anyio
async def test_get_public_urls_skips_db_when_env_only_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = AsyncMock()
    # _is_env_only() now reads settings.env_only_config;
    # patch the Settings attribute directly instead of mutating os.environ.
    monkeypatch.setattr(public_urls.settings, "env_only_config", True, raising=False)
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)
    monkeypatch.setattr(
        public_urls.settings,
        "public_app_url",
        "https://env.example.com",
        raising=False,
    )
    monkeypatch.setattr(public_urls.settings, "public_api_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_base_url", None, raising=False)

    app_url, api_url = await public_urls.get_public_urls(AsyncMock())

    assert (app_url, api_url) == (
        "https://env.example.com",
        "https://env.example.com/api",
    )
    loader.assert_not_awaited()


@pytest.mark.anyio
async def test_hosted_urls_use_middleware_validated_tenant_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = "00000000-0000-0000-0000-0000000000a1"
    loader = AsyncMock(
        return_value={
            public_urls.PUBLIC_APP_URL_KEY: "https://fleet.example.test",
            public_urls.PUBLIC_API_URL_KEY: "https://api.fleet.example.test",
        }
    )
    monkeypatch.setattr(public_urls.settings, "geolens_tenancy_mode", "multi_tenant")
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)
    request = _make_request(
        root_path="/api",
        tenant_id=tenant_id,
        tenant_origin="https://tenant-a.example.test",
    )

    app_url, api_url = await public_urls.get_public_urls(
        AsyncMock(), request=request, for_external_use=True
    )

    assert app_url == "https://tenant-a.example.test"
    assert api_url == "https://tenant-a.example.test/api"
    loader.assert_not_awaited()


@pytest.mark.anyio
async def test_hosted_urls_preserve_db_api_path_after_proxy_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = "00000000-0000-0000-0000-0000000000a1"
    loader = AsyncMock(
        return_value={
            public_urls.PUBLIC_API_URL_KEY: "https://fleet.example.test/geolens/api"
        }
    )
    monkeypatch.setattr(public_urls.settings, "geolens_tenancy_mode", "multi_tenant")
    monkeypatch.setattr(public_urls.settings, "env_only_config", False, raising=False)
    monkeypatch.setattr(
        public_urls.settings,
        "public_api_url",
        "https://env.example.test/api",
        raising=False,
    )
    monkeypatch.setattr(public_urls.settings, "public_base_url", None, raising=False)
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)
    request = _make_request(
        root_path="",
        tenant_id=tenant_id,
        tenant_origin="https://tenant-a.example.test",
    )

    app_url, api_url = await public_urls.get_public_urls(
        AsyncMock(), request=request, for_external_use=True
    )

    assert app_url == "https://tenant-a.example.test"
    assert api_url == "https://tenant-a.example.test/geolens/api"
    loader.assert_awaited_once()


@pytest.mark.anyio
async def test_hosted_internal_urls_use_fleet_config_for_jwt_service_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = AsyncMock(
        return_value={
            public_urls.PUBLIC_APP_URL_KEY: "https://fleet.example.test",
            public_urls.PUBLIC_API_URL_KEY: "https://api.fleet.example.test",
        }
    )
    monkeypatch.setattr(public_urls.settings, "geolens_tenancy_mode", "multi_tenant")
    monkeypatch.setattr(public_urls.settings, "env_only_config", False, raising=False)
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)
    request = _make_request(
        headers={"origin": "https://attacker.example.test"},
        tenant_id="00000000-0000-0000-0000-0000000000a1",
        tenant_origin=None,
        netloc="api",
    )

    app_url, api_url = await public_urls.get_public_urls(
        AsyncMock(), request=request, for_external_use=False
    )

    assert app_url == "https://fleet.example.test"
    assert api_url == "https://api.fleet.example.test"
    loader.assert_awaited_once()


@pytest.mark.anyio
async def test_hosted_internal_urls_refuse_request_origin_without_fleet_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = AsyncMock(return_value={})
    monkeypatch.setattr(public_urls.settings, "geolens_tenancy_mode", "multi_tenant")
    monkeypatch.setattr(public_urls.settings, "env_only_config", False, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_app_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_api_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_base_url", None, raising=False)
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)
    request = _make_request(
        headers={"origin": "https://attacker.example.test"},
        tenant_id="00000000-0000-0000-0000-0000000000a1",
        tenant_origin=None,
        netloc="api",
    )

    with pytest.raises(
        public_urls.PublicUrlNotConfiguredError,
        match="fleet-wide PUBLIC_APP_URL or PUBLIC_API_URL",
    ):
        await public_urls.get_public_urls(
            AsyncMock(), request=request, for_external_use=False
        )

    loader.assert_awaited_once()


@pytest.mark.anyio
async def test_hosted_external_url_refuses_unscoped_or_unvalidated_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = AsyncMock()
    monkeypatch.setattr(public_urls.settings, "geolens_tenancy_mode", "multi_tenant")
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)
    request = _make_request(
        tenant_id="00000000-0000-0000-0000-0000000000a1",
        tenant_origin=None,
    )

    with pytest.raises(
        public_urls.PublicUrlNotConfiguredError,
        match="middleware-validated tenant host",
    ):
        await public_urls.get_public_urls(
            AsyncMock(), request=request, for_external_use=True
        )

    loader.assert_not_awaited()


@pytest.mark.anyio
async def test_public_url_wrappers_delegate_to_get_public_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = AsyncMock(
        return_value=("https://catalog.example.com", "https://catalog.example.com/api")
    )
    monkeypatch.setattr(public_urls, "get_public_urls", resolver)

    assert (
        await public_urls.get_public_app_url(AsyncMock())
        == "https://catalog.example.com"
    )
    assert (
        await public_urls.get_dataset_service_url(AsyncMock())
        == "https://catalog.example.com"
    )
    assert (
        await public_urls.get_public_api_url(AsyncMock())
        == "https://catalog.example.com/api"
    )


# ---------------------------------------------------------------------------
# for_external_use=True must reject request-origin fallback
# ---------------------------------------------------------------------------


def test_resolve_public_api_url_for_external_use_rejects_header_fallback() -> None:
    """When no PUBLIC_*_URL is configured, the for_external_use=True
    path must NOT fall back to attacker-controllable request headers."""
    request = _make_request(
        headers={"x-forwarded-host": "attacker.com", "x-forwarded-proto": "https"}
    )
    with pytest.raises(public_urls.PublicUrlNotConfiguredError):
        public_urls.resolve_public_api_url(
            None, None, None, request=request, for_external_use=True
        )


def test_resolve_public_api_url_for_external_use_rejects_origin_header() -> None:
    """``Origin`` header alone is not enough for external-use URLs."""
    request = _make_request(headers={"origin": "https://attacker.com"})
    with pytest.raises(public_urls.PublicUrlNotConfiguredError):
        public_urls.resolve_public_api_url(
            None, None, None, request=request, for_external_use=True
        )


def test_resolve_public_app_url_for_external_use_rejects_header_fallback() -> None:
    """Same gate applies to the app URL resolver."""
    request = _make_request(headers={"origin": "https://attacker.com"})
    with pytest.raises(public_urls.PublicUrlNotConfiguredError):
        public_urls.resolve_public_app_url(
            None, None, None, request=request, for_external_use=True
        )


def test_resolve_public_api_url_for_external_use_accepts_explicit_app_url() -> None:
    """When PUBLIC_APP_URL is configured, the resolver succeeds even
    with for_external_use=True. The URL is derived from config, not headers."""
    request = _make_request(headers={"x-forwarded-host": "attacker.com"})
    result = public_urls.resolve_public_api_url(
        "https://app.example.com", None, None, request=request, for_external_use=True
    )
    assert result == "https://app.example.com/api"
    # Must NOT contain the attacker host
    assert "attacker.com" not in result


def test_resolve_public_api_url_for_external_use_accepts_explicit_api_url() -> None:
    """PUBLIC_API_URL is also acceptable explicit configuration."""
    request = _make_request(headers={"origin": "https://attacker.com"})
    result = public_urls.resolve_public_api_url(
        None,
        "https://api.example.com",
        None,
        request=request,
        for_external_use=True,
    )
    assert result == "https://api.example.com"


def test_resolve_public_app_url_for_external_use_accepts_explicit_config() -> None:
    """App URL resolver also succeeds with explicit config."""
    request = _make_request(headers={"origin": "https://attacker.com"})
    result = public_urls.resolve_public_app_url(
        "https://app.example.com",
        None,
        None,
        request=request,
        for_external_use=True,
    )
    assert result == "https://app.example.com"


def test_resolve_public_api_url_default_path_still_uses_request_origin() -> None:
    """Sanity: the existing for_external_use=False path is unchanged —
    request-origin fallback works for self-resolution use cases (OGC
    catalog landing-page links, etc.)."""
    request = _make_request(headers={"origin": "https://catalog.example.com"})
    result = public_urls.resolve_public_api_url(None, None, None, request=request)
    assert result == "https://catalog.example.com"


@pytest.mark.anyio
async def test_get_public_api_url_propagates_for_external_use_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The async wrapper must thread for_external_use through to
    the resolver. Otherwise the OAuth router's protection is silently
    a no-op."""
    monkeypatch.setattr(public_urls.settings, "public_app_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_api_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_base_url", None, raising=False)
    loader = AsyncMock(return_value={})
    # _is_env_only() reads settings.env_only_config now.
    monkeypatch.setattr(public_urls.settings, "env_only_config", False, raising=False)
    monkeypatch.setattr(public_urls, "_load_public_url_overrides", loader)

    request = _make_request(headers={"origin": "https://attacker.com"})

    with pytest.raises(public_urls.PublicUrlNotConfiguredError):
        await public_urls.get_public_api_url(
            AsyncMock(), request=request, for_external_use=True
        )


@pytest.mark.parametrize(
    ("configured", "headers", "expected"),
    [
        # The shipped default on a remote install: the host the request reached.
        (
            "http://localhost:8080",
            {"host": "maps.example.com"},
            "https://maps.example.com",
        ),
        # A sub-path install keeps its path when only the host is replaced.
        (
            "http://localhost:8080/geolens",
            {"host": "maps.example.com"},
            "https://maps.example.com/geolens",
        ),
        # Local dev: the caller is on the same machine, so loopback is right.
        ("http://localhost:8080", {"host": "localhost:8080"}, "http://localhost:8080"),
        # Internal container hostnames aren't reachable from outside.
        ("http://localhost:8080", {"host": "api:8000"}, "http://localhost:8080"),
        (None, {"host": "api:8000"}, None),
        # Unset: a cross-origin consumer's Origin and Referer never win.
        (
            None,
            {
                "host": "maps.example.com",
                "origin": "https://consumer.example",
                "referer": "https://consumer.example/editor",
            },
            "https://maps.example.com",
        ),
        (
            "http://localhost:8080",
            {
                "host": "api:8000",
                "x-forwarded-host": "maps.example.com",
                "x-forwarded-proto": "https",
                "origin": "https://consumer.example",
            },
            "https://maps.example.com",
        ),
        # A real configured URL always wins, sub-path included.
        (
            "https://example.com/geolens",
            {"host": "other.example.com"},
            "https://example.com/geolens",
        ),
    ],
)
async def test_browser_reachable_app_url(
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    headers: dict[str, str],
    expected: str | None,
) -> None:
    monkeypatch.setattr(public_urls.settings, "env_only_config", True, raising=False)
    monkeypatch.setattr(
        public_urls.settings, "public_app_url", configured, raising=False
    )
    monkeypatch.setattr(public_urls.settings, "public_api_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "public_base_url", None, raising=False)
    monkeypatch.setattr(public_urls.settings, "cors_allowed_origins", "", raising=False)

    url = await public_urls.get_browser_reachable_app_url(
        AsyncMock(), request=_make_request(netloc="api:8000", headers=headers)
    )

    assert url == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_url", "app_url", "expected"),
    [
        # Loopback default: the reachable app origin replaces it, keeping /api.
        (
            "http://localhost:8080/api",
            "https://gis.example.org",
            "https://gis.example.org/api",
        ),
        # An API served at its root keeps no /api path.
        ("http://localhost:8000", "https://api.example.org", "https://api.example.org"),
        (
            "http://localhost:8080/gl/api",
            "https://gis.example.org/gl",
            "https://gis.example.org/gl/api",
        ),
        # A real configured API URL is never replaced.
        (
            "https://api.example.org/api",
            "https://gis.example.org",
            "https://api.example.org/api",
        ),
        # Nothing reachable to swap in: the configured value stands.
        ("http://localhost:8080/api", None, "http://localhost:8080/api"),
    ],
)
async def test_browser_reachable_api_url(monkeypatch, api_url, app_url, expected):
    async def _api(*_a, **_k):
        return api_url

    async def _app(*_a, **_k):
        return app_url

    monkeypatch.setattr(public_urls, "get_public_api_url", _api)
    monkeypatch.setattr(public_urls, "get_browser_reachable_app_url", _app)

    assert await public_urls.get_browser_reachable_api_url(AsyncMock()) == expected


_COMPOSE_DEFAULT = re.compile(r"^\$\{(\w+):-([^}]*)\}$")


def _compose_api_settings(compose_file: str, operator_env: dict[str, str]) -> dict:
    """The public URL settings the api container gets for an operator's .env."""
    compose = yaml.safe_load((repo_root(__file__) / compose_file).read_text())
    environment = compose["services"]["api"]["environment"]
    settings = {}
    for key in ("PUBLIC_APP_URL", "PUBLIC_API_URL", "PUBLIC_BASE_URL"):
        value = environment[key]
        if value is None:
            settings[key] = operator_env.get(key)
            continue
        match = _COMPOSE_DEFAULT.match(value)
        assert match, f"{key} has an unexpected form: {value}"
        settings[key] = operator_env.get(match[1]) or match[2]
    return settings


@pytest.mark.parametrize(
    "compose_file", ["docker-compose.yml", "docker-compose.prod.yml"]
)
@pytest.mark.parametrize(
    ("operator_env", "expected"),
    [
        ({}, "http://localhost:8080/api"),
        (
            {"PUBLIC_APP_URL": "https://maps.example.com"},
            "https://maps.example.com/api",
        ),
        (
            {"PUBLIC_APP_URL": "https://maps.example.com", "PUBLIC_API_URL": ""},
            "https://maps.example.com/api",
        ),
        (
            {
                "PUBLIC_APP_URL": "https://maps.example.com",
                "PUBLIC_API_URL": "https://api.example.com",
            },
            "https://api.example.com",
        ),
        (
            {"PUBLIC_API_URL": "https://api.example.com"},
            "https://api.example.com",
        ),
        (
            {"PUBLIC_BASE_URL": "https://legacy.example.com/api"},
            "https://legacy.example.com/api",
        ),
    ],
)
def test_compose_api_url_follows_the_app_url_unless_set(
    compose_file: str, operator_env: dict[str, str], expected: str
) -> None:
    """The shipped compose files give links the operator's own address."""
    env = _compose_api_settings(compose_file, operator_env)
    assert (
        public_urls.resolve_public_api_url(
            env["PUBLIC_APP_URL"], env["PUBLIC_API_URL"], env["PUBLIC_BASE_URL"]
        )
        == expected
    )
