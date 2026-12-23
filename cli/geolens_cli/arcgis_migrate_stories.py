# SPDX-License-Identifier: Apache-2.0
"""The GeoLens story `geolens arcgis migrate` makes from an ArcGIS StoryMap.

Hand-maintained. Once a StoryMap's export bundle is written, its published
``/data`` (the bundle's ``data.json``) is converted (`arcgis_story_convert`)
and saved as a GeoLens story owned by the operator: a private draft, whatever
the StoryMap's sharing, for someone to review and publish. Images come from
the bundle's ``resources/``, and each map node becomes a scene on the GeoLens
map its web map became. A classic Story Map keeps only its ``story.md``.

The item's state records the story (``ItemState.story``), so a rerun never
makes a second one: a create is recorded with a marker summary before it is
sent, and a rerun that finds no id adopts the story carrying that marker.
A rerun rewrites the story only while GeoLens holds it as this command left
it (its draft revision and ``updated_at``), and the draft save names that
revision, so GeoLens refuses it after an edit made meanwhile. Whenever the
run can't show the story is as it left it, it doesn't write. What the
conversion left out goes in ``story-loss/<item id>.json``.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import UUID

from . import arcgis_report as _report
from ._sdk_helpers import long_request_timeout
from .arcgis_item_metadata import html_to_text
from .arcgis_migrate_export import (
    _safe_relative,
    _story_links,
    _web_app,
    export_item,
    refresh_export,
)
from .arcgis_migrate_session import (
    GeoLensError,
    ItemFailed,
    ItemResult,
    MigrationContext,
)
from .arcgis_migrate_state import FAILED, SKIPPED, ItemState
from .arcgis_portal import redact_json
from .arcgis_story_convert import Block, Chapter, Scene, convert_storymap, loss
from .arcgis_story_images import gif_first_frame, image_format
from .arcgis_story_markdown import escape_markdown

STORYMAP = "StoryMap"
LOSS_DIRNAME = "story-loss"
NOTE = "GeoLens story"
# The stories API's limits (backend stories schemas and images).
MAX_SUMMARY = 2000
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_LAYERS = 500
_BUSY_ATTEMPTS = 3
_BUSY_WAIT = 5.0
_FULL_CODES = ("story_asset_limit", "story_asset_owner_limit")
# Refusals of the image itself (unreadable, too large, not a supported type),
# which an upload of the same bytes meets again.
_IMAGE_REFUSED = (400, 413, 415)
# How far the local clock may run ahead of GeoLens's.
_CLOCK_SKEW = timedelta(minutes=5)
_MEDIA = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}
LOSS_NOTES = (
    "Only the published StoryMap was read; changes not yet published in "
    "ArcGIS StoryMaps are not migrated.",
    "The story arrives as a private draft, whatever the StoryMap's sharing: "
    "review it, publish it and set its visibility in GeoLens.",
    "The story belongs to the account that ran the migration.",
    "Its title and summary are set when it is made; a rerun updates its "
    "chapters while nobody has changed the story in GeoLens.",
)


@dataclass
class Outcome:
    """Notes for the item, and why the story isn't up to date; *retry* when
    a rerun may fix that."""

    notes: list[str] = field(default_factory=list)
    problem: str | None = None
    retry: bool = False


def export_story(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState
) -> ItemResult:
    """``export_item``, then a StoryMap's GeoLens story. A failure a rerun may
    fix fails the item, which keeps its bundle and its story."""
    result = export_item(ctx, item, entry)
    if item["type"] != STORYMAP:
        return result
    outcome = sync_story(ctx, item, entry)
    if outcome.retry and outcome.problem:
        raise ItemFailed(outcome.problem)
    result.notes.extend(outcome.notes)
    # Listed as not up to date, as the same problem is on a refresh.
    entry.stale = [redact_json(outcome.problem, ctx.redact)] if outcome.problem else []
    return result


def refresh_story(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState
) -> list[str]:
    """``refresh_export``, then bring a StoryMap's GeoLens story up to date."""
    reasons = refresh_export(ctx, item, entry)
    if item["type"] != STORYMAP:
        return reasons
    outcome = sync_story(ctx, item, entry)
    entry.notes = [
        *(n for n in entry.notes if not n.startswith(NOTE)),
        *outcome.notes,
    ]
    return [*reasons, *([outcome.problem] if outcome.problem else [])]


def sync_story(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState
) -> Outcome:
    """Make or update the item's GeoLens story from its exported ``/data``."""
    folder = _bundle(ctx, entry)
    data = _published(folder)
    if folder is None or data is None:
        return Outcome(
            [
                f"{NOTE}: none made; only a published StoryMap is converted, and "
                "its export holds no published version"
            ]
        )
    try:
        import geolens.api.stories  # noqa: F401
    except ImportError:
        return Outcome(
            [f"{NOTE}: none made; it needs a geolens package with the stories API"]
        )
    try:
        return _Sync(ctx, item, entry, folder, data).run()
    except GeoLensError as exc:
        return Outcome(
            problem=f"the GeoLens story could not be saved, {exc}",
            retry=exc.status >= 500,
        )


def _bundle(ctx: MigrationContext, entry: ItemState) -> Path | None:
    path = (entry.export or {}).get("path")
    if ctx.export_dir is None or not isinstance(path, str):
        return None
    return ctx.export_dir.parent / path


def _published(folder: Path | None) -> dict[str, Any] | None:
    """The bundle's ``/data`` when it is a StoryMaps document."""
    try:
        data = json.loads((folder / "data.json").read_bytes()) if folder else None
    except (OSError, ValueError, RecursionError):
        return None
    ok = isinstance(data, dict) and isinstance(data.get("nodes"), dict)
    return data if ok else None


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _normal(value: Any, keep_false: bool = False) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _normal(v, k == "layer_visibility")
            for k, v in value.items()
            if v is not None and (keep_false or v is not False)
        }
    if isinstance(value, list):
        return [_normal(v) for v in value]
    if isinstance(value, bool) or not isinstance(value, int | float):
        return value if isinstance(value, bool) else str(value)
    return float(value)


def shape(document: Mapping[str, Any]) -> str:
    """Everything a draft save writes, spelt the same in the sent document and
    the one GeoLens returns: fields GeoLens fills with None or False dropped
    (a hidden layer's False kept), numbers as floats. Where GeoLens spells
    something otherwise the two differ, and the save reads as an edit."""
    return _digest(_normal(document))


def _code(exc: GeoLensError) -> str | None:
    return exc.detail.get("code") if isinstance(exc.detail, Mapping) else None


class _Sync:
    def __init__(
        self,
        ctx: MigrationContext,
        item: Mapping[str, Any],
        entry: ItemState,
        folder: Path,
        data: Mapping[str, Any],
    ) -> None:
        self.ctx = ctx
        self.item = item
        self.entry = entry
        self.folder = folder
        self.record: dict[str, Any] = dict(entry.story or {})
        self.record.setdefault("assets", {})
        conversion = convert_storymap(data, item["id"], self._title())
        self.cover_summary = conversion.summary
        self.chapters = conversion.chapters
        self.losses = list(conversion.losses)
        # Image sha256 -> its file in the bundle and the format it is sent
        # in, and the PNG a GIF became.
        self.images: dict[str, tuple[Path, str]] = {}
        self.converted: dict[str, bytes] = {}
        # Image block id -> its sha256, and sha256 -> the node it came from.
        self.block_images: dict[str, str] = {}
        self.image_nodes: dict[str, str] = {}
        # Map ids GeoLens refused as scenes, which are sent without them.
        self.unreadable: set[str] = set()
        self.full: str | None = None
        self.link = _story_links(ctx)
        self._views: dict[str, dict[str, Any] | None] = {}

    def save(self) -> None:
        self.entry.story = dict(self.record)
        self.ctx.save()

    def run(self) -> Outcome:
        for chapter in self.chapters:
            for block in chapter.blocks:
                if block.kind == "image":
                    self._read_image(block)
        planned = self._source_digest()
        found = self._story()
        if isinstance(found, Outcome):
            return found
        story_id = self.record["id"]
        if self._edited(found):
            return self._left_alone(story_id, planned)
        if self.record.get("marker"):
            self._settle_summary(story_id, found)
        if (
            planned == self.record.get("digest")
            and not self.record.get("loss_report_owed")
            and not self._recovered(story_id)
        ):
            return Outcome(self._notes(story_id))
        for sha in dict.fromkeys(self.block_images.values()):
            self._upload(story_id, sha)
        outcome = self._save(story_id, found.revision, planned)
        if outcome is not None:
            return outcome
        error = self._write_loss(story_id)
        if error is not None:
            return Outcome(self._notes(story_id)[:1], problem=error, retry=True)
        return Outcome(self._notes(story_id))

    # Reading the bundle

    def _read_image(self, block: Block) -> None:
        relative = _safe_relative(block.resource)
        path = self.folder / "resources" / relative if relative else None
        node = "image"
        try:
            size = path.stat().st_size if path is not None else -1
            data = path.read_bytes() if path and size <= MAX_IMAGE_BYTES else b""
        except OSError:
            size = -1
        if path is None or size < 0:
            self.losses.append(
                loss(
                    block.node,
                    node,
                    "image_not_exported",
                    f"{block.resource}: not in the export",
                )
            )
            return
        if size > MAX_IMAGE_BYTES:
            self.losses.append(
                loss(
                    block.node, node, "image_too_large", f"{block.resource}: over 50 MB"
                )
            )
            return
        kind = image_format(data)
        if kind is None:
            self.losses.append(
                loss(
                    block.node,
                    node,
                    "image_format",
                    f"{block.resource}: not a PNG, JPEG, WebP or GIF image",
                )
            )
            return
        sha = hashlib.sha256(data).hexdigest()
        if kind == "gif":
            try:
                self.converted[sha] = gif_first_frame(data)
            except ValueError as exc:
                self.losses.append(
                    loss(block.node, node, "image_format", f"{block.resource}: {exc}")
                )
                return
            self.losses.append(
                loss(
                    block.node,
                    node,
                    "gif_first_frame",
                    f"{block.resource}: an animated GIF keeps only its first frame",
                )
            )
        self.images[sha] = (path, "png" if kind == "gif" else kind)
        self.block_images[block.id] = sha
        self.image_nodes.setdefault(sha, block.node)

    def _title(self) -> str:
        title = " ".join(
            (self.item["target"].get("title") or self.item["title"]).split()
        )
        return title[:200] or self.item["id"]

    def _summary(self) -> str | None:
        """The cover's summary, which the story's chapters leave out, else the
        item's."""
        if self.cover_summary:
            return self.cover_summary
        try:
            meta = json.loads((self.folder / "item.json").read_bytes())
        except (OSError, ValueError, RecursionError):
            return None
        full = meta.get("item") if isinstance(meta, dict) else None
        raw = full.get("snippet") if isinstance(full, dict) else None
        text = html_to_text(raw) if isinstance(raw, str) else ""
        return text[:MAX_SUMMARY] or None

    # The story in GeoLens

    def _story(self) -> Any:
        """The story's draft as GeoLens holds it, made first when the state
        records none; an ``Outcome`` when there is no story to write."""
        from geolens.api.stories import (
            get_story_draft_endpoint_stories_story_id_draft_get as get_draft,
        )

        story_id = self.record.get("id")
        if story_id is None:
            return self._create()
        try:
            return self.ctx.geolens.call(
                get_draft.sync_detailed, story_id=UUID(story_id)
            )
        except GeoLensError as exc:
            if exc.status == 404:
                self.record["gone"] = True
                self.save()
                return Outcome(
                    problem=(
                        f"{NOTE} {story_id} made from it is gone from GeoLens; it "
                        "is not made again"
                    )
                )
            if exc.status == 403:
                return Outcome(
                    problem=(
                        f"{NOTE} {story_id} can't be edited by the account running "
                        "the migration; it was left as it is"
                    )
                )
            raise

    def _create(self) -> Any:
        from geolens.api.stories import (
            create_story_endpoint_stories_post as create,
        )
        from geolens.models.story_create import StoryCreate

        marker = self.record.get("marker")
        if marker:
            adopted = self._find(marker)
            if adopted is None:
                adopted = self._made_since()
            if adopted is not None:
                return adopted
        else:
            marker = f"arcgis-storymap:{self.item['id']}:{secrets.token_hex(8)}"
            made_at = datetime.now(UTC) - _CLOCK_SKEW
            self.record.update(marker=marker, marker_at=made_at.isoformat())
            self.save()
        try:
            made = self.ctx.geolens.call(
                create.sync_detailed,
                expected=201,
                body=StoryCreate(title=self._title(), summary=marker),
                uncertain=(
                    f'The story "{self._title()}" may have been created. Check '
                    "your stories in GeoLens, or run the same command again, which "
                    "looks for it before making one."
                ),
            )
        except GeoLensError as exc:
            if exc.status < 500:
                # Refused, so nothing was made: the next run starts over.
                self.record.pop("marker", None)
                self.record.pop("marker_at", None)
                self.save()
            if exc.status in (404, 405):
                return Outcome([f"{NOTE}: none made; this GeoLens has no stories API"])
            if exc.status == 403:
                return Outcome(
                    problem=(
                        "no GeoLens story was made: the account running the "
                        f"migration may not create stories ({exc})"
                    )
                )
            raise
        self._record(made, id=str(made.id))
        return made

    def _find(self, marker: str) -> Any | None:
        """The story an earlier run created with *marker* and whose answer it
        never recorded."""
        from geolens.api.stories import (
            get_story_draft_endpoint_stories_story_id_draft_get as get_draft,
            list_stories_endpoint_stories_get as list_stories,
        )

        page = self.ctx.geolens.call(
            list_stories.sync_detailed, owned_only=True, search=marker, limit=10
        )
        for summary in page.stories:
            if summary.summary == marker:
                found = self.ctx.geolens.call(
                    get_draft.sync_detailed, story_id=summary.id
                )
                if found.revision == 1 and found.updated_at == found.created_at:
                    self._record(found, id=str(found.id))
                    return found
                return self._taken(found)
        return None

    def _taken(self, found: Any) -> Any:
        """Record *found*, changed since an interrupted run made it, so no
        second story is made; with no revision of this command's, it is left
        alone as an edited story is."""
        self.record.update(id=str(found.id), revision=None)
        self.record.pop("marker", None)
        self.save()
        return found

    def _made_since(self) -> Outcome | None:
        """Whether an interrupted run may have made a story whose marker
        summary is gone: an ``Outcome`` naming the operator's stories with
        its title, made since the marker was recorded and recorded for no
        other item, else None."""
        from geolens.api.stories import (
            list_stories_endpoint_stories_get as list_stories,
        )

        since = self.record.get("marker_at")
        if not since:
            return None
        title = self._title()
        page = self.ctx.geolens.call(
            list_stories.sync_detailed, owned_only=True, search=title, limit=200
        )
        if page.total > len(page.stories):
            return Outcome(
                problem=(
                    f"no {NOTE} was made: an interrupted run may have made one, and "
                    f"{page.total} of your stories hold its title in their title or "
                    "summary, more than one search returns. Delete or rename the "
                    "ones that aren't the StoryMap's, and run again"
                )
            )
        others = {
            (entry.story or {}).get("id")
            for item_id, entry in self.ctx.items.items()
            if item_id != self.item["id"] and isinstance(entry, ItemState)
        }
        matches = [
            summary
            for summary in page.stories
            if summary.title == title
            and summary.created_at >= datetime.fromisoformat(since)
            and str(summary.id) not in others
        ]
        if not matches:
            return None
        # A title is no proof the story is the StoryMap's, so it is named for
        # the operator rather than recorded.
        ids = ", ".join(sorted(str(m.id) for m in matches))
        return Outcome(
            problem=(
                f"no {NOTE} was made: an interrupted run may have made one, and "
                f"its title is on {ids}. Rename or delete any that isn't the "
                "StoryMap's, or delete them all for a new story, and run again"
            )
        )

    def _record(self, found: Any, **extra: Any) -> None:
        self.record.update(
            revision=found.revision, updated_at=found.updated_at.isoformat(), **extra
        )
        self.save()

    def _edited(self, found: Any) -> bool:
        """Whether someone changed the story in GeoLens since this command last
        left it. A draft save whose answer was lost is recognised by its
        revision and content, and adopted."""
        saving = self.record.pop("saving", None)
        if (
            saving is not None
            and found.revision == saving["revision"] + 1
            and shape(found.document.to_dict()) == saving["shape"]
        ):
            self.record.update(digest=saving["digest"], missing=saving.get("missing"))
            self._record(found)
            return False
        if self._settled(found):
            self.record.pop("marker", None)
            self._record(found)
            return False
        return found.revision != self.record.get("revision") or (
            found.updated_at.isoformat() != self.record.get("updated_at")
        )

    def _settled(self, found: Any) -> bool:
        """Whether the marker summary's replacement landed though its answer
        was lost: the draft as this command left it, and the story's fields
        all as made and then patched."""
        marker = self.record.get("marker")
        visibility = getattr(found.visibility, "value", found.visibility)
        return (
            marker is not None
            and found.revision == self.record.get("revision")
            and found.summary != marker
            and found.summary == self._summary()
            and found.title == self._title()
            and not found.published_at
            and not found.cover_asset_id
            and visibility == "private"
        )

    def _left_alone(self, story_id: str, digest: str) -> Outcome:
        self.record["changed_in_geolens"] = True
        self.record.pop("marker", None)
        self.save()
        if self.record.get("digest") is None:
            return Outcome(
                problem=(
                    f"{NOTE} {story_id}, made by an interrupted run, was changed in "
                    "GeoLens before the StoryMap was written to it; it was left as "
                    "it is. Copy the StoryMap into it by hand"
                )
            )
        if digest == self.record.get("digest"):
            return Outcome(
                [
                    f"{NOTE} {story_id} was changed in GeoLens since the last run, so "
                    "it was left as it is",
                    *self._notes(story_id)[1:],
                ]
            )
        return Outcome(
            self._notes(story_id)[1:],
            problem=(
                f"the StoryMap, or a map it shows, changed since {NOTE} {story_id} "
                "was last written, and the story was changed in GeoLens since; it "
                "was left as it is. Copy the changes over by hand"
            ),
        )

    def _settle_summary(self, story_id: str, found: Any) -> None:
        """Replace the marker summary the story was created with, while it is
        still the summary. The stories API's PATCH takes no precondition, so
        *found* is the read just before it."""
        from geolens.api.stories import (
            update_story_endpoint_stories_story_id_patch as update,
        )
        from geolens.models.story_update import StoryUpdate

        if found.summary == self.record["marker"]:
            updated = self.ctx.geolens.call(
                update.sync_detailed,
                story_id=UUID(story_id),
                body=StoryUpdate(summary=self._summary()),
            )
            self.record["updated_at"] = updated.updated_at.isoformat()
        self.record.pop("marker", None)
        self.save()

    # Images

    def _upload(self, story_id: str, sha: str) -> None:
        from geolens.api.stories import (
            upload_story_asset_endpoint_stories_story_id_assets_post as upload,
        )
        from geolens.models.upload_story_asset_endpoint_stories_story_id_assets_post_body import (
            UploadStoryAssetEndpointStoriesStoryIdAssetsPostBody as UploadBody,
        )
        from geolens.types import File

        if sha in self.record["assets"]:
            return
        path, kind = self.images[sha]
        name, node = self._resource_of(sha), self.image_nodes[sha]
        refused = self.record.get("refused") or {}
        if sha in refused:
            self.losses.append(loss(node, "image", "image_refused", refused[sha]))
            return
        if self.full is not None:
            self.losses.append(loss(node, "image", "image_cap", f"{name}: {self.full}"))
            return
        try:
            data = self.converted.get(sha) or path.read_bytes()
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            why = f"{name}: could not be read from the export, {reason}"
            self.losses.append(loss(node, "image", "image_not_exported", why))
            return
        for attempt in range(1, _BUSY_ATTEMPTS + 1):
            body = UploadBody(
                file=File(
                    payload=BytesIO(data),
                    file_name=f"image.{kind}",
                    mime_type=_MEDIA[kind],
                )
            )
            try:
                with long_request_timeout(self.ctx.geolens.client):
                    asset = self.ctx.geolens.call(
                        upload.sync_detailed,
                        expected=201,
                        story_id=UUID(story_id),
                        body=body,
                        uncertain=(
                            f"The image {name} may have been added to story "
                            f"{story_id}. Check its images before running again, "
                            "because a rerun uploads the image again."
                        ),
                    )
            except GeoLensError as exc:
                if exc.status == 503 and attempt < _BUSY_ATTEMPTS:
                    self.ctx.sleep(_BUSY_WAIT)
                    continue
                if exc.status >= 500:
                    raise
                if exc.status == 409 and _code(exc) in _FULL_CODES:
                    self.full = f"GeoLens refused it, {exc}"
                    self.losses.append(
                        loss(node, "image", "image_cap", f"{name}: {self.full}")
                    )
                    return
                why = f"{name}: GeoLens refused it, {exc}"
                if exc.status in _IMAGE_REFUSED:
                    self.record.setdefault("refused", {})[sha] = why
                    self.save()
                self.losses.append(loss(node, "image", "image_refused", why))
                return
            self.record["assets"][sha] = str(asset.id)
            self.save()
            return

    def _recovered(self, story_id: str) -> bool:
        """Whether an image GeoLens refused, or a scene map it couldn't read,
        when the story was last written can be used now."""
        from .arcgis_migrate_webmaps import get_map

        missing = self.record.get("missing") or {}
        refused = self.record.get("refused") or {}
        for sha in missing.get("images", []):
            if sha in self.images and sha not in refused:
                self._upload(story_id, sha)
                if sha in self.record["assets"]:
                    return True
        for map_id in missing.get("maps", []):
            try:
                get_map(self.ctx.geolens, map_id)
            except (GeoLensError, ValueError):
                continue
            return True
        return False

    def _resource_of(self, sha: str) -> str:
        return self.images[sha][0].relative_to(self.folder / "resources").as_posix()

    # The document

    def _scene(self, chapter: Chapter) -> dict[str, Any] | None:
        scene = chapter.scene
        if scene is None:
            return None
        migrated = self.ctx.items.get(scene.item_id)
        map_id = migrated.map_id if isinstance(migrated, ItemState) else None
        if not map_id or map_id in self.unreadable:
            return None
        view = scene.camera or self._map_view(map_id)
        return {
            "map_id": map_id,
            "camera": {
                "center": view["center"],
                "zoom": view["zoom"],
                "bearing": view.get("bearing", 0.0),
                "pitch": 0.0,
            },
            "layer_visibility": dict(
                list(self._visibility(scene).items())[:MAX_LAYERS]
            ),
        }

    def _visibility(self, scene: Scene) -> dict[str, bool]:
        migrated = self.ctx.items.get(scene.item_id)
        layer_ids = migrated.layer_ids if isinstance(migrated, ItemState) else {}
        return {
            layer_ids[layer]: visible
            for layer, visible in scene.layers.items()
            if layer in layer_ids
        }

    def _map_view(self, map_id: str) -> dict[str, Any]:
        """The GeoLens map's own view, for a map node that gives none."""
        from .arcgis_migrate_webmaps import get_map

        if map_id not in self._views:
            try:
                found = get_map(self.ctx.geolens, map_id)
            except (GeoLensError, ValueError):
                found = None
            lng, lat, zoom = (
                (found.center_lng, found.center_lat, found.zoom)
                if found
                else (None,) * 3
            )
            self._views[map_id] = (
                {"center": [lng, lat], "zoom": zoom, "bearing": found.bearing}
                if None not in (lng, lat, zoom)
                else None
            )
        return self._views[map_id] or {"center": [0.0, 0.0], "zoom": 1.0}

    def _scene_losses(self) -> list[dict[str, str]]:
        """Why map nodes have no scene, or a scene that differs from theirs."""
        out = []
        for chapter in self.chapters:
            scene = chapter.scene
            if scene is None:
                continue
            migrated = self.ctx.items.get(scene.item_id)
            map_id = migrated.map_id if isinstance(migrated, ItemState) else None
            if not map_id or map_id in self.unreadable:
                why = self._unmigrated(scene, migrated, map_id)
                out.append(loss(scene.node, "webmap", "map_not_migrated", why))
                continue
            if scene.camera is None:
                used = (
                    "the GeoLens map's own"
                    if self._views.get(map_id)
                    else "the whole world, as the GeoLens map gives none either"
                )
                out.append(
                    loss(
                        scene.node,
                        "webmap",
                        "no_view",
                        f"web map {scene.item_id}: the map node gives no usable view, "
                        f"so the scene shows {used}",
                    )
                )
            shown = len(self._visibility(scene))
            if shown > MAX_LAYERS:
                out.append(
                    loss(
                        scene.node,
                        "webmap",
                        "layer_cap",
                        f"web map {scene.item_id}: the visibility of {shown - MAX_LAYERS} "
                        f"layers past the {MAX_LAYERS} a scene holds is left out",
                    )
                )
            missing = sorted(set(scene.layers) - set(migrated.layer_ids))
            if missing:
                out.append(
                    loss(
                        scene.node,
                        "webmap",
                        "layer_not_in_map",
                        f"web map {scene.item_id}: the visibility of layers "
                        f"{', '.join(missing[:10])} has no GeoLens map layer to apply to",
                    )
                )
        return out

    def _unmigrated(self, scene: Scene, migrated: Any, map_id: str | None) -> str:
        what = f"web map {scene.item_id}"
        if map_id:
            why = (
                "GeoLens refused it as a scene (gone, or not readable by this account)"
            )
        elif migrated is None:
            why = (
                "has not migrated yet"
                if scene.item_id in self.ctx.inventory
                else "is not part of this migration"
            )
        elif migrated.status == FAILED:
            why = "failed to migrate"
        elif migrated.status == SKIPPED:
            why = "was skipped"
        else:
            why = "did not become a GeoLens map"
        return f"{what} {why}; the chapter links to the map instead of showing it"

    def _document(self, asset_for: Callable[[str], str | None]) -> dict[str, Any]:
        chapters = []
        for chapter in self.chapters:
            scene = self._scene(chapter)
            blocks = []
            for block in chapter.blocks:
                rendered = self._block(block, scene, asset_for)
                if rendered is not None:
                    blocks.append(rendered)
            out: dict[str, Any] = {"id": chapter.id, "blocks": blocks}
            if chapter.title:
                out["title"] = chapter.title
            if scene is not None:
                out["scene"] = scene
            chapters.append(out)
        return {"version": 1, "chapters": chapters}

    def _block(
        self,
        block: Block,
        scene: dict[str, Any] | None,
        asset_for: Callable[[str], str | None],
    ) -> dict[str, Any] | None:
        base = {"id": block.id, "type": block.kind, "v": 1}
        if block.kind == "markdown":
            return {**base, "config": {"text": block.text}}
        if block.kind == "separator":
            return {**base, "config": {"style": "line"}}
        if block.kind == "map":
            if scene is not None:
                text = f"*{escape_markdown(block.text)}*" if block.text else ""
            else:
                caption = escape_markdown(block.text or "Map")
                text = f"[Map: {caption}]({self.link(block.item_id)})"
            return (
                {**base, "type": "markdown", "config": {"text": text}} if text else None
            )
        sha = self.block_images.get(block.id)
        asset = asset_for(sha) if sha else None
        if asset is None:
            return None
        config: dict[str, Any] = (
            {"alt": block.alt} if block.alt else {"decorative": True}
        )
        if block.caption:
            config["caption"] = block.caption
        return {**base, "asset_id": asset, "config": config}

    def _source_digest(self) -> str:
        """The document with each image named by its content and every scene
        map taken as readable, and what the conversion left out, which tells
        a rerun whether there is anything new to write or to report."""
        unreadable, self.unreadable = self.unreadable, set()
        document = self._document(lambda sha: f"sha256:{sha}")
        self.unreadable = unreadable
        self._fit(document, report=False)
        return _digest([document, self.losses])

    def _fit(self, document: dict[str, Any], *, report: bool = True) -> None:
        """Leave out the last chapters while the document is over the API's
        size limit."""
        chapters = document["chapters"]
        cut = 0
        while chapters and len(json.dumps(document).encode()) > MAX_DOCUMENT_BYTES:
            chapters.pop()
            cut += 1
        if cut and report:
            self.losses.append(
                loss(
                    "",
                    "story",
                    "size_cap",
                    f"the last {cut} chapters are left out, past the 2 MB a story "
                    "document holds",
                )
            )

    def _save(self, story_id: str, revision: int, planned: str) -> Outcome | None:
        from geolens.api.stories import (
            save_story_draft_endpoint_stories_story_id_draft_put as save_draft,
        )
        from geolens.models.story_draft_update import StoryDraftUpdate

        assets = self.record["assets"]
        for attempt in (1, 2):
            document = self._document(assets.get)
            self._fit(document, report=attempt == 1)
            missing = {
                "images": sorted(
                    {sha for sha in self.block_images.values() if sha not in assets}
                ),
                "maps": sorted(self.unreadable),
            }
            self.record["saving"] = {
                "revision": revision,
                "shape": shape(document),
                "digest": planned,
                "missing": missing,
            }
            # Owed until written: a rerun that adopts a save whose answer was
            # lost writes the story again, and its report with it.
            self.record["loss_report_owed"] = True
            self.save()
            try:
                saved = self.ctx.geolens.call(
                    save_draft.sync_detailed,
                    story_id=UUID(story_id),
                    body=StoryDraftUpdate.from_dict(
                        {"revision": revision, "document": document}
                    ),
                )
            except GeoLensError as exc:
                if exc.status >= 500:
                    # The save may have landed; a rerun tells from the draft.
                    raise
                self.record.pop("saving", None)
                self.save()
                code = _code(exc)
                if exc.status == 409 and code == "stale_revision":
                    return Outcome(
                        self._notes(story_id)[1:],
                        problem=(
                            f"{NOTE} {story_id} was changed in GeoLens while the run "
                            "wrote it; it was left as it is"
                        ),
                    )
                if exc.status == 409:
                    return Outcome(
                        problem=f"saving {NOTE} {story_id} failed, {exc}", retry=True
                    )
                if code == "story_maps_not_found" and attempt == 1:
                    maps = exc.detail.get("map_ids") or []
                    self.unreadable.update(str(m) for m in maps)
                    continue
                if code == "story_assets_not_found":
                    self.record["assets"] = {}
                    self.save()
                    return Outcome(
                        problem=(
                            f"{NOTE} {story_id} no longer holds images an earlier run "
                            "uploaded; a rerun uploads them again"
                        ),
                        retry=True,
                    )
                return Outcome(problem=f"saving {NOTE} {story_id} failed, {exc}")
            self.record.pop("saving", None)
            self.record.update(digest=planned, missing=missing)
            self._record(saved)
            return None
        return None

    # Reporting

    def _write_loss(self, story_id: str) -> str | None:
        """Write the loss report; the error when it can't be written."""
        losses = [*self.losses, *self._scene_losses()]
        summary: dict[str, int] = {}
        for entry in losses:
            summary[entry["type"]] = summary.get(entry["type"], 0) + 1
        report = {
            "story_id": story_id,
            "notes": list(LOSS_NOTES),
            "summary": dict(sorted(summary.items())),
            "items": losses,
        }
        if self.ctx.export_dir is None:
            return None
        path = Path(LOSS_DIRNAME) / f"{self.item['id']}.json"
        text = json.dumps(
            redact_json(report, self.ctx.redact), indent=2, sort_keys=True
        )
        try:
            folder = self.ctx.export_dir.parent / LOSS_DIRNAME
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            _report.write_private(folder / path.name, text + "\n")
        except OSError as exc:
            # The report stays owed, so a rerun writes the story again and
            # its loss report with it.
            return (
                "writing the story loss report failed: "
                f"{exc.strerror or type(exc).__name__}"
            )
        self.entry.loss_report_path = path.as_posix()
        self.record["losses"] = len(losses)
        self.record.pop("loss_report_owed", None)
        self.save()
        return None

    def _notes(self, story_id: str) -> list[str]:
        url = f"{_web_app(self.ctx)}/stories/{story_id}/edit"
        visibility = self.item["target"]["visibility"]
        notes = [
            f"{NOTE} {story_id} holds the published StoryMap as a private draft: "
            f"review and publish it at {url}; the plan's visibility for it is "
            f"{visibility}"
        ]
        lost = self.record.get("losses")
        if lost and self.entry.loss_report_path:
            notes.append(
                f"{NOTE} {story_id}: {lost} part(s) of the StoryMap were not carried "
                f"over; see {self.entry.loss_report_path}"
            )
        return notes
