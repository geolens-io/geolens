from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from dateutil.parser import isoparse
from typing import cast
import datetime

if TYPE_CHECKING:
    from ..models.embed_token_created_response import EmbedTokenCreatedResponse


T = TypeVar("T", bound="ShareTokenRotatedResponse")


@_attrs_define
class ShareTokenRotatedResponse:
    """
    Attributes:
        token (str): Raw token on create, hint on retrieve
        share_url (None | str | Unset): Full shareable URL — only returned on create
        share_url_absolute (None | str | Unset): share_url on the public app URL; create only
        viewer_url (None | str | Unset): The map page on the public app URL
        expires_at (datetime.datetime | None | Unset):
        is_active (bool | Unset):  Default: True.
        embed_token (EmbedTokenCreatedResponse | None | Unset): The new embed token, or null if the map had no active
            one
    """

    token: str
    share_url: None | str | Unset = UNSET
    share_url_absolute: None | str | Unset = UNSET
    viewer_url: None | str | Unset = UNSET
    expires_at: datetime.datetime | None | Unset = UNSET
    is_active: bool | Unset = True
    embed_token: EmbedTokenCreatedResponse | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.embed_token_created_response import EmbedTokenCreatedResponse

        token = self.token

        share_url: None | str | Unset
        if isinstance(self.share_url, Unset):
            share_url = UNSET
        else:
            share_url = self.share_url

        share_url_absolute: None | str | Unset
        if isinstance(self.share_url_absolute, Unset):
            share_url_absolute = UNSET
        else:
            share_url_absolute = self.share_url_absolute

        viewer_url: None | str | Unset
        if isinstance(self.viewer_url, Unset):
            viewer_url = UNSET
        else:
            viewer_url = self.viewer_url

        expires_at: None | str | Unset
        if isinstance(self.expires_at, Unset):
            expires_at = UNSET
        elif isinstance(self.expires_at, datetime.datetime):
            expires_at = self.expires_at.isoformat()
        else:
            expires_at = self.expires_at

        is_active = self.is_active

        embed_token: dict[str, Any] | None | Unset
        if isinstance(self.embed_token, Unset):
            embed_token = UNSET
        elif isinstance(self.embed_token, EmbedTokenCreatedResponse):
            embed_token = self.embed_token.to_dict()
        else:
            embed_token = self.embed_token

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "token": token,
            }
        )
        if share_url is not UNSET:
            field_dict["share_url"] = share_url
        if share_url_absolute is not UNSET:
            field_dict["share_url_absolute"] = share_url_absolute
        if viewer_url is not UNSET:
            field_dict["viewer_url"] = viewer_url
        if expires_at is not UNSET:
            field_dict["expires_at"] = expires_at
        if is_active is not UNSET:
            field_dict["is_active"] = is_active
        if embed_token is not UNSET:
            field_dict["embed_token"] = embed_token

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.embed_token_created_response import EmbedTokenCreatedResponse

        d = dict(src_dict)
        token = d.pop("token")

        def _parse_share_url(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        share_url = _parse_share_url(d.pop("share_url", UNSET))

        def _parse_share_url_absolute(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        share_url_absolute = _parse_share_url_absolute(
            d.pop("share_url_absolute", UNSET)
        )

        def _parse_viewer_url(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        viewer_url = _parse_viewer_url(d.pop("viewer_url", UNSET))

        def _parse_expires_at(data: object) -> datetime.datetime | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                expires_at_type_0 = isoparse(data)

                return expires_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None | Unset, data)

        expires_at = _parse_expires_at(d.pop("expires_at", UNSET))

        is_active = d.pop("is_active", UNSET)

        def _parse_embed_token(
            data: object,
        ) -> EmbedTokenCreatedResponse | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                embed_token_type_0 = EmbedTokenCreatedResponse.from_dict(data)

                return embed_token_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(EmbedTokenCreatedResponse | None | Unset, data)

        embed_token = _parse_embed_token(d.pop("embed_token", UNSET))

        share_token_rotated_response = cls(
            token=token,
            share_url=share_url,
            share_url_absolute=share_url_absolute,
            viewer_url=viewer_url,
            expires_at=expires_at,
            is_active=is_active,
            embed_token=embed_token,
        )

        share_token_rotated_response.additional_properties = d
        return share_token_rotated_response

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
