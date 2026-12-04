from typing import Literal, cast

DiscoveredTableKind = Literal["foreign_table", "materialized_view", "table", "view"]

DISCOVERED_TABLE_KIND_VALUES: set[DiscoveredTableKind] = {
    "foreign_table",
    "materialized_view",
    "table",
    "view",
}


def check_discovered_table_kind(value: str) -> DiscoveredTableKind:
    if value in DISCOVERED_TABLE_KIND_VALUES:
        return cast(DiscoveredTableKind, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {DISCOVERED_TABLE_KIND_VALUES!r}"
    )
