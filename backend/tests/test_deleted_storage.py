"""Committed dataset deletes survive loss of the request and transient store failures."""

import os
import uuid

import pytest
from sqlalchemy import text

from app.core.tiles3d import tileset_attempt_prefix, tileset_prefix
from app.modules.catalog.datasets.domain.service import delete_dataset
from app.platform.storage import local, provider
from app.platform.storage.local import LocalStorageProvider
from app.processing.raster.models import DatasetAsset
from tests import conftest
from tests.factories import create_dataset, get_user_id


@pytest.fixture(scope="module", autouse=True)
def _sweep_database(_test_db_lifecycle):
    """Earlier deletes in the worker database can fill the sweep's entire batch."""
    if _test_db_lifecycle is None:
        yield
        return
    with conftest._temporary_test_database(_test_db_lifecycle):
        yield


async def _seed(db, storage):
    dataset = await create_dataset(
        db, created_by=await get_user_id(db, "admin"), record_type="tiles3d_dataset"
    )
    key = tileset_attempt_prefix(dataset.id, uuid.uuid4()) + "tileset.json"
    db.add(
        DatasetAsset(dataset_id=dataset.id, key="tileset", href=key, size_bytes=2048)
    )
    await db.commit()
    await storage.put(key, b"{}")
    return dataset.id, key, dataset.record_id


@pytest.fixture
async def pair(test_db_session, tmp_path, monkeypatch):
    db = test_db_session
    storage = LocalStorageProvider(base_dir=str(tmp_path))
    monkeypatch.setattr(provider, "get_storage", lambda: storage)
    one = await _seed(db, storage)
    two = await _seed(db, storage)
    yield storage, one[:2], two[:2]
    await db.rollback()
    await db.execute(
        text("DELETE FROM catalog.records WHERE id IN (:one, :two)"),
        {"one": one[2], "two": two[2]},
    )
    await db.execute(
        text(
            "DELETE FROM catalog.dataset_storage_cleanup WHERE dataset_id IN (:one, :two)"
        ),
        {"one": one[0], "two": two[0]},
    )
    await db.commit()


async def test_worker_retries_only_committed_unreferenced_tilesets(
    test_db_session, pair, monkeypatch
):
    from app.platform.jobs.deleted_storage import sweep_deleted_storage

    db = test_db_session
    storage, (deleted, target), (rolled_back, sibling) = pair
    await delete_dataset(db, rolled_back, "Test Dataset")
    await db.rollback()
    await delete_dataset(db, deleted, "Test Dataset")
    await db.commit()

    failed = []
    real_delete = storage.delete

    async def transient(key):
        if key == target and not failed:
            failed.append(key)
            raise OSError("offline")
        await real_delete(key)

    monkeypatch.setattr(storage, "delete", transient)
    await sweep_deleted_storage()
    assert failed == [target]
    pending = text(
        "SELECT estimated_bytes FROM catalog.dataset_storage_cleanup WHERE dataset_id = :id"
    )
    assert await db.scalar(pending, {"id": deleted}) == 2048
    assert await db.scalar(pending, {"id": rolled_back}) is None
    assert await storage.exists(target)
    await db.execute(
        text(
            "UPDATE catalog.dataset_storage_cleanup SET retry_at = now() WHERE dataset_id = :id"
        ),
        {"id": deleted},
    )
    await db.commit()
    await sweep_deleted_storage()
    assert not await storage.exists(target)
    assert await storage.exists(sibling)
    assert await db.scalar(pending, {"id": deleted}) is None


async def test_incomplete_walk_keeps_the_intent_until_retry(
    test_db_session, pair, monkeypatch
):
    from app.platform.jobs.deleted_storage import sweep_deleted_storage

    db = test_db_session
    storage, (deleted, target), (_, sibling) = pair
    first = tileset_prefix(deleted) + "0.glb"
    await storage.put(first, b"tile")
    await delete_dataset(db, deleted, "Test Dataset")
    await db.commit()

    blocked = (storage.base_dir / target).parent
    scandir = os.scandir

    def unreadable(path):
        if path == blocked:
            raise PermissionError("unreadable")
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(local, "_OBJECT_PAGE_SIZE", 1)
        patch.setattr(os, "scandir", unreadable)
        await sweep_deleted_storage()

    assert not await storage.exists(first)
    assert await storage.exists(target)
    due = await db.scalar(
        text(
            "UPDATE catalog.dataset_storage_cleanup SET retry_at = now() "
            "WHERE dataset_id = :id RETURNING dataset_id"
        ),
        {"id": deleted},
    )
    assert due == deleted
    await db.commit()
    await sweep_deleted_storage()
    assert not await storage.exists(target)
    assert await storage.exists(sibling)
    assert (
        await db.scalar(
            text(
                "SELECT count(*) FROM catalog.dataset_storage_cleanup WHERE dataset_id = :id"
            ),
            {"id": deleted},
        )
        == 0
    )


async def test_referenced_prefix_is_retained_until_its_last_pointer_goes(
    test_db_session, pair
):
    from app.platform.jobs.deleted_storage import reap_dataset_storage

    db = test_db_session
    storage, (deleted, target), (live, sibling) = pair
    pointer = DatasetAsset(dataset_id=live, key="metadata", href=target)
    db.add(pointer)
    await db.commit()
    await delete_dataset(db, deleted, "Test Dataset")
    await db.commit()
    await reap_dataset_storage(deleted)
    assert await storage.exists(target)
    await db.delete(pointer)
    await db.execute(
        text(
            "UPDATE catalog.dataset_storage_cleanup SET retry_at = now() WHERE dataset_id = :id"
        ),
        {"id": deleted},
    )
    await db.commit()
    await reap_dataset_storage(deleted)
    assert not await storage.exists(target)
    assert await storage.exists(sibling)


async def test_missing_tenant_cannot_start_a_reap(monkeypatch):
    from app.platform.jobs import deleted_storage

    monkeypatch.setattr(deleted_storage, "is_multi_tenant", lambda: True)
    with pytest.raises(RuntimeError, match="tenant context"):
        await deleted_storage.reap_dataset_storage(uuid.uuid4())


async def test_pending_delete_only_runs_in_its_own_storage_namespace(
    test_db_session, pair, monkeypatch
):
    from app.core.db.tenant_session import current_tenant_var
    from app.platform.jobs import deleted_storage

    db = test_db_session
    storage, (deleted, target), _ = pair
    tenant = uuid.uuid4()
    own = f"tenants/{tenant}/{target}"
    await storage.put(own, b"{}")
    await delete_dataset(db, deleted, "Test Dataset")
    await db.execute(
        text(
            "UPDATE catalog.dataset_storage_cleanup SET tenant_id = :tenant WHERE dataset_id = :id"
        ),
        {"tenant": tenant, "id": deleted},
    )
    await db.commit()
    monkeypatch.setattr(deleted_storage, "is_multi_tenant", lambda: True)
    token = current_tenant_var.set(str(uuid.uuid4()))
    try:
        await deleted_storage.reap_dataset_storage(deleted)
        assert await storage.exists(own)
        current_tenant_var.set(str(tenant))
        await deleted_storage.reap_dataset_storage(deleted)
        assert not await storage.exists(own)
        assert await storage.exists(target)
    finally:
        current_tenant_var.reset(token)
