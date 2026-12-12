# SPDX-License-Identifier: Apache-2.0
"""Live-contract tier for the MCP server (test #827, live tier).

Runs every MCP tool in server.py against a REAL GeoLens API and asserts the
read contract's shape — key presence and types, not exact data — so a backend
change that breaks what the tools return fails here instead of shipping
invisibly. The mock tier (test_client.py / test_server.py) pins paths, params,
and registration; only this tier sees the actual response bodies.

Skipped unless ``RUN_MCP_LIVE=1`` (mirrors the ``RUN_AI_EVALS`` gate for the
backend's live evals); once explicitly enabled, an unreachable target FAILS
the tier rather than skipping it back to green. Environment:

    GEOLENS_INSTANCE          target instance (default http://localhost:8080,
                              the dev stack)
    GEOLENS_ADMIN_USERNAME /  credentials used to log in, seed the fixtures,
    GEOLENS_ADMIN_PASSWORD    and authenticate the tools. Explicit env vars
                              win; otherwise both are read from the repo root
                              ``.env`` (where ``make dev-init`` generates
                              them). Unresolvable credentials fail the tier.

Local run (dev stack up):  ``make mcp-live-test``
CI: the mcp-test job boots db+api via compose and runs this tier against it.

The tier seeds its own fixtures over the API — one empty "created" dataset
(plus a probe feature when the dataset-editing admin flag is on) and one map —
and deletes them in teardown, so it is safe against a long-lived dev instance.
Cleanup is registered per resource as soon as it is created (a mid-seed
failure never leaks the earlier resources), a marker-based fallback sweep
catches resources the API committed before failing to respond, and any
cleanup delete that is not 204/404 fails the tier loudly.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from geolens_mcp import server
from geolens_mcp.client import DEFAULT_TIMEOUT, normalize_instance_url

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_MCP_LIVE") != "1",
    reason="live MCP contract tier; set RUN_MCP_LIVE=1 with a running instance",
)

DEFAULT_INSTANCE = "http://localhost:8080"

# Repo root, resolved from this file (mcp/tests/ -> mcp/ -> root). Tests are
# not shipped in the wheel, so the layout is stable.
_ROOT_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines from a dotenv-style file (comments/blanks skipped)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def _admin_credentials() -> tuple[str, str]:
    """Resolve seed credentials: explicit env vars first, then the root .env.

    A standard install (``make dev-init``) writes a GENERATED admin password
    into the repo root .env — a hardcoded admin/admin fallback would 401 on
    any normal stack. Username falls back to "admin" (the
    installer's own default) only when nothing provides it; a missing
    password fails the tier with a clear message instead of a confusing 401.
    """
    username = os.environ.get("GEOLENS_ADMIN_USERNAME")
    password = os.environ.get("GEOLENS_ADMIN_PASSWORD")
    if username and password:
        return username, password
    from_env_file = _read_env_file(_ROOT_ENV_FILE)
    username = username or from_env_file.get("GEOLENS_ADMIN_USERNAME") or "admin"
    password = password or from_env_file.get("GEOLENS_ADMIN_PASSWORD")
    if not password:
        pytest.fail(
            "RUN_MCP_LIVE=1 needs admin credentials to seed fixtures: export "
            "GEOLENS_ADMIN_USERNAME/GEOLENS_ADMIN_PASSWORD, or provide them "
            f"in the repo root .env (looked at {_ROOT_ENV_FILE})"
        )
    return username, password


@dataclass
class SeededInstance:
    dataset_id: str
    dataset_title: str
    map_id: str
    map_name: str
    marker: str
    feature_inserted: bool


@pytest.fixture(scope="session")
def live():
    """Log in, seed one dataset + one map, point server.py's client at them."""
    base = normalize_instance_url(
        os.environ.get("GEOLENS_INSTANCE") or DEFAULT_INSTANCE
    )
    username, password = _admin_credentials()

    http = httpx.Client(base_url=base, timeout=DEFAULT_TIMEOUT)
    try:
        # Form-encoded login (OAuth2PasswordRequestForm) — JSON bodies 422.
        resp = http.post(
            "/auth/login", data={"username": username, "password": password}
        )
    except httpx.HTTPError as exc:
        # The tier was EXPLICITLY enabled (RUN_MCP_LIVE=1) — an unreachable
        # target must fail loudly, never skip-to-green (#866 review). The only
        # skip path is the env-var-absent pytestmark above.
        pytest.fail(f"RUN_MCP_LIVE=1 but no reachable GeoLens API at {base}: {exc}")
    assert resp.status_code == 200, f"admin login failed: HTTP {resp.status_code}"
    token = resp.json()["access_token"]
    http.headers["Authorization"] = f"Bearer {token}"

    # Unique per run: dodges the catalog/search caches and makes the seeded
    # records findable by free text without depending on instance content.
    marker = f"mcplive{uuid.uuid4().hex[:10]}"
    dataset_title = f"MCP live contract {marker}"
    map_name = f"MCP live contract map {marker}"

    # Cleanup ledger, appended to as each persistent resource is created.
    # Everything past the first POST runs inside try/finally so a mid-seed
    # failure (e.g. the map POST) still deletes what already exists
    # . Dataset deletes need the title as confirmation.
    created_datasets: list[tuple[str, str]] = []  # (id, confirm_title)
    created_maps: list[str] = []
    saved_env = {
        key: os.environ.get(key)
        for key in ("GEOLENS_INSTANCE", "GEOLENS_TOKEN", "GEOLENS_API_KEY")
    }

    try:
        created = http.post(
            "/datasets/create/",
            json={
                "title": dataset_title,
                "columns": [
                    {"name": "name", "type": "text"},
                    {"name": "height", "type": "integer"},
                ],
            },
        )
        assert created.status_code == 201, f"dataset seed failed: {created.text[:200]}"
        dataset_id = str(created.json()["id"])
        created_datasets.append((dataset_id, dataset_title))

        # Probe feature so get_features has a real row to shape-check. The
        # write path is gated by the enable_dataset_editing admin flag — a 403
        # means the flag is off, and the tier falls back to the
        # empty-collection contract.
        feature = http.post(
            f"/datasets/{dataset_id}/features/",
            json={
                "geometry": {"type": "Point", "coordinates": [-73.97, 40.78]},
                "properties": {"name": marker},
            },
        )
        assert feature.status_code in (201, 403), (
            f"feature seed failed unexpectedly: HTTP {feature.status_code} "
            f"{feature.text[:200]}"
        )

        mapped = http.post("/maps/", json={"name": map_name})
        assert mapped.status_code == 201, f"map seed failed: {mapped.text[:200]}"
        map_id = str(mapped.json()["id"])
        created_maps.append(map_id)

        # Route the server module's lazily-built client at the same instance
        # with the admin JWT (the seeds are private, so anonymous would 404).
        os.environ["GEOLENS_INSTANCE"] = base
        os.environ["GEOLENS_TOKEN"] = token
        os.environ.pop("GEOLENS_API_KEY", None)
        server._api = None

        yield SeededInstance(
            dataset_id=dataset_id,
            dataset_title=dataset_title,
            map_id=map_id,
            map_name=map_name,
            marker=marker,
            feature_inserted=feature.status_code == 201,
        )
    finally:
        server._api = None
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        # Loud cleanup: only 204 (deleted) and 404 (already
        # gone) are success — anything else is recorded and fails the tier at
        # the end so pollution of a long-lived target is visible, not silent.
        problems: list[str] = []

        def _delete_dataset(ds_id: str, confirm_title: str) -> None:
            try:
                resp = http.request(
                    "DELETE",
                    f"/datasets/{ds_id}",
                    json={"confirm_title": confirm_title},
                )
            except httpx.HTTPError as exc:
                problems.append(f"dataset {ds_id}: {exc}")
                return
            if resp.status_code not in (204, 404):
                problems.append(
                    f"dataset {ds_id}: HTTP {resp.status_code} {resp.text[:120]}"
                )

        def _delete_map(map_id_: str) -> None:
            try:
                resp = http.delete(f"/maps/{map_id_}")
            except httpx.HTTPError as exc:
                problems.append(f"map {map_id_}: {exc}")
                return
            if resp.status_code not in (204, 404):
                problems.append(
                    f"map {map_id_}: HTTP {resp.status_code} {resp.text[:120]}"
                )

        for ds_id, confirm_title in created_datasets:
            _delete_dataset(ds_id, confirm_title)
        for m_id in created_maps:
            _delete_map(m_id)

        # Fallback sweep: both creation endpoints commit
        # BEFORE serializing their response, so a commit-then-500 leaves a
        # resource the ledger never saw. The run marker is unique, so any
        # marker-titled resource not in the ledger is ours to delete.
        ledger_ds = {ds_id for ds_id, _ in created_datasets}
        ledger_maps = set(created_maps)
        try:
            swept = http.get("/search/datasets", params={"q": marker, "limit": 50})
            if swept.status_code == 200:
                for feat in swept.json().get("features", []):
                    props = feat.get("properties") or {}
                    title = props.get("title") or ""
                    fid = str(feat.get("id"))
                    if marker in title and fid not in ledger_ds:
                        _delete_dataset(fid, title)
            else:
                problems.append(f"dataset sweep: HTTP {swept.status_code}")
            swept_maps = http.get("/maps", params={"search": marker, "limit": 50})
            if swept_maps.status_code == 200:
                for m in swept_maps.json().get("maps", []):
                    mid = str(m.get("id"))
                    if marker in (m.get("name") or "") and mid not in ledger_maps:
                        _delete_map(mid)
            else:
                problems.append(f"map sweep: HTTP {swept_maps.status_code}")
        except httpx.HTTPError as exc:
            problems.append(f"fallback sweep: {exc}")

        http.close()
        if problems:
            pytest.fail(
                "live-tier cleanup could not remove seeded resources "
                f"(marker {marker}): " + "; ".join(problems)
            )


def _assert_feature_collection(fc):
    assert fc["type"] == "FeatureCollection"
    assert isinstance(fc["features"], list)
    assert isinstance(fc["numberReturned"], int)
    assert isinstance(fc["numberMatched"], int)


def test_search_datasets_contract(live):
    fc = server.search_datasets(live.marker, limit=50)
    _assert_feature_collection(fc)
    by_id = {}
    for feature in fc["features"]:
        assert feature.get("id"), "every search feature must carry a usable id"
        props = feature.get("properties")
        assert isinstance(props, dict)
        # The wrapper strips catalog collections (their ids 404 in the other
        # tools) — none may leak through.
        assert props.get("record_type") != "collection"
        # Search emits one stable source-state shape without making a detail
        # request per row. Health/check/refresh values are null until the
        # backend summary API grows them; detail below carries real values.
        for key in (
            "source_origin",
            "source_freshness",
            "source_health",
            "source_health_detail",
            "last_checked_at",
            "last_refreshed_at",
        ):
            assert key in props, key
        by_id[str(feature["id"])] = props
    assert live.dataset_id in by_id, "seeded dataset is findable by its marker"
    assert by_id[live.dataset_id].get("title") == live.dataset_title
    assert by_id[live.dataset_id]["source_origin"] == "created"


def test_get_dataset_schema_contract(live):
    schema = server.get_dataset_schema(live.dataset_id)
    assert str(schema["id"]) == live.dataset_id
    assert schema["title"] == live.dataset_title
    # The keys the tool description promises the agent: columns, geometry
    # type, CRS/SRID, feature count, and spatial extent.
    for key in ("column_info", "geometry_type", "srid", "feature_count", "extent_bbox"):
        assert key in schema, key
    for key in (
        "source_origin",
        "source_freshness",
        "source_health",
        "source_health_detail",
        "last_checked_at",
        "last_refreshed_at",
    ):
        assert key in schema, key
    assert schema["source_origin"] == "created"
    assert schema["source_health"] == "unknown"
    assert not {"origin_uri", "origin_ref", "source_url"} & schema.keys()
    columns = {c["name"]: c for c in schema["column_info"] or []}
    assert "name" in columns, "seeded user column is reported"
    assert columns["name"].get("type"), "columns carry a type"
    for key in ("title", "description", "units", "value_labels", "value_label_count"):
        assert key in columns["name"], key
    assert {"enclosure", "items"} <= {link["rel"] for link in schema["links"]}
    assert isinstance(schema["feature_count"], int)


def test_get_features_contract(live):
    fc = server.get_features(live.dataset_id, limit=5)
    _assert_feature_collection(fc)
    if live.feature_inserted:
        assert fc["numberReturned"] >= 1
        feature = fc["features"][0]
        assert feature["type"] == "Feature"
        assert feature.get("id") is not None
        assert (feature.get("geometry") or {}).get("type") == "Point"
        assert (feature.get("properties") or {}).get("name") == live.marker
    else:
        assert fc["features"] == []  # empty dataset still returns the contract


def test_get_features_bbox_filter_contract(live):
    # A bbox that cannot contain the probe point must still return the
    # FeatureCollection contract with zero rows (exercises the bbox param).
    fc = server.get_features(live.dataset_id, limit=5, bbox="10,10,11,11")
    _assert_feature_collection(fc)
    assert fc["features"] == []


def test_list_maps_contract(live):
    out = server.list_maps(search=live.map_name, limit=50)
    assert isinstance(out["maps"], list)
    assert isinstance(out["total"], int)
    match = next((m for m in out["maps"] if str(m["id"]) == live.map_id), None)
    assert match is not None, "seeded map is findable via the search filter"
    # The read-only metadata the tool description promises.
    for key in ("name", "visibility", "layer_count"):
        assert key in match, key
    assert match["name"] == live.map_name


def test_get_map_contract(live):
    result = server.get_map(live.map_id)
    assert str(result["id"]) == live.map_id
    assert result["name"] == live.map_name
    # Layers, view state, basemap, and terrain config per the tool description.
    for key in (
        "layers",
        "layer_count",
        "visibility",
        "basemap_style",
        "terrain_config",
        "center_lng",
        "center_lat",
        "zoom",
        "bearing",
        "pitch",
    ):
        assert key in result, key
    assert isinstance(result["layers"], list)


def test_query_contract(live):
    """The tool's promised workflow, end to end — schema for the
    table name, then a scoped SELECT, then the columns/rows shape."""
    schema = server.get_dataset_schema(live.dataset_id)
    table = schema["table_name"]

    out = server.query(
        f"SELECT count(*) AS n FROM data.{table}",
        restrict_tables=[table],
        row_limit=5,
    )
    assert out["columns"] == ["n"]
    assert out["row_count"] == 1
    assert out["truncated"] is False
    expected = 1 if live.feature_inserted else 0
    assert out["rows"] == [[expected]]


def test_query_refuses_an_unscoped_table(live):
    """The mandatory scope is live: referencing a table not named in
    restrict_tables is refused with the uniform not-accessible error."""
    schema = server.get_dataset_schema(live.dataset_id)
    table = schema["table_name"]

    with pytest.raises(RuntimeError) as exc:
        server.query(
            f"SELECT count(*) AS n FROM data.{table}",
            restrict_tables=["not_the_table_the_sql_uses"],
        )
    assert "404" in str(exc.value)
    assert "Table not accessible" in str(exc.value)


def _api_client(live):
    token = os.environ["GEOLENS_TOKEN"]
    return httpx.Client(
        base_url=os.environ["GEOLENS_INSTANCE"],
        headers={"Authorization": f"Bearer {token}"},
        timeout=DEFAULT_TIMEOUT,
    )


def _block(text):
    return {
        "id": str(uuid.uuid4()),
        "type": "markdown",
        "v": 1,
        "config": {"text": text},
    }


def test_story_tools_read_the_published_version_not_the_draft(live):
    with _api_client(live) as http:
        title = f"MCP story {live.marker}"
        created = http.post("/stories/", json={"title": title})
        assert created.status_code == 201, created.text
        story_id = created.json()["id"]
        try:
            chapter = {
                "id": str(uuid.uuid4()),
                "title": "One",
                "blocks": [_block("v1")],
            }
            doc = {"version": 1, "chapters": [chapter]}
            saved = http.put(
                f"/stories/{story_id}/draft",
                json={"revision": created.json()["revision"], "document": doc},
            )
            assert saved.status_code == 200, saved.text
            published = http.post(
                f"/stories/{story_id}/publish",
                json={"revision": saved.json()["revision"]},
            )
            assert published.status_code == 200, published.text
            edited = {**doc, "chapters": [{**chapter, "blocks": [_block("v2 draft")]}]}
            resaved = http.put(
                f"/stories/{story_id}/draft",
                json={"revision": saved.json()["revision"], "document": edited},
            )
            assert resaved.status_code == 200, resaved.text

            story = server.get_story(story_id)
            text = story["document"]["chapters"][0]["blocks"][0]["config"]["text"]
            assert text == "v1"
            listed = server.list_stories(search=live.marker)
            match = next(s for s in listed["stories"] if s["id"] == story_id)
            assert match["chapter_count"] == 1
        finally:
            deleted = http.delete(f"/stories/{story_id}")
            if deleted.status_code not in (204, 404):
                pytest.fail(f"story {story_id}: HTTP {deleted.status_code}")

    missing = str(uuid.uuid4())
    with pytest.raises(RuntimeError, match="404"):
        server.get_story(missing)


def test_aggregate_matches_the_rest_route_for_each_operation(live):
    requests = [
        {"op": "count"},
        {"op": "stats", "column": "height", "stats": ["count", "max"]},
        {"op": "value_counts", "column": "name"},
        {"op": "histogram", "column": "height", "bins": 3},
        {"op": "group_by", "group_column": "name", "stat": "count"},
        {"op": "rows", "columns": ["name"], "limit": 5},
    ]
    with _api_client(live) as http:
        for body in requests:
            # test-wait: paces calls under the route's 10 requests a second per caller limit
            time.sleep(0.4)
            rest = http.post(f"/datasets/{live.dataset_id}/aggregate/", json=body)
            assert rest.status_code == 200, (body, rest.text)
            tool = server.aggregate(live.dataset_id, body)
            assert tool["op"] == body["op"]
            assert tool["result"] == rest.json()["result"], body

    with pytest.raises(RuntimeError, match="404"):
        server.aggregate(str(uuid.uuid4()), {"op": "count"})
    with pytest.raises(RuntimeError, match="invalid_column"):
        server.aggregate(live.dataset_id, {"op": "value_counts", "column": "nope"})
