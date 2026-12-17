"""A registered ``storage_provider_factory`` wraps or replaces the storage provider."""

from __future__ import annotations

import functools

import pytest
from fastapi import FastAPI

from app.core.edition import EditionInfo
from app.platform.extensions import _extensions
from app.platform.storage import provider as provider_module
from app.platform.storage.provider import StorageProvider
from app.platform.storage.local import LocalStorageProvider

pytestmark = pytest.mark.usefixtures("_clean_registry")


@pytest.fixture(autouse=True)
def _local_provider(monkeypatch, tmp_path):
    from app.core.config import settings

    monkeypatch.setattr(settings, "storage_provider", "local")
    monkeypatch.setattr(settings, "upload_staging_dir", str(tmp_path))
    monkeypatch.setattr(provider_module, "_storage", None)


class _Wrapper:
    """Wraps a provider, counts ``exists`` calls and forwards the rest."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[str] = []

    async def exists(self, key: str) -> bool:
        self.calls.append("exists")
        return await self.inner.exists(key)


for _name in dir(StorageProvider):
    if not _name.startswith("_") and not hasattr(_Wrapper, _name):
        setattr(
            _Wrapper,
            _name,
            lambda self, *a, _n=_name, **kw: getattr(self.inner, _n)(*a, **kw),
        )


def test_no_factory_keeps_the_configured_provider() -> None:
    provider_module.init_storage()

    assert type(provider_module.get_storage()) is LocalStorageProvider


def test_factory_result_becomes_the_provider() -> None:
    seen: list[object] = []

    def factory(built):
        seen.append(built)
        return _Wrapper(built)

    _extensions["storage_provider_factory"] = factory
    provider_module.init_storage()

    storage = provider_module.get_storage()
    assert isinstance(storage, _Wrapper)
    assert storage.inner is seen[0]
    assert type(seen[0]) is LocalStorageProvider


def test_factory_may_return_the_same_provider() -> None:
    _extensions["storage_provider_factory"] = lambda built: built
    provider_module.init_storage()

    assert type(provider_module.get_storage()) is LocalStorageProvider


def test_factory_that_raises_stops_startup() -> None:
    def factory(built):
        raise ValueError("no credentials")

    _extensions["storage_provider_factory"] = factory

    with pytest.raises(
        RuntimeError, match="factory .* failed with ValueError"
    ) as excinfo:
        provider_module.init_storage()
    assert isinstance(excinfo.value.__cause__, ValueError)
    assert provider_module._storage is None


def test_error_does_not_echo_exception_text() -> None:
    def factory(built):
        raise ValueError("postgres://user:SENTINEL@host/db")

    _extensions["storage_provider_factory"] = factory

    with pytest.raises(RuntimeError) as excinfo:
        provider_module.init_storage()
    assert "SENTINEL" not in str(excinfo.value)


def test_factory_returning_a_class_stops_startup() -> None:
    _extensions["storage_provider_factory"] = lambda built: type(built)

    with pytest.raises(RuntimeError, match="not a StorageProvider"):
        provider_module.init_storage()
    assert provider_module._storage is None


def test_error_does_not_echo_factory_arguments() -> None:
    def build(built, *, secret):
        raise ValueError("boom")

    _extensions["storage_provider_factory"] = functools.partial(
        build, secret="SENTINEL"
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider_module.init_storage()
    assert "SENTINEL" not in str(excinfo.value)


def test_factory_returning_a_non_provider_stops_startup() -> None:
    _extensions["storage_provider_factory"] = lambda built: object()

    with pytest.raises(RuntimeError, match="not a StorageProvider"):
        provider_module.init_storage()
    assert provider_module._storage is None


@pytest.fixture
def _stubbed_bootstrap(monkeypatch):
    """Stub everything in bootstrap() except extension lookup and init_storage."""

    async def _noop(*args, **kwargs):
        return None

    base = "app.platform.extensions.bootstrap."
    monkeypatch.setattr(base + "load_extensions", lambda: None)
    monkeypatch.setattr(base + "check_enterprise_overlay_requested", lambda _: None)
    monkeypatch.setattr(base + "check_tenancy_mode_supported", lambda _: None)
    monkeypatch.setattr(base + "init_edition", lambda _: None)
    monkeypatch.setattr(
        base + "get_edition",
        lambda: EditionInfo(edition="community", features=frozenset()),
    )
    monkeypatch.setattr(base + "init_cache", lambda **_: None)
    monkeypatch.setattr(base + "init_tile_cache", lambda **_: None)
    monkeypatch.setattr(base + "shared_cache_prefix", _noop)
    monkeypatch.setattr("app.core.db.rls.apply_tenancy_rls_from_engine", _noop)


@pytest.mark.anyio
@pytest.mark.parametrize("api_mode", [True, False], ids=["api", "worker"])
async def test_bootstrap_installs_the_factory_provider(
    _stubbed_bootstrap, api_mode: bool
) -> None:
    from app.platform.extensions.bootstrap import bootstrap

    _extensions["storage_provider_factory"] = _Wrapper
    await bootstrap(app=FastAPI() if api_mode else None)

    storage = provider_module.get_storage()
    assert isinstance(storage, _Wrapper)
    await storage.exists("anything")
    assert storage.calls == ["exists"]


@pytest.mark.anyio
async def test_bootstrap_loads_extensions_before_storage(
    _stubbed_bootstrap, monkeypatch
) -> None:
    from app.platform.extensions.bootstrap import bootstrap

    order: list[str] = []
    base = "app.platform.extensions.bootstrap."
    monkeypatch.setattr(base + "load_extensions", lambda: order.append("load"))
    monkeypatch.setattr(base + "init_storage", lambda: order.append("storage"))
    await bootstrap(app=None)

    assert order == ["load", "storage"]


class _Stop(Exception):
    pass


@pytest.mark.anyio
@pytest.mark.parametrize(
    "module_name",
    ["scripts.reconcile_quicklook_uris", "scripts.generate_vector_quicklooks"],
)
async def test_maintenance_scripts_load_extensions_before_storage(
    monkeypatch, module_name: str
) -> None:
    import importlib

    module = importlib.import_module(module_name)
    order: list[str] = []

    def _init():
        order.append("storage")
        raise _Stop

    monkeypatch.setattr(
        "app.platform.extensions.load_extensions", lambda: order.append("load")
    )
    monkeypatch.setattr("app.platform.storage.init_storage", _init)

    with pytest.raises(_Stop):
        await module.main()
    assert order == ["load", "storage"]


def test_clear_unstamped_images_loads_extensions_before_storage(monkeypatch) -> None:
    from app.modules.catalog.maps import clear_unstamped_images as sweep

    order: list[str] = []

    def _init():
        order.append("storage")
        raise _Stop

    monkeypatch.setattr(sweep, "load_extensions", lambda: order.append("load"))
    monkeypatch.setattr(sweep, "init_storage", _init)

    with pytest.raises(_Stop):
        sweep.main([])
    assert order == ["load", "storage"]
