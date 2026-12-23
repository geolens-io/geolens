"""The export job end to end: what it writes, and how each other end leaves it.

End-to-end cases run the task against the test database and local storage,
with the transfer capability granted to the admin role.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import os
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pyarrow.parquet as pq
import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncMappingResult

from app.core.db.tenant_session import current_tenant_var
from app.core.permissions import DEFAULT_ROLE_PERMISSIONS, TRANSFER_WORKSPACE
from app.core.tiles3d import TILESET_ENTRY_POINT, tileset_attempt_prefix
from app.core.version import app_version
from app.modules.audit.models import AuditLog
from app.modules.auth.models import ApiKey, Role, User, UserRole
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetRelationship,
    Record,
)
from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.stories.models import Story, StoryAsset
from app.modules.workspace import export_jobs, package as pkg
from app.modules.workspace.checks import check_package
from app.modules.workspace.export_files import export_prefix
from app.modules.workspace.export_request import add_export
from app.modules.workspace.models import WorkspaceExport, WorkspaceExportFile
from app.modules.workspace.server import INSTANCE_ID_KEY, read_instance_id
from app.platform.extensions import WorkspaceTransferRefusal, _extensions
from app.platform.jobs.models import IngestJob
from app.platform.storage.provider import get_storage
from app.platform.storage.reap import delete_prefix
from app.processing.raster.models import DatasetAsset
from tests.factories import create_dataset, create_user, get_user_id

pytestmark = [
    pytest.mark.anyio,
    # One active export per server: these share the worker's database.
    pytest.mark.xdist_group("workspace_export"),
]


# The exports and jobs this module's tests made; other modules' are left alone.
QUEUED: list[tuple[uuid.UUID, uuid.UUID]] = []


def table_name(prefix: str = "wsx") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


async def vector_dataset(
    session,
    owner: uuid.UUID,
    *,
    rows: int = 3,
    title: str = "Export test",
    visibility: str = "private",
    columns: str = "name text, score integer",
    values: str = "'row ' || g, g * 10",
):
    """A dataset with a real table of ``rows`` points."""
    table = table_name()
    await session.execute(
        text(
            f"CREATE TABLE data.{table} (gid serial PRIMARY KEY, {columns}, "
            "geom geometry(Point, 4326))"
        )
    )
    names = ", ".join(c.strip().split(" ")[0] for c in columns.split(","))
    await session.execute(
        text(
            f"INSERT INTO data.{table} ({names}, geom) SELECT {values}, "
            f"ST_SetSRID(ST_MakePoint(g, g), 4326) FROM generate_series(1, {rows}) g"
        )
    )
    await session.commit()
    return await create_dataset(
        session,
        created_by=owner,
        name=title,
        table_name=table,
        visibility=visibility,
        geometry_type="Point",
        record_type="vector_dataset",
    )


async def queue(session, requested_by, selection, *, api_key_id=None, originals=False):
    export, job = add_export(
        session,
        requested_by=requested_by,
        api_key_id=api_key_id,
        selection=selection,
        include_originals=originals,
    )
    await session.flush([job])
    await session.commit()
    QUEUED.append((export.id, job.id))
    return export.id, job.id, job.attempt_id


async def run(ids) -> None:
    export_id, job_id, attempt_id = ids
    await export_jobs.run_workspace_export(
        export_id=str(export_id), job_id=str(job_id), attempt_id=str(attempt_id)
    )


async def state(session, export_id):
    await session.rollback()
    return (
        await session.execute(
            select(WorkspaceExport).where(WorkspaceExport.id == export_id)
        )
    ).scalar_one()


async def job_status(session, job_id) -> str:
    await session.rollback()
    return await session.scalar(select(IngestJob.status).where(IngestJob.id == job_id))


async def stored_under_prefix(export_id) -> list[str]:
    return await get_storage().list(export_prefix(export_id))


async def test_failed_worker_cleanup_ignores_stray_single_tenant_context(
    tmp_path, monkeypatch
):
    from app.core import db
    from app.platform.storage import provider
    from app.platform.storage.local import LocalStorageProvider

    storage = LocalStorageProvider(str(tmp_path))
    monkeypatch.setattr(provider, "_storage", storage)
    ids = export_jobs._Ids(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    key = export_prefix(ids.export) + "workspace.json"
    tenant_id = str(uuid.uuid4())
    neighbour = f"tenants/{tenant_id}/{key}"
    await storage.put(key, b"partial package")
    await storage.put(neighbour, b"keep")

    @contextlib.asynccontextmanager
    async def failed_session():
        yield AsyncMock(scalar=AsyncMock(return_value="failed"))

    monkeypatch.setattr(db, "async_session", failed_session)
    token = current_tenant_var.set(tenant_id)
    try:
        await export_jobs._remove_written(ids)
    finally:
        current_tenant_var.reset(token)

    assert not await storage.exists(key)
    assert await storage.get(neighbour) == b"keep"


async def read_package(session, export_id) -> dict[str, bytes]:
    """Every file of a finished export, by path, read as a download would."""
    rows = (
        await session.scalars(
            select(WorkspaceExportFile)
            .where(WorkspaceExportFile.export_id == export_id)
            .order_by(WorkspaceExportFile.position)
        )
    ).all()
    files = {}
    for row in rows:
        chunks = [c async for c in get_storage().get_stream(row.storage_key)]
        files[row.path] = b"".join(chunks)
    return files


def check(files: dict[str, bytes]):
    """Parse and check a package as an importer would; returns (manifest, objects)."""
    manifest, unknown = pkg.parse_manifest(files[pkg.MANIFEST_PATH])
    assert unknown == []
    objects = {}
    for entry in manifest.files:
        if pkg.check_path(entry.path) in pkg._OBJECT_MODELS:
            objects[entry.path], _ = pkg.parse_object(
                entry, files[entry.path], manifest
            )
    report = objects["report.json"]
    assert check_package(manifest, objects, left_out=pkg.left_out_ids(report)) == []
    return manifest, objects


def every_byte(files: dict[str, bytes]) -> bytes:
    """The package with Parquet and ZIP contents unpacked."""
    out = []
    for path, data in files.items():
        out.append(data)
        if path.endswith(".parquet"):
            table = pq.read_table(io.BytesIO(data))
            out.append(str(table.to_pylist()).encode())
        elif data[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                out += [archive.read(name) for name in archive.namelist()]
    return b"\n".join(out)


@contextlib.asynccontextmanager
async def made_here(test_db_session, monkeypatch):
    """The admin's id, with the capability granted; removes what tests made."""
    monkeypatch.setitem(DEFAULT_ROLE_PERMISSIONS["admin"], TRANSFER_WORKSPACE, True)
    admin = await get_user_id(test_db_session, "admin")
    made: dict[str, list] = {"datasets": [], "maps": [], "stories": []}
    try:
        yield admin, made
    finally:
        await _remove(test_db_session, made)


async def _remove(test_db_session, made) -> None:
    await test_db_session.rollback()
    for export_id, job_id in QUEUED:
        await delete_prefix(export_prefix(export_id), tenant_id=None)
        await test_db_session.execute(
            delete(WorkspaceExport).where(WorkspaceExport.id == export_id)
        )
        await test_db_session.execute(delete(IngestJob).where(IngestJob.id == job_id))
    QUEUED.clear()
    for story_id in made["stories"]:
        await test_db_session.execute(delete(Story).where(Story.id == story_id))
    for map_id in made["maps"]:
        await test_db_session.execute(delete(Map).where(Map.id == map_id))
    await test_db_session.execute(
        text(
            "DELETE FROM catalog.vrt_source_links WHERE vrt_dataset_id = ANY(:ids) "
            "OR source_dataset_id = ANY(:ids)"
        ),
        {"ids": made["datasets"]},
    )
    for dataset_id in made["datasets"]:
        dataset = await test_db_session.get(Dataset, dataset_id)
        if dataset is None:
            continue
        await test_db_session.execute(
            text(f'DROP TABLE IF EXISTS data."{dataset.table_name}" CASCADE')
        )
        record_id = dataset.record_id
        await test_db_session.delete(dataset)
        await test_db_session.flush()
        await test_db_session.execute(delete(Record).where(Record.id == record_id))
    await test_db_session.commit()


@pytest.fixture
async def world(test_db_session, monkeypatch):
    async with made_here(test_db_session, monkeypatch) as made:
        yield made


async def small_workspace(session, admin, made) -> tuple[Dataset, Map, Story]:
    dataset = await vector_dataset(session, admin)
    made["datasets"].append(dataset.id)
    map_ = Map(name="Export map", created_by=admin, visibility="private")
    session.add(map_)
    await session.flush()
    session.add(
        MapLayer(
            map_id=map_.id,
            dataset_id=dataset.id,
            sort_order=0,
            paint={},
            layout={},
        )
    )
    story = Story(
        title="Export story",
        created_by=admin,
        draft={"chapters": [{"scene": {"map_id": str(map_.id)}}]},
    )
    session.add(story)
    await session.commit()
    made["maps"].append(map_.id)
    made["stories"].append(story.id)
    return dataset, map_, story


async def audit_actions(session, export_id) -> list[str]:
    await session.rollback()
    return list(
        await session.scalars(
            select(AuditLog.action)
            .where(AuditLog.resource_id == str(export_id))
            .order_by(AuditLog.created_at)
        )
    )


async def test_a_story_alone_exports_a_package_that_checks(
    world, test_db_session, monkeypatch
):
    admin, made = world
    dataset, map_, story = await small_workspace(test_db_session, admin, made)
    dataset_id, map_id, story_id = dataset.id, map_.id, story.id
    ids = await queue(test_db_session, admin, [story_id])
    staging = Path(export_jobs.settings.upload_staging_dir)
    contents = set(staging.iterdir())
    real_writer = pq.ParquetWriter
    streams = []

    def open_writer(target, *args, **kwargs):
        writer = real_writer(target, *args, **kwargs)
        streams.append(target)
        assert set(staging.iterdir()) == contents
        info = os.fstat(target.fileno())
        assert info.st_dev == staging.stat().st_dev and info.st_nlink == 0
        return writer

    monkeypatch.setattr(pq, "ParquetWriter", open_writer)
    await run(ids)
    assert len(streams) == 1 and streams[0].closed

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("ready", None)
    assert export.started_at is not None and export.expires_at is not None
    assert await job_status(test_db_session, ids[1]) == "complete"
    files = await read_package(test_db_session, ids[0])
    assert list(files)[-1] == pkg.MANIFEST_PATH
    manifest, objects = check(files)
    assert manifest.generator.geolens == app_version() != "unknown"
    assert manifest.generator.postgis == await test_db_session.scalar(
        text("SELECT postgis_lib_version()")
    )
    assert {str(entry.path) for entry in manifest.files} >= {
        f"objects/datasets/{dataset_id}.json",
        f"objects/maps/{map_id}.json",
        f"objects/stories/{story_id}.json",
        f"data/{dataset_id}.parquet",
        "report.json",
    }
    path = f"data/{dataset_id}.parquet"
    entry = next(e for e in manifest.files if e.path == path)
    assert entry.sha256 == hashlib.sha256(files[path]).hexdigest()
    assert entry.size == len(files[path])
    table = pq.read_table(io.BytesIO(files[path]))
    assert table.column("gid").to_pylist() == [1, 2, 3]
    assert table.column("name").to_pylist() == ["row 1", "row 2", "row 3"]
    obj = objects[f"objects/datasets/{dataset_id}.json"]
    instance = await read_instance_id(test_db_session)
    assert [(e.instance_id, e.id) for e in obj.lineage] == [(instance, dataset_id)]
    assert obj.table.key == "gid" and obj.table.sequence == 3
    assert await audit_actions(test_db_session, ids[0]) == [
        "workspace_export.started",
        "workspace_export.finished",
    ]


@pytest.mark.parametrize("error", [ConnectionError, asyncio.CancelledError])
async def test_a_lost_final_commit_ack_keeps_the_ready_package(
    world, test_db_session, monkeypatch, error
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    ids = await queue(test_db_session, admin, [dataset.id])
    emit = export_jobs.audit_emit_required
    committed = False

    async def lose_final_ack(session, event):
        await emit(session, event)
        if event.action == "workspace_export.finished":
            commit = session.commit

            async def commit_then_raise():
                nonlocal committed
                await commit()
                committed = True
                raise error

            monkeypatch.setattr(session, "commit", commit_then_raise)

    monkeypatch.setattr(export_jobs, "audit_emit_required", lose_final_ack)
    if error is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await run(ids)
    else:
        await run(ids)

    assert committed
    assert (await state(test_db_session, ids[0])).status == "ready"
    assert await job_status(test_db_session, ids[1]) == "complete"
    files = await read_package(test_db_session, ids[0])
    manifest, _ = check(files)
    for entry in manifest.files:
        assert hashlib.sha256(files[entry.path]).hexdigest() == entry.sha256


async def test_a_package_with_nothing_to_report_still_has_a_report(
    world, test_db_session
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    files = await read_package(test_db_session, ids[0])
    _manifest, objects = check(files)
    codes = {entry.code for entry in objects["report.json"].entries}
    assert codes == {"not_carried", "originals_skipped"}


class _Refuses:
    async def review(self, db, request):
        if request.phase == "start":
            return WorkspaceTransferRefusal("not_approved", "Ask first.")
        return None


async def test_refused_at_start_leaves_refused_and_reads_nothing(
    world, test_db_session, monkeypatch
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    dataset_id = dataset.id
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", _Refuses())
    read = []
    monkeypatch.setattr(export_jobs, "read_catalog", lambda *_: read.append(1))
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert export.status == "refused" and export.started_at is None
    assert export.refusal["code"] == "not_approved"
    assert await job_status(test_db_session, ids[1]) == "failed"
    assert read == []
    assert await stored_under_prefix(ids[0]) == []
    assert await audit_actions(test_db_session, ids[0]) == ["workspace_export.refused"]

    monkeypatch.undo()
    monkeypatch.setitem(DEFAULT_ROLE_PERMISSIONS["admin"], TRANSFER_WORKSPACE, True)
    again = await queue(test_db_session, admin, [dataset_id])
    await run(again)
    assert (await state(test_db_session, again[0])).status == "ready"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("settle", "failed"),
        ("commit", "failed"),
        ("lost_ack", "refused"),
        ("after_cancel", "cancelled"),
    ],
)
async def test_refusal_settlement_failure_ends_only_an_active_export(
    world, test_db_session, monkeypatch, failure, expected
):
    admin, made = world
    dataset = await create_dataset(test_db_session, created_by=admin)
    made["datasets"].append(dataset.id)
    ids = await queue(test_db_session, admin, [dataset.id])
    settle = export_jobs.settle_refused_export

    async def interrupted(session, refusal, **kwargs):
        if failure == "after_cancel":
            await cancel_job(ids[1], admin)
        if failure in ("settle", "after_cancel"):
            raise ConnectionError
        await settle(session, refusal, **kwargs)
        commit = session.commit

        async def interrupted_commit():
            monkeypatch.setattr(session, "commit", commit)
            if failure == "lost_ack":
                await commit()
            raise ConnectionError

        monkeypatch.setattr(session, "commit", interrupted_commit)

    monkeypatch.setitem(_extensions, "workspace_transfer_policy", _Refuses())
    monkeypatch.setattr(export_jobs, "settle_refused_export", interrupted)
    write = AsyncMock()
    monkeypatch.setattr(export_jobs, "_export", write)
    await run(ids)

    write.assert_not_awaited()
    export = await state(test_db_session, ids[0])
    assert export.status == expected
    if expected == "refused":
        assert export.refusal["code"] == "not_approved"
    assert await job_status(test_db_session, ids[1]) == (
        "cancelled" if expected == "cancelled" else "failed"
    )


async def test_approval_counts_unpublished_datasets_as_private_to_other_owners(
    world, test_db_session, monkeypatch, client, admin_auth_header
):
    admin, made = world
    _, other_id = await create_user(client, admin_auth_header, "editor")
    other = uuid.UUID(other_id)
    for owner, visibility, status in (
        (other, "public", "draft"),
        (other, "public", "published"),
        (other, "private", "published"),
        (admin, "public", "draft"),
    ):
        dataset = await create_dataset(
            test_db_session,
            created_by=owner,
            visibility=visibility,
            record_status=status,
        )
        made["datasets"].append(dataset.id)
    counts = []

    class Policy:
        async def review(self, db, request):
            counts.append((request.owned_by_others, request.private_to_others))
            return WorkspaceTransferRefusal("not_approved", "Ask first.")

    monkeypatch.setitem(_extensions, "workspace_transfer_policy", Policy())
    ids = await queue(test_db_session, admin, made["datasets"])
    await run(ids)
    assert counts == [(3, 2)]


async def test_approval_counts_unpublished_stories_as_private_to_other_owners(
    world, test_db_session, monkeypatch, client, admin_auth_header
):
    admin, made = world
    _, other_id = await create_user(client, admin_auth_header, "editor")
    other = uuid.UUID(other_id)
    published_at = datetime.now(UTC)
    for owner, visibility, stamp in (
        (other, "public", None),
        (other, "public", published_at),
        (other, "private", published_at),
        (admin, "public", None),
    ):
        story = Story(
            title="Export story",
            created_by=owner,
            visibility=visibility,
            draft={"chapters": []},
            published={"chapters": []} if stamp else None,
            published_at=stamp,
        )
        test_db_session.add(story)
        await test_db_session.flush()
        made["stories"].append(story.id)
    counts = []

    class Policy:
        async def review(self, db, request):
            counts.append((request.owned_by_others, request.private_to_others))
            return WorkspaceTransferRefusal("not_approved", "Ask first.")

    monkeypatch.setitem(_extensions, "workspace_transfer_policy", Policy())
    draft, published, private, own = made["stories"]
    for selection in ([draft, own], [published], [private]):
        ids = await queue(test_db_session, admin, selection)
        await run(ids)
    assert counts == [(1, 1), (1, 0), (1, 1)]


async def test_start_uses_a_fresh_transaction_and_current_roles_after_estimation(
    world, test_db_session, monkeypatch, client, admin_auth_header
):
    _, made = world
    _, user_id = await create_user(client, admin_auth_header, "admin")
    owner = uuid.UUID(user_id)
    dataset = await vector_dataset(test_db_session, owner)
    made["datasets"].append(dataset.id)
    ids = await queue(test_db_session, owner, [dataset.id])
    estimate = export_jobs.estimate
    transfer_roles = export_jobs.transfer_roles
    reviews = []
    estimated_at = None
    initial = None

    async def check_roles(db, *args):
        nonlocal initial
        roles = await transfer_roles(db, *args)
        if initial is None:
            initial = db.get_transaction()
        return roles

    async def estimate_and_add_role(reader, *args, **kwargs):
        nonlocal estimated_at
        assert initial is not None and not initial.is_active
        cost = await estimate(reader, *args, **kwargs)
        viewer = await test_db_session.scalar(
            select(Role.id).where(Role.name == "viewer")
        )
        test_db_session.add(UserRole(user_id=owner, role_id=viewer))
        await test_db_session.commit()
        estimated_at = await reader.scalar(text("SELECT clock_timestamp()"))
        return cost

    class Policy:
        async def review(self, db, request):
            started = await db.scalar(text("SELECT transaction_timestamp()"))
            row = await db.get(WorkspaceExport, request.transfer_id)
            assert row.status == "running" and row.started_at == started
            reviews.append((started, request.stage, request.roles))

    monkeypatch.setattr(export_jobs, "transfer_roles", check_roles)
    monkeypatch.setattr(export_jobs, "estimate", estimate_and_add_role)
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", Policy())
    await run(ids)

    export = await state(test_db_session, ids[0])
    assert export.status == "ready"
    assert export.started_at >= estimated_at
    assert reviews == [(export.started_at, "export.start", {"admin", "viewer"})]


@pytest.mark.parametrize(
    "change",
    [
        "selection",
        "include_originals",
        "api_key_id",
        "requested_by",
        "revoke",
        "attempt",
    ],
)
async def test_a_change_during_estimation_prevents_start(
    world, test_db_session, monkeypatch, change
):
    from tests.factories import stored_api_key

    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    owner = await test_db_session.get(User, admin)
    key = await stored_api_key(test_db_session, owner, scope="full")
    ids = await queue(test_db_session, admin, [dataset.id], api_key_id=key.id)
    estimate = export_jobs.estimate
    changed = False

    async def estimate_and_change(reader, *args, **kwargs):
        nonlocal changed
        cost = await estimate(reader, *args, **kwargs)
        if change == "revoke":
            stmt = update(ApiKey).where(ApiKey.id == key.id).values(is_active=False)
        elif change == "attempt":
            stmt = (
                update(IngestJob)
                .where(IngestJob.id == ids[1])
                .values(attempt_id=uuid.uuid4())
            )
        else:
            stmt = (
                update(WorkspaceExport)
                .where(WorkspaceExport.id == ids[0])
                .values({change: True if change == "include_originals" else None})
            )
        result = await test_db_session.execute(stmt)
        await test_db_session.commit()
        changed = result.rowcount == 1
        return cost

    review = AsyncMock(return_value=None)
    read = AsyncMock()
    monkeypatch.setattr(export_jobs, "estimate", estimate_and_change)
    monkeypatch.setattr(export_jobs, "review_transfer", review)
    monkeypatch.setattr(export_jobs, "read_catalog", read)
    await run(ids)

    assert changed
    review.assert_not_awaited()
    read.assert_not_awaited()
    export = await state(test_db_session, ids[0])
    assert export.started_at is None
    if change == "attempt":
        assert export.status == "queued"
        assert await job_status(test_db_session, ids[1]) == "running"
        assert await audit_actions(test_db_session, ids[0]) == []
    else:
        assert export.status == "failed"
        if change == "revoke":
            assert export.error_code == "requester_not_allowed"
        assert await job_status(test_db_session, ids[1]) == "failed"


async def test_export_uses_the_dataset_snapshot_seen_by_approval(
    world, test_db_session, monkeypatch, client, admin_auth_header
):
    admin, made = world
    _, other_id = await create_user(client, admin_auth_header, "editor")
    dataset = await vector_dataset(
        test_db_session, uuid.UUID(other_id), visibility="public"
    )
    dataset_id, record_id = dataset.id, dataset.record_id
    made["datasets"].append(dataset_id)
    reviews = []

    class Policy:
        async def review(self, db, request):
            reviews.append(
                (request.phase, request.owned_by_others, request.private_to_others)
            )
            # A separate editor withdraws the dataset while approval is pending.
            await test_db_session.execute(
                update(Record)
                .where(Record.id == record_id)
                .values(record_status="draft")
            )
            await test_db_session.commit()
            return None

    monkeypatch.setitem(_extensions, "workspace_transfer_policy", Policy())
    ids = await queue(test_db_session, admin, [dataset_id])
    await run(ids)

    assert reviews == [("start", 1, 0)]
    assert (await state(test_db_session, ids[0])).status == "ready"
    assert (
        await test_db_session.scalar(
            select(Record.record_status).where(Record.id == record_id)
        )
        == "draft"
    )
    _, objects = check(await read_package(test_db_session, ids[0]))
    assert (
        objects[f"objects/datasets/{dataset_id}.json"].intended.record_status
        == "published"
    )


async def _commits_in_sql(db):
    await db.execute(text("COMMIT"))


async def _commits_under_a_savepoint(db):
    async with db.begin_nested():
        await db.commit()


async def _commits_after_a_linked_row(db, export_id):
    await db.execute(
        text("INSERT INTO public.wsx_policy_notes (export_id) VALUES (:id)"),
        {"id": export_id},
    )
    await db.execute(text("COMMIT"))


class _Commits:
    def __init__(self, how):
        self.how = how

    async def review(self, db, request):
        if self.how is _commits_after_a_linked_row:
            await self.how(db, request.transfer_id)
        else:
            await self.how(db)
        return None


@pytest.mark.parametrize(
    "how", [_commits_in_sql, _commits_under_a_savepoint, _commits_after_a_linked_row]
)
async def test_a_policy_that_commits_at_start_is_a_refusal(
    world, test_db_session, monkeypatch, how
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    dataset_id = dataset.id
    await test_db_session.execute(
        text(
            "CREATE TABLE public.wsx_policy_notes (export_id uuid NOT NULL "
            "REFERENCES catalog.workspace_exports (id) ON DELETE CASCADE)"
        )
    )
    await test_db_session.commit()
    try:
        before = (
            await test_db_session.execute(
                select(WorkspaceExport.id).where(
                    WorkspaceExport.started_at.is_not(None)
                )
            )
        ).all()
        monkeypatch.setitem(_extensions, "workspace_transfer_policy", _Commits(how))
        ids = await queue(test_db_session, admin, [dataset.id])

        await run(ids)

        export = await state(test_db_session, ids[0])
        assert export.status == "refused" and export.started_at is None
        assert await job_status(test_db_session, ids[1]) == "failed"
        after = (
            await test_db_session.execute(
                select(WorkspaceExport.id).where(
                    WorkspaceExport.started_at.is_not(None)
                )
            )
        ).all()
        assert after == before
        assert await stored_under_prefix(ids[0]) == []

        monkeypatch.delitem(_extensions, "workspace_transfer_policy")
        again = await queue(test_db_session, admin, [dataset_id])
        await run(again)
        assert (await state(test_db_session, again[0])).status == "ready"
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text("DROP TABLE public.wsx_policy_notes"))
        await test_db_session.commit()


async def test_a_disabled_account_fails_before_anything_is_read(
    world, test_db_session, monkeypatch, client, admin_auth_header
):
    _admin, made = world
    _headers, other = await create_user(client, admin_auth_header, "admin")
    other = uuid.UUID(other)
    dataset = await vector_dataset(test_db_session, other)
    made["datasets"].append(dataset.id)
    read = []
    monkeypatch.setattr(export_jobs, "estimate", lambda *a, **k: read.append(1))
    ids = await queue(test_db_session, other, [dataset.id])
    await test_db_session.execute(
        update(User)
        .where(User.id == other)
        .values(is_active=False, status="deactivated")
    )
    await test_db_session.commit()

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "requester_not_allowed")
    assert export.started_at is None and read == []
    assert await job_status(test_db_session, ids[1]) == "failed"


async def test_an_account_that_lost_the_role_fails(world, test_db_session, monkeypatch):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    ids = await queue(test_db_session, admin, [dataset.id])
    monkeypatch.setitem(DEFAULT_ROLE_PERMISSIONS["admin"], TRANSFER_WORKSPACE, False)

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert export.error_code == "requester_not_allowed"


async def test_a_revoked_key_fails(world, test_db_session):
    from tests.factories import stored_api_key

    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    owner = await test_db_session.get(User, admin)
    key = await stored_api_key(test_db_session, owner, scope="full")
    ids = await queue(test_db_session, admin, [dataset.id], api_key_id=key.id)
    await test_db_session.execute(
        update(ApiKey).where(ApiKey.id == key.id).values(is_active=False)
    )
    await test_db_session.commit()

    await run(ids)

    assert (await state(test_db_session, ids[0])).error_code == "requester_not_allowed"


async def test_an_attempt_that_lost_the_job_commits_nothing(world, test_db_session):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    export_id, job_id, attempt_id = await queue(test_db_session, admin, [dataset.id])

    await run((export_id, job_id, uuid.uuid4()))

    export = await state(test_db_session, export_id)
    assert export.status == "queued" and export.started_at is None
    assert await audit_actions(test_db_session, export_id) == []
    await run((export_id, job_id, attempt_id))
    assert (await state(test_db_session, export_id)).status == "ready"


async def cancel_job(job_id, admin):
    from app.core.db import async_session
    from app.platform.jobs import ledger

    async with async_session() as other:
        job = await other.get(IngestJob, job_id)
        await ledger.cancel(other, job, actor=admin)
        await other.commit()


@pytest.mark.parametrize(
    ("owner", "operation"),
    [
        (export_jobs.Files, "write_local"),
        (export_jobs, "relationship_counts"),
        (export_jobs.Files, "write_bytes"),
    ],
    ids=["table", "relationship", "object"],
)
async def test_a_cancel_stops_before_the_next_unit(
    world, test_db_session, monkeypatch, owner, operation
):
    admin, made = world
    first = await vector_dataset(test_db_session, admin)
    second = await vector_dataset(test_db_session, admin)
    made["datasets"] += [first.id, second.id]
    first_id = first.id
    if operation == "relationship_counts":
        for source, target in ((first, second), (second, first)):
            test_db_session.add(
                DatasetRelationship(
                    source_dataset_id=source.record_id,
                    target_dataset_id=target.record_id,
                    source_column="score",
                )
            )
    ids = await queue(test_db_session, admin, [first.id, second.id])
    if operation == "write_local":
        reads = AsyncMock(wraps=export_jobs.export_table)
        monkeypatch.setattr(export_jobs, "export_table", reads)
    real = getattr(owner, operation)
    calls = 0

    async def cancel_after_one(*args, **kwargs):
        nonlocal calls
        result = await real(*args, **kwargs)
        if operation == "write_local" and kwargs["role"] != "features":
            return result
        calls += 1
        if calls == 1:
            await cancel_job(ids[1], admin)
        return result

    monkeypatch.setattr(owner, operation, cancel_after_one)

    await run(ids)

    if operation == "write_local":
        assert reads.await_count == 1
    assert calls == 1
    export = await state(test_db_session, ids[0])
    assert export.status not in ("ready", "running", "queued")
    assert await job_status(test_db_session, ids[1]) == "cancelled"
    assert await stored_under_prefix(ids[0]) == []
    again = await queue(test_db_session, admin, [first_id])
    await run(again)
    assert (await state(test_db_session, again[0])).status == "ready"


async def test_a_cancelled_task_leaves_failed_and_nothing_stored(
    world, test_db_session, monkeypatch
):
    admin, made = world
    first = await vector_dataset(test_db_session, admin)
    second = await vector_dataset(test_db_session, admin)
    made["datasets"] += [first.id, second.id]
    first_id = first.id
    ids = await queue(test_db_session, admin, [first.id, second.id])
    real = export_jobs.export_table
    calls: list = []

    async def shut_down_on_the_second(snapshot_id, plan, checker, path):
        calls.append(path)
        if len(calls) == 2:
            raise asyncio.CancelledError
        return await real(snapshot_id, plan, checker, path)

    monkeypatch.setattr(export_jobs, "export_table", shut_down_on_the_second)

    with pytest.raises(asyncio.CancelledError):
        await run(ids)
    assert len(calls) == 2 and all(stream.closed for stream in calls)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "export_failed")
    assert await job_status(test_db_session, ids[1]) == "failed"
    assert await stored_under_prefix(ids[0]) == []
    again = await queue(test_db_session, admin, [first_id])
    await run(again)
    assert (await state(test_db_session, again[0])).status == "ready"


async def test_an_unwritable_started_row_means_nothing_is_read(
    world, test_db_session, monkeypatch
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    read = []
    monkeypatch.setattr(export_jobs, "read_catalog", lambda *_: read.append(1))
    real = export_jobs.audit_emit_required

    async def lose_started(session, event):
        if event.action == "workspace_export.started":
            raise RuntimeError("the audit table is gone")
        await real(session, event)

    monkeypatch.setattr(export_jobs, "audit_emit_required", lose_started)
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "export_failed")
    assert export.started_at is None and read == []


async def test_rows_with_a_coordinate_system_that_differs_from_the_catalog_fail(
    world, test_db_session
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin, title="Survey sites")
    made["datasets"].append(dataset.id)
    dataset.srid = 3857
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "mixed_srid")
    assert export.error_message == (
        "The geometry column for 'Survey sites' uses more than one coordinate system "
        "or differs from the coordinate system registered in the catalog. Make sure "
        "the column uses a single coordinate system that matches the catalog, then "
        "run the export again."
    )
    assert await stored_under_prefix(ids[0]) == []


async def test_a_deleted_file_fails_with_file_gone(world, test_db_session):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    story = Story(title="Pictures", created_by=admin, draft={"chapters": []})
    test_db_session.add(story)
    await test_db_session.flush()
    test_db_session.add(
        StoryAsset(
            story_id=story.id,
            storage_key=f"stories/{story.id}/gone.png",
            byte_size=4,
            width=1,
            height=1,
            created_by=admin,
        )
    )
    await test_db_session.commit()
    made["stories"].append(story.id)
    ids = await queue(test_db_session, admin, [story.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "file_gone")
    assert await stored_under_prefix(ids[0]) == []


async def test_a_tileset_missing_its_entry_point_fails_even_with_tiles(
    world, test_db_session
):
    admin, made = world
    dataset = await create_dataset(
        test_db_session, created_by=admin, record_type="tiles3d_dataset"
    )
    made["datasets"].append(dataset.id)
    prefix = tileset_attempt_prefix(dataset.id, uuid.uuid4())
    test_db_session.add(
        DatasetAsset(
            dataset_id=dataset.id, key="tileset", href=prefix + TILESET_ENTRY_POINT
        )
    )
    await get_storage().put(prefix + "tile.b3dm", b"tile")
    await get_storage().put(prefix + "child/tileset.json", b"{}")
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "file_gone")
    assert await stored_under_prefix(ids[0]) == []


async def test_a_cancel_stops_before_reading_the_next_story_image(
    world, test_db_session, monkeypatch
):
    admin, made = world
    _, _, story = await small_workspace(test_db_session, admin, made)
    storage = get_storage()
    for name in ("one.png", "two.png"):
        key = f"stories/{story.id}/{name}"
        await storage.put(key, b"data")
        test_db_session.add(
            StoryAsset(
                story_id=story.id,
                storage_key=key,
                byte_size=4,
                width=1,
                height=1,
                created_by=admin,
            )
        )
    ids = await queue(test_db_session, admin, [story.id])
    stream = storage.get_stream
    reads = []

    async def cancel_after_one(key):
        reads.append(key)
        async for chunk in stream(key):
            yield chunk
        if len(reads) == 1:
            await cancel_job(ids[1], admin)

    monkeypatch.setattr(storage, "get_stream", cancel_after_one)
    await run(ids)

    assert len(reads) == 1
    assert (await state(test_db_session, ids[0])).status == "cancelled"
    assert await stored_under_prefix(ids[0]) == []


async def test_the_instance_id_is_stored_once(world, test_db_session):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    dataset_id = dataset.id
    for _ in range(2):
        ids = await queue(test_db_session, admin, [dataset_id])
        await run(ids)
    files = await read_package(test_db_session, ids[0])
    manifest, _ = check(files)
    stored = await test_db_session.scalar(
        text("SELECT count(*) FROM catalog.app_settings WHERE key = :k"),
        {"k": INSTANCE_ID_KEY},
    )
    assert stored == 1
    assert manifest.source.instance_id == await read_instance_id(test_db_session)


@pytest.mark.parametrize(
    "change",
    ["revoked", "deleted", "expired", "read_only", "other_account", "old_epoch"],
)
async def test_a_key_that_no_longer_works_fails(
    world, test_db_session, client, admin_auth_header, change
):
    from tests.factories import stored_api_key

    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    owner_id = admin
    if change == "other_account":
        _headers, other = await create_user(client, admin_auth_header, "admin")
        owner_id = uuid.UUID(other)
    owner = await test_db_session.get(User, owner_id)
    scope = "read_only" if change == "read_only" else "full"
    key = await stored_api_key(test_db_session, owner, scope=scope)
    ids = await queue(test_db_session, admin, [dataset.id], api_key_id=key.id)
    where = ApiKey.id == key.id
    if change == "deleted":
        await test_db_session.execute(delete(ApiKey).where(where))
    elif change in ("revoked", "expired", "old_epoch"):
        values = {
            "revoked": {"is_active": False},
            "expired": {"expires_at": text("now() - interval '1 minute'")},
            "old_epoch": {"key_epoch": ApiKey.key_epoch - 1},
        }[change]
        await test_db_session.execute(update(ApiKey).where(where).values(**values))
    await test_db_session.commit()
    try:
        await run(ids)
        export = await state(test_db_session, ids[0])
        assert export.error_code == "requester_not_allowed"
    finally:
        await test_db_session.execute(delete(ApiKey).where(where))
        await test_db_session.commit()


async def test_a_live_full_key_of_the_account_runs(world, test_db_session):
    from tests.factories import stored_api_key

    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    owner = await test_db_session.get(User, admin)
    key = await stored_api_key(test_db_session, owner, scope="full")
    ids = await queue(test_db_session, admin, [dataset.id], api_key_id=key.id)
    try:
        await run(ids)
        assert (await state(test_db_session, ids[0])).status == "ready"
    finally:
        await test_db_session.execute(delete(ApiKey).where(ApiKey.id == key.id))
        await test_db_session.commit()


@pytest.mark.parametrize(
    "how", [_commits_in_sql, _commits_under_a_savepoint, _commits_after_a_linked_row]
)
async def test_a_policy_that_commits_at_request_is_a_refusal(
    world, test_db_session, monkeypatch, how
):
    from functools import partial

    from app.modules.workspace.approval import review_transfer
    from app.modules.workspace.export_request import (
        estimate,
        policy_request,
        resolve_scope,
        settle_refused_export,
    )

    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    dataset_id = dataset.id
    await test_db_session.execute(
        text(
            "CREATE TABLE public.wsx_policy_notes (export_id uuid NOT NULL "
            "REFERENCES catalog.workspace_exports (id) ON DELETE CASCADE)"
        )
    )
    await test_db_session.commit()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", _Commits(how))
    started = select(WorkspaceExport.id).where(WorkspaceExport.started_at.is_not(None))
    try:
        before = (await test_db_session.execute(started)).all()
        from app.core.db import async_session

        async with async_session() as db:
            export, job = add_export(
                db,
                requested_by=admin,
                api_key_id=None,
                selection=[dataset_id],
                include_originals=False,
            )
            ids = (export.id, job.id, job.attempt_id)
            QUEUED.append(ids[:2])
            await db.flush([job])
            await db.flush()
            scope = await resolve_scope(db, [dataset_id])
            cost = await estimate(db, scope, include_originals=False)
            request = await policy_request(
                db, export, cost, phase="request", roles=frozenset({"admin"})
            )
            refusal = await review_transfer(
                db,
                request,
                after_refusal=partial(
                    settle_refused_export,
                    export_id=ids[0],
                    job_id=ids[1],
                    attempt_id=ids[2],
                ),
            )
        assert refusal is not None
        # The refusal rolls back the request's transaction. Only a policy
        # whose COMMIT got through leaves the rows, and then they are settled.
        await test_db_session.rollback()
        export = await test_db_session.get(WorkspaceExport, ids[0])
        if export is not None:
            assert export.status == "refused" and export.started_at is None
            assert await job_status(test_db_session, ids[1]) == "failed"
        else:
            assert await job_status(test_db_session, ids[1]) is None

        assert (await test_db_session.execute(started)).all() == before

        monkeypatch.delitem(_extensions, "workspace_transfer_policy")
        again = await queue(test_db_session, admin, [dataset_id])
        await run(again)
        assert (await state(test_db_session, again[0])).status == "ready"
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text("DROP TABLE public.wsx_policy_notes"))
        await test_db_session.commit()


@pytest.mark.parametrize(
    "limit, code",
    [
        (("MAX_FILES", 3), "too_large"),
        (("MAX_FILES", 7), "too_large"),
        (("MAX_OBJECT_BYTES", 10), "too_large"),
        (("MAX_OBJECTS_BYTES", 1000), "too_large"),
        (("check_package", None), "package_invalid"),
    ],
)
async def test_a_package_past_a_limit_fails_and_stores_nothing(
    world, test_db_session, monkeypatch, limit, code
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    name, value = limit
    if name == "check_package":
        monkeypatch.setattr(
            export_jobs,
            "check_package",
            lambda *a, **k: [pkg.PackageError("missing_reference", "x", path="p")],
        )
    else:
        monkeypatch.setattr(pkg, name, value)
    read = AsyncMock(wraps=export_jobs.read_catalog)
    monkeypatch.setattr(export_jobs, "read_catalog", read)
    exported = []
    real_export_table = export_jobs.export_table

    async def counted(*args, **kwargs):
        exported.append(1)
        return await real_export_table(*args, **kwargs)

    monkeypatch.setattr(export_jobs, "export_table", counted)
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", code)
    assert await stored_under_prefix(ids[0]) == []
    if name == "MAX_FILES":
        read.assert_not_awaited()
    assert exported == ([] if name == "MAX_FILES" else [1])


async def test_an_oversize_catalog_stops_reading_stories(
    world, test_db_session, monkeypatch
):
    admin, made = world
    stories = [
        Story(title="Story", created_by=admin, draft={"text": "x" * 6000})
        for _ in range(20)
    ]
    test_db_session.add_all(stories)
    await test_db_session.flush()
    made["stories"].extend(story.id for story in stories)
    ids = await queue(test_db_session, admin, made["stories"])
    monkeypatch.setattr(pkg, "MAX_OBJECTS_BYTES", 12_000)
    read = []
    next_row = AsyncMappingResult.__anext__

    async def count_stories(result):
        row = await next_row(result)
        if "draft" in row:
            read.append(row["id"])
        return row

    monkeypatch.setattr(AsyncMappingResult, "__anext__", count_stories)
    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "too_large")
    assert 0 < len(read) < len(stories)
    assert await stored_under_prefix(ids[0]) == []


@pytest.mark.parametrize(
    ("limit", "size", "built"),
    [
        ("MAX_OBJECT_BYTES", 6000, 1),
        ("MAX_OBJECTS_BYTES", 12_000, 2),
        ("MAX_VALUES", 6000, 1),
        ("MAX_PACKAGE_VALUES", 12_000, 2),
    ],
)
async def test_the_first_object_over_budget_stops_construction(
    world, test_db_session, monkeypatch, limit, size, built
):
    admin, made = world
    # The parser's estimate counts commas even inside a string.
    stories = [
        Story(title="Story", created_by=admin, draft={"text": "," * 6000})
        for _ in range(3)
    ]
    test_db_session.add_all(stories)
    await test_db_session.flush()
    made["stories"].extend(story.id for story in stories)
    ids = await queue(test_db_session, admin, made["stories"])
    monkeypatch.setattr(pkg, limit, size)
    visited = []
    story = export_jobs.Objects.story

    def count_stories(objects, row, images):
        visited.append(row["id"])
        return story(objects, row, images)

    monkeypatch.setattr(export_jobs.Objects, "story", count_stories)
    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "too_large")
    assert len(visited) == built
    assert await stored_under_prefix(ids[0]) == []


@pytest.mark.parametrize(
    ("limit", "count"), [("MAX_VALUES", max), ("MAX_PACKAGE_VALUES", sum)]
)
async def test_a_package_that_exactly_fits_the_value_limit_exports(
    world, test_db_session, monkeypatch, limit, count
):
    admin, made = world
    story = Story(title="Story", created_by=admin, draft={"text": "," * 6000})
    test_db_session.add(story)
    await test_db_session.flush()
    made["stories"].append(story.id)
    ids = await queue(test_db_session, admin, made["stories"])
    await run(ids)

    _, objects = check(await read_package(test_db_session, ids[0]))
    boundary = count(obj._values for obj in objects.values())
    monkeypatch.setattr(pkg, limit, boundary)
    again = await queue(test_db_session, admin, made["stories"])
    await run(again)

    _, carried = check(await read_package(test_db_session, again[0]))
    assert count(obj._values for obj in carried.values()) == boundary


async def test_matching_draft_and_published_documents_fit_the_package_once(
    world, test_db_session, monkeypatch
):
    admin, made = world
    document = {"text": "x" * 32_000}
    story = Story(
        title="Story",
        created_by=admin,
        draft=document,
        published=document,
        published_at=datetime.now(UTC),
    )
    test_db_session.add(story)
    await test_db_session.flush()
    made["stories"].append(story.id)
    ids = await queue(test_db_session, admin, made["stories"])
    monkeypatch.setattr(pkg, "MAX_OBJECTS_BYTES", 40_000)
    await run(ids)

    _, objects = check(await read_package(test_db_session, ids[0]))
    carried = objects[f"objects/stories/{made['stories'][0]}.json"]
    assert carried.draft == document and carried.published is None


async def test_a_table_that_exactly_fits_the_file_limit_exports(
    world, test_db_session, monkeypatch
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    monkeypatch.setattr(pkg, "MAX_FILES", 8)
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    manifest, _ = check(await read_package(test_db_session, ids[0]))
    assert len(manifest.files) == pkg.MAX_FILES


async def test_a_map_without_datasets_checks_the_limit_before_reading_content(
    world, test_db_session, monkeypatch
):
    admin, made = world
    map_ = Map(name="Empty map", created_by=admin, visibility="private")
    test_db_session.add(map_)
    await test_db_session.commit()
    made["maps"].append(map_.id)
    monkeypatch.setattr(pkg, "MAX_FILES", 6)
    build = AsyncMock(wraps=export_jobs._build)
    monkeypatch.setattr(export_jobs, "_build", build)
    read = AsyncMock(wraps=export_jobs.read_catalog)
    monkeypatch.setattr(export_jobs, "read_catalog", read)
    ids = await queue(test_db_session, admin, [map_.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "too_large")
    assert await stored_under_prefix(ids[0]) == []
    read.assert_not_awaited()
    build.assert_not_awaited()


async def test_the_job_refuses_a_file_it_didnt_account_for(
    world, test_db_session, monkeypatch
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    monkeypatch.setattr(
        export_jobs, "files_not_accounted", lambda *a: ["objects/icons.json"]
    )
    ids = await queue(test_db_session, admin, [dataset.id])

    await run(ids)

    export = await state(test_db_session, ids[0])
    assert (export.status, export.error_code) == ("failed", "package_invalid")
