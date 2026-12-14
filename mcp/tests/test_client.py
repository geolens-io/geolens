# SPDX-License-Identifier: Apache-2.0
"""Self-checks for the read-only GeoLens API client.

Uses httpx.MockTransport so no live instance is needed — asserts each tool hits
the right resolved path (incl. the load-bearing `/api` prefix and trailing-slash
rules) with the right query params, and that HTTP errors surface cleanly.
"""

from __future__ import annotations

import httpx
import pytest

from geolens_mcp.client import (
    ConfigError,
    GeoLensReadOnlyAPI,
    normalize_instance_url,
)

# A valid UUID (with hex letters, so .upper() exercises canonicalization) —
# the detail routes (dataset/map/collection) take uuid.UUID.
DS = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


# --- normalize_instance_url (the /api footgun-guard) ---


def test_normalize_appends_api():
    assert (
        normalize_instance_url("https://x.example.com") == "https://x.example.com/api"
    )


def test_normalize_is_idempotent_and_strips_trailing_slash():
    assert (
        normalize_instance_url("https://x.example.com/api/")
        == "https://x.example.com/api"
    )


def test_normalize_rejects_non_http():
    with pytest.raises(ConfigError):
        normalize_instance_url("ftp://x.example.com")
    with pytest.raises(ConfigError):
        normalize_instance_url("   ")


# --- API methods against a mock transport ---


def _api(handler) -> tuple[GeoLensReadOnlyAPI, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.Client(
        base_url="http://test/api", transport=httpx.MockTransport(_record)
    )
    return GeoLensReadOnlyAPI(http), seen


def _ok(payload):
    return lambda request: httpx.Response(200, json=payload)


def test_search_datasets_path_and_params():
    api, seen = _api(_ok({"type": "FeatureCollection", "features": []}))
    out = api.search_datasets("roads", limit=5, offset=10)
    assert out == {"type": "FeatureCollection", "features": []}
    req = seen[0]
    assert req.url.path == "/api/search/datasets"  # /api preserved, no trailing slash
    assert req.url.params["q"] == "roads"
    assert req.url.params["limit"] == "5"
    assert req.url.params["offset"] == "10"


def test_search_datasets_drops_collection_features():
    # /search/datasets augments page 0 with up to 5 `collection` records whose
    # ids 404 in the dataset tools; the wrapper must strip them.
    payload = {
        "type": "FeatureCollection",
        "numberReturned": 3,
        "numberMatched": 3,
        "features": [
            {
                "id": "d1",
                "properties": {"record_type": "vector_dataset", "type": "dataset"},
            },
            {
                "id": "c1",
                "properties": {"record_type": "collection", "type": "collection"},
            },
            {
                "id": "r1",
                "properties": {"record_type": "raster_dataset", "type": "dataset"},
            },
        ],
    }
    api, _ = _api(_ok(payload))
    out = api.search_datasets("parks")
    ids = [f["id"] for f in out["features"]]
    assert ids == ["d1", "r1"]  # collection c1 removed; raster kept
    assert out["numberReturned"] == 2  # count kept consistent
    assert out["numberMatched"] == 2  # the collection no longer inflates the total


def test_search_datasets_total_excludes_collections_on_later_pages():
    def handler(request: httpx.Request) -> httpx.Response:
        page0 = request.url.params["offset"] == "0"
        feats = [{"id": "d1", "properties": {"record_type": "vector_dataset"}}]
        if page0:
            feats.append({"id": "c1", "properties": {"record_type": "collection"}})
        return httpx.Response(
            200,
            json={"features": feats, "numberMatched": 12, "numberReturned": len(feats)},
        )

    api, _ = _api(handler)
    assert api.search_datasets("parks", offset=0)["numberMatched"] == 11
    assert api.search_datasets("parks", limit=1, offset=1)["numberMatched"] == 11


@pytest.mark.parametrize(
    ("source_format", "record_type", "expected_origin"),
    [
        ("gpkg", "vector_dataset", "upload"),
        (None, "vector_dataset", "postgis"),
        ("wfs", "vector_dataset", "service"),
        ("stac", "raster_dataset", "stac"),
        ("created", "vector_dataset", "created"),
        ("database", "vector_dataset", "database"),
        ("geotiff", "vrt_dataset", None),
    ],
)
def test_search_datasets_adds_stable_source_state_summary(
    source_format, record_type, expected_origin
):
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "id": "d1",
                "properties": {
                    "record_type": record_type,
                    "source_format": source_format,
                    "source_freshness": "overdue",
                },
            }
        ],
    }
    api, seen = _api(_ok(payload))

    properties = api.search_datasets("roads")["features"][0]["properties"]

    assert len(seen) == 1  # never fan out into one detail request per result
    assert properties["source_origin"] == expected_origin
    assert properties["source_freshness"] == "overdue"
    assert properties["source_health"] is None
    assert properties["source_health_detail"] is None
    assert properties["last_checked_at"] is None
    assert properties["last_refreshed_at"] is None


def test_search_datasets_prefers_future_summary_state_and_drops_raw_pointers():
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "id": "d1",
                "properties": {
                    "origin": "service",
                    "source_format": "wfs",
                    "source_health": "inaccessible",
                    "source_health_detail": "unauthorized",
                    "last_checked_at": "2026-08-08T12:00:00Z",
                    "last_refreshed_at": "2026-08-01T12:00:00Z",
                    "origin_uri": "https://provider.example/private-layer",
                    "origin_ref": {
                        "kind": "service",
                        "url": "https://provider.example/wfs?token=secret",
                    },
                    "source_url": "https://provider.example/?token=secret",
                },
            }
        ],
    }
    api, _ = _api(_ok(payload))

    properties = api.search_datasets("roads")["features"][0]["properties"]

    assert properties["source_origin"] == "service"
    assert properties["source_health"] == "inaccessible"
    assert properties["source_health_detail"] == "unauthorized"
    assert properties["last_checked_at"] == "2026-08-08T12:00:00Z"
    assert properties["last_refreshed_at"] == "2026-08-01T12:00:00Z"
    assert not {"origin_uri", "origin_ref", "source_url"} & properties.keys()


def test_get_dataset_schema_has_no_trailing_slash():
    api, seen = _api(_ok({"id": DS, "column_info": []}))
    api.get_dataset_schema(DS)
    assert seen[-1].url.path == f"/api/datasets/{DS}"  # detail route: NO trailing slash


def test_get_dataset_schema_surfaces_real_source_state_without_provider_pointers():
    payload = {
        "id": DS,
        "source_format": "wfs",
        "origin": "service",
        "origin_uri": "https://provider.example/private-layer",
        "origin_ref": {
            "kind": "service",
            "url": "https://provider.example/wfs?token=secret",
        },
        "source_url": "https://provider.example/?token=secret",
        "source_freshness": "overdue",
        "source_health": "inaccessible",
        "source_health_detail": "unauthorized",
        "last_checked_at": "2026-08-08T12:00:00Z",
        "last_refreshed_at": "2026-08-01T12:00:00Z",
    }
    api, _ = _api(_ok(payload))

    detail = api.get_dataset_schema(DS)

    assert detail["source_origin"] == "service"
    assert detail["source_freshness"] == "overdue"
    assert detail["source_health"] == "inaccessible"
    assert detail["source_health_detail"] == "unauthorized"
    assert detail["last_checked_at"] == "2026-08-08T12:00:00Z"
    assert detail["last_refreshed_at"] == "2026-08-01T12:00:00Z"
    assert not {"origin_uri", "origin_ref", "source_url"} & detail.keys()


def test_get_features_uses_ogc_items_and_bbox():
    api, seen = _api(_ok({"type": "FeatureCollection"}))
    api.get_features(DS, limit=3, bbox="-1,-1,1,1")
    req = seen[-1]
    assert req.url.path == f"/api/collections/{DS}/items"
    assert req.url.params["limit"] == "3"
    assert req.url.params["bbox"] == "-1,-1,1,1"


def test_get_features_labels_a_legacy_estimated_count():
    api, _ = _api(
        lambda request: httpx.Response(
            200,
            json={"numberMatched": 20001, "numberReturned": 1, "features": [{}]},
            headers={"X-GeoLens-Number-Matched": "estimated"},
        )
    )
    assert api.get_features(DS) == {
        "numberMatchedEstimate": 20001,
        "numberReturned": 1,
        "features": [{}],
    }


def test_list_maps_pages_with_skip_not_offset():
    api, seen = _api(_ok({"maps": [], "total": 0}))
    api.list_maps(search="city", limit=25, offset=50)
    req = seen[-1]
    assert req.url.path == "/api/maps"
    assert req.url.params["search"] == "city"
    assert req.url.params["skip"] == "50"  # this endpoint uses `skip`
    assert "offset" not in req.url.params


def test_get_map_has_no_trailing_slash():
    api, seen = _api(_ok({"id": DS, "layers": []}))
    api.get_map(DS)
    assert seen[-1].url.path == f"/api/maps/{DS}"


def test_none_params_are_dropped():
    api, seen = _api(_ok({"maps": []}))
    api.list_maps()  # search=None must not appear
    assert "search" not in seen[-1].url.params


def test_ids_must_be_uuids_no_path_redirection():
    # Model-controlled ids are validated as UUIDs before touching the path, so
    # traversal ("../admin/users"), bare dot-segments (".", "..") that httpx
    # would normalize into a different endpoint, and any non-UUID garbage are
    # all rejected before a request is made.
    for bad in ("../admin/users", ".", "..", "abc", "", "1 or 1=1"):
        for call in (
            lambda a, x=bad: a.get_dataset_schema(x),
            lambda a, x=bad: a.get_map(x),
            lambda a, x=bad: a.get_features(x),
        ):
            api, seen = _api(_ok({}))
            with pytest.raises(ValueError, match="UUID"):
                call(api)
            assert seen == []  # no request left the client


def test_valid_uuid_is_canonicalized():
    api, seen = _api(_ok({"id": DS}))
    api.get_dataset_schema(DS.upper())  # accepts any UUID spelling
    assert seen[-1].url.path == f"/api/datasets/{DS}"  # canonical (lowercased)


def test_http_error_surfaces_detail():
    def handler(request):
        return httpx.Response(404, json={"detail": "Dataset not found"})

    api, _ = _api(handler)
    with pytest.raises(RuntimeError) as exc:
        api.get_dataset_schema(DS)
    assert "404" in str(exc.value)
    assert "Dataset not found" in str(exc.value)


# --- query (#565: the one POST — read-only semantically) ---


def test_query_posts_json_to_the_slashed_route():
    api, seen = _api(
        _ok({"columns": ["n"], "rows": [[1]], "row_count": 1, "truncated": False})
    )
    out = api.query(
        "SELECT count(*) AS n FROM data.roads",
        restrict_tables=["roads"],
        row_limit=5,
    )
    assert out["rows"] == [[1]]
    req = seen[-1]
    assert req.method == "POST"
    # Trailing slash is load-bearing: it is the canonical registration AND the
    # exact template of the read_only-key carve-out pair (#875/#565).
    assert req.url.path == "/api/query/"
    import json as _json

    body = _json.loads(req.content.decode())
    assert body == {
        "sql": "SELECT count(*) AS n FROM data.roads",
        "restrict_tables": ["roads"],
        "row_limit": 5,
    }


def test_query_defaults_row_limit():
    api, seen = _api(
        _ok({"columns": [], "rows": [], "row_count": 0, "truncated": False})
    )
    api.query("SELECT gid FROM data.roads", restrict_tables=["roads"])
    import json as _json

    assert _json.loads(seen[-1].content.decode())["row_limit"] == 100


def test_query_error_surfaces_sanitized_detail():
    def handler(request):
        return httpx.Response(
            422, json={"detail": "Query references the same table too many times"}
        )

    api, _ = _api(handler)
    with pytest.raises(RuntimeError) as exc:
        api.query("SELECT 1", restrict_tables=["roads"])
    assert "422" in str(exc.value)
    assert "same table too many times" in str(exc.value)


def test_query_stringifies_structured_validation_detail():
    # FastAPI 422 body-validation errors carry a LIST detail; the client must
    # surface something readable rather than crash on .get of a list element.
    def handler(request):
        return httpx.Response(
            422,
            json={
                "detail": [
                    {
                        "loc": ["body", "restrict_tables"],
                        "msg": "Field required",
                        "type": "missing",
                    }
                ]
            },
        )

    api, _ = _api(handler)
    with pytest.raises(RuntimeError) as exc:
        api.query("SELECT 1", restrict_tables=[])
    assert "422" in str(exc.value)
    assert "Field required" in str(exc.value)


def test_search_paging_after_page_zero_makes_no_extra_request():
    def handler(request: httpx.Request) -> httpx.Response:
        feats = [{"id": "d1", "properties": {"record_type": "vector_dataset"}}]
        if request.url.params["offset"] == "0":
            feats.append({"id": "c1", "properties": {"record_type": "collection"}})
        return httpx.Response(
            200, json={"features": feats, "numberMatched": 12, "numberReturned": 1}
        )

    api, seen = _api(handler)
    api.search_datasets("parks", offset=0)
    out = api.search_datasets("parks", limit=1, offset=1)
    out2 = api.search_datasets("parks", limit=1, offset=2)

    assert len(seen) == 3  # no page-0 probe for the later pages
    assert out["numberMatched"] == out2["numberMatched"] == 11


def test_search_total_probe_failure_does_not_discard_the_page():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["limit"] == "1" and request.url.params["offset"] == "0":
            return httpx.Response(429, json={"detail": "slow down"})
        return httpx.Response(
            200,
            json={
                "features": [
                    {"id": "d1", "properties": {"record_type": "vector_dataset"}}
                ],
                "numberMatched": 12,
                "numberReturned": 1,
            },
        )

    api, _ = _api(handler)
    out = api.search_datasets("parks", limit=5, offset=5)

    assert [f["id"] for f in out["features"]] == ["d1"]


def test_remembered_page_zero_counts_stay_bounded():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"features": [], "numberMatched": 0, "numberReturned": 0}
        )

    api, _ = _api(handler)
    for i in range(200):
        api.search_datasets(f"q{i}", offset=5)
        api.search_datasets(f"r{i}", offset=0)

    assert len(api._collections_by_query) <= 64


# --- compact results ---

_MAP_ID = "11111111-1111-1111-1111-111111111111"
_DATASET_ID = "22222222-2222-2222-2222-222222222222"


def test_search_results_keep_only_the_listed_fields():
    payload = {
        "type": "FeatureCollection",
        "numberMatched": 1,
        "numberReturned": 1,
        "links": [{"rel": "next", "href": "http://test/next"}],
        "features": [
            {
                "type": "Feature",
                "id": "d1",
                "bbox": [1, 2, 3, 4],
                "geometry": {"type": "Polygon", "coordinates": [[[0, 0]] * 4]},
                "conformsTo": ["http://example.test/conf"],
                "properties": {
                    "title": "Roads",
                    "description": "x" * 1000,
                    "keywords": ["roads"],
                    "updated": "2026-01-01T00:00:00Z",
                    "crs": "EPSG:4326",
                    "record_type": "vector_dataset",
                    "geometry_type": "LineString",
                    "feature_count": 7,
                    "source_freshness": "fresh",
                    "contacts": [{"name": "someone"}],
                    "themes": [{"scheme": "x"}],
                    "quality_detail": {"score": 1},
                    "source_url": "https://provider.example/?token=secret",
                    "origin_uri": "https://provider.example/layer",
                    "origin_ref": {"url": "https://provider.example/wfs"},
                    "some_new_backend_field": "leaks unless listed",
                },
            }
        ],
    }
    api, _ = _api(_ok(payload))

    out = api.search_datasets("roads")

    assert set(out) == {"type", "numberMatched", "numberReturned", "features"}
    feature = out["features"][0]
    assert set(feature) == {"id", "bbox", "properties"}
    props = feature["properties"]
    assert set(props) == {
        "title",
        "description",
        "keywords",
        "updated",
        "crs",
        "record_type",
        "geometry_type",
        "feature_count",
        "source_origin",
        "source_freshness",
        "source_health",
        "source_health_detail",
        "last_checked_at",
        "last_refreshed_at",
    }
    assert len(props["description"]) <= 301
    assert props["description"].endswith("…")


def _map_payload():
    layer = {
        "id": "l1",
        "dataset_id": _DATASET_ID,
        "dataset_name": "Roads",
        "dataset_table_name": "roads_1",
        "dataset_geometry_type": "LineString",
        "display_name": "Main roads",
        "visible": True,
        "layer_type": "vector_geolens",
        "filter": ["==", "kind", "main"],
        "sort_order": 0,
        "opacity": 1.0,
        "paint": {"line-color": "#ff0000"},
        "layout": {"line-cap": "round"},
        "style_config": {"mode": "single"},
        "popup_config": {"fields": ["name"]},
        "label_config": {"field": "name"},
        "dataset_column_info": [{"name": "name", "type": "text"}],
        "dataset_sample_values": {"name": ["Elm Street", "Oak Avenue"]},
    }
    return {
        "id": _MAP_ID,
        "name": "Atlas",
        "description": "d",
        "visibility": "private",
        "center_lng": 1.0,
        "center_lat": 2.0,
        "zoom": 3.0,
        "bearing": 0.0,
        "pitch": 0.0,
        "basemap_style": "light",
        "show_basemap_labels": True,
        "terrain_config": None,
        "layer_count": 1,
        "updated_at": "2026-01-01T00:00:00Z",
        "created_by_username": "someone",
        "layers": [layer],
        "dashboard_config": {"version": 1, "panel": "right", "widgets": [{}, {}]},
    }


def test_get_map_is_a_summary_without_styling_or_sample_values():
    api, _ = _api(_ok(_map_payload()))

    out = api.get_map(_MAP_ID)

    assert out["name"] == "Atlas"
    assert out["dashboard_widget_count"] == 2
    assert "dashboard_config" not in out
    assert "created_by_username" not in out
    assert set(out["layers"][0]) == {
        "id",
        "dataset_id",
        "dataset_name",
        "dataset_table_name",
        "dataset_geometry_type",
        "display_name",
        "visible",
        "layer_type",
        "filter",
    }
    text = str(out)
    assert "Elm Street" not in text
    assert "line-color" not in text


def test_get_map_without_dashboard_reports_none():
    payload = _map_payload()
    payload["dashboard_config"] = None
    api, _ = _api(_ok(payload))

    out = api.get_map(_MAP_ID)

    assert out["dashboard_widget_count"] == 0


# --- stories and aggregate ---

_STORY_ID = "11111111-2222-3333-4444-555555555555"


def _story(story_id, title, published=True, summary=None):
    return {
        "id": story_id,
        "title": title,
        "summary": summary,
        "visibility": "public",
        "created_by": "u",
        "published_at": "2026-01-01T00:00:00Z" if published else None,
        "cover_asset_id": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
        "can_edit": True,
    }


def _story_handler(request):
    if request.url.path == "/api/stories/":
        return httpx.Response(
            200,
            json={
                "stories": [{**_story(_STORY_ID, "Skyline"), "chapter_count": 2}],
                "total": 1,
            },
        )
    return httpx.Response(
        200,
        json={
            **_story(request.url.path.rsplit("/", 1)[1], "x"),
            "document": {"version": 1, "chapters": [{"id": "c1"}, {"id": "c2"}]},
        },
    )


def test_list_stories_passes_search_and_paging_to_the_route():
    api, seen = _api(_story_handler)
    out = api.list_stories(search="sky", limit=5, offset=10)
    assert len(seen) == 1
    assert seen[0].url.path == "/api/stories/"
    assert dict(seen[0].url.params) == {
        "search": "sky",
        "limit": "5",
        "skip": "10",
        "published_only": "true",
    }
    assert out["total"] == 1
    assert out["stories"][0]["chapter_count"] == 2
    assert "can_edit" not in out["stories"][0]


def test_get_story_reads_the_published_route_without_trailing_slash():
    api, seen = _api(_story_handler)
    out = api.get_story(_STORY_ID)
    assert seen[-1].url.path == f"/api/stories/{_STORY_ID}"
    assert len(out["document"]["chapters"]) == 2
    assert "can_edit" not in out


def test_story_and_aggregate_not_found_surface_the_status():
    def handler(request):
        return httpx.Response(404, json={"detail": "Story not found"})

    api, _ = _api(handler)
    with pytest.raises(RuntimeError, match="404.*Story not found"):
        api.get_story(_STORY_ID)
    with pytest.raises(RuntimeError, match="404"):
        api.aggregate(DS, {"op": "count"})


def test_aggregate_posts_the_body_unchanged_and_keeps_refusal_codes():
    import json as _json

    body = {
        "op": "group_by",
        "group_column": "k",
        "stat": "count",
        "bbox": [0, 0, 1, 1],
    }
    api, seen = _api(_ok({"op": "group_by", "result": {}}))
    api.aggregate(DS, body)
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == f"/api/datasets/{DS}/aggregate/"
    assert _json.loads(seen[-1].content.decode()) == body

    def refuse(request):
        return httpx.Response(
            422,
            json={"detail": {"code": "too_wide", "message": "Zoom in " + "x" * 300}},
        )

    api, _ = _api(refuse)
    with pytest.raises(RuntimeError) as exc:
        api.aggregate(DS, body)
    assert "422" in str(exc.value)
    assert "too_wide" in str(exc.value)


def test_list_stories_drops_drafts_and_misses_an_older_server_returned():
    def older_server(request):
        return httpx.Response(
            200,
            json={
                "stories": [
                    _story(_STORY_ID, "Skyline", summary="Tall"),
                    _story(DS, "Skyline draft", published=False),
                    _story("99999999-2222-3333-4444-555555555555", "Rivers"),
                ],
                "total": 3,
            },
        )

    api, _ = _api(older_server)
    out = api.list_stories(search="SKYLINE")
    assert [s["title"] for s in out["stories"]] == ["Skyline"]


def test_list_stories_older_server_matches_fields_separately_and_nulls_the_count():
    def older_server(request):
        return httpx.Response(
            200,
            json={
                "stories": [
                    _story(_STORY_ID, "Alpha", summary="Beta"),
                    _story("99999999-2222-3333-4444-555555555555", "Alpha Beta"),
                ],
                "total": 2,
            },
        )

    api, _ = _api(older_server)
    out = api.list_stories(search="alpha beta")
    assert [s["id"] for s in out["stories"]] == ["99999999-2222-3333-4444-555555555555"]
    assert out["stories"][0]["chapter_count"] is None


def test_error_carries_the_retry_after_header():
    def busy(request):
        return httpx.Response(
            503,
            headers={"Retry-After": "7"},
            json={"detail": {"code": "query_unavailable", "message": "later"}},
        )

    api, _ = _api(busy)
    with pytest.raises(RuntimeError, match=r"query_unavailable.*Retry-After: 7"):
        api.aggregate(DS, {"op": "count"})


def test_a_200_html_page_is_a_reachability_error_not_a_json_decode_error():
    # A misconfigured proxy answering 200 with HTML used to raise a raw
    # JSONDecodeError from resp.json() outside the request try.
    api, _ = _api(
        lambda request: httpx.Response(
            200, text="<html><body>proxy login</body></html>"
        )
    )
    with pytest.raises(RuntimeError, match="Could not reach GeoLens API"):
        api.search_datasets("roads")
