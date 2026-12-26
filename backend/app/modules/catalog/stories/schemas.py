"""Story request and response models, and the stored story document.

A story document is ``{"version": 1, "chapters": [...]}``. Each chapter has
an id, an optional title, an optional scene on a saved map and an ordered
list of blocks from the widget registry. The same shape is stored as a
story's draft and, once published, as its published copy.
"""

from __future__ import annotations

import enum
import json
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.modules.auth.schemas import GroupRef
from app.modules.catalog.group_sharing import (
    EXPECTED_GROUP_IDS_DESCRIPTION,
    EXPECTED_VISIBILITY_DESCRIPTION,
)
from app.modules.catalog.widgets.schemas import StoryBlock, StoryBlocks
from app.platform.extensions.reader_theme import ReaderTheme

STORY_DOCUMENT_VERSION = 1
MAX_STORY_CHAPTERS = 200
# Each block's text is capped too, but 200 chapters of 100 blocks would still
# allow hundreds of megabytes; real stories stay far below this.
MAX_STORY_DOCUMENT_BYTES = 2 * 1024 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StoryVisibility(str, enum.Enum):
    """Who may read a published story, besides its owner and admins."""

    private = "private"
    internal = "internal"
    public = "public"


class StoredStoryVisibility(str, enum.Enum):
    """A story's visibility as stored. A private story shared with groups is
    ``restricted``: its groups' members read it too."""

    private = "private"
    internal = "internal"
    public = "public"
    restricted = "restricted"


Longitude = Annotated[float, Field(ge=-180, le=180)]
Latitude = Annotated[float, Field(ge=-90, le=90)]


class StoryCamera(_Strict):
    center: tuple[Longitude, Latitude] = Field(description="Longitude, latitude.")
    zoom: float = Field(ge=0, le=24)
    bearing: float = Field(default=0, ge=-360, le=360)
    pitch: float = Field(default=0, ge=0, le=85)


class StoryScene(_Strict):
    map_id: uuid.UUID
    camera: StoryCamera
    layer_visibility: dict[uuid.UUID, bool] = Field(
        default_factory=dict,
        max_length=500,
        description=(
            "Visibility by map layer id. Layers the map no longer has are "
            "ignored, and a layer left out keeps its saved visibility."
        ),
    )
    transition: Literal["fly", "glide", "cut"] | None = Field(
        default=None,
        exclude_if=lambda transition: transition is None,
        description="How the map moves into this scene; absent uses the story setting.",
    )


class StorySettings(_Strict):
    navigation: bool = Field(
        default=False, description="Show the chapter navigation bar."
    )
    layout: Literal["side", "floating"] = Field(
        default="side", description="Chapter panel beside the map or floating over it."
    )
    panel_position: Literal["left", "right", "center"] = Field(
        default="left", description="Where a floating panel sits."
    )
    theme: Literal["follow", "light", "dark"] = Field(
        default="follow", description="Reader page theme; follow uses the reader's."
    )
    transition: Literal["fly", "glide", "cut"] = Field(
        default="fly",
        description="How the map moves into a chapter whose scene sets no transition.",
    )


class StoryChapterInput(_Strict):
    id: uuid.UUID = Field(description="Made by the client and stable across saves.")
    title: str | None = Field(default=None, max_length=200)
    scene: StoryScene | None = None
    scene_hidden: bool = Field(
        default=False,
        description=(
            "Send back as read to keep a scene on a map you can't read; with "
            "it false, a chapter without a scene loses its stored one."
        ),
    )
    blocks: StoryBlocks = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _check(self) -> StoryChapterInput:
        if self.scene_hidden and self.scene is not None:
            raise ValueError("scene_hidden needs scene to be null")
        return self


class StoryDocumentInput(_Strict):
    version: Literal[1] = STORY_DOCUMENT_VERSION
    chapters: list[StoryChapterInput] = Field(
        default_factory=list, max_length=MAX_STORY_CHAPTERS
    )
    settings: StorySettings | None = Field(
        default=None, description="Reader settings; absent means every default."
    )

    @model_validator(mode="after")
    def _check(self) -> StoryDocumentInput:
        ids = [chapter.id for chapter in self.chapters]
        if len(set(ids)) != len(ids):
            raise ValueError("chapter ids must be unique")
        size = len(
            json.dumps(self.model_dump(mode="json"), separators=(",", ":")).encode()
        )
        if size > MAX_STORY_DOCUMENT_BYTES:
            raise ValueError(
                f"document too large (>{MAX_STORY_DOCUMENT_BYTES} bytes serialized)"
            )
        return self


class StoryChapter(BaseModel):
    id: uuid.UUID
    title: str | None = None
    scene: StoryScene | None = None
    scene_hidden: bool = Field(
        default=False,
        description=(
            "The chapter has a scene on a map you can't read, so it's shown "
            "without one."
        ),
    )
    blocks: list[StoryBlock] = Field(default_factory=list)


class StoryDocument(BaseModel):
    version: int
    chapters: list[StoryChapter]
    settings: StorySettings | None = None


class StoryCreate(_Strict):
    title: str = Field(min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=2000)


class StoryUpdate(_Strict):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=2000)
    visibility: StoryVisibility | None = Field(
        default=None,
        description=(
            "Refused with 409 when a map the published story uses is "
            "narrower than the new visibility."
        ),
    )
    cover_asset_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "An image uploaded to this story to use as its cover, or null for "
            "none. 422 `story_assets_not_found` for an image this story "
            "doesn't have."
        ),
    )


class StoryRevision(_Strict):
    revision: int = Field(
        description="The draft revision this publish or discard acts on."
    )


SHARE_MAPS_DESCRIPTION = (
    "Required to go ahead when maps the story uses block some of its groups; "
    "without it the request answers 409 and lists them. `share_maps` first "
    "shares each map marked `can_share` with the groups that lack it, which "
    "makes a private one restricted. The request is still refused while any "
    "other map blocks it."
)


class StoryPublish(StoryRevision):
    confirm: Literal["share_maps"] | None = Field(
        default=None, description=SHARE_MAPS_DESCRIPTION
    )


class StoryGroupsUpdate(_Strict):
    group_ids: list[uuid.UUID] = Field(
        max_length=100,
        description=(
            "Every group the story is shared with afterwards; an empty list "
            "unshares it. An owner may add only groups they belong to, and an "
            "admin any group."
        ),
    )
    confirm: Literal["share_maps"] | None = Field(
        default=None, description=SHARE_MAPS_DESCRIPTION
    )
    details: StoryUpdate | None = Field(
        default=None,
        description="Story edits to save in the same transaction as the groups.",
    )
    confirmed_map_ids: list[uuid.UUID] | None = Field(
        default=None,
        max_length=MAX_STORY_CHAPTERS,
        description=(
            "The exact set of map IDs reviewed in the 409 response. Required "
            "with `details` and `confirm` to share maps. If the set changes, "
            "the server returns 409 with the current maps and saves nothing."
        ),
    )
    expected_group_ids: list[uuid.UUID] | None = Field(
        default=None, max_length=1000, description=EXPECTED_GROUP_IDS_DESCRIPTION
    )
    expected_visibility: StoredStoryVisibility | None = Field(
        default=None, description=EXPECTED_VISIBILITY_DESCRIPTION
    )


class StoryHiddenDataset(BaseModel):
    dataset_id: uuid.UUID
    title: str
    group_ids: list[uuid.UUID] = Field(
        description="The story's new groups that have a member who can't read it."
    )


class StoryGroupsResponse(BaseModel):
    visibility: StoredStoryVisibility = Field(
        description=(
            "The story's visibility after the change: a private story shared "
            "with a group becomes restricted, and a restricted one left with "
            "no group becomes private."
        )
    )
    groups: list[GroupRef] = Field(
        description="The sharing groups the story is shared with, by name."
    )
    shared_map_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="Maps this request shared with the story's new groups.",
    )
    hidden_datasets: list[StoryHiddenDataset] = Field(
        default_factory=list,
        description=(
            "Datasets in the story's maps that some of its new groups can't "
            "read, so their layers stay hidden from those groups. Lists only "
            "datasets the caller can read, and nothing while the story is "
            "internal or public."
        ),
    )
    story: StoryResponse | None = Field(
        default=None,
        exclude_if=lambda story: story is None,
        description="The updated story when the request included details.",
    )


class StoryDraftUpdate(_Strict):
    revision: int = Field(description="The draft revision this save replaces.")
    document: StoryDocumentInput


class _StoryFields(BaseModel):
    id: uuid.UUID
    title: str
    summary: str | None
    visibility: StoredStoryVisibility
    created_by: uuid.UUID | None = Field(
        description="The creating account's id. Null for an anonymous caller."
    )
    published_at: datetime | None = Field(
        description="When the story was last published; null if never."
    )
    cover_asset_id: uuid.UUID | None = Field(
        description=(
            "The cover image, served at `/stories/{id}/assets/{cover_asset_id}`; "
            "null without one."
        )
    )
    created_at: datetime
    updated_at: datetime
    can_edit: bool


class StorySummary(_StoryFields):
    chapter_count: int = Field(
        description="Chapters in the published document; 0 until published."
    )


class StoryResponse(_StoryFields):
    document: StoryDocument | None = Field(
        description="The published document; null until the story is published."
    )
    reader_theme: ReaderTheme | None = Field(
        default=None,
        description=(
            "The theme a branding extension sets for the story's reader; null "
            "without one."
        ),
    )


class StoryDraftResponse(_StoryFields):
    revision: int
    document: StoryDocument
    groups: list[GroupRef] = Field(
        default_factory=list,
        description="The sharing groups the story is shared with, by name.",
    )


class StoryListResponse(BaseModel):
    stories: list[StorySummary]
    total: int


class StoryAssetResponse(BaseModel):
    id: uuid.UUID = Field(
        description="Served at `/stories/{story_id}/assets/{id}` as WebP."
    )
    width: int
    height: int
    byte_size: int = Field(description="Size of the stored image in all its sizes.")
    created_at: datetime


class BlockingMap(BaseModel):
    id: uuid.UUID
    name: str
    can_share: bool = Field(
        default=False,
        description=(
            "Only some of the story's groups lack the map, and `confirm: "
            "share_maps` would share it with them."
        ),
    )


class MapStoryReference(BaseModel):
    id: uuid.UUID
    title: str


class MapStoriesResponse(BaseModel):
    stories: list[MapStoryReference] = Field(
        description="Stories using the map that you can read, by title."
    )
    hidden_count: int = Field(
        description="Stories using the map that you can't read; not named."
    )
