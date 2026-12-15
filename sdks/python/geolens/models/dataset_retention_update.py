from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast

if TYPE_CHECKING:
    from ..models.dataset_retention import DatasetRetention


T = TypeVar("T", bound="DatasetRetentionUpdate")


@_attrs_define
class DatasetRetentionUpdate:
    """Send a dry run's optional binding_token to save only the previewed column and window.

    Attributes:
        retention (DatasetRetention | None):
        binding_token (None | str | Unset):
    """

    retention: DatasetRetention | None
    binding_token: None | str | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.dataset_retention import DatasetRetention

        retention: dict[str, Any] | None
        if isinstance(self.retention, DatasetRetention):
            retention = self.retention.to_dict()
        else:
            retention = self.retention

        binding_token: None | str | Unset
        if isinstance(self.binding_token, Unset):
            binding_token = UNSET
        else:
            binding_token = self.binding_token

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "retention": retention,
            }
        )
        if binding_token is not UNSET:
            field_dict["binding_token"] = binding_token

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.dataset_retention import DatasetRetention

        d = dict(src_dict)

        def _parse_retention(data: object) -> DatasetRetention | None:
            if data is None:
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                retention_type_0 = DatasetRetention.from_dict(data)

                return retention_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(DatasetRetention | None, data)

        retention = _parse_retention(d.pop("retention"))

        def _parse_binding_token(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        binding_token = _parse_binding_token(d.pop("binding_token", UNSET))

        dataset_retention_update = cls(
            retention=retention,
            binding_token=binding_token,
        )

        dataset_retention_update.additional_properties = d
        return dataset_retention_update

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
