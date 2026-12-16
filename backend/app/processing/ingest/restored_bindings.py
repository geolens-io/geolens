"""One-off repair of registered tables a restore left bound as uploads.

Before 1.36 a restore of a registered table's version left the dataset bound
to the file that had replaced it, so OGC, aggregate, export and delete paths
took the operator's table for a GeoLens upload. ``scripts/repair_restored_bindings.py``
runs :func:`repair_restored_bindings` once.

It checks every dataset bound as an upload whose live version row records no
format, the mark a restore of a registered version leaves, and binds it as
registered when the version rows and the restore's audit entry agree: the
live version was restored, through any chain of restores, from a version
recorded while the dataset was registered. An analysis output's registration
is GeoLens's own table, so it is bound as managed, and a delete drops it.
Anything else is left as it is and counted as skipped, by reason. Each
repair records a ``dataset.binding_repair`` audit event with no user.
Each dataset is repaired in a transaction of its own, under the job and
catalog row locks a restore and a delete take, and is skipped when its
binding changed since it was listed or another change holds it. Running it
again changes nothing it already repaired.

:func:`bind_as_upload` and :func:`bind_as_service` handle the other half,
one dataset an operator names. Migration 0088 wrote a row with no source and
no measured facts for each kept version that had no row, which on 1.22 was
any first import, and such a row doesn't say whether its version was an
upload, a service copy or a registered table. A restore of one leaves
a live row with no format, so the dataset's table is taken for the
operator's: a replacement is refused and a delete leaves the table. Told what
the dataset is, they record its format on that live row, so GeoLens owns the
table again. They can only refuse what is on record; the operator's answer is
the rest.

:func:`stamp_migrated_kept_versions` covers such a row still kept and never
restored, whose table a delete leaves for the same reason. It records the
format only where the dataset's creation recorded it.
"""

from __future__ import annotations

import uuid
from asyncio import CancelledError
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.record_types import RECORD_TYPES, capabilities
from app.platform.catalog_locks import (
    CatalogLockConflict,
    lock_catalog_rows,
    lock_ingest_jobs,
)
from app.platform.dataset_origin import Unavailable, classify_origin, read_source
from app.platform.relations import relation_kind
from app.processing.ingest.previous_version import (
    is_analysis_output,
    restores_a_registration,
)

logger = structlog.get_logger(__name__)

BATCH_SIZE = 500

REPAIRED = "repaired"
# Skips a rerun can resolve.
TRANSIENT_SKIPS = frozenset({"changed", "locked"})
# A dataset whose repair raised; the exception is logged with its id.
ERROR = "error"
_FEATURE_TABLE_TYPES = [t for t in RECORD_TYPES if capabilities(t).feature_table]


@dataclass
class BindingRepairReport:
    """What :func:`repair_restored_bindings` did, by dataset id."""

    checked: int = 0
    repaired: list[uuid.UUID] = field(default_factory=list)
    skipped: dict[str, list[uuid.UUID]] = field(default_factory=dict)

    def format(self) -> str:
        reasons = Counter({reason: len(ids) for reason, ids in self.skipped.items()})
        skipped = sum(reasons.values())
        detail = ", ".join(f"{reason}: {n}" for reason, n in sorted(reasons.items()))
        return (
            f"{self.checked} dataset(s) checked, {len(self.repaired)} repaired, "
            f"{skipped} skipped" + (f" ({detail})" if detail else "")
        )


async def _candidates(
    session: AsyncSession, *, after: uuid.UUID, limit: int = BATCH_SIZE
) -> list[Any]:
    """The next datasets past ``after`` bound as anything but registered whose live version row records no format."""
    from app.platform.extensions import get_processing_port

    port = get_processing_port()
    Dataset = port.get_dataset_orm_class()
    Record = port.get_record_orm_class()
    DatasetVersion = port.get_dataset_version_orm_class()
    return list(
        (
            await session.execute(
                select(
                    Dataset.id,
                    Dataset.record_id,
                    Dataset.table_name,
                    Dataset.source_format,
                    Dataset.origin_ref,
                    Dataset.current_version,
                )
                .join(Record, Record.id == Dataset.record_id)
                .join(
                    DatasetVersion,
                    (DatasetVersion.dataset_id == Dataset.id)
                    & (DatasetVersion.version_number == Dataset.current_version),
                )
                .where(
                    Dataset.id > after,
                    Dataset.source_format.is_not(None),
                    DatasetVersion.source_format.is_(None),
                    Record.record_type.in_(_FEATURE_TABLE_TYPES),
                )
                .order_by(Dataset.id)
                .limit(limit)
            )
        ).all()
    )


async def _version(session: AsyncSession, dataset_id: uuid.UUID, number: int) -> Any:
    from app.platform.extensions import get_processing_port

    DatasetVersion = get_processing_port().get_dataset_version_orm_class()
    return await session.scalar(
        select(DatasetVersion).where(
            DatasetVersion.dataset_id == dataset_id,
            DatasetVersion.version_number == number,
        )
    )


async def _restore_audits(
    session: AsyncSession, dataset_id: uuid.UUID, version: int
) -> list[str | None]:
    """The version each restore audited as publishing ``version`` restored from."""
    rows = await session.execute(
        text(
            "SELECT details->>'restored_from_version' FROM catalog.audit_logs "
            "WHERE resource_type = 'dataset' AND resource_id = :id "
            "AND action = 'dataset.restore' "
            "AND details->>'version_number' = :version"
        ),
        {"id": dataset_id, "version": str(version)},
    )
    return list(rows.scalars())


async def _unproven(session: AsyncSession, dataset: Any, *, schema: str) -> str | None:
    """Why the evidence does not show a restored registered table, or None when it does."""
    if classify_origin(dataset.source_format) != "upload":
        return "binding_not_upload"
    live = await _version(session, dataset.id, dataset.current_version)
    if live is None or live.source_format is not None:
        return "changed"
    if live.restored_from_version is None:
        return "not_restored"
    source = await _version(session, dataset.id, live.restored_from_version)
    if source is not None and source.source_format is not None:
        return "restored_version_not_registered"
    if not await restores_a_registration(
        session, dataset.id, live.restored_from_version
    ):
        return "restored_version_unrecorded"
    audited = await _restore_audits(session, dataset.id, dataset.current_version)
    if not audited:
        return "restore_audit_missing"
    if str(live.restored_from_version) not in audited:
        return "restore_audit_disagrees"
    if await relation_kind(session, schema, dataset.table_name) is None:
        return "relation_missing"
    return None


async def _audit_emit_required(session: AsyncSession, event: Any) -> None:
    """Write ``event``'s audit row in the caller's transaction, or raise so the change it records rolls back.

    As ``app.modules.audit.service.audit_emit_required``, which processing may not import.
    """
    from app.platform.audit import (
        audit_emit,
        extension_audit_sinks,
        report_audit_failure,
    )
    from app.platform.extensions.defaults_extensions import DefaultAuditSink

    try:
        await DefaultAuditSink().emit(session, event)
        await session.flush()
    except (Exception, CancelledError) as exc:  # broad: report before rollback
        report_audit_failure(event, exc)
        raise
    await audit_emit(session, event, sinks=extension_audit_sinks())


async def _repair_one(session: AsyncSession, candidate: Any, *, schema: str) -> str:
    """Bind one candidate as registered and commit, or roll back and say why not."""
    from app.platform.audit import AuditEvent
    from app.platform.extensions import get_processing_port
    from app.processing.ingest.tasks_restore import bind_registered

    Dataset = get_processing_port().get_dataset_orm_class()
    if not await _lock_dataset(session, candidate.id, candidate.record_id):
        return "locked"
    dataset = await session.get(Dataset, candidate.id, populate_existing=True)
    read = (
        candidate.table_name,
        candidate.source_format,
        candidate.origin_ref,
        candidate.current_version,
    )
    if dataset is None or read != (
        dataset.table_name,
        dataset.source_format,
        dataset.origin_ref,
        dataset.current_version,
    ):
        await session.rollback()
        return "changed"
    if reason := await _unproven(session, dataset, schema=schema):
        await session.rollback()
        return reason
    live = await _version(session, dataset.id, dataset.current_version)
    managed = await is_analysis_output(session, dataset.record_id)
    bind_registered(dataset, live, managed=managed)
    # The command runs on no one's behalf, so the event has no user.
    await _audit_emit_required(
        session,
        AuditEvent(
            user_id=None,
            action="dataset.binding_repair",
            resource_type="dataset",
            resource_id=dataset.id,
            details={
                "relation": f"{schema}.{dataset.table_name}",
                "version_number": dataset.current_version,
                "restored_from_version": live.restored_from_version,
                # Whether a later delete drops the table rather than leaving it.
                "managed": managed,
            },
        ),
    )
    await session.commit()
    logger.info("restored_binding_repaired", dataset_id=str(candidate.id))
    return REPAIRED


async def repair_restored_bindings(
    session: AsyncSession, *, schema: str, batch_size: int = BATCH_SIZE
) -> BindingRepairReport:
    """Bind as registered every restored registered table in ``schema`` still bound as an upload."""
    report = BindingRepairReport()
    after = uuid.UUID(int=0)
    while True:
        batch = await _candidates(session, after=after, limit=batch_size)
        await session.rollback()
        for candidate in batch:
            report.checked += 1
            try:
                outcome = await _repair_one(session, candidate, schema=schema)
            except Exception:  # broad: one dataset must not stop the rest
                await session.rollback()
                logger.exception(
                    "restored_binding_repair_failed", dataset_id=str(candidate.id)
                )
                outcome = ERROR
            if outcome == REPAIRED:
                report.repaired.append(candidate.id)
            else:
                report.skipped.setdefault(outcome, []).append(candidate.id)
        if len(batch) < batch_size:
            return report
        after = batch[-1].id


def exit_status(report: BindingRepairReport) -> int:
    """1 when a dataset was skipped for a change in progress or its repair raised, else 0."""
    return 1 if (TRANSIENT_SKIPS | {ERROR}) & report.skipped.keys() else 0


# bind_as_upload and bind_as_service outcomes that leave nothing to do.
BIND_SETTLED = frozenset({"would_bind", "bound", "already_bound"})

# A row migration 0088 wrote records nothing about the data, and its time is
# when a later replacement kept the version. A row ``record_live_version``
# wrote carries the record's creation time, so a registration whose facts and
# owner are all gone still differs. SQL, so a JSON null column_info counts as
# recorded, as ``restores_a_registration`` reads it. Reads ``v`` and ``r``.
_MIGRATION_ROW = """
    v.source_format IS NULL AND v.source_filename IS NULL
    AND v.file_hash IS NULL AND v.feature_count IS NULL AND v.srid IS NULL
    AND v.geometry_type IS NULL AND v.column_info IS NULL
    AND v.uploaded_by IS NULL AND v.restored_from_version IS NULL
    AND v.uploaded_at IS DISTINCT FROM r.created_at
"""

_WRITTEN_BY_MIGRATION = text(
    f"""
    SELECT {_MIGRATION_ROW}
    FROM catalog.dataset_versions v
    JOIN catalog.datasets d ON d.id = v.dataset_id
    JOIN catalog.records r ON r.id = d.record_id
    WHERE v.dataset_id = :dataset_id AND v.version_number = :version
    """
)

# create_dataset audits every creation path with the import's format, and a
# registration's is null. Version 1 is the data the dataset was created with.
_CREATED_FORMATS = text(
    "SELECT jsonb_typeof(details->'source_format') AS kind, "
    "details->>'source_format' AS source_format FROM catalog.audit_logs "
    "WHERE resource_type = 'dataset' AND resource_id = :id "
    "AND action = 'dataset.create'"
)

REGISTERED_AT_CREATION = "registered_at_creation"

# How the messages name each binding an operator can state.
_BOUND_AS = {"upload": "an upload", "service": "a service copy"}


async def _created_format(
    session: AsyncSession, dataset_id: uuid.UUID
) -> tuple[str | None, str | None]:
    """The format the dataset's one creation event recorded for version 1, or why there is none to use.

    ``(format, None)`` for an import's format. Otherwise ``(None, reason)``:
    ``registered_at_creation`` when any event recorded none, as a
    registration does; ``create_audit_missing``, ``create_audit_repeated`` or
    ``create_audit_unrecorded`` when no single event says, which audit
    retention or a dataset created before the event recorded a format leaves.
    """
    rows = (await session.execute(_CREATED_FORMATS, {"id": dataset_id})).all()
    if any(kind == "null" or source_format == "" for kind, source_format in rows):
        return None, REGISTERED_AT_CREATION
    if not rows:
        return None, "create_audit_missing"
    if len(rows) > 1:
        return None, "create_audit_repeated"
    [(kind, source_format)] = rows
    if kind != "string":
        return None, "create_audit_unrecorded"
    return source_format, None


@dataclass(frozen=True)
class BindResult:
    """What :func:`bind_as_upload` or :func:`bind_as_service` did or would do, with the reason to show."""

    outcome: str
    message: str


async def _written_by_migration(session: AsyncSession, dataset_id, number: int) -> bool:
    return bool(
        await session.scalar(
            _WRITTEN_BY_MIGRATION, {"dataset_id": dataset_id, "version": number}
        )
    )


async def _dataset_to_bind(session: AsyncSession, dataset_id: uuid.UUID) -> Any:
    from app.platform.extensions import get_processing_port

    port = get_processing_port()
    Dataset = port.get_dataset_orm_class()
    Record = port.get_record_orm_class()
    return (
        await session.execute(
            select(
                Dataset.id,
                Dataset.record_id,
                Dataset.table_name,
                Dataset.source_format,
                Dataset.origin_ref,
                Dataset.current_version,
                Record.record_type,
            )
            .join(Record, Record.id == Dataset.record_id)
            .where(Dataset.id == dataset_id)
        )
    ).one_or_none()


def _not_found(dataset_id: uuid.UUID) -> BindResult:
    return BindResult("not_found", f"No dataset has the id {dataset_id}.")


def _service_refusal(dataset: Any) -> BindResult | None:
    """Why the service the dataset records can't stand behind a service copy, or None when it can."""
    ref = dataset.origin_ref if isinstance(dataset.origin_ref, dict) else {}
    if ref.get("kind") is None:
        return BindResult(
            "service_reference_missing",
            "The dataset records no service its data was copied from. It is "
            "left as it is.",
        )
    if ref["kind"] != "service":
        return BindResult(
            "service_reference_disagrees",
            "The dataset's format names a service, but its source record is "
            "not a service's. It is left as it is.",
        )
    source = read_source("service", ref)
    if isinstance(source, Unavailable):
        return BindResult(
            "service_reference_missing",
            f"The service the dataset records has no usable {source.missing}. "
            "It is left as it is.",
        )
    # A refresh queries an ArcGIS layer by its id; layer 0 is stored as "0".
    if source.service_type == "arcgis_featureserver" and not source.layer_id:
        return BindResult(
            "service_reference_missing",
            "The service the dataset records has no usable layer_id. "
            "It is left as it is.",
        )
    if source.service_type != dataset.source_format:
        return BindResult(
            "service_reference_disagrees",
            f"The dataset's format is {dataset.source_format!r}, but the "
            f"service it records is {source.service_type!r}. It is left as it is.",
        )
    return None


def _binding_refusal(dataset: Any, origin: str) -> BindResult | None:
    """Why the dataset's own binding rules out ``origin``, or None when it doesn't."""
    if not capabilities(dataset.record_type).feature_table:
        return BindResult(
            "not_feature_table", "The dataset has no feature table to bind."
        )
    if classify_origin(dataset.source_format, dataset.record_type) != origin:
        return BindResult(
            f"binding_not_{origin}",
            f"The dataset is not bound as {_BOUND_AS[origin]}, so there is "
            f"no {origin} format to record. It is left as it is.",
        )
    if origin == "service":
        return _service_refusal(dataset)
    return None


async def _migrated_root(
    session: AsyncSession, dataset: Any, *, schema: str, origin: str
) -> tuple[Any, Any, BindResult | None]:
    """The live version row, the row its data was first kept in, and why the dataset can't be bound as ``origin``, or None when it can."""
    if refusal := _binding_refusal(dataset, origin):
        return None, None, refusal
    live = await _version(session, dataset.id, dataset.current_version)
    if live is None:
        return (
            None,
            None,
            BindResult("changed", "The dataset's live version has no version row."),
        )
    if live.source_format is not None:
        return (
            live,
            None,
            BindResult(
                "already_bound",
                f"Live version {live.version_number} already records the format "
                f"{live.source_format!r}, so nothing changes.",
            ),
        )
    if live.restored_from_version is None:
        return (
            live,
            None,
            BindResult(
                "not_restored",
                f"Live version {live.version_number} was not restored from a kept "
                "version, so it is not data an upgrade left unrecorded.",
            ),
        )
    seen: set[int] = set()
    root = live
    while root.restored_from_version is not None:
        number = root.restored_from_version
        if number in seen:
            return (
                live,
                None,
                BindResult("chain_broken", "The live version's restore history loops."),
            )
        seen.add(number)
        root = await _version(session, dataset.id, number)
        if root is None:
            return (
                live,
                None,
                BindResult(
                    "chain_broken",
                    f"Version {number}, which the live data was restored from, "
                    f"has no version row, as for {_BOUND_AS[origin]} replaced on "
                    "1.22 and restored before 1.27. UPGRADING.md shows how to "
                    "check such a dataset by hand.",
                ),
            )
        if root.source_format is not None:
            return (
                live,
                root,
                BindResult(
                    "not_migrated",
                    f"Version {root.version_number}, which the live data was "
                    f"restored from, records the format {root.source_format!r}, "
                    "so it is not a version kept before 1.27. It is left as it is.",
                ),
            )
    if not await _written_by_migration(session, dataset.id, root.version_number):
        return (
            live,
            root,
            BindResult(
                "registration_recorded",
                f"Version {root.version_number}, which the live data was restored "
                "from, has no format, and GeoLens recorded it from the dataset, as "
                "it records a registered table's version. Binding it as "
                f"{_BOUND_AS[origin]} would let a delete drop the operator's "
                "table, so it is left as it is.",
            ),
        )
    if root.version_number == 1:
        _, reason = await _created_format(session, dataset.id)
        # An analysis registers the output it made, so its creation records no
        # format either, yet GeoLens made that table.
        if reason == REGISTERED_AT_CREATION and not await is_analysis_output(
            session, dataset.record_id
        ):
            return (
                live,
                root,
                BindResult(
                    REGISTERED_AT_CREATION,
                    "The live data was restored from version 1, and the "
                    "dataset's creation recorded no format, as a registration "
                    f"records. Binding it as {_BOUND_AS[origin]} would let a "
                    "delete drop the operator's table, so it is left as it is.",
                ),
            )
    kind = await relation_kind(session, schema, dataset.table_name)
    if kind is None:
        return (
            live,
            root,
            BindResult(
                "relation_missing",
                f"Nothing holds the dataset's table name {dataset.table_name!r}.",
            ),
        )
    if kind not in ("r", "p"):
        return (
            live,
            root,
            BindResult(
                "relation_not_table",
                f"{dataset.table_name!r} is a view or foreign table, which no "
                "import creates. It is left as it is.",
            ),
        )
    return live, root, None


def _consequences(
    dataset: Any,
    live: Any,
    root: Any,
    *,
    schema: str,
    origin: str,
    source_format: str,
    from_creation: bool,
) -> str:
    """What recording the live version as ``origin`` in ``source_format`` means, for the operator who answers for it."""
    relation = f"{schema}.{dataset.table_name}"
    if origin == "upload":
        bound_as = f"a {source_format!r} upload"
        format_note = (
            f"{source_format!r} is the format the dataset's creation recorded. "
            if from_creation
            else f"{source_format!r} is the format of the file that replaced "
            "that version, the only one the dataset records. "
        )
        new_data = "replacing its data"
    else:
        bound_as = f"a copy of the dataset's {source_format!r} service"
        format_note = ""
        new_data = "refreshing or replacing its data"
    return (
        f"live version {live.version_number} as {bound_as}. Its data was "
        f"restored from version {root.version_number}, "
        "kept before 1.27 and recorded with nothing about where it came from, "
        "so GeoLens can't tell it from a table you registered: this check "
        f"means only that nothing recorded contradicts {_BOUND_AS[origin]}. "
        f"{format_note}From then on GeoLens "
        f"treats {relation} as its own: deleting the dataset drops the table, "
        f"{new_data} keeps the table as a previous version that "
        "pruning or a version delete drops, and a restore over it is no "
        "longer refused."
    )


# Why the creation record, which shows whether version 1 was registered,
# could not be checked. Audit retention, or a dataset older than the event,
# leaves none.
_CREATION_UNCHECKED = {
    "create_audit_missing": (
        " The dataset's creation record, which shows whether it was "
        "registered, was not there to check."
    ),
    "create_audit_repeated": (
        " The dataset has more than one creation record, so none was checked "
        "for whether it was registered."
    ),
    "create_audit_unrecorded": (
        " The dataset's creation record names no format, so it can't show "
        "whether it was registered."
    ),
}

_NOT_YOURS = (
    " Apply it only if a GeoLens import created {relation}. If you created it "
    "in the database and registered it, a delete drops it, and a replacement "
    "keeps it only until pruning or a version delete drops it."
)


async def _lock_dataset(session: AsyncSession, dataset_id, record_id) -> bool:
    """Take the job and catalog row locks a restore and a delete take; False when another change holds them."""
    from app.platform.extensions import get_processing_port
    from app.platform.jobs.models import IngestJob

    port = get_processing_port()
    try:
        await lock_ingest_jobs(session, job_cls=IngestJob, dataset_id=dataset_id)
        await lock_catalog_rows(
            session,
            dataset_cls=port.get_dataset_orm_class(),
            record_cls=port.get_record_orm_class(),
            dataset_id=dataset_id,
            record_id=record_id,
        )
    except CatalogLockConflict:
        return False
    return True


async def _bind_restored(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    *,
    schema: str,
    apply: bool,
    origin: str,
) -> BindResult:
    from app.platform.audit import AuditEvent

    dataset = await _dataset_to_bind(session, dataset_id)
    if dataset is None:
        await session.rollback()
        return _not_found(dataset_id)
    if apply:
        if not await _lock_dataset(session, dataset.id, dataset.record_id):
            await session.rollback()
            return BindResult(
                "locked", "Another change holds the dataset. Run the command again."
            )
        # Read again under the locks; a delete may have landed first.
        dataset = await _dataset_to_bind(session, dataset_id)
        if dataset is None:
            await session.rollback()
            return _not_found(dataset_id)
    live, root, refusal = await _migrated_root(
        session, dataset, schema=schema, origin=origin
    )
    if refusal is not None:
        await session.rollback()
        return refusal
    created_format, unchecked = None, ""
    if root.version_number == 1:
        created_format, reason = await _created_format(session, dataset.id)
        unchecked = _CREATION_UNCHECKED.get(reason, "")
    if origin != "upload" or classify_origin(created_format) != "upload":
        created_format = None
    source_format = created_format or dataset.source_format
    change = _consequences(
        dataset,
        live,
        root,
        schema=schema,
        origin=origin,
        source_format=source_format,
        from_creation=created_format is not None,
    )
    if not apply:
        await session.rollback()
        warning = _NOT_YOURS.format(relation=f"{schema}.{dataset.table_name}")
        return BindResult("would_bind", f"Would record {change}{unchecked}{warning}")
    await session.execute(
        text(
            "UPDATE catalog.dataset_versions SET source_format = :format "
            "WHERE dataset_id = :id AND version_number = :number "
            "AND source_format IS NULL"
        ),
        {
            "format": source_format,
            "id": dataset.id,
            "number": live.version_number,
        },
    )
    await _audit_emit_required(
        session,
        AuditEvent(
            user_id=None,
            action="dataset.binding_repair",
            resource_type="dataset",
            resource_id=dataset.id,
            details={
                "relation": f"{schema}.{dataset.table_name}",
                "version_number": live.version_number,
                "restored_from_version": live.restored_from_version,
                # The row the decision rested on, past any chain of restores.
                "migrated_version": root.version_number,
                f"as_{origin}": source_format,
            },
        ),
    )
    await session.commit()
    logger.info(f"restored_binding_bound_as_{origin}", dataset_id=str(dataset.id))
    return BindResult("bound", f"Recorded {change}{unchecked}")


async def bind_as_upload(
    session: AsyncSession, dataset_id: uuid.UUID, *, schema: str, apply: bool
) -> BindResult:
    """Record an upload's format on the live version of a dataset restored from a migrated version.

    Refuses unless the dataset is bound as an upload and its live data traces,
    through restores, to a version row migration 0088 wrote: one that records
    no source, no measured facts and no uploader, and is not dated at the
    record's creation as a row GeoLens wrote from a registered dataset is.
    Refuses version 1 when the dataset's creation recorded no format, as a
    registration records, unless the dataset is an analysis output. Otherwise the rows can't show the version wasn't an
    operator's table; that is the operator's answer. The format it records
    is the upload format the creation event names for version 1, else the
    dataset's own. Without ``apply`` it says
    what it would do and changes nothing. With it, the change runs under the
    job and catalog row locks a restore and a delete take, records a
    ``dataset.binding_repair`` audit event with no user and commits. Running
    it again answers ``already_bound``.
    """
    return await _bind_restored(
        session, dataset_id, schema=schema, apply=apply, origin="upload"
    )


async def bind_as_service(
    session: AsyncSession, dataset_id: uuid.UUID, *, schema: str, apply: bool
) -> BindResult:
    """Record a service copy's format on the live version of a dataset restored from a migrated version.

    As :func:`bind_as_upload`, for a dataset bound as a service copy. It also
    refuses unless the dataset's source record names a service whose type is
    the dataset's format, with a URL and a layer to copy from, so the format
    it records is the service the dataset is refreshed from.
    """
    return await _bind_restored(
        session, dataset_id, schema=schema, apply=apply, origin="service"
    )


# A kept version migration 0088 wrote, or a kept restore of one that copied its
# missing format, oldest first, past a (dataset, version) key.
_MIGRATED_KEPT = text(
    f"""
    SELECT v.dataset_id, v.version_number, v.kept_table, v.restored_from_version,
        d.record_id
    FROM catalog.dataset_versions v
    JOIN catalog.datasets d ON d.id = v.dataset_id
    JOIN catalog.records r ON r.id = d.record_id
    WHERE v.kept_table IS NOT NULL
      AND (({_MIGRATION_ROW})
        OR (v.source_format IS NULL AND v.restored_from_version IS NOT NULL))
      AND r.record_type = ANY(CAST(:types AS text[]))
      AND (v.dataset_id, v.version_number) > (:after_id, :after_number)
    ORDER BY v.dataset_id, v.version_number
    LIMIT :limit
    """
)

STAMPED = "stamped"
WOULD_STAMP = "would_stamp"
# A kept restore whose chain doesn't reach a registration. It is listed, never
# stamped: its row records an uploader and the version it came from, so it is
# not the bare row the evidence was gathered for.
RESTORED_COPY = "restored_copy"
# An analysis output's kept version 1: GeoLens made the table, but a version
# row has no format that says so.
ANALYSIS_OUTPUT = "analysis_output"


@dataclass
class KeptVersionReport:
    """What :func:`stamp_migrated_kept_versions` did or would do, by dataset id and version."""

    applied: bool
    checked: int = 0
    stamped: list[tuple[uuid.UUID, int, str]] = field(default_factory=list)
    # Each left version with the relation it is kept in, which a delete leaves.
    skipped: dict[str, list[tuple[uuid.UUID, int, str]]] = field(default_factory=dict)

    def format(self) -> str:
        reasons = Counter({reason: len(ids) for reason, ids in self.skipped.items()})
        detail = ", ".join(f"{reason}: {n}" for reason, n in sorted(reasons.items()))
        verb = "stamped" if self.applied else "would be stamped"
        lines = [
            f"{self.checked} kept version(s) checked, {len(self.stamped)} {verb}, "
            f"{sum(reasons.values())} left as they are"
            + (f" ({detail})" if detail else "")
        ]
        action = "Stamped" if self.applied else "Would stamp"
        lines += [
            f"{action} version {number} of dataset {dataset_id} as {fmt!r}"
            for dataset_id, number, fmt in self.stamped
        ]
        lines += [
            f"Left version {number} of dataset {dataset_id}, kept in {relation}: "
            f"{reason}"
            for reason, ids in sorted(self.skipped.items())
            for dataset_id, number, relation in ids
        ]
        return "\n".join(lines)


async def _kept_format(
    session: AsyncSession, row: Any, *, schema: str
) -> tuple[str | None, str | None]:
    """The format kept version ``row`` was imported with, or why that can't be shown."""
    if row.version_number != 1:
        return None, "not_first_version"
    source_format, reason = await _created_format(session, row.dataset_id)
    if reason == REGISTERED_AT_CREATION and await is_analysis_output(
        session, row.record_id
    ):
        return None, ANALYSIS_OUTPUT
    if reason is not None:
        return None, reason
    kind = await relation_kind(session, schema, row.kept_table)
    if kind is None:
        return None, "relation_missing"
    if kind not in ("r", "p"):
        return None, "relation_not_table"
    return source_format, None


async def _still_kept_as_migrated(session: AsyncSession, row: Any) -> bool:
    kept_table = await session.scalar(
        text(
            "SELECT kept_table FROM catalog.dataset_versions "
            "WHERE dataset_id = :id AND version_number = :number"
        ),
        {"id": row.dataset_id, "number": row.version_number},
    )
    return kept_table == row.kept_table and await _written_by_migration(
        session, row.dataset_id, row.version_number
    )


async def _stamp_one(
    session: AsyncSession, row: Any, *, schema: str, apply: bool
) -> tuple[str, str | None]:
    """Stamp one kept version and commit, or roll back and say why not."""
    from app.platform.audit import AuditEvent

    source_format, reason = await _kept_format(session, row, schema=schema)
    if reason is not None or not apply:
        await session.rollback()
        return reason or WOULD_STAMP, source_format
    if not await _lock_dataset(session, row.dataset_id, row.record_id):
        await session.rollback()
        return "locked", None
    if not await _still_kept_as_migrated(session, row):
        await session.rollback()
        return "changed", None
    source_format, reason = await _kept_format(session, row, schema=schema)
    if reason is not None:
        await session.rollback()
        return reason, None
    await session.execute(
        text(
            "UPDATE catalog.dataset_versions SET source_format = :format "
            "WHERE dataset_id = :id AND version_number = :number "
            "AND source_format IS NULL"
        ),
        {"format": source_format, "id": row.dataset_id, "number": row.version_number},
    )
    # The command runs on no one's behalf, so the event has no user.
    await _audit_emit_required(
        session,
        AuditEvent(
            user_id=None,
            action="dataset.binding_repair",
            resource_type="dataset",
            resource_id=row.dataset_id,
            details={
                "relation": f"{schema}.{row.kept_table}",
                "version_number": row.version_number,
                "kept_version_format": source_format,
            },
        ),
    )
    await session.commit()
    logger.info("kept_version_stamped", dataset_id=str(row.dataset_id))
    return STAMPED, source_format


async def _kept_outcome(
    session: AsyncSession, row: Any, *, schema: str, apply: bool
) -> tuple[str | None, str | None]:
    """One kept row's outcome and its format, or ``(None, None)`` for a restore of a registered version, which is the operator's table and isn't listed."""
    if row.restored_from_version is None:
        return await _stamp_one(session, row, schema=schema, apply=apply)
    registered = await restores_a_registration(
        session, row.dataset_id, row.version_number
    )
    await session.rollback()
    return (None, None) if registered else (RESTORED_COPY, None)


async def stamp_migrated_kept_versions(
    session: AsyncSession, *, schema: str, apply: bool, batch_size: int = BATCH_SIZE
) -> KeptVersionReport:
    """Record the format of each kept version 1 migration 0088 wrote with none, where the dataset's creation recorded it.

    Such a row reads as a registered table's, so a delete or pruning leaves
    its table in place. Version 1 holds the data the dataset was created
    with, and the ``dataset.create`` audit event records that import's
    format, or none for a registration; a row is stamped only when that event
    is there, agrees with itself and names a format, and the kept table is a
    table. A kept restore of such a version is listed as ``restored_copy``
    and never stamped, and an analysis output's as ``analysis_output``. Every
    other row is left and reported by reason. Without ``apply`` nothing
    changes. With it, each row is stamped in a transaction of its own, under
    the job and catalog row locks a restore and a delete take, read again
    under them, with a ``dataset.binding_repair`` audit event and no user.
    """
    report = KeptVersionReport(applied=apply)
    after: tuple[uuid.UUID, int] = (uuid.UUID(int=0), 0)
    while True:
        batch = (
            await session.execute(
                _MIGRATED_KEPT,
                {
                    "types": _FEATURE_TABLE_TYPES,
                    "after_id": after[0],
                    "after_number": after[1],
                    "limit": batch_size,
                },
            )
        ).all()
        await session.rollback()
        for row in batch:
            try:
                outcome, source_format = await _kept_outcome(
                    session, row, schema=schema, apply=apply
                )
            except Exception:  # broad: one kept version must not stop the rest
                await session.rollback()
                logger.exception(
                    "kept_version_stamp_failed", dataset_id=str(row.dataset_id)
                )
                outcome, source_format = ERROR, None
            if outcome is None:
                continue
            report.checked += 1
            if outcome in (STAMPED, WOULD_STAMP):
                report.stamped.append(
                    (row.dataset_id, row.version_number, source_format)
                )
            else:
                report.skipped.setdefault(outcome, []).append(
                    (row.dataset_id, row.version_number, f"{schema}.{row.kept_table}")
                )
        if len(batch) < batch_size:
            return report
        after = (batch[-1].dataset_id, batch[-1].version_number)
