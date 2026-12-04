"""license_node: a bare http(s) URL is an IRI node, anything else a LicenseDocument."""

import pytest

from app.standards.text import license_node


@pytest.mark.parametrize(
    "value",
    ["https://example.org/l", "HTTPS://Example.org/l", "http://example.org/l"],
)
def test_a_bare_http_url_is_an_iri_node(value):
    assert license_node(value) == {"@id": value}


def test_surrounding_whitespace_is_stripped():
    assert license_node("  https://example.org/l \n") == {
        "@id": "https://example.org/l"
    }


@pytest.mark.parametrize(
    "value",
    [
        "urn:license:x",
        " CC-BY-4.0",
        "https://example.org/a license",
        "MIT",
        "https://example.org/licenses/{version}",
        'https://example.org/l"x',
        "https://example.org/a|b",
        "https://example.org/a\x01b",
        "https://example.org/a\x7fb",
        "https://example.org/a\x85b",
    ],
)
def test_anything_else_is_a_labelled_license_document(value):
    assert license_node(value) == {
        "@type": "dcterms:LicenseDocument",
        "rdfs:label": value.strip(),
    }


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x.test/tiles/{z}/{x}/{y}.png", True),
        ("https://x.test/tiles/}", True),
        ("https://x.test/tiles/{z", True),
        ("https://x.test/tiles/1/2/3.png", False),
    ],
)
def test_is_uri_template(url, expected):
    from app.standards.distributions import is_uri_template

    assert is_uri_template(url) is expected
