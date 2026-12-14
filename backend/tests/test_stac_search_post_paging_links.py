"""A STAC POST search whose GET link would be too long pages with POST links; long links stay out of the Link header."""

import uuid
from urllib.parse import urlparse

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.standards.ogc.utils import _LINK_HEADER_MAX_LINK_BYTES, link_header_value
from app.standards.stac.router import _STAC_GET_LINK_MAX_CHARS, _build_search_links

from tests.factories import get_user_id


async def _create_public_raster(
    session: AsyncSession, *, created_by: uuid.UUID, name: str
) -> Dataset:
    record = Record(
        title=name,
        summary=f"STAC POST paging test: {name}",
        visibility="public",
        record_status="published",
        record_type="raster_dataset",
        created_by=created_by,
    )
    session.add(record)
    await session.flush()
    dataset = Dataset(
        record_id=record.id,
        table_name=f"ds_{uuid.uuid4().hex[:12]}",
        srid=4326,
        source_format="geotiff",
        source_filename="test.tif",
    )
    session.add(dataset)
    await session.commit()
    await session.refresh(dataset)
    return dataset


def _link(body: dict, rel: str) -> dict | None:
    return next((link for link in body["links"] if link["rel"] == rel), None)


def _path(href: str) -> str:
    parsed = urlparse(href)
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


async def _two_rasters(session: AsyncSession) -> list[str]:
    admin_id = await get_user_id(session, "admin")
    prefix = f"stac-post-paging-{uuid.uuid4().hex[:8]}"
    return [
        str(
            (
                await _create_public_raster(
                    session, created_by=admin_id, name=f"{prefix}-{i}"
                )
            ).id
        )
        for i in range(2)
    ]


@pytest.mark.anyio
async def test_post_search_with_1000_ids_pages_by_body(
    client: AsyncClient, test_db_session: AsyncSession
):
    real_ids = await _two_rasters(test_db_session)
    ids = [str(uuid.uuid4()) for _ in range(998)] + real_ids

    first = await client.post("/stac/search", json={"ids": ids, "limit": 1})

    assert first.status_code == 200, first.text
    link_header = first.headers.get("link", "")
    assert len(link_header.encode()) <= _LINK_HEADER_MAX_LINK_BYTES
    assert 'rel="next"' not in link_header
    page_one = first.json()
    assert page_one["numberMatched"] == 2
    next_link = _link(page_one, "next")
    assert next_link is not None
    assert next_link["method"] == "POST"
    assert urlparse(next_link["href"]).path.endswith("/stac/search")
    assert urlparse(next_link["href"]).query == ""
    assert next_link["body"] == {"ids": ids, "limit": 1, "offset": 1}
    assert "merge" not in next_link

    second = await client.post(_path(next_link["href"]), json=next_link["body"])

    assert second.status_code == 200, second.text
    page_two = second.json()
    seen = [page_one["features"][0]["id"], page_two["features"][0]["id"]]
    assert sorted(seen) == sorted(real_ids)
    assert _link(page_two, "next") is None
    prev_link = _link(page_two, "prev")
    assert prev_link is not None
    assert prev_link["method"] == "POST"
    assert prev_link["body"] == {"ids": ids, "limit": 1, "offset": 0}


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_short_search_next_link_keeps_query_parameters(
    client: AsyncClient, test_db_session: AsyncSession, method: str
):
    real_ids = await _two_rasters(test_db_session)
    ids_param = ",".join(real_ids)

    if method == "GET":
        resp = await client.get("/stac/search", params={"ids": ids_param, "limit": 1})
    else:
        resp = await client.post("/stac/search", json={"ids": real_ids, "limit": 1})

    assert resp.status_code == 200, resp.text
    next_link = _link(resp.json(), "next")
    assert next_link is not None
    assert "method" not in next_link
    assert "body" not in next_link
    assert next_link["href"].endswith(
        f"/stac/search?offset=1&limit=1&ids={ids_param.replace(',', '%2C')}"
    )
    assert 'rel="next"' in resp.headers["link"]


def test_link_header_leaves_out_post_and_oversized_links():
    short = {"href": "https://api.example/search?offset=1", "rel": "next"}
    long_get = {
        "href": "https://api.example/search?ids=" + "a" * _LINK_HEADER_MAX_LINK_BYTES,
        "rel": "self",
    }
    post = {
        "href": "https://api.example/search",
        "rel": "prev",
        "method": "POST",
        "body": {"offset": 0},
    }

    assert link_header_value([short, long_get, post]) == (
        '<https://api.example/search?offset=1>; rel="next"'
    )


def test_post_search_link_switches_to_post_past_the_get_length_bound():
    def next_link(ids: list[str], *, post: bool):
        links = _build_search_links(
            "https://api.example/stac",
            matched=10,
            offset=0,
            limit=1,
            ids=ids,
            post=post,
        )
        return next(link for link in links if link.rel == "next")

    ids: list[str] = []
    for _ in range(500):
        if len(next_link([*ids, "x" * 30], post=False).href) > _STAC_GET_LINK_MAX_CHARS:
            break
        ids.append("x" * 30)
    else:
        pytest.fail("a GET search's next link never passed the length bound")
    # Pad the last id so the GET href lands exactly on the bound.
    ids[-1] += "x" * (_STAC_GET_LINK_MAX_CHARS - len(next_link(ids, post=False).href))
    over_ids = [*ids[:-1], ids[-1] + "x"]
    at_bound = next_link(ids, post=True)
    over_bound = next_link(over_ids, post=True)

    assert len(at_bound.href) == _STAC_GET_LINK_MAX_CHARS
    assert at_bound == next_link(ids, post=False)
    assert next_link(over_ids, post=False).method is None
    assert over_bound.method == "POST"
    assert over_bound.href == "https://api.example/stac/search"
    assert over_bound.body == {"ids": over_ids, "limit": 1, "offset": 1}


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["empty", "comma"])
async def test_post_search_self_keeps_indivisible_ids(
    client: AsyncClient, test_db_session: AsyncSession, case: str
):
    visible, _ = await _two_rasters(test_db_session)
    ids = [""] if case == "empty" else [f"bad,{visible}"]
    request = {"ids": ids, "limit": 7}
    response = await client.post("/stac/search", json=request)
    assert response.status_code == 200
    assert response.json()["features"] == []
    link = _link(response.json(), "self")
    replay = await client.request(
        link.get("method", "GET"), _path(link["href"]), json=link.get("body")
    )
    assert replay.status_code == 200
    assert replay.json()["features"] == []
    assert link["method"] == "POST"
    assert link["body"] == {**request, "offset": 0}
