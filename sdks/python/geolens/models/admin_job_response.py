from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.admin_job_response_restart_source_type_0 import (
    AdminJobResponseRestartSourceType0,
)
from ..models.admin_job_response_restart_source_type_0 import (
    check_admin_job_response_restart_source_type_0,
)
from ..models.admin_job_response_review_state_type_0 import (
    AdminJobResponseReviewStateType0,
)
from ..models.admin_job_response_review_state_type_0 import (
    check_admin_job_response_review_state_type_0,
)
from ..models.admin_job_response_status import AdminJobResponseStatus
from ..models.admin_job_response_status import check_admin_job_response_status
from dateutil.parser import isoparse
from typing import cast
from uuid import UUID
import datetime

if TYPE_CHECKING:
    from ..models.admin_job_response_user_metadata_type_0 import (
        AdminJobResponseUserMetadataType0,
    )


T = TypeVar("T", bound="AdminJobResponse")


@_attrs_define
class AdminJobResponse:
    """
    Attributes:
        id (UUID): Unique ingestion job identifier.
        status (AdminJobResponseStatus): Current job status: 'pending', 'running', 'complete', 'failed', 'cancelled', or
            'fanned_out' (a multi-layer upload split into per-layer child jobs).
        source_filename (None | str): Original filename of the uploaded file, if applicable.
        dataset_id (None | UUID): ID of the dataset created by this job, if completed successfully.
        error_message (None | str): Error details if the job failed.
        can_retry (bool): Whether the failed job can be retried with its retained source.
        retry_reason (None | str): Why the job cannot be retried, when retry is unavailable.
        user_metadata (AdminJobResponseUserMetadataType0 | None): Metadata captured with the job: the fields supplied at
            upload and commit (title, summary, tags, visibility, file_type, vrt_type, etc.) and outcomes such as warnings.
            Heterogeneous shape across ingest paths. Worker bookkeeping, such as staging keys and unpublished artifacts, is
            left out; null when nothing else is recorded.
        created_by (None | UUID): ID of the user who initiated the job.
        username (None | str): Username of the user who initiated the job.
        started_at (datetime.datetime | None): Timestamp when the worker began processing the job.
        completed_at (datetime.datetime | None): Timestamp when the job finished (success or failure).
        created_at (datetime.datetime): Timestamp when the job was queued.
        error_code (None | str | Unset): Stable code for a fixed failure reason, so a client can show it in the reader's
            language; `error_message` keeps its English text. Null when the reason is free text.
        review_state (AdminJobResponseReviewStateType0 | None | Unset): Set on a replacement the pipeline held for
            review rather than failed: 'awaiting' while the held run still needs a decision, 'resolved' once it was
            accepted. Null for every other job.
        source_url (None | str | Unset): URL a service or file URL import was started from, with userinfo and credential
            query values redacted. Null for every other job.
        restart_source (AdminJobResponseRestartSourceType0 | None | Unset): Import tab a failed job whose retry is
            refused can be started again from: 'url' for a file URL import, 'service' for a service import. Null otherwise.
        archive_upload_path (None | str | Unset): Where the job records its staged original, for a published job whose
            archive is held for review: a file path or a storage key. Null for every other job.
    """

    id: UUID
    status: AdminJobResponseStatus
    source_filename: None | str
    dataset_id: None | UUID
    error_message: None | str
    can_retry: bool
    retry_reason: None | str
    user_metadata: AdminJobResponseUserMetadataType0 | None
    created_by: None | UUID
    username: None | str
    started_at: datetime.datetime | None
    completed_at: datetime.datetime | None
    created_at: datetime.datetime
    error_code: None | str | Unset = UNSET
    review_state: AdminJobResponseReviewStateType0 | None | Unset = UNSET
    source_url: None | str | Unset = UNSET
    restart_source: AdminJobResponseRestartSourceType0 | None | Unset = UNSET
    archive_upload_path: None | str | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.admin_job_response_user_metadata_type_0 import (
            AdminJobResponseUserMetadataType0,
        )

        id = str(self.id)

        status: str = self.status

        source_filename: None | str
        source_filename = self.source_filename

        dataset_id: None | str
        if isinstance(self.dataset_id, UUID):
            dataset_id = str(self.dataset_id)
        else:
            dataset_id = self.dataset_id

        error_message: None | str
        error_message = self.error_message

        can_retry = self.can_retry

        retry_reason: None | str
        retry_reason = self.retry_reason

        user_metadata: dict[str, Any] | None
        if isinstance(self.user_metadata, AdminJobResponseUserMetadataType0):
            user_metadata = self.user_metadata.to_dict()
        else:
            user_metadata = self.user_metadata

        created_by: None | str
        if isinstance(self.created_by, UUID):
            created_by = str(self.created_by)
        else:
            created_by = self.created_by

        username: None | str
        username = self.username

        started_at: None | str
        if isinstance(self.started_at, datetime.datetime):
            started_at = self.started_at.isoformat()
        else:
            started_at = self.started_at

        completed_at: None | str
        if isinstance(self.completed_at, datetime.datetime):
            completed_at = self.completed_at.isoformat()
        else:
            completed_at = self.completed_at

        created_at = self.created_at.isoformat()

        error_code: None | str | Unset
        if isinstance(self.error_code, Unset):
            error_code = UNSET
        else:
            error_code = self.error_code

        review_state: None | str | Unset
        if isinstance(self.review_state, Unset):
            review_state = UNSET
        elif isinstance(self.review_state, str):
            review_state = self.review_state
        else:
            review_state = self.review_state

        source_url: None | str | Unset
        if isinstance(self.source_url, Unset):
            source_url = UNSET
        else:
            source_url = self.source_url

        restart_source: None | str | Unset
        if isinstance(self.restart_source, Unset):
            restart_source = UNSET
        elif isinstance(self.restart_source, str):
            restart_source = self.restart_source
        else:
            restart_source = self.restart_source

        archive_upload_path: None | str | Unset
        if isinstance(self.archive_upload_path, Unset):
            archive_upload_path = UNSET
        else:
            archive_upload_path = self.archive_upload_path

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "id": id,
                "status": status,
                "source_filename": source_filename,
                "dataset_id": dataset_id,
                "error_message": error_message,
                "can_retry": can_retry,
                "retry_reason": retry_reason,
                "user_metadata": user_metadata,
                "created_by": created_by,
                "username": username,
                "started_at": started_at,
                "completed_at": completed_at,
                "created_at": created_at,
            }
        )
        if error_code is not UNSET:
            field_dict["error_code"] = error_code
        if review_state is not UNSET:
            field_dict["review_state"] = review_state
        if source_url is not UNSET:
            field_dict["source_url"] = source_url
        if restart_source is not UNSET:
            field_dict["restart_source"] = restart_source
        if archive_upload_path is not UNSET:
            field_dict["archive_upload_path"] = archive_upload_path

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.admin_job_response_user_metadata_type_0 import (
            AdminJobResponseUserMetadataType0,
        )

        d = dict(src_dict)
        id = UUID(d.pop("id"))

        status = check_admin_job_response_status(d.pop("status"))

        def _parse_source_filename(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        source_filename = _parse_source_filename(d.pop("source_filename"))

        def _parse_dataset_id(data: object) -> None | UUID:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                dataset_id_type_0 = UUID(data)

                return dataset_id_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | UUID, data)

        dataset_id = _parse_dataset_id(d.pop("dataset_id"))

        def _parse_error_message(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        error_message = _parse_error_message(d.pop("error_message"))

        can_retry = d.pop("can_retry")

        def _parse_retry_reason(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        retry_reason = _parse_retry_reason(d.pop("retry_reason"))

        def _parse_user_metadata(
            data: object,
        ) -> AdminJobResponseUserMetadataType0 | None:
            if data is None:
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                user_metadata_type_0 = AdminJobResponseUserMetadataType0.from_dict(data)

                return user_metadata_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(AdminJobResponseUserMetadataType0 | None, data)

        user_metadata = _parse_user_metadata(d.pop("user_metadata"))

        def _parse_created_by(data: object) -> None | UUID:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                created_by_type_0 = UUID(data)

                return created_by_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | UUID, data)

        created_by = _parse_created_by(d.pop("created_by"))

        def _parse_username(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        username = _parse_username(d.pop("username"))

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

        def _parse_completed_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                completed_at_type_0 = isoparse(data)

                return completed_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        completed_at = _parse_completed_at(d.pop("completed_at"))

        created_at = isoparse(d.pop("created_at"))

        def _parse_error_code(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        error_code = _parse_error_code(d.pop("error_code", UNSET))

        def _parse_review_state(
            data: object,
        ) -> AdminJobResponseReviewStateType0 | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                review_state_type_0 = check_admin_job_response_review_state_type_0(data)

                return review_state_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(AdminJobResponseReviewStateType0 | None | Unset, data)

        review_state = _parse_review_state(d.pop("review_state", UNSET))

        def _parse_source_url(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        source_url = _parse_source_url(d.pop("source_url", UNSET))

        def _parse_restart_source(
            data: object,
        ) -> AdminJobResponseRestartSourceType0 | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                restart_source_type_0 = check_admin_job_response_restart_source_type_0(
                    data
                )

                return restart_source_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(AdminJobResponseRestartSourceType0 | None | Unset, data)

        restart_source = _parse_restart_source(d.pop("restart_source", UNSET))

        def _parse_archive_upload_path(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        archive_upload_path = _parse_archive_upload_path(
            d.pop("archive_upload_path", UNSET)
        )

        admin_job_response = cls(
            id=id,
            status=status,
            source_filename=source_filename,
            dataset_id=dataset_id,
            error_message=error_message,
            can_retry=can_retry,
            retry_reason=retry_reason,
            user_metadata=user_metadata,
            created_by=created_by,
            username=username,
            started_at=started_at,
            completed_at=completed_at,
            created_at=created_at,
            error_code=error_code,
            review_state=review_state,
            source_url=source_url,
            restart_source=restart_source,
            archive_upload_path=archive_upload_path,
        )

        admin_job_response.additional_properties = d
        return admin_job_response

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
