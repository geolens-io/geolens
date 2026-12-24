"""The requests GeoLibre 3.12's GeoLens plugin sends when it publishes a project.

Each body below is what that client writes, and each assertion is a response
field it reads, so a change here breaks publishing from GeoLibre.
"""

from __future__ import annotations

import hashlib
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from tests.test_manifest_upload_source import _complete

pytestmark = pytest.mark.anyio

_DATASET = "geolibre-3f9c0a1b2c3d4e5f"
_MAP = "geolibre-map-0a1b2c3d4e5f6071"
_LAYER = "layer-1"

# GeoLibre uploads `JSON.stringify` of the layer's features, internal
# properties removed, as `<dataset key>.geojson`.
_UPLOAD = (
    b'{"type":"FeatureCollection","features":['
    b'{"type":"Feature","geometry":{"type":"Point","coordinates":[-84,35.9]},'
    b'"properties":{"name":"A","pop":10,"kind":"x"}},'
    b'{"type":"Feature","geometry":{"type":"Point","coordinates":[-83.9,36]},'
    b'"properties":{"name":"B","pop":50,"kind":"y"}}]}'
)
_CHECKSUM = "sha256:" + hashlib.sha256(_UPLOAD).hexdigest()

# The statuses fetchJobStatus knows; any other fails the publish.
_JOB_STATUSES = {"pending", "running", "complete", "failed", "cancelled", "fanned_out"}


def _manifest(
    *,
    dry_run: bool,
    upload_job: str | None,
    visibility: str = "private",
    map_only: bool = False,
) -> dict:
    """``buildGeoLensManifest``'s output for one point layer."""
    datasets = (
        []
        if map_only or upload_job is None
        else [
            {
                "key": _DATASET,
                "title": "Cities",
                "sources": [
                    {
                        "type": "vector",
                        "uri": f"upload:{upload_job}",
                        "format": "geojson",
                        "checksum": _CHECKSUM,
                    }
                ],
                "publication": {"intent": "published"},
                "visibility": visibility,
            }
        ]
    )
    return {
        "manifest_version": "2",
        "dry_run": dry_run,
        "client": {"id": "geolibre", "version": "3.12.0", "app": "GeoLibre"},
        "catalog": {"title": "Cities map"},
        "datasets": datasets,
        **({"public_fallback": "internal"} if visibility == "public" else {}),
        "maps": [
            {
                "key": _MAP,
                "name": "Cities map",
                "view": {
                    "center": [-83.95, 35.95],
                    "zoom": 10,
                    "bearing": 0,
                    "pitch": 0,
                },
                "basemap_style": "openfreemap-positron",
                "visibility": visibility,
                "loss_report": {"items": [], "summary": {}},
                "layers": [
                    {
                        "key": _LAYER,
                        "display_name": "Cities",
                        "visible": True,
                        "opacity": 1,
                        "paint": {
                            "circle-color": "#3388ff",
                            "circle-radius": 6,
                            "circle-opacity": 0.8,
                            "circle-stroke-color": "#ffffff",
                            "circle-stroke-width": 1,
                        },
                        "popup_config": {
                            "enabled": True,
                            "expression": "{name}",
                            "visible_fields": ["name"],
                        },
                        "show_in_legend": True,
                        "dataset_key": _DATASET,
                    }
                ],
            }
        ],
    }


async def _publish_key(client: AsyncClient, headers: dict) -> dict:
    resp = await client.post(
        "/auth/api-keys/",
        json={"name": "GeoLibre", "scope": "publish"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return {"X-Api-Key": resp.json()["key"]}


async def _upload(client: AsyncClient, key: dict) -> str:
    resp = await client.post(
        "/ingest/upload",
        files={"file": (f"{_DATASET}.geojson", _UPLOAD, "application/geo+json")},
        headers=key,
    )
    assert resp.is_success, resp.text
    job_id = resp.json()["job_id"]
    assert isinstance(job_id, str) and job_id
    return job_id


async def _apply(client: AsyncClient, key: dict, manifest: dict) -> dict:
    with patch(
        "app.processing.ingest.manifest_service.queue_ingest_job", new=AsyncMock()
    ):
        resp = await client.post("/ingest/manifest/apply", json=manifest, headers=key)
    assert resp.is_success, resp.text
    body = resp.json()
    assert body["accepted"] is True
    assert body["dry_run"] is manifest["dry_run"]
    return body


async def _job(client: AsyncClient, key: dict, job_id: str) -> dict:
    resp = await client.get(f"/jobs/{job_id}", headers=key)
    assert resp.is_success, resp.text
    body = resp.json()
    assert body["status"] in _JOB_STATUSES
    return body


async def _cancel(client: AsyncClient, key: dict, job_id: str) -> None:
    resp = await client.post(f"/jobs/{job_id}/cancel", headers=key)
    assert resp.is_success, resp.text
    assert (await _job(client, key, job_id))["status"] == "cancelled"


def _dataset_result(body: dict) -> dict:
    [result] = [r for r in body["results"] if r["dataset_key"] == _DATASET]
    return result


def _map_result(body: dict) -> dict:
    [result] = [m for m in body["maps"] if m["map_key"] == _MAP]
    for message in result["messages"]:
        assert isinstance(message["code"], str)
        assert isinstance(message["message"], str)
        assert message["severity"] in ("error", "warning", "info")
    return result


def _absolute_http(url: object) -> bool:
    return isinstance(url, str) and url.startswith(("http://", "https://"))


async def test_capabilities_answer_what_geolibre_gates_publishing_on(
    client: AsyncClient, editor_auth_header
):
    key = await _publish_key(client, editor_auth_header)

    resp = await client.get("/capabilities", headers=key)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["publish_contract"] >= 2
    basemaps = {b["id"]: b["name"] for b in body["basemaps"]}
    assert all(isinstance(name, str) for name in basemaps.values())
    # matchBasemap names an OpenFreeMap style as `openfreemap-<style>`.
    assert "openfreemap-positron" in basemaps
    assert body["upload"]["max_file_size_bytes"] > 0
    # publicationIntent sends the last status, or the first when metadata is
    # required.
    assert body["status_order"][-1] == "published"
    assert all(isinstance(status, str) for status in body["status_order"])
    assert isinstance(body["flags"]["require_metadata_for_publish"], bool)
    assert isinstance(body["flags"]["restrict_public_visibility"], bool)
    assert "upload" in body["me"]["permissions"]


async def test_a_geolibre_publish_dry_runs_applies_and_resends_the_map(
    client: AsyncClient, editor_auth_header, test_db_session, clean_tables
):
    key = await _publish_key(client, editor_auth_header)

    # Dry run: upload for validation, check, then cancel the upload.
    dry_job = await _upload(client, key)
    dry = await _apply(client, key, _manifest(dry_run=True, upload_job=dry_job))
    assert _dataset_result(dry)["action"] == "create"
    assert _map_result(dry)["action"] != "error"
    await _cancel(client, key, dry_job)

    # Publish: the map waits on the dataset's ingest with A052 only.
    job_id = await _upload(client, key)
    first = await _apply(client, key, _manifest(dry_run=False, upload_job=job_id))
    entry = _dataset_result(first)
    assert entry["action"] == "create"
    # A job id other than its own upload's makes GeoLibre cancel that upload.
    assert entry["job_id"] == job_id
    waiting = _map_result(first)
    assert waiting["action"] == "error"
    errors = [m for m in waiting["messages"] if m["severity"] == "error"]
    assert errors and {(m["code"], m["layer"]) for m in errors} == {("A052", _LAYER)}
    assert (await _job(client, key, job_id))["status"] in ("pending", "running")

    owner = uuid.UUID((await client.get("/auth/me/", headers=key)).json()["id"])
    dataset_id = await _complete(
        test_db_session, uuid.UUID(job_id), owner, visibility="private"
    )
    done = await _job(client, key, job_id)
    assert (done["status"], done["dataset_id"]) == ("complete", str(dataset_id))

    # The map alone, once its dataset exists.
    resent = await _apply(
        client, key, _manifest(dry_run=False, upload_job=None, map_only=True)
    )
    created = _map_result(resent)
    assert created["action"] == "create"
    assert not [m for m in created["messages"] if m["severity"] == "error"]
    assert isinstance(created["map_id"], str) and created["map_id"]
    assert _absolute_http(created["links"]["viewer"])

    # Republish from a new session: the same bytes again under the same keys.
    again = await _upload(client, key)
    republished = await _apply(client, key, _manifest(dry_run=False, upload_job=again))
    unchanged = _dataset_result(republished)
    assert unchanged["action"] == "skip"
    assert unchanged["job_id"] != again
    assert _absolute_http(unchanged["links"]["page"])
    updated = _map_result(republished)
    assert updated["action"] in ("update", "skip")
    assert updated["map_id"] == created["map_id"]
    await _cancel(client, key, again)

    # Republish within the session: the unchanged layer is not uploaded and
    # the map names its dataset by key.
    reused = await _apply(
        client, key, _manifest(dry_run=False, upload_job=None, map_only=True)
    )
    assert reused["results"] == []
    same = _map_result(reused)
    assert same["action"] in ("update", "skip")
    assert same["map_id"] == created["map_id"]
