"""Text helpers shared by the DCAT-family serializers."""

from __future__ import annotations


def has_text(value: str | None) -> bool:
    return bool(value and value.strip())


def required_description(title: str, summary: str | None) -> str:
    """Return a non-empty, truthful description for catalog harvesting."""
    if has_text(summary):
        return summary.strip()
    return title.strip() or "Untitled dataset"


def license_node(value: str) -> str | dict[str, str]:
    """A license URL as a JSON-LD node reference, anything else as the literal.

    ``dcterms:license`` has a resource range, but a free-text license name such
    as ``MIT`` would become a relative IRI under ``@id``.
    """
    if value.lower().startswith(("http://", "https://")):
        return {"@id": value}
    return value
