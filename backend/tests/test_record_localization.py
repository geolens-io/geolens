import json
import uuid
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.modules.catalog.datasets.api.router_export import (
    _dcat_content_language,
    _record_language_headers,
)
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.records.localization import select_localized_record_text
from app.modules.catalog.search.records_protocol import (
    feature_collection_content_language,
    serialized_feature_language,
)
from app.modules.catalog.search.schemas import OGCFeatureCollectionResponse
from app.modules.catalog.search.service import dataset_to_ogc_record
from app.standards.dcat.service import catalog_to_dcat, record_to_dcat
from app.standards.dcat_us.service import record_to_dcat_us3
from app.standards.geodcat_ap.service import record_to_geodcat_ap
from app.standards.ogc.utils import parse_accept_languages
from app.standards.stac.router import _item_collection_response
from app.standards.stac.schemas import StacItemCollection
from app.standards.stac.serializer import ogc_record_to_stac_item

API_URL = "https://example.test/api"
APP_URL = "https://example.test"


def _request(header: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"accept-language", header.encode())],
        }
    )


def _record():
    return SimpleNamespace(
        language="en",
        title="Rivers",
        summary="River networks",
        translations=[
            SimpleNamespace(language="fr", title="Rivières", summary="Réseaux"),
            SimpleNamespace(language="pt-BR", title="Rios brasileiros", summary=None),
        ],
    )


def test_parse_accept_languages_honors_quality_and_zero_weight():
    request = _request("de;q=0, pt-BR;q=0.8, fr-CA;q=0.9, en;q=0.7")
    assert parse_accept_languages(request) == ["fr-CA", "pt-BR", "en"]


def test_localized_text_prefers_exact_then_base_language():
    exact = select_localized_record_text(_record(), ["pt-BR"])
    assert (exact.language, exact.title) == ("pt-BR", "Rios brasileiros")

    base = select_localized_record_text(_record(), ["fr-CA"])
    assert (base.language, base.title, base.summary) == (
        "fr",
        "Rivières",
        "Réseaux",
    )


def test_localized_text_falls_back_to_primary_and_reports_actual_language():
    selected = select_localized_record_text(_record(), ["ja"])
    assert (selected.language, selected.title, selected.summary) == (
        "en",
        "Rivers",
        "River networks",
    )


def test_localized_text_without_preferences_does_not_load_translations():
    class PrimaryOnlyRecord:
        language = "en"
        title = "Rivers"
        summary = "River networks"

        @property
        def translations(self):
            raise AssertionError("translations relationship should remain unloaded")

    selected = select_localized_record_text(PrimaryOnlyRecord())

    assert (selected.language, selected.title, selected.summary) == (
        "en",
        "Rivers",
        "River networks",
    )
    with pytest.raises(
        AssertionError, match="translations relationship should remain unloaded"
    ):
        select_localized_record_text(PrimaryOnlyRecord(), ["fr"])


def test_localized_text_uses_script_aware_progressive_lookup():
    record = SimpleNamespace(
        language="en",
        title="Chinese maps",
        summary=None,
        translations=[
            SimpleNamespace(language="zh-Hans", title="简体", summary=None),
            SimpleNamespace(language="zh-Hant", title="繁體", summary=None),
        ],
    )

    selected = select_localized_record_text(record, ["zh-Hant-TW"])

    assert (selected.language, selected.title) == ("zh-Hant", "繁體")


@pytest.mark.parametrize(
    ("stored", "canonical"), [("pt-br", "pt-BR"), ("zh-hant-tw", "zh-Hant-TW")]
)
def test_localized_text_reports_stored_languages_in_canonical_case(stored, canonical):
    record = _record()
    record.language = stored
    assert select_localized_record_text(record).language == canonical

    record = _record()
    record.translations = [
        SimpleNamespace(language=stored, title="Translated", summary=None)
    ]
    selected = select_localized_record_text(record, [canonical])
    assert (selected.language, selected.title) == (canonical, "Translated")


@pytest.mark.parametrize("primary", ["english", "fr--CA", "-fr"])
def test_localized_text_reads_a_non_tag_primary_language_as_english(primary):
    record = _record()
    record.language = primary
    assert select_localized_record_text(record).language == "en"


@pytest.mark.parametrize("stored", ["french", "fr--CA", "-fr"])
def test_localized_text_skips_a_translation_whose_language_is_no_tag(stored):
    record = _record()
    record.translations = [
        SimpleNamespace(language=stored, title="Rivières", summary=None)
    ]
    selected = select_localized_record_text(record, ["french", "fr-CA"])
    assert (selected.language, selected.title) == ("en", "Rivers")


@pytest.mark.parametrize("requested", ["fr--CA", "-fr"])
def test_localized_text_skips_a_request_that_is_no_tag(requested):
    selected = select_localized_record_text(_record(), [requested, "pt-BR"])
    assert (selected.language, selected.title) == ("pt-BR", "Rios brasileiros")


def _dataset(language: str) -> Dataset:
    record = Record(
        id=uuid.uuid4(),
        title="Rivers",
        summary="River networks",
        language=language,
        record_type="raster_dataset",
    )
    return Dataset(id=uuid.uuid4(), record=record)


@pytest.mark.parametrize(
    ("stored", "served"),
    [("english", "en"), ("fr--CA", "en"), ("-fr", "en"), ("pt-br", "pt-BR")],
)
def test_body_and_content_language_agree_on_the_stored_language(stored, served):
    dataset = _dataset(stored)

    record = dataset_to_ogc_record(dataset, API_URL)
    assert record["properties"]["language"] == served
    assert serialized_feature_language(record) == served
    page = OGCFeatureCollectionResponse(
        type="FeatureCollection", features=[record], numberMatched=1, numberReturned=1
    )
    assert feature_collection_content_language(page) == served

    item = ogc_record_to_stac_item(record, stac_api_url=f"{API_URL}/stac")
    response = _item_collection_response(
        StacItemCollection(
            features=[item],
            links=[],
            numberMatched=1,
            numberReturned=1,
            context={"limit": 1, "returned": 1, "matched": 1},
        )
    )
    (feature,) = json.loads(response.body)["features"]
    assert feature["properties"]["language"] == {"code": served}
    assert response.headers["Content-Language"] == served

    dcat = record_to_dcat(dataset, API_URL, app_base_url=APP_URL)
    assert dcat["dcterms:title"]["@language"] == served
    assert _dcat_content_language(dcat) == served

    geodcat = record_to_geodcat_ap(dataset, API_URL, app_base_url=APP_URL)
    assert geodcat["dcterms:title"]["@language"] == served
    assert _record_language_headers(geodcat) == {"Content-Language": served}


@pytest.mark.parametrize("stored", ["english", "fr--CA", "-fr"])
def test_dcat_catalog_is_english_when_a_stored_language_is_no_tag(stored):
    catalog = catalog_to_dcat([_dataset(stored)], API_URL, app_base_url=APP_URL)
    assert _dcat_content_language(catalog) == "en"


@pytest.mark.parametrize(
    ("stored", "body", "header"),
    [
        ("english", None, "en"),
        ("fr--CA", "fr", "fr"),
        ("-fr", None, "en"),
        ("deu", None, "en"),
    ],
)
def test_dcat_us_header_is_english_when_the_body_names_no_language(
    stored, body, header
):
    document = record_to_dcat_us3(_dataset(stored), API_URL, app_base_url=APP_URL)
    assert document.get("language") == body
    assert _record_language_headers(document) == {"Content-Language": header}


def test_parse_accept_languages_rejects_invalid_quality_and_tags():
    request = _request("fr;q=1.1, de;q=NaN, es;q=Infinity, not_a_tag, zh-Hant;q=0.8")
    assert parse_accept_languages(request) == ["zh-Hant"]
