"""The periodic sweep deletes expired exports' own files and what failed ones
left, and does nothing while workspace transfer is off."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select, text, update

from app.core.db.tenant_session import current_tenant_var
from app.modules.audit.models import AuditLog
from app.modules.workspace import cleanup, export_files
from app.modules.workspace.export_files import export_prefix
from app.modules.workspace.models import WorkspaceExport, WorkspaceExportFile
from app.platform.jobs.models import IngestJob
from app.platform.jobs.sweep import settle_stale_jobs
from app.platform.storage.provider import get_storage
from app.processing.ingest.tasks import task_app
from tests import test_workspace_export_routes as routes
from tests.test_workspace_export_routes import _dataset, _ready, _start
from tests.test_workspace_settlement import _job

world = routes.world
exports = routes.exports
queue = routes.queue

pytestmark = [
    pytest.mark.anyio,
    # One active export per server: these share the worker's database.
    pytest.mark.xdist_group("workspace_export"),
]


async def _expire(session, export_id) -> None:
    await session.execute(
        update(WorkspaceExport)
        .where(WorkspaceExport.id == export_id)
        .values(expires_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 1))
    )
    await session.commit()


async def _state(session, export_id) -> tuple[str, int, list[str]]:
    await session.rollback()
    status = await session.scalar(
        select(WorkspaceExport.status).where(WorkspaceExport.id == export_id)
    )
    rows = await session.scalar(
        select(func.count()).where(WorkspaceExportFile.export_id == export_id)
    )
    return status, rows, await get_storage().list(export_prefix(export_id))


async def _ready_id(exports, headers, queue, session, world) -> uuid.UUID:
    admin, made = world
    state = await _ready(exports, headers, queue, session, admin, made)
    return uuid.UUID(state["id"])


@pytest.fixture
def transfer_on(monkeypatch):
    monkeypatch.setattr(cleanup, "WORKSPACE_TRANSFER_ENABLED", True)


async def test_the_sweep_does_nothing_while_transfer_is_off(
    exports, admin_auth_header, queue, test_db_session, world
):
    export_id = await _ready_id(
        exports, admin_auth_header, queue, test_db_session, world
    )
    await _expire(test_db_session, export_id)
    before = await _state(test_db_session, export_id)

    await cleanup.clean_up_workspace_exports()

    assert before[0] == "ready" and before[2]
    assert await _state(test_db_session, export_id) == before


async def test_an_expired_export_loses_its_own_files_and_keeps_its_row(
    exports, admin_auth_header, queue, test_db_session, world, transfer_on
):
    due = await _ready_id(exports, admin_auth_header, queue, test_db_session, world)
    live_key = f"rasters/{uuid.uuid4()}/live.tif"
    await get_storage().put(live_key, b"a live raster")
    test_db_session.add(
        WorkspaceExportFile(
            export_id=due,
            position=10_000,
            path="files/" + "b" * 64,
            storage_key=live_key,
            size=13,
            sha256="b" * 64,
        )
    )
    await test_db_session.commit()
    await _expire(test_db_session, due)
    fresh = await _ready_id(exports, admin_auth_header, queue, test_db_session, world)
    kept = await _state(test_db_session, fresh)

    await cleanup.clean_up_workspace_exports()

    assert await _state(test_db_session, due) == ("expired", 0, [])
    assert not (get_storage().base_dir / export_prefix(due)).exists()
    assert await get_storage().exists(live_key)
    await get_storage().delete(live_key)
    assert await _state(test_db_session, fresh) == kept
    details = await test_db_session.scalar(
        select(AuditLog.details).where(
            AuditLog.resource_id == str(due),
            AuditLog.action == "workspace_export.expired",
        )
    )
    assert details == {"reason": "expired"}


async def _with_leftover(session, exports, headers, world, status) -> uuid.UUID:
    admin, made = world
    dataset_id = await _dataset(session, admin, made)
    answer = await _start(exports, headers, dataset_id)
    export_id = uuid.UUID(answer.json()["id"])
    await session.execute(
        update(WorkspaceExport)
        .where(WorkspaceExport.id == export_id)
        .values(status=status)
    )
    job_status = "running" if status == "running" else "failed"
    await session.execute(
        update(IngestJob)
        .where(IngestJob.id == uuid.UUID(answer.json()["job_id"]))
        .values(status=job_status)
    )
    await session.commit()
    await get_storage().put(f"{export_prefix(export_id)}data/left.parquet", b"rows")
    return export_id


async def test_what_a_failed_export_left_is_removed_and_a_running_ones_kept(
    exports, admin_auth_header, queue, test_db_session, world, transfer_on
):
    failed = await _with_leftover(
        test_db_session, exports, admin_auth_header, world, "failed"
    )
    running = await _with_leftover(
        test_db_session, exports, admin_auth_header, world, "running"
    )
    empty = get_storage().base_dir / export_prefix(running) / "files"
    empty.mkdir()
    stray = "workspace/exports/not-an-export/keep.txt"
    await get_storage().put(stray, b"not ours to judge")

    await cleanup.clean_up_workspace_exports()

    assert (await _state(test_db_session, failed))[2] == []
    assert not (get_storage().base_dir / export_prefix(failed)).exists()
    assert (await _state(test_db_session, running))[2] != []
    assert empty.is_dir()
    assert await get_storage().exists(stray)
    await get_storage().delete(stray)


async def test_the_sweep_keeps_a_uuid_folder_without_an_export_row(client, transfer_on):
    key = f"{export_prefix(uuid.uuid4())}workspace.json"
    await get_storage().put(key, b"unrelated manifest")

    await cleanup.clean_up_workspace_exports()

    assert await get_storage().get(key) == b"unrelated manifest"


async def test_the_sweep_removes_a_manifest_after_stale_job_settlement(
    world, test_db_session, transfer_on
):
    job = await _job(test_db_session, status="running")
    export = WorkspaceExport(job_id=job.id, status="running", started_at=job.started_at)
    test_db_session.add(export)
    await test_db_session.commit()
    export_id, job_id = export.id, job.id
    key = f"{export_prefix(export_id)}workspace.json"
    await get_storage().put(key, b"unfinished package")

    await cleanup.clean_up_workspace_exports()
    assert await _state(test_db_session, export_id) == ("running", 0, [key])

    await settle_stale_jobs(
        test_db_session, datetime.now(timezone.utc), job_ids=[job_id]
    )
    await test_db_session.commit()
    await cleanup.clean_up_workspace_exports()

    assert await _state(test_db_session, export_id) == ("failed", 0, [])


@pytest.fixture
async def terminal_exports(test_db_session):
    ids = []

    async def create(count, status):
        rows = await test_db_session.scalars(
            text(
                "INSERT INTO catalog.workspace_exports (status) "
                "SELECT :status FROM generate_series(1, :count) RETURNING id"
            ),
            {"status": status, "count": count},
        )
        created = set(rows)
        ids.extend(created)
        await test_db_session.commit()
        return created

    yield create
    await test_db_session.rollback()
    await test_db_session.execute(
        text("DELETE FROM catalog.workspace_exports WHERE id = ANY(:ids)"), {"ids": ids}
    )
    await test_db_session.commit()


async def test_single_tenant_sweep_ignores_a_stray_tenant_context(
    terminal_exports, test_db_session, transfer_on
):
    (due,) = await terminal_exports(1, "ready")
    await _expire(test_db_session, due)
    (failed,) = await terminal_exports(1, "failed")
    storage = get_storage()
    tenant_id = str(uuid.uuid4())
    tenant_root = storage.base_dir / "tenants" / tenant_id
    for export_id in (due, failed):
        key = f"{export_prefix(export_id)}data/rows.parquet"
        await storage.put(key, b"export")
        await storage.put(f"tenants/{tenant_id}/{key}", b"keep")
        (tenant_root / export_prefix(export_id) / "files").mkdir()

    token = current_tenant_var.set(tenant_id)
    try:
        await cleanup.clean_up_workspace_exports()
    finally:
        current_tenant_var.reset(token)

    for export_id, status in ((due, "expired"), (failed, "failed")):
        prefix = export_prefix(export_id)
        assert await _state(test_db_session, export_id) == (status, 0, [])
        assert not (storage.base_dir / prefix).exists()
        assert (tenant_root / prefix / "data/rows.parquet").read_bytes() == b"keep"
        assert (tenant_root / prefix / "files").is_dir()


async def test_a_second_sweep_does_not_walk_old_local_exports(
    terminal_exports, transfer_on, monkeypatch
):
    storage = get_storage()
    root = storage.base_dir / cleanup.EXPORTS_PREFIX
    old = await terminal_exports(128, "expired")
    for export_id in old:
        folder = root / str(export_id)
        (folder / "objects" / "datasets").mkdir(parents=True)
        (folder / "files").mkdir()
    (root / "unknown").mkdir()
    other = storage.base_dir / "tenants" / str(uuid.uuid4()) / cleanup.EXPORTS_PREFIX
    neighbour = other / str(next(iter(old)))
    neighbour.mkdir(parents=True)
    deleted = []
    delete_prefix = export_files.delete_prefix

    async def counted(prefix, *, tenant_id):
        deleted.append(prefix)
        return await delete_prefix(prefix, tenant_id=tenant_id)

    monkeypatch.setattr(export_files, "delete_prefix", counted)
    await cleanup.clean_up_workspace_exports()
    assert set(deleted) == {export_prefix(export_id) for export_id in old}
    deleted.clear()
    await cleanup.clean_up_workspace_exports()

    assert deleted == []
    assert list(root.iterdir()) == [root / "unknown"]
    assert neighbour.is_dir()


async def test_local_pruning_leaves_links_late_writes_and_failed_deletes(
    terminal_exports, transfer_on, monkeypatch
):
    storage = get_storage()
    root = storage.base_dir / cleanup.EXPORTS_PREFIX
    failed, late, linked = await terminal_exports(3, "cancelled")
    for export_id in (failed, late, linked):
        (root / str(export_id) / "data").mkdir(parents=True)
    target = storage.base_dir / "other"
    (target / "datasets").mkdir(parents=True)
    link = root / str(linked) / "objects"
    link.symlink_to(target)
    unknown = link.parent / "unknown"
    unknown.mkdir()
    late_key = f"{export_prefix(late)}data/late.parquet"
    delete_prefix = export_files.delete_prefix

    async def concurrent(prefix, *, tenant_id):
        if prefix == export_prefix(failed):
            raise OSError("listing failed")
        count = await delete_prefix(prefix, tenant_id=tenant_id)
        if prefix == export_prefix(late):
            await storage.put(late_key, b"rows")
        return count

    monkeypatch.setattr(export_files, "delete_prefix", concurrent)
    await cleanup.clean_up_workspace_exports()

    assert (root / str(failed) / "data").is_dir()
    assert await storage.get(late_key) == b"rows"
    assert link.is_symlink() and (target / "datasets").is_dir()
    assert unknown.is_dir()


async def test_the_leftover_pass_handles_more_folders_than_asyncpg_parameters(
    exports,
    admin_auth_header,
    queue,
    test_db_session,
    world,
    terminal_exports,
    transfer_on,
    monkeypatch,
):
    ready = await _ready_id(exports, admin_auth_header, queue, test_db_session, world)
    running = await _with_leftover(
        test_db_session, exports, admin_auth_header, world, "running"
    )
    retained = {ready, running}
    refused = await terminal_exports(32_768, "refused")
    assert len(refused) == 32_768
    deleted: set[str] = set()

    async def list_export_ids():
        return refused | retained

    async def delete_export_prefix(prefix, *, tenant_id):
        deleted.add(prefix)

    monkeypatch.setattr(cleanup, "get_storage", object)
    monkeypatch.setattr(cleanup, "_ids_in_storage", list_export_ids)
    monkeypatch.setattr(export_files, "delete_prefix", delete_export_prefix)

    await cleanup.clean_up_workspace_exports()

    assert deleted == {export_prefix(export_id) for export_id in refused}


async def test_one_export_that_fails_doesnt_stop_the_rest(
    exports, admin_auth_header, queue, test_db_session, world, transfer_on, monkeypatch
):
    first = await _ready_id(exports, admin_auth_header, queue, test_db_session, world)
    second = await _ready_id(exports, admin_auth_header, queue, test_db_session, world)
    await _expire(test_db_session, first)
    await _expire(test_db_session, second)
    delete_prefix = export_files.delete_prefix

    async def flaky(prefix, *, tenant_id):
        if prefix == export_prefix(first):
            raise OSError("storage down")
        return await delete_prefix(prefix, tenant_id=tenant_id)

    monkeypatch.setattr(export_files, "delete_prefix", flaky)

    await cleanup.clean_up_workspace_exports()

    assert (await _state(test_db_session, first))[:2] != ("expired", 0)
    assert await _state(test_db_session, second) == ("expired", 0, [])


async def test_the_sweep_is_hourly_on_the_ingest_queue():
    periodic = task_app.periodic_registry.periodic_tasks[
        (cleanup.clean_up_workspace_exports.name, "workspace-export-cleanup")
    ]

    assert periodic.cron == "41 * * * *"
    assert cleanup.clean_up_workspace_exports.queue == "ingest"


def test_a_fresh_worker_registers_the_sweep_and_it_does_nothing_while_off():
    script = (
        "import asyncio, sys\n"
        "from app.processing.ingest.tasks import task_app\n"
        "assert 'app.modules.workspace.cleanup' not in sys.modules\n"
        "task_app.perform_import_paths()\n"
        "print(any(k[1] == 'workspace-export-cleanup'"
        " for k in task_app.periodic_registry.periodic_tasks))\n"
        "from app.modules.workspace import cleanup\n"
        "assert not cleanup.WORKSPACE_TRANSFER_ENABLED\n"
        "async def touched():\n"
        "    raise SystemExit('the sweep ran')\n"
        "cleanup.sweep_exports = touched\n"
        "asyncio.run(cleanup.clean_up_workspace_exports())\n"
        "print('quiet')\n"
    )
    backend = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=backend,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip().splitlines()[-2:] == ["True", "quiet"]


async def test_the_leftover_pass_reads_one_page_per_export_folder(
    exports, admin_auth_header, queue, test_db_session, world, transfer_on, monkeypatch
):
    from app.platform.storage import local

    ready = await _ready_id(exports, admin_auth_header, queue, test_db_session, world)
    failed = await _with_leftover(
        test_db_session, exports, admin_auth_header, world, "failed"
    )
    await get_storage().put(f"{export_prefix(failed)}data/more.parquet", b"rows")
    monkeypatch.setattr(local, "_OBJECT_PAGE_SIZE", 1)
    storage = get_storage()
    pages = storage.iter_object_pages
    listed: list[str] = []

    async def counted(prefix, **kwargs):
        async for page in pages(prefix, **kwargs):
            listed.extend(entry.key for entry in page)
            yield page

    monkeypatch.setattr(storage, "iter_object_pages", counted)
    kept = await _state(test_db_session, ready)

    await cleanup.clean_up_workspace_exports()

    assert len(kept[2]) > 1
    assert sum(export_prefix(ready) in key for key in listed) <= 1
    assert (await _state(test_db_session, failed))[2] == []
    assert await _state(test_db_session, ready) == kept


async def test_local_discovery_scans_only_the_export_root_once(tmp_path, monkeypatch):
    from app.platform.storage import local

    storage = local.LocalStorageProvider(str(tmp_path))
    monkeypatch.setattr(cleanup, "get_storage", lambda: storage)
    monkeypatch.setattr(local, "_OBJECT_PAGE_SIZE", 8)
    ids = {uuid.UUID(int=i) for i in range(1, 65)}
    for export_id in ids:
        await storage.put(f"{export_prefix(export_id)}data/one.parquet", b"rows")
    large = tmp_path / export_prefix(uuid.UUID(int=1)) / "data"
    for i in range(256):
        (large / f"{i}.parquet").touch()

    root = tmp_path / cleanup.EXPORTS_PREFIX
    (root / "other").mkdir()
    (root / str(uuid.uuid4())).symlink_to(large)
    (root / str(uuid.uuid4())).touch()
    root_stat = root.stat()
    loop_thread = threading.get_ident()
    scans = []
    scandir = os.scandir

    def counted(path):
        scans.append(
            (os.path.samestat(root_stat, os.stat(path)), threading.get_ident())
        )
        return scandir(path)

    monkeypatch.setattr(os, "scandir", counted)
    found = await cleanup._ids_in_storage()

    assert sum(is_root for is_root, _ in scans) == 1
    assert len(scans) == 1
    assert scans[0][1] != loop_thread
    assert found == ids


async def test_local_discovery_rejects_a_linked_export_root(tmp_path, monkeypatch):
    from app.platform.storage.local import LocalStorageProvider

    storage = LocalStorageProvider(str(tmp_path))
    monkeypatch.setattr(cleanup, "get_storage", lambda: storage)
    assert await cleanup._ids_in_storage() == set()
    await storage.put(f"other/{uuid.uuid4()}/data/one.parquet", b"rows")
    root = tmp_path / cleanup.EXPORTS_PREFIX
    root.parent.mkdir()
    root.symlink_to(tmp_path / "other")

    with pytest.raises(ValueError, match="symlink"):
        await cleanup._ids_in_storage()


async def test_the_leftover_pass_reads_each_azure_page_once(monkeypatch):
    from tests.test_originals_reconcile import OLD, _azure_provider

    ids = {uuid.UUID(int=i) for i in range(1, 9)}
    blobs = {
        f"{export_prefix(export_id)}data/{i}.parquet": OLD
        for export_id in ids
        for i in range(6)
    }
    storage, container = _azure_provider(blobs, page_size=2)
    monkeypatch.setattr(cleanup, "get_storage", lambda: storage)

    assert await cleanup._ids_in_storage() == ids
    assert container.pages_fetched == 24
