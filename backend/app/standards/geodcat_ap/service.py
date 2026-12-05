"""GeoDCAT-AP 2.0.0 JSON-LD serialization for GeoLens records.

GeoDCAT-AP is the geospatial profile of DCAT-AP (EU / INSPIRE). It extends
DCAT 3 with the geospatial and ISO 19115 / 19139 metadata GeoLens already
stores. This serializer produces plain-dict JSON-LD (no rdflib) consistent
with the W3C DCAT 3 serializer in ``app.standards.dcat.service`` — it reuses
that module's namespace context and language-URI mapping rather than
re-deriving model access.

References:
  - GeoDCAT-AP 2.0.0: https://semiceu.github.io/GeoDCAT-AP/releases/2.0.0/
  - ISO 19115 CI_RoleCode → DCAT-AP agent-role mapping (GeoDCAT-AP §responsible party)
"""

from __future__ import annotations

import structlog
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app.core.geo import shown_extent
from app.standards.dcat.service import (
    DCAT_CONTEXT,
    _lang_to_uri,
)
from app.standards.distributions import (
    RASTER_TILES_DISTRIBUTION_TYPE,
    TILESET_DISTRIBUTION_TYPE,
    PublishedDistribution,
    is_uri_template,
    published_distributions,
)
from app.standards.ogc.utils import normalize_language_tag
from app.standards.text import (
    frequency_node,
    has_text,
    iri_reference,
    license_node,
    media_type_node,
    required_description,
)

logger = structlog.stdlib.get_logger(__name__)

if TYPE_CHECKING:
    from app.modules.catalog.datasets.domain.models import (
        Dataset,
        Record,
        RecordContact,
    )
# GeoDCAT-AP extends the DCAT 3 context with the geospatial / EU namespaces it
# relies on (GeoSPARQL for geometry/CRS, ADMS for status, locn, prov, geodcat
# for the responsible-party role vocabulary).
GEODCAT_AP_CONTEXT: dict[str, str] = {
    **DCAT_CONTEXT,
    "adms": "http://www.w3.org/ns/adms#",
    "gsp": "http://www.opengis.net/ont/geosparql#",
    "locn": "http://www.w3.org/ns/locn#",
    "prov": "http://www.w3.org/ns/prov#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "geodcat": "http://data.europa.eu/930/",
}

# OGC EPSG CRS URI base — GeoDCAT-AP recommends referencing the reference
# system via an HTTP URI (here the OGC EPSG register).
_OGC_CRS_URI_BASE = "http://www.opengis.net/def/crs/EPSG/0/"

# ISO 19115 CI_RoleCode → the DCAT-AP / GeoDCAT-AP property used to attach the
# responsible party. GeoDCAT-AP maps a handful of roles to first-class DCAT-AP
# properties and the remainder to the ``geodcat:`` role vocabulary. Roles not
# listed here still surface as a generic ``dcat:contactPoint``.
_ROLE_TO_PROPERTY: dict[str, str] = {
    "pointOfContact": "dcat:contactPoint",
    "publisher": "dcterms:publisher",
    "author": "dcterms:creator",
    "originator": "dcterms:creator",
    "owner": "geodcat:custodian",
    "custodian": "geodcat:custodian",
    "distributor": "geodcat:distributor",
    "principalInvestigator": "geodcat:principalInvestigator",
    "processor": "geodcat:processor",
    "resourceProvider": "geodcat:resourceProvider",
    "user": "geodcat:user",
    "rightsHolder": "dcterms:rightsHolder",
    "contributor": "dcterms:contributor",
}

SERVICE_DISTRIBUTION_TYPES = {
    "api",
    "ogcService",
    "ogc_features",
    "vector_tiles",
    RASTER_TILES_DISTRIBUTION_TYPE,
    TILESET_DISTRIBUTION_TYPE,
}


def record_to_geodcat_ap(
    dataset: Dataset,
    base_url: str,
    *,
    app_base_url: str,
    include_context: bool = True,
    lineage_summary: str | None = None,
    has_raster_asset: bool = False,
    vrt_extents: Mapping[uuid.UUID, object | None] | None = None,
) -> dict:
    """Serialize a GeoLens dataset to GeoDCAT-AP 2.0.0 JSON-LD.

    ``dataset`` needs ``record`` and its keywords/contacts/distributions
    eager-loaded. ``app_base_url``: the raster tile
    template is served there, not under the API base. ``include_context``:
    False for entries nested in a catalog feed to avoid duplication.
    ``lineage_summary`` (``dcterms:provenance``) arrives already
    access-checked by the caller, not read off the record,
    since an analysis output's lineage names datasets an anonymous
    requester may not see. ``has_raster_asset`` gates the COG download
    distribution the same way. A VRT shows only the extent
    ``vrt_extents`` (``visible_vrt_extents``) holds for it.
    """
    record = dataset.record
    result: dict = {}

    if include_context:
        result["@context"] = GEODCAT_AP_CONTEXT

    lang = normalize_language_tag(getattr(record, "language", None), fallback="en")
    assert lang is not None

    result["@type"] = "dcat:Dataset"
    result["@id"] = f"{base_url}/datasets/{dataset.id}"
    result["dcterms:identifier"] = str(dataset.id)
    result["dcterms:title"] = {"@value": record.title, "@language": lang}
    result["dcterms:language"] = _lang_to_uri(lang)

    result["dcterms:description"] = {
        "@value": required_description(record.title, record.summary),
        "@language": lang,
    }

    if record.created_at is not None:
        result["dcterms:issued"] = record.created_at.isoformat()

    if record.updated_at is not None:
        result["dcterms:modified"] = record.updated_at.isoformat()

    if record.keywords:
        result["dcat:keyword"] = [kw.keyword for kw in record.keywords if kw.keyword]

    # Publisher: prefer source_organization, then owner_org, else GeoLens.
    publisher_name = record.source_organization or record.owner_org or "GeoLens"
    result["dcterms:publisher"] = {"@type": "foaf:Agent", "foaf:name": publisher_name}

    if record.license is not None:
        result["dcterms:license"] = license_node(record.license)

    # Lineage → provenance (GeoDCAT-AP: dcterms:provenance / prov:Activity).
    if lineage_summary is not None:
        result["dcterms:provenance"] = {
            "@type": "dcterms:ProvenanceStatement",
            "rdfs:label": {"@value": lineage_summary, "@language": lang},
        }

    # Maintenance / update frequency (ISO MD_MaintenanceFrequencyCode).
    if record.update_frequency is not None:
        result["dcterms:accrualPeriodicity"] = frequency_node(record.update_frequency)

    # Constraints. GeoDCAT-AP maps ISO access/use constraints to
    # dcterms:accessRights and dcterms:rights respectively (free text here).
    if record.access_constraints is not None:
        result["dcterms:accessRights"] = {
            "@type": "dcterms:RightsStatement",
            "rdfs:label": record.access_constraints,
        }
    if record.usage_constraints is not None:
        result["dcterms:rights"] = {
            "@type": "dcterms:RightsStatement",
            "rdfs:label": record.usage_constraints,
        }

    # Reference system / CRS → dcterms:conformsTo with an OGC EPSG URI.
    crs_uri = _crs_uri(dataset)
    if crs_uri is not None:
        result["dcterms:conformsTo"] = {"@id": crs_uri}

    # Responsible parties by CI_RoleCode (does NOT fabricate missing contacts).
    _apply_responsible_parties(result, record.contacts)

    distributions = published_distributions(
        dataset,
        api_base_url=base_url,
        app_base_url=app_base_url,
        has_raster_asset=has_raster_asset,
    )
    if distributions:
        result["dcat:distribution"] = [
            _distribution_to_geodcat_ap(d, record=record, landing_iri=result["@id"])
            for d in distributions
        ]

    if record.temporal_start or record.temporal_end:
        temporal: dict = {"@type": "dcterms:PeriodOfTime"}
        if record.temporal_start:
            temporal["dcat:startDate"] = record.temporal_start.isoformat()
        if record.temporal_end:
            temporal["dcat:endDate"] = record.temporal_end.isoformat()
        result["dcterms:temporal"] = temporal

    # Spatial extent → dcterms:Location with a GeoSPARQL WKT geometry, the
    # GeoDCAT-AP-recommended carrier for the bounding geometry.
    spatial = _spatial_to_geodcat_ap(
        record, shown_extent(record, dataset.id, vrt_extents)
    )
    if spatial is not None:
        result["dcterms:spatial"] = spatial

    # Theme categories (ISO topic categories) → dcat:theme skos:Concept.
    if record.theme_category:
        result["dcat:theme"] = [
            {
                "@type": "skos:Concept",
                "skos:prefLabel": {"@value": theme, "@language": lang},
            }
            for theme in record.theme_category
        ]

    return {k: v for k, v in result.items() if v is not None}


def catalog_to_geodcat_ap(
    datasets: list[Dataset],
    base_url: str,
    *,
    app_base_url: str,
    lineage_by_record_id: Mapping[uuid.UUID, str | None] | None = None,
    has_raster_asset_by_id: Mapping[uuid.UUID, bool] | None = None,
    vrt_extents: Mapping[uuid.UUID, object | None] | None = None,
) -> dict:
    """Serialize a list of visible datasets to a GeoDCAT-AP Catalog JSON-LD dict.

    Every visible input dataset is emitted with the same deterministic
    title-based description fallback as the per-dataset serializer, so
    catalog validation can't hide published records by filtering first.

    Args:
        datasets: Dataset ORM objects with record relationships loaded.
        base_url: Absolute base URL.

    Returns:
        A GeoDCAT-AP Catalog dict with nested entries (no per-entry @context).
    """
    lineage = lineage_by_record_id or {}
    raster_assets = has_raster_asset_by_id or {}
    entries = [
        record_to_geodcat_ap(
            ds,
            base_url,
            app_base_url=app_base_url,
            include_context=False,
            lineage_summary=lineage.get(ds.record_id),
            has_raster_asset=raster_assets.get(ds.id, False),
            vrt_extents=vrt_extents,
        )
        for ds in datasets
    ]

    return {
        "@context": GEODCAT_AP_CONTEXT,
        "@type": "dcat:Catalog",
        "@id": f"{base_url}/datasets/geodcat-ap",
        "dcterms:title": {
            "@value": "GeoLens Dataset Catalog",
            "@language": "en",
        },
        "dcterms:description": {
            "@value": "Geospatial dataset catalog managed by GeoLens",
            "@language": "en",
        },
        "dcterms:issued": datetime.now(timezone.utc).isoformat(),
        "dcterms:language": {
            "@id": "http://publications.europa.eu/resource/authority/language/ENG"
        },
        "dcterms:publisher": {
            "@type": "foaf:Agent",
            "foaf:name": "GeoLens",
        },
        "dcat:dataset": entries,
    }


def geodcat_ap_fallback_fields(dataset: Dataset) -> tuple[str, ...]:
    """Return protocol-required fields supplied by deterministic fallbacks."""
    if not has_text(dataset.record.summary):
        return ("dcterms:description",)
    return ()


def _apply_responsible_parties(result: dict, contacts: list[RecordContact]) -> None:
    """Attach contacts to result keyed by their CI_RoleCode → DCAT-AP property.

    Multiple contacts with the same target property are collected into a list.
    Does not fabricate contact metadata: a contact with neither name nor
    organization is skipped entirely.
    """
    grouped: dict[str, list[dict]] = {}
    for contact in contacts:
        agent = _agent_from_contact(contact)
        if agent is None:
            continue
        prop = _ROLE_TO_PROPERTY.get(contact.role or "", "dcat:contactPoint")
        grouped.setdefault(prop, []).append(agent)

    for prop, agents in grouped.items():
        if prop == "dcat:contactPoint":
            result[prop] = [_to_vcard(a) for a in agents]
        else:
            result[prop] = agents if len(agents) > 1 else agents[0]


def _agent_from_contact(contact: RecordContact) -> dict | None:
    """Build a foaf:Agent dict, or None when there is nothing to serialize."""
    name = contact.name or contact.organization
    if name is None:
        return None
    agent: dict = {"@type": "foaf:Agent", "foaf:name": name}
    if contact.email is not None:
        agent["foaf:mbox"] = _mailto(contact.email)
    if contact.organization is not None and contact.organization != name:
        agent["foaf:member"] = contact.organization
    return agent


def _to_vcard(agent: dict) -> dict:
    """Render a foaf:Agent dict as a vcard:Kind for dcat:contactPoint."""
    vcard: dict = {"@type": "vcard:Kind", "vcard:fn": agent["foaf:name"]}
    if "foaf:mbox" in agent:
        vcard["vcard:hasEmail"] = agent["foaf:mbox"]
    if "foaf:member" in agent:
        vcard["vcard:organization-name"] = agent["foaf:member"]
    return vcard


def _distribution_to_geodcat_ap(
    dist: PublishedDistribution,
    *,
    record: Record,
    landing_iri: str,
) -> dict:
    """Serialize a published distribution to a dcat:Distribution dict."""
    # A URI template is not an IRI: point at the dataset and keep the template
    # readable in the description.
    is_template = is_uri_template(dist.url)
    url = landing_iri if is_template else iri_reference(dist.url)
    description = dist.description
    if is_template:
        note = f"Tile URL template: {dist.url}"
        description = f"{note} {description}" if description else note
    result: dict = {"@type": "dcat:Distribution", "dcat:accessURL": {"@id": url}}

    if dist.title is not None:
        result["dcterms:title"] = dist.title
    if description is not None:
        result["dcterms:description"] = description
    if dist.distribution_type == "download" and not is_template:
        result["dcat:downloadURL"] = {"@id": url}
    if dist.media_type is not None:
        result["dcat:mediaType"] = media_type_node(dist.media_type)
    if dist.format is not None:
        result["dcterms:format"] = dist.format
    if record.license is not None:
        result["dcterms:license"] = license_node(record.license)

    if dist.distribution_type in SERVICE_DISTRIBUTION_TYPES:
        result["dcat:accessService"] = {
            "@type": "dcat:DataService",
            "dcterms:title": dist.title or "GeoLens data service",
            "dcat:endpointURL": {"@id": url},
        }

    return {k: v for k, v in result.items() if v is not None}


def _spatial_to_geodcat_ap(record: Record, spatial_extent: object) -> dict | None:
    """Serialize the spatial extent as a dcterms:Location with GeoSPARQL WKT."""
    if spatial_extent is None:
        return None
    from app.core.geo import extent_to_span_bbox

    # The GeoSPARQL wktLiteral below is a planar ring, which cannot
    # express RFC 7946's west > east crossing bbox -- a ring built from one
    # silently becomes the complementary 340°. Take the monotonic span, so a
    # seam-crossing extent serializes over-broad (-180..180) but honest.
    # extent_to_span_bbox swallows parse failures and returns None (no spatial).
    bounds = extent_to_span_bbox(spatial_extent)
    if bounds is None:
        logger.debug(
            "GeoDCAT-AP spatial extent serialization failed",
            record_id=str(record.id),
        )
        return None
    min_x, min_y, max_x, max_y = bounds

    wkt = (
        f"POLYGON(({min_x} {min_y}, "
        f"{min_x} {max_y}, "
        f"{max_x} {max_y}, "
        f"{max_x} {min_y}, "
        f"{min_x} {min_y}))"
    )
    return {
        "@type": "dcterms:Location",
        "dcat:bbox": {
            "@type": "gsp:wktLiteral",
            "@value": f"<http://www.opengis.net/def/crs/OGC/1.3/CRS84> {wkt}",
        },
    }


def _crs_uri(dataset: Dataset) -> str | None:
    """Build an OGC EPSG CRS URI from the dataset SRID, if present."""
    srid = dataset.srid or dataset.original_srid
    if srid is None:
        return None
    return f"{_OGC_CRS_URI_BASE}{srid}"


def _mailto(value: str) -> str:
    if value.startswith("mailto:"):
        return value
    return f"mailto:{value}"
