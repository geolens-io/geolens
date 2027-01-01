"""Manifest version 2 (preview): schema choice, upload before apply, reporting."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import yaml

from geolens_cli import manifest_apply as _manifest_apply
from geolens_cli import publish as publish_module
from geolens_cli._sdk_helpers import EXIT_NETWORK, EXIT_SERVER, EXIT_USAGE
from geolens_cli.main import AppState, _upload_manifest_sources, app
from geolens_cli.manifest import (
    load_manifest,
    manifest_schema,
    minimal_manifest_text,
    validate_manifest,
)

from .test_manifest_apply import FakeResponse, FakeSdk

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_FIXTURE = (
    REPO_ROOT / "backend" / "tests" / "fixtures" / "publish_manifest_v2.schema.json"
)
BUNDLED_V2 = (
    Path(__file__).resolve().parents[1]
    / "geolens_cli"
    / "manifest"
    / "schemas"
    / "geolens-manifest-v2.schema.json"
)

UNUSED_UPLOAD_MESSAGE = (
    "Manifest dataset entry is unchanged: the uploaded file matches the last "
    "apply. Cancel the unused upload."
)
JOB_ID = UUID("11111111-1111-1111-1111-111111111111")
ROADS = b'{"type":"FeatureCollection","features":[]}'
ROADS_SHA = "sha256:" + hashlib.sha256(ROADS).hexdigest()


def _v2_document(**overrides: Any) -> dict[str, Any]:
    document = {
        "manifest_version": "2",
        "client": {"id": "geolens-cli", "version": "1.0.0"},
        "catalog": {"title": "Example"},
        "datasets": [
            {
                "key": "roads",
                "title": "Roads",
                "sources": [{"type": "vector", "uri": "./roads.geojson"}],
                "publication": {"intent": "draft"},
            }
        ],
    }
    document.update(overrides)
    return document


def _write_manifest(tmp_path: Path, document: dict[str, Any]) -> Path:
    (tmp_path / "roads.geojson").write_bytes(ROADS)
    path = tmp_path / "geolens.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _entry(**extra: Any) -> dict[str, Any]:
    return {
        "dataset_key": "roads",
        "action": "create",
        "job_id": str(JOB_ID),
        "dataset_id": None,
        "message": "Manifest dataset ingest queued.",
        "errors": [],
        **extra,
    }


def _response(**extra: Any) -> dict[str, Any]:
    return {"accepted": True, "dry_run": False, "results": [_entry()], **extra}


@pytest.fixture
def uploads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []

    def fake_upload(client: Any, path: Path) -> Any:
        seen.append(path)
        return SimpleNamespace(status_code=201, parsed=SimpleNamespace(job_id=JOB_ID))

    monkeypatch.setattr(publish_module, "upload_file", fake_upload)
    return seen


def _install_sdk(monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> FakeSdk:
    sdk = FakeSdk(FakeResponse(200, body))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    return sdk


def test_bundled_v2_schema_equals_the_backend_fixture() -> None:
    if not BACKEND_FIXTURE.is_file():
        pytest.skip("backend fixture is not reachable outside the monorepo")
    assert BUNDLED_V2.read_bytes() == BACKEND_FIXTURE.read_bytes(), (
        "cli/geolens_cli/manifest/schemas/geolens-manifest-v2.schema.json is out "
        "of date: copy backend/tests/fixtures/publish_manifest_v2.schema.json over it."
    )


@pytest.mark.parametrize(
    ("bundled", "canonical"),
    [
        ("geolens-loss-kinds.json", "publish_loss_kinds.json"),
        ("geolens-style-fixtures.json", "publish_style_fixtures.json"),
    ],
)
def test_bundled_publish_fixtures_equal_the_backend_fixtures(
    bundled: str, canonical: str
) -> None:
    backend = BACKEND_FIXTURE.parent / canonical
    if not backend.is_file():
        pytest.skip("backend fixture is not reachable outside the monorepo")
    assert (BUNDLED_V2.parent / bundled).read_bytes() == backend.read_bytes(), (
        f"cli/geolens_cli/manifest/schemas/{bundled} is out of date: copy "
        f"backend/tests/fixtures/{canonical} over it."
    )


def test_schema_is_chosen_by_manifest_version() -> None:
    assert manifest_schema("1")["title"] == "GeoLens Manifest v1"
    assert manifest_schema("2")["$id"].endswith("publish_manifest_v2.schema.json")


def test_v2_document_with_a_local_source_validates() -> None:
    assert validate_manifest(_v2_document()) == []


def test_v2_document_with_a_bad_field_is_refused() -> None:
    document = _v2_document()
    document["datasets"][0]["visibility"] = "everyone"

    errors = validate_manifest(document)

    assert [(e.path, e.code) for e in errors] == [("$.datasets[0].visibility", "enum")]


def test_v2_upload_source_without_checksum_is_refused() -> None:
    document = _v2_document()
    document["datasets"][0]["sources"][0]["uri"] = f"upload:{JOB_ID}"

    assert [(e.path, e.code) for e in validate_manifest(document)] == [
        ("$.datasets[0].sources[0].checksum", "required")
    ]


def test_unknown_version_still_reports_the_v1_const_error() -> None:
    document = _v2_document(manifest_version="3")

    assert ("$.manifest_version", "const") in {
        (e.path, e.code) for e in validate_manifest(document)
    }


def test_apply_uploads_a_local_source_then_sends_the_upload_reference(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    sdk = _install_sdk(monkeypatch, _response())
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == 0, result.output
    assert uploads == [tmp_path / "roads.geojson"]
    sent = sdk.client.httpx_client.calls[0]["json"]["datasets"][0]["sources"][0]
    assert sent == {"type": "vector", "uri": f"upload:{JOB_ID}", "checksum": ROADS_SHA}
    assert yaml.safe_load(path.read_text())["datasets"][0]["sources"][0]["uri"] == (
        "./roads.geojson"
    )


def test_apply_sends_the_layer_a_source_names(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    document = _v2_document()
    document["datasets"][0]["sources"][0]["layer"] = "stops"
    path = _write_manifest(tmp_path, document)
    sdk = _install_sdk(monkeypatch, _response())

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == 0, result.output
    [source] = sdk.client.httpx_client.calls[0]["json"]["datasets"][0]["sources"]
    assert (source["layer"], source["uri"]) == ("stops", f"upload:{JOB_ID}")


def test_dry_run_uploads_too(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    sdk = _install_sdk(monkeypatch, _response(dry_run=True))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["apply", "--dry-run", str(path)])

    assert result.exit_code == 0, result.output
    assert len(uploads) == 1
    assert sdk.client.httpx_client.calls[0]["json"]["dry_run"] is True


@pytest.mark.parametrize(
    ("source_type", "uri", "dry_run", "upload_query"),
    [
        ("raster_cog", "terrain.tif", False, {"manifest_dataset_key": "survey.dem"}),
        ("raster_cog", "terrain.tif", True, {"manifest_dataset_key": "survey.dem"}),
        ("vector", "roads.geojson", False, {}),
        ("raster_cog", "s3://archive/terrain.tif", False, None),
    ],
)
def test_apply_upload_query(
    runner, tmp_xdg_home, tmp_path, monkeypatch, source_type, uri, dry_run, upload_query
) -> None:
    import httpx
    from geolens_cli._sdk_helpers import make_client

    sdk = make_client("https://geo.example/api")
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    document = _v2_document()
    dataset = document["datasets"][0]
    dataset["key"] = "survey.dem"
    source = {"type": source_type, "uri": uri}
    dataset["sources"] = [source]
    (tmp_path / "terrain.tif").write_bytes(b"raster sample")
    path = _write_manifest(tmp_path, document)
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.path == "/api/ingest/upload":
            return httpx.Response(
                201, json={"job_id": str(JOB_ID), "message": "Staged"}
            )
        if request.url.path == "/api/ingest/manifest/apply":
            return httpx.Response(
                200,
                json=_response(
                    dry_run=dry_run, results=[_entry(dataset_key="survey.dem")]
                ),
            )
        assert request.url.path == f"/api/jobs/{JOB_ID}/cancel-upload"
        return httpx.Response(200, json={"id": str(JOB_ID), "status": "cancelled"})

    args = ["apply", "--dry-run"] if dry_run else ["apply"]
    with httpx.Client(
        base_url="https://geo.example/api", transport=httpx.MockTransport(serve)
    ) as transport:
        sdk.client.set_httpx_client(transport)
        result = runner.invoke(app, [*args, str(path)])

    assert result.exit_code == 0, result.output
    if upload_query is not None:
        upload = requests.pop(0)
        assert upload.url.path == "/api/ingest/upload"
        assert dict(upload.url.params) == upload_query
        assert b"manifest_dataset_key" not in upload.content
        checksum = hashlib.sha256((tmp_path / uri).read_bytes()).hexdigest()
        source = {**source, "uri": f"upload:{JOB_ID}", "checksum": f"sha256:{checksum}"}
    apply = requests.pop(0)
    assert apply.url.path == "/api/ingest/manifest/apply"
    assert not apply.url.query
    body = json.loads(apply.content)
    assert body["dry_run"] is dry_run
    assert body["datasets"] == [{**dataset, "sources": [source]}]
    assert [request.url.path for request in requests] == (
        [f"/api/jobs/{JOB_ID}/cancel-upload"] if dry_run else []
    )


def test_missing_source_file_stops_before_any_upload_or_request(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    sdk = _install_sdk(monkeypatch, _response())
    path = _write_manifest(tmp_path, _v2_document())
    (tmp_path / "roads.geojson").unlink()

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert "Source file not found" in result.output
    assert uploads == []
    assert sdk.client.httpx_client.calls == []


def test_declared_checksum_that_differs_from_the_file_is_refused(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    sdk = _install_sdk(monkeypatch, _response())
    document = _v2_document()
    document["datasets"][0]["sources"][0]["checksum"] = "sha256:" + "a" * 64
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert "does not match the checksum" in result.output
    assert uploads == []
    assert sdk.client.httpx_client.calls == []


def test_invalid_v2_manifest_is_refused_before_any_upload(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    document = _v2_document()
    document["datasets"][0]["visibility"] = "everyone"
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert "$.datasets[0].visibility" in result.output
    assert uploads == []


def test_version_1_apply_never_uploads(
    runner, tmp_xdg_home, monkeypatch, uploads
) -> None:
    sdk = _install_sdk(monkeypatch, _response())
    manifest = (
        Path(__file__).resolve().parents[1]
        / "geolens_cli"
        / "manifest"
        / "fixtures"
        / "valid"
        / "vector-relative.yaml"
    )

    result = runner.invoke(app, ["apply", str(manifest)])

    assert result.exit_code == 0, result.output
    assert uploads == []
    assert sdk.client.httpx_client.calls[0]["json"]["manifest_version"] == "1"


MAP_RESULT = {
    "map_key": "overview",
    "action": "update",
    "map_id": "22222222-2222-2222-2222-222222222222",
    "messages": [
        {
            "code": "A070",
            "severity": "info",
            "message": "Kept the map's styling.",
            "fix": "Send styling replace.",
            "layer": "roads-layer",
        }
    ],
    "visibility": "internal",
    "styling": "kept",
    "groups": ["Planning"],
    "links": {
        "viewer": "https://geo.example/maps/2222",
        "share": "https://geo.example/s/abc",
        "embed": "https://geo.example/embed/abc",
    },
    "removed_layers": [
        {
            "key": "old",
            "dataset_id": "33333333-3333-3333-3333-333333333333",
            "link": "https://geo.example/datasets/3333",
        }
    ],
}


def test_apply_reports_maps_links_visibility_and_codes(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    body = _response(
        maps=[MAP_RESULT],
        results=[
            _entry(
                visibility="private",
                links={
                    "page": "https://geo.example/datasets/1",
                    "items": "https://geo.example/api/items",
                    "tiles": None,
                },
                messages=[
                    {"code": "A020", "severity": "warning", "message": "Widened."}
                ],
            )
        ],
    )
    _install_sdk(monkeypatch, body)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["apply", str(path)], terminal_width=200)

    assert result.exit_code == 0, result.output
    out = result.output
    for expected in (
        "visibility: private",
        "page: https://geo.example/datasets/1",
        "items: https://geo.example/api/items",
        "warning A020: Widened.",
        "Maps: create=0, update=1, skip=0, error=0",
        "overview",
        "kept",
        "viewer: https://geo.example/maps/2222",
        "share: https://geo.example/s/abc",
        "embed: https://geo.example/embed/abc",
        "groups: Planning",
        "removed layer old (https://geo.example/datasets/3333)",
        "info A070 (layer roads-layer): Kept the map's styling.",
        "Fix: Send styling replace.",
    ):
        assert expected in out, expected
    assert "22222222-2222" in out
    assert "tiles:" not in out


def test_json_report_carries_the_maps_and_a_map_error_fails_the_command(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    failed = {**MAP_RESULT, "action": "error", "map_id": None}
    _install_sdk(monkeypatch, _response(maps=[failed]))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    assert report["maps"] == [failed]
    assert report["map_counts"] == {"create": 0, "update": 0, "skip": 0, "error": 1}
    assert report["ok"] is False


def test_version_1_response_report_has_no_map_keys() -> None:
    from geolens_cli.manifest_apply import apply_report_payload

    report = apply_report_payload(Path("m.yaml"), _response())

    assert "maps" not in report and "map_counts" not in report


def test_init_writes_a_valid_v2_template(runner, tmp_xdg_home, tmp_path) -> None:
    target = tmp_path / "v2.yaml"

    result = runner.invoke(app, ["init", str(target), "--manifest-version", "2"])

    assert result.exit_code == 0, result.output
    document = load_manifest(target)
    assert document["manifest_version"] == "2"
    assert validate_manifest(document) == []
    assert "maps" in document


def test_init_defaults_to_version_1_and_rejects_unknown_versions(
    runner, tmp_xdg_home, tmp_path
) -> None:
    assert minimal_manifest_text().startswith('manifest_version: "1"')

    result = runner.invoke(
        app, ["init", str(tmp_path / "x.yaml"), "--manifest-version", "3"]
    )

    assert result.exit_code != 0
    assert not (tmp_path / "x.yaml").exists()


def test_schema_command_prints_the_requested_version(runner, tmp_xdg_home) -> None:
    result = runner.invoke(app, ["schema", "--manifest-version", "2"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["$id"].endswith(
        "publish_manifest_v2_authoring.schema.json"
    )


# --- round 2 ---


def test_a_document_dry_run_is_kept_and_nothing_is_consumed(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    sdk = _install_sdk(monkeypatch, _response(dry_run=True))
    path = _write_manifest(tmp_path, _v2_document(dry_run=True))

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == 0, result.output
    assert sdk.client.httpx_client.calls[0]["json"]["dry_run"] is True
    assert cancels == [JOB_ID]
    assert "Cancelled unused upload" in result.output


def test_a_document_dry_run_skips_wait_handling(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    _install_sdk(monkeypatch, _response(dry_run=True))
    waited: list[Any] = []
    monkeypatch.setattr(
        "geolens_cli.manifest_apply.wait_for_apply_jobs",
        lambda *a, **k: waited.append(1),
    )
    path = _write_manifest(tmp_path, _v2_document(dry_run=True))

    result = runner.invoke(app, ["apply", "--wait", str(path)])

    assert result.exit_code == 0, result.output
    assert waited == []


def test_aliased_sources_get_distinct_upload_ids(tmp_path) -> None:
    from geolens_cli.manifest_upload import plan_local_uploads, upload_local_sources

    (tmp_path / "roads.geojson").write_bytes(ROADS)
    manifest = tmp_path / "m.yaml"
    manifest.write_text(
        """
manifest_version: "2"
client: {id: c, version: "1"}
catalog: {title: T}
datasets:
  - key: a
    title: A
    sources: &src
      - {type: vector, uri: ./roads.geojson}
    publication: {intent: draft}
  - key: b
    title: B
    sources: *src
    publication: {intent: draft}
""",
        encoding="utf-8",
    )
    document = load_manifest(manifest)
    ids = iter(
        [
            UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        ]
    )
    import geolens_cli.publish as pub

    original = pub.upload_file
    pub.upload_file = lambda client, path: SimpleNamespace(
        status_code=201, parsed=SimpleNamespace(job_id=next(ids))
    )
    try:
        created: list[UUID] = []
        staged = upload_local_sources(
            None, document, plan_local_uploads(document, tmp_path), created=created
        )
    finally:
        pub.upload_file = original

    uris = [d["sources"][0]["uri"] for d in staged["datasets"]]
    assert uris == [
        "upload:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "upload:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    ]
    assert len(created) == 2


@pytest.fixture
def cancels(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
    seen: list[UUID] = []

    def fake_cancel(*, client: Any, job_id: UUID) -> Any:
        seen.append(job_id)
        return True

    monkeypatch.setattr("geolens_cli.manifest_upload.cancel_upload", fake_cancel)
    return seen


def test_a_skipped_entry_upload_is_cancelled_and_a_queued_one_is_kept(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    skipped = _response(
        results=[
            _entry(
                action="skip",
                job_id="99999999-9999-9999-9999-999999999999",
                message=UNUSED_UPLOAD_MESSAGE,
            )
        ]
    )
    _install_sdk(monkeypatch, skipped)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == 0, result.output
    assert cancels == [JOB_ID]
    assert json.loads(result.stdout)["cancelled_uploads"] == [str(JOB_ID)]


SHARING_UNUSED = (
    "Manifest dataset sharing was updated. Its data is unchanged and was not "
    "imported again. Cancel the unused upload."
)


@pytest.mark.parametrize(
    ("entry", "outcome"),
    [
        (
            _entry(action="update", job_id=str(UUID(int=2)), message=SHARING_UNUSED),
            "cancel",
        ),
        (
            _entry(
                action="update", job_id=str(UUID(int=2)), unused_upload_id=str(JOB_ID)
            ),
            "cancel",
        ),
        (_entry(action="update", message=SHARING_UNUSED), "used"),
        (_entry(action="update", job_id=None, message=SHARING_UNUSED), "keep"),
        (_entry(action="update", job_id="invalid", message=SHARING_UNUSED), "keep"),
        (
            _entry(
                action="update", job_id=str(UUID(int=2)), message=SHARING_UNUSED + "?"
            ),
            "keep",
        ),
        (
            _entry(
                action="update",
                job_id=str(UUID(int=2)),
                unused_upload_id=str(UUID(int=3)),
                message=SHARING_UNUSED,
            ),
            "keep",
        ),
        (
            _entry(
                action="update",
                job_id=str(UUID(int=2)),
                job_pending=True,
                message=SHARING_UNUSED,
            ),
            "keep",
        ),
        (
            _entry(
                action="skip",
                job_id=str(UUID(int=2)),
                job_pending=True,
                message=UNUSED_UPLOAD_MESSAGE,
            ),
            "keep",
        ),
        (_entry(action="skip", message=UNUSED_UPLOAD_MESSAGE), "keep"),
        (
            _entry(
                action="error", job_id=str(UUID(int=2)), unused_upload_id=str(JOB_ID)
            ),
            "keep",
        ),
    ],
)
def test_upload_cleanup_requires_a_confirmed_unused_upload(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels, entry, outcome
) -> None:
    _install_sdk(monkeypatch, _response(results=[entry]))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    report = json.loads(result.stdout)
    assert cancels == ([JOB_ID] if outcome == "cancel" else [])
    assert report["kept_uploads"] == ([str(JOB_ID)] if outcome == "keep" else [])


def _pending_skip(**changes: Any) -> dict[str, Any]:
    entry = _entry(
        action="skip",
        job_pending=True,
        job_id=str(UUID(int=2)),
        unused_upload_id=str(JOB_ID),
    )
    return {**entry, **changes}


@pytest.mark.parametrize(
    "response",
    [
        _response(results=[_pending_skip(job_id=str(JOB_ID))]),
        _response(results=[_pending_skip(job_id="invalid")]),
        _response(results=[_pending_skip(job_id=None)]),
        _response(results=[_pending_skip(unused_upload_id=str(UUID(int=3)))]),
        _response(results=[_pending_skip(action="update")]),
        _response(results=[_pending_skip(action="unknown")]),
        _response(results=[_pending_skip(job_pending="true")]),
        _response(results=[_pending_skip(errors=["dataset_busy"])]),
        _response(results=[_pending_skip(dataset_key="other")]),
        _response(results=[_entry(), _pending_skip()]),
        _response(accepted=False, results=[_pending_skip()]),
    ],
)
def test_pending_skip_keeps_an_unconfirmed_spare(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels, response
) -> None:
    _install_sdk(monkeypatch, response)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert cancels == []
    assert json.loads(result.stdout)["kept_uploads"] == [str(JOB_ID)]


def test_a_queued_entry_keeps_its_upload(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    _install_sdk(monkeypatch, _response())
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == 0, result.output
    assert cancels == []


A052_MAP = {
    "map_key": "overview",
    "action": "error",
    "map_id": None,
    "messages": [{"code": "A052", "severity": "error", "message": "Wait for jobs."}],
    "visibility": None,
    "styling": None,
    "groups": [],
    "links": None,
    "removed_layers": [],
}


def _document_with_map() -> dict[str, Any]:
    return _v2_document(
        maps=[
            {
                "key": "overview",
                "name": "Overview",
                "layers": [{"key": "l", "dataset_key": "roads"}],
            }
        ]
    )


def _create_only_document_with_map() -> dict[str, Any]:
    document = _document_with_map()
    document["datasets"][0]["create_only"] = True
    document["maps"][0]["create_only"] = True
    return document


@pytest.mark.parametrize(
    ("failure", "code"),
    [(403, 3), (503, 5), ("connect", 4), ("interrupt", 130), ("malformed", 5)],
)
@pytest.mark.parametrize("json_mode", [True, False])
def test_failed_wait_preserves_the_accepted_job_and_public_link(
    runner,
    tmp_xdg_home,
    tmp_path,
    monkeypatch,
    uploads,
    cancels,
    failure,
    code,
    json_mode,
):
    import httpx
    from geolens.api.admin import get_job_status_jobs_job_id_get as status
    from geolens.models.problem_detail import ProblemDetail

    document = _document_with_map()
    document["maps"][0]["layers"][0] = {"key": "l", "dataset_id": str(UUID(int=3))}
    path = _write_manifest(tmp_path, document)
    published = {**MAP_RESULT, "action": "create", "visibility": "public"}
    sdk = _install_sdk(monkeypatch, _response(maps=[published]))
    sdk.credential_kind = "token"
    sdk.credential_provenance = None
    monkeypatch.setattr(
        AppState, "active_instance", lambda _self: "https://geo.example"
    )
    share = published["links"]["share"]
    polls = []

    def poll(**kwargs):
        polls.append(kwargs["job_id"])
        if failure == "interrupt":
            raise KeyboardInterrupt
        if failure == "connect":
            raise httpx.ConnectError(share)
        if failure == "malformed":
            raise json.JSONDecodeError("Invalid job response", share, 0)
        detail = ProblemDetail(title="Error", status=failure, detail=share)
        return SimpleNamespace(status_code=failure, parsed=detail)

    monkeypatch.setattr(status, "sync_detailed", poll)
    args = ["--json"] if json_mode else []
    result = runner.invoke(app, [*args, "apply", "--wait", str(path)])

    assert result.exit_code == code
    assert len(sdk.client.httpx_client.calls) == len(uploads) == 1
    assert polls == [JOB_ID] and cancels == []
    assert share not in result.stderr
    assert result.stdout.count(share) == 1
    if json_mode:
        report = json.loads(result.stdout)
        assert report["accepted"] and not report["ok"]
        assert report["failed_stage"] == "wait"
        assert report["exit_code"] == code
        assert report["maps"] == [published]
        assert report["results"][0]["job_id"] == str(JOB_ID)
    else:
        assert "wait" in result.stdout.lower()
        assert str(JOB_ID) in result.stdout


@pytest.mark.parametrize("json_mode", [True, False])
@pytest.mark.parametrize(
    ("failure", "exit_code"),
    [
        ("proxy", 4),
        ("null", 5),
        ("invalid_id", 5),
        ("cleanup_interrupt", 130),
        ("cleanup_network", 0),
        ("cleanup_old_server", 0),
        ("cleanup_claimed", 0),
        ("cleanup_success", 0),
        ("cleanup_pending_claimed", 0),
        ("cleanup_pending_success", 0),
    ],
)
def test_sdk_followup_preserves_one_accepted_report(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, failure, exit_code, json_mode
):
    import httpx
    from geolens_cli._sdk_helpers import make_client

    sdk = make_client("https://geo.example/api")
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    monkeypatch.setattr(
        AppState, "active_instance", lambda _self: "https://geo.example"
    )
    cleanup = failure.startswith("cleanup_")
    if failure.startswith("cleanup_pending_"):
        entry = _pending_skip()
    elif cleanup:
        entry = _entry(
            action="update", job_id=str(UUID(int=5)), unused_upload_id=str(JOB_ID)
        )
    else:
        entry = _entry()
    published = {**MAP_RESULT, "action": "create", "visibility": "public"}
    share = published["links"]["share"]
    requests = []

    def serve(request):
        requests.append((request.method, request.url.path))
        if request.url.path.endswith("/manifest/apply"):
            return httpx.Response(
                200, json=_response(results=[entry], maps=[published])
            )
        if failure == "proxy":
            raise httpx.ProxyError(share)
        if failure == "invalid_id":
            return httpx.Response(200, json={"id": 3})
        if failure == "null":
            return httpx.Response(503, content=b"null")
        if failure == "cleanup_interrupt":
            raise KeyboardInterrupt
        if failure == "cleanup_network":
            raise httpx.ConnectError(share)
        if failure.endswith("_success"):
            return httpx.Response(200, json={"id": str(JOB_ID), "status": "cancelled"})
        return httpx.Response(409 if failure.endswith("_claimed") else 404)

    path = _write_manifest(tmp_path, _document_with_map())
    args = ["--json"] if json_mode else []
    args += ["apply"] if cleanup else ["apply", "--wait"]
    with httpx.Client(
        base_url="https://geo.example/api", transport=httpx.MockTransport(serve)
    ) as transport:
        sdk.client.set_httpx_client(transport)
        result = runner.invoke(app, [*args, str(path)])

    assert result.exit_code == exit_code
    assert result.stdout.count(share) == 1
    assert share not in result.stderr
    assert requests == [
        ("POST", "/api/ingest/manifest/apply"),
        ("POST", f"/api/jobs/{JOB_ID}/cancel-upload")
        if cleanup
        else ("GET", f"/api/jobs/{JOB_ID}"),
    ]
    if json_mode:
        report = json.loads(result.stdout)
        assert report["accepted"] and report["maps"] == [published]
        if exit_code:
            assert not report["ok"]
            assert report["failed_stage"] == ("cleanup" if cleanup else "wait")
        if cleanup:
            key = (
                "cancelled_uploads"
                if failure.endswith("_success")
                else "uncancelled_uploads"
            )
            assert report[key] == [str(JOB_ID)]
            assert report["results"][0]["job_id"] == entry["job_id"]
    elif cleanup:
        assert str(JOB_ID) in result.output


def test_interrupt_keeps_confirmed_cancellations_separate_from_unknown_ones(
    runner, tmp_xdg_home, tmp_path, monkeypatch
):
    second = UUID(int=2)
    ids = iter([JOB_ID, second])

    def upload(client, path):
        return SimpleNamespace(
            status_code=201, parsed=SimpleNamespace(job_id=next(ids))
        )

    def cancel(*, client, job_id):
        if job_id == second:
            raise KeyboardInterrupt
        return True

    monkeypatch.setattr(publish_module, "upload_file", upload)
    monkeypatch.setattr("geolens_cli.manifest_upload.cancel_upload", cancel)
    results = [
        _entry(
            action="skip",
            dataset_key=key,
            job_id=str(UUID(int=7)),
            unused_upload_id=str(job_id),
        )
        for key, job_id in [("roads", JOB_ID), ("rivers", second)]
    ]
    _install_sdk(monkeypatch, _response(results=results, maps=[MAP_RESULT]))
    result = runner.invoke(
        app, ["--json", "apply", str(_two_dataset_document(tmp_path))]
    )

    assert result.exit_code == 130
    report = json.loads(result.stdout)
    assert report["maps"] == [MAP_RESULT]
    assert report["cancelled_uploads"] == [str(JOB_ID)]
    assert report["uncancelled_uploads"] == [str(second)]


@pytest.mark.parametrize("create_only", [False, True])
@pytest.mark.parametrize("map_create_only", [False, True])
def test_wait_resubmits_only_deferred_maps_and_reports_their_final_result(
    runner,
    tmp_xdg_home,
    tmp_path,
    monkeypatch,
    uploads,
    cancels,
    create_only,
    map_create_only,
) -> None:
    from geolens_cli import refresh

    published = {
        **A052_MAP,
        "map_key": "already-published",
        "map_id": str(UUID(int=2)),
        "action": "create",
        "messages": [],
        "styling": "applied",
        "visibility": "private",
    }
    first = _response(maps=[A052_MAP, published])
    final_map = {**published, "map_key": "overview", "map_id": str(UUID(int=4))}
    bodies = [
        first,
        {"accepted": True, "dry_run": False, "results": [], "maps": [final_map]},
    ]
    sdk = FakeSdk(FakeResponse(200, first))
    posted: list[dict[str, Any]] = []

    def post(**kwargs: Any) -> FakeResponse:
        posted.append(kwargs["json"])
        return FakeResponse(200, bodies[len(posted) - 1])

    sdk.client.httpx_client.post = post
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    sdk.credential_kind = "token"
    sdk.credential_provenance = None
    monkeypatch.setattr("geolens_cli.main._require_wait_sdk", lambda state: None)
    created_id = str(UUID(int=5))
    monkeypatch.setattr(
        refresh,
        "wait_for_refresh",
        lambda client, job_id, **kw: refresh.RefreshPollResult(
            status="complete", dataset_id=created_id
        ),
    )
    monkeypatch.setattr(AppState, "active_instance", lambda _self: "https://x")
    document = _document_with_map()
    document["datasets"][0]["create_only"] = create_only
    overview = document["maps"][0]
    overview["create_only"] = map_create_only
    overview["layers"] += [
        {"key": "labels", "dataset_key": "roads", "visible": False},
        {"key": "rivers", "dataset_key": "rivers"},
        {"key": "parks", "dataset_id": str(UUID(int=3))},
    ]
    document["maps"].append(
        {
            **document["maps"][0],
            "key": "already-published",
            "name": "Parks",
            "layers": [{"key": "parks", "dataset_id": str(UUID(int=3))}],
        }
    )
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 0, result.output
    first, second = posted
    assert first["datasets"][0].get("create_only", False) is create_only
    assert first["maps"] == document["maps"]
    assert second["datasets"] == [] and second["dry_run"] is False
    expected = dict(overview)
    if create_only:
        expected["layers"] = [
            {"key": "l", "dataset_id": created_id},
            {"key": "labels", "dataset_id": created_id, "visible": False},
            *overview["layers"][2:],
        ]
    assert second["maps"] == [expected]
    assert second["client"] == {"id": "geolens-cli", "version": "1.0.0"}
    assert json.loads(result.stdout)["maps"] == [final_map, published]
    assert len(uploads) == 1


def test_without_wait_a052_stays_and_says_to_run_again(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    _install_sdk(monkeypatch, _response(maps=[A052_MAP]))
    path = _write_manifest(tmp_path, _document_with_map())

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == 1
    assert "A052" in result.output
    assert "once the jobs finish" in result.output


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("protected_group", ["datasets", "maps"])
def test_without_wait_create_only_a052_advises_a_verified_map_only_retry(
    runner,
    tmp_xdg_home,
    tmp_path,
    monkeypatch,
    uploads,
    cancels,
    json_mode,
    protected_group,
) -> None:
    deferred = {
        **A052_MAP,
        "messages": [
            {
                **A052_MAP["messages"][0],
                "fix": "Publish again once the dataset is ready.",
            }
        ],
    }
    sdk = _install_sdk(monkeypatch, _response(maps=[deferred]))
    document = _document_with_map()
    document[protected_group][0]["create_only"] = True
    path = _write_manifest(tmp_path, document)
    args = ["apply", str(path)]

    result = runner.invoke(app, ["--json", *args] if json_mode else args)

    assert result.exit_code == 1, result.output
    assert len(sdk.client.httpx_client.calls) == 1
    if json_mode:
        report = json.loads(result.stdout)
        assert report["results"][0]["job_id"] == str(JOB_ID)
        message = report["maps"][0]["messages"][0]
        assert message["code"] == "A052"
        guidance = message["fix"]
    else:
        assert "A052" in result.stdout
        guidance = result.stdout
    assert "geolens status --job <id>" in guidance
    assert "confirm which maps this attempt published" in guidance
    assert "datasets: []" in guidance
    assert "verified `dataset_id`" in guidance
    assert "keep each map's `create_only` setting" in guidance
    assert "Use --wait on the first apply" in guidance
    assert "Publish again once the dataset is ready" not in result.output
    assert "Run `geolens apply` again" not in result.output


def test_printed_v2_schema_accepts_the_cli_template_and_wire_schema_does_not(
    runner, tmp_xdg_home
) -> None:
    from jsonschema import Draft202012Validator

    printed = json.loads(
        runner.invoke(app, ["schema", "--manifest-version", "2"]).stdout
    )
    template = yaml.safe_load(minimal_manifest_text("2"))

    assert list(Draft202012Validator(printed).iter_errors(template)) == []
    assert list(Draft202012Validator(manifest_schema("2")).iter_errors(template))
    assert manifest_schema("2")["$defs"]["source"]["required"] == [
        "type",
        "uri",
        "checksum",
    ]


def test_printed_v2_schema_still_requires_a_checksum_on_upload_sources() -> None:
    from jsonschema import Draft202012Validator

    from geolens_cli.manifest.schema import authoring_schema

    document = _v2_document()
    document["datasets"][0]["sources"][0]["uri"] = f"upload:{JOB_ID}"

    assert list(Draft202012Validator(authoring_schema()).iter_errors(document))


# --- round 3 ---


def _wait_setup(monkeypatch, bodies, *, wait_results=None, on_wait=None, post=None):
    """A fake SDK whose successive POST bodies are `bodies`, with a stubbed wait."""
    sdk = FakeSdk(FakeResponse(200, bodies[0]))
    posted: list[dict[str, Any]] = []

    def default_post(**kwargs: Any) -> FakeResponse:
        posted.append(kwargs["json"])
        return FakeResponse(200, bodies[len(posted) - 1])

    sdk.client.httpx_client.post = post(posted) if post else default_post
    sdk.credential_kind = "token"
    sdk.credential_provenance = None
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    monkeypatch.setattr(AppState, "active_instance", lambda _self: "https://x")
    monkeypatch.setattr("geolens_cli.main._require_wait_sdk", lambda state: None)

    def fake_wait(client, response, **kw):
        if on_wait:
            on_wait(client, kw)
        done = dict(response)
        done["results"] = [
            {**r, **(wait_results or {"final_status": "complete"})}
            for r in response["results"]
        ]
        return done

    monkeypatch.setattr("geolens_cli.manifest_apply.wait_for_apply_jobs", fake_wait)
    return sdk, posted


FINAL_MAP = {**MAP_RESULT, "map_key": "overview", "action": "create"}
SECOND = {"accepted": True, "dry_run": False, "results": [], "maps": [FINAL_MAP]}


@pytest.mark.parametrize(
    "results",
    [
        [],
        [_entry()],
        [_entry(dataset_id="invalid")],
        [_entry(dataset_id="00000000-0000-0000-0000-00000000000-5")],
        [_entry(dataset_id=[str(UUID(int=5))])],
        [_entry(job_id=None, dataset_id=str(UUID(int=5)))],
        [_entry(dataset_id=str(UUID(int=5))), _entry(dataset_id=str(UUID(int=6)))],
        [_entry(action="skip", dataset_id=str(UUID(int=5)))],
    ],
)
def test_wait_without_confirmed_create_id_holds_only_maps_using_that_key(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels, results
) -> None:
    document = _create_only_document_with_map()
    other = {
        "key": "other",
        "name": "Other",
        "layers": [{"key": "parks", "dataset_id": str(UUID(int=3))}],
    }
    document["maps"].append(other)
    first = _response(
        results=results, maps=[A052_MAP, {**A052_MAP, "map_key": "other"}]
    )
    published = {**FINAL_MAP, "map_key": "other"}
    _, posted = _wait_setup(monkeypatch, [first, {**SECOND, "maps": [published]}])
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 1, result.output
    assert posted[1]["maps"] == [other]
    held, retried = json.loads(result.stdout)["maps"]
    assert retried == published
    assert "roads" in held["not_retried"]
    assert held["messages"][0]["code"] == "A052"
    assert "verified `dataset_id`" in held["messages"][0]["fix"]


def test_pending_skip_waits_for_original_then_retries_map_and_cancels_only_spare(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    from geolens.api.admin import get_job_status_jobs_job_id_get as status

    entry = _pending_skip()
    first = _response(results=[entry], maps=[A052_MAP])
    sdk = _install_sdk(monkeypatch, first)
    sdk.credential_kind = "token"
    sdk.credential_provenance = None
    monkeypatch.setattr(AppState, "active_instance", lambda _self: "https://x")
    calls = []
    applies = []

    def post(url, **kwargs):
        calls.append(url)
        if url == "/ingest/manifest/apply":
            applies.append(kwargs["json"])
            return FakeResponse(200, first if len(applies) == 1 else SECOND)
        return FakeResponse(200, {"id": str(JOB_ID), "status": "cancelled"})

    def poll(**kwargs):
        calls.append(kwargs["job_id"])
        return SimpleNamespace(
            status_code=200, parsed=SimpleNamespace(status="complete")
        )

    sdk.client.httpx_client.post = post
    monkeypatch.setattr(status, "sync_detailed", poll)
    path = _write_manifest(tmp_path, _document_with_map())

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 0, result.output
    assert calls == [
        "/ingest/manifest/apply",
        UUID(entry["job_id"]),
        "/ingest/manifest/apply",
        f"/jobs/{JOB_ID}/cancel-upload",
    ]
    assert len(uploads) == 1
    assert applies[1]["datasets"] == []
    assert applies[1]["maps"] == _document_with_map()["maps"]
    report = json.loads(result.stdout)
    assert report["results"] == [{**entry, "final_status": "complete", "run_id": None}]
    assert report["maps"] == [FINAL_MAP]
    assert report["cancelled_uploads"] == [str(JOB_ID)]


@pytest.mark.parametrize("create_only", [False, True])
def test_a_map_whose_dataset_failed_is_not_resubmitted(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels, create_only
) -> None:
    _sdk, posted = _wait_setup(
        monkeypatch,
        [_response(maps=[A052_MAP]), SECOND],
        wait_results={"final_status": "failed"},
    )
    document = _create_only_document_with_map() if create_only else _document_with_map()
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert len(posted) == 1
    assert result.exit_code == 1
    maps = json.loads(result.stdout)["maps"]
    assert maps[0]["messages"][0]["code"] == "A052"
    reason = maps[0]["not_retried"]
    if create_only:
        assert reason == "a dataset entry in this run did not succeed"
        assert "Resolve any dataset errors" in maps[0]["messages"][0]["fix"]
    else:
        assert "a dataset in this run did not finish" in reason


def test_one_failed_entry_with_no_dataset_id_holds_back_a_map_naming_it_by_id(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    document = _v2_document(
        maps=[
            {
                "key": "overview",
                "name": "Overview",
                "layers": [
                    {"key": "l", "dataset_id": "44444444-4444-4444-4444-444444444444"}
                ],
            }
        ]
    )
    document["datasets"].append(
        {
            "key": "rivers",
            "title": "Rivers",
            "sources": [{"type": "vector", "uri": "./rivers.geojson"}],
            "publication": {"intent": "draft"},
        }
    )
    ok = _entry(dataset_id="44444444-4444-4444-4444-444444444444")
    failed = _entry(dataset_key="rivers", dataset_id=None, job_id=str(UUID(int=9)))
    body = _response(maps=[A052_MAP], results=[ok, failed])
    sdk = FakeSdk(FakeResponse(200, body))
    posted: list[Any] = []

    def post(**kwargs: Any) -> FakeResponse:
        posted.append(kwargs["json"])
        return FakeResponse(200, body if len(posted) == 1 else SECOND)

    sdk.client.httpx_client.post = post
    sdk.credential_kind = "token"
    sdk.credential_provenance = None
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    monkeypatch.setattr(AppState, "active_instance", lambda _self: "https://x")
    monkeypatch.setattr("geolens_cli.main._require_wait_sdk", lambda state: None)
    monkeypatch.setattr(
        "geolens_cli.manifest_apply.wait_for_apply_jobs",
        lambda client, response, **kw: {
            **response,
            "results": [
                {**ok, "final_status": "complete"},
                {**failed, "final_status": "failed"},
            ],
        },
    )
    path = _write_manifest(tmp_path, document)
    (tmp_path / "rivers.geojson").write_bytes(ROADS + b" ")

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert len(posted) == 1
    assert json.loads(result.stdout)["maps"][0]["messages"][0]["code"] == "A052"


def test_the_deferred_request_carries_public_fallback(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    document = _document_with_map()
    document["public_fallback"] = "internal"
    _sdk, posted = _wait_setup(monkeypatch, [_response(maps=[A052_MAP]), SECOND])
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 0, result.output
    assert posted[1]["public_fallback"] == "internal"


def test_a_retried_map_still_says_that_its_sharing_was_lowered(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    """Only the first answer tells that the map's links ended."""
    lowered = {
        "code": "A077",
        "severity": "info",
        "message": "Its share links and embeds stopped working.",
        "fix": "Publish again.",
    }
    waiting = {**A052_MAP, "messages": [*A052_MAP["messages"], lowered]}
    _wait_setup(monkeypatch, [_response(maps=[waiting]), SECOND])
    path = _write_manifest(tmp_path, _document_with_map())

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 0, result.output
    [final] = json.loads(result.stdout)["maps"]
    assert final["action"] == "create"
    assert final["messages"] == [
        *FINAL_MAP["messages"],
        {**lowered, "fix": None},
    ]


def test_the_refreshed_client_is_used_for_the_retry_and_the_cleanup(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    fresh = FakeSdk(FakeResponse(200, SECOND)).client
    used: list[Any] = []

    def fake_cancel(*, client: Any, job_id: UUID) -> Any:
        used.append(("cancel", client))
        return True

    monkeypatch.setattr("geolens_cli.manifest_upload.cancel_upload", fake_cancel)
    body = _response(
        maps=[A052_MAP],
        results=[
            _entry(
                action="skip", job_id=str(UUID(int=7)), message=UNUSED_UPLOAD_MESSAGE
            )
        ],
    )
    sdk, posted = _wait_setup(
        monkeypatch,
        [body],
        on_wait=lambda client, kw: kw["on_client_replaced"](fresh),
    )
    path = _write_manifest(tmp_path, _document_with_map())

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 0, result.output
    assert len(posted) == 1  # the old client sent only the first request
    assert len(fresh.httpx_client.calls) == 1
    assert fresh.httpx_client.calls[0]["json"]["datasets"] == []
    assert used == [("cancel", fresh)]


def test_wait_for_apply_jobs_reports_a_refreshed_client(monkeypatch) -> None:
    from geolens_cli import manifest_apply, refresh

    replacement = object()

    def fake_run(client, dataset_id, run, **kw):
        kw["on_reauthenticated"](replacement)
        return refresh.RefreshPollResult(status="complete")

    monkeypatch.setattr(refresh, "wait_for_refresh_run", fake_run)
    seen: list[Any] = []
    response = _response(
        results=[_entry(dataset_id="44444444-4444-4444-4444-444444444444")]
    )

    manifest_apply.wait_for_apply_jobs(
        object(),
        response,
        instance="x",
        credential_kind="token",
        credential_provenance=None,
        on_client_replaced=seen.append,
    )

    assert seen == [replacement]


@pytest.mark.parametrize("failure", ["server", "extra_map"])
def test_deferred_retry_neither_replaces_nor_echoes_an_existing_share(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, failure
):
    published = {**MAP_RESULT, "map_key": "already-published", "visibility": "public"}
    share = published["links"]["share"]
    first = _response(maps=[published, A052_MAP])

    def post(posted):
        def respond(**kwargs):
            posted.append(kwargs["json"])
            if len(posted) == 1:
                return FakeResponse(200, first)
            if failure == "server":
                return FakeResponse(503, {"detail": share})
            return FakeResponse(
                200,
                _response(
                    results=[],
                    maps=[{**published, "links": None}, {**FINAL_MAP, "links": None}],
                ),
            )

        return respond

    _, posted = _wait_setup(monkeypatch, [first], post=post)
    path = _write_manifest(tmp_path, _document_with_map())
    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == (5 if failure == "server" else 0)
    assert len(posted) == 2
    assert result.stdout.count(share) == 1
    assert share not in result.stderr
    assert json.loads(result.stdout)["maps"][0] == published


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize(
    "bad_fields",
    [
        {"action": []},
        {"action": None},
        {"action": "unknown"},
        {"groups": 1},
        {"groups": [None]},
        {"removed_layers": True},
        {"removed_layers": ["invalid"]},
        {"messages": {}},
        {"messages": [None]},
        {"links": ["invalid"]},
    ],
)
def test_malformed_deferred_map_preserves_accepted_and_retry_links(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, json_mode, bad_fields
):
    document = _document_with_map()
    document["maps"].append({**document["maps"][0], "key": "another"})
    path = _write_manifest(tmp_path, document)
    published = {**MAP_RESULT, "map_key": "published", "visibility": "public"}
    deferred = {**A052_MAP, "map_key": "another"}
    first = _response(maps=[published, A052_MAP, deferred])
    retry_share = "https://geo.example/s/retried"
    sibling = {**FINAL_MAP, "map_key": "another", "links": {"share": retry_share}}
    recovered = "https://geo.example/s/recovered"
    malformed = {
        **FINAL_MAP,
        "links": {"share": recovered},
        "messages": [
            {**MAP_RESULT["messages"][0], "message": published["links"]["share"]}
        ],
        **bad_fields,
    }
    second = {**SECOND, "maps": [malformed, sibling]}
    _, posted = _wait_setup(monkeypatch, [first, second])

    args = ["apply", "--wait", str(path)]
    result = runner.invoke(app, ["--json", *args] if json_mode else args)

    assert result.exit_code == 5
    assert len(posted) == 2 and posted[1]["datasets"] == []
    assert len(uploads) == 1
    assert str(JOB_ID) in result.stdout
    for link in (published["links"]["share"], retry_share):
        assert result.stdout.count(link) == 1
        assert link not in result.stderr
    if "links" not in bad_fields:
        assert result.stdout.count(recovered) == 1
        assert recovered not in result.stderr
    if json_mode:
        report = json.loads(result.stdout)
        assert report["accepted"] and not report["ok"]
        assert report["exit_code"] == 5
        assert report["error"] == "Server error"
        assert report["failed_stage"] == "deferred_maps"
        assert report["results"][0]["final_status"] == "complete"
        assert report["maps"][0] == published
        assert report["maps"][1]["messages"] == A052_MAP["messages"]
        assert report["maps"][1]["not_retried"].startswith("retry failed")
        assert report["maps"][2] == sibling
    else:
        assert "Server error during deferred map retry" in result.stdout
        assert "A052" in result.stdout


@pytest.mark.parametrize("json_mode", [False, True])
def test_live_retry_reports_map_rejection_and_keeps_existing_share(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, json_mode
):
    published = {**MAP_RESULT, "map_key": "published", "visibility": "public"}
    first = _response(maps=[published, A052_MAP])
    message = "The maps could not be checked. Try again."
    rejected = {
        **A052_MAP,
        "messages": [{"code": "A099", "severity": "error", "message": message}],
    }
    retry = _response(accepted=False, results=[], maps=[rejected])
    _wait_setup(monkeypatch, [first, retry])
    path = _write_manifest(tmp_path, _document_with_map())

    args = ["apply", "--wait", str(path)]
    result = runner.invoke(app, ["--json", *args] if json_mode else args)

    assert result.exit_code == 1
    assert "A099" in result.stdout and message in result.stdout
    assert "A052" not in result.stdout
    assert result.stdout.count(published["links"]["share"]) == 1
    assert published["links"]["share"] not in result.stderr
    if json_mode:
        report = json.loads(result.stdout)
        assert report["accepted"] and not report["ok"]
        assert report["maps"] == [published, rejected]
        assert report["results"][0]["final_status"] == "complete"


@pytest.mark.parametrize(
    "flags",
    [
        {"accepted": False, "dry_run": False},
        {"accepted": True, "dry_run": True},
        {"accepted": True},
        {"dry_run": False},
    ],
)
def test_unconfirmed_create_keeps_deferred_map_and_links(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, flags
):
    retry = {**flags, "results": [], "maps": [FINAL_MAP]}
    _wait_setup(monkeypatch, [_response(maps=[A052_MAP]), retry])
    path = _write_manifest(tmp_path, _document_with_map())

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 5
    report = json.loads(result.stdout)
    assert report["accepted"] and not report["ok"]
    assert report["failed_stage"] == "deferred_maps"
    assert report["results"][0]["final_status"] == "complete"
    deferred = report["maps"][0]
    assert deferred["action"] == "error"
    assert deferred["messages"] == A052_MAP["messages"]
    assert deferred["not_retried"].startswith("retry failed")
    assert deferred["links"] == FINAL_MAP["links"]
    assert FINAL_MAP["links"]["share"] not in result.stderr


@pytest.mark.parametrize("reverse", [True, False])
def test_duplicate_retry_result_cannot_overwrite_a_share(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, reverse
):
    maps = [FINAL_MAP, {"map_key": "overview", "action": "skip"}]
    if reverse:
        maps.reverse()
    _wait_setup(monkeypatch, [_response(maps=[A052_MAP]), {**SECOND, "maps": maps}])
    path = _write_manifest(tmp_path, _document_with_map())

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 5
    report = json.loads(result.stdout)
    assert report["failed_stage"] == "deferred_maps"
    assert result.stdout.count(FINAL_MAP["links"]["share"]) == 1
    assert FINAL_MAP["links"]["share"] not in result.stderr


def test_a_failed_retry_keeps_the_first_results_cleans_up_and_exits_with_its_code(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    import typer

    def post(posted):
        def _post(**kwargs: Any) -> FakeResponse:
            posted.append(kwargs["json"])
            if len(posted) == 1:
                return FakeResponse(200, _response(maps=[A052_MAP]))
            raise typer.Exit(4)

        return _post

    _sdk, posted = _wait_setup(monkeypatch, [None], post=post)
    path = _write_manifest(tmp_path, _document_with_map())

    result = runner.invoke(app, ["--json", "apply", "--wait", str(path)])

    assert result.exit_code == 4
    report = json.loads(result.stdout)
    assert report["results"][0]["dataset_key"] == "roads"
    assert report["maps"][0]["not_retried"].startswith("retry failed")
    assert report["failed_stage"] == "deferred_maps"
    assert report["exit_code"] == 4


def test_a_later_upload_failure_cancels_the_earlier_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, cancels
) -> None:

    calls: list[Path] = []

    def flaky(client: Any, path: Path) -> Any:
        calls.append(path)
        if len(calls) == 2:
            return SimpleNamespace(status_code=413, parsed=None)
        return SimpleNamespace(status_code=201, parsed=SimpleNamespace(job_id=JOB_ID))

    monkeypatch.setattr(publish_module, "upload_file", flaky)
    sdk = _install_sdk(monkeypatch, _response())
    document = _v2_document()
    document["datasets"].append(
        {
            "key": "rivers",
            "title": "Rivers",
            "sources": [{"type": "vector", "uri": "./rivers.geojson"}],
            "publication": {"intent": "draft"},
        }
    )
    path = _write_manifest(tmp_path, document)
    (tmp_path / "rivers.geojson").write_bytes(ROADS + b" ")

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == 1
    assert cancels == [JOB_ID]
    assert sdk.client.httpx_client.calls == []
    assert "Cancelled unused upload" in result.output


def test_a_server_error_on_apply_keeps_the_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    sdk = FakeSdk(FakeResponse(500, None, text="boom"))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code != 0
    assert cancels == []


def test_json_reports_the_kept_uploads_after_a_server_error(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    sdk = FakeSdk(FakeResponse(500, None, text="boom"))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == EXIT_SERVER
    payload = json.loads(result.stdout)
    assert cancels == []
    assert payload["cancelled_uploads"] == []
    assert payload["kept_uploads"] == [str(JOB_ID)]
    assert payload["uncancelled_uploads"] == []


def test_text_names_the_kept_uploads_after_a_server_error(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    sdk = FakeSdk(FakeResponse(500, None, text="boom"))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_SERVER
    assert "Kept upload(s)" in result.output and str(JOB_ID) in result.output
    assert cancels == []


def _post_raises(monkeypatch, exc: BaseException) -> None:
    def post(*args: Any, **kwargs: Any) -> Any:
        from geolens_cli._sdk_helpers import call_sdk

        def boom(**_: Any) -> Any:
            raise exc

        return call_sdk(
            boom,
            on_timeout=lambda: _manifest_apply.ManifestApplyTimeout(
                entry_count=1, budget=1.0
            ),
        )

    monkeypatch.setattr("geolens_cli.manifest_apply.post_manifest_apply", post)


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("status_available", [False, True])
def test_create_only_timeout_advises_verifying_outcome_before_retry(
    runner,
    tmp_xdg_home,
    tmp_path,
    monkeypatch,
    uploads,
    cancels,
    json_mode,
    status_available,
) -> None:
    import httpx

    status = _response(
        accepted=False,
        dry_run=True,
        results=[
            _entry(
                action="error",
                job_id=None,
                messages=[
                    {
                        "code": "A050",
                        "severity": "error",
                        "message": "This dataset key is already in use.",
                        "fix": "Use a different key for the new dataset.",
                    }
                ],
            )
        ],
    )
    sdk = _install_sdk(monkeypatch, status)
    posted = []

    def post(**kwargs: Any) -> FakeResponse:
        posted.append(kwargs["json"])
        if kwargs["json"]["dry_run"] and status_available:
            return FakeResponse(200, status)
        raise httpx.ReadTimeout("slow")

    sdk.client.httpx_client.post = post
    path = _write_manifest(tmp_path, _create_only_document_with_map())
    args = ["apply", str(path)]

    result = runner.invoke(app, ["--json", *args] if json_mode else args)

    assert result.exit_code == EXIT_NETWORK, result.output
    assert cancels == []
    assert [body["dry_run"] for body in posted] == [False, True]
    assert posted[1]["datasets"][0]["create_only"] is True
    assert posted[1]["maps"][0]["create_only"] is True
    if json_mode:
        report = json.loads(result.stdout)
        assert report["status"] == "unreadable"
        assert report["kept_uploads"] == [str(JOB_ID)]
        assert (report["status_check"] is not None) is status_available
        guidance = report["guidance"]
    else:
        guidance = result.output
        assert "Kept upload(s)" in guidance and str(JOB_ID) in guidance
        assert ("Could not retrieve a completion status" in guidance) == (
            not status_available
        )
    assert "server may still be applying entries" in guidance
    assert "A050 tells you the key is occupied" in guidance
    assert "before choosing a new key" in guidance
    assert "geolens status --job <id>" in guidance
    assert "confirm which maps this attempt published" in guidance
    assert "datasets: []" in guidance
    assert "attaches" not in result.output
    assert "Re-running the same command" not in result.output
    assert "Use a different key for the new dataset" not in result.output


@pytest.mark.parametrize("maps_only", [False, True])
def test_create_only_timeout_limits_retry_advice_to_submitted_entries(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, maps_only
) -> None:
    import httpx

    def post(**kwargs: Any) -> FakeResponse:
        raise httpx.ReadTimeout("slow")

    sdk = _install_sdk(monkeypatch, _response())
    sdk.client.httpx_client.post = post
    document = _create_only_document_with_map()
    del document["datasets" if maps_only else "maps"]
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == EXIT_NETWORK, result.output
    report = json.loads(result.stdout)
    guidance = report["guidance"]
    if maps_only:
        assert "0 dataset(s) submitted" in report["error"]
        assert "geolens status --job" not in guidance
        assert "If any maps still need publishing" in guidance
        assert "datasets: []" in guidance
    else:
        assert "geolens status --job <id>" in guidance
        assert "maps" not in guidance
        assert "datasets: []" not in guidance


@pytest.mark.parametrize("json_mode", [True, False])
def test_a_read_timeout_on_apply_reports_the_kept_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels, json_mode
) -> None:
    import httpx

    sdk = FakeSdk(FakeResponse(200, _response()))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    monkeypatch.setattr(
        "geolens_cli.manifest_apply.attempt_apply_timeout_status_check",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "geolens_cli.manifest_apply.report_apply_timeout", lambda *a, **k: None
    )
    _post_raises(monkeypatch, httpx.ReadTimeout("slow"))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(
        app, [*(["--json"] if json_mode else []), "apply", str(path)]
    )

    assert cancels == []
    if json_mode:
        assert json.loads(result.stdout)["kept_uploads"] == [str(JOB_ID)]
    else:
        assert "Kept upload(s)" in result.output and str(JOB_ID) in result.output


@pytest.mark.parametrize("json_mode", [True, False])
@pytest.mark.parametrize(
    "error",
    [
        "ReadError",
        "RemoteProtocolError",
        "TooManyRedirects",
        "WriteError",
        "PoolTimeout",
    ],
)
def test_a_request_error_other_than_connect_reports_the_kept_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels, error, json_mode
) -> None:
    import httpx

    sdk = FakeSdk(FakeResponse(200, _response()))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    _post_raises(monkeypatch, getattr(httpx, error)("down"))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(
        app, [*(["--json"] if json_mode else []), "apply", str(path)]
    )

    assert result.exit_code == 4
    assert cancels == []
    if json_mode:
        assert json.loads(result.stdout)["kept_uploads"] == [str(JOB_ID)]
    else:
        assert "Kept upload(s)" in result.output


@pytest.mark.parametrize("json_mode", [True, False])
@pytest.mark.parametrize("error", ["ReadError", "DecodingError"])
def test_a_lost_dry_run_reply_reports_the_kept_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels, error, json_mode
) -> None:
    import httpx

    sdk = FakeSdk(FakeResponse(200, _response()))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    _post_raises(monkeypatch, getattr(httpx, error)("down"))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(
        app, [*(["--json"] if json_mode else []), "apply", "--dry-run", str(path)]
    )

    assert result.exit_code == 4
    assert cancels == []
    assert "may have applied" not in result.output
    if json_mode:
        report = json.loads(result.stdout)
        assert report["kept_uploads"] == [str(JOB_ID)]
        assert report["error"] == f"Network error: {error}"
        assert "status" not in report
    else:
        assert "Kept upload(s)" in result.output and str(JOB_ID) in result.output


@pytest.mark.parametrize("cancel_ok", [True, False])
def test_a_connect_failure_on_apply_cancels_the_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancel_ok
) -> None:
    import httpx

    attempts: list[Any] = []

    def cancel(*, client: Any, job_id: Any) -> bool:
        attempts.append(job_id)
        return cancel_ok

    monkeypatch.setattr("geolens_cli.manifest_upload.cancel_upload", cancel)
    sdk = FakeSdk(FakeResponse(200, _response()))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    _post_raises(monkeypatch, httpx.ConnectError("down"))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == 4
    assert attempts == [JOB_ID]
    payload = json.loads(result.stdout)
    assert payload["kept_uploads"] == []
    assert payload["error"] == "Network error: ConnectError"
    assert payload["cancelled_uploads"] == ([str(JOB_ID)] if cancel_ok else [])
    assert payload["uncancelled_uploads"] == ([] if cancel_ok else [str(JOB_ID)])


def test_a_failed_cancel_after_a_connect_failure_stops_the_rest(
    runner, tmp_xdg_home, tmp_path, monkeypatch
) -> None:
    import httpx

    attempts: list[Any] = []
    monkeypatch.setattr(
        "geolens_cli.manifest_upload.cancel_upload",
        lambda *, client, job_id: attempts.append(job_id) or False,
    )
    monkeypatch.setattr(
        publish_module,
        "upload_file",
        lambda client, path: SimpleNamespace(
            status_code=201, parsed=SimpleNamespace(job_id=UUID(int=len(attempts) + 7))
        ),
    )
    sdk = FakeSdk(FakeResponse(200, _response()))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    _post_raises(monkeypatch, httpx.ConnectError("down"))
    path = _two_dataset_document(tmp_path)

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == 4
    assert len(attempts) == 1
    assert len(json.loads(result.stdout)["uncancelled_uploads"]) == 2


def test_an_interrupted_cancel_after_a_connect_failure_reports_every_upload(
    runner, tmp_xdg_home, tmp_path, monkeypatch
) -> None:
    import httpx

    ids = iter([UUID(int=7), UUID(int=8)])
    monkeypatch.setattr(
        publish_module,
        "upload_file",
        lambda client, path: SimpleNamespace(
            status_code=201, parsed=SimpleNamespace(job_id=next(ids))
        ),
    )
    attempts: list[Any] = []

    def cancel(*, client: Any, job_id: Any) -> bool:
        attempts.append(job_id)
        if len(attempts) == 2:
            raise KeyboardInterrupt
        return True

    monkeypatch.setattr("geolens_cli.manifest_upload.cancel_upload", cancel)
    sdk = FakeSdk(FakeResponse(200, _response()))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    _post_raises(monkeypatch, httpx.ConnectError("down"))
    path = _two_dataset_document(tmp_path)

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == 130
    payload = json.loads(result.stdout)
    assert payload["cancelled_uploads"] == [str(UUID(int=7))]
    assert payload["uncancelled_uploads"] == [str(UUID(int=8))]


def test_a_refused_apply_cancels_the_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    sdk = FakeSdk(FakeResponse(422, {"detail": "no"}))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert cancels == [JOB_ID]


# --- round 4 ---


@pytest.mark.parametrize(
    "uri", ["https://example.org/bad path.geojson", "https://example.org/" + "a" * 2000]
)
def test_a_bad_source_uri_is_refused_by_validation(uri: str) -> None:
    document = _v2_document()
    document["datasets"][0]["sources"][0]["uri"] = uri

    assert ("$.datasets[0].sources[0].uri", "pattern") in {
        (e.path, e.code) for e in validate_manifest(document)
    }


def test_an_os_error_on_a_later_upload_cancels_the_earlier_ones(
    runner, tmp_xdg_home, tmp_path, monkeypatch, cancels
) -> None:
    calls: list[Path] = []

    def flaky(client: Any, path: Path) -> Any:
        calls.append(path)
        if len(calls) == 2:
            raise FileNotFoundError(str(path))
        return SimpleNamespace(status_code=201, parsed=SimpleNamespace(job_id=JOB_ID))

    monkeypatch.setattr(publish_module, "upload_file", flaky)
    sdk = _install_sdk(monkeypatch, _response())
    document = _v2_document()
    document["datasets"].append(
        {
            "key": "rivers",
            "title": "Rivers",
            "sources": [{"type": "vector", "uri": "./rivers.geojson"}],
            "publication": {"intent": "draft"},
        }
    )
    path = _write_manifest(tmp_path, document)
    (tmp_path / "rivers.geojson").write_bytes(ROADS + b" ")

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert cancels == [JOB_ID]
    assert sdk.client.httpx_client.calls == []


def test_an_error_answer_keeps_the_upload_and_lists_it(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    lost_ack = _response(results=[_entry(action="error", message="queue failed")])
    _install_sdk(monkeypatch, lost_ack)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert cancels == []
    report = json.loads(result.stdout)
    assert report["kept_uploads"] == [str(JOB_ID)]
    assert report["cancelled_uploads"] == []


def test_a_skip_without_the_unused_upload_message_is_kept(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    _install_sdk(monkeypatch, _response(results=[_entry(action="skip")]))
    path = _write_manifest(tmp_path, _v2_document())

    runner.invoke(app, ["--json", "apply", str(path)])

    assert cancels == []


# --- review threads ---


def _plan(tmp_path: Path, uri: str):
    from geolens_cli.manifest_upload import plan_local_uploads

    document = _v2_document()
    document["datasets"][0]["sources"][0]["uri"] = uri
    return plan_local_uploads(document, tmp_path)


def test_a_source_outside_the_manifest_folder_is_refused(tmp_path) -> None:
    from geolens_cli.manifest_upload import ManifestUploadError

    folder = tmp_path / "project"
    folder.mkdir()
    secret = tmp_path / "secret.geojson"
    secret.write_bytes(ROADS)
    (folder / "link.geojson").symlink_to(secret)
    for uri in ("../secret.geojson", str(secret), "./link.geojson"):
        with pytest.raises(ManifestUploadError, match="outside the manifest folder"):
            _plan(folder, uri)


def test_sources_inside_the_manifest_folder_still_upload(tmp_path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "roads.geojson").write_bytes(ROADS)
    (tmp_path / "alias.geojson").symlink_to(tmp_path / "data" / "roads.geojson")

    assert _plan(tmp_path, "./data/roads.geojson")[0].checksum == ROADS_SHA
    assert _plan(tmp_path, "alias.geojson")[0].path.name == "roads.geojson"


def test_an_escaping_source_exits_usage_before_any_upload(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    (tmp_path / "secret.geojson").write_bytes(ROADS)
    document = _v2_document()
    document["datasets"][0]["sources"][0]["uri"] = "../secret.geojson"
    path = folder / "geolens.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert "'roads' source 0" in result.output
    assert uploads == []


def test_a_malformed_remote_uri_is_an_input_error(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    document = _v2_document()
    document["datasets"][0]["sources"][0]["uri"] = "https://[example.org/roads.geojson"
    path = _write_manifest(tmp_path, document)

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert "not a valid URI" in result.output
    assert uploads == []


def _two_dataset_document(tmp_path: Path) -> Path:
    document = _v2_document()
    document["datasets"].append(
        {
            "key": "rivers",
            "title": "Rivers",
            "sources": [{"type": "vector", "uri": "./rivers.geojson"}],
            "publication": {"intent": "draft"},
        }
    )
    path = _write_manifest(tmp_path, document)
    (tmp_path / "rivers.geojson").write_bytes(ROADS + b" ")
    return path


def _second_upload_fails(monkeypatch, exc: BaseException | None = None) -> None:
    calls: list[Path] = []

    def flaky(client: Any, path: Path) -> Any:
        calls.append(path)
        if len(calls) == 2:
            if exc is not None:
                raise exc
            return SimpleNamespace(status_code=413, parsed=None)
        return SimpleNamespace(status_code=201, parsed=SimpleNamespace(job_id=JOB_ID))

    monkeypatch.setattr(publish_module, "upload_file", flaky)


def test_json_reports_an_upload_failure_with_the_cancelled_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, cancels
) -> None:
    _second_upload_fails(monkeypatch)
    _install_sdk(monkeypatch, _response())
    path = _two_dataset_document(tmp_path)

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "rivers.geojson" in payload["error"] and "413" in payload["error"]
    assert payload["cancelled_uploads"] == [str(JOB_ID)]
    assert payload["uncancelled_uploads"] == []


def test_an_upload_failure_is_printed_once_in_text_mode(
    runner, tmp_xdg_home, tmp_path, monkeypatch, cancels
) -> None:
    _second_upload_fails(monkeypatch)
    _install_sdk(monkeypatch, _response())
    path = _two_dataset_document(tmp_path)

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == 1
    assert result.output.count("413") == 1


def test_a_source_path_that_cannot_be_resolved_is_a_usage_error(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    _install_sdk(monkeypatch, _response())
    path = _write_manifest(tmp_path, _v2_document())
    resolve = Path.resolve

    def looping(self: Path, strict: bool = False) -> Path:
        # What Path.resolve() does for a symlink loop before Python 3.13.
        if self.name == "roads.geojson":
            raise RuntimeError(f"Symlink loop from {self}")
        return resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", looping)

    result = runner.invoke(app, ["apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    assert "Symlink loop" in result.output
    assert uploads == []


def test_json_reports_a_422_refusal_with_the_cancelled_uploads(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads, cancels
) -> None:
    sdk = FakeSdk(FakeResponse(422, {"detail": "no"}))
    monkeypatch.setattr(AppState, "sdk", lambda _self: sdk)
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", str(path)])

    assert result.exit_code == EXIT_USAGE
    payload = json.loads(result.stdout)
    assert "422" in payload["error"]
    assert payload["cancelled_uploads"] == [str(JOB_ID)]


def test_an_upload_that_could_not_be_cancelled_is_reported_apart(
    runner, tmp_xdg_home, tmp_path, monkeypatch, uploads
) -> None:
    monkeypatch.setattr(
        "geolens_cli.manifest_upload.cancel_upload", lambda **kwargs: False
    )
    _install_sdk(monkeypatch, _response(dry_run=True))
    path = _write_manifest(tmp_path, _v2_document())

    result = runner.invoke(app, ["--json", "apply", "--dry-run", str(path)])

    report = json.loads(result.stdout)
    assert report["cancelled_uploads"] == []
    assert report["uncancelled_uploads"] == [str(JOB_ID)]


def test_ctrl_c_during_uploads_cancels_the_ones_made_and_reraises(
    tmp_path, monkeypatch, cancels
) -> None:
    from geolens_cli.manifest_upload import plan_local_uploads

    _second_upload_fails(monkeypatch, KeyboardInterrupt())
    path = _two_dataset_document(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    state = SimpleNamespace(json_mode=True, output=SimpleNamespace(is_tty=False))
    created: list[UUID] = []

    with pytest.raises(KeyboardInterrupt):
        _upload_manifest_sources(
            state,
            SimpleNamespace(client=object()),
            document,
            plan_local_uploads(document, tmp_path),
            created,
            {},
        )

    assert cancels == [JOB_ID]


def test_upload_progress_prints_markup_in_a_file_name_as_text(
    monkeypatch, capsys
) -> None:
    name = "[link=h]roads[b].geojson"
    monkeypatch.setattr(
        "geolens_cli.manifest_upload.upload_local_sources",
        lambda *args, on_progress, **kwargs: on_progress(1, 1, Path(name)) or {},
    )
    state = SimpleNamespace(json_mode=False, output=SimpleNamespace(is_tty=True))

    _upload_manifest_sources(state, SimpleNamespace(client=object()), {}, [], [], {})

    assert f"Uploading {name} (1/1)" in capsys.readouterr().out


def test_const_advice_is_about_the_failing_field() -> None:
    bad_fallback = _v2_document(public_fallback="public")
    bad_version = _v2_document(manifest_version="3")
    from geolens_cli.manifest.reporting import validation_report_payload

    def advice(document: dict[str, Any], at: str) -> str:
        report = validation_report_payload(Path("m.yaml"), validate_manifest(document))
        return next(e["remediation"] for e in report["errors"] if e["path"] == at)

    assert "manifest_version" not in advice(bad_fallback, "$.public_fallback")
    assert "manifest_version" in advice(bad_version, "$.manifest_version")


def test_printed_schema_refuses_a_uri_with_a_trailing_newline() -> None:
    from jsonschema import Draft202012Validator

    from geolens_cli.manifest.schema import authoring_schema

    validator = Draft202012Validator(authoring_schema())
    good = _v2_document()
    bad = _v2_document()
    bad["datasets"][0]["sources"][0]["uri"] = "./roads.geojson\n"

    assert list(validator.iter_errors(good)) == []
    assert list(validator.iter_errors(bad))
