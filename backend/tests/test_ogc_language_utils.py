from app.standards.ogc.utils import (
    content_language_for_record_languages,
    link_header_value,
    standards_api_path,
)


def test_content_language_for_record_languages_uses_homogeneous_language():
    assert content_language_for_record_languages(["es", "ES"]) == "es"
    assert content_language_for_record_languages(["fr-CA", "fr_ca"]) == "fr-CA"


def test_content_language_for_record_languages_omits_mixed_languages():
    assert content_language_for_record_languages(["es", "fr"]) is None


def test_content_language_for_record_languages_falls_back_for_empty_pages():
    assert content_language_for_record_languages([]) == "en"
    assert content_language_for_record_languages([None, ""]) == "en"


def test_content_language_for_record_languages_canonicalizes_stored_case():
    assert content_language_for_record_languages(["zh-hant-tw"]) == "zh-Hant-TW"


def test_content_language_for_record_languages_ignores_non_tags():
    assert content_language_for_record_languages(["english"]) == "en"
    assert content_language_for_record_languages(["english", "fr"]) == "fr"


def test_link_header_value_serializes_navigation_links():
    value = link_header_value(
        [
            {
                "href": "https://api.example/collections?offset=1",
                "rel": "next",
                "type": "application/json",
            }
        ]
    )
    assert value == (
        '<https://api.example/collections?offset=1>; rel="next"; '
        'type="application/json"'
    )


def test_standards_api_path_recognizes_nested_dcat_routes():
    assert standards_api_path("/datasets/dcat/") == "/datasets/dcat/"
    assert (
        standards_api_path("/datasets/abc/dcat-us/3.0/") == "/datasets/abc/dcat-us/3.0/"
    )
    assert (
        standards_api_path("/api/datasets/abc/geodcat-ap/", root_path="/api")
        == "/datasets/abc/geodcat-ap/"
    )
    assert standards_api_path("/datasets/abc") is None
