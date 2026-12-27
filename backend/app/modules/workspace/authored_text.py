"""Cuts the addresses that hold a credential out of a text someone wrote.

A story, popup or bookmark text leaves the server as its author wrote it, except
for such an address. Whether an address holds a credential is the decision of
``app.core.url_redaction``. This module finds where one starts and ends.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from html import escape, unescape
from ipaddress import IPv6Address
from urllib.parse import uses_netloc

from app.core.url_redaction import (
    UNPARSABLE_URL,
    credential_free_url,
    query_has_credentials,
    redact_url_credentials,
)
from app.modules.workspace import link_credits as credits
from app.modules.workspace import link_escapes as escapes

# Where an address starts in a text: any scheme with a slash, which a space or line
# break may split, or a scheme without one whose address has a query.
_QUESTION_RE = re.compile(r"\?|&(?:quest;|#(?:0*63|[xX]0*3[fF]);?)")
_COLON = r"(?::|\\:|&colon;|&#(?:0*58|[xX]0*3[aA]);?)"
_SLASH = r"(?:/|\\/|&sol;|&#(?:0*47|[xX]0*2[fF]);?)"
_SCHEME = rf"{escapes.SCHEME_NAME}\s{{0,4}}{_COLON}"
_SLASHES = rf"(?:\s{{0,4}}{_SLASH}){{1,2}}"
_WITH_HOST_RE = re.compile(rf"{_SCHEME}(?:\s{{0,4}}{_SLASH}){{2}}")
_ADDRESS_RE = re.compile(
    rf"{_SCHEME}(?:{_SLASHES}|(?=(?:(?!://)[^\s\"'<>?]){{0,2048}}\?))"
)
# The same after another address, where "user:password@host?..." may be its rest.
_NEXT_ADDRESS_RE = re.compile(rf"{_SCHEME}(?:{_SLASHES}|(?=[^\s\"'<>?@]{{0,2048}}\?))")
_AUTHORITY_START_RE = re.compile(r":\s*/\s*/\s*")
_QUERY_AFTER_PATH_RE = re.compile(r"[^\s?]*\s*\?")
_DRIVER_PREFIX_RE = re.compile(r"[A-Za-z]{1,16}:$")
_WORD_RE = re.compile(r"\S+")
_NEXT_WORD_RE = re.compile(r"(\s+)(\S+)")
_WRAP_RE = re.compile(r"[\t\r\n\x85\u2028\u2029]")
_LINE_BREAK_RE = re.compile(r"\r\n|[\r\n\x85\u2028\u2029]")
_HTML_TAG_RE = re.compile(rf"</?{credits.TAG_NAME}(?:/?>|[\s/])")
# A literal < in a filter stays in the attribute. Only > ends the opening tag.
_UNQUOTED_RE = re.compile(r"""(?:='[^'>]*'|="[^">]*"|[^>\s])+""")
# A bare word may continue a split token. Only trust attributes that
# HTML uses without a value, including a download with no suggested name.
_ATTRIBUTE_RE = re.compile(
    r"[\w:-]+\s*=|(?:allowfullscreen|async|autofocus|autoplay|checked|controls|"
    r"default|defer|disabled|download|formnovalidate|hidden|inert|ismap|itemscope|"
    r"loop|multiple|muted|nomodule|novalidate|open|playsinline|readonly|required|"
    r"reversed|selected)(?=[\s>]|/>)",
    re.IGNORECASE,
)
_EQUALS_RE = re.compile(r"=|&equals;|&#(?:0*61|[xX]0*3[dD]);?")
_WRAPPED_PARAMETER_RE = re.compile(
    r"\s+&(?:amp;|AMP;|#(?:0*38|[xX]0*26);?)?"
    rf"(?:\s*(?:[\w%.-]|&#[A-Za-z0-9]+;))+\s*(?:{_EQUALS_RE.pattern})"
)
_CONTEXT_RE = re.compile(
    rf"(?P<tag>{_HTML_TAG_RE.pattern}|>)|"
    r"""(?<!\S)(?P<name>[\w:-]+)\s*=\s*(?P<quote>["'])(?P<value>.*?)(?P=quote)|"""
    rf"{_ADDRESS_RE.pattern}",
    re.DOTALL,
)
_URL_ATTRIBUTES = {
    "href",
    "xlink:href",
    "src",
    "poster",
    "action",
    "formaction",
    "cite",
    "data",
}
_ANGLE_DESTINATION_RE = re.compile(r"(?:[^<>\\]|\\.)*(?=>)")
_MARKDOWN_LABEL = r"!?\[[^\[\]\r\n]*\]\("
_MARKDOWN_TARGET_RE = re.compile(
    rf"(?:\|?[*_~`]*{_MARKDOWN_LABEL}|\]\()\s*"
    rf"(?:<{_ADDRESS_RE.pattern}{_ANGLE_DESTINATION_RE.pattern}>|{_ADDRESS_RE.pattern})"
)
_MARKDOWN_LINK_RE = re.compile(rf"(?<=\s)(?P<emphasis>[*_~`]*){_MARKDOWN_LABEL}")
# A mailto target can end before its emphasis does. An @ after the
# markup could still complete the preceding address's user info.
_MARKDOWN_MAILTO_RE = re.compile(
    r"(?i:mailto:)[^@)\r\n]+@[^)\r\n]+\)[*_~`]*(?=[^*_~`@\w])"
)
_MARKDOWN_LINK_END_RE = re.compile(
    rf"[^)\r\n]*\)(?:[*_~`]+(?![*_~`@])|\s*{_MARKDOWN_LABEL})"
)
_EMPHASIS = r"(?P<emphasis>\*\*|__|\*|_|~~|`)(?=\S)"
_EMPHASIS_RE = re.compile(_EMPHASIS)
_LINE_END_RE = re.compile(r"[\r\n]")
_MARKUP_RE = re.compile(
    rf"{_MARKDOWN_LABEL}|"
    r"\{[A-Za-z_][A-Za-z0-9_]*\}|(?:#{1,6}|[-*+>©])(?=\s)|"
    rf"{_EMPHASIS}[^\r\n]+?(?P=emphasis)(?!\w)"
)
_FOLLOWING_LINK_RE = re.compile(rf"{_MARKDOWN_LABEL}|{_WITH_HOST_RE.pattern}")
_TAIL_STOP_RE = re.compile(rf"(?P<link>{_FOLLOWING_LINK_RE.pattern})|[\s<>]")
_WRAPPED_AT_RE = re.compile(rf"{_WRAP_RE.pattern}+@")
_MARKDOWN_ANNOTATION_RE = re.compile(r"[*_~`]*[|(（\[【{][^?&@]*")
_MARKDOWN_TITLE_RE = re.compile(
    r"""\s+(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\((?:[^()\\]|\\.)*\))\s*\)"""
)
_CLOSERS = {"(": ")", "[": "]", "<": ">", '"': '"', "'": "'", "`": "`"}
_TAIL = ".,;:!?\"'()[]{}<>*|»”’“…"
# A tail with one of these ends the address, so no credential goes on after it.
_ENDS_ADDRESS = frozenset(")]}>\"',;!?*|»”")
# A host that is complete by itself, and an email address or @name after it.
_LABEL = r"[^\W_]+(?:-+[^\W_]+)*"
_HOST_RE = re.compile(
    rf"(?:(?:{_LABEL}\.)+"
    r"[^\W\d_]{2,24}|localhost"
    r"|\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?",
    re.IGNORECASE,
)
_CONTACT_LINE_RE = re.compile(rf"\b{credits.CONTACT_LABEL}[:：]?\s+\S*@")
_CONTACT_PREFIX = rf"[{re.escape(credits.CONTACT_OPENERS)}]*"
_MENTION_RE = re.compile(
    rf"{_CONTACT_PREFIX}(?:{credits.CONTACT_LABEL}[:：]{_CONTACT_PREFIX})?"
    r"[\w.+%-]*@[\w.-]*\w[)\]>\"'.,;:!?*。，、；：！？）】》”’]*"
)
_CREDIT_PUNCTUATION = ".,;!?，；、|–—"
_CONTACT_RE = re.compile(rf"{_MENTION_RE.pattern}|{credits.LABELLED_EMAIL}")
_PROSE_SPACE_RE = re.compile(r"[^\S\t\r\n\x85\u2028\u2029]")
_PLAIN_PART_RE = re.compile(r"[a-z]*|[A-Z]+|(?:[A-Z][a-z]+)+")
_NAME_RE = re.compile(r"(?:[A-Z][a-z]{2,}){1,3}(?:[A-Z]{2,3})?")
_PLAIN_NUMBER_RE = re.compile(r"[A-Z]+:\d+|\d{1,4}(?:[.,:/-]\d{1,4}){0,2}%?")
_KEY_RUN_RE = re.compile(r"[A-Za-z0-9]{8}[A-Za-z\d]*")
# How many words of a broken credential may look like a person's before one like that.
_MAX_BETWEEN = 2
# Further from its scheme than this, a word isn't taken for part of an address.
_MAX_SPREAD = 300
# Words like "& password" in prose that one address is read past.
_MAX_FALSE_STARTS = 20


def _joined(address: str) -> str:
    """The address without its line breaks, and without spaces around its scheme."""
    joined = _WRAP_RE.sub("", address)
    return re.sub(
        r"^([A-Za-z0-9+.-]+)\s*:\s*(/?)\s*(/?)\s*", r"\1:\2\3", joined, count=1
    )


def _holds_credential(address: str) -> bool:
    # Avoid scanning every possible nested scheme in a long path. Non-ASCII
    # delimiters may become visible only after the redactor normalises them.
    if address.isascii() and not any(mark in address for mark in "@?&"):
        return False
    joined = _joined(address)
    if joined[:1].isdigit():
        # A line break took the start of the scheme, as in "s\\n3://".
        joined = f"s{joined}"
    # Without its spaces too, for a parameter name that one splits.
    return any(
        redact_url_credentials(form) != form
        for form in {joined, "".join(joined.split())}
    )


def _is_ipv6_host(authority: str) -> bool:
    match = re.fullmatch(r"\[([0-9a-fA-F:.]+)\](?::\d{1,5})?", authority)
    if not match:
        return False
    try:
        IPv6Address(match[1])
    except ValueError:
        return False
    return True


def _password_past_authority(address: str) -> bool:
    """Whether an unencoded ``/``, ``?`` or ``#`` cut a password short."""
    if "://" not in address or "@" not in address:
        return False
    # A numeric password can look like a port. Allow common uses of @ in
    # path segments, high-resolution tile names and query values.
    before, _, after = address.partition("://")[2].partition("@")
    authority = re.split(r"[/?#]", before, maxsplit=1)[0]
    if (_HOST_RE.fullmatch(authority) or _is_ipv6_host(authority)) and (
        re.search(r"/$|[?&][^/?&=#]+=[^/?&#]*$", before)
        or re.match(r"[1-9]x(?:\.(?:png|jpe?g|webp|avif|gif))?(?:[?#]|$)", after, re.I)
    ):
        return False
    return credential_free_url(_joined(address)) == UNPARSABLE_URL


def _trimmed(text: str, start: int, end: int) -> int:
    trimmed = start + len(text[start:end].rstrip(_TAIL))
    # The braces of a template value belong to the URL, unlike punctuation.
    if text.startswith("}}", trimmed, end) and text.rfind(
        "{{", start, trimmed
    ) > text.rfind("}}", start, trimmed):
        return trimmed + 2
    return trimmed


def _complete_host(host: str, *, single_label: bool = True) -> bool:
    return bool(
        _HOST_RE.fullmatch(host)
        or _is_ipv6_host(host)
        or (single_label and re.fullmatch(rf"{_LABEL}(?::\d{{1,5}})?", host))
    )


def _link_tail(text: str, start: int, limit: int) -> tuple[int, bool]:
    """Stop at the next link without scanning the rest of a row of links."""
    stop = _TAIL_STOP_RE.search(text, start, limit)
    if stop and (wrap := _WRAPPED_AT_RE.match(text, stop.start(), limit)):
        stop = _TAIL_STOP_RE.search(text, wrap.end(), limit)
    return (stop.start(), bool(stop["link"])) if stop else (limit, False)


def _continued_until(text: str, start: int, close: int) -> int:
    """The earliest possible end of the link after a candidate closing mark."""
    end, following = _link_tail(text, close + 1, len(text))
    if end == close + 1:
        return close
    # A complete host and port can precede a separate contact address.
    # A password can also contain the punctuation enclosing the link.
    if (text[close + 1] in ",;" or text[close + 1].isspace()) and _MENTION_RE.fullmatch(
        text[close + 1 : end].lstrip(",;").lstrip()
    ):
        address = _joined(text[start:close]).partition("://")[2]
        host = re.split(r"[/?#]", address, maxsplit=1)[0].rpartition("@")[2]
        if _complete_host(host):
            return close
    # An equals sign can be token padding. In a separate annotation or
    # table cell, require a query or user info delimiter to continue the URL.
    marker = max(text.rfind("@", close, end), text.rfind("=", close, end))
    if _target_closer(text, start) == ")" and (
        marker < 0 or _MARKDOWN_ANNOTATION_RE.fullmatch(text, close + 1, end)
    ):
        return close
    last = text.rfind(text[close], close, end)
    if last > close:
        return last
    if not following and text[close + 1].isalnum():
        return end
    return max(close, marker + 1)


def _link_opener(text: str, start: int) -> tuple[int, str]:
    prefix = _DRIVER_PREFIX_RE.search(text[max(0, start - 17) : start])
    opened = start - len(prefix[0]) if prefix else start
    opener = text[max(0, opened - 1) : opened]
    return opened, opener


def _target_closer(text: str, start: int) -> str | None:
    """Closing mark of a Markdown link target or a quoted attribute."""
    opened, opener = _link_opener(text, start)
    if text.endswith("](", 0, opened):
        return ")"
    if opener not in ('"', "'"):
        return None
    end = _before_spaces(text, opened - 1)
    return opener if text.endswith("=", 0, end) else None


def _starts_markup(text: str, at: int) -> bool:
    if text[at] == "<":
        return _HTML_TAG_RE.match(text, at) is not None
    # Try a run of emphasis marks only once, even if no link follows.
    if text[at] in "*_~`" and text[at - 1] in "*_~`":
        return False
    return _MARKDOWN_TARGET_RE.match(text, at) is not None


def _address_end(
    text: str, start: int, after_scheme: int, depth: int = 0
) -> tuple[int, bool, int]:
    """The address end, whether it closes there and its remaining bracket depth.

    Brackets, quotes or punctuation separating two addresses close the link.
    Whitespace may instead be a break inside a credential.
    """
    opened, opener = _link_opener(text, start)
    closer = _CLOSERS.get(opener)
    markdown = text.endswith("](", 0, opened)
    continued_until = after_scheme
    sentence_end = None
    in_query = False
    separator = None
    after_separator = 0
    end = len(text)
    for i in range(after_scheme, end):
        char = text[i]
        if char.isspace():
            end = i
            break
        if char in ",;|" and (following := _WITH_HOST_RE.match(text, i + 1)):
            if not in_query:
                return i, True, depth
            # A query value may list several URLs. Only an ampersand
            # after the next scheme can resume the outer parameters.
            separator = separator or i
            after_separator = following.end()
        elif char in "?&" and _QUESTION_RE.match(text, i):
            if separator or (
                sentence_end and _WITH_HOST_RE.search(text, sentence_end, i)
            ):
                return separator or sentence_end, True, depth
            in_query = True
        elif char == "&" and i >= after_separator:
            separator = None
        if char in "?&=@":
            # A later parameter or userinfo delimiter means the punctuation
            # belonged to the URL, even when it looked like a sentence end.
            sentence_end = None
        elif char in "。！？" and sentence_end is None:
            sentence_end = i
        if not markdown and char in "<[]|*_~`" and _starts_markup(text, i):
            return separator or sentence_end or i, True, depth
        if markdown and char == "\\" and i >= continued_until:
            # An escaped parenthesis belongs to the path or credential.
            continued_until = i + 2
        if char == closer and not depth and i >= continued_until:
            continued_until = _continued_until(text, start, i)
            if continued_until == i:
                return separator or sentence_end or i, True, depth
        if closer in (")", "]") and i >= continued_until:
            depth += (char == opener) - (char == closer and depth > 0)
    # An ampersand after a wrapped list of URLs resumes the outer query.
    resumes = separator and _WRAPPED_PARAMETER_RE.match(text, end)
    boundary = sentence_end if resumes else (separator or sentence_end)
    title = markdown and not depth and _MARKDOWN_TITLE_RE.match(text, end)
    return boundary or end, bool(boundary or title), depth


def _is_plain(word: str) -> bool:
    """Whether a word is one a person would write, not a piece of a credential."""
    core = _HTML_TAG_RE.sub("", f"{word} ").strip(_TAIL + " -–—•#&+/~_„«")
    if _PLAIN_NUMBER_RE.fullmatch(core) or _MENTION_RE.fullmatch(word):
        return True
    return all(
        not part.isascii() or _PLAIN_PART_RE.fullmatch(part)
        for part in re.split(r"[-'’./&:]", core)
    )


def _has_key_fragment(word: str) -> bool:
    # Each run starts with eight ASCII characters. A qualifying suffix also
    # qualifies the whole run, so there is no need to rescan every suffix.
    return any(
        re.search("[A-Z]", run) and re.search("[a-z]", run) and re.search(r"\d", run)
        for run in _KEY_RUN_RE.findall(word)
    )


def _paragraph_break(text: str) -> bool:
    return "\u2029" in text or any(
        not line.strip() for line in _LINE_BREAK_RE.split(text)[1:-1]
    )


def _query_field(
    text: str, start: int, end: int, name: int | None = None, value: int | None = None
) -> tuple[int | None, int | None]:
    """Start of an open parameter name or of its assigned value."""
    # An ampersand in a path is not a parameter separator.
    if name is None and value is None and text.find("?", start, end) < 0:
        return None, None
    separator = max(text.rfind("?", start, end), text.rfind("&", start, end))
    if separator >= 0:
        name = start = separator + 1
    elif name is None:
        return None, value
    # Only the first equals sign assigns a value. Further ones can be padding.
    assignment = text.find("=", start, end)
    return (name, None) if assignment < 0 else (None, assignment + 1)


def _continues_outer_query(text: str, name: int | None, at: int, stop: int) -> bool:
    """A sensitive parameter before a new query still belongs to the outer URL."""
    # Include the delimiter so a wrapped name after &amp; decodes as one field.
    fields = text[at if name is None else name - 1 : stop]
    try:
        fields = unescape(fields).replace("?", "&")
    except ValueError:
        # Let the destination decoder handle oversized numeric references.
        return True
    fields = fields.partition("&")[2]
    return query_has_credentials("".join(fields.split()))


def _assigned_url(
    text: str, value: int, following: re.Match[str], end: int
) -> bool | None:
    """True for a nested URL, False for a new address, None for a possible split."""
    fragments = text[value : following.start()].split()
    prefix = "".join(fragments).lower()
    part = following[0].partition(":")[0].strip().lower()
    if not prefix:
        return True
    if part in uses_netloc:
        return False
    if prefix + part in uses_netloc:
        return True
    # Don't join intervening words into a custom scheme when an unbroken
    # path leads straight to the next link's query.
    if len(fragments) > 2 and _QUERY_AFTER_PATH_RE.match(text, following.end()):
        return False
    # Only a value inside the confirmed link can supply a scheme prefix.
    # A later assignment may already belong to a separate URL.
    if (
        value < end
        and prefix[0].isalpha()
        and re.fullmatch(_SCHEME, prefix + part + ":")
    ):
        return None
    return False


def _markup_at(text: str, at: int, unmatched: dict[str, range]) -> bool:
    opener = _EMPHASIS_RE.match(text, at)
    if opener and at in unmatched.get(opener[0], ()):
        return False
    if _MARKDOWN_TARGET_RE.match(text, at) or _MARKUP_RE.match(text, at):
        return True
    if opener:
        # Lookahead can revisit earlier text. Only this suffix has no closer.
        newline = _LINE_END_RE.search(text, at)
        unmatched[opener[0]] = range(at, newline.start() if newline else len(text))
    return False


def _open_authority(prefix: str) -> bool:
    parts = _AUTHORITY_START_RE.split(prefix)
    if len(parts) == 1:
        return False
    # A password may itself contain an unencoded path or query delimiter.
    tail = parts[-1]
    authority = re.split(r"[/?#]", tail, maxsplit=1)[0]
    return tail == authority or (":" in authority and "@" not in tail)


def _next_address(
    text: str, start: int, at: int, stop: int | None = None
) -> re.Match[str] | None:
    # A separate address may itself have a break in its scheme.
    limit = len(text) if stop is None else stop
    following = _ADDRESS_RE.match(text, at) or _ADDRESS_RE.search(text, at, limit)
    if (
        following
        and not _NEXT_ADDRESS_RE.match(text, following.start())
        and _open_authority(text[start : following.start()])
    ):
        # A nested URL can still be in its authority after the outer query began.
        return _NEXT_ADDRESS_RE.search(text, at, limit)
    return following


def _continued_query_end(
    text: str, start: int, end: int, depth: int, unmatched: dict[str, range]
) -> tuple[int, bool]:
    """Find the end and closing delimiter of a query split across words."""
    name, value = _query_field(text, start, end)
    pending = False
    candidate_value = None
    possible_link = False
    closer = _target_closer(text, start)
    # A space in a path can precede a signed query. Once user info
    # confirms a credential, shortening won't look for a second one.
    user_info = text.find("@", start, end) >= 0
    for match in _NEXT_WORD_RE.finditer(text, end):
        gap = match[1]
        # A blank line may split a parameter too. Cross it only once a
        # sensitive assignment confirms the continuation of the query.
        if _paragraph_break(gap):
            pending = True
        at = match.start(2)
        stop, closed, next_depth = _address_end(text, start, at, depth)
        word = text[at:stop]
        following = _next_address(text, start, at, stop)
        if _HTML_TAG_RE.match(text, at):
            break
        awaiting_value = value == end
        assignment = (
            name is not None
            or awaiting_value
            or following
            or "?" in word
            or "&" in word
        )
        markup = (following or "&" not in word) and _markup_at(text, at, unmatched)
        # In a link target, a colon can belong to a path segment such
        # as city:roads. Only a scheme with a slash starts a new URL.
        if closer and following and following[0].endswith(":") and not markup:
            following = None
        if following:
            _, assigned = _query_field(text, at, following.start(), name, value)
            if markup or assigned is None:
                break
            # After a colon in the value, a later suffix can't start the
            # assigned URL. Avoid rescanning the prefix on every wrap.
            nested = candidate_value != assigned and _assigned_url(
                text, assigned, following, end
            )
            possible_link = possible_link or nested is False
            pending = pending or not nested
            candidate_value = assigned
        elif markup or (not assignment and not depth and not _WRAP_RE.search(gap)):
            if (
                closer is None
                and name is None
                and value is None
                and (markup or not user_info)
            ):
                break
            pending = True

        depth = next_depth
        # A link target can contain several URLs. Its delimiter settles
        # the extent even when the only credential preceded the wrap.
        if closed and (
            text[stop] == closer
            or (closer == ")" and _MARKDOWN_TITLE_RE.match(text, stop))
        ):
            return stop, True
        # A question mark before a nested URL continues the current value.
        # Only a query after a separate scheme belongs to the next link.
        marker = _QUESTION_RE.search(text, at, stop)
        query = marker.start() if marker else -1
        new_query = query >= 0 and (
            possible_link or (following is not None and following.start() < query)
        )
        limit = query if new_query else stop
        assigned_here = _EQUALS_RE.search(word)
        if pending and assigned_here and _continues_outer_query(text, name, at, limit):
            pending = possible_link = False
        name, value = _query_field(text, at, stop, name, value)
        if pending:
            if closed or (new_query and closer is None):
                break
            continue
        # Sentence punctuation can close the contact following the host.
        if closed and (assignment or not _CONTACT_RE.fullmatch(word)):
            return stop, True
        if assignment and (assigned_here or awaiting_value or following):
            end = stop
    return end, False


def _credit_after(text: str, end: int, limit: int) -> bool:
    if credits.field_credit(text, end, limit):
        return True
    match = credits.CREDIT_RE.match(text, end, limit)
    if not match or (match["number"] and not _LINE_BREAK_RE.search(match["gap"])):
        return False
    # A wrap alone can split a numeric password after an apparent port.
    if not (words := match["prose"]):
        return bool(match["number"] or match["label"] or credits.formatted(match))
    return bool(_PROSE_SPACE_RE.search(words)) and all(
        _is_plain(word) or _NAME_RE.fullmatch(word) for word in words.split()
    )


def _credential_end(
    text: str,
    start: int,
    end: int,
    unmatched: dict[str, range],
    decoded: str | None = None,
) -> int:
    """Where a credential at the end of the address ``text[start:end]`` ends.

    A space or line break inside the credential leaves its rest as the next
    words. A word that could be such a rest goes too.
    """
    _, *pairs = re.split(r"[?&#]", decoded or text[start:end])
    last = pairs[-1] if pairs else ""
    if not _holds_credential(f"https://h/?{last}"):
        return _trimmed(text, start, end)
    name, _, value = last.partition("=")
    empty = not value.strip(_TAIL) and (
        name != last or text[end:].lstrip().startswith("=")
    )
    kept = _trimmed(text, start, end)
    if not empty and _ENDS_ADDRESS.intersection(text[kept:end]):
        return kept
    if not empty and _credit_after(text, end, len(text)):
        return start + len(text[start:kept].rstrip(_CREDIT_PUNCTUATION))
    between = 0
    for match in _NEXT_WORD_RE.finditer(text, end):
        gap, word = match.groups()
        breaks = len(_LINE_BREAK_RE.findall(gap))
        wrapped = not gap.strip("\t\r\n")
        at = match.start(2)
        following = _next_address(text, start, at, match.end())
        if (
            between > _MAX_BETWEEN
            or (following and following.start() == at)
            or _markup_at(text, at, unmatched)
            or _HTML_TAG_RE.match(text, at)
        ):
            break
        if following:
            # A separate quoted assignment owns the label before its URL.
            if _target_closer(text, following.start()) in ('"', "'"):
                break
            word = text[at : following.start()]
        cut_off = match.start() == kept
        if cut_off and not empty and _paragraph_break(gap):
            break
        if cut_off and (breaks or wrapped):
            # A line wrap or tab can split a token into ordinary lowercase words.
            belongs = empty or not (
                _MENTION_RE.fullmatch(word) or _CONTACT_LINE_RE.match(text, at)
            )
        elif breaks > 1 or (between and not wrapped):
            belongs = empty or _has_key_fragment(word)
        elif cut_off and not empty and _NAME_RE.fullmatch(word.strip(_TAIL)):
            # Capitalised names such as GeoLens and ArcGIS also look like keys.
            belongs = False
        else:
            belongs = (
                empty
                or not _is_plain(word)
                or (cut_off and re.search(r"[a-z][A-Z]", word))
            )
        if belongs:
            kept = at + len(word.rstrip(_TAIL))
            between = 0
        elif breaks > 1:
            break
        else:
            between += 1
        if following:
            break
        empty = empty and not any(char.isalnum() for char in word)
    return kept


def _mention_after_host(name: str, between: str, word: str) -> bool:
    if word != "@" and not _MENTION_RE.fullmatch(word):
        return False
    # Keep the IPv6 closing bracket and a possible password delimiter.
    authority = name.rstrip(_TAIL.replace("]", "").replace(":", ""))
    host = _HOST_RE.fullmatch(authority)
    if _is_ipv6_host(authority) or (host and ":" not in authority):
        return True
    # Even a dotted username and numeric password look like a host and port.
    # Require a separate contact label, punctuation or intervening prose.
    label, _, port = authority.partition(":")
    if not host and not re.fullmatch(rf"{_LABEL}(?::\d{{1,5}})?", authority):
        return False
    local = word.partition("@")[0]
    if (
        name != authority
        or word[0] in credits.CONTACT_OPENERS
        or ":" in local
        or between.rstrip().endswith(":")
        or _CONTACT_LINE_RE.search(between + word)
    ):
        return True
    words = re.sub(r"\b1\s*:\s*(?=\d)", "1:", between).split()
    # Digit groups can continue a numeric password across any kind of space.
    if port and (words or local.isdigit()) and all(part.isdigit() for part in words):
        return False
    if _paragraph_break(between):
        return True
    # Count a CRS or scale alongside a word of prose in a short credit.
    notation = {
        part for part in words if re.fullmatch(credits.MAP_NUMBER, part.strip(_TAIL))
    }
    # A single word can continue a wrapped password.
    if notation or _WRAP_RE.search(between) or ":" in between:
        if not host or not local or not _PROSE_SPACE_RE.search(between):
            return False
        if sum(part.strip(_TAIL).isalpha() for part in words) < (1 if notation else 2):
            return False
    return bool(
        words
        and all(
            part in notation or (not re.search(r":\S", part) and _is_plain(part))
            for part in words
        )
        and (host or _is_plain(label))
        and (not port or len(words) > 1 or _is_plain(local))
    )


def _linked_user_info_end(text: str, match: re.Match[str], end: int) -> int | None:
    """A link followed by @ can still belong to unfinished user info."""
    prefix = text[match.end() : end]
    authority = re.split(r"[/?#]", prefix, maxsplit=1)[0]
    if ":" not in authority or "@" in authority:
        return None
    link = _FOLLOWING_LINK_RE.search(text, end, end + _MAX_SPREAD)
    if not link or not (target := _MARKDOWN_TARGET_RE.match(text, link.start())):
        return None
    opened, _ = _link_opener(text, match.start())
    host = credits.unformatted_host(text, opened, authority.rstrip(".,;!?"))
    prose = text[end - 1] in ".!?" and any(map(str.isalpha, text[end : link.start()]))
    separate = text[end].isspace() or text[end] in "<|"
    has_tail = bool(prefix[len(authority) :].lstrip("?#"))
    if _complete_host(host, single_label=separate and (has_tail or prose)):
        return None
    stop, _ = _link_tail(text, target.end(), len(text))
    close = text.find(")", target.end(), stop)
    if title := _MARKDOWN_TITLE_RE.match(text, stop):
        close = title.end() - 1
        stop, _ = _link_tail(text, title.end(), len(text))
    return stop if close >= 0 and text.find("@", close + 1, stop) >= 0 else None


def _link_limit(text: str, start: int, end: int, name: str) -> int:
    """Boundary before the next independent address or Markdown link."""
    following = _next_address(text, start, end)
    limit = len(text) if following is None else following.start()
    label = _MARKDOWN_LINK_RE.search(text, end, limit)
    if not label:
        return limit
    complete = _complete_host(name.rstrip(".,;!?"))
    if not complete and not text[end : label.start()].strip():
        return limit
    if label.end() == limit or (
        complete and _MARKDOWN_MAILTO_RE.match(text, label.end(), limit)
    ):
        return label.start()

    # An emphasis closer can be part of a password. Until the authority
    # is complete, an @ can follow even across multiple wrapped words.
    close = text.find(")", label.end(), limit)
    if close >= 0:
        if complete:
            stop, _ = _link_tail(text, close + 1, limit)
        else:
            next_link = _FOLLOWING_LINK_RE.search(text, close + 1, limit)
            stop = next_link.start() if next_link else limit
        if text.find("@", close + 1, stop) >= 0:
            return limit
    if not label["emphasis"] or _MARKDOWN_LINK_END_RE.match(text, label.end(), limit):
        return label.start()
    return limit


def _broken_address(text: str, start: int, end: int) -> tuple[int, int] | None:
    """The part of ``text`` to cut when a space or line break splits a credential.

    ``text[start:end]`` is an address that holds none by itself.
    """
    # The host of the last address, where one is nested in another's query.
    authority = _AUTHORITY_START_RE.split(text[start:end])[-1]
    name = re.split(r"[\s/?#]", authority, maxsplit=1)[0]
    limit = _link_limit(text, start, end, name)
    # A later query or user info delimiter can still continue the address.
    opened, _ = _link_opener(text, start)
    host = credits.unformatted_host(text, opened, authority.rstrip(_CREDIT_PUNCTUATION))
    if _complete_host(host) and _credit_after(text, end, limit):
        return None
    rest = text[start:limit]
    # A full-width colon makes a joined authority fail URL parsing even
    # before the contact's @. Keep offsets intact for the original text.
    if "：" in rest:
        rest = re.sub(rf"(\b(?:{credits.CONTACT_LABEL}|1)\s*)：", r"\1:", rest)
    words = [(m.start(), m.end()) for m in _WORD_RE.finditer(rest, end - start)]
    at = to = end - start
    for _ in range(_MAX_FALSE_STARTS):
        if not _holds_credential(rest):
            return None
        # The first word that completes a credential.
        nth = bisect_left(
            words, True, key=lambda word: _holds_credential(rest[: word[1]])
        )
        if nth == len(words):
            return None
        at, to = words[nth]
        word, before = rest[at:to], rest[:at]
        between = before[end - start :]
        wrapped = not re.search(r"[^\S\t\r\n]", between)
        near = at <= _MAX_SPREAD
        user_info = _AUTHORITY_START_RE.split(before)[-1]
        if "@" in word and not re.search(r"[/?#]", user_info):
            split = ":" in name or re.search(r":\S", user_info)
            if not _mention_after_host(name, between, word) and (
                wrapped or (near and (nth <= 2 or split))
            ):
                return start, start + to
            # Another sentence's email address, not this address's user info.
            rest = rest.replace("@", "a")
        elif (
            wrapped
            or re.search("=|%3D", word, re.I)
            or rest[to:].lstrip().startswith("=")
        ):
            whole = wrapped or (near and "?" in before)
            return start if whole else start + at, start + to
        else:
            rest = rest[:at] + "x" * (to - at) + rest[to:]
    return start + at, start + to


def _user_info_end(text: str, start: int, end: int) -> int:
    """The end of the address, moved on if its password holds an ``@`` and a space."""
    authority = text[start:end].partition("//")[2]
    match = _NEXT_WORD_RE.match(text, end)
    if (
        match is None
        or "@" not in authority
        or "@" not in match[2]
        or re.search(r"[/?#]", authority)
    ):
        return end
    host = authority.rpartition("@")[2]
    if _HOST_RE.fullmatch(host.strip(_TAIL)) and _MENTION_RE.fullmatch(match[2]):
        return end
    if _link_limit(text, start, end, host) == match.start(2):
        return end
    return match.end()


def _before_spaces(text: str, end: int) -> int:
    while end and text[end - 1].isspace():
        end -= 1
    return end


def _url_attribute(text: str, opened: int) -> bool:
    end = _before_spaces(text, opened - 1)
    start = end
    while start and (text[start - 1].isalnum() or text[start - 1] in "_:-"):
        start -= 1
    return text[start:end].lower() in _URL_ATTRIBUTES


def _unquoted_end(text: str, start: int, end: int, unmatched: dict[str, range]) -> int:
    """Keep quoted filters and wrapped parameters inside an unquoted attribute."""
    if _WRAP_RE.match(text, end):
        try:
            decoded = unescape(text[start:end])
        except ValueError:
            decoded = None
        end = _credential_end(text, start, end, unmatched, decoded)
    name = value = None
    stop = start
    while target := _UNQUOTED_RE.match(text, start):
        stop = target.end()
        if stop >= end or not (word := _NEXT_WORD_RE.match(text, stop, end)):
            break
        name, value = _query_field(text, start, stop, name, value)
        start = word.start(2)
        # An open query name can look like the next HTML attribute.
        if (
            value != stop
            and _ATTRIBUTE_RE.match(text, start)
            and (
                name is None
                or not _continues_outer_query(text, name, start, word.end())
            )
        ):
            break
    return stop


def _cut_destination(
    text: str,
    opened: int,
    start: int,
    end: int,
    decode_prose: bool,
    in_tag: bool,
    unmatched: dict[str, range],
) -> tuple[int, str] | None:
    """Check decoded link destinations, keeping boundaries in the original text."""
    angle = text.endswith("<", 0, opened)
    if angle:
        opened = _before_spaces(text, opened - 1)
    markdown = text.endswith(("](", "]:"), 0, opened)
    assignment = not angle and text.endswith("=", 0, opened)
    unquoted = in_tag and assignment and _url_attribute(text, opened)
    prose = False
    if markdown:
        if angle and (target := _ANGLE_DESTINATION_RE.match(text, start)):
            end = target.end()
    elif unquoted:
        end = _unquoted_end(text, start, end, unmatched)
    elif quote := _target_closer(text, opened):
        # A quoted attribute may contain literal angle brackets. Incomplete
        # markup still has the boundary found by the plain address scanner.
        close = text.find(quote, start)
        if close >= 0:
            end = close
    elif (
        decode_prose
        or assignment
        or text.endswith((",", ";", "|"), 0, opened)
        or _MARKDOWN_TARGET_RE.match(text, end)
    ):
        prose = True
        end = _trimmed(text, start, end)
    else:
        return None
    address = text[start:end]
    joined = _joined(address)
    try:
        decoded = escapes.markdown_address(joined) if markdown else unescape(joined)
    except ValueError:
        # An oversized decimal character reference cannot be decoded safely.
        cut = UNPARSABLE_URL
    else:
        if (prose and decoded == joined) or not (
            _holds_credential(decoded) or _password_past_authority(decoded)
        ):
            # Leave the end of the tag for the scanner even if its link is safe.
            return (end, address) if unquoted and text.startswith(">", end) else None
        cut = credential_free_url(_joined(decoded))
        if prose and text[end : end + 1].isspace():
            end = _credential_end(text, start, end, unmatched, decoded)
        if cut != UNPARSABLE_URL:
            return end, escapes.source_path(joined, decoded, cut, markdown)
    if unquoted:
        cut = escape(cut).replace(" ", "&#32;")
    return end, cut


def author_address(text: str) -> str:
    """What an author wrote for viewers, with each address that holds a credential cut.

    Everything else stays as written, line breaks included. Where a credential
    can't be told from the words around it, those words go too.
    """
    if "/" not in text and "?" not in text and "&" not in text:
        return text
    return _scan_addresses(text)


def _scan_addresses(text: str, *, field: bool = False) -> str:
    # Let an address consume its entire wrapped query before interpreting a
    # quoted parameter as a new text field. Fields themselves only scan URLs.
    pattern = _ADDRESS_RE if field else _CONTEXT_RE
    in_tag = False
    kept: list[str] = []
    unmatched: dict[str, range] = {}
    done = at = 0
    while match := pattern.search(text, at):
        if not field and match["tag"]:
            in_tag = not match[0].endswith(">")
            at = match.end()
            continue
        if not field and match["value"] is not None:
            # Keep the delimiters of a real URL attribute. Titles and prose
            # assignments may contain a list of independent links.
            whole = in_tag and match["name"].lower() in _URL_ATTRIBUTES
            left, right = match.span(0 if whole else "value")
            kept += [text[done:left], _scan_addresses(text[left:right], field=True)]
            done, at = right, match.end()
            continue
        start = match.start()
        opened = _before_spaces(text, start)
        inline = text.endswith("](", 0, opened)
        target = opened if inline else start
        end, closed, depth = _address_end(text, target, match.end())
        if not closed or _starts_markup(text, end):
            if extended := _linked_user_info_end(text, match, end):
                end, closed = extended, False
        word_end = end
        if not closed:
            end, closed = _continued_query_end(text, target, end, depth, unmatched)
        # Within a delimited destination, punctuation can be part of a filter.
        if inline:
            exact = closed and (
                text.startswith(")", end) or _MARKDOWN_TITLE_RE.match(text, end)
            )
            end = _before_spaces(text, end)
        else:
            exact = closed and text.startswith(">", end)
        # Decode wrapped queries but leave character references in plain links literal.
        if destination := _cut_destination(
            text, opened, start, end, field or end > word_end, in_tag, unmatched
        ):
            at, cut = destination
            kept += [text[done:start], cut]
            done = at
            continue
        lost: tuple[int, int] | None = None
        trimmed = text[start : end if exact else _trimmed(text, start, end)]
        if _holds_credential(trimmed) or _password_past_authority(trimmed):
            lost = start, end if closed else _user_info_end(text, start, end)
        elif not closed:
            lost = _broken_address(text, start, end)
        if lost is None:
            at = end
            continue
        if lost[1] > end and lost[0] == start:
            # Finishing wrapped user info can uncover the start of a query.
            end, closed = _continued_query_end(text, start, lost[1], depth, unmatched)
            lost = start, end
        stop = end if exact else _trimmed(text, *lost)
        address = text[lost[0] : stop]
        at = stop if closed else _credential_end(text, *lost, unmatched)
        kept += [text[done : lost[0]], credential_free_url(_joined(address))]
        done = at
    return "".join([*kept, text[done:]])
