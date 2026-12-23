"""Tables behind workspace exports and imports.

Each has a dormant tenant id, although the feature refuses ``multi_tenant``
mode. Job rows are purged and accounts are deleted, so a transfer outlives both
with a null in their place.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

EXPORT_STATUSES = (
    "queued",
    "running",
    "ready",
    "failed",
    "cancelled",
    "refused",
    "expired",
)
ACTIVE_EXPORT_STATUSES = ("queued", "running")

IMPORT_STATUSES = (
    "uploading",
    "planning",
    "planned",
    "accepted",
    "queued",
    "running",
    "incomplete",
    "complete",
    "refused",
    "discarding",
    "discarded",
)
ACTIVE_IMPORT_STATUSES = ("planning", "queued", "running", "discarding")

ITEM_KINDS = (
    "group",
    "icon",
    "dataset",
    "relationship",
    "collection",
    "map",
    "layer",
    "story",
    "story_image",
)
ITEM_STATUSES = (
    "pending",
    "done",
    "held",
    "omitted",
    "blocked",
    "failed",
    "discarded",
    "kept",
)

_SHA256_PATTERN = "^[0-9a-f]{64}$"
# Null counts as one tenant here, where a plain unique index lets null rows
# repeat.
_TENANT_KEY = "COALESCE(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid)"


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(f"'{value}'" for value in values)})"


class WorkspaceExport(Base):
    """One export of this server's workspace.

    A null ``selection`` means the whole workspace. The row stays after the
    export's files are deleted, so the next export can say when this one ran.
    """

    __tablename__ = "workspace_exports"
    __table_args__ = (
        CheckConstraint(
            _one_of("status", EXPORT_STATUSES), name="chk_workspace_exports_status"
        ),
        Index("ix_workspace_exports_job_id", "job_id"),
        Index("ix_workspace_exports_requested_by", "requested_by"),
        Index(
            "ix_workspace_exports_started_at",
            "started_at",
            postgresql_where=text("started_at IS NOT NULL"),
        ),
        # One row per tenant at most can be active, so a second export is refused
        # by the database however the two requests interleave.
        Index(
            "uq_workspace_exports_active",
            text(_TENANT_KEY),
            unique=True,
            postgresql_where=text(_one_of("status", ACTIVE_EXPORT_STATUSES)),
        ),
        {"schema": "catalog"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.ingest_jobs.id", ondelete="SET NULL"), nullable=True
    )
    requested_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.users.id", ondelete="SET NULL"), nullable=True
    )
    # No foreign key: a deleted key has to stay visible as a key that is gone.
    # Set to null it would read as a signed-in session, and the transfer would
    # start without the key that asked for it.
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    selection: Mapped[list | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    include_originals: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    report: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    refusal: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    failed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    downloaded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class WorkspaceImport(Base):
    """One import of a package, known by the package's digest and ``run``.

    ``requested_by`` is the administrator who opened the import. Only they may
    plan, accept, start or resume it, and null, which a deleted account
    leaves, matches nobody.
    """

    __tablename__ = "workspace_imports"
    __table_args__ = (
        CheckConstraint(
            f"package_digest ~ '{_SHA256_PATTERN}'",
            name="chk_workspace_imports_package_digest",
        ),
        CheckConstraint("run >= 1", name="chk_workspace_imports_run"),
        CheckConstraint(
            _one_of("status", IMPORT_STATUSES), name="chk_workspace_imports_status"
        ),
        Index(
            "uq_workspace_imports_package_digest_run",
            text(_TENANT_KEY),
            "package_digest",
            "run",
            unique=True,
        ),
        Index("ix_workspace_imports_job_id", "job_id"),
        Index("ix_workspace_imports_requested_by", "requested_by"),
        Index(
            "uq_workspace_imports_active",
            text(_TENANT_KEY),
            unique=True,
            postgresql_where=text(_one_of("status", ACTIVE_IMPORT_STATUSES)),
        ),
        {"schema": "catalog"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.ingest_jobs.id", ondelete="SET NULL"), nullable=True
    )
    requested_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("catalog.users.id", ondelete="SET NULL"), nullable=True
    )
    # No foreign key, for the reason given on WorkspaceExport.api_key_id.
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    package_digest: Mapped[str] = mapped_column(Text, nullable=False)
    run: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    source_instance: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    format_version: Mapped[str] = mapped_column(Text, nullable=False)
    mapping: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    plan_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    report: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    refusal: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class WorkspaceExportFile(Base):
    """One file of a finished export, by its position in the package.

    ``storage_key`` is a logical key, without a tenant prefix. It may name a
    live object of the catalog, such as a raster, and not a copy of it. Whoever cleans up an export deletes only keys under
    ``workspace/exports/<export_id>/``, then these rows, and leaves the export
    row in place.
    """

    __tablename__ = "workspace_export_files"
    __table_args__ = (
        CheckConstraint("position >= 0", name="chk_workspace_export_files_position"),
        CheckConstraint("size >= 0", name="chk_workspace_export_files_size"),
        CheckConstraint(
            f"sha256 ~ '{_SHA256_PATTERN}'", name="chk_workspace_export_files_sha256"
        ),
        {"schema": "catalog"},
    )

    export_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("catalog.workspace_exports.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )
    path: Mapped[str] = mapped_column(Text, nullable=False)
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    # Derived from the export by trigger, which refuses a mismatched tenant.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )


class WorkspaceImportFile(Base):
    """One file the package lists, by its position there.

    ``part_size`` is null until the first part of the file is stored. It is
    kept per file because an import can be opened again with a smaller one, and
    parts only join at the size they were cut. Storage says which parts have
    arrived.
    """

    __tablename__ = "workspace_import_files"
    __table_args__ = (
        CheckConstraint("position >= 0", name="chk_workspace_import_files_position"),
        CheckConstraint("size >= 0", name="chk_workspace_import_files_size"),
        CheckConstraint(
            f"sha256 ~ '{_SHA256_PATTERN}'", name="chk_workspace_import_files_sha256"
        ),
        CheckConstraint("part_size > 0", name="chk_workspace_import_files_part_size"),
        UniqueConstraint(
            "import_id", "path", name="uq_workspace_import_files_import_id_path"
        ),
        {"schema": "catalog"},
    )

    import_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("catalog.workspace_imports.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )
    path: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    part_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Derived from the import by trigger, which refuses a mismatched tenant.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )


class WorkspaceImportItem(Base):
    """One object of the package and what this import did with it.

    Layers and story images have rows of their own because dashboards and
    stories refer to them by id. ``creates`` is false for a group mapped to one
    that already exists, so two groups may share that target.

    ``storage_keys`` lists ``{"key", "attempt"}`` for each object written for
    the item, with logical keys that have no tenant prefix. On a ``collection``, ``intended`` is ``{"description", "owner",
    "datasets"}``: the text, the target user's id and the target dataset ids in
    order. The collection is created long after the uploaded objects are
    deleted, so this is its only copy. On any other item it is what
    ``package.py`` calls ``Intended``.
    """

    __tablename__ = "workspace_import_items"
    __table_args__ = (
        CheckConstraint(
            _one_of("kind", ITEM_KINDS), name="chk_workspace_import_items_kind"
        ),
        CheckConstraint(
            _one_of("status", ITEM_STATUSES), name="chk_workspace_import_items_status"
        ),
        Index(
            "uq_workspace_import_items_created_target",
            "target_id",
            unique=True,
            postgresql_where=text("creates AND target_id IS NOT NULL"),
        ),
        {"schema": "catalog"},
    )

    import_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("catalog.workspace_imports.id", ondelete="CASCADE"),
        primary_key=True,
    )
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    target_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    creates: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default="pending"
    )
    name: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    storage_keys: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    intended: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    lineage: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    authorship: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    target_stamp: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Derived from the import by trigger, which refuses a mismatched tenant.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
