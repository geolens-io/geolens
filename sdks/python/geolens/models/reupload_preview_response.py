from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.reupload_preview_response_review_reasons_item import (
    check_reupload_preview_response_review_reasons_item,
)
from ..models.reupload_preview_response_review_reasons_item import (
    ReuploadPreviewResponseReviewReasonsItem,
)
from typing import cast
from uuid import UUID

if TYPE_CHECKING:
    from ..models.column_change import ColumnChange
    from ..models.reupload_preview_response_all_layers_type_0_item import (
        ReuploadPreviewResponseAllLayersType0Item,
    )
    from ..models.reupload_preview_response_sample_rows_item import (
        ReuploadPreviewResponseSampleRowsItem,
    )
    from ..models.schema_diff import SchemaDiff


T = TypeVar("T", bound="ReuploadPreviewResponse")


@_attrs_define
class ReuploadPreviewResponse:
    """
    Attributes:
        job_id (UUID):
        source_filename (None | str):
        columns (list[ColumnChange]):
        crs (int | None):
        geometry_type (None | str):
        feature_count (int | None):
        sample_rows (list[ReuploadPreviewResponseSampleRowsItem]):
        layer_name (str):
        schema_diff (SchemaDiff):
        all_layers (list[ReuploadPreviewResponseAllLayersType0Item] | None | Unset):
        previous_source_layer (None | str | Unset): The layer the dataset's current data came from, when recorded. A
            commit of a file with several layers and no `layer_name` replaces the data from this layer, or fails when the
            file lacks it or holds it without features.
        review_reasons (list[ReuploadPreviewResponseReviewReasonsItem] | Unset): Changes in this file replacement or
            service re-upload that hold it for review.
        review_fingerprint (None | str | Unset): Fingerprint of the reviewed changes. Send it as the commit's
            `review_fingerprint` once a person has seen them; null when nothing needs review.
        crs_unresolved (bool | Unset): True when the file declares a CRS that could not be resolved to an EPSG code,
            such as a link that was not followed or a name that is not known. crs is then null, and the commit needs
            srid_override. Default: False.
        crs_required (bool | Unset): True when the commit is refused as missing_crs_reupload unless it sends
            srid_override: the file has geometry, no CRS GeoLens could read, and a format that does not default to
            EPSG:4326. Default: False.
        attachments_omitted (bool | None | Unset): True when the file is a geodatabase whose attachment tables were left
            out. GeoLens doesn't import attachments. Null when GeoLens couldn't check, and for a service.
    """

    job_id: UUID
    source_filename: None | str
    columns: list[ColumnChange]
    crs: int | None
    geometry_type: None | str
    feature_count: int | None
    sample_rows: list[ReuploadPreviewResponseSampleRowsItem]
    layer_name: str
    schema_diff: SchemaDiff
    all_layers: list[ReuploadPreviewResponseAllLayersType0Item] | None | Unset = UNSET
    previous_source_layer: None | str | Unset = UNSET
    review_reasons: list[ReuploadPreviewResponseReviewReasonsItem] | Unset = UNSET
    review_fingerprint: None | str | Unset = UNSET
    crs_unresolved: bool | Unset = False
    crs_required: bool | Unset = False
    attachments_omitted: bool | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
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

        schema_diff = self.schema_diff.to_dict()

        all_layers: list[dict[str, Any]] | None | Unset
        if isinstance(self.all_layers, Unset):
            all_layers = UNSET
        elif isinstance(self.all_layers, list):
            all_layers = []
            for all_layers_type_0_item_data in self.all_layers:
                all_layers_type_0_item = all_layers_type_0_item_data.to_dict()
                all_layers.append(all_layers_type_0_item)

        else:
            all_layers = self.all_layers

        previous_source_layer: None | str | Unset
        if isinstance(self.previous_source_layer, Unset):
            previous_source_layer = UNSET
        else:
            previous_source_layer = self.previous_source_layer

        review_reasons: list[str] | Unset = UNSET
        if not isinstance(self.review_reasons, Unset):
            review_reasons = []
            for review_reasons_item_data in self.review_reasons:
                review_reasons_item: str = review_reasons_item_data
                review_reasons.append(review_reasons_item)

        review_fingerprint: None | str | Unset
        if isinstance(self.review_fingerprint, Unset):
            review_fingerprint = UNSET
        else:
            review_fingerprint = self.review_fingerprint

        crs_unresolved = self.crs_unresolved

        crs_required = self.crs_required

        attachments_omitted: bool | None | Unset
        if isinstance(self.attachments_omitted, Unset):
            attachments_omitted = UNSET
        else:
            attachments_omitted = self.attachments_omitted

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
                "schema_diff": schema_diff,
            }
        )
        if all_layers is not UNSET:
            field_dict["all_layers"] = all_layers
        if previous_source_layer is not UNSET:
            field_dict["previous_source_layer"] = previous_source_layer
        if review_reasons is not UNSET:
            field_dict["review_reasons"] = review_reasons
        if review_fingerprint is not UNSET:
            field_dict["review_fingerprint"] = review_fingerprint
        if crs_unresolved is not UNSET:
            field_dict["crs_unresolved"] = crs_unresolved
        if crs_required is not UNSET:
            field_dict["crs_required"] = crs_required
        if attachments_omitted is not UNSET:
            field_dict["attachments_omitted"] = attachments_omitted

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.column_change import ColumnChange
        from ..models.reupload_preview_response_all_layers_type_0_item import (
            ReuploadPreviewResponseAllLayersType0Item,
        )
        from ..models.reupload_preview_response_sample_rows_item import (
            ReuploadPreviewResponseSampleRowsItem,
        )
        from ..models.schema_diff import SchemaDiff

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
            columns_item = ColumnChange.from_dict(columns_item_data)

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
            sample_rows_item = ReuploadPreviewResponseSampleRowsItem.from_dict(
                sample_rows_item_data
            )

            sample_rows.append(sample_rows_item)

        layer_name = d.pop("layer_name")

        schema_diff = SchemaDiff.from_dict(d.pop("schema_diff"))

        def _parse_all_layers(
            data: object,
        ) -> list[ReuploadPreviewResponseAllLayersType0Item] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                all_layers_type_0 = []
                _all_layers_type_0 = data
                for all_layers_type_0_item_data in _all_layers_type_0:
                    all_layers_type_0_item = (
                        ReuploadPreviewResponseAllLayersType0Item.from_dict(
                            all_layers_type_0_item_data
                        )
                    )

                    all_layers_type_0.append(all_layers_type_0_item)

                return all_layers_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(
                list[ReuploadPreviewResponseAllLayersType0Item] | None | Unset, data
            )

        all_layers = _parse_all_layers(d.pop("all_layers", UNSET))

        def _parse_previous_source_layer(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        previous_source_layer = _parse_previous_source_layer(
            d.pop("previous_source_layer", UNSET)
        )

        _review_reasons = d.pop("review_reasons", UNSET)
        review_reasons: list[ReuploadPreviewResponseReviewReasonsItem] | Unset = UNSET
        if _review_reasons is not UNSET:
            review_reasons = []
            for review_reasons_item_data in _review_reasons:
                review_reasons_item = (
                    check_reupload_preview_response_review_reasons_item(
                        review_reasons_item_data
                    )
                )

                review_reasons.append(review_reasons_item)

        def _parse_review_fingerprint(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        review_fingerprint = _parse_review_fingerprint(
            d.pop("review_fingerprint", UNSET)
        )

        crs_unresolved = d.pop("crs_unresolved", UNSET)

        crs_required = d.pop("crs_required", UNSET)

        def _parse_attachments_omitted(data: object) -> bool | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(bool | None | Unset, data)

        attachments_omitted = _parse_attachments_omitted(
            d.pop("attachments_omitted", UNSET)
        )

        reupload_preview_response = cls(
            job_id=job_id,
            source_filename=source_filename,
            columns=columns,
            crs=crs,
            geometry_type=geometry_type,
            feature_count=feature_count,
            sample_rows=sample_rows,
            layer_name=layer_name,
            schema_diff=schema_diff,
            all_layers=all_layers,
            previous_source_layer=previous_source_layer,
            review_reasons=review_reasons,
            review_fingerprint=review_fingerprint,
            crs_unresolved=crs_unresolved,
            crs_required=crs_required,
            attachments_omitted=attachments_omitted,
        )

        reupload_preview_response.additional_properties = d
        return reupload_preview_response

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
