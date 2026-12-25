"""Which of a map's styling a manifest republish replaces, and its notes block.

A builder edit to styling a publish would write, made after the last publish
that wrote it, makes ``replace_if_unedited`` keep that styling; other edits
don't. The layers' styling, the view, the basemap choice and the bookmarks
are judged apart.
"""

from __future__ import annotations

import hashlib
import unicodedata
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any

import structlog
from fastapi import HTTPException
from sqlalchemy import and_, exists, func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.core.text import normalize_nfc
from app.modules.catalog.maps.manifest_messages import (
    PART_KEPT,
    STYLING_KEPT,
    VIEW_CLAMPED,
    message,
)
from app.modules.catalog.maps.models import MapEditHistoryEvent, MapLayer
from app.modules.catalog.maps.service import store_map_image
from app.modules.catalog.maps.service_history import readable_map_history
from app.modules.catalog.maps.service_update import CAMERA_FIELDS
from app.modules.catalog.maps.style_import import BUILDER_MAX_ZOOM, BUILDER_MIN_ZOOM
from app.modules.catalog.maps.style_sanitizers import clamp_number

log = structlog.get_logger()

PUBLISH_ACTION = "manifest.publish"
# The builder's history actions that edit styling a publish writes: the
# layers' paint, layout, style, labels, popup, filter, opacity, visible flag
# and name, and the map's view and basemap choice (``basemap_style``), which
# ``map.config_update`` records in ``view_changed``. One aimed at a single
# layer counts only while that layer is one the manifest publishes.
STYLING_EDIT_ACTIONS = frozenset(
    {
        "layer.replace",
        "layer.style_update",
        "layer.label_update",
        "layer.popup_update",
        "layer.symbol_update",
        "layer.filter_update",
        "layer.opacity_update",
        "layer.visibility_update",
        "layer.rename",
        "map.import_style",
        "map.config_update",
    }
)
# Every other history action. A publish never writes what these change, such
# as the basemap's appearance (``basemap_config``) or terrain, or writes it on
# every publish whatever the styling decision.
OTHER_HISTORY_ACTIONS = frozenset(
    {
        "layer.add",
        "layer.remove",
        "layer.bulk_remove",
        "layer.reorder",
        "layer.column_rename",
        "map.create",
        "map.rename",
        "map.visibility_update",
        "map.basemap_update",
        "map.terrain_update",
        "map.import_arcgis_webmap",
        PUBLISH_ACTION,
    }
)

NOTES_SEPARATOR = "---"
NOTES_LIMIT = 50_000


# The parts of a map's styling outside its layers.
_MAP_PARTS = ("view", "basemap", "bookmarks")


@dataclass(frozen=True)
class StylingEdit:
    """The newest history event that made a publish keep part of the map's
    styling."""

    summary: str
    actor: str | None
    at: datetime
    event: MapEditHistoryEvent = field(compare=False, repr=False)


@dataclass(frozen=True)
class StylingEdits:
    """The newest edit made since the last publish that wrote it, per part
    of the map's styling; None where there is none."""

    layers: StylingEdit | None = None
    view: StylingEdit | None = None
    basemap: StylingEdit | None = None
    bookmarks: StylingEdit | None = None

    def edited_parts(self) -> dict[str, StylingEdit]:
        """The edited parts besides the layers' styling, by part name."""
        return {
            part: edit
            for part in _MAP_PARTS
            if (edit := getattr(self, part)) is not None
        }


async def styling_edit_as_seen_by(edit: StylingEdit, session, user) -> StylingEdit:
    """``edit`` with its summary as ``user`` reads it in the map's history."""
    [seen] = await readable_map_history(session, edit.event.map_id, [edit.event], user)
    return replace(edit, summary=seen.summary)


async def styling_edits_since_publish(
    session: AsyncSession,
    map_id: uuid.UUID,
    *,
    view: bool,
    basemap: bool,
    bookmarks: bool = False,
) -> StylingEdits:
    """The newest edit of each part of the map's styling a publish would
    write, made after the last publish that wrote that part, or ever when
    none did.

    Layer styling counts after the last publish that applied styling, and
    an edit aimed at one layer only while that layer is still on the map
    with a manifest key: a publish never touches a layer added in GeoLens,
    and adds a removed keyed layer back as new. A settings save counts for
    the view only with ``view``, when the publish sends a view, and after the
    last publish that wrote the camera; for ``basemap_style`` only with
    ``basemap``, after the last publish that wrote it. A save that sent
    bookmarks counts only with ``bookmarks``, after the last publish that
    wrote them. A publish that didn't write a part leaves it as edited as it
    was.
    """
    event = MapEditHistoryEvent

    def last_publish(flag: str):
        """When the map's last publish with ``flag`` true was recorded.
        A publish recorded without the flag isn't one."""
        return func.coalesce(
            select(func.max(event.created_at))
            .where(
                event.map_id == map_id,
                event.action == PUBLISH_ACTION,
                event.details[flag].as_boolean(),
            )
            .scalar_subquery(),
            literal_column("'-infinity'::timestamptz"),
        )

    def moved(fields: Sequence[str]):
        # An event from before ``view_changed`` was recorded lists only the
        # fields sent, and counts when it sent any of them.
        return and_(
            event.action == "map.config_update",
            or_(
                and_(
                    event.details.has_key("view_changed"),
                    event.details["view_changed"].has_any(array(list(fields))),
                ),
                and_(
                    ~event.details.has_key("view_changed"),
                    event.details["changed_fields"].has_any(array(list(fields))),
                ),
            ),
        )

    async def newest(edit, baseline) -> StylingEdit | None:
        row = (
            await session.execute(
                select(event)
                .where(event.map_id == map_id, event.created_at > baseline, edit)
                .order_by(event.created_at.desc(), event.id.desc())
                .limit(1)
            )
        ).scalar()
        if row is None:
            return None
        return StylingEdit(row.summary, row.actor_username, row.created_at, row)

    published_layer = exists().where(
        MapLayer.map_id == map_id,
        MapLayer.id == event.target_id,
        MapLayer.manifest_key.is_not(None),
    )
    layers = and_(
        event.action.in_(sorted(STYLING_EDIT_ACTIONS - {"map.config_update"})),
        or_(event.target_type != "layer", published_layer),
        # A full save counts when it changed keyed styling. An event from
        # before it said so has no such key, and counts.
        or_(
            event.action != "layer.replace",
            ~event.details.has_key("keyed_styling_changed"),
            event.details["keyed_styling_changed"].as_boolean(),
        ),
    )
    # The builder sends bookmarks only when they were edited.
    sent_bookmarks = and_(
        event.action == "map.config_update",
        event.details["changed_fields"].has_key("bookmarks"),
    )
    return StylingEdits(
        layers=await newest(layers, last_publish("styling_applied")),
        view=(
            await newest(moved(CAMERA_FIELDS), last_publish("view_written"))
            if view
            else None
        ),
        basemap=(
            await newest(moved(("basemap_style",)), last_publish("basemap_written"))
            if basemap
            else None
        ),
        bookmarks=(
            await newest(sent_bookmarks, last_publish("bookmarks_written"))
            if bookmarks
            else None
        ),
    )


def styling_applies(mode: str, *, edited: bool) -> bool:
    """Whether a republish in ``mode`` replaces the layers' styling."""
    return mode == "replace" or (mode == "replace_if_unedited" and not edited)


def _latest(edit: StylingEdit | None) -> str:
    if edit is None:
        return ""
    by = f" by {edit.actor}" if edit.actor else ""
    return f" The latest edit: {edit.summary}{by}, {edit.at:%Y-%m-%d %H:%M} UTC."


def styling_kept_message(edit: StylingEdit | None) -> str:
    """The A070 text, with the latest edit when one is given. The caller
    passes it only when they could read it in the map's history."""
    return (
        "The map's styling was edited in GeoLens since the last publish "
        "that replaced it, so its styling was kept." + _latest(edit)
    )


def note_kept_order(
    entry: Any,
    layers: Sequence[Any],
    keys: Sequence[str | None],
    stored_keys: Collection[str | None],
    messages: list[dict],
) -> None:
    """Add to the A070 in ``messages`` that a map keeping its styling also
    keeps its layers' order, when ``layers``, as the map will have them, stand
    in another order than ``entry`` lists them. ``stored_keys`` are the keys
    of the layers it had."""
    by_place = sorted(
        zip(layers, keys, strict=True), key=lambda placed: placed[0].sort_order
    )
    listed_order = [layer.key for layer in entry.layers]
    planned_order = [key for _, key in by_place if key in listed_order]
    if planned_order == [key for key in listed_order if key in planned_order]:
        return
    adds = any(key not in stored_keys for key in listed_order)
    lower = ", so a new layer can be lower than you put it" if adds else ""
    for kept in messages:
        if kept["code"] == STYLING_KEPT:
            kept["message"] += f" The layers in the map also kept their places{lower}."


def part_kept_message(part: str, edit: StylingEdit | None) -> str:
    """The A075 text for one part of the map's styling kept while the
    layers' styling applies, with the latest edit when one is given, as for
    A070."""
    was, it = ("were", "them") if part == "bookmarks" else ("was", "it")
    return (
        f"The map's {part} {was} edited in GeoLens since the last publish that "
        f"replaced {it}, so the {part} saved in GeoLens {was} kept. The "
        "layers' styling was applied." + _latest(edit)
    )


async def styling_decision(
    session: AsyncSession,
    entry,
    map_id: uuid.UUID | None,
    user: Identity,
    *,
    may_read_history: bool,
    messages: list[dict],
) -> tuple[bool, frozenset[str]]:
    """Whether a publish of manifest map ``entry`` onto the map ``map_id``,
    None for a new map, applies the layers' styling, and which other parts of
    the map's styling it keeps as edited in GeoLens. Adds A070, or one A075
    per kept part, to ``messages``; each names the latest edit when
    ``may_read_history``.

    A publish that keeps the layers' styling keeps all of it.
    """
    if map_id is None:
        return True, frozenset()
    edits = StylingEdits()
    if entry.styling == "replace_if_unedited":
        edits = await styling_edits_since_publish(
            session,
            map_id,
            view=entry.view is not None,
            basemap=entry.basemap_style is not None,
            bookmarks=entry.bookmarks is not None,
        )

    async def as_seen(edit: StylingEdit | None) -> StylingEdit | None:
        # The history route's gate (edit_metadata on a map the caller owns
        # or administers) and its redaction.
        if may_read_history and edit is not None:
            return await styling_edit_as_seen_by(edit, session, user)
        return None

    if not styling_applies(entry.styling, edited=edits.layers is not None):
        if entry.styling == "replace_if_unedited":
            messages.append(
                message(
                    STYLING_KEPT,
                    "info",
                    styling_kept_message(await as_seen(edits.layers)),
                    fix="Publish again and choose to replace the map's styling, or "
                    "change the styling in GeoLens.",
                )
            )
        return False, frozenset()
    kept = edits.edited_parts()
    for part, edit in kept.items():
        messages.append(
            message(
                PART_KEPT,
                "info",
                part_kept_message(part, await as_seen(edit)),
                fix="Publish again and choose to replace the map's styling, or "
                f"change the {part} in GeoLens.",
                part=part,
            )
        )
    return True, frozenset(kept)


def planned_view(view, messages: list[dict]) -> dict[str, float]:
    """Return the view to save and report any zoom or pitch adjustment."""
    camera = {
        "center_lng": view.center[0],
        "center_lat": view.center[1],
        "bearing": view.bearing,
    }
    changes = []
    limits = []
    for name, value, minimum, maximum in (
        ("zoom", view.zoom, BUILDER_MIN_ZOOM, BUILDER_MAX_ZOOM),
        ("pitch", view.pitch, 0, 60),
    ):
        camera[name] = clamp_number(value, minimum, maximum)
        if camera[name] != value:
            changes.append(f"{name} {camera[name]} instead of {value}")
            limits.append(f"{name} between {minimum} and {maximum}")
    if changes:
        messages.append(
            message(
                VIEW_CLAMPED,
                "warning",
                f"The map uses {' and '.join(changes)}.",
                fix=f"Publish a view with {' and '.join(limits)}.",
            )
        )
    return camera


def _one_line(text: str) -> str:
    return "".join(
        " " if unicodedata.category(char) in {"Cc", "Zl", "Zp"} else char
        for char in text
    )


def publish_line(client, on: date) -> str:
    """The provenance line: the app, then the client and its version."""
    made_by = f"{client.id} {client.version}"
    source = f"{client.app} ({made_by})" if client.app else made_by
    return _one_line(f"Published from {source} on {on.isoformat()}")


def loss_lines(loss_report) -> list[str]:
    """One line per loss item; the schema holds each item to one line."""
    if loss_report is None:
        return []
    return [
        f"{item.path}: {item.kind}" + (f" ({item.detail})" if item.detail else "")
        for item in loss_report.items
    ]


@dataclass(frozen=True)
class ManagedNotes:
    """The notes a publish writes, the digest of its block, None when no
    block fit, and whether an earlier publish's block was taken out."""

    text: str
    digest: str | None
    replaced: bool = False


def _digest(block: str) -> str:
    return hashlib.sha256(block.encode()).hexdigest()


def _leading_block(existing: str) -> tuple[str, int] | None:
    """The notes' leading block, as the notes field stores it, and the index
    of the row after its divider; None when the notes don't open with one."""
    rows = existing.splitlines(keepends=True)
    for index, row in enumerate(rows):
        if row.rstrip("\r\n") == NOTES_SEPARATOR:
            block = "".join(rows[:index]).replace("\r\n", "\n").removesuffix("\n")
            return block, index + 1
    return None


async def written_notes_digests(
    session: AsyncSession, map_id: uuid.UUID, existing: str | None
) -> frozenset[str]:
    """The digest of the notes' leading block, when a publish of the map
    wrote that block; empty otherwise.

    Any publish of the map counts, not only the newest: the notes can hold an
    older publish's block, such as one the user put back.
    """
    leading = _leading_block(existing or "")
    if leading is None:
        return frozenset()
    digest = _digest(leading[0])
    event = MapEditHistoryEvent
    written = await session.scalar(
        select(
            exists().where(
                event.map_id == map_id,
                event.action == PUBLISH_ACTION,
                event.details["notes_digest"].astext == digest,
            )
        )
    )
    return frozenset({digest}) if written else frozenset()


def _users_notes(existing: str, written: Collection[str]) -> str:
    """``existing`` without its leading block when that block, unchanged, is
    one a publish of the map wrote, followed by its divider. Anything else is
    all the user's."""
    leading = _leading_block(existing)
    if leading is not None and _digest(leading[0]) in written:
        return "".join(existing.splitlines(keepends=True)[leading[1] :])
    return existing


def managed_notes(
    existing: str | None,
    lines: Sequence[str],
    written: Collection[str],
    limit: int = NOTES_LIMIT,
) -> ManagedNotes:
    """The notes with a new block of ``lines`` above the user's.

    The user's notes are ``existing`` less a leading block whose digest is in
    ``written``, the blocks the map's publishes wrote, and are never cut. The block takes the room the
    limit leaves them: the first line and as many after it as fit, with a
    count of the ones left out. No block is written when not even the first
    line and the divider fit.

    Fitted and hashed as the notes field stores them, NFC-normalized, so the
    digest matches the stored block on the next publish.
    """
    kept = _users_notes(existing or "", written)
    replaced = kept != (existing or "")
    user = normalize_nfc(kept)
    lines = [normalize_nfc(line) for line in lines]
    tail = f"\n{NOTES_SEPARATOR}\n{user}"
    shown = _fitting(lines, limit - len(tail))
    if not shown:
        return ManagedNotes(user, None, replaced)
    block = "\n".join(shown)
    return ManagedNotes(block + tail, _digest(block), replaced)


def _fitting(lines: Sequence[str], room: int) -> list[str]:
    """The longest run of ``lines`` from the start, at least the first, that
    fits in ``room`` characters joined, with a last line counting the ones
    left out when it fits too. Empty when the first line doesn't fit."""
    if not lines or len(lines[0]) > room:
        return []
    sizes = [0]
    for line in lines:
        sizes.append(sizes[-1] + len(line))
    for shown in range(len(lines), 0, -1):
        size = sizes[shown] + shown - 1
        if shown == len(lines):
            if size <= room:
                return list(lines)
            continue
        note = f"... {len(lines) - shown} more entries"
        if size + 1 + len(note) <= room:
            return [*lines[:shown], note]
    return [lines[0]]


async def store_manifest_thumbnail(
    session: AsyncSession,
    map_id: uuid.UUID,
    data_uri: str,
    user: Identity,
    published_at: datetime,
) -> str | None:
    """Store ``data_uri`` as the map's thumbnail with the thumbnail upload's
    own checks, storage and commit; the reason when it isn't stored.

    Runs after the map's own commit: the map is published either way.
    ``published_at`` is the map's ``updated_at`` as this publish committed
    it; a map written since keeps the thumbnail it has.
    """
    try:
        await store_map_image(
            session,
            map_id,
            data_uri,
            "thumbnail",
            user,
            expected_updated_at=published_at,
        )
    except HTTPException as exc:
        await session.rollback()
        detail = exc.detail
        if isinstance(detail, dict):
            if detail.get("code") == "stale_write":
                return (
                    "The thumbnail wasn't stored: the map was changed after "
                    "this publish, and the newer change stands."
                )
            detail = detail.get("message", "")
        return f"The thumbnail wasn't stored: {detail}"
    except Exception:  # broad: a thumbnail failure is only a warning
        await session.rollback()
        log.exception("manifest_map_thumbnail_failed", map_id=str(map_id))
        return "The thumbnail wasn't stored. Try again."
    return None
