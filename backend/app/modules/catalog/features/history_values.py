"""The old and new property values a feature edit's history entry keeps."""

from collections.abc import Iterable

from app.platform.audit import PROPERTY_VALUES_KEY

# Each value is cut to this many UTF-8 bytes; the whole entry's values to the
# second figure, since a feature can have hundreds of columns.
VALUE_CAP_BYTES = 1024
ENTRY_CAP_BYTES = 16 * 1024


def _capped(value: str | None) -> tuple[str | None, bool]:
    """The value cut to ``VALUE_CAP_BYTES`` on a character boundary, and whether it was cut."""
    if value is None:
        return None, False
    raw = value.encode()
    if len(raw) <= VALUE_CAP_BYTES:
        return value, False
    # Only the last character can be split, so ignore drops just that one.
    return raw[:VALUE_CAP_BYTES].decode(errors="ignore"), True


def _size(value: str | None) -> int:
    return len(value.encode()) if value is not None else 0


def property_values_detail(
    changes: Iterable[tuple[str, str | None, str | None]],
) -> dict:
    """The audit details entry for these (column, old, new) text values.

    Empty when nothing changed. A cut value carries ``old_cut`` or ``new_cut``;
    a change that no longer fits the entry is named in ``omitted``.
    """
    recorded: list[dict] = []
    omitted: list[str] = []
    used = 0
    for field, old, new in sorted(changes, key=lambda change: change[0]):
        old_text, old_cut = _capped(old)
        new_text, new_cut = _capped(new)
        size = len(field) + _size(old_text) + _size(new_text)
        if used + size > ENTRY_CAP_BYTES:
            omitted.append(field)
            continue
        used += size
        change: dict = {"field": field, "old": old_text, "new": new_text}
        if old_cut:
            change["old_cut"] = True
        if new_cut:
            change["new_cut"] = True
        recorded.append(change)
    if not recorded and not omitted:
        return {}
    values: dict = {"changes": recorded}
    if omitted:
        values["omitted"] = omitted
    return {PROPERTY_VALUES_KEY: values}
