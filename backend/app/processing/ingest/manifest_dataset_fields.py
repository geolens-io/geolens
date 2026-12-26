"""Version 2 dataset fields of a manifest entry: visibility, collection and the
coded messages an apply reports, plus what the ingest tail applies later.

Catalog access goes through ``ProcessingPort``; this module imports no catalog
code.
"""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity, IdentityRole, IdentitySnapshot
from app.core.permissions import EDIT_METADATA
from app.platform.extensions import get_permission_extension, get_processing_port
from app.platform.jobs.models import (
    ADMITTED_CAPABILITY_METADATA_KEY,
    ADMITTED_PUBLISH_KEY_METADATA_KEY,
    MANIFEST_VERSION_METADATA_KEY,
    IngestJob,
)
from app.platform.request_credential import (
    ApiKeyCredential,
    acting_with,
)
from app.platform.record_audience import (
    PUBLIC_REFUSED_KEY_FIX,
    PUBLIC_REFUSED_RESTRICTION_FIX,
    audience_phrase,
    readable_level,
    settled_visibility,
    widens_audience,
)
from app.processing.ingest.manifest_schemas import (
    MAX_MANIFEST_ATTRIBUTES,
    MAX_MANIFEST_GROUPS,
    ManifestApplyEntryResult,
    ManifestApplyRequest,
    ManifestAttribute,
    ManifestDataset,
    ManifestMessage,
)
from app.processing.ingest.manifest_sources import (
    ManifestSourceError,
    intended_status,
)

import structlog
from sqlalchemy import text

log = structlog.get_logger()

PUBLIC_RESTRICTED = "A020"
KEY_NOT_WRITABLE = "A050"
COLLECTION_REFUSED = "A033"
# What the port answers when the collection row stayed locked.
COLLECTION_BUSY_CODE = "collection_busy"
EDITED_SINCE_PUBLISH = "A053"
RASTER_NOT_REPLACED = "A054"
SHARING_KEPT = "A056"
MORE_VISIBLE = "A057"
GROUP_LEFT_OFF = "A058"
ATTRIBUTE_UNMATCHED = "A092"

TILE_CACHE_VERSION_METADATA_KEY = "manifest_tile_cache_version"
COLLECTION_METADATA_KEY = "manifest_collection_id"
ATTRIBUTES_METADATA_KEY = "manifest_attributes"
REQUESTED_VISIBILITY_METADATA_KEY = "manifest_requested_visibility"
PUBLIC_FALLBACK_METADATA_KEY = "manifest_public_fallback"
GROUPS_METADATA_KEY = "manifest_groups"
# The groups the entry named, whatever share its plan permitted: a publish
# never leaves its data with a group outside them.
REQUESTED_GROUPS_METADATA_KEY = "manifest_groups_requested"
# The dataset's visibility when the apply planned its groups.
GROUPS_PLANNED_FROM_METADATA_KEY = "manifest_groups_planned_from"
# And its groups then.
GROUPS_GRANTED_METADATA_KEY = "manifest_groups_granted"
WIDENING_KEPT_KIND = "manifest_widening_kept"
PUBLIC_FALLBACK_KIND = "manifest_public_fallback"

# Job warning kinds, which a client reads as the codes beside them.
COLLECTION_REFUSED_KIND = "manifest_collection_refused"
ATTRIBUTE_UNMATCHED_KIND = "manifest_attribute_unmatched"
GROUPS_LEFT_OFF_KIND = "manifest_groups_left_off"


def public_refused_message(
    dataset: ManifestDataset,
    severity: str,
    *,
    publish_key: bool,
    outcome: str | None = None,
) -> ManifestMessage:
    """A020; ``outcome`` says what became of the dataset when it was neither
    refused nor shared with the organization."""
    reason, fix = (
        ("A publish key can't make anything public", PUBLIC_REFUSED_KEY_FIX)
        if publish_key
        else (
            "Public visibility is restricted on this server",
            PUBLIC_REFUSED_RESTRICTION_FIX,
        )
    )
    outcome = outcome or (
        "was not published"
        if severity == "error"
        else f"is shared with {audience_phrase('internal')} instead"
    )
    return ManifestMessage(
        code=PUBLIC_RESTRICTED,
        severity=severity,
        message=f"{reason}, so {dataset.title!r} {outcome}.",
        fix=fix,
    )


def raster_not_replaced_message(dataset: ManifestDataset) -> ManifestMessage:
    """Error A054: a publish key may not replace a raster's data."""
    return ManifestMessage(
        code=RASTER_NOT_REPLACED,
        severity="error",
        message=(
            f"A publish key can't replace raster data, so {dataset.title!r} "
            "was not updated: a replaced raster can't be restored."
        ),
        fix="Publish it as new, or use a key with full access.",
    )


def raster_not_read_message(dataset: ManifestDataset) -> ManifestMessage:
    """Warning A054: a publish key updated the details of a raster whose file
    is named by its address, so nobody looked whether that file changed."""
    return ManifestMessage(
        code=RASTER_NOT_REPLACED,
        severity="warning",
        message=(
            f"A publish key can't replace raster data, so {dataset.title!r} "
            "keeps the data it has. GeoLens didn't read the file at its address "
            "again."
        ),
        fix="If that file has changed, publish it as new.",
    )


def widening_kept_message(dataset: ManifestDataset) -> ManifestMessage:
    """A056 for an entry whose wider level a publish key may not set."""
    return ManifestMessage(
        code=SHARING_KEPT,
        severity="warning",
        message=(
            f"A publish key can't share {dataset.title!r} with more people, so "
            "it keeps the sharing it has in GeoLens."
        ),
        fix="To share it with more people, change its sharing in GeoLens.",
    )


class ManifestEntryRefused(ManifestSourceError):
    """An entry refused with coded messages; nothing is queued for it."""

    def __init__(self, messages: list[ManifestMessage]) -> None:
        super().__init__(messages[0].message)
        self.messages = messages


@dataclass
class ManifestEntryFields:
    """What a version 2 entry decides before its job is reserved."""

    visibility: str | None
    public_fallback: str | None = None
    # The status the entry's job leaves: its intent's, or the dataset's own
    # for an update that names none.
    record_status: str | None = None
    collection_id: uuid.UUID | None = None
    # The groups the entry shares its dataset with, None to keep its groups.
    groups: list[uuid.UUID] | None = None
    group_names: list[str] | None = None
    groups_added: bool = False
    # Whether a role grant keeps the dataset restricted without groups.
    role_granted: bool = False
    # The dataset's visibility and groups when the groups were planned, None
    # for a create.
    groups_planned_from: str | None = None
    groups_granted: list[uuid.UUID] = field(default_factory=list)
    messages: list[ManifestMessage] = field(default_factory=list)
    # Whether the gate let the caller name public, for an entry that writes;
    # a skip writes nothing, so it applies no fallback.
    may_set_public: bool = True
    # The held-back warning A056 the share planned now gave, if any.
    held_back_message: ManifestMessage | None = None
    # For the queued or held job this entry matched: error A056 when it will
    # be refused for the groups it leaves the dataset with, and, once its own
    # share was planned, the held-back warnings it gives in place of the one
    # above.
    job_refusal: ManifestMessage | None = None
    job_refused_because: str | None = None
    job_refused_publishing: bool = False
    # What the job a fresh replacement queues leaves, as ``settle_job_groups``
    # predicts it: the entry answers with it, while its own fields above
    # hold what the job stores.
    settled: ManifestEntryFields | None = None
    job_held_back: list[ManifestMessage] | None = None

    @classmethod
    def of(
        cls, request: ManifestApplyRequest, dataset: ManifestDataset
    ) -> ManifestEntryFields | None:
        """None for a version 1 request, whose entries take none of this."""
        if request.manifest_version != "2":
            return None
        return cls(
            visibility=dataset.visibility, public_fallback=request.public_fallback
        )

    def note_edits_since_publish(
        self,
        dataset: ManifestDataset,
        existing: Any,
        *,
        dry_run: bool,
    ) -> None:
        """Warn that the dataset's data changed since its key's last publish.

        A dry run asks whether to replace; an apply has queued the replacement
        and says where the previous version can be restored. A replaced raster
        keeps no previous version, so its warning says the data it replaces
        can't be restored.
        """
        self.messages.append(
            _edits_warning(dataset, existing, "dry_run" if dry_run else "queued")
        )

    def word_edits_as_held(self, dataset: ManifestDataset, existing: Any) -> None:
        """Re-word an A053 for a held replacement: nothing is overwritten
        until its run is accepted."""
        self.messages = [
            _edits_warning(dataset, existing, "held")
            if m.code == EDITED_SINCE_PUBLISH
            else m
            for m in self.messages
        ]


_KEEP_OR_REPLACE = "To keep that data, publish as new. To replace it, publish anyway."


def _edits_warning(
    dataset: ManifestDataset, existing: Any, stage: Literal["dry_run", "queued", "held"]
) -> ManifestMessage:
    record = getattr(existing, "record", None)
    is_raster = getattr(record, "record_type", None) == "raster_dataset"
    title = dataset.title
    if stage == "dry_run" and is_raster:
        message = (
            f"The data in {title!r} was changed in GeoLens since the last "
            "publish. Replacing discards it, and a replaced raster can't be "
            "restored."
        )
        fix = _KEEP_OR_REPLACE
    elif stage == "dry_run":
        message = (
            f"Features in {title!r} were edited in GeoLens since the last "
            "publish. Replacing discards those edits; the previous version "
            "stays restorable once."
        )
        fix = _KEEP_OR_REPLACE
    elif stage == "queued" and is_raster:
        message = (
            f"The data in {title!r} was changed in GeoLens since the last "
            "publish, and the queued replacement discards it. A replaced "
            "raster can't be restored, so the changed data can't be recovered "
            "once the replacement runs."
        )
        fix = "Next time, publish as new, or check the publish before you send it."
    elif stage == "queued":
        message = (
            f"{title!r} was changed in GeoLens since the last publish, and the "
            "queued replacement overwrites those changes. The previous "
            "version stays restorable once."
        )
        fix = "To get the changes back, restore it from Version History."
    elif is_raster:
        message = (
            f"The data in {title!r} was changed in GeoLens since the last "
            "publish. Accepting the held replacement discards it, and a "
            "replaced raster can't be restored."
        )
        fix = "Don't accept the held run if the changed data is still needed."
    else:
        message = (
            f"{title!r} was changed in GeoLens since the last publish. "
            "Accepting the held replacement overwrites those changes; the "
            "previous version stays restorable once."
        )
        fix = "Accept the held run to publish, or leave it to keep the changes."
    return ManifestMessage(
        code=EDITED_SINCE_PUBLISH, severity="warning", message=message, fix=fix
    )


def required_capabilities(metadata: dict, recorded: str | None) -> list[str]:
    """What a job's submitter must still hold: the capability its door
    recorded, and ``edit_metadata`` for a manifest job that writes attribute
    text or groups onto the dataset it replaces, as the attribute edit and
    the sharing route need."""
    needed = [recorded] if recorded is not None else []
    edits_metadata = (
        metadata.get("manifest_key")
        and metadata.get("reupload")
        and (
            metadata.get(ATTRIBUTES_METADATA_KEY)
            or metadata.get(GROUPS_METADATA_KEY) is not None
        )
    )
    if edits_metadata and EDIT_METADATA not in needed:
        needed.append(EDIT_METADATA)
    return needed


async def _require(db: AsyncSession, user: Identity, capability: str) -> None:
    """Refuse an entry the caller's roles, as committed now, don't cover."""
    submitter = await load_submitter(db, user.id)
    if submitter is None or not await get_permission_extension().check_permission(
        db, submitter, capability, user_roles={r.name for r in submitter.roles}
    ):
        raise ManifestSourceError(f"Missing permission: {capability}")


async def check_job_capabilities(
    db: AsyncSession, user: Identity, metadata: dict
) -> None:
    """Refuse an entry whose job the caller's roles don't cover, judged as
    the publish judges it, on the account as committed now."""
    for capability in required_capabilities(
        metadata, metadata.get(ADMITTED_CAPABILITY_METADATA_KEY)
    ):
        await _require(db, user, capability)


def report_entry(
    fields: ManifestEntryFields | None, result: ManifestApplyEntryResult
) -> ManifestApplyEntryResult:
    """Give a version 2 entry's result its messages and planned groups,
    whatever it did: a held run still carries what the entry decided."""
    if fields is not None and result.action != "error":
        result.messages = [*(result.messages or []), *fields.messages]
        ends = fields.settled or fields
        result.decide(
            ends.visibility,
            ends.group_names,
            ends.role_granted,
            ends.groups,
            record_status=ends.record_status,
        )
    return result


def _left_off_message(dataset: ManifestDataset, group_ids: list[uuid.UUID]):
    listed = ", ".join(str(group_id) for group_id in group_ids)
    return ManifestMessage(
        code=GROUP_LEFT_OFF,
        severity="warning",
        message=(
            f"{dataset.title!r} isn't shared with {listed}: no such group "
            "exists, or you aren't a member."
        ),
        fix="Choose a group you are a member of.",
    )


def note_raced_warnings(
    fields: ManifestEntryFields, dataset: ManifestDataset, job: Any
) -> None:
    """Add what ``job``'s publish warned of, for an entry answered after that
    publish, to ``fields``: public that fell back to internal (A020), a
    collection the dataset wasn't added to (A033), a level a publish key may
    not widen (A056) and groups left off (A058). A warning the plan already
    gave is not repeated."""
    for warning in (job.user_metadata or {}).get("warnings", []):
        message = _raced_message(dataset, warning["kind"], warning["details"])
        if message is not None and message not in fields.messages:
            fields.messages.append(message)


def _raced_message(
    dataset: ManifestDataset, kind: str, details: dict
) -> ManifestMessage | None:
    if kind == PUBLIC_FALLBACK_KIND:
        return public_refused_message(
            dataset, "warning", publish_key=details["reason"] == "key"
        )
    if kind == WIDENING_KEPT_KIND:
        return widening_kept_message(dataset)
    if kind == COLLECTION_REFUSED_KIND:
        busy = details.get("reason") == "busy"
        return _collection_message(COLLECTION_BUSY_CODE if busy else COLLECTION_REFUSED)
    if kind != GROUPS_LEFT_OFF_KIND:
        return None
    if details["reason"] == "left_off":
        return _left_off_message(dataset, details["group_ids"])
    return ManifestMessage(
        code=GROUP_LEFT_OFF,
        severity="warning",
        message=(
            f"{dataset.title!r} wasn't shared with all the groups this "
            "publish names: the group change was refused or held back."
        ),
        fix="Change the dataset's groups in GeoLens.",
    )


async def note_groups_left_off(
    db: AsyncSession,
    dataset: ManifestDataset,
    user: Identity,
    fields: ManifestEntryFields,
    existing: Any,
) -> set[uuid.UUID]:
    """The groups an entry names that ``resolve_entry_groups`` would leave
    off ``existing``, with its warning A058 added, for an entry that shares
    with fewer groups than it names."""
    if not dataset.groups:
        return set()
    plan = await get_processing_port().plan_manifest_groups(
        db, existing.id, dataset.groups, user, level=None
    )
    if plan.left_off:
        fields.messages.append(_left_off_message(dataset, plan.left_off))
    return set(plan.left_off)


async def resolve_entry_groups(
    db: AsyncSession,
    dataset: ManifestDataset,
    user: Identity,
    fields: ManifestEntryFields | None,
    existing: Any,
) -> None:
    """Decide the groups a version 2 entry shares its dataset with, once its
    publication is decided.

    Naming groups needs ``edit_metadata``, as the sharing route does, or the
    entry is refused. A group that doesn't exist or that the caller may not
    add is left off with warning A058, and what a publish key may not share
    is held back with A056; the entry goes ahead with the rest. A held-back
    share keeps the dataset's groups, so one that would keep a group the
    entry leaves out refuses the entry with error A056: its data would reach
    readers it removes. Writes nothing: the publish shares the dataset.
    """
    if fields is None or dataset.groups is None:
        return
    await _require(db, user, EDIT_METADATA)
    plan = await get_processing_port().plan_manifest_groups(
        db,
        existing.id if existing is not None else None,
        dataset.groups,
        user,
        level=fields.visibility,
    )
    fields.role_granted = plan.role_granted
    level = existing.record.visibility if existing else None
    fields.groups_planned_from = level
    fields.groups_granted = list(plan.granted)
    if not plan.unchanged:
        fields.groups, fields.group_names = plan.group_ids, plan.names
        fields.groups_added = plan.added
    if plan.left_off:
        fields.messages.append(_left_off_message(dataset, plan.left_off))
    if _left_with(plan) - set(dataset.groups):
        raise ManifestEntryRefused(
            [
                ManifestMessage(
                    code=SHARING_KEPT,
                    severity="error",
                    message=(
                        f"A publish key can't share {dataset.title!r} with "
                        "more people, so its groups would stay as they are. "
                        "This publish also removes groups, which would keep "
                        f"their access, so {dataset.title!r} was not updated."
                        + (f" {_level_kept(level)}" if level else "")
                    ),
                    fix=(
                        "Change the dataset's groups in GeoLens, or publish "
                        "with the groups it has now."
                    ),
                )
            ]
        )
    if plan.held_back:
        fields.held_back_message = _held_back_message(
            dataset,
            plan.held_back,
            f"A publish key can't share {dataset.title!r} with more people",
            kept=plan.unchanged,
        )
        fields.messages.append(fields.held_back_message)


def _held_back_message(
    dataset: ManifestDataset, held_back: list[str], cause: str, *, kept: bool
) -> ManifestMessage:
    """Warning A056: the groups ``held_back`` won't see the dataset, because
    of ``cause``; ``kept`` says the whole share was held back."""
    audience = audience_phrase("restricted", held_back)
    kept_groups = ", and its groups stay as they are" if kept else ""
    return ManifestMessage(
        code=SHARING_KEPT,
        severity="warning",
        message=(
            f"{cause}, so {audience} won't see it unless they already can{kept_groups}."
        ),
        fix="To share it with them, change its sharing in GeoLens.",
    )


def _job_held_back_cause(dataset: ManifestDataset, plan: Any, metadata: dict) -> str:
    """Why a job's planned share held groups back, as ``_share_outcome``
    reads it: a publish key or a narrowing for a share held back whole, and
    otherwise groups taken off the dataset since the apply."""
    if not plan.unchanged:
        return (
            f"Groups were taken off {dataset.title!r} after this publish was submitted"
        )
    if metadata.get(ADMITTED_PUBLISH_KEY_METADATA_KEY):
        return f"A publish key can't share {dataset.title!r} with more people"
    return (
        f"{dataset.title!r} was made visible to fewer people after this "
        "publish was submitted"
    )


async def settle_job_groups(
    db: AsyncSession,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields,
    existing: Any,
    job_metadata: dict,
) -> None:
    """Set ``fields`` to the groups a job still to publish this entry over
    ``existing`` leaves its dataset with, where ``fields`` holds the share
    planned now, and to the refusal that job will meet, if any.

    The job's share is read and planned as its publish reads and plans it
    (``_stored_share``, the port's planner, ``_share_outcome``): against the
    visibility and groups its own apply planned it from, so a group taken
    off the dataset since is not restored and a share planned for a wider
    dataset is held back whole. Both are judged at the visibility and status
    the dataset has when the job shares it (``level_at_share``), and a write
    the shared-map guard would refuse there keeps the dataset's groups, as
    the worker's refused share does. The job's publication is judged by
    the same guard, in the order the job writes the two
    (``shares_first``), on the grants the earlier write leaves; a refusal
    there fails the job. Its replacement is then held to the entry's groups
    as ``hold_to_entry_groups`` holds it. A job creating its dataset shares
    what is planned now.
    """
    if existing is None:
        return
    written = _publication_as_written(job_metadata, fields, existing.record)
    held_to = _groups_held_to(job_metadata)
    shared_groups = None
    stored = _stored_share(job_metadata)
    if isinstance(stored, GroupShare):
        share = stored
        fields.groups = fields.group_names = None
        fields.groups_added = False
        # Only a job held to its entry's groups reads the grants it leaves.
        left_with = set()
        if held_to is not None:
            left_with = await granted_now(db, existing.id)
    else:
        wanted, granted = stored
        level, record_status = level_at_share(written, job_metadata, existing.record)
        plan = await get_processing_port().plan_manifest_groups(
            db,
            existing.id,
            wanted,
            user,
            level=level,
            planned_from=job_metadata.get(GROUPS_PLANNED_FROM_METADATA_KEY),
            granted_at_plan=granted,
            record_status=record_status,
        )
        fields.job_held_back = []
        if plan.refused:
            share = _refused_share(plan.refused)
            fields.groups = fields.group_names = None
            fields.groups_added = False
            left_with = set(plan.granted)
        else:
            share = _share_outcome(plan, job_metadata)
            fields.groups_added = plan.added and not plan.unchanged
            if plan.unchanged:
                fields.groups = fields.group_names = None
            else:
                fields.groups, fields.group_names = plan.group_ids, plan.names
            left_with = _left_with(plan)
            shared_groups = plan.group_ids
            if plan.held_back:
                fields.job_held_back.append(
                    _held_back_message(
                        dataset,
                        plan.held_back,
                        _job_held_back_cause(dataset, plan, job_metadata),
                        kept=plan.unchanged,
                    )
                )
    # The job's other write, its publication, comes before the share or,
    # for a share written first, after it and on the grants it left.
    publication, grants = written, None
    if shares_first(written, job_metadata):
        publication = publication_after_share(written, share)
        if share.shared:
            grants = shared_groups
    refusal = await get_processing_port().manifest_publication_refusal(
        db,
        existing.id,
        visibility=publication.get("visibility"),
        record_status=publication.get("record_status"),
        group_ids=grants,
    )
    if refusal is not None:
        fields.job_refused_publishing = True
        fields.job_refused_because = refusal
    elif held_to is not None and left_with - held_to[0]:
        fields.job_refused_because = held_to[1] or share.kept_because
    else:
        return
    fields.job_refusal = _job_refused_message(
        dataset,
        fields.job_refused_because,
        existing.record.visibility,
        publishing=refusal is not None,
    )
    # The refused job rolls both writes back: the dataset keeps its level and
    # groups, which the entry then reports.
    fields.visibility = fields.groups = fields.group_names = None
    fields.groups_added = False


async def job_is_refused(
    db: AsyncSession,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields,
    existing: Any,
    job_metadata: dict,
) -> bool:
    """Whether the job storing ``job_metadata`` will be refused, judged by
    ``settle_job_groups`` as a queued job is. ``fields`` doesn't change."""
    trial = replace(fields, messages=[])
    await settle_job_groups(db, user, dataset, trial, existing, job_metadata)
    return trial.job_refusal is not None


async def refuse_a_share_its_job_refuses(
    db: AsyncSession,
    user: Identity,
    dataset: ManifestDataset,
    fields: ManifestEntryFields | None,
    existing: Any,
    job_metadata: dict,
) -> None:
    """Refuse, with error A056, a replacement about to be queued whose job,
    storing ``job_metadata``, would be refused, by the guard on its
    publication or for keeping a group the entry leaves out, judged by
    ``settle_job_groups`` as a queued job is. Nothing of ``fields`` changes:
    the job plans its own share when it runs, and ``fields.settled`` holds
    what it leaves, which the entry answers with."""
    if fields is None or existing is None:
        return
    trial = replace(fields, messages=[])
    await settle_job_groups(db, user, dataset, trial, existing, job_metadata)
    if trial.job_refusal is None:
        fields.settled = trial
        return
    raise ManifestEntryRefused(
        [
            _job_refused_message(
                dataset,
                trial.job_refused_because,
                existing.record.visibility,
                publishing=trial.job_refused_publishing,
                queued=False,
            )
        ]
    )


def _level_kept(level: str) -> str:
    return f"The dataset keeps the level it has, {level.capitalize()}."


def _job_refused_message(
    dataset: ManifestDataset,
    because: str | None,
    level: str,
    *,
    publishing: bool,
    queued: bool = True,
) -> ManifestMessage:
    """Error A056 for an entry whose job will be refused: by the guard on its
    publication (``publishing``, ``because`` being the guard's sentence), or
    for keeping a group the entry leaves out. ``level`` is the one the
    dataset has and keeps. ``queued`` says the job is already queued or held,
    rather than about to be."""
    if queued:
        lead = (
            f"The publish of {dataset.title!r} already queued or held will "
            "not replace its data:"
        )
        fix = "before that publish runs."
    else:
        lead = f"{dataset.title!r} was not updated:"
        fix = "or publish with what it has now."
    if publishing:
        parts = (lead, because and because.rstrip(".") + ".")
        fix = f"Change the dataset's level or the maps that show it in GeoLens, {fix}"
    else:
        parts = (
            lead,
            "the dataset is shared with groups this entry leaves out, which "
            "would keep their access.",
            because,
        )
        fix = f"Change the dataset's groups in GeoLens, {fix}"
    return ManifestMessage(
        code=SHARING_KEPT,
        severity="error",
        message=" ".join(
            part
            for part in (
                *parts,
                _level_kept(level),
            )
            if part
        ),
        fix=fix,
    )


def answer_as_the_job_ends(
    fields: ManifestEntryFields | None, *, dry_run: bool
) -> None:
    """Answer an entry that matched a queued or held job as that job's
    publish ends. A dry run is refused where the job will be, and warns of
    the groups the job's own share holds back. An apply answers for the job
    it matched, with that refusal as a warning: the job is already queued."""
    if fields is None:
        return
    if fields.job_refusal is not None:
        if dry_run:
            raise ManifestEntryRefused([fields.job_refusal])
        fields.messages.append(
            fields.job_refusal.model_copy(update={"severity": "warning"})
        )
        return
    if dry_run and fields.job_held_back is not None:
        fields.messages = [
            message
            for message in fields.messages
            if message is not fields.held_back_message
        ] + fields.job_held_back


def note_more_visible(
    dataset: ManifestDataset, fields: ManifestEntryFields | None, existing: Any
) -> None:
    """Warn, with A057, that an entry's dataset will reach more readers
    than it does now: through a level or groups the request changed, since an
    omitted one keeps the dataset's, or because the entry publishes a dataset
    that only its owner and admins read until then. A dataset that stays
    unpublished reaches nobody more, whatever its level and groups. A fresh
    replacement is judged on what its job leaves (``settled``)."""
    if fields is None or existing is None:
        return
    record = existing.record
    before = record.visibility
    messages = fields.messages
    fields = fields.settled or fields
    after = fields.visibility or before
    if fields.groups is not None and after in ("private", "restricted"):
        kept_by_role = after == "restricted" and fields.role_granted
        after = "restricted" if fields.groups or kept_by_role else "private"
    record_status = intended_status(dataset) or record.record_status
    messages += more_visible_messages(
        dataset,
        (before, record.record_status),
        (after, record_status),
        added_groups=fields.groups_added,
        group_names=fields.group_names,
    )


def more_visible_messages(
    dataset: ManifestDataset,
    before: tuple[str, str],
    after: tuple[str, str],
    *,
    added_groups: bool,
    group_names: list[str] | None,
    published: bool = False,
) -> list[ManifestMessage]:
    """Warning A057 when a dataset that goes from ``before`` to ``after``,
    each a visibility and status, reaches more readers, else nothing.
    ``published`` says it already has, rather than that it would."""
    level, status = after
    if not widens_audience(
        readable_level(*before),
        readable_level(level, status),
        added_groups=added_groups,
    ):
        return []
    if widens_audience(before[0], level):
        cause = "its Sharing level changed in this publish"
        fix = "Publish anyway, or choose the sharing it has now."
    elif before[1] != "published":
        cause = "this publish marks it published"
        fix = "Publish anyway, or choose the status it has now."
    else:
        cause = "this publish adds groups to it"
        fix = "Publish anyway, or choose the groups it has now."
    audience = audience_phrase(level, group_names or [])
    if level == "restricted" and not group_names:
        audience = "the groups and roles it is shared with"
    message = (
        f"{dataset.title!r} will be visible to {audience}, more people than "
        f"now, because {cause}."
    )
    if published:
        message = (
            f"{dataset.title!r} is now visible to {audience}, more people than "
            f"before, because {cause}."
        )
        fix = "If they shouldn't see it, change its sharing in GeoLens."
    return [
        ManifestMessage(code=MORE_VISIBLE, severity="warning", message=message, fix=fix)
    ]


def _collection_message(code: str) -> ManifestMessage:
    if code == COLLECTION_BUSY_CODE:
        message = (
            "Another change held the collection too long, so the dataset was "
            "not added to it. Publishing again may add it."
        )
    else:
        message = (
            "The collection doesn't exist and you can't create it, or you "
            "can't add datasets to it, so the dataset is published without one."
        )
    return ManifestMessage(
        code=COLLECTION_REFUSED,
        severity="warning",
        message=message,
        fix="Choose another collection.",
    )


async def resolve_entry_collection(
    db: AsyncSession,
    dataset: ManifestDataset,
    user: Identity,
    fields: ManifestEntryFields | None,
    *,
    dry_run: bool,
) -> None:
    """Resolve a version 2 entry's collection before anything is queued.

    A refusal is warning A033 and the entry carries on without a collection.
    A dry run creates nothing and reports what an apply would.
    """
    if fields is None or dataset.collection is None:
        return
    ref = dataset.collection.model_dump(mode="json", exclude_none=True)
    collection_id, code = await get_processing_port().resolve_manifest_collection(
        db, ref, user, may_create=not dry_run
    )
    if code is not None:
        fields.messages.append(_collection_message(code))
        return
    fields.collection_id = collection_id


async def attach_unchanged_entry(
    db: AsyncSession,
    user: Identity,
    fields: ManifestEntryFields | None,
    dataset_id: uuid.UUID,
    *,
    dry_run: bool,
) -> None:
    """Add an unchanged version 2 entry's dataset to the collection resolved
    for it, which the publish that made it may have had to leave out. Nothing
    happens when it is a member already, or in a dry run; a refusal is
    warning A033.
    """
    if fields is None or dry_run or fields.collection_id is None:
        return
    code = await get_processing_port().add_dataset_to_manifest_collection(
        db, fields.collection_id, dataset_id, user
    )
    if code is not None:
        fields.messages.append(_collection_message(code))


def job_metadata_fields(
    dataset: ManifestDataset, fields: ManifestEntryFields
) -> dict[str, object]:
    """The v2 keys of a manifest job's metadata: what the ingest tail applies,
    and the request's version, visibility and fallback, from which later doors
    judge the entry again."""
    metadata: dict[str, object] = {MANIFEST_VERSION_METADATA_KEY: "2"}
    if dataset.visibility is not None:
        metadata[REQUESTED_VISIBILITY_METADATA_KEY] = dataset.visibility
    if fields.public_fallback is not None:
        metadata[PUBLIC_FALLBACK_METADATA_KEY] = fields.public_fallback
    if fields.visibility is not None:
        metadata["visibility"] = fields.visibility
    if fields.collection_id is not None:
        metadata[COLLECTION_METADATA_KEY] = str(fields.collection_id)
    if dataset.groups is not None:
        metadata[REQUESTED_GROUPS_METADATA_KEY] = [
            str(group_id) for group_id in dataset.groups
        ]
    if fields.groups is not None:
        metadata[GROUPS_METADATA_KEY] = [str(group_id) for group_id in fields.groups]
        if fields.groups_planned_from is not None:
            metadata[GROUPS_PLANNED_FROM_METADATA_KEY] = fields.groups_planned_from
            metadata[GROUPS_GRANTED_METADATA_KEY] = [
                str(group_id) for group_id in fields.groups_granted
            ]
    if dataset.attributes:
        # A null keeps the stored text, so it is dropped here.
        metadata[ATTRIBUTES_METADATA_KEY] = [
            attribute.model_dump(exclude_none=True) for attribute in dataset.attributes
        ]
    return metadata


_SUBMITTER = text(
    "SELECT u.id, u.username, u.email, u.is_active, u.created_at, "
    "ARRAY(SELECT r.name FROM catalog.user_roles ur "
    "JOIN catalog.roles r ON r.id = ur.role_id WHERE ur.user_id = u.id) AS roles "
    "FROM catalog.users u WHERE u.id = :uid"
)


async def load_submitter(
    session: AsyncSession, user_id: uuid.UUID | None
) -> IdentitySnapshot | None:
    """The submitting account as committed now, or None when it is gone or inactive.

    In SQL, since processing may not import the auth models.
    """
    if user_id is None:
        return None
    row = (await session.execute(_SUBMITTER, {"uid": user_id})).first()
    if row is None or not row.is_active:
        return None
    return IdentitySnapshot(
        id=row.id,
        username=row.username,
        email=row.email,
        is_active=row.is_active,
        roles=tuple(IdentityRole(name) for name in row.roles),
        created_at=row.created_at,
    )


_ATTRIBUTES = TypeAdapter(list[ManifestAttribute])


def _stored_attributes(user_metadata: dict) -> list[dict[str, Any]]:
    """The attributes the job carries, checked again by the request's own model.

    The apply validated them, but a job's metadata is data the worker reads
    later, so it is not trusted: anything that no longer validates is dropped.
    """
    raw = user_metadata.get(ATTRIBUTES_METADATA_KEY)
    if not raw:
        return []
    try:
        if not isinstance(raw, list) or len(raw) > MAX_MANIFEST_ATTRIBUTES:
            raise ValueError("attributes are not a bounded list")
        checked = _ATTRIBUTES.validate_python(raw)
    except (ValidationError, ValueError):
        log.warning("Dropping malformed manifest attributes")
        return []
    return [entry.model_dump(exclude_none=True) for entry in checked]


def append_job_warning(job: Any, warning: dict[str, Any]) -> None:
    warnings = list((job.user_metadata or {}).get("warnings", []))
    warnings.append(warning)
    job.user_metadata = {**(job.user_metadata or {}), "warnings": warnings}


async def apply_dataset_fields(
    session: AsyncSession,
    job: Any,
    dataset: Any,
    user_metadata: dict | None,
    *,
    audience_before: str | None = None,
    share_groups: bool = True,
) -> GroupShare:
    """Add the dataset to its collection, share it with its groups unless
    ``share_groups`` is False because that was done already, save its
    attribute text and note the tile cache version the dataset has now.
    Returns how the share ended, for a replacement to judge the groups that
    are left (``hold_to_entry_groups``).

    The ingest tail calls this inside the transaction that publishes the
    dataset, after the submitter's write access to it was checked, and after
    any storage writes, since the collection row it takes is held to the
    commit. A job no manifest created changes nothing. Refusals, a collection
    that stays busy and unmatched names become job warnings; none fails the
    job here.
    """
    share = GroupShare()
    if not user_metadata or "manifest_key" not in user_metadata:
        return share
    port = get_processing_port()
    submitter = await load_submitter(session, job.created_by)

    collection = user_metadata.get(COLLECTION_METADATA_KEY)
    if collection is not None:
        code: str | None = COLLECTION_REFUSED
        collection_id: uuid.UUID | None
        try:
            collection_id = uuid.UUID(str(collection))
        except ValueError:
            collection_id = None
        if collection_id is not None and submitter is not None:
            with as_publish_key(session, user_metadata):
                code = await port.add_dataset_to_manifest_collection(
                    session, collection_id, dataset.id, submitter
                )
        if code is not None:
            details = {"collection_id": str(collection)}
            if code == COLLECTION_BUSY_CODE:
                details["reason"] = "busy"
            append_job_warning(
                job, {"kind": COLLECTION_REFUSED_KIND, "details": details}
            )

    if share_groups:
        share = await _apply_groups(
            session, job, dataset, user_metadata, submitter, audience_before
        )

    attributes = _stored_attributes(user_metadata)
    if attributes and submitter is not None:
        unmatched = await port.apply_manifest_attributes(
            session, dataset.id, attributes, actor_id=submitter.id
        )
        if unmatched:
            append_job_warning(
                job,
                {
                    "kind": ATTRIBUTE_UNMATCHED_KIND,
                    "details": {"source_names": list(unmatched)},
                },
            )
    record_manifest_tile_cache_version(job, dataset)
    return share


_MALFORMED = object()


def _stored_ids(
    user_metadata: dict, key: str, *, limit: int | None = MAX_MANIFEST_GROUPS
) -> list[uuid.UUID] | None | object:
    """The group ids the job stores under ``key``, None when it stores
    none, or ``_MALFORMED`` for a value that no longer parses, which keeps the
    dataset's groups: an empty list would remove every grant.

    Checked again like the attributes, since a job's metadata is data the
    worker reads later. ``limit`` is the request's own, for the groups an
    entry named; None for the grants the dataset had, which map shares add
    to without one.
    """
    raw = user_metadata.get(key)
    if raw is None:
        return None
    try:
        if not isinstance(raw, list) or (limit is not None and len(raw) > limit):
            raise ValueError("groups are not a bounded list")
        return [uuid.UUID(str(group_id)) for group_id in raw]
    except ValueError:
        log.warning("Keeping the groups of a malformed manifest groups entry")
        return _MALFORMED


def shares_groups(user_metadata: dict) -> bool:
    """Whether the job shares its dataset with at least one group."""
    wanted = _stored_ids(user_metadata, GROUPS_METADATA_KEY)
    return isinstance(wanted, list) and bool(wanted)


def shares_first(publication: dict, user_metadata: dict) -> bool:
    """Whether a replacement's job shares its dataset before it writes
    ``publication``. Private with groups is restricted: the share is written
    first, so the shared-map checks judge the audience the publish leaves,
    not a private moment between the two writes."""
    return publication.get("visibility") == "private" and shares_groups(user_metadata)


def publication_after_share(publication: dict, share: GroupShare) -> dict:
    """What a replacement whose share ran first publishes: restricted once
    that share left the dataset groups, since private with groups is."""
    if share.shared:
        return {**publication, "visibility": "restricted"}
    return publication


def _publication_as_written(
    job_metadata: dict, fields: ManifestEntryFields, record: Any
) -> dict:
    """The publication a job's publish writes over ``record`` as it is now,
    as ``settle_stored_publication`` settles it: a visibility only where it
    moves the record's, the narrower of the stored one and this entry's."""
    written = {key: value for key, value in job_metadata.items() if key != "visibility"}
    visibility = settled_visibility(
        job_metadata.get("visibility"), fields.visibility, record.visibility
    )
    if visibility is not None:
        written["visibility"] = visibility
    return written


def level_at_share(
    publication: dict, user_metadata: dict, record: Any
) -> tuple[str, str]:
    """The visibility and status ``record`` has when its replacement's job
    shares it, ``publication`` being what the job writes: its own for a
    share written first, else the publication's where it sets them."""
    if shares_first(publication, user_metadata):
        return record.visibility, record.record_status
    return (
        publication.get("visibility") or record.visibility,
        publication.get("record_status") or record.record_status,
    )


def _groups_warning(job: Any, group_ids: list[uuid.UUID], reason: str) -> None:
    append_job_warning(
        job,
        {
            "kind": GROUPS_LEFT_OFF_KIND,
            "details": {
                "group_ids": sorted(str(group_id) for group_id in group_ids),
                "reason": reason,
            },
        },
    )


@dataclass(frozen=True)
class GroupShare:
    """How a job's share of its dataset ended. ``shared`` says the dataset
    now has the groups it was shared with, at least one. ``kept_because`` is
    why the job left the dataset's groups as they were, as a sentence, and
    None when it wrote the share or had none to write."""

    shared: bool = False
    kept_because: str | None = None


_KEPT_FOR_KEY = (
    "The group change was held back because a publish key can't share a "
    "dataset with more people."
)
_KEPT_NARROWED = (
    "The group change was held back because the dataset was made visible to "
    "fewer people after this publish was submitted."
)
_KEPT_NO_PERMISSION = (
    "The account that started this job may no longer change the dataset's groups."
)
_KEPT_UNREADABLE = "The groups this job stored could not be read."


async def _apply_groups(
    session: AsyncSession,
    job: Any,
    dataset: Any,
    user_metadata: dict,
    submitter: IdentitySnapshot | None,
    audience_before: str | None,
) -> GroupShare:
    """Share the published dataset with the job's groups, judged against
    ``audience_before``, the replaced dataset's visibility before this
    publish, and the visibility and groups the apply planned the share from.

    What it can't share becomes a job warning (A058), as does a submitter who
    no longer holds ``edit_metadata`` or a groups entry that no longer
    parses, which keep the dataset's groups; none fails the job here. The
    result says why the groups were kept, which ``hold_to_entry_groups``
    reports when they include one the entry left out."""
    stored = _stored_share(user_metadata)
    if isinstance(stored, GroupShare):
        if stored.kept_because == _KEPT_UNREADABLE:
            _groups_warning(job, [], "refused")
        return stored
    wanted, granted = stored
    before = None
    if user_metadata.get("reupload"):
        before = audience_before or dataset.record.visibility
    if submitter is None or not await get_permission_extension().check_permission(
        session, submitter, EDIT_METADATA, user_roles={r.name for r in submitter.roles}
    ):
        _groups_warning(job, wanted, "refused")
        return GroupShare(kept_because=_KEPT_NO_PERMISSION)
    with as_publish_key(session, user_metadata):
        plan, refusal = await get_processing_port().apply_manifest_groups(
            session,
            dataset.id,
            wanted,
            submitter,
            audience_before=before,
            planned_from=user_metadata.get(GROUPS_PLANNED_FROM_METADATA_KEY),
            granted_at_plan=granted,
        )
    if refusal:
        _groups_warning(job, wanted, "refused")
        return _refused_share(refusal)
    if plan.left_off:
        _groups_warning(job, plan.left_off, "left_off")
    if plan.held_back_ids:
        _groups_warning(job, plan.held_back_ids, "held_back")
    return _share_outcome(plan, user_metadata)


def _stored_share(
    user_metadata: dict,
) -> tuple[list[uuid.UUID], list[uuid.UUID] | None] | GroupShare:
    """The groups a job shares its dataset with and the dataset's groups
    when the apply planned that share, or how the job keeps the dataset's
    groups without planning one: it stores no share, or one that no longer
    parses."""
    wanted = _stored_ids(user_metadata, GROUPS_METADATA_KEY)
    granted = _stored_ids(user_metadata, GROUPS_GRANTED_METADATA_KEY, limit=None)
    if wanted is None:
        # A publish key's entry that named groups and stores no share had it
        # held back whole at the apply.
        named = user_metadata.get(REQUESTED_GROUPS_METADATA_KEY) is not None
        by_key = bool(user_metadata.get(ADMITTED_PUBLISH_KEY_METADATA_KEY))
        return GroupShare(kept_because=_KEPT_FOR_KEY if named and by_key else None)
    if wanted is _MALFORMED or granted is _MALFORMED:
        return GroupShare(kept_because=_KEPT_UNREADABLE)
    return wanted, granted


def _refused_share(refusal: str) -> GroupShare:
    """How a job's share ends when its write is refused with ``refusal``:
    the dataset keeps its groups."""
    return GroupShare(
        kept_because=f"The group change was refused: {refusal.rstrip('.')}."
    )


def _left_with(plan: Any) -> set[uuid.UUID]:
    """The groups a dataset is shared with once a job shares it by
    ``plan``: its own when the share was held back whole."""
    return set(plan.granted if plan.unchanged else plan.group_ids)


def _share_outcome(plan: Any, user_metadata: dict) -> GroupShare:
    """How a job's share ends once ``plan`` was planned or written for it."""
    if plan.unchanged:
        by_key = bool(user_metadata.get(ADMITTED_PUBLISH_KEY_METADATA_KEY))
        return GroupShare(kept_because=_KEPT_FOR_KEY if by_key else _KEPT_NARROWED)
    return GroupShare(shared=bool(plan.group_ids))


_GRANTED_GROUPS = text(
    "SELECT group_id FROM catalog.dataset_group_grants WHERE dataset_id = :dataset_id"
)


async def granted_now(session: AsyncSession, dataset_id: uuid.UUID) -> set[uuid.UUID]:
    """The dataset's group grants as they are now, in SQL, since processing
    may not import the catalog models."""
    return set(
        (await session.execute(_GRANTED_GROUPS, {"dataset_id": dataset_id})).scalars()
    )


def _groups_held_to(user_metadata: dict) -> tuple[set[uuid.UUID], str | None] | None:
    """The groups a replacement may leave its dataset shared with: those its
    entry named, an empty list included, else those its share stores. None
    when it is held to none. A list that no longer parses allows none, and
    comes with the reason to give."""
    named = _stored_ids(user_metadata, REQUESTED_GROUPS_METADATA_KEY)
    if named is None:
        named = _stored_ids(user_metadata, GROUPS_METADATA_KEY)
    if named is None:
        return None
    if named is _MALFORMED:
        return set(), _KEPT_UNREADABLE
    return set(named), None


class GroupsOutsideEntry(ValueError):
    """A replacement's dataset is shared with a group its entry leaves out,
    which would read the data the replacement publishes."""

    def __init__(self, because: str | None) -> None:
        super().__init__(
            " ".join(
                part
                for part in (
                    "The dataset's data was not replaced: it is shared with "
                    "groups this publish leaves out, which would have read the "
                    "new data.",
                    because,
                    "Change the dataset's groups in GeoLens, or publish again "
                    "with the groups it has now.",
                )
                if part
            )
        )


async def hold_to_entry_groups(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    user_metadata: dict,
    *,
    because: str | None,
) -> None:
    """Raise ``GroupsOutsideEntry`` when a replacement whose entry named
    groups, an empty list included, would commit while its dataset holds a
    grant for a group outside them, whatever left it there; ``because`` is
    why the job's own share kept the groups, when it did.

    Call once the share was attempted, in the publish transaction, holding
    the catalog rows, which every writer of the dataset's grants takes. The
    grants are read as they are then. The groups it is held to are
    ``_groups_held_to``'s.
    """
    held_to = _groups_held_to(user_metadata)
    if held_to is None:
        return
    allowed, unreadable = held_to
    if await granted_now(session, dataset_id) - allowed:
        raise GroupsOutsideEntry(unreadable or because)


def as_publish_key(
    session: AsyncSession, metadata: dict
) -> contextlib.AbstractContextManager[None]:
    """The scope of the publish key a job was queued or accepted with, so a
    check made for the job reaches only the key owner's own datasets and
    collections, as the key's request did."""
    marker = metadata.get(ADMITTED_PUBLISH_KEY_METADATA_KEY)
    if not marker:
        return contextlib.nullcontext()
    try:
        key_id = uuid.UUID(str(marker))
    except ValueError:
        key_id = uuid.UUID(int=0)
    return acting_with(
        session, ApiKeyCredential(id=key_id, scope="publish", dataset_id=None)
    )


async def apply_fields_for_job(
    session: AsyncSession,
    job_id: uuid.UUID,
    dataset: Any,
    user_metadata: dict | None,
    *,
    audience_before: str | None = None,
    share_groups: bool = True,
) -> GroupShare:
    """:func:`apply_dataset_fields` for a task that holds the job's id.

    The row is the one the publication already loaded, which carries its
    pending warnings.
    """
    job = await session.get(IngestJob, job_id)
    if job is None:
        return GroupShare()
    return await apply_dataset_fields(
        session,
        job,
        dataset,
        user_metadata,
        audience_before=audience_before,
        share_groups=share_groups,
    )


async def share_groups_for_job(
    session: AsyncSession,
    job_id: uuid.UUID,
    dataset: Any,
    user_metadata: dict,
    *,
    audience_before: str | None,
) -> GroupShare:
    """The job's share alone, for a replacement that shares before it writes
    the visibility; see ``_apply_groups``."""
    job = await session.get(IngestJob, job_id)
    if job is None:
        return GroupShare()
    submitter = await load_submitter(session, job.created_by)
    return await _apply_groups(
        session, job, dataset, user_metadata, submitter, audience_before
    )


def record_manifest_tile_cache_version(job: Any, dataset: Any) -> None:
    """Remember the tile cache version this publish left, which
    ``changed_since_publish`` compares with."""
    metadata = job.user_metadata or {}
    if "manifest_key" not in metadata:
        return
    job.user_metadata = {
        **metadata,
        TILE_CACHE_VERSION_METADATA_KEY: dataset.tile_cache_version,
    }


async def changed_since_publish(
    db: AsyncSession, completed_job: Any, existing: Any
) -> bool | None:
    """Whether the data of ``existing`` changed since ``completed_job``, its
    key's last publish. Every write to a dataset's data moves its tile cache
    version, read again here; choosing its tile columns moves it too and
    counts as a change. None when the job recorded no version, so nothing
    shows the data is the same."""
    recorded = (completed_job.user_metadata or {}).get(TILE_CACHE_VERSION_METADATA_KEY)
    if not isinstance(recorded, int):
        return None
    await db.refresh(existing, attribute_names=["tile_cache_version"])
    return existing.tile_cache_version != recorded
