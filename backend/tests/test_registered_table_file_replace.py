"""Neither a file nor a service can replace a registered table's data; the operator's table keeps its name and rows."""

from __future__ import annotations

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select, text, update

import app.core.db as db_module
from app.core.config import settings
from app.core.upload_errors import REGISTERED_TABLE_REUPLOAD_MESSAGE
from app.modules.catalog.datasets.api import router_refresh, router_reupload
from app.modules.catalog.datasets.api.refresh_acceptance import (
    dispatch_upload_acceptance,
)
from app.modules.catalog.datasets.domain.models import Dataset
from app.platform.dataset_origin import KEEP, SourceBinding, restamp
from app.platform.extensions.defaults_catalog_port import DefaultCatalogPort
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.processing.ingest.schemas import RegisterRequest
from app.processing.ingest.service import register_existing_table
from app.processing.ingest.tasks import reupload_file, reupload_service
from app.processing.ingest import tasks_reupload
from tests.factories import get_user_id

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]

_CODE = "registered_table_reupload_unsupported"


async def _registered(session, *, managed: bool = False) -> tuple[Dataset, str]:
    """A dataset registered over an operator's point table holding two rows."""
    table = f"operator_{uuid.uuid4().hex[:10]}"
    await session.execute(
        text(
            f'CREATE TABLE data."{table}" '
            "(gid serial PRIMARY KEY, note text, geom geometry(Point, 4326))"
        )
    )
    await session.execute(
        text(
            f'INSERT INTO data."{table}" (note, geom) '
            "SELECT g::text, ST_SetSRID(ST_MakePoint(g, g), 4326) "
            "FROM generate_series(1, 2) g"
        )
    )
    await session.commit()
    admin_id = await get_user_id(session, "admin")
    dataset = await register_existing_table(
        session,
        RegisterRequest(table_name=table, title=table),
        SimpleNamespace(id=admin_id),
        managed=managed,
    )
    await session.commit()
    return dataset, table


async def _restored_before_the_fix(session) -> tuple[Dataset, str]:
    """A registered table put back by a restore that left the file's binding.

    The live version's row keeps the registration's NULL format, as such a
    restore wrote it.
    """
    dataset, table = await _registered(session)
    await session.execute(
        text(
            "INSERT INTO catalog.dataset_versions "
            "(dataset_id, version_number, source_format) VALUES (:id, :n, NULL)"
        ),
        {"id": dataset.id, "n": dataset.current_version},
    )
    await session.execute(
        update(Dataset)
        .where(Dataset.id == dataset.id)
        .values(source_format="geojson", origin_ref={"kind": "upload"})
    )
    await session.commit()
    await session.refresh(dataset)
    return dataset, table


async def _unmanage(dataset_id: uuid.UUID, table: str) -> None:
    """Rebind the dataset to the operator's table from another transaction, as a restore would."""
    async with db_module.async_session() as other:
        await other.execute(text("SET LOCAL lock_timeout = '5s'"))
        await other.execute(
            update(Dataset)
            .where(Dataset.id == dataset_id)
            .values(origin_ref={"kind": "postgis", "table_name": f"data.{table}"})
        )
        await other.commit()


async def _notes(session, table: str) -> list[str]:
    """The operator's rows, read from the name the operator chose."""
    await session.rollback()
    return list(
        (
            await session.execute(text(f'SELECT note FROM data."{table}" ORDER BY gid'))
        ).scalars()
    )


async def _kept_versions(session, dataset_id: uuid.UUID) -> list[str]:
    return list(
        (
            await session.execute(
                text(
                    "SELECT relname FROM pg_class WHERE relname LIKE :pattern "
                    "AND relkind IN ('r', 'p')"
                ),
                {"pattern": f"%_previous_%{dataset_id.hex}"},
            )
        ).scalars()
    )


def _geojson(path: Path) -> Path:
    features = [
        {
            "type": "Feature",
            "properties": {"note": f"upload {i}"},
            "geometry": {"type": "Point", "coordinates": [i, i]},
        }
        for i in range(3)
    ]
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    return path


async def _file_job(session, dataset: Dataset, path: Path) -> uuid.UUID:
    """A pending file re-upload job, as the upload door leaves one."""
    job = IngestJob(
        dataset_id=dataset.id,
        status="pending",
        attempt_id=uuid.uuid4(),
        source_filename=path.name,
        file_path=str(path),
        created_by=await get_user_id(session, "admin"),
        user_metadata={
            "reupload": True,
            "dataset_id": str(dataset.id),
            "start_data_revision": dataset.data_revision,
        },
    )
    session.add(job)
    await session.commit()
    return job.id


@pytest.fixture
def worker(tmp_path):
    """The queued re-upload task, captured rather than sent, and what it needs."""
    task = MagicMock()
    task.defer_async = AsyncMock(return_value=None)
    task.configure.return_value = task
    storage = MagicMock()
    storage.delete = AsyncMock()
    storage.put = AsyncMock()
    storage.exists = AsyncMock(return_value=True)
    with (
        patch.object(DefaultCatalogPort, "reupload_file_task", return_value=task),
        patch.object(settings, "upload_staging_dir", str(tmp_path)),
        patch("app.processing.ingest.metadata.grant_reader_access", new=AsyncMock()),
        patch("app.processing.ingest.tasks_staging.get_storage", lambda: storage),
        patch("app.platform.storage.get_storage", lambda: storage),
    ):
        yield task


async def _commit(client, headers, dataset, job_id, body=None):
    return await client.post(
        f"/datasets/{dataset.id}/reupload/{job_id}/commit",
        headers=headers,
        json=body or {},
    )


async def _preview_and_commit(client, headers, dataset, job_id) -> None:
    """Preview the staged file, then commit it with what the preview showed."""
    previewed = await client.post(
        f"/datasets/{dataset.id}/reupload/{job_id}/preview", headers=headers, json={}
    )
    assert previewed.status_code == 200, previewed.text
    fingerprint = previewed.json()["review_fingerprint"]
    committed = await _commit(
        client,
        headers,
        dataset,
        job_id,
        {"review_fingerprint": fingerprint} if fingerprint else None,
    )
    assert committed.status_code == 202, committed.text


def _assert_refused(response) -> None:
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == _CODE
    assert detail["message"] == REGISTERED_TABLE_REUPLOAD_MESSAGE


async def test_the_upload_door_refuses_before_anything_is_staged(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tmp_path
):
    """The multipart door answers 409 with the code and creates no job."""
    dataset, table = await _registered(test_db_session)
    upload = _geojson(tmp_path / "replacement.geojson")

    response = await client.post(
        f"/datasets/{dataset.id}/reupload",
        headers=admin_auth_header,
        files={"file": (upload.name, upload.read_bytes(), "application/geo+json")},
    )

    _assert_refused(response)
    jobs = await test_db_session.scalar(
        select(IngestJob.id).where(IngestJob.dataset_id == dataset.id)
    )
    assert jobs is None
    assert await _notes(test_db_session, table) == ["1", "2"]


async def test_a_restore_made_before_the_fix_is_refused_at_the_door(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tmp_path
):
    """An upload binding over the operator's restored table is refused too."""
    dataset, table = await _restored_before_the_fix(test_db_session)
    upload = _geojson(tmp_path / "replacement.geojson")

    response = await client.post(
        f"/datasets/{dataset.id}/reupload",
        headers=admin_auth_header,
        files={"file": (upload.name, upload.read_bytes(), "application/geo+json")},
    )

    _assert_refused(response)
    assert await _notes(test_db_session, table) == ["1", "2"]


async def test_the_presigned_doors_refuse(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """Requesting and completing a presigned replacement are refused alike."""
    dataset, table = await _registered(test_db_session)

    with patch.object(settings, "storage_provider", "s3"):
        requested = await client.post(
            f"/datasets/{dataset.id}/reupload/presigned",
            headers=admin_auth_header,
            json={"filename": "replacement.geojson", "file_size": 10},
        )
    completed = await client.post(
        f"/datasets/{dataset.id}/reupload/presigned/{uuid.uuid4()}/complete",
        headers=admin_auth_header,
        json={},
    )

    _assert_refused(requested)
    _assert_refused(completed)
    assert await _notes(test_db_session, table) == ["1", "2"]


async def test_a_staged_file_job_is_refused_at_preview_and_commit(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tmp_path, worker
):
    """A file staged before the doors refused can be neither previewed nor queued."""
    dataset, table = await _registered(test_db_session)
    job_id = await _file_job(
        test_db_session, dataset, _geojson(tmp_path / "replacement.geojson")
    )

    previewed = await client.post(
        f"/datasets/{dataset.id}/reupload/{job_id}/preview",
        headers=admin_auth_header,
        json={},
    )
    committed = await _commit(client, admin_auth_header, dataset, job_id)

    _assert_refused(previewed)
    _assert_refused(committed)
    worker.defer_async.assert_not_awaited()
    assert await _notes(test_db_session, table) == ["1", "2"]


async def test_accepting_a_held_file_replacement_is_refused(test_db_session):
    """The acceptance door refuses a file replacement of a registered table."""
    dataset, _table = await _registered(test_db_session)

    with pytest.raises(HTTPException) as refused:
        await dispatch_upload_acceptance(
            test_db_session,
            dataset=dataset,
            dataset_id=dataset.id,
            user=SimpleNamespace(id=await get_user_id(test_db_session, "admin")),
            run_id=uuid.uuid4(),
            token=None,
        )

    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == _CODE


@pytest.mark.parametrize("state", ["registered", "restored_before_the_fix"])
async def test_the_worker_refuses_a_queued_file_replacement(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    tmp_path,
    worker,
    state: str,
):
    """A job the doors admitted fails with the code before staging, and the operator's table stays."""
    if state == "registered":
        dataset, table = await _registered(test_db_session)
    else:
        dataset, table = await _restored_before_the_fix(test_db_session)
    dataset_id = dataset.id
    job_id = await _file_job(
        test_db_session, dataset, _geojson(tmp_path / "replacement.geojson")
    )
    # Doors that admit it, as every door did before they refused.
    with patch.object(router_reupload, "refuse_registered_table_replace"):
        await _preview_and_commit(client, admin_auth_header, dataset, job_id)

    with patch("app.processing.ingest.ogr.run_ogr2ogr", new=AsyncMock()) as staged:
        await reupload_file(**worker.defer_async.await_args.kwargs)

    staged.assert_not_awaited()
    job = (
        await test_db_session.execute(
            select(IngestJob)
            .where(IngestJob.id == job_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert (job.status, job.error_code) == ("failed", _CODE)
    assert job.error_message == REGISTERED_TABLE_REUPLOAD_MESSAGE
    run = await test_db_session.scalar(
        select(DatasetRefreshRun).where(DatasetRefreshRun.ingest_job_id == job_id)
    )
    assert (run.status, run.error_code) == ("failed", _CODE)
    assert await _notes(test_db_session, table) == ["1", "2"]
    assert await _kept_versions(test_db_session, dataset_id) == []


async def test_the_publication_refuses_a_restore_that_lands_after_the_fetch(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tmp_path, worker
):
    """A binding that turns registered while the file stages is refused before the swap."""
    dataset, table = await _registered(test_db_session, managed=True)
    dataset_id = dataset.id
    job_id = await _file_job(
        test_db_session, dataset, _geojson(tmp_path / "replacement.geojson")
    )
    await _preview_and_commit(client, admin_auth_header, dataset, job_id)
    real_stage = tasks_reupload._FileReupload.stage

    async def _stage_then_unmanage(self, session, job, staged_dataset):
        verdict = await real_stage(self, session, job, staged_dataset)
        await _unmanage(dataset_id, table)
        return verdict

    with patch.object(tasks_reupload._FileReupload, "stage", _stage_then_unmanage):
        await reupload_file(**worker.defer_async.await_args.kwargs)

    run = await test_db_session.scalar(
        select(DatasetRefreshRun)
        .where(DatasetRefreshRun.ingest_job_id == job_id)
        .execution_options(populate_existing=True)
    )
    assert (run.status, run.error_code) == ("failed", _CODE)
    assert await _notes(test_db_session, table) == ["1", "2"]
    assert await _kept_versions(test_db_session, dataset_id) == []


async def test_an_analysis_output_is_still_replaced_from_a_file(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tmp_path, worker
):
    """A table GeoLens made and registered as managed takes a file replacement."""
    dataset, table = await _registered(test_db_session, managed=True)
    job_id = await _file_job(
        test_db_session, dataset, _geojson(tmp_path / "replacement.geojson")
    )

    await _preview_and_commit(client, admin_auth_header, dataset, job_id)
    await reupload_file(**worker.defer_async.await_args.kwargs)

    run = await test_db_session.scalar(
        select(DatasetRefreshRun)
        .where(DatasetRefreshRun.ingest_job_id == job_id)
        .execution_options(populate_existing=True)
    )
    assert run.status == "succeeded", (run.error_code, run.verification)
    assert await _notes(test_db_session, table) == [
        "upload 0",
        "upload 1",
        "upload 2",
    ]


async def _service_job(session, dataset: Dataset) -> uuid.UUID:
    """A pending service re-upload job, as the service preview door leaves one.

    Each binds its own layer: an owner holds one dataset per layer.
    """
    job = IngestJob(
        dataset_id=dataset.id,
        status="pending",
        attempt_id=uuid.uuid4(),
        source_filename="roads",
        source_url=f"https://services.example.test/{uuid.uuid4().hex[:8]}/wfs",
        source_layer="roads",
        created_by=await get_user_id(session, "admin"),
        user_metadata={
            "reupload": True,
            "dataset_id": str(dataset.id),
            "service_type": "WFS 2.0.0",
            "layer_id": None,
            "source_type": "service_url",
            "start_data_revision": dataset.data_revision,
        },
    )
    session.add(job)
    await session.commit()
    return job.id


def _service_fetch(staged: list[str]):
    """Stand in for the service fetch: stage two rows shaped like the operator's."""

    async def _fake(*, staging_table: str, schema: str, on_spawn, **_kwargs):
        on_spawn()
        staged.append(staging_table)
        async with db_module.async_session() as session:
            await session.execute(
                text(
                    f'CREATE TABLE "{schema}"."{staging_table}" '
                    "(gid serial PRIMARY KEY, note text, geom geometry(Point, 4326))"
                )
            )
            await session.execute(
                text(
                    f'INSERT INTO "{schema}"."{staging_table}" (note, geom) '
                    "SELECT 'service ' || g, ST_SetSRID(ST_MakePoint(g, g), 4326) "
                    "FROM generate_series(1, 2) g"
                )
            )
            await session.commit()
        return 2, None, None

    return _fake


@pytest.fixture
def service_worker():
    """The queued service re-upload task, captured rather than sent.

    Yields the task and the staging tables the stand-in fetch created.
    """
    task = MagicMock()
    task.defer_async = AsyncMock(return_value=None)
    task.configure.return_value = task
    staged: list[str] = []
    with (
        patch.object(DefaultCatalogPort, "reupload_service_task", return_value=task),
        patch("app.platform.security.validate_url_for_ssrf", new=AsyncMock()),
        patch(
            "app.processing.ingest.tasks_reupload._fetch_service_layer_with_paging_guard",
            new=_service_fetch(staged),
        ),
        patch("app.processing.ingest.metadata.grant_reader_access", new=AsyncMock()),
        patch(
            "app.processing.ingest.publish_followups.invalidate_catalog_cache",
            new=AsyncMock(),
        ),
        patch(
            "app.processing.ingest.publish_followups.invalidate_tile_cache_for_table",
            new=AsyncMock(),
        ),
        patch("app.processing.embeddings.helpers.defer_embedding", new=AsyncMock()),
    ):
        yield task, staged


async def _service_run(task) -> None:
    await reupload_service.func(**task.defer_async.await_args.kwargs)


async def _job_and_run(session, job_id: uuid.UUID):
    job = (
        await session.execute(
            select(IngestJob)
            .where(IngestJob.id == job_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    run = await session.scalar(
        select(DatasetRefreshRun)
        .where(DatasetRefreshRun.ingest_job_id == job_id)
        .execution_options(populate_existing=True)
    )
    return job, run


async def test_the_service_preview_door_refuses_before_anything_is_fetched(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """The service preview answers 409 with the code, fetches nothing and creates no job."""
    dataset, table = await _registered(test_db_session)

    with (
        patch.object(router_reupload, "validate_url_for_ssrf", AsyncMock()) as dns,
        patch.object(router_reupload, "run_service_preview", AsyncMock()) as fetched,
    ):
        response = await client.post(
            f"/datasets/{dataset.id}/reupload/service/preview",
            headers=admin_auth_header,
            json={
                "url": "https://services.example.test/wfs",
                "service_type": "WFS 2.0.0",
                "layer_name": "roads",
            },
        )

    _assert_refused(response)
    dns.assert_not_awaited()
    fetched.assert_not_awaited()
    jobs = await test_db_session.scalar(
        select(IngestJob.id).where(IngestJob.dataset_id == dataset.id)
    )
    assert jobs is None
    assert await _notes(test_db_session, table) == ["1", "2"]


async def test_a_staged_service_job_is_refused_at_commit(
    client: AsyncClient, admin_auth_header: dict, test_db_session, service_worker
):
    """A service layer previewed before the doors refused can't be queued."""
    task, _staged = service_worker
    dataset, table = await _registered(test_db_session)
    job_id = await _service_job(test_db_session, dataset)

    committed = await _commit(client, admin_auth_header, dataset, job_id)

    _assert_refused(committed)
    task.defer_async.assert_not_awaited()
    assert await _notes(test_db_session, table) == ["1", "2"]


@pytest.mark.parametrize("state", ["registered", "restored_before_the_fix"])
async def test_the_worker_refuses_a_queued_service_replacement(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    service_worker,
    state: str,
):
    """A service job the doors admitted fails with the code before fetching, and the operator's table stays."""
    task, staged = service_worker
    if state == "registered":
        dataset, table = await _registered(test_db_session)
    else:
        dataset, table = await _restored_before_the_fix(test_db_session)
    dataset_id = dataset.id
    job_id = await _service_job(test_db_session, dataset)
    with patch.object(router_reupload, "refuse_registered_table_replace"):
        committed = await _commit(client, admin_auth_header, dataset, job_id)
    assert committed.status_code == 202, committed.text

    await _service_run(task)

    assert staged == []
    job, run = await _job_and_run(test_db_session, job_id)
    assert (job.status, job.error_code) == ("failed", _CODE)
    assert job.error_message == REGISTERED_TABLE_REUPLOAD_MESSAGE
    assert (run.status, run.error_code) == ("failed", _CODE)
    assert await _notes(test_db_session, table) == ["1", "2"]
    assert await _kept_versions(test_db_session, dataset_id) == []


async def test_the_service_publication_refuses_a_binding_that_turns_registered(
    client: AsyncClient, admin_auth_header: dict, test_db_session, service_worker
):
    """A binding that turns registered while the layer stages is refused before the swap."""
    task, staged = service_worker
    dataset, table = await _registered(test_db_session, managed=True)
    dataset_id = dataset.id
    job_id = await _service_job(test_db_session, dataset)
    committed = await _commit(client, admin_auth_header, dataset, job_id)
    assert committed.status_code == 202, committed.text
    real_stage = tasks_reupload._ServiceReupload.stage

    async def _stage_then_unmanage(self, session, job, staged_dataset):
        verdict = await real_stage(self, session, job, staged_dataset)
        await _unmanage(dataset_id, table)
        return verdict

    with patch.object(tasks_reupload._ServiceReupload, "stage", _stage_then_unmanage):
        await _service_run(task)

    assert staged
    _job, run = await _job_and_run(test_db_session, job_id)
    assert (run.status, run.error_code) == ("failed", _CODE)
    assert await _notes(test_db_session, table) == ["1", "2"]
    assert await _kept_versions(test_db_session, dataset_id) == []


async def test_an_analysis_output_is_still_replaced_from_a_service(
    client: AsyncClient, admin_auth_header: dict, test_db_session, service_worker
):
    """A table GeoLens made and registered as managed takes a service replacement."""
    task, _staged = service_worker
    dataset, table = await _registered(test_db_session, managed=True)
    job_id = await _service_job(test_db_session, dataset)

    committed = await _commit(client, admin_auth_header, dataset, job_id)
    assert committed.status_code == 202, committed.text
    await _service_run(task)

    _job, run = await _job_and_run(test_db_session, job_id)
    assert run.status == "succeeded", (run.error_code, run.verification)
    assert await _notes(test_db_session, table) == ["service 1", "service 2"]


async def test_a_refresh_of_a_service_binding_left_over_the_operators_table_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """A manual refresh answers 409 with the code before any run, and the operator's table stays."""
    dataset, table = await _registered(test_db_session)
    await test_db_session.execute(
        text(
            "INSERT INTO catalog.dataset_versions "
            "(dataset_id, version_number, source_format) VALUES (:id, :n, NULL)"
        ),
        {"id": dataset.id, "n": dataset.current_version},
    )
    url = f"https://services.example.test/{uuid.uuid4().hex[:8]}/wfs"
    restamp(
        dataset,
        SourceBinding.service(
            "wfs", url=url, layer_id="roads", enriched_uri=f"{url}/roads"
        ),
        contacted_at=None,
        refreshed_at=KEEP,
    )
    await test_db_session.commit()
    task = MagicMock()
    task.defer_async = AsyncMock(return_value=None)
    task.configure.return_value = task
    port = MagicMock()
    port.verified_refresh_service_task.return_value = task

    with (
        patch.object(router_refresh, "validate_url_for_ssrf", AsyncMock()),
        patch.object(router_refresh, "get_catalog_port", return_value=port),
    ):
        response = await client.post(
            f"/datasets/{dataset.id}/refresh", headers=admin_auth_header, json={}
        )

    _assert_refused(response)
    task.defer_async.assert_not_awaited()
    runs = await test_db_session.scalar(
        select(DatasetRefreshRun.id).where(DatasetRefreshRun.dataset_id == dataset.id)
    )
    assert runs is None
    assert await _notes(test_db_session, table) == ["1", "2"]


async def test_accepting_a_held_service_reupload_on_the_operators_table_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """Accepting a held service re-upload of the operator's table answers the registered-table 409."""
    dataset, table = await _registered(test_db_session)
    now = datetime.now(timezone.utc)
    run = DatasetRefreshRun(
        dataset_id=dataset.id,
        origin_kind="service",
        trigger="api",
        status="blocked",
        started_at=now,
        created_at=now,
        finished_at=now,
        error_code="review_required",
        verification={
            "identity_check": "unavailable",
            "source_binding": {"kind": "service"},
            "review_fingerprint": "fp",
        },
    )
    test_db_session.add(run)
    await test_db_session.commit()
    task = MagicMock()
    task.defer_async = AsyncMock(return_value=None)
    task.configure.return_value = task
    port = MagicMock()
    port.verified_refresh_service_task.return_value = task

    with patch.object(router_refresh, "get_catalog_port", return_value=port):
        response = await client.post(
            f"/datasets/{dataset.id}/refresh",
            headers=admin_auth_header,
            json={"accept_blocked_run_id": str(run.id)},
        )

    _assert_refused(response)
    task.defer_async.assert_not_awaited()
    assert await _notes(test_db_session, table) == ["1", "2"]
