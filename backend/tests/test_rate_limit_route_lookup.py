"""The global rate limit resolves a request to its endpoint from routes flattened once per app."""

from __future__ import annotations

import gc
import weakref

import pytest
from fastapi import APIRouter, FastAPI

from app.api.middleware import rate_limit
from app.api.middleware.rate_limit import find_route_handler


def _item(item_id: int) -> None: ...


def _exact() -> None: ...


def _mounted() -> None: ...


def _app() -> FastAPI:
    app = FastAPI()
    inner = APIRouter(prefix="/inner")
    inner.add_api_route("/items/{item_id}", _item, methods=["GET"])
    inner.add_api_route("/exact", _exact, methods=["POST"])
    app.include_router(inner)
    sub = FastAPI()
    sub.add_api_route("/s", _mounted, methods=["GET"])
    app.mount("/sub", sub)
    return app


def _scope(method: str, path: str) -> dict:
    return {"type": "http", "method": method, "path": path, "root_path": ""}


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/inner/exact", _exact),
        ("GET", "/inner/items/42", _item),
        ("GET", "/inner/exact", None),
        ("GET", "/sub/s", None),
        ("GET", "/nowhere", None),
    ],
)
def test_lookup_result_matches_the_routes(method, path, expected) -> None:
    app = _app()

    assert find_route_handler(app, _scope(method, path)) is expected
    assert find_route_handler(app, _scope(method, path)) is expected


def test_routes_are_flattened_once_per_app(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real = rate_limit.iter_route_contexts

    def counting(routes):
        nonlocal calls
        calls += 1
        return real(routes)

    monkeypatch.setattr(rate_limit, "iter_route_contexts", counting)
    first, second = _app(), _app()

    for _ in range(50):
        assert find_route_handler(first, _scope("GET", "/inner/items/1")) is _item
        assert find_route_handler(first, _scope("GET", "/nowhere")) is None
    assert calls == 1

    assert find_route_handler(second, _scope("POST", "/inner/exact")) is _exact
    assert calls == 2


def test_a_router_included_after_the_first_lookup_is_found() -> None:
    app = _app()
    assert find_route_handler(app, _scope("GET", "/late/x")) is None

    late = APIRouter(prefix="/late")
    late.add_api_route("/x", _exact, methods=["GET"])
    app.include_router(late)

    assert find_route_handler(app, _scope("GET", "/late/x")) is _exact


def test_a_looked_up_app_can_still_be_collected() -> None:
    app = _app()
    assert find_route_handler(app, _scope("GET", "/inner/items/1")) is _item
    ref = weakref.ref(app)

    del app
    gc.collect()

    assert ref() is None
