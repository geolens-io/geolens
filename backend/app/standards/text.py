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


_HEX = frozenset("0123456789abcdefABCDEF")


def _is_private_use(code: int) -> bool:
    return 0xE000 <= code <= 0xF8FF or code >= 0xF0000


def _is_noncharacter(code: int) -> bool:
    return (
        0xFDD0 <= code <= 0xFDEF
        or 0xFFF0 <= code <= 0xFFFF
        or (code & 0xFFFE) == 0xFFFE
    )


def iri_reference(url: str) -> str:
    """Percent-encode what an IRI can't hold, keeping valid ``%XX`` escapes.

    A ``%`` without two hex digits, ``[`` and ``]`` outside the authority, a
    second ``#``, private-use characters outside the query and noncharacters
    are encoded along with the characters ``_iri_safe`` rejects.
    """
    start = url.find("://")
    auth_start = auth_end = -1
    if start != -1:
        auth_start = start + 3
        auth_end = next(
            (i for i in range(auth_start, len(url)) if url[i] in "/?#"), len(url)
        )
    out: list[str] = []
    in_query = False
    seen_fragment = False
    for i, c in enumerate(url):
        code = ord(c)
        keep = _iri_safe(c) and not _is_noncharacter(code)
        if c == "%":
            keep = len(url[i + 1 : i + 3]) == 2 and all(
                h in _HEX for h in url[i + 1 : i + 3]
            )
        elif c in "[]":
            keep = auth_start <= i < auth_end
        elif c == "#":
            keep = not seen_fragment
            seen_fragment = True
        elif c == "?" and not seen_fragment and i >= max(auth_end, 0):
            in_query = True
        elif _is_private_use(code):
            keep = keep and in_query and not seen_fragment
        out.append(c if keep else quote(c, safe=""))
    return "".join(out)


def mailto(value: str) -> str:
    """A ``mailto:`` IRI; ``#``, ``?``, ``%`` and similar in the address are encoded."""
    address = value[7:] if value[:7].lower() == "mailto:" else value
    return "mailto:" + quote(address, safe="@!$&'*+-=_~")


_EU_FREQUENCY_BASE = "http://publications.europa.eu/resource/authority/frequency/"

# ISO 19115 MD_MaintenanceFrequencyCode words, as stored, to EU frequency codes.
_EU_FREQUENCY = {
    "continual": "CONT",
    "daily": "DAILY",
    "weekly": "WEEKLY",
    "monthly": "MONTHLY",
    "quarterly": "QUARTERLY",
    "biannually": "ANNUAL_2",
    "annually": "ANNUAL",
    "asNeeded": "AS_NEEDED",
    "irregular": "IRREG",
    "notPlanned": "NOT_PLANNED",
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


_UNREGISTERED_SUBTYPES = frozenset({"vnd.laszip+copc", "vnd.flatgeobuf", "vnd.pmtiles"})


def _unregistered_media_type(text: str) -> bool:
    """``x-`` subtypes, the ``x.`` tree and the vendor types GeoLens emits that IANA doesn't register."""
    subtype = text.split("/", 1)[1]
    return subtype.startswith(("x-", "x.")) or subtype in _UNREGISTERED_SUBTYPES


def media_type_node(value: str) -> dict[str, str]:
    """``dcat:mediaType`` value: an IANA media type IRI, else a labelled node.

    Text with parameters, an unregistered type or anything else that isn't a
    registered bare ``type/subtype`` has no IANA registry page, so it is kept
    as a label.
    """
    text = value.strip()
    if (
        _MEDIA_TYPE.match(text)
        and text.split("/", 1)[1] == text.split("/", 1)[1].lower()
        and not _unregistered_media_type(text)
    ):
        kind, subtype = text.split("/", 1)
        return {
            "@id": "https://www.iana.org/assignments/media-types/"
            f"{quote(kind.lower(), safe='+')}/{quote(subtype, safe='+')}"
        }
    return {"@type": "dcterms:MediaType", "rdfs:label": text}
