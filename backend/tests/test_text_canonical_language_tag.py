"""canonical_language_tag serves both submitted and stored language values."""

import pytest
from pydantic import ValidationError

from app.core.text import canonical_language_tag
from app.modules.catalog.datasets.domain.schemas import DatasetMeta


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize(
    ("value", "canonical"),
    [
        (None, None),
        ("en", "en"),
        ("ES", "es"),
        ("DEU", "deu"),
        ("pt_br", "pt-BR"),
        ("  fr-ca  ", "fr-CA"),
        ("en\n", "en"),
        ("zh-hANT-tw", "zh-Hant-TW"),
        ("es-419", "es-419"),
        ("de-ch-1901", "de-CH-1901"),
        ("SL-ROZAJ", "sl-rozaj"),
        ("en-A1-1A2B", "en-a1-1a2b"),
    ],
)
def test_both_modes_return_the_canonical_form(value, canonical, strict):
    assert canonical_language_tag(value, strict=strict) == canonical


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "english",
        "not_a_valid_tag",
        "en-a",
        "en-abcdefghi",
        "en--US",
        "-en",
        "en-",
        "en\nfr",
        "en-ñu",
    ],
)
def test_a_value_that_is_no_tag_raises_only_when_strict(value):
    assert canonical_language_tag(value, strict=False) is None
    with pytest.raises(ValueError) as excinfo:
        canonical_language_tag(value, strict=True)
    assert (
        str(excinfo.value) == "language must be a BCP 47 tag such as en, fr, or pt-BR"
    )


def test_dataset_metadata_refuses_a_language_that_is_no_tag():
    with pytest.raises(ValidationError, match="language must be a BCP 47 tag"):
        DatasetMeta(language="english")
