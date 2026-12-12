from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast

if TYPE_CHECKING:
    from ..models.column_info_stats_type_0 import ColumnInfoStatsType0
    from ..models.column_info_value_labels_type_0 import ColumnInfoValueLabelsType0


T = TypeVar("T", bound="ColumnInfo")


@_attrs_define
class ColumnInfo:
    """Describes a single column in a dataset's attribute table.

    Attributes:
        name (str):
        type_ (str):
        semantic_role (None | str | Unset):
        domain_type (None | str | Unset):
        sample_values (list[Any] | None | Unset):
        stats (ColumnInfoStatsType0 | None | Unset):
        source_name (None | str | Unset):
        title (None | str | Unset): Display name. This and the fields below are on the detail endpoint only.
        description (None | str | Unset):
        units (None | str | Unset):
        value_labels (ColumnInfoValueLabelsType0 | None | Unset): Label for each stored code, keyed by the code as text.
            Null with a `value_label_count` when the labels are too large to inline: read them from
            `/datasets/{id}/attributes/`.
        value_label_count (int | None | Unset): How many codes have a label.
    """

    name: str
    type_: str
    semantic_role: None | str | Unset = UNSET
    domain_type: None | str | Unset = UNSET
    sample_values: list[Any] | None | Unset = UNSET
    stats: ColumnInfoStatsType0 | None | Unset = UNSET
    source_name: None | str | Unset = UNSET
    title: None | str | Unset = UNSET
    description: None | str | Unset = UNSET
    units: None | str | Unset = UNSET
    value_labels: ColumnInfoValueLabelsType0 | None | Unset = UNSET
    value_label_count: int | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.column_info_stats_type_0 import ColumnInfoStatsType0
        from ..models.column_info_value_labels_type_0 import ColumnInfoValueLabelsType0

        name = self.name

        type_ = self.type_

        semantic_role: None | str | Unset
        if isinstance(self.semantic_role, Unset):
            semantic_role = UNSET
        else:
            semantic_role = self.semantic_role

        domain_type: None | str | Unset
        if isinstance(self.domain_type, Unset):
            domain_type = UNSET
        else:
            domain_type = self.domain_type

        sample_values: list[Any] | None | Unset
        if isinstance(self.sample_values, Unset):
            sample_values = UNSET
        elif isinstance(self.sample_values, list):
            sample_values = self.sample_values

        else:
            sample_values = self.sample_values

        stats: dict[str, Any] | None | Unset
        if isinstance(self.stats, Unset):
            stats = UNSET
        elif isinstance(self.stats, ColumnInfoStatsType0):
            stats = self.stats.to_dict()
        else:
            stats = self.stats

        source_name: None | str | Unset
        if isinstance(self.source_name, Unset):
            source_name = UNSET
        else:
            source_name = self.source_name

        title: None | str | Unset
        if isinstance(self.title, Unset):
            title = UNSET
        else:
            title = self.title

        description: None | str | Unset
        if isinstance(self.description, Unset):
            description = UNSET
        else:
            description = self.description

        units: None | str | Unset
        if isinstance(self.units, Unset):
            units = UNSET
        else:
            units = self.units

        value_labels: dict[str, Any] | None | Unset
        if isinstance(self.value_labels, Unset):
            value_labels = UNSET
        elif isinstance(self.value_labels, ColumnInfoValueLabelsType0):
            value_labels = self.value_labels.to_dict()
        else:
            value_labels = self.value_labels

        value_label_count: int | None | Unset
        if isinstance(self.value_label_count, Unset):
            value_label_count = UNSET
        else:
            value_label_count = self.value_label_count

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "name": name,
                "type": type_,
            }
        )
        if semantic_role is not UNSET:
            field_dict["semantic_role"] = semantic_role
        if domain_type is not UNSET:
            field_dict["domain_type"] = domain_type
        if sample_values is not UNSET:
            field_dict["sample_values"] = sample_values
        if stats is not UNSET:
            field_dict["stats"] = stats
        if source_name is not UNSET:
            field_dict["source_name"] = source_name
        if title is not UNSET:
            field_dict["title"] = title
        if description is not UNSET:
            field_dict["description"] = description
        if units is not UNSET:
            field_dict["units"] = units
        if value_labels is not UNSET:
            field_dict["value_labels"] = value_labels
        if value_label_count is not UNSET:
            field_dict["value_label_count"] = value_label_count

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.column_info_stats_type_0 import ColumnInfoStatsType0
        from ..models.column_info_value_labels_type_0 import ColumnInfoValueLabelsType0

        d = dict(src_dict)
        name = d.pop("name")

        type_ = d.pop("type")

        def _parse_semantic_role(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        semantic_role = _parse_semantic_role(d.pop("semantic_role", UNSET))

        def _parse_domain_type(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        domain_type = _parse_domain_type(d.pop("domain_type", UNSET))

        def _parse_sample_values(data: object) -> list[Any] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                sample_values_type_0 = cast(list[Any], data)

                return sample_values_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[Any] | None | Unset, data)

        sample_values = _parse_sample_values(d.pop("sample_values", UNSET))

        def _parse_stats(data: object) -> ColumnInfoStatsType0 | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                stats_type_0 = ColumnInfoStatsType0.from_dict(data)

                return stats_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(ColumnInfoStatsType0 | None | Unset, data)

        stats = _parse_stats(d.pop("stats", UNSET))

        def _parse_source_name(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        source_name = _parse_source_name(d.pop("source_name", UNSET))

        def _parse_title(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        title = _parse_title(d.pop("title", UNSET))

        def _parse_description(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        description = _parse_description(d.pop("description", UNSET))

        def _parse_units(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        units = _parse_units(d.pop("units", UNSET))

        def _parse_value_labels(
            data: object,
        ) -> ColumnInfoValueLabelsType0 | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                value_labels_type_0 = ColumnInfoValueLabelsType0.from_dict(data)

                return value_labels_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(ColumnInfoValueLabelsType0 | None | Unset, data)

        value_labels = _parse_value_labels(d.pop("value_labels", UNSET))

        def _parse_value_label_count(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        value_label_count = _parse_value_label_count(d.pop("value_label_count", UNSET))

        column_info = cls(
            name=name,
            type_=type_,
            semantic_role=semantic_role,
            domain_type=domain_type,
            sample_values=sample_values,
            stats=stats,
            source_name=source_name,
            title=title,
            description=description,
            units=units,
            value_labels=value_labels,
            value_label_count=value_label_count,
        )

        column_info.additional_properties = d
        return column_info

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
