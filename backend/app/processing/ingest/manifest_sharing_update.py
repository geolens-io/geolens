"""A version 2 republish that writes only its dataset's sharing.

Either the entry changes nothing but its visibility and groups
(``update_sharing``), or it repeats the last publish of its key while the
dataset is shared otherwise, as after a change in GeoLens
(``restore_sharing``). The dataset keeps its data. Unless that data is still
what the key's last publish left, a changed entry is queued as an update, and
a repeated one gives nobody more access. The apply decides the entry's
visibility and groups as an update's does, then publishes them itself, in one
transaction, through the step a replacement's worker ends with
(``apply_manifest_replacement``) and the checks that worker makes before it.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.platform.audit import AuditEvent, audit_emit
from app.platform.cache.tiles import invalidate_catalog_cache
from app.platform.jobs import ledger
from app.platform.jobs.models import (
    ADMITTED_CAPABILITY_METADATA_KEY,
    ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY,
    ADMITTED_PUBLISH_KEY_METADATA_KEY,
    ADMITTED_RAW_SOURCE_METADATA_KEY,
    MANIFEST_VERSION_METADATA_KEY,
    SHARING_ONLY_METADATA_KEY,
    IngestJob,
)
from app.platform.record_audience import VISIBILITY_ORDER, PublicationRefused
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.refresh.service import ACTIVE_RUN_STATUSES, DatasetBusyError
from app.platform.request_credential import is_publish_key
from app.processing.embeddings.helpers import defer_embedding
from app.processing.ingest.manifest_dataset_fields import (
    COLLECTION_METADATA_KEY,
    EDITED_SINCE_PUBLISH,
    GROUPS_GRANTED_METADATA_KEY,
    GROUPS_METADATA_KEY,
    GROUPS_PLANNED_FROM_METADATA_KEY,
    PUBLIC_FALLBACK_METADATA_KEY,
    REQUESTED_GROUPS_METADATA_KEY,
    REQUESTED_VISIBILITY_METADATA_KEY,
    ManifestEntryFields,
    ManifestEntryRefused,
    changed_since_publish,
    check_job_capabilities,
    granted_now,
    more_visible_messages,
    note_groups_left_off,
    note_more_visible,
    note_raced_warnings,
    public_refused_message,
    raster_not_read_message,
    refuse_a_share_its_job_refuses,
    resolve_entry_collection,
    resolve_entry_groups,
)
from app.processing.ingest.manifest_links import level_with_groups
from app.processing.ingest.manifest_publication import (
    STATUS_KEPT,
    changes_only_sharing,
    decide_publication,
)
from app.processing.ingest.manifest_schemas import (
    ManifestApplyEntryResult,
    ManifestApplyRequest,
    ManifestDataset,
    ManifestMessage,
)
from app.processing.ingest.manifest_sources import (
    ManifestPreparedSource,
    parse_manifest_crs,
    same_address,
)
from app.processing.ingest.publication import require_submitter_can_write
from app.processing.raster.models import RasterAsset

SHARING_WOULD_CHANGE = (
    "Manifest dataset sharing would be updated. Its data is unchanged and "
    "would not be imported again."
)
SHARING_CHANGED = (
    "Manifest dataset sharing was updated. Its data is unchanged and was not "
    "imported again."
)
DETAILS_WOULD_CHANGE = (
    "Manifest dataset details would be updated. Its data is unchanged and "
    "would not be imported again."
)
DETAILS_CHANGED = (
    "Manifest dataset details were updated. Its data is unchanged and was not "
    "imported again."
)
SHARING_WOULD_BE_RESTORED = (
    "Manifest dataset entry is unchanged, but the dataset isn't shared as it "
    "names. The sharing would be updated to match. The data would stay as it "
    "is, with any changes made in GeoLens."
)
SHARING_RESTORED = (
    "Manifest dataset entry is unchanged, but the dataset wasn't shared as it "
    "names, so the sharing was updated to match. The data was left as it is, "
    "with any changes made in GeoLens."
)
SHARING_WOULD_BE_NARROWED = (
    "Manifest dataset entry is unchanged. The dataset has sharing the entry "
    "doesn't name, which would be removed. The data would stay as it is, with "
    "any changes made in GeoLens."
)
SHARING_NARROWED = (
    "Manifest dataset entry is unchanged. The dataset had sharing the entry "
    "doesn't name, which was removed. The data was left as it is, with any "
    "changes made in GeoLens."
)

_MANIFEST_KEY = "manifest_key"

# Named as the dataset's PATCH names them, which the history lists.
_RECORDED_FIELDS = (
    "title",
    "summary",
    "record_status",
    "license",
    "attribution",
    "source_organization",
    "visibility",
)

# All a repeated entry's job may carry. The rest of what an apply stores, such
# as the title, status or attribute text, would be written over edits made in
# GeoLens, so a field this list doesn't name is left alone.
_RESTORE_KEYS = frozenset(
    {
        _MANIFEST_KEY,
        MANIFEST_VERSION_METADATA_KEY,
        "reupload",
        "dataset_id",
        "visibility",
        REQUESTED_VISIBILITY_METADATA_KEY,
        PUBLIC_FALLBACK_METADATA_KEY,
        GROUPS_METADATA_KEY,
        REQUESTED_GROUPS_METADATA_KEY,
        GROUPS_PLANNED_FROM_METADATA_KEY,
        GROUPS_GRANTED_METADATA_KEY,
        COLLECTION_METADATA_KEY,
        ADMITTED_CAPABILITY_METADATA_KEY,
        ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY,
        ADMITTED_PUBLISH_KEY_METADATA_KEY,
        ADMITTED_RAW_SOURCE_METADATA_KEY,
    }
)


class DataChangedDuringPublish(DatasetBusyError):
    """The dataset's data changed after its sharing was planned. No run is
    left to wait for, so applying again is enough."""

    def __init__(self) -> None:
        super().__init__(
            "The dataset's data changed while its sharing was being published. "
            "Publish again."
        )


async def same_raster_for_publish_key(
    db: AsyncSession,
    dataset: ManifestDataset,
    prepared: ManifestPreparedSource,
    completed_job: IngestJob,
    existing: Any,
) -> bool:
    """Whether a publish key sent the very raster ``existing`` was made from,
    in the CRS ``completed_job``, the last publish of the key, read it in: by
    its checksum, or by that publish's address when neither has a checksum.

    Such a key may not replace a raster, so an entry that changes only the
    dataset's details is published without its data. Whether GeoLens changed
    the data since is ``needs_import``'s to say."""
    if not (
        is_publish_key(db)
        and prepared.file_type == "raster"
        and existing.record.record_type == "raster_dataset"
    ):
        return False
    stored = completed_job.user_metadata or {}
    crs = parse_manifest_crs(dataset.metadata.crs if dataset.metadata else None)
    if crs != stored.get("srid_override"):
        return False
    if same_address(prepared.source, stored):
        return True
    applied = await db.scalar(
        select(RasterAsset.source_sha256).where(RasterAsset.dataset_id == existing.id)
    )
    return applied is not None and prepared.source.checksum == f"sha256:{applied}"


async def needs_import(
    db: AsyncSession, key: str, completed_job: IngestJob, existing: Any
) -> bool:
    """Whether an entry sent with unchanged data must import that data too,
    because the dataset isn't known to hold what ``completed_job``, the last
    publish of ``key``, left, or a run of the key is held for review.

    The new sharing was chosen for the entry's data, and what replaced that
    data, such as a restored version, can hold more than the entry shares."""
    if await changed_since_publish(db, completed_job, existing) is not False:
        return True
    return await _held_run_waits(db, key, completed_job)


async def _held_run_waits(db: AsyncSession, key: str, completed_job: IngestJob) -> bool:
    """Whether ``key`` has a run held for review since its last completed
    import. Accepting it later would publish the sharing it was held with,
    so an entry that changes only sharing is queued as a changed entry is."""
    newest = await db.scalar(
        select(DatasetRefreshRun.created_at)
        .join(IngestJob, DatasetRefreshRun.ingest_job_id == IngestJob.id)
        .where(
            IngestJob.user_metadata["manifest_key"].astext == key,
            DatasetRefreshRun.status == "blocked",
        )
        .order_by(desc(DatasetRefreshRun.created_at))
        .limit(1)
    )
    return newest is not None and newest > (
        completed_job.completed_at or completed_job.created_at
    )


async def _refuse_while_data_is_replaced(
    db: AsyncSession, completed_job: IngestJob, existing: Any
) -> None:
    """Raise ``DataChangedDuringPublish`` when the dataset's data changed since
    ``completed_job``, and ``DatasetBusyError`` when a run that may replace it
    is pending or running: that data would land under sharing chosen for other
    data.

    Call holding the dataset's row ``FOR UPDATE``. Inserting a run takes a key
    share of that row for its foreign key, so every run admitted before the
    lock has committed and is read here, and a later one waits for this
    publish to end.
    """
    if await changed_since_publish(db, completed_job, existing) is not False:
        raise DataChangedDuringPublish
    await _refuse_while_a_run_is_active(db, existing)


async def _refuse_while_a_run_is_active(db: AsyncSession, existing: Any) -> None:
    """The second half of ``_refuse_while_data_is_replaced``, on its terms."""
    active = await db.scalar(
        select(DatasetRefreshRun.id)
        .where(
            DatasetRefreshRun.dataset_id == existing.id,
            DatasetRefreshRun.status.in_(ACTIVE_RUN_STATUSES),
        )
        .limit(1)
    )
    if active is not None:
        raise DatasetBusyError(
            "A refresh, replacement or restore is running for this dataset."
        )


async def update_sharing(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields,
    prepared: ManifestPreparedSource,
    completed_job: IngestJob,
    existing: Any,
    *,
    job_metadata: Callable[[ManifestDataset], dict],
    lock_rows: Callable[[], Awaitable[None]],
) -> ManifestApplyEntryResult:
    """Publish the visibility, groups and other details of an entry whose
    data matches ``completed_job``, the last publish of its key, without
    importing it again.

    The caller has admitted the key's owner and found that the entry needs no
    import (``needs_import``). Raises ``DatasetBusyError`` when the dataset's
    data changed before its rows were locked, or a run that may replace it is
    pending or running; applying again once that ends imports changed data. A
    dry run doesn't look for a run, as an update's doesn't.
    ``job_metadata`` builds what an update's job would store for an entry as
    its fields stand, and ``lock_rows`` takes the dataset's catalog rows and
    judges the caller again under them. The job is created and completed in the
    transaction that publishes the sharing, so a refusal or failure leaves
    neither. A dry run writes nothing. Commits.
    """
    details = not changes_only_sharing(dataset, completed_job.user_metadata or {})
    await check_job_capabilities(db, user, job_metadata(dataset))
    await decide_publication(db, fields, dataset, existing)
    await resolve_entry_collection(db, dataset, user, fields, dry_run=request.dry_run)
    await resolve_entry_groups(db, dataset, user, fields, existing)
    metadata = job_metadata(dataset)
    await refuse_a_share_its_job_refuses(db, user, dataset, fields, existing, metadata)
    if details and same_address(prepared.source, completed_job.user_metadata or {}):
        fields.messages.append(raster_not_read_message(dataset))
    if request.dry_run:
        note_more_visible(dataset, fields, existing)
        result = ManifestApplyEntryResult(
            dataset_key=dataset.key,
            action="update",
            dataset_id=existing.id,
            message=DETAILS_WOULD_CHANGE if details else SHARING_WOULD_CHANGE,
        )
        await db.commit()
        return result

    # Before the job is written: its foreign key takes the dataset's row too,
    # and would wait for a busy one with no lock timeout.
    await lock_rows()
    # Refused, not queued as an update, which takes its run slot before these
    # rows and could deadlock with a job that holds the slot and waits for them.
    await _refuse_while_data_is_replaced(db, completed_job, existing)
    result = await _publish_sharing(
        db,
        user,
        dataset,
        fields,
        prepared,
        existing,
        metadata,
        DETAILS_CHANGED if details else SHARING_CHANGED,
    )
    # The publish wrote the entry's title and summary, which the embedding is
    # built from; its task skips text that did not change.
    await defer_embedding(existing)
    return result


def _shared_as_named(
    dataset: ManifestDataset, visibility: str, granted: set[uuid.UUID]
) -> bool:
    """Whether a dataset at ``visibility`` with the groups ``granted`` has
    the sharing ``dataset`` names, an omitted field naming what it has. Role
    grants aren't read, so False can still turn out to change nothing."""
    level = dataset.visibility or visibility
    if dataset.groups is None:
        return level == visibility
    names = [str(group_id) for group_id in dataset.groups]
    return (
        granted == set(dataset.groups)
        and level_with_groups(level, names, False) == visibility
    )


def _narrowed(
    dataset: ManifestDataset, visibility: str, granted: set[uuid.UUID]
) -> ManifestDataset:
    """``dataset`` with the visibility and groups that would let anyone new
    read a dataset at ``visibility`` with the groups ``granted`` taken out:
    what is left lowers the level, removes groups, or omits both."""
    rank = VISIBILITY_ORDER.index
    named = dataset.visibility or visibility
    level = dataset.visibility if rank(named) < rank(visibility) else None
    groups = dataset.groups
    if groups is not None:
        kept = [group_id for group_id in groups if group_id in granted]
        # Naming a group a private dataset keeps from before would let it in.
        # A restricted dataset's groups are all within a wider level's readers.
        activates = visibility == "private" and kept
        within = visibility == "restricted" and rank(named) > rank(visibility)
        groups = None if activates or within else kept
    return dataset.model_copy(update={"visibility": level, "groups": groups})


def _names_more(
    dataset: ManifestDataset,
    visibility: str,
    granted: set[uuid.UUID],
    left_off: set[uuid.UUID],
) -> bool:
    """Whether ``dataset`` names a level or a group, other than those
    ``left_off``, that a dataset at ``visibility`` with the groups ``granted``
    lacks. A private dataset lacks every group."""
    named = set(dataset.groups or ()) - left_off
    if visibility != "private":
        named -= granted
    rank = VISIBILITY_ORDER.index
    return bool(named) or rank(dataset.visibility or visibility) > rank(visibility)


def _narrower_kept_message(
    dataset: ManifestDataset, changed: bool | None, *, by_publish_key: bool
) -> ManifestMessage:
    """Warning A053 for a repeated entry that names wider sharing than its
    dataset has, whose data ``changed`` in GeoLens, None when that can't be
    told: the audience it names was chosen for the data it published."""
    # A publish key widens no sharing, whatever data it sends.
    or_publish = "" if by_publish_key else ", or publish changed data"
    cause = (
        f"{dataset.title!r} was changed in GeoLens since the last publish, while "
        "your data is the same as then. Your data isn't sent again"
        if changed
        else f"GeoLens can't tell whether the data in {dataset.title!r} was "
        "changed since the last publish"
    )
    return ManifestMessage(
        code=EDITED_SINCE_PUBLISH,
        severity="warning",
        message=(
            f"{cause}{' and' if changed else ', so'} the narrower sharing it "
            "has in GeoLens was kept. This publish gives nobody new access to it."
        ),
        fix=(
            f"To share it with more people, change its sharing in GeoLens{or_publish}."
        ),
    )


async def note_data_not_sent(
    db: AsyncSession,
    dataset: ManifestDataset,
    fields: ManifestEntryFields,
    completed_job: IngestJob,
    existing: Any,
) -> None:
    """Add info A053 to a repeated entry whose dataset changed in GeoLens
    since ``completed_job``, the last publish of its key: "unchanged" is said
    of the entry, and the two no longer match. It is no warning, since clients
    stop at those and this publish overwrites nothing. Nothing is added when an
    A053 is there already, or when the job recorded no data version to
    compare."""
    if any(m.code == EDITED_SINCE_PUBLISH for m in fields.messages):
        return
    if not await changed_since_publish(db, completed_job, existing):
        return
    replace = "publish it as new"
    # A publish key may not replace a raster, so it isn't told to try.
    if not (is_publish_key(db) and existing.record.record_type == "raster_dataset"):
        replace = f"change the data in your project and publish again, or {replace}"
    fields.messages.append(
        ManifestMessage(
            code=EDITED_SINCE_PUBLISH,
            severity="info",
            message=(
                f"Your data for {dataset.title!r} is the same as at the last "
                "publish, but the dataset was changed in GeoLens since then. "
                "Your data isn't sent again, and GeoLens keeps its version."
            ),
            fix=(
                "To keep the version in GeoLens, do nothing. To use your data "
                f"instead, {replace}."
            ),
        )
    )


def _kept_warnings(
    dataset: ManifestDataset, refused: ManifestEntryRefused
) -> list[ManifestMessage]:
    """What refused a repeated entry's sharing, as the warnings its skip
    carries."""
    cause = refused.__cause__
    if isinstance(cause, PublicationRefused):
        return [
            public_refused_message(
                dataset,
                "warning",
                publish_key=cause.reason == "key",
                outcome="keeps the sharing it has",
            )
        ]
    return [m.model_copy(update={"severity": "warning"}) for m in refused.messages]


async def _plan_restore(
    db: AsyncSession,
    user: Identity,
    entry: ManifestDataset,
    fields: ManifestEntryFields,
    existing: Any,
    job_metadata: Callable[[ManifestDataset], dict],
) -> dict:
    """Decide in ``fields`` the sharing ``entry`` puts back, and return what
    its job stores. Raises what refuses it; writes nothing."""
    await decide_publication(db, fields, entry, existing)
    fields.messages[:] = [m for m in fields.messages if m.code != STATUS_KEPT]
    await resolve_entry_groups(db, entry, user, fields, existing)
    metadata = {
        key: value for key, value in job_metadata(entry).items() if key in _RESTORE_KEYS
    }
    await check_job_capabilities(db, user, metadata)
    await refuse_a_share_its_job_refuses(db, user, entry, fields, existing, metadata)
    return metadata


async def restore_sharing(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields,
    prepared: ManifestPreparedSource,
    completed_job: IngestJob,
    existing: Any,
    *,
    job_metadata: Callable[[ManifestDataset], dict],
    lock_rows: Callable[[], Awaitable[None]],
) -> ManifestApplyEntryResult | None:
    """Publish the sharing an entry names when it repeats ``completed_job``,
    the last publish of its key, and the dataset is shared otherwise now.
    None, with nothing written but a collection the entry names, when the
    dataset is shared as the entry names or as near to it as this may bring
    it; ``fields`` then holds the warnings that say why. A refused sharing is
    one of those: failing the entry would also refuse the manifest's maps, and
    the map that needs the access may be the one about to give it up.

    Takes what ``update_sharing`` takes and publishes by the same checks. It
    never asks for an import (``needs_import``): the entry chose no new
    sharing, and importing would overwrite changes made in GeoLens, which a
    repeated entry leaves alone. Data that isn't known to be what the job
    left can hold more than the entry shares, so it then only takes access
    away, and warning A053 says when narrower sharing was kept. An apply
    compares and decides holding the catalog rows, which every writer of the dataset's
    sharing or data version takes. Commits only what it publishes, or a dry
    run.
    """
    # A collection the entry creates is written before the rows are taken, as
    # ``update_sharing`` does.
    await resolve_entry_collection(db, dataset, user, fields, dry_run=request.dry_run)
    if dataset.visibility is None and dataset.groups is None:
        return None
    if not request.dry_run:
        await lock_rows()
    record = existing.record
    await db.refresh(record, attribute_names=["visibility", "record_status"])
    visibility = record.visibility
    granted = await granted_now(db, existing.id)
    if _shared_as_named(dataset, visibility, granted):
        return None

    entry = dataset
    changed = await changed_since_publish(db, completed_job, existing)
    if changed is not False:
        entry = _narrowed(dataset, visibility, granted)
        left_off = await note_groups_left_off(db, dataset, user, fields, existing)
        if _names_more(dataset, visibility, granted, left_off):
            fields.messages.append(
                _narrower_kept_message(
                    dataset, changed, by_publish_key=is_publish_key(db)
                )
            )
        await note_data_not_sent(db, dataset, fields, completed_job, existing)
    # A level the dataset has already needs no permission to keep. The status
    # may have been changed in GeoLens too, and stays.
    entry = entry.model_copy(
        update={
            "publication": None,
            "visibility": None if entry.visibility == visibility else entry.visibility,
        }
    )
    noted = list(fields.messages)
    try:
        metadata = await _plan_restore(db, user, entry, fields, existing, job_metadata)
    except ManifestEntryRefused as refused:
        # Drops what the plan decided and warned of: none of it happens.
        fields.messages[:] = noted + _kept_warnings(dataset, refused)
        return None
    left = fields.settled or fields
    if (
        level_with_groups(
            left.visibility or visibility, left.group_names, left.role_granted
        )
        == visibility
        and (granted if left.groups is None else set(left.groups)) == granted
    ):
        return None

    if request.dry_run:
        note_more_visible(entry, fields, existing)
        result = ManifestApplyEntryResult(
            dataset_key=dataset.key,
            action="update",
            dataset_id=existing.id,
            message=(
                SHARING_WOULD_BE_RESTORED
                if changed is False
                else SHARING_WOULD_BE_NARROWED
            ),
        )
        await db.commit()
        return result
    await _refuse_while_a_run_is_active(db, existing)
    return await _publish_sharing(
        db,
        user,
        dataset,
        fields,
        prepared,
        existing,
        metadata,
        SHARING_RESTORED if changed is False else SHARING_NARROWED,
        repeats=True,
    )


async def _described(db: AsyncSession, record: Any) -> dict[str, Any]:
    """What a publish may write on ``record`` besides its groups, as the
    dataset's history names it."""
    await db.refresh(record, attribute_names=[*_RECORDED_FIELDS, "keywords"])
    return {
        **{name: getattr(record, name) for name in _RECORDED_FIELDS},
        "keywords": sorted(row.keyword for row in record.keywords),
    }


async def _publish_sharing(
    db: AsyncSession,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields,
    prepared: ManifestPreparedSource,
    existing: Any,
    metadata: dict,
    message: str,
    *,
    repeats: bool = False,
) -> ManifestApplyEntryResult:
    """Publish what ``metadata`` stores onto ``existing``, holding its catalog
    rows, with the job that records it. ``repeats`` says the entry repeats
    its key's last publish. Commits."""
    record = existing.record
    described = await _described(db, record)
    before = (record.visibility, record.record_status)
    granted = await granted_now(db, existing.id)
    # For a changed entry this is the record of its publish, which the next
    # apply of the key compares against, as it does a replacement's.
    job = ledger.create(
        db,
        created_by=user.id,
        status="running",
        dataset_id=existing.id,
        source_filename=prepared.source_filename,
        source_layer=prepared.source_layer,
        user_metadata={**metadata, SHARING_ONLY_METADATA_KEY: True},
    )
    await db.flush()
    # The checks a replacement's worker makes under the same rows, and its
    # refusals, which fail the entry and roll back everything above.
    await require_submitter_can_write(
        db, existing, job, capability=metadata.get(ADMITTED_CAPABILITY_METADATA_KEY)
    )
    # Local: the task module imports the ingest pipeline.
    from app.processing.ingest.tasks_common import apply_manifest_replacement

    await apply_manifest_replacement(
        db, existing, job_id=str(job.id), user_id=str(user.id), user_metadata=metadata
    )
    note_raced_warnings(fields, dataset, job)
    left_with = await granted_now(db, existing.id)
    fields.messages += more_visible_messages(
        dataset,
        before,
        (record.visibility, record.record_status),
        added_groups=bool(left_with - granted),
        group_names=(fields.settled or fields).group_names,
        published=True,
    )
    details: dict[str, object] = {
        name: value
        for name, value in (await _described(db, record)).items()
        if value != described[name]
    }
    if fields.groups is not None:
        details["group_ids"] = sorted(map(str, left_with))
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="metadata.edit",
            resource_type="dataset",
            resource_id=existing.id,
            details=details,
        ),
    )
    if repeats:
        # The key's last publish stays the one the next apply compares
        # against: it says which data version was published, and a run held
        # for review since then must stay newer than it.
        job.user_metadata = {
            key: value
            for key, value in (job.user_metadata or {}).items()
            if key != _MANIFEST_KEY
        }
    await db.flush()
    await ledger.complete(db, job.id, job.attempt_id, mirror=job)
    if prepared.kind == "upload" and prepared.upload is not None:
        message += " Cancel the unused upload."
    result = ManifestApplyEntryResult(
        dataset_key=dataset.key,
        action="update",
        job_id=job.id,
        unused_upload_id=prepared.upload.job_id if prepared.upload else None,
        dataset_id=existing.id,
        message=message,
    )
    result.mark_settled()
    await db.commit()
    await invalidate_catalog_cache()
    return result
