from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from dateutil.parser import isoparse
from typing import cast
from uuid import UUID
import datetime


T = TypeVar("T", bound="BulkDeleteLayersRequest")


@_attrs_define
class BulkDeleteLayersRequest:
    """Request body for POST /maps/{map_id}/layers/bulk-delete.

    Attributes:
        layer_ids (list[UUID]): UUIDs of layers to delete. Must be 1–200 elements (matches _MAX_LAYERS_PER_MAP).
        expected_updated_at (datetime.datetime | None | Unset): The map's `updated_at` the caller read. When set and the
            map has changed since, nothing is written and the answer is 409 with `detail.code` `stale_write`. Omit it to
            write unconditionally.
    """

    layer_ids: list[UUID]
    expected_updated_at: datetime.datetime | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        layer_ids = []
        for layer_ids_item_data in self.layer_ids:
            layer_ids_item = str(layer_ids_item_data)
            layer_ids.append(layer_ids_item)

        expected_updated_at: None | str | Unset
        if isinstance(self.expected_updated_at, Unset):
            expected_updated_at = UNSET
        elif isinstance(self.expected_updated_at, datetime.datetime):
            expected_updated_at = self.expected_updated_at.isoformat()
        else:
            expected_updated_at = self.expected_updated_at

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "layer_ids": layer_ids,
            }
        )
        if expected_updated_at is not UNSET:
            field_dict["expected_updated_at"] = expected_updated_at

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        layer_ids = []
        _layer_ids = d.pop("layer_ids")
        for layer_ids_item_data in _layer_ids:
            layer_ids_item = UUID(layer_ids_item_data)

            layer_ids.append(layer_ids_item)

        def _parse_expected_updated_at(
            data: object,
        ) -> datetime.datetime | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                expected_updated_at_type_0 = isoparse(data)

                return expected_updated_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None | Unset, data)

        expected_updated_at = _parse_expected_updated_at(
            d.pop("expected_updated_at", UNSET)
        )

        bulk_delete_layers_request = cls(
            layer_ids=layer_ids,
            expected_updated_at=expected_updated_at,
        )

        bulk_delete_layers_request.additional_properties = d
        return bulk_delete_layers_request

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
