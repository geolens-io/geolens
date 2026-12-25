"""`geolens analysis preview` / `materialize` with a mocked SDK.

Hand-maintained — NOT regenerated. Covers the request builders (which params
are sent and which stay UNSET), the preview renderer and its truncation
notice, and both command bodies wired into main.py.
"""
from __future__ import annotations

import json

import pytest


SAMPLE_GEOJSON: dict = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [0, 0]},
            "properties": {"gid": 1},
        }
    ],
}


class _FakeGeoJson:
    """Stands in for the generated attrs model, which exposes to_dict()."""

    def to_dict(self) -> dict:
        return SAMPLE_GEOJSON


class _FakePreview:
    def __init__(self, *, truncated=False, feature_count=1, source_feature_count=None):
        self.geojson = _FakeGeoJson()
        self.truncated = truncated
        self.feature_count = feature_count
        self.source_feature_count = source_feature_count


class _FakeJob:
    def __init__(self, job_id="job-1"):
        self.job_id = job_id
        self.status = "pending"


def _seed_login(instance: str, mock_keyring: dict) -> None:
    from geolens_cli import config as _config

    mock_keyring[("geolens", instance)] = "tok-abc"
    _config.write_default_instance(instance, username="alice")


# ---------------------------------------------------------------------------
# Request builders
# ---------------------------------------------------------------------------


class TestRequestBuilders:
    def test_buffer_preview_sends_only_the_distance(self) -> None:
        from geolens_cli.analysis import build_preview_request

        body = build_preview_request("buffer", distance_meters=500).to_dict()
        assert body == {"operation": "buffer", "distance_meters": 500}

    def test_clip_preview_sends_the_mask_dataset_as_a_uuid(self) -> None:
        from geolens_cli.analysis import build_preview_request

        mask = "6d4c1b1e-2f3a-4d5b-8c7e-9a0b1c2d3e4f"
        body = build_preview_request("clip", mask_dataset_id=mask).to_dict()
        assert body == {"operation": "clip", "mask_dataset_id": mask}

    def test_centroid_preview_sends_nothing_but_the_operation(self) -> None:
        from geolens_cli.analysis import build_preview_request

        assert build_preview_request("centroid").to_dict() == {"operation": "centroid"}

    def test_dissolve_materialize_sends_the_group_column(self) -> None:
        from geolens_cli.analysis import build_materialize_request

        body = build_materialize_request(
            "dissolve", "Counties", by_field="state"
        ).to_dict()
        assert body == {
            "operation": "dissolve",
            "title": "Counties",
            "by_field": "state",
        }

    def test_an_unknown_operation_is_passed_through_untouched(self) -> None:
        """The SDK's generated enum is the authority (#685). A CLI-side list
        would have to be updated for every new backend operation, and would
        reject one the server already supports.

        The operation named here is deliberately one no enum has: it used to
        be spatial_join, which the server has since gained, so the test stopped
        exercising the pass-through it is named for (#1105)."""
        from geolens_cli.analysis import build_preview_request

        body = build_preview_request("voronoi").to_dict()
        assert body["operation"] == "voronoi"

    def test_spatial_join_preview_sends_the_join_layer_and_its_columns(self) -> None:
        from geolens_cli.analysis import build_preview_request

        join = "0f0f0f0f-1111-4222-8333-444444444444"
        body = build_preview_request(
            "spatial_join", join_dataset_id=join, join_fields="name, pop_2020"
        ).to_dict()
        assert body == {
            "operation": "spatial_join",
            "join_dataset_id": join,
            "join_fields": ["name", "pop_2020"],
        }

    def test_spatial_join_materialize_sends_the_join_layer(self) -> None:
        from geolens_cli.analysis import build_materialize_request

        join = "0f0f0f0f-1111-4222-8333-444444444444"
        body = build_materialize_request(
            "spatial_join", "Parcels with tracts", join_dataset_id=join
        ).to_dict()
        assert body == {
            "operation": "spatial_join",
            "title": "Parcels with tracts",
            "join_dataset_id": join,
        }

    def test_the_join_layer_is_omitted_for_every_other_operation(self) -> None:
        """Unset beats null — see build_preview_request."""
        from geolens_cli.analysis import build_preview_request

        body = build_preview_request("centroid").to_dict()
        assert "join_dataset_id" not in body
        assert "join_fields" not in body

    def test_a_spatial_join_without_a_join_dataset_is_rejected(self) -> None:
        """The server answers this 422, which unwrap reports as a
        generic failure naming a JSON field the user never typed."""
        from geolens_cli.analysis import (
            build_materialize_request,
            build_preview_request,
        )

        with pytest.raises(ValueError, match="--join-dataset-id"):
            build_preview_request("spatial_join")
        with pytest.raises(ValueError, match="--join-dataset-id"):
            build_materialize_request("spatial_join", "Joined")

    def test_a_malformed_join_dataset_id_names_its_own_flag(self) -> None:
        from geolens_cli.analysis import build_preview_request

        with pytest.raises(ValueError, match=r"--join-dataset-id is not a valid id"):
            build_preview_request("spatial_join", join_dataset_id="not-a-uuid")

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("name", ["name"]),
            (" name , pop ", ["name", "pop"]),
            ("name,,pop", ["name", "pop"]),
        ],
    )
    def test_join_fields_split_on_commas(self, raw: str, expected: list) -> None:
        from geolens_cli.analysis import parse_join_fields

        assert parse_join_fields(raw) == expected

    def test_join_fields_with_no_column_names_is_rejected(self) -> None:
        from geolens_cli.analysis import parse_join_fields

        with pytest.raises(ValueError, match="at least one column"):
            parse_join_fields(" , ")


class TestRunMaterializeIsBounded:
    """Analysis materialize's submit expects a
    synchronous 200 back (the backend validates/sets up the job before
    responding, not a fire-and-forget 202), which can outlast
    AppState.sdk()'s plain 30s bound for a large or complex request.
    run_materialize() must raise the bound for the submit POST and
    restore it afterward."""

    def test_raises_the_timeout_then_restores_it(self, monkeypatch) -> None:
        from unittest.mock import MagicMock

        from geolens_cli._sdk_helpers import EXTENDED_REQUEST_TIMEOUT_SECONDS
        from geolens_cli.analysis import run_materialize

        seen_timeout_during_post = None

        mock_httpx = MagicMock()
        mock_httpx.timeout = 30.0  # AppState.sdk()'s default bound

        client = MagicMock()
        client.get_httpx_client.return_value = mock_httpx

        def fake_sync_detailed(**kwargs):
            nonlocal seen_timeout_during_post
            seen_timeout_during_post = mock_httpx.timeout
            return MagicMock(status_code=200, parsed=_FakeJob())

        monkeypatch.setattr(
            "geolens.api.datasets_analysis."
            "analysis_materialize_endpoint_datasets_dataset_id_analysis_materialize_post"
            ".sync_detailed",
            fake_sync_detailed,
        )

        run_materialize(client, "dataset-1", request=MagicMock())

        assert seen_timeout_during_post == EXTENDED_REQUEST_TIMEOUT_SECONDS
        assert seen_timeout_during_post != 30.0
        assert mock_httpx.timeout == 30.0


# ---------------------------------------------------------------------------
# Operation help text
# ---------------------------------------------------------------------------


class TestRunPreviewIsBounded:
    """The backend's run_analysis_preview can
    run up to three sequential sandbox queries before responding — a
    bbox-scoped source count, the capped geometry query, and an uncapped
    match count — each with its own 10s statement timeout, which can
    outlast AppState.sdk()'s plain 30s bound for a valid, if slow,
    preview. run_preview() must raise the bound for the POST and restore
    it afterward."""

    def test_raises_the_timeout_then_restores_it(self, monkeypatch) -> None:
        from unittest.mock import MagicMock

        from geolens_cli._sdk_helpers import EXTENDED_REQUEST_TIMEOUT_SECONDS
        from geolens_cli.analysis import run_preview

        seen_timeout_during_post = None

        mock_httpx = MagicMock()
        mock_httpx.timeout = 30.0  # AppState.sdk()'s default bound

        client = MagicMock()
        client.get_httpx_client.return_value = mock_httpx

        def fake_sync_detailed(**kwargs):
            nonlocal seen_timeout_during_post
            seen_timeout_during_post = mock_httpx.timeout
            return MagicMock(status_code=200, parsed=_FakePreview())

        monkeypatch.setattr(
            "geolens.api.datasets_analysis."
            "analysis_preview_endpoint_datasets_dataset_id_analysis_preview_post"
            ".sync_detailed",
            fake_sync_detailed,
        )

        run_preview(client, "dataset-1", request=MagicMock())

        assert seen_timeout_during_post == EXTENDED_REQUEST_TIMEOUT_SECONDS
        assert seen_timeout_during_post != 30.0
        assert mock_httpx.timeout == 30.0


class TestOperationHelp:
    """`--operation` help named three operations while the server
    took eight, so spatial_join and measure were invisible from the CLI.

    The list stays a literal rather than being derived from the generated enum,
    because Typer resolves help at import time and reading the enum there would
    make every `geolens --help` pay for an eager SDK import. These tests are
    what keeps the literal honest instead: adding a backend operation fails
    here until the help names it.
    """

    def _operation_help(self, command_name: str) -> str:
        from typer.main import get_command

        from geolens_cli.main import app

        analysis = get_command(app).commands["analysis"]
        command = analysis.commands[command_name]
        param = next(p for p in command.params if p.name == "operation")
        return param.help or ""

    def test_preview_help_names_every_operation_the_sdk_accepts(self) -> None:
        from geolens.models.analysis_preview_request_operation import (
            ANALYSIS_PREVIEW_REQUEST_OPERATION_VALUES,
        )

        help_text = self._operation_help("preview")
        missing = [
            op
            for op in sorted(ANALYSIS_PREVIEW_REQUEST_OPERATION_VALUES)
            if op not in help_text
        ]
        assert not missing, f"--operation help omits {missing}: {help_text}"

    def test_materialize_help_names_every_operation_the_sdk_accepts(self) -> None:
        from geolens.models.analysis_materialize_request_operation import (
            ANALYSIS_MATERIALIZE_REQUEST_OPERATION_VALUES,
        )

        help_text = self._operation_help("materialize")
        missing = [
            op
            for op in sorted(ANALYSIS_MATERIALIZE_REQUEST_OPERATION_VALUES)
            if op not in help_text
        ]
        assert not missing, f"--operation help omits {missing}: {help_text}"

    def test_preview_help_does_not_offer_the_materialize_only_operation(self) -> None:
        """dissolve creates a dataset; there is no preview endpoint for it."""
        from geolens.models.analysis_preview_request_operation import (
            ANALYSIS_PREVIEW_REQUEST_OPERATION_VALUES,
        )

        assert "dissolve" not in ANALYSIS_PREVIEW_REQUEST_OPERATION_VALUES
        assert "materialize-only" in self._operation_help("preview")

    def test_a_malformed_mask_dataset_id_is_rejected_before_the_request(self) -> None:
        from geolens_cli.analysis import build_preview_request

        with pytest.raises(ValueError, match="not a valid id"):
            build_preview_request("clip", mask_dataset_id="not-a-uuid")

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_a_non_finite_distance_is_rejected_before_serialization(
        self, bad: float
    ) -> None:
        """Click parses nan/inf/1e309 into real floats, and
        JSON cannot spell any of them — the failure would otherwise surface
        from inside the SDK's encoder."""
        from geolens_cli.analysis import build_preview_request

        with pytest.raises(ValueError, match="finite"):
            build_preview_request("buffer", distance_meters=bad)


# ---------------------------------------------------------------------------
# Preview rendering
# ---------------------------------------------------------------------------


class TestPreviewRendering:
    def test_geojson_is_unwrapped_from_the_response_envelope(self) -> None:
        from geolens_cli.analysis import preview_geojson

        assert preview_geojson(_FakePreview()) == SAMPLE_GEOJSON

    def test_an_empty_response_still_renders_a_feature_collection(self) -> None:
        from geolens_cli.analysis import preview_geojson

        empty = _FakePreview()
        empty.geojson = None
        assert preview_geojson(empty) == {"type": "FeatureCollection", "features": []}

    def test_no_warning_for_a_complete_preview(self) -> None:
        from geolens_cli.analysis import truncation_warning

        assert truncation_warning(_FakePreview()) is None

    def test_a_capped_preview_names_both_numbers(self) -> None:
        from geolens_cli.analysis import truncation_warning

        message = truncation_warning(
            _FakePreview(truncated=True, feature_count=500, source_feature_count=22324)
        )
        assert "500 of 22324" in message

    def test_a_capped_preview_without_a_total_still_warns(self) -> None:
        from geolens_cli.analysis import truncation_warning

        message = truncation_warning(_FakePreview(truncated=True, feature_count=500))
        assert "500" in message


# ---------------------------------------------------------------------------
# CLI command bodies
# ---------------------------------------------------------------------------


class TestAnalysisPreviewCli:
    def test_geojson_goes_to_stdout(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login("https://x.example.com", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_preview", lambda c, d, r: _FakePreview()
        )

        result = runner.invoke(
            app,
            ["analysis", "preview", "ds-1", "--operation", "buffer", "--distance", "500"],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["type"] == "FeatureCollection"

    def test_stdout_stays_parseable_when_the_preview_is_capped(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """The cap notice is stderr-only: a caller redirecting stdout into a
        .geojson file must not get a sentence in the middle of it."""
        from geolens_cli.main import app

        _seed_login("https://x.example.com", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_preview",
            lambda c, d, r: _FakePreview(
                truncated=True, feature_count=500, source_feature_count=22324
            ),
        )

        result = runner.invoke(
            app,
            ["--quiet", "analysis", "preview", "ds-1", "--operation", "centroid"],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["type"] == "FeatureCollection"

    def test_a_malformed_mask_dataset_exits_2(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login("https://x.example.com", mock_keyring)

        result = runner.invoke(
            app,
            [
                "analysis",
                "preview",
                "ds-1",
                "--operation",
                "clip",
                "--mask-dataset",
                "nope",
            ],
        )
        assert result.exit_code == 2, result.output

    def test_a_spatial_join_without_a_join_dataset_exits_2_naming_the_flag(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """The flag exists now, so the miss is a usage error the
        CLI can name rather than a 422 that exits 1."""
        from geolens_cli.main import app

        _seed_login("https://x.example.com", mock_keyring)

        def _must_not_post(*args, **kwargs):  # pragma: no cover - failure path
            raise AssertionError("the request must not reach the server")

        monkeypatch.setattr("geolens_cli.analysis.run_preview", _must_not_post)

        result = runner.invoke(
            app,
            ["analysis", "preview", "ds-1", "--operation", "spatial_join"],
        )
        assert result.exit_code == 2, result.output
        assert "--join-dataset-id" in result.output

    def test_a_spatial_join_sends_the_join_layer_and_its_columns(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login("https://x.example.com", mock_keyring)
        sent: dict = {}

        def _capture(client, dataset_id, request):
            sent.update(request.to_dict())
            return _FakePreview()

        monkeypatch.setattr("geolens_cli.analysis.run_preview", _capture)

        join = "0f0f0f0f-1111-4222-8333-444444444444"
        result = runner.invoke(
            app,
            [
                "analysis",
                "preview",
                "ds-1",
                "--operation",
                "spatial_join",
                "--join-dataset-id",
                join,
                "--join-fields",
                "name,pop_2020",
            ],
        )
        assert result.exit_code == 0, result.output
        assert sent == {
            "operation": "spatial_join",
            "join_dataset_id": join,
            "join_fields": ["name", "pop_2020"],
        }

    def test_no_instance_exits_with_the_auth_code(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        """Materialize maps this to EXIT_AUTH; preview let
        state.sdk() raise BadParameter and exited 2 for the same condition."""
        from geolens_cli.main import app

        result = runner.invoke(
            app, ["analysis", "preview", "ds-1", "--operation", "centroid"]
        )
        assert result.exit_code == 3, result.output


class TestAnalysisMaterializeCli:
    def test_wait_resolves_the_dataset_url(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(dataset_id="ds-new"),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "buffer",
                "--distance",
                "500",
                "--title",
                "Buffered lakes",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "/datasets/ds-new" in result.output

    def test_wait_json_reports_the_terminal_status(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                dataset_id="ds-new", status="completed"
            ),
        )

        result = runner.invoke(
            app,
            [
                "--json",
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["dataset_id"] == "ds-new"
        assert payload["status"] == "completed"

    def test_a_spatial_join_reaches_the_materialize_endpoint(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """spatial_join was undrivable from the CLI — there was no
        flag to carry the join layer."""
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        sent: dict = {}

        def _capture(client, dataset_id, request):
            sent.update(request.to_dict())
            return _FakeJob()

        monkeypatch.setattr("geolens_cli.analysis.run_materialize", _capture)
        from geolens_cli import publish as _publish

        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(dataset_id="ds-new"),
        )

        join = "0f0f0f0f-1111-4222-8333-444444444444"
        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "spatial_join",
                "--title",
                "Parcels with tracts",
                "--join-dataset-id",
                join,
                "--join-fields",
                "name",
            ],
        )
        assert result.exit_code == 0, result.output
        assert sent == {
            "operation": "spatial_join",
            "title": "Parcels with tracts",
            "join_dataset_id": join,
            "join_fields": ["name"],
        }

    def test_a_spatial_join_without_a_join_dataset_exits_2(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)

        def _must_not_post(*args, **kwargs):  # pragma: no cover - failure path
            raise AssertionError("the request must not reach the server")

        monkeypatch.setattr("geolens_cli.analysis.run_materialize", _must_not_post)

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "spatial_join",
                "--title",
                "Joined",
            ],
        )
        assert result.exit_code == 2, result.output
        assert "--join-dataset-id" in result.output

    def test_no_wait_reports_the_job_id_without_polling(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )

        def _must_not_poll(*args, **kwargs):  # pragma: no cover - failure path
            raise AssertionError("--no-wait must not poll the job endpoint")

        monkeypatch.setattr("geolens_cli.publish.resolve_dataset_id", _must_not_poll)

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--no-wait",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "job-1" in result.output

    def test_a_failed_job_exits_non_zero_and_says_so(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """resolve_dataset_id reports a terminal status for
        a FAILED job as well as a timeout — see PollOutcome
        (#1778). Exiting 0 there would tell a script the
        analysis succeeded."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="failed", stopped_because="terminal"
            ),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "failed" in result.output
        assert "job-1" in result.output

    def test_a_cancelled_job_exits_non_zero_and_says_so(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """resolve_dataset_id treats cancelled as terminal
        (otherwise it would poll a cancelled job forever under POLL_FOREVER),
        so this status is reachable here. It must not fall into the
        "still {status}" wording, which would claim the job might still
        finish."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="cancelled", stopped_because="terminal"
            ),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "cancelled" in result.output
        assert "has not finished" not in result.output

    def test_a_still_running_job_is_not_reported_as_failed(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """A materialize gets 300s of processing server-side
        and queues below uploads, so outliving the poll is not the same as
        failing. Still exit non-zero (no dataset), but do not call it failed."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="running", stopped_because="timeout"
            ),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.job_snapshot", lambda c, j: ("running", None)
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "30",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "still running" in result.output
        assert "has not finished" in result.output
        assert "failed" not in result.output

    def test_a_job_that_finishes_during_the_final_read_is_a_success(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """The job can finish between the poll's last look
        and the status re-read, and that response carries the dataset id.
        Reporting it as unfinished would be the worst of the three answers."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="running", stopped_because="timeout"
            ),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.job_snapshot",
            lambda c, j: ("complete", "ds-late"),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "30",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "/datasets/ds-late" in result.output

    def test_an_unreadable_status_is_not_reported_as_a_timeout(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """resolve_dataset_id's own poll failure
        (a transient 500 here, mapped to stopped_because="poll_failed") must
        not be reported as a timeout, even when a LATER, separate
        job_snapshot() read happens to succeed and report "pending" — that
        second read's status is discarded and used only to check for a
        dataset_id (the case preserved below). Claiming
        the job outlived the wait, or was "still pending", asserts something
        that was never established — the read failed, it did not run out."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                stopped_because="poll_failed", detail="HTTP 500"
            ),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.job_snapshot", lambda c, j: ("pending", None)
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "could not be read" in result.output
        assert "HTTP 500" in result.output
        assert "still pending" not in result.output
        assert "has not finished" not in result.output

    def test_503_poll_exits_exit_server_with_poll_failed_wording(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """A poll_failed outcome must select
        EXIT_SERVER for a 5xx, matching the matrix `_sdk_helpers.unwrap()`
        already uses — previously every poll_failed exited 1 regardless of
        status, hiding a server outage from a script checking the exit
        code. Drives the REAL resolve_dataset_id (only the underlying SDK
        call is mocked) so the http_status classification is genuinely
        exercised end to end, not asserted against a hand-built
        PollOutcome."""
        from unittest.mock import MagicMock

        from geolens_cli._sdk_helpers import EXIT_SERVER
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        # A real UUID string: resolve_dataset_id coerces job_id to UUID
        # before ever making a request, and the default _FakeJob "job-1"
        # is not one, so the mocked SDK call below would never be reached.
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize",
            lambda c, d, r: _FakeJob(job_id="00000000-0000-0000-0000-000000000099"),
        )
        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            lambda **kw: MagicMock(status_code=503, parsed=None),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == EXIT_SERVER, result.output
        assert "could not be read" in result.output
        assert "HTTP 503" in result.output

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_null_503_poll_keeps_the_accepted_job_id(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode
    ) -> None:
        import httpx

        from geolens.api.admin import get_job_status_jobs_job_id_get as status
        from geolens_cli._sdk_helpers import EXIT_SERVER
        from geolens_cli.main import app

        real_sync_detailed = status.sync_detailed

        class _Client:
            def get_httpx_client(self):
                return httpx.Client(
                    base_url="https://x.example.com",
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(503, content=b"null")
                    ),
                )

        def poll(**kwargs):
            kwargs["client"] = _Client()
            return real_sync_detailed(**kwargs)

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize",
            lambda c, d, r: _FakeJob(job_id="00000000-0000-0000-0000-000000000099"),
        )
        monkeypatch.setattr(status, "sync_detailed", poll)
        args = ["--json"] if json_mode else []
        result = runner.invoke(
            app,
            [
                *args,
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == EXIT_SERVER, result.output
        assert "00000000-0000-0000-0000-000000000099" in result.output
        if json_mode:
            report = json.loads(result.stdout)
            assert report["job_id"] == "00000000-0000-0000-0000-000000000099"
            assert report["stopped_because"] == "poll_failed"
        else:
            assert "could not be read" in result.output

    @pytest.mark.parametrize("auth_status", [401, 403])
    @pytest.mark.parametrize("json_mode", [False, True])
    def test_unreadable_auth_poll_exits_auth_immediately(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, auth_status, json_mode
    ) -> None:
        import httpx

        from geolens.api.admin import get_job_status_jobs_job_id_get as status
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        real_sync_detailed = status.sync_detailed
        calls = {"n": 0}

        class _Client:
            def get_httpx_client(self):
                return httpx.Client(
                    base_url="https://x.example.com",
                    transport=httpx.MockTransport(self._respond),
                )

            def _respond(self, request):
                calls["n"] += 1
                return httpx.Response(
                    auth_status, content=b"<!DOCTYPE html><html>blocked</html>"
                )

        def poll(**kwargs):
            kwargs["client"] = _Client()
            return real_sync_detailed(**kwargs)

        def _must_not_read(*args, **kwargs):  # pragma: no cover - failure path
            raise AssertionError("auth failure must not trigger a follow-up read")

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize",
            lambda c, d, r: _FakeJob(job_id="00000000-0000-0000-0000-000000000099"),
        )
        monkeypatch.setattr(status, "sync_detailed", poll)
        monkeypatch.setattr("geolens_cli.analysis.job_snapshot", _must_not_read)
        args = ["--json"] if json_mode else []
        result = runner.invoke(
            app,
            [
                *args,
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        job_id = "00000000-0000-0000-0000-000000000099"
        assert result.exit_code == EXIT_AUTH, result.output
        assert calls["n"] == 1
        if json_mode:
            report = json.loads(result.stdout)
            assert report["job_id"] == job_id
            assert report["dataset_id"] is None
            assert report["stopped_because"] == "token_expired"
        else:
            assert job_id in result.output
            assert "Authentication failed" in result.output
            assert "<html>" not in result.output

    @pytest.mark.parametrize("auth_status", [401, 403])
    @pytest.mark.parametrize("json_mode", [False, True])
    def test_null_503_then_auth_snapshot_keeps_the_accepted_job_id(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, auth_status, json_mode
    ) -> None:
        import httpx

        from geolens.api.admin import get_job_status_jobs_job_id_get as status
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        real_sync_detailed = status.sync_detailed
        calls = {"n": 0}
        responses = iter(
            [
                httpx.Response(503, content=b"null"),
                httpx.Response(
                    auth_status,
                    json={
                        "title": "Unauthorized",
                        "status": auth_status,
                        "detail": "Token expired",
                    },
                ),
            ]
        )

        class _Client:
            def get_httpx_client(self):
                return httpx.Client(
                    base_url="https://x.example.com",
                    transport=httpx.MockTransport(self._respond),
                )

            def _respond(self, request):
                calls["n"] += 1
                return next(responses)

        def poll(**kwargs):
            kwargs["client"] = _Client()
            return real_sync_detailed(**kwargs)

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize",
            lambda c, d, r: _FakeJob(job_id="00000000-0000-0000-0000-000000000099"),
        )
        monkeypatch.setattr(status, "sync_detailed", poll)
        args = ["--json"] if json_mode else []
        result = runner.invoke(
            app,
            [
                *args,
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        job_id = "00000000-0000-0000-0000-000000000099"
        assert result.exit_code == EXIT_AUTH, result.output
        assert calls["n"] == 2
        if json_mode:
            report = json.loads(result.stdout)
            assert report["job_id"] == job_id
            assert report["dataset_id"] is None
            assert report["stopped_because"] == "token_expired"
        else:
            assert job_id in result.output
            assert "Authentication failed" in result.output
            assert "<html>" not in result.output

    def test_404_poll_exits_generic_with_poll_failed_wording(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from unittest.mock import MagicMock

        from geolens_cli._sdk_helpers import EXIT_GENERIC
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize",
            lambda c, d, r: _FakeJob(job_id="00000000-0000-0000-0000-000000000099"),
        )
        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            lambda **kw: MagicMock(status_code=404, parsed=None),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == EXIT_GENERIC, result.output
        assert "could not be read" in result.output
        assert "HTTP 404" in result.output

    def test_a_token_expired_mid_poll_exits_auth(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """resolve_dataset_id detects a 401/403
        itself (stopped_because == "token_expired"). No follow-up read is
        attempted — retrying the same dead token is pointless — and the
        command exits EXIT_AUTH directly, naming what went wrong."""
        from geolens_cli import publish as _publish
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(stopped_because="token_expired"),
        )

        def _must_not_read(*args, **kwargs):  # pragma: no cover - failure path
            raise AssertionError("token_expired must not trigger a follow-up read")

        monkeypatch.setattr("geolens_cli.analysis.job_snapshot", _must_not_read)

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == EXIT_AUTH, result.output
        assert "Authentication failed" in result.output

    def test_a_fanned_out_job_exits_zero_and_does_not_claim_a_timeout(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """A fanned-out job is a SUCCESS whose children each carry their own
        dataset — see publish()'s equivalent branch. materialize
        jobs are never fanned out by the current backend (fan-out is
        ingest-only), so this is defensive coverage, not a reachable
        production path today."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="fanned_out", stopped_because="terminal"
            ),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "fanned out" in result.output
        assert "has not finished" not in result.output

    def test_timeout_then_failed_snapshot_reports_the_failure(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """The poll timed out, but the follow-up
        read shows the job has SINCE become failed — that definitive
        answer must win over the stale "still running" wording, which the
        previous implementation used to report."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="running", stopped_because="timeout"
            ),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.job_snapshot", lambda c, j: ("failed", None)
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "30",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "failed" in result.output
        assert "geolens status --job" in result.output
        assert "still running" not in result.output
        assert "has not finished" not in result.output

    def test_poll_failed_then_cancelled_snapshot_reports_cancellation(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """The poll itself failed (a transient
        500), but the follow-up read shows the job has SINCE been
        cancelled — that definitive answer must win over the "status
        could not be read" wording."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                stopped_because="poll_failed", detail="HTTP 500"
            ),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.job_snapshot", lambda c, j: ("cancelled", None)
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "cancelled" in result.output
        assert "could not be read" not in result.output

    def test_timeout_then_running_snapshot_still_reports_the_timeout(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """Only a DEFINITIVE terminal snapshot
        (failed/cancelled/fanned_out) overrides the original outcome — a
        pending/running snapshot leaves the job's fate genuinely
        unresolved, so the original timeout wording stands."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="running", stopped_because="timeout"
            ),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.job_snapshot", lambda c, j: ("running", None)
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "30",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "still running" in result.output
        assert "has not finished" in result.output

    def test_snapshot_read_timeout_does_not_hang_and_reports_original_outcome(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """sdk.client's generated transport
        defaults to timeout=None (unbounded), so a stalled connection on
        the follow-up diagnostic read could hang the command forever
        instead of reporting the timeout it already reached. The read is
        now bound (_SNAPSHOT_REQUEST_TIMEOUT_SECONDS); when it ALSO times
        out, the command must not hang or crash — it falls back to the
        original outcome. resolve_dataset_id is mocked directly (so this
        test cannot itself hang on a real poll); the SDK call the real
        job_snapshot() makes is mocked to raise httpx.TimeoutException,
        standing in for the bound actually firing.
        """
        import httpx

        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="running", stopped_because="timeout"
            ),
        )

        def boom(**kw):
            raise httpx.TimeoutException("stalled")

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            boom,
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "30",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "still running" in result.output
        assert "has not finished" in result.output

    def test_snapshot_read_does_not_leave_the_shared_client_mutated(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """`with_timeout()` MUTATES the shared
        transport's timeout in place before returning an "evolved" client
        that is really a decoy (sdks/python/geolens/client.py). The shared
        client's transport must be back to its ORIGINAL timeout once the
        snapshot read completes, not left at the 5s snapshot bound — cheap
        insurance against a future materialize change reusing sdk.client
        after this point the way publish()'s Stage 5 already does.

        No --timeout flag here deliberately: with one, the pre-existing
        `poll_client = sdk.client.with_timeout(timeout)` construction
        (unrelated to this fix) would ALSO mutate the shared transport,
        which would make this test's assertion meaningless. The httpx
        transport is force-constructed up front (.get_httpx_client())
        because the earlier bug only mutates an ALREADY-CONSTRUCTED
        one in place.
        """
        from geolens import GeolensClient

        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        instance = "https://x.example.com/api"
        _seed_login(instance, mock_keyring)

        real_sdk = GeolensClient(base_url=instance, bearer_token="tok-abc")
        original_timeout = real_sdk.client.get_httpx_client().timeout
        monkeypatch.setattr("geolens_cli.main.AppState.sdk", lambda self: real_sdk)

        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="running", stopped_because="timeout"
            ),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.job_snapshot",
            lambda c, j: ("complete", "ds-late"),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 0, result.output
        assert real_sdk.client.get_httpx_client().timeout == original_timeout

    def test_the_default_wait_has_no_deadline(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """The queue #703 imposes is unbounded, and the server refuses to fail
        a job that is merely waiting in it, so any fixed deadline here would
        report a job the server is still going to finish as producing
        nothing."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        seen: dict = {}

        def _capture(client, job_id, **kwargs):
            seen.update(kwargs)
            return _publish.PollOutcome(dataset_id="ds-new")

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr("geolens_cli.publish.resolve_dataset_id", _capture)

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
            ],
        )
        assert result.exit_code == 0, result.output
        assert seen["timeout"] == float("inf")

    def test_an_explicit_timeout_bounds_the_wait(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        seen: dict = {}

        def _capture(client, job_id, **kwargs):
            seen.update(kwargs)
            return _publish.PollOutcome(dataset_id="ds-new")

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr("geolens_cli.publish.resolve_dataset_id", _capture)

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "30",
            ],
        )
        assert result.exit_code == 0, result.output
        assert seen["timeout"] == 30.0

    def test_an_explicit_timeout_also_bounds_each_request(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """The poll deadline is only checked between
        iterations, and the SDK builds its httpx client with no request
        timeout at all, so a stalled response would outlive --timeout."""
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        bounded: dict = {}

        class _Bounded:
            def with_timeout(self, value):  # pragma: no cover - trivial
                bounded["value"] = value
                return self

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.main.AppState.sdk",
            lambda self: type("S", (), {"client": _Bounded()})(),
        )
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(dataset_id="ds-new"),
        )

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "30",
            ],
        )
        assert result.exit_code == 0, result.output
        assert bounded["value"] == 30.0

    def test_a_non_finite_timeout_is_a_usage_error(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """--timeout inf parses fine and would turn an
        explicitly bounded wait into an unbounded one."""
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)

        def _must_not_poll(*args, **kwargs):  # pragma: no cover - failure path
            raise AssertionError("--timeout inf must not start an unbounded poll")

        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr("geolens_cli.publish.resolve_dataset_id", _must_not_poll)

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "inf",
            ],
        )
        assert result.exit_code == 2, result.output
        assert "finite" in result.output

    def test_a_zero_timeout_is_a_usage_error_not_an_endless_wait(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """`timeout or POLL_FOREVER` read an explicit 0 as
        "no bound", which is the opposite of what it asks for."""
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)

        def _must_not_poll(*args, **kwargs):  # pragma: no cover - failure path
            raise AssertionError("--timeout 0 must not start an unbounded poll")

        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr("geolens_cli.publish.resolve_dataset_id", _must_not_poll)

        result = runner.invoke(
            app,
            [
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "centroid",
                "--title",
                "Centroids",
                "--timeout",
                "0",
            ],
        )
        assert result.exit_code == 2, result.output
        assert "--no-wait" in result.output

    def test_json_mode_emits_the_job_and_dataset_ids(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(dataset_id="ds-new"),
        )

        result = runner.invoke(
            app,
            [
                "--json",
                "analysis",
                "materialize",
                "ds-1",
                "--operation",
                "buffer",
                "--distance",
                "500",
                "--title",
                "Buffered lakes",
            ],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["job_id"] == "job-1"
        assert payload["dataset_id"] == "ds-new"
        assert payload["stopped_because"] is None
        assert payload["error_message"] is None

    def test_json_mode_carries_the_reason_a_job_failed(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import publish as _publish
        from geolens_cli.main import app

        _seed_login("https://x.example.com/api", mock_keyring)
        monkeypatch.setattr(
            "geolens_cli.analysis.run_materialize", lambda c, d, r: _FakeJob()
        )
        monkeypatch.setattr(
            "geolens_cli.publish.resolve_dataset_id",
            lambda c, j, **kw: _publish.PollOutcome(
                status="failed", stopped_because="terminal", error_message="No rows."
            ),
        )

        result = runner.invoke(
            app,
            ["--json", "analysis", "materialize", "ds-1"]
            + ["--operation", "centroid", "--title", "Centroids"],
        )

        assert result.exit_code == 1, result.output
        assert "No rows." in json.loads(result.output)["error_message"]


@pytest.mark.parametrize("wait_flag", ["--wait", "--no-wait"])
@pytest.mark.parametrize("json_mode", [False, True])
def test_initial_unreadable_materialize_200_keeps_source_dataset(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
    wait_flag,
):
    import httpx

    from geolens.api.datasets_analysis import (
        analysis_materialize_endpoint_datasets_dataset_id_analysis_materialize_post as materialize_endpoint,
    )
    from geolens_cli._sdk_helpers import EXIT_SERVER
    from geolens_cli.main import app

    real_sync_detailed = materialize_endpoint.sync_detailed

    class _Client:
        def get_httpx_client(self):
            return httpx.Client(
                base_url="https://x.example.com",
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200, content=b"<html><body>unreadable</body></html>"
                    )
                ),
            )

    def materialize(**kwargs):
        kwargs["client"] = _Client()
        return real_sync_detailed(**kwargs)

    _seed_login("https://x.example.com/api", mock_keyring)
    monkeypatch.setattr(materialize_endpoint, "sync_detailed", materialize)

    args = (["--json"] if json_mode else []) + [
        "analysis",
        "materialize",
        "ds-1",
        "--operation",
        "centroid",
        "--title",
        "Centroids",
        wait_flag,
    ]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_SERVER, result.output
    assert "Traceback" not in result.output
    assert "<html>" not in result.output
    if json_mode:
        payload = json.loads(result.stdout)
        assert payload["job_id"] is None
        assert payload["dataset_id"] is None
        assert payload["url"] is None
        assert payload["status"] == "unreadable"
        assert payload["stopped_because"] == "unreadable_reply"
        assert payload["source_dataset_id"] == "ds-1"
        assert "before retrying" in payload["error_message"]
    else:
        assert "ds-1" in result.output
        assert "analysis materialize reply could not be read" in result.output


@pytest.mark.parametrize("status_code", [502, 503, 504])
@pytest.mark.parametrize("json_mode", [False, True])
def test_initial_unreadable_materialize_5xx_reports_unknown_outcome(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
    status_code,
):
    import httpx

    from geolens.api.datasets_analysis import (
        analysis_materialize_endpoint_datasets_dataset_id_analysis_materialize_post as materialize_endpoint,
    )
    from geolens_cli._sdk_helpers import EXIT_SERVER
    from geolens_cli.main import app

    real_sync_detailed = materialize_endpoint.sync_detailed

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

    def materialize(**kwargs):
        kwargs["client"] = _Client()
        return real_sync_detailed(**kwargs)

    _seed_login("https://x.example.com/api", mock_keyring)
    monkeypatch.setattr(materialize_endpoint, "sync_detailed", materialize)

    args = (["--json"] if json_mode else []) + [
        "analysis",
        "materialize",
        "ds-1",
        "--operation",
        "centroid",
        "--title",
        "Centroids",
        "--no-wait",
    ]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_SERVER, result.output
    assert "ds-1" in result.output
    assert "outcome is unknown" in result.output
    assert "before retrying" in result.output
    assert "SECRET_BODY" not in result.output
    assert "<html>" not in result.output
    assert "Traceback" not in result.output
    if json_mode:
        payload = json.loads(result.stdout)
        assert payload["job_id"] is None
        assert payload["dataset_id"] is None
        assert payload["url"] is None
        assert payload["status"] == "unreadable"
        assert payload["stopped_because"] == "unreadable_reply"
        assert payload["source_dataset_id"] == "ds-1"
        assert "outcome is unknown" in payload["error_message"]
        assert "SECRET_BODY" not in payload["error_message"]
