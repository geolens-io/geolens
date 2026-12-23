from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field


T = TypeVar("T", bound="WorkspaceExportCounts")


@_attrs_define
class WorkspaceExportCounts:
    """
    Attributes:
        datasets (int):
        maps (int):
        stories (int):
        files (int):
        bytes_ (int):
        owned_by_others (int):
        private_to_others (int):
    """

    datasets: int
    maps: int
    stories: int
    files: int
    bytes_: int
    owned_by_others: int
    private_to_others: int
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        datasets = self.datasets

        maps = self.maps

        stories = self.stories

        files = self.files

        bytes_ = self.bytes_

        owned_by_others = self.owned_by_others

        private_to_others = self.private_to_others

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "datasets": datasets,
                "maps": maps,
                "stories": stories,
                "files": files,
                "bytes": bytes_,
                "owned_by_others": owned_by_others,
                "private_to_others": private_to_others,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        datasets = d.pop("datasets")

        maps = d.pop("maps")

        stories = d.pop("stories")

        files = d.pop("files")

        bytes_ = d.pop("bytes")

        owned_by_others = d.pop("owned_by_others")

        private_to_others = d.pop("private_to_others")

        workspace_export_counts = cls(
            datasets=datasets,
            maps=maps,
            stories=stories,
            files=files,
            bytes_=bytes_,
            owned_by_others=owned_by_others,
            private_to_others=private_to_others,
        )

        workspace_export_counts.additional_properties = d
        return workspace_export_counts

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
