# SPDX-License-Identifier: Apache-2.0
"""Turn an ArcGIS StoryMap's published ``/data`` into GeoLens story chapters.

Hand-maintained and free of I/O. The result names each image by its item
resource and each map by its ArcGIS item; `arcgis_migrate_stories` turns them
into the story's uploaded images and scenes on the migrated GeoLens maps.

Chapters follow the story's reading order. A heading starts a chapter titled
with it, and a map node puts a scene on the current chapter, or starts a new
chapter when the current one already has a scene. Text becomes Markdown
blocks, images image blocks and separators separator blocks. Every other node
is named in the losses by its type, and the text and images inside it are
still converted.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .arcgis_item_metadata import html_to_text
from .arcgis_story_markdown import (
    _link_target,
    escape_markdown,
    inline_markdown,
    text_block,
)

# The stories API's limits (backend stories and widgets schemas).
MAX_CHAPTERS = 200
MAX_BLOCKS = 100
MAX_TEXT = 20_000
MAX_TITLE = 200
MAX_SUMMARY = 2000
MAX_ALT = 500
MAX_CAPTION = 500

# Chapter and block ids derive from the item and node ids, so a rerun
# rebuilds the same chapters and blocks.
_NAMESPACE = uuid.UUID("7b53f19c-c41a-4f85-bc7a-e1878981bdfd")
_MAX_DEPTH = 32
_HEADINGS = frozenset({"h1", "h2"})
# Nodes that only group their children; nothing about them is lost.
_CONTAINERS = frozenset(
    {"story", "credits", "immersive-slide", "immersive-narrative-panel"}
)
# Layouts GeoLens has no equivalent for; their content is kept in order.
_LAYOUTS = frozenset({"immersive", "carousel", "gallery", "swipe", "sidecar"})
# A tour-map is read through the tour that owns it.
_SILENT = frozenset({"navigation", "story-theme", "tour-map"})
# Web map view conversion, as the server's web map translator does it
# (backend arcgis_webmap/layout.py).
_SCALE_AT_ZOOM_ONE = 591657550.5
_WORLD_METERS = 40075016.685578496
_VIEWPORT_W, _VIEWPORT_H = 1280, 800
_TILE_PX = 512
_WEB_MERCATOR_WKIDS = {102100, 102113, 3857, 3785}


@dataclass
class Scene:
    """A map node's view: the ArcGIS web map it shows, its camera when the
    node or its resource gives a usable one, and the visibility it gives
    each operational layer."""

    item_id: str
    camera: dict[str, Any] | None
    layers: dict[str, bool]
    node: str = ""


@dataclass
class Block:
    """``markdown`` (*text*), ``image`` (*resource*, *alt*, *caption*),
    ``separator``, or ``map``: where a map node stood, with its caption in
    *text*, which becomes a link when its map didn't migrate."""

    id: str
    kind: str
    text: str = ""
    resource: str = ""
    alt: str | None = None
    caption: str | None = None
    item_id: str = ""
    # The ArcGIS node an image or map block came from.
    node: str = ""


@dataclass
class Chapter:
    id: str
    title: str | None = None
    scene: Scene | None = None
    blocks: list[Block] = field(default_factory=list)


@dataclass
class Conversion:
    chapters: list[Chapter]
    # {"node", "type", "kind", "detail"} for each thing left out or changed.
    losses: list[dict[str, str]]
    # The cover's summary, as plain text: the story's own summary shows it.
    summary: str | None = None


def loss(node: str, node_type: str, kind: str, detail: str) -> dict[str, str]:
    return {"node": node, "type": node_type, "kind": kind, "detail": detail}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _wkid(geometry: Mapping[str, Any]) -> Any:
    ref = geometry.get("spatialReference")
    return ref.get("latestWkid", ref.get("wkid")) if isinstance(ref, Mapping) else None


def _to_meters(x: float, y: float, wkid: Any) -> tuple[float, float] | None:
    if wkid in _WEB_MERCATOR_WKIDS:
        return x, y
    if wkid == 4326 and abs(y) < 85.05:
        return x / 360 * _WORLD_METERS, math.log(
            math.tan(math.pi / 4 + math.radians(y) / 2)
        ) * (_WORLD_METERS / (2 * math.pi))
    return None


def _to_degrees(x: float, y: float) -> tuple[float, float] | None:
    if abs(y) > _WORLD_METERS:
        # No place on the map, and a large enough y overflows math.exp.
        return None
    lng = x / _WORLD_METERS * 360
    lat = math.degrees(
        2 * math.atan(math.exp(y / (_WORLD_METERS / (2 * math.pi)))) - math.pi / 2
    )
    if not (-180 <= lng <= 180 and -90 <= lat <= 90):
        return None
    return round(lng, 6), round(lat, 6)


def _extent_view(extent: Any) -> tuple[float, float, float] | None:
    """Center and zoom fitting *extent* in a 1280 x 800 viewport."""
    if not isinstance(extent, Mapping):
        return None
    raw = [_num(extent.get(k)) for k in ("xmin", "ymin", "xmax", "ymax")]
    if any(v is None or abs(v) > 1e9 for v in raw):
        return None
    wkid = _wkid(extent)
    low = _to_meters(raw[0], raw[1], wkid)  # type: ignore[arg-type]
    high = _to_meters(raw[2], raw[3], wkid)  # type: ignore[arg-type]
    if low is None or high is None:
        return None
    dx, dy = abs(high[0] - low[0]), abs(high[1] - low[1])
    fits = [
        math.log2(size / _TILE_PX * _WORLD_METERS / span)
        for size, span in ((_VIEWPORT_W, dx), (_VIEWPORT_H, dy))
        if span > 0
    ]
    zoom = round(min(24.0, max(0.0, min(fits))), 1) if fits else 14.0
    center = _to_degrees((low[0] + high[0]) / 2, (low[1] + high[1]) / 2)
    return None if center is None else (*center, zoom)


def _point_view(point: Any, scale: Any, zoom: Any) -> tuple[float, float, float] | None:
    """Center and zoom from a point and a map scale, or else an ArcGIS zoom
    level (one more than MapLibre's at the same scale)."""
    if not isinstance(point, Mapping):
        return None
    x, y = _num(point.get("x")), _num(point.get("y"))
    meters = _to_meters(x, y, _wkid(point)) if x is not None and y is not None else None
    if meters is None:
        return None
    center = _to_degrees(*meters)
    by_scale = _num(scale)
    level = _num(zoom)
    if by_scale is not None and by_scale > 0:
        value = math.log2(_SCALE_AT_ZOOM_ONE / by_scale) - 1
    elif level is not None:
        value = level - 1
    else:
        return None
    return None if center is None else (*center, round(min(24.0, max(0.0, value)), 1))


def _bearing(viewpoint: Mapping[str, Any]) -> float:
    rotation = _num(viewpoint.get("rotation"))
    if not rotation:
        return 0.0
    # ArcGIS rotates due north clockwise from the top; a MapLibre bearing is
    # the compass direction at the top, so the two have opposite signs.
    bearing = (-rotation) % 360
    return round(bearing - 360 if bearing > 180 else bearing, 2)


def camera(source: Any) -> dict[str, Any] | None:
    """The camera a map node or its web map resource gives: its viewpoint,
    else its extent, else its center with a scale or zoom level."""
    if not isinstance(source, Mapping):
        return None
    viewpoint = source.get("viewpoint")
    viewpoint = viewpoint if isinstance(viewpoint, Mapping) else {}
    target = viewpoint.get("targetGeometry")
    found = (
        _extent_view(target)
        or _point_view(target, viewpoint.get("scale"), None)
        or _extent_view(source.get("extent"))
        or _point_view(source.get("center"), source.get("scale"), source.get("zoom"))
    )
    if found is None:
        return None
    lng, lat, zoom = found
    return {"center": [lng, lat], "zoom": zoom, "bearing": _bearing(viewpoint)}


def _layers(source: Any) -> dict[str, bool]:
    entries = source.get("mapLayers") if isinstance(source, Mapping) else None
    return {
        entry["id"]: entry["visible"]
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, Mapping)
        and isinstance(entry.get("id"), str)
        and isinstance(entry.get("visible"), bool)
    }


def _plain(value: Any) -> str:
    """Text without markup on one line; empty for anything but a string."""
    return " ".join(html_to_text(value).split()) if isinstance(value, str) else ""


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


class _Converter:
    def __init__(
        self, data: Mapping[str, Any], item_id: str, title: str | None
    ) -> None:
        nodes, resources = data.get("nodes"), data.get("resources")
        self.nodes: Mapping[str, Any] = nodes if isinstance(nodes, Mapping) else {}
        self.resources: Mapping[str, Any] = (
            resources if isinstance(resources, Mapping) else {}
        )
        self.item_id = item_id
        self.title = title
        self.chapters = [Chapter(id=self._id("chapter", ""))]
        self.losses: list[dict[str, str]] = []
        self.seen: set[str] = set()
        self.summary: str | None = None
        # The chapter the cover titled, while nothing but that title is in it.
        self.cover: Chapter | None = None

    def _id(self, kind: str, node: str, n: int = 0) -> str:
        return str(uuid.uuid5(_NAMESPACE, f"{self.item_id}/{kind}/{node}/{n}"))

    @property
    def chapter(self) -> Chapter:
        return self.chapters[-1]

    def _lose(self, node: str, node_type: str, kind: str, detail: str) -> None:
        self.losses.append(loss(node, node_type, kind, detail))

    def walk(self, node_id: str, depth: int = 0) -> None:
        node = self.nodes.get(node_id)
        if not isinstance(node, Mapping) or node_id in self.seen:
            return
        self.seen.add(node_id)
        if depth > _MAX_DEPTH:
            kind = str(node.get("type"))
            detail = f"nested more than {_MAX_DEPTH} levels deep; left out"
            self._lose(node_id, kind, "too_deep", detail)
            return
        kind = str(node.get("type"))
        raw = node.get("data")
        data: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        if kind in _SILENT:
            return
        if kind == "storycover":
            self._cover(node_id, data)
        elif kind == "text":
            self._text_node(node_id, data)
        elif kind == "image":
            self._image(node_id, data)
        elif kind == "webmap":
            self._map(node_id, data)
        elif kind == "separator":
            self.chapter.blocks.append(Block(self._id("block", node_id), "separator"))
        elif kind == "attribution":
            text = inline_markdown(data.get("attribution") or data.get("content"))
            self._markdown(node_id, text)
        elif kind in ("embed", "video"):
            self._embed(node_id, kind, data)
        elif kind not in _CONTAINERS:
            if kind in _LAYOUTS:
                subtype = data.get("subtype") or data.get("type")
                shown = f"{kind} ({subtype})" if isinstance(subtype, str) else kind
                detail = f"{shown} layout; its content follows in reading order"
                self._lose(node_id, kind, "layout", detail)
            else:
                detail = "no equivalent; any text and images in it are kept"
                self._lose(node_id, kind, "unsupported", detail)
            for ref in self._referenced(data):
                self.walk(ref, depth + 1)
        children = node.get("children")
        for child in children if isinstance(children, list) else []:
            self.walk(str(child), depth + 1)

    def _referenced(self, value: Any, depth: int = 0) -> list[str]:
        """Node ids named in *value*, in order."""
        if depth > _MAX_DEPTH:
            return []
        if isinstance(value, str):
            return [value] if value in self.nodes else []
        if isinstance(value, Mapping):
            value = list(value.values())
        if isinstance(value, list):
            return [r for v in value for r in self._referenced(v, depth + 1)]
        return []

    def _new_chapter(self, node_id: str) -> Chapter:
        chapter = Chapter(id=self._id("chapter", node_id))
        self.chapters.append(chapter)
        return chapter

    def _title(self, node_id: str, node_type: str, value: Any) -> str | None:
        text = _plain(value)
        if len(text) > MAX_TITLE:
            self._lose(
                node_id, node_type, "text_cut", f"title cut to {MAX_TITLE} characters"
            )
        return _cut(text, MAX_TITLE) or None

    def _cover(self, node_id: str, data: Mapping[str, Any]) -> None:
        """The cover's title and byline; its summary becomes the story's
        summary, which the reader shows under the story's title."""
        title = self._title(node_id, "storycover", data.get("title"))
        if title and self.chapter.title is None:
            self.chapter.title = title
            self.cover = self.chapter
        raw = data.get("summary")
        summary = html_to_text(raw) if isinstance(raw, str) else ""
        if summary and not self.summary:
            if len(summary) > MAX_SUMMARY:
                detail = f"summary cut to the {MAX_SUMMARY} characters a story's holds"
                self._lose(node_id, "storycover", "text_cut", detail)
            self.summary = summary[:MAX_SUMMARY]
        self._markdown(node_id, inline_markdown(data.get("byline")))

    def _text_node(self, node_id: str, data: Mapping[str, Any]) -> None:
        if not isinstance(data.get("type"), str) or data["type"] not in _HEADINGS:
            self._markdown(node_id, text_block(data))
            return
        title = self._title(node_id, "text", data.get("text"))
        if not title:
            return
        current = self.chapter
        if current.title is None and current.scene is None and not current.blocks:
            current.title = title
        else:
            self._new_chapter(node_id).title = title

    def _markdown(self, node_id: str, text: str, n: int = 0) -> None:
        """Add *text* to the chapter's last Markdown block, or a new one when
        it would pass the block's limit."""
        text = text.strip()
        if not text:
            return
        blocks = self.chapter.blocks
        for piece in self._pieces(node_id, text):
            last = blocks[-1] if blocks else None
            if (
                last is not None
                and last.kind == "markdown"
                and (len(last.text) + 2 + len(piece) <= MAX_TEXT)
            ):
                last.text += "\n\n" + piece
            else:
                n += 1
                blocks.append(Block(self._id("block", node_id, n), "markdown", piece))

    def _pieces(self, node_id: str, text: str) -> list[str]:
        if len(text) <= MAX_TEXT:
            return [text]
        pieces: list[str] = []
        for paragraph in text.split("\n\n"):
            if len(paragraph) > MAX_TEXT:
                self._lose(
                    node_id,
                    "text",
                    "text_cut",
                    f"a paragraph cut to {MAX_TEXT} characters",
                )
                paragraph = _cut(paragraph, MAX_TEXT)
            if pieces and len(pieces[-1]) + 2 + len(paragraph) <= MAX_TEXT:
                pieces[-1] += "\n\n" + paragraph
            else:
                pieces.append(paragraph)
        return pieces

    def _image(self, node_id: str, data: Mapping[str, Any]) -> None:
        resource = self.resources.get(str(data.get("image")))
        info = resource.get("data") if isinstance(resource, Mapping) else None
        info = info if isinstance(info, Mapping) else {}
        name = info.get("resourceId")
        caption = _plain(data.get("caption"))
        credit = _plain(data.get("attribution"))
        caption = f"{caption} ({credit})" if caption and credit else caption or credit
        if not isinstance(name, str) or not name:
            src = info.get("src") or info.get("url")
            if isinstance(src, str) and src.lower().startswith(("http://", "https://")):
                self._lose(
                    node_id,
                    "image",
                    "image_external",
                    f"hosted at {src}; linked instead",
                )
                self._markdown(
                    node_id,
                    f"[{escape_markdown(caption) or 'Image'}]({_link_target(src)})",
                )
            else:
                self._lose(
                    node_id, "image", "image_missing", "the image has no stored file"
                )
            return
        alt = _plain(data.get("alt")) or caption
        if not alt:
            self._lose(
                node_id,
                "image",
                "image_alt",
                f"{name}: no alt text, so it is marked decorative",
            )
        if len(caption) > MAX_CAPTION:
            self._lose(
                node_id,
                "image",
                "text_cut",
                f"{name}: caption cut to {MAX_CAPTION} characters",
            )
        self.chapter.blocks.append(
            Block(
                self._id("block", node_id),
                "image",
                resource=name,
                alt=_cut(alt, MAX_ALT) or None,
                caption=_cut(caption, MAX_CAPTION) or None,
                node=node_id,
            )
        )

    def _map(self, node_id: str, data: Mapping[str, Any]) -> None:
        resource = self.resources.get(str(data.get("map")))
        info = resource.get("data") if isinstance(resource, Mapping) else None
        info = info if isinstance(info, Mapping) else {}
        item_id = info.get("itemId")
        if not isinstance(item_id, str) or not item_id:
            self._lose(
                node_id, "webmap", "map_missing", "the map node names no web map"
            )
            return
        state = info.get("initialState")
        scene = Scene(
            item_id=item_id,
            camera=camera(data) or camera(info) or camera(state),
            layers=_layers(data) or _layers(info) or _layers(state),
            node=node_id,
        )
        chapter = self.chapter
        if chapter.scene is not None:
            chapter = self._new_chapter(node_id)
        chapter.scene = scene
        caption = _plain(data.get("caption"))
        chapter.blocks.append(
            Block(
                self._id("block", node_id),
                "map",
                text=caption,
                item_id=item_id,
                node=node_id,
            )
        )

    def _embed(self, node_id: str, kind: str, data: Mapping[str, Any]) -> None:
        url = data.get("url") or data.get("embedSrc")
        title = _plain(data.get("title"))
        shown = url if isinstance(url, str) else "no address"
        linked = isinstance(url, str) and url.lower().startswith(
            ("http://", "https://")
        )
        kept = "a link was kept" if linked else "left out"
        self._lose(node_id, kind, kind, f"{title or kind}: {shown}; {kept}")
        if linked:
            target = url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
            self._markdown(node_id, f"[{escape_markdown(title or url)}]({target})")

    def fit(self) -> None:
        """Keep within the API's chapter and block counts, reporting the cut."""
        first = self.chapters[0]
        # A chapter holding only the cover's title repeats the story's own.
        if (
            len(self.chapters) > 1
            and not (first.scene or first.blocks)
            and (
                first.title is None
                or (first is self.cover and first.title == self.title)
            )
        ):
            self.chapters.pop(0)
        for chapter in self.chapters:
            if len(chapter.blocks) > MAX_BLOCKS:
                cut = len(chapter.blocks) - MAX_BLOCKS
                self._lose(
                    chapter.id,
                    "chapter",
                    "block_cap",
                    f"{chapter.title or 'a chapter'}: its last {cut} blocks are left "
                    f"out, past the {MAX_BLOCKS} a chapter holds",
                )
                del chapter.blocks[MAX_BLOCKS:]
        if len(self.chapters) > MAX_CHAPTERS:
            cut = len(self.chapters) - MAX_CHAPTERS
            self._lose(
                "",
                "story",
                "chapter_cap",
                f"the last {cut} chapters are left out, past the {MAX_CHAPTERS} a "
                "story holds",
            )
            del self.chapters[MAX_CHAPTERS:]


def convert_storymap(
    data: Mapping[str, Any], item_id: str, title: str | None = None
) -> Conversion:
    """The chapters of an ArcGIS StoryMaps ``/data`` document and what the
    conversion left out; a cover that only repeats the story's *title* and
    summary adds no chapter."""
    converter = _Converter(data, item_id, title)
    converter.walk(str(data.get("root")))
    converter.fit()
    return Conversion(converter.chapters, converter.losses, converter.summary or None)
