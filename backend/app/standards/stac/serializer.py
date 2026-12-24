"""STAC 1.0 serializer: transforms OGC Record dicts into STAC Item/Collection JSON.

Pure dict restructuring -- no database queries.
"""

from __future__ import annotations

from app.core.raster_bands import band_display_name, stac_band_nodata
from app.core.text import canonical_language_tag

# Conformance class URIs for the GeoLens STAC API
STAC_CONFORMANCE: list[str] = [
    "https://api.stacspec.org/v1.0.0/core",
    "https://api.stacspec.org/v1.0.0/collections",
    "https://api.stacspec.org/v1.0.0/item-search",
]

STAC_PROJECTION_EXTENSION_URI = (
    "https://stac-extensions.github.io/projection/v2.0.0/schema.json"
)
STAC_RASTER_EXTENSION_URI = (
    "https://stac-extensions.github.io/raster/v1.1.0/schema.json"
)
STAC_LANGUAGE_EXTENSION_URI = (
    "https://stac-extensions.github.io/language/v1.0.0/schema.json"
)

# STAC extension properties copied from OGC record properties unchanged
_STAC_EXTENSION_PROPS = ("proj:shape",)

# The raster extension's band data types. rasterio and Titiler name the complex
# ones after numpy.
_DATA_TYPES = frozenset(
    {
        *(f"int{bits}" for bits in (8, 16, 32, 64)),
        *(f"uint{bits}" for bits in (8, 16, 32, 64)),
        *(f"float{bits}" for bits in (16, 32, 64)),
        "cint16",
        "cint32",
        "cfloat32",
        "cfloat64",
    }
)
_NUMPY_COMPLEX_TYPES = {
    "complex_int16": "cint16",
    "complex64": "cfloat32",
    "complex128": "cfloat64",
}
# band_info's statistics keys, as fetch_cog_info takes them from Titiler, and
# their names in the raster extension's statistics object.
_STATISTICS = {
    "min": "minimum",
    "max": "maximum",
    "mean": "mean",
    "std": "stddev",
    "valid_percent": "valid_percent",
}

# The asset holding a raster's data, which its raster:bands describe: the COG,
# or a manifest VRT.
_DATA_ASSET_KEYS = ("data", "vrt")

_RTL_LANGS = {"ar", "fa", "he", "ur"}


def _build_stac_links(
    item_id: str,
    collection_id: str | None,
    stac_api_url: str,
    derived_from_id: str | None = None,
) -> list[dict]:
    """Build the ``links`` array for a STAC Item.

    ``derived_from_id`` is the source item of an analysis output.
    It must already be access-checked by the caller — this function only
    formats the link, and an id that reached it is emitted.
    """
    self_href = (
        f"{stac_api_url}/collections/{collection_id}/items/{item_id}"
        if collection_id
        else f"{stac_api_url}/items/{item_id}"
    )
    links: list[dict] = [
        {
            "rel": "self",
            "href": self_href,
            "type": "application/geo+json",
        },
        {
            "rel": "root",
            "href": stac_api_url,
            "type": "application/json",
        },
        {
            "rel": "parent",
            "href": (
                f"{stac_api_url}/collections/{collection_id}"
                if collection_id
                else stac_api_url
            ),
            "type": "application/json",
        },
    ]
    if collection_id:
        links.append(
            {
                "rel": "collection",
                "href": f"{stac_api_url}/collections/{collection_id}",
                "type": "application/json",
            }
        )
    if derived_from_id:
        links.append(
            {
                "rel": "derived_from",
                "href": f"{stac_api_url}/items/{derived_from_id}",
                "type": "application/geo+json",
            }
        )
    return links


def _build_language_object(language: object) -> dict | None:
    """Convert GeoLens' OGC language string into a STAC Language Object."""
    if not isinstance(language, str):
        return None

    code = canonical_language_tag(language, strict=False)
    if code is None:
        return None

    result = {"code": code}
    base = code.split("-", 1)[0].lower()
    if base in _RTL_LANGS:
        result["dir"] = "rtl"
    return result


def _append_unique(values: list[str], value: str) -> None:
    if value not in values:
        values.append(value)


def _normalize_extension_uris(values: list[str]) -> list[str]:
    """Canonicalize extension versions whose properties GeoLens emits."""
    normalized: list[str] = []
    for value in values:
        if value.startswith("https://stac-extensions.github.io/projection/"):
            value = STAC_PROJECTION_EXTENSION_URI
        elif value.startswith("https://stac-extensions.github.io/raster/"):
            value = STAC_RASTER_EXTENSION_URI
        _append_unique(normalized, value)
    return normalized


def _stac_data_type(dtype: object) -> str | None:
    if not isinstance(dtype, str):
        return None
    data_type = _NUMPY_COMPLEX_TYPES.get(dtype, dtype)
    return data_type if data_type in _DATA_TYPES else None


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _stac_bands(band_info: object, dtype: str | None, nodata: str | None) -> list[dict]:
    """A raster's stored band_info as the raster extension's Band objects.

    Read from band_info rather than the record's bands, which carry neither the
    statistics a remote COG's bands hold nor its dtype. ``dtype`` and
    ``nodata`` are the raster's, for bands without their own; a band's own
    ``nodata`` key wins even when it is None, which local ingest writes for a
    raster with none. A nodata the extension doesn't allow is left out, and so
    is a band with no field, since a Band needs one.
    """
    stac_bands = []
    for band in band_info if isinstance(band_info, list) else []:
        if not isinstance(band, dict):
            continue
        stac_band: dict = {}
        name = band_display_name(band)
        if name:
            stac_band["name"] = name
        data_type = _stac_data_type(band.get("dtype") or dtype)
        if data_type:
            stac_band["data_type"] = data_type
        band_nodata = stac_band_nodata(band.get("nodata", nodata))
        if band_nodata is not None:
            stac_band["nodata"] = band_nodata
        statistics = {
            stac_key: band[key]
            for key, stac_key in _STATISTICS.items()
            if _is_number(band.get(key))
        }
        if statistics:
            stac_band["statistics"] = statistics
        if band.get("description"):
            stac_band["description"] = band["description"]
        if stac_band:
            stac_bands.append(stac_band)
    return stac_bands


def _projection_code(properties: dict) -> str | None:
    """Return a Projection Extension v2 code, accepting legacy input safely."""
    value = properties.get("proj:code")
    if value is None:
        value = properties.get("proj:epsg")
        if value is not None:
            value = f"EPSG:{value}"
    if value is None:
        return None
    return str(value)


def _item_datetime(record: dict) -> str | None:
    """The item's ``datetime``. A record with only an end has no start to show,
    and STAC takes start_datetime and end_datetime together, so its item is the
    end's instant. OGC Records keeps created_at there and the open start in
    ``time``."""
    props = record["properties"]
    start, end = (props.get("time") or {}).get("interval", [[None, None]])[0]
    if not props.get("start_datetime") and start == ".." and end not in (None, ".."):
        return f"{end}T00:00:00Z"
    return props.get("datetime")


def ogc_record_to_stac_item(
    record: dict,
    *,
    collection_id: str | None = None,
    stac_api_url: str,
    derived_from_id: str | None = None,
    crs_metres_per_unit: float | None = None,
    band_info: list | None = None,
    dtype: str | None = None,
    nodata: str | None = None,
) -> dict:
    """Transform an OGC Record Feature dict into a STAC 1.0 Item dict.

    Parameters
    ----------
    record:
        Dict produced by ``dataset_to_ogc_record()``.
    collection_id:
        Optional STAC collection this item belongs to.
    stac_api_url:
        Base URL for the STAC API (e.g. ``https://host/api/stac``).
    crs_metres_per_unit:
        The raster CRS's metres per unit. The record's ``gsd`` is in CRS units
        and STAC's is in metres, so without this (a geographic or unknown CRS)
        the item has no ``gsd``.
    band_info, dtype, nodata:
        The raster's stored band_info, dtype and nodata, which ``raster:bands``
        is built from. A band without its own dtype or nodata key takes the
        raster's. The raster extension defines ``raster:bands`` on assets, so
        they go on the data asset, and an item without one has none.
    """
    props = record["properties"]

    # datetime is ALWAYS present, may be null.
    stac_props: dict = {
        "datetime": _item_datetime(record),
    }

    if props.get("start_datetime"):
        stac_props["start_datetime"] = props["start_datetime"]
        stac_props["end_datetime"] = props.get("end_datetime")

    if props.get("title"):
        stac_props["title"] = props["title"]
    if props.get("description"):
        stac_props["description"] = props["description"]

    stac_extensions = _normalize_extension_uris(
        list(record.get("stac_extensions") or [])
    )

    # Language (from OGC Record properties, serialized per the STAC language extension)
    language = _build_language_object(props.get("language"))
    if language:
        stac_props["language"] = language
        _append_unique(stac_extensions, STAC_LANGUAGE_EXTENSION_URI)

    # STAC extension properties. Projection v2 replaced integer ``proj:epsg``
    # with an authority-qualified string ``proj:code``. Accepting the legacy
    # key at this boundary keeps callers safe without ever emitting it.
    proj_code = _projection_code(props)
    if proj_code is not None:
        stac_props["proj:code"] = proj_code

    for key in _STAC_EXTENSION_PROPS:
        if key in props:
            stac_props[key] = props[key]
    if props.get("gsd") is not None and crs_metres_per_unit is not None:
        stac_props["gsd"] = props["gsd"] * crs_metres_per_unit

    if any(key.startswith("proj:") for key in stac_props):
        _append_unique(stac_extensions, STAC_PROJECTION_EXTENSION_URI)

    assets = dict(record.get("assets", {}))
    bands = _stac_bands(band_info, dtype, nodata)
    data_key = next((key for key in _DATA_ASSET_KEYS if key in assets), None)
    if bands and data_key is not None:
        assets[data_key] = {**assets[data_key], "raster:bands": bands}
        _append_unique(stac_extensions, STAC_RASTER_EXTENSION_URI)
    elif STAC_RASTER_EXTENSION_URI in stac_extensions:
        stac_extensions.remove(STAC_RASTER_EXTENSION_URI)

    item: dict = {
        "type": "Feature",
        "stac_version": "1.0.0",
        "id": record["id"],
        "geometry": record.get("geometry"),
        "properties": stac_props,
        "links": _build_stac_links(
            record["id"], collection_id, stac_api_url, derived_from_id
        ),
        "assets": assets,
    }
    if record.get("bbox") is not None:
        item["bbox"] = record["bbox"]

    # STAC extensions
    if stac_extensions:
        item["stac_extensions"] = stac_extensions

    # Collection membership
    if collection_id:
        item["collection"] = collection_id

    return item


def ogc_collection_to_stac_collection(
    collection_id: str,
    name: str,
    description: str | None,
    *,
    spatial_extent: list[float] | None = None,
    temporal_extent: list[str | None] | None = None,
    stac_api_url: str,
    keywords: list[str] | None = None,
    summaries: dict | None = None,
    license: str | None = None,
) -> dict:
    """Build a STAC Collection dict from GeoLens collection metadata.

    ``spatial_extent`` defaults to global — a schema-validity backstop
    only, reached in practice only when every member record has a NULL
    spatial extent. ``license`` is an SPDX identifier, ``"various"``, or
    ``None`` (emitted as STAC 1.0's ``"proprietary"`` placeholder for
    unknown licenses).
    """
    result: dict = {
        "type": "Collection",
        "stac_version": "1.0.0",
        "id": collection_id,
        "title": name,
        "description": description or "",
        "license": license or "proprietary",
        "extent": {
            "spatial": {
                "bbox": [spatial_extent or [-180, -90, 180, 90]],
            },
            "temporal": {
                "interval": [temporal_extent or [None, None]],
            },
        },
        "links": [
            {
                "rel": "self",
                "href": f"{stac_api_url}/collections/{collection_id}",
                "type": "application/json",
            },
            {
                "rel": "root",
                "href": stac_api_url,
                "type": "application/json",
            },
            {
                "rel": "parent",
                "href": stac_api_url,
                "type": "application/json",
            },
            {
                "rel": "items",
                "href": f"{stac_api_url}/collections/{collection_id}/items",
                "type": "application/geo+json",
            },
        ],
    }
    if keywords:
        result["keywords"] = keywords
    if summaries:
        result["summaries"] = summaries
        if any(key.startswith("proj:") for key in summaries):
            result["stac_extensions"] = [STAC_PROJECTION_EXTENSION_URI]
    return result
