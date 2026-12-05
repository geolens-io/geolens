"""DCAT feed values with a resource range are IRIs or typed nodes, and URLs are valid IRIs."""

from __future__ import annotations

import pytest

from app.standards.dcat.service import _distribution_to_dcat
from app.standards.distributions import PublishedDistribution
from app.standards.geodcat_ap.service import _distribution_to_geodcat_ap
from app.standards.text import (
    frequency_node,
    iri_reference,
    mailto,
    media_type_node,
)

_EU = "http://publications.europa.eu/resource/authority/frequency/"


@pytest.mark.parametrize(
    ("stored", "code"),
    [
        ("daily", "DAILY"),
        ("annually", "ANNUAL"),
        ("asNeeded", "AS_NEEDED"),
        ("notPlanned", "NOT_PLANNED"),
        ("continual", "CONT"),
        ("irregular", "IRREG"),
    ],
)
def test_frequency_maps_to_eu_iri(stored, code):
    assert frequency_node(stored) == {"@id": f"{_EU}{code}"}


def test_unmapped_frequency_is_labelled_node():
    assert frequency_node("every full moon") == {
        "@type": "dcterms:Frequency",
        "rdfs:label": "every full moon",
    }


def test_media_type_iri_and_label_fallback():
    assert media_type_node("application/geo+json")["@id"].endswith("/geo+json")
    assert media_type_node("Image/png")["@id"].endswith("/media-types/image/png")
    assert media_type_node("application/vnd.pmtiles")["@id"].endswith(
        "/media-types/application/vnd.pmtiles"
    )
    for text in (
        "image/tiff; application=geotiff",
        "application/x-vrt+xml",
        "application/vnd.laszip+copc",
        "application/vnd.flatgeobuf",
        "application/x.custom",
        "application/EDI-X12",
        "Image/PNG",
    ):
        assert media_type_node(f" {text} ") == {
            "@type": "dcterms:MediaType",
            "rdfs:label": text,
        }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('https://x.test/a b|c^d"e%20f', "https://x.test/a%20b%7Cc%5Ed%22e%20f"),
        ("https://x.test/a%zz", "https://x.test/a%25zz"),
        ("https://x.test/a%", "https://x.test/a%25"),
        ("https://x.test/a%2", "https://x.test/a%252"),
        ("https://x.test/d[1].csv?q=[1]", "https://x.test/d%5B1%5D.csv?q=%5B1%5D"),
        ("http://[::1]:8000/p", "http://[::1]:8000/p"),
        ("https://x.test/a#b#c", "https://x.test/a#b%23c"),
        ("https://x.test/a\ue000?q=\ue000", "https://x.test/a%EE%80%80?q=\ue000"),
        ("https://x.test/a\ufffe\U000f0001", "https://x.test/a%EF%BF%BE%F3%B0%80%81"),
        ("https://x.test/a\ufffd\uffff", "https://x.test/a%EF%BF%BD%EF%BF%BF"),
        ("https://x.test/caf\u00e9", "https://x.test/caf\u00e9"),
    ],
)
def test_iri_reference(raw, expected):
    assert iri_reference(raw) == expected


def test_media_type_subtype_with_hash_stays_in_the_path():
    assert media_type_node("application/a#b$c") == {
        "@id": "https://www.iana.org/assignments/media-types/application/a%23b%24c"
    }


@pytest.mark.parametrize(
    ("email", "iri"),
    [
        ("jane@example.com", "mailto:jane@example.com"),
        ("mailto:jane@example.com", "mailto:jane@example.com"),
        ("MAILTO:jane@example.com", "mailto:jane@example.com"),
        ("a/b@example.com", "mailto:a%2Fb@example.com"),
        ("a#b@example.com", "mailto:a%23b@example.com"),
        ("a?b%c@example.com", "mailto:a%3Fb%25c@example.com"),
    ],
)
def test_mailto_encodes_the_address(email, iri):
    assert iri_reference(mailto(email)) == iri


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
