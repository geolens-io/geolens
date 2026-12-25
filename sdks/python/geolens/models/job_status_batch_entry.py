from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.job_status_batch_entry_current_step_type_0 import (
    check_job_status_batch_entry_current_step_type_0,
)
from ..models.job_status_batch_entry_current_step_type_0 import (
    JobStatusBatchEntryCurrentStepType0,
)
from ..models.job_status_batch_entry_status_type_0 import (
    check_job_status_batch_entry_status_type_0,
)
from ..models.job_status_batch_entry_status_type_0 import JobStatusBatchEntryStatusType0
from typing import cast
from typing import Literal
from uuid import UUID

if TYPE_CHECKING:
    from ..models.dbf_truncation_collision_warning import DbfTruncationCollisionWarning
    from ..models.job_refresh_run_summary import JobRefreshRunSummary
    from ..models.job_retention_paused import JobRetentionPaused
    from ..models.job_source_parts_skipped import JobSourcePartsSkipped
    from ..models.manifest_attribute_unmatched_warning import (
        ManifestAttributeUnmatchedWarning,
    )
    from ..models.manifest_collection_refused_warning import (
        ManifestCollectionRefusedWarning,
    )
    from ..models.manifest_groups_left_off_warning import ManifestGroupsLeftOffWarning
    from ..models.manifest_public_fallback_warning import ManifestPublicFallbackWarning
    from ..models.manifest_widening_kept_warning import ManifestWideningKeptWarning
    from ..models.mercator_clip_warning import MercatorClipWarning
    from ..models.reserved_rename_warning import ReservedRenameWarning
    from ..models.zm_dropped_warning import ZmDroppedWarning


T = TypeVar("T", bound="JobStatusBatchEntry")


@_attrs_define
class JobStatusBatchEntry:
    """
    Attributes:
        id (UUID):
        status (JobStatusBatchEntryStatusType0 | Literal['not_found']): Job status. `not_found` covers an unknown id and
            a job the caller may not read alike.
        dataset_id (None | Unset | UUID):
        progress (float | None | Unset):
        current_step (JobStatusBatchEntryCurrentStepType0 | None | Unset):
        error_code (None | str | Unset):
        warnings (list[DbfTruncationCollisionWarning | ManifestAttributeUnmatchedWarning |
            ManifestCollectionRefusedWarning | ManifestGroupsLeftOffWarning | ManifestPublicFallbackWarning |
            ManifestWideningKeptWarning | MercatorClipWarning | ReservedRenameWarning | ZmDroppedWarning] | Unset):
        can_retry (bool | Unset):  Default: False.
        refresh_run (JobRefreshRunSummary | None | Unset): The refresh run bound to a reupload or manifest update job.
        accepted_by_job_id (None | Unset | UUID): For a replacement held for review and since accepted: the job the
            accept queued, which publishes it. Poll that id from here on. Null otherwise.
        retention_paused (JobRetentionPaused | None | Unset): Set when this job replaced the dataset's data and paused
            its row retention, because the new data has rows older than the rule keeps. No row was deleted. Retention stays
            off until someone saves the rule again, under Structure > Retention or with `PUT
            /datasets/{dataset_id}/retention/`. Null otherwise, also when a rule was paused for another reason: the
            dataset's `paused_retention` covers every pause.
        source_parts_skipped (JobSourcePartsSkipped | None | Unset): Set when the import left out parts of its file
            without being asked to. Null otherwise.
    """

    id: UUID
    status: JobStatusBatchEntryStatusType0 | Literal["not_found"]
    dataset_id: None | Unset | UUID = UNSET
    progress: float | None | Unset = UNSET
    current_step: JobStatusBatchEntryCurrentStepType0 | None | Unset = UNSET
    error_code: None | str | Unset = UNSET
    warnings: (
        list[
            DbfTruncationCollisionWarning
            | ManifestAttributeUnmatchedWarning
            | ManifestCollectionRefusedWarning
            | ManifestGroupsLeftOffWarning
            | ManifestPublicFallbackWarning
            | ManifestWideningKeptWarning
            | MercatorClipWarning
            | ReservedRenameWarning
            | ZmDroppedWarning
        ]
        | Unset
    ) = UNSET
    can_retry: bool | Unset = False
    refresh_run: JobRefreshRunSummary | None | Unset = UNSET
    accepted_by_job_id: None | Unset | UUID = UNSET
    retention_paused: JobRetentionPaused | None | Unset = UNSET
    source_parts_skipped: JobSourcePartsSkipped | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.dbf_truncation_collision_warning import (
            DbfTruncationCollisionWarning,
        )
        from ..models.job_refresh_run_summary import JobRefreshRunSummary
        from ..models.job_retention_paused import JobRetentionPaused
        from ..models.job_source_parts_skipped import JobSourcePartsSkipped
        from ..models.manifest_attribute_unmatched_warning import (
            ManifestAttributeUnmatchedWarning,
        )
        from ..models.manifest_collection_refused_warning import (
            ManifestCollectionRefusedWarning,
        )
        from ..models.manifest_groups_left_off_warning import (
            ManifestGroupsLeftOffWarning,
        )
        from ..models.manifest_public_fallback_warning import (
            ManifestPublicFallbackWarning,
        )
        from ..models.mercator_clip_warning import MercatorClipWarning
        from ..models.reserved_rename_warning import ReservedRenameWarning
        from ..models.zm_dropped_warning import ZmDroppedWarning

        id = str(self.id)

        status: Literal["not_found"] | str
        if isinstance(self.status, str):
            status = self.status
        else:
            status = self.status

        dataset_id: None | str | Unset
        if isinstance(self.dataset_id, Unset):
            dataset_id = UNSET
        elif isinstance(self.dataset_id, UUID):
            dataset_id = str(self.dataset_id)
        else:
            dataset_id = self.dataset_id

        progress: float | None | Unset
        if isinstance(self.progress, Unset):
            progress = UNSET
        else:
            progress = self.progress

        current_step: None | str | Unset
        if isinstance(self.current_step, Unset):
            current_step = UNSET
        elif isinstance(self.current_step, str):
            current_step = self.current_step
        else:
            current_step = self.current_step

        error_code: None | str | Unset
        if isinstance(self.error_code, Unset):
            error_code = UNSET
        else:
            error_code = self.error_code

        warnings: list[dict[str, Any]] | Unset = UNSET
        if not isinstance(self.warnings, Unset):
            warnings = []
            for warnings_item_data in self.warnings:
                warnings_item: dict[str, Any]
                if isinstance(warnings_item_data, ReservedRenameWarning):
                    warnings_item = warnings_item_data.to_dict()
                elif isinstance(warnings_item_data, DbfTruncationCollisionWarning):
                    warnings_item = warnings_item_data.to_dict()
                elif isinstance(warnings_item_data, MercatorClipWarning):
                    warnings_item = warnings_item_data.to_dict()
                elif isinstance(warnings_item_data, ZmDroppedWarning):
                    warnings_item = warnings_item_data.to_dict()
                elif isinstance(warnings_item_data, ManifestCollectionRefusedWarning):
                    warnings_item = warnings_item_data.to_dict()
                elif isinstance(warnings_item_data, ManifestAttributeUnmatchedWarning):
                    warnings_item = warnings_item_data.to_dict()
                elif isinstance(warnings_item_data, ManifestPublicFallbackWarning):
                    warnings_item = warnings_item_data.to_dict()
                elif isinstance(warnings_item_data, ManifestGroupsLeftOffWarning):
                    warnings_item = warnings_item_data.to_dict()
                else:
                    warnings_item = warnings_item_data.to_dict()

                warnings.append(warnings_item)

        can_retry = self.can_retry

        refresh_run: dict[str, Any] | None | Unset
        if isinstance(self.refresh_run, Unset):
            refresh_run = UNSET
        elif isinstance(self.refresh_run, JobRefreshRunSummary):
            refresh_run = self.refresh_run.to_dict()
        else:
            refresh_run = self.refresh_run

        accepted_by_job_id: None | str | Unset
        if isinstance(self.accepted_by_job_id, Unset):
            accepted_by_job_id = UNSET
        elif isinstance(self.accepted_by_job_id, UUID):
            accepted_by_job_id = str(self.accepted_by_job_id)
        else:
            accepted_by_job_id = self.accepted_by_job_id

        retention_paused: dict[str, Any] | None | Unset
        if isinstance(self.retention_paused, Unset):
            retention_paused = UNSET
        elif isinstance(self.retention_paused, JobRetentionPaused):
            retention_paused = self.retention_paused.to_dict()
        else:
            retention_paused = self.retention_paused

        source_parts_skipped: dict[str, Any] | None | Unset
        if isinstance(self.source_parts_skipped, Unset):
            source_parts_skipped = UNSET
        elif isinstance(self.source_parts_skipped, JobSourcePartsSkipped):
            source_parts_skipped = self.source_parts_skipped.to_dict()
        else:
            source_parts_skipped = self.source_parts_skipped

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "id": id,
                "status": status,
            }
        )
        if dataset_id is not UNSET:
            field_dict["dataset_id"] = dataset_id
        if progress is not UNSET:
            field_dict["progress"] = progress
        if current_step is not UNSET:
            field_dict["current_step"] = current_step
        if error_code is not UNSET:
            field_dict["error_code"] = error_code
        if warnings is not UNSET:
            field_dict["warnings"] = warnings
        if can_retry is not UNSET:
            field_dict["can_retry"] = can_retry
        if refresh_run is not UNSET:
            field_dict["refresh_run"] = refresh_run
        if accepted_by_job_id is not UNSET:
            field_dict["accepted_by_job_id"] = accepted_by_job_id
        if retention_paused is not UNSET:
            field_dict["retention_paused"] = retention_paused
        if source_parts_skipped is not UNSET:
            field_dict["source_parts_skipped"] = source_parts_skipped

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.dbf_truncation_collision_warning import (
            DbfTruncationCollisionWarning,
        )
        from ..models.job_refresh_run_summary import JobRefreshRunSummary
        from ..models.job_retention_paused import JobRetentionPaused
        from ..models.job_source_parts_skipped import JobSourcePartsSkipped
        from ..models.manifest_attribute_unmatched_warning import (
            ManifestAttributeUnmatchedWarning,
        )
        from ..models.manifest_collection_refused_warning import (
            ManifestCollectionRefusedWarning,
        )
        from ..models.manifest_groups_left_off_warning import (
            ManifestGroupsLeftOffWarning,
        )
        from ..models.manifest_public_fallback_warning import (
            ManifestPublicFallbackWarning,
        )
        from ..models.manifest_widening_kept_warning import ManifestWideningKeptWarning
        from ..models.mercator_clip_warning import MercatorClipWarning
        from ..models.reserved_rename_warning import ReservedRenameWarning
        from ..models.zm_dropped_warning import ZmDroppedWarning

        d = dict(src_dict)
        id = UUID(d.pop("id"))

        def _parse_status(
            data: object,
        ) -> JobStatusBatchEntryStatusType0 | Literal["not_found"]:
            try:
                if not isinstance(data, str):
                    raise TypeError()
                status_type_0 = check_job_status_batch_entry_status_type_0(data)

                return status_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            status_type_1 = cast(Literal["not_found"], data)
            if status_type_1 != "not_found":
                raise ValueError(
                    f"status_type_1 must match const 'not_found', got '{status_type_1}'"
                )
            return status_type_1

        status = _parse_status(d.pop("status"))

        def _parse_dataset_id(data: object) -> None | Unset | UUID:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                dataset_id_type_0 = UUID(data)

                return dataset_id_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | Unset | UUID, data)

        dataset_id = _parse_dataset_id(d.pop("dataset_id", UNSET))

        def _parse_progress(data: object) -> float | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(float | None | Unset, data)

        progress = _parse_progress(d.pop("progress", UNSET))

        def _parse_current_step(
            data: object,
        ) -> JobStatusBatchEntryCurrentStepType0 | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                current_step_type_0 = check_job_status_batch_entry_current_step_type_0(
                    data
                )

                return current_step_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(JobStatusBatchEntryCurrentStepType0 | None | Unset, data)

        current_step = _parse_current_step(d.pop("current_step", UNSET))

        def _parse_error_code(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        error_code = _parse_error_code(d.pop("error_code", UNSET))

        _warnings = d.pop("warnings", UNSET)
        warnings: (
            list[
                DbfTruncationCollisionWarning
                | ManifestAttributeUnmatchedWarning
                | ManifestCollectionRefusedWarning
                | ManifestGroupsLeftOffWarning
                | ManifestPublicFallbackWarning
                | ManifestWideningKeptWarning
                | MercatorClipWarning
                | ReservedRenameWarning
                | ZmDroppedWarning
            ]
            | Unset
        ) = UNSET
        if _warnings is not UNSET:
            warnings = []
            for warnings_item_data in _warnings:

                def _parse_warnings_item(
                    data: object,
                ) -> (
                    DbfTruncationCollisionWarning
                    | ManifestAttributeUnmatchedWarning
                    | ManifestCollectionRefusedWarning
                    | ManifestGroupsLeftOffWarning
                    | ManifestPublicFallbackWarning
                    | ManifestWideningKeptWarning
                    | MercatorClipWarning
                    | ReservedRenameWarning
                    | ZmDroppedWarning
                ):
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_0 = ReservedRenameWarning.from_dict(data)

                        return warnings_item_type_0
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_1 = DbfTruncationCollisionWarning.from_dict(
                            data
                        )

                        return warnings_item_type_1
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_2 = MercatorClipWarning.from_dict(data)

                        return warnings_item_type_2
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_3 = ZmDroppedWarning.from_dict(data)

                        return warnings_item_type_3
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_4 = (
                            ManifestCollectionRefusedWarning.from_dict(data)
                        )

                        return warnings_item_type_4
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_5 = (
                            ManifestAttributeUnmatchedWarning.from_dict(data)
                        )

                        return warnings_item_type_5
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_6 = ManifestPublicFallbackWarning.from_dict(
                            data
                        )

                        return warnings_item_type_6
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    try:
                        if not isinstance(data, dict):
                            raise TypeError()
                        warnings_item_type_7 = ManifestGroupsLeftOffWarning.from_dict(
                            data
                        )

                        return warnings_item_type_7
                    except (TypeError, ValueError, AttributeError, KeyError):
                        pass
                    if not isinstance(data, dict):
                        raise TypeError()
                    warnings_item_type_8 = ManifestWideningKeptWarning.from_dict(data)

                    return warnings_item_type_8

                warnings_item = _parse_warnings_item(warnings_item_data)

                warnings.append(warnings_item)

        can_retry = d.pop("can_retry", UNSET)

        def _parse_refresh_run(data: object) -> JobRefreshRunSummary | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                refresh_run_type_0 = JobRefreshRunSummary.from_dict(data)

                return refresh_run_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(JobRefreshRunSummary | None | Unset, data)

        refresh_run = _parse_refresh_run(d.pop("refresh_run", UNSET))

        def _parse_accepted_by_job_id(data: object) -> None | Unset | UUID:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                accepted_by_job_id_type_0 = UUID(data)

                return accepted_by_job_id_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | Unset | UUID, data)

        accepted_by_job_id = _parse_accepted_by_job_id(
            d.pop("accepted_by_job_id", UNSET)
        )

        def _parse_retention_paused(data: object) -> JobRetentionPaused | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                retention_paused_type_0 = JobRetentionPaused.from_dict(data)

                return retention_paused_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(JobRetentionPaused | None | Unset, data)

        retention_paused = _parse_retention_paused(d.pop("retention_paused", UNSET))

        def _parse_source_parts_skipped(
            data: object,
        ) -> JobSourcePartsSkipped | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                source_parts_skipped_type_0 = JobSourcePartsSkipped.from_dict(data)

                return source_parts_skipped_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(JobSourcePartsSkipped | None | Unset, data)

        source_parts_skipped = _parse_source_parts_skipped(
            d.pop("source_parts_skipped", UNSET)
        )

        job_status_batch_entry = cls(
            id=id,
            status=status,
            dataset_id=dataset_id,
            progress=progress,
            current_step=current_step,
            error_code=error_code,
            warnings=warnings,
            can_retry=can_retry,
            refresh_run=refresh_run,
            accepted_by_job_id=accepted_by_job_id,
            retention_paused=retention_paused,
            source_parts_skipped=source_parts_skipped,
        )

        job_status_batch_entry.additional_properties = d
        return job_status_batch_entry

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
