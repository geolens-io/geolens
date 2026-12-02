"""Whether a GeoJSON upload declares a CRS by reference.

A pre-RFC 7946 file can name its CRS with a ``link`` or ``url`` member that
GDAL would have to fetch. Uploads are read with no outbound connections, so
the fetch fails and GDAL falls back to WGS 84 without saying so. ogrinfo's
report cannot tell that fallback from a real WGS 84 file; the file can.

The document is read as a stream, in one pass and in constant memory, and
the link is never followed. The reading of the ``crs`` member mirrors GDAL's:
member names match without regard to ASCII case, a repeated name keeps its
first position and its last value, and the first match is the one used.
"""

from __future__ import annotations

import json
import re
import zipfile
from collections.abc import Callable
from typing import IO, TYPE_CHECKING

from app.core.async_io import run_in_thread_draining
from app.processing.ingest.validation import (
    MAX_DECOMPRESSED_BYTES,
    _member_read_errors,
    _ScanBudget,
    validate_zip_safety,
)

if TYPE_CHECKING:
    from app.processing.ingest.ogr import OgrinfoResult

# What GDAL reports for a GeoJSON layer whose CRS it did not read from the
# file: WGS 84, in its 3D form when the coordinates carry Z.
GEOJSON_FALLBACK_SRIDS = (None, 4326, 4979)

_CHUNK_BYTES = 1024 * 1024
# The longest spelling of a three-letter member name: each letter as a
# \uXXXX escape, plus the quotes.
_KEY_MAX_BYTES = 20
# A CRS member is a few hundred bytes. One past this cannot be read here and
# counts as unresolved rather than as absent.
_CRS_MEMBER_MAX_BYTES = 64 * 1024

_QUOTES = b"\"'"
# GDAL's parser takes a single-quoted string wherever a double-quoted one may
# stand, so both are strings here.
_STRING_BODY = {
    quote: re.compile(rb"[^Q\\]*(?:\\.[^Q\\]*)*".replace(b"Q", bytes([quote])), re.S)
    for quote in _QUOTES
}
_STRING = re.compile(
    b"|".join(
        bytes([quote]) + _STRING_BODY[quote].pattern + bytes([quote])
        for quote in _QUOTES
    ),
    re.S,
)
# A run of whole strings with the punctuation, numbers and literals between
# them, the quote of a string the chunk cuts short, a brace, or a run of
# array brackets with the numbers between them. Runs keep the token count
# near the number of objects, not the number of values.
_TOKEN = re.compile(
    b"|".join(
        [
            rb"(?:(?:" + _STRING.pattern + rb")[\s:,.0-9a-zE+\-]*)+",
            rb"[\"']",
            rb"[{}]",
            rb"[\[\]][\[\]\s,.0-9eE+\-]*",
        ]
    ),
    re.S,
)
_MEMBER_VALUE = re.compile(rb"\s*(:)?\s*(\S)?")
_BOM = b"\xef\xbb\xbf"
_REFERENCE_TYPES = (b"link", b"url")


class _Unreadable(Exception):
    """The document could not be followed to the end of its root object."""


def _ascii_lower(value: str) -> bytes:
    # bytes.lower() folds ASCII only, as GDAL's comparison does.
    return value.encode("utf-8", "surrogatepass").lower()


def _is_reference(raw: bytes) -> bool:
    """Whether a ``crs`` object's type is one GDAL resolves by fetching."""
    try:
        pairs = json.loads(raw, object_pairs_hook=list)
    except (ValueError, RecursionError) as exc:
        raise _Unreadable from exc
    for name, value in dict(pairs).items():
        if _ascii_lower(name) == b"type":
            return isinstance(value, str) and _ascii_lower(value).startswith(
                _REFERENCE_TYPES
            )
    return False


def _crs_key(raw: bytes) -> str | None:
    """The member name as written when it spells ``crs``, else None."""
    body = raw[1:-1]
    if len(raw) > _KEY_MAX_BYTES or b'"' in body:
        return None
    try:
        name = json.loads(b'"' + body + b'"')
    except ValueError:
        return None
    return name if _ascii_lower(name) == b"crs" else None


def _string_end(data: bytes, pos: int, quote: int) -> int:
    """Where the string body starting at ``pos`` stops: at its closing quote,
    at the end of ``data``, or at a backslash whose pair is still to come."""
    match = _STRING_BODY[quote].match(data, pos)
    return match.end() if match else pos


class _RootScan:
    """One pass over a JSON document, keeping only its root ``crs`` members."""

    def __init__(self) -> None:
        self.depth = 0
        self.done = False
        self.open_quote = 0
        self.carry = b""
        # Member name as written -> whether its value is a reference CRS.
        self.declared: dict[str, bool] = {}
        self.capture_key: str | None = None
        self.capture = bytearray()
        self.capture_from = 0

    def feed(self, chunk: bytes) -> None:
        data = self.carry + chunk
        consumed = self._consume(data)
        if self.capture_key is not None:
            self.capture += data[self.capture_from : consumed]
            self.capture_from = 0
        self.carry = data[consumed:]
        if max(len(self.capture), len(self.carry)) > _CRS_MEMBER_MAX_BYTES:
            raise _Unreadable

    def _consume(self, data: bytes) -> int:
        """Advance through ``data``; return the offset the next feed resumes at."""
        pos = 0
        if self.open_quote:
            end = _string_end(data, 0, self.open_quote)
            if end == len(data) or data[end] != self.open_quote:
                return end
            self.open_quote = 0
            pos = end + 1
        if self.depth == 0:
            pos = self._open_root(data)
            if self.depth == 0:
                return pos
        for match in _TOKEN.finditer(data, pos):
            start, end = match.span()
            first = data[start]
            if first in _QUOTES:
                resume = self._strings(data, start, end)
                if resume is not None:
                    return resume
            elif first == 0x7B:
                self.depth += 1
            elif first == 0x7D:
                self._close_object(data, end)
                if self.done:
                    break
            else:
                self.depth += data.count(b"[", start, end)
                self.depth -= data.count(b"]", start, end)
                if self.depth < 1:
                    raise _Unreadable
        return len(data)

    def _strings(self, data: bytes, start: int, end: int) -> int | None:
        """Take a string token; return an offset when more bytes are needed."""
        if end - start == 1:
            return self._cut_string(data, start)
        if self.depth == 1:
            for string in _STRING.finditer(data, start, end):
                resume = self._root_string(data, *string.span())
                if resume is not None:
                    return resume
        return None

    def _close_object(self, data: bytes, end: int) -> None:
        self.depth -= 1
        if self.depth == 0:
            self.done = True
        elif self.depth == 1 and self.capture_key is not None:
            self.capture += data[self.capture_from : end]
            if len(self.capture) > _CRS_MEMBER_MAX_BYTES:
                raise _Unreadable
            self.declared[self.capture_key] = _is_reference(bytes(self.capture))
            self.capture_key = None
            self.capture.clear()

    def _open_root(self, data: bytes) -> int:
        """Enter the root object when ``data`` reaches it; return the offset
        to resume at."""
        if len(data) < len(_BOM) and _BOM.startswith(data):
            return 0
        text = data.removeprefix(_BOM).lstrip()
        if text[:1] == b"{":
            self.depth = 1
            return len(data) - len(text) + 1
        if text:
            # GDAL reads a CRS only from a document that is one JSON object.
            self.done = True
        return len(data)

    def _cut_string(self, data: bytes, start: int) -> int:
        if self.depth == 1 and len(data) - start <= _KEY_MAX_BYTES:
            return start
        # Too long to be the member name looked for, so only its end matters.
        self.open_quote = data[start]
        return _string_end(data, start + 1, self.open_quote)

    def _root_string(self, data: bytes, start: int, end: int) -> int | None:
        """Note a root ``crs`` member; return an offset when more bytes are needed."""
        key = _crs_key(data[start:end])
        if key is None:
            return None
        follows = _MEMBER_VALUE.match(data, end)
        if follows is None or follows.group(2) is None:
            return start
        if follows.group(1) is None:
            return None
        if follows.group(2) == b"{":
            self.capture_key = key
            self.capture_from = follows.start(2)
        else:
            self.declared[key] = False
        return None

    def result(self) -> bool:
        if not self.done:
            raise _Unreadable
        return next(iter(self.declared.values()), False)


def _stream_declares_reference(
    stream: IO[bytes], spend: Callable[[int], None] | None = None
) -> bool:
    scan = _RootScan()
    try:
        while not scan.done:
            chunk = stream.read(_CHUNK_BYTES)
            if not chunk:
                break
            if spend is not None:
                spend(len(chunk))
            scan.feed(chunk)
        return scan.result()
    except _Unreadable:
        # GDAL opened this file, so a document that cannot be followed here
        # is one whose CRS member cannot be ruled out.
        return True


def declares_reference_crs(file_path: str) -> bool:
    """Whether a GeoJSON upload's root ``crs`` member is a ``link`` or ``url``.

    For a file GDAL has opened as GeoJSON, top level or in a zip. A zip is
    held to ``validate_zip_safety`` first and its members are read against
    one decompression budget; any member with such a CRS answers for the
    archive. A document that cannot be followed to the end of its root object
    answers True, so an unreadable declaration is never taken as WGS 84.
    """
    if not file_path.lower().endswith(".zip"):
        with open(file_path, "rb") as stream:
            return _stream_declares_reference(stream)

    validate_zip_safety(file_path)
    budget = _ScanBudget(MAX_DECOMPRESSED_BYTES)
    found = False
    with zipfile.ZipFile(file_path, "r") as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            entry = info.filename
            with _member_read_errors(entry), archive.open(info) as member:
                found |= _stream_declares_reference(
                    member, lambda count, entry=entry: budget.spend(count, entry)
                )
    return found


async def flag_unresolved_crs(file_path: str, info: OgrinfoResult) -> OgrinfoResult:
    """Report a GeoJSON CRS that GDAL would have had to fetch as unknown.

    GDAL answers WGS 84 for a ``link`` or ``url`` CRS it cannot follow, and
    uploads are read with no outbound connections. Such a layer gets ``srid``
    None and ``crs_unresolved`` True, so no caller takes the fallback for the
    file's CRS. ``info`` is ogrinfo's reading of ``file_path``.
    """
    if (
        info.get("driver") == "GeoJSON"
        and info.get("geometry_type") is not None
        and info.get("srid") in GEOJSON_FALLBACK_SRIDS
        and await run_in_thread_draining(declares_reference_crs, file_path)
    ):
        info["srid"] = None
        info["crs_unresolved"] = True
    return info
