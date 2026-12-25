import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

# Structured ingest-warning contract: warnings land in
# ``IngestJob.user_metadata['warnings']``. Producers use TypedDicts in
# ``app.processing.ingest.warnings``; the router re-parses through ``IngestJobWarning``
# so malformed warnings are caught before they cross the wire.


class ReservedRenameDetail(BaseModel):
    original: str
    renamed: str

    model_config = ConfigDict(extra="forbid")


class ReservedRenameWarning(BaseModel):
    kind: Literal["reserved_rename"]
    details: list[ReservedRenameDetail]

    model_config = ConfigDict(extra="forbid")


class DbfTruncationDetail(BaseModel):
    truncated: str
    originals: list[str]

    model_config = ConfigDict(extra="forbid")


class DbfTruncationCollisionWarning(BaseModel):
    kind: Literal["dbf_truncation_collision"]
    details: list[DbfTruncationDetail]

    model_config = ConfigDict(extra="forbid")


class MercatorClipDetail(BaseModel):
    """Counts geometry changed by the Web Mercator clamp.

    The clamp is a box, not a latitude cutoff: longitude -180 to 180 and
    latitude -85.06 to 85.06. Either bound can be the one that cost the user
    geometry, so clients must not present this as a latitude-only problem.

    ``dropped_features`` lost their geometry entirely (a valid point at lat
    -89.95 becomes ``MULTIPOINT EMPTY``); ``clipped_features`` survived in
    reduced form.
    """

    dropped_features: int = Field(ge=0)
    clipped_features: int = Field(ge=0)
    # True only in a stored warning about a check that was skipped, with counts
    # 0/0. New jobs give no warning then.
    clip_skipped: bool = False
    # Defaults False so older warnings keep the check-your-source wording.
    polar_only: bool = False

    model_config = ConfigDict(extra="forbid")


class MercatorClipWarning(BaseModel):
    kind: Literal["mercator_clip"]
    details: MercatorClipDetail

    model_config = ConfigDict(extra="forbid")


class ZmDroppedDetail(BaseModel):
    """How many source features had Z or M values that the copy doesn't keep.

    Z and M are dropped when the source mixes dimensions or holds curves that
    lose them when linearized, and M alone when measured features cross the
    Web Mercator latitude limit; X and Y are unchanged. The count is taken on
    the source just before and after the copy, so a row written during the
    copy can be counted.
    """

    features: int = Field(ge=1)

    model_config = ConfigDict(extra="forbid")


class ZmDroppedWarning(BaseModel):
    kind: Literal["zm_dropped"]
    details: ZmDroppedDetail

    model_config = ConfigDict(extra="forbid")


class ManifestCollectionRefusedDetail(BaseModel):
    """The collection a manifest asked for that the dataset was not added to."""

    collection_id: str
    reason: Literal["refused", "busy"] = Field(
        default="refused",
        description=(
            "refused: the submitter can't add datasets to the collection. "
            "busy: another change held the collection too long; publishing "
            "again may add the dataset."
        ),
    )

    model_config = ConfigDict(extra="forbid")


class ManifestCollectionRefusedWarning(BaseModel):
    """Publish manifest code A033: the dataset was published without its collection."""

    kind: Literal["manifest_collection_refused"]
    details: ManifestCollectionRefusedDetail

    model_config = ConfigDict(extra="forbid")


class ManifestAttributeUnmatchedDetail(BaseModel):
    source_names: list[str]

    model_config = ConfigDict(extra="forbid")


class ManifestAttributeUnmatchedWarning(BaseModel):
    """Publish manifest code A092: these attribute names matched no column."""

    kind: Literal["manifest_attribute_unmatched"]
    details: ManifestAttributeUnmatchedDetail

    model_config = ConfigDict(extra="forbid")


class ManifestPublicFallbackDetail(BaseModel):
    reason: Literal["key", "restriction"] = Field(
        description=(
            "key: a publish key can't make anything public. restriction: "
            "public visibility is restricted to admins on this server."
        )
    )

    model_config = ConfigDict(extra="forbid")


class ManifestPublicFallbackWarning(BaseModel):
    """Publish manifest code A020: public was refused when the job ran, so
    the dataset was shared with the organization instead."""

    kind: Literal["manifest_public_fallback"]
    details: ManifestPublicFallbackDetail

    model_config = ConfigDict(extra="forbid")


class ManifestGroupsLeftOffDetail(BaseModel):
    group_ids: list[str] = Field(
        description="The groups the dataset wasn't shared with."
    )
    reason: Literal["left_off", "held_back", "refused"] = Field(
        description=(
            "left_off: the groups no longer exist, or the submitter may not "
            "share with them. held_back: sharing with them would let more "
            "people read the dataset than before this publish, by a publish "
            "key or after the dataset was narrowed since the apply, so it "
            "kept the groups it had. refused: the share was refused or held "
            "up, and the dataset kept the groups it had."
        )
    )

    model_config = ConfigDict(extra="forbid")


class ManifestGroupsLeftOffWarning(BaseModel):
    """Publish manifest code A058: the dataset wasn't shared with some groups."""

    kind: Literal["manifest_groups_left_off"]
    details: ManifestGroupsLeftOffDetail

    model_config = ConfigDict(extra="forbid")


class ManifestWideningKeptDetail(BaseModel):
    visibility: str = Field(description="The wider level the entry asked for.")

    model_config = ConfigDict(extra="forbid")


class ManifestWideningKeptWarning(BaseModel):
    """Publish manifest code A056: a publish key can't widen the dataset, so
    it kept its level."""

    kind: Literal["manifest_widening_kept"]
    details: ManifestWideningKeptDetail

    model_config = ConfigDict(extra="forbid")


IngestJobWarning = Annotated[
    ReservedRenameWarning
    | DbfTruncationCollisionWarning
    | MercatorClipWarning
    | ZmDroppedWarning
    | ManifestCollectionRefusedWarning
    | ManifestAttributeUnmatchedWarning
    | ManifestPublicFallbackWarning
    | ManifestGroupsLeftOffWarning
    | ManifestWideningKeptWarning,
    Field(discriminator="kind"),
]


JobStatus = Literal[
    "pending", "running", "complete", "failed", "cancelled", "fanned_out"
]

# Stamped at creation so a pending job reads as queued, not as having nothing
# to say. Analysis today; any producer may set it.
JobCurrentStep = Literal[
    "queued",
    # The URL import's server-side download, before the file is staged and
    # previewable.
    "downloading",
    "validating",
    "ogr2ogr",
    "finalize",
    "complete",
    "cog_convert",
    "quicklook",
    # Analysis materialize: single CTAS, no progress to report between these.
    "analyzing",
    "registering",
]


class JobRetentionPaused(BaseModel):
    """The row retention rule a job's replacement of the data paused."""

    column: str = Field(description="The date or timestamp column the rule read.")
    days: int = Field(description="How many days of rows the rule kept.")


class JobSourcePartsSkipped(BaseModel):
    """What an import left out of its file without being asked to."""

    empty_layers: list[str] = Field(
        description="Layers without features beside the one imported, when no "
        "layer was chosen. At most 20 names, then an ellipsis."
    )
    ignored_files: list[str] = Field(
        description="KML files in a KMZ that were not read. At most 20 names, "
        "then an ellipsis."
    )
    attributes_at_risk: bool = Field(
        description="True for a KMZ whose links or file names make GDAL read it "
        "as a whole, which can lose attributes of placemarks in folders, and "
        "placemarks of the main document itself."
    )


_SOURCE_PARTS_SKIPPED_DESCRIPTION = (
    "Set when the import left out parts of its file without being asked to. "
    "Null otherwise."
)

_RETENTION_PAUSED_DESCRIPTION = (
    "Set when this job replaced the dataset's data and paused its row "
    "retention, because the new data has rows older than the rule keeps. No "
    "row was deleted. Retention stays off until someone saves the rule again, "
    "under Structure > Retention or with `PUT /datasets/{dataset_id}/retention/`. "
    "Null otherwise, also when a rule was paused for another reason: the "
    "dataset's `paused_retention` covers every pause."
)


class JobStatusResponse(BaseModel):
    id: uuid.UUID
    status: JobStatus
    dataset_id: uuid.UUID | None
    source_filename: str | None
    error_message: str | None
    error_code: str | None = Field(
        default=None,
        description="Stable code for a fixed failure reason, so a client can show "
        "it in the reader's language; `error_message` keeps its English text. "
        "Null when the reason is free text.",
    )
    # Computed by ``_job_to_status_response``; required in OpenAPI so
    # generated clients match the hand-maintained frontend boundary type.
    can_retry: bool
    retry_reason: str | None
    warning_message: str | None = None
    # Structured warnings from IngestJob.user_metadata. Legacy
    # scalar ``warning_message`` stays as a fallback for the pre-structured
    # table-name collision case; clients should prefer ``warnings``.
    warnings: list[IngestJobWarning] = Field(default_factory=list)
    # Progress fields from the ingest worker, for multi-minute ingests.
    # Default None so older and service rows validate. The DB column is
    # String(32); this Literal is the source of truth.
    progress: Annotated[float, Field(ge=0.0, le=1.0)] | None = None
    current_step: JobCurrentStep | None = None
    rows_processed: Annotated[int, Field(ge=0)] | None = None
    # Rows processed but NOT completed. `rows_processed`
    # alone can't distinguish a clean run from a partial one (e.g. embedding
    # backfill after a FORCE run). Read from generic `user_metadata["rows_failed"]`.
    rows_failed: Annotated[int, Field(ge=0)] | None = None
    archive_failed: bool = False
    quicklook_pending: bool = Field(
        default=False,
        description="True while the dataset's quicklook image is still owed after "
        "publication, so a client showing the thumbnail can poll again until the "
        "image has been replaced.",
    )
    # The temporal parser only ever emits these two keys.
    temporal_parse_errors: dict[Literal["temporal_start", "temporal_end"], str] = Field(
        default_factory=dict
    )
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    accepted_by_job_id: uuid.UUID | None = Field(
        default=None,
        description="For a replacement held for review and since accepted: the "
        "job the accept queued, which publishes it. Poll that id from here on. "
        "Null otherwise.",
    )
    # Fields of their own, since a released client can refuse a reply whose
    # ``warnings`` hold a kind it doesn't know.
    retention_paused: JobRetentionPaused | None = Field(
        default=None, description=_RETENTION_PAUSED_DESCRIPTION
    )
    source_parts_skipped: JobSourcePartsSkipped | None = Field(
        default=None, description=_SOURCE_PARTS_SKIPPED_DESCRIPTION
    )

    model_config = ConfigDict(from_attributes=True)


class JobCancelResponse(BaseModel):
    """Outcome of cancelling a job or an unclaimed upload.

    ``run_id`` is the ``dataset_refresh_runs`` row this cancel finalized, when
    the job had one bound (refreshes and reuploads do; plain imports don't).
    ``already`` is True when the job was cancelled before this request — the
    repeat is idempotent and nothing was written.
    """

    id: uuid.UUID
    status: Literal["cancelled"]
    run_id: uuid.UUID | None
    already: bool = False


class ArchiveReleaseRequest(BaseModel):
    confirm_title: str = Field(
        max_length=500,
        description="Must match the title of the job's dataset to confirm the release",
    )
    readable_upload_token: str | None = Field(
        default=None,
        max_length=128,
        description="The `token` of a 409 `upload_readable` answer, to release an "
        "upload storage can still read and no retry can archive. It names the "
        "readable files as they were then; when any of them changed, the release "
        "gets 409 `upload_readable` again with the current files.",
    )


class ArchiveHoldResponse(BaseModel):
    """Where a published job's archive of its original stands.

    ``held``: kept, with its staged upload, for an operator to review, with
    ``reason`` the review reason. ``owed``: the archive is owed and the
    stale-job sweep retries it. ``archived``: this request confirmed the
    archive, so the upload is no longer kept for it. ``released``: an
    administrator accepted that the original may be lost, with ``reason`` the
    review reason the job had. ``not_held``: the job holds nothing, as after
    a confirmed archive. ``already`` is True when the request found this state
    and wrote nothing.
    """

    id: uuid.UUID
    state: Literal["held", "owed", "archived", "released", "not_held"]
    reason: str | None = None
    upload_readable: bool = Field(
        default=False,
        description="On a release: storage could still read the staged upload "
        "when it was released, so GeoLens will delete it.",
    )
    already: bool = False


class StaleCleanupResponse(BaseModel):
    pending_failed: int
    running_failed: int
    total_cleaned: int
    vrt_assets_recovered: int
    vrt_generations_failed: int
    terminal_jobs_purged: int
    staged_paths_considered: int
    local_files_reaped: int
    storage_objects_reaped: int
    staged_paths_skipped: int
    staged_cleanup_failures: int
    total_affected: int


class JobStatusBatchRequest(BaseModel):
    job_ids: list[uuid.UUID] = Field(
        min_length=1,
        max_length=100,
        description="Jobs to report on. Repeated ids are answered once.",
    )


class JobRefreshRunSummary(BaseModel):
    id: uuid.UUID
    status: str = Field(
        description="Refresh run status. `blocked` means the run is held for review."
    )
    review_reasons: list[str] = Field(
        default_factory=list,
        description="Why a blocked run needs review.",
    )


class JobStatusBatchEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: JobStatus | Literal["not_found"] = Field(
        description="Job status. `not_found` covers an unknown id and a job the "
        "caller may not read alike."
    )
    dataset_id: uuid.UUID | None = None
    progress: Annotated[float, Field(ge=0.0, le=1.0)] | None = None
    current_step: JobCurrentStep | None = None
    error_code: str | None = None
    warnings: list[IngestJobWarning] = Field(default_factory=list)
    can_retry: bool = False
    refresh_run: JobRefreshRunSummary | None = Field(
        default=None,
        description="The refresh run bound to a reupload or manifest update job.",
    )
    accepted_by_job_id: uuid.UUID | None = Field(
        default=None,
        description="For a replacement held for review and since accepted: the "
        "job the accept queued, which publishes it. Poll that id from here on. "
        "Null otherwise.",
    )
    retention_paused: JobRetentionPaused | None = Field(
        default=None, description=_RETENTION_PAUSED_DESCRIPTION
    )
    source_parts_skipped: JobSourcePartsSkipped | None = Field(
        default=None, description=_SOURCE_PARTS_SKIPPED_DESCRIPTION
    )


class JobStatusBatchResponse(BaseModel):
    jobs: list[JobStatusBatchEntry]
