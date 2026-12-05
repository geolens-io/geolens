from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast
from uuid import UUID


T = TypeVar("T", bound="BulkRegisterResult")


@_attrs_define
class BulkRegisterResult:
    """
    Attributes:
        table_name (str): Source table that was processed.
        status (str): Per-row outcome: 'success', 'skipped', or 'error'.
        dataset_id (None | Unset | UUID): ID of the created dataset on success.
        title (None | str | Unset): Title of the created dataset on success.
        error (None | str | Unset): Error message on failure.
        refusal_code (None | str | Unset): Stable code for a known refusal, beside its English message: one of
            source_geom_4326_curved, source_geometry_misnamed, source_gid_repeated, source_gid_unusable,
            source_matview_unpopulated, source_prepare_failed, source_srid_undeclared, source_table_analysis_output,
            source_table_missing, source_table_name_invalid, source_table_name_retired, source_table_previous_version,
            source_table_registered, source_table_staging, source_view_geom_4326_missing, source_view_gid_missing,
            source_view_gid_unusable, source_view_srid_undeclared. Null for any other outcome.
    """

    table_name: str
    status: str
    dataset_id: None | Unset | UUID = UNSET
    title: None | str | Unset = UNSET
    error: None | str | Unset = UNSET
    refusal_code: None | str | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        table_name = self.table_name

        status = self.status

        dataset_id: None | str | Unset
        if isinstance(self.dataset_id, Unset):
            dataset_id = UNSET
        elif isinstance(self.dataset_id, UUID):
            dataset_id = str(self.dataset_id)
        else:
            dataset_id = self.dataset_id

        title: None | str | Unset
        if isinstance(self.title, Unset):
            title = UNSET
        else:
            title = self.title

        error: None | str | Unset
        if isinstance(self.error, Unset):
            error = UNSET
        else:
            error = self.error

        refusal_code: None | str | Unset
        if isinstance(self.refusal_code, Unset):
            refusal_code = UNSET
        else:
            refusal_code = self.refusal_code

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "table_name": table_name,
                "status": status,
            }
        )
        if dataset_id is not UNSET:
            field_dict["dataset_id"] = dataset_id
        if title is not UNSET:
            field_dict["title"] = title
        if error is not UNSET:
            field_dict["error"] = error
        if refusal_code is not UNSET:
            field_dict["refusal_code"] = refusal_code

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        table_name = d.pop("table_name")

        status = d.pop("status")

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

        def _parse_title(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        title = _parse_title(d.pop("title", UNSET))

        def _parse_error(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        error = _parse_error(d.pop("error", UNSET))

        def _parse_refusal_code(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        refusal_code = _parse_refusal_code(d.pop("refusal_code", UNSET))

        bulk_register_result = cls(
            table_name=table_name,
            status=status,
            dataset_id=dataset_id,
            title=title,
            error=error,
            refusal_code=refusal_code,
        )

        bulk_register_result.additional_properties = d
        return bulk_register_result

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
