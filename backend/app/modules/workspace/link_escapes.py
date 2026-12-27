"""Decode link destinations and preserve their original escapes when shortening them."""

import re
from html import escape, unescape

_ENTITY_RE = re.compile(r"&#?[A-Za-z0-9]+;")
_MARKDOWN_ESCAPE_RE = re.compile(rf"\\([!-/:-@\[-`{{-~])|{_ENTITY_RE.pattern}")


def markdown_address(address: str) -> str:
    # Backslash escapes and character references are interpreted in one pass.
    # An escaped ampersand cannot start a character reference.
    return _MARKDOWN_ESCAPE_RE.sub(lambda m: m[1] or unescape(m[0]), address)


def source_path(source: str, decoded: str, cut: str, markdown: bool) -> str:
    """Keep the spelling of a shortened URL, including escaped link delimiters."""
    pattern = _MARKDOWN_ESCAPE_RE if markdown else _ENTITY_RE

    def offset(index: int) -> int:
        for match in pattern.finditer(source):
            if match.start() >= index:
                break
            value = (markdown and match[1]) or unescape(match[0])
            index += len(match[0]) - len(value)
        return index

    # The redactor can remove both user info and the query or fragment.
    end = len(re.split("[?#]", decoded, maxsplit=1)[0])
    prefix, separator, host_path = cut.partition("://")
    if separator:
        scheme_end = offset(len(prefix) + len(separator))
        host = offset(end - len(host_path))
        candidate = source[:scheme_end] + source[host : offset(end)]
        decode = markdown_address if markdown else unescape
        if decode(candidate) == cut:
            return candidate
    escaped = escape(cut)
    if markdown:
        escaped = (
            escaped.replace("\\", "&#92;").replace("(", "&#40;").replace(")", "&#41;")
        )
    return escaped.replace(" ", "&#32;")
