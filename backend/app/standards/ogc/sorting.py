"""``sortby`` on OGC API Features items, after the draft Part 8: Sorting (24-030)."""

import re

from fastapi import HTTPException, status

from app.standards.ogc.filtering import feature_queryable_columns

# Each item of the comma-separated list, per /req/sorting/sortby-definition.
_SORT_KEY_RE = re.compile(r"^[+-]?[^+\-\s,][^\s,]*$")


def parse_feature_sortby(sortby: str) -> list[tuple[str, bool]]:
    """Parse ``sortby`` into (property, descending) keys in request order.

    Raises a 400 for a value outside the parameter's schema. A leading space
    reads as ``+``, as Records reads it: an unencoded ``+`` arrives as a space,
    and so does ``%20``, which can't be told apart once decoded. A repeated
    property keeps its first direction: a later key on it can never break a
    tie.
    """
    keys: dict[str, bool] = {}
    for item in sortby.split(","):
        if item.startswith(" "):
            item = "+" + item[1:]
        if not _SORT_KEY_RE.match(item):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid sortby value: {item!r}. Use a comma-separated "
                    "list of properties, each optionally prefixed with + or -."
                ),
            )
        keys.setdefault(item.lstrip("+-"), item.startswith("-"))
    return list(keys.items())


def resolve_feature_sort(
    keys: list[tuple[str, bool]],
    live_columns: list[dict],
    geometry_type: str | None,
) -> list[tuple[str, bool]]:
    """Map parsed keys onto the live columns they sort by. 400 on any other name.

    The sortable properties are the collection's queryables except geometry,
    so a caller can sort by exactly the columns every reader of the items
    route is served, plus ``id``, the feature id items serve as ``id``,
    unless a queryable has that name. The returned names come from the live
    schema, not the request.
    """
    sortable = feature_queryable_columns(live_columns, geometry_type)
    if geometry_type:
        sortable.pop("geometry")
    columns = {"id": "gid", **{name: name for name in sortable}}
    resolved: list[tuple[str, bool]] = []
    for name, descending in keys:
        column = columns.get(name)
        if column is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Unknown sortby field: {name}. Sortable fields are id and "
                    "this collection's queryables other than geometry."
                ),
            )
        resolved.append((column, descending))
    return resolved
