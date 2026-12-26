"""Search and OGC API Records response schemas."""

import json
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer


class OGCRasterBand(BaseModel):
    """One entry in the raster:bands STAC extension array.

    This matches the per-band data returned by catalog search. ``statistics``
    uses the normalized raster band metadata shape.
    """

    name: str | None = None
    data_type: str | None = None
    # band_info is a raw JSONB column the DB doesn't constrain, and
    # service_records.py passes bi["nodata"] through verbatim. Unlike the
    # top-level RasterAsset.nodata column (Text), a band's nodata sentinel can
    # be an int or float, so a str-only type would 422.
    nodata: str | int | float | None = None
    statistics: dict | None = None
    description: str | None = None

    # FastAPI's response serialization fills every declared field's default
    # (None) whether or not the raw dict had the key, collapsing "band lacks
    # nodata" (unavailable) and "nodata: null" (confirmed absent) into one
    # wire shape. model_fields_set still reflects whether `nodata` was in the
    # input, so drop the key from the dump when it wasn't.
    @model_serializer(mode="wrap")
    def _serialize_nodata_presence(self, handler):  # noqa: ANN001
        data = handler(self)
        if "nodata" not in self.model_fields_set:
            data.pop("nodata", None)
        return data


# Why the Needs attention filter listed a dataset; see attention.py.
AttentionReason = Literal[
    "source_missing",
    "source_inaccessible",
    "source_overdue",
    "refresh_failed",
    "refresh_blocked",
]


class OGCRecordProperties(BaseModel):
    """Properties block of an OGC API Records Feature."""

    model_config = ConfigDict(populate_by_name=True)

    type: str = "dataset"
    title: str
    description: str
    keywords: list[str]
    created: datetime | None = None
    updated: datetime | None = None
    updated_by_display: str | None = Field(
        default=None,
        description="The last editing account's name. Null for an anonymous caller.",
    )
    never_edited: bool = False
    crs: str | None = None
    record_type: str = "vector_dataset"
    band_count: int | None = None
    geometry_type: str | None = None
    feature_count: int | None = None
    row_count: int | None = Field(
        default=None,
        description="Row count for tabular records (alias for feature_count when record_type='table').",
    )
    column_count: int | None = Field(
        default=None,
        description="Number of columns in the dataset (populated from column_info length).",
    )
    license: str
    source_organization: str | None = None
    source_format: str | None = Field(
        default=None,
        description=(
            "Ingest source format ('geojson', 'shapefile', 'geotiff', 'wfs', "
            "'stac', 'created', ...). Null for datasets registered from "
            "existing PostGIS tables and for composed VRT datasets."
        ),
    )
    quality_detail: dict | None = None
    quality_statement: str | None = None
    formats: list[str] | None = None
    language: str | None = None
    externalIds: list[str] = Field(
        default_factory=list,
        description="Identifiers assigned by the described resource's source system.",
    )
    themes: list[dict]
    rights: str | None = None
    contacts: list[dict]
    time: dict
    lineage: str | None = None
    update_frequency: str | None = None
    # Computed from the dataset's last_refreshed_at against
    # update_frequency above, gated on origin; never stored. See
    # datasets/domain/source_freshness.py.
    source_freshness: str = Field(
        default="unknown",
        description=(
            "fresh, due, overdue, or unknown — how the dataset's last refresh "
            "compares to its declared update_frequency. 'unknown' for origins "
            "nothing can refresh. Advisory only, and distinct from the quality "
            "score's own freshness."
        ),
    )
    source_health: str = Field(
        default="unknown",
        description=(
            "healthy, missing, inaccessible, or unknown. 'unknown' means "
            "never probed, or an origin kind with nothing to probe."
        ),
    )
    last_checked_at: datetime | None = Field(
        default=None,
        description=(
            "Last time GeoLens contacted the origin, whether the attempt "
            "succeeded or failed."
        ),
    )
    last_refreshed_at: datetime | None = Field(
        default=None,
        description="Last committed successful refresh — not the last attempt.",
    )
    constraints: dict | None = None
    distributions: list[dict] | None = None
    record_status: str | None = None
    has_quicklook: bool = False
    quicklook_version: str | None = Field(
        default=None,
        description=(
            "Changes whenever the quicklook image is replaced. Pass it as the "
            "`v` query parameter of the quicklook request so caches fetch the "
            "new image."
        ),
    )
    gsd: float | None = None
    # The gsd is a lossy min(abs(res_x), abs(res_y)): sources with different
    # per-axis resolution can share one gsd, so the client can't replicate
    # _check_grid_alignment (res_x/res_y independently) from gsd alone.
    res_x: float | None = None
    res_y: float | None = None
    crs_is_geographic: bool | None = Field(
        default=None,
        description=(
            "True when the raster CRS is geographic (gsd/res are degrees, "
            "not meters); None when the CRS class is unknown."
        ),
    )
    vrt_type: str | None = None
    source_count: int | None = None
    dataset_count: int | None = None
    # These three are emitted by service_records.py. /search/datasets
    # validates through OGCFeatureCollectionResponse (unlike the raw-dict
    # OGC/STAC routers), so undeclared fields would be silently stripped.
    proj_code: str | None = Field(default=None, alias="proj:code")
    proj_shape: tuple[int, int] | None = Field(
        default=None,
        alias="proj:shape",
        description="[height, width] in pixels.",
    )
    raster_bands: list[OGCRasterBand] | None = Field(default=None, alias="raster:bands")
    attention_reasons: list[AttentionReason] | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description=(
            "Why the dataset needs attention, on /search/datasets/ results "
            "requested with needs_attention=true; absent otherwise."
        ),
    )


class OGCRecordLink(BaseModel):
    """Link object in OGC API Records."""

    rel: str
    href: str
    type: str


class OGCAsset(BaseModel):
    """STAC-style asset entry for an OGC Record."""

    href: str
    # STAC asset `type` is optional, and _build_stac_assets omits the key when
    # the stored asset row has no media type. FastAPI response serialization
    # would otherwise fill the declared default, so the presence check below
    # (as for OGCRasterBand's nodata) keeps "unknown" absent from the wire
    # instead of a null.
    type: str | None = None
    title: str | None = None
    roles: list[str] | None = None

    @model_serializer(mode="wrap")
    def _serialize_type_presence(self, handler):  # noqa: ANN001
        data = handler(self)
        if "type" not in self.model_fields_set:
            data.pop("type", None)
        return data


class OGCRecordResponse(BaseModel):
    """Single OGC API Records Feature."""

    type: str = "Feature"
    id: str
    conformsTo: list[str] | None = None
    time: dict  # OGC Records temporal extent at record root
    geometry: dict | None = None  # GeoJSON bbox polygon — built dynamically
    properties: OGCRecordProperties
    links: list[OGCRecordLink]
    assets: dict[str, OGCAsset] | None = None
    bbox: list[float] | None = None


class OGCFeatureCollectionResponse(BaseModel):
    """OGC API Records FeatureCollection with match counts."""

    type: str = "FeatureCollection"
    timeStamp: str | None = None
    numberMatched: int = Field(description="Total records matching the query")
    numberMatchedAllTypes: int | None = Field(
        default=None,
        description=(
            "Total records matching the query with record_type removed and every "
            "other filter kept; present only when record_type is set"
        ),
    )
    numberReturned: int = Field(description="Number of records in this response page")
    features: list[OGCRecordResponse]
    links: list[OGCRecordLink] | None = Field(
        default=None, description="Pagination and self links"
    )


SAVED_SEARCH_PARAMS_MAX_BYTES = 64 * 1024


class SavedSearchCreate(BaseModel):
    """Request body for creating a saved search."""

    name: str = Field(min_length=1, max_length=255)
    params: dict = Field(
        description=(
            "Serialized SearchParams filters to replay, at most 64 KiB as JSON"
        )
    )

    @field_validator("params")
    @classmethod
    def bound_params(cls, v: dict) -> dict:
        encoded = json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode()
        if len(encoded) > SAVED_SEARCH_PARAMS_MAX_BYTES:
            raise ValueError(
                f"params must be at most {SAVED_SEARCH_PARAMS_MAX_BYTES} bytes as JSON"
            )
        return v


class SavedSearchResponse(BaseModel):
    """Response for a single saved search."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    params: dict
    created_at: datetime
    updated_at: datetime


class SavedSearchListResponse(BaseModel):
    """Response wrapping a list of saved searches."""

    searches: list[SavedSearchResponse]
    total: int


class FacetValueCount(BaseModel):
    """A single facet value with count."""

    value: str
    count: int


class CollectionFacetItem(BaseModel):
    """A collection facet entry."""

    id: str
    name: str
    dataset_count: int


class FacetCountResponse(BaseModel):
    """Multi-group facet counts for the search sidebar."""

    record_type: dict[str, int] = Field(description="Hit counts keyed by record type")
    keywords: list[FacetValueCount] = Field(
        default=[], description="Top keyword tags with counts"
    )
    source_organization: list[FacetValueCount] = Field(
        default=[], description="Top organizations with counts"
    )
    srid: list[FacetValueCount] = Field(default=[], description="Top SRIDs with counts")
    collections: list[CollectionFacetItem] = Field(
        default=[],
        description=(
            "Collections containing matched records. With include_other_collections=true, "
            "these counts ignore collection_id."
        ),
    )


class OGCCollectionsResponse(BaseModel):
    """Response for /collections listing all available OGC collections."""

    collections: list[dict]
    links: list[OGCRecordLink] = []


class OGCCollectionMetadataResponse(BaseModel):
    """Response for /collections/datasets single collection metadata."""

    id: str
    title: str
    description: str
    itemType: str = "record"
    links: list[dict]
    extent: dict | None = None
    summaries: dict | None = None
