from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast

if TYPE_CHECKING:
    from ..models.property_value_change import PropertyValueChange


T = TypeVar("T", bound="PropertyValues")


@_attrs_define
class PropertyValues:
    """The old and new values a feature edit's history entry keeps.

    Attributes:
        changes (list[PropertyValueChange]):
        omitted (list[str] | Unset): Changed properties whose values were left out because the entry reached its size
            limit.
    """

    changes: list[PropertyValueChange]
    omitted: list[str] | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        changes = []
        for changes_item_data in self.changes:
            changes_item = changes_item_data.to_dict()
            changes.append(changes_item)

        omitted: list[str] | Unset = UNSET
        if not isinstance(self.omitted, Unset):
            omitted = self.omitted

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "changes": changes,
            }
        )
        if omitted is not UNSET:
            field_dict["omitted"] = omitted

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.property_value_change import PropertyValueChange

        d = dict(src_dict)
        changes = []
        _changes = d.pop("changes")
        for changes_item_data in _changes:
            changes_item = PropertyValueChange.from_dict(changes_item_data)

            changes.append(changes_item)

        omitted = cast(list[str], d.pop("omitted", UNSET))

        property_values = cls(
            changes=changes,
            omitted=omitted,
        )

        property_values.additional_properties = d
        return property_values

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
