from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast


T = TypeVar("T", bound="ColumnReferencesResponse")


@_attrs_define
class ColumnReferencesResponse:
    """A preview of the column and the saved maps that reference it.

    Attributes:
        map_count (int): Distinct saved maps whose styles/filters/labels/popups reference this column
        column_version (None | str | Unset): Opaque version to pass as expected_column_version when removing the column.
            Null means the column could not be verified, so don't remove it based on this preview.
    """

    map_count: int
    column_version: None | str | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        map_count = self.map_count

        column_version: None | str | Unset
        if isinstance(self.column_version, Unset):
            column_version = UNSET
        else:
            column_version = self.column_version

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "map_count": map_count,
            }
        )
        if column_version is not UNSET:
            field_dict["column_version"] = column_version

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        map_count = d.pop("map_count")

        def _parse_column_version(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        column_version = _parse_column_version(d.pop("column_version", UNSET))

        column_references_response = cls(
            map_count=map_count,
            column_version=column_version,
        )

        column_references_response.additional_properties = d
        return column_references_response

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
