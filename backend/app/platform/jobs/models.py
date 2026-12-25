import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    and_,
    cast,
    desc,
    func,
    literal,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.tiles3d import UNPUBLISHED_TILESET_ATTEMPTS_FIELD

# Every value chk_ingest_jobs_status allows, in its order, and the two a live job
# holds. Tuples, so an IN list built from them renders the same every time.
ALL_STATUSES = ("pending", "running", "complete", "failed", "cancelled", "fanned_out")
ACTIVE_STATUSES = ("pending", "running")
TERMINAL_STATUSES = tuple(s for s in ALL_STATUSES if s not in ACTIVE_STATUSES)

# Statuses whose row still needs the staged `file_path`: pending/running read
# it now, failed keeps it for /jobs/{id}/retry. Read by the retention purge and
# staging-orphan reconciliation.
STATUSES_NEEDING_STAGED_INPUT = ("pending", "running", "failed")

# Stamped by the stale sweep on a fan-out parent whose dispatch
# crashed before any child committed. jobs/router.py refuses generic retry on
# it, since that would silently import only one layer of a multi-layer file.
FAN_OUT_INTERRUPTED_METADATA_KEY = "fan_out_interrupted"

# Stamped by the URL-import door and CLEARED by the staged
# transition. While present, `file_path` names a download destination rather
# than a complete file, so `_retry_capability` refuses the ordinary ingest
# retry: a crash-truncated CSV is still valid to a streaming reader.
URL_DOWNLOAD_IN_FLIGHT_METADATA_KEY = "url_download_in_flight"

# Stamped by the URL-import door and kept through staging. Its value is the
# source URL with userinfo, query and fragment dropped, so a failed job can
# still be classified as a URL import and prefill the form once its staged
# file is gone.
URL_IMPORT_METADATA_KEY = "url_import"

# Stamped by the database import door: ``{connection, schema, table}``. The
# worker reads the connection from settings by name, so retry re-runs the
# import from this alone and no host or login is ever stored on the job.
DATABASE_SOURCE_METADATA_KEY = "database_source"

# Stamped by ``defer_with_orphan_guard`` at dispatch time. ABSENCE is
# load-bearing: a stamp-less pending row was never queued, so the stale
# sweep settles it `cancelled` not `failed`. Read by sweep, status poll, worker startup.
COMMIT_ATTEMPTED_METADATA_KEY = "commit_attempted_at"


def commit_attempted_marker() -> dict[str, str]:
    """The ``user_metadata`` fragment that records a dispatch attempt.

    It also restarts the pending clock (``staged_at``). An unclaimed upload
    may wait a day, but a dispatched one gets only the pending timeout, so a
    stamp that kept an old ``staged_at`` would let the stale sweep fail the
    row before its queue entry exists. Every dispatch writer uses this one
    producer, so none can stamp without the restart.
    """
    now = datetime.now(timezone.utc).isoformat()
    return {COMMIT_ATTEMPTED_METADATA_KEY: now, "staged_at": now}


# The account a committed import publishes for; an admin may commit another
# user's preview. A job committed without it publishes for ``created_by``.
PUBLISHED_FOR_METADATA_KEY = "published_for"


def publication_owner(job: "IngestJob") -> uuid.UUID | None:
    """Who the dataset ``job`` publishes will belong to."""
    metadata = job.user_metadata if isinstance(job.user_metadata, dict) else {}
    stored = metadata.get(PUBLISHED_FOR_METADATA_KEY)
    return uuid.UUID(stored) if isinstance(stored, str) else job.created_by


# On the job an accept queues: the held job it was accepted from.
ACCEPTED_FROM_JOB_METADATA_KEY = "accepted_from_job_id"

# Written when a held file replacement is accepted: the account that submitted
# it, which reads the accepting job's status as its creator does. It is no
# claim to cancel or retry the job.
HELD_RUN_SUBMITTER_METADATA_KEY = "held_run_submitter"


def held_run_submitter(job: "IngestJob") -> uuid.UUID | None:
    """Who submitted the held file replacement ``job`` was accepted from, or
    None for any other job."""
    metadata = job.user_metadata if isinstance(job.user_metadata, dict) else {}
    stored = metadata.get(HELD_RUN_SUBMITTER_METADATA_KEY)
    try:
        return uuid.UUID(stored) if isinstance(stored, str) else None
    except ValueError:
        return None


def dispatch_attempted():
    """Predicate: the row carries the dispatch stamp ``commit_attempted_marker`` writes."""
    return (
        func.coalesce(IngestJob.user_metadata[COMMIT_ATTEMPTED_METADATA_KEY].astext, "")
        != ""
    )


# Marks an admin embedding backfill run; the row exists so the
# operator sees it in flight and a second run is refused before it deletes
# anything. Read by the admin dispatch, its concurrency guard, and jobs/router.py.
EMBEDDING_BACKFILL_METADATA_KEY = "embedding_backfill"

# Partial unique index name enforcing "at most one embedding backfill per
# tenant" (migration 0050). The admin route matches on it to tell its own
# concurrency refusal apart from an unrelated constraint violation.
ACTIVE_BACKFILL_INDEX_NAME = "uq_ingest_jobs_active_embedding_backfill"

# Set to true on every job that works on a workspace export or import, when the
# job is created. An ended job without it leaves its transfer active, and the
# one-active-transfer index then refuses every later one. Read by
# modules/workspace/settlement.py and jobs/router.py.
WORKSPACE_TRANSFER_METADATA_KEY = "workspace_transfer"

# Set by the post-expiry presigned sweep (`_sweep_expired_presigned_staging`
# in sweep.py) once done with a row's `s3_key`. Presence signals
# staging-orphan reconciliation may take the key over; one string, two readers.
STAGING_REAPED_FINAL_MARKER = "s3_key_reaped_final"

# Set by that sweep's first pass; the re-check pass adds the final marker.
STAGING_REAPED_MARKER = "s3_key_reaped"

# An upload credited against this key and dataset is still unclaimed. Only
# the manifest claim sets manifest_key and dataset_id, ending cancellation.
MANIFEST_UPLOAD_CREDIT_FIELD = "manifest_upload_credit"
MANIFEST_UPLOAD_ONLY = "Apply the manifest to use this replacement upload."

# The pre-queue stage a manifest job is in. The manifest reservation's exits
# clear it; a settled row that keeps it is inert, since the in-flight read
# filters on status.
MANIFEST_STAGE_METADATA_KEY = "manifest_stage"

# The manifest entry's content fingerprint, which the apply compares to skip an
# entry it has already imported or is importing.
MANIFEST_FINGERPRINT_METADATA_KEY = "manifest_fingerprint"

# The capability the door that queued a VRT regeneration required, which the
# publish checks again. Absent for a door that required none.
ADMITTED_CAPABILITY_METADATA_KEY = "admitted_capability"

# Set when an admin's request under restrict_public_visibility made the data
# public, which the publish checks they still are.
ADMITTED_PUBLIC_VISIBILITY_METADATA_KEY = "admitted_public_visibility"

# The id of the publish key that queued, accepted or retried a version 2
# manifest job, whose limits the publish holds it to.
ADMITTED_PUBLISH_KEY_METADATA_KEY = "admitted_publish_key"

# A manifest job's request version; a job without it is version 1.
MANIFEST_VERSION_METADATA_KEY = "manifest_version"

# Set when the door admitted an admin-only raw seed source, a local staging
# path or a same-bucket object key, which the publish checks they still are.
ADMITTED_RAW_SOURCE_METADATA_KEY = "admitted_raw_source"

# The unpacked total the tileset upload door measured, which the commit door
# checks against the quota again.
TILESET_UNPACKED_BYTES_FIELD = "tileset_unpacked_bytes"

# Written by the transaction that publishes a staged upload whose original is
# still to be archived, and removed only once that archive is confirmed. Until
# then the upload may be the original's only copy.
ARCHIVE_PENDING_METADATA_KEY = "archive_pending"
# Why a row holding an unarchived original can't have its archive owed again.
# The row keeps its flags, and its upload, for an operator to review.
ARCHIVE_REVIEW_METADATA_KEY = "archive_review"
# The archive key a job under review owed when its upload was found gone, so a
# retry can owe it again once the upload is back.
ARCHIVE_OWED_KEY_METADATA_KEY = "archive_owed_key"
# Set when an administrator released a job's hold, accepting that its
# original may be lost: the review reason it had, and whether storage could
# still read the upload then.
ARCHIVE_RELEASED_METADATA_KEY = "archive_released"
# Set on a manifest job that published its dataset's sharing or details and
# imported no data.
SHARING_ONLY_METADATA_KEY = "sharing_only"
# The retention rule this job's replacement paused: its ``column`` and ``days``.
RETENTION_PAUSED_METADATA_KEY = "retention_paused"
# What this job's import left out of its file without being asked to.
SOURCE_PARTS_SKIPPED_METADATA_KEY = "source_parts_skipped"

# The previous version a restore was admitted for; the worker refuses any other.
EXPECTED_PREVIOUS_VERSION_KEY = "expected_previous_version"

# Artifact records. A worker names each object, table or owed follow-up here no
# later than it creates it, so a killed attempt still leaves an owner, and the
# retention purge keeps a row while any of them is set.
UNPUBLISHED_STORAGE_KEYS_FIELD = "unpublished_storage_keys"
ANALYSIS_OUTPUT_TABLE_FIELD = "analysis_out_table"
# The follow-ups a landed terminal commit still owes, each record naming the
# task and the attempt that wrote it, since a retry keeps the row and its
# metadata. The storage items stay in the layout an earlier release reads,
# marked claimed so it runs them alone, and the run-once steps go in a record
# of their own it never reads.
PUBLISH_FOLLOWUPS_FIELD = "publish_followups"
PUBLISH_OBLIGATIONS_FIELD = "publish_obligations"
# The owed follow-up item naming the COG a raster replacement superseded.
SUPERSEDED_COG_ITEM = "superseded_cog"
# The run-once item that redraws the dataset's quicklook; present until the new
# image's pointer has landed.
QUICKLOOK_ITEM = "quicklook"
UNREAPED_ARTIFACT_FIELDS = (
    UNPUBLISHED_STORAGE_KEYS_FIELD,
    ANALYSIS_OUTPUT_TABLE_FIELD,
    UNPUBLISHED_TILESET_ATTEMPTS_FIELD,
    PUBLISH_FOLLOWUPS_FIELD,
    PUBLISH_OBLIGATIONS_FIELD,
)
# Set beside an obligations record, under a field an earlier release's retention
# purge keeps a row for and its readers take as naming no table, so a rollback
# can't purge a job that still owes run-once steps.
OBLIGATIONS_HOLD_FIELD = ANALYSIS_OUTPUT_TABLE_FIELD
OBLIGATIONS_HOLD = {PUBLISH_OBLIGATIONS_FIELD: True}

# The user_metadata keys the admin job list shows: what the user supplied at
# upload, commit or in a manifest, the job's request and its outcome. Any other
# key, including one added later, is door or worker state and is left out.
PUBLIC_METADATA_KEYS = frozenset(
    {
        # Commit and upload fields.
        "title",
        "summary",
        "tags",
        "visibility",
        "temporal_start",
        "temporal_end",
        "file_type",
        "vrt_type",
        "layer_name",
        "srid_override",
        "geom_column",
        "x_column",
        "y_column",
        "compression",
        "nodata_override",
        "resampling",
        "strict_cog",
        "item_id",
        "portal_url",
        # The request that created the job.
        "analysis",
        "dataset_id",
        "reupload",
        "refresh",
        "origin_kind",
        "verification_policy",
        "service_type",
        "layer_id",
        "object_id_field",
        "geometry_type",
        "source_type",
        "fan_out_parent_id",
        "all_layers",
        DATABASE_SOURCE_METADATA_KEY,
        EMBEDDING_BACKFILL_METADATA_KEY,
        WORKSPACE_TRANSFER_METADATA_KEY,
        # What a manifest's author wrote.
        "record_status",
        "manifest_key",
        "manifest_source_type",
        "manifest_source_uri",
        "manifest_publication_intent",
        "manifest_tags",
        "manifest_organization",
        "manifest_license",
        "manifest_attribution",
        "manifest_bbox",
        "manifest_collection_id",
        MANIFEST_VERSION_METADATA_KEY,
        "manifest_requested_visibility",
        "manifest_public_fallback",
        # The outcome.
        "warnings",
        "origin_link_loss",
        "rows_failed",
        "temporal_parse_errors",
        "collision_warning",
        "archive_failed",
        RETENTION_PAUSED_METADATA_KEY,
        SOURCE_PARTS_SKIPPED_METADATA_KEY,
        ARCHIVE_REVIEW_METADATA_KEY,
        ARCHIVE_RELEASED_METADATA_KEY,
    }
)


def public_job_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """The job's public metadata keys, or None when it has none."""
    kept = {
        key: value
        for key, value in (metadata or {}).items()
        if key in PUBLIC_METADATA_KEYS
    }
    return kept or None


def owned_presigned_staging_key(
    job_id: uuid.UUID | str,
    user_metadata: dict[str, Any] | None,
    file_path: str | None,
) -> str | None:
    """Return the presigned staging key this job alone is responsible for.

    ``user_metadata["s3_key"]`` is the only remaining
    reference to the client-writable staging key once ``file_path`` points at
    a frozen copy; reapers sweep it alongside ``file_path``.

    Ownership is the key's OWN prefix, not "differs from file_path" — a
    fan-out child clones the parent's ``s3_key``, so diffing would delete the
    shared original out from under siblings that still need it.
    """
    key = (user_metadata or {}).get("s3_key")
    if not isinstance(key, str) or not key or key == file_path:
        return None
    return key if key.startswith(f"staging/{job_id}/") else None


class IngestJob(Base):
    __tablename__ = "ingest_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ({})".format(", ".join(f"'{s}'" for s in ALL_STATUSES)),
            name="chk_ingest_jobs_status",
        ),
        # Partial index for stale-job recovery scans.
        # Migration 0001_baseline is the source of truth for the actual DDL.
        Index(
            "ix_ingest_jobs_status_active",
            "status",
            postgresql_where=text("status IN ('running', 'pending')"),
        ),
        Index("ix_catalog_ingest_jobs_tenant_id", "tenant_id"),
        # The admin job list's default order, id tiebreak ascending included.
        Index("ix_ingest_jobs_created_at_id", desc("created_at"), "id"),
        # DB-enforced (check-then-insert can't stop two concurrent force
        # runs). NULLS NOT DISTINCT is load-bearing in
        # single-tenant mode, where every tenant_id is NULL. Migration 0050 = DDL.
        Index(
            ACTIVE_BACKFILL_INDEX_NAME,
            "tenant_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text(
                "user_metadata ? 'embedding_backfill' "
                "AND status IN ('pending', 'running')"
            ),
        ),
        {"schema": "catalog"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=func.gen_random_uuid()
    )
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.datasets.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Durable tenant ownership remains after nullable creator/dataset FKs are
    # cleared. The database derives/stamps and validates this key.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    source_filename: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    source_layer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The code of a fixed reason in ``error_message``; NULL for free text.
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Identifies the single queue delivery that currently owns this job. A
    # retry rotates the token, fencing a worker whose lease expired but later
    # resumed from renewing or finalizing the newer attempt.
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        nullable=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Progress fields written by workers at step boundaries; nullable, since
    # service-ingest and older rows surface None. The DB column is String(32);
    # the Pydantic Literal is the contract.
    progress: Mapped[float | None] = mapped_column(Float, nullable=True)
    current_step: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rows_processed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


def obligations_hold():
    """The obligations hold as a JSONB value."""
    return cast(literal(json.dumps(OBLIGATIONS_HOLD)), JSONB)


def carries_unreaped(field: str):
    """Predicate: the row's ``field`` names an artifact or follow-up nothing has settled.

    The obligations hold names neither; the record beside it keeps the row.
    """
    value = IngestJob.user_metadata[field]
    if field != OBLIGATIONS_HOLD_FIELD:
        return value.is_not(None)
    return and_(value.is_not(None), value != obligations_hold())


def holds_unarchived_original():
    """Predicate: the row published an original not yet confirmed in ``originals/``.

    Its archive failed or is still pending, so the staged upload may be that
    original's only copy. A failed job never published one, and deleting the
    dataset clears ``dataset_id``.
    """
    metadata = IngestJob.user_metadata
    return and_(
        IngestJob.status == "complete",
        IngestJob.dataset_id.is_not(None),
        or_(
            metadata["archive_failed"].astext.is_not(None),
            metadata[ARCHIVE_PENDING_METADATA_KEY].astext.is_not(None),
        ),
    )


def published_more_than_sharing():
    """Predicate: the row isn't a manifest job that left the data alone.

    Such a job brought in no data, so it can't stand for the import behind the
    dataset: it has none of that import's warnings and may name another layer.
    """
    return IngestJob.user_metadata[SHARING_ONLY_METADATA_KEY].astext.is_(None)


def needs_staged_input():
    """Predicate: the row still needs the staged file its ``file_path`` names.

    Pending and running rows read it, a failed row may retry from it, and a row
    holding an unarchived original keeps that original's only copy in it.
    """
    return or_(
        IngestJob.status.in_(STATUSES_NEEDING_STAGED_INPUT),
        holds_unarchived_original(),
    )


class DatasetStorageCleanup(Base):
    """A dataset UUID is never reissued. No foreign key survives the delete."""

    __tablename__ = "dataset_storage_cleanup"
    __table_args__ = (
        Index("ix_dataset_storage_cleanup_due", "tenant_id", "retry_at"),
        {"schema": "catalog"},
    )

    dataset_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column()
    record_type: Mapped[str] = mapped_column(Text)
    estimated_bytes: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    retry_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
