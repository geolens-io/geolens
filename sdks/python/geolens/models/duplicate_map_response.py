from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.map_visibility import check_map_visibility
from ..models.map_visibility import MapVisibility
from dateutil.parser import isoparse
from typing import cast
from uuid import UUID
import datetime

if TYPE_CHECKING:
    from ..models.basemap_config import BasemapConfig
    from ..models.dashboard_config import DashboardConfig
    from ..models.group_ref import GroupRef
    from ..models.map_bookmark import MapBookmark
    from ..models.map_layer_response import MapLayerResponse
    from ..models.reader_theme import ReaderTheme
    from ..models.terrain_config import TerrainConfig


T = TypeVar("T", bound="DuplicateMapResponse")


@_attrs_define
class DuplicateMapResponse:
    """
    Attributes:
        id (UUID):
        name (str):
        description (None | str):
        center_lng (float | None):
        center_lat (float | None):
        zoom (float | None):
        bearing (float):
        pitch (float):
        basemap_style (str):
        show_basemap_labels (bool):
        visibility (MapVisibility): Who may read a map. A response names `restricted` only to a client
            that sends `X-GeoLens-Map-Visibility: restricted`; any other client
            reads a restricted map as `private`.
        created_by (None | UUID): The creating account's id. Null for an anonymous caller.
        created_at (datetime.datetime):
        updated_at (datetime.datetime):
        layers (list[MapLayerResponse]):
        layer_count (int):
        notes (None | str | Unset):
        show_attribute_table (bool | Unset): Whether viewers offer each layer's attribute table. Embed tokens for the
            map may read a layer's rows only while it is on; the columns they may read come from each dataset's tile column
            allowlist. Default: True.
        basemap_config (BasemapConfig | None | Unset):
        terrain_config (None | TerrainConfig | Unset):
        dashboard_config (DashboardConfig | None | Unset):
        bookmarks (list[MapBookmark] | Unset):
        thumbnail_url (None | str | Unset):
        og_image_url (None | str | Unset):
        forked_from_id (None | Unset | UUID): Source map UUID if this is a fork
        forked_from_name (None | str | Unset):
        created_by_username (None | str | Unset): The creating account's name. Null for an anonymous caller.
        plugins (list[str] | None | Unset):
        legend_title (None | str | Unset):
        groups (list[GroupRef] | None | Unset): The sharing groups the map is shared with, by name. Set on the detail
            endpoint for the owner and admins only; null elsewhere.
        reader_theme (None | ReaderTheme | Unset): The theme a branding extension sets for the map's viewer and
            dashboard; null without one. The Builder ignores it.
        excluded_layer_count (int | Unset): Layers skipped due to access restrictions Default: 0.
    """

    id: UUID
    name: str
    description: None | str
    center_lng: float | None
    center_lat: float | None
    zoom: float | None
    bearing: float
    pitch: float
    basemap_style: str
    show_basemap_labels: bool
    visibility: MapVisibility
    created_by: None | UUID
    created_at: datetime.datetime
    updated_at: datetime.datetime
    layers: list[MapLayerResponse]
    layer_count: int
    notes: None | str | Unset = UNSET
    show_attribute_table: bool | Unset = True
    basemap_config: BasemapConfig | None | Unset = UNSET
    terrain_config: None | TerrainConfig | Unset = UNSET
    dashboard_config: DashboardConfig | None | Unset = UNSET
    bookmarks: list[MapBookmark] | Unset = UNSET
    thumbnail_url: None | str | Unset = UNSET
    og_image_url: None | str | Unset = UNSET
    forked_from_id: None | Unset | UUID = UNSET
    forked_from_name: None | str | Unset = UNSET
    created_by_username: None | str | Unset = UNSET
    plugins: list[str] | None | Unset = UNSET
    legend_title: None | str | Unset = UNSET
    groups: list[GroupRef] | None | Unset = UNSET
    reader_theme: None | ReaderTheme | Unset = UNSET
    excluded_layer_count: int | Unset = 0
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.basemap_config import BasemapConfig
        from ..models.dashboard_config import DashboardConfig
        from ..models.reader_theme import ReaderTheme
        from ..models.terrain_config import TerrainConfig

        id = str(self.id)

        name = self.name

        description: None | str
        description = self.description

        center_lng: float | None
        center_lng = self.center_lng

        center_lat: float | None
        center_lat = self.center_lat

        zoom: float | None
        zoom = self.zoom

        bearing = self.bearing

        pitch = self.pitch

        basemap_style = self.basemap_style

        show_basemap_labels = self.show_basemap_labels

        visibility: str = self.visibility

        created_by: None | str
        if isinstance(self.created_by, UUID):
            created_by = str(self.created_by)
        else:
            created_by = self.created_by

        created_at = self.created_at.isoformat()

        updated_at = self.updated_at.isoformat()

        layers = []
        for layers_item_data in self.layers:
            layers_item = layers_item_data.to_dict()
            layers.append(layers_item)

        layer_count = self.layer_count

        notes: None | str | Unset
        if isinstance(self.notes, Unset):
            notes = UNSET
        else:
            notes = self.notes

        show_attribute_table = self.show_attribute_table

        basemap_config: dict[str, Any] | None | Unset
        if isinstance(self.basemap_config, Unset):
            basemap_config = UNSET
        elif isinstance(self.basemap_config, BasemapConfig):
            basemap_config = self.basemap_config.to_dict()
        else:
            basemap_config = self.basemap_config

        terrain_config: dict[str, Any] | None | Unset
        if isinstance(self.terrain_config, Unset):
            terrain_config = UNSET
        elif isinstance(self.terrain_config, TerrainConfig):
            terrain_config = self.terrain_config.to_dict()
        else:
            terrain_config = self.terrain_config

        dashboard_config: dict[str, Any] | None | Unset
        if isinstance(self.dashboard_config, Unset):
            dashboard_config = UNSET
        elif isinstance(self.dashboard_config, DashboardConfig):
            dashboard_config = self.dashboard_config.to_dict()
        else:
            dashboard_config = self.dashboard_config

        bookmarks: list[dict[str, Any]] | Unset = UNSET
        if not isinstance(self.bookmarks, Unset):
            bookmarks = []
            for bookmarks_item_data in self.bookmarks:
                bookmarks_item = bookmarks_item_data.to_dict()
                bookmarks.append(bookmarks_item)

        thumbnail_url: None | str | Unset
        if isinstance(self.thumbnail_url, Unset):
            thumbnail_url = UNSET
        else:
            thumbnail_url = self.thumbnail_url

        og_image_url: None | str | Unset
        if isinstance(self.og_image_url, Unset):
            og_image_url = UNSET
        else:
            og_image_url = self.og_image_url

        forked_from_id: None | str | Unset
        if isinstance(self.forked_from_id, Unset):
            forked_from_id = UNSET
        elif isinstance(self.forked_from_id, UUID):
            forked_from_id = str(self.forked_from_id)
        else:
            forked_from_id = self.forked_from_id

        forked_from_name: None | str | Unset
        if isinstance(self.forked_from_name, Unset):
            forked_from_name = UNSET
        else:
            forked_from_name = self.forked_from_name

        created_by_username: None | str | Unset
        if isinstance(self.created_by_username, Unset):
            created_by_username = UNSET
        else:
            created_by_username = self.created_by_username

        plugins: list[str] | None | Unset
        if isinstance(self.plugins, Unset):
            plugins = UNSET
        elif isinstance(self.plugins, list):
            plugins = self.plugins

        else:
            plugins = self.plugins

        legend_title: None | str | Unset
        if isinstance(self.legend_title, Unset):
            legend_title = UNSET
        else:
            legend_title = self.legend_title

        groups: list[dict[str, Any]] | None | Unset
        if isinstance(self.groups, Unset):
            groups = UNSET
        elif isinstance(self.groups, list):
            groups = []
            for groups_type_0_item_data in self.groups:
                groups_type_0_item = groups_type_0_item_data.to_dict()
                groups.append(groups_type_0_item)

        else:
            groups = self.groups

        reader_theme: dict[str, Any] | None | Unset
        if isinstance(self.reader_theme, Unset):
            reader_theme = UNSET
        elif isinstance(self.reader_theme, ReaderTheme):
            reader_theme = self.reader_theme.to_dict()
        else:
            reader_theme = self.reader_theme

        excluded_layer_count = self.excluded_layer_count

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "id": id,
                "name": name,
                "description": description,
                "center_lng": center_lng,
                "center_lat": center_lat,
                "zoom": zoom,
                "bearing": bearing,
                "pitch": pitch,
                "basemap_style": basemap_style,
                "show_basemap_labels": show_basemap_labels,
                "visibility": visibility,
                "created_by": created_by,
                "created_at": created_at,
                "updated_at": updated_at,
                "layers": layers,
                "layer_count": layer_count,
            }
        )
        if notes is not UNSET:
            field_dict["notes"] = notes
        if show_attribute_table is not UNSET:
            field_dict["show_attribute_table"] = show_attribute_table
        if basemap_config is not UNSET:
            field_dict["basemap_config"] = basemap_config
        if terrain_config is not UNSET:
            field_dict["terrain_config"] = terrain_config
        if dashboard_config is not UNSET:
            field_dict["dashboard_config"] = dashboard_config
        if bookmarks is not UNSET:
            field_dict["bookmarks"] = bookmarks
        if thumbnail_url is not UNSET:
            field_dict["thumbnail_url"] = thumbnail_url
        if og_image_url is not UNSET:
            field_dict["og_image_url"] = og_image_url
        if forked_from_id is not UNSET:
            field_dict["forked_from_id"] = forked_from_id
        if forked_from_name is not UNSET:
            field_dict["forked_from_name"] = forked_from_name
        if created_by_username is not UNSET:
            field_dict["created_by_username"] = created_by_username
        if plugins is not UNSET:
            field_dict["plugins"] = plugins
        if legend_title is not UNSET:
            field_dict["legend_title"] = legend_title
        if groups is not UNSET:
            field_dict["groups"] = groups
        if reader_theme is not UNSET:
            field_dict["reader_theme"] = reader_theme
        if excluded_layer_count is not UNSET:
            field_dict["excluded_layer_count"] = excluded_layer_count

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.basemap_config import BasemapConfig
        from ..models.dashboard_config import DashboardConfig
        from ..models.group_ref import GroupRef
        from ..models.map_bookmark import MapBookmark
        from ..models.map_layer_response import MapLayerResponse
        from ..models.reader_theme import ReaderTheme
        from ..models.terrain_config import TerrainConfig

        d = dict(src_dict)
        id = UUID(d.pop("id"))

        name = d.pop("name")

        def _parse_description(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        description = _parse_description(d.pop("description"))

        def _parse_center_lng(data: object) -> float | None:
            if data is None:
                return data
            return cast(float | None, data)

        center_lng = _parse_center_lng(d.pop("center_lng"))

        def _parse_center_lat(data: object) -> float | None:
            if data is None:
                return data
            return cast(float | None, data)

        center_lat = _parse_center_lat(d.pop("center_lat"))

        def _parse_zoom(data: object) -> float | None:
            if data is None:
                return data
            return cast(float | None, data)

        zoom = _parse_zoom(d.pop("zoom"))

        bearing = d.pop("bearing")

        pitch = d.pop("pitch")

        basemap_style = d.pop("basemap_style")

        show_basemap_labels = d.pop("show_basemap_labels")

        visibility = check_map_visibility(d.pop("visibility"))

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

        created_at = isoparse(d.pop("created_at"))

        updated_at = isoparse(d.pop("updated_at"))

        layers = []
        _layers = d.pop("layers")
        for layers_item_data in _layers:
            layers_item = MapLayerResponse.from_dict(layers_item_data)

            layers.append(layers_item)

        layer_count = d.pop("layer_count")

        def _parse_notes(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        notes = _parse_notes(d.pop("notes", UNSET))

        show_attribute_table = d.pop("show_attribute_table", UNSET)

        def _parse_basemap_config(data: object) -> BasemapConfig | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                basemap_config_type_0 = BasemapConfig.from_dict(data)

                return basemap_config_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(BasemapConfig | None | Unset, data)

        basemap_config = _parse_basemap_config(d.pop("basemap_config", UNSET))

        def _parse_terrain_config(data: object) -> None | TerrainConfig | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                terrain_config_type_0 = TerrainConfig.from_dict(data)

                return terrain_config_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | TerrainConfig | Unset, data)

        terrain_config = _parse_terrain_config(d.pop("terrain_config", UNSET))

        def _parse_dashboard_config(data: object) -> DashboardConfig | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                dashboard_config_type_0 = DashboardConfig.from_dict(data)

                return dashboard_config_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(DashboardConfig | None | Unset, data)

        dashboard_config = _parse_dashboard_config(d.pop("dashboard_config", UNSET))

        _bookmarks = d.pop("bookmarks", UNSET)
        bookmarks: list[MapBookmark] | Unset = UNSET
        if _bookmarks is not UNSET:
            bookmarks = []
            for bookmarks_item_data in _bookmarks:
                bookmarks_item = MapBookmark.from_dict(bookmarks_item_data)

                bookmarks.append(bookmarks_item)

        def _parse_thumbnail_url(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        thumbnail_url = _parse_thumbnail_url(d.pop("thumbnail_url", UNSET))

        def _parse_og_image_url(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        og_image_url = _parse_og_image_url(d.pop("og_image_url", UNSET))

        def _parse_forked_from_id(data: object) -> None | Unset | UUID:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                forked_from_id_type_0 = UUID(data)

                return forked_from_id_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | Unset | UUID, data)

        forked_from_id = _parse_forked_from_id(d.pop("forked_from_id", UNSET))

        def _parse_forked_from_name(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        forked_from_name = _parse_forked_from_name(d.pop("forked_from_name", UNSET))

        def _parse_created_by_username(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        created_by_username = _parse_created_by_username(
            d.pop("created_by_username", UNSET)
        )

        def _parse_plugins(data: object) -> list[str] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                plugins_type_0 = cast(list[str], data)

                return plugins_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[str] | None | Unset, data)

        plugins = _parse_plugins(d.pop("plugins", UNSET))

        def _parse_legend_title(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        legend_title = _parse_legend_title(d.pop("legend_title", UNSET))

        def _parse_groups(data: object) -> list[GroupRef] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                groups_type_0 = []
                _groups_type_0 = data
                for groups_type_0_item_data in _groups_type_0:
                    groups_type_0_item = GroupRef.from_dict(groups_type_0_item_data)

                    groups_type_0.append(groups_type_0_item)

                return groups_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[GroupRef] | None | Unset, data)

        groups = _parse_groups(d.pop("groups", UNSET))

        def _parse_reader_theme(data: object) -> None | ReaderTheme | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                reader_theme_type_0 = ReaderTheme.from_dict(data)

                return reader_theme_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | ReaderTheme | Unset, data)

        reader_theme = _parse_reader_theme(d.pop("reader_theme", UNSET))

        excluded_layer_count = d.pop("excluded_layer_count", UNSET)

        duplicate_map_response = cls(
            id=id,
            name=name,
            description=description,
            center_lng=center_lng,
            center_lat=center_lat,
            zoom=zoom,
            bearing=bearing,
            pitch=pitch,
            basemap_style=basemap_style,
            show_basemap_labels=show_basemap_labels,
            visibility=visibility,
            created_by=created_by,
            created_at=created_at,
            updated_at=updated_at,
            layers=layers,
            layer_count=layer_count,
            notes=notes,
            show_attribute_table=show_attribute_table,
            basemap_config=basemap_config,
            terrain_config=terrain_config,
            dashboard_config=dashboard_config,
            bookmarks=bookmarks,
            thumbnail_url=thumbnail_url,
            og_image_url=og_image_url,
            forked_from_id=forked_from_id,
            forked_from_name=forked_from_name,
            created_by_username=created_by_username,
            plugins=plugins,
            legend_title=legend_title,
            groups=groups,
            reader_theme=reader_theme,
            excluded_layer_count=excluded_layer_count,
        )

        duplicate_map_response.additional_properties = d
        return duplicate_map_response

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
