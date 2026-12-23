from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast


T = TypeVar("T", bound="FeatureBatchDelete")


@_attrs_define
class FeatureBatchDelete:
    """The features a batch delete removes.

    Attributes:
        gids (list[int]): Ids of the features to delete, at most 1000. If any does not exist, none is deleted.
        expected_feature_versions (list[str] | None | Unset): One feature version per gid, in the same order. A mismatch
            refuses the entire delete.
    """

    gids: list[int]
    expected_feature_versions: list[str] | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        gids = self.gids

        expected_feature_versions: list[str] | None | Unset
        if isinstance(self.expected_feature_versions, Unset):
            expected_feature_versions = UNSET
        elif isinstance(self.expected_feature_versions, list):
            expected_feature_versions = self.expected_feature_versions

        else:
            expected_feature_versions = self.expected_feature_versions

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "gids": gids,
            }
        )
        if expected_feature_versions is not UNSET:
            field_dict["expected_feature_versions"] = expected_feature_versions

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        gids = cast(list[int], d.pop("gids"))

        def _parse_expected_feature_versions(data: object) -> list[str] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                expected_feature_versions_type_0 = cast(list[str], data)

                return expected_feature_versions_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[str] | None | Unset, data)

        expected_feature_versions = _parse_expected_feature_versions(
            d.pop("expected_feature_versions", UNSET)
        )

        feature_batch_delete = cls(
            gids=gids,
            expected_feature_versions=expected_feature_versions,
        )

        feature_batch_delete.additional_properties = d
        return feature_batch_delete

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
