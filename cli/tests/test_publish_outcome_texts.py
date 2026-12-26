# SPDX-License-Identifier: Apache-2.0
"""What publish and status say about a queued, failed or finished import."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from http import HTTPStatus
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from rich.text import Text

from geolens_cli.main import app
from tests.test_publish_unit import (  # noqa: F401 -- fixtures
    _ok_commit,
    _ok_job_status,
    _ok_preview,
    _ok_upload,
    _seed_login,
    patch_sdk_for_publish,
    sample_geojson,
)

_INSTANCE = "https://x.example.com/api"
_JOB = "00000000-0000-0000-0000-000000000001"
_DATASET = "00000000-0000-0000-0000-000000000042"
_DATASET_READ = (
    "geolens.api.datasets.get_single_dataset_datasets_dataset_id_get.sync_detailed"
)
_JOB_READ = "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed"


@pytest.fixture
def invoke(runner, tmp_xdg_home, mock_keyring, monkeypatch):
    _seed_login(_INSTANCE, mock_keyring)
    return lambda *args: runner.invoke(app, list(args))


@pytest.fixture
def publish(invoke, patch_sdk_for_publish, sample_geojson):  # noqa: F811
    def run(job, *args: str):
        patch_sdk_for_publish(
            upload=_ok_upload(),
            preview=_ok_preview(),
            commit=_ok_commit(),
            job_status=job,
        )
        return invoke(*args, "publish", str(sample_geojson))

    return run


def _failed(reason: str | None):
    job = _ok_job_status(None, status="failed")
    job.parsed.error_message = reason
    return job


def _reads(monkeypatch, target: str, parsed) -> None:
    monkeypatch.setattr(
        target, lambda **_kw: SimpleNamespace(status_code=HTTPStatus.OK, parsed=parsed)
    )


def test_a_failed_publish_shows_the_jobs_own_reason(publish):
    reason = "The text in this file isn't UTF-8, so nothing was imported."
    human = publish(_failed(reason))
    assert human.exit_code == 1
    assert f"Publish job {_JOB} failed: {reason}" in human.output

    machine = publish(_failed(reason), "--json")
    assert reason in json.loads(machine.stdout)["error_message"]


def test_a_failed_publish_without_a_reason_says_where_to_look(publish):
    assert f"geolens status --job {_JOB}" in publish(_failed(None)).output


@pytest.mark.parametrize(
    ("visibility", "who"),
    [("private", "only you and administrators"), ("public", "anyone")],
)
def test_a_publish_says_who_can_see_the_dataset(publish, monkeypatch, visibility, who):
    _reads(monkeypatch, _DATASET_READ, SimpleNamespace(visibility=visibility))
    human = publish(_ok_job_status(_DATASET))
    assert human.exit_code == 0, human.output
    assert f"Published: https://x.example.com/datasets/{_DATASET}" in human.output
    assert f"Visibility: {visibility} ({who} can see it)" in human.output

    machine = json.loads(publish(_ok_job_status(_DATASET), "--json").stdout)
    assert machine["visibility"] == visibility


def test_an_unreadable_visibility_does_not_fail_the_publish(publish, monkeypatch):
    def fail(**_kw):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(_DATASET_READ, fail)
    result = publish(_ok_job_status(_DATASET))
    assert result.exit_code == 0, result.output
    assert "Published:" in result.output and "Visibility" not in result.output


def _job(**fields):
    return SimpleNamespace(
        **{
            "id": UUID(_JOB),
            "status": "pending",
            "dataset_id": None,
            "error_message": None,
            **fields,
        }
    )


@pytest.mark.parametrize(
    ("job", "shown"),
    [
        (_job(), "pending"),
        (_job(status="failed", error_message="No layer."), "No layer."),
        (_job(status="complete", dataset_id=UUID(_DATASET)), _DATASET),
    ],
)
def test_status_follows_a_job(invoke, monkeypatch, job, shown):
    _reads(monkeypatch, _JOB_READ, job)
    human = invoke("status", "--job", _JOB)
    assert human.exit_code == 0, human.output
    assert shown in re.sub(r"[\s│]+", "", human.output) or shown in human.output

    payload = json.loads(invoke("--json", "status", "--job", _JOB).stdout)
    assert payload["status"] == job.status
    assert payload["error_message"] == job.error_message
    page = f"https://x.example.com/datasets/{_DATASET}" if job.dataset_id else None
    assert payload["dataset_url"] == page


@pytest.mark.parametrize(
    "args", [(), (_DATASET, "--job", _JOB), ("--job", "nope"), ("nope",)]
)
def test_status_takes_one_valid_id(invoke, args):
    assert invoke("status", *args).exit_code == 2


@pytest.mark.parametrize(
    ("args", "refusal"),
    [
        (("",), ("Dataset id must be a UUID", "dataset_id")),
        (("--job", ""), ("Job id must be a UUID", "--job")),
    ],
)
def test_an_empty_status_id_is_refused_by_its_name(invoke, args, refusal):
    refused = invoke("status", *args)
    assert refused.exit_code == 2, refused.output
    shown = re.sub(r"[\s│]+", " ", Text.from_ansi(refused.output).plain)
    assert all(part in shown for part in refusal)


def test_status_json_writes_times_in_iso_form():
    from geolens_cli.refresh import dataset_status_payload

    moment = datetime(2026, 12, 25, 9, 30, tzinfo=timezone.utc)
    dataset = SimpleNamespace(id=UUID(_DATASET), title="T", last_refreshed_at=moment)
    payload = dataset_status_payload(dataset)
    assert payload["last_refreshed_at"] == "2026-12-25T09:30:00+00:00"


def test_the_publish_help_reads_well(invoke):
    help_text = invoke("publish", "--help").output
    for word in ("ROADMAP", "MVP", "SC#", "``"):
        assert word not in help_text
