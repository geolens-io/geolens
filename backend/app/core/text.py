"""Shared text-processing and query-string utilities.

This module deliberately has no product-domain dependencies, so helpers used by
catalog, administration, audit, and sharing code have one stable home.
"""

import re
import unicodedata

__all__ = [
    "canonical_language_tag",
    "escape_ilike",
    "normalize_nfc",
    "reject_html_markup",
]

_LANGUAGE_TAG_RE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")


def canonical_language_tag(value: str | None, *, strict: bool) -> str | None:
    """Return a compact BCP 47 language tag in canonical case (``pt_br`` -> ``pt-BR``).

    ``None`` stays ``None``. For any other value that is no language tag,
    ``strict`` raises ``ValueError``, for a value a caller submits; otherwise
    the result is ``None``, for a stored or requested value the caller can skip
    or replace with a default.
    """
    if value is None:
        return None
    tag = value.strip().replace("_", "-")
    if not _LANGUAGE_TAG_RE.fullmatch(tag):
        if strict:
            raise ValueError("language must be a BCP 47 tag such as en, fr, or pt-BR")
        return None
    primary, *subtags = tag.split("-")
    canonical = [primary.lower()]
    for part in subtags:
        if len(part) == 4 and part.isalpha():
            canonical.append(part.title())
        elif (len(part) == 2 and part.isalpha()) or (len(part) == 3 and part.isdigit()):
            canonical.append(part.upper())
        else:
            canonical.append(part.lower())
    return "-".join(canonical)


def escape_ilike(value: str) -> str:
    """Escape a value for a SQL ``LIKE``/``ILIKE`` pattern.

    Backslash must be escaped before ``%`` and ``_``.  Callers still need to
    pass ``escape="\\"`` to SQLAlchemy and add their own wildcard anchors::

        pattern = f"%{escape_ilike(search)}%"
        column.ilike(pattern, escape="\\")
    """
    return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def normalize_nfc(v: str | None) -> str | None:
    """Normalize a string to Unicode NFC form; a non-string passes through.

    A before-validator sees the raw payload, so a number or list must reach the
    field's own string validation (a 422) rather than raise here.

    Use as a Pydantic ``field_validator`` on user-facing text fields to
    prevent invisible duplicates caused by different byte representations
    of the same visual characters (e.g. ``e`` + combining accent vs.
    precomposed ``é``).
    """
    if not isinstance(v, str):
        return v
    return unicodedata.normalize("NFC", v)


def reject_html_markup(v: str | None) -> str | None:
    """Reject angle brackets in free text that lands in an HTML render context.

    Dataset ``attribution`` reaches MapLibre's attribution
    control, which assigns it to ``innerHTML``. MapLibre's own sanitizer only
    strips ``<script>``/``on*``/``javascript:``/``data:``, so ``<img src>``,
    ``<iframe src>`` and inline ``style`` survive it — letting an editor-
    supplied credit line beacon a viewer's IP or overlay any public map
    showing that dataset.

    A credit line is prose, so this rejects the two characters that open a tag
    rather than allowlisting elements — real org names (ampersands,
    apostrophes, accents) are untouched. Use as a Pydantic ``field_validator``
    on write paths; render boundaries also escape, so a bypassing value stays
    inert.
    """
    if v is not None and ("<" in v or ">" in v):
        raise ValueError(
            "must not contain '<' or '>' — this text is displayed as a credit "
            "line, not as markup"
        )
    return v
