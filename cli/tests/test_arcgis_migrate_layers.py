"""`geolens arcgis migrate`: the import_layers action against a fake GeoLens."""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from geolens_cli import arcgis_migrate as migrate
from geolens_cli import arcgis_migrate_session as session
from geolens_cli import arcgis_plan as plan_mod
from geolens_cli.main import app

from .arcgis_fake import (
    PORTAL,
    A1,
    A2,
    FakePortal,
    inventory_report,
    load,
    portal_routes,
)
from .conftest import GEOLENS_INSTANCE

OPERATOR = "00000000-0000-0000-0000-0000000000a0"
NOW = "2026-10-01T00:00:00Z"
PROBE = "POST /services/probe/"
PREVIEW = "POST /services/preview/"
TOKEN_REFUSED = (
    "This service requires authentication. Provide a valid ArcGIS token and try again."
)


def _layer(layer_id: int, name: str, kind: str = "Feature Layer", **extra: Any) -> dict:
    return {
        "name": name,
        "title": name,
        "layer_id": layer_id,
        "source_layer_type": kind,
        "layer_type": "table" if kind == "Table" else "layer",
        "importable": kind in ("Feature Layer", "Table"),
        "object_id_field": "OBJECTID",
        "properties_read": True,
        **extra,
    }


class FakeImport:
    """Probe, preview, commit and job routes for one ArcGIS service."""

    def __init__(self, fake, layers: list[dict], *, needs_auth: bool = False) -> None:
        self.fake = fake
        self.layers = layers
        self.needs_auth = needs_auth
        self.job_errors: dict[str, str] = {}
        self.duplicates: dict[str, str] = {}
        self.previews = 0
        self.committed: set[str] = set()
        self.summaries: dict[str, str] = {}
        self.keywords: dict[str, list[str]] = {}
        self.fields: dict[str, dict[str, str]] = {}
        self.other_keywords: dict[str, list[dict]] = {}
        fake.routes[PROBE] = self.probe
        fake.routes[PREVIEW] = self.preview

    def _refused(self, seen) -> tuple | None:
        if self.needs_auth and not (seen.json() or {}).get("auth"):
            return (503, _problem(503, "a credential is required"))
        return None

    def probe(self, seen):
        return self._refused(seen) or {
            "service_type": "ArcGIS FeatureServer",
            "url": seen.json()["url"],
            "layers": self.layers,
            "selected_layer_id": None,
        }

    def preview(self, seen):
        refused = self._refused(seen)
        if refused:
            return refused
        name = seen.json()["layer_name"]
        for created in (dataset_id(name), self.duplicates.get(name)):
            if created:
                self._serve_dataset(created)
        if name in self.duplicates:
            detail = {
                "code": "duplicate_source",
                "message": "already registered",
                "existing_dataset_id": self.duplicates[name],
                "existing_title": name,
            }
            return (409, _problem(409, detail))
        self.previews += 1
        job = _uuid("0b", f"{name}{self.previews:02d}")
        error = self.job_errors.get(name)
        self.fake.routes[f"POST /ingest/commit/{job}"] = lambda seen, n=name: (
            self.commit(seen, n)
        )
        self.fake.routes[f"GET /jobs/{job}"] = lambda _seen, n=name, j=job, e=error: (
            self.job(j, n, e)
        )
        return {
            "job_id": job,
            "source_filename": name,
            "columns": [],
            "crs": 4326,
            "geometry_type": None,
            "feature_count": 1,
            "sample_rows": [],
            "layer_name": name,
        }

    def _serve_dataset(self, dataset: str) -> None:
        def patch(seen):
            body = seen.json()
            if "summary" in body:
                self.summaries[dataset] = body["summary"]
            self.fields.setdefault(dataset, {}).update(
                {
                    k: v
                    for k, v in body.items()
                    if k not in ("summary", "expected_updated_at")
                },
                # GeoLens stamps the writer.
                updated_by=OPERATOR,
            )
            return self.dataset(dataset, body.get("owner_id", OPERATOR))

        def keyword(seen):
            words = self.keywords.setdefault(dataset, [])
            if seen.json()["keyword"] in words:
                return (409, _problem(409, "Duplicate keyword for this record"))
            words.append(seen.json()["keyword"])
            return (
                201,
                {
                    "id": _uuid("4e", seen.json()["keyword"]),
                    "record_id": dataset,
                    "keyword": seen.json()["keyword"],
                    "vocabulary_uri": None,
                    "keyword_type": "theme",
                },
            )

        self.fake.routes[f"PATCH /datasets/{dataset}"] = patch
        self.fake.routes[f"GET /datasets/{dataset}"] = lambda s: self.dataset(
            dataset, OPERATOR
        )
        self.fake.routes[f"POST /records/{dataset}/keywords/"] = keyword
        self.fake.routes[f"GET /records/{dataset}/keywords/"] = lambda s: {
            "keywords": [
                {
                    "id": _uuid("4e", word),
                    "record_id": dataset,
                    "keyword": word,
                    "vocabulary_uri": None,
                    "keyword_type": "theme",
                    "inherited": False,
                }
                for word in self.keywords.get(dataset, [])
            ]
            + self.other_keywords.get(dataset, []),
            "total": len(self.keywords.get(dataset, [])),
        }

    def dataset(self, dataset: str, owner: str) -> dict:
        return {
            **_dataset(dataset, owner),
            "summary": self.summaries.get(dataset),
            **self.fields.get(dataset, {}),
        }

    def commit(self, seen, name: str):
        refused = self._refused(seen)
        if refused:
            return refused
        job = seen.url.rsplit("/", 1)[-1]
        if job in self.committed:
            return (400, _problem(400, "Job already processed"))
        self.committed.add(job)
        # The dataset the job makes takes the commit's title and visibility.
        self.fields.setdefault(dataset_id(name), {}).update(
            {k: seen.json()[k] for k in ("title", "visibility") if k in seen.json()}
        )
        return (202, {"job_id": job, "status": "pending", "message": "queued"})

    def job(self, job_id: str, name: str, error: str | None) -> dict:
        return {
            "id": job_id,
            "status": "failed" if error else "complete",
            "dataset_id": None if error else dataset_id(name),
            "source_filename": name,
            "error_message": error,
            "can_retry": False,
            "retry_reason": None,
            "started_at": NOW,
            "completed_at": NOW,
            "created_at": NOW,
        }

    def bodies(self, route_prefix: str) -> list[dict]:
        return [
            s.json()
            for s in self.fake.seen
            if f"{s.method} {s.url.split('/api', 1)[1]}".startswith(route_prefix)
        ]


def _uuid(prefix: str, name: str) -> str:
    digits = (prefix + name.encode().hex() + "0" * 32)[:32]
    return f"{digits[:8]}-{digits[8:12]}-{digits[12:16]}-{digits[16:20]}-{digits[20:]}"


def dataset_id(name: str) -> str:
    return _uuid("da", name)


def _dataset(dataset: str, owner: str) -> dict:
    return {
        "id": dataset,
        "record_id": dataset,
        "table_name": "t",
        "title": "t",
        "summary": None,
        "feature_count": 0,
        "source_filename": None,
        "visibility": "private",
        "created_by": owner,
        "created_by_display": None,
        "created_at": NOW,
        "updated_at": NOW,
        "updated_by": OPERATOR,
        "data_revision": 0,
    }


def _problem(status: int, detail: Any) -> dict:
    return {"title": "Error", "status": status, "detail": detail}


@pytest.fixture
def geolens(fake_geolens):
    operator = {
        "id": OPERATOR,
        "username": "operator",
        "email": "operator@example.org",
        "is_active": True,
        "status": "active",
        "last_login_at": None,
        "created_at": NOW,
        "roles": ["admin"],
        "can_reset_password": False,
    }
    fake_geolens.routes.update(
        {
            "GET /auth/me/": operator,
            "GET /admin/users/": {"users": [operator], "total": 1},
            "GET /settings/all/": (403, _problem(403, "no")),
            "GET /settings/feature-flags/": {"restrict_public_visibility": False},
            "GET /datasets/": {"datasets": [], "total": 0},
            "GET /catalog/collections/": {"collections": [], "total": 0},
        }
    )
    return fake_geolens


def _write_plan(
    tmp_path: Path,
    urls: dict[str, str] | None = None,
    portal: dict | None = None,
    rows: dict[str, dict] | None = None,
) -> Path:
    report = inventory_report()
    report["portal"].update(portal or {})
    for row in report["items"]:
        row["url"] = (urls or {}).get(row["id"], row["url"])
        row.update((rows or {}).get(row["id"], {}))
    (tmp_path / "arcgis-inventory.json").write_text(json.dumps(report))
    plan = plan_mod.build_plan(
        report,
        inventory_path="arcgis-inventory.json",
        owner_map={"gis_admin": "operator"},
    )
    path = tmp_path / "arcgis-migration-plan.json"
    path.write_text(json.dumps(plan))
    return path


@pytest.fixture
def plan_file(tmp_path) -> Path:
    return _write_plan(tmp_path)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name in ("ARCGIS_TOKEN", "ARCGIS_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


def _migrate(runner, plan_file: Path, *args: str, env: dict | None = None):
    result = runner.invoke(
        app, ["--json", "arcgis", "migrate", str(plan_file), *args], env=env
    )
    payload = json.loads(result.stdout) if result.stdout.strip() else None
    return result, payload


def _state(plan_file: Path) -> dict:
    return json.loads((plan_file.parent / "arcgis-migration-state.json").read_text())


def test_a_two_layer_service_becomes_two_datasets(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners", "Table")])

    result, payload = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert [c["title"] for c in service.bodies("POST /ingest/commit/")] == [
        "Parcels (public view) - Parcels",
        "Parcels (public view) - Owners",
    ]
    assert all(
        c["visibility"] == "public" for c in service.bodies("POST /ingest/commit/")
    )
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "done"
    assert entry["dataset_ids"] == [dataset_id("Parcels"), dataset_id("Owners")]
    assert payload["items"][0]["status"] == "done"


def test_two_layers_with_the_same_name_get_their_layer_ids_in_the_title(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(3, "Parcels")])

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert [c["title"] for c in service.bodies("POST /ingest/commit/")] == [
        "Parcels (public view) - Parcels (0)",
        "Parcels (public view) - Parcels (3)",
    ]


def test_a_layer_named_like_a_tagged_title_is_tagged_too(runner, plan_file, geolens):
    service = FakeImport(
        geolens,
        [_layer(0, "Parcels"), _layer(3, "Parcels"), _layer(5, "Parcels (0)")],
    )

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert [c["title"] for c in service.bodies("POST /ingest/commit/")] == [
        "Parcels (public view) - Parcels (0)",
        "Parcels (public view) - Parcels (3)",
        "Parcels (public view) - Parcels (0) (5)",
    ]


def test_each_layer_preview_names_the_item_and_its_portal(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners", "Table")])

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert [(b["item_id"], b["portal_url"]) for b in service.bodies(PREVIEW)] == [
        (A2, PORTAL),
        (A2, PORTAL),
    ]


def test_a_public_item_sends_no_credential(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(runner, plan_file, "--only", A2, "--token", token)

    assert result.exit_code == 0, result.output
    bodies = [*service.bodies(PROBE), *service.bodies(PREVIEW)]
    assert bodies and all("auth" not in b for b in bodies)


def test_a_private_item_carries_the_token_on_probe_preview_and_commit(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 0, result.output
    auth = {"method": "bearer", "token": token}
    for route in (PROBE, PREVIEW, "POST /ingest/commit/"):
        [body] = service.bodies(route)
        assert body["auth"] == auth, route
    raw = (plan_file.parent / "arcgis-migration-state.json").read_text()
    assert token not in raw and token not in result.output


def test_a_private_item_without_a_credential_stops_before_any_request(
    runner, plan_file, geolens
):
    result, _ = _migrate(runner, plan_file, "--only", A1)

    assert result.exit_code == 2
    assert "not public" in result.output
    assert geolens.seen == []


def test_group_and_raster_layers_are_skipped_with_a_note(runner, plan_file, geolens):
    service = FakeImport(
        geolens,
        [
            _layer(0, "Districts", "Group Layer"),
            _layer(1, "Parcels", parent_layer_id=0),
            _layer(2, "Imagery", "Raster Layer"),
        ],
    )

    result, payload = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert [b["layer_name"] for b in service.bodies(PREVIEW)] == ["Parcels"]
    [commit] = service.bodies("POST /ingest/commit/")
    assert commit["title"] == "Parcels (public view)"
    notes = _state(plan_file)["items"][A2]["notes"]
    assert notes == [
        "Districts: Group Layer layer, not imported",
        "Imagery: Raster Layer layer, not imported",
    ]
    assert payload["items"][0]["notes"] == notes


def test_a_layer_the_probe_can_import_is_imported_whatever_its_type(
    runner, plan_file, geolens
):
    service = FakeImport(
        geolens, [_layer(0, "Cameras", "Oriented Imagery Layer", importable=True)]
    )

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert [b["layer_name"] for b in service.bodies(PREVIEW)] == ["Cameras"]
    assert _state(plan_file)["items"][A2]["dataset_ids"] == [dataset_id("Cameras")]


def test_a_service_with_nothing_to_import_is_done_and_imports_nothing_on_a_rerun(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Imagery", "Raster Layer")])
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "done" and entry["dataset_ids"] == []
    assert "the service has no layer to import" in entry["notes"]

    result, payload = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 0, result.output
    assert payload["not_up_to_date"] == {}
    assert service.bodies(PREVIEW) == []


def test_layers_geolens_already_holds_make_the_item_exist(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    service.duplicates["Parcels"] = dataset_id("earlier")

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "exists"
    assert entry["dataset_ids"] == [dataset_id("earlier")]
    assert service.bodies("POST /ingest/commit/") == []
    patches = [s.json() for s in geolens.seen if s.method == "PATCH"]
    assert patches[0] == {
        "title": "Parcels (public view)",
        "visibility": "public",
        "expected_updated_at": "2026-10-01T00:00:00+00:00",
    }


def test_a_reused_dataset_its_owner_edited_is_still_reused(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    earlier = dataset_id("earlier")
    service.duplicates["Parcels"] = earlier
    service.fields[earlier] = {"updated_by": "00000000-0000-0000-0000-0000000000a1"}

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "exists" and entry["reused"] == [earlier]


def test_a_reused_dataset_shared_maps_show_fails_with_how_to_resolve_it(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    earlier = dataset_id("earlier")
    service.duplicates["Parcels"] = earlier
    service.fields[earlier] = {"visibility": "internal"}
    serve = service._serve_dataset

    def serve_refused(dataset: str) -> None:
        serve(dataset)
        geolens.routes[f"PATCH /datasets/{dataset}"] = (
            422,
            _problem(
                422,
                "Cannot restrict visibility: dataset is used in shared maps: "
                "Seed web map, Field map",
            ),
        )

    service._serve_dataset = serve_refused

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 1
    error = _state(plan_file)["items"][A2]["error"]
    assert error == (
        f"Parcels (public view): GeoLens won't make dataset {earlier} public while "
        "shared maps show it: Seed web map, Field map. Unshare those maps, or set "
        "the item's target.visibility in the plan to internal"
    )


def test_a_reused_dataset_shared_maps_code_survives_a_reworded_message(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    earlier = dataset_id("earlier")
    service.duplicates["Parcels"] = earlier
    service.fields[earlier] = {"visibility": "internal"}
    serve = service._serve_dataset

    def serve_refused(dataset: str) -> None:
        serve(dataset)
        geolens.routes[f"PATCH /datasets/{dataset}"] = (
            422,
            {
                "title": "Validation Error",
                "status": 422,
                "detail": "This dataset cannot be narrowed right now.",
                "code": "dataset_in_shared_maps",
                "action": "restrict_visibility",
                "shared_maps": [
                    {
                        "id": "00000000-0000-0000-0000-0000000000b1",
                        "name": "Seed web map",
                    },
                    {
                        "id": "00000000-0000-0000-0000-0000000000b2",
                        "name": "Field map",
                    },
                ],
            },
        )

    service._serve_dataset = serve_refused

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 1
    error = _state(plan_file)["items"][A2]["error"]
    assert error == (
        f"Parcels (public view): GeoLens won't make dataset {earlier} public while "
        "shared maps show it: Seed web map, Field map. Unshare those maps, or set "
        "the item's target.visibility in the plan to internal"
    )


def test_a_target_write_geolens_refuses_as_stale_fails_the_item(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    service.duplicates["Parcels"] = dataset_id("earlier")
    serve = service._serve_dataset

    def serve_stale(dataset: str) -> None:
        serve(dataset)
        geolens.routes[f"PATCH /datasets/{dataset}"] = (
            409,
            _problem(409, {"code": "stale_write", "message": "changed"}),
        )

    service._serve_dataset = serve_stale

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "failed"
    assert entry["error"] == (
        "changed in GeoLens while the plan's title and visibility were written to "
        f"dataset {dataset_id('earlier')}; it was left as it is"
    )


def test_a_failed_job_fails_the_item_with_its_error(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    service.job_errors["Parcels"] = "ogr2ogr could not read layer 0"

    result, payload = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "failed"
    assert "ogr2ogr could not read layer 0" in entry["error"]
    assert entry["job_ids"]
    assert payload["items"][0]["error"] == entry["error"]


def test_a_rerun_does_not_import_a_layer_again(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners")])
    service.job_errors["Owners"] = "boom"
    _migrate(runner, plan_file, "--only", A2)
    assert _state(plan_file)["items"][A2]["layer_datasets"] == {
        "0": dataset_id("Parcels")
    }
    del service.job_errors["Owners"]
    geolens.seen.clear()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert [b["layer_name"] for b in service.bodies(PREVIEW)] == ["Owners"]
    assert _state(plan_file)["items"][A2]["dataset_ids"] == [
        dataset_id("Parcels"),
        dataset_id("Owners"),
    ]


def test_a_rejected_pasted_token_stops_the_run(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    geolens.routes[PREVIEW] = (403, _problem(403, TOKEN_REFUSED))
    token = secrets.token_urlsafe(16)

    result, payload = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 1
    assert "fresh token" in payload["stopped"]
    assert _state(plan_file)["items"][A1]["status"] == "failed"
    assert service.bodies("POST /ingest/commit/") == []


def test_an_instance_refusing_token_imports_stops_the_run(runner, plan_file, geolens):
    FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    geolens.routes[PREVIEW] = (
        503,
        _problem(
            503,
            {
                "code": "credential_store_unavailable",
                "message": "Token-bearing imports need REDIS_URL on this instance.",
            },
        ),
    )

    result, payload = _migrate(
        runner, plan_file, "--only", A1, "--token", secrets.token_urlsafe(16)
    )

    assert result.exit_code == 1
    assert "Token-bearing imports need REDIS_URL" in payload["stopped"]


def test_a_password_token_is_renewed_once_after_a_rejection(
    runner, plan_file, geolens, monkeypatch
):
    portal = FakePortal(portal_routes())
    monkeypatch.setattr(migrate, "build_opener", lambda: portal)
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    preview = service.preview
    replies = [(403, _problem(403, TOKEN_REFUSED)), preview]
    geolens.routes[PREVIEW] = lambda seen: (
        replies.pop(0) if isinstance(replies[0], tuple) else replies[0](seen)
    )
    password = secrets.token_urlsafe(16)

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": password},
    )

    assert result.exit_code == 0, result.output
    assert len(portal.requests_to("generateToken")) == 2
    # The run contacts only the plan's portal and GeoLens.
    assert {urlsplit(s.url).hostname for s in portal.seen} == {
        urlsplit(PORTAL).hostname
    }
    assert {urlsplit(s.url).hostname for s in geolens.seen} == {
        urlsplit(GEOLENS_INSTANCE).hostname
    }
    raw = (plan_file.parent / "arcgis-migration-state.json").read_text()
    assert password not in raw and password not in result.output


def test_an_empty_client_id_is_refused(runner, plan_file, geolens):
    result, _ = _migrate(runner, plan_file, "--only", A2, "--client-id", "")

    assert result.exit_code == 2, result.output
    assert "--client-id" in result.output
    assert geolens.seen == []


def test_an_oauth_token_is_refreshed_once_after_a_rejection(
    runner, plan_file, geolens, monkeypatch, mock_keyring
):
    stored = secrets.token_urlsafe(16)
    issued = [secrets.token_urlsafe(16), secrets.token_urlsafe(16)]
    now = time.time()
    mock_keyring[("geolens", f"arcgis-oauth:app01@{PORTAL}")] = json.dumps(
        {"refresh_token": stored, "issued_at": now, "expires_at": now + 1209599}
    )
    grants: list[dict] = []

    def token(seen):
        grants.append(seen.params)
        return {"access_token": issued[len(grants) - 1], "expires_in": 1800}

    def no_browser(url):
        raise AssertionError("the stored sign-in must be used")

    portal = FakePortal(portal_routes({"oauth2/token": token}))
    monkeypatch.setattr(migrate, "build_opener", lambda: portal)
    monkeypatch.setattr("webbrowser.open", no_browser)
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    preview = service.preview
    replies = [(403, _problem(403, TOKEN_REFUSED)), preview]
    geolens.routes[PREVIEW] = lambda seen: (
        replies.pop(0) if isinstance(replies[0], tuple) else replies[0](seen)
    )

    result, _ = _migrate(runner, plan_file, "--only", A1, "--client-id", "app01")

    assert result.exit_code == 0, result.output
    assert [g["grant_type"] for g in grants] == ["refresh_token", "refresh_token"]
    assert all(g["refresh_token"] == stored for g in grants)
    sent = [
        s.json()["auth"]["token"]
        for s in geolens.seen
        if s.method == "POST" and urlsplit(s.url).path.endswith("/services/preview/")
    ]
    assert sent[:2] == issued
    raw = (plan_file.parent / "arcgis-migration-state.json").read_text()
    for secret in (stored, *issued):
        assert secret not in raw and secret not in result.output


@pytest.mark.parametrize(("accepted", "code"), [(True, 0), (False, 3)])
def test_a_dry_run_signs_in_once_as_the_run_does(
    runner, plan_file, geolens, monkeypatch, accepted, code
):
    routes = {} if accepted else {"generateToken": load("generate_token_fail.json")}
    portal = FakePortal(portal_routes(routes))
    monkeypatch.setattr(migrate, "build_opener", lambda: portal)
    password = secrets.token_urlsafe(16)

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--dry-run",
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": password},
    )

    assert result.exit_code == code, result.output
    assert [s.path for s in portal.seen] == ["generateToken"]
    assert password not in result.output
    assert not (plan_file.parent / "arcgis-migration-state.json").exists()


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_password_token_is_renewed_before_it_expires():
    renewals: list[int] = []

    class Client:
        token = "first"
        token_lifetime = 3600.0

        def renew_token(self) -> bool:
            renewals.append(1)
            self.token = "second"
            return True

    clock = _Clock()
    auth = session.PortalAuth(Client(), renewable=True, clock=clock)
    clock.now = 57 * 60
    assert auth.service_auth().token == "first"
    clock.now = 59 * 60
    assert auth.service_auth().token == "second"
    assert renewals == [1]


def test_a_short_lived_token_is_renewed_at_half_its_lifetime():
    renewals: list[int] = []

    class Client:
        token = "first"
        token_lifetime = 60.0

        def renew_token(self) -> bool:
            renewals.append(1)
            self.token = f"renewed-{len(renewals)}"
            return True

    clock = _Clock()
    auth = session.PortalAuth(Client(), renewable=True, clock=clock)
    clock.now = 20
    assert auth.service_auth().token == "first"
    clock.now = 31
    assert auth.service_auth().token == "renewed-1"
    clock.now = 40
    assert auth.service_auth().token == "renewed-1"
    assert renewals == [1]


def test_a_pasted_token_is_never_renewed():
    class Client:
        token = "pasted"

        def renew_token(self) -> bool:
            raise AssertionError("must not renew")

    clock = _Clock()
    auth = session.PortalAuth(Client(), renewable=False, clock=clock)
    clock.now = 10 * 3600
    assert auth.service_auth().token == "pasted"
    assert auth.renew() is False


@pytest.mark.parametrize(
    "reply",
    [
        (403, _problem(403, "Insufficient permissions")),
        (503, _problem(503, "Service temporarily unavailable")),
    ],
)
def test_other_refusals_fail_the_item_without_stopping(
    runner, plan_file, geolens, reply
):
    FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    geolens.routes[PREVIEW] = reply

    result, payload = _migrate(
        runner, plan_file, "--only", A1, "--token", secrets.token_urlsafe(16)
    )

    assert result.exit_code == 1
    assert payload["stopped"] is None
    assert _state(plan_file)["items"][A1]["status"] == "failed"


FOREIGN = "https://collector.example.net/arcgis/rest/services/Parcels/FeatureServer"


def test_the_token_is_not_sent_to_a_host_outside_the_organization(
    runner, tmp_path, geolens
):
    plan_file = _write_plan(tmp_path, {A1: FOREIGN})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 1
    assert all(token not in s.body.decode() for s in geolens.seen)
    assert service.bodies(PROBE) == []
    error = _state(plan_file)["items"][A1]["error"]
    assert error.startswith("the service host 'collector.example.net' is")
    assert "is not one of the organization's servers" in error


@pytest.mark.parametrize(
    "host",
    [
        "gis.example.net;$(date)",
        "gis&date&",
        "a|b",
        "a%b%",
        "[::1]",
        "--help",
        "-gis.example.net",
    ],
)
def test_no_command_is_suggested_for_a_host_it_could_not_take(
    runner, tmp_path, geolens, host
):
    url = f"https://{host}/arcgis/rest/services/P/FeatureServer"
    plan_file = _write_plan(tmp_path, {A1: url})
    FakeImport(geolens, [_layer(0, "Parcels")])

    _migrate(runner, plan_file, "--only", A1, "--token", secrets.token_urlsafe(16))

    error = _state(plan_file)["items"][A1]["error"]
    assert "the ArcGIS token was not sent" in error
    assert error.endswith("its host name can't be used in a command")
    assert "--trust-service-host" not in error


@pytest.mark.parametrize("control", ["\x1b", "\x9b", "\x07", "\u202e"])
def test_a_refused_host_is_written_without_control_characters(
    runner, tmp_path, geolens, control
):
    url = f"https://gis{control}c.example.net/arcgis/rest/services/P/FeatureServer"
    plan_file = _write_plan(tmp_path, {A1: url})
    FakeImport(geolens, [_layer(0, "Parcels")])

    _migrate(runner, plan_file, "--only", A1, "--token", secrets.token_urlsafe(16))

    error = _state(plan_file)["items"][A1]["error"]
    assert error.startswith("the service host 'gis\\")
    assert error.isprintable()


def test_a_failed_layer_title_is_printed_without_control_characters(
    runner, plan_file, geolens
):
    owners = "Propriétaires 地块\x1b[2J"
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, owners)])
    service.job_errors[owners] = "boom"

    result = runner.invoke(app, ["arcgis", "migrate", str(plan_file), "--only", A2])

    assert result.exit_code == 1
    assert r"Propriétaires 地块\x1b[2J: " in result.output
    assert "\x1b" not in result.output


def test_a_named_federated_host_receives_the_token(runner, tmp_path, geolens):
    plan_file = _write_plan(tmp_path, {A1: FOREIGN})
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--token",
        token,
        "--trust-service-host",
        "collector.example.net",
    )

    assert result.exit_code == 0, result.output
    [probe] = service.bodies(PROBE)
    assert probe["auth"]["token"] == token


def test_the_token_does_not_follow_a_probe_url_to_another_host(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    probe = service.probe
    geolens.routes[PROBE] = lambda seen: {**probe(seen), "url": FOREIGN}
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 1
    assert service.bodies(PREVIEW) == []
    assert (
        "not one of the organization's servers"
        in (_state(plan_file)["items"][A1]["error"])
    )


def test_an_inventory_of_another_organization_is_refused(runner, plan_file, geolens):
    plan = json.loads(plan_file.read_text())
    plan["inventory"]["scope"]["org_id"] = "AnotherOrg000"
    plan_file.write_text(json.dumps(plan))

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": secrets.token_urlsafe(16)},
    )

    assert result.exit_code == 2
    assert "ArcGIS organization" in result.output
    assert geolens.seen == []


def test_a_plan_for_another_portal_than_its_inventory_is_refused(
    runner, plan_file, geolens
):
    plan = json.loads(plan_file.read_text())
    plan["portal"]["url"] = "https://elsewhere.example.org"
    plan_file.write_text(json.dumps(plan))
    (plan_file.parent / "arcgis-migration-state.json").unlink(missing_ok=True)

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": secrets.token_urlsafe(16)},
    )

    assert result.exit_code == 2
    assert "doesn't match the portal of the inventory" in result.output
    assert geolens.seen == []


def test_a_token_echoed_by_geolens_is_redacted_everywhere(runner, plan_file, geolens):
    FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    token = secrets.token_urlsafe(16)
    geolens.routes[PREVIEW] = (
        503,
        _problem(
            503,
            {"code": "credential_store_unavailable", "message": f"rejected {token}"},
        ),
    )

    result, payload = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 1
    raw = (plan_file.parent / "arcgis-migration-state.json").read_text()
    assert "rejected [REDACTED]" in raw and token not in raw
    assert "rejected [REDACTED]" in payload["stopped"]
    assert token not in result.output


def test_an_item_error_echoing_the_token_is_redacted(runner, plan_file, geolens):
    FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    token = secrets.token_urlsafe(16)
    geolens.routes[PREVIEW] = (400, _problem(400, f"bad layer for token {token}"))

    result, _ = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 1
    error = _state(plan_file)["items"][A1]["error"]
    assert "token [REDACTED]" in error and token not in error
    assert token not in result.output


ORG_SERVICES = "https://services1.arcgis.com/ExAmPlEoRg0123/arcgis/rest/services"


@pytest.mark.parametrize(
    ("url", "portal"),
    [
        (ORG_SERVICES.replace("https:", "http:") + "/Parcels/FeatureServer", None),
        (
            ORG_SERVICES + "/../../../OtherOrg/arcgis/rest/services/P/FeatureServer",
            None,
        ),
        (
            ORG_SERVICES
            + "/%2e%2e/%2e%2e/%2e%2e/OtherOrg/arcgis/rest/services/P/FeatureServer",
            None,
        ),
        (
            "https://services9.arcgis.com/OtherOrg/arcgis/rest/services/P/FeatureServer",
            None,
        ),
        (
            "https://services1.arcgis.com/exampleorg0123/arcgis/rest/services/P/FeatureServer",
            None,
        ),
        (
            "https://gis-other.example.org/arcgis/rest/services/P/FeatureServer",
            {"kind": "enterprise", "org_id": None},
        ),
    ],
    ids=[
        "http",
        "dot-dot",
        "encoded-dot-dot",
        "other-org",
        "org-case",
        "enterprise-host",
    ],
)
def test_the_token_is_withheld_from_untrusted_service_urls(
    runner, tmp_path, geolens, url, portal
):
    plan_file = _write_plan(tmp_path, {A1: url}, portal)
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 1, result.output
    assert service.bodies(PROBE) == []
    assert all(token not in s.body.decode() for s in geolens.seen)
    assert (
        "not one of the organization's servers"
        in (_state(plan_file)["items"][A1]["error"])
    )


@pytest.mark.parametrize(
    "host", ["", "collector.example.net/x", "collector.example.net:443"]
)
def test_a_trusted_host_must_be_a_bare_host_name(runner, plan_file, geolens, host):
    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--token",
        secrets.token_urlsafe(16),
        "--trust-service-host",
        host,
    )
    assert result.exit_code == 2
    assert "bare host name" in result.output
    assert geolens.seen == []


def test_a_job_committed_before_a_crash_is_resumed_not_repeated(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    preview = service.preview
    finished: dict[str, Any] = {}

    def crash(_seen):
        raise KeyboardInterrupt

    def preview_then_crash_on_poll(seen):
        reply = preview(seen)
        route = f"GET /jobs/{reply['job_id']}"
        finished[route] = geolens.routes[route]
        geolens.routes[route] = crash
        return reply

    geolens.routes[PREVIEW] = preview_then_crash_on_poll
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 130
    entry = _state(plan_file)["items"][A2]
    assert len(entry["layer_jobs"]) == 1 and entry["layer_datasets"] == {}

    geolens.routes.update(finished)
    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert len(service.bodies(PREVIEW)) == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["layer_datasets"] == {"0": dataset_id("Parcels")}
    assert entry["layer_jobs"] == {}


def test_a_committed_job_that_failed_is_replaced_on_resume(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    service.job_errors["Parcels"] = "the worker restarted"
    _migrate(runner, plan_file, "--only", A2)
    assert _state(plan_file)["items"][A2]["layer_jobs"]
    del service.job_errors["Parcels"]

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert len(service.bodies(PREVIEW)) == 2
    assert _state(plan_file)["items"][A2]["layer_jobs"] == {}


def test_pins_from_another_service_are_not_reused(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    _migrate(runner, plan_file, "--only", A2)
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(state_path.read_text())
    entry = state["items"][A2]
    assert entry["service_url"]
    entry["service_url"] = (
        "https://services.example.org/arcgis/rest/services/Old/FeatureServer"
    )
    entry["status"] = "pending"
    state_path.write_text(json.dumps(state))

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert len(service.bodies(PREVIEW)) == 2
    assert _state(plan_file)["items"][A2]["service_url"] != entry["service_url"]


def test_pins_survive_a_replacement_service_that_fails_to_probe(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    _migrate(runner, plan_file, "--only", A2)
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(state_path.read_text())
    entry = state["items"][A2]
    old = "https://services.example.org/arcgis/rest/services/Old/FeatureServer"
    entry["service_url"] = old
    entry["status"] = "pending"
    state_path.write_text(json.dumps(state))
    service.needs_auth = True

    _migrate(runner, plan_file, "--only", A2)

    after = _state(plan_file)["items"][A2]
    assert after["layer_datasets"] == {"0": dataset_id("Parcels")}
    assert after["service_url"] == old


def test_pins_without_a_recorded_service_are_kept(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    _migrate(runner, plan_file, "--only", A2)
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(state_path.read_text())
    del state["items"][A2]["service_url"]
    state["items"][A2]["status"] = "pending"
    state_path.write_text(json.dumps(state))

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert len(service.bodies(PREVIEW)) == 1
    assert _state(plan_file)["items"][A2]["service_url"]


def test_a_public_selection_reads_no_credential(runner, plan_file, geolens):
    FakeImport(geolens, [_layer(0, "Parcels")])
    result, _ = _migrate(
        runner, plan_file, "--only", A2, "--username", "gis_admin", "--password-stdin"
    )
    assert result.exit_code == 0, result.output


def test_an_inventory_rewritten_after_the_plan_is_refused(runner, plan_file, geolens):
    path = plan_file.parent / "arcgis-inventory.json"
    report = json.loads(path.read_text())
    report["generated_at"] = "2026-10-02T00:00:00Z"
    path.write_text(json.dumps(report))

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 2
    assert "rebuild the plan" in result.output
    assert geolens.seen == []


def test_a_commit_whose_answer_was_lost_is_not_repeated(runner, plan_file, geolens):
    import httpx

    service = FakeImport(geolens, [_layer(0, "Parcels")])
    commit = service.commit

    def commit_then_time_out(seen):
        commit(seen, "Parcels")
        raise httpx.ReadTimeout("no answer")

    preview = service.preview

    def preview_with_a_lost_commit(seen):
        reply = preview(seen)
        geolens.routes[f"POST /ingest/commit/{reply['job_id']}"] = commit_then_time_out
        return reply

    geolens.routes[PREVIEW] = preview_with_a_lost_commit
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 4
    [job] = _state(plan_file)["items"][A2]["layer_jobs"].values()

    geolens.routes[PREVIEW] = preview
    geolens.routes[f"POST /ingest/commit/{job}"] = lambda seen: commit(seen, "Parcels")
    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert service.previews == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["layer_datasets"] == {"0": dataset_id("Parcels")}
    assert entry["layer_jobs"] == {}
    # The lost commit's title and visibility aren't recorded, so they are
    # left, already the plan's.
    patches = [s.json() for s in geolens.seen if s.method == "PATCH"]
    assert not [p for p in patches if "title" in p or "visibility" in p]
    fields = service.fields[dataset_id("Parcels")]
    assert fields["title"] == "Parcels (public view)"
    assert fields["visibility"] == "public"


@pytest.mark.parametrize("edited", [True, False])
def test_a_resumed_job_whose_dataset_was_edited_is_not_written(
    runner, plan_file, geolens, edited
):
    import httpx

    service = FakeImport(geolens, [_layer(0, "Parcels")])
    commit = service.commit

    def commit_then_time_out(seen):
        commit(seen, "Parcels")
        raise httpx.ReadTimeout("no answer")

    preview = service.preview

    def preview_with_a_lost_commit(seen):
        reply = preview(seen)
        geolens.routes[f"POST /ingest/commit/{reply['job_id']}"] = commit_then_time_out
        return reply

    geolens.routes[PREVIEW] = preview_with_a_lost_commit
    _migrate(runner, plan_file, "--only", A2)
    parcels = dataset_id("Parcels")
    # A fresh import leaves no writer; an admin's feature edit stamps theirs.
    service.fields.setdefault(parcels, {}).update(
        {"updated_by": "00000000-0000-0000-0000-0000000000a1", "data_revision": 1}
        if edited
        else {"updated_by": None}
    )
    [job] = _state(plan_file)["items"][A2]["layer_jobs"].values()
    geolens.routes[PREVIEW] = preview
    geolens.routes[f"POST /ingest/commit/{job}"] = lambda seen: commit(seen, "Parcels")
    before = len(geolens.seen)

    result, _ = _migrate(runner, plan_file, "--only", A2)

    entry = _state(plan_file)["items"][A2]
    written = [
        s
        for s in geolens.seen[before:]
        if s.method in ("PATCH", "POST") and parcels in s.url
    ]
    if edited:
        assert result.exit_code == 1
        assert entry["error"] == (
            f"dataset {parcels} changed in GeoLens before its owner was handed "
            "over; it was left as it is"
        )
        assert written == [] and entry["last_update"] == {}
    else:
        assert result.exit_code == 0, result.output
        assert entry["status"] == "done"
        assert written


def test_a_recorded_job_geolens_no_longer_has_is_replaced(runner, plan_file, geolens):
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    service.job_errors["Parcels"] = "failed"
    _migrate(runner, plan_file, "--only", A2)
    [job] = _state(plan_file)["items"][A2]["layer_jobs"].values()
    del geolens.routes[f"GET /jobs/{job}"], geolens.routes[f"POST /ingest/commit/{job}"]
    del service.job_errors["Parcels"]

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert service.previews == 2
    assert _state(plan_file)["items"][A2]["layer_jobs"] == {}


def test_service_derived_notes_are_redacted(runner, plan_file, geolens):
    token = secrets.token_urlsafe(16)
    FakeImport(
        geolens,
        [_layer(0, f"Districts {token}", "Group Layer"), _layer(1, "Parcels")],
        needs_auth=True,
    )

    result, _ = _migrate(runner, plan_file, "--only", A1, "--token", token)

    assert result.exit_code == 0, result.output
    raw = (plan_file.parent / "arcgis-migration-state.json").read_text()
    assert token not in raw and "Districts [REDACTED]" in raw


def test_a_portal_sign_in_outage_exits_with_the_network_code(
    runner, plan_file, geolens, monkeypatch
):
    import urllib.error

    portal = FakePortal(portal_routes({"generateToken": urllib.error.URLError("down")}))
    monkeypatch.setattr(migrate, "build_opener", lambda: portal)
    FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": secrets.token_urlsafe(16)},
    )

    assert result.exit_code == 4


def test_a_refreshed_session_keeps_the_long_timeout_for_the_retry(
    fake_geolens, monkeypatch
):
    from geolens.api.auth import me_auth_me_get

    from geolens_cli._sdk_helpers import (
        DEFAULT_HTTP_TIMEOUT_SECONDS,
        long_request_timeout,
        make_client,
    )
    from geolens_cli.arcgis_portal import Redactor

    monkeypatch.setattr(
        "geolens_cli.auth.try_refresh", lambda instance: secrets.token_urlsafe(24)
    )
    replies = [
        (401, _problem(401, "expired")),
        {
            "id": OPERATOR,
            "username": "o",
            "email": None,
            "is_active": True,
            "status": "active",
            "last_login_at": None,
            "created_at": NOW,
            "roles": ["admin"],
            "can_reset_password": False,
        },
    ]
    fake_geolens.routes["GET /auth/me/"] = lambda seen: replies.pop(0)
    sdk = make_client(
        GEOLENS_INSTANCE, bearer_token=fake_geolens.token, provenance="stored-bearer"
    )
    geolens = session.GeoLens(sdk, GEOLENS_INSTANCE, Redactor())

    with long_request_timeout(geolens.client, timeout=600.0):
        geolens.call(me_auth_me_get.sync_detailed)

    assert [s.timeout["read"] for s in fake_geolens.seen] == [600.0, 600.0]
    assert (
        geolens.client.get_httpx_client().timeout.read == DEFAULT_HTTP_TIMEOUT_SECONDS
    )


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [("7", 7.0), ("nan", session.RATE_LIMIT_WAIT), (None, session.RATE_LIMIT_WAIT)],
)
def test_a_rate_limited_call_waits_the_servers_retry_after(
    fake_geolens, retry_after, expected
):
    from geolens.api.auth import me_auth_me_get

    from geolens_cli._sdk_helpers import make_client
    from geolens_cli.arcgis_portal import Redactor

    replies = [
        (
            429,
            _problem(429, "slow down"),
            {"Retry-After": retry_after} if retry_after else {},
        ),
        {
            "id": OPERATOR,
            "username": "o",
            "email": None,
            "is_active": True,
            "status": "active",
            "last_login_at": None,
            "created_at": NOW,
            "roles": ["admin"],
            "can_reset_password": False,
        },
    ]
    fake_geolens.routes["GET /auth/me/"] = lambda seen: replies.pop(0)
    sdk = make_client(GEOLENS_INSTANCE, bearer_token=fake_geolens.token)
    waits: list[float] = []
    geolens = session.GeoLens(sdk, GEOLENS_INSTANCE, Redactor(), sleep=waits.append)

    geolens.call(me_auth_me_get.sync_detailed)

    assert waits == [expected]


def test_generated_titles_stay_within_the_title_limit(runner, tmp_path, geolens):
    report_plan = _write_plan(tmp_path)
    plan = json.loads(report_plan.read_text())
    for item in plan["items"]:
        if item["id"] == A2:
            item["target"]["title"] = "T" * 600
    report_plan.write_text(json.dumps(plan))
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "L" * 400)])

    result, _ = _migrate(runner, report_plan, "--only", A2)

    assert result.exit_code == 0, result.output
    titles = [c["title"] for c in service.bodies("POST /ingest/commit/")]
    assert [len(title) for title in titles] == [500, 500]
    assert titles[0].endswith(" - Parcels")


def test_allowing_an_http_portal_never_sends_the_token_over_http(
    runner, tmp_path, geolens
):
    url = ORG_SERVICES.replace("https:", "http:") + "/Parcels/FeatureServer"
    plan_file = _write_plan(tmp_path, {A1: url})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    token = secrets.token_urlsafe(16)

    result, _ = _migrate(
        runner, plan_file, "--only", A1, "--token", token, "--allow-insecure-http"
    )

    assert result.exit_code == 1
    assert service.bodies(PROBE) == []
    assert all(token not in s.body.decode() for s in geolens.seen)


def test_a_rerun_gives_layers_imported_earlier_the_edited_target(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners")])
    service.job_errors["Owners"] = "boom"
    _migrate(runner, plan_file, "--only", A2)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] == A2:
            item["target"]["visibility"] = "private"
    plan_file.write_text(json.dumps(plan))
    del service.job_errors["Owners"]
    geolens.seen.clear()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    patches = [
        (s.url.rsplit("/", 1)[-1], s.json())
        for s in geolens.seen
        if s.method == "PATCH" and "visibility" in s.json()
    ]
    assert patches == [
        (
            dataset_id("Parcels"),
            {
                "title": "Parcels (public view) - Parcels",
                "visibility": "private",
                "expected_updated_at": "2026-10-01T00:00:00+00:00",
            },
        )
    ]
    # The failed job is committed again (refused as already processed), then
    # replaced by a fresh one.
    assert [c["visibility"] for c in service.bodies("POST /ingest/commit/")] == [
        "private",
        "private",
    ]


def test_a_rerun_of_an_item_whose_import_finished_skips_the_probe(
    runner, tmp_path, geolens
):
    """A rerun of an item whose import finished reads the source never, and still writes the item metadata and transfers its dataset."""
    plan_file = _write_plan(tmp_path, rows={A1: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    keyword = f"POST /records/{dataset_id('Parcels')}/keywords/"
    preview = service.preview

    def preview_then_break_keywords(seen):
        reply = preview(seen)
        geolens.routes[keyword] = (500, _problem(500, "database unavailable"))
        return reply

    geolens.routes[PREVIEW] = preview_then_break_keywords
    result, _ = _migrate(
        runner, plan_file, "--only", A1, "--token", secrets.token_urlsafe(16)
    )
    assert result.exit_code == 1
    assert _state(plan_file)["items"][A1]["status"] == "failed"

    service._serve_dataset(dataset_id("Parcels"))
    geolens.routes[PROBE] = (503, _problem(503, "the service is unavailable"))
    geolens.seen.clear()

    result, _ = _migrate(
        runner, plan_file, "--only", A1, "--token", secrets.token_urlsafe(16)
    )

    assert result.exit_code == 0, result.output
    assert not [
        s
        for s in geolens.seen
        if "/services/" in s.url or "/ingest/" in s.url or "/jobs/" in s.url
    ]
    entry = _state(plan_file)["items"][A1]
    assert entry["status"] == "done"
    assert entry["owner_id"] == OPERATOR
    assert list(entry["last_update"]) == [dataset_id("Parcels")]
    assert [s for s in geolens.seen if s.method == "POST" and "/keywords/" in s.url]


def test_a_plan_edit_reaches_the_recorded_datasets_without_a_probe(
    runner, tmp_path, geolens
):
    """A plan title and visibility edit reaches the recorded datasets on a rerun, which probes the source never."""
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners", "Table")])
    keyword = f"POST /records/{dataset_id('Parcels')}/keywords/"
    preview = service.preview
    previews: list[str] = []

    def preview_then_break_keywords(seen):
        reply = preview(seen)
        previews.append(seen.json()["layer_name"])
        if previews == ["Parcels", "Owners"]:
            geolens.routes[keyword] = (500, _problem(500, "database unavailable"))
        return reply

    geolens.routes[PREVIEW] = preview_then_break_keywords
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 1

    plan = json.loads(plan_file.read_text())
    for item_ in plan["items"]:
        if item_["id"] == A2:
            item_["target"]["title"] = "Renamed"
            item_["target"]["visibility"] = "private"
    plan_file.write_text(json.dumps(plan))
    service._serve_dataset(dataset_id("Parcels"))
    geolens.routes[PROBE] = (503, _problem(503, "the service is unavailable"))
    geolens.seen.clear()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert not [
        s
        for s in geolens.seen
        if "/services/" in s.url or "/ingest/" in s.url or "/jobs/" in s.url
    ]
    patches = [
        (s.url.rsplit("/", 1)[-1], s.json())
        for s in geolens.seen
        if s.method == "PATCH" and "visibility" in s.json()
    ]
    assert patches == [
        (
            dataset_id("Parcels"),
            {
                "title": "Renamed - Parcels",
                "visibility": "private",
                "expected_updated_at": "2026-10-01T00:00:00+00:00",
            },
        ),
        (
            dataset_id("Owners"),
            {
                "title": "Renamed - Owners",
                "visibility": "private",
                "expected_updated_at": "2026-10-01T00:00:00+00:00",
            },
        ),
    ]
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "done"
    assert list(entry["last_update"]) == [dataset_id("Parcels"), dataset_id("Owners")]


def _fail_after_the_import(runner, tmp_path, geolens, title: str | None = None):
    """An import whose layer commits and whose item metadata then fails."""
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    if title is not None:
        _set_plan_title(plan_file, title)
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    keyword = f"POST /records/{dataset_id('Parcels')}/keywords/"
    preview = service.preview

    def preview_then_break_keywords(seen):
        reply = preview(seen)
        geolens.routes[keyword] = (500, _problem(500, "database unavailable"))
        return reply

    geolens.routes[PREVIEW] = preview_then_break_keywords
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][A2]["status"] == "failed"
    return plan_file, service


def _edit_in_geolens(service, dataset: str | None = None, **fields) -> None:
    service.fields[dataset or dataset_id("Parcels")].update(
        fields, updated_at="2026-10-02T00:00:00Z", updated_by=OPERATOR
    )


def _set_plan_title(plan_file: Path, title: str) -> None:
    _set_plan_target(plan_file, title=title)


def _set_plan_target(plan_file: Path, **target) -> None:
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] == A2:
            item["target"].update(target)
    plan_file.write_text(json.dumps(plan))


def _resume(runner, plan_file, service, geolens, *, fixed=True, args=()):
    if fixed:
        service._serve_dataset(dataset_id("Parcels"))
    geolens.routes[PROBE] = (503, _problem(503, "the service is unavailable"))
    return _migrate(runner, plan_file, "--only", A2, *args)


def _kept_note(dataset: str) -> str:
    return f"kept the title dataset {dataset} has in GeoLens, not the plan's"


def test_a_resume_keeps_a_title_the_operator_edited_after_a_failed_pass(
    runner, tmp_path, geolens
):
    """A title and a visibility edited in GeoLens after the pass imported the layer are kept when the failed item resumes, and the record still holds the visibility the import gave."""
    plan_file, service = _fail_after_the_import(runner, tmp_path, geolens)
    _edit_in_geolens(service, title="Parcels, edited", visibility="internal")

    result, _ = _resume(runner, plan_file, service, geolens)

    assert result.exit_code == 0, result.output
    fields = service.fields[dataset_id("Parcels")]
    assert fields["title"] == "Parcels, edited"
    assert fields["visibility"] == "internal"
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "done"
    assert _kept_note(dataset_id("Parcels")) in entry["notes"]
    assert session.kept_visibility_note(dataset_id("Parcels")) in entry["notes"]
    assert entry["visibility"] == {dataset_id("Parcels"): "public"}


def test_a_kept_title_is_noted_once_when_a_sibling_layer_then_fails(
    runner, plan_file, geolens
):
    """The note is saved with the item a later layer fails, once however often the pass is retried."""
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners")])
    service.job_errors["Owners"] = "boom"
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    _edit_in_geolens(service, title="Parcels, edited")
    note = _kept_note(dataset_id("Parcels"))

    for _ in range(2):
        assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
        entry = _state(plan_file)["items"][A2]
        assert entry["status"] == "failed"
        assert entry["notes"].count(note) == 1
    del service.job_errors["Owners"]
    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert _state(plan_file)["items"][A2]["notes"].count(note) == 1


def test_each_resume_gives_an_unedited_dataset_the_plan_title_of_the_day(
    runner, tmp_path, geolens
):
    """The record follows each title a resume writes, so a later plan edit still lands."""
    plan_file, service = _fail_after_the_import(runner, tmp_path, geolens)
    _set_plan_title(plan_file, "Renamed")
    result, _ = _resume(runner, plan_file, service, geolens, fixed=False)
    assert result.exit_code == 1
    assert service.fields[dataset_id("Parcels")]["title"] == "Renamed"
    _set_plan_title(plan_file, "Renamed again")

    result, _ = _resume(runner, plan_file, service, geolens)

    assert result.exit_code == 0, result.output
    assert service.fields[dataset_id("Parcels")]["title"] == "Renamed again"


@pytest.mark.parametrize("record", ["missing", "dropped"])
def test_a_resume_without_a_title_record_keeps_a_title_that_differs_from_the_plan(
    runner, tmp_path, geolens, record
):
    """With no record of the title this command gave the dataset, from an older CLI's state or one the masker dropped, an edit can't be told from the import's title, so any title that differs from the plan's is kept."""
    plan_file, service = _fail_after_the_import(runner, tmp_path, geolens)
    path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(path.read_text())
    if record == "missing":
        del state["items"][A2]["title_baseline"]
    else:
        state["items"][A2]["title_baseline"] = {dataset_id("Parcels"): {}}
    path.write_text(json.dumps(state))
    _edit_in_geolens(service, title="Parcels, edited")

    result, _ = _resume(runner, plan_file, service, geolens)

    assert result.exit_code == 0, result.output
    assert service.fields[dataset_id("Parcels")]["title"] == "Parcels, edited"
    assert _kept_note(dataset_id("Parcels")) in _state(plan_file)["items"][A2]["notes"]


@pytest.mark.parametrize("change", ["edit", "rename"])
def test_a_rerun_after_a_sibling_layer_failed_keeps_an_edit_and_takes_a_rename(
    runner, plan_file, geolens, change
):
    """A pass that stops on one layer records the title of each layer it imported, so the rerun's fresh pass keeps an edit to it and still gives an unedited one the plan's new title."""
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners")])
    service.job_errors["Owners"] = "boom"
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    assert _state(plan_file)["items"][A2]["import_pass"] is None
    if change == "edit":
        _edit_in_geolens(service, title="Parcels, edited")
    else:
        _set_plan_title(plan_file, "Renamed")
    del service.job_errors["Owners"]

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    title = service.fields[dataset_id("Parcels")]["title"]
    assert title == ("Parcels, edited" if change == "edit" else "Renamed - Parcels")


def test_a_recovered_job_committed_by_an_earlier_run_keeps_an_edited_title(
    runner, plan_file, geolens
):
    """A job whose commit an earlier run landed gives no record of the title it got, so the rerun keeps a title that differs from the plan's."""
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    preview = service.preview
    finished: dict[str, Any] = {}

    def crash(_seen):
        raise KeyboardInterrupt

    def preview_then_crash_on_poll(seen):
        reply = preview(seen)
        route = f"GET /jobs/{reply['job_id']}"
        finished[route] = geolens.routes[route]
        geolens.routes[route] = crash
        return reply

    geolens.routes[PREVIEW] = preview_then_crash_on_poll
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 130
    _edit_in_geolens(service, title="Parcels, edited", visibility="internal")
    geolens.routes.update(finished)

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    fields = service.fields[dataset_id("Parcels")]
    assert fields["title"] == "Parcels, edited" and fields["visibility"] == "internal"
    notes = _state(plan_file)["items"][A2]["notes"]
    assert _kept_note(dataset_id("Parcels")) in notes
    assert session.kept_visibility_note(dataset_id("Parcels")) in notes


def test_each_resume_gives_an_unedited_dataset_the_plan_visibility_of_the_day(
    runner, tmp_path, geolens
):
    """With no edit in GeoLens the record follows each visibility a resume writes, so a later plan change still lands and nothing is noted as kept."""
    plan_file, service = _fail_after_the_import(runner, tmp_path, geolens)
    parcels = dataset_id("Parcels")
    _set_plan_target(plan_file, visibility="internal")
    result, _ = _resume(runner, plan_file, service, geolens, fixed=False)
    assert result.exit_code == 1
    assert service.fields[parcels]["visibility"] == "internal"
    assert _state(plan_file)["items"][A2]["visibility"] == {parcels: "internal"}
    _set_plan_target(plan_file, visibility="private")

    result, _ = _resume(runner, plan_file, service, geolens)

    assert result.exit_code == 0, result.output
    assert service.fields[parcels]["visibility"] == "private"
    entry = _state(plan_file)["items"][A2]
    assert entry["visibility"] == {parcels: "private"}
    assert session.kept_visibility_note(parcels) not in entry["notes"]


def test_a_resume_without_a_visibility_record_keeps_one_that_differs_from_the_plan(
    runner, tmp_path, geolens
):
    """A state file an older CLI wrote before the handover holds no visibility record. A dataset someone has written since its import may hold an edit, so a visibility that differs from the plan's is kept and noted, and no record is made up for it."""
    plan_file, service = _fail_after_the_import(runner, tmp_path, geolens)
    path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(path.read_text())
    del state["items"][A2]["visibility"]
    path.write_text(json.dumps(state))
    _edit_in_geolens(service, visibility="internal")

    result, _ = _resume(runner, plan_file, service, geolens)

    assert result.exit_code == 0, result.output
    parcels = dataset_id("Parcels")
    assert service.fields[parcels]["visibility"] == "internal"
    entry = _state(plan_file)["items"][A2]
    assert session.kept_visibility_note(parcels) in entry["notes"]
    assert entry["visibility"] == {}


@pytest.mark.parametrize("change", ["edit", "plan"])
def test_a_rerun_after_a_sibling_layer_failed_keeps_a_visibility_edit_and_takes_the_plans(
    runner, plan_file, geolens, change
):
    """A pass that stops on one layer records the visibility each imported layer was committed with, so the rerun's fresh pass keeps an edit to it and still gives an unedited one the plan's new visibility."""
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners")])
    service.job_errors["Owners"] = "boom"
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    if change == "edit":
        _edit_in_geolens(service, visibility="internal")
    else:
        _set_plan_target(plan_file, visibility="private")
    del service.job_errors["Owners"]

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    held = service.fields[dataset_id("Parcels")]["visibility"]
    assert held == ("internal" if change == "edit" else "private")


def _adopt(geolens, **held) -> tuple[FakeImport, str]:
    """A service whose one layer GeoLens already holds as a dataset."""
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    earlier = dataset_id("earlier")
    service.duplicates["Parcels"] = earlier
    service.fields[earlier] = {"title": "Old title", "visibility": "internal", **held}
    return service, earlier


def test_a_visibility_the_plan_came_to_match_before_the_handover_stays_the_operators(
    runner, tmp_path, geolens
):
    """Import public, edit to internal, plan internal, plan private: a plan that matches a kept visibility doesn't make it this command's, so the edit survives the next plan change."""
    plan_file, service = _fail_after_the_import(runner, tmp_path, geolens)
    parcels = dataset_id("Parcels")
    _edit_in_geolens(service, visibility="internal")
    _set_plan_target(plan_file, visibility="internal")
    result, _ = _resume(runner, plan_file, service, geolens, fixed=False)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][A2]["visibility"] == {parcels: "public"}
    _set_plan_target(plan_file, visibility="private")

    result, _ = _resume(runner, plan_file, service, geolens)

    assert result.exit_code == 0, result.output
    assert service.fields[parcels]["visibility"] == "internal"
    entry = _state(plan_file)["items"][A2]
    assert entry["visibility"] == {parcels: "public"}
    assert entry["notes"].count(session.kept_visibility_note(parcels)) == 1


def test_a_reused_dataset_whose_first_read_failed_is_still_adopted_on_the_retry(
    runner, plan_file, geolens
):
    """A dataset GeoLens already held counts as adopted only once it has been read, so a retry after that read failed still gives it the plan's title and visibility."""
    service, earlier = _adopt(geolens)
    serve = service._serve_dataset

    def serve_unreadable(dataset: str) -> None:
        serve(dataset)
        unavailable = (500, _problem(500, "database unavailable"))
        geolens.routes[f"GET /datasets/{dataset}"] = unavailable

    service._serve_dataset = serve_unreadable
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    assert _state(plan_file)["items"][A2]["reused"] == []
    service._serve_dataset = serve

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    fields = service.fields[earlier]
    assert fields["title"] == "Parcels (public view)"
    assert fields["visibility"] == "public"
    assert _state(plan_file)["items"][A2]["reused"] == [earlier]


def _adopt_then_fail(runner, tmp_path, geolens):
    """A run that adopts the dataset GeoLens already held for the item's layer
    and then fails at the item metadata. The last value returned lets the
    metadata through again."""
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service, earlier = _adopt(geolens)
    keyword = f"POST /records/{earlier}/keywords/"
    serve = service._serve_dataset

    def serve_then_break_keywords(dataset: str) -> None:
        serve(dataset)
        geolens.routes[keyword] = (500, _problem(500, "database unavailable"))

    def mend() -> None:
        service._serve_dataset = serve
        serve(earlier)

    service._serve_dataset = serve_then_break_keywords
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    return plan_file, service, earlier, mend


def test_a_reused_dataset_keeps_a_title_and_visibility_edited_after_its_adoption(
    runner, tmp_path, geolens
):
    """The plan's title and visibility are written when a dataset GeoLens already held is first adopted. When the item then fails and both are edited in GeoLens, the retry keeps the edits and notes them once."""
    plan_file, service, earlier, mend = _adopt_then_fail(runner, tmp_path, geolens)
    adopted = service.fields[earlier]
    assert adopted["title"] == "Parcels (public view)"
    assert adopted["visibility"] == "public"
    _edit_in_geolens(service, earlier, title="Parcels, edited", visibility="private")
    mend()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    fields = service.fields[earlier]
    assert fields["title"] == "Parcels, edited" and fields["visibility"] == "private"
    entry = _state(plan_file)["items"][A2]
    assert entry["notes"].count(_kept_note(earlier)) == 1
    assert entry["notes"].count(session.kept_visibility_note(earlier)) == 1
    assert entry["title_baseline"] == {earlier: {"title": "Parcels (public view)"}}
    assert entry["visibility"] == {earlier: "public"}


def test_a_reused_dataset_nobody_edited_takes_a_plan_change_on_the_retry(
    runner, tmp_path, geolens
):
    """With no edit since its adoption, a reused dataset still takes the plan's new title and visibility when the failed item is retried."""
    plan_file, service, earlier, mend = _adopt_then_fail(runner, tmp_path, geolens)
    _set_plan_target(plan_file, title="Renamed", visibility="private")
    mend()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    fields = service.fields[earlier]
    assert fields["title"] == "Renamed" and fields["visibility"] == "private"


def test_a_reused_dataset_whose_first_write_was_refused_is_still_adopted_on_the_retry(
    runner, plan_file, geolens
):
    """What a reused dataset held when it was adopted is recorded before the write, so a retry after GeoLens refused that write still gives it the plan's title and visibility, unless someone edited it in between."""
    service, earlier = _adopt(geolens)
    serve = service._serve_dataset

    def serve_refused(dataset: str) -> None:
        serve(dataset)
        detail = "Cannot restrict visibility: dataset is used in shared maps: Seed"
        geolens.routes[f"PATCH /datasets/{dataset}"] = (422, _problem(422, detail))

    service._serve_dataset = serve_refused
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    assert service.fields[earlier]["title"] == "Old title"
    service._serve_dataset = serve

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    fields = service.fields[earlier]
    assert fields["title"] == "Parcels (public view)"
    assert fields["visibility"] == "public"


def test_a_rerun_after_a_partly_failed_import_probes_again(runner, plan_file, geolens):
    """A rerun after a layer import failed part way probes the source again and imports the layer that failed."""
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners")])
    service.job_errors["Owners"] = "boom"
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 1
    assert _state(plan_file)["items"][A2]["layer_datasets"] == {
        "0": dataset_id("Parcels")
    }
    del service.job_errors["Owners"]
    geolens.seen.clear()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert len(service.bodies(PROBE)) == 1
    assert [b["layer_name"] for b in service.bodies(PREVIEW)] == ["Owners"]
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "done"
    assert entry["dataset_ids"] == [dataset_id("Parcels"), dataset_id("Owners")]


def test_a_rerun_reports_the_left_out_layers_the_import_recorded(
    runner, tmp_path, geolens
):
    """A rerun of an item whose import finished reports the same left-out layer notes, which it takes from the state file."""
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(
        geolens,
        [
            _layer(0, "Districts", "Group Layer"),
            _layer(1, "Parcels", parent_layer_id=0),
        ],
    )
    keyword = f"POST /records/{dataset_id('Parcels')}/keywords/"
    preview = service.preview

    def preview_then_break_keywords(seen):
        reply = preview(seen)
        geolens.routes[keyword] = (500, _problem(500, "database unavailable"))
        return reply

    geolens.routes[PREVIEW] = preview_then_break_keywords
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 1

    service._serve_dataset(dataset_id("Parcels"))
    geolens.routes[PROBE] = (503, _problem(503, "the service is unavailable"))
    geolens.seen.clear()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert not [
        s
        for s in geolens.seen
        if "/services/" in s.url or "/ingest/" in s.url or "/jobs/" in s.url
    ]
    notes = _state(plan_file)["items"][A2]["notes"]
    assert notes == ["Districts: Group Layer layer, not imported"]


def test_a_rerun_of_a_private_item_whose_import_finished_needs_no_credential(
    runner, tmp_path, geolens
):
    """A rerun of a private item whose import finished starts without an ArcGIS credential and still transfers its dataset."""
    plan_file = _write_plan(tmp_path, rows={A1: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    keyword = f"POST /records/{dataset_id('Parcels')}/keywords/"
    preview = service.preview

    def preview_then_break_keywords(seen):
        reply = preview(seen)
        geolens.routes[keyword] = (500, _problem(500, "database unavailable"))
        return reply

    geolens.routes[PREVIEW] = preview_then_break_keywords
    result, _ = _migrate(
        runner, plan_file, "--only", A1, "--token", secrets.token_urlsafe(16)
    )
    assert result.exit_code == 1
    assert _state(plan_file)["items"][A1]["status"] == "failed"

    service._serve_dataset(dataset_id("Parcels"))
    geolens.routes[PROBE] = (503, _problem(503, "the service is unavailable"))
    geolens.seen.clear()

    result, _ = _migrate(runner, plan_file, "--only", A1)

    assert result.exit_code == 0, result.output
    assert not [
        s
        for s in geolens.seen
        if "/services/" in s.url or "/ingest/" in s.url or "/jobs/" in s.url
    ]
    entry = _state(plan_file)["items"][A1]
    assert entry["status"] == "done"
    assert list(entry["last_update"]) == [dataset_id("Parcels")]
    assert entry["owner_id"] == OPERATOR


def test_a_rerun_with_a_password_signs_no_portal_in(
    runner, tmp_path, geolens, monkeypatch
):
    """A rerun of a private item whose import finished signs no portal in, even with a password at hand."""
    plan_file = _write_plan(tmp_path, rows={A1: ITEM_TEXT})
    portal = FakePortal(portal_routes())
    monkeypatch.setattr(migrate, "build_opener", lambda: portal)
    service = FakeImport(geolens, [_layer(0, "Parcels")], needs_auth=True)
    keyword = f"POST /records/{dataset_id('Parcels')}/keywords/"
    preview = service.preview

    def preview_then_break_keywords(seen):
        reply = preview(seen)
        geolens.routes[keyword] = (500, _problem(500, "database unavailable"))
        return reply

    geolens.routes[PREVIEW] = preview_then_break_keywords
    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": secrets.token_urlsafe(16)},
    )
    assert result.exit_code == 1
    assert _state(plan_file)["items"][A1]["status"] == "failed"

    service._serve_dataset(dataset_id("Parcels"))
    geolens.routes[PROBE] = (503, _problem(503, "the service is unavailable"))
    geolens.seen.clear()
    before = len(portal.seen)

    result, _ = _migrate(
        runner,
        plan_file,
        "--only",
        A1,
        "--username",
        "gis_admin",
        env={"ARCGIS_PASSWORD": secrets.token_urlsafe(22)},
    )

    assert result.exit_code == 0, result.output
    assert portal.seen[before:] == []
    assert not [
        s
        for s in geolens.seen
        if "/services/" in s.url or "/ingest/" in s.url or "/jobs/" in s.url
    ]
    entry = _state(plan_file)["items"][A1]
    assert entry["status"] == "done"
    assert list(entry["last_update"]) == [dataset_id("Parcels")]


def test_a_state_file_without_the_recorded_import_resumes_the_full_import(
    runner, plan_file, geolens
):
    """A state file written without the recorded import loads, and a rerun probes the service and imports as before."""
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 0, result.output
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(state_path.read_text())
    assert state["items"][A2].get("import_pass") == {
        "notes": [],
        "layers": {"0": {"label": "Parcels", "layer_id": "0"}},
        "named_beside": {},
    }
    del state["items"][A2]["import_pass"]
    state["items"][A2]["status"] = "pending"
    state["items"][A2]["last_update"] = {}
    state_path.write_text(json.dumps(state))

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert len(service.bodies(PROBE)) == 2
    assert len(service.bodies(PREVIEW)) == 1
    assert _state(plan_file)["items"][A2]["status"] == "done"


ITEM_TEXT = {
    "snippet": "Tax parcels",
    "description": "<p>Parcels from the <b>assessor</b> &amp; the clerk.</p><p>Updated weekly.</p>",
    "access_information": "Example County GIS",
    "license_info": "<div>CC BY 4.0</div>",
    "tags": ["parcels", "cadastre", "parcels"],
}


def test_item_metadata_is_written_onto_the_datasets(runner, tmp_path, geolens):
    plan_file = _write_plan(
        tmp_path, rows={A2: ITEM_TEXT}, portal={"name": "Example County"}
    )
    service = FakeImport(geolens, [_layer(0, "Parcels")])

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    [patch] = [
        s.json() for s in geolens.seen if s.method == "PATCH" and "summary" in s.json()
    ]
    assert patch == {
        "summary": "Tax parcels\n\nParcels from the assessor & the clerk.\nUpdated weekly.",
        "attribution": "Example County GIS",
        "license": "CC BY 4.0",
        "source_organization": "Example County",
        "expected_updated_at": "2026-10-01T00:00:00+00:00",
    }
    assert service.keywords[dataset_id("Parcels")] == ["parcels", "cadastre"]
    entry = _state(plan_file)["items"][A2]
    assert entry["record_ids"] == [dataset_id("Parcels")]
    assert entry["metadata_baseline"][dataset_id("Parcels")]["summary"].startswith(
        "Tax parcels"
    )


def test_a_summary_edited_in_geolens_is_kept_on_rerun(runner, tmp_path, geolens):
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners")])
    service.job_errors["Owners"] = "boom"
    _migrate(runner, plan_file, "--only", A2)
    service.summaries[dataset_id("Parcels")] = "Written by a person"
    del service.job_errors["Owners"]
    geolens.seen.clear()

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert service.summaries[dataset_id("Parcels")] == "Written by a person"
    assert service.summaries[dataset_id("Owners")].startswith("Tax parcels")


def test_a_failed_metadata_write_fails_the_item_and_a_rerun_redoes_only_it(
    runner, tmp_path, geolens
):
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    keyword = f"POST /records/{dataset_id('Parcels')}/keywords/"
    preview = service.preview

    def preview_then_break_keywords(seen):
        reply = preview(seen)
        geolens.routes[keyword] = (500, _problem(500, "database unavailable"))
        return reply

    geolens.routes[PREVIEW] = preview_then_break_keywords
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "failed" and "item metadata" in entry["error"]
    assert entry["dataset_ids"] == [dataset_id("Parcels")]
    # The summary was written before the keyword failed; a rerun has to be
    # able to tell it from an edit.
    assert entry["metadata_baseline"][dataset_id("Parcels")]["summary"].startswith(
        "Tax parcels"
    )

    geolens.routes[PREVIEW] = preview
    service._serve_dataset(dataset_id("Parcels"))
    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert service.previews == 1
    assert service.keywords[dataset_id("Parcels")] == ["parcels", "cadastre"]


def test_a_transfer_that_landed_before_a_later_one_failed_is_kept(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Owners", "Table")])
    parcels, owners = dataset_id("Parcels"), dataset_id("Owners")
    serve = service._serve_dataset
    refuse = {"owners": True}

    def serve_refusing_the_second_transfer(dataset: str) -> None:
        serve(dataset)
        patch = geolens.routes[f"PATCH /datasets/{dataset}"]

        def patch_or_refuse(seen):
            if dataset == owners and "owner_id" in seen.json() and refuse["owners"]:
                return (503, _problem(503, "Transfer unavailable"))
            return patch(seen)

        geolens.routes[f"PATCH /datasets/{dataset}"] = patch_or_refuse

    service._serve_dataset = serve_refusing_the_second_transfer

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "failed" and "Transfer unavailable" in entry["error"]
    transferred = entry["last_update"][parcels]
    assert list(entry["last_update"]) == [parcels]

    # The new owner edits the handed-over dataset before the retry.
    service.fields[parcels].update(
        {
            "updated_at": "2026-10-02T00:00:00Z",
            "updated_by": "someone",
            "data_revision": 1,
        }
    )
    refuse["owners"] = False
    before = len(geolens.seen)

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert not [
        s
        for s in geolens.seen[before:]
        if s.method in ("PATCH", "POST") and parcels in s.url
    ]
    entry = _state(plan_file)["items"][A2]
    assert entry["last_update"][parcels] == transferred
    assert owners in entry["last_update"]


def _rerun_as_pending(runner, plan_file):
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(state_path.read_text())
    state["items"][A2]["status"] = "pending"
    # A recorded last update would mark the dataset as already handed over.
    state["items"][A2]["last_update"] = {}
    state_path.write_text(json.dumps(state))
    return _migrate(runner, plan_file, "--only", A2)


def test_a_rerun_keeps_every_metadata_edit_made_in_geolens(runner, tmp_path, geolens):
    plan_file = _write_plan(
        tmp_path, rows={A2: ITEM_TEXT}, portal={"name": "Example County"}
    )
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    _migrate(runner, plan_file, "--only", A2)
    parcels = dataset_id("Parcels")
    service.summaries[parcels] = ""
    service.fields[parcels].update(
        {"license": "Internal use only", "source_organization": "Planning"}
    )
    service.keywords[parcels].remove("cadastre")
    geolens.seen.clear()

    result, _ = _rerun_as_pending(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert [
        s for s in geolens.seen if s.method == "PATCH" and "summary" in s.json()
    ] == []
    assert service.summaries[parcels] == ""
    assert service.fields[parcels]["license"] == "Internal use only"
    assert service.fields[parcels]["source_organization"] == "Planning"
    assert service.keywords[parcels] == ["parcels"]
    notes = _state(plan_file)["items"][A2]["notes"]
    assert any("summary" in n for n in notes)
    assert any("license" in n for n in notes)
    assert any("source organization" in n for n in notes)
    assert any("'cadastre'" in n for n in notes)
    assert not any("attribution" in n for n in notes)


def test_a_rerun_still_writes_fields_nobody_edited(runner, tmp_path, geolens):
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    _migrate(runner, plan_file, "--only", A2)
    parcels = dataset_id("Parcels")
    service.fields[parcels]["license"] = "CC BY 4.0"
    service.keywords[parcels].append("added by a person")

    result, _ = _rerun_as_pending(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert service.keywords[parcels] == ["parcels", "cadastre", "added by a person"]
    assert _state(plan_file)["items"][A2]["notes"] == []


def test_a_mixed_case_tag_is_not_reported_as_removed_on_rerun(
    runner, tmp_path, geolens
):
    rows = {A2: {**ITEM_TEXT, "tags": ["Roads", "roads"]}}
    plan_file = _write_plan(tmp_path, rows=rows)
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    _migrate(runner, plan_file, "--only", A2)
    assert service.keywords[dataset_id("Parcels")] == ["roads"]

    result, _ = _rerun_as_pending(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert _state(plan_file)["items"][A2]["notes"] == []


def test_the_same_text_under_another_keyword_type_does_not_count_as_present(
    runner, tmp_path, geolens
):
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    parcels = dataset_id("Parcels")
    preview = service.preview

    def preview_with_a_place_keyword(seen):
        reply = preview(seen)
        service.other_keywords[parcels] = [
            {
                "id": _uuid("4f", "parcels"),
                "record_id": parcels,
                "keyword": "parcels",
                "vocabulary_uri": None,
                "keyword_type": "place",
                "inherited": False,
            }
        ]
        return reply

    geolens.routes[PREVIEW] = preview_with_a_place_keyword

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert service.keywords[parcels] == ["parcels", "cadastre"]


def test_an_edit_that_matches_the_source_keeps_the_old_baseline(
    runner, tmp_path, geolens
):
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    _migrate(runner, plan_file, "--only", A2)
    parcels = dataset_id("Parcels")
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state = json.loads(state_path.read_text())
    # The migration once wrote another license; a person has since set the
    # value the source now holds.
    state["items"][A2]["metadata_baseline"][parcels]["license"] = "Older license"
    state_path.write_text(json.dumps(state))
    assert service.fields[parcels]["license"] == "CC BY 4.0"

    result, _ = _rerun_as_pending(runner, plan_file)

    assert result.exit_code == 0, result.output
    baseline = _state(plan_file)["items"][A2]["metadata_baseline"][parcels]
    assert baseline["license"] == "Older license"


def test_a_keyword_the_record_holds_as_inherited_is_present_not_removed(
    runner, tmp_path, geolens
):
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    parcels = dataset_id("Parcels")
    preview = service.preview

    def preview_with_an_inherited_keyword(seen):
        reply = preview(seen)
        service.other_keywords[parcels] = [
            {
                "id": _uuid("4f", "parcels"),
                "record_id": parcels,
                "keyword": "parcels",
                "vocabulary_uri": None,
                "keyword_type": "theme",
                "inherited": True,
            }
        ]
        return reply

    geolens.routes[PREVIEW] = preview_with_an_inherited_keyword
    _migrate(runner, plan_file, "--only", A2)
    assert service.keywords[parcels] == ["cadastre"]

    result, _ = _rerun_as_pending(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert _state(plan_file)["items"][A2]["notes"] == []


def test_a_keyword_written_before_a_failure_is_remembered(runner, tmp_path, geolens):
    plan_file = _write_plan(tmp_path, rows={A2: ITEM_TEXT})
    service = FakeImport(geolens, [_layer(0, "Parcels")])
    parcels = dataset_id("Parcels")
    preview = service.preview
    keyword_route = f"POST /records/{parcels}/keywords/"

    def preview_then_break_the_second_keyword(seen):
        reply = preview(seen)
        working = geolens.routes[keyword_route]

        def first_only(seen):
            if seen.json()["keyword"] == "cadastre":
                return (500, _problem(500, "database unavailable"))
            return working(seen)

        geolens.routes[keyword_route] = first_only
        return reply

    geolens.routes[PREVIEW] = preview_then_break_the_second_keyword
    result, _ = _migrate(runner, plan_file, "--only", A2)
    assert result.exit_code == 1
    assert service.keywords[parcels] == ["parcels"]
    assert _state(plan_file)["items"][A2]["metadata_baseline"][parcels]["keywords"] == [
        "parcels"
    ]

    service.keywords[parcels].remove("parcels")
    geolens.routes[PREVIEW] = preview
    service._serve_dataset(parcels)
    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert service.keywords[parcels] == ["cadastre"]
    assert any("'parcels'" in n for n in _state(plan_file)["items"][A2]["notes"])


def test_same_named_layers_without_ids_are_told_apart_by_position():
    from geolens_cli.arcgis_migrate_layers import _titles

    assert _titles("Base", [("Parcels", None), ("Parcels", None)]) == [
        "Base - Parcels (#1)",
        "Base - Parcels (#2)",
    ]


def test_same_named_layers_mixing_missing_and_real_ids_stay_distinct():
    from geolens_cli.arcgis_migrate_layers import _titles

    titles = _titles("Base", [("Parcels", None), ("Parcels", "7")])
    assert titles == ["Base - Parcels (#1)", "Base - Parcels (7)"]


def test_a_position_tag_never_matches_a_numeric_layer_id():
    from geolens_cli.arcgis_migrate_layers import _titles

    titles = _titles("Base", [("Parcels", None), ("Parcels", "1")])
    assert titles == ["Base - Parcels (#1)", "Base - Parcels (1)"]


MULTIPATCH = {
    "code": "unsupported_geometry",
    "message": (
        "This layer holds multipatch geometry, which cannot be imported. "
        "Publish it as a feature layer with another geometry type."
    ),
    "geometry_type": "esriGeometryMultiPatch",
}
MULTIPATCH_NOTE = (
    "Buildings: This layer holds multipatch geometry, which cannot be imported. "
    "Publish it as a feature layer with another geometry type; layer not imported"
)


def _refuse_preview(geolens, service: FakeImport, name: str, detail: Any) -> None:
    def preview(seen):
        if seen.json()["layer_name"] == name:
            return (422, _problem(422, detail))
        return service.preview(seen)

    geolens.routes[PREVIEW] = preview


def _skip_all_but(plan_file: Path, keep: str) -> None:
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != keep:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))


def _previews(geolens) -> int:
    return sum(1 for s in geolens.seen if s.url.endswith("/services/preview/"))


def test_a_layer_geolens_can_never_import_skips_the_item_with_the_reason(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Buildings")])
    _refuse_preview(geolens, service, "Buildings", MULTIPATCH)

    result, payload = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "skipped" and entry["error"] is None
    assert entry["notes"] == [MULTIPATCH_NOTE]
    assert entry["import_pass"] is None and entry["dataset_ids"] == []
    report = json.loads((plan_file.parent / "arcgis-migration-report.json").read_text())
    assert {"item": A2, "kind": "skipped_layer", "text": MULTIPATCH_NOTE} in report[
        "follow_ups"
    ]


@pytest.mark.parametrize(
    "detail",
    [
        "Layer could not be read",
        {"code": "endpoint_check_failed", "message": "unreachable", "field": "url"},
    ],
)
def test_a_refusal_without_a_permanent_code_still_fails_the_item(
    runner, plan_file, geolens, detail
):
    service = FakeImport(geolens, [_layer(0, "Buildings")])
    _refuse_preview(geolens, service, "Buildings", detail)

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "failed" and "preview failed" in entry["error"]


def test_an_item_an_earlier_run_failed_on_that_refusal_is_skipped_after_one_preview(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Buildings")])
    _refuse_preview(geolens, service, "Buildings", "Layer could not be read")
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    assert _state(plan_file)["items"][A2]["status"] == "failed"
    _refuse_preview(geolens, service, "Buildings", MULTIPATCH)
    before = _previews(geolens)

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    assert _previews(geolens) == before + 1
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "skipped" and entry["error"] is None


def test_cutover_still_lists_an_item_skipped_for_a_layer_that_cannot_import(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Buildings")])
    _refuse_preview(geolens, service, "Buildings", MULTIPATCH)
    _skip_all_but(plan_file, A2)
    assert _migrate(runner, plan_file)[0].exit_code == 0

    result, payload = _migrate(runner, plan_file, "--cutover")

    assert result.exit_code == 1
    assert payload["cutover"]["refused"] == ["unfinished-items"]
    [check] = payload["cutover"]["checks"]
    reasons = [found["reason"] for found in check["items"] if found["item"] == A2]
    assert reasons == ["skipped", MULTIPATCH_NOTE]


def test_other_layers_still_import_beside_a_layer_that_cannot(
    runner, plan_file, geolens
):
    service = FakeImport(geolens, [_layer(0, "Parcels"), _layer(1, "Buildings")])
    _refuse_preview(geolens, service, "Buildings", MULTIPATCH)

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "done"
    assert entry["dataset_ids"] == [dataset_id("Parcels")]
    assert entry["left_behind"] == [MULTIPATCH_NOTE]
    assert MULTIPATCH_NOTE in entry["notes"]


def test_a_refusal_is_kept_when_a_later_layer_fails_the_item(
    runner, plan_file, geolens
):
    from types import SimpleNamespace

    from geolens_cli import arcgis_migrate_webmaps as webmaps
    from geolens_cli.arcgis_migrate_state import ItemState

    FakeImport(geolens, [_layer(0, "Buildings"), _layer(1, "Parcels")])

    def preview(seen):
        name = seen.json()["layer_name"]
        if name == "Buildings":
            return (422, _problem(422, MULTIPATCH))
        return (503, _problem(503, "unavailable"))

    geolens.routes[PREVIEW] = preview

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "failed"
    assert entry["left_behind"] == [MULTIPATCH_NOTE]
    assert set(entry["refused_layers"]) == {"0"}
    url = "https://services.example.com/arcgis/rest/services/Land/FeatureServer"
    webmap = {
        "operationalLayers": [
            {
                "id": f"l{n}",
                "itemId": A2,
                "layerType": "ArcGISFeatureLayer",
                "url": f"{url}/{n}",
            }
            for n in (0, 1)
        ]
    }
    ctx = SimpleNamespace(
        aliases={},
        items={A2: ItemState.from_dict(entry)},
        importable={A2},
        inventory={A2: {"url": entry["service_url"]}},
    )
    assert webmaps._unimported(ctx, webmap, {}) == ["l1"]


def _root_reference(entry: dict, url: str | None = None) -> tuple[Any, dict]:
    """A web map context and a web map whose one layer names A2's service root."""
    from types import SimpleNamespace

    from geolens_cli.arcgis_migrate_state import ItemState

    root = "https://services.example.com/arcgis/rest/services/Land/FeatureServer"
    webmap = {
        "operationalLayers": [
            {"id": "root", "itemId": A2, "layerType": "ArcGISFeatureLayer", "url": root}
        ]
    }
    ctx = SimpleNamespace(
        aliases={},
        items={A2: ItemState.from_dict(entry)},
        importable={A2},
        inventory={A2: {"url": url or entry["service_url"]}},
    )
    return ctx, webmap


def test_a_root_reference_waits_while_a_layer_of_its_service_is_still_owed(
    runner, plan_file, geolens
):
    from geolens_cli import arcgis_migrate_webmaps as webmaps

    service = FakeImport(geolens, [_layer(0, "Buildings"), _layer(1, "Parcels")])
    flaky = {"on": True}

    def preview(seen):
        name = seen.json()["layer_name"]
        if name == "Buildings":
            return (422, _problem(422, MULTIPATCH))
        if flaky["on"]:
            return (503, _problem(503, "unavailable"))
        return service.preview(seen)

    geolens.routes[PREVIEW] = preview
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1
    ctx, webmap = _root_reference(_state(plan_file)["items"][A2])
    assert webmaps._unimported(ctx, webmap, {}) == ["root"]

    flaky["on"] = False
    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    ctx, webmap = _root_reference(_state(plan_file)["items"][A2])
    assert webmaps.match_datasets(ctx, webmap) == {"root": dataset_id("Parcels")}


def test_a_root_reference_is_not_waited_on_when_every_layer_was_refused(
    runner, plan_file, geolens
):
    from geolens_cli import arcgis_migrate_webmaps as webmaps

    FakeImport(geolens, [_layer(0, "Buildings"), _layer(1, "Annex")])
    geolens.routes[PREVIEW] = (422, _problem(422, MULTIPATCH))
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 0
    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "skipped"

    ctx, webmap = _root_reference(entry)
    assert webmaps._unimported(ctx, webmap, {}) == []


def test_a_refusal_on_an_earlier_service_does_not_hide_the_new_services_layer(
    runner, plan_file, geolens
):
    from geolens_cli import arcgis_migrate_webmaps as webmaps

    service = FakeImport(geolens, [_layer(0, "Buildings")])
    _refuse_preview(geolens, service, "Buildings", MULTIPATCH)
    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 0
    assert set(_state(plan_file)["items"][A2]["refused_layers"]) == {"0"}
    moved = "https://services.example.com/arcgis/rest/services/Moved/FeatureServer"
    inventory = plan_file.parent / "arcgis-inventory.json"
    report = json.loads(inventory.read_text())
    for row in report["items"]:
        if row["id"] == A2:
            row["url"] = moved
    inventory.write_text(json.dumps(report))
    geolens.routes[PROBE] = (503, _problem(503, "service unavailable"))

    assert _migrate(runner, plan_file, "--only", A2)[0].exit_code == 1

    entry = _state(plan_file)["items"][A2]
    assert entry["status"] == "failed"
    assert entry["refused_layers"] == {} and entry["left_behind"] == []
    ctx, webmap = _root_reference(entry, moved)
    webmap["operationalLayers"][0]["url"] = f"{moved}/0"
    assert webmaps._unimported(ctx, webmap, {}) == ["root"]


@pytest.mark.parametrize("read", [True, None], ids=["read", "unread"])
def test_a_refused_layer_reports_no_property_as_carried_over(
    runner, plan_file, geolens, read
):
    buildings = _layer(1, "Buildings", has_m=True, properties_read=read)
    service = FakeImport(geolens, [_layer(0, "Parcels"), buildings])
    _refuse_preview(geolens, service, "Buildings", MULTIPATCH)

    result, _ = _migrate(runner, plan_file, "--only", A2)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][A2]
    assert [n for n in entry["notes"] if "Buildings" in n] == [MULTIPATCH_NOTE]
    assert "1" not in entry["layer_notes"] and "1" not in entry["layers_unread"]
