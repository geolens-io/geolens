from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.map_visibility import check_map_visibility
from ..models.map_visibility import MapVisibility
from dateutil.parser import isoparse
from typing import cast
from uuid import UUID
import datetime


T = TypeVar("T", bound="MapSummaryResponse")


@_attrs_define
class MapSummaryResponse:
    """
    Attributes:
        id (UUID):
        name (str):
        description (None | str):
        visibility (MapVisibility): Who may read a map. A response names `restricted` only to a client
            that sends `X-GeoLens-Map-Visibility: restricted`; any other client
            reads a restricted map as `private`.
        layer_count (int):
        created_at (datetime.datetime):
        updated_at (datetime.datetime):
        thumbnail_url (None | str | Unset):
        thumbnail_updated_at (datetime.datetime | None | Unset):
        has_dashboard (bool | Unset): True when the map shows you at least one dashboard widget. Default: False.
        created_by_username (None | str | Unset): The creating account's name. Null for an anonymous caller.
        created_by (None | Unset | UUID): The creating account's id. Null for an anonymous caller.
    """

    id: UUID
    name: str
    description: None | str
    visibility: MapVisibility
    layer_count: int
    created_at: datetime.datetime
    updated_at: datetime.datetime
    thumbnail_url: None | str | Unset = UNSET
    thumbnail_updated_at: datetime.datetime | None | Unset = UNSET
    has_dashboard: bool | Unset = False
    created_by_username: None | str | Unset = UNSET
    created_by: None | Unset | UUID = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        id = str(self.id)

        name = self.name

        description: None | str
        description = self.description

        visibility: str = self.visibility

        layer_count = self.layer_count

        created_at = self.created_at.isoformat()

        updated_at = self.updated_at.isoformat()

        thumbnail_url: None | str | Unset
        if isinstance(self.thumbnail_url, Unset):
            thumbnail_url = UNSET
        else:
            thumbnail_url = self.thumbnail_url

        thumbnail_updated_at: None | str | Unset
        if isinstance(self.thumbnail_updated_at, Unset):
            thumbnail_updated_at = UNSET
        elif isinstance(self.thumbnail_updated_at, datetime.datetime):
            thumbnail_updated_at = self.thumbnail_updated_at.isoformat()
        else:
            thumbnail_updated_at = self.thumbnail_updated_at

        has_dashboard = self.has_dashboard

        created_by_username: None | str | Unset
        if isinstance(self.created_by_username, Unset):
            created_by_username = UNSET
        else:
            created_by_username = self.created_by_username

        created_by: None | str | Unset
        if isinstance(self.created_by, Unset):
            created_by = UNSET
        elif isinstance(self.created_by, UUID):
            created_by = str(self.created_by)
        else:
            created_by = self.created_by

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "id": id,
                "name": name,
                "description": description,
                "visibility": visibility,
                "layer_count": layer_count,
                "created_at": created_at,
                "updated_at": updated_at,
            }
        )
        if thumbnail_url is not UNSET:
            field_dict["thumbnail_url"] = thumbnail_url
        if thumbnail_updated_at is not UNSET:
            field_dict["thumbnail_updated_at"] = thumbnail_updated_at
        if has_dashboard is not UNSET:
            field_dict["has_dashboard"] = has_dashboard
        if created_by_username is not UNSET:
            field_dict["created_by_username"] = created_by_username
        if created_by is not UNSET:
            field_dict["created_by"] = created_by

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        id = UUID(d.pop("id"))

        name = d.pop("name")

        def _parse_description(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        description = _parse_description(d.pop("description"))

        visibility = check_map_visibility(d.pop("visibility"))

        layer_count = d.pop("layer_count")

        created_at = isoparse(d.pop("created_at"))

        updated_at = isoparse(d.pop("updated_at"))

        def _parse_thumbnail_url(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        thumbnail_url = _parse_thumbnail_url(d.pop("thumbnail_url", UNSET))

        def _parse_thumbnail_updated_at(
            data: object,
        ) -> datetime.datetime | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                thumbnail_updated_at_type_0 = isoparse(data)

                return thumbnail_updated_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None | Unset, data)

        thumbnail_updated_at = _parse_thumbnail_updated_at(
            d.pop("thumbnail_updated_at", UNSET)
        )

        has_dashboard = d.pop("has_dashboard", UNSET)

        def _parse_created_by_username(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        created_by_username = _parse_created_by_username(
            d.pop("created_by_username", UNSET)
        )

        def _parse_created_by(data: object) -> None | Unset | UUID:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                created_by_type_0 = UUID(data)

                return created_by_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | Unset | UUID, data)

        created_by = _parse_created_by(d.pop("created_by", UNSET))

        map_summary_response = cls(
            id=id,
            name=name,
            description=description,
            visibility=visibility,
            layer_count=layer_count,
            created_at=created_at,
            updated_at=updated_at,
            thumbnail_url=thumbnail_url,
            thumbnail_updated_at=thumbnail_updated_at,
            has_dashboard=has_dashboard,
            created_by_username=created_by_username,
            created_by=created_by,
        )

        map_summary_response.additional_properties = d
        return map_summary_response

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
