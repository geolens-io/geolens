"""A held manifest run's submitter follows and re-applies it once someone else accepts it."""

from __future__ import annotations

import shutil
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app.modules.auth.models import User
from app.modules.catalog.datasets.api.refresh_acceptance import (
    dispatch_upload_acceptance,
)
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import (
    MANIFEST_KEY_NOT_OWNED,
    apply_manifest,
)
from tests.factories import create_user
from tests.test_manifest_accept_publish_key import _accept, _v2_resurveyed
from tests.test_manifest_blocked_reapply import (
    _KEY,
    _held_apply,
    _resurveyed,
)
from tests.test_manifest_reapply_publication import _entry, _http_request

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


async def _held_by(session, request, submitter: uuid.UUID | None):
    """A held run of ``request`` over a dataset ``submitter`` owns, which
    ``submitter`` applied; None leaves both the fixture admin's."""
    held = await _held_apply(session, request)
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


async def _accept_queued(session, held) -> uuid.UUID:
    """Accept the held run as the fixture admin, leaving its job pending."""
    dataset = (
        await session.execute(
            select(Dataset)
            .options(selectinload(Dataset.record))
            .where(Dataset.id == held.dataset_id)
        )
    ).scalar_one()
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
