"""Timestamp bounds of the ``datetime`` values OGC API Features, Records and STAC accept."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

from app.standards.ogc.utils import validate_rfc3339_datetime


def utc_midnight(day: date, days: int = 0) -> datetime:
    """Midnight UTC starting ``day`` plus ``days``, saturating at year 9999.

    timestamptz columns compared with a bare ``date`` bind use the database
    session's TimeZone, which shifts the day on non-UTC servers.
    """
    try:
        shifted = day + timedelta(days=days)
    except OverflowError:
        return datetime.max.replace(tzinfo=timezone.utc)
    return datetime.combine(shifted, time.min, tzinfo=timezone.utc)


def _instant(side: str) -> tuple[datetime, bool] | None:
    """The UTC instant a bound with a time of day names, or None for a date.

    The flag is True when digits past the microsecond were dropped from a
    non-zero fraction, so the named instant lies just after the one returned.
    A bound with no offset reads as UTC; a leap second reads as the last
    microsecond of second 59, as the RFC 3339 validator orders it.
    """
    if len(side) <= 10 or side[10] not in "Tt ":
        return None
    extra = re.search(r"\.\d{6}(\d+)", side)
    inexact = bool(extra) and any(c != "0" for c in extra.group(1))
    text_ = side.upper().replace("Z", "+00:00").replace(" ", "T", 1)
    leap = ":60" in text_[10:]
    try:
        parsed = datetime.fromisoformat(text_.replace(":60", ":59", 1))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if leap:
            parsed = parsed.replace(microsecond=999999)
        return parsed.astimezone(timezone.utc), inexact
    except (ValueError, OverflowError):
        # Past year 9999 or before year 1 in UTC: the bound's own day stands.
        return None


def _bound(side: str) -> tuple[date, datetime, datetime]:
    """The UTC day, and the half-open timestamp range, a datetime bound names.

    A bare date names its whole UTC day; a bound with a time names that instant.
    """
    day = date.fromisoformat(side[:10])
    named = _instant(side)
    if named is None:
        return day, utc_midnight(day), utc_midnight(day, 1)
    instant, inexact = named
    tick = timedelta(microseconds=1)
    try:
        # A lower bound between two microseconds starts at the next one; an
        # upper bound there still ends after the earlier one.
        return (
            instant.date(),
            instant + (tick if inexact else timedelta(0)),
            instant + tick,
        )
    except OverflowError:
        return instant.date(), instant, datetime.max.replace(tzinfo=timezone.utc)


def parse_ogc_timestamps(datetime_str: str) -> tuple[datetime | None, datetime | None]:
    """The ``[start, end)`` timestamp window of a datetime value.

    The value is validated as RFC 3339 (a bare date is allowed) first.

    Either end is None when open. A year-0000 bound is open: nothing stamped
    ``created_at`` lies before it.
    """

    def _side(side: str, *, lower: bool) -> datetime | None:
        if side in ("", "..") or side.startswith("0000"):
            return None
        _, low, high = _bound(side)
        return low if lower else high

    datetime_str = validate_rfc3339_datetime(datetime_str.strip(), allow_date=True)
    if "/" in datetime_str:
        left, right = datetime_str.split("/", 1)
        return _side(left, lower=True), _side(right, lower=False)
    return _side(datetime_str, lower=True), _side(datetime_str, lower=False)
