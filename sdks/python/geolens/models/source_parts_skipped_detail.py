from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define


from typing import cast


T = TypeVar("T", bound="SourcePartsSkippedDetail")


@_attrs_define
class SourcePartsSkippedDetail:
    """What an import left out of its file without being asked to.

    ``empty_layers`` are the layers without features beside the one imported.
    ``ignored_files`` are KML files in a KMZ that were not read. Both lists
    hold at most 20 names, then an ellipsis. ``attributes_at_risk`` is true for
    a KMZ whose links or file names make GDAL read it as a whole, which can
    lose attributes of placemarks in folders, and placemarks of the main
    document itself.

        Attributes:
            empty_layers (list[str]):
            ignored_files (list[str]):
            attributes_at_risk (bool):
    """

    empty_layers: list[str]
    ignored_files: list[str]
    attributes_at_risk: bool

    def to_dict(self) -> dict[str, Any]:
        empty_layers = self.empty_layers

        ignored_files = self.ignored_files

        attributes_at_risk = self.attributes_at_risk

        field_dict: dict[str, Any] = {}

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

        source_parts_skipped_detail = cls(
            empty_layers=empty_layers,
            ignored_files=ignored_files,
            attributes_at_risk=attributes_at_risk,
        )

        return source_parts_skipped_detail
