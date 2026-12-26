from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.dataset_groups_update_expected_visibility_type_0 import (
    check_dataset_groups_update_expected_visibility_type_0,
)
from ..models.dataset_groups_update_expected_visibility_type_0 import (
    DatasetGroupsUpdateExpectedVisibilityType0,
)
from typing import cast
from uuid import UUID


T = TypeVar("T", bound="DatasetGroupsUpdate")


@_attrs_define
class DatasetGroupsUpdate:
    """
    Attributes:
        group_ids (list[UUID]): Every group the dataset is shared with afterwards; an empty list unshares it. An owner
            may add only groups they belong to, and an admin any group.
        expected_group_ids (list[UUID] | None | Unset): The groups the caller read, in any order. When set and the item
            is shared with other groups by now, nothing is written and the answer is 409 with `detail.code` `stale_write`.
            Omit it to write unconditionally.
        expected_visibility (DatasetGroupsUpdateExpectedVisibilityType0 | None | Unset): The visibility the caller read.
            When set and the item has another one by now, nothing is written and the answer is 409 with `detail.code`
            `stale_write`. An item set to private can keep its group list, so send it with `expected_group_ids`.
    """

    group_ids: list[UUID]
    expected_group_ids: list[UUID] | None | Unset = UNSET
    expected_visibility: DatasetGroupsUpdateExpectedVisibilityType0 | None | Unset = (
        UNSET
    )
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        group_ids = []
        for group_ids_item_data in self.group_ids:
            group_ids_item = str(group_ids_item_data)
            group_ids.append(group_ids_item)

        expected_group_ids: list[str] | None | Unset
        if isinstance(self.expected_group_ids, Unset):
            expected_group_ids = UNSET
        elif isinstance(self.expected_group_ids, list):
            expected_group_ids = []
            for expected_group_ids_type_0_item_data in self.expected_group_ids:
                expected_group_ids_type_0_item = str(
                    expected_group_ids_type_0_item_data
                )
                expected_group_ids.append(expected_group_ids_type_0_item)

        else:
            expected_group_ids = self.expected_group_ids

        expected_visibility: None | str | Unset
        if isinstance(self.expected_visibility, Unset):
            expected_visibility = UNSET
        elif isinstance(self.expected_visibility, str):
            expected_visibility = self.expected_visibility
        else:
            expected_visibility = self.expected_visibility

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "group_ids": group_ids,
            }
        )
        if expected_group_ids is not UNSET:
            field_dict["expected_group_ids"] = expected_group_ids
        if expected_visibility is not UNSET:
            field_dict["expected_visibility"] = expected_visibility

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        group_ids = []
        _group_ids = d.pop("group_ids")
        for group_ids_item_data in _group_ids:
            group_ids_item = UUID(group_ids_item_data)

            group_ids.append(group_ids_item)

        def _parse_expected_group_ids(data: object) -> list[UUID] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                expected_group_ids_type_0 = []
                _expected_group_ids_type_0 = data
                for expected_group_ids_type_0_item_data in _expected_group_ids_type_0:
                    expected_group_ids_type_0_item = UUID(
                        expected_group_ids_type_0_item_data
                    )

                    expected_group_ids_type_0.append(expected_group_ids_type_0_item)

                return expected_group_ids_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[UUID] | None | Unset, data)

        expected_group_ids = _parse_expected_group_ids(
            d.pop("expected_group_ids", UNSET)
        )

        def _parse_expected_visibility(
            data: object,
        ) -> DatasetGroupsUpdateExpectedVisibilityType0 | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                expected_visibility_type_0 = (
                    check_dataset_groups_update_expected_visibility_type_0(data)
                )

                return expected_visibility_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(DatasetGroupsUpdateExpectedVisibilityType0 | None | Unset, data)

        expected_visibility = _parse_expected_visibility(
            d.pop("expected_visibility", UNSET)
        )

        dataset_groups_update = cls(
            group_ids=group_ids,
            expected_group_ids=expected_group_ids,
            expected_visibility=expected_visibility,
        )

        dataset_groups_update.additional_properties = d
        return dataset_groups_update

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
