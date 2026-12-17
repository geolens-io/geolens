# SPDX-License-Identifier: Apache-2.0
"""Render an ArcGIS story into Markdown for the export bundle.

Hand-maintained. Reads the ``/data`` of an ArcGIS StoryMaps item (a ``nodes``
tree) or a classic Story Map (``values.story``) and writes the readable
``story.md``: title, headings, paragraphs with bold and links, images as
relative links into ``resources/``, each map as a link, embeds as their URL.
A node type with no rendering becomes an HTML comment naming it.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Callable, Collection, Mapping
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote

# Resolves an ArcGIS web map item id to the URL a reader should open: the
# GeoLens map made from it, or else the ArcGIS item.
MapLink = Callable[[str], str]

_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
# Nodes that only group their children.
_CONTAINERS = frozenset(
    {
        "story",
        "immersive",
        "immersive-slide",
        "immersive-narrative-panel",
        "credits",
        "carousel",
    }
)
# A tour-map is read through the tour that owns it.
_SILENT = frozenset({"navigation", "story-theme", "tour-map"})
_MAX_DEPTH = 32
_BREAK = "\x00"
_HARD_BREAK = "\\\n"
_SPACES = " \t\n\r\f\v\xa0" + _BREAK
# A zero-width space as a character reference: CommonMark counts it as
# punctuation beside an emphasis marker, and the reader shows nothing.
_JOINER = "&#8203;"
_ESCAPED = re.compile(r"[\\`*_\[\]<]|&(?=#?\w+;)")
# Text at the start of a line that CommonMark would read as a block.
_BLOCK_START = re.compile(r"(^|\x00)([-+#>~]|\d+(?=[.)]))")
_STYLES = {"strong": "**", "b": "**", "em": "*", "i": "*"}
# (Markdown-escaped text, bold, italic, link)
_Piece = tuple[str, bool, bool, "str | None"]


class _Inline(HTMLParser):
    """Inline HTML of a text node as styled pieces of text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.pieces: list[_Piece] = []
        self._styles: list[str] = []
        self._links: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _STYLES:
            self._styles.append(_STYLES[tag])
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            # The reader keeps only these; any other link is shown as its text.
            safe = href.lower().startswith(("http://", "https://", "mailto:"))
            self._links.append(href if safe else None)
        elif tag == "br":
            self._add(_BREAK)

    def handle_endtag(self, tag: str) -> None:
        if tag in _STYLES and _STYLES[tag] in self._styles:
            self._styles.remove(_STYLES[tag])
        elif tag == "a" and self._links:
            self._links.pop()

    def handle_data(self, data: str) -> None:
        self._add(escape_markdown(data))

    def _add(self, text: str) -> None:
        href = self._links[-1] if self._links else None
        self.pieces.append((text, "**" in self._styles, "*" in self._styles, href))


def _merge(pieces: list[_Piece]) -> list[_Piece]:
    out: list[_Piece] = []
    for piece in pieces:
        if out and out[-1][1:] == piece[1:]:
            out[-1] = (out[-1][0] + piece[0], *piece[1:])
        elif piece[0]:
            out.append(piece)
    return out


def _runs(pieces: list[_Piece]) -> list[_Piece]:
    """Pieces of one style merged, with whitespace at the edges of a bold or
    italic run left unstyled, so a run of only whitespace has no markers."""
    split: list[_Piece] = []
    for text, bold, italic, href in _merge(pieces):
        core = text.strip(_SPACES)
        lead = text[: len(text) - len(text.lstrip(_SPACES))]
        split += [
            (lead, False, False, href),
            (core, bold, italic, href),
            (text[len(lead) + len(core) :], False, False, href),
        ]
    return _merge(split)


def _punctuation(char: str) -> bool:
    return bool(char) and unicodedata.category(char)[0] in "PS"


def _markers(closes: str, opens: str, before: str, after: str) -> str:
    """The markers between two characters, with ``_JOINER`` beside them where
    CommonMark's flanking rules wouldn't let them close or open. The text's
    ends count as whitespace (``"" in _SPACES``)."""
    if closes and opens:
        # One run of asterisks that both closes and opens reads ambiguously.
        return closes + _JOINER + opens
    if closes:
        ok = not _punctuation(before) or after in _SPACES or _punctuation(after)
        return closes if ok else closes + _JOINER
    if opens:
        ok = not _punctuation(after) or before in _SPACES or _punctuation(before)
        return opens if ok else _JOINER + opens
    return ""


def escape_markdown(text: str) -> str:
    """*text* with the characters Markdown would read as markup escaped."""
    return _ESCAPED.sub(lambda m: "\\" + m[0], text)


def _write(pieces: list[_Piece]) -> str:
    """*pieces* as Markdown in one pass, opening and closing a link, bold and
    italic where the style changes."""
    out: list[str] = []
    stack: list[str] = []

    def last() -> str:
        return out[-1][-1:] if out else ""

    def put(text: str) -> None:
        if text:
            out.append(text)

    for text, bold, italic, href in [*_runs(pieces), ("", False, False, None)]:
        link = f"]({_link_target(href)})" if href else None
        want = [m for m in (link, "**" if bold else "", "*" if italic else "") if m]
        keep = 0
        while keep < len(stack) and stack[keep] in want:
            keep += 1
        closes = opens = ""
        while len(stack) > keep:
            if (entry := stack.pop()).startswith("]("):
                put(_markers(closes, "", last(), "]") + entry)
                closes = ""
            else:
                closes += entry
        for entry in (e for e in want if e not in stack):
            stack.append(entry)
            if entry != link:
                opens += entry
                continue
            put(_markers(closes, opens, last(), "["))
            closes = opens = ""
            # "![" would start an image.
            if last() == "!":
                out[-1] = out[-1][:-1] + "\\!"
            put("[")
        put(_markers(closes, opens, last(), text[:1]) + text)
    return "".join(out)


def _link_target(url: str) -> str:
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def inline_markdown(value: Any) -> str:
    """The inline HTML in *value* as Markdown text; tags it doesn't know are
    dropped and their text kept, and Markdown characters in the text stay
    literal."""
    if not isinstance(value, str):
        return ""
    parser = _Inline()
    parser.feed(value)
    parser.close()
    text = re.sub(r"[ \t\xa0]+", " ", _write(parser.pieces))
    text = re.sub(r" ?\x00 ?", _BREAK, text).strip(_SPACES)
    # "1." is escaped after its number, the rest before their character.
    text = _BLOCK_START.sub(
        lambda m: m[1] + (m[2] + "\\" if m[2][0].isdigit() else "\\" + m[2]),
        text,
    )
    return text.replace(_BREAK, _HARD_BREAK)


def text_block(data: Mapping[str, Any]) -> str:
    """A text node's data as one Markdown block; empty when it holds no text.
    A subtype that isn't a string reads as plain text."""
    kind = data.get("type") if isinstance(data.get("type"), str) else None
    text = inline_markdown(data.get("text"))
    if not text:
        return ""
    if kind in _HEADINGS:
        # A heading is one line, so a break in it becomes a space.
        return f"{'#' * _HEADINGS[kind]} {text.replace(_HARD_BREAK, ' ')}"
    if kind == "quote":
        return "\n".join(f"> {line}" for line in text.splitlines())
    if kind in ("bullet-list", "numbered-list"):
        lines = [inline_markdown(i) for i in re.split(r"(?i)</?li>", str(data["text"]))]
        lines = [line for line in lines if line]
        numbered = kind == "numbered-list"
        return "\n".join(
            f"{n}. {line}" if numbered else f"- {line}"
            for n, line in enumerate(lines, 1)
        )
    return text


class _Story:
    def __init__(
        self,
        data: Mapping[str, Any],
        map_link: MapLink,
        resource_dir: str,
        available: Collection[str] | None,
    ) -> None:
        self.nodes: Mapping[str, Any] = data.get("nodes") or {}
        self.resources: Mapping[str, Any] = data.get("resources") or {}
        self.map_link = map_link
        self.resource_dir = resource_dir
        self.available = available
        self.blocks: list[str] = []
        self.seen: set[str] = set()

    def walk(self, node_id: str, depth: int = 0) -> None:
        node = self.nodes.get(node_id)
        if not isinstance(node, Mapping) or depth > _MAX_DEPTH or node_id in self.seen:
            return
        self.seen.add(node_id)
        kind = str(node.get("type"))
        data = node.get("data") if isinstance(node.get("data"), Mapping) else {}
        if kind == "storycover":
            self._cover(data)
        elif kind in _CONTAINERS:
            pass
        elif kind in _SILENT:
            return
        elif kind == "text":
            self._add(text_block(data))
        elif kind == "image":
            self._image(data)
        elif kind == "webmap":
            self._map(data)
        elif kind in ("embed", "video"):
            url = data.get("url") or data.get("embedSrc")
            title = inline_markdown(data.get("title")) or str(url)
            self._add(f"[{title}]({_link_target(str(url))})" if url else "")
        elif kind == "separator":
            self._add("---")
        elif kind == "attribution":
            self._add(inline_markdown(data.get("attribution") or data.get("content")))
        elif kind == "tour":
            self._tour(data, depth)
        else:
            # Read the nodes an unknown node refers to, so its text and images
            # are never dropped; only a node with nothing in it is a comment.
            found = self._referenced(data)
            for ref in found:
                self.walk(ref, depth + 1)
            if not found and not node.get("children"):
                self._add(f"<!-- unsupported node type: {html.escape(kind)} -->")
        for child in node.get("children") or []:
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

    def _tour(self, data: Mapping[str, Any], depth: int) -> None:
        """A guided tour: each place's title, where it is, its media, then its
        text. The tour node has no children; the places hold the content."""
        tour_map = self.nodes.get(str(data.get("map")))
        shapes = {}
        if isinstance(tour_map, Mapping) and isinstance(tour_map.get("data"), Mapping):
            shapes = tour_map["data"].get("geometries")
            if not isinstance(shapes, Mapping):
                shapes = {}
        for place in data.get("places") or []:
            if not isinstance(place, Mapping):
                continue
            self.walk(str(place.get("title")), depth + 1)
            self._location(shapes.get(str(place.get("featureId"))))
            self.walk(str(place.get("media")), depth + 1)
            for content in place.get("contents") or []:
                self.walk(str(content), depth + 1)

    def _location(self, shape: Any) -> None:
        nodes = shape.get("nodes") if isinstance(shape, Mapping) else None
        point = nodes[0] if isinstance(nodes, list) and nodes else None
        if isinstance(point, Mapping):
            lat, long = point.get("lat"), point.get("long")
            if isinstance(lat, int | float) and isinstance(long, int | float):
                self._add(f"*Location: {lat:.5f}, {long:.5f}*")

    def _add(self, block: str) -> None:
        if block:
            self.blocks.append(block)

    def _cover(self, data: Mapping[str, Any]) -> None:
        self._add(f"# {inline_markdown(data.get('title'))}")
        self._add(inline_markdown(data.get("byline")))
        self._add(inline_markdown(data.get("summary")))

    def _image(self, data: Mapping[str, Any]) -> None:
        resource = self.resources.get(str(data.get("image")))
        info = resource.get("data") if isinstance(resource, Mapping) else None
        name = info.get("resourceId") if isinstance(info, Mapping) else None
        if not isinstance(name, str):
            self._add("<!-- image without a stored file -->")
            return
        if self.available is not None and name not in self.available:
            self._add("<!-- image not saved in the export -->")
            return
        caption = inline_markdown(data.get("caption") or data.get("attribution"))
        self._add(f"![{caption}]({self.resource_dir}{quote(name, safe='/')})")

    def _map(self, data: Mapping[str, Any]) -> None:
        resource = self.resources.get(str(data.get("map")))
        info = resource.get("data") if isinstance(resource, Mapping) else None
        item_id = info.get("itemId") if isinstance(info, Mapping) else None
        if not isinstance(item_id, str):
            self._add("<!-- map without an item -->")
            return
        caption = inline_markdown(data.get("caption")) or "Map"
        self._add(f"[Map: {caption}]({_link_target(self.map_link(item_id))})")


def render_storymap(
    data: Mapping[str, Any],
    *,
    title: str,
    map_link: MapLink,
    resource_dir: str = "resources/",
    available: Collection[str] | None = None,
) -> str:
    """``story.md`` for an ArcGIS StoryMaps ``/data`` document.

    The item *title* heads the page when the story has no cover node. With
    *available* (the resource names that were saved), an image whose file is
    not among them is left as a comment instead of a dead link.
    """
    story = _Story(data, map_link, resource_dir, available)
    story.walk(str(data.get("root")))
    if not any(block.startswith("# ") for block in story.blocks):
        story.blocks.insert(0, f"# {title}")
    return "\n\n".join(story.blocks) + "\n"


_BLOCK_END = re.compile(r"(?i)</(?:p|div|h[1-6]|li|ul|ol|blockquote|section)\s*>")


def block_markdown(value: Any) -> str:
    """Block HTML as Markdown paragraphs: each closing block tag ends one."""
    if not isinstance(value, str):
        return ""
    parts = (inline_markdown(part) for part in _BLOCK_END.split(value))
    return "\n\n".join(part for part in parts if part)


def render_classic(
    data: Mapping[str, Any], *, title: str, map_link: MapLink
) -> str | None:
    """``story.md`` for a classic Story Map's ``/data`` (``values.story``);
    None when *data* holds no story."""
    values = data.get("values")
    story = values.get("story") if isinstance(values, Mapping) else None
    if not isinstance(story, Mapping):
        return None
    blocks = [f"# {inline_markdown(values.get('title')) or title}"]
    if values.get("subtitle"):
        blocks.append(inline_markdown(values.get("subtitle")))
    for entry in story.get("entries") or story.get("sections") or []:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("title"):
            blocks.append(f"## {inline_markdown(entry.get('title'))}")
        if entry.get("contents"):
            blocks.append(block_markdown(entry.get("contents")))
        media = entry.get("media") if isinstance(entry.get("media"), Mapping) else {}
        webmap = media.get("webmap")
        if isinstance(webmap, Mapping) and isinstance(webmap.get("id"), str):
            blocks.append(f"[Map]({_link_target(map_link(webmap['id']))})")
        image = media.get("image")
        if isinstance(image, Mapping) and isinstance(image.get("url"), str):
            blocks.append(f"![]({_link_target(image['url'])})")
    return "\n\n".join(b for b in blocks if b) + "\n"
