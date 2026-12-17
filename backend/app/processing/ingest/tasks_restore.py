"""Procrastinate task: publish one of a dataset's previous versions again.

A previous version is a table a replacement kept. Restoring it is a
replacement whose candidate is that table, so it runs through the settlement
seam like any other: the job row, the catalog rows, the run, the follow-ups
and the tile version are the publish path's own. The data it replaces becomes
a kept version in turn.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from app.core.db.tenant_session import tenant_task
from app.core.record_types import capabilities
from app.platform.catalog_locks import CATALOG_LOCK_CONFLICT_CODE, CatalogLockConflict
from app.platform.dataset_origin import (
    KEEP,
    SourceBinding,
    classify_origin,
    operator_owns_live_relation,
    restamp,
)
from app.platform.jobs.models import EXPECTED_PREVIOUS_VERSION_KEY
from app.processing.ingest import catalog_projection
from app.processing.ingest.gid_uniqueness import (
    recheck_feature_id_issue,
    store_feature_id_issue,
)
from app.processing.ingest.publication import (
    PUBLISH,
    Failure,
    PublicationCommit,
    Published,
    Verdict,
    settle_replacement,
)
from app.processing.ingest.previous_version import (
    is_analysis_output,
    record_live_version,
    restores_a_registration,
    version_geometry_columns,
    stamp_kept_versions,
)
from app.platform.source_geometry_columns import (
    COLUMN_SRID_KEY,
    GEOMETRY_COLUMN_KEYS,
    geometry_selection,
    selection_fields,
)
from app.processing.ingest.tasks_common import (
    _bind_task_log_context,
    _current_tenant_schema,
    task_app,
)
from app.processing.ingest.tasks_reupload_install import install_candidate_table
from app.processing.ingest.tasks_reupload import (
    _REGISTERED_TABLE_REFUSAL,
    RegisteredTableReplaceRefused,
    _hold_live_table,
)

# Why a restored dataset refuses scheduled refreshes until the hold is released.
RESTORED_HOLD = "restored"

_CHANGED = "previous_version_changed"
_NOT_APPLICABLE = "restore_not_applicable"


def _reinstate_source(
    dataset,
    source,
    geometry_fields: dict | None,
    *,
    registered: bool,
    analysis_output: bool,
) -> None:
    """Point the dataset's source fields back at the kept version's.

    The source CRS always follows the kept data. The binding follows it for
    an upload, a layer drawn in the app and a registered relation, which a
    version row records with no format, so a delete detaches it again rather
    than dropping it. ``registered`` says whether the version's history shows
    a registration: a row with no format that a migration wrote can't, and is
    treated as another origin. An analysis output's registration is GeoLens's
    own table, so it is bound as managed and a delete drops it. Version fields
    cannot describe another origin, so that binding is left as it is, less any
    columns an upload's geometry was built from, which the restored data was
    not. A version kept before
    its row was recorded has none to read, and changes nothing.
    """
    if source is None:
        return
    dataset.original_srid = source.original_srid
    kind = classify_origin(source.source_format)
    if kind == "postgis" and registered:
        bind_registered(dataset, source, managed=analysis_output)
        return
    if kind not in ("upload", "created"):
        _drop_geometry_selection(dataset)
        return
    dataset.source_filename = source.source_filename
    binding = (
        SourceBinding.upload(
            source.source_format,
            filename=source.source_filename,
            file_hash=source.file_hash,
            geometry_fields=geometry_fields,
        )
        if kind == "upload"
        else SourceBinding.created()
    )
    # The caller already dated freshness from the restored version.
    restamp(dataset, binding, contacted_at=None, refreshed_at=KEEP)


def bind_registered(dataset, source, *, managed: bool) -> None:
    """Bind the dataset to its live relation as a registered table, named as ``source`` (a version row) records it.

    ``managed`` says GeoLens made the table, so a delete drops it.
    """
    dataset.source_filename = source.source_filename
    binding = SourceBinding.postgis(
        dataset.table_name, schema=_current_tenant_schema(), managed=managed
    )
    restamp(dataset, binding, contacted_at=None, refreshed_at=KEEP)


def _drop_geometry_selection(dataset) -> None:
    ref = dataset.origin_ref or {}
    if geometry_selection(ref) is None:
        return
    kept = {
        key: value
        for key, value in ref.items()
        if key not in ("kind", COLUMN_SRID_KEY, *GEOMETRY_COLUMN_KEYS)
    }
    restamp(
        dataset,
        SourceBinding.from_ref(dataset.source_format, kept),
        contacted_at=dataset.last_checked_at,
        refreshed_at=KEEP,
    )


class RestoreRefused(Exception):
    """The kept version the restore was admitted for is not there to publish."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _RestorePreviousVersion:
    """One of the dataset's kept tables, renamed over its live table."""

    task = "restore_previous_version"
    staging = False
    raster_row = False
    catalog_event = "restore_catalog"

    def __init__(self, *, user_id: str):
        self.user_id = user_id

    def prepare(self, job, dataset, staging_table: str) -> None:
        self.expected = (job.user_metadata or {}).get(EXPECTED_PREVIOUS_VERSION_KEY)

    async def fetch(self) -> None:
        return None

    async def stage(self, session, job, dataset) -> Verdict:
        if not capabilities(dataset.record.record_type).feature_table:
            raise RestoreRefused(
                _NOT_APPLICABLE,
                "This dataset has no feature table, so it has no previous "
                "version to restore.",
            )
        await self._require_previous(session, dataset)
        return PUBLISH

    async def install(self, session, dataset) -> None:
        # Measured here, under the job row, so a delete that takes the job
        # rows before dropping the table never waits on this read.
        await self._require_previous(session, dataset)
        schema = _current_tenant_schema()
        # An empty or generic kept table falls back to what its own version
        # recorded, never to the data it replaces.
        from app.platform.extensions import get_processing_port

        DatasetVersion = get_processing_port().get_dataset_version_orm_class()
        kept = (
            await session.execute(
                select(
                    DatasetVersion.geometry_type,
                    DatasetVersion.is_3d,
                    DatasetVersion.n_dims,
                ).where(
                    DatasetVersion.dataset_id == dataset.id,
                    DatasetVersion.version_number == self.expected,
                )
            )
        ).one_or_none()
        self.measurement = await catalog_projection.measure(
            session,
            dataset,
            table=self.previous,
            schema=schema,
            stored=SimpleNamespace(
                geometry_type=None if kept is None else kept.geometry_type,
                is_3d=None if kept is None else kept.is_3d,
                n_dims=None if kept is None else kept.n_dims,
            ),
        )
        # The door asked this too. Asked again of the row the hold re-read,
        # since the swap below renames the live relation off its name.
        await _hold_live_table(session, dataset, schema=schema)
        if await operator_owns_live_relation(session, dataset, schema=schema):
            raise RegisteredTableReplaceRefused
        await install_candidate_table(
            session,
            dataset=dataset,
            candidate=self.previous,
            measurement=self.measurement,
            restoring=self.expected,
        )

    async def write(self, session, dataset) -> Published:
        """Restored columns keep their version's source names and measured metadata."""
        from app.platform.audit import AuditEvent, audit_emit
        from app.platform.extensions import get_processing_port

        DatasetVersion = get_processing_port().get_dataset_version_orm_class()
        actor_id = uuid.UUID(self.user_id)
        await session.refresh(dataset, ["current_version", "last_refreshed_at"])
        replaced = dataset.current_version
        restored = self.expected
        source = await session.scalar(
            select(DatasetVersion).where(
                DatasetVersion.dataset_id == dataset.id,
                DatasetVersion.version_number == restored,
            )
        )
        # Read before the stamp forgets the restored version as kept.
        restored_refreshed_at = None if source is None else source.kept_refreshed_at

        await record_live_version(session, dataset)
        source_columns = None if source is None else source.column_info
        source_names = {
            col["name"]: col.get("source_name") for col in source_columns or []
        }
        for col in self.measurement.metadata.get("column_info") or []:
            col["source_name"] = source_names.get(col["name"])
        # A kept table can change while archived. Its version records no
        # retention column identity, so it cannot inherit the current binding.
        schema_diff = await catalog_projection.project(
            session, dataset, self.measurement, field_labels=None
        )
        # A replacement keeps a plain view as it keeps a table, so the
        # relation restored can be a view whose gid repeats.
        await store_feature_id_issue(
            session,
            dataset,
            await recheck_feature_id_issue(
                session, dataset.table_name, schema=_current_tenant_schema()
            ),
        )
        await stamp_kept_versions(session, dataset, replaced)
        dataset.current_version = replaced + 1
        dataset.scheduled_refresh_hold = RESTORED_HOLD
        dataset.record.updated_by = actor_id
        # Freshness describes the data that is live again, as the swap that
        # kept it recorded.
        dataset.last_refreshed_at = restored_refreshed_at
        geometry_fields = (
            None
            if source is None
            else selection_fields(source.geometry_columns)
            or await version_geometry_columns(session, dataset.id, restored)
        )
        registered = await restores_a_registration(session, dataset.id, restored)
        _reinstate_source(
            dataset,
            source,
            geometry_fields,
            registered=registered,
            analysis_output=registered
            and await is_analysis_output(session, dataset.record_id),
        )

        version = DatasetVersion(
            dataset_id=dataset.id,
            version_number=replaced + 1,
            source_filename=None if source is None else source.source_filename,
            source_format=None if source is None else source.source_format,
            file_hash=None if source is None else source.file_hash,
            feature_count=self.measurement.metadata.get("feature_count"),
            srid=self.measurement.metadata.get("srid"),
            geometry_type=self.measurement.geometry_type,
            original_srid=None if source is None else source.original_srid,
            column_info=dataset.column_info,
            geometry_columns=geometry_fields,
            is_3d=self.measurement.three_d.get("is_3d"),
            n_dims=self.measurement.three_d.get("n_dims"),
            restored_from_version=restored,
            uploaded_by=actor_id,
        )
        session.add(version)
        await session.flush()
        await audit_emit(
            session,
            AuditEvent(
                user_id=actor_id,
                action="dataset.restore",
                resource_type="dataset",
                resource_id=dataset.id,
                details={
                    "version_number": replaced + 1,
                    "restored_from_version": restored,
                    "replaced_version": replaced,
                },
            ),
        )
        quicklook = (
            None if self.measurement.geometry_type is None else dataset.table_name
        )
        return Published(
            dataset_version_id=version.id,
            feature_count=self.measurement.metadata.get("feature_count"),
            schema_diff=schema_diff,
            contacted_origin=False,
            live_table=dataset.table_name,
            quicklook_table=quicklook,
        )

    def classify(self, exc: BaseException) -> Failure:
        if isinstance(exc, RestoreRefused):
            return Failure(exc.code)
        if isinstance(exc, RegisteredTableReplaceRefused):
            return _REGISTERED_TABLE_REFUSAL
        if isinstance(exc, CatalogLockConflict):
            return Failure(CATALOG_LOCK_CONFLICT_CODE)
        return Failure("restore_failed")

    async def release(
        self, *, publication: PublicationCommit | None, failed: bool
    ) -> None:
        return None

    async def _require_previous(self, session, dataset) -> None:
        """Refuse unless the dataset still keeps the version admitted, in a table."""
        from sqlalchemy import text

        from app.platform.extensions import get_processing_port
        from app.processing.ingest.metadata import _qtable

        DatasetVersion = get_processing_port().get_dataset_version_orm_class()
        kept = await session.scalar(
            select(DatasetVersion.kept_table).where(
                DatasetVersion.dataset_id == dataset.id,
                DatasetVersion.version_number == self.expected,
            )
        )
        present = kept is not None and await session.scalar(
            text("SELECT to_regclass(:kept) IS NOT NULL"),
            {"kept": _qtable(kept, schema=_current_tenant_schema())},
        )
        if not present:
            raise RestoreRefused(
                _CHANGED,
                "The dataset's previous version changed or was deleted before "
                "it could be restored. Check its version history and try again.",
            )
        self.previous = kept


@task_app.task(queue="ingest", retry=0)
@tenant_task
async def restore_previous_version(
    job_id: str,
    dataset_id: str,
    user_id: str,
    attempt_id: str | None = None,
    **kwargs: Any,
) -> None:
    """Background task: publish one of the dataset's kept versions as its live data."""
    _bind_task_log_context(
        task_name="restore_previous_version", job_id=job_id, dataset_id=dataset_id
    )
    await settle_replacement(
        _RestorePreviousVersion(user_id=user_id),
        job_id=job_id,
        dataset_id=dataset_id,
        attempt_id=attempt_id,
    )
