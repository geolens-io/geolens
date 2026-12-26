# SPDX-License-Identifier: Apache-2.0
"""``geolens apply --wait`` reports the dataset each first import made."""

from __future__ import annotations

from http import HTTPStatus
from types import SimpleNamespace
from uuid import UUID

_INSTANCE = "https://x.example.com/api"
_JOB = "00000000-0000-0000-0000-000000000001"
_DATASET = "00000000-0000-0000-0000-000000000042"


def test_waiting_for_a_first_import_fills_in_its_dataset(monkeypatch):
    from rich.console import Console

    from geolens_cli import manifest_apply, refresh

    monkeypatch.setattr(
        refresh,
        "call_sdk_with_reauth",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=HTTPStatus.OK,
            parsed=SimpleNamespace(
                status="complete", dataset_id=UUID(_DATASET), error_message=None
            ),
        ),
    )
    created = {
        "dataset_key": "roads",
        "action": "create",
        "job_id": _JOB,
        "dataset_id": None,
        "message": "Dataset ingest queued.",
    }
    waited = manifest_apply.wait_for_apply_jobs(
        object(),
        {"results": [created]},
        instance=_INSTANCE,
        credential_kind="bearer",
        credential_provenance=None,
    )
    assert waited["results"][0]["dataset_id"] == _DATASET

    console = Console(record=True, width=250)
    manifest_apply.render_apply_summary(console, "m.yaml", waited)
    table = console.export_text()
    assert _DATASET in table and "queued" not in table
