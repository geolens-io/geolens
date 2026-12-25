from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field


if TYPE_CHECKING:
    from ..models.rename_column_response_columns_item import (
        RenameColumnResponseColumnsItem,
    )


T = TypeVar("T", bound="RenameColumnResponse")


@_attrs_define
class RenameColumnResponse:
    """The columns after a rename, and what it did to the saved maps.

    Attributes:
        columns (list[RenameColumnResponseColumnsItem]):
        maps_updated (int): Saved maps whose layers were rewritten to the new name
        maps_not_updated (int): Saved maps left as they were because their dashboard reads the column, or because a
            layer that mentions the old name can't be rewritten. Check these by hand
    """

    columns: list[RenameColumnResponseColumnsItem]
    maps_updated: int
    maps_not_updated: int
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        columns = []
        for columns_item_data in self.columns:
            columns_item = columns_item_data.to_dict()
            columns.append(columns_item)

        maps_updated = self.maps_updated

        maps_not_updated = self.maps_not_updated

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "columns": columns,
                "maps_updated": maps_updated,
                "maps_not_updated": maps_not_updated,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.rename_column_response_columns_item import (
            RenameColumnResponseColumnsItem,
        )

        d = dict(src_dict)
        columns = []
        _columns = d.pop("columns")
        for columns_item_data in _columns:
            columns_item = RenameColumnResponseColumnsItem.from_dict(columns_item_data)

            columns.append(columns_item)

        maps_updated = d.pop("maps_updated")

        maps_not_updated = d.pop("maps_not_updated")

        rename_column_response = cls(
            columns=columns,
            maps_updated=maps_updated,
            maps_not_updated=maps_not_updated,
        )

        rename_column_response.additional_properties = d
        return rename_column_response

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
