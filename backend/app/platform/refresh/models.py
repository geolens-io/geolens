"""``catalog.dataset_refresh_runs`` — one row per refresh attempt.

ADR-002 Decision 4.

A sibling table rather than extra columns on ``DatasetVersion``: that table
is a SUCCESS ledger with ``UNIQUE (dataset_id, version_number)``, and a
failed refresh has no Nth good state, so a nullable counter would destroy
the uniqueness constraint's meaning.

No ``tenant_id``/RLS, matching ``dataset_versions``: a run is reachable only
through ``dataset_id``, which carries the tenant boundary (see the
tenant-scoped table list in ``tests/test_rls_drift_gate.py``).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class DatasetRefreshRun(Base):
    __tablename__ = "dataset_refresh_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled', 'blocked')",
            name="chk_refresh_runs_status",
        ),
        CheckConstraint(
            "trigger IN ('manual', 'api', 'cli', 'scheduled')",
            name="chk_refresh_runs_trigger",
        ),
        CheckConstraint(
            "(trigger = 'scheduled' AND scheduled_for IS NOT NULL "
            "AND occurrence_key IS NOT NULL AND claim_deadline IS NOT NULL "
            "AND execution_key IS NOT NULL) "
            "OR (trigger <> 'scheduled' AND scheduled_for IS NULL)",
            name="chk_refresh_runs_scheduled_identity",
        ),
        # origin_kind is the run's execution DOOR, written once by
        # create_pending_run and never updated. It is NOT the dataset's
        # current origin (see ORIGIN_KINDS in platform/dataset_origin.py), so
        # a pending/failed run can visibly disagree with its dataset. 'raster'
        # is RESERVED for the raster-replace door and unused; reupload_commit
        # stamps raster replaces 'upload'. 'restore' republishes the dataset's
        # retained previous version.
        CheckConstraint(
            "origin_kind IN ('upload', 'postgis', 'service', 'stac', 'raster', "
            "'restore', 'database')",
            name="chk_refresh_runs_origin_kind",
        ),
        # Admission control in the schema: at most one mutation per dataset
        # at a time, v1 REJECTS rather than queues. The partial unique index
        # makes that atomic at request time — the loser of a race gets an
        # IntegrityError turned into 409 dataset_busy; a check-then-insert
        # would leave a window between the SELECT and the INSERT.
        Index(
            "uq_refresh_runs_one_active",
            "dataset_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
        Index(
            "uq_refresh_runs_scheduled_occurrence",
            "dataset_id",
            "scheduled_for",
            unique=True,
            postgresql_where=text(
                "trigger = 'scheduled' AND scheduled_for IS NOT NULL"
            ),
        ),
        Index(
            "uq_refresh_runs_execution_key",
            "execution_key",
            unique=True,
            postgresql_where=text("execution_key IS NOT NULL"),
        ),
        # The history query: newest-first for one dataset.
        Index("ix_dataset_refresh_runs_dataset_started", "dataset_id", "started_at"),
        # A claim and its completion can fall in different metrics windows.
        Index(
            "ix_dataset_refresh_runs_claimed_at",
            "claimed_at",
            postgresql_where=text("claimed_at IS NOT NULL"),
        ),
        Index(
            "ix_dataset_refresh_runs_finished_at",
            "finished_at",
            postgresql_where=text("finished_at IS NOT NULL"),
        ),
        # The three remaining FKs need their own leading index or a parent
        # delete degrades to a full child scan
        # (`test_every_catalog_fk_has_a_valid_leading_index`). Partial on
        # IS NOT NULL: a NULL references nothing, so indexing it buys nothing.
        Index(
            "ix_dataset_refresh_runs_version",
            "dataset_version_id",
            postgresql_where=text("dataset_version_id IS NOT NULL"),
        ),
        Index(
            "ix_dataset_refresh_runs_job",
            "ingest_job_id",
            postgresql_where=text("ingest_job_id IS NOT NULL"),
        ),
        Index(
            "ix_dataset_refresh_runs_triggered_by",
            "triggered_by",
            postgresql_where=text("triggered_by IS NOT NULL"),
        ),
        {"schema": "catalog"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=func.gen_random_uuid()
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("catalog.datasets.id", ondelete="CASCADE"), nullable=False
    )
    # Dormant tenant_id. Not in migration 0018's stamping-trigger
    # set, so `create_pending_run` writes it explicitly from the parent
    # dataset's STORED value, not the ORM attribute — the trigger fills the
    # DB column but leaves the ORM attribute None.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # The version this run produced, when it produced one. A failed run links
    # to nothing, which is the whole reason this is not a DatasetVersion.
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.dataset_versions.id", ondelete="SET NULL"), nullable=True
    )
    # SET NULL, not CASCADE: history must survive the ingest_jobs retention
    # purge, so the run row outlives the job and the link nulls out.
    ingest_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.ingest_jobs.id", ondelete="SET NULL"), nullable=True
    )
    origin_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    scheduled_for: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    occurrence_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    claim_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    execution_key: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    source_binding_fingerprint: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    local_edit_baseline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The dataset's ``data_revision`` the run's publication is compared with:
    # what its preview showed, else the one at admission.
    data_revision_baseline: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )
    verification_policy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    credential_reference: Mapped[str | None] = mapped_column(String(256), nullable=True)
    credential_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.users.id", ondelete="SET NULL"), nullable=True
    )
    # Dispatch time, NOT claim time. The worker leaves it alone when it moves
    # the row to `running`.
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # When the worker began executing. Queue wait is claimed_at - started_at,
    # which is only measurable because these are three separate columns; fold
    # any two together and the number is gone.
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    feature_count_before: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    feature_count_after: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # compute_schema_diff() output, recomputed at swap time against the
    # staging table rather than copied from the preview.
    schema_diff: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    verification: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
