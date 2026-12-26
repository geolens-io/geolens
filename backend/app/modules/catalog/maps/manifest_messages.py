"""The coded messages a manifest map's check and apply answer with."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.core.text import normalize_nfc

NO_MAP_PERMISSION = "A003"
PUBLIC_REFUSED = "A020"
TABLE_LAYER = "A032"
STYLING_KEPT = "A070"
NOTES_NOT_WRITTEN = "A071"
THUMBNAIL_NOT_STORED = "A072"
MOVED_LAYER_RESTYLED = "A073"
SHARE_LINK_NOT_CREATED = "A074"
PART_KEPT = "A075"
VIEW_CLAMPED = "A076"
SHARING_LOWERED_FIRST = "A077"
MAP_RENAMED = "A078"
KEY_NOT_WRITABLE = "A050"
DATASET_NOT_READY = "A052"
SHARING_KEPT = "A056"
MORE_VISIBLE = "A057"
GROUP_LEFT_OFF = "A058"
LAYER_REMOVED = "A059"
STYLE_KEY_DROPPED = "A062"
COLUMN_MISSING = "A063"
OTHER_REFUSAL = "A099"

SHARE_LINK_WITHHELD = (
    "The map's share link wasn't created because no web app address is "
    "configured. Set PUBLIC_APP_URL, or create the link in the web app."
)

MAX_REPORTED_ERRORS = 5
# Names in a message come from the caller, so a message lists only so many.
_MAX_LISTED_NAMES = 20
_MAX_LISTED_NAME_LENGTH = 64
_MAX_MAP_NAME_LENGTH = 255
# A schema error may quote the caller's keys too.
MAX_ERROR_LENGTH = 300


def short(name: object, limit: int = _MAX_LISTED_NAME_LENGTH) -> str:
    value = str(name)
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def layer_label(key: object, name: object = None) -> str:
    """A layer as a message names it: by its title, or by its manifest key
    when it has none."""
    if name and str(name).strip():
        return f"Layer {short(str(name).strip())!r}"
    return f"Layer {short(key)}"


def problem(error: Mapping[str, Any]) -> str:
    where = ".".join(short(part) for part in error["loc"]) or "layer"
    return f"{where}: {short(error['msg'], MAX_ERROR_LENGTH)}"


def listed(names: Sequence[str]) -> str:
    shown = ", ".join(short(name) for name in names[:_MAX_LISTED_NAMES])
    rest = len(names) - _MAX_LISTED_NAMES
    return f"{shown} and {rest} more" if rest > 0 else shown


def message(
    code: str,
    severity: str,
    message: str,
    *,
    fix: str | None = None,
    layer: str | None = None,
    part: str | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "message": message,
        "fix": fix,
        "layer": layer,
        "part": part,
    }


def renamed(current: str | None, name: str) -> list[dict[str, Any]]:
    """The A078 for a publish that gives the caller's own map ``current``
    another name. Empty for a new map or an unchanged name."""
    # Maps store names in NFC, and a name taken from a file may not be.
    if current is None or normalize_nfc(name) == normalize_nfc(current):
        return []
    # Whole names: two that differ only at the end would read the same cut.
    was, now = (short(value, _MAX_MAP_NAME_LENGTH) for value in (current, name))
    return [
        message(
            MAP_RENAMED,
            "warning",
            f"This publish renames the map {was!r} in GeoLens to {now!r} and "
            "updates its layers.",
            fix="To keep that map as it is, publish as a new map.",
        )
    ]


def error_result(key: str, text: str) -> dict[str, Any]:
    return {
        "map_key": key,
        "action": "error",
        "map_id": None,
        "messages": [message(OTHER_REFUSAL, "error", text)],
    }
