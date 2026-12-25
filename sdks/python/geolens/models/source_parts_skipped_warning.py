from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define


from typing import cast
from typing import Literal

if TYPE_CHECKING:
    from ..models.source_parts_skipped_detail import SourcePartsSkippedDetail


T = TypeVar("T", bound="SourcePartsSkippedWarning")


@_attrs_define
class SourcePartsSkippedWarning:
    """
    Attributes:
        kind (Literal['source_parts_skipped']):
        details (SourcePartsSkippedDetail): What an import left out of its file without being asked to.

            ``empty_layers`` are the layers without features beside the one imported.
            ``ignored_files`` are KML files in a KMZ that were not read. Both lists
            hold at most 20 names, then an ellipsis. ``attributes_at_risk`` is true for
            a KMZ whose links or file names make GDAL read it as a whole, which can
            lose attributes of placemarks in folders, and placemarks of the main
            document itself.
    """

    kind: Literal["source_parts_skipped"]
    details: SourcePartsSkippedDetail

    def to_dict(self) -> dict[str, Any]:
        kind = self.kind

        details = self.details.to_dict()

        field_dict: dict[str, Any] = {}

        field_dict.update(
            {
                "kind": kind,
                "details": details,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.source_parts_skipped_detail import SourcePartsSkippedDetail

        d = dict(src_dict)
        kind = cast(Literal["source_parts_skipped"], d.pop("kind"))
        if kind != "source_parts_skipped":
            raise ValueError(
                f"kind must match const 'source_parts_skipped', got '{kind}'"
            )

        details = SourcePartsSkippedDetail.from_dict(d.pop("details"))

        source_parts_skipped_warning = cls(
            kind=kind,
            details=details,
        )

        return source_parts_skipped_warning
