"""DCAT-US 3.0 serialization for GeoLens records."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
import re
import uuid
from typing import TYPE_CHECKING

import structlog

from app.core.geo import shown_extent
from app.standards.distributions import (
    RASTER_TILES_DISTRIBUTION_TYPE,
    TILESET_DISTRIBUTION_TYPE,
    PublishedDistribution,
    is_uri_template,
    published_distributions,
)
from app.standards.text import has_text, required_description

if TYPE_CHECKING:
    from app.modules.catalog.datasets.domain.models import (
        Dataset,
        Record,
        RecordContact,
    )

logger = structlog.stdlib.get_logger(__name__)

DCAT_US_CONTEXT = "https://resources.data.gov/dcat-us/3.0.0"
SERVICE_DISTRIBUTION_TYPES = {
    "api",
    "ogcService",
    "ogc_features",
    "vector_tiles",
    RASTER_TILES_DISTRIBUTION_TYPE,
    TILESET_DISTRIBUTION_TYPE,
}
_EMAIL_PATTERN = re.compile(r"^mailto:[\w_~!$&'()*+,;=:.-]+@[\w.-]+\.[\w.-]+$")


def record_to_dcat_us3(
    dataset: Dataset,
    base_url: str,
    *,
    app_base_url: str,
    include_context: bool = True,
    catalog_contact_email: str | None = None,
    lineage_summary: str | None = None,
    has_raster_asset: bool = False,
    vrt_extents: Mapping[uuid.UUID, object | None] | None = None,
) -> dict:
    """Serialize a GeoLens dataset to the DCAT-US Schema v3.0 profile.

    ``lineage_summary`` arrives access-checked from the caller rather
    than off the record, since an analysis output's lineage names
    datasets an anonymous requester may not see. ``app_base_url`` is the
    public APP base URL, where the raster tile template is served.
    ``has_raster_asset`` gates the COG download distribution
    the same way. A VRT shows only the extent
    ``vrt_extents`` (``visible_vrt_extents``) holds for it.
    """
    record = dataset.record
    result: dict = {}

    if include_context:
        result["@context"] = DCAT_US_CONTEXT

    result["@id"] = f"{base_url}/datasets/{dataset.id}/dcat-us/3.0"
    result["@type"] = "Dataset"
    result["identifier"] = str(dataset.id)
    result["title"] = record.title

    result["description"] = required_description(record.title, record.summary)

    result["publisher"] = _organization(record)

    contacts = [_contact_to_dcat_us3(contact) for contact in record.contacts]
    contacts = [contact for contact in contacts if contact is not None]
    if not contacts and catalog_contact_email is not None:
        contacts = [_catalog_contact(catalog_contact_email)]
    if contacts:
        result["contactPoint"] = contacts

    lang = _language_code(getattr(record, "language", None))
    if lang is not None:
        result["language"] = lang

    if record.created_at is not None:
        result["issued"] = _date_value(record.created_at)

    if record.updated_at is not None:
        result["modified"] = _date_value(record.updated_at)

    keywords = [kw.keyword for kw in record.keywords if kw.keyword]
    if keywords:
        result["keyword"] = keywords

    if record.update_frequency is not None:
        result["accrualPeriodicity"] = record.update_frequency

    access_rights = record.access_constraints or record.visibility
    if access_rights is not None:
        result["accessRights"] = access_rights

    if record.usage_constraints is not None:
        # DCAT-US 3.0 types `rights` as a list of statements (like `provenance`),
        # not a bare string; a string fails JSON Schema validation and, under the
        # filter-the-feed posture, silently drops the record from the catalog.
        result["rights"] = [record.usage_constraints]

    if lineage_summary is not None:
        result["provenance"] = [lineage_summary]

    temporal = _temporal_to_dcat_us3(record)
    if temporal is not None:
        result["temporal"] = [temporal]

    spatial = _spatial_to_dcat_us3(
        record, shown_extent(record, dataset.id, vrt_extents)
    )
    if spatial is not None:
        result["spatial"] = spatial

    if record.theme_category:
        result["theme"] = [_concept(theme) for theme in record.theme_category]

    distributions = published_distributions(
        dataset,
        api_base_url=base_url,
        app_base_url=app_base_url,
        has_raster_asset=has_raster_asset,
    )
    if distributions:
        result["distribution"] = [
            _distribution_to_dcat_us3(
                distribution,
                publisher=result["publisher"],
                contacts=contacts,
                license_value=record.license,
                landing_iri=result["@id"],
            )
            for distribution in distributions
        ]

    return _strip_empty(result)


def catalog_to_dcat_us3(
    datasets: list[Dataset],
    base_url: str,
    *,
    app_base_url: str,
    catalog_contact_email: str | None = None,
    lineage_by_record_id: Mapping[uuid.UUID, str | None] | None = None,
    has_raster_asset_by_id: Mapping[uuid.UUID, bool] | None = None,
    vrt_extents: Mapping[uuid.UUID, object | None] | None = None,
) -> dict:
    """Serialize visible datasets to a DCAT-US 3.0 Catalog document.

    Every visible input dataset is emitted. Required descriptions use a
    deterministic title fallback; missing record contacts use the explicitly
    configured catalog role mailbox. Without that mailbox, serialization stays
    truthful and validation reports the unresolved mandatory field.
    """
    now = datetime.now(timezone.utc).isoformat()
    lineage = lineage_by_record_id or {}
    raster_assets = has_raster_asset_by_id or {}
    entries = [
        record_to_dcat_us3(
            ds,
            base_url,
            app_base_url=app_base_url,
            include_context=False,
            catalog_contact_email=catalog_contact_email,
            lineage_summary=lineage.get(ds.record_id),
            has_raster_asset=raster_assets.get(ds.id, False),
            vrt_extents=vrt_extents,
        )
        for ds in datasets
    ]
    publisher = {"@type": "Organization", "name": "GeoLens"}

    result = {
        "@context": DCAT_US_CONTEXT,
        "@id": f"{base_url}/datasets/dcat-us/3.0",
        "@type": "Catalog",
        "identifier": f"{base_url}/datasets/dcat-us/3.0",
        "title": "GeoLens Dataset Catalog",
        "description": "Geospatial dataset catalog managed by GeoLens",
        "issued": now,
        "modified": now,
        "language": "en",
        "publisher": publisher,
        "dataset": entries,
    }
    if catalog_contact_email is not None:
        result["contactPoint"] = [_catalog_contact(catalog_contact_email)]
    return result


def dcat_us3_fallback_fields(
    dataset: Dataset,
    catalog_contact_email: str | None = None,
) -> tuple[str, ...]:
    """Return required fields supplied by deterministic profile fallbacks."""
    fields: list[str] = []
    if not has_text(dataset.record.summary):
        fields.append("description")
    has_record_contact = any(
        _contact_to_dcat_us3(contact) is not None for contact in dataset.record.contacts
    )
    if not has_record_contact and catalog_contact_email is not None:
        fields.append("contactPoint")
    return tuple(fields)


def _organization(record: Record) -> dict:
    name = record.source_organization or record.owner_org or "GeoLens"
    return {"@type": "Organization", "name": name.strip() or "GeoLens"}


def _catalog_contact(contact_email: str) -> dict:
    """Build a neutral non-personal contact for the catalog operator.

    DCAT-US requires both a formatted name and mail address. When record-level
    contact metadata is absent, the operator-configured role mailbox keeps the
    fallback explicit without claiming that the mailbox belongs to a dataset's
    source publisher.
    """
    return {
        "@type": "Kind",
        "fn": "Catalog metadata contact",
        "hasEmail": _mailto(contact_email),
    }


def _contact_to_dcat_us3(contact: RecordContact) -> dict | None:
    if contact.email is None:
        return None

    name = contact.name or contact.organization
    email = _mailto(contact.email.strip())
    if not has_text(name) or _EMAIL_PATTERN.fullmatch(email) is None:
        return None

    result: dict = {
        "@type": "Kind",
        "fn": name.strip(),
        "hasEmail": email,
    }
    if contact.organization is not None:
        result["organization-name"] = contact.organization
    if contact.phone is not None:
        result["tel"] = contact.phone
    if contact.role is not None:
        result["title"] = contact.role
    return _strip_empty(result)


def _distribution_to_dcat_us3(
    distribution: PublishedDistribution,
    *,
    publisher: dict,
    contacts: list[dict],
    license_value: str | None,
    landing_iri: str,
) -> dict:
    url = distribution.url
    # A URI template is not an IRI: point at the dataset and keep the template
    # readable in the description.
    is_template = is_uri_template(url)
    access_url = landing_iri if is_template else url
    description = distribution.description
    if is_template:
        note = f"Tile URL template: {url}"
        description = f"{note} {description}" if description else note
    result: dict = {
        "@type": "Distribution",
        "accessURL": access_url,
    }

    if distribution.title is not None:
        result["title"] = distribution.title
    if description is not None:
        result["description"] = description
    if distribution.distribution_type == "download":
        result["downloadURL"] = url
    if distribution.format is not None:
        result["format"] = distribution.format
    if distribution.media_type is not None:
        result["mediaType"] = distribution.media_type
    if license_value is not None:
        result["license"] = license_value

    if distribution.distribution_type in SERVICE_DISTRIBUTION_TYPES and contacts:
        result["accessService"] = [
            {
                "@type": "DataService",
                "title": distribution.title or "GeoLens data service",
                "endpointURL": [access_url],
                **({"description": description} if is_template else {}),
                "publisher": publisher,
                "contactPoint": contacts,
            }
        ]

    return _strip_empty(result)


def _temporal_to_dcat_us3(record: Record) -> dict | None:
    if record.temporal_start is None and record.temporal_end is None:
        return None

    result: dict = {"@type": "PeriodOfTime"}
    if record.temporal_start is not None:
        result["startDate"] = record.temporal_start.isoformat()
    if record.temporal_end is not None:
        result["endDate"] = record.temporal_end.isoformat()
    return result


def _spatial_to_dcat_us3(record: Record, spatial_extent: object) -> dict | None:
    if spatial_extent is None:
        return None

    from app.core.geo import extent_to_span_bbox

    # The bbox below is a planar WKT ring, which cannot express
    # RFC 7946's west > east crossing bbox -- a ring built from one silently
    # becomes the complementary 340°. Take the monotonic span, so a seam-crossing
    # extent serializes over-broad (-180..180) but honest. extent_to_span_bbox
    # swallows geoalchemy/shapely parse failures and returns None (no spatial).
    bounds = extent_to_span_bbox(spatial_extent)
    if bounds is None:
        logger.debug(
            "DCAT-US spatial extent serialization failed", record_id=str(record.id)
        )
        return None
    min_x, min_y, max_x, max_y = bounds

    return {
        "@type": "Location",
        "bbox": (
            f"POLYGON(({min_x} {min_y}, "
            f"{min_x} {max_y}, "
            f"{max_x} {max_y}, "
            f"{max_x} {min_y}, "
            f"{min_x} {min_y}))"
        ),
    }


def _concept(value: str) -> dict:
    return {"@type": "Concept", "prefLabel": value}


def _language_code(value: str | None) -> str | None:
    if value is None:
        return "en"
    code = value.replace("_", "-").split("-", maxsplit=1)[0].strip().lower()
    if len(code) == 2:
        return code
    return None


def _date_value(value: date | datetime) -> str:
    return value.isoformat()


def _mailto(value: str) -> str:
    if value.startswith("mailto:"):
        return value
    return f"mailto:{value}"


def _strip_empty(value: dict) -> dict:
    return {
        key: item
        for key, item in value.items()
        if item is not None and item != [] and item != {}
    }
