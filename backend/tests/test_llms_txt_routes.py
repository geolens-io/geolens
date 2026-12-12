"""Every API path named to readers without JavaScript is a route that exists."""

import re

import pytest

from app.api.main import app
from tests.repo_paths import repo_root

FRONTEND = repo_root(__file__) / "frontend"
_PATH = re.compile(r"/api(/[\w{}/.-]*)")


def _shape(path: str) -> str:
    """``path`` with its parameters unnamed and no trailing slash."""
    return re.sub(r"\{[^}]*\}", "{}", path).rstrip("/")


def _page_text() -> str:
    html = (FRONTEND / "index.html").read_text()
    body = re.search(r'<div id="no-script">(.*?)</div>', html, re.S)
    assert body is not None, "the text for readers without JavaScript is gone"
    return body.group(1)


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ((FRONTEND / "public" / "llms.txt").read_text(), "/datasets/{id}"),
        (_page_text(), "/datasets/{id}"),
    ],
    ids=["llms.txt", "index.html"],
)
def test_each_named_api_path_is_a_route(text: str, named: str) -> None:
    routes = {_shape(path) for path in app.openapi()["paths"]}
    # The documentation and its schema are served outside the API routers.
    routes |= {_shape(app.openapi_url or "/openapi.json"), "/docs"}

    paths = {path.rstrip(".") for path in _PATH.findall(text)}

    assert named in paths
    assert {path for path in paths if _shape(path) not in routes} == set()


def test_the_page_text_links_llms_txt() -> None:
    assert 'href="/llms.txt"' in _page_text()


def test_a_script_reading_only_the_first_lines_finds_llms_txt() -> None:
    """30 lines of ``curl -i`` are the response headers and the page's start."""
    start = (FRONTEND / "index.html").read_text().splitlines()[:10]
    assert any('href="/llms.txt"' in line for line in start)
