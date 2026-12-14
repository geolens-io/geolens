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
    from ..models.dashboard_config_input import DashboardConfigInput
    from ..models.map_bookmark import MapBookmark
    from ..models.map_layer_input import MapLayerInput
    from ..models.terrain_config import TerrainConfig


T = TypeVar("T", bound="MapUpdate")


@_attrs_define
class MapUpdate:
    """
    Attributes:
        name (None | str | Unset):
        description (None | str | Unset):
        notes (None | str | Unset):
        center_lng (float | None | Unset): Map center longitude
        center_lat (float | None | Unset): Map center latitude
        zoom (float | None | Unset): Map zoom level
        bearing (float | None | Unset): Map rotation in degrees
        pitch (float | None | Unset): Map tilt in degrees (0-85)
        basemap_style (None | str | Unset): Basemap style ID or URL
        show_basemap_labels (bool | None | Unset):
        show_attribute_table (bool | None | Unset): Whether viewers offer each layer's attribute table. Embed tokens for
            the map may read a layer's rows only while it is on; the columns they may read come from each dataset's tile
            column allowlist.
        basemap_config (BasemapConfig | None | Unset): Curated map-level basemap appearance preferences
        terrain_config (None | TerrainConfig | Unset): Map-level terrain source and exaggeration preferences
        dashboard_config (DashboardConfigInput | None | Unset): The dashboard. Omit to keep it; null removes the widgets
            you see.
        bookmarks (list[MapBookmark] | None | Unset): Named areas, in display order (max 100). Omit to keep them; null
            or an empty list removes them.
        visibility (MapVisibility | None | Unset): private, internal, public or restricted. A map shared with groups is
            restricted when it would otherwise be private, so private keeps it restricted; restricted needs at least one
            group.
        layers (list[MapLayerInput] | None | Unset): Replace layers (max 200, including hidden layers). Omitted readable
            layers are deleted. Naming an unreadable dataset returns 403. An ambiguous omission returns 409. Review a fresh
            read and send all its IDs in `expected_layer_ids` or use `removed` in PATCH /maps/{map_id}/layers.
        plugins (list[str] | None | Unset): Enabled plugin IDs, e.g. ['measurement']
        legend_title (None | str | Unset): Custom map-level legend title. Null or empty leaves the legend without a
            heading override. At most 120 characters.
        expected_updated_at (datetime.datetime | None | Unset): The map's `updated_at` the caller read. When set and the
            map has changed since, nothing is written and the answer is 409 with `detail.code` `stale_write`. Omit it to
            write unconditionally.
        expected_layer_ids (list[UUID] | None | Unset): All layer IDs from the last read, in any order. After access
            checks, changes to the readable set return 409 `stale_write` with `layers` or `dashboard_config`.
        expected_terrain_dataset_id (None | Unset | UUID): Confirm the DEM to clear. A different visible DEM returns
            409.
    """

    name: None | str | Unset = UNSET
    description: None | str | Unset = UNSET
    notes: None | str | Unset = UNSET
    center_lng: float | None | Unset = UNSET
    center_lat: float | None | Unset = UNSET
    zoom: float | None | Unset = UNSET
    bearing: float | None | Unset = UNSET
    pitch: float | None | Unset = UNSET
    basemap_style: None | str | Unset = UNSET
    show_basemap_labels: bool | None | Unset = UNSET
    show_attribute_table: bool | None | Unset = UNSET
    basemap_config: BasemapConfig | None | Unset = UNSET
    terrain_config: None | TerrainConfig | Unset = UNSET
    dashboard_config: DashboardConfigInput | None | Unset = UNSET
    bookmarks: list[MapBookmark] | None | Unset = UNSET
    visibility: MapVisibility | None | Unset = UNSET
    layers: list[MapLayerInput] | None | Unset = UNSET
    plugins: list[str] | None | Unset = UNSET
    legend_title: None | str | Unset = UNSET
    expected_updated_at: datetime.datetime | None | Unset = UNSET
    expected_layer_ids: list[UUID] | None | Unset = UNSET
    expected_terrain_dataset_id: None | Unset | UUID = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.basemap_config import BasemapConfig
        from ..models.dashboard_config_input import DashboardConfigInput
        from ..models.terrain_config import TerrainConfig

        name: None | str | Unset
        if isinstance(self.name, Unset):
            name = UNSET
        else:
            name = self.name

        description: None | str | Unset
        if isinstance(self.description, Unset):
            description = UNSET
        else:
            description = self.description

        notes: None | str | Unset
        if isinstance(self.notes, Unset):
            notes = UNSET
        else:
            notes = self.notes

        center_lng: float | None | Unset
        if isinstance(self.center_lng, Unset):
            center_lng = UNSET
        else:
            center_lng = self.center_lng

        center_lat: float | None | Unset
        if isinstance(self.center_lat, Unset):
            center_lat = UNSET
        else:
            center_lat = self.center_lat

        zoom: float | None | Unset
        if isinstance(self.zoom, Unset):
            zoom = UNSET
        else:
            zoom = self.zoom

        bearing: float | None | Unset
        if isinstance(self.bearing, Unset):
            bearing = UNSET
        else:
            bearing = self.bearing

        pitch: float | None | Unset
        if isinstance(self.pitch, Unset):
            pitch = UNSET
        else:
            pitch = self.pitch

        basemap_style: None | str | Unset
        if isinstance(self.basemap_style, Unset):
            basemap_style = UNSET
        else:
            basemap_style = self.basemap_style

        show_basemap_labels: bool | None | Unset
        if isinstance(self.show_basemap_labels, Unset):
            show_basemap_labels = UNSET
        else:
            show_basemap_labels = self.show_basemap_labels

        show_attribute_table: bool | None | Unset
        if isinstance(self.show_attribute_table, Unset):
            show_attribute_table = UNSET
        else:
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
        elif isinstance(self.dashboard_config, DashboardConfigInput):
            dashboard_config = self.dashboard_config.to_dict()
        else:
            dashboard_config = self.dashboard_config

        bookmarks: list[dict[str, Any]] | None | Unset
        if isinstance(self.bookmarks, Unset):
            bookmarks = UNSET
        elif isinstance(self.bookmarks, list):
            bookmarks = []
            for bookmarks_type_0_item_data in self.bookmarks:
                bookmarks_type_0_item = bookmarks_type_0_item_data.to_dict()
                bookmarks.append(bookmarks_type_0_item)

        else:
            bookmarks = self.bookmarks

        visibility: None | str | Unset
        if isinstance(self.visibility, Unset):
            visibility = UNSET
        elif isinstance(self.visibility, str):
            visibility = self.visibility
        else:
            visibility = self.visibility

        layers: list[dict[str, Any]] | None | Unset
        if isinstance(self.layers, Unset):
            layers = UNSET
        elif isinstance(self.layers, list):
            layers = []
            for layers_type_0_item_data in self.layers:
                layers_type_0_item = layers_type_0_item_data.to_dict()
                layers.append(layers_type_0_item)

        else:
            layers = self.layers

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

        expected_updated_at: None | str | Unset
        if isinstance(self.expected_updated_at, Unset):
            expected_updated_at = UNSET
        elif isinstance(self.expected_updated_at, datetime.datetime):
            expected_updated_at = self.expected_updated_at.isoformat()
        else:
            expected_updated_at = self.expected_updated_at

        expected_layer_ids: list[str] | None | Unset
        if isinstance(self.expected_layer_ids, Unset):
            expected_layer_ids = UNSET
        elif isinstance(self.expected_layer_ids, list):
            expected_layer_ids = []
            for expected_layer_ids_type_0_item_data in self.expected_layer_ids:
                expected_layer_ids_type_0_item = str(
                    expected_layer_ids_type_0_item_data
                )
                expected_layer_ids.append(expected_layer_ids_type_0_item)

        else:
            expected_layer_ids = self.expected_layer_ids

        expected_terrain_dataset_id: None | str | Unset
        if isinstance(self.expected_terrain_dataset_id, Unset):
            expected_terrain_dataset_id = UNSET
        elif isinstance(self.expected_terrain_dataset_id, UUID):
            expected_terrain_dataset_id = str(self.expected_terrain_dataset_id)
        else:
            expected_terrain_dataset_id = self.expected_terrain_dataset_id

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update({})
        if name is not UNSET:
            field_dict["name"] = name
        if description is not UNSET:
            field_dict["description"] = description
        if notes is not UNSET:
            field_dict["notes"] = notes
        if center_lng is not UNSET:
            field_dict["center_lng"] = center_lng
        if center_lat is not UNSET:
            field_dict["center_lat"] = center_lat
        if zoom is not UNSET:
            field_dict["zoom"] = zoom
        if bearing is not UNSET:
            field_dict["bearing"] = bearing
        if pitch is not UNSET:
            field_dict["pitch"] = pitch
        if basemap_style is not UNSET:
            field_dict["basemap_style"] = basemap_style
        if show_basemap_labels is not UNSET:
            field_dict["show_basemap_labels"] = show_basemap_labels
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
        if visibility is not UNSET:
            field_dict["visibility"] = visibility
        if layers is not UNSET:
            field_dict["layers"] = layers
        if plugins is not UNSET:
            field_dict["plugins"] = plugins
        if legend_title is not UNSET:
            field_dict["legend_title"] = legend_title
        if expected_updated_at is not UNSET:
            field_dict["expected_updated_at"] = expected_updated_at
        if expected_layer_ids is not UNSET:
            field_dict["expected_layer_ids"] = expected_layer_ids
        if expected_terrain_dataset_id is not UNSET:
            field_dict["expected_terrain_dataset_id"] = expected_terrain_dataset_id

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.basemap_config import BasemapConfig
        from ..models.dashboard_config_input import DashboardConfigInput
        from ..models.map_bookmark import MapBookmark
        from ..models.map_layer_input import MapLayerInput
        from ..models.terrain_config import TerrainConfig

        d = dict(src_dict)

        def _parse_name(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        name = _parse_name(d.pop("name", UNSET))

        def _parse_description(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        description = _parse_description(d.pop("description", UNSET))

        def _parse_notes(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        notes = _parse_notes(d.pop("notes", UNSET))

        def _parse_center_lng(data: object) -> float | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(float | None | Unset, data)

        center_lng = _parse_center_lng(d.pop("center_lng", UNSET))

        def _parse_center_lat(data: object) -> float | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(float | None | Unset, data)

        center_lat = _parse_center_lat(d.pop("center_lat", UNSET))

        def _parse_zoom(data: object) -> float | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(float | None | Unset, data)

        zoom = _parse_zoom(d.pop("zoom", UNSET))

        def _parse_bearing(data: object) -> float | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(float | None | Unset, data)

        bearing = _parse_bearing(d.pop("bearing", UNSET))

        def _parse_pitch(data: object) -> float | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(float | None | Unset, data)

        pitch = _parse_pitch(d.pop("pitch", UNSET))

        def _parse_basemap_style(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        basemap_style = _parse_basemap_style(d.pop("basemap_style", UNSET))

        def _parse_show_basemap_labels(data: object) -> bool | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(bool | None | Unset, data)

        show_basemap_labels = _parse_show_basemap_labels(
            d.pop("show_basemap_labels", UNSET)
        )

        def _parse_show_attribute_table(data: object) -> bool | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(bool | None | Unset, data)

        show_attribute_table = _parse_show_attribute_table(
            d.pop("show_attribute_table", UNSET)
        )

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

        def _parse_dashboard_config(
            data: object,
        ) -> DashboardConfigInput | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                dashboard_config_type_0 = DashboardConfigInput.from_dict(data)

                return dashboard_config_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(DashboardConfigInput | None | Unset, data)

        dashboard_config = _parse_dashboard_config(d.pop("dashboard_config", UNSET))

        def _parse_bookmarks(data: object) -> list[MapBookmark] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                bookmarks_type_0 = []
                _bookmarks_type_0 = data
                for bookmarks_type_0_item_data in _bookmarks_type_0:
                    bookmarks_type_0_item = MapBookmark.from_dict(
                        bookmarks_type_0_item_data
                    )

                    bookmarks_type_0.append(bookmarks_type_0_item)

                return bookmarks_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[MapBookmark] | None | Unset, data)

        bookmarks = _parse_bookmarks(d.pop("bookmarks", UNSET))

        def _parse_visibility(data: object) -> MapVisibility | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                visibility_type_0 = check_map_visibility(data)

                return visibility_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(MapVisibility | None | Unset, data)

        visibility = _parse_visibility(d.pop("visibility", UNSET))

        def _parse_layers(data: object) -> list[MapLayerInput] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                layers_type_0 = []
                _layers_type_0 = data
                for layers_type_0_item_data in _layers_type_0:
                    layers_type_0_item = MapLayerInput.from_dict(
                        layers_type_0_item_data
                    )

                    layers_type_0.append(layers_type_0_item)

                return layers_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[MapLayerInput] | None | Unset, data)

        layers = _parse_layers(d.pop("layers", UNSET))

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

        def _parse_expected_updated_at(
            data: object,
        ) -> datetime.datetime | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                expected_updated_at_type_0 = isoparse(data)

                return expected_updated_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None | Unset, data)

        expected_updated_at = _parse_expected_updated_at(
            d.pop("expected_updated_at", UNSET)
        )

        def _parse_expected_layer_ids(data: object) -> list[UUID] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                expected_layer_ids_type_0 = []
                _expected_layer_ids_type_0 = data
                for expected_layer_ids_type_0_item_data in _expected_layer_ids_type_0:
                    expected_layer_ids_type_0_item = UUID(
                        expected_layer_ids_type_0_item_data
                    )

                    expected_layer_ids_type_0.append(expected_layer_ids_type_0_item)

                return expected_layer_ids_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[UUID] | None | Unset, data)

        expected_layer_ids = _parse_expected_layer_ids(
            d.pop("expected_layer_ids", UNSET)
        )

        def _parse_expected_terrain_dataset_id(data: object) -> None | Unset | UUID:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                expected_terrain_dataset_id_type_0 = UUID(data)

                return expected_terrain_dataset_id_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | Unset | UUID, data)

        expected_terrain_dataset_id = _parse_expected_terrain_dataset_id(
            d.pop("expected_terrain_dataset_id", UNSET)
        )

        map_update = cls(
            name=name,
            description=description,
            notes=notes,
            center_lng=center_lng,
            center_lat=center_lat,
            zoom=zoom,
            bearing=bearing,
            pitch=pitch,
            basemap_style=basemap_style,
            show_basemap_labels=show_basemap_labels,
            show_attribute_table=show_attribute_table,
            basemap_config=basemap_config,
            terrain_config=terrain_config,
            dashboard_config=dashboard_config,
            bookmarks=bookmarks,
            visibility=visibility,
            layers=layers,
            plugins=plugins,
            legend_title=legend_title,
            expected_updated_at=expected_updated_at,
            expected_layer_ids=expected_layer_ids,
            expected_terrain_dataset_id=expected_terrain_dataset_id,
        )

        map_update.additional_properties = d
        return map_update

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
