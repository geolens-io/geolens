from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast


T = TypeVar("T", bound="ArchiveReleaseRequest")


@_attrs_define
class ArchiveReleaseRequest:
    """
    Attributes:
        confirm_title (str): Must match the title of the job's dataset to confirm the release
        readable_upload_token (None | str | Unset): The `token` of a 409 `upload_readable` answer, to release an upload
            storage can still read and no retry can archive. It names the readable files as they were then; when any of them
            changed, the release gets 409 `upload_readable` again with the current files.
    """

    confirm_title: str
    readable_upload_token: None | str | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        confirm_title = self.confirm_title

        readable_upload_token: None | str | Unset
        if isinstance(self.readable_upload_token, Unset):
            readable_upload_token = UNSET
        else:
            readable_upload_token = self.readable_upload_token

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "confirm_title": confirm_title,
            }
        )
        if readable_upload_token is not UNSET:
            field_dict["readable_upload_token"] = readable_upload_token

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        confirm_title = d.pop("confirm_title")

        def _parse_readable_upload_token(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        readable_upload_token = _parse_readable_upload_token(
            d.pop("readable_upload_token", UNSET)
        )

        archive_release_request = cls(
            confirm_title=confirm_title,
            readable_upload_token=readable_upload_token,
        )

        archive_release_request.additional_properties = d
        return archive_release_request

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
