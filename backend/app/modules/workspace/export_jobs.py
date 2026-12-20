"""The worker job that writes one workspace package.

It runs on the ``workspace`` queue against the export's own job row. Each end
settles the export and the job in one transaction, because the stale pass
fails an active export whose job has ended, and a sweep landing between two
transactions would fail a finished one. The ledger's hook settles a job that
someone else ends, so after a cancel the job only cleans up.

Lives under ``modules/`` because it writes audit rows, and the worker finds
it through ``task_app.import_paths``.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db.tenant_session import current_tenant_var, tenant_task
from app.core.failure_reason import FixedReason
from app.core.runtime.staging import WORKSPACE_SCRATCH_PREFIX
from app.modules.audit.service import audit_emit_required
from app.modules.workspace import package as pkg
from app.modules.workspace.access import transfer_roles
from app.modules.workspace.approval import review_transfer
from app.modules.workspace.checks import check_package
from app.modules.workspace.export_catalog import (
    Objects,
    Report,
    fixed_lines,
    service_address,
)
from app.modules.workspace.export_files import (
    FileGone,
    Files,
    export_prefix,
    vector_original,
)
from app.modules.workspace.export_request import (
    Catalog,
    UnknownSelection,
    estimate,
    policy_request,
    read_catalog,
    resolve_scope,
    settle_refused_export,
)
from app.modules.workspace.export_snapshot import (
    SnapshotGone,
    TableChanged,
    adopt,
    coordinator,
)
from app.modules.workspace.export_tables import (
    MixedSrid,
    RelationshipEnd,
    TablePlan,
    export_table,
    non_null_rows,
    plan_table,
    relationship_counts,
)
from app.modules.workspace.models import (
    ACTIVE_EXPORT_STATUSES,
    WorkspaceExport,
    WorkspaceExportFile,
)
from app.modules.workspace.server import ensure_instance_id
from app.platform.audit import AuditEvent, audit_emit
from app.platform.jobs import ledger
from app.platform.jobs.heartbeat import (
    claim_job_attempt_and_start_heartbeat,
    stop_ingest_job_heartbeat,
)
from app.platform.jobs.models import IngestJob
from app.platform.storage.raster_relay import is_remote_asset_uri
from app.platform.storage.reap import delete_prefix
from app.processing.export.parquet_rows import ValueChanged
from app.processing.ingest.tasks import task_app
from app.processing.ingest.tasks_common import _current_tenant_schema

logger = structlog.stdlib.get_logger(__name__)

EXPORT_LIFETIME = timedelta(days=7)
_RECOVERY_SECONDS = 15
_TABLE_KINDS = ("vector_dataset", "table")
_ARCHIVED = "archived_original:"
# collections, relationships, icons, groups, users and the report
_FIXED_OBJECTS = 6
_ARCHIVE_HASH_CHARS = 32

_FAILED = FixedReason(
    "The workspace export failed. The export's status says why.",
    code="workspace_export_failed",
)
_MESSAGES = {
    "requester_not_allowed": "The administrator who asked for this export may no "
    "longer transfer the workspace.",
    "table_changed": "The table of {name} was replaced or restructured while the "
    "export ran. Run the export again.",
    "table_missing": "The table of {name} was removed while the export ran.",
    "mixed_srid": "The geometry column for {name} uses more than one coordinate "
    "system or differs from the coordinate system registered in the catalog. Make "
    "sure the column uses a single coordinate system that matches the catalog, then "
    "run the export again.",
    "value_changed": "A value in column {column} of {name} doesn't fit the "
    "column's type in a package.",
    "file_gone": "A stored file of {name} is missing from storage.",
    "package_invalid": "The package failed its own checks. See the server log.",
    "too_large": "The package's object files would pass the size an importer accepts.",
    "export_failed": "The export stopped unexpectedly. See the server log.",
}


class ExportFailed(Exception):
    """The export ends as ``failed`` with ``code``."""

    def __init__(self, code: str, **values: str):
        super().__init__(code)
        self.code = code
        self.message = _MESSAGES[code].format(**values)


class _Stopped(Exception):
    """The job is no longer this attempt's: someone cancelled or swept it."""


@dataclass(frozen=True)
class _Ids:
    export: uuid.UUID
    job: uuid.UUID
    attempt: uuid.UUID


@task_app.task(queue="workspace", retry=0)
@tenant_task
async def run_workspace_export(export_id: str, job_id: str, attempt_id: str) -> None:
    """Write the package of one export, or end it with the reason it can't be.

    ``retry=0``: a failed export isn't started again by itself; the
    administrator runs it again, which asks the approval rule again.
    """
    from app.core.db import async_session

    ids = _Ids(uuid.UUID(export_id), uuid.UUID(job_id), uuid.UUID(attempt_id))
    heartbeat = None
    scratch: Path | None = None
    async with async_session() as session:
        try:
            heartbeat = await claim_job_attempt_and_start_heartbeat(
                session, ids.job, ids.attempt
            )
            if heartbeat is None:
                logger.warning("workspace_export_attempt_not_owned", job_id=job_id)
                return
            failure: ExportFailed | None = None
            try:
                scratch = Path(
                    tempfile.mkdtemp(
                        prefix=WORKSPACE_SCRATCH_PREFIX, dir=settings.upload_staging_dir
                    )
                )
                await _run(session, ids, scratch)
            except ExportFailed as exc:
                failure = exc
            except _Stopped:
                await session.rollback()
                await _remove_written(ids)
            except (
                Exception
            ) as exc:  # broad: every other failure ends the export the same way
                # The type and where it was raised: a message can quote a value.
                frame = traceback.extract_tb(exc.__traceback__)[-1]
                logger.error(
                    "workspace_export_failed",
                    export_id=export_id,
                    failure=type(exc).__name__,
                    where=f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}",
                )
                failure = ExportFailed("export_failed")
            if failure is not None:
                await session.rollback()
                await _end_failed(session, ids, failure)
                await _remove_written(ids)
        except BaseException:
            # A shutdown, or a failure of the end itself. Shielded so the
            # cancellation doesn't also cancel the recovery, and bounded so a
            # hung database can't hold up a restart.
            logger.warning("workspace_export_interrupted", export_id=export_id)
            try:
                await asyncio.shield(
                    asyncio.wait_for(_recover(session, ids), _RECOVERY_SECONDS)
                )
            except BaseException:  # broad: best effort; the raise below keeps the abort
                logger.warning("workspace_export_recovery_failed", export_id=export_id)
            raise
        finally:
            await stop_ingest_job_heartbeat(heartbeat)
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)


async def _recover(session: AsyncSession, ids: _Ids) -> None:
    from app.core.db import async_session

    try:
        await asyncio.wait_for(session.rollback(), 5)
    except BaseException:  # broad: the end below uses a session of its own
        await session.invalidate()
    async with async_session() as fresh:
        await _end_failed(fresh, ids, ExportFailed("export_failed"))
    await _remove_written(ids)


async def _remove_written(ids: _Ids) -> None:
    from app.core.db import async_session

    try:
        # The final commit can succeed even when its acknowledgement is lost.
        async with async_session() as session:
            status = await session.scalar(
                select(WorkspaceExport.status).where(
                    WorkspaceExport.id == ids.export,
                    WorkspaceExport.job_id == ids.job,
                )
            )
        if status not in ("failed", "cancelled", "refused"):
            return
        await delete_prefix(
            export_prefix(ids.export), tenant_id=current_tenant_var.get()
        )
    except Exception:  # broad: a later cleanup of expired exports removes the rest
        logger.warning("workspace_export_cleanup_failed", export_id=str(ids.export))


async def _end_failed(session: AsyncSession, ids: _Ids, failure: ExportFailed) -> None:
    """End the job and the export as failed in one transaction, if this attempt
    still owns the job. Commits."""

    async def settle(db: AsyncSession) -> None:
        ended = await db.scalar(
            update(WorkspaceExport)
            .where(
                WorkspaceExport.id == ids.export,
                WorkspaceExport.job_id == ids.job,
                WorkspaceExport.status.in_(ACTIVE_EXPORT_STATUSES),
            )
            .values(
                status="failed",
                failed_at=func.now(),
                error_code=failure.code,
                error_message=failure.message,
            )
            .returning(WorkspaceExport.requested_by)
            .execution_options(synchronize_session=False)
        )
        await audit_emit(
            db,
            AuditEvent(
                user_id=ended,
                action="workspace_export.failed",
                resource_type="workspace_export",
                resource_id=ids.export,
                details={"code": failure.code, "job_id": str(ids.job)},
            ),
        )

    logger.warning(
        "workspace_export_ending", export_id=str(ids.export), code=failure.code
    )
    landed = await ledger.fail(
        session, ids.job, ids.attempt, reason=_FAILED, expect="running", linked=settle
    )
    if landed:
        await session.commit()
    else:
        await session.rollback()


async def _still_ours(session: AsyncSession, ids: _Ids) -> None:
    row = (
        await session.execute(
            select(IngestJob.status, IngestJob.attempt_id).where(
                IngestJob.id == ids.job
            )
        )
    ).one_or_none()
    await session.commit()
    if row is None or row.status != "running" or row.attempt_id != ids.attempt:
        raise _Stopped


async def _run(session: AsyncSession, ids: _Ids, scratch: Path) -> None:
    row = (
        await session.execute(
            select(
                WorkspaceExport.status,
                WorkspaceExport.job_id,
                WorkspaceExport.requested_by,
                WorkspaceExport.api_key_id,
                WorkspaceExport.selection,
                WorkspaceExport.include_originals,
            ).where(WorkspaceExport.id == ids.export)
        )
    ).one_or_none()
    if row is None or row.job_id != ids.job or row.status != "queued":
        # Not this job's export, or no longer waiting: end the job alone.
        await session.rollback()
        if await ledger.fail(session, ids.job, ids.attempt, reason=_FAILED):
            await session.commit()
        return
    roles = await transfer_roles(session, row.requested_by, row.api_key_id)
    if roles is None:
        raise ExportFailed("requester_not_allowed")
    if not await _start(session, ids, roles):
        return
    selection = (
        None if row.selection is None else [uuid.UUID(str(v)) for v in row.selection]
    )
    await _export(
        session,
        ids,
        scratch,
        selection=selection,
        include_originals=row.include_originals,
        requested_by=row.requested_by,
    )


async def _start(session: AsyncSession, ids: _Ids, roles: frozenset[str]) -> bool:
    """Mark the export running and ask the policy; False when it refused."""
    export = await session.get(WorkspaceExport, ids.export, populate_existing=True)
    assert export is not None
    try:
        scope = await resolve_scope(
            session,
            None
            if export.selection is None
            else [uuid.UUID(str(v)) for v in export.selection],
        )
    except UnknownSelection:
        raise ExportFailed("export_failed") from None
    cost = await estimate(session, scope, include_originals=export.include_originals)
    request = await policy_request(session, export, cost, phase="start", roles=roles)
    requested_by = export.requested_by
    started = await session.scalar(
        update(WorkspaceExport)
        .where(
            WorkspaceExport.id == ids.export,
            WorkspaceExport.job_id == ids.job,
            WorkspaceExport.status == "queued",
        )
        .values(status="running", started_at=func.now())
        .returning(WorkspaceExport.id)
        .execution_options(synchronize_session=False)
    )
    if started is None:
        raise _Stopped
    await session.flush()
    refusal = await review_transfer(
        session,
        request,
        after_refusal=partial(
            settle_refused_export,
            export_id=ids.export,
            job_id=ids.job,
            attempt_id=ids.attempt,
        ),
    )
    if refusal is not None:
        # Every ORM object is expired now; only ids are used from here.
        return False
    details = {"job_id": str(ids.job)}
    if request.api_key_id is not None:
        details["api_key_id"] = str(request.api_key_id)
    await audit_emit_required(
        session,
        AuditEvent(
            user_id=requested_by,
            action="workspace_export.started",
            resource_type="workspace_export",
            resource_id=ids.export,
            details=details,
        ),
    )
    await session.commit()
    return True


async def _export(
    session: AsyncSession,
    ids: _Ids,
    scratch: Path,
    *,
    selection: list[uuid.UUID] | None,
    include_originals: bool,
    requested_by: uuid.UUID | None,
) -> None:
    from app.core.db import async_session

    async with async_session() as setup:
        instance_id = await ensure_instance_id(setup)
        await setup.commit()
    checkpoint = partial(_still_ours, session, ids)
    files = Files(ids.export, scratch, checkpoint)
    report = Report()
    fixed_lines(report, include_originals=include_originals)
    async with coordinator() as (snapshot_id, snapshot_at):
        async with async_session() as checker:
            catalog, plans = await _read_catalog(snapshot_id, selection)
            tables = await _write_tables(
                checkpoint,
                snapshot_id,
                checker,
                catalog,
                plans,
                files,
                report,
                scratch,
            )
            relationships = await _relationships(
                checkpoint, snapshot_id, checker, catalog, plans, tables, report
            )
    objects = Objects(catalog, instance_id, report)
    dataset_files = {}
    for row in catalog.datasets:
        _within_file_limit(catalog, len(files.entries))
        try:
            dataset_files[row["id"]] = await _dataset_files(
                files, row, catalog, include_originals, snapshot_at, report
            )
        except FileGone:
            raise ExportFailed("file_gone", name=repr(row["title"])) from None
    built = await _build(
        objects, catalog, files, tables, dataset_files, relationships, report
    )
    unaccounted = _files_not_accounted(
        catalog, dataset_files, built, report, include_originals
    )
    if unaccounted:
        _invalid(
            [
                pkg.PackageError("missing_reference", "unlisted", path=path)
                for path in unaccounted
            ]
        )
    manifest = _manifest(catalog, built, files, selection, instance_id, snapshot_at)
    data = await _finish_package(files, built, manifest, report)
    await _complete(session, ids, files, data, report, requested_by)


async def _read_catalog(
    snapshot_id: str, selection: list[uuid.UUID] | None
) -> tuple[Catalog, dict[Any, TablePlan]]:
    """Read the catalog, then every table's facts, each in a short transaction
    on the snapshot, so the catalog tables' locks end before the tables' start."""
    from app.core.db import async_session

    schema = _current_tenant_schema()
    async with async_session() as reader:
        await adopt(reader, snapshot_id)
        try:
            scope = await resolve_scope(reader, selection)
        except UnknownSelection:
            raise ExportFailed("export_failed") from None
        catalog = await read_catalog(reader, scope)
        await reader.rollback()
    table_rows = [row for row in catalog.datasets if row["record_type"] in _TABLE_KINDS]
    _within_file_limit(catalog, len(table_rows))
    async with async_session() as reader:
        await adopt(reader, snapshot_id)
        plans: dict[Any, TablePlan] = {}
        for row in table_rows:
            plan = await plan_table(
                reader,
                schema=schema,
                dataset_id=row["id"],
                title=row["title"],
                table_name=row["table_name"],
                srid=row["srid"],
                geometry_type=row["geometry_type"],
            )
            if plan is None:
                raise ExportFailed("table_missing", name=repr(row["title"]))
            plans[row["id"]] = plan
        await reader.rollback()
    return catalog, plans


async def _write_tables(
    checkpoint: Callable[[], Awaitable[None]],
    snapshot_id: str,
    checker: AsyncSession,
    catalog: Catalog,
    plans: dict[Any, TablePlan],
    files: Files,
    report: Report,
    scratch: Path,
) -> dict[Any, dict]:
    tables: dict[Any, dict] = {}
    for dataset_id, plan in plans.items():
        await checkpoint()
        _within_file_limit(catalog, len(files.entries))
        name = repr(plan.title)
        path = scratch / f"{dataset_id}.parquet"
        try:
            result = await export_table(snapshot_id, plan, checker, path)
        except TableChanged as exc:
            code = "table_missing" if exc.missing else "table_changed"
            raise ExportFailed(code, name=name) from None
        except MixedSrid:
            raise ExportFailed("mixed_srid", name=name) from None
        except ValueChanged as exc:
            raise ExportFailed(
                "value_changed", name=name, column=repr(exc.column)
            ) from None
        except SnapshotGone:
            raise ExportFailed("export_failed") from None
        report.entries += result.report
        await files.write_local(
            path, path=f"data/{dataset_id}.parquet", role="features", rows=result.rows
        )
        tables[dataset_id] = result.table
    return tables


def _within_file_limit(catalog: Catalog, data_files: int) -> None:
    """Reserve space for every object alongside the planned or written data files."""
    objects = len(catalog.datasets) + len(catalog.maps) + len(catalog.stories)
    if data_files + objects + _FIXED_OBJECTS > pkg.MAX_FILES:
        raise ExportFailed("too_large")


async def _relationships(
    checkpoint: Callable[[], Awaitable[None]],
    snapshot_id: str,
    checker: AsyncSession,
    catalog: Catalog,
    plans: dict[Any, TablePlan],
    tables: dict[Any, dict],
    report: Report,
) -> list[dict[str, Any]]:
    """The relationships with both ends in the package, with their counts."""
    by_record = {row["record_id"]: row["id"] for row in catalog.datasets}
    carried = []
    for rel in catalog.relationships:
        source = by_record.get(rel["source_dataset_id"])
        target = by_record.get(rel["target_dataset_id"])
        name = rel["label"]
        if source is None or target is None:
            # Unnamed: the label belongs to a dataset the package leaves out.
            report.add("relationship", rel["id"], None, "outside_selection")
            continue
        source_plan, target_plan = plans.get(source), plans.get(target)
        if source_plan is None or target_plan is None:
            report.add("relationship", rel["id"], name, "relationship_broken")
            continue
        # Only the columns the package carries: a renumbered key isn't one.
        columns = {
            end: {c["name"] for c in tables[end]["columns"]} | {tables[end]["key"]}
            for end in (source, target)
        }
        source_end = RelationshipEnd(
            source_plan.oid, source_plan.facts, rel["source_column"]
        )
        target_end = RelationshipEnd(
            target_plan.oid, target_plan.facts, rel["target_column"]
        )
        try:
            if (
                rel["source_column"] not in columns[source]
                or rel["target_column"] not in columns[target]
            ):
                # check_package refuses a relationship whose column isn't there.
                report.add("relationship", rel["id"], name, "relationship_broken")
                continue
            await checkpoint()
            counts = await relationship_counts(
                snapshot_id, checker, source_end, target_end
            )
            if counts is None:
                report.add("relationship", rel["id"], name, "relationship_broken")
                await checkpoint()
                counts = (0, await non_null_rows(snapshot_id, checker, source_end))
        except TableChanged as exc:
            code = "table_missing" if exc.missing else "table_changed"
            changed = target_plan if exc.oid == target_plan.oid else source_plan
            raise ExportFailed(code, name=repr(changed.title)) from None
        carried.append({"row": rel, "matched": counts[0], "unmatched": counts[1]})
    return carried


async def _dataset_files(
    files: Files,
    row: Any,
    catalog: Catalog,
    include_originals: bool,
    snapshot_at: datetime,
    report: Report,
) -> dict[str, Any]:
    """List a dataset's stored files and return its ``files`` facts."""
    dataset_id, kind = row["id"], row["record_type"]
    raster = catalog.rasters.get(dataset_id)
    assets = {asset["key"]: asset for asset in catalog.assets.get(dataset_id, ())}
    found: dict[str, Any] = {}
    if kind == "raster_dataset":
        if raster is None:
            raise FileGone
        if is_remote_asset_uri(raster["asset_uri"]):
            found["remote_url"] = raster["asset_uri"]
        else:
            found["data"] = await files.reference(
                raster["asset_uri"], role="raster", sha256=raster["sha256"]
            )
    elif kind == "tiles3d_dataset":
        if "tileset" not in assets:
            raise FileGone
        found["data"] = await files.tileset(assets["tileset"]["href"])
    elif kind == "pointcloud_dataset":
        if "pointcloud" not in assets:
            raise FileGone
        found["data"] = await files.reference(
            assets["pointcloud"]["href"], role="pointcloud"
        )
    if not include_originals:
        return found
    ref = row["ref"] if isinstance(row["ref"], dict) else {}
    file_hash = ref.get("file_hash") if isinstance(ref.get("file_hash"), str) else None
    if kind in _TABLE_KINDS:
        original = await vector_original(
            files,
            dataset_id,
            file_hash=file_hash,
            owed=dataset_id in catalog.owed,
            snapshot_at=snapshot_at,
        )
        found["original"] = original.path
        found["original_verified"] = original.verified
        if original.code is not None:
            report.add("dataset", dataset_id, row["title"], original.code)
        return found
    hashes = [h for h in (file_hash, (raster or {}).get("source_sha256")) if h]
    archived = [key for key in assets if key.startswith(_ARCHIVED)]
    for key in archived:
        full = next(
            (h for h in hashes if h[:_ARCHIVE_HASH_CHARS] == key[len(_ARCHIVED) :]),
            None,
        )
        if full is None:
            continue
        try:
            found["original"] = await files.reference(
                assets[key]["href"], role="original", sha256=full
            )
            found["original_verified"] = True
            return found
        except FileGone:
            break
    if archived:
        # Kept from an earlier upload, or gone: none is this data's original.
        report.add("dataset", dataset_id, row["title"], "original_missing")
    return found


def _files_not_accounted(
    catalog: Catalog,
    dataset_files: dict[Any, dict],
    built: dict[str, Any],
    report: Report,
    include_originals: bool,
) -> list[str]:
    """Each object whose snapshot rows name a stored file that has neither an
    entry nor a report line, by package path."""
    # Only a line about the original excuses a missing original.
    reported = {
        entry["id"]
        for entry in report.entries
        if entry["kind"] == "dataset" and entry["code"].startswith("original_")
    }
    missing = []
    for row in catalog.datasets:
        dataset_id, kind = row["id"], row["record_type"]
        found = dataset_files[dataset_id]
        raster = catalog.rasters.get(dataset_id) or {}
        stored = (
            kind == "raster_dataset"
            and not is_remote_asset_uri(raster.get("asset_uri"))
        ) or kind in ("tiles3d_dataset", "pointcloud_dataset")
        archived = include_originals and any(
            asset["key"].startswith(_ARCHIVED)
            for asset in catalog.assets.get(dataset_id, ())
        )
        if (stored and found.get("data") is None) or (
            archived
            and found.get("original") is None
            and str(dataset_id) not in reported
        ):
            missing.append(f"objects/datasets/{dataset_id}.json")
    icons = {icon["id"] for icon in built["objects/icons.json"]["icons"]}
    used = {
        icon_id
        for path, obj in built.items()
        if path.startswith("objects/maps/")
        for layer in obj["layers"]
        for icon_id in layer["icon_ids"]
    }
    missing += ["objects/icons.json" for _icon in used - icons]
    return missing


async def _build(
    objects: Objects,
    catalog: Catalog,
    files: Files,
    tables: dict[Any, dict],
    dataset_files: dict[Any, dict],
    relationships: list[dict[str, Any]],
    report: Report,
) -> dict[str, Any]:
    """Every object file's content, by path."""
    rasters = catalog.rasters
    built: dict[str, Any] = {}
    for row in catalog.datasets:
        built[f"objects/datasets/{row['id']}.json"] = objects.dataset(
            row,
            table=tables.get(row["id"]),
            files=dataset_files[row["id"]],
            member_rasters=rasters,
        )
    icons = {icon["slug"]: icon for icon in catalog.icons}
    for row in catalog.maps:
        built[f"objects/maps/{row['id']}.json"] = objects.map(row, icons)
    images: dict[Any, str] = {}
    for story_images in catalog.images.values():
        for image in story_images:
            try:
                images[image["id"]] = await files.reference(
                    image["storage_key"], role="story_image"
                )
            except FileGone:
                raise ExportFailed("file_gone", name="a story image") from None
    for row in catalog.stories:
        built[f"objects/stories/{row['id']}.json"] = objects.story(row, images)
    used = {
        icon_id
        for path, obj in built.items()
        if path.startswith("objects/maps/")
        for layer in obj["layers"]
        for icon_id in layer["icon_ids"]
    }
    icon_objects = []
    for icon in catalog.icons:
        if str(icon["id"]) not in used:
            continue
        try:
            path = await files.reference(icon["storage_key"], role="icon")
        except FileGone:
            raise ExportFailed("file_gone", name="a map icon") from None
        icon_objects.append(
            {
                "id": str(icon["id"]),
                "name": icon["name"],
                "slug": icon["slug"],
                "media_type": icon["media_type"],
                "file": path,
                "lineage": objects.lineage(icon["id"]),
            }
        )
    built["objects/collections.json"] = {"collections": objects.collections()}
    built["objects/relationships.json"] = {
        "relationships": [
            {
                "id": str(rel["row"]["id"]),
                "source_record_id": str(rel["row"]["source_dataset_id"]),
                "target_record_id": str(rel["row"]["target_dataset_id"]),
                "source_column": rel["row"]["source_column"],
                "target_column": rel["row"]["target_column"],
                "type": rel["row"]["relationship_type"],
                "label": rel["row"]["label"],
                "matched": rel["matched"],
                "unmatched": rel["unmatched"],
                "lineage": objects.lineage(rel["row"]["id"]),
            }
            for rel in relationships
        ]
    }
    built["objects/icons.json"] = {"icons": icon_objects}
    built["objects/groups.json"] = {"groups": objects.groups()}
    built["objects/users.json"] = {"users": objects.users()}
    built["report.json"] = {"entries": report.entries}
    return built


def _manifest(
    catalog: Catalog,
    built: dict[str, Any],
    files: Files,
    selection: list[uuid.UUID] | None,
    instance_id: uuid.UUID,
    snapshot_at: datetime,
) -> dict[str, Any]:
    kinds = {row["record_type"] for row in catalog.datasets}
    requires = sorted(
        {pkg._DATASET_KINDS[kind][0] for kind in kinds if kind in pkg._DATASET_KINDS}
    )
    if selection is None:
        scope: dict[str, Any] = {"all": True}
    else:
        chosen = set(selection)
        scope = {
            "datasets": sorted(str(i) for i in chosen if i in catalog.scope.datasets),
            "maps": sorted(str(i) for i in chosen if i in catalog.scope.maps),
            "stories": sorted(str(i) for i in chosen if i in catalog.scope.stories),
        }
    try:
        geolens = version("geolens-backend")
    except PackageNotFoundError:
        geolens = "unknown"
    source_url = settings.public_base_url
    return {
        "format": pkg.FORMAT,
        "format_version": pkg.FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "generator": {"geolens": geolens, "postgis": None},
        "source": {
            "instance_id": str(instance_id),
            "url": None if source_url is None else service_address(source_url),
        },
        "snapshot_at": snapshot_at.isoformat(),
        "scope": scope,
        "counts": {
            "datasets": len(catalog.datasets),
            "maps": len(catalog.maps),
            "stories": len(catalog.stories),
            "collections": len(built["objects/collections.json"]["collections"]),
            "relationships": len(built["objects/relationships.json"]["relationships"]),
        },
        "requires": requires,
        "files": [],
    }


async def _finish_package(
    files: Files, built: dict[str, Any], manifest: dict[str, Any], report: Report
) -> bytes:
    """Write every object file, check the whole package, and return ``workspace.json``."""
    provisional = pkg.Manifest.model_construct(format_version=pkg.FORMAT_VERSION)
    parsed: dict[str, Any] = {}
    total = 0
    for path, content in built.items():
        kind = pkg.check_path(path)
        model = pkg._OBJECT_MODELS[kind]
        try:
            data = pkg.dump(model.model_validate(content))
        except ValueError as exc:
            _invalid([pkg.PackageError("invalid", type(exc).__name__, path=path)])
        limit = pkg.MAX_MANIFEST_BYTES if kind == "report" else pkg.MAX_OBJECT_BYTES
        total += len(data)
        if len(data) > limit or total > pkg.MAX_OBJECTS_BYTES:
            raise ExportFailed("too_large")
        role = "report" if kind == "report" else "object"
        file = await files.write_bytes(path, data, role)
        entry = pkg.FileEntry(
            path=path, roles=[role], size=file.size, sha256=file.sha256
        )
        try:
            parsed[path], _unknown = pkg.parse_object(entry, data, provisional)
        except pkg.PackageError as exc:
            if exc.code == "too_large":
                raise ExportFailed("too_large") from None
            _invalid([exc])
    if len(files.entries) > pkg.MAX_FILES:
        raise ExportFailed("too_large")
    try:
        pkg.check_package_values(parsed.values())
    except pkg.PackageError:
        raise ExportFailed("too_large") from None
    manifest["files"] = [file.entry() for file in files.entries.values()]
    try:
        data = pkg.dump(pkg.Manifest.model_validate(manifest))
    except ValueError as exc:
        _invalid(
            [pkg.PackageError("invalid", type(exc).__name__, path=pkg.MANIFEST_PATH)]
        )
    if len(data) > pkg.MAX_MANIFEST_BYTES:
        raise ExportFailed("too_large")
    try:
        checked, _unknown = await asyncio.to_thread(pkg.parse_manifest, data)
    except pkg.PackageError as exc:
        if exc.code == "too_large":
            raise ExportFailed("too_large") from None
        _invalid([exc])
    report_model = parsed["report.json"]
    problems = check_package(checked, parsed, left_out=pkg.left_out_ids(report_model))
    if problems:
        _invalid(problems)
    return data


def _invalid(problems: list[pkg.PackageError]) -> None:
    # Codes and paths only: a message or value could quote private content.
    logger.error(
        "workspace_export_package_invalid",
        problems=[(p.code, p.path, p.where) for p in problems[:50]],
    )
    raise ExportFailed("package_invalid")


async def _complete(
    session: AsyncSession,
    ids: _Ids,
    files: Files,
    manifest: bytes,
    report: Report,
    requested_by: uuid.UUID | None,
) -> None:
    """Write ``workspace.json`` last, then finish the job and the export together."""
    last = await files.write_bytes(pkg.MANIFEST_PATH, manifest, "object")
    del files.entries[pkg.MANIFEST_PATH]
    job = await ledger.hold(session, ids.job, expect="running", attempt_id=ids.attempt)
    if job is None:
        await session.rollback()
        raise _Stopped
    rows = [*files.entries.values(), last]
    for position, file in enumerate(rows):
        session.add(
            WorkspaceExportFile(
                export_id=ids.export,
                position=position,
                path=file.path,
                storage_key=file.storage_key,
                size=file.size,
                sha256=file.sha256,
            )
        )
    finished = await session.scalar(
        update(WorkspaceExport)
        .where(
            WorkspaceExport.id == ids.export,
            WorkspaceExport.job_id == ids.job,
            WorkspaceExport.status == "running",
        )
        .values(
            status="ready",
            finished_at=func.now(),
            expires_at=func.now() + text(f"interval '{EXPORT_LIFETIME.days} days'"),
            report={"entries": report.entries},
        )
        .returning(WorkspaceExport.id)
        .execution_options(synchronize_session=False)
    )
    if finished is None:
        await session.rollback()
        raise _Stopped
    await ledger.complete(session, ids.job, ids.attempt)
    await audit_emit_required(
        session,
        AuditEvent(
            user_id=requested_by,
            action="workspace_export.finished",
            resource_type="workspace_export",
            resource_id=ids.export,
            details={"job_id": str(ids.job), "files": len(rows)},
        ),
    )
    await session.commit()
