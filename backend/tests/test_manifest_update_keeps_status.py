"""A version 2 update that names no publication intent keeps the dataset's status.

A desktop client republishing a dataset its owner moved to another status in
GeoLens sends no ``publication``: the replacement keeps that status, in the
dry run, the apply, the worker and an accepted held run. A create still needs
an intent, refused with A021 when it has none.
"""

from __future__ import annotations

import shutil
import pytest
from pydantic import ValidationError

from app.platform.jobs.models import IngestJob
from app.processing.ingest.manifest_maps import planned_publication
from app.processing.ingest.manifest_schemas import ManifestApplyEntryResult
from tests.test_manifest_accept_publish_key import _accept, _hold, _v2
from tests.test_manifest_dataset_fields import (
    _admin,
    _apply,
    _entry,
    _manifest_dataset,
    _queue_update,
    _record,
    _request,
    _run_update,
    _set_record,
    _stage_fixture,
)

pytestmark = pytest.mark.anyio

_needs_ogr2ogr = pytest.mark.skipif(
    shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"
)


def _without_intent(key: str, **overrides) -> dict:
    entry = _entry(key, **overrides)
    del entry["publication"]
    return entry


def _codes(result) -> list[tuple[str, str]]:
    return [(m.code, m.severity) for m in result.messages or []]


@pytest.mark.parametrize(
    "record",
    [("internal", "internal"), ("public", "published"), ("private", "draft")],
    ids=["internal", "published", "draft"],
)
async def test_an_update_without_intent_keeps_the_status(
    test_db_session, clean_tables, record
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = f"keep-status-{record[1]}"
    dataset_id = await _manifest_dataset(test_db_session, user, key, *record)

    result, task = await _queue_update(
        test_db_session, user, _without_intent(key, title="Resurveyed")
    )

    assert result.action == "update", result
    assert _codes(result) == [("A022", "info")]
    assert repr(record[1]) in result.messages[0].message
    job = await test_db_session.get(IngestJob, result.job_id)
    assert "record_status" not in job.user_metadata
    assert "manifest_publication_intent" not in job.user_metadata

    job = await _run_update(test_db_session, result, task)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, dataset_id) == record


async def test_the_status_kept_is_the_one_the_dataset_has_when_the_job_runs(
    test_db_session, clean_tables
):
    """The job stores no status, so an edit made while it waits survives."""
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-moved"
    dataset_id = await _manifest_dataset(
        test_db_session, user, key, "internal", "published"
    )

    result, task = await _queue_update(test_db_session, user, _without_intent(key))
    await _set_record(test_db_session, dataset_id, "internal", "internal")
    job = await _run_update(test_db_session, result, task)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, dataset_id) == ("internal", "internal")


async def test_a_dry_run_update_without_intent_reports_the_status_kept(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-dry"
    dataset_id = await _manifest_dataset(
        test_db_session, user, key, "internal", "internal"
    )

    result, task = await _queue_update(
        test_db_session, user, _without_intent(key), dry_run=True
    )

    assert (result.action, result.dataset_id) == ("update", dataset_id)
    assert _codes(result) == [("A022", "info")]
    assert result.decided_status == "internal"
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("internal", "internal")


async def test_an_update_with_intent_still_sets_the_status(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-intent"
    dataset_id = await _manifest_dataset(
        test_db_session, user, key, "internal", "internal"
    )

    result, task = await _queue_update(
        test_db_session, user, _entry(key, title="Resurveyed")
    )

    assert result.action == "update", result
    assert ("A022", "info") not in _codes(result)
    job = await test_db_session.get(IngestJob, result.job_id)
    assert job.user_metadata["record_status"] == "published"
    job = await _run_update(test_db_session, result, task)
    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, dataset_id) == ("internal", "published")


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_a_create_without_intent_is_refused_with_a021(
    test_db_session, clean_tables, dry_run
):
    _stage_fixture()
    user = await _admin(test_db_session)

    response, queue = await _apply(
        test_db_session,
        user,
        _request(_without_intent("keep-status-new"), dry_run=dry_run),
    )

    result = response.results[0]
    assert (result.action, result.job_id, result.dataset_id) == ("error", None, None)
    assert _codes(result) == [("A021", "error")]
    assert "publication.intent" in result.messages[0].message
    queue.assert_not_awaited()
    assert not response.accepted


def test_version_1_still_requires_publication():
    with pytest.raises(ValidationError, match="requires publication"):
        _request(_without_intent("keep-status-v1"), version="1")


def test_a_map_in_the_same_dry_run_sees_the_status_the_entry_kept():
    dataset = _request(_without_intent("keep-status-map")).datasets[0]
    result = ManifestApplyEntryResult(
        dataset_key=dataset.key, action="update", message="Would be updated."
    )
    result.decide("public", None, False, record_status="draft")

    planned = planned_publication(dataset, result)

    assert (planned.visibility, planned.record_status) == ("public", "draft")


@_needs_ogr2ogr
@pytest.mark.requires_ogr2ogr
async def test_an_accepted_held_run_without_intent_keeps_the_status(
    test_db_session, clean_tables
):
    held = await _hold(test_db_session, record=("internal", "internal"), **_v2())
    job = await test_db_session.get(IngestJob, held.job_id)
    job.user_metadata = {
        k: v
        for k, v in job.user_metadata.items()
        if k not in ("record_status", "manifest_publication_intent", "visibility")
    }
    await test_db_session.commit()

    accepted = await _accept(test_db_session, held, publish_key=False)

    assert (accepted.status, accepted.error_message) == ("complete", None)
    assert "record_status" not in accepted.user_metadata
    assert await _record(test_db_session, held.dataset_id) == ("internal", "internal")
