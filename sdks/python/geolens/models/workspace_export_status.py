from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field


from ..models.workspace_export_status_status import check_workspace_export_status_status
from ..models.workspace_export_status_status import WorkspaceExportStatusStatus
from dateutil.parser import isoparse
from typing import cast
from uuid import UUID
import datetime

if TYPE_CHECKING:
    from ..models.report_object import ReportObject
    from ..models.workspace_export_error import WorkspaceExportError
    from ..models.workspace_export_job import WorkspaceExportJob
    from ..models.workspace_export_refusal import WorkspaceExportRefusal


T = TypeVar("T", bound="WorkspaceExportStatus")


@_attrs_define
class WorkspaceExportStatus:
    """
    Attributes:
        id (UUID):
        status (WorkspaceExportStatusStatus):
        requested_by (None | UUID):
        selection (list[UUID] | None):
        include_originals (bool):
        requested_at (datetime.datetime):
        started_at (datetime.datetime | None):
        finished_at (datetime.datetime | None):
        failed_at (datetime.datetime | None):
        downloaded_at (datetime.datetime | None): Time the server first accepted a file or byte range (HTTP 200 or 206).
            Recorded before sending bytes, even if delivery later fails.
        expires_at (datetime.datetime | None):
        job (None | WorkspaceExportJob):
        error (None | WorkspaceExportError):
        refusal (None | WorkspaceExportRefusal):
        report (None | ReportObject):
        files (int):
        manifest_position (int | None):
        package_id (None | str):
    """

    id: UUID
    status: WorkspaceExportStatusStatus
    requested_by: None | UUID
    selection: list[UUID] | None
    include_originals: bool
    requested_at: datetime.datetime
    started_at: datetime.datetime | None
    finished_at: datetime.datetime | None
    failed_at: datetime.datetime | None
    downloaded_at: datetime.datetime | None
    expires_at: datetime.datetime | None
    job: None | WorkspaceExportJob
    error: None | WorkspaceExportError
    refusal: None | WorkspaceExportRefusal
    report: None | ReportObject
    files: int
    manifest_position: int | None
    package_id: None | str
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.report_object import ReportObject
        from ..models.workspace_export_error import WorkspaceExportError
        from ..models.workspace_export_job import WorkspaceExportJob
        from ..models.workspace_export_refusal import WorkspaceExportRefusal

        id = str(self.id)

        status: str = self.status

        requested_by: None | str
        if isinstance(self.requested_by, UUID):
            requested_by = str(self.requested_by)
        else:
            requested_by = self.requested_by

        selection: list[str] | None
        if isinstance(self.selection, list):
            selection = []
            for selection_type_0_item_data in self.selection:
                selection_type_0_item = str(selection_type_0_item_data)
                selection.append(selection_type_0_item)

        else:
            selection = self.selection

        include_originals = self.include_originals

        requested_at = self.requested_at.isoformat()

        started_at: None | str
        if isinstance(self.started_at, datetime.datetime):
            started_at = self.started_at.isoformat()
        else:
            started_at = self.started_at

        finished_at: None | str
        if isinstance(self.finished_at, datetime.datetime):
            finished_at = self.finished_at.isoformat()
        else:
            finished_at = self.finished_at

        failed_at: None | str
        if isinstance(self.failed_at, datetime.datetime):
            failed_at = self.failed_at.isoformat()
        else:
            failed_at = self.failed_at

        downloaded_at: None | str
        if isinstance(self.downloaded_at, datetime.datetime):
            downloaded_at = self.downloaded_at.isoformat()
        else:
            downloaded_at = self.downloaded_at

        expires_at: None | str
        if isinstance(self.expires_at, datetime.datetime):
            expires_at = self.expires_at.isoformat()
        else:
            expires_at = self.expires_at

        job: dict[str, Any] | None
        if isinstance(self.job, WorkspaceExportJob):
            job = self.job.to_dict()
        else:
            job = self.job

        error: dict[str, Any] | None
        if isinstance(self.error, WorkspaceExportError):
            error = self.error.to_dict()
        else:
            error = self.error

        refusal: dict[str, Any] | None
        if isinstance(self.refusal, WorkspaceExportRefusal):
            refusal = self.refusal.to_dict()
        else:
            refusal = self.refusal

        report: dict[str, Any] | None
        if isinstance(self.report, ReportObject):
            report = self.report.to_dict()
        else:
            report = self.report

        files = self.files

        manifest_position: int | None
        manifest_position = self.manifest_position

        package_id: None | str
        package_id = self.package_id

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "id": id,
                "status": status,
                "requested_by": requested_by,
                "selection": selection,
                "include_originals": include_originals,
                "requested_at": requested_at,
                "started_at": started_at,
                "finished_at": finished_at,
                "failed_at": failed_at,
                "downloaded_at": downloaded_at,
                "expires_at": expires_at,
                "job": job,
                "error": error,
                "refusal": refusal,
                "report": report,
                "files": files,
                "manifest_position": manifest_position,
                "package_id": package_id,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.report_object import ReportObject
        from ..models.workspace_export_error import WorkspaceExportError
        from ..models.workspace_export_job import WorkspaceExportJob
        from ..models.workspace_export_refusal import WorkspaceExportRefusal

        d = dict(src_dict)
        id = UUID(d.pop("id"))

        status = check_workspace_export_status_status(d.pop("status"))

        def _parse_requested_by(data: object) -> None | UUID:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                requested_by_type_0 = UUID(data)

                return requested_by_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | UUID, data)

        requested_by = _parse_requested_by(d.pop("requested_by"))

        def _parse_selection(data: object) -> list[UUID] | None:
            if data is None:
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
            return cast(list[UUID] | None, data)

        selection = _parse_selection(d.pop("selection"))

        include_originals = d.pop("include_originals")

        requested_at = isoparse(d.pop("requested_at"))

        def _parse_started_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                started_at_type_0 = isoparse(data)

                return started_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        started_at = _parse_started_at(d.pop("started_at"))

        def _parse_finished_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                finished_at_type_0 = isoparse(data)

                return finished_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        finished_at = _parse_finished_at(d.pop("finished_at"))

        def _parse_failed_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                failed_at_type_0 = isoparse(data)

                return failed_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        failed_at = _parse_failed_at(d.pop("failed_at"))

        def _parse_downloaded_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                downloaded_at_type_0 = isoparse(data)

                return downloaded_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        downloaded_at = _parse_downloaded_at(d.pop("downloaded_at"))

        def _parse_expires_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                expires_at_type_0 = isoparse(data)

                return expires_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        expires_at = _parse_expires_at(d.pop("expires_at"))

        def _parse_job(data: object) -> None | WorkspaceExportJob:
            if data is None:
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                job_type_0 = WorkspaceExportJob.from_dict(data)

                return job_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | WorkspaceExportJob, data)

        job = _parse_job(d.pop("job"))

        def _parse_error(data: object) -> None | WorkspaceExportError:
            if data is None:
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                error_type_0 = WorkspaceExportError.from_dict(data)

                return error_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | WorkspaceExportError, data)

        error = _parse_error(d.pop("error"))

        def _parse_refusal(data: object) -> None | WorkspaceExportRefusal:
            if data is None:
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                refusal_type_0 = WorkspaceExportRefusal.from_dict(data)

                return refusal_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | WorkspaceExportRefusal, data)

        refusal = _parse_refusal(d.pop("refusal"))

        def _parse_report(data: object) -> None | ReportObject:
            if data is None:
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                report_type_0 = ReportObject.from_dict(data)

                return report_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | ReportObject, data)

        report = _parse_report(d.pop("report"))

        files = d.pop("files")

        def _parse_manifest_position(data: object) -> int | None:
            if data is None:
                return data
            return cast(int | None, data)

        manifest_position = _parse_manifest_position(d.pop("manifest_position"))

        def _parse_package_id(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        package_id = _parse_package_id(d.pop("package_id"))

        workspace_export_status = cls(
            id=id,
            status=status,
            requested_by=requested_by,
            selection=selection,
            include_originals=include_originals,
            requested_at=requested_at,
            started_at=started_at,
            finished_at=finished_at,
            failed_at=failed_at,
            downloaded_at=downloaded_at,
            expires_at=expires_at,
            job=job,
            error=error,
            refusal=refusal,
            report=report,
            files=files,
            manifest_position=manifest_position,
            package_id=package_id,
        )

        workspace_export_status.additional_properties = d
        return workspace_export_status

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
