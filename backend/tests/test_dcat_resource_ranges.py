"""DCAT feed values with a resource range are IRIs or typed nodes, and URLs are valid IRIs."""

from __future__ import annotations

import pytest

from app.standards.dcat.service import _distribution_to_dcat
from app.standards.distributions import PublishedDistribution
from app.standards.geodcat_ap.service import _distribution_to_geodcat_ap
from app.standards.text import frequency_node, iri_reference, media_type_node

_EU = "http://publications.europa.eu/resource/authority/frequency/"


@pytest.mark.parametrize(
    ("stored", "code"),
    [("daily", "DAILY"), ("annually", "ANNUAL"), ("asNeeded", "IRREG")],
)
def test_frequency_maps_to_eu_iri(stored, code):
    assert frequency_node(stored) == {"@id": f"{_EU}{code}"}


def test_unmapped_frequency_is_labelled_node():
    assert frequency_node("every full moon") == {
        "@type": "dcterms:Frequency",
        "rdfs:label": "every full moon",
    }


def test_media_type_iri_and_label_fallback():
    assert media_type_node("image/png") == {
        "@id": "https://www.iana.org/assignments/media-types/image/png"
    }
    parameterised = "image/tiff; application=geotiff"
    assert media_type_node(parameterised) == {
        "@type": "dcterms:MediaType",
        "rdfs:label": parameterised,
    }


def test_iri_reference_encodes_once():
    assert iri_reference('https://x.test/a b|c^d"e%20f') == (
        "https://x.test/a%20b%7Cc%5Ed%22e%20f"
    )


def _dist(url: str) -> PublishedDistribution:
    return PublishedDistribution(
        title=None,
        description=None,
        url=url,
        distribution_type="download",
        media_type="text/csv",
        format="CSV",
    )


def test_serializers_write_valid_iris():
    url = "https://x.test/files/my data|1.csv"
    encoded = "https://x.test/files/my%20data%7C1.csv"
    plain = _distribution_to_dcat(_dist(url), "https://x.test/d")
    assert plain["dcat:accessURL"] == {"@id": encoded}
    assert plain["dcat:mediaType"]["@id"].endswith("/text/csv")

    class _Rec:
        license = None

    geo = _distribution_to_geodcat_ap(
        _dist(url), record=_Rec(), landing_iri="https://x.test/d"
    )
    assert geo["dcat:accessURL"] == {"@id": encoded}
    assert geo["dcat:downloadURL"] == {"@id": encoded}
