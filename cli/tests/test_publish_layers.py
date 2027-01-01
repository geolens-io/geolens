# SPDX-License-Identifier: Apache-2.0
"""``geolens publish`` and files with more than one layer."""

from __future__ import annotations

import json
import sys
from http import HTTPStatus
from unittest.mock import MagicMock

import pytest

from geolens_cli import publish as _publish
from geolens_cli._sdk_helpers import EXIT_USAGE
from tests.test_publish_unit import (  # noqa: F401 -- fixtures
    _ok_commit,
    _ok_job_status,
    _ok_upload,
    _seed_login,
    sample_geojson,
)

_LAYERS = [
    {"name": "places", "feature_count": 240},
    {"name": "stops", "feature_count": 20},
]
_DATASET = "00000000-0000-0000-0000-000000000042"


def _csv_preview(columns: dict | None, geometry_type: str | None = None):
    """A CSV's preview: the server lists look-alike columns only without geometry."""
    from geolens.models.preview_response import PreviewResponse

    return PreviewResponse.from_dict(
        {
            **_vector_preview(None).to_dict(),
            "geometry_type": geometry_type,
            "detected_geometry_columns": columns,
        }
    )


def _vector_preview(layers: list[dict] | None):
    from geolens.models.preview_response import PreviewResponse

    return PreviewResponse.from_dict(
        {
            "job_id": "00000000-0000-0000-0000-000000000001",
            "source_filename": "two.gpkg",
            "columns": [],
            "crs": 4326,
            "geometry_type": "Point",
            "feature_count": 240,
            "sample_rows": [],
            "layer_name": "places",
            "layers": layers,
        }
    )


@pytest.fixture
def publish(runner, tmp_xdg_home, mock_keyring, monkeypatch, sample_geojson):  # noqa: F811
    """Run ``geolens publish`` against a preview; return the result and commit bodies."""
    from geolens_cli.main import app

    _seed_login("https://x.example.com", mock_keyring)
    commits: list = []

    def run(preview, *args: str, json_mode: bool = False, job=None, file=None):
        def commit(**kwargs):
            commits.append(kwargs["body"].to_dict())
            return _ok_commit()

        monkeypatch.setattr(
            "geolens_cli.publish.upload_file", lambda *a, **k: _ok_upload()
        )
        monkeypatch.setattr(
            "geolens.api.datasets.preview_file_ingest_preview_job_id_post.sync_detailed",
            lambda **kw: MagicMock(
                status_code=HTTPStatus(_publish.PREVIEW_OK_STATUS), parsed=preview
            ),
        )
        monkeypatch.setattr(
            "geolens.api.datasets.commit_import_ingest_commit_job_id_post.sync_detailed",
            commit,
        )
        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            lambda **kw: job or _ok_job_status(_DATASET),
        )
        flags = ["--json"] if json_mode else []
        return runner.invoke(app, [*flags, "publish", str(file or sample_geojson), *args])

    return run, commits


@pytest.mark.parametrize("json_mode", [False, True])
def test_several_layers_without_a_choice_commit_nothing(publish, json_mode) -> None:
    run, commits = publish

    result = run(_vector_preview(_LAYERS), json_mode=json_mode)

    assert result.exit_code == EXIT_USAGE, result.output
    assert "pass --layer to choose one" in result.output
    assert "places (240 features)" in result.output
    assert "stops (20 features)" in result.output
    assert "To publish every layer" in result.output
    assert commits == []


def test_the_chosen_layer_is_committed(publish) -> None:
    run, commits = publish

    result = run(_vector_preview(_LAYERS), "--layer", "stops")

    assert result.exit_code == 0, result.output
    assert [body["layer_name"] for body in commits] == ["stops"]


def test_upload_progress_prints_markup_in_a_job_id_as_text(
    publish, monkeypatch
) -> None:
    run, _ = publish
    job_id = "x[/b][link=https://example.invalid]y"
    upload = _ok_upload()
    upload.parsed.job_id = job_id
    monkeypatch.setattr(sys.modules[__name__], "_ok_upload", lambda: upload)
    monkeypatch.setattr("geolens_cli.output.Formatter.is_tty", True)
    monkeypatch.setenv("COLUMNS", "200")

    result = run(_vector_preview(None))

    assert f"Uploaded (job_id={job_id})" in result.output


def test_one_layer_needs_no_choice(publish) -> None:
    run, commits = publish

    result = run(_vector_preview(None))

    assert result.exit_code == 0, result.output
    assert "layer_name" not in commits[0]


def test_the_one_layer_with_features_is_named_for_the_server(publish) -> None:
    run, commits = publish

    result = run(_vector_preview([{"name": "empty", "feature_count": 0}, _LAYERS[1]]))

    assert result.exit_code == 0, result.output
    assert [body["layer_name"] for body in commits] == ["stops"]


@pytest.mark.parametrize("count", [None, -1])
def test_an_unknown_count_needs_a_choice(publish, count) -> None:
    run, commits = publish

    result = run(
        _vector_preview([{"name": "empty", "feature_count": count}, _LAYERS[1]])
    )

    assert result.exit_code == EXIT_USAGE, result.output
    assert commits == []


@pytest.mark.parametrize("layers", [_LAYERS, None])
def test_a_layer_the_file_lacks_is_refused(publish, layers) -> None:
    run, commits = publish

    result = run(_vector_preview(layers), "--layer", "nope")

    assert result.exit_code == EXIT_USAGE, result.output
    assert "no layer 'nope'" in result.output
    assert "places" in result.output
    assert commits == []


def test_a_layer_is_refused_for_a_raster(publish) -> None:
    from geolens.models.raster_preview_response import RasterPreviewResponse

    run, commits = publish

    result = run(MagicMock(spec=RasterPreviewResponse), "--layer", "places")

    assert result.exit_code == EXIT_USAGE, result.output
    assert "only to vector files" in result.output
    assert commits == []


_LAT_LON = {"x_column": "lon", "y_column": "lat", "wkt_column": None}
_WKT = {"x_column": None, "y_column": None, "wkt_column": "geom"}


@pytest.fixture
def csv_file(tmp_path):
    path = tmp_path / "wells.csv"
    path.write_text("name\na\n")
    return path


@pytest.mark.parametrize(
    ("columns", "named", "rename"),
    [(_LAT_LON, "WKT: lat, lon.", False), (_WKT, "WKT: geom.", True)],
    ids=["lat-lon", "wkt-in-geom"],
)
def test_a_csv_that_loses_its_points_is_published_with_a_warning(
    publish, csv_file, columns, named, rename
) -> None:
    run, _ = publish

    shown = run(_csv_preview(columns), file=csv_file)
    assert shown.exit_code == 0, shown.output
    assert "Published: " in shown.stdout and "Warning" not in shown.stdout
    assert "wells.csv becomes a table without geometry" in shown.stderr
    assert named in shown.stderr and "import it on the web page" in shown.stderr
    advice = "if geom holds longitude/latitude WKT, rename it to wkt"
    assert (advice in shown.stderr) is rename

    reported = run(_csv_preview(columns), json_mode=True, file=csv_file)
    assert (reported.exit_code, reported.stderr) == (0, "")
    [warning] = json.loads(reported.stdout)["warnings"]
    assert f"Warning: {warning}" == shown.stderr.strip()


@pytest.mark.parametrize(
    ("columns", "geometry_type"),
    [
        (None, "Unknown (any)"),
        (None, None),
        ({"x_column": "x", "y_column": None, "wkt_column": None}, None),
    ],
    ids=["wkt", "no-coordinates", "x-alone"],
)
def test_other_csvs_are_published_without_a_warning(
    publish, csv_file, columns, geometry_type
) -> None:
    run, _ = publish
    preview = _csv_preview(columns, geometry_type)

    assert run(preview, file=csv_file).stderr == ""
    reported = run(preview, json_mode=True, file=csv_file)
    assert "warnings" not in json.loads(reported.stdout)


def test_a_workbook_is_published_without_the_csv_warning(publish, tmp_path) -> None:
    run, _ = publish
    workbook = tmp_path / "wells.xlsx"
    workbook.write_bytes(b"PK")

    shown = run(_csv_preview(_LAT_LON), file=workbook)

    assert (shown.exit_code, shown.stderr) == (0, ""), shown.output


def test_a_failed_import_gets_no_warning_about_its_columns(publish, csv_file) -> None:
    run, _ = publish
    failed = _ok_job_status(None, "failed")

    result = run(_csv_preview(_LAT_LON), job=failed, file=csv_file)

    assert result.exit_code == 1, result.output
    assert "becomes a table" not in result.output
