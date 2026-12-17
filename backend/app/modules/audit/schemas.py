import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.platform.audit import PROPERTY_VALUES_KEY, without_property_values

# Sortable columns for the admin audit-log list -- the OUTER half of a
# two-layer allowlist: FastAPI 422s anything outside it before the service
# runs, and _audit_sort_columns() (service.py) resolves the survivor to a
# mapped column, so a caller string never reaches ORDER BY.
#
# `resource_name` is absent: resolve_resource_names() runs after the query
# returns, so the database has nothing to order by.
AuditSortField = Literal[
    "created_at", "action", "resource_type", "ip_address", "username"
]

# Declared here rather than imported from the admin module: audit is a peer
# domain, and a two-value literal is not worth a cross-module dependency.
SortDirection = Literal["asc", "desc"]


class PropertyValueChange(BaseModel):
    """One property a feature edit changed, in the database's text form."""

    field: str
    old: str | None = Field(description="The value before the edit; null for none.")
    new: str | None = Field(description="The value after the edit; null for none.")
    old_cut: bool = Field(
        False, description="The old value was longer than 1 KB and is cut short."
    )
    new_cut: bool = Field(
        False, description="The new value was longer than 1 KB and is cut short."
    )


class PropertyValues(BaseModel):
    """The old and new values a feature edit's history entry keeps."""

    changes: list[PropertyValueChange]
    omitted: list[str] = Field(
        default_factory=list,
        description=(
            "Changed properties whose values were left out because the entry "
            "reached its size limit."
        ),
    )


def stored_property_values(details: dict | None) -> PropertyValues | None:
    """The old and new values in an entry's details, for a reader allowed them.

    None for an entry stored in another shape, so one row can't fail the page.
    """
    stored = (details or {}).get(PROPERTY_VALUES_KEY)
    if not stored:
        return None
    try:
        return PropertyValues.model_validate(stored)
    except ValidationError:
        return None


def _details_without_values(details: Any) -> Any:
    return without_property_values(details)


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    # Nullable (FK ondelete='SET NULL'): a hard-deleted user's audit rows
    # survive with user_id=None.
    user_id: uuid.UUID | None
    username: str | None = None
    action: str
    resource_type: str
    resource_id: uuid.UUID | None
    # Display name of the target resource (dataset/map/collection
    # title, user username), resolved at query time. None when the resource
    # was deleted or its type has no canonical name.
    resource_name: str | None = None
    # Never carries a feature edit's values: those go in property_values,
    # which the route fills only for a reader allowed to see them.
    details: dict | None
    ip_address: str | None
    created_at: datetime
    property_values: PropertyValues | None = Field(
        None,
        description=(
            "Old and new values of the properties a feature edit changed. "
            "Only the dataset's current owner and administrators receive them. "
            "Audit retention is off by default, so they are kept until an "
            "administrator sets audit_retention_days, including after the "
            "feature, its dataset or the editing account is deleted."
        ),
    )

    _drop_values = field_validator("details", mode="before")(_details_without_values)


class AuditLogListResponse(BaseModel):
    logs: list[AuditLogResponse]
    total: int


class ColumnDdlEntry(BaseModel):
    """A single column-DDL audit event for the owner-facing feed endpoint.

    Omits PII beyond the actor's username (no email or sensitive details).
    Mirrors AuditLogResponse shape, scoped to column-DDL events only.
    """

    model_config = ConfigDict(from_attributes=True)

    action: str
    created_at: datetime
    details: dict[str, Any] | None
    user_id: uuid.UUID | None
    username: str | None = None

    _drop_values = field_validator("details", mode="before")(_details_without_values)


class ColumnDdlFeedResponse(BaseModel):
    """Paginated response for GET /api/audit/datasets/{dataset_id}/column-ddl."""

    items: list[ColumnDdlEntry]
    total: int
    limit: int
    offset: int
