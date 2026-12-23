from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field


from typing import cast
from typing import Literal
from uuid import UUID

if TYPE_CHECKING:
    from ..models.workspace_export_counts import WorkspaceExportCounts


T = TypeVar("T", bound="WorkspaceExportStarted")


@_attrs_define
class WorkspaceExportStarted:
    """
    Attributes:
        estimate (WorkspaceExportCounts):
        id (UUID):
        status (Literal['queued']):
        job_id (UUID):
    """

    estimate: WorkspaceExportCounts
    id: UUID
    status: Literal["queued"]
    job_id: UUID
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        estimate = self.estimate.to_dict()

        id = str(self.id)

        status = self.status

        job_id = str(self.job_id)

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "estimate": estimate,
                "id": id,
                "status": status,
                "job_id": job_id,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.workspace_export_counts import WorkspaceExportCounts

        d = dict(src_dict)
        estimate = WorkspaceExportCounts.from_dict(d.pop("estimate"))

        id = UUID(d.pop("id"))

        status = cast(Literal["queued"], d.pop("status"))
        if status != "queued":
            raise ValueError(f"status must match const 'queued', got '{status}'")

        job_id = UUID(d.pop("job_id"))

        workspace_export_started = cls(
            estimate=estimate,
            id=id,
            status=status,
            job_id=job_id,
        )

        workspace_export_started.additional_properties = d
        return workspace_export_started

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
