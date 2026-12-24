"""`geolens arcgis migrate`: the import_file action against a fake portal and GeoLens."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from geolens_cli import arcgis_migrate as migrate

from . import arcgis_fake
from . import test_arcgis_migrate_layers as layers
from .arcgis_fake import (
    D3,
    NO_FILE_PAGE,
    PORTAL,
    FakePortal,
    item_data_path,
    portal_routes,
)
from .test_arcgis_migrate_layers import (
    _migrate,
    _problem,
    _state,
    _uuid,
    _write_plan,
    dataset_id,
)

geolens = layers.geolens
quick = layers.quick

PUBLIC = {"sharing": {"access": "public", "groups": []}}
CSV = b"name,lat,lon\nA,1.0,2.0\nB,3.0,4.0\n"
UPLOAD = "POST /ingest/upload"


class FakeFiles:
    """Upload, preview, commit and job routes for file imports."""

    def __init__(self, fake, *, layer_names: list[str] | None = None) -> None:
        self.fake = fake
        self.layer_names = layer_names
        # What the preview says of attachments; {} is a server that says nothing.
        self.omitted: dict[str, bool | None] = {}
        self.uploads: list[bytes] = []
        self.commits: dict[str, dict] = {}
        self.fan_outs: list[dict] = []
        self.fanned: set[str] = set()
        self.job_status: dict[str, str] = {}
        self.upload_refusal: tuple | None = None
        self.helper = layers.FakeImport(fake, [])
        fake.routes[UPLOAD] = self.upload

    def upload(self, seen):
        if self.upload_refusal:
            return self.upload_refusal
        self.uploads.append(seen.body)
        job = _uuid("0f", f"{len(self.uploads):02d}")
        self.fake.routes[f"POST /ingest/preview/{job}"] = lambda s, j=job: self.preview(
            j
        )
        self.fake.routes[f"POST /ingest/commit/{job}"] = lambda s, j=job: self.commit(
            j, s
        )
        self.fake.routes[f"POST /ingest/commit-fan-out/{job}"] = lambda s, j=job: (
            self.fan_out(j, s)
        )
        self.fake.routes[f"GET /jobs/{job}"] = lambda s, j=job: self.job(j)
        return (201, {"job_id": job, "message": "ok", "status": "pending"})

    def preview(self, job: str):
        body = {
            "job_id": job,
            "source_filename": "f",
            "columns": [],
            "crs": 4326,
            "geometry_type": "Point",
            "feature_count": 2,
            "sample_rows": [],
            "layer_name": "f",
            **self.omitted,
        }
        if self.layer_names:
            body["layers"] = [{"name": n} for n in self.layer_names]
        return body

    def commit(self, job: str, seen):
        if job in self.commits:
            return (400, _problem(400, "Job already processed"))
        self.commits[job] = seen.json()
        self.helper._serve_dataset(dataset_id(job))
        # The dataset takes the commit's title and visibility, as on the server.
        self.helper.fields.setdefault(dataset_id(job), {}).update(
            title=seen.json()["title"], visibility=seen.json()["visibility"]
        )
        return (202, {"job_id": job, "status": "pending", "message": "queued"})

    def fan_out(self, job: str, seen):
        self.fan_outs.append(seen.json())
        self.fanned.add(job)
        results = []
        for layer in seen.json()["layers"]:
            name = layer["layer_name"]
            self.helper._serve_dataset(dataset_id(name))
            # A fan-out sends no visibility, and a fresh import has no writer.
            self.helper.fields.setdefault(dataset_id(name), {}).update(
                title=layer["title"], updated_by=None
            )
            child = _uuid("0e", name)
            # The dataset appears when the queued job runs, as on the server.
            self.fake.routes[f"GET /jobs/{child}"] = lambda s, c=child, n=name: (
                self.helper.job(c, n, None)
            )
            results.append(
                {
                    "layer_name": name,
                    "status": "queued",
                    "new_job_id": child,
                    "dataset_id": None,
                }
            )
        return (202, {"fan_out_id": job, "results": results})

    def job(self, job: str) -> dict:
        reply = self.helper.job(job, job, None)
        if self.layer_names:
            # The upload job of a multi-layer file is only ever fanned out.
            reply.update(
                status=self.job_status.get(
                    job, "fanned_out" if job in self.fanned else "pending"
                ),
                dataset_id=None,
            )
        return reply


def _limit_settings(megabytes: int) -> dict:
    setting = {
        "key": "upload_max_size_mb",
        "value": megabytes,
        "source": "default",
        "label": "Upload limit",
    }
    return {"env_only": False, "tabs": {"uploads": [setting]}}


@pytest.fixture(autouse=True)
def private_tempdir(tmp_path, monkeypatch):
    """Downloads go to a directory of this test, which must be empty at the end."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    yield scratch
    assert list(scratch.iterdir()) == []


@pytest.fixture
def portal(monkeypatch) -> FakePortal:
    portal = FakePortal(portal_routes({item_data_path(D3): CSV}))
    monkeypatch.setattr(migrate, "build_opener", lambda: portal)
    return portal


def _plan(tmp_path: Path, *, public: bool = True, **row: object) -> Path:
    rows = {D3: {**(PUBLIC if public else {}), **row}}
    return _write_plan(tmp_path, rows=rows)


def test_a_public_csv_is_downloaded_uploaded_and_committed(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert files.uploads and CSV in files.uploads[0]
    [job] = files.commits
    assert files.commits[job]["title"] == "Inspections"
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "done"
    assert entry["dataset_ids"] == [dataset_id(job)]
    assert entry["layer_jobs"] == {}
    # A public file is downloaded without a credential, from the portal only.
    [request] = portal.requests_to(item_data_path(D3))
    assert "x-esri-authorization" not in request.headers
    assert {urlsplit(s.url).hostname for s in portal.seen} == {
        urlsplit(PORTAL).hostname
    }


@pytest.mark.parametrize("earlier", ["export_only", "skip"])
def test_a_finished_item_whose_action_became_an_import_is_imported(
    runner, tmp_path, geolens, portal, earlier
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)

    def set_action(action: str) -> None:
        plan = json.loads(plan_file.read_text())
        for item in plan["items"]:
            if item["id"] == D3:
                item["action"] = action
        plan_file.write_text(json.dumps(plan))

    set_action(earlier)
    assert _migrate(runner, plan_file, "--only", D3)[0].exit_code == 0
    assert not files.uploads
    state_file = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(state_file.read_text())
    state["items"][D3]["stale"] = ["export failed: HTTP 500"]
    state_file.write_text(json.dumps(state))
    set_action("import_file")

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    [job] = files.commits
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "done" and entry["dataset_ids"] == [dataset_id(job)]
    assert entry["export"] is None and entry["stale"] == []

    _migrate(runner, plan_file, "--only", D3)
    assert len(files.commits) == 1


def test_a_skipped_import_of_an_exported_item_keeps_its_export_record(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] == D3:
            item["action"] = "export_only"
    plan_file.write_text(json.dumps(plan))
    assert _migrate(runner, plan_file, "--only", D3)[0].exit_code == 0
    exported = _state(plan_file)["items"][D3]["export"]
    assert exported
    for item in plan["items"]:
        if item["id"] == D3:
            item["action"] = "import_file"
    plan_file.write_text(json.dumps(plan))
    geolens.routes["GET /settings/all/"] = _limit_settings(1)
    portal.routes[item_data_path(D3)] = b"x" * (2 * 1024 * 1024)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "skipped" and not files.uploads
    assert entry["export"] == exported


def test_a_private_file_is_downloaded_with_the_token(runner, tmp_path, geolens, portal):
    FakeFiles(geolens)
    plan_file = _plan(tmp_path, public=False)
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(runner, plan_file, "--only", D3, "--token", token)

    assert result.exit_code == 0, result.output
    [request] = portal.requests_to(item_data_path(D3))
    assert request.headers["x-esri-authorization"] == f"Bearer {token}"
    assert token not in result.output


def test_a_csv_without_a_geometry_column_is_noted_as_a_table(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    preview = files.preview
    files.preview = lambda job: {**preview(job), "geometry_type": None}
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert "imported as a table" in _state(plan_file)["items"][D3]["notes"][0]


def test_detected_coordinate_columns_ride_the_commit(runner, tmp_path, geolens, portal):
    files = FakeFiles(geolens)
    preview = files.preview
    files.preview = lambda job: {
        **preview(job),
        "geometry_type": None,
        "detected_geometry_columns": {"x_column": "lon", "y_column": "lat"},
    }
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    [body] = files.commits.values()
    assert body["x_column"] == "lon" and body["y_column"] == "lat"


def test_the_commit_names_the_item_and_its_portal(runner, tmp_path, geolens, portal):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    [body] = files.commits.values()
    assert (body["item_id"], body["portal_url"]) == (D3, PORTAL)


def test_a_fan_out_names_the_item_and_its_portal(runner, tmp_path, geolens, portal):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    [request] = files.fan_outs
    assert (request["item_id"], request["portal_url"]) == (D3, PORTAL)


def test_a_file_over_the_instance_limit_is_skipped_with_its_size(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    geolens.routes["GET /settings/all/"] = _limit_settings(1)
    plan_file = _plan(tmp_path, size_bytes=5 * 1024 * 1024)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "skipped"
    assert "5.0 MB" in entry["notes"][0] and "1.0 MB" in entry["notes"][0]
    assert not files.uploads and not portal.requests_to(item_data_path(D3))


def test_a_download_over_the_limit_is_skipped(runner, tmp_path, geolens, portal):
    files = FakeFiles(geolens)
    geolens.routes["GET /settings/all/"] = _limit_settings(1)
    portal.routes[item_data_path(D3)] = b"x" * (2 * 1024 * 1024)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "skipped" and "upload limit" in entry["notes"][0]
    assert not files.uploads


def test_a_quota_refusal_fails_the_item_with_the_quota(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    files.upload_refusal = (
        413,
        _problem(413, "Storage quota exceeded: used 9 of 10 bytes (adding 5 bytes)"),
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "failed" and "Storage quota exceeded" in entry["error"]


@pytest.mark.parametrize("layer_names", [None, ["Roads", "Parcels"]])
def test_a_dataset_cap_refusal_at_the_commit_is_reported_as_quota(
    runner, tmp_path, geolens, portal, layer_names
):
    files = FakeFiles(geolens, layer_names=layer_names)
    refusal = (422, _problem(422, "Dataset quota exceeded: 5 of 5 datasets used"))
    files.commit = lambda job, seen: refusal
    files.fan_out = lambda job, seen: refusal
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert len(files.uploads) == 1
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "failed" and "5 of 5 datasets used" in entry["error"]
    assert _follow_ups(plan_file, "quota") == [D3]
    assert _follow_ups(plan_file, "failed") == []


def test_a_multi_layer_file_becomes_one_dataset_per_layer(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    [request] = files.fan_outs
    assert [layer["layer_name"] for layer in request["layers"]] == ["Roads", "Parcels"]
    assert not files.commits
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("Roads"), dataset_id("Parcels")]


def test_a_rerun_after_a_lost_commit_answer_does_not_upload_again(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    commit = files.commit
    broken = {"on": True}

    def flaky(job, seen):
        reply = commit(job, seen)
        return (500, _problem(500, "gateway lost")) if broken["on"] else reply

    files.commit = flaky
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][D3]["layer_jobs"]

    broken["on"] = False
    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1
    assert _state(plan_file)["items"][D3]["status"] == "done"


def test_a_feature_collection_under_an_older_plan_is_exported_not_uploaded(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = {"layers": [{"featureSet": {"features": []}}]}
    plan_file = _plan(tmp_path, type="Feature Collection")
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] == D3:
            item["type"] = "Feature Collection"
            item["action"] = "import_file"
    plan_file.write_text(json.dumps(plan))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "done"
    assert not files.uploads
    assert (tmp_path / "export" / "feature-collection" / D3 / "item.json").exists()


def test_a_portal_error_envelope_in_a_200_body_fails_the_item(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = {
        "error": {"code": 403, "message": "You do not have permission"}
    }
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "permission" in _state(plan_file)["items"][D3]["error"]


def test_a_rejected_token_stops_the_run_and_is_redacted(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    token = secrets.token_urlsafe(16)
    portal.routes[item_data_path(D3)] = (498, {"error": {"code": 498}})
    plan_file = _plan(tmp_path, public=False)

    result, payload = _migrate(runner, plan_file, "--only", D3, "--token", token)

    assert result.exit_code == 1
    assert "fresh token" in payload["stopped"]
    raw = (plan_file.parent / "arcgis-migration-state.json").read_text()
    assert token not in raw and token not in result.output


def test_the_temporary_download_directory_is_removed(
    runner, tmp_path, geolens, portal, monkeypatch
):
    FakeFiles(geolens)
    seen: list[Path] = []
    real = migrate_files_upload()

    def spy(ctx, path, title):
        seen.append(path)
        return real(ctx, path, title)

    monkeypatch.setattr("geolens_cli.arcgis_migrate_files._upload", spy)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert seen and not seen[0].exists() and not seen[0].parent.exists()


def migrate_files_upload():
    from geolens_cli import arcgis_migrate_files

    return arcgis_migrate_files._upload


def test_a_portal_ignoring_the_token_header_gets_it_as_a_form_field(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    token = secrets.token_urlsafe(16)
    portal.routes[item_data_path(D3)] = [(499, {"error": {"code": 499}}), CSV]
    plan_file = _plan(tmp_path, public=False)

    result, _ = _migrate(runner, plan_file, "--only", D3, "--token", token)

    assert result.exit_code == 0, result.output
    first, second = portal.requests_to(item_data_path(D3))
    assert first.method == "GET" and second.method == "POST"
    assert second.params["token"] == token
    assert "x-esri-authorization" not in second.headers


def test_a_password_token_is_renewed_when_the_download_is_rejected(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = [(498, {"error": {"code": 498}}), CSV]
    plan_file = _plan(tmp_path, public=False)

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        D3,
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": secrets.token_urlsafe(8)},
    )

    assert result.exit_code == 0, result.output
    assert len(portal.requests_to("generateToken")) == 2
    assert len(portal.requests_to(item_data_path(D3))) == 2


def test_a_redirect_from_the_portal_fails_the_item(runner, tmp_path, geolens, portal):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = (302, b"", {"Location": "https://evil.example"})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "redirect" in _state(plan_file)["items"][D3]["error"]
    assert not files.uploads
    assert {urlsplit(s.url).hostname for s in portal.seen} == {
        urlsplit(PORTAL).hostname
    }


def test_the_temporary_directory_is_removed_after_a_failed_upload(
    runner, tmp_path, geolens, portal, monkeypatch
):
    files = FakeFiles(geolens)
    files.upload_refusal = (413, _problem(413, "Storage quota exceeded"))
    seen: list[Path] = []
    real = migrate_files_upload()

    def spy(ctx, path, title):
        seen.append(path)
        return real(ctx, path, title)

    monkeypatch.setattr("geolens_cli.arcgis_migrate_files._upload", spy)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert seen and not seen[0].parent.exists()


def test_a_layer_geolens_cannot_queue_is_noted_and_the_rest_import(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    fan_out = files.fan_out

    def partial(job, seen):
        status, body = fan_out(job, seen)
        body["results"][1].update(status="failed", new_job_id=None, error="bad layer")
        return status, body

    files.fan_out = partial
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("Roads")]
    assert "Parcels: bad layer" in entry["notes"][-1]


def test_a_private_feature_collection_is_exported_with_a_token(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = {"layers": [{"featureSet": {"features": []}}]}
    plan_file = _plan(tmp_path, public=False)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] == D3:
            item["type"] = "Feature Collection"
            item["action"] = "import_file"
    plan_file.write_text(json.dumps(plan))

    result, _ = _migrate(runner, plan_file, "--only", D3, "--token", "token-value-1234")

    assert result.exit_code == 0, result.output
    assert _state(plan_file)["items"][D3]["status"] == "done"


def test_a_geojson_that_starts_like_an_error_envelope_is_saved_whole(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    body = (
        b'{"error": "kept", "type": "FeatureCollection", "features": []}' + b" " * 70000
    )
    portal.routes[item_data_path(D3)] = body
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert body in files.uploads[0]


def test_a_fan_out_interrupted_while_waiting_does_not_upload_again(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    child = _uuid("0e", "Parcels")
    _migrate(runner, plan_file, "--only", D3)
    state = _state(plan_file)
    entry = state["items"][D3]
    entry.update(
        status="failed", layer_datasets={}, layer_jobs={"layer:Parcels": child}
    )
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1
    assert _state(plan_file)["items"][D3]["dataset_ids"] == [dataset_id("Parcels")]


def test_a_fan_out_child_recovered_from_the_state_has_no_title_record(
    runner, tmp_path, geolens, portal
):
    """The fan-out's stored titles may be masked, so a child pinned on a rerun is recorded as unknown and its title kept rather than renamed."""
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    state = _state(plan_file)
    entry = state["items"][D3]
    entry.update(
        status="failed",
        layer_datasets={},
        layer_jobs={"layer:Parcels": _uuid("0e", "Parcels")},
        title_baseline={},
        last_update={},
    )
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    plan = json.loads(plan_file.read_text())
    next(i for i in plan["items"] if i["id"] == D3)["target"]["title"] = "Renamed"
    plan_file.write_text(json.dumps(plan))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    parcels = dataset_id("Parcels")
    assert files.helper.fields[parcels]["title"] == "Inspections - Parcels"
    assert _state(plan_file)["items"][D3]["title_baseline"][parcels] == {}


def test_a_public_file_is_downloaded_with_a_supplied_token(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    token = secrets.token_urlsafe(16)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3, "--token", token)

    assert result.exit_code == 0, result.output
    [request] = portal.requests_to(item_data_path(D3))
    assert request.headers["x-esri-authorization"] == f"Bearer {token}"


def test_a_file_with_more_layers_than_one_fan_out_takes_is_skipped(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=[f"L{n}" for n in range(51)])
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "skipped" and "51 layers" in entry["notes"][0]
    assert not files.fan_outs


def test_a_resumed_partial_fan_out_keeps_its_layer_notes(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    fan_out = files.fan_out

    def partial(job, seen):
        status, body = fan_out(job, seen)
        body["results"][1].update(status="failed", new_job_id=None, error="bad layer")
        return status, body

    files.fan_out = partial
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    state = _state(plan_file)
    state["items"][D3]["status"] = "failed"
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1
    assert "Parcels: bad layer" in _state(plan_file)["items"][D3]["notes"][-1]


def test_a_retry_keeps_the_layer_title_and_note_after_a_failed_target_update(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    fan_out = files.fan_out
    roads = f"PATCH /datasets/{dataset_id('Roads')}"
    failing = {"on": True}

    def partial(job, seen):
        status, body = fan_out(job, seen)
        body["results"][1].update(status="failed", new_job_id=None, error="bad layer")
        served = geolens.routes[roads]
        geolens.routes[roads] = lambda s: (
            (500, _problem(500, "database unavailable")) if failing["on"] else served(s)
        )
        return status, body

    files.fan_out = partial
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 1

    failing["on"] = False
    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert "Parcels: bad layer" in entry["notes"][-1]
    titles = [
        s.json()["title"]
        for s in geolens.seen
        if s.method == "PATCH"
        and s.url.endswith(dataset_id("Roads"))
        and "title" in s.json()
    ]
    assert titles[-1] == "Inspections - Roads"


def test_a_child_job_that_fails_while_resuming_is_noted(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    state = _state(plan_file)
    entry = state["items"][D3]
    parcels = _uuid("0e", "Parcels")
    roads = _uuid("0e", "Roads")
    entry.update(
        status="failed",
        layer_datasets={},
        layer_jobs={"layer:Roads": roads, "layer:Parcels": parcels},
        notes=[],
    )
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    geolens.routes[f"GET /jobs/{parcels}"] = files.helper.job(
        parcels, "Parcels", "boom"
    )

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("Roads")]
    assert "boom" in entry["notes"][-1]


def test_a_failed_target_update_on_resume_does_not_lose_the_dataset(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    commit = files.commit
    lost = {"on": True}

    def flaky(job, seen):
        reply = commit(job, seen)
        return (500, _problem(500, "gateway lost")) if lost["on"] else reply

    files.commit = flaky
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    lost["on"] = False
    [job] = files.commits
    patch = f"PATCH /datasets/{dataset_id(job)}"
    served = geolens.routes[patch]
    geolens.routes[patch] = (500, _problem(500, "database unavailable"))
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][D3]["dataset_ids"] == [dataset_id(job)]

    geolens.routes[patch] = served
    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1


def _edit_title(files: FakeFiles, dataset: str) -> None:
    files.helper.fields[dataset].update(
        title="Edited in GeoLens",
        updated_at="2026-10-02T00:00:00Z",
        updated_by=layers.OPERATOR,
    )


@pytest.mark.parametrize("change", ["edit", "rename"])
@pytest.mark.parametrize("layer_names", [None, ["Roads", "Rivers"]])
def test_a_file_resume_keeps_an_edited_title_and_takes_a_rename(
    runner, tmp_path, geolens, portal, layer_names, change
):
    """The title a file's commit or fan-out gave each dataset is recorded, so a resume keeps an edit made after the pass failed and still gives an unedited dataset the plan's new title."""
    files = FakeFiles(geolens, layer_names=layer_names)
    serve = files.helper._serve_dataset

    def serve_then_break_keywords(dataset):
        serve(dataset)
        broken = (500, _problem(500, "database unavailable"))
        geolens.routes[f"POST /records/{dataset}/keywords/"] = broken

    files.helper._serve_dataset = serve_then_break_keywords
    plan_file = _plan(tmp_path, tags=["inspections"])
    assert _migrate(runner, plan_file, "--only", D3)[0].exit_code == 1
    datasets = _state(plan_file)["items"][D3]["dataset_ids"]
    if change == "edit":
        _edit_title(files, datasets[0])
    else:
        plan = json.loads(plan_file.read_text())
        next(i for i in plan["items"] if i["id"] == D3)["target"]["title"] = "Renamed"
        plan_file.write_text(json.dumps(plan))
    files.helper._serve_dataset = serve
    for dataset in datasets:
        serve(dataset)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    title = files.helper.fields[datasets[0]]["title"]
    if change == "edit":
        assert title == "Edited in GeoLens"
        note = f"kept the title dataset {datasets[0]} has in GeoLens, not the plan's"
        assert _state(plan_file)["items"][D3]["notes"].count(note) == 1
    else:
        assert title.startswith("Renamed")


@pytest.mark.parametrize("change", ["edit", "plan"])
@pytest.mark.parametrize("layer_names", [None, ["Roads", "Rivers"]])
def test_a_file_resume_keeps_an_edited_visibility_and_takes_the_plans(
    runner, tmp_path, geolens, portal, layer_names, change
):
    """The visibility a file's commit, or the write after its fan-out, gave each dataset is recorded, so a resume keeps one edited after the pass failed and still gives an unedited dataset the plan's new visibility."""
    files = FakeFiles(geolens, layer_names=layer_names)
    serve = files.helper._serve_dataset

    def serve_then_break_keywords(dataset):
        serve(dataset)
        broken = (500, _problem(500, "database unavailable"))
        geolens.routes[f"POST /records/{dataset}/keywords/"] = broken

    files.helper._serve_dataset = serve_then_break_keywords
    plan_file = _plan(tmp_path, tags=["inspections"])
    assert _migrate(runner, plan_file, "--only", D3)[0].exit_code == 1
    entry = _state(plan_file)["items"][D3]
    datasets = entry["dataset_ids"]
    assert entry["visibility"] == dict.fromkeys(datasets, "public")
    if change == "edit":
        files.helper.fields[datasets[0]].update(
            visibility="internal",
            updated_at="2026-10-02T00:00:00Z",
            updated_by=layers.OPERATOR,
        )
    else:
        plan = json.loads(plan_file.read_text())
        target = next(i for i in plan["items"] if i["id"] == D3)["target"]
        target["visibility"] = "private"
        plan_file.write_text(json.dumps(plan))
    files.helper._serve_dataset = serve
    for dataset in datasets:
        serve(dataset)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    note = layers.session.kept_visibility_note(datasets[0])
    if change == "edit":
        assert files.helper.fields[datasets[0]]["visibility"] == "internal"
        assert entry["notes"].count(note) == 1
        assert entry["visibility"] == dict.fromkeys(datasets, "public")
    else:
        held = {files.helper.fields[d]["visibility"] for d in datasets}
        assert held == {"private"} and note not in entry["notes"]
        assert entry["visibility"] == dict.fromkeys(datasets, "private")


def test_a_recovered_file_job_keeps_a_title_edited_after_its_lost_commit(
    runner, tmp_path, geolens, portal
):
    """A commit whose answer was lost records no title, so the rerun keeps one that differs from the plan's."""
    files = FakeFiles(geolens)
    commit = files.commit
    files.commit = lambda job, seen: (commit(job, seen), (500, _problem(500, "lost")))[
        1
    ]
    plan_file = _plan(tmp_path)
    assert _migrate(runner, plan_file, "--only", D3)[0].exit_code == 1
    files.commit = commit
    [job] = files.commits
    _edit_title(files, dataset_id(job))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1
    assert files.helper.fields[dataset_id(job)]["title"] == "Edited in GeoLens"


def test_an_error_envelope_arriving_in_small_reads_is_still_detected(
    runner, tmp_path, geolens, portal, monkeypatch
):
    files = FakeFiles(geolens)
    monkeypatch.setattr(
        arcgis_fake._Response, "read1", lambda self, size=-1: self._buffer.read1(3)
    )
    portal.routes[item_data_path(D3)] = {
        "error": {"code": 403, "message": "You do not have permission"}
    }
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "permission" in _state(plan_file)["items"][D3]["error"]
    assert not files.uploads


SIGNED = "X-Amz-Security-Token=SIGNEDSECRET123&X-Amz-Signature=SIGSECRET456&k=PLAINQUERYSECRET"
STORAGE_PATH = "/itemdata/org/file.csv"


def _redirect(location: str) -> tuple:
    return (302, b"", {"Location": location})


def _storage(host: str = "www.arcgis.com", scheme: str = "https") -> str:
    return f"{scheme}://{host}{STORAGE_PATH}?{SIGNED}"


def _assert_no_query_anywhere(plan_file: Path, result) -> None:
    for secret in ("SIGNEDSECRET123", "SIGSECRET456", "PLAINQUERYSECRET"):
        assert secret not in result.output
        for path in plan_file.parent.rglob("arcgis-migration-state.json"):
            assert secret not in path.read_text()


def test_a_download_follows_one_redirect_to_arcgis_storage_without_credentials(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    token = secrets.token_urlsafe(16)
    portal.routes[item_data_path(D3)] = _redirect(_storage())
    portal.routes[STORAGE_PATH] = CSV
    plan_file = _plan(tmp_path, public=False)

    result, _ = _migrate(runner, plan_file, "--only", D3, "--token", token)

    assert result.exit_code == 0, result.output
    assert CSV in files.uploads[0]
    [first] = portal.requests_to(item_data_path(D3))
    [second] = portal.requests_to(STORAGE_PATH)
    assert first.headers["x-esri-authorization"] == f"Bearer {token}"
    assert second.method == "GET" and second.body == ""
    assert not {"x-esri-authorization", "authorization", "cookie", "referer"} & set(
        second.headers
    )
    assert urlsplit(second.url).hostname == "www.arcgis.com"
    _assert_no_query_anywhere(plan_file, result)


@pytest.mark.parametrize("host", ["org.maps.arcgis.com", urlsplit(PORTAL).hostname])
def test_arcgis_subdomains_and_the_portal_host_are_allowed_targets(
    runner, tmp_path, geolens, portal, host
):
    FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(_storage(host))
    portal.routes[STORAGE_PATH] = CSV
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    "target",
    [
        _storage("evil.example"),
        _storage("evilarcgis.com"),
        _storage("arcgis.com.evil.example"),
        _storage("www.arcgis.com", scheme="http"),
        _storage("user@www.arcgis.com"),
        _storage("www.arcgis.com:8443"),
    ],
)
def test_other_redirect_targets_are_refused_without_naming_the_query(
    runner, tmp_path, geolens, portal, target
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(target)
    portal.routes[STORAGE_PATH] = CSV
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "redirect" in _state(plan_file)["items"][D3]["error"]
    assert not files.uploads
    assert not portal.requests_to(STORAGE_PATH)
    _assert_no_query_anywhere(plan_file, result)


def test_a_second_redirect_is_refused(runner, tmp_path, geolens, portal):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(_storage())
    portal.routes[STORAGE_PATH] = _redirect(_storage("www.arcgis.com"))
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert len(portal.requests_to(STORAGE_PATH)) == 1
    assert not files.uploads
    _assert_no_query_anywhere(plan_file, result)


def test_a_failure_on_the_storage_hop_does_not_leak_its_query(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(_storage())
    portal.routes[STORAGE_PATH] = (403, b"denied")
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    error = _state(plan_file)["items"][D3]["error"]
    assert error.endswith(f"from www.arcgis.com{STORAGE_PATH}")
    _assert_no_query_anywhere(plan_file, result)


def test_the_size_limit_applies_to_a_redirected_body(runner, tmp_path, geolens, portal):
    files = FakeFiles(geolens)
    geolens.routes["GET /settings/all/"] = _limit_settings(1)
    portal.routes[item_data_path(D3)] = _redirect(_storage())
    portal.routes[STORAGE_PATH] = b"x" * (2 * 1024 * 1024)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert _state(plan_file)["items"][D3]["status"] == "skipped"
    assert not files.uploads


def test_a_layer_named_like_the_single_file_marker_is_still_imported(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens, layer_names=["file", "Parcels"])
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("file"), dataset_id("Parcels")]
    assert entry["layer_jobs"] == {}


def _truncated(body: bytes, declared: int) -> tuple:
    return (200, body, {"Content-Length": str(declared)})


def test_a_download_that_ends_early_is_retried_and_never_imported(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _truncated(CSV[:10], len(CSV))
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "ended after 10 of" in _state(plan_file)["items"][D3]["error"]
    assert len(portal.requests_to(item_data_path(D3))) == 3
    assert not files.uploads


def test_a_download_cut_short_once_succeeds_on_the_retry(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = [
        _truncated(CSV[:10], len(CSV)),
        _truncated(CSV, len(CSV)),
    ]
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert CSV in files.uploads[0]


def test_a_redirected_download_that_ends_early_is_never_imported(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(_storage())
    portal.routes[STORAGE_PATH] = _truncated(CSV[:10], len(CSV))
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert not files.uploads
    _assert_no_query_anywhere(plan_file, result)


def test_a_resumed_csv_commit_still_carries_its_coordinate_columns(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    preview = files.preview
    files.preview = lambda job: {
        **preview(job),
        "geometry_type": None,
        "detected_geometry_columns": {"x_column": "lon", "y_column": "lat"},
    }
    commit = files.commit
    lost = {"on": True}

    def flaky(job, seen):
        if lost["on"]:
            return (500, _problem(500, "gateway lost before the commit landed"))
        return commit(job, seen)

    files.commit = flaky
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][D3]["file_columns"] == {
        "x_column": "lon",
        "y_column": "lat",
    }

    lost["on"] = False
    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1
    [body] = files.commits.values()
    assert body["x_column"] == "lon" and body["y_column"] == "lat"


def test_a_same_host_redirect_to_the_portals_own_port_is_followed(
    runner, tmp_path, geolens, portal, monkeypatch
):
    FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    plan = json.loads(plan_file.read_text())
    plan["portal"]["url"] = "https://portal.example.org:7443/portal"
    plan_file.write_text(json.dumps(plan))
    inventory = plan_file.parent / "arcgis-inventory.json"
    report = json.loads(inventory.read_text())
    report["portal"]["url"] = plan["portal"]["url"]
    inventory.write_text(json.dumps(report))
    portal.routes[item_data_path(D3)] = _redirect(
        f"https://portal.example.org:7443{STORAGE_PATH}?{SIGNED}"
    )
    portal.routes[STORAGE_PATH] = CSV

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    "location", ["https://[::1/x?" + SIGNED, "https://www.arcgis.com:notaport/x"]
)
def test_a_malformed_redirect_target_fails_only_the_item(
    runner, tmp_path, geolens, portal, location
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(location)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "redirect" in _state(plan_file)["items"][D3]["error"]
    assert not files.uploads
    _assert_no_query_anywhere(plan_file, result)


def test_a_redirect_target_with_a_space_is_refused_without_naming_its_query(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(
        f"https://www.arcgis.com{STORAGE_PATH}?k=PLAINQUERYSECRET x"
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert not files.uploads
    assert not portal.requests_to(STORAGE_PATH)
    _assert_no_query_anywhere(plan_file, result)


def test_a_connection_error_on_the_storage_hop_does_not_name_its_url(
    runner, tmp_path, geolens, portal
):
    import http.client

    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _redirect(_storage())
    portal.routes[STORAGE_PATH] = http.client.InvalidURL(
        f"URL can't contain control characters: {_storage()!r}"
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert not files.uploads
    _assert_no_query_anywhere(plan_file, result)


def test_a_disk_error_is_reported_once_and_not_retried(
    runner, tmp_path, geolens, portal, monkeypatch
):
    files = FakeFiles(geolens)
    real_open = os.open

    def failing(path, flags, mode=0o777, **kwargs):
        if str(path).endswith(".csv"):
            raise OSError(28, "No space left on device")
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr("geolens_cli.arcgis_portal.os.open", failing)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "No space left" in _state(plan_file)["items"][D3]["error"]
    assert len(portal.requests_to(item_data_path(D3))) == 1
    assert not files.uploads


def test_retries_share_one_download_deadline(
    runner, tmp_path, geolens, portal, monkeypatch
):
    files = FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = _truncated(CSV[:10], len(CSV))
    seen = []
    real = migrate.PortalClient._download_once

    def spy(self, request, path, dest, max_bytes, **kwargs):
        seen.append(self._download_end)
        return real(self, request, path, dest, max_bytes, **kwargs)

    monkeypatch.setattr(migrate.PortalClient, "_download_once", spy)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert len(seen) == 3 and len(set(seen)) == 1
    assert not files.uploads


def test_a_download_over_an_existing_world_readable_file_ends_private(tmp_path):
    import stat

    from geolens_cli.arcgis_portal import PortalClient, Redactor

    portal_fake = FakePortal({"content/items/x/data": CSV})
    client = PortalClient(
        PORTAL, opener=portal_fake, redact=Redactor(), sleep=lambda seconds: None
    )
    dest = tmp_path / "data.csv"
    dest.write_text("old")
    dest.chmod(0o644)

    client.download("content/items/x/data", dest, None)

    assert dest.read_bytes() == CSV
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def _lose_the_fan_out_answer(files: FakeFiles, *, accepted: bool) -> None:
    """The server takes (or refuses) the fan-out, but the client never gets the
    reply."""
    fan_out = files.fan_out

    def lost(job, seen):
        if accepted:
            fan_out(job, seen)
        return (502, _problem(502, "gateway lost the answer"))

    files.fan_out = lost


def test_a_lost_fan_out_answer_does_not_upload_the_file_again(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    _lose_the_fan_out_answer(files, accepted=True)
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 5
    assert _state(plan_file)["items"][D3]["fan_out"]["layers"] == ["Roads", "Parcels"]

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert len(files.uploads) == 1
    error = _state(plan_file)["items"][D3]["error"]
    assert "answer was lost" in error and "'Inspections - Roads'" in error


def test_a_fan_out_the_server_never_accepted_is_sent_again_without_a_new_upload(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    real = files.fan_out
    _lose_the_fan_out_answer(files, accepted=False)
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 5

    files.fan_out = real
    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("Roads"), dataset_id("Parcels")]


def test_a_purged_child_job_is_noted_and_its_siblings_still_finish(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    state = _state(plan_file)
    entry = state["items"][D3]
    roads, parcels = _uuid("0e", "Roads"), _uuid("0e", "Parcels")
    entry.update(
        status="failed",
        layer_datasets={},
        dataset_ids=[],
        fan_out=None,
        layer_jobs={"layer:Roads": roads, "layer:Parcels": parcels},
        notes=[],
    )
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    geolens.routes[f"GET /jobs/{roads}"] = (404, _problem(404, "Job not found"))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("Parcels")]
    assert entry["layer_jobs"] == {}
    assert any("Roads: its import job is gone" in n for n in entry["notes"])
    assert len(files.uploads) == 1


def test_a_fan_out_whose_layers_all_failed_is_uploaded_afresh_on_rerun(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    fan_out = files.fan_out

    def nothing_queued(job, seen):
        status, body = fan_out(job, seen)
        for result in body["results"]:
            result.update(status="failed", new_job_id=None, error="bad layer")
        return status, body

    files.fan_out = nothing_queued
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][D3]["fan_out"] is None

    files.fan_out = fan_out
    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 2


@pytest.mark.parametrize("ended", ["cancelled", "failed"])
def test_a_fan_out_whose_upload_job_ended_without_children_is_uploaded_afresh(
    runner, tmp_path, geolens, portal, ended, monkeypatch
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    real = files.fan_out
    _lose_the_fan_out_answer(files, accepted=False)
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 5
    [parent] = [
        s.url.rsplit("/", 1)[-1] for s in geolens.seen if "/commit-fan-out/" in s.url
    ][:1]
    files.job_status[parent] = ended
    files.fan_out = real
    later = time.time() + 2 * 600
    monkeypatch.setattr("geolens_cli.arcgis_migrate_files._wall_clock", lambda: later)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 2
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("Roads"), dataset_id("Parcels")]


def _seed_child_jobs(plan_file: Path, **jobs: str) -> None:
    state = _state(plan_file)
    entry = state["items"][D3]
    entry.update(
        status="failed",
        layer_datasets={},
        dataset_ids=[],
        layer_jobs={f"layer:{name}": job for name, job in jobs.items()},
        notes=[],
    )
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))


def test_children_whose_jobs_are_all_gone_keep_the_fan_out_record(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    roads, parcels = _uuid("0e", "Roads"), _uuid("0e", "Parcels")
    _seed_child_jobs(plan_file, Roads=roads, Parcels=parcels)
    for job in (roads, parcels):
        geolens.routes[f"GET /jobs/{job}"] = (404, _problem(404, "Job not found"))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert _state(plan_file)["items"][D3]["fan_out"] is not None
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 1 and len(files.uploads) == 1


def test_children_that_all_failed_on_a_later_run_clear_the_fan_out_record(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    roads, parcels = _uuid("0e", "Roads"), _uuid("0e", "Parcels")
    _seed_child_jobs(plan_file, Roads=roads, Parcels=parcels)
    for job, name in ((roads, "Roads"), (parcels, "Parcels")):
        geolens.routes[f"GET /jobs/{job}"] = files.helper.job(job, name, "boom")

    result, _ = _migrate(runner, plan_file, "--only", D3)

    # The failed children are known, so the same run imports the file afresh.
    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 2
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == [dataset_id("Roads"), dataset_id("Parcels")]


def test_the_fan_out_record_is_cleared_in_the_save_that_drops_the_last_failed_child(
    runner, tmp_path, geolens, portal, monkeypatch
):
    from geolens_cli.arcgis_migrate_state import MigrationState

    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    roads = _uuid("0e", "Roads")
    state = _state(plan_file)
    state["items"][D3].update(
        status="failed",
        layer_datasets={},
        dataset_ids=[],
        layer_jobs={"layer:Roads": roads},
        notes=[],
    )
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state_path.write_text(json.dumps(state))
    geolens.routes[f"GET /jobs/{roads}"] = files.helper.job(roads, "Roads", "boom")
    real_save = MigrationState.save
    snapshots = []

    def save_then_stop(self):
        real_save(self)
        snapshots.append(json.loads(state_path.read_text())["items"][D3])
        raise KeyboardInterrupt

    monkeypatch.setattr(MigrationState, "save", save_then_stop)

    _migrate(runner, plan_file, "--only", D3)

    [first, *_] = snapshots
    assert first["layer_jobs"] == {} and first["fan_out"] is None


def test_an_unknown_child_outcome_survives_the_last_known_failure(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    roads, parcels = _uuid("0e", "Roads"), _uuid("0e", "Parcels")
    _seed_child_jobs(plan_file, Roads=roads, Parcels=parcels)
    geolens.routes[f"GET /jobs/{roads}"] = (404, _problem(404, "Job not found"))
    geolens.routes[f"GET /jobs/{parcels}"] = files.helper.job(
        parcels, "Parcels", "boom"
    )

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert _state(plan_file)["items"][D3]["fan_out"]["unknown"] is True
    assert len(files.uploads) == 1


def test_the_lost_answer_message_names_the_titles_that_were_sent(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    _lose_the_fan_out_answer(files, accepted=True)
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] == D3:
            item["target"]["title"] = "Renamed in the plan"
    plan_file.write_text(json.dumps(plan))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    error = _state(plan_file)["items"][D3]["error"]
    assert (
        "'Inspections - Roads'" in error
        and "'Renamed in the plan - Roads'" not in error
    )


def test_a_fan_out_still_inside_its_grace_is_not_uploaded_again(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    _lose_the_fan_out_answer(files, accepted=False)
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 5
    [parent] = [
        s.url.rsplit("/", 1)[-1] for s in geolens.seen if "/commit-fan-out/" in s.url
    ][:1]
    files.job_status[parent] = "failed"

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "may still be queuing" in _state(plan_file)["items"][D3]["error"]
    assert len(files.uploads) == 1
    assert _state(plan_file)["items"][D3]["fan_out"] is not None


def test_the_fan_out_grace_outlasts_the_request_timeout_and_the_servers_sweep():
    from geolens_cli._sdk_helpers import EXTENDED_REQUEST_TIMEOUT_SECONDS
    from geolens_cli.arcgis_migrate_files import FAN_OUT_SETTLE

    assert FAN_OUT_SETTLE > EXTENDED_REQUEST_TIMEOUT_SECONDS + 300


@pytest.mark.parametrize(("offset", "uploads"), [(-1, 1), (1, 2)])
def test_a_failed_parent_counts_as_childless_only_after_the_grace(
    runner, tmp_path, geolens, portal, monkeypatch, offset, uploads
):
    from geolens_cli.arcgis_migrate_files import FAN_OUT_SETTLE

    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    real = files.fan_out
    _lose_the_fan_out_answer(files, accepted=False)
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", D3)
    sent_at = _state(plan_file)["items"][D3]["fan_out"]["sent_at"]
    [parent] = [
        s.url.rsplit("/", 1)[-1] for s in geolens.seen if "/commit-fan-out/" in s.url
    ][:1]
    files.job_status[parent] = "failed"
    files.fan_out = real
    now = sent_at + FAN_OUT_SETTLE + offset
    monkeypatch.setattr("geolens_cli.arcgis_migrate_files._wall_clock", lambda: now)

    _migrate(runner, plan_file, "--only", D3)

    assert len(files.uploads) == uploads


def _write_state(plan_file: Path, **fields) -> None:
    plan = json.loads(plan_file.read_text())
    (plan_file.parent / "arcgis-migration-state.json").write_text(
        json.dumps(
            {
                "schema_version": "1",
                "portal_url": plan["portal"]["url"],
                "geolens_instance": layers.GEOLENS_INSTANCE,
                "items": {D3: {"status": "failed", **fields}},
            }
        )
    )


def test_a_private_file_that_resumes_without_a_download_needs_no_credential(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path, public=False)
    dataset = dataset_id("Inspections")
    files.helper._serve_dataset(dataset)
    _write_state(plan_file, layer_datasets={"file": dataset}, dataset_ids=[dataset])

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert not portal.requests_to(item_data_path(D3)) and not files.uploads


def test_a_private_file_that_must_be_downloaded_still_asks_for_a_credential(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    plan_file = _plan(tmp_path, public=False)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 2
    assert "not public" in result.output


def test_a_resumed_file_whose_job_is_gone_stops_for_a_credential_when_the_portal_wants_one(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path, public=False)
    gone = _uuid("0f", "99")
    geolens.routes[f"POST /ingest/preview/{gone}"] = (
        404,
        _problem(404, "Job not found"),
    )
    portal.routes[item_data_path(D3)] = lambda seen: (
        CSV
        if "x-esri-authorization" in seen.headers
        else (499, {"error": {"code": 499}})
    )
    _write_state(plan_file, pending_upload=gone)

    result, payload = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert "fresh token" in payload["stopped"]
    assert not files.uploads
    # The pending job was tried first (the resume branch), then found gone.
    assert [s for s in geolens.seen if s.url.endswith(f"/ingest/preview/{gone}")]


def test_a_failed_preview_is_retried_on_the_same_upload(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    real = files.preview
    broken = {"on": True}

    def flaky(job):
        if broken["on"]:
            return (500, _problem(500, "ogrinfo failed"))
        return real(job)

    files.preview = flaky
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", D3)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][D3]["pending_upload"]

    broken["on"] = False
    portal.seen.clear()
    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == 1
    assert not portal.requests_to(item_data_path(D3))
    assert _state(plan_file)["items"][D3]["pending_upload"] is None


def test_a_pending_upload_the_server_dropped_is_uploaded_afresh(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    gone = _uuid("0f", "98")
    geolens.routes[f"POST /ingest/preview/{gone}"] = (
        404,
        _problem(404, "Job not found"),
    )
    _write_state(plan_file, pending_upload=gone)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    # The dropped job is previewed first (404), and only then is the file
    # uploaded afresh.
    previews = [s.url for s in geolens.seen if "/ingest/preview/" in s.url]
    assert previews[0].endswith(f"/ingest/preview/{gone}") and len(previews) == 2
    assert len(files.uploads) == 1


@pytest.mark.parametrize("ended", ["cancelled", "failed"])
def test_a_pending_upload_the_sweep_ended_is_uploaded_afresh(
    runner, tmp_path, geolens, portal, ended
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    stale = _uuid("0f", "97")
    geolens.routes[f"POST /ingest/preview/{stale}"] = (
        400,
        _problem(400, f"Job already processed (status='{ended}')"),
    )
    _write_state(plan_file, pending_upload=stale)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    previews = [s.url for s in geolens.seen if "/ingest/preview/" in s.url]
    assert previews[0].endswith(f"/ingest/preview/{stale}") and len(previews) == 2
    assert len(files.uploads) == 1
    assert _state(plan_file)["items"][D3]["pending_upload"] is None


def test_a_preview_error_that_is_not_about_the_job_state_still_fails_the_item(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    broken = _uuid("0f", "96")
    geolens.routes[f"POST /ingest/preview/{broken}"] = (
        400,
        _problem(400, "Unsupported file type"),
    )
    _write_state(plan_file, pending_upload=broken)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    assert not files.uploads
    assert _state(plan_file)["items"][D3]["pending_upload"] == broken


CSV_URL = "https://data.example.com/inspections.csv"
BY_URL = {"url": CSV_URL, "size_bytes": 0}


def _by_url(portal: FakePortal) -> None:
    portal.routes[item_data_path(D3)] = NO_FILE_PAGE
    portal.routes[f"content/items/{D3}/resources"] = {"resources": [], "nextStart": -1}


def test_a_csv_added_by_url_is_planned_and_exported_as_a_reference(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    _by_url(portal)
    plan_file = _plan(tmp_path, **BY_URL, reason="added_by_url_no_file")
    [item] = [i for i in json.loads(plan_file.read_text())["items"] if i["id"] == D3]
    assert item["action"] == "export_only" and item["reason"] == "added_by_url_no_file"

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert not files.uploads
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "done" and entry["export"]["errors"] == []
    folder = plan_file.parent / "export" / "csv" / D3
    assert sorted(p.name for p in folder.iterdir()) == ["item.json"]
    index = (plan_file.parent / "export" / "INDEX.md").read_text()
    assert f"Points to {CSV_URL}" in index


@pytest.mark.parametrize(
    ("row", "data_reads"),
    [(BY_URL, 1), ({"size_bytes": None}, 2)],
    ids=["inventory", "portal_answer"],
)
def test_an_older_plan_importing_an_item_without_a_file_skips_it_with_its_record(
    runner, tmp_path, geolens, portal, row, data_reads
):
    files = FakeFiles(geolens)
    _by_url(portal)
    plan_file = _plan(tmp_path, **row)
    [item] = [i for i in json.loads(plan_file.read_text())["items"] if i["id"] == D3]
    assert item["action"] == "import_file"

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert not files.uploads and "rerun" not in result.output
    # An item the inventory shows has no file is exported without a download try.
    assert len(portal.requests_to(item_data_path(D3))) == data_reads
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "skipped" and entry["error"] is None
    assert "added by URL and has no file" in entry["notes"][0]
    assert "export_only" in entry["notes"][0]
    folder = plan_file.parent / "export" / "csv" / D3
    assert (folder / "item.json").exists()
    assert entry["export"]["path"] == f"export/csv/{D3}"


def test_any_other_500_on_the_file_fails_the_import_for_a_rerun(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    portal.routes[item_data_path(D3)] = (
        500,
        b"<html><title>Server Error</title></html>",
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "failed"
    assert "downloading the data file failed" in entry["error"]


def _interrupt(kind: str, files: FakeFiles, plan_file: Path, runner) -> None:
    """Leave *kind* recorded for D3, as a run stopped part way does."""
    if kind == "pinned_dataset":
        dataset = dataset_id("Inspections")
        files.helper._serve_dataset(dataset)
        _write_state(plan_file, layer_datasets={"file": dataset}, dataset_ids=[dataset])
        return
    name = {"pending_upload": "preview", "committed_job": "commit"}.get(kind, "fan_out")
    real = getattr(files, name)

    def lost(*args):
        # A commit lands before its answer is lost; the preview and the
        # fan-out are refused outright.
        if name == "commit":
            real(*args)
        return (502, _problem(502, "gateway lost the answer"))

    setattr(files, name, lost)
    # Only the preview starts nothing, so it fails the item and not the run.
    code = 1 if name == "preview" else 5
    assert _migrate(runner, plan_file, "--only", D3)[0].exit_code == code
    setattr(files, name, real)


@pytest.mark.parametrize(
    ("kind", "recorded", "uploads"),
    [
        ("pending_upload", "pending_upload", 1),
        ("committed_job", "layer_jobs", 1),
        ("fan_out", "fan_out", 1),
        ("pinned_dataset", "layer_datasets", 0),
    ],
)
def test_an_import_left_part_way_resumes_after_the_inventory_shows_a_url(
    runner, tmp_path, geolens, portal, kind, recorded, uploads
):
    files = FakeFiles(
        geolens, layer_names=["Roads", "Parcels"] if kind == "fan_out" else None
    )
    plan_file = _plan(tmp_path)
    _interrupt(kind, files, plan_file, runner)
    assert _state(plan_file)["items"][D3][recorded]
    inventory = plan_file.parent / "arcgis-inventory.json"
    report = json.loads(inventory.read_text())
    for row in report["items"]:
        if row["id"] == D3:
            row.update(BY_URL)
    inventory.write_text(json.dumps(report))
    _by_url(portal)
    reads = len(portal.requests_to(item_data_path(D3)))

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(portal.requests_to(item_data_path(D3))) == reads
    assert len(files.uploads) == uploads
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "done" and entry["export"] is None
    assert entry["dataset_ids"]


def _replan_as_added_by_url(runner, plan_file: Path, portal: FakePortal) -> None:
    """The portal now shows D3 was added by URL: a fresh inventory, merged into
    the plan with ``geolens arcgis plan`` as an operator would."""
    from geolens_cli.main import app

    inventory = plan_file.parent / "arcgis-inventory.json"
    report = json.loads(inventory.read_text())
    for row in report["items"]:
        if row["id"] == D3:
            row.update(BY_URL, reason="added_by_url_no_file")
    inventory.write_text(json.dumps(report))
    result = runner.invoke(app, ["arcgis", "plan", str(inventory)])
    assert result.exit_code == 0, result.output
    [item] = [i for i in json.loads(plan_file.read_text())["items"] if i["id"] == D3]
    assert item["action"] == "export_only"
    _by_url(portal)


def _follow_ups(plan_file: Path, kind: str) -> list[str]:
    report = json.loads((plan_file.parent / "arcgis-migration-report.json").read_text())
    return [f["item"] for f in report["follow_ups"] if f["kind"] == kind]


@pytest.mark.parametrize(
    ("kind", "uploads"),
    [
        ("pending_upload", 1),
        ("committed_job", 1),
        ("fan_out", 1),
        ("pinned_dataset", 0),
    ],
)
def test_a_replanned_export_still_finishes_an_import_an_earlier_run_left(
    runner, tmp_path, geolens, portal, kind, uploads
):
    files = FakeFiles(
        geolens, layer_names=["Roads", "Parcels"] if kind == "fan_out" else None
    )
    plan_file = _plan(tmp_path)
    _interrupt(kind, files, plan_file, runner)
    _replan_as_added_by_url(runner, plan_file, portal)

    result, _ = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert len(files.uploads) == uploads
    entry = _state(plan_file)["items"][D3]
    assert entry["status"] == "done" and entry["export"] is None
    assert entry["dataset_ids"]
    assert entry["pending_upload"] is None and not entry["layer_jobs"]
    assert _follow_ups(plan_file, "import_kept") == [D3]


def test_a_replanned_export_of_a_finished_import_still_checks_its_file(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    assert _migrate(runner, plan_file, "--only", D3)[0].exit_code == 0
    datasets = _state(plan_file)["items"][D3]["dataset_ids"]
    _replan_as_added_by_url(runner, plan_file, portal)

    result, payload = _migrate(runner, plan_file, "--only", D3)

    assert payload["refreshed"] == [D3], result.output
    [reason] = payload["not_up_to_date"][D3]
    assert reason.startswith("not replaced: the portal says the item has no file now")
    assert reason.endswith(
        "set its action to skip to keep the dataset as it is and stop checking it"
    )
    entry = _state(plan_file)["items"][D3]
    assert entry["dataset_ids"] == datasets and entry["export"] is None

    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] == D3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    result, payload = _migrate(runner, plan_file, "--only", D3)

    assert result.exit_code == 0, result.output
    assert payload["refreshed"] == [] and payload["not_up_to_date"] == {}
    assert _state(plan_file)["items"][D3]["dataset_ids"] == datasets


def test_cutover_refuses_while_a_replanned_items_import_is_unfinished(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != D3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    _interrupt("pending_upload", files, plan_file, runner)
    _replan_as_added_by_url(runner, plan_file, portal)
    files.preview = lambda job: (502, _problem(502, "gateway lost the answer"))

    result, payload = _migrate(runner, plan_file, "--cutover")

    assert result.exit_code == 1
    assert payload["cutover"]["refused"] == ["unfinished-items"]
    [check] = payload["cutover"]["checks"]
    assert [found["item"] for found in check["items"]] == [D3]
    assert _state(plan_file)["items"][D3]["pending_upload"]


GEODATABASE = {"type": "File Geodatabase"}


def _cutover(runner, plan_file: Path, *args: str):
    """The cutover's attachment check, and the report's attachment lines."""
    result, payload = _migrate(runner, plan_file, "--cutover", *args)
    losses = [
        item["reason"]
        for check in payload["cutover"]["checks"]
        if check["check"] == "attachment-loss"
        for item in check["items"]
    ]
    report = json.loads((plan_file.parent / "arcgis-migration-report.json").read_text())
    texts = [f["text"] for f in report["follow_ups"] if f["kind"] == "attachments"]
    return result, payload["cutover"], losses, texts


def _only_file(plan_file: Path) -> None:
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != D3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))


@pytest.mark.parametrize(
    ("omitted", "has", "text"),
    [
        (
            {"attachments_omitted": True},
            "has",
            "the file has attachments, which GeoLens doesn't import yet",
        ),
        (
            {"attachments_omitted": None},
            "may have",
            "couldn't check whether the file has attachments, which GeoLens "
            "doesn't import yet",
        ),
        (
            {},
            "may have",
            "couldn't check whether the file has attachments, which GeoLens "
            "doesn't import yet",
        ),
    ],
    ids=["true", "null", "missing"],
)
def test_cutover_asks_about_a_geodatabase_that_has_or_may_have_attachments(
    runner, tmp_path, geolens, portal, omitted, has, text
):
    files = FakeFiles(geolens)
    files.omitted = omitted
    plan_file = _plan(tmp_path, **GEODATABASE)
    _only_file(plan_file)

    result, cutover, losses, texts = _cutover(runner, plan_file)

    assert result.exit_code == 1
    assert cutover["refused"] == ["attachment-loss"]
    [job] = files.commits
    assert losses == [f"the file ({dataset_id(job)}) {has} attachments"]
    assert texts == [text]


def test_cutover_takes_a_geodatabases_attachment_loss_once_accepted(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens).omitted = {"attachments_omitted": True}
    plan_file = _plan(tmp_path, **GEODATABASE)
    _only_file(plan_file)

    result, cutover, _, _ = _cutover(runner, plan_file, "--accept-attachment-loss")

    assert result.exit_code == 0, result.output
    assert cutover["marked"] is True


def test_cutover_passes_a_geodatabase_the_server_found_without_attachments(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens).omitted = {"attachments_omitted": False}
    plan_file = _plan(tmp_path, **GEODATABASE)
    _only_file(plan_file)

    result, cutover, losses, texts = _cutover(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert cutover["marked"] is True and losses == texts == []


def test_cutover_asks_about_a_geodatabase_an_earlier_cli_migrated(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens).omitted = {"attachments_omitted": False}
    plan_file = _plan(tmp_path, **GEODATABASE)
    _only_file(plan_file)
    result, _ = _migrate(runner, plan_file)
    assert result.exit_code == 0, result.output
    state = _state(plan_file)
    state["items"][D3]["attachments"] = None
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))

    result, cutover, losses, _ = _cutover(runner, plan_file)

    assert result.exit_code == 1
    assert "attachment-loss" in cutover["refused"]
    assert losses[0].endswith("may have attachments")


def test_cutover_does_not_ask_about_a_csv_nothing_was_said_of(
    runner, tmp_path, geolens, portal
):
    FakeFiles(geolens)
    plan_file = _plan(tmp_path)
    _only_file(plan_file)

    result, cutover, losses, _ = _cutover(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert cutover["marked"] is True and losses == []


def test_a_fan_out_records_the_attachments_for_each_layer(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens, layer_names=["Roads", "Parcels"])
    files.omitted = {"attachments_omitted": True}
    plan_file = _plan(tmp_path, **GEODATABASE)
    _only_file(plan_file)

    result, _, losses, _ = _cutover(runner, plan_file)

    assert result.exit_code == 1
    assert losses == [
        f"the file holding layer {name} ({dataset_id(name)}) has attachments"
        for name in ("Roads", "Parcels")
    ]


def test_a_resumed_import_keeps_what_the_preview_said_of_attachments(
    runner, tmp_path, geolens, portal
):
    files = FakeFiles(geolens)
    files.omitted = {"attachments_omitted": True}
    commit = files.commit
    files.commit = lambda job, seen: (500, _problem(500, "down"))
    plan_file = _plan(tmp_path, **GEODATABASE)
    _only_file(plan_file)
    result, _ = _migrate(runner, plan_file)
    assert result.exit_code == 1

    files.commit = commit
    files.omitted = {"attachments_omitted": False}
    result, _, losses, _ = _cutover(runner, plan_file)

    assert result.exit_code == 1
    assert len(files.uploads) == 1
    assert losses and losses[0].endswith("has attachments")
