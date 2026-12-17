from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast


T = TypeVar("T", bound="PropertyValueChange")


@_attrs_define
class PropertyValueChange:
    """One property a feature edit changed, in the database's text form.

    Attributes:
        field (str):
        old (None | str): The value before the edit; null for none.
        new (None | str): The value after the edit; null for none.
        old_cut (bool | Unset): The old value was longer than 1 KB and is cut short. Default: False.
        new_cut (bool | Unset): The new value was longer than 1 KB and is cut short. Default: False.
    """

    field: str
    old: None | str
    new: None | str
    old_cut: bool | Unset = False
    new_cut: bool | Unset = False
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        field = self.field

        old: None | str
        old = self.old

        new: None | str
        new = self.new

        old_cut = self.old_cut

        new_cut = self.new_cut

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "field": field,
                "old": old,
                "new": new,
            }
        )
        if old_cut is not UNSET:
            field_dict["old_cut"] = old_cut
        if new_cut is not UNSET:
            field_dict["new_cut"] = new_cut

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        field = d.pop("field")

        def _parse_old(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        old = _parse_old(d.pop("old"))

        def _parse_new(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        new = _parse_new(d.pop("new"))

        old_cut = d.pop("old_cut", UNSET)

        new_cut = d.pop("new_cut", UNSET)

        property_value_change = cls(
            field=field,
            old=old,
            new=new,
            old_cut=old_cut,
            new_cut=new_cut,
        )

        property_value_change.additional_properties = d
        return property_value_change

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
