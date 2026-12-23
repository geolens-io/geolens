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
from app.core.db.tenant_session import tenant_task
from app.core.failure_reason import FixedReason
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
    TABLE_KINDS,
    FileGone,
    Files,
    delete_export_prefix,
    files_not_accounted,
    list_dataset_files,
)
from app.modules.workspace.export_request import (
    Catalog,
    CatalogTooLarge,
    DownloadCounts,
    Estimate,
    ObjectCounts,
    Scope,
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
from app.processing.export.parquet_rows import ValueChanged
from app.processing.ingest.tasks import task_app
from app.processing.ingest.tasks_common import _current_tenant_schema

logger = structlog.stdlib.get_logger(__name__)

EXPORT_LIFETIME = timedelta(days=7)
_RECOVERY_SECONDS = 15
# collections, relationships, icons, groups, users and the report
_FIXED_OBJECTS = 6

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
    "too_large": "The workspace export is too large. Try a smaller selection.",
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
                await _run(session, ids)
            except ExportFailed as exc:
                failure = exc
            except _Stopped:
                await session.rollback()
                await _remove_written(ids)
            except Exception as exc:  # broad: settle every failed export
                # Exception messages can include data from the source.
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
        await delete_export_prefix(ids.export)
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


@dataclass(frozen=True)
class _Inputs:
    requested_by: uuid.UUID | None
    api_key_id: uuid.UUID | None
    selection: tuple[uuid.UUID, ...] | None
    include_originals: bool


def _inputs(export: WorkspaceExport) -> _Inputs:
    return _Inputs(
        export.requested_by,
        export.api_key_id,
        None
        if export.selection is None
        else tuple(uuid.UUID(str(v)) for v in export.selection),
        export.include_originals,
    )


async def _queued(session: AsyncSession, ids: _Ids) -> _Inputs | None:
    row = await session.get(WorkspaceExport, ids.export, populate_existing=True)
    if row is None or row.job_id != ids.job or row.status != "queued":
        # Not this job's export, or no longer waiting: end the job alone.
        await session.rollback()
        if await ledger.fail(session, ids.job, ids.attempt, reason=_FAILED):
            await session.commit()
        return None
    if await transfer_roles(session, row.requested_by, row.api_key_id) is None:
        raise ExportFailed("requester_not_allowed")
    inputs = _inputs(row)
    # Estimation can outlast the server's idle transaction timeout.
    await session.rollback()
    return inputs


async def _start(
    session: AsyncSession, ids: _Ids, inputs: _Inputs, cost: Estimate
) -> bool:
    """Mark the export running and ask the policy; False when it refused."""
    job = await ledger.hold(session, ids.job, expect="running", attempt_id=ids.attempt)
    if job is None:
        raise _Stopped
    queued = (
        await session.execute(
            select(WorkspaceExport, func.now())
            .where(
                WorkspaceExport.id == ids.export,
                WorkspaceExport.job_id == ids.job,
                WorkspaceExport.status == "queued",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if queued is None:
        raise _Stopped
    export, started_at = queued
    if _inputs(export) != inputs:
        raise ExportFailed("export_failed")
    roles = await transfer_roles(session, inputs.requested_by, inputs.api_key_id)
    if roles is None:
        raise ExportFailed("requester_not_allowed")
    request = await policy_request(session, export, cost, phase="start", roles=roles)
    export.status = "running"
    export.started_at = started_at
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
        # The policy still refuses when its settlement transaction rolls back.
        status = await session.scalar(
            select(WorkspaceExport.status).where(
                WorkspaceExport.id == ids.export, WorkspaceExport.job_id == ids.job
            )
        )
        if status in ACTIVE_EXPORT_STATUSES:
            raise ExportFailed("export_failed")
        return False
    details = {"job_id": str(ids.job)}
    if request.api_key_id is not None:
        details["api_key_id"] = str(request.api_key_id)
    await audit_emit_required(
        session,
        AuditEvent(
            user_id=request.requester_id,
            action="workspace_export.started",
            resource_type="workspace_export",
            resource_id=ids.export,
            details=details,
        ),
    )
    await session.commit()
    return True


async def _run(session: AsyncSession, ids: _Ids) -> None:
    from app.core.db import async_session

    inputs = await _queued(session, ids)
    if inputs is None:
        return
    selection = None if inputs.selection is None else list(inputs.selection)
    include_originals = inputs.include_originals
    async with coordinator() as (snapshot_id, snapshot_at):
        # Estimate on the package snapshot. The policy needs a separate,
        # writable transaction and must finish before we read any content.
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            try:
                scope = await resolve_scope(reader, selection)
            except UnknownSelection:
                raise ExportFailed("export_failed") from None
            cost = await estimate(reader, scope, include_originals=include_originals)
        if not await _start(session, ids, inputs, cost):
            return
        # Stored assets can share one file by digest. Only object and
        # Parquet paths are guaranteed distinct before reading content.
        _within_file_limit(scope, cost.tables)
        async with async_session() as setup:
            instance_id = await ensure_instance_id(setup)
            await setup.commit()
        files = Files(
            ids.export,
            Path(settings.upload_staging_dir),
            partial(_still_ours, session, ids),
        )
        report = Report()
        fixed_lines(report, include_originals=include_originals)
        catalog, tables, relationships = await _export(
            snapshot_id, scope, files, report
        )
    objects = Objects(catalog, instance_id, report)
    dataset_files = {}
    for row in catalog.datasets:
        _within_file_limit(catalog.scope, len(files.entries))
        try:
            dataset_files[row["id"]] = await list_dataset_files(
                files, row, catalog, include_originals, snapshot_at, report
            )
        except FileGone:
            raise ExportFailed("file_gone", name=repr(row["title"])) from None
    built, encoded = await _build(
        objects, catalog, files, tables, dataset_files, relationships, report
    )
    unaccounted = files_not_accounted(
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
    counts = catalog.object_counts(inputs.requested_by)
    del catalog, objects, built, tables, dataset_files, relationships
    data = await _finish_package(files, encoded, manifest)
    await _complete(session, ids, files, data, report, counts, inputs.requested_by)


async def _export(
    snapshot_id: str, scope: Scope, files: Files, report: Report
) -> tuple[Catalog, dict[Any, dict], list[dict[str, Any]]]:
    """Export the approved catalog and tables before releasing the snapshot."""
    from app.core.db import async_session

    catalog, plans = await _read_catalog(snapshot_id, scope)
    async with async_session() as checker:
        tables = await _write_tables(
            files.checkpoint,
            snapshot_id,
            checker,
            catalog,
            plans,
            files,
            report,
        )
        relationships = await _relationships(
            files.checkpoint, snapshot_id, checker, catalog, plans, tables, report
        )
    return catalog, tables, relationships


async def _read_catalog(
    snapshot_id: str, scope: Scope
) -> tuple[Catalog, dict[Any, TablePlan]]:
    """Read the catalog, then every table's facts, each in a short transaction
    on the snapshot, so the catalog tables' locks end before the tables' start."""
    from app.core.db import async_session

    schema = _current_tenant_schema()
    async with async_session() as reader:
        await adopt(reader, snapshot_id)
        try:
            catalog = await read_catalog(reader, scope)
        except CatalogTooLarge:
            raise ExportFailed("too_large") from None
        await reader.rollback()
    table_rows = [row for row in catalog.datasets if row["record_type"] in TABLE_KINDS]
    _within_file_limit(scope, len(table_rows))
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
) -> dict[Any, dict]:
    tables: dict[Any, dict] = {}
    for dataset_id, plan in plans.items():
        await checkpoint()
        _within_file_limit(catalog.scope, len(files.entries))
        name = repr(plan.title)
        with tempfile.TemporaryFile(dir=files.scratch) as local:
            try:
                result = await export_table(snapshot_id, plan, checker, local)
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
                local,
                path=f"data/{dataset_id}.parquet",
                role="features",
                rows=result.rows,
            )
        tables[dataset_id] = result.table
    return tables


def _within_file_limit(scope: Scope, data_files: int) -> None:
    """Reserve space for every object alongside the planned or written data files."""
    objects = len(scope.datasets) + len(scope.maps) + len(scope.stories)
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


async def _build(
    objects: Objects,
    catalog: Catalog,
    files: Files,
    tables: dict[Any, dict],
    dataset_files: dict[Any, dict],
    relationships: list[dict[str, Any]],
    report: Report,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Encode one object at a time, keeping the references needed for final checks."""
    built: dict[str, Any] = {}
    encoded: dict[str, bytes] = {}
    total = values = 0

    def add(path: str, content: dict[str, Any]) -> None:
        nonlocal total, values
        kind = pkg.check_path(path)
        model = pkg._OBJECT_MODELS[kind]
        try:
            data = pkg.dump(model.model_validate(content))
        except ValueError as exc:
            _invalid([pkg.PackageError("invalid", type(exc).__name__, path=path)])
        limit = pkg.MAX_MANIFEST_BYTES if kind == "report" else pkg.MAX_OBJECT_BYTES
        total += len(data)
        object_values = pkg._values(data)
        values += object_values
        if (
            len(data) > limit
            or total > pkg.MAX_OBJECTS_BYTES
            or object_values > pkg.MAX_VALUES
            or values > pkg.MAX_PACKAGE_VALUES
        ):
            raise ExportFailed("too_large")
        encoded[path] = data
        if kind in ("maps", "icons", "collections", "relationships"):
            built[path] = content

    for row in catalog.datasets:
        add(
            f"objects/datasets/{row['id']}.json",
            objects.dataset(
                row,
                table=tables.get(row["id"]),
                files=dataset_files[row["id"]],
                member_rasters=catalog.rasters,
            ),
        )
    icons = {icon["slug"]: icon for icon in catalog.icons}
    for row in catalog.maps:
        add(f"objects/maps/{row['id']}.json", objects.map(row, icons))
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
        add(f"objects/stories/{row['id']}.json", objects.story(row, images))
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
    add("objects/collections.json", {"collections": objects.collections()})
    add(
        "objects/relationships.json",
        {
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
        },
    )
    add("objects/icons.json", {"icons": icon_objects})
    add("objects/groups.json", {"groups": objects.groups()})
    add("objects/users.json", {"users": objects.users()})
    add("report.json", {"entries": report.entries})
    return built, encoded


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
    files: Files, encoded: dict[str, bytes], manifest: dict[str, Any]
) -> bytes:
    """Write every object file, check the whole package, and return ``workspace.json``."""
    provisional = pkg.Manifest.model_construct(format_version=pkg.FORMAT_VERSION)
    parsed: dict[str, Any] = {}
    for path in list(encoded):
        data = encoded.pop(path)
        kind = pkg.check_path(path)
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
    counts: ObjectCounts,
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
            report={
                "entries": report.entries,
                "download_counts": DownloadCounts(
                    **counts, files=len(rows), estimated_bytes=sum(f.size for f in rows)
                ),
            },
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
