"""Whether a dataset's row retention can still read its column after its columns change."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# Spelled as a feature table's column info and ``regtype`` spell them.
TEMPORAL_TYPES = frozenset(
    {"date", "timestamp with time zone", "timestamp without time zone"}
)


def retention_column_loss(
    column: str | None, columns: Iterable[Mapping[str, Any]]
) -> str | None:
    """Why ``columns`` can't carry retention on ``column``, or None when they can.

    ``columns`` is a feature table's column info. The answer is the refusal
    code a save of that setting would get: the table has no such column, or the
    column is no date or timestamp. No retention (``column`` None) loses nothing.
    """
    if column is None:
        return None
    for candidate in columns:
        if candidate["name"] == column:
            if candidate["type"] in TEMPORAL_TYPES:
                return None
            return "retention_column_not_temporal"
    return "retention_column_missing"
