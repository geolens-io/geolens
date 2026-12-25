"""gh#1739: `geolens replace` reuploads a file over an existing dataset.

Hand-maintained, NOT regenerated. Mirrors the style of test_publish_unit.py
(module-surface unit tests) and test_refresh.py (CLI-level dispatch tests
against a mocked SDK transport).
"""

from __future__ import annotations

import json
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

DATASET_ID = UUID("00000000-0000-0000-0000-000000000201")
JOB_ID = UUID("00000000-0000-0000-0000-000000000202")
INSTANCE = "https://x.example.com"


def _seed_login(mock_keyring: dict) -> None:
    from geolens_cli import config as _config

    mock_keyring[("geolens", INSTANCE)] = "cli-auth-token"
    _config.write_default_instance(INSTANCE, username="alice")


@pytest.fixture
def sample_geojson(tmp_path: Path) -> Path:
    f = tmp_path / "cities.geojson"
    f.write_text('{"type":"FeatureCollection","features":[]}')
    return f


# ---------------------------------------------------------------------------
# Module-surface unit tests
# ---------------------------------------------------------------------------


class TestLayerSummaries:
    def test_none_all_layers_is_empty(self) -> None:
        from geolens_cli.replace import layer_summaries

        assert layer_summaries(SimpleNamespace(all_layers=None)) == []

    def test_unset_all_layers_is_empty(self) -> None:
        from geolens.types import UNSET

        from geolens_cli.replace import layer_summaries

        assert layer_summaries(SimpleNamespace(all_layers=UNSET)) == []

    def test_extracts_name_and_feature_count_from_additional_properties(self) -> None:
        from geolens_cli.replace import layer_summaries

        item_a = SimpleNamespace(
            additional_properties={"name": "roads", "feature_count": 120, "field_count": 3}
        )
        item_b = SimpleNamespace(
            additional_properties={"name": "buildings", "feature_count": 55, "field_count": 5}
        )
        result = layer_summaries(SimpleNamespace(all_layers=[item_a, item_b]))
        assert result == [
            {"name": "roads", "feature_count": 120},
            {"name": "buildings", "feature_count": 55},
        ]


class TestPreviewSummary:
    def test_selects_stable_fields(self) -> None:
        from geolens_cli.replace import preview_summary

        preview = SimpleNamespace(
            layer_name="roads",
            feature_count=42,
            crs=4326,
            geometry_type="LineString",
            schema_diff=object(),
        )
        assert preview_summary(preview) == {
            "layer_name": "roads",
            "feature_count": 42,
            "srid": 4326,
            "geometry_type": "LineString",
            "review_reasons": [],
        }


class TestMultiLayerRefusalMessage:
    def test_lists_every_layer_with_feature_count(self) -> None:
        from geolens_cli.publish import multi_layer_refusal_message

        message = multi_layer_refusal_message(
            [
                {"name": "roads", "feature_count": 120},
                {"name": "buildings", "feature_count": 55},
            ]
        )
        assert "--layer" in message
        assert "roads (120 features)" in message
        assert "buildings (55 features)" in message


class TestBuildPreviewRequest:
    def test_none_layer_is_unset(self) -> None:
        from geolens.types import UNSET

        from geolens_cli.replace import build_preview_request

        assert build_preview_request(None) is UNSET

    def test_named_layer_builds_request(self) -> None:
        from geolens_cli.replace import build_preview_request

        req = build_preview_request("roads")
        assert req.layer_name == "roads"


class TestBuildCommitRequest:
    def test_no_layer_or_srid_leaves_both_unset(self) -> None:
        from geolens.types import UNSET

        from geolens_cli.replace import build_commit_request

        req = build_commit_request(layer_name=None, srid_override=None)
        assert req.layer_name is UNSET
        assert req.srid_override is UNSET

    def test_layer_and_srid_are_set(self) -> None:
        from geolens_cli.replace import build_commit_request

        req = build_commit_request(layer_name="roads", srid_override=3857)
        assert req.layer_name == "roads"
        assert req.srid_override == 3857


class TestUploadFile:
    def test_posts_multipart_to_the_reupload_endpoint(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock

        from geolens_cli.replace import upload_file

        sample = tmp_path / "cities.geojson"
        sample.write_text('{"type":"FeatureCollection","features":[]}')

        mock_httpx = MagicMock()
        raw_response = MagicMock()
        raw_response.status_code = 201
        raw_response.content = b'{"job_id":"00000000-0000-0000-0000-000000000202","status":"pending","message":"ok"}'
        raw_response.headers = {}
        raw_response.json.return_value = {
            "job_id": "00000000-0000-0000-0000-000000000202",
            "status": "pending",
            "message": "ok",
        }
        mock_httpx.post.return_value = raw_response

        sdk_client = MagicMock()
        sdk_client.get_httpx_client.return_value = mock_httpx
        sdk_client.raise_on_unexpected_status = False

        result = upload_file(sdk_client, DATASET_ID, sample)

        sdk_client.get_httpx_client.assert_called_once()
        post_call = mock_httpx.post.call_args
        assert post_call.args[0] == f"/datasets/{DATASET_ID}/reupload"
        files = post_call.kwargs["files"]
        assert files["file"][0] == "cities.geojson"
        assert files["file"][2] == "application/geo+json"
        assert int(result.status_code) == 201

    def test_raises_the_timeout_then_restores_it(self, tmp_path: Path) -> None:
        """The backend saves and validates the
        replacement before responding, so a large file posted through
        AppState.sdk()'s plain 30s bound could time out. upload_file()
        must raise the bound for the POST itself (long_request_timeout()) and
        put the original value back afterward."""
        from unittest.mock import MagicMock

        from geolens_cli._sdk_helpers import EXTENDED_REQUEST_TIMEOUT_SECONDS
        from geolens_cli.replace import upload_file

        sample = tmp_path / "cities.geojson"
        sample.write_text('{"type":"FeatureCollection","features":[]}')

        seen_timeout_during_post = None

        mock_httpx = MagicMock()
        mock_httpx.timeout = 30.0  # AppState.sdk()'s default bound

        def fake_post(*args, **kwargs):
            nonlocal seen_timeout_during_post
            seen_timeout_during_post = mock_httpx.timeout
            raw_response = MagicMock()
            raw_response.status_code = 201
            raw_response.content = (
                b'{"job_id":"00000000-0000-0000-0000-000000000202",'
                b'"status":"pending","message":"ok"}'
            )
            raw_response.headers = {}
            raw_response.json.return_value = {
                "job_id": "00000000-0000-0000-0000-000000000202",
                "status": "pending",
                "message": "ok",
            }
            return raw_response

        mock_httpx.post.side_effect = fake_post

        sdk_client = MagicMock()
        sdk_client.get_httpx_client.return_value = mock_httpx
        sdk_client.raise_on_unexpected_status = False

        upload_file(sdk_client, DATASET_ID, sample)

        assert seen_timeout_during_post == EXTENDED_REQUEST_TIMEOUT_SECONDS
        assert seen_timeout_during_post != 30.0
        assert mock_httpx.timeout == 30.0


def _problem(status: int, detail: str | dict) -> SimpleNamespace:
    from geolens.models.problem_detail import ProblemDetail
    from geolens.models.problem_detail_detail_type_1 import ProblemDetailDetailType1

    parsed_detail = (
        ProblemDetailDetailType1.from_dict(detail) if isinstance(detail, dict) else detail
    )
    return SimpleNamespace(
        status_code=HTTPStatus(status),
        parsed=ProblemDetail(
            title="Replace refused",
            status=status,
            detail=parsed_detail,
        ),
    )


class TestReplaceRequestError:
    def test_404_is_plain(self) -> None:
        from geolens_cli.replace import replace_request_error

        err = replace_request_error(_problem(404, "Dataset not found"))
        assert err.message == "Dataset not found"
        assert err.exit_code == 1

    def test_403_is_plain_and_exits_auth(self) -> None:
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.replace import replace_request_error

        err = replace_request_error(_problem(403, "Permission denied"))
        assert err.message == "Permission denied"
        assert err.exit_code == EXIT_AUTH

    def test_refresh_not_applicable_points_at_refresh(self) -> None:
        from geolens_cli.replace import replace_request_error

        err = replace_request_error(
            _problem(409, {"code": "refresh_not_applicable", "message": "backend text"})
        )
        assert "geolens refresh" in err.message
        assert err.exit_code == 1

    def test_dataset_busy_is_actionable(self) -> None:
        from geolens_cli.replace import replace_request_error

        err = replace_request_error(
            _problem(409, {"code": "dataset_busy", "message": "backend text"})
        )
        assert "already running" in err.message

    def test_server_error_exits_server(self) -> None:
        from geolens_cli._sdk_helpers import EXIT_SERVER
        from geolens_cli.replace import replace_request_error

        err = replace_request_error(_problem(500, "boom"))
        assert err.exit_code == EXIT_SERVER

    def test_unmapped_status_falls_back_to_server_detail(self) -> None:
        from geolens_cli.replace import replace_request_error

        err = replace_request_error(_problem(422, "Layer 'x' not found in this file."))
        assert "Layer 'x' not found" in err.message


class TestUnwrapOrRaise:
    def test_returns_parsed_on_expected_status(self) -> None:
        from geolens_cli.replace import unwrap_or_raise

        resp = SimpleNamespace(status_code=HTTPStatus.OK, parsed="ok")
        assert unwrap_or_raise(resp, expected=200) == "ok"

    def test_raises_replace_request_error_otherwise(self) -> None:
        from geolens_cli.replace import ReplaceRequestError, unwrap_or_raise

        with pytest.raises(ReplaceRequestError):
            unwrap_or_raise(_problem(404, "Dataset not found"), expected=200)


class TestIsRasterDataset:
    def test_true_for_raster_record_type(self) -> None:
        from geolens_cli.replace import is_raster_dataset

        assert is_raster_dataset(SimpleNamespace(record_type="raster_dataset")) is True

    def test_false_for_vector_record_type(self) -> None:
        from geolens_cli.replace import is_raster_dataset

        assert is_raster_dataset(SimpleNamespace(record_type="vector_dataset")) is False

    def test_false_when_record_type_missing(self) -> None:
        from geolens_cli.replace import is_raster_dataset

        assert is_raster_dataset(SimpleNamespace()) is False


class TestOriginRefusalMessage:
    def test_service_origin_points_at_refresh(self) -> None:
        from geolens_cli.replace import origin_refusal_message

        message = origin_refusal_message("service")
        assert message is not None
        assert "geolens refresh" in message

    def test_postgis_origin_explains_registered_table(self) -> None:
        from geolens_cli.replace import origin_refusal_message

        message = origin_refusal_message("postgis")
        assert message is not None
        assert "registered database table" in message
        assert "geolens refresh" in message

    def test_stac_origin_points_at_refresh(self) -> None:
        from geolens_cli.replace import origin_refusal_message

        message = origin_refusal_message("stac")
        assert message is not None
        assert "geolens refresh" in message

    def test_database_origin_points_at_refresh(self) -> None:
        from geolens_cli.replace import origin_refusal_message

        message = origin_refusal_message("database")
        assert message is not None
        assert "database table" in message
        assert "geolens refresh" in message

    @pytest.mark.parametrize("origin", ["upload", "created", None])
    def test_other_origins_are_not_refused(self, origin: str | None) -> None:
        from geolens_cli.replace import origin_refusal_message

        assert origin_refusal_message(origin) is None

    def test_enumerates_every_known_origin_kind(self) -> None:
        """gh#1767 P2: every kind the platform defines gets
        a deliberate answer here, not a silent pass-through."""
        from geolens_cli.replace import KNOWN_ORIGIN_KINDS, origin_refusal_message

        refused_kinds = {"postgis", "service", "stac", "database"}
        assert refused_kinds < KNOWN_ORIGIN_KINDS

        for kind in KNOWN_ORIGIN_KINDS:
            message = origin_refusal_message(kind)
            if kind in refused_kinds:
                assert message is not None, kind
                assert "geolens refresh" in message, kind
            else:
                assert message is None, kind


class TestFetchDataset:
    def test_forwards_dataset_id_and_client(self, monkeypatch) -> None:
        from geolens_cli.replace import fetch_dataset

        seen: dict = {}

        def fake_sync_detailed(**kw):
            seen.update(kw)
            return SimpleNamespace(status_code=HTTPStatus.OK, parsed="dataset")

        monkeypatch.setattr(
            "geolens.api.datasets.get_single_dataset_datasets_dataset_id_get.sync_detailed",
            fake_sync_detailed,
        )

        client = object()
        result = fetch_dataset(client, DATASET_ID)

        assert seen == {"dataset_id": DATASET_ID, "client": client}
        assert result.parsed == "dataset"


# ---------------------------------------------------------------------------
# CLI-level dispatch tests
# ---------------------------------------------------------------------------


def _ok_upload(job_id: UUID = JOB_ID) -> SimpleNamespace:
    from geolens_cli import replace as _replace

    return SimpleNamespace(
        status_code=HTTPStatus(_replace.UPLOAD_OK_STATUS),
        parsed=SimpleNamespace(job_id=job_id, status="pending", message="ok"),
    )


def _ok_preview(
    *,
    layer_name: str = "roads",
    feature_count: int = 42,
    crs: int | None = 4326,
    geometry_type: str | None = "LineString",
    all_layers=None,
    schema_diff=None,
    review_reasons=(),
    review_fingerprint: str | None = None,
) -> SimpleNamespace:
    from geolens_cli import replace as _replace

    return SimpleNamespace(
        status_code=HTTPStatus(_replace.PREVIEW_OK_STATUS),
        parsed=SimpleNamespace(
            job_id=JOB_ID,
            layer_name=layer_name,
            feature_count=feature_count,
            crs=crs,
            geometry_type=geometry_type,
            all_layers=all_layers,
            schema_diff=schema_diff,
            review_reasons=list(review_reasons),
            review_fingerprint=review_fingerprint,
        ),
    )


def _blocking_diff() -> SimpleNamespace:
    return SimpleNamespace(
        columns_removed=[SimpleNamespace(name="lanes", type_="integer")],
        type_changes=[SimpleNamespace(name="name", old_type="text", new_type="integer")],
        columns_added=[SimpleNamespace(name="surface", type_="text")],
        row_count_old=100,
        row_count_new=40,
        row_count_delta=-60,
    )


def _ok_commit(job_id: UUID = JOB_ID, status: str = "pending") -> SimpleNamespace:
    from geolens_cli import replace as _replace

    return SimpleNamespace(
        status_code=HTTPStatus(_replace.COMMIT_OK_STATUS),
        parsed=SimpleNamespace(job_id=job_id, status=status, message="Re-upload queued"),
    )


def _multi_layer_items() -> list[SimpleNamespace]:
    return [
        SimpleNamespace(additional_properties={"name": "roads", "feature_count": 120}),
        SimpleNamespace(additional_properties={"name": "buildings", "feature_count": 55}),
    ]


def _patch_upload(monkeypatch, upload) -> None:
    monkeypatch.setattr("geolens_cli.replace.upload_file", lambda *a, **k: upload)


def _patch_preview(monkeypatch, preview) -> None:
    monkeypatch.setattr(
        "geolens.api.datasets_reupload."
        "reupload_preview_datasets_dataset_id_reupload_job_id_preview_post.sync_detailed",
        lambda **kw: preview,
    )


def _patch_commit(monkeypatch, commit) -> None:
    monkeypatch.setattr(
        "geolens.api.datasets_reupload."
        "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
        lambda **kw: commit,
    )


RUN_ID = UUID("00000000-0000-0000-0000-000000000203")


def _patch_job_status(
    monkeypatch,
    *,
    status: str,
    error_message: str | None = None,
    verification: dict | None = None,
    retention_paused: SimpleNamespace | None = None,
) -> None:
    """Patch the dataset's run list so the run queued by JOB_ID ends as ``status``."""
    monkeypatch.setattr(
        "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
        lambda **kw: SimpleNamespace(
            status_code=HTTPStatus.OK,
            parsed=SimpleNamespace(retention_paused=retention_paused),
        ),
    )
    run_status = "succeeded" if status == "complete" else status
    monkeypatch.setattr(
        "geolens.api.datasets."
        "list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get.sync_detailed",
        lambda **kw: SimpleNamespace(
            status_code=HTTPStatus.OK,
            parsed=SimpleNamespace(
                runs=[
                    SimpleNamespace(
                        id=RUN_ID,
                        ingest_job_id=JOB_ID,
                        status=run_status,
                        error_message=error_message,
                        verification=verification,
                    )
                ]
            ),
        ),
    )


def _ok_dataset(
    *, origin: str | None = "upload", record_type: str = "vector_dataset"
) -> SimpleNamespace:
    from geolens_cli import replace as _replace

    return SimpleNamespace(
        status_code=HTTPStatus(_replace.GET_DATASET_OK_STATUS),
        parsed=SimpleNamespace(origin=origin, record_type=record_type),
    )


def _patch_dataset(monkeypatch, dataset) -> None:
    monkeypatch.setattr(
        "geolens.api.datasets.get_single_dataset_datasets_dataset_id_get.sync_detailed",
        lambda **kw: dataset,
    )


class TestReplaceSingleLayerHappyPath:
    def test_success_without_wait_prints_job_id(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert str(JOB_ID) in result.output

    def test_json_mode_emits_a_single_payload(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())

        result = runner.invoke(
            app, ["--json", "replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["job_id"] == str(JOB_ID)
        assert payload["dataset_id"] == str(DATASET_ID)
        assert payload["preview"]["layer_name"] == "roads"

    def test_wait_reports_terminal_success(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())
        _patch_job_status(monkeypatch, status="complete")

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == 0, result.output

    def _finished(self, monkeypatch, mock_keyring, **job) -> None:
        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())
        _patch_job_status(monkeypatch, status="complete", **job)

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_wait_reports_a_retention_rule_the_new_data_paused(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson, json_mode
    ) -> None:
        from geolens_cli.main import app

        self._finished(
            monkeypatch,
            mock_keyring,
            retention_paused=SimpleNamespace(column="seen_at", days=30),
        )
        flags = ["--json"] if json_mode else []

        result = runner.invoke(
            app, [*flags, "replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == 0, result.output
        if json_mode:
            paused = json.loads(result.output)["retention_paused"]
            assert paused == {"column": "seen_at", "days": 30}
        else:
            assert "Row retention was paused" in result.output
            assert "30 days it keeps by seen_at" in result.output

    def test_wait_succeeds_when_the_finished_job_cannot_be_read(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        self._finished(monkeypatch, mock_keyring)

        def unreadable(**_kw):
            raise RuntimeError("connection reset")

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed", unreadable
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == 0, result.output
        assert "Replace complete" in result.output
        assert "retention" not in result.output

    def test_wait_reads_the_job_with_a_client_signed_in_again_meanwhile(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli import refresh as _refresh
        from geolens_cli.main import app

        self._finished(monkeypatch, mock_keyring)
        replacement = object()

        def wait(*_args, on_reauthenticated, **_kw):
            on_reauthenticated(replacement)
            return _refresh.RefreshPollResult(status="succeeded", run_id=str(RUN_ID))

        read_with = []
        monkeypatch.setattr("geolens_cli.refresh.wait_for_refresh_run", wait)
        monkeypatch.setattr(
            "geolens_cli.refresh.read_retention_paused",
            lambda client, _job_id: read_with.append(client),
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == 0, result.output
        assert read_with == [replacement]

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_wait_unreadable_history_keeps_job_and_dataset(
        self,
        runner,
        tmp_xdg_home,
        mock_keyring,
        monkeypatch,
        sample_geojson,
        json_mode,
    ) -> None:
        import httpx

        from geolens.api.datasets import (
            list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get as history,
        )
        from geolens_cli._sdk_helpers import EXIT_SERVER
        from geolens_cli.main import app

        real_sync_detailed = history.sync_detailed

        class _Client:
            def get_httpx_client(self):
                return httpx.Client(
                    base_url="https://x.example.com",
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            200, content=b"<!DOCTYPE html><html>unreadable</html>"
                        )
                    ),
                )

        def read_history(**kwargs):
            kwargs["client"] = _Client()
            return real_sync_detailed(**kwargs)

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())
        monkeypatch.setattr(history, "sync_detailed", read_history)
        args = ["--json"] if json_mode else []
        result = runner.invoke(
            app, [*args, "replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == EXIT_SERVER, result.output
        assert "Traceback" not in result.output
        assert "<html>" not in result.output
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload["status"] == "unreadable"
            assert "before retrying" in payload["error_message"]
            assert payload["job_id"] == str(JOB_ID)
            assert payload["dataset_id"] == str(DATASET_ID)
        else:
            assert str(JOB_ID) in result.output
            assert str(DATASET_ID) in result.output

    @pytest.mark.parametrize("status_code", [502, 504])
    @pytest.mark.parametrize("json_mode", [False, True])
    def test_wait_unparsed_proxy_history_keeps_job_and_dataset(
        self,
        runner,
        tmp_xdg_home,
        mock_keyring,
        monkeypatch,
        sample_geojson,
        json_mode,
        status_code,
    ) -> None:
        import httpx

        from geolens.api.datasets import (
            list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get as history,
        )
        from geolens_cli._sdk_helpers import EXIT_SERVER
        from geolens_cli.main import app

        real_sync_detailed = history.sync_detailed

        class _Client:
            raise_on_unexpected_status = False

            def get_httpx_client(self):
                return httpx.Client(
                    base_url="https://x.example.com",
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            status_code,
                            content=b"<!DOCTYPE html><html>SECRET_BODY</html>",
                        )
                    ),
                )

        def read_history(**kwargs):
            kwargs["client"] = _Client()
            return real_sync_detailed(**kwargs)

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())
        monkeypatch.setattr(history, "sync_detailed", read_history)
        args = ["--json"] if json_mode else []
        result = runner.invoke(
            app, [*args, "replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == EXIT_SERVER, result.output
        assert "Traceback" not in result.output
        assert "SECRET_BODY" not in result.output
        assert "<html>" not in result.output
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload["status"] == "unreadable"
            assert "before retrying" in payload["error_message"]
            assert payload["job_id"] == str(JOB_ID)
            assert payload["dataset_id"] == str(DATASET_ID)
        else:
            assert str(JOB_ID) in result.output
            assert str(DATASET_ID) in result.output
            assert "Replace run history could not be read" in result.output


class TestReplaceStage2PreviewIsBounded:
    """The Stage 2 preview step runs the
    backend's run_ogrinfo_preview() probe (OGRINFO_TIMEOUT_SECONDS =
    300s, backend/app/processing/ingest/ogr.py) — a request with no
    file body, so the files=-keyed structural gate missed it.
    Stage 2 must wrap the preview call in long_request_timeout()."""

    def test_replace_stage2_preview_captures_the_extended_timeout(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        import httpx

        from geolens_cli._sdk_helpers import EXTENDED_REQUEST_TIMEOUT_SECONDS
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_commit(monkeypatch, _ok_commit())

        seen_timeout = None

        def spying_preview(**kwargs):
            nonlocal seen_timeout
            seen_timeout = kwargs["client"].get_httpx_client().timeout
            return _ok_preview()

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_preview_datasets_dataset_id_reupload_job_id_preview_post"
            ".sync_detailed",
            spying_preview,
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert seen_timeout is not None
        assert seen_timeout == httpx.Timeout(EXTENDED_REQUEST_TIMEOUT_SECONDS)


class TestReplaceMultiLayerRefusal:
    def test_refuses_without_layer_and_lists_layers(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli._sdk_helpers import EXIT_USAGE

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview(all_layers=_multi_layer_items()))

        def must_not_commit(**kw):  # pragma: no cover - guard
            raise AssertionError("commit must not be called without --layer")

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
            must_not_commit,
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == EXIT_USAGE, result.output
        assert "roads (120 features)" in result.output
        assert "buildings (55 features)" in result.output

    @pytest.mark.parametrize(
        ("previous", "previewed", "roads", "message"),
        [
            ("roads", "roads", 120, None),
            ("roads", "roads", 0, "came from layer 'roads'"),
            ("roads", "buildings", 0, "came from layer 'roads'"),
            ("rivers", "buildings", 0, "came from layer 'rivers'"),
            (None, "buildings", 0, "more than one layer"),
            # A 1.37 server previews the first layer, whichever is recorded.
            ("roads", "buildings", 120, "Error: This file has more than one layer"),
        ],
        ids=["same", "empty", "empty-other-previewed", "gone", "unrecorded", "first"],
    )
    def test_only_the_layer_the_data_came_from_is_committed_unasked(
        self,
        runner,
        tmp_xdg_home,
        mock_keyring,
        monkeypatch,
        sample_geojson,
        previous,
        previewed,
        roads,
        message,
    ) -> None:
        from geolens_cli._sdk_helpers import EXIT_USAGE
        from geolens_cli.main import app

        items = _multi_layer_items()
        items[0].additional_properties["feature_count"] = roads
        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        preview = _ok_preview(layer_name=previewed, all_layers=items)
        preview.parsed.previous_source_layer = previous
        _patch_preview(monkeypatch, preview)
        commits: list = []

        def commit(**kw):
            commits.append(kw["body"].layer_name)
            return _ok_commit()

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
            commit,
        )
        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        if message is None:
            assert commits == ["roads"], result.output
        else:
            assert (commits, result.exit_code) == ([], EXIT_USAGE)
            assert message in " ".join(result.output.split())
            assert "buildings (55 features)" in result.output

    def test_a_name_two_layers_share_is_not_committed_unasked(self) -> None:
        from geolens_cli.replace import replacement_layer

        preview = SimpleNamespace(layer_name="roads", previous_source_layer="roads")
        layers = [{"name": "roads", "feature_count": count} for count in (3, 4)]

        assert replacement_layer(preview, layers[:1]) == "roads"
        assert replacement_layer(preview, layers) is None

    def test_layer_flag_commits_the_chosen_layer(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(
            monkeypatch,
            _ok_preview(layer_name="buildings", all_layers=_multi_layer_items()),
        )
        captured: dict = {}

        def capture_commit(**kw):
            captured.update(kw)
            return _ok_commit()

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
            capture_commit,
        )

        result = runner.invoke(
            app,
            [
                "replace",
                str(DATASET_ID),
                str(sample_geojson),
                "--layer",
                "buildings",
                "--yes",
            ],
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].layer_name == "buildings"


class TestReplaceSridFlag:
    def test_srid_sends_srid_override(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        captured: dict = {}

        def capture_commit(**kw):
            captured.update(kw)
            return _ok_commit()

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
            capture_commit,
        )

        result = runner.invoke(
            app,
            [
                "replace",
                str(DATASET_ID),
                str(sample_geojson),
                "--srid",
                "3857",
                "--yes",
            ],
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].srid_override == 3857


class TestReplaceWaitFailure:
    def test_wait_exits_nonzero_on_failed_job(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())
        _patch_job_status(monkeypatch, status="failed", error_message="ogr2ogr exited 1")

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == 1, result.output
        assert "ogr2ogr exited 1" in result.output


class TestReplaceConfirmationPrompt:
    def test_yes_flag_skips_the_prompt(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())

        # No `input=` supplied; a prompt read would hang/fail on empty stdin.
        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert "Replace" in result.output or str(JOB_ID) in result.output

    def test_declining_the_prompt_cancels(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())

        def must_not_commit(**kw):  # pragma: no cover - guard
            raise AssertionError("commit must not be called after declining")

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
            must_not_commit,
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson)], input="n\n"
        )

        assert result.exit_code == 1, result.output
        assert "cancelled" in result.output.lower()

    def test_confirming_the_prompt_proceeds(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson)], input="y\n"
        )

        assert result.exit_code == 0, result.output


class TestReplaceJsonModeConfirmation:
    """gh#1767 P1: Click 8.3's confirm() writes part of the
    exchange to stdout regardless of err=True (it echoes piped input back),
    so interactive confirmation is incompatible with a pure-JSON stdout
    contract. --json is a scripting mode and never prompts; it requires
    --yes, refused before any network call."""

    def test_json_without_yes_is_refused_before_any_network_call(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)

        def must_not_fetch(*a, **k):  # pragma: no cover - guard
            raise AssertionError("no network call may happen without --yes in --json")

        monkeypatch.setattr("geolens_cli.replace.fetch_dataset", must_not_fetch)

        result = runner.invoke(
            app, ["--json", "replace", str(DATASET_ID), str(sample_geojson)]
        )

        assert result.exit_code == 2, result.output
        assert "--json requires --yes" in result.output

    def test_yes_path_json_output_still_parses(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())

        result = runner.invoke(
            app, ["--json", "replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["job_id"] == str(JOB_ID)


class TestReplace409Hint:
    def test_refresh_not_applicable_hints_at_refresh_command(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        # Upload-origin at fetch time; the 409 below is the fallback for a
        # race where the origin changed after the pre-check ran.
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(
            monkeypatch,
            _problem(
                409,
                {
                    "code": "refresh_not_applicable",
                    "message": "This dataset's origin does not support reupload.",
                },
            ),
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "geolens refresh" in result.output

    def test_dataset_busy_is_actionable(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(
            monkeypatch,
            _problem(409, {"code": "dataset_busy", "message": "backend detail"}),
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "already running" in result.output


class TestReplace404And403:
    """These land on the dataset pre-fetch: the first request the command
    issues (gh#1767 review), so it is what a missing/forbidden dataset
    actually hits before any upload is attempted."""

    def test_404_prints_plain_server_message(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _problem(404, "Dataset not found"))

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError("upload must not be attempted for a missing dataset")

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "Dataset not found" in result.output

    def test_403_prints_plain_server_message_and_exits_auth(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli._sdk_helpers import EXIT_AUTH

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _problem(403, "Permission denied"))

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError("upload must not be attempted without permission")

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == EXIT_AUTH, result.output
        assert "Permission denied" in result.output


class TestReplaceInvalidDatasetId:
    def test_non_uuid_dataset_id_is_a_usage_error(
        self, runner, tmp_xdg_home, mock_keyring, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        result = runner.invoke(app, ["replace", "not-a-uuid", str(sample_geojson)])

        assert result.exit_code == 2, result.output


class TestReplaceOriginGuard:
    """gh#1767 review P2: a service or registered-table origin is refused
    before any upload request, since the reupload worker always rebinds a
    committed dataset to `upload` and would silently sever the refresh
    source."""

    def test_service_origin_is_refused_with_no_upload_request(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(origin="service"))

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError("upload must not be attempted for a service origin")

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "geolens refresh" in result.output

    def test_registered_table_origin_is_refused_with_no_upload_request(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(origin="postgis"))

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError(
                "upload must not be attempted for a registered table origin"
            )

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "registered database table" in result.output
        assert "geolens refresh" in result.output

    def test_stac_origin_is_refused_with_no_upload_request(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(origin="stac"))

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError("upload must not be attempted for a stac origin")

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "geolens refresh" in result.output

    def test_upload_origin_proceeds(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(origin="upload"))
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output


class TestReplaceRasterDataset:
    """gh#1767 review P1: `reupload_preview` 400s for a raster dataset by
    design (router_reupload.py); the supported flow is upload then commit
    with no preview step."""

    def test_raster_dataset_skips_preview_and_commits(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(record_type="raster_dataset"))
        _patch_upload(monkeypatch, _ok_upload())
        _patch_commit(monkeypatch, _ok_commit())

        def must_not_preview(**kw):  # pragma: no cover - guard
            raise AssertionError("preview must not be called for a raster dataset")

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_preview_datasets_dataset_id_reupload_job_id_preview_post.sync_detailed",
            must_not_preview,
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert "without preview" in result.output.lower()

    def test_layer_flag_on_raster_is_a_usage_error(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli._sdk_helpers import EXIT_USAGE

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(record_type="raster_dataset"))

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError("--layer on a raster must fail before uploading")

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app,
            [
                "replace",
                str(DATASET_ID),
                str(sample_geojson),
                "--layer",
                "roads",
                "--yes",
            ],
        )

        assert result.exit_code == EXIT_USAGE, result.output
        assert "--layer" in result.output


class TestReplaceSendsTheOriginItSaw:
    """The origin gate above is a client-side precheck. The commit
    carries the origin that gate read, so the server can refuse if the dataset
    was rebound during the upload/preview/confirm window."""

    def test_commit_carries_the_origin_from_the_pre_fetch(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(origin="upload"))
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())

        seen: dict[str, object] = {}

        def _capture(**kw):
            seen["body"] = kw["body"]
            return _ok_commit()

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post."
            "sync_detailed",
            _capture,
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert seen["body"].expected_origin_kind == "upload"

    def test_an_origin_changed_409_is_actionable(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset(origin="upload"))
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(
            monkeypatch,
            _problem(
                409,
                {
                    "code": "origin_changed",
                    "message": "backend detail",
                    "origin_kind": "service",
                    "expected_origin_kind": "upload",
                },
            ),
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "source changed" in result.output


class TestCapturedOriginKind:
    def test_a_known_kind_is_asserted(self) -> None:
        from types import SimpleNamespace

        from geolens_cli.replace import captured_origin_kind

        assert captured_origin_kind(SimpleNamespace(origin="stac")) == "stac"

    @pytest.mark.parametrize("origin", [None, "sftp"])
    def test_an_unclassifiable_origin_asserts_nothing(self, origin) -> None:
        from types import SimpleNamespace

        from geolens_cli.replace import captured_origin_kind

        assert captured_origin_kind(SimpleNamespace(origin=origin)) is None

    def test_the_sdk_unset_sentinel_asserts_nothing(self) -> None:
        """A reader the server redacts `origin` from gets UNSET, not a kind —
        forwarding that sentinel would 422 the commit."""
        from types import SimpleNamespace

        from geolens.types import UNSET

        from geolens_cli.replace import captured_origin_kind

        assert captured_origin_kind(SimpleNamespace(origin=UNSET)) is None


class TestBuildCommitRequestOrigin:
    def test_a_known_kind_is_sent(self) -> None:
        from geolens_cli.replace import build_commit_request

        req = build_commit_request(
            layer_name=None, srid_override=None, expected_origin_kind="service"
        )
        assert req.expected_origin_kind == "service"

    @pytest.mark.parametrize("kind", [None, "sftp"])
    def test_an_unknown_or_missing_kind_is_left_unset(self, kind) -> None:
        """UNSET, not null: the field is optional server-side and an absent
        value is the pre-#1768 contract an older client already gets."""
        from geolens.types import UNSET

        from geolens_cli.replace import build_commit_request

        req = build_commit_request(
            layer_name=None, srid_override=None, expected_origin_kind=kind
        )
        assert req.expected_origin_kind is UNSET


def _capture_commit(monkeypatch, commit) -> dict:
    captured: dict = {}

    def fake(**kw):
        captured.update(kw)
        return commit

    monkeypatch.setattr(
        "geolens.api.datasets_reupload."
        "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
        fake,
    )
    return captured


def _blocking_preview() -> SimpleNamespace:
    return _ok_preview(
        schema_diff=_blocking_diff(),
        review_reasons=["destructive_schema_change"],
        review_fingerprint="fp-reviewed",
    )


class TestReplaceReviewBeforeConfirm:
    def _prepare(self, monkeypatch, mock_keyring) -> dict:
        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _blocking_preview())
        return _capture_commit(monkeypatch, _ok_commit())

    def test_diff_and_reasons_print_before_the_prompt(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        self._prepare(monkeypatch, mock_keyring)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson)], input="y\n"
        )

        assert result.exit_code == 0, result.output
        out = result.output
        prompt = out.index("Replace dataset")
        for expected in (
            "Removed column: lanes (integer)",
            "Retyped column: name (text -> integer)",
            "Added column: surface (text)",
            "Rows: 100 now, 40 in the file",
            "Columns would be removed or change type.",
        ):
            assert expected in out
            assert out.index(expected) < prompt

    def test_quiet_still_prints_the_reasons_before_the_fingerprint_is_sent(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        captured = self._prepare(monkeypatch, mock_keyring)

        result = runner.invoke(
            app, ["--quiet", "replace", str(DATASET_ID), str(sample_geojson)], input="y\n"
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].review_fingerprint == "fp-reviewed"
        assert "Columns would be removed or change type." in result.output
        assert "Removed column: lanes (integer)" in result.output

    def test_json_carries_the_diff_and_reasons(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        self._prepare(monkeypatch, mock_keyring)

        result = runner.invoke(
            app, ["--json", "replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        preview = json.loads(result.output)["preview"]
        assert preview["schema_diff"]["columns_removed"] == [
            {"name": "lanes", "type": "integer"}
        ]
        assert preview["schema_diff"]["rows_new"] == 40
        assert preview["review_reasons"][0]["code"] == "destructive_schema_change"

    def test_yes_sends_no_fingerprint(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens.types import UNSET
        from geolens_cli.main import app

        captured = self._prepare(monkeypatch, mock_keyring)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].review_fingerprint is UNSET

    def test_interactive_yes_sends_the_previews_fingerprint(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        captured = self._prepare(monkeypatch, mock_keyring)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson)], input="y\n"
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].review_fingerprint == "fp-reviewed"

    def test_srid_reaches_the_preview_request(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _capture_commit(monkeypatch, _ok_commit())
        seen: dict = {}

        def fake_preview(**kw):
            seen.update(kw)
            return _ok_preview()

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_preview_datasets_dataset_id_reupload_job_id_preview_post.sync_detailed",
            fake_preview,
        )

        result = runner.invoke(
            app,
            ["replace", str(DATASET_ID), str(sample_geojson), "--srid", "3857", "--yes"],
        )

        assert result.exit_code == 0, result.output
        assert seen["body"].srid_override == 3857


class TestReplaceWaitBlocked:
    def test_blocked_run_exits_6_with_the_accept_hint(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _blocking_preview())
        _patch_commit(monkeypatch, _ok_commit())
        _patch_job_status(
            monkeypatch,
            status="blocked",
            verification={"review_reasons": ["destructive_schema_change"]},
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == 6, result.output
        assert "Columns would be removed or change type." in result.output
        assert (
            f"Accept with: geolens refresh {DATASET_ID} "
            f"--accept-blocked-run {RUN_ID}"
        ) in result.output

    def test_json_reports_the_blocked_run(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _blocking_preview())
        _patch_commit(monkeypatch, _ok_commit())
        _patch_job_status(
            monkeypatch,
            status="blocked",
            verification={"review_reasons": ["srid_changed"]},
        )

        result = runner.invoke(
            app,
            ["--json", "replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"],
        )

        assert result.exit_code == 6
        payload = json.loads(result.output)
        assert payload["status"] == "blocked"
        assert payload["run_id"] == str(RUN_ID)
        assert payload["review_reasons"] == ["srid_changed"]


class TestReplaceWithAnOlderSdk:
    """An SDK whose request models predate the review fields still replaces."""

    @staticmethod
    def _old_models(monkeypatch) -> None:
        import geolens.models.reupload_commit_request as commit_mod
        import geolens.models.reupload_preview_request as preview_mod

        class OldCommit:
            def __init__(self, layer_name=None, srid_override=None, expected_origin_kind=None):
                self.layer_name = layer_name

        class OldPreview:
            def __init__(self, layer_name=None):
                self.layer_name = layer_name

        monkeypatch.setattr(commit_mod, "ReuploadCommitRequest", OldCommit)
        monkeypatch.setattr(preview_mod, "ReuploadPreviewRequest", OldPreview)

    def test_a_replacement_that_needs_no_fingerprint_works(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        self._old_models(monkeypatch)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _ok_preview())
        _patch_commit(monkeypatch, _ok_commit())

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes"]
        )

        assert result.exit_code == 0, result.output

    def test_a_needed_fingerprint_refuses_before_committing(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        self._old_models(monkeypatch)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(monkeypatch, _blocking_preview())

        def must_not_commit(**kw):  # pragma: no cover - guard
            raise AssertionError("an unacknowledged commit must not be sent")

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
            must_not_commit,
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson)], input="y\n"
        )

        assert result.exit_code == 1, result.output
        assert "Upgrade" in result.output

    def test_a_fingerprint_kept_as_an_extra_still_triggers_the_refusal(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        self._old_models(monkeypatch)
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        preview = _ok_preview()
        preview.parsed.review_fingerprint = None
        preview.parsed.review_reasons = []
        preview.parsed.additional_properties = {
            "review_fingerprint": "fp-extra",
            "review_reasons": ["srid_changed"],
        }
        _patch_preview(monkeypatch, preview)

        def must_not_commit(**kw):  # pragma: no cover - guard
            raise AssertionError("an unacknowledged commit must not be sent")

        monkeypatch.setattr(
            "geolens.api.datasets_reupload."
            "reupload_commit_datasets_dataset_id_reupload_job_id_commit_post.sync_detailed",
            must_not_commit,
        )

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson)], input="y\n"
        )

        assert result.exit_code == 1, result.output
        assert "Upgrade" in result.output
        assert "coordinate reference system" in result.output

    def test_srid_refuses_before_uploading(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        self._old_models(monkeypatch)
        _patch_dataset(monkeypatch, _ok_dataset())

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError("nothing may be uploaded")

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--srid", "3857", "--yes"]
        )

        assert result.exit_code == 1, result.output
        assert "Upgrade" in result.output



def _drop_run_history_endpoint(monkeypatch) -> None:
    """Make the installed SDK look like one without the refresh-history endpoint."""
    import sys

    import geolens.api.datasets as datasets_pkg

    name = "list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get"
    monkeypatch.delattr(datasets_pkg, name, raising=False)
    monkeypatch.setitem(sys.modules, f"geolens.api.datasets.{name}", None)


class TestReplaceRendersServerStringsLiterally:
    def test_bracketed_column_names_print_and_reach_the_prompt(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        diff = SimpleNamespace(
            columns_removed=[SimpleNamespace(name="value[/unit]", type_="integer")],
            type_changes=[],
            columns_added=[SimpleNamespace(name="[bold]x", type_="text")],
            row_count_old=1,
            row_count_new=1,
            row_count_delta=0,
        )
        _patch_dataset(monkeypatch, _ok_dataset())
        _patch_upload(monkeypatch, _ok_upload())
        _patch_preview(
            monkeypatch,
            _ok_preview(
                schema_diff=diff,
                review_reasons=["destructive_schema_change"],
                review_fingerprint="fp",
            ),
        )
        _capture_commit(monkeypatch, _ok_commit())

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson)], input="y\n"
        )

        assert result.exit_code == 0, result.output
        assert "Removed column: value[/unit] (integer)" in result.output
        assert "Added column: [bold]x (text)" in result.output

    def test_wait_without_the_run_history_endpoint_refuses_before_uploading(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _drop_run_history_endpoint(monkeypatch)

        def must_not_upload(*a, **k):  # pragma: no cover - guard
            raise AssertionError("nothing may be uploaded")

        monkeypatch.setattr("geolens_cli.replace.upload_file", must_not_upload)

        result = runner.invoke(
            app, ["replace", str(DATASET_ID), str(sample_geojson), "--yes", "--wait"]
        )

        assert result.exit_code == 1, result.output
        assert "Upgrade" in result.output


@pytest.mark.parametrize("wait_flag", ["--wait", "--no-wait"])
@pytest.mark.parametrize("json_mode", [False, True])
def test_initial_unreadable_replace_202_keeps_job_and_dataset(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    sample_geojson,
    json_mode,
    wait_flag,
):
    import httpx

    from geolens.api.datasets_reupload import (
        reupload_commit_datasets_dataset_id_reupload_job_id_commit_post as commit_endpoint,
    )
    from geolens_cli._sdk_helpers import EXIT_SERVER
    from geolens_cli.main import app

    real_sync_detailed = commit_endpoint.sync_detailed

    class _Client:
        def get_httpx_client(self):
            return httpx.Client(
                base_url="https://x.example.com",
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        202, content=b"<html><body>unreadable</body></html>"
                    )
                ),
            )

    def commit(**kwargs):
        kwargs["client"] = _Client()
        return real_sync_detailed(**kwargs)

    _seed_login(mock_keyring)
    _patch_dataset(monkeypatch, _ok_dataset())
    _patch_upload(monkeypatch, _ok_upload())
    _patch_preview(monkeypatch, _ok_preview())
    monkeypatch.setattr(commit_endpoint, "sync_detailed", commit)

    args = (["--json"] if json_mode else []) + [
        "replace",
        str(DATASET_ID),
        str(sample_geojson),
        "--yes",
        wait_flag,
    ]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_SERVER, result.output
    assert "Traceback" not in result.output
    assert "<html>" not in result.output
    if json_mode:
        payload = json.loads(result.stdout)
        assert payload["job_id"] == str(JOB_ID)
        assert payload["dataset_id"] == str(DATASET_ID)
        assert payload["status"] == "unreadable"
        assert payload["stopped_because"] == "unreadable_reply"
        assert "before retrying" in payload["error_message"]
    else:
        assert str(JOB_ID) in result.output
        assert str(DATASET_ID) in result.output
        assert "replace reply could not be read" in result.output


@pytest.mark.parametrize("status_code", [502, 503, 504])
@pytest.mark.parametrize("json_mode", [False, True])
def test_initial_unreadable_replace_5xx_reports_unknown_outcome(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    sample_geojson,
    json_mode,
    status_code,
):
    import httpx

    from geolens.api.datasets_reupload import (
        reupload_commit_datasets_dataset_id_reupload_job_id_commit_post as commit_endpoint,
    )
    from geolens_cli._sdk_helpers import EXIT_SERVER
    from geolens_cli.main import app

    real_sync_detailed = commit_endpoint.sync_detailed

    class _Client:
        raise_on_unexpected_status = False

        def get_httpx_client(self):
            return httpx.Client(
                base_url="https://x.example.com",
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        status_code,
                        content=b"<html><body>SECRET_BODY</body></html>",
                    )
                ),
            )

    def commit(**kwargs):
        kwargs["client"] = _Client()
        return real_sync_detailed(**kwargs)

    _seed_login(mock_keyring)
    _patch_dataset(monkeypatch, _ok_dataset())
    _patch_upload(monkeypatch, _ok_upload())
    _patch_preview(monkeypatch, _ok_preview())
    monkeypatch.setattr(commit_endpoint, "sync_detailed", commit)

    args = (["--json"] if json_mode else []) + [
        "replace",
        str(DATASET_ID),
        str(sample_geojson),
        "--yes",
    ]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_SERVER, result.output
    assert str(JOB_ID) in result.output
    assert str(DATASET_ID) in result.output
    assert "outcome is unknown" in result.output
    assert "check its status" in result.output
    assert "SECRET_BODY" not in result.output
    assert "<html>" not in result.output
    assert "Traceback" not in result.output
    if json_mode:
        payload = json.loads(result.stdout)
        assert payload["job_id"] == str(JOB_ID)
        assert payload["dataset_id"] == str(DATASET_ID)
        assert payload["status"] == "unreadable"
        assert payload["stopped_because"] == "unreadable_reply"
        assert "outcome is unknown" in payload["error_message"]
        assert "check its status" in payload["error_message"]
        assert "SECRET_BODY" not in payload["error_message"]
