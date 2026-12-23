from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define

from ..types import UNSET, Unset

from typing import cast
from uuid import UUID


T = TypeVar("T", bound="StartExportAdminWorkspaceExportsPostWorkspaceExportRequest")


@_attrs_define
class StartExportAdminWorkspaceExportsPostWorkspaceExportRequest:
    """
    Attributes:
        selection (list[UUID] | None | Unset):
        include_originals (bool | Unset):  Default: True.
        dry_run (bool | Unset):  Default: False.
    """

    selection: list[UUID] | None | Unset = UNSET
    include_originals: bool | Unset = True
    dry_run: bool | Unset = False

    def to_dict(self) -> dict[str, Any]:
        selection: list[str] | None | Unset
        if isinstance(self.selection, Unset):
            selection = UNSET
        elif isinstance(self.selection, list):
            selection = []
            for selection_type_0_item_data in self.selection:
                selection_type_0_item = str(selection_type_0_item_data)
                selection.append(selection_type_0_item)

        else:
            selection = self.selection

        include_originals = self.include_originals

        dry_run = self.dry_run

        field_dict: dict[str, Any] = {}

        field_dict.update({})
        if selection is not UNSET:
            field_dict["selection"] = selection
        if include_originals is not UNSET:
            field_dict["include_originals"] = include_originals
        if dry_run is not UNSET:
            field_dict["dry_run"] = dry_run

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)

        def _parse_selection(data: object) -> list[UUID] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                selection_type_0 = []
                _selection_type_0 = data
                for selection_type_0_item_data in _selection_type_0:
                    selection_type_0_item = UUID(selection_type_0_item_data)

                    selection_type_0.append(selection_type_0_item)

                return selection_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[UUID] | None | Unset, data)

        selection = _parse_selection(d.pop("selection", UNSET))

        include_originals = d.pop("include_originals", UNSET)

        dry_run = d.pop("dry_run", UNSET)

        start_export_admin_workspace_exports_post_workspace_export_request = cls(
            selection=selection,
            include_originals=include_originals,
            dry_run=dry_run,
        )

        return start_export_admin_workspace_exports_post_workspace_export_request
