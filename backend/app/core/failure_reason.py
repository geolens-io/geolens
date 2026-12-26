"""ADR-002 Decision 3: what may become a stored failure reason.

The single enforcement point for the clause "a stored reason string carries
no raw exception, no URL with query-string credentials, and no GDAL command
line". Every sink that persists or returns failure text routes through this
module, so the clause holds whichever caller composed the text.
"""

from __future__ import annotations

import re

from app.core.url_redaction import (
    REDACTED_QUERY_VALUE,
    redact_filesystem_paths,
    redact_libpq_credentials,
    redact_odbc_credentials,
    redact_url_credentials,
    scrub_registered_credentials,
)

# Cap on stored failure text. GDAL stderr runs to kilobytes and the useful
# part is at the front.
MAX_REASON_CHARS = 2000

# What a sink stores instead of an exception it did not compose.
# A code rather than prose, so a reader (`ReuploadDialog.tsx`) can localize
# it and no driver text can hide behind it.
INTERNAL_FAILURE_REASON = "internal_error"

# The sentence each code stands for, for a reader that cannot
# localize one itself. Same vocabulary as `frontend/src/lib/failure-reason.ts`
# and `cli/geolens_cli/refresh.py`, which map it for their own readers.
FAILURE_REASON_SENTENCES: dict[str, str] = {
    INTERNAL_FAILURE_REASON: (
        "The job failed for a reason the server could not report safely. "
        "The details are in the server log for this job."
    ),
}

_OWN_EXCEPTION_ROOT = "app."


def is_composed_exception(exc: BaseException) -> bool:
    """Whether this codebase, rather than a library, wrote the message.

    Provenance, not shape. A class defined under ``app.``, or
    ``ValueError`` itself, which is this tree's spelling for a refusal the
    user is meant to read. Its subclasses are NOT admitted by that half: a
    library's own is still a library's text, and ``UnicodeDecodeError``
    renders the byte a decoder choked on.
    """
    return type(exc) is ValueError or type(exc).__module__.startswith(
        _OWN_EXCEPTION_ROOT
    )


class FixedReason(str):
    """A reason written here as a literal, which no redaction pass rewrites.

    ``code`` names it for a client that shows it in the reader's language.
    """

    code: str

    def __new__(cls, text: str, *, code: str) -> FixedReason:
        reason = super().__new__(cls, text)
        reason.code = code
        return reason

    def fill(self, **values: object) -> FixedReason:
        """This sentence, as a template, with ``values`` filled in, under its code.

        No redaction pass reads the values, so fill in counts and identifiers
        this code produced; put source text through ``redact_failure_reason`` first.
        """
        return type(self)(self.format(**values), code=self.code)


def failure_code(reason: object) -> str | None:
    """The code of a fixed reason, or None for free text."""
    return reason.code if isinstance(reason, FixedReason) else None


def redact_failure_reason(reason: str | BaseException) -> str:
    """Failure text safe to store in a reason column or return in a response.

    A sink is reached both with an exception and with text a
    caller already flattened, so the raw-exception clause is enforced for
    both. A library exception becomes ``INTERNAL_FAILURE_REASON``; text
    keeps only its first line, which is where an exception's own summary
    ends and its payload dump begins. A ``FixedReason`` is returned as is,
    and so is one this codebase raised as an exception's only argument.
    """
    if isinstance(reason, FixedReason):
        return reason
    if isinstance(reason, BaseException):
        if not is_composed_exception(reason):
            return INTERNAL_FAILURE_REASON
        if len(reason.args) == 1 and isinstance(reason.args[0], FixedReason):
            return reason.args[0]
        reason = str(reason)
    lines = reason.splitlines()
    summary = _drop_subprocess_output(_scrub(lines[0] if lines else ""))
    # The scrubbers must see a credential whole, and choosing the
    # summary line first can hand them half of one. Scrubbing the whole text
    # cannot replace that (urlsplit deletes the line breaks the payload cut
    # needs), so it is the cross-check: a line the wider pass would have
    # changed is not one to keep.
    if not summary or _scrub_stable(summary) not in _scrub_stable(_scrub(reason)):
        return INTERNAL_FAILURE_REASON
    return summary[:MAX_REASON_CHARS]


# A GDAL invocation, which is the clause's "command line". The
# lookahead is what tells one from a mention: an invocation is followed by a
# flag or an operand, never by "failed" or by prose. Scrubbing the operands
# cannot meet the clause, since the flags and the target table are operands.
_GDAL_INVOCATION_RE = re.compile(
    r"(?i)\b(?:ogr2ogr|ogrinfo|ogrtindex|gdal[a-z_]{0,24})\s+(?=-|/|PG:|<redacted>)"
)


def _drop_subprocess_output(summary: str) -> str:
    """Everything from a GDAL invocation onward, removed.

    What comes before it is this tree's own prefix and GDAL's diagnostic,
    which is the part a reader needs.
    """
    match = _GDAL_INVOCATION_RE.search(summary)
    return summary[: match.start()].rstrip(" :-") if match else summary


# A stored reason has no use for a query string, and a signing
# parameter need not be named in SENSITIVE_QUERY_PARAMS to be one. The name
# class excludes `?` as well as `=`, so a run of them cannot be rescanned
# from every position; GDAL stderr reaches this uncapped.
_QUERY_TAIL_RE = re.compile(r"\?[^\s=?]*=\S*")


def _scrub(text: str) -> str:
    """Every shape Decision 3 keeps out of a reason, masked.

    The last three are what a GDAL wrapper drags in. Being defined
    under ``app.`` says who raised the exception, never that its message is
    free of the subprocess output it was built from.
    """
    return redact_filesystem_paths(
        redact_odbc_credentials(
            redact_libpq_credentials(
                scrub_registered_credentials(
                    _QUERY_TAIL_RE.sub(
                        f"?{REDACTED_QUERY_VALUE}", redact_url_credentials(text)
                    )
                )
            )
        )
    )


# The characters `urlsplit` deletes, so the cross-check above compares what
# the scrubbers changed rather than where they were handed a line break.
_URLSPLIT_STRIPS = str.maketrans("", "", "\t\r\n")


def _scrub_stable(text: str) -> str:
    return text.translate(_URLSPLIT_STRIPS)


def prefixed_failure_reason(prefix: str, reason: str | BaseException) -> str:
    """``prefix: reason``, or the bare code when there is no reason to give.

    A prefix wrapped around ``INTERNAL_FAILURE_REASON`` hides the
    code inside a sentence, and the readers that localize it match the code
    exactly.
    """
    redacted = redact_failure_reason(reason)
    if redacted == INTERNAL_FAILURE_REASON:
        return INTERNAL_FAILURE_REASON
    return f"{prefix}: {redacted}"[:MAX_REASON_CHARS]


def coded_failure_reason(prefix: str, exc: BaseException) -> str:
    """A composed reason naming the exception's TYPE, never its message.

    The durable half of the ``DeferFailed.cause_class``
    argument. A class name is a Python identifier and can carry no
    credential, so it survives Decision 3 where ``str(exc)`` does not.
    """
    return f"{prefix} ({type(exc).__name__})"


def describe_failure_reason(reason: str) -> str:
    """The stored reason, or the sentence it stands for when it is a code."""
    return FAILURE_REASON_SENTENCES.get(reason, reason)
