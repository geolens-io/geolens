from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field


from typing import cast


T = TypeVar("T", bound="JobSourcePartsSkipped")


@_attrs_define
class JobSourcePartsSkipped:
    """What an import left out of its file without being asked to.

    Attributes:
        empty_layers (list[str]): Layers without features beside the one imported, when no layer was chosen. At most 20
            names, then an ellipsis.
        ignored_files (list[str]): KML files in a KMZ that were not read. At most 20 names, then an ellipsis.
        attributes_at_risk (bool): True for a KMZ whose links or file names make GDAL read it as a whole, which can lose
            attributes of placemarks in folders, and placemarks of the main document itself.
    """

    empty_layers: list[str]
    ignored_files: list[str]
    attributes_at_risk: bool
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        empty_layers = self.empty_layers

        ignored_files = self.ignored_files

        attributes_at_risk = self.attributes_at_risk

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "empty_layers": empty_layers,
                "ignored_files": ignored_files,
                "attributes_at_risk": attributes_at_risk,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        empty_layers = cast(list[str], d.pop("empty_layers"))

        ignored_files = cast(list[str], d.pop("ignored_files"))

        attributes_at_risk = d.pop("attributes_at_risk")

        job_source_parts_skipped = cls(
            empty_layers=empty_layers,
            ignored_files=ignored_files,
            attributes_at_risk=attributes_at_risk,
        )

        job_source_parts_skipped.additional_properties = d
        return job_source_parts_skipped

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
