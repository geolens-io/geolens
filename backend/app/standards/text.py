"""Text helpers shared by the DCAT-family serializers."""

from __future__ import annotations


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
