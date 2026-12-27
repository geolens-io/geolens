"""Identify email credits and independent fields beside a map link."""

import re

TAG_NAME = r"[A-Za-z][A-Za-z0-9]*"
MAP_NUMBER = r"[A-Z]+:\d+|1\s*[:：]\s*\d+(?:[ \u00a0\u202f.,'’．，]\d{3})*|WGS84"
CONTACT_LABEL = r"(?i:e-?mail|mail|mailto|contacto?|kontakt|courriel|correo|联系人)"
CONTACT_OPENERS = "\"'(<[*（【《“‘"
_DIVIDER = r"[|—–•·*+-]"
_NOTATION = rf"(?:{MAP_NUMBER}|\((?:{MAP_NUMBER})\))"
_FIRST_FIELD = re.compile(rf"\s++(?:{_NOTATION}\s++)*+{_DIVIDER}(?=\s)")
_FIELD_END = re.compile(rf"(?P<divider>(?<=\s){_DIVIDER}(?=\s))|@|://")
_QUERY = re.compile(r"[?&#]")
_MAILBOX = r"[\w.+%-]+@(?:[\w-]+\.)+[^\W_]{2,}+"
_CLOSERS = {
    "*": "*",
    "_": "_",
    "~": "~",
    "`": "`",
    "“": "”",
    "‘": "’",
    "«": "»",
    "„": "“",
}
_FORMATTED = (
    rf"(?P<opening>(?:[*_`]|~~)++){_MAILBOX}(?P<closing>[*_~`]++)"
    rf"|\[{_MAILBOX}\]\[[^\[\]\r\n]*\]"
    rf"|(?i:<(?P<tag>{TAG_NAME})(?:\s[^@?<>]*+)?>\s*+{_MAILBOX}\s*+</(?P=tag)>)"
    rf"""|(?i:<a(?=[^<>]*?\shref\s*=\s*(?P<quote>['"]?)mailto:{_MAILBOX}(?P=quote)(?=[\s>]))"""
    rf"\s[^<>]*+>(?:[^<>]++|</?(?!a\b){TAG_NAME}>)*+</a>)"
    rf"|✉\ufe0f?\s++{_MAILBOX}"
)
_CREDIT_MARK = rf"(?:[*_~`]{{1,3}}|</?{TAG_NAME}>)"
_CREDIT_PREFIX = rf"(?:(?:{_CREDIT_MARK}|[{re.escape(CONTACT_OPENERS)}„«])\s*){{0,2}}"
_CREDIT_LABEL = (
    rf"{_CREDIT_PREFIX}(?:{CONTACT_LABEL}|[^\W\d_]++(?=[:：]\s)|(?i:author|autor|auteur|"
    r"ansprechpartner|e-mail-adresse|email address|adresse e-mail|correo electrónico)|"
    r"[\u4e00-\u9fff]{0,4}(?:联系|邮箱|邮件|制图|作者)[\u4e00-\u9fff]{0,3})"
    rf"{_CREDIT_MARK}{{0,2}}(?:\s*[:：]\s*|\s+)"
)
# A query or user info continuation can still join a broken URL until
# the next independent field, paragraph or email.
_CREDIT_TAIL = (
    rf"""(?:(?:{_CREDIT_MARK}|[\s.,;!–—。，、；！？()>\[\]"'（）【】《》“”‘’«»„]|"""
    r"[.,;!?]+(?=\s|$))[^?&#@]*)?"
)
_CREDIT_BOUNDARY = (
    rf"(?=\Z|\s{_DIVIDER}\s|\n\s*\n|\s{_MAILBOX}"
    r"|\s[^\W\d_]\w*+(?:\?(?=\s|\Z)|\s&\s|\s#\d))"
)
_EMAIL = rf"{_CREDIT_PREFIX}{_MAILBOX}"
LABELLED_EMAIL = rf"{_CREDIT_LABEL}{_EMAIL}{_CREDIT_TAIL}"
_ADDRESS = (
    rf"(?P<label>{_CREDIT_LABEL})?(?:(?P<paired>{_FORMATTED})|{_EMAIL})"
    rf"{_CREDIT_TAIL}{_CREDIT_BOUNDARY}"
)
_FIELD_CREDIT_RE = re.compile(rf"\s++(?:[^\s@=/<]++\s++)*+{_ADDRESS}")
CREDIT_RE = re.compile(
    rf"(?P<gap>\s++)(?:(?P<number>\d{{1,9}}[.)])\s++)?"
    rf"(?:(?P<prose>(?:(?:[^\W\d_]|[-&:：])++\s++){{2,}})(?:{_DIVIDER}\s++)?)?"
    rf"{_ADDRESS}"
)


def _closing_marks(opening: str) -> str:
    # Each editor action wraps the selection inside the previous marks.
    return "".join(_CLOSERS[mark] for mark in reversed(opening))


def unformatted_host(text: str, start: int, host: str) -> str:
    """Ignore closing marks only when paired with the marks before the address."""
    left = start
    while left and text[left - 1] in _CLOSERS:
        left -= 1
    return host.removesuffix(_closing_marks(text[left:start]))


def formatted(match: re.Match[str]) -> bool:
    """Whether formatting distinguishes this email from a wrapped password."""
    if opening := match["opening"]:
        return match["closing"] == _closing_marks(opening)
    return bool(match["paired"])


def field_credit(text: str, end: int, limit: int) -> bool:
    """Whether standalone dividers separate the link from an email credit."""
    divider = _FIRST_FIELD.match(text, end, limit)
    if not divider:
        return False
    start = divider.end()
    for boundary in _FIELD_END.finditer(text, start, limit):
        if not boundary["divider"]:
            break
        # A field can show a scale or a measurement using "=". After a
        # query delimiter it can instead finish a wrapped assignment.
        marker = _QUERY.search(text, start, boundary.start())
        if marker and text.find("=", marker.end(), boundary.start()) >= 0:
            return False
        start = boundary.end()
    return _FIELD_CREDIT_RE.match(text, start, limit) is not None
