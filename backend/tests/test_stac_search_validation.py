"""STAC /search GET intersects max_length=10000 cap.

Pins the audit finding that the GET /api/stac/search?intersects= parameter
had no length cap, allowing multi-megabyte GeoJSON payloads to force JSON
parse + ST_GeomFromGeoJSON evaluation before any DB index could short-circuit.

Fix: Query(None, max_length=10000, ...) on the intersects parameter in the
GET handler. The POST handler is NOT affected — StacSearchBody.intersects:
dict is bounded by the application-wide RequestBodyLimitMiddleware
(default 500 MB) and the nginx proxy (client_max_body_size 500m), NOT by
a 1MB uvicorn limit (uvicorn has no built-in body size cap).
"""

import json

import pytest
from httpx import AsyncClient

from tests.factories import create_raster_dataset, get_user_id

# ---------------------------------------------------------------------------
# Helper: build a synthetic GeoJSON polygon string of a target byte count
# ---------------------------------------------------------------------------


def _build_polygon_string(target_len: int) -> str:
    """Build a GeoJSON Polygon string reaching approximately target_len bytes.

    Coordinates are simple lon/lat floats. The JSON is valid GeoJSON but the
    polygon is degenerate (collinear points). This is intentional: the test
    asserts the *route-level* length validation, not PostGIS validity.
    """
    # A single 2-decimal point like [1.23,4.56] is ~10 bytes including the comma.
    # Build up pairs until we overshoot then trim.
    header = '{"type":"Polygon","coordinates":[['
    footer = "]]}"
    # Reserve space for header and footer
    remaining = target_len - len(header) - len(footer) - 10  # 10 bytes slack
    coord_chunk = "[1.23,4.56],"
    pairs: list[str] = []
    total = 0
    while total + len(coord_chunk) < remaining:
        pairs.append("[1.23,4.56]")
        total += len(coord_chunk)
    # Close the ring — must repeat the first point
    if not pairs:
        pairs = ["[0.0,0.0]", "[1.0,0.0]", "[1.0,1.0]", "[0.0,1.0]", "[0.0,0.0]"]
    else:
        pairs.append(pairs[0])  # close ring
    body = header + ",".join(pairs) + footer
    return body


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestSecFu05StacIntersectsMaxLength:
    async def test_sec_fu_05_over_limit_returns_problem_400(self, client: AsyncClient):
        """A 10001-char value is rejected as an OGC Problem Detail 400."""
        long_str = "x" * 10001
        resp = await client.get(
            "/stac/search",
            params={"intersects": long_str},
        )
        assert resp.status_code == 400, (
            f"Expected 400 for 10001-char intersects, got {resp.status_code}: {resp.text}"
        )
        assert resp.headers["content-type"].startswith("application/problem+json")
        body = resp.json()
        detail = str(body)
        assert "intersects" in detail or "max_length" in detail, (
            f"400 body did not mention 'intersects' or 'max_length': {body}"
        )

    async def test_sec_fu_05_just_under_limit_passes_length_validation(
        self, client: AsyncClient
    ):
        """Exactly 10000 chars passes the cap and reaches JSON parsing.

        The request is intentionally not JSON, so the route returns its own 400;
        the detail must be the JSON parse error rather than query validation.
        """
        exactly_10000 = "x" * 10000
        resp = await client.get(
            "/stac/search",
            params={"intersects": exactly_10000},
        )
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/problem+json")
        assert "invalid intersects geometry" in resp.json()["detail"].lower()

    async def test_sec_fu_05_valid_short_intersects_not_length_rejected(
        self, client: AsyncClient
    ):
        """A 9000-char GeoJSON polygon string must not be rejected by max_length."""
        poly_9k = _build_polygon_string(9000)
        # Verify our builder produced something plausible
        assert len(poly_9k) < 10000, (
            f"Builder produced {len(poly_9k)} chars, expected < 10000"
        )
        resp = await client.get(
            "/stac/search",
            params={"intersects": poly_9k},
        )
        if resp.status_code == 400:
            assert "at most 10000" not in resp.json()["detail"].lower()

    async def test_sec_fu_05_post_body_is_capped(self, client: AsyncClient):
        """POST /stac/search body.intersects dict IS now capped.

        An earlier cap covered only the GET `intersects` query param
        (max_length=10000); the POST body dict bypassed any bound and reached
        the same anonymous ST_GeomFromGeoJSON predicate (a multi-megabyte
        GeoJSON DoS amplifier). A matching serialized-size cap on
        StacSearchBody.intersects now makes an oversized body return 400
        before any spatial query runs. This
        test previously asserted the body was *unaffected* — that was the bug.
        """
        # Build a large polygon dict whose JSON representation exceeds 10000 chars
        coords = [[i * 0.01, j * 0.01] for i in range(50) for j in range(50)]
        # Close the ring
        coords.append(coords[0])
        intersects_dict = {
            "type": "Polygon",
            "coordinates": [coords],
        }
        serialized = json.dumps(intersects_dict)
        assert len(serialized) > 10000, (
            f"Test setup error: polygon JSON is only {len(serialized)} chars, need > 10000"
        )
        resp = await client.post(
            "/stac/search",
            json={"intersects": intersects_dict},
        )
        # The body cap rejects the oversized GeoJSON before PostGIS.
        assert resp.status_code == 400, (
            f"POST with oversized intersects dict must be capped (400), "
            f"got {resp.status_code}: {resp.text}"
        )
        assert resp.headers["content-type"].startswith("application/problem+json")


@pytest.mark.anyio
class TestStacSearchBodyBounds:
    """POST /stac/search body.limit/offset carry Pydantic ge/le."""

    async def test_post_search_limit_above_max_clamped(self, client: AsyncClient):
        """limit above the 200 ceiling is clamped, not rejected.

        The STAC Item Search spec (enforced by stac-api-validator) requires
        over-limit values to fall back to the server maximum.
        """
        resp = await client.post("/stac/search", json={"limit": 100000})
        assert resp.status_code == 200, resp.text
        assert resp.json()["context"]["limit"] == 200

    async def test_post_search_negative_offset_rejected(self, client: AsyncClient):
        """offset=-1 must be rejected with 400 (not silently clamped)."""
        resp = await client.post("/stac/search", json={"offset": -1})
        assert resp.status_code == 400, resp.text
        assert resp.headers["content-type"].startswith("application/problem+json")

    async def test_post_search_zero_limit_rejected(self, client: AsyncClient):
        """limit=0 must be rejected with 400 (ge=1)."""
        resp = await client.post("/stac/search", json={"limit": 0})
        assert resp.status_code == 400, resp.text
        assert resp.headers["content-type"].startswith("application/problem+json")

    async def test_post_search_limit_within_bounds_accepted(self, client: AsyncClient):
        """limit=200 (at the le=200 ceiling) must pass schema validation."""
        resp = await client.post("/stac/search", json={"limit": 200, "offset": 0})
        assert resp.status_code == 200, resp.text


@pytest.mark.anyio
class TestStacSearchListCounts:
    """ids and collections accept at most 1000 values on GET and POST."""

    @pytest.mark.parametrize("param", ["ids", "collections"])
    async def test_get_over_limit_rejected(self, client: AsyncClient, param: str):
        values = ",".join(f"00000000-0000-0000-0000-{i:012d}" for i in range(1001))
        resp = await client.get("/stac/search", params={param: values})
        assert resp.status_code == 400, resp.text
        assert resp.headers["content-type"].startswith("application/problem+json")
        assert param in resp.json()["detail"]

    @pytest.mark.parametrize("param", ["ids", "collections"])
    async def test_get_trailing_comma_does_not_count(
        self, client: AsyncClient, param: str
    ):
        values = ",".join(f"00000000-0000-0000-0000-{i:012d}" for i in range(1000))
        resp = await client.get("/stac/search", params={param: values + ","})
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize("param", ["ids", "collections"])
    async def test_post_over_limit_rejected(self, client: AsyncClient, param: str):
        values = [f"00000000-0000-0000-0000-{i:012d}" for i in range(1001)]
        resp = await client.post("/stac/search", json={param: values})
        assert resp.status_code == 400, resp.text
        assert resp.headers["content-type"].startswith("application/problem+json")

    @pytest.mark.parametrize("param", ["ids", "collections"])
    async def test_at_limit_accepted(self, client: AsyncClient, param: str):
        values = [f"00000000-0000-0000-0000-{i:012d}" for i in range(1000)]
        get = await client.get("/stac/search", params={param: ",".join(values)})
        assert get.status_code == 200, get.text
        post = await client.post("/stac/search", json={param: values})
        assert post.status_code == 200, post.text


@pytest.mark.anyio
class TestStacSearchEmptyIntersects:
    """A present but empty ``intersects`` is refused, not read as no filter."""

    BBOX = [-74.1, 40.7, -73.9, 40.8]

    async def test_post_empty_object_is_400(self, client: AsyncClient):
        """POST ``{"intersects": {}}`` answers 400, not an unfiltered 200."""
        resp = await client.post("/stac/search", json={"intersects": {}})
        assert resp.status_code == 400, resp.text
        assert "invalid intersects geometry" in resp.json()["detail"].lower()

    @pytest.mark.parametrize("value", [[], ""])
    async def test_post_non_object_is_rejected(self, client: AsyncClient, value):
        """POST ``[]`` and ``""`` answer 400."""
        resp = await client.post("/stac/search", json={"intersects": value})
        assert resp.status_code == 400, resp.text

    async def test_post_empty_object_with_bbox_is_400(self, client: AsyncClient):
        """The bbox/intersects pair is refused when intersects is ``{}``."""
        resp = await client.post(
            "/stac/search", json={"intersects": {}, "bbox": self.BBOX}
        )
        assert resp.status_code == 400, resp.text
        assert "only one of bbox and intersects" in resp.json()["detail"].lower()

    async def test_post_null_and_absent_mean_no_filter(self, client: AsyncClient):
        """JSON ``null`` and an absent key both answer 200."""
        assert (
            await client.post("/stac/search", json={"intersects": None})
        ).status_code == 200
        assert (await client.post("/stac/search", json={})).status_code == 200

    async def test_get_empty_value_is_400(self, client: AsyncClient):
        """GET ``intersects=`` answers 400; omitting it answers 200."""
        resp = await client.get("/stac/search", params={"intersects": ""})
        assert resp.status_code == 400, resp.text
        assert (await client.get("/stac/search")).status_code == 200

    async def test_unparseable_ids_do_not_mask_empty_intersects(
        self, client: AsyncClient
    ):
        """Ids that match nothing still validate intersects first."""
        post = await client.post(
            "/stac/search", json={"ids": ["scene-1"], "intersects": {}}
        )
        assert post.status_code == 400, post.text
        get = await client.get(
            "/stac/search", params={"ids": "scene-1", "intersects": ""}
        )
        assert get.status_code == 400, get.text

    async def test_ids_only_search_with_no_matching_ids_is_empty_200(
        self, client: AsyncClient
    ):
        """An ids-only search that matches nothing keeps its empty 200."""
        resp = await client.get("/stac/search", params={"ids": "scene-1"})
        assert resp.status_code == 200
        assert resp.json()["features"] == []

    async def test_empty_bbox_with_intersects_is_400(self, client: AsyncClient):
        """A valid point plus an empty bbox is a both-specified 400."""
        point = {"type": "Point", "coordinates": [0, 0]}
        post = await client.post("/stac/search", json={"intersects": point, "bbox": []})
        assert post.status_code == 400, post.text
        assert "only one of bbox and intersects" in post.json()["detail"].lower()
        get = await client.get(
            "/stac/search",
            params={"intersects": json.dumps(point), "bbox": ""},
        )
        assert get.status_code == 400, get.text
        assert "only one of bbox and intersects" in get.json()["detail"].lower()

    async def test_empty_bbox_alone_is_400(self, client: AsyncClient):
        """An empty bbox is refused rather than read as no filter."""
        post = await client.post("/stac/search", json={"bbox": []})
        assert post.status_code == 400, post.text
        get = await client.get("/stac/search", params={"bbox": ""})
        assert get.status_code == 400, get.text


@pytest.mark.anyio
class TestStacSearchEmptyCollections:
    """An empty ``collections`` names no collection and is refused."""

    async def test_get_empty_value_is_400(self, client: AsyncClient):
        resp = await client.get("/stac/search", params={"collections": ""})
        assert resp.status_code == 400, resp.text
        assert "collections" in resp.json()["detail"].lower()

    async def test_post_empty_list_is_400(self, client: AsyncClient):
        resp = await client.post("/stac/search", json={"collections": []})
        assert resp.status_code == 400, resp.text
        assert "collections" in resp.json()["detail"].lower()

    async def test_null_absent_and_unknown_keep_their_meaning(
        self, client: AsyncClient, test_db_session
    ):
        """``null`` and absent mean no filter; ``,``, ``[""]`` and an unknown id match nothing."""
        admin_id = await get_user_id(test_db_session, "admin")
        raster = await create_raster_dataset(
            test_db_session, created_by=admin_id, name="Unscoped STAC raster"
        )
        item = str(raster.id)

        def ids(resp) -> list[str]:
            assert resp.status_code == 200, resp.text
            return [f["id"] for f in resp.json()["features"]]

        assert ids(await client.get("/stac/search", params={"ids": item})) == [item]
        assert ids(
            await client.post("/stac/search", json={"ids": [item], "collections": None})
        ) == [item]
        for resp in (
            await client.get("/stac/search", params={"ids": item, "collections": ","}),
            await client.post(
                "/stac/search", json={"ids": [item], "collections": ["unknown"]}
            ),
            await client.post(
                "/stac/search", json={"ids": [item], "collections": [""]}
            ),
        ):
            assert ids(resp) == []


@pytest.mark.anyio
class TestStacSearchUnmatchedIdsValidateDatetime:
    """Ids that match nothing still validate ``datetime`` first."""

    async def test_get_invalid_datetime_is_400(self, client: AsyncClient):
        resp = await client.get(
            "/stac/search", params={"ids": "not-a-uuid", "datetime": "garbage"}
        )
        assert resp.status_code == 400, resp.text
        assert "datetime" in resp.json()["detail"].lower()

    async def test_post_invalid_datetime_is_400(self, client: AsyncClient):
        resp = await client.post(
            "/stac/search", json={"ids": ["not-a-uuid"], "datetime": "garbage"}
        )
        assert resp.status_code == 400, resp.text
        assert "datetime" in resp.json()["detail"].lower()

    async def test_valid_datetime_keeps_the_empty_200(self, client: AsyncClient):
        resp = await client.get(
            "/stac/search",
            params={"ids": "not-a-uuid", "datetime": "2020-01-01T00:00:00Z/.."},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["features"] == []


@pytest.mark.anyio
class TestStacSearchEmptyIdsAndDatetime:
    """An empty ``ids`` or ``datetime`` is refused; absent and null mean no filter."""

    async def test_get_empty_ids_is_400(self, client: AsyncClient):
        resp = await client.get("/stac/search", params={"ids": ""})
        assert resp.status_code == 400, resp.text
        assert "ids" in resp.json()["detail"].lower()

    async def test_get_empty_datetime_is_400(self, client: AsyncClient):
        resp = await client.get("/stac/search", params={"datetime": ""})
        assert resp.status_code == 400, resp.text
        assert "datetime" in resp.json()["detail"].lower()

    async def test_post_empty_ids_and_datetime_are_400(self, client: AsyncClient):
        for body in ({"ids": []}, {"datetime": ""}):
            resp = await client.post("/stac/search", json=body)
            assert resp.status_code == 400, resp.text

    async def test_absent_and_null_keep_meaning_no_filter(self, client: AsyncClient):
        assert (await client.get("/stac/search")).status_code == 200
        resp = await client.post("/stac/search", json={"ids": None, "datetime": None})
        assert resp.status_code == 200, resp.text
