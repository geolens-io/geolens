"""Where a version 2 manifest entry's publication is decided and judged again.

``effective_publication`` (``platform/record_audience.py``) holds every rule.
This module gathers its inputs at each door that writes or reuses a manifest
job: the apply, a held or in-flight job the apply would reuse, and the worker
that publishes the job. Version 1 jobs, which store no ``manifest_version``,
and jobs no manifest created take none of this: their worker only refuses a
public visibility the restriction no longer lets their submitter set
(``refuse_restricted_public``).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity

from app.core.permissions import UPLOAD
from app.platform.jobs.models import (
    ACCEPTED_FROM_JOB_METADATA_KEY,
    ADMITTED_CAPABILITY_METADATA_KEY,
    ADMITTED_RAW_SOURCE_METADATA_KEY,
    ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY,
    ADMITTED_PUBLISH_KEY_METADATA_KEY,
    IngestJob,
    held_run_submitter,
    publication_owner,
)
from app.platform.record_audience import (
    Publication,
    PublicationRefused,
    effective_publication,
    may_set_public,
    settled_visibility,
)
from app.platform.request_credential import is_publish_key, stamp_publish_key
from app.platform.write_fence import system_write
from app.processing.ingest.manifest_dataset_fields import (
    COLLECTION_METADATA_KEY,
    GROUPS_METADATA_KEY,
    MANIFEST_VERSION_METADATA_KEY,
    PUBLIC_FALLBACK_KIND,
    PUBLIC_FALLBACK_METADATA_KEY,
    REQUESTED_GROUPS_METADATA_KEY,
    REQUESTED_VISIBILITY_METADATA_KEY,
    WIDENING_KEPT_KIND,
    ManifestEntryFields,
    ManifestEntryRefused,
    append_job_warning,
    changed_since_publish,
    check_job_capabilities,
    job_is_refused,
    load_submitter,
    public_refused_message,
    resolve_entry_groups,
    settle_job_groups,
    widening_kept_message,
)
from app.processing.ingest.manifest_maps import OTHER_REFUSAL
from app.processing.ingest.manifest_schemas import (
    ManifestDataset,
    ManifestMessage,
    ManifestPublication,
)
from app.processing.ingest.manifest_sources import (
    ManifestSourceError,
    intended_status,
    manifest_dataset_fingerprint,
    manifest_job_metadata,
    repeated_entry,
)

INTENT_REQUIRED = "A021"
STATUS_KEPT = "A022"

# What a job publishes besides its source, which depends on who applies and
# when, and so can differ for an unchanged entry: the decision and the policy
# a later door judges it by again.
_POLICY_KEYS = (
    "visibility",
    "record_status",
    PUBLIC_FALLBACK_METADATA_KEY,
    GROUPS_METADATA_KEY,
)
# And what a held job, which the apply reserved in full, records besides.
_HELD_KEYS = (COLLECTION_METADATA_KEY, ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY)


def _same_policy(stored: dict, effective: dict, keys: tuple[str, ...] = ()) -> bool:
    """Whether a stored job publishes as ``effective`` would, by the same
    policy: the same fallback, and a publish key's limits when, and only
    when, a key applies."""
    return all(
        _policy_value(stored, key) == _policy_value(effective, key)
        for key in (*_POLICY_KEYS, *keys)
    ) and bool(stored.get(ADMITTED_PUBLISH_KEY_METADATA_KEY)) == bool(
        effective.get(ADMITTED_PUBLISH_KEY_METADATA_KEY)
    )


def _policy_value(metadata: dict, key: str) -> object:
    """What a job publishes under ``key``. Groups compare as a set, since a
    plan lists them by name and a group can be renamed while its job waits;
    no groups entry stays distinct from an empty one."""
    value = metadata.get(key)
    if key == GROUPS_METADATA_KEY and isinstance(value, list):
        return frozenset(str(group_id) for group_id in value)
    return value


def is_version_2(metadata: dict) -> bool:
    return metadata.get(MANIFEST_VERSION_METADATA_KEY) == "2"


def changes_only_sharing(dataset: ManifestDataset, stored: dict) -> bool:
    """Whether a version 2 entry repeats the version 2 run with metadata
    ``stored`` but for its visibility and groups.

    The run's fingerprint covers the visibility and groups it was sent with,
    which its metadata also records, so the entry is fingerprinted again with
    those in place of its own. A record that no longer parses matches nothing.
    """
    if not is_version_2(stored):
        return False
    groups = stored.get(REQUESTED_GROUPS_METADATA_KEY)
    try:
        as_sent = dataset.model_copy(
            update={
                "visibility": stored.get(REQUESTED_VISIBILITY_METADATA_KEY),
                "groups": None
                if groups is None
                else [uuid.UUID(str(group_id)) for group_id in groups],
            }
        )
    except (TypeError, ValueError):
        return False
    fingerprint = manifest_dataset_fingerprint(as_sent)
    return repeated_entry(as_sent, fingerprint, stored) is not None


def entry_job_metadata(
    db: AsyncSession,
    dataset: ManifestDataset,
    prepared: Any,
    fingerprint: str,
    fields: ManifestEntryFields | None,
    dataset_id: uuid.UUID | None,
    *,
    admitted_public: bool,
) -> dict[str, object]:
    """What an entry's job records: the manifest ledger and what its doors
    admitted, which the publish checks again. ``admitted_public`` is whether
    the restricted-public gate admitted the caller as an admin."""
    metadata = {
        **manifest_job_metadata(
            dataset, prepared, fingerprint=fingerprint, fields=fields
        )
    }
    stamp_publish_key(db, metadata)
    if dataset_id is not None:
        metadata["reupload"] = True
        metadata["dataset_id"] = str(dataset_id)
        if is_publish_key(db) and fields is None:
            # Version 1's comes from the intent, applied later over whatever
            # the visibility is by then, so the update keeps it.
            metadata.pop("visibility", None)
        metadata[ADMITTED_CAPABILITY_METADATA_KEY] = UPLOAD
        if admitted_public:
            metadata[ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY] = True
        if prepared.kind not in ("http", "upload"):
            metadata[ADMITTED_RAW_SOURCE_METADATA_KEY] = True
    return metadata


def intent_required_message(dataset: ManifestDataset) -> ManifestMessage:
    """Error A021: an entry that creates a dataset names no status for it."""
    return ManifestMessage(
        code=INTENT_REQUIRED,
        severity="error",
        message=(
            f"{dataset.title!r} would be a new dataset, and a new dataset needs "
            "publication.intent to set its status."
        ),
        fix="Send publication.intent, for example draft or published.",
    )


def status_kept_message(dataset: ManifestDataset, status: str) -> ManifestMessage:
    """Info A022: an update that names no status keeps the dataset's."""
    return ManifestMessage(
        code=STATUS_KEPT,
        severity="info",
        message=(
            f"{dataset.title!r} keeps its current status, {status!r}: the "
            "entry sets no publication.intent."
        ),
    )


def replaced_dataset_gone_message(dataset: ManifestDataset) -> ManifestMessage:
    """Error A099 for an entry whose queued or running job replaces a dataset
    deleted since: that job ends without publishing, and the key is free once
    it has."""
    return ManifestMessage(
        code=OTHER_REFUSAL,
        severity="error",
        message=(
            f"The publish of {dataset.title!r} already queued or running "
            "replaces a dataset that has since been deleted, so it will "
            "publish nothing."
        ),
        fix="Wait for that publish to end, then publish again to create the dataset.",
    )


class ReplacedDatasetGone(ManifestSourceError):
    """The refusal of an entry whose queued or running job ``job_id``
    replaces a dataset deleted since: error A099 for a version 2 entry, the
    same words with no code for a version 1 entry."""

    def __init__(
        self, dataset: ManifestDataset, job_id: uuid.UUID, *, coded: bool
    ) -> None:
        refusal = replaced_dataset_gone_message(dataset)
        super().__init__(
            refusal.message if coded else f"{refusal.message} {refusal.fix}"
        )
        self.job_id = job_id
        if coded:
            self.messages = [refusal]


def _record_now(record: Any) -> tuple[str, str]:
    return record.visibility, record.record_status


async def _entry_publication(
    db: AsyncSession, fields: ManifestEntryFields, dataset: ManifestDataset, record
) -> Publication:
    now = None
    if record is not None:
        await db.refresh(record, attribute_names=["visibility", "record_status"])
        now = _record_now(record)
    return effective_publication(
        dataset.visibility,
        intended_status(dataset),
        fields.public_fallback,
        may_set_public=fields.may_set_public,
        is_key=is_publish_key(db),
        now=now,
    )


async def decide_publication(
    db: AsyncSession,
    fields: ManifestEntryFields | None,
    dataset: ManifestDataset,
    existing: Any,
) -> None:
    """Decide what a version 2 entry that writes will publish: the visibility
    its job stores and the status it leaves, warning A020 when public fell
    back to internal, A056 when a publish key keeps a level it may not widen,
    and info A022 when an update keeps its status. A refusal fails the
    entry."""
    if fields is None:
        return
    record = existing.record if existing is not None else None
    try:
        result = await _entry_publication(db, fields, dataset, record)
    except PublicationRefused as refused:
        if refused.reason == "widening":
            raise ManifestSourceError(refused.message) from refused
        raise ManifestEntryRefused(
            [
                public_refused_message(
                    dataset, "error", publish_key=refused.reason == "key"
                )
            ]
        ) from refused
    fields.visibility = result.visibility
    fields.record_status = result.record_status
    if result.record_status is None and record is not None:
        fields.record_status = record.record_status
        fields.messages.append(status_kept_message(dataset, record.record_status))
    if result.widening_refused:
        level = "internal" if dataset.visibility == "public" else dataset.visibility
        fields.messages.append(widening_kept_message(dataset, str(level)))
    if result.fell_back_for is not None:
        fields.messages.append(
            public_refused_message(
                dataset, "warning", publish_key=result.fell_back_for == "key"
            )
        )


async def judge_update(
    db: AsyncSession,
    user: Identity,
    fields: ManifestEntryFields | None,
    dataset: ManifestDataset,
    completed_job: Any,
    existing: Any,
    *,
    metadata: dict,
    dry_run: bool,
) -> None:
    """A version 2 update's capabilities, judged on the job ``metadata`` it
    would queue, and A053 when the dataset's data changed since the last
    publish."""
    if fields is None:
        return
    await check_job_capabilities(db, user, metadata)
    if await changed_since_publish(db, completed_job, existing):
        fields.note_edits_since_publish(dataset, existing, dry_run=dry_run)


async def _replaced_dataset(
    db: AsyncSession,
    dataset: ManifestDataset,
    job: IngestJob,
    fields: ManifestEntryFields | None,
) -> Any:
    """The dataset ``job`` replaces, None for a create. Raises
    ``ReplacedDatasetGone`` for a replacement whose dataset is gone, which
    creates none."""
    existing = None
    if job.dataset_id is not None:
        from app.platform.extensions import get_processing_port

        existing = await get_processing_port().get_dataset(db, job.dataset_id)
    # Deleting the dataset also clears the job's dataset_id, so only the
    # job's metadata tells a replacement from a create still to publish.
    if existing is None and (job.user_metadata or {}).get("reupload"):
        raise ReplacedDatasetGone(dataset, job.id, coded=fields is not None)
    return existing


@asynccontextmanager
async def refusing_a_gone_replacement(
    db: AsyncSession,
    dataset: ManifestDataset,
    job: IngestJob,
    fields: ManifestEntryFields | None,
) -> AsyncIterator[None]:
    """Answer an entry for the in-flight ``job`` inside, raising
    ``ReplacedDatasetGone`` in place of whatever the answer raised once the
    dataset the job replaces is gone.

    A delete that commits after the dataset was looked up surfaces later as
    the ORM's error on a row that no longer exists, or as an owner check
    that finds no owner, so the dataset is looked up again on any refusal."""
    try:
        yield
    except (InvalidRequestError, ManifestSourceError):
        await _replaced_dataset(db, dataset, job, fields)
        raise


async def in_flight_job_matches(
    db: AsyncSession,
    user: Identity,
    fields: ManifestEntryFields | None,
    dataset: ManifestDataset,
    job: IngestJob,
) -> bool:
    """Whether an in-flight job of an unchanged entry publishes what this
    apply would, by the same policy and to the same groups. ``fields`` then
    holds the groups that job will share with, judged as its publish judges
    them. A version 1 apply reuses only a version 1 job.

    Raises the refusal of a group change this apply would be refused when
    the job's publish will be refused too, of a job the caller's roles no
    longer cover, which its publish fails, and of a job replacing a dataset
    that is gone, which creates none."""
    metadata = job.user_metadata or {}
    existing = await _replaced_dataset(db, dataset, job, fields)
    if fields is None:
        return not is_version_2(metadata)
    if not is_version_2(metadata):
        return False
    try:
        await decide_publication(db, fields, dataset, existing)
    except ManifestSourceError:
        fields.messages.clear()
        return False
    try:
        await resolve_entry_groups(db, dataset, user, fields, existing)
    except ManifestEntryRefused:
        # The job plans from the grants it was submitted over, under the
        # credential that submitted it, so it can publish a share planned now
        # would refuse; it isn't this entry's then.
        by_key = bool(metadata.get(ADMITTED_PUBLISH_KEY_METADATA_KEY))
        if by_key == is_publish_key(db) and await job_is_refused(
            db, user, dataset, fields, existing, metadata
        ):
            raise
        fields.messages.clear()
        return False
    effective = {
        "visibility": fields.visibility,
        "record_status": intended_status(dataset),
        PUBLIC_FALLBACK_METADATA_KEY: fields.public_fallback,
        ADMITTED_PUBLISH_KEY_METADATA_KEY: is_publish_key(db),
    }
    if fields.groups is not None:
        effective[GROUPS_METADATA_KEY] = [str(group_id) for group_id in fields.groups]
    if not _same_policy(metadata, effective):
        return False
    await check_job_capabilities(db, user, metadata)
    await settle_job_groups(db, user, dataset, fields, existing, metadata)
    return True


def accepted_run_retried(
    user: Identity,
    fields: ManifestEntryFields | None,
    job: IngestJob,
) -> bool:
    """Whether this apply, whose entry repeats the in-flight ``job``'s
    (``repeated_entry``), repeats the held run that job accepted, sent by
    the account that submitted it.

    Judged on what the accepted job carries from the held one besides its
    entry: its manifest version and, in version 2, its public fallback. The
    caller's roles and groups now are not judged."""
    metadata = job.user_metadata or {}
    return (
        held_run_submitter(job) == user.id
        and isinstance(metadata.get(ACCEPTED_FROM_JOB_METADATA_KEY), str)
        and is_version_2(metadata) == (fields is not None)
        and (
            fields is None
            or metadata.get(PUBLIC_FALLBACK_METADATA_KEY) == fields.public_fallback
        )
    )


async def settle_accepted_retry(
    db: AsyncSession,
    fields: ManifestEntryFields | None,
    dataset: ManifestDataset,
    job: IngestJob,
) -> str | None:
    """Set a version 2 retry ``accepted_run_retried`` matched to the
    visibility the accepted ``job`` publishes, which an accept may have
    narrowed, and the status it leaves, and return the visibility. Raises the
    refusal of a replacement whose dataset is gone."""
    existing = await _replaced_dataset(db, dataset, job, fields)
    if fields is None:
        return None
    metadata = job.user_metadata or {}
    fields.visibility = metadata.get("visibility")
    fields.record_status = metadata.get("record_status")
    if fields.record_status is None and existing is not None:
        await db.refresh(existing.record, attribute_names=["record_status"])
        fields.record_status = existing.record.record_status
    return fields.visibility


async def held_job_matches(
    db: AsyncSession,
    held: Any,
    fields: ManifestEntryFields | None,
    effective: dict,
    *,
    user: Identity,
    entry: ManifestDataset,
    existing: Any,
) -> bool:
    """Whether the held entry ``held`` answers for this apply: its job is of
    the same version and stores the publication this apply decided,
    ``effective``. Otherwise the entry is queued past the hold, as a changed
    entry is. For a version 2 entry over ``existing``, ``fields`` then holds
    the groups an Accept of that job leaves, judged as its publish judges
    them.

    An entry without an intent that repeats a held run with one is judged
    with that run's status and, when the run answers, takes its intent and
    reports its status. When it doesn't, the entry is left as sent, so its
    own job keeps the dataset's status."""
    if held is None:
        return False
    job = await db.get(IngestJob, held.job_id)
    if job is None:
        return False
    stored = job.user_metadata or {}
    if is_version_2(stored) != (fields is not None):
        return False
    if fields is None:
        return True
    adopted = entry.publication is None and isinstance(
        stored.get("manifest_publication_intent"), str
    )
    if adopted:
        effective = {**effective, "record_status": stored.get("record_status")}
    if not _same_policy(stored, effective, _HELD_KEYS):
        return False
    await settle_job_groups(db, user, entry, fields, existing, stored)
    if adopted:
        entry.publication = ManifestPublication(
            intent=stored["manifest_publication_intent"]
        )
        fields.record_status = stored.get("record_status")
        fields.messages[:] = [m for m in fields.messages if m.code != STATUS_KEPT]
    return True


async def settle_stored_publication(
    session: AsyncSession, job: IngestJob | uuid.UUID, record: Any, user_metadata: dict
) -> dict:
    """Judge a version 2 job's publication again against ``record`` as
    committed now, holding its rows (None for a create), with its submitter's
    standing and the restriction as they are now. Any other job goes through
    ``refuse_restricted_public`` and publishes its metadata as stored.

    The publish writes the narrower of the stored and the recomputed
    visibility (``settled_visibility``). A recompute whose refused public
    fell back to internal by the stored fallback adds an A020 job warning, a
    publish key's widening that keeps the level an A056 one; a public refused
    by the restriction raises ``PublicVisibilityRefused`` and any other
    refusal ``WideningRefused``. Returns the metadata to publish
    from.
    """
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY
    from app.processing.ingest.publication import (
        PublicVisibilityRefused,
        WideningRefused,
    )

    if not is_version_2(user_metadata):
        await refuse_restricted_public(session, job, record, user_metadata)
        return user_metadata
    if isinstance(job, uuid.UUID):
        job = await session.get(IngestJob, job)
    submitter = await load_submitter(session, job.created_by if job else None)
    if job is None or submitter is None:
        raise WideningRefused
    is_key = bool(user_metadata.get(ADMITTED_PUBLISH_KEY_METADATA_KEY))
    now = None
    if record is not None:
        await session.refresh(record, attribute_names=["visibility", "record_status"])
        now = _record_now(record)
    try:
        result = effective_publication(
            user_metadata.get(REQUESTED_VISIBILITY_METADATA_KEY),
            user_metadata.get("record_status"),
            user_metadata.get(PUBLIC_FALLBACK_METADATA_KEY),
            may_set_public=may_set_public(
                is_key=is_key,
                is_admin=any(role.name == "admin" for role in submitter.roles),
                restricted=bool(await RESTRICT_PUBLIC_VISIBILITY.get_uncached(session)),
            ),
            is_key=is_key,
            now=now,
        )
    except PublicationRefused as refused:
        if refused.reason == "restriction":
            raise PublicVisibilityRefused from None
        raise WideningRefused from None
    stored = user_metadata.get("visibility")
    if result.widening_refused:
        requested = user_metadata.get(REQUESTED_VISIBILITY_METADATA_KEY)
        append_job_warning(
            job,
            {
                "kind": WIDENING_KEPT_KIND,
                "details": {
                    "visibility": "internal" if requested == "public" else requested
                },
            },
        )
    if result.fell_back_for is not None and result.visibility != stored:
        append_job_warning(
            job,
            {"kind": PUBLIC_FALLBACK_KIND, "details": {"reason": result.fell_back_for}},
        )
    settled = {
        key: value for key, value in user_metadata.items() if key != "visibility"
    }
    visibility = settled_visibility(stored, result.visibility, now and now[0])
    if visibility is not None:
        settled["visibility"] = visibility
    return settled


async def refuse_restricted_public(
    session: AsyncSession, job: IngestJob | uuid.UUID, record: Any, user_metadata: dict
) -> None:
    """Raise ``PublicVisibilityRefused`` when a job that is not a version 2
    manifest job would make its dataset public while public visibility is
    restricted to admins now and the account it publishes for
    (``publication_owner``, the one admission judged) is not one now,
    whatever its admission recorded.

    ``record`` is the dataset's record, held, or None for a create. An update
    applies a visibility only from a manifest job, and one whose record is
    already public widens nothing, so neither is refused.
    """
    from app.core.persistent_config import RESTRICT_PUBLIC_VISIBILITY
    from app.processing.ingest.publication import PublicVisibilityRefused

    if user_metadata.get("visibility") != "public":
        return
    if record is not None:
        if "manifest_key" not in user_metadata:
            return
        await session.refresh(record, attribute_names=["visibility"])
        if record.visibility == "public":
            return
    if not await RESTRICT_PUBLIC_VISIBILITY.get_uncached(session):
        return
    if isinstance(job, uuid.UUID):
        job = await session.get(IngestJob, job)
    owner = await load_submitter(session, publication_owner(job) if job else None)
    if owner is None or not any(role.name == "admin" for role in owner.roles):
        raise PublicVisibilityRefused


async def settle_created_publication(
    session: AsyncSession, job: IngestJob, record: Any, user_metadata: dict
) -> None:
    """Judge a create's publication once more as the last step before it
    commits, after the waits, scans and storage writes since
    ``settle_stored_publication`` first decided it, and narrow the new
    ``record`` to the result. A private record the create already shared
    with its groups stays restricted. Raises as that does."""
    settled = await settle_stored_publication(session, job, None, user_metadata)
    visibility = settled.get("visibility", "private")
    if visibility == "private" and record.visibility == "restricted":
        return
    # ``settle_stored_publication`` judged the submitter just above.
    with system_write(session, "a worker narrowing the record it created"):
        record.visibility = visibility
        await session.flush()
