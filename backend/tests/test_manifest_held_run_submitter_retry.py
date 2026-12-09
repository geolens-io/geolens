"""A held manifest run's submitter follows and re-applies it once someone else accepts it."""

from __future__ import annotations

import shutil
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app.modules.auth.models import User
from app.modules.catalog.datasets.api.refresh_acceptance import (
    dispatch_upload_acceptance,
)
from app.core.config import settings
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.refresh.service import create_pending_run
from app.platform.request_credential import (
    _SESSION_KEY,
    ApiKeyCredential,
    record_api_key,
)
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import (
    MANIFEST_KEY_NOT_OWNED,
    apply_manifest,
)
from tests.factories import create_dataset, create_user
from tests.test_manifest_accept_publish_key import _accept, _v2_resurveyed
from tests.test_manifest_blocked_reapply import (
    _KEY,
    _held_apply,
    _resurveyed,
)
from tests.test_manifest_reapply_publication import _entry, _http_request
from tests.test_manifest_maps_dry_run import _layer, _map

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]


def _request(version: str, *, dry_run: bool = False, **extra) -> ManifestApplyRequest:
    request = _resurveyed() if version == "1" else _v2_resurveyed(**extra)
    return request.model_copy(update={"dry_run": dry_run})


async def _user(session, user_id: uuid.UUID) -> User:
    return (await session.execute(select(User).where(User.id == user_id))).scalar_one()


async def _held_by(
    session, request, submitter: uuid.UUID | None, *, visibility: str = "public"
):
    """A held run of ``request`` over a dataset at ``visibility`` that
    ``submitter`` owns and applied; None leaves both the fixture admin's."""
    held = await _held_apply(session, request, visibility=visibility)
    job = await session.get(IngestJob, held.job_id)
    job.user_metadata = {
        k: v for k, v in job.user_metadata.items() if k != "admitted_raw_source"
    }
    if submitter is not None:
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
        job.created_by = submitter
    await session.commit()
    return held


async def _accept_queued(session, held, *, publish_key: bool = False) -> uuid.UUID:
    """Accept the held run as the fixture admin, or a publish key of theirs,
    leaving its job pending."""
    dataset = (
        await session.execute(
            select(Dataset)
            .options(selectinload(Dataset.record))
            .where(Dataset.id == held.dataset_id)
        )
    ).scalar_one()
    if publish_key:
        record_api_key(
            session, ApiKeyCredential(id=uuid.uuid4(), scope="publish", dataset_id=None)
        )
    try:
        with patch(
            "app.modules.catalog.datasets.api.refresh_acceptance.defer_async_with_tenant",
            new=AsyncMock(),
        ):
            accepted = await dispatch_upload_acceptance(
                session,
                dataset=dataset,
                dataset_id=held.dataset_id,
                user=held.user,
                run_id=held.run_id,
                token=None,
            )
    finally:
        session.info.pop(_SESSION_KEY, None)
    return accepted.job_id


async def _apply(session, request, user):
    response = await apply_manifest(session, request, user, _http_request())
    [result] = response.results
    return result


async def _second_admin(session, client, admin_auth_header) -> User:
    _, user_id = await create_user(client, admin_auth_header, "admin")
    return await _user(session, uuid.UUID(user_id))


async def test_the_held_job_names_the_job_that_accepted_it(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """By id and on the batch route, for the submitter and for an admin."""
    headers, submitter_id = await create_user(client, admin_auth_header, "editor")
    held = await _held_by(test_db_session, _request("1"), uuid.UUID(submitter_id))

    before = await client.get(f"/jobs/{held.job_id}", headers=headers)
    assert before.status_code == 200, before.text
    assert before.json()["accepted_by_job_id"] is None

    accepted_id = await _accept_queued(test_db_session, held)

    for reader in (headers, admin_auth_header):
        by_id = await client.get(f"/jobs/{held.job_id}", headers=reader)
        assert by_id.status_code == 200, by_id.text
        assert by_id.json()["accepted_by_job_id"] == str(accepted_id)
        batch = await client.post(
            "/jobs/status/",
            json={"job_ids": [str(held.job_id), str(accepted_id)]},
            headers=reader,
        )
        assert batch.status_code == 200, batch.text
        original, accepted = batch.json()["jobs"]
        assert original["accepted_by_job_id"] == str(accepted_id)
        assert accepted["accepted_by_job_id"] is None


@pytest.mark.parametrize("version", ["1", "2"])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_the_submitters_unchanged_retry_answers_for_the_accepted_job(
    client: AsyncClient,
    admin_auth_header,
    test_db_session,
    clean_tables,
    version,
    dry_run,
):
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request(version), submitter.id)
    accepted_id = await _accept_queued(test_db_session, held)

    result = await _apply(
        test_db_session, _request(version, dry_run=dry_run), submitter
    )

    assert (result.action, result.job_id, result.dataset_id) == (
        "skip",
        accepted_id,
        held.dataset_id,
    ), result.errors
    if version == "2":
        assert result.job_pending is True
        assert result.visibility == "public"
    jobs = await test_db_session.scalar(
        select(IngestJob.id)
        .where(IngestJob.user_metadata["manifest_key"].astext == _KEY)
        .order_by(IngestJob.created_at.desc())
        .limit(1)
    )
    assert jobs == accepted_id


def _differing(version: str, change: str) -> ManifestApplyRequest:
    if change == "entry":
        request = _request(version)
        entry = request.datasets[0].model_copy(update={"title": "Other roads"})
        return request.model_copy(update={"datasets": [entry]})
    if change == "fallback":
        return _request(version, public_fallback="internal")
    # The held version 1 entry, unchanged, sent as version 2.
    return ManifestApplyRequest.model_validate(
        {
            "manifest_version": "2",
            "client": {"id": "geolens-qgis", "version": "0.2.0"},
            "catalog": {"title": "Manifest catalog"},
            "datasets": [_entry(_KEY, title="Resurveyed roads", intent="published")],
        }
    )


@pytest.mark.parametrize(
    ("version", "change"),
    [("1", "entry"), ("2", "entry"), ("2", "fallback"), ("1", "version")],
)
async def test_a_retry_that_differs_from_the_held_run_stays_refused(
    client: AsyncClient,
    admin_auth_header,
    test_db_session,
    clean_tables,
    version,
    change,
):
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request(version), submitter.id)
    await _accept_queued(test_db_session, held)

    result = await _apply(test_db_session, _differing(version, change), submitter)

    assert (result.action, result.errors) == ("error", [MANIFEST_KEY_NOT_OWNED])


@pytest.mark.parametrize("version", ["1", "2"])
async def test_an_account_that_neither_queued_nor_submitted_it_is_refused(
    client: AsyncClient,
    admin_auth_header,
    test_db_session,
    clean_tables,
    version,
):
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    other = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request(version), submitter.id)
    await _accept_queued(test_db_session, held)

    result = await _apply(test_db_session, _request(version), other)

    assert (result.action, result.errors) == ("error", [MANIFEST_KEY_NOT_OWNED])


@pytest.mark.parametrize("version", ["1", "2"])
async def test_the_datasets_current_owner_who_did_not_submit_it_is_refused(
    client: AsyncClient,
    admin_auth_header,
    test_db_session,
    clean_tables,
    version,
):
    """Owning the dataset is not enough: only the held run's submitter is
    answered for the job that accepted it."""
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    owner = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request(version), submitter.id)
    await _accept_queued(test_db_session, held)
    await _transfer(test_db_session, held.dataset_id, owner.id)

    result = await _apply(test_db_session, _request(version), owner)

    assert (result.action, result.errors) == ("error", [MANIFEST_KEY_NOT_OWNED])


async def test_another_accounts_v1_retry_once_the_dataset_is_gone_is_refused(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """With no dataset left to check ownership of, the submitter check alone
    keeps another account from being answered for the accepted job."""
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    other = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request("1"), submitter.id)
    accepted_id = await _accept_queued(test_db_session, held)
    await test_db_session.execute(
        update(IngestJob).where(IngestJob.id == accepted_id).values(dataset_id=None)
    )
    await test_db_session.commit()

    result = await _apply(test_db_session, _request("1"), other)

    assert (result.action, result.errors) == ("error", [MANIFEST_KEY_NOT_OWNED])
    assert result.job_id is None


async def test_the_accepters_own_retry_of_their_own_run_still_answers_for_its_job(
    test_db_session, clean_tables
):
    held = await _held_by(test_db_session, _request("2"), None)
    accepted_id = await _accept_queued(test_db_session, held)

    result = await _apply(test_db_session, _request("2"), held.user)

    assert (result.action, result.job_id, result.job_pending) == (
        "skip",
        accepted_id,
        True,
    ), result.errors


async def test_once_the_accepted_job_completes_the_retry_is_the_usual_skip(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request("2"), submitter.id)
    accepted = await _accept(test_db_session, held, publish_key=False)
    assert accepted.status == "complete", accepted.error_message

    result = await _apply(test_db_session, _request("2"), submitter)

    assert (result.action, result.job_id, result.job_pending) == (
        "skip",
        accepted.id,
        False,
    ), result.errors


async def test_the_retry_reports_the_level_the_accept_narrowed_it_to(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """A publish key can't make anything public, so its accept publishes the
    held public entry over a public dataset as internal; the retry answers
    with internal, not the held level or the stored one."""
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    request = _request("2", public_fallback="internal")
    held = await _held_by(test_db_session, request, submitter.id)
    accepted_id = await _accept_queued(test_db_session, held, publish_key=True)
    stored = await test_db_session.scalar(
        select(IngestJob.user_metadata["visibility"].astext).where(
            IngestJob.id == accepted_id
        )
    )
    assert stored == "internal"

    for dry_run in (True, False):
        result = await _apply(
            test_db_session, request.model_copy(update={"dry_run": dry_run}), submitter
        )
        assert (result.action, result.job_id, result.job_pending) == (
            "skip",
            accepted_id,
            True,
        ), result.errors
        assert result.visibility == "internal"


async def test_the_retry_answers_after_the_held_job_is_purged(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables, monkeypatch
):
    """The retention sweep may delete the held job while its accept is still
    queued; the retry is matched on what the accepted job carries."""
    import app.core.db as db_module
    from app.platform.jobs.sweep import fail_stale_jobs

    monkeypatch.setattr(settings, "ingest_jobs_retention_days", 30)
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request("2"), submitter.id)
    accepted_id = await _accept_queued(test_db_session, held)
    old = datetime.now(timezone.utc) - timedelta(days=31)
    await test_db_session.execute(
        update(IngestJob)
        .where(IngestJob.id == held.job_id)
        .values(created_at=old, completed_at=old)
    )
    await test_db_session.commit()
    async with db_module.async_session() as other:
        await fail_stale_jobs(other)
    test_db_session.expunge_all()
    assert await test_db_session.get(IngestJob, held.job_id) is None

    result = await _apply(test_db_session, _request("2"), submitter)

    assert (result.action, result.job_id, result.job_pending) == (
        "skip",
        accepted_id,
        True,
    ), result.errors


@pytest.mark.parametrize("version", ["1", "2"])
async def test_a_retry_once_the_replaced_dataset_is_gone(
    client: AsyncClient,
    admin_auth_header,
    test_db_session,
    clean_tables,
    version,
):
    """Deleting the dataset clears the accepted job's dataset_id. The entry
    is refused as the job's creator is, naming the job; version 1 without a
    code."""
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request(version), submitter.id)
    accepted_id = await _accept_queued(test_db_session, held)
    await test_db_session.execute(
        update(IngestJob).where(IngestJob.id == accepted_id).values(dataset_id=None)
    )
    await test_db_session.commit()

    result = await _apply(test_db_session, _request(version), submitter)

    assert (result.action, result.job_id) == ("error", accepted_id)
    assert "has since been deleted" in result.errors[0]
    codes = [message.code for message in result.messages or ()]
    assert codes == ([] if version == "1" else ["A099"])


async def _job(session, *, created_by, dataset_id, at, **values) -> IngestJob:
    job = IngestJob(
        source_filename="roads.geojson",
        created_by=uuid.UUID(str(created_by)),
        dataset_id=dataset_id,
        created_at=at,
        **values,
    )
    session.add(job)
    await session.flush()
    return job


_AT = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


async def test_the_pointer_names_the_newest_accept_of_the_held_job(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """An accept whose job failed gives the acceptance back; the job a later
    accept queued is the one named."""
    headers, submitter_id = await create_user(client, admin_auth_header, "editor")
    me = await client.get("/auth/me/", headers=admin_auth_header)
    admin_id = me.json()["id"]
    dataset = await create_dataset(test_db_session, created_by=uuid.UUID(submitter_id))
    held = await _job(
        test_db_session,
        created_by=submitter_id,
        dataset_id=dataset.id,
        at=_AT,
        status="failed",
        error_code="review_required",
    )
    accepted = {
        "reupload": True,
        "accepted_from_job_id": str(held.id),
        "held_run_submitter": submitter_id,
    }
    await _job(
        test_db_session,
        created_by=admin_id,
        dataset_id=dataset.id,
        at=_AT + timedelta(hours=1),
        status="failed",
        user_metadata=accepted,
    )
    newest = await _job(
        test_db_session,
        created_by=admin_id,
        dataset_id=dataset.id,
        at=_AT + timedelta(hours=2),
        status="pending",
        user_metadata=accepted,
    )
    await test_db_session.commit()

    by_id = await client.get(f"/jobs/{held.id}", headers=headers)

    assert by_id.status_code == 200, by_id.text
    assert by_id.json()["accepted_by_job_id"] == str(newest.id)


async def test_the_pointer_is_left_out_for_a_reader_who_cannot_poll_the_accept(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """A run accepted, held again and accepted by someone else: the first
    accepter, signed in or with a publish key, reads the job they queued,
    which was held, but not the job the second accept queued, so its id isn't
    shown to them. The submitter reads both and sees it."""
    first_headers, first_id = await create_user(client, admin_auth_header, "editor")
    submitter_headers, submitter_id = await create_user(
        client, admin_auth_header, "editor"
    )
    me = await client.get("/auth/me/", headers=admin_auth_header)
    admin_id = me.json()["id"]
    dataset = await create_dataset(test_db_session, created_by=uuid.UUID(submitter_id))
    held_again = await _job(
        test_db_session,
        created_by=first_id,
        dataset_id=dataset.id,
        at=_AT,
        status="failed",
        error_code="review_required",
        user_metadata={"reupload": True, "held_run_submitter": submitter_id},
    )
    second = await _job(
        test_db_session,
        created_by=admin_id,
        dataset_id=dataset.id,
        at=_AT + timedelta(hours=1),
        status="pending",
        user_metadata={
            "reupload": True,
            "accepted_from_job_id": str(held_again.id),
            "held_run_submitter": submitter_id,
        },
    )
    await test_db_session.commit()

    async def _pointer(headers: dict) -> tuple[object, object]:
        by_id = await client.get(f"/jobs/{held_again.id}", headers=headers)
        assert by_id.status_code == 200, by_id.text
        batch = await client.post(
            "/jobs/status/", json={"job_ids": [str(held_again.id)]}, headers=headers
        )
        assert batch.status_code == 200, batch.text
        return (
            by_id.json()["accepted_by_job_id"],
            batch.json()["jobs"][0]["accepted_by_job_id"],
        )

    assert (
        await client.get(f"/jobs/{second.id}", headers=first_headers)
    ).status_code == 404
    assert await _pointer(first_headers) == (None, None)
    key = await client.post(
        "/auth/api-keys/",
        json={"name": "connector", "scope": "publish"},
        headers=first_headers,
    )
    assert key.status_code == 201, key.text
    assert await _pointer({"X-Api-Key": key.json()["key"]}) == (None, None)
    assert await _pointer(submitter_headers) == (str(second.id), str(second.id))


async def _transfer(session, dataset_id: uuid.UUID, owner: uuid.UUID) -> None:
    record_id = select(Dataset.record_id).where(Dataset.id == dataset_id)
    await session.execute(
        update(Record)
        .where(Record.id == record_id.scalar_subquery())
        .values(created_by=owner)
    )
    await session.commit()


@pytest.mark.parametrize("version", ["1", "2"])
async def test_a_submitter_who_no_longer_owns_the_dataset_is_refused(
    client: AsyncClient,
    admin_auth_header,
    test_db_session,
    clean_tables,
    version,
):
    """The retry is not asked for publish permissions again, but its caller
    must still own the dataset, as the job's creator must."""
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    new_owner = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request(version), submitter.id)
    await _accept_queued(test_db_session, held)
    await _transfer(test_db_session, held.dataset_id, new_owner.id)

    result = await _apply(test_db_session, _request(version), submitter)

    assert (result.action, result.errors) == ("error", [MANIFEST_KEY_NOT_OWNED])


async def test_a_dry_run_map_waits_on_a_dataset_the_submitter_no_longer_owns(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    """The refused entry supplies no dataset, so a layer on its key answers
    A052 instead of being checked as one this request publishes."""
    submitter = await _second_admin(test_db_session, client, admin_auth_header)
    new_owner = await _second_admin(test_db_session, client, admin_auth_header)
    held = await _held_by(test_db_session, _request("2"), submitter.id)
    await _accept_queued(test_db_session, held)
    await _transfer(test_db_session, held.dataset_id, new_owner.id)
    request = _request(
        "2", dry_run=True, maps=[_map("held-roads", _layer("roads", dataset_key=_KEY))]
    )

    response = await apply_manifest(
        test_db_session, request, submitter, _http_request()
    )

    [entry] = response.results
    assert entry.action == "error", entry
    [checked] = response.maps
    assert ("A052", "roads") in [(m.code, m.layer) for m in checked.messages]


async def test_accepting_a_held_run_while_another_run_holds_the_dataset(
    client: AsyncClient, admin_auth_header, test_db_session, clean_tables
):
    held = await _held_by(test_db_session, _request("1"), None)
    other = IngestJob(
        dataset_id=held.dataset_id,
        status="pending",
        source_filename="other.gpkg",
        created_by=held.user.id,
        user_metadata={"reupload": True, "dataset_id": str(held.dataset_id)},
    )
    test_db_session.add(other)
    await test_db_session.flush()
    await create_pending_run(
        test_db_session,
        dataset_id=held.dataset_id,
        origin_kind="upload",
        trigger="manual",
        triggered_by=held.user.id,
        ingest_job_id=other.id,
        feature_count_before=None,
    )
    await test_db_session.commit()

    with pytest.raises(HTTPException) as refused:
        await _accept_queued(test_db_session, held)

    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "dataset_busy"
    assert refused.value.detail["message"].startswith(
        "A refresh, replacement or restore is running"
    )
