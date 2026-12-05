"""Text helpers shared by the DCAT-family serializers."""

from __future__ import annotations

import re
from urllib.parse import quote


def has_text(value: str | None) -> bool:
    return bool(value and value.strip())


def required_description(title: str, summary: str | None) -> str:
    """Return a non-empty, truthful description for catalog harvesting."""
    if has_text(summary):
        return summary.strip()
    return title.strip() or "Untitled dataset"


# Characters RFC 3987 doesn't allow anywhere in an IRI, besides controls.
_NOT_IN_IRI = frozenset('<>"{}|\\^`')


def _iri_safe(c: str) -> bool:
    code = ord(c)
    return not (c.isspace() or code <= 0x20 or 0x7F <= code <= 0x9F or c in _NOT_IN_IRI)


def license_node(value: str) -> dict[str, str]:
    """A license as a JSON-LD node: a bare ``http(s)`` URL is an IRI reference.

    Anything else, such as a license name or a URL with a character an IRI
    can't hold, is a ``dcterms:LicenseDocument`` labelled with the text, since
    ``dcterms:license`` has a resource range and a name under ``@id`` would
    become a relative IRI.
    """
    text = value.strip()
    if text.lower().startswith(("http://", "https://")) and all(
        _iri_safe(c) for c in text
    ):
        return {"@id": text}
    return {"@type": "dcterms:LicenseDocument", "rdfs:label": text}


def iri_reference(url: str) -> str:
    """Percent-encode what an IRI can't hold, keeping existing ``%XX`` escapes."""
    return "".join(c if _iri_safe(c) else quote(c, safe="") for c in url)


_EU_FREQUENCY_BASE = "http://publications.europa.eu/resource/authority/frequency/"

# ISO 19115 MD_MaintenanceFrequencyCode words, as stored, to EU frequency codes.
_EU_FREQUENCY = {
    "continual": "UPDATE_CONT",
    "daily": "DAILY",
    "weekly": "WEEKLY",
    "monthly": "MONTHLY",
    "quarterly": "QUARTERLY",
    "biannually": "ANNUAL_2",
    "annually": "ANNUAL",
    "asNeeded": "IRREG",
    "irregular": "IRREG",
    "notPlanned": "NEVER",
    "unknown": "UNKNOWN",
}


def frequency_node(value: str) -> dict[str, str]:
    """``dcterms:accrualPeriodicity`` value: an EU frequency IRI, else a labelled node."""
    code = _EU_FREQUENCY.get(value)
    if code is not None:
        return {"@id": f"{_EU_FREQUENCY_BASE}{code}"}
    return {"@type": "dcterms:Frequency", "rdfs:label": value}


_MEDIA_TYPE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$"
)


def media_type_node(value: str) -> dict[str, str]:
    """``dcat:mediaType`` value: an IANA media type IRI, else a labelled node.

    Text with parameters or anything else that isn't a bare ``type/subtype``
    has no IANA registry page, so it is kept as a label.
    """
    text = value.strip()
    if _MEDIA_TYPE.match(text):
        return {
            "@id": "https://www.iana.org/assignments/media-types/"
            + iri_reference(text.lower())
        }
    return {"@type": "dcterms:MediaType", "rdfs:label": value}
