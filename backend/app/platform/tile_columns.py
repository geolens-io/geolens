"""A dataset's vector-tile column allowlist across a change to its columns."""

from __future__ import annotations

from collections.abc import Iterable, Mapping


def followed_tile_columns(
    tile_columns: list[str] | None,
    *,
    before: Iterable[str],
    after: Iterable[str],
    renamed: Mapping[str, str] | None = None,
) -> list[str] | None:
    """``tile_columns`` after the columns ``before`` became the columns ``after``.

    An entry stays only when it named a column ``before`` and that column, under
    its ``renamed`` name when the change renamed it, is one of ``after``. A
    dropped column leaves the list, and no column a change adds is published
    through a stale entry. A caller that cannot tell a rename from a drop and an
    add, such as a refresh, passes no ``renamed``. None (zoom defaults) stays None.
    """
    if tile_columns is None:
        return None
    before, after, renamed = set(before), set(after), renamed or {}
    return [
        renamed.get(name, name)
        for name in tile_columns
        if name in before and renamed.get(name, name) in after
    ]
