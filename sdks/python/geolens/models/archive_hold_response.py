from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.archive_hold_response_state import ArchiveHoldResponseState
from ..models.archive_hold_response_state import check_archive_hold_response_state
from typing import cast
from uuid import UUID


T = TypeVar("T", bound="ArchiveHoldResponse")


@_attrs_define
class ArchiveHoldResponse:
    """Where a published job's archive of its original stands.

    ``held``: kept, with its staged upload, for an operator to review, with
    ``reason`` the review reason. ``owed``: the archive is owed and the
    stale-job sweep retries it. ``archived``: this request confirmed the
    archive, so the upload is no longer kept for it. ``released``: an
    administrator accepted that the original may be lost, with ``reason`` the
    review reason the job had. ``not_held``: the job holds nothing, as after
    a confirmed archive. ``already`` is True when the request found this state
    and wrote nothing.

        Attributes:
            id (UUID):
            state (ArchiveHoldResponseState):
            reason (None | str | Unset):
            upload_readable (bool | Unset): On a release: storage could still read the staged upload when it was released,
                so GeoLens will delete it. Default: False.
            already (bool | Unset):  Default: False.
    """

    id: UUID
    state: ArchiveHoldResponseState
    reason: None | str | Unset = UNSET
    upload_readable: bool | Unset = False
    already: bool | Unset = False
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        id = str(self.id)

        state: str = self.state

        reason: None | str | Unset
        if isinstance(self.reason, Unset):
            reason = UNSET
        else:
            reason = self.reason

        upload_readable = self.upload_readable

        already = self.already

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "id": id,
                "state": state,
            }
        )
        if reason is not UNSET:
            field_dict["reason"] = reason
        if upload_readable is not UNSET:
            field_dict["upload_readable"] = upload_readable
        if already is not UNSET:
            field_dict["already"] = already

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        id = UUID(d.pop("id"))

        state = check_archive_hold_response_state(d.pop("state"))

        def _parse_reason(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        reason = _parse_reason(d.pop("reason", UNSET))

        upload_readable = d.pop("upload_readable", UNSET)

        already = d.pop("already", UNSET)

        archive_hold_response = cls(
            id=id,
            state=state,
            reason=reason,
            upload_readable=upload_readable,
            already=already,
        )

        archive_hold_response.additional_properties = d
        return archive_hold_response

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
