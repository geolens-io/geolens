from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast
from uuid import UUID

if TYPE_CHECKING:
    from ..models.column_preview import ColumnPreview
    from ..models.layer_preview import LayerPreview
    from ..models.preview_response_detected_geometry_columns_type_0 import (
        PreviewResponseDetectedGeometryColumnsType0,
    )
    from ..models.preview_response_sample_rows_item import PreviewResponseSampleRowsItem


T = TypeVar("T", bound="PreviewResponse")


@_attrs_define
class PreviewResponse:
    """
    Attributes:
        job_id (UUID): Identifier of the ingestion job being previewed.
        source_filename (None | str): Original filename of the uploaded file, if known.
        columns (list[ColumnPreview]): Detected attribute columns. Each entry includes name, type, and nullability.
        crs (int | None): Detected coordinate reference system EPSG code, or null if undetermined.
        geometry_type (None | str): Detected geometry type (Point, LineString, Polygon, MultiPolygon, etc.), or null for
            non-spatial data.
        feature_count (int | None): Total number of features in the source file, if known.
        sample_rows (list[PreviewResponseSampleRowsItem]): Up to 5 sample rows from the source file for preview
            purposes.
        layer_name (str): Name of the layer being previewed. Defaults to the source filename for single-layer files.
        crs_unresolved (bool | Unset): True when the file declares a CRS that could not be resolved to an EPSG code,
            such as a link that was not followed or a name that is not known. crs is then null, and the import needs
            srid_override. Default: False.
        layers (list[LayerPreview] | None | Unset): List of all layers in multi-layer sources (e.g. GeoPackage). Null
            for single-layer files.
        detected_geometry_columns (None | PreviewResponseDetectedGeometryColumnsType0 | Unset): Auto-detected lat/lon or
            geometry columns for CSV/Excel sources. Null for native geospatial formats.
        attachments_omitted (bool | None | Unset): True when the file is a geodatabase whose attachment tables were left
            out. GeoLens doesn't import attachments. Null when GeoLens couldn't check.
        crs_required (bool | Unset): True when the file has geometry but no CRS that GeoLens can use, so the import
            fails unless srid_override gives one. Default: False.
        coordinates_outside_lonlat (bool | Unset): True when the preview detects coordinates outside the longitude and
            latitude range in geometry read as EPSG:4326. This advisory check uses available bounds and a limited sample of
            geometry. False means no problem was detected. Without srid_override, the import removes geometry outside that
            range. The preview skips table coordinate columns. Default: False.
        left_out_formats (list[str] | Unset): Data formats GeoLens detected but left out of a ZIP import, such as
            GeoJSON. An empty list means no omissions were detected. This can also happen when the ZIP directory is
            unreadable or a format or driver is unrecognized.
    """

    job_id: UUID
    source_filename: None | str
    columns: list[ColumnPreview]
    crs: int | None
    geometry_type: None | str
    feature_count: int | None
    sample_rows: list[PreviewResponseSampleRowsItem]
    layer_name: str
    crs_unresolved: bool | Unset = False
    layers: list[LayerPreview] | None | Unset = UNSET
    detected_geometry_columns: (
        None | PreviewResponseDetectedGeometryColumnsType0 | Unset
    ) = UNSET
    attachments_omitted: bool | None | Unset = UNSET
    crs_required: bool | Unset = False
    coordinates_outside_lonlat: bool | Unset = False
    left_out_formats: list[str] | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.preview_response_detected_geometry_columns_type_0 import (
            PreviewResponseDetectedGeometryColumnsType0,
        )

        job_id = str(self.job_id)

        source_filename: None | str
        source_filename = self.source_filename

        columns = []
        for columns_item_data in self.columns:
            columns_item = columns_item_data.to_dict()
            columns.append(columns_item)

        crs: int | None
        crs = self.crs

        geometry_type: None | str
        geometry_type = self.geometry_type

        feature_count: int | None
        feature_count = self.feature_count

        sample_rows = []
        for sample_rows_item_data in self.sample_rows:
            sample_rows_item = sample_rows_item_data.to_dict()
            sample_rows.append(sample_rows_item)

        layer_name = self.layer_name

        crs_unresolved = self.crs_unresolved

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

        detected_geometry_columns: dict[str, Any] | None | Unset
        if isinstance(self.detected_geometry_columns, Unset):
            detected_geometry_columns = UNSET
        elif isinstance(
            self.detected_geometry_columns, PreviewResponseDetectedGeometryColumnsType0
        ):
            detected_geometry_columns = self.detected_geometry_columns.to_dict()
        else:
            detected_geometry_columns = self.detected_geometry_columns

        attachments_omitted: bool | None | Unset
        if isinstance(self.attachments_omitted, Unset):
            attachments_omitted = UNSET
        else:
            attachments_omitted = self.attachments_omitted

        crs_required = self.crs_required

        coordinates_outside_lonlat = self.coordinates_outside_lonlat

        left_out_formats: list[str] | Unset = UNSET
        if not isinstance(self.left_out_formats, Unset):
            left_out_formats = self.left_out_formats

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "job_id": job_id,
                "source_filename": source_filename,
                "columns": columns,
                "crs": crs,
                "geometry_type": geometry_type,
                "feature_count": feature_count,
                "sample_rows": sample_rows,
                "layer_name": layer_name,
            }
        )
        if crs_unresolved is not UNSET:
            field_dict["crs_unresolved"] = crs_unresolved
        if layers is not UNSET:
            field_dict["layers"] = layers
        if detected_geometry_columns is not UNSET:
            field_dict["detected_geometry_columns"] = detected_geometry_columns
        if attachments_omitted is not UNSET:
            field_dict["attachments_omitted"] = attachments_omitted
        if crs_required is not UNSET:
            field_dict["crs_required"] = crs_required
        if coordinates_outside_lonlat is not UNSET:
            field_dict["coordinates_outside_lonlat"] = coordinates_outside_lonlat
        if left_out_formats is not UNSET:
            field_dict["left_out_formats"] = left_out_formats

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.column_preview import ColumnPreview
        from ..models.layer_preview import LayerPreview
        from ..models.preview_response_detected_geometry_columns_type_0 import (
            PreviewResponseDetectedGeometryColumnsType0,
        )
        from ..models.preview_response_sample_rows_item import (
            PreviewResponseSampleRowsItem,
        )

        d = dict(src_dict)
        job_id = UUID(d.pop("job_id"))

        def _parse_source_filename(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        source_filename = _parse_source_filename(d.pop("source_filename"))

        columns = []
        _columns = d.pop("columns")
        for columns_item_data in _columns:
            columns_item = ColumnPreview.from_dict(columns_item_data)

            columns.append(columns_item)

        def _parse_crs(data: object) -> int | None:
            if data is None:
                return data
            return cast(int | None, data)

        crs = _parse_crs(d.pop("crs"))

        def _parse_geometry_type(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        geometry_type = _parse_geometry_type(d.pop("geometry_type"))

        def _parse_feature_count(data: object) -> int | None:
            if data is None:
                return data
            return cast(int | None, data)

        feature_count = _parse_feature_count(d.pop("feature_count"))

        sample_rows = []
        _sample_rows = d.pop("sample_rows")
        for sample_rows_item_data in _sample_rows:
            sample_rows_item = PreviewResponseSampleRowsItem.from_dict(
                sample_rows_item_data
            )

            sample_rows.append(sample_rows_item)

        layer_name = d.pop("layer_name")

        crs_unresolved = d.pop("crs_unresolved", UNSET)

        def _parse_layers(data: object) -> list[LayerPreview] | None | Unset:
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
                    layers_type_0_item = LayerPreview.from_dict(layers_type_0_item_data)

                    layers_type_0.append(layers_type_0_item)

                return layers_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[LayerPreview] | None | Unset, data)

        layers = _parse_layers(d.pop("layers", UNSET))

        def _parse_detected_geometry_columns(
            data: object,
        ) -> None | PreviewResponseDetectedGeometryColumnsType0 | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                detected_geometry_columns_type_0 = (
                    PreviewResponseDetectedGeometryColumnsType0.from_dict(data)
                )

                return detected_geometry_columns_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(
                None | PreviewResponseDetectedGeometryColumnsType0 | Unset, data
            )

        detected_geometry_columns = _parse_detected_geometry_columns(
            d.pop("detected_geometry_columns", UNSET)
        )

        def _parse_attachments_omitted(data: object) -> bool | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(bool | None | Unset, data)

        attachments_omitted = _parse_attachments_omitted(
            d.pop("attachments_omitted", UNSET)
        )

        crs_required = d.pop("crs_required", UNSET)

        coordinates_outside_lonlat = d.pop("coordinates_outside_lonlat", UNSET)

        left_out_formats = cast(list[str], d.pop("left_out_formats", UNSET))

        preview_response = cls(
            job_id=job_id,
            source_filename=source_filename,
            columns=columns,
            crs=crs,
            geometry_type=geometry_type,
            feature_count=feature_count,
            sample_rows=sample_rows,
            layer_name=layer_name,
            crs_unresolved=crs_unresolved,
            layers=layers,
            detected_geometry_columns=detected_geometry_columns,
            attachments_omitted=attachments_omitted,
            crs_required=crs_required,
            coordinates_outside_lonlat=coordinates_outside_lonlat,
            left_out_formats=left_out_formats,
        )

        preview_response.additional_properties = d
        return preview_response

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
