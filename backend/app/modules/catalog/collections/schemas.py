import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.text import normalize_nfc as _nfc


class CollectionCreate(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=255,
        description="Display name for the collection",
        json_schema_extra={"example": "NYC Open Data"},
    )
    description: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional text description",
        json_schema_extra={"example": "Datasets from the NYC Open Data portal"},
    )

    @field_validator("name", "description", mode="before")
    @classmethod
    def normalize_nfc(cls, v: str | None) -> str | None:
        return _nfc(v)


class CollectionUpdate(BaseModel):
    name: str | None = Field(
        default=None, min_length=1, max_length=255, description="Updated display name"
    )
    description: str | None = Field(
        default=None,
        max_length=2000,
        description="Omit to keep the description or send null to clear it",
    )

    @field_validator("name", "description", mode="before")
    @classmethod
    def normalize_nfc(cls, v: str | None) -> str | None:
        return _nfc(v)


class CollectionResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    created_by: uuid.UUID | None = Field(
        description="The creating account's id. Null for an anonymous caller."
    )
    created_at: datetime
    updated_at: datetime
    dataset_count: int
    extent_bbox: list[float] | None = None
    temporal_start: date | None = None
    temporal_end: date | None = None

    model_config = ConfigDict(from_attributes=True)


class CollectionListResponse(BaseModel):
    collections: list[CollectionResponse]
    total: int


class CollectionAddDatasetsRequest(BaseModel):
    dataset_ids: list[uuid.UUID] = Field(
        min_length=1,
        max_length=100,
        description="Dataset IDs to add to the collection (1-100)",
    )


class AddDatasetsResponse(BaseModel):
    added: int
