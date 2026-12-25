import math
import re
import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

from app.core.url_redaction import has_url_credentials
from app.platform.value_labels import (
    MAX_VALUE_LABEL_LENGTH,
    MAX_VALUE_LABELS,
    is_storable_text,
)
from app.core.db.feature_ids import FEATURE_IDS_REPEAT, FEATURE_IDS_UNVERIFIED
from app.core.text import canonical_language_tag
from app.core.text import normalize_nfc as _nfc
from app.core.text import reject_html_markup as _reject_markup
from app.modules.auth.schemas import GroupRef
from app.modules.catalog.group_sharing import (
    EXPECTED_GROUP_IDS_DESCRIPTION,
    EXPECTED_VISIBILITY_DESCRIPTION,
)
from app.platform.origin_probe import DETAIL_CODES
from app.modules.catalog.sources.schemas import (
    DEPRECATED_TOKEN_SUFFIX,
    SERVICE_AUTH_FIELD_DESCRIPTION,
    ServiceAuthRequest,
    reject_service_auth_conflict,
)
from app.platform.analysis_sql import MAX_SPATIAL_JOIN_FIELDS
from app.platform.dataset_origin import OriginKind
from app.standards.ogc.schemas import OGCLink

# The shared rule, not a second copy of it. Every request
# model carrying a service-credential token judges it by this one function.
from app.platform.service_auth import _validate_safe_token


# Built from the probe's own closed vocabulary, not retyped,
# so the two cannot drift. The wording matters: it tells a client author
# this is an enumerated code, not a message to show verbatim.
SOURCE_HEALTH_DETAIL_DESCRIPTION = (
    "Why the origin is not healthy, as one of a fixed set of GeoLens codes: "
    + ", ".join(sorted(DETAIL_CODES))
    + ". Null when healthy or never probed. Never provider text, a URL, or a "
    "response body — nothing the origin sent is stored here."
)

_COLUMN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


SEMANTIC_ROLES = Literal[
    "geometry",
    "identifier",
    "measure",
    "temporal",
    "categorical",
    "category",
    "label",
    "foreign_key",
    "other",
]
DOMAIN_TYPES = Literal[
    "continuous",
    "discrete",
    "categorical",
    "coded",
    "codedValue",
    "boolean",
    "text",
    "date",
    "temporal",
    "geometry",
    "range",
]


def _validate_http_url_without_credentials(v: str) -> str:
    HttpUrl(v)
    if has_url_credentials(v):
        raise ValueError(
            "url must not include credential query parameters; use the token field instead"
        )
    return v


class ColumnInfo(BaseModel):
    """Describes a single column in a dataset's attribute table."""

    name: str
    type: str
    semantic_role: str | None = None
    domain_type: str | None = None
    sample_values: list | None = None
    stats: dict | None = None
    source_name: str | None = None
    title: str | None = Field(
        default=None,
        description="Display name. This and the fields below are on the detail endpoint only.",
    )
    description: str | None = None
    units: str | None = None
    value_labels: dict[str, str] | None = Field(
        default=None,
        description=(
            "Label for each stored code, keyed by the code as text. Null with a "
            "`value_label_count` when the labels are too large to inline: "
            "read them from `/datasets/{id}/attributes/`."
        ),
    )
    value_label_count: int | None = Field(
        default=None, description="How many codes have a label."
    )


class QualityDetail(BaseModel):
    """Automated quality assessment results."""

    overall: float = Field(ge=0.0, le=100.0)
    metadata_completeness: float = Field(ge=0.0, le=100.0)
    geometry_validity: float | None = Field(default=None, ge=0.0, le=100.0)
    # Null for a 3D Tiles dataset, which has no attributes, and when its query
    # timed out. It stays required so the generated SDKs keep this field's position.
    attribute_completeness: float | None = Field(ge=0.0, le=100.0)
    crs_defined: float | None = Field(default=None, ge=0.0, le=100.0)
    computed_at: datetime | None = None


class ColumnDefinition(BaseModel):
    name: str
    type: Literal["text", "integer", "float", "date", "boolean", "timestamp"]


class CreateEmptyDatasetRequest(BaseModel):
    title: str = Field(max_length=500)
    columns: list[ColumnDefinition]


Visibility = Literal["private", "restricted", "internal", "public"]


class RasterBandInfo(BaseModel):
    index: int = Field(description="1-based band index")
    dtype: str = Field(description="Pixel data type, e.g. uint8, float32")
    nodata: str | None = Field(
        default=None, description="Nodata sentinel value for this band"
    )
    color_interp: str | None = Field(
        default=None, description="Color interpretation, e.g. Red, Green, Gray"
    )

    @field_validator("nodata", mode="before")
    @classmethod
    def _nodata_as_text(cls, v: object) -> str | None:
        # band_info is schemaless JSONB; one stray value must not fail a whole list.
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
        return v if isinstance(v, str) else None


class RasterConnect(BaseModel):
    download_url: str | None = Field(
        default=None, description="Direct file download URL"
    )
    tile_url: str = Field(description="Titiler tile endpoint for this raster")
    s3_uri: str | None = Field(
        default=None, description="S3 object URI, e.g. s3://bucket/key.tif"
    )


class RasterMetadata(BaseModel):
    epsg: int | None = Field(default=None, description="EPSG code of the raster CRS")
    crs_is_geographic: bool | None = Field(
        default=None,
        description=(
            "True when the raster CRS is geographic (res_x/res_y are degrees, "
            "not meters); None when the CRS class is unknown."
        ),
    )
    res_x: float | None = Field(
        default=None, description="Pixel resolution in X (CRS units)"
    )
    res_y: float | None = Field(
        default=None, description="Pixel resolution in Y (CRS units)"
    )
    band_count: int | None = None
    is_dem: bool | None = Field(
        default=None,
        description="True if this raster is a DEM (single-band float) usable for 3D terrain/hillshade",
    )
    nodata: str | None = Field(default=None, description="Global nodata sentinel value")
    compression: str | None = Field(
        default=None, description="Internal compression, e.g. DEFLATE, LZW"
    )
    width: int | None = Field(default=None, description="Raster width in pixels")
    height: int | None = Field(default=None, description="Raster height in pixels")
    size_bytes: int | None = Field(
        default=None, description="File size on disk in bytes"
    )
    tile_url: str | None = Field(default=None, description="Titiler XYZ tile endpoint")
    bands: list[RasterBandInfo] = []
    connect: RasterConnect | None = None
    status: str | None = Field(
        default=None, description="Processing status, e.g. ready, failed"
    )
    vrt_type: str | None = Field(
        default=None, description="VRT variant: mosaic or timeseries"
    )
    source_count: int | None = Field(
        default=None, description="Number of source rasters in a VRT mosaic"
    )
    resolution_strategy: str | None = Field(
        default=None, description="VRT resolution strategy, e.g. highest, average"
    )


class PointCloudMetadata(BaseModel):
    """A COPC point cloud's published file."""

    url: str | None = Field(
        default=None,
        description="URL path of the COPC file on the app origin, e.g. "
        "/api/datasets/{id}/copc/{attempt}/data.copc.laz. Point clouds cannot be replaced; a new file is a new dataset",
    )
    size_bytes: int | None = Field(
        default=None, description="Size of the COPC file in bytes"
    )
    point_count: int | None = Field(
        default=None, description="Number of points, from the file's header"
    )
    point_format: int | None = Field(
        default=None,
        description=(
            "LAS point data record format: 6 (no colour), 7 (RGB) or 8 (RGB and "
            "near infrared)"
        ),
    )
    vertical_crs: str | None = Field(
        default=None,
        description="Name of the file's vertical CRS, when its WKT gives one",
    )


class TilesetMetadata(BaseModel):
    """A 3D Tiles dataset's published tileset."""

    url: str = Field(
        description="URL path of the tileset's tileset.json on the app origin, "
        "e.g. /api/datasets/{id}/tiles3d/tileset.json"
    )
    size_bytes: int | None = Field(
        default=None, description="Unpacked size of the tileset in bytes"
    )
    version: str | None = Field(
        default=None, description="The tileset's asset.version: '1.0' or '1.1'"
    )
    geometric_error: float | None = Field(
        default=None,
        description="The root tile's geometricError, when tileset.json gives one",
    )
    bounding_volume: Literal["region", "box", "sphere"] | None = Field(
        default=None,
        description=(
            "The kind of the root tile's bounding volume. A box or sphere not "
            "in Earth-centred coordinates leaves the dataset's extent null."
        ),
    )
    content_types: list[str] | None = Field(
        default=None,
        description=(
            "The tile formats in the tileset, sorted: b3dm, i3dm, pnts, cmpt, "
            "glb, gltf, subtree, vctr or geom, including the tiles inside a "
            "cmpt. Null for a tileset published before GeoLens recorded them."
        ),
    )
    extensions_required: list[str] | None = Field(
        default=None,
        description=(
            "Every extension a client must support to load the tileset, sorted: "
            "the extensionsRequired of its tileset JSON, external tilesets "
            "included, and of its glTF content. Null for a tileset published "
            "before GeoLens recorded them."
        ),
    )


class StacAsset(BaseModel):
    href: str
    type: str | None = None
    title: str | None = None
    description: str | None = None
    roles: list[str] | None = None
    size_bytes: int | None = None


class CollectionRef(BaseModel):
    """Minimal reference to a collection a dataset belongs to."""

    id: uuid.UUID
    name: str


class DerivedFromResponse(BaseModel):
    """Provenance for an analysis output: what it came from, and how.

    ``params`` stays untyped on purpose: it is the operation's own parameter
    dictionary, so its keys differ by operation. It is also redacted for each
    requester: dataset ids that the caller cannot access are omitted.
    """

    dataset_id: uuid.UUID = Field(description="The dataset this one was derived from")
    source_filter: dict[str, Any] | None = Field(
        default=None,
        description=(
            "CQL2-JSON filter that selected the source features, or null when "
            "the whole source dataset was used"
        ),
    )
    operation: str = Field(description="Analysis operation that produced it")
    params: dict[str, Any] = Field(
        description=(
            "Operation parameters, minus any dataset reference the requester "
            "cannot access"
        )
    )
    created_at: datetime


class PreviousVersionResponse(BaseModel):
    """Data a replacement or restore replaced, kept so a restore can publish it again."""

    version_number: int = Field(description="The version whose data is kept")
    retained_at: datetime | None = None
    size_bytes: int | None = Field(
        default=None, description="Its table's size; not counted toward quota"
    )
    feature_count: int | None = Field(
        default=None, description="As recorded on that version"
    )


class RestorePreviousVersionRequest(BaseModel):
    expected_version_number: int = Field(
        description="The newest kept version, which the caller confirmed restoring"
    )


class RestorePreviousVersionResponse(BaseModel):
    job_id: uuid.UUID
    run_id: uuid.UUID


RETENTION_MAX_DAYS = 3650
_RetentionBindingToken = Annotated[str | None, Field(pattern=r"^[a-f0-9]{64}$")]


class DatasetRetention(BaseModel):
    """Keep only the rows from the last `days` days, judged by `column`."""

    column: str = Field(
        max_length=63,
        description="A date or timestamp column of the dataset's table. "
        "Rows where it is null are kept.",
    )
    days: int = Field(ge=1, le=RETENTION_MAX_DAYS)

    @field_validator("column")
    @classmethod
    def validate_column(cls, v: str) -> str:
        if not _COLUMN_NAME_RE.match(v):
            raise ValueError("column must be a plain column name")
        return v


class DatasetRetentionUpdate(BaseModel):
    """Send a dry run's optional binding_token to save only the previewed column and window."""

    retention: DatasetRetention | None
    binding_token: _RetentionBindingToken = None


class DatasetRetentionResponse(BaseModel):
    retention: DatasetRetention | None
    rows_past_cutoff: int | None = Field(
        description="On a dry run, rows currently older than the cutoff, 0 when off. "
        "Hourly runs delete them in batches, so a large backlog can take "
        "several runs. Null on a save, which does not count them.",
    )
    cutoff: datetime | None = Field(
        default=None,
        description="Rows older than this UTC instant are past retention; for a date "
        "column it is UTC midnight of the cutoff date. Null when off.",
    )
    binding_token: _RetentionBindingToken = None


class DatasetResponse(BaseModel):
    id: uuid.UUID
    record_id: uuid.UUID = Field(description="Parent catalog record UUID")
    table_name: str = Field(description="Internal PostGIS table name")
    title: str
    summary: str | None
    srid: int | None = Field(
        default=None, description="Current EPSG SRID of stored geometry"
    )
    geometry_type: str | None = Field(
        default=None, description="OGC geometry type, e.g. MultiPolygon"
    )
    has_generic_geometry: bool = Field(
        default=False,
        description=(
            "True when the underlying column is generic GEOMETRY (created "
            "sketch datasets): the dataset accepts ANY geometry subtype on "
            "write regardless of the display geometry_type above. Computed "
            "on the detail endpoint only; list "
            "endpoints always report false."
        ),
    )
    is_3d: bool | None = Field(
        default=None, description="True if geometry has Z dimension"
    )
    n_dims: int | None = Field(
        default=None, description="Number of coordinate dimensions (2, 3, or 4)"
    )
    z_min: float | None = Field(
        default=None, description="Minimum Z value across all features"
    )
    z_max: float | None = Field(
        default=None, description="Maximum Z value across all features"
    )
    feature_count: int | None
    extent_bbox: list[float] | None = Field(
        default=None,
        description=(
            "Bounding box [west, south, east, north] per RFC 7946 §5.2. "
            "west > east on an antimeridian-crossing extent."
        ),
    )
    column_info: list[ColumnInfo] | None = Field(
        default=None, description="Column names, types, and stats"
    )
    license: str | None = None
    attribution: str | None = Field(
        default=None,
        description=(
            "Credit line the source's terms require to be displayed wherever "
            "the data is rendered. Shown verbatim in the map viewer's "
            "attribution control."
        ),
    )
    source_organization: str | None = None
    data_vintage_start: date | None = Field(
        default=None, description="Start of temporal coverage"
    )
    data_vintage_end: date | None = Field(
        default=None, description="End of temporal coverage"
    )
    quality_detail: QualityDetail | None = Field(
        default=None, description="Automated quality assessment results"
    )
    source_format: str | None = Field(
        default=None, description="Original file format, e.g. GPKG, SHP"
    )
    source_filename: str | None
    tile_columns: list[str] | None = Field(
        default=None,
        description=(
            "Ordered vector-tile property allowlist; null uses zoom defaults, "
            "[] emits geometry-only tiles, list emits those properties at any zoom."
        ),
    )
    retention: DatasetRetention | None = Field(
        default=None, description="How long rows are kept; null keeps every row."
    )
    original_srid: int | None = Field(
        default=None, description="EPSG SRID of the uploaded source file"
    )
    current_version: int = Field(default=1, description="Monotonic version counter")
    source_url: str | None = Field(
        default=None,
        max_length=2000,
        description="URL the data was originally fetched from",
    )
    # Read-only source-origin & refresh state. Every field below
    # is system-managed -- none accepted by PATCH /datasets/{id}/metadata.
    origin: str | None = Field(
        default=None,
        description=(
            "How the data entered the catalog: upload, postgis, service, "
            "stac, or created. Computed from source_format and record_type, "
            "not stored; null for collections and VRTs, which have no origin "
            "of their own."
        ),
    )
    origin_uri: str | None = Field(
        default=None,
        max_length=2000,
        description=(
            "Machine-readable pointer back to the origin, written only by "
            "ingest and refresh. Distinct from source_url, which is editable "
            "descriptive metadata. Null for uploads and created datasets. It "
            "is also null for any reader who is neither the "
            "dataset's owner nor an admin — origin (above) and the "
            "freshness/health fields below are not gated and still describe "
            "the dataset's capabilities."
        ),
    )
    origin_ref: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Typed per-origin payload with a `kind` discriminator, e.g. "
            '{"kind": "service", "service_type": "wfs", "url": "...", '
            '"layer_id": "0"}. Never contains credentials. '
            "owner-or-admin only, same redaction as origin_uri."
        ),
    )
    last_refreshed_at: datetime | None = Field(
        default=None,
        description="Last committed successful refresh — not the last attempt",
    )
    last_checked_at: datetime | None = Field(
        default=None,
        description=(
            "Last time GeoLens contacted the origin at all, whether the "
            "attempt succeeded or failed"
        ),
    )
    source_health: str = Field(
        default="unknown",
        description=(
            "healthy, missing, inaccessible, or unknown. 'unknown' means "
            "never probed, or an origin kind with nothing to probe. Set by a "
            "source check and by every refresh that reached a verdict, a "
            "failed one included."
        ),
    )
    source_health_detail: str | None = Field(
        default=None, description=SOURCE_HEALTH_DETAIL_DESCRIPTION
    )
    schema_drift_status: str = Field(
        default="unknown",
        description=(
            "none, drifted, or unknown. Set at refresh commit from the "
            "schema diff; 'unknown' until a refresh has run."
        ),
    )
    feature_id_issue: str | None = Field(
        default=None,
        description=(
            f"{FEATURE_IDS_REPEAT} when rows of this dataset's view, "
            "materialized view or foreign table share a gid or have none, so "
            "reads by feature id can return the wrong row, and feature writes "
            "are refused with 409 until a refresh clears it; "
            f"{FEATURE_IDS_UNVERIFIED} when the check could not finish. Null "
            "when no issue is recorded: a table, a view checked and found "
            "unique, or a view not checked since this field was added."
        ),
    )
    # Computed at read time from last_refreshed_at, the record's
    # update_frequency, and origin. Not stored — see domain/source_freshness.py.
    source_freshness: str = Field(
        default="unknown",
        description=(
            "fresh, due, overdue, or unknown, computed from last_refreshed_at "
            "against the declared update_frequency: due past one declared "
            "period, overdue past two. 'unknown' when the origin cannot be "
            "refreshed at all (created), when no cadence is declared "
            "(asNeeded, irregular, notPlanned, unknown), or when nothing has "
            "been refreshed yet. Advisory only; never blocks an operation. "
            "Distinct from the quality score's own freshness, which measures "
            "quality_detail.computed_at rather than the source."
        ),
    )
    quality_statement: str | None = None
    visibility: str = Field(
        description="Access level: private, restricted, internal, public"
    )
    created_by: uuid.UUID | None = Field(
        description="The creating account's id. Null for an anonymous caller."
    )
    created_by_display: str = Field(
        description=(
            "The creating account's name, or a label in its place: 'Unknown' "
            "when none is recorded, 'System' for automation, and 'Restricted "
            "user' when the name can't be shown. An anonymous caller never "
            "gets a name."
        )
    )
    created_at: datetime
    updated_at: datetime
    last_edited_by_display: str | None = Field(
        default=None,
        description="The last editing account's name. Null for an anonymous caller.",
    )
    last_edited_at: datetime | None = None
    collections: list["CollectionRef"] | None = None
    # ISO governance fields
    record_status: str = Field(
        default="draft",
        description=(
            "Lifecycle status. Deliberately not pinned to an enum: the values "
            "come from the workflow extension's status_order(), so an overlay "
            "may define its own. Community default order: draft, ready, "
            "internal, published."
        ),
    )
    lineage_summary: str | None = Field(
        default=None, description="Free-text provenance / lineage statement"
    )
    derived_from: DerivedFromResponse | None = Field(
        default=None,
        description=(
            "Provenance for an analysis output. Null for a dataset that was not "
            "derived, and also for a requester who cannot access the source "
            "dataset — the two are deliberately indistinguishable."
        ),
    )
    update_frequency: str | None = Field(
        default=None, description="ISO maintenance frequency code"
    )
    usage_constraints: str | None = None
    access_constraints: str | None = None
    sensitivity_classification: str | None = Field(
        default=None, description="e.g. public, confidential, restricted"
    )
    theme_category: list[str] | None = Field(
        default=None, description="ISO topic category codes"
    )
    owner_org: str | None = Field(default=None, description="Owning organization name")
    published_at: datetime | None = None
    updated_by: uuid.UUID | None = Field(
        default=None,
        description="The last editing account's id. Null for an anonymous caller.",
    )
    data_revision: int | None = Field(
        default=None,
        description=(
            "Counts writes to the dataset's features and columns. Owner and "
            "admin only; null for other readers."
        ),
    )
    record_type: str = Field(
        default="vector_dataset",
        description=(
            "Record type: 'vector_dataset' (spatial features), "
            "'raster_dataset' (single COG), 'vrt_dataset' (VRT mosaic), "
            "'table' (non-spatial tabular), 'map' (saved map), "
            "'service' (catalogued remote service), 'collection' (flat dataset group), "
            "'tiles3d_dataset' (3D Tiles tileset), "
            "'pointcloud_dataset' (COPC point cloud)."
        ),
    )
    raster: RasterMetadata | None = Field(
        default=None, description="Raster-specific metadata (null for vectors)"
    )
    tileset: TilesetMetadata | None = Field(
        default=None,
        description=(
            "3D Tiles metadata on the dataset detail response; null for other "
            "record types and before a tileset is published"
        ),
    )
    pointcloud: PointCloudMetadata | None = Field(
        default=None,
        description=(
            "COPC point cloud metadata on the dataset detail response; null for "
            "other record types and before a point cloud is published"
        ),
    )
    stac_assets: dict[str, StacAsset] | None = Field(
        default=None, description="STAC-style asset dictionary"
    )
    stac_extensions: list[str] | None = None
    language: str | None = Field(
        default=None, description="ISO 639-1 language code, e.g. en, fr"
    )
    metadata_warnings: list[str] | None = Field(
        default=None,
        description=(
            "Advisory warnings produced by a metadata update — e.g. a "
            "visibility or status change exposing keywords inherited from an "
            "analysis source the new audience cannot open. Only "
            "ever set on the PATCH response; the change has already applied."
        ),
    )
    previous_version: PreviousVersionResponse | None = Field(
        default=None,
        description=(
            "Deprecated: the first entry of previous_versions. Set on the "
            "detail endpoint only; null elsewhere and when there is none."
        ),
    )
    previous_versions: list[PreviousVersionResponse] | None = Field(
        default=None,
        description=(
            "The kept previous versions, newest first, each of which "
            "POST /previous-versions/{version_number}/restore publishes "
            "again. An administrator sets how many a dataset keeps. Set on "
            "the detail endpoint only; null elsewhere."
        ),
    )
    groups: list[GroupRef] | None = Field(
        default=None,
        description=(
            "The sharing groups the dataset is shared with, by name. Set on "
            "the detail endpoint for the owner and admins only; null elsewhere."
        ),
    )
    paused_retention: DatasetRetention | None = Field(
        default=None, description="Inactive setting awaiting owner or admin review."
    )
    links: list[OGCLink] | None = Field(
        default=None,
        description=(
            "Where the data is: `enclosure` for each bulk download, `items` "
            "for its features, `tiles` for its tile template, `collection` and "
            "`alternate` for its OGC API pages. On the detail endpoint only."
        ),
    )

    model_config = ConfigDict(from_attributes=True)


class DatasetGroupsUpdate(BaseModel):
    group_ids: list[uuid.UUID] = Field(
        max_length=100,
        description=(
            "Every group the dataset is shared with afterwards; an empty list "
            "unshares it. An owner may add only groups they belong to, and an "
            "admin any group."
        ),
    )
    expected_group_ids: list[uuid.UUID] | None = Field(
        default=None, max_length=1000, description=EXPECTED_GROUP_IDS_DESCRIPTION
    )
    expected_visibility: Visibility | None = Field(
        default=None, description=EXPECTED_VISIBILITY_DESCRIPTION
    )


class DatasetGroupsResponse(BaseModel):
    visibility: str = Field(
        description=(
            "The dataset's visibility after the change: a private dataset "
            "shared with a group becomes restricted, and a restricted one "
            "left with no group or role grant becomes private."
        )
    )
    groups: list[GroupRef] = Field(
        description="The sharing groups the dataset is shared with, by name."
    )
    metadata_warnings: list[str] | None = Field(
        default=None,
        description=(
            "Advisory warnings, as on the metadata PATCH. The change has "
            "already applied."
        ),
    )


class StatusUpdateResponse(BaseModel):
    id: str
    record_status: str
    metadata_warnings: list[str] | None = Field(
        default=None,
        description=(
            "Advisory warnings from the status change — the same "
            "inherited-keyword disclosure check the metadata PATCH runs. "
            "The transition has already "
            "applied."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "0190f4c8-8c6a-7a21-9a34-13bc2f31dc02",
                    "record_status": "published",
                }
            ]
        }
    )


class StatusUpdate(BaseModel):
    status: str = Field(max_length=20)

    model_config = ConfigDict(json_schema_extra={"examples": [{"status": "published"}]})

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        status = v.strip()
        if not status:
            raise ValueError("status must not be blank")
        return status


class DatasetDeleteRequest(BaseModel):
    confirm_title: str = Field(
        max_length=500, description="Must match the dataset title to confirm deletion"
    )


class BulkDeleteItem(BaseModel):
    dataset_id: uuid.UUID
    confirm_title: str = Field(max_length=500)


class BulkDeleteRequest(BaseModel):
    datasets: list[BulkDeleteItem] = Field(
        ..., min_length=1, max_length=100, description="1-100 datasets to delete"
    )


class BulkDeleteResultItem(BaseModel):
    dataset_id: uuid.UUID
    status: str  # "deleted" | "error"
    detail: str | None = None
    # Carries the same code the single-delete 409 does, so a
    # client sees one code regardless of endpoint. None for prose-only errors.
    code: str | None = None
    shared_maps: list[dict[str, str]] | None = Field(
        default=None,
        description=(
            "The owner's shared maps that refused this item, as "
            '`{"id", "name"}` pairs, on a `dataset_in_shared_maps` error. '
            "Null otherwise."
        ),
    )


class BulkDeleteResponse(BaseModel):
    deleted: int
    errors: int
    results: list[BulkDeleteResultItem]


class DatasetMeta(BaseModel):
    """Partial-update payload for dataset metadata.

    The class name remains ``DatasetMeta`` for generated-SDK compatibility;
    new backend call sites use the ``DatasetMetaUpdate`` alias below.
    """

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "title": "Updated flood zones",
                    "summary": "Revised from the 2026 authoritative release.",
                    "visibility": "public",
                }
            ]
        },
    )

    title: str | None = Field(default=None, max_length=500)
    summary: str | None = Field(default=None, max_length=5000)
    visibility: Visibility | None = Field(
        default=None,
        description="Access level: private, restricted, internal, or public",
    )
    license: str | None = Field(default=None, max_length=1000)
    # 5000, not the 1000 its neighbours use -- a 1000-char bound
    # would reject a manifest value the ingest tail writes straight to the
    # column (ManifestMetadata.attribution is NonEmptyString5000).
    attribution: str | None = Field(
        default=None,
        max_length=5000,
        description=(
            "Credit line displayed with the data. Null clears it; the ingest "
            "tail seeds it from a manifest's metadata.attribution."
        ),
    )
    source_organization: str | None = Field(default=None, max_length=1000)
    data_vintage_start: date | None = Field(
        default=None, description="Start of temporal coverage"
    )
    data_vintage_end: date | None = Field(
        default=None, description="End of temporal coverage"
    )
    # ISO governance fields
    lineage_summary: str | None = Field(
        default=None,
        max_length=5000,
        description="Free-text provenance / lineage statement",
    )
    update_frequency: str | None = Field(
        default=None, max_length=30, description="ISO maintenance frequency code"
    )
    usage_constraints: str | None = Field(default=None, max_length=1000)
    access_constraints: str | None = Field(default=None, max_length=1000)
    sensitivity_classification: str | None = Field(
        default=None,
        max_length=20,
        description="e.g. public, confidential, restricted",
    )
    theme_category: list[str] | None = Field(
        default=None, description="ISO topic category codes"
    )
    record_status: str | None = Field(
        default=None,
        max_length=20,
        description=(
            "Lifecycle status. Deliberately not pinned to an enum: the values "
            "come from the workflow extension's status_order(), so an overlay "
            "may define its own. Community default order: draft, ready, "
            "internal, published."
        ),
    )
    owner_org: str | None = Field(
        default=None, max_length=1000, description="Owning organization name"
    )
    quality_statement: str | None = Field(default=None, max_length=5000)
    source_url: str | None = Field(
        default=None,
        max_length=2000,
        description="URL the data was originally fetched from",
    )
    language: str | None = Field(
        default=None,
        max_length=35,
        description="BCP 47 primary language tag, e.g. en, fr, or pt-BR",
    )
    is_dem: bool | None = Field(
        default=None,
        description="Flag raster as a Digital Elevation Model for terrain rendering",
    )
    tile_columns: list[str] | None = Field(
        default=None,
        max_length=100,
        description=(
            "Ordered vector-tile property allowlist; null restores zoom defaults, "
            "[] emits geometry-only tiles, list emits those properties at any zoom. "
            "Reads authorized only by an embed token are limited to these columns too."
        ),
    )
    owner_id: uuid.UUID | None = Field(
        default=None,
        description="Admin only: transfer the dataset to this active user.",
    )
    expected_updated_at: datetime | None = Field(
        default=None,
        description=(
            "The dataset's `updated_at` the caller read. When set and the dataset "
            "has changed since, nothing is written and the answer is 409 with "
            "`detail.code` `stale_write`. Omit it to write unconditionally."
        ),
    )

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str | None) -> str | None:
        return canonical_language_tag(value, strict=True)

    @field_validator("tile_columns")
    @classmethod
    def validate_tile_columns(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        if len(set(v)) != len(v):
            raise ValueError("tile_columns entries must be unique")
        invalid = [name for name in v if not _COLUMN_NAME_RE.match(name)]
        if invalid:
            raise ValueError(f"Invalid tile column names: {invalid}")
        return v

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return _validate_http_url_without_credentials(v)

    @field_validator(
        "title",
        "summary",
        "lineage_summary",
        "quality_statement",
        "source_organization",
        "attribution",
        mode="before",
    )
    @classmethod
    def normalize_nfc(cls, v: str | None) -> str | None:
        return _nfc(v)

    # Attribution is the one field here that reaches an HTML
    # render context (MapLibre's attribution control assigns it to
    # innerHTML), so it must stay markup-free. See reject_html_markup.
    @field_validator("attribution")
    @classmethod
    def attribution_is_not_markup(cls, v: str | None) -> str | None:
        return _reject_markup(v)


# Prefer the semantically precise name in new Python call sites while retaining
# the public ``DatasetMeta`` component and generated-SDK class for compatibility.
DatasetMetaUpdate = DatasetMeta


class DatasetListResponse(BaseModel):
    datasets: list[DatasetResponse]
    total: int


class ColumnChange(BaseModel):
    name: str
    type: str


class TypeChange(BaseModel):
    name: str
    old_type: str
    new_type: str


class SchemaDiff(BaseModel):
    columns_added: list[ColumnChange] = Field(
        description="Columns present in new but not old schema"
    )
    columns_removed: list[ColumnChange] = Field(
        description="Columns present in old but not new schema"
    )
    type_changes: list[TypeChange] = Field(
        description="Columns whose data type changed"
    )
    row_count_old: int | None
    row_count_new: int | None
    # Nullable, but still REQUIRED -- `None` is the answer when
    # either count is unknown; a client need not distinguish "absent" from
    # "unknown" too.
    row_count_delta: int | None = Field(
        description=(
            "row_count_new minus row_count_old, or null when either side is unknown"
        ),
    )


ReviewReason = Literal[
    "source_count_unavailable",
    "empty_result",
    "destructive_schema_change",
    "geometry_type_changed",
    "srid_changed",
    "coordinate_dimension_reduced",
    "arcgis_id_coverage_unavailable",
    "arcgis_source_membership_changed",
    "live_data_changed",
]


class ReuploadResponse(BaseModel):
    job_id: uuid.UUID
    status: str = "pending"
    message: str


class ReuploadPreviewResponse(BaseModel):
    job_id: uuid.UUID
    source_filename: str | None
    columns: list[ColumnChange]
    crs: int | None
    geometry_type: str | None
    feature_count: int | None
    sample_rows: list[dict[str, Any]]
    layer_name: str
    schema_diff: SchemaDiff
    # Multi-layer support fields
    all_layers: list[dict[str, Any]] | None = None
    previous_source_layer: str | None = Field(
        default=None,
        description=(
            "The layer the dataset's current data came from, when recorded. A "
            "commit of a file with several layers and no `layer_name` replaces "
            "the data from this layer, or fails when the file lacks it or holds "
            "it without features."
        ),
    )
    review_reasons: list[ReviewReason] = Field(
        default_factory=list,
        description=(
            "Changes in this file replacement or service re-upload that hold "
            "it for review."
        ),
    )
    review_fingerprint: str | None = Field(
        default=None,
        description=(
            "Fingerprint of the reviewed changes. Send it as the commit's "
            "`review_fingerprint` once a person has seen them; null when "
            "nothing needs review."
        ),
    )
    crs_unresolved: bool = Field(
        default=False,
        description="True when the file declares a CRS that could not be resolved to an EPSG code, such as a link that was not followed or a name that is not known. crs is then null, and the commit needs srid_override.",
    )
    crs_required: bool = Field(
        default=False,
        description="True when the commit is refused as missing_crs_reupload unless it sends srid_override: the file has geometry, no CRS GeoLens could read, and a format that does not default to EPSG:4326.",
    )
    attachments_omitted: bool | None = Field(
        default=None,
        description="True when the file is a geodatabase whose attachment tables were left out. GeoLens doesn't import attachments. Null when GeoLens couldn't check, and for a service.",
    )


class ReuploadServicePreviewRequest(BaseModel):
    url: str = Field(max_length=2048)
    _validate_url = field_validator("url")(_validate_http_url_without_credentials)
    service_type: str = Field(max_length=50)
    layer_name: str = Field(max_length=500)
    layer_title: str | None = Field(default=None, max_length=500)
    layer_id: int | str | None = None
    token: str | None = Field(
        default=None, max_length=1000, description=DEPRECATED_TOKEN_SUFFIX.strip()
    )
    _validate_token = field_validator("token")(_validate_safe_token)
    object_id_field: str | None = Field(default=None, max_length=200)
    # Must stay LAST, like every model with this field. The
    # generated Python SDK gives each field a positional slot in declaration
    # order; inserting `auth` earlier would shift `object_id_field`'s slot
    # and send an existing positional caller's OID string as `auth`, a 422.
    # Pinned by test_service_auth_contract_1746.
    auth: ServiceAuthRequest | None = Field(
        default=None, description=SERVICE_AUTH_FIELD_DESCRIPTION
    )
    _reject_auth_conflict = model_validator(mode="after")(reject_service_auth_conflict)


class ReuploadPreviewRequest(BaseModel):
    # Optional layer_name for multi-layer file sources
    layer_name: str | None = Field(default=None, max_length=500)
    srid_override: int | None = Field(
        default=None,
        ge=1,
        le=998999,
        description=(
            "The SRID override the commit will send, so the preview judges "
            "the coordinate system the replacement will be stored in."
        ),
    )


_EXPECTED_DATA_REVISION_DESCRIPTION = (
    "The dataset's `data_revision` the caller last saw. When it differs from "
    "the revision this replacement is compared with, every write counts as "
    "later, so the run stops for review with `live_data_changed` instead of "
    "publishing. Omit it to compare with the revision at admission only."
)


class ReuploadCommitRequest(BaseModel):
    srid_override: int | None = Field(default=None, ge=1, le=998999)
    expected_origin_kind: OriginKind | None = Field(
        default=None,
        description=(
            "The dataset origin the client saw when it staged this "
            "replacement. When set, the commit is refused with 409 "
            "`origin_changed` if the dataset's origin no longer matches, so a "
            "service, STAC or registered-table binding established after the "
            "upload is not silently rebound to an upload. A client may omit "
            "the field to skip this concurrency check."
        ),
    )
    token: str | None = Field(
        default=None, max_length=1000, description=DEPRECATED_TOKEN_SUFFIX.strip()
    )
    _validate_token = field_validator("token")(_validate_safe_token)
    layer_name: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "The file's layer to replace the data from. For a file with several "
            "layers it defaults to the preview's `previous_source_layer`."
        ),
    )
    auth: ServiceAuthRequest | None = Field(
        default=None, description=SERVICE_AUTH_FIELD_DESCRIPTION
    )
    review_fingerprint: str | None = Field(
        default=None,
        pattern="^[0-9a-f]{64}$",
        description=(
            "The preview's `review_fingerprint`, sent once a person has seen "
            "the changes it describes. A file replacement or service re-upload "
            "with review reasons publishes only when the worker's own "
            "fingerprint matches; otherwise its run ends `blocked`."
        ),
    )
    expected_data_revision: int | None = Field(
        default=None, ge=0, description=_EXPECTED_DATA_REVISION_DESCRIPTION
    )
    _reject_auth_conflict = model_validator(mode="after")(reject_service_auth_conflict)


class ReuploadCommitResponse(BaseModel):
    job_id: uuid.UUID
    status: str
    message: str


class DatasetRefreshRequest(BaseModel):
    """Body of a one-request refresh. Carries no source pointer.

    Everything about WHERE the data comes from is read server-side from the
    dataset's stored origin binding — that is the whole feature. A client
    cannot re-point a dataset through this door, and a client that has been
    shown the wrong URL cannot refresh from it.
    """

    token: str | None = Field(
        default=None,
        max_length=1000,
        description=(
            "Transient credential for a protected service. Used for this "
            "refresh only and never persisted: it is handed to the worker "
            "through a single-use, short-lived reference and is gone once "
            "claimed. A retry needs a new token." + DEPRECATED_TOKEN_SUFFIX
        ),
    )
    _validate_token = field_validator("token")(_validate_safe_token)
    verification_policy: Literal["standard", "arcgis_id_set_v1"] = Field(
        default="standard",
        description=(
            "Verification policy for this refresh. arcgis_id_set_v1 performs "
            "the stronger ArcGIS object-ID membership check."
        ),
    )
    accept_blocked_run_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "A blocked run whose reviewed source and staged content may be "
            "accepted. The refresh that uses the acceptance holds it until it "
            "ends, and a cancelled or failed refresh gives it back. A different "
            "result blocks again. A blocked file replacement is accepted from "
            "the upload its run kept."
        ),
    )
    auth: ServiceAuthRequest | None = Field(
        default=None, description=SERVICE_AUTH_FIELD_DESCRIPTION
    )
    expected_data_revision: int | None = Field(
        default=None,
        ge=0,
        description=_EXPECTED_DATA_REVISION_DESCRIPTION
        + " Service refreshes only; 422 for any other origin.",
    )
    _reject_auth_conflict = model_validator(mode="after")(reject_service_auth_conflict)

    @model_validator(mode="after")
    def _reject_expected_revision_with_acceptance(self) -> "DatasetRefreshRequest":
        if self.expected_data_revision is not None and self.accept_blocked_run_id:
            raise ValueError(
                "expected_data_revision can't be combined with accept_blocked_run_id: "
                "an acceptance compares with the revision of the run it accepts"
            )
        return self


class DatasetRefreshResponse(BaseModel):
    """Accepted dispatch of a refresh run.

    Returns the run id as well as the job id: the run is the durable history
    row (``GET /datasets/{id}/refresh-runs``) and outlives the job, which the
    retention purge eventually removes.
    """

    run_id: uuid.UUID
    job_id: uuid.UUID
    dataset_id: uuid.UUID
    origin_kind: str = Field(description="The origin this refresh re-pulled from")
    trigger: str = Field(description="api for this endpoint; cli for the CLI door")
    status: str = "pending"
    message: str


class DatasetVersionResponse(BaseModel):
    """One version in a dataset's history.

    ``file_hash`` and ``uploaded_by`` are null for callers who are neither the
    dataset owner nor an administrator. This prevents public version history
    from identifying editors.
    """

    id: uuid.UUID
    dataset_id: uuid.UUID
    version_number: int
    source_filename: str | None
    source_format: str | None
    feature_count: int | None
    srid: int | None
    geometry_type: str | None
    file_hash: str | None
    uploaded_by: uuid.UUID | None
    uploaded_at: datetime
    restored_from_version: int | None = Field(
        default=None, description="The version a restore published again as this one"
    )

    model_config = ConfigDict(from_attributes=True)


class DatasetVersionListResponse(BaseModel):
    versions: list[DatasetVersionResponse]
    total: int


class DatasetRowsResponse(BaseModel):
    columns: list[ColumnChange]
    rows: list[dict[str, Any]]
    approximate_total: int = Field(
        description=(
            "Total row count, or with `filter[...]` or the CQL2 `filter` the "
            "matching rows; `total_kind` says how exact it is."
        )
    )
    total_kind: Literal["estimate", "exact", "at_least"] = Field(
        default="estimate",
        description=(
            "`estimate` for the table's planner statistics (no filter), "
            "`exact` for counted matches, `at_least` when more rows match "
            "than the 10,000 that are counted."
        ),
    )
    next_cursor: int | None = Field(
        default=None, description="Cursor value for the next page, null if last"
    )
    sortable_columns: list[str] = Field(
        default_factory=list,
        description="Columns the rows endpoint accepts as `sort`.",
    )
    bboxes: list[list[float] | None] | None = Field(
        default=None,
        description=(
            "With `with_bbox=true`, one entry per row in `rows` order: the "
            "row's [minx, miny, maxx, maxy] in EPSG:4326, or null for a row "
            "without geometry. Null otherwise."
        ),
    )
    table_id: str | None = Field(
        default=None,
        description=(
            "Opaque id of the data table these rows were read from. Send it as "
            "the `table_id` query parameter of a feature write or batch delete "
            "to have it refused if a reupload or overwrite replaced the table "
            "since."
        ),
    )
    feature_versions: list[str | None] | None = Field(
        default=None,
        description="With `with_feature_versions=true`, editors receive versions in row order, with null for each unavailable or ambiguous version.",
    )


class ColumnValuesResponse(BaseModel):
    values: list[bool | str | int | float | None]
    count: int


class ColumnStatsResponse(BaseModel):
    min: float | None = None
    max: float | None = None
    count: int = 0
    mean: float | None = None
    quantiles: list[float] = []
    stddev: float | None = None
    data_type: str | None = Field(
        default=None,
        description="'categorical' for non-numeric columns; null for numeric.",
    )
    distinct_count: int | None = Field(
        default=None,
        description="Distinct non-null value count (categorical columns only).",
    )


class AttributeMetadataResponse(BaseModel):
    id: uuid.UUID
    dataset_id: uuid.UUID
    field_name: str
    title: str | None
    description: str | None
    data_type: str | None
    units: str | None
    domain_type: str | None
    semantic_role: str | None = Field(
        default=None, description="Inferred role: geometry, identifier, measure, etc."
    )
    example_values: list | None = Field(
        default=None, description="Sample values from the column"
    )
    value_labels: dict[str, str] | None = Field(
        default=None,
        description="Label for each stored code, keyed by the code as text.",
    )
    ordinal_position: int | None = Field(
        default=None, description="Column position in the table (1-based)"
    )
    is_nullable: bool | None = None
    attribute_version: str | None = Field(
        default=None,
        description="Opaque version for conditional edits and resets. Null for removed fields.",
    )
    is_current: bool = Field(
        description="False if column was removed in a later version"
    )
    user_modified_fields: list[str] = Field(
        description="Field names manually edited by a user"
    )

    model_config = ConfigDict(from_attributes=True)


class VrtSourceItem(BaseModel):
    dataset_id: uuid.UUID
    title: str
    position: int
    band_count: int | None = None
    resolution_x: float | None = None
    resolution_y: float | None = None
    crs_epsg: int | None = None
    extent_bbox: list[float] | None = None


class VrtSourceListResponse(BaseModel):
    sources: list[VrtSourceItem]


class VrtSourceHealth(BaseModel):
    dataset_id: uuid.UUID
    title: str
    # `stale` means the member's raster was replaced after the
    # parent VRT was last built -- the fix is a regenerate, not anything on
    # the source. Distinct from `inaccessible`, about the member itself.
    status: Literal["healthy", "missing", "inaccessible", "stale"]


class VrtActiveGeneration(BaseModel):
    generation_id: uuid.UUID
    started_at: datetime
    elapsed_seconds: float


class VrtStatusResponse(BaseModel):
    status: Literal["ready", "regenerating", "failed"]
    last_generation_at: datetime | None = None
    source_count: int
    active_generation: VrtActiveGeneration | None = None
    source_health: list[VrtSourceHealth]


class VrtGenerationItem(BaseModel):
    id: uuid.UUID
    status: str
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_seconds: float | None = None
    error_message: str | None = None
    source_count: int | None = None
    triggered_by: str | None = None


class VrtGenerationListResponse(BaseModel):
    generations: list[VrtGenerationItem]
    total: int


class SourceHealthResponse(BaseModel):
    """Result of one on-demand origin probe.

    The values align with ``VrtSourceHealth.status`` so clients can use one
    legend for VRT members and standalone origins. ``stale`` applies only to
    VRT members, while ``unknown`` represents health that has not been checked;
    this endpoint always performs a probe and returns neither value.
    """

    dataset_id: uuid.UUID
    origin: str | None = Field(
        description="Origin kind that was probed: service or stac."
    )
    source_health: Literal["healthy", "missing", "inaccessible"] = Field(
        description=(
            "healthy — the origin answered and the resource is there. "
            "missing — the origin answered authoritatively that it is gone "
            "(404/410). inaccessible — GeoLens could not determine either "
            "way, which includes 401/403: access was lost, the data may be "
            "intact."
        )
    )
    source_health_detail: str | None = Field(
        default=None,
        description=SOURCE_HEALTH_DETAIL_DESCRIPTION,
    )
    last_checked_at: datetime | None = Field(
        default=None,
        description="When GeoLens last contacted this origin, success or failure.",
    )


class AttributeMetadataUpdate(BaseModel):
    title: str | None = Field(
        default=None, max_length=500, description="Human-friendly column display name"
    )
    description: str | None = Field(default=None, max_length=2000)
    units: str | None = Field(
        default=None,
        max_length=50,
        description=(
            "Measurement units, e.g. meters, kg. `epoch_seconds` or "
            "`epoch_milliseconds` marks an integer column with the temporal "
            "role as a Unix timestamp, shown as a date and time."
        ),
    )
    semantic_role: SEMANTIC_ROLES | None = Field(
        default=None, description="Column role: geometry, identifier, measure, etc."
    )
    domain_type: DOMAIN_TYPES | None = Field(
        default=None, description="Value domain: continuous, categorical, coded, etc."
    )
    value_labels: dict[str, str] | None = Field(
        default=None,
        description="Label for each stored code, keyed by the code as text.",
    )

    @field_validator("value_labels")
    @classmethod
    def _bound_value_labels(cls, labels: dict[str, str] | None):
        if labels is None:
            return labels
        if len(labels) > MAX_VALUE_LABELS:
            raise ValueError(f"At most {MAX_VALUE_LABELS} value labels")
        for code, label in labels.items():
            if max(len(code), len(label)) > MAX_VALUE_LABEL_LENGTH:
                raise ValueError(
                    f"Codes and labels are at most {MAX_VALUE_LABEL_LENGTH} characters"
                )
            if not (is_storable_text(code) and is_storable_text(label)):
                raise ValueError(
                    "Codes and labels must be valid UTF-8 text without NUL"
                )
        return labels


class RelatedDatasetItem(BaseModel):
    id: str
    name: str
    geometry_type: str | None
    similarity: float = Field(description="Cosine similarity score (0-1)")
    record_type: str | None = None
    feature_count: int | None = None
    band_count: int | None = None


class RelatedDatasetsResponse(BaseModel):
    items: list[RelatedDatasetItem]
    total: int


class AttributeMetadataListResponse(BaseModel):
    attributes: list[AttributeMetadataResponse]
    total: int


class DatasetRelationshipCreate(BaseModel):
    target_dataset_id: uuid.UUID = Field(description="UUID of the dataset to link to")
    source_column: str = Field(
        max_length=63, description="Join column in the source dataset"
    )
    target_column: str = Field(
        default="gid", max_length=63, description="Join column in the target dataset"
    )
    label: str | None = Field(
        default=None,
        max_length=500,
        description="Optional display label for this relationship",
    )


class DatasetRelationshipResponse(BaseModel):
    id: uuid.UUID
    source_dataset_id: uuid.UUID
    target_dataset_id: uuid.UUID
    source_column: str
    target_column: str
    relationship_type: str
    label: str | None
    target_dataset_title: str | None = None
    broken: bool = Field(
        False,
        description=(
            "True when a join column no longer exists in its dataset. "
            "Related-records reads for it fail until the relationship is deleted "
            "or recreated."
        ),
    )

    model_config = ConfigDict(from_attributes=True)


class DatasetRelationshipListResponse(BaseModel):
    """Paginated list envelope for dataset FK relationships.

    Mirrors the ``{<entity>: [...], total: int}`` convention used by every other
    paginated list endpoint (e.g. AttributeMetadataListResponse,
    VrtGenerationListResponse) so callers can detect whether more pages exist.
    ``total`` is the count of *visible* relationships before skip/limit.
    """

    relationships: list[DatasetRelationshipResponse]
    total: int


class IngestionResult(BaseModel):
    """Parameter object for ``create_dataset`` ingestion-side fields.

    Bundles the 14 fields that describe the result of running an ingestion
    (ogr2ogr / raster / VRT / layer-creation) so call sites pass one named
    argument instead of 14 keywords. All fields are optional — non-spatial
    tables omit the spatial fields, and ad-hoc creations (empty layers)
    provide minimal info.

    Constructed from the metadata dict produced by the ingestion pipeline:
    ``IngestionResult.model_validate({**metadata, "sample_values": sample_vals})``.
    """

    srid: int | None = None
    geometry_type: str | None = None
    feature_count: int | None = None
    extent_wkt: str | None = None
    column_info: list[dict] | None = None
    sample_values: dict | None = None
    source_format: str | None = None
    source_filename: str | None = None
    original_srid: int | None = None
    source_url: str | None = None
    is_3d: bool | None = None
    n_dims: int | None = None
    z_min: float | None = None
    z_max: float | None = None

    model_config = ConfigDict(frozen=True, extra="ignore")


# Operation-scoped request fields -> the only operation that reads them,
# actually dropped by the request validators (a stray mask_dataset_id sent
# alongside buffer/centroid could otherwise 404/422 the request or fail the
# job). Values are tuples because a param can
# belong to more than one operation -- select_by_location shares
# `mask`/`mask_dataset_id` with clip rather than re-spelling them.
_ANALYSIS_PARAM_OWNERS = {
    "distance_meters": ("buffer",),
    "mask": ("clip", "select_by_location"),
    "mask_dataset_id": ("clip", "select_by_location", "intersect"),
    "by_field": ("dissolve",),
    "join_dataset_id": ("spatial_join",),
    "join_fields": ("spatial_join",),
    "mask_filter": ("clip", "select_by_location", "intersect"),
    "join_filter": ("spatial_join",),
}

# Layer filters: CQL2-JSON, validated and compiled by the same code as the
# OGC items `filter` parameter, so no SQL text comes from the client.
_FILTER_DESCRIPTION = (
    "CQL2-JSON filter on the source dataset, in the language "
    "/collections/{dataset_id}/items accepts as filter-lang=cql2-json. Only "
    "the features it keeps are analysed, counted, and checked against the "
    "operation's size limit."
)
_MASK_FILTER_DESCRIPTION = (
    "CQL2-JSON filter on the mask_dataset_id layer: only its matching "
    "features form the mask or overlay. Requires mask_dataset_id."
)
_JOIN_FILTER_DESCRIPTION = (
    "CQL2-JSON filter on the join layer: only its matching features are "
    "joined (spatial_join only)."
)

# Operations whose geometry comes from a drawn mask or a mask layer, exactly
# one of the two. Intersect is deliberately NOT here -- it takes
# a LAYER only, since a drawn polygon has no attributes to overlay with.
MASK_OPERATIONS = ("clip", "select_by_location")


def _drop_params_for_other_operations(data: Any) -> Any:
    if isinstance(data, dict):
        op = data.get("operation")
        data = {
            k: v for k, v in data.items() if op in _ANALYSIS_PARAM_OWNERS.get(k, (op,))
        }
    return data


def _require_analysis_params(request: Any) -> None:
    """Per-operation requiredness, shared by preview and materialize.

    The two request models carry the same rules for every operation they have
    in common, and drifting them apart is how a param ends up required on one
    endpoint and optional on the other. ``dissolve``'s ``by_field`` is
    genuinely optional and materialize-only, so it has nothing here.
    """
    if request.operation == "buffer" and request.distance_meters is None:
        raise ValueError("buffer requires distance_meters")
    if request.operation in MASK_OPERATIONS and (request.mask is None) == (
        request.mask_dataset_id is None
    ):
        raise ValueError(
            f"{request.operation} requires exactly one of mask or mask_dataset_id"
        )
    # Layer only, and required. `mask` is not an intersect param,
    # so _drop_params_for_other_operations already discarded any drawn one;
    # this just insists on the layer that replaces it.
    if request.operation == "intersect" and request.mask_dataset_id is None:
        raise ValueError("intersect requires mask_dataset_id")
    # A drawn mask has no attributes to filter.
    if request.mask_filter is not None and request.mask_dataset_id is None:
        raise ValueError("mask_filter requires mask_dataset_id")
    if request.operation == "spatial_join":
        if request.join_dataset_id is None:
            raise ValueError("spatial_join requires join_dataset_id")
        fields = request.join_fields or []
        if len(fields) != len(set(fields)):
            raise ValueError("join_fields must not repeat a column")


class AnalysisPreviewRequest(BaseModel):
    """Parameters for a synchronous analysis preview.

    Deliberately flat (no discriminated union) so SDK generators keep the
    endpoint; per-operation requiredness is enforced by the validator.
    """

    operation: Literal[
        "buffer",
        "centroid",
        "clip",
        "spatial_join",
        "measure",
        "select_by_location",
        "intersect",
    ]
    distance_meters: float | None = Field(
        default=None,
        gt=0,
        le=100_000,
        description="Buffer distance in meters (buffer only)",
    )
    mask: dict[str, Any] | None = Field(
        default=None,
        description=(
            "GeoJSON Polygon or MultiPolygon geometry in EPSG:4326 "
            "(clip and select_by_location)"
        ),
    )
    mask_dataset_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Polygon dataset supplying the second layer: the area clipped to, "
            "selected against, or overlaid with. For clip and "
            "select_by_location it is the alternative to `mask`; for intersect "
            "it is REQUIRED and `mask` is rejected, because an overlay carries "
            "the second layer's attributes onto its output and a drawn polygon "
            "has none."
        ),
    )
    join_dataset_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Dataset to join against; each source feature gains a count of the "
            "features from it that intersect (spatial_join only)"
        ),
    )
    join_fields: list[str] | None = Field(
        default=None,
        max_length=MAX_SPATIAL_JOIN_FIELDS,
        description=(
            "Columns to copy from the intersecting join feature, prefixed "
            "'join_' in the output. Ties break on the lowest join-layer gid "
            "(spatial_join only)"
        ),
    )
    bbox: list[float] | None = Field(
        default=None,
        description=(
            "[minx, miny, maxx, maxy] in EPSG:4326, typically the map's "
            "current viewport. When present, only source features "
            "intersecting the envelope are considered before the preview's "
            "row cap applies, so a capped result reflects what is on screen "
            "rather than an arbitrary sample in ingest order. "
            "Applies to every operation, not just one, so it is deliberately "
            "absent from _ANALYSIS_PARAM_OWNERS — omit it to preview the "
            "whole dataset, unchanged from before this field existed."
        ),
    )
    filter: dict[str, Any] | None = Field(default=None, description=_FILTER_DESCRIPTION)
    mask_filter: dict[str, Any] | None = Field(
        default=None, description=_MASK_FILTER_DESCRIPTION
    )
    join_filter: dict[str, Any] | None = Field(
        default=None, description=_JOIN_FILTER_DESCRIPTION
    )

    @field_validator("bbox")
    @classmethod
    def _validate_bbox(cls, value: list[float] | None) -> list[float] | None:
        if value is None:
            return value
        if len(value) != 4:
            raise ValueError(
                "bbox must have exactly 4 coordinates [minx, miny, maxx, maxy]"
            )
        if not all(math.isfinite(v) for v in value):
            raise ValueError("bbox coordinates must be finite numbers")
        minx, miny, maxx, maxy = value
        # No antimeridian-crossing support: this field feeds ST_MakeEnvelope
        # directly (see render_bbox_predicate), which has no wraparound
        # semantics, so a minx > maxx envelope would silently render as an
        # empty/nonsensical box. Reject it instead of guessing.
        if minx > maxx:
            raise ValueError("bbox minx is greater than maxx")
        if miny > maxy:
            raise ValueError("bbox miny is greater than maxy")
        return value

    @model_validator(mode="before")
    @classmethod
    def _drop_ignored_params(cls, data: Any) -> Any:
        return _drop_params_for_other_operations(data)

    @model_validator(mode="after")
    def _require_operation_params(self) -> "AnalysisPreviewRequest":
        _require_analysis_params(self)
        return self


class AnalysisPreviewResponse(BaseModel):
    """GeoJSON FeatureCollection preview of an analysis operation."""

    geojson: dict[str, Any]
    feature_count: int
    truncated: bool
    bbox: list[float] | None = None
    source_feature_count: int | None = Field(
        default=None,
        description=(
            "Total feature count of the source dataset (1:1 operations only; "
            "null when the operation filters rows, e.g. clip). When the "
            "request carried a bbox or a filter this is a live count of the "
            "rows intersecting the bbox and matching the filter rather than "
            "the dataset's cached whole-table total. It is also "
            "null, like match_count, when that live count could not "
            "be computed within the query budget"
        ),
    )
    match_count: int | None = Field(
        default=None,
        description=(
            "Exact total across the WHOLE source, not just the previewed "
            "features — WHOLE meaning the request's bbox when one was sent, "
            "the same sense source_feature_count uses that word, and always "
            "within the request's layer filters. What it "
            "counts is per-operation, so read it against the operation you "
            "sent rather than as one number: select_by_location gives the "
            "selected source features and intersect gives the output "
            "pieces, and for both of those it IS the output total; "
            "spatial_join gives intersecting source/join PAIRS, which is "
            "NOT the output total, because the join keeps every source row "
            "(use source_feature_count for that operation). intersect and "
            "spatial_join both scope this total to a bbox on the request; "
            "select_by_location's count is a separate uncapped query the "
            "request's bbox does not reach, so it stays unscoped even "
            "though its preview rows are viewport-limited too. Null for "
            "operations that report no such total, and when the count "
            "could not be computed within the query budget"
        ),
    )


class AnalysisMaterializeRequest(BaseModel):
    """Parameters for materializing an analysis result as a new dataset."""

    operation: Literal[
        "buffer",
        "centroid",
        "clip",
        "dissolve",
        "spatial_join",
        "measure",
        "select_by_location",
        "intersect",
    ]
    title: str = Field(min_length=1, max_length=500)
    distance_meters: float | None = Field(
        default=None,
        gt=0,
        le=100_000,
        description="Buffer distance in meters (buffer only)",
    )
    mask: dict[str, Any] | None = Field(
        default=None,
        description=(
            "GeoJSON Polygon or MultiPolygon geometry in EPSG:4326 "
            "(clip and select_by_location)"
        ),
    )
    mask_dataset_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Polygon dataset supplying the second layer: the area clipped to, "
            "selected against, or overlaid with. For clip and "
            "select_by_location it is the alternative to `mask`; for intersect "
            "it is REQUIRED and `mask` is rejected, because an overlay carries "
            "the second layer's attributes onto its output and a drawn polygon "
            "has none."
        ),
    )
    by_field: str | None = Field(
        default=None,
        max_length=63,
        description="Optional group-by column for dissolve",
    )
    join_dataset_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Dataset to join against; each source feature gains a count of the "
            "features from it that intersect (spatial_join only)"
        ),
    )
    join_fields: list[str] | None = Field(
        default=None,
        max_length=MAX_SPATIAL_JOIN_FIELDS,
        description=(
            "Columns to copy from the intersecting join feature, prefixed "
            "'join_' in the output. Ties break on the lowest join-layer gid "
            "(spatial_join only)"
        ),
    )
    filter: dict[str, Any] | None = Field(default=None, description=_FILTER_DESCRIPTION)
    mask_filter: dict[str, Any] | None = Field(
        default=None, description=_MASK_FILTER_DESCRIPTION
    )
    join_filter: dict[str, Any] | None = Field(
        default=None, description=_JOIN_FILTER_DESCRIPTION
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_ignored_params(cls, data: Any) -> Any:
        return _drop_params_for_other_operations(data)

    @model_validator(mode="after")
    def _require_operation_params(self) -> "AnalysisMaterializeRequest":
        _require_analysis_params(self)
        return self


class AnalysisMaterializeResponse(BaseModel):
    """Async materialize job handle; poll GET /jobs/{job_id} for progress."""

    job_id: uuid.UUID
    status: str


class RefreshVerification(BaseModel):
    decision: Literal["allowed", "blocked", "rejected"]
    source_binding: dict[str, Any]
    source_binding_fingerprint: str | None = None
    source_count: int | None
    fetched_count: int | None
    count_status: Literal["matched", "mismatched", "unavailable"]
    identity_check: Literal["unavailable", "content_digest", "arcgis_id_set"]
    content_digest: str | None = None
    arcgis_id_coverage: dict[str, Any] | None = None
    staged_geometry_type: str | None = None
    staged_srid: int | None = None
    staged_coordinate_dimension: int | None = None
    geometry_contract: dict[str, Any] | None = None
    review_reasons: list[ReviewReason]
    review_fingerprint: str | None = Field(
        description=(
            "Identifies what a blocked run asks a person to accept. A service "
            "refresh fingerprints all of its evidence, so its acceptance must "
            "fetch the same data again. A file replacement or service re-upload "
            "fingerprints only its review reasons, removed columns, type "
            "changes and, for a geometry reason, the geometry facts, which is "
            "what its preview shows. A run held because features were edited "
            "while it ran also names the edits it found, so accepting it does "
            "not cover a later edit."
        )
    )
    review_acknowledged_by: Literal["preview", "accepted_run"] | None = Field(
        default=None,
        description=(
            "Why a replacement judged on its preview published: its commit "
            "carried the preview's fingerprint, or a person accepted a blocked "
            "run with the same changes."
        ),
    )
    accepted_blocked_run_id: uuid.UUID | None
    data_unchanged: bool | None = Field(
        default=None,
        description=(
            "True when this service refresh or file re-upload brought exactly "
            "the columns and rows the dataset already held, so it published no "
            "new version; last_refreshed_at still moves. False when the data "
            "differed or could not be compared. Null when the run made no "
            "comparison: a service re-upload, a file replacing data that came "
            "from another origin, or a run verification held back."
        ),
    )
    acceptance_consumed_by_run_id: uuid.UUID | None = None
    data_revision: int | None = Field(
        default=None,
        description=(
            "The dataset's data revision when this run checked its live table. "
            "A run accepted after a live edit publishes over this revision."
        ),
    )


class DatasetRefreshRunResponse(BaseModel):
    """One refresh attempt, including failures.

    Refresh details are redacted for callers who are neither the dataset owner nor
    an admin: ``triggered_by``, ``triggered_by_username``, ``error_code``,
    ``error_message``, ``schema_diff`` and ``verification``. A public dataset's refresh history
    otherwise enumerates who edits it, and failure text leaks internal origin
    detail.
    """

    id: uuid.UUID
    dataset_id: uuid.UUID
    dataset_version_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The version this run produced. Null for a run that never committed a swap."
        ),
    )
    ingest_job_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The ingest job that carried out the work. Nulls out when the job "
            "row is purged by retention; the run itself survives."
        ),
    )
    origin_kind: str = Field(
        description=(
            "The run's execution door, not the dataset's origin: upload, "
            "postgis, service, stac, raster, or restore (the previous "
            "version published again). The two can visibly "
            "diverge; for example a STAC-imported raster's pending or "
            "failed replace run is recorded 'upload' while the dataset's "
            "origin stays 'stac' until the replace succeeds. 'raster' "
            "itself is reserved for a future, distinct raster-replace door "
            "label, with today's raster-replace runs recorded 'upload'."
        )
    )
    trigger: str = Field(description="manual, api, cli, or scheduled")
    scheduled_for: datetime | None = Field(
        default=None,
        description=(
            "The scheduled occurrence time. Null for manual, API, and CLI runs."
        ),
    )
    claim_deadline: datetime | None = Field(
        default=None,
        description=(
            "The immutable admission deadline for a scheduled or keyed run. "
            "Null for legacy runs without an admission fence."
        ),
    )
    status: str = Field(
        description="pending, running, succeeded, failed, cancelled, or blocked"
    )
    triggered_by: uuid.UUID | None = None
    triggered_by_username: str | None = None
    started_at: datetime = Field(
        description="Dispatch time, not claim time — queue wait is visible"
    )
    claimed_at: datetime | None = Field(
        default=None,
        description=(
            "When a worker began executing the run. Queue wait is this minus "
            "started_at; null while the run is still queued."
        ),
    )
    finished_at: datetime | None = None
    feature_count_before: int | None = None
    feature_count_after: int | None = None
    schema_diff: SchemaDiff | None = Field(
        default=None,
        description=(
            "Schema drift measured against the incoming data at swap time. "
            "Null for a run that never reached the swap."
        ),
    )
    verification: RefreshVerification | None = Field(
        default=None,
        description=(
            "Pre-publication count evidence, review reasons, and publication decision."
        ),
    )
    error_code: str | None = None
    error_message: str | None = Field(
        default=None, description="Short redacted failure reason"
    )


class DatasetRefreshRunListResponse(BaseModel):
    runs: list[DatasetRefreshRunResponse]
    total: int
