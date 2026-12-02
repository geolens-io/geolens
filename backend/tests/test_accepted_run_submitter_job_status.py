"""Job status for the account whose held run someone else accepted."""

from __future__ import annotations

import shutil
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from tests.factories import create_dataset, create_user
from tests.test_manifest_accept_publish_key import _accept, _hold

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]


async def _held_for(session, submitter_id: str, *, accepted_before: bool = False):
    """A held replacement of a private dataset ``submitter_id`` owns.

    The fixture's admin applies it, so the dataset, the held job and its run
    are handed to the submitter afterwards. ``accepted_before`` leaves the
    held job as an earlier accept of the submitter's run would: the admin's,
    naming the submitter.
    """
    held = await _hold(session, record=("private", "published"))
    submitter = uuid.UUID(submitter_id)
    record_id = select(Dataset.record_id).where(Dataset.id == held.dataset_id)
    await session.execute(
        update(Record)
        .where(Record.id == record_id.scalar_subquery())
        .values(created_by=submitter)
    )
    await session.execute(
        update(DatasetRefreshRun)
        .where(DatasetRefreshRun.id == held.run_id)
        .values(triggered_by=submitter)
    )
    job = await session.get(IngestJob, held.job_id)
    if accepted_before:
        job.user_metadata = {**job.user_metadata, "held_run_submitter": submitter_id}
    else:
        job.created_by = submitter
    await session.commit()
    return held


async def _entries(client: AsyncClient, headers: dict, ids) -> list[dict]:
    resp = await client.post(
        "/jobs/status/", json={"job_ids": [str(i) for i in ids]}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["jobs"]


async def test_the_submitter_follows_the_job_an_admin_accepted_their_run_with(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """Both the id the submitter's apply answered with and the accepted job's
    id report a status to the submitter, on the batch route and by id."""
    submitter_headers, submitter_id = await create_user(
        client, admin_auth_header, "editor"
    )
    held = await _held_for(test_db_session, submitter_id)

    accepted = await _accept(test_db_session, held, publish_key=False)

    assert accepted.created_by != uuid.UUID(submitter_id)
    original, published = await _entries(
        client, submitter_headers, [held.job_id, accepted.id]
    )
    assert (original["status"], original["error_code"]) == (
        "failed",
        "review_required",
    )
    assert (published["status"], published["dataset_id"]) == (
        "complete",
        str(held.dataset_id),
    )
    by_id = await client.get(f"/jobs/{accepted.id}", headers=submitter_headers)
    assert by_id.status_code == 200, by_id.text
    assert by_id.json()["status"] == "complete"


async def test_a_third_user_cannot_tell_an_accepted_run_from_an_unknown_id(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    _, submitter_id = await create_user(client, admin_auth_header, "editor")
    other_headers, _ = await create_user(client, admin_auth_header, "editor")
    held = await _held_for(test_db_session, submitter_id)
    accepted = await _accept(test_db_session, held, publish_key=False)
    unknown = uuid.uuid4()

    entries = await _entries(client, other_headers, [held.job_id, accepted.id, unknown])

    missing = {k: v for k, v in entries[2].items() if k != "id"}
    assert missing["status"] == "not_found"
    for entry in entries[:2]:
        assert {k: v for k, v in entry.items() if k != "id"} == missing
    answers = [
        await client.get(f"/jobs/{job_id}", headers=other_headers)
        for job_id in (held.job_id, accepted.id, unknown)
    ]
    assert [answer.status_code for answer in answers] == [404, 404, 404]
    assert answers[0].json() == answers[1].json() == answers[2].json()


async def test_the_admin_who_accepted_still_reads_both_jobs(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    _, submitter_id = await create_user(client, admin_auth_header, "editor")
    held = await _held_for(test_db_session, submitter_id)
    accepted = await _accept(test_db_session, held, publish_key=False)

    entries = await _entries(client, admin_auth_header, [held.job_id, accepted.id])

    assert [entry["status"] for entry in entries] == ["failed", "complete"]
    by_id = await client.get(f"/jobs/{accepted.id}", headers=admin_auth_header)
    assert by_id.status_code == 200, by_id.text


async def test_a_run_held_again_after_an_accept_keeps_its_first_submitter(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """The second accept's job is read by the account that submitted the run,
    not only by the admin whose accepted job was held."""
    submitter_headers, submitter_id = await create_user(
        client, admin_auth_header, "editor"
    )
    held = await _held_for(test_db_session, submitter_id, accepted_before=True)

    accepted = await _accept(test_db_session, held, publish_key=False)

    [entry] = await _entries(client, submitter_headers, [accepted.id])
    assert entry["status"] == "complete"


async def test_the_submitters_publish_key_reads_the_accepted_job(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    submitter_headers, submitter_id = await create_user(
        client, admin_auth_header, "editor"
    )
    other_headers, _ = await create_user(client, admin_auth_header, "editor")
    held = await _held_for(test_db_session, submitter_id)
    accepted = await _accept(test_db_session, held, publish_key=False)

    async def _publish_key(headers: dict) -> dict:
        resp = await client.post(
            "/auth/api-keys/",
            json={"name": "connector", "scope": "publish"},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        return {"X-Api-Key": resp.json()["key"]}

    submitter_key = await _publish_key(submitter_headers)
    [entry] = await _entries(client, submitter_key, [accepted.id])
    assert entry["status"] == "complete"
    by_id = await client.get(f"/jobs/{accepted.id}", headers=submitter_key)
    assert by_id.status_code == 200, by_id.text

    other_key = await _publish_key(other_headers)
    [entry] = await _entries(client, other_key, [accepted.id])
    assert entry["status"] == "not_found"
    by_id = await client.get(f"/jobs/{accepted.id}", headers=other_key)
    assert by_id.status_code == 404, by_id.text


async def test_owning_the_dataset_or_another_submitters_run_grants_nothing(
    client: AsyncClient, admin_auth_header, test_db_session
):
    """The claim is the submitted run: an admin's own job on the caller's
    dataset stays hidden, and so does a job accepted from someone else's run."""
    caller_headers, caller_id = await create_user(client, admin_auth_header, "editor")
    _, other_id = await create_user(client, admin_auth_header, "editor")
    me = await client.get("/auth/me/", headers=admin_auth_header)
    admin_id = uuid.UUID(me.json()["id"])
    mine = await create_dataset(test_db_session, created_by=uuid.UUID(caller_id))
    theirs = await create_dataset(test_db_session, created_by=uuid.UUID(other_id))
    on_my_dataset = IngestJob(
        status="complete",
        source_filename="admin.geojson",
        created_by=admin_id,
        dataset_id=mine.id,
        user_metadata={"reupload": True, "dataset_id": str(mine.id)},
    )
    someone_elses_run = IngestJob(
        status="complete",
        source_filename="theirs.geojson",
        created_by=admin_id,
        dataset_id=theirs.id,
        user_metadata={"reupload": True, "held_run_submitter": other_id},
    )
    test_db_session.add_all([on_my_dataset, someone_elses_run])
    await test_db_session.commit()
    ids = [on_my_dataset.id, someone_elses_run.id]

    entries = await _entries(client, caller_headers, ids)

    assert [entry["status"] for entry in entries] == ["not_found", "not_found"]
    for job_id in ids:
        by_id = await client.get(f"/jobs/{job_id}", headers=caller_headers)
        assert by_id.status_code == 404, by_id.text
