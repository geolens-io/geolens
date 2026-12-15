"""Exercise the optional reservation check on the transaction that publishes data."""

import asyncio
import json
from unittest.mock import AsyncMock, call
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, text, update

import app.core.db as db_module
from app.core.config import settings
from app.core.db.tenant_session import install_tenant_session_hook, tenant_job_context
from app.core.failure_reason import failure_code, redact_failure_reason
from app.modules.auth.models import User
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.quota import service as quota
from app.platform import extensions
from app.platform.extensions.defaults import DefaultEntitlementPort
from app.platform.jobs.models import IngestJob
from app.processing.ingest.publication import WriteAccessRevoked
from app.processing.ingest.tasks_raster_common import create_raster_dataset
from app.processing.ingest.tasks_raster_replace import reupload_raster
from app.processing.ingest.tasks_raster_swap import reserve_replacement_bytes
from app.processing.ingest.tasks_vrt import create_vrt_dataset, ingest_vrt
from app.processing.raster.models import DatasetAsset, RasterAsset
from tests.factories import create_dataset, get_user_id
from tests.lock_wait import await_lock_wait_query
from tests.test_raster_replace_1221 import (
    _geotiff_bytes,
    _make_live_raster,
    _purge,
    _queue_replace_job,
    raster_storage,  # noqa: F401 - fixture
)
from tests.test_regenerate_vrt_integration import (  # noqa: F401 - fixtures
    local_storage,
    quicklook_stub,
    source_tifs,
    vrt_db_state,
)
from tests.write_recheck_races import (
    _commit,
    _deactivate,
    _demote_to_viewer,
    _move_to_role,
    people,  # noqa: F401 - fixture
)


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(quota.MAX_DATASETS_PER_USER, "get", AsyncMock(return_value=0))
    monkeypatch.setattr(
        quota.MAX_STORAGE_BYTES_PER_USER, "get", AsyncMock(return_value=0)
    )
    port = DefaultEntitlementPort()
    port.check_quota_reservation = AsyncMock(return_value=True)
    monkeypatch.setitem(extensions._extensions, "entitlement", port)
    return port.check_quota_reservation


@pytest.fixture
async def scoped(test_db_session, monkeypatch):
    # The fixture's connection probe began a transaction outside the job.
    await test_db_session.rollback()
    install_tenant_session_hook(db_module.engine)
    monkeypatch.setattr(settings, "geolens_tenancy_mode", "multi_tenant")
    return uuid4()


async def _one_slot(db, *, tenant_id, owner_id, dimension, delta):
    assert dimension == "dataset_count" and delta == 1
    # The recount needs a fresh snapshot after a competing writer commits.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": str(tenant_id)},
    )
    used = await db.scalar(
        text("SELECT count(*) FROM catalog.records WHERE tenant_id = :tenant"),
        {"tenant": tenant_id},
    )
    return used + delta <= 1


def _record(tenant, owner):
    return Record(
        title="Survey",
        record_type="table",
        visibility="private",
        tenant_id=tenant,
        created_by=owner,
    )


@pytest.mark.parametrize("cap", [0, 2])
async def test_only_one_editor_can_take_the_last_slot(
    people,  # noqa: F811 - fixture
    scoped,
    test_db_session,
    provider,
    monkeypatch,
    cap,
):
    monkeypatch.setattr(quota.MAX_DATASETS_PER_USER, "get", AsyncMock(return_value=cap))
    editors = (people["owner"][1], people["target"])
    tenant = scoped
    provider.side_effect = _one_slot

    async def competing_create():
        async with db_module.async_session() as second:
            await quota.reserve_dataset_slot(second, editors[1])
            second.add(_record(tenant, editors[1]))
            await second.commit()

    with tenant_job_context(str(tenant)):
        first = test_db_session
        pid = await first.scalar(text("SELECT pg_backend_pid()"))
        await quota.reserve_dataset_slot(first, editors[0])
        first.add(_record(tenant, editors[0]))
        await first.flush()
        task = asyncio.create_task(competing_create())
        try:
            await await_lock_wait_query(blocked_by=pid)
            with tenant_job_context(str(uuid4())):
                async with db_module.async_session() as other:
                    await other.execute(text("SET LOCAL lock_timeout = '2s'"))
                    await quota.reserve_dataset_slot(other, None)
            await first.commit()
            with pytest.raises(
                quota.DatasetQuotaExceededError, match="Dataset quota exceeded"
            ):
                await task
            assert (
                await first.scalars(
                    text(
                        "SELECT created_by FROM catalog.records WHERE tenant_id = :tenant"
                    ),
                    {"tenant": tenant},
                )
            ).all() == [editors[0]]
        finally:
            await first.rollback()
            await asyncio.gather(task, return_exceptions=True)
            await first.execute(delete(Record).where(Record.tenant_id == tenant))
            await first.commit()


async def test_pending_changes_count_and_rollback_releases_the_slot(
    scoped,
    test_db_session,
    provider,
):
    provider.side_effect = _one_slot
    db = test_db_session
    with tenant_job_context(str(scoped)):
        await quota.reserve_dataset_slot(db, None)
        db.add(_record(scoped, None))
        with pytest.raises(quota.DatasetQuotaExceededError) as refused:
            await quota.reserve_dataset_slot(db, None)
        assert (
            failure_code(redact_failure_reason(refused.value)) == "shared_dataset_quota"
        )
        await db.rollback()
        async with db_module.async_session() as retry:
            await retry.execute(text("SET LOCAL lock_timeout = '2s'"))
            await quota.reserve_dataset_slot(retry, None)
    provider.assert_awaited_with(
        retry, tenant_id=scoped, owner_id=None, dimension="dataset_count", delta=1
    )


@pytest.mark.parametrize("legacy", [True, False])
async def test_unbound_or_mismatched_worker_fails_before_provider(
    scoped,
    test_db_session,
    provider,
    monkeypatch,
    legacy,
):
    if legacy:
        monkeypatch.setitem(
            extensions._extensions, "entitlement", DefaultEntitlementPort()
        )
    with pytest.raises(RuntimeError, match="tenant"):
        await quota.reserve_dataset_slot(test_db_session, None)
    with pytest.raises(RuntimeError, match="tenant"):
        await quota.reserve_storage_bytes(test_db_session, None, 0)
    await test_db_session.rollback()
    with tenant_job_context(str(scoped)):
        await test_db_session.execute(text("SELECT 1"))
        with (
            tenant_job_context(str(uuid4())),
            pytest.raises(RuntimeError, match="tenant"),
        ):
            await quota.reserve_storage_bytes(test_db_session, None, 64)
    provider.assert_not_awaited()


@pytest.mark.parametrize(
    ("path", "fields"),
    [
        ("/datasets/create/", {"columns": [{"name": "label", "type": "text"}]}),
        ("/layers/", {"geometry_type": "Point"}),
    ],
)
async def test_dataset_creation_rechecks_a_deactivated_caller(
    client,
    people,  # noqa: F811 - fixture
    provider,
    test_db_session,
    path,
    fields,
):
    headers, owner = people["owner"]
    title = f"Survey {uuid4()}"

    async def revoke_during_check(session, **kwargs):
        await _commit(_deactivate(owner))
        return True

    provider.side_effect = revoke_during_check
    response = await client.post(path, headers=headers, json={"title": title, **fields})
    provider.assert_awaited_once()
    assert response.status_code == 401, response.text
    assert (
        await test_db_session.scalar(select(Record.id).where(Record.title == title))
        is None
    )


@pytest.mark.parametrize(
    "scenario", ["demotion", "failed_first", "quota_denied", "busy"]
)
async def test_stac_rechecks_public_access_on_each_reservation(
    client,
    people,  # noqa: F811 - fixture
    provider,
    monkeypatch,
    test_db_session,
    scenario,
):
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY
    from app.modules.catalog.sources import stac_router

    headers, admin = people["admin"]
    title = f"Collection {uuid4()}"
    monkeypatch.setattr(
        RESTRICT_PUBLIC_VISIBILITY, "get_uncached", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(stac_router, "validate_url_for_ssrf", AsyncMock())
    monkeypatch.setattr(stac_router, "fetch_cog_info", AsyncMock(return_value=None))

    async def change_during_reservation(session, **kwargs):
        if scenario == "busy":
            await test_db_session.execute(
                select(User.id).where(User.id == admin).with_for_update()
            )
        elif provider.await_count == 2:
            await _commit(_move_to_role(admin, "editor"))
            return scenario != "quota_denied"
        return True

    provider.side_effect = change_during_reservation
    try:
        # test-wait: a swallowed lock conflict can leave the audit insert blocked.
        async with asyncio.timeout(15):
            response = await client.post(
                "/services/stac/import",
                headers=headers,
                json={
                    "url": "https://stac.example.com/v1",
                    "visibility": "public",
                    "items": [
                        {
                            "id": str(uuid4()),
                            "collection": "imagery",
                            "title": title,
                            "data_asset_href": f"https://example.com/{uuid4()}.tif",
                            # A duplicate keyword rolls back the first item's savepoint.
                            "keywords": ["ice", "ice"]
                            if scenario == "failed_first" and i == 0
                            else [],
                        }
                        for i in range(2)
                    ],
                },
            )
    finally:
        await test_db_session.rollback()
    assert response.status_code == (409 if scenario == "busy" else 403), response.text
    assert provider.await_count == (1 if scenario == "busy" else 2), response.text
    assert (
        await test_db_session.scalar(select(Record.id).where(Record.title == title))
        is None
    )


@pytest.mark.parametrize("scenario", ["single", "bulk", "busy"])
async def test_table_registration_rechecks_the_registrar(
    client,
    people,  # noqa: F811 - fixture
    provider,
    test_db_session,
    scenario,
):
    from tests.test_registered_delete_detach_1452 import _operator_table

    headers, admin = people["admin"]
    table = await _operator_table(test_db_session)

    async def change_during_check(session, **kwargs):
        if scenario == "busy":
            await test_db_session.execute(
                select(User.id).where(User.id == admin).with_for_update()
            )
        else:
            await _commit(_move_to_role(admin, "editor"))
        return True

    provider.side_effect = change_during_check
    bulk = scenario == "bulk"
    try:
        item = {"table_name": table, "title": table}
        response = await client.post(
            "/ingest/register/bulk/" if bulk else "/ingest/register/",
            headers=headers,
            json={"tables": [item]} if bulk else item,
        )
        provider.assert_awaited_once()
        if bulk:
            assert response.json()["results"][0]["status"] == "error", response.text
        else:
            assert response.status_code == (409 if scenario == "busy" else 403), (
                response.text
            )
        assert (
            await test_db_session.scalar(select(Record.id).where(Record.title == table))
            is None
        )
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text(f'DROP TABLE IF EXISTS data."{table}"'))
        await test_db_session.commit()


@pytest.mark.parametrize("withdraw", ["upload", "member"])
async def test_initial_mosaic_rechecks_access_after_reserving_capacity(
    people,  # noqa: F811 - fixture
    vrt_db_state,  # noqa: F811 - fixture
    local_storage,  # noqa: F811 - fixture
    quicklook_stub,  # noqa: F811 - fixture
    test_db_session,
    provider,
    monkeypatch,
    clean_tables,
    withdraw,
):
    from tests.test_vrt_probe_failures import _vrt_count

    _, editor = people["owner"]
    ids = vrt_db_state["source_dataset_ids"]
    members = update(Record).where(
        Record.id.in_(select(Dataset.record_id).where(Dataset.id.in_(ids)))
    )
    await test_db_session.execute(members.values(visibility="public"))
    job_id = UUID(vrt_db_state["job_id"])
    await test_db_session.execute(
        update(IngestJob).where(IngestJob.id == job_id).values(created_by=editor)
    )
    await test_db_session.commit()
    before = await _vrt_count(test_db_session)
    monkeypatch.setattr("app.platform.storage.get_storage", lambda: local_storage)

    async def revoke_during_check(session, **kwargs):
        if kwargs["dimension"] == "dataset_count":
            await _commit(
                _demote_to_viewer(editor)
                if withdraw == "upload"
                else members.values(visibility="private")
            )
        return True

    provider.side_effect = revoke_during_check
    with pytest.raises(WriteAccessRevoked if withdraw == "upload" else ValueError):
        await ingest_vrt.func(
            job_id=str(job_id),
            user_id=str(editor),
            source_dataset_ids=json.dumps([str(i) for i in ids]),
            vrt_type="mosaic",
            resolution_strategy="finest",
            attempt_id=vrt_db_state["attempt_id"],
        )
    provider.assert_awaited()
    assert await _vrt_count(test_db_session) == before
    assert not list(local_storage.base_dir.rglob("*.vrt"))


@pytest.mark.parametrize(
    "error",
    [
        ValueError("internal configuration diagnostic"),
        HTTPException(
            503,
            "internal configuration diagnostic",
            headers={"X-Diagnostic": "private"},
        ),
    ],
)
async def test_provider_diagnostic_does_not_reach_the_client(
    client, admin_auth_header, provider, error
):
    from app.api.main import app

    provider.side_effect = error
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=client.base_url) as http:
        response = await http.post(
            "/datasets/create/",
            headers=admin_auth_header,
            json={"title": "Survey", "columns": [{"name": "label", "type": "text"}]},
        )
    provider.assert_awaited_once()
    assert response.status_code == 500
    assert "X-Diagnostic" not in response.headers
    assert "internal configuration diagnostic" not in response.text


async def test_provider_failure_is_not_a_quota_refusal(test_db_session, provider):
    provider.side_effect = OSError("unavailable")
    with pytest.raises(OSError, match="unavailable"):
        await quota.reserve_storage_bytes(test_db_session, None, 64)


async def test_invalid_provider_result_is_not_permission(test_db_session, provider):
    provider.return_value = None
    with pytest.raises(TypeError, match="boolean"):
        await quota.reserve_dataset_slot(test_db_session, None)


async def test_fixed_snapshot_cannot_recount_after_a_lock_wait(
    test_db_session, provider
):
    await test_db_session.rollback()
    await test_db_session.execute(
        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    )
    with pytest.raises(RuntimeError, match="READ COMMITTED"):
        await quota.reserve_dataset_slot(test_db_session, None)
    provider.assert_not_awaited()


async def test_user_cap_still_applies_after_approval(
    test_db_session, provider, monkeypatch
):
    monkeypatch.setattr(
        quota.MAX_STORAGE_BYTES_PER_USER, "get", AsyncMock(return_value=8)
    )
    with pytest.raises(quota.StorageQuotaExceededError, match="used 0 of 8"):
        await quota.reserve_storage_bytes(test_db_session, None, 9)
    provider.assert_awaited_once_with(
        test_db_session,
        tenant_id=None,
        owner_id=None,
        dimension="storage_bytes",
        delta=9,
    )


async def test_converted_size_and_ownerless_replacement_account_for_retained_bytes(
    test_db_session,
    provider,
):
    db = test_db_session
    owner = await get_user_id(db, "admin")
    provider.side_effect = [True, False]
    args = dict(
        meta={"epsg": 4326, "driver": "GTiff", "dtype": "uint8", "band_count": 1},
        source_sha256="a" * 64,
        asset_sha256="b" * 64,
        cog_status="converted",
        cog_size=400,
        source_filename="scene.tif",
        created_by=owner,
        title="Survey",
        summary=None,
        visibility="private",
    )
    with pytest.raises(
        quota.StorageQuotaExceededError, match="Storage quota exceeded"
    ) as refused:
        await create_raster_dataset(db, **args)
    assert failure_code(redact_failure_reason(refused.value)) == "shared_storage_quota"
    assert provider.await_args_list == [
        call(db, tenant_id=None, owner_id=owner, dimension="dataset_count", delta=1),
        call(db, tenant_id=None, owner_id=owner, dimension="storage_bytes", delta=400),
    ]
    await db.rollback()
    provider.side_effect = None
    record, dataset, _ = await create_raster_dataset(db, **args)
    record.created_by = None
    archive = "archived_original:scene"
    for key, size in (("data", 400), (archive, 60)):
        db.add(DatasetAsset(dataset_id=dataset.id, key=key, href=key, size_bytes=size))
    await db.flush()
    provider.reset_mock()
    for credit in (True, False):
        await reserve_replacement_bytes(
            db,
            dataset_id=dataset.id,
            owner_id=None,
            new_size=500,
            archived_bytes=80,
            archived_asset_key=archive,
            credit_superseded=credit,
        )
    await reserve_replacement_bytes(
        db, dataset_id=dataset.id, owner_id=None, new_size=300
    )
    assert provider.await_args_list == [
        call(db, tenant_id=None, owner_id=None, dimension="storage_bytes", delta=120),
        call(db, tenant_id=None, owner_id=None, dimension="storage_bytes", delta=520),
    ]


async def test_replacement_rechecks_the_submitter_after_waiting_for_capacity(
    people,  # noqa: F811 - fixture
    test_db_session,
    raster_storage,  # noqa: F811 - fixture
    tmp_path,
    provider,
):
    db = test_db_session
    owner = people["owner"][1]
    live = await _make_live_raster(db, raster_storage, created_by=owner)
    dataset_id, record_id = live.dataset.id, live.dataset.record_id
    source = tmp_path / "replacement.tif"
    source.write_bytes(_geotiff_bytes(seed=43))

    async def revoke_during_check(session, **kwargs):
        await _commit(_deactivate(owner))
        return True

    provider.side_effect = revoke_during_check
    try:
        job = await _queue_replace_job(
            db, dataset_id=dataset_id, user_id=owner, file_path=str(source)
        )
        await reupload_raster.func(
            job_id=str(job.id),
            dataset_id=str(dataset_id),
            file_path=str(source),
            user_id=str(owner),
            attempt_id=str(job.attempt_id),
        )
        provider.assert_awaited_once()
        await db.refresh(job)
        assert job.status == "failed" and job.error_message == str(WriteAccessRevoked())
        assert (
            await db.scalar(
                select(RasterAsset.asset_uri).where(
                    RasterAsset.dataset_id == dataset_id
                )
            )
            == live.cog_key
        )
    finally:
        await _purge(db, dataset_id=dataset_id, record_id=record_id)


async def test_vrt_does_not_hold_quota_while_waiting_for_a_source_replacement(
    test_db_session,
    provider,
):
    db = test_db_session
    user = await get_user_id(db, "admin")
    source = await create_dataset(db, created_by=None, record_type="raster_dataset")
    source_id, record_id = source.id, source.record_id
    lock = uuid4().int >> 65

    async def shared_lock(session, **kwargs):
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
        return True

    provider.side_effect = shared_lock

    async def mosaic():
        async with db_module.async_session() as session:
            await create_vrt_dataset(
                session,
                meta={"epsg": 4326},
                asset_sha256="a" * 64,
                vrt_size=1024,
                source_filename=None,
                created_by=user,
                title="Mosaic",
                summary=None,
                visibility="private",
                vrt_type="mosaic",
                resolution_strategy="finest",
                source_dataset_ids=[source_id],
            )

    pid = await db.scalar(
        text("SELECT pg_backend_pid() FROM catalog.datasets WHERE id = :id FOR UPDATE"),
        {"id": source_id},
    )
    task = asyncio.create_task(mosaic())
    try:
        await await_lock_wait_query(blocked_by=pid)
        # The replacement holds the source and must still be able to reserve bytes.
        assert await db.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock}
        )
        await quota.reserve_storage_bytes(db, None, 20)
        await db.rollback()
        await task
        assert [c.kwargs["dimension"] for c in provider.await_args_list] == [
            "storage_bytes",
            "dataset_count",
        ]
    finally:
        await db.rollback()
        await asyncio.gather(task, return_exceptions=True)
        await db.execute(delete(Record).where(Record.id == record_id))
        await db.commit()
