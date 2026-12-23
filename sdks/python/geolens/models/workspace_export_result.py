from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field


from ..models.workspace_export_result_status import check_workspace_export_result_status
from ..models.workspace_export_result_status import WorkspaceExportResultStatus
from uuid import UUID


T = TypeVar("T", bound="WorkspaceExportResult")


@_attrs_define
class WorkspaceExportResult:
    """
    Attributes:
        id (UUID):
        status (WorkspaceExportResultStatus):
    """

    id: UUID
    status: WorkspaceExportResultStatus
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        id = str(self.id)

        status: str = self.status

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "id": id,
                "status": status,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        id = UUID(d.pop("id"))

        status = check_workspace_export_result_status(d.pop("status"))

        workspace_export_result = cls(
            id=id,
            status=status,
        )

        workspace_export_result.additional_properties = d
        return workspace_export_result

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
