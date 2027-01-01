"""Overlay paths and schemas stay out of the SDK until lifespan includes the routers."""

from __future__ import annotations

from importlib.metadata import entry_points
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import APIRouter


@pytest.fixture(autouse=True)
def _clean_extension_registry(monkeypatch):
    """Keep installed providers and the shared app isolated between cases."""
    import app.platform.extensions as extensions
    from app.api.main import app

    monkeypatch.setattr(extensions, "_extensions", {})
    monkeypatch.setattr(extensions, "_loaded", False)
    monkeypatch.setattr(extensions, "_routers", [])
    monkeypatch.setattr(extensions, "_slot_owners", {})
    monkeypatch.setattr(app, "openapi_schema", None)
    with patch.object(extensions, "entry_points", return_value=[]):
        yield


_SENTINEL_PATH = "/__dummy_overlay__/ping"
_SENTINEL_SCHEMA = "DummyOverlayPing"
_SENTINEL_OPERATION_ID = "dummy_overlay_ping"


def _get_spec_without_lifespan() -> dict:
    """Mirror ``dump_openapi._load_spec()``: call ``app.openapi()`` with no lifespan.

    This is the exact same call that produces the public ``@geolens/sdk``.  The
    lifespan is never entered, so any router registered inside the lifespan is absent.
    """
    from app.api.main import app

    # Clear the cache so FastAPI regenerates from the current route set.
    app.openapi_schema = None
    return app.openapi()


def _spec_with_registered_routers(*expected_paths: str, discovered=None) -> dict:
    """Only explicit router inclusion may expose an overlay in OpenAPI."""
    import app.platform.extensions as extensions
    from app.api.main import app

    # Isolate the app even if a loader mistakenly mounts its own router.
    router = APIRouter(routes=list(app.routes), dependency_overrides_provider=app)
    with patch.object(app, "router", router), patch.object(app, "openapi_schema", None):
        if discovered is not None:
            with patch.object(extensions, "entry_points", return_value=discovered):
                extensions.load_extensions()

        before = _get_spec_without_lifespan()
        for path in expected_paths:
            assert not _path_present(before, path), f"{path} mounted before inclusion"

        for extension_router in extensions.get_extension_routers():
            app.include_router(extension_router)
        app.openapi_schema = None
        return app.openapi()


def _test_entry_point(name, loader, priority):
    from app.platform.extensions.version import EXTENSION_API_VERSION

    loader.EXTENSION_API_VERSION = EXTENSION_API_VERSION
    loader.EXTENSION_LOAD_PRIORITY = priority
    return SimpleNamespace(name=name, load=lambda: loader)


def _path_present(spec: dict, path: str) -> bool:
    return path in spec.get("paths", {})


def _schema_present(spec: dict, schema_name: str) -> bool:
    return schema_name in spec.get("components", {}).get("schemas", {})


# ---------------------------------------------------------------------------
# Sentinel tests
# ---------------------------------------------------------------------------


class TestOpenAPIOverlayBoundary:
    """Sentinel route+schema is ABSENT without lifespan, PRESENT after include."""

    def test_sentinel_absent_without_lifespan(self):
        """ABSENT: the dummy overlay's route and schema do NOT appear in app.openapi().

        This mirrors ``dump_openapi._load_spec()``: we call ``app.openapi()`` WITHOUT
        entering the FastAPI lifespan.  Overlay routers are only included INSIDE the
        lifespan (via ``bootstrap(app=app)``), so the sentinel path and schema must be
        absent from the spec that becomes the public SDK.

        If this test fails, it means an overlay router was included at import time —
        the open-core SDK boundary has been breached.
        """
        from app.platform.extensions import load_extensions

        # Load extensions so the dummy overlay would register (via entry points) IF any
        # were present — but _clean_extension_registry patches entry_points to empty,
        # so the registry stays clean.  This mirrors the dump_openapi scenario where the
        # overlay package might be installed but is ONLY loaded in the lifespan.
        load_extensions()

        spec = _get_spec_without_lifespan()

        assert not _path_present(spec, _SENTINEL_PATH), (
            f"BREACH: sentinel path '{_SENTINEL_PATH}' appeared in the no-lifespan spec. "
            "An overlay router was included at import time — the open-core boundary is broken. "
            "References: OCG-01, T-1206-07"
        )
        assert not _schema_present(spec, _SENTINEL_SCHEMA), (
            f"BREACH: sentinel schema '{_SENTINEL_SCHEMA}' appeared in the no-lifespan spec. "
            "The DummyOverlayPing model leaked into the public openapi.json. "
            "References: OCG-01, T-1206-07"
        )

    def test_sentinel_present_after_lifespan_include(self):
        """The dummy overlay supplies a path, response schema and operation ID."""
        import app.platform.extensions as ext_mod
        from tests.fixtures.dummy_overlay import install, uninstall

        saved = install(ext_mod._extensions)
        ext_mod._routers.extend(ext_mod._extensions.pop("_routers", []))

        try:
            spec = _spec_with_registered_routers(_SENTINEL_PATH)

            assert _path_present(spec, _SENTINEL_PATH), (
                f"Sentinel path '{_SENTINEL_PATH}' was NOT found in the spec after "
                "include_router — the dummy overlay router was not registered correctly. "
                "References: OCG-01"
            )
            assert _schema_present(spec, _SENTINEL_SCHEMA), (
                f"Sentinel schema '{_SENTINEL_SCHEMA}' was NOT found in the spec after "
                "include_router — the Pydantic model did not appear in components/schemas. "
                "References: OCG-01"
            )

            # Also assert the operation_id is present in the path's operations.
            path_item = spec["paths"][_SENTINEL_PATH]
            operation_ids = [
                op.get("operationId", "")
                for op in path_item.values()
                if isinstance(op, dict)
            ]
            assert _SENTINEL_OPERATION_ID in operation_ids, (
                f"operationId '{_SENTINEL_OPERATION_ID}' not found in the sentinel path item. "
                f"Found: {operation_ids}"
            )

        finally:
            ext_mod._routers.clear()
            uninstall(ext_mod._extensions, saved)

    def test_overlay_reads_prior_providers_during_discovery(self):
        """A dependent loader must see earlier registrations through Core accessors."""
        from app.platform.extensions import (
            get_identity_extension,
            get_permission_extension,
        )
        from tests.fixtures.dummy_overlay import register_extensions

        permission, identity = object(), object()

        def foundation(registry):
            registry.update(permission=permission, identity=identity)

        def dependent(registry):
            if (
                get_permission_extension() is permission
                and get_identity_extension() is identity
            ):
                register_extensions(registry)

        spec = _spec_with_registered_routers(
            _SENTINEL_PATH,
            discovered=[
                _test_entry_point("dependent", dependent, 20),
                _test_entry_point("foundation", foundation, 10),
            ],
        )
        assert _path_present(spec, _SENTINEL_PATH)
        assert _schema_present(spec, _SENTINEL_SCHEMA)

        public = _get_spec_without_lifespan()
        assert not _path_present(public, _SENTINEL_PATH)
        assert not _schema_present(public, _SENTINEL_SCHEMA)


# ---------------------------------------------------------------------------
# Extension: cloud control-plane + signup paths must be absent / present
# ---------------------------------------------------------------------------


_CLOUD_CONTROL_PLANE_PATH = "/cloud/control-plane/tenants"
_CLOUD_SIGNUP_PATH = "/cloud/signup/register/"


class TestCloudOpenAPIBoundary:
    """Only the runtime schema includes the Cloud routers."""

    def test_cloud_routes_absent_without_lifespan(self):
        """ABSENT: cloud control-plane and signup paths must NOT appear without lifespan.

        Mirrors dump_openapi._load_spec(): we call app.openapi() WITHOUT entering
        the lifespan. Cloud routers are only included INSIDE the lifespan via
        load_extensions() → bootstrap(app=app). They must be absent here.

        If this test fails, a cloud router was included at import time — the
        open-core SDK boundary has been breached.
        """
        from app.platform.extensions import load_extensions

        # _clean_extension_registry patches entry_points to empty so no installed
        # cloud/enterprise overlay pollutes the registry. This mirrors dump_openapi.
        load_extensions()

        spec = _get_spec_without_lifespan()

        assert not _path_present(spec, _CLOUD_CONTROL_PLANE_PATH), (
            f"BREACH: cloud control-plane path '{_CLOUD_CONTROL_PLANE_PATH}' "
            f"appeared in the no-lifespan spec. A cloud router was included at "
            f"import time — the open-core boundary is broken. "
            f"References: OCG-01, T-1211-18"
        )
        assert not _path_present(spec, _CLOUD_SIGNUP_PATH), (
            f"BREACH: cloud signup path '{_CLOUD_SIGNUP_PATH}' "
            f"appeared in the no-lifespan spec. A cloud router was included at "
            f"import time — the open-core boundary is broken. "
            f"References: OCG-01, T-1211-18"
        )

        # Also assert: no path under /cloud/... at all
        cloud_paths = [p for p in spec.get("paths", {}) if p.startswith("/cloud")]
        assert not cloud_paths, (
            f"Cloud paths appeared in no-lifespan spec: {cloud_paths}. "
            f"Cloud routers must stay out of the public @geolens/sdk (OCG-01)."
        )

    def test_cloud_routes_present_after_lifespan_include(self):
        """Discover both installed providers through the normal registry loader."""
        providers = {"geolens_enterprise", "geolens_cloud"}
        discovered = [
            ep
            for ep in entry_points(group="geolens.extensions")
            if ep.module.split(".")[0] in providers
        ]
        installed = {ep.module.split(".")[0] for ep in discovered}
        if "geolens_cloud" not in installed and find_spec("geolens_cloud") is None:
            pytest.skip("Cloud is not installed")
        assert installed == providers, (
            f"Missing extension entry points: {providers - installed}"
        )

        spec = _spec_with_registered_routers(
            _CLOUD_CONTROL_PLANE_PATH, _CLOUD_SIGNUP_PATH, discovered=discovered
        )

        assert _path_present(spec, _CLOUD_CONTROL_PLANE_PATH)
        assert _path_present(spec, _CLOUD_SIGNUP_PATH)
