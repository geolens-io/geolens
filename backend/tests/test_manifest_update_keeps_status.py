"""A version 2 update that names no publication intent keeps the dataset's status.

A desktop client republishing a dataset its owner moved to another status in
GeoLens sends no ``publication``: the replacement keeps that status, in the
dry run, the apply, the worker and an accepted held run, and an unchanged
entry is still skipped. A create still needs an intent, refused with A021
when it has none.
"""

from __future__ import annotations

import shutil

import pytest
from pydantic import ValidationError

import app.core.persistent_config as persistent_config
from app.platform.jobs.models import IngestJob
from app.processing.ingest.manifest_maps import planned_publication
from app.processing.ingest.manifest_schemas import (
    ManifestApplyEntryResult,
    ManifestApplyRequest,
)
from tests.test_manifest_accept_publish_key import _accept
from tests.test_manifest_blocked_reapply import _KEY
from tests.factories import stored_api_key
from tests.test_manifest_dataset_fields import (
    _admin,
    _apply,
    _entry,
    _manifest_dataset,
    _publish_key,
    _queue_update,
    _record,
    _request,
    _run_update,
    _set_record,
    _stage_fixture,
    _uploaded,
)
from tests.test_manifest_held_run_submitter_retry import (
    _accept_queued,
    _held_by,
    _second_admin,
)
from tests.test_manifest_held_run_submitter_retry import _apply as _apply_as
from tests.test_manifest_reapply_publication import _entry as _held_entry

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
    assert job.user_metadata["record_status"] is None
    assert job.user_metadata["manifest_publication_intent"] is None

    job = await _run_update(test_db_session, result, task)

    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, dataset_id) == record


async def test_the_status_kept_is_the_one_the_dataset_has_when_the_job_runs(
    test_db_session, clean_tables
):
    """The job stores a null status, so an edit made while it waits survives."""
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-moved"
    dataset_id = await _manifest_dataset(
        test_db_session, user, key, "internal", "published"
    )

    result, task = await _queue_update(
        test_db_session, user, _without_intent(key, title="Resurveyed")
    )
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
        test_db_session, user, _without_intent(key, title="Resurveyed"), dry_run=True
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
    assert "needs a status" in result.messages[0].message
    assert "publication.intent" in result.messages[0].fix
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


async def test_an_unchanged_entry_without_intent_is_skipped(
    test_db_session, clean_tables
):
    """Leaving out the intent the last run set changes nothing to re-ingest."""
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-unchanged"
    dataset_id = await _manifest_dataset(
        test_db_session, user, key, "internal", "draft"
    )

    result, task = await _queue_update(test_db_session, user, _without_intent(key))

    assert (result.action, result.dataset_id) == ("skip", dataset_id), result
    task.defer_async.assert_not_awaited()
    assert await _record(test_db_session, dataset_id) == ("internal", "draft")


async def test_an_unchanged_entry_with_another_intent_is_not_skipped(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-new-intent"
    await _manifest_dataset(test_db_session, user, key, "internal", "draft")

    result, _ = await _queue_update(
        test_db_session, user, _entry(key, publication={"intent": "internal"})
    )

    assert result.action == "update", result


async def test_a_publish_key_update_without_intent_keeps_a_public_draft(
    client, test_db_session, admin_auth_header, clean_tables
):
    """With the intent "published" a key is refused this update (A020)."""
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-key"
    dataset_id = await _manifest_dataset(test_db_session, user, key, "public", "draft")
    entry = await _uploaded(client, admin_auth_header, key, title="Resurveyed")
    del entry["publication"]

    with _publish_key(test_db_session, await stored_api_key(test_db_session, user)):
        result, task = await _queue_update(test_db_session, user, entry)
    assert result.action == "update", result
    job = await _run_update(test_db_session, result, task)

    assert _codes(result) == [("A022", "info")]
    assert (job.status, job.error_message) == ("complete", None)
    assert await _record(test_db_session, dataset_id) == ("public", "draft")


class _RestrictionOn:
    async def get(self, _db):
        return True

    get_uncached = get


def _held_request(
    *, intent: str | None = None, dry_run: bool = False, **fields
) -> ManifestApplyRequest:
    """The held fixture's resurvey in version 2 with ``fields``, with no
    publication unless it names an ``intent``."""
    entry = {
        **_held_entry(_KEY, title="Resurveyed roads", intent=intent or "draft"),
        **fields,
    }
    if intent is None:
        del entry["publication"]
    return ManifestApplyRequest.model_validate(
        {
            "manifest_version": "2",
            "client": {"id": "geolens-qgis", "version": "0.2.0"},
            "catalog": {"title": "Manifest catalog"},
            "datasets": [entry],
            "dry_run": dry_run,
        }
    )


@_needs_ogr2ogr
@pytest.mark.requires_ogr2ogr
async def test_an_accepted_held_run_without_intent_keeps_the_status(
    test_db_session, clean_tables
):
    held = await _held_by(test_db_session, _held_request(), None, visibility="internal")
    await _set_record(test_db_session, held.dataset_id, "internal", "draft")
    stored = await test_db_session.get(IngestJob, held.job_id)
    assert stored.user_metadata["record_status"] is None

    accepted = await _accept(test_db_session, held, publish_key=False)

    assert (accepted.status, accepted.error_message) == ("complete", None)
    assert accepted.user_metadata["record_status"] is None
    assert await _record(test_db_session, held.dataset_id) == ("internal", "draft")


@_needs_ogr2ogr
@pytest.mark.requires_ogr2ogr
@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry_run"])
async def test_the_submitters_retry_of_an_accepted_run_reports_the_status_kept(
    client, admin_auth_header, test_db_session, clean_tables, dry_run
):
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(
        test_db_session, _held_request(), submitter.id, visibility="internal"
    )
    await _set_record(test_db_session, held.dataset_id, "internal", "draft")
    accepted_id = await _accept_queued(test_db_session, held)

    result = await _apply_as(test_db_session, _held_request(dry_run=dry_run), submitter)

    assert (result.action, result.job_id) == ("skip", accepted_id), result.errors
    assert result.decided_status == "draft"


async def test_a_retry_without_intent_answers_for_its_in_flight_run(
    test_db_session, clean_tables
):
    _stage_fixture()
    user = await _admin(test_db_session)
    key = "keep-status-in-flight"
    await _manifest_dataset(test_db_session, user, key, "internal", "draft")
    first, _ = await _queue_update(
        test_db_session,
        user,
        _entry(key, title="Resurveyed", publication={"intent": "internal"}),
    )
    assert first.action == "update", first

    retry, task = await _queue_update(
        test_db_session, user, _without_intent(key, title="Resurveyed")
    )

    assert (retry.action, retry.job_id) == ("skip", first.job_id), retry
    assert ("A022", "info") not in _codes(retry)
    assert retry.decided_status == "internal"
    task.defer_async.assert_not_awaited()


@_needs_ogr2ogr
@pytest.mark.requires_ogr2ogr
async def test_a_retry_without_intent_answers_for_its_held_run(
    test_db_session, clean_tables
):
    held = await _held_by(
        test_db_session, _held_request(intent="published"), None, visibility="internal"
    )
    await _set_record(test_db_session, held.dataset_id, "internal", "draft")

    result = await _apply_as(test_db_session, _held_request(), held.user)

    assert (result.action, result.job_id) == ("blocked", held.job_id), result
    assert ("A022", "info") not in _codes(result)
    assert result.decided_status == "published"


@_needs_ogr2ogr
@pytest.mark.requires_ogr2ogr
async def test_a_retry_without_intent_answers_for_the_run_that_accepted_its_hold(
    client, admin_auth_header, test_db_session, clean_tables
):
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(
        test_db_session,
        _held_request(intent="published"),
        submitter.id,
        visibility="internal",
    )
    accepted_id = await _accept_queued(test_db_session, held)

    result = await _apply_as(test_db_session, _held_request(), submitter)

    assert (result.action, result.job_id) == ("skip", accepted_id), result.errors
    assert result.decided_status == "published"


@_needs_ogr2ogr
@pytest.mark.requires_ogr2ogr
async def test_a_retry_without_intent_queued_past_its_held_run_keeps_the_status(
    test_db_session, clean_tables, monkeypatch
):
    """Once the restriction on public is turned on, the admin's retry is
    admitted by it where the held run wasn't, so the hold doesn't answer;
    the new job is the entry as sent, and keeps the status the owner set."""
    held = await _held_by(
        test_db_session, _held_request(intent="published", visibility="public"), None
    )
    await _set_record(test_db_session, held.dataset_id, "public", "internal")
    monkeypatch.setattr(
        persistent_config, "RESTRICT_PUBLIC_VISIBILITY", _RestrictionOn()
    )
    entry = (
        _held_request(visibility="public")
        .datasets[0]
        .model_dump(mode="json", exclude_none=True)
    )

    result, _ = await _queue_update(test_db_session, held.user, entry)

    assert result.action == "update", result
    assert result.job_id != held.job_id
    assert _codes(result) == [("A022", "info")]
    assert result.decided_status == "internal"
    job = await test_db_session.get(IngestJob, result.job_id)
    assert job.user_metadata["record_status"] is None


@_needs_ogr2ogr
@pytest.mark.requires_ogr2ogr
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_a_retry_without_intent_with_another_fallback_keeps_the_status(
    test_db_session, clean_tables, dry_run
):
    """A held run with an intent doesn't answer a retry that asks for
    another public fallback; the retry is the entry as sent, and keeps the
    status the owner moved the dataset to."""
    held = await _held_by(
        test_db_session, _held_request(intent="published"), None, visibility="internal"
    )
    await _set_record(test_db_session, held.dataset_id, "internal", "draft")
    entry = _held_request().datasets[0].model_dump(mode="json", exclude_none=True)

    result, _ = await _queue_update(
        test_db_session, held.user, entry, public_fallback="internal", dry_run=dry_run
    )

    assert result.action == "update", result
    assert result.job_id != held.job_id
    assert ("A022", "info") in _codes(result)
    assert result.decided_status == "draft"
    if not dry_run:
        job = await test_db_session.get(IngestJob, result.job_id)
        assert job.user_metadata["record_status"] is None
