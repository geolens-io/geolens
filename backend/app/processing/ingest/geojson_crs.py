"""Whether a GeoJSON upload declares a CRS other than WGS 84.

GDAL reads a GeoJSON ``crs`` member it can use and falls back to WGS 84,
without saying so, for one it can't: a ``link`` or ``url`` it would have to
fetch (uploads are read with no outbound connections), a name it doesn't
know, a member of the wrong shape. ogrinfo's report cannot tell that fallback
from a real WGS 84 file; the file can, by what it declares.

Each scan reads the file as a stream, at most twice. A preview can scan
one more collection within the same deadline. Nothing it declares is fetched,
and none of its text reaches PROJ or another process: a declaration is only
compared with the spellings of WGS 84 listed here. The first read looks for
text that could spell a ``crs`` member name; a file with none is answered
there. Otherwise the second read follows the document as far as the last such
text and keeps the root object's ``crs`` members, read as GDAL reads them:
names match without regard to ASCII case and end at an escaped NUL, a
repeated name keeps its first position and its last value, and the first
match is the one used. In a root member's object that holds the layer ogrinfo
reported, every ``crs`` member counts, so one that declares another CRS does
even when a later repeat declares WGS 84. Text GDAL would take as a comment is
not followed; such a document counts as declaring another CRS.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import zipfile
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from app.core.async_io import run_in_thread_draining
from app.processing.ingest.validation import (
    MAX_DECOMPRESSED_BYTES,
    ScanBudget,
    member_read_errors,
    validate_zip_safety,
)

if TYPE_CHECKING:
    from app.processing.ingest.ogr import OgrinfoResult

# What GDAL reports for a GeoJSON layer whose CRS it did not read from the
# file: WGS 84, in its 3D form when the coordinates carry Z.
GEOJSON_FALLBACK_SRIDS = (None, 4326, 4979)

# How long one file's scan may take, the wait for its turn included. The
# slowest ordinary shape, a ``crs`` in every geometry, takes about 45 s at the
# 2 GB archive limit, so this leaves a slower machine room and still ends a
# file built to be slow.
CRS_SCAN_TIMEOUT_SECONDS = 120

_CHUNK_BYTES = 1024 * 1024
# A CRS member is a few hundred bytes. One past this cannot be read here and
# counts as unresolved rather than as absent.
_CRS_MEMBER_MAX_BYTES = 64 * 1024

_QUOTES = b"\"'"
# GDAL's parser takes a single-quoted string wherever a double-quoted one may
# stand, so both are strings here.
_STRING_BODY = {
    quote: re.compile(rb"[^Q\\]*+(?:\\.[^Q\\]*+)*+".replace(b"Q", bytes([quote])), re.S)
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
# them, the quote of a string the chunk cuts short, a slash, a brace, or a
# run of array brackets with the numbers between them. Runs keep the token
# count near the number of objects, and are possessive so that a long one
# holds no backtracking state.
_TOKEN = re.compile(
    b"|".join(
        [
            rb"(?:(?>" + _STRING.pattern + rb")[\s:,.0-9a-zE+\-]*+)++",
            rb"[\"'/]",
            rb"[{}]",
            rb"[\[\]][\[\]\s,.0-9eE+\-]*+",
        ]
    ),
    re.S,
)
# The opening of a string that is a ``crs`` member name to GDAL: the three
# letters in either case, each plain or as a \u escape, then the closing
# quote or an escaped NUL, where GDAL's C strings end.
_CRS_NAME = re.compile(
    rb"([\"'])((?:[cC]|\\u00[46]3)(?:[rR]|\\u00[57]2)(?:[sS]|\\u00[57]3))"
    rb"(?:\1|\\u0000)"
)
_CRS_NAME_MAX_BYTES = 25
_MEMBER_VALUE = re.compile(rb"\s*(:)?\s*(\S)?")
_BOM = b"\xef\xbb\xbf"
# The wrappers GDAL strips from around a GeoJSON object.
_PROLOGS = (b"loadGeoJSON(", b"jsonp(")
# Names that mean WGS 84 longitude and latitude, with or without a height:
# EPSG 4326 and 4979 and OGC CRS84 and CRS84h in the short, URN and opengis
# URL forms, lower-cased. Deliberately narrow. A spelling missing here costs
# a prompt for the CRS; one here that meant another CRS would misplace data.
# A version is digit groups joined by single dots, so no dot segment passes.
_VERSION = rb"[0-9]+(?:\.[0-9]+)*"
_WGS84_NAME = re.compile(
    rb"""
      (?: epsga?:\s*
        | urn:(?:x-)?ogc:def:crs:epsg:(?:(?:VERSION)?:)?
        | urn:opengis:(?:def:)?crs:epsg:(?:(?:VERSION)?:)?
      ) (?:4326|4979)
    | https?://(?:www\.)?opengis\.net/def/crs/
      (?: epsg/VERSION/(?:4326|4979) | ogc/VERSION/crs84h? ) /?
    | (?: urn:(?:x-)?ogc:def:crs:ogc:(?:(?:VERSION)?:)? | ogc: )? crs84h?
    | crs:84
    | wgs\ ?84
    """.replace(b"VERSION", _VERSION),
    re.X,
)
_WGS84_CODES = (4326, 4979)
# The space GDAL reads past on either side of a name, a URN or a code.
_OUTER_SPACE = " \t\r\n"
_NULL = re.compile(rb"null\s*([,}])?")

# A document as chunks, from its start each time it is called.
Chunks = Callable[[], Iterator[bytes]]


class CrsScanTimedOut(Exception):
    """The scan ran past its deadline."""


class CrsScanTurnTimedOut(CrsScanTimedOut):
    """The deadline passed while the file waited for its turn, unread."""


class _Unreadable(Exception):
    """The document could not be followed as far as its last ``crs`` name."""


def _ascii_lower(value: str) -> bytes:
    # bytes.lower() folds ASCII only, as GDAL's comparison does.
    return value.encode("utf-8", "surrogatepass").lower()


def _member(pairs: list, wanted: bytes) -> object:
    """The value GDAL finds under a member name, None when it finds none."""
    members = {}
    for name, value in pairs:
        members[name.split("\x00", 1)[0]] = value
    for name, value in members.items():
        if _ascii_lower(name) == wanted:
            return value
    return None


def _names_wgs84(value: object) -> bool:
    if not isinstance(value, str):
        return False
    name = value.split("\x00", 1)[0].strip(_OUTER_SPACE)
    return _WGS84_NAME.fullmatch(_ascii_lower(name)) is not None


def _is_wgs84_code(value: object) -> bool:
    if isinstance(value, str):
        return value.strip(_OUTER_SPACE) in {str(code) for code in _WGS84_CODES}
    return type(value) in (int, float) and value in _WGS84_CODES


def _is_object(value: object) -> bool:
    # json.loads below hands back an object as a list of pairs.
    return isinstance(value, list) and all(isinstance(pair, tuple) for pair in value)


def _declares_wgs84(raw: bytes) -> bool:
    """Whether a ``crs`` object declares WGS 84, by the member GDAL would read
    for its type: ``name``, ``code`` or ``urn``."""
    try:
        crs = json.loads(raw, object_pairs_hook=list)
    except (ValueError, RecursionError) as exc:
        raise _Unreadable from exc
    kind = _member(crs, b"type")
    properties = _member(crs, b"properties")
    if not isinstance(kind, str) or not _is_object(properties):
        return False
    kind_name = _ascii_lower(kind.split("\x00", 1)[0])
    if kind_name.startswith(b"name"):
        return _names_wgs84(_member(properties, b"name"))
    if kind_name.startswith(b"epsg"):
        return _is_wgs84_code(_member(properties, b"code"))
    if kind_name == b"ogc":
        return _names_wgs84(_member(properties, b"urn"))
    return False


def _string_declares_wgs84(raw: bytes) -> bool:
    """The same for a ``crs`` given as a bare string, quotes included."""
    body = raw[1:-1]
    if b'"' in body:
        return False
    try:
        return _names_wgs84(json.loads(b'"' + body + b'"'))
    except ValueError:
        return False


def _string_end(data: bytes, pos: int, quote: int) -> int:
    """Where the string body starting at ``pos`` stops: at its closing quote,
    at the end of ``data``, or at a backslash whose pair is still to come."""
    match = _STRING_BODY[quote].match(data, pos)
    return match.end() if match else pos


# How much of the text before a token is kept to read the member name in
# front of an object; a longer name is not read and the object is followed.
_HISTORY_BYTES = 1024


class _RootScan:
    """One pass over a JSON document, keeping only its root ``crs`` members
    and those of a root member's object that GDAL may read as a layer.

    GDAL reads a layer from an object below the root, named by the member
    that holds it, and takes the ``crs`` of that object. ``layer_name`` is the
    layer ogrinfo reported; None follows every such object.

    ``stop`` is the offset past which no ``crs`` name can start. The pass is
    done when it gets there with no member half read, or when the root object
    closes first.
    """

    def __init__(self, stop: int, layer_name: str | None = None) -> None:
        self.stop = stop
        self.layer_name = layer_name
        # Whether the object being read at depth 2 is a root member's value
        # that may be the layer.
        self.layer_object = False
        self.history = b""
        # Whether each such object's ``crs`` declares a CRS other than WGS 84.
        self.nested: list[bool] = []
        self.capture_depth = 1
        self.offset = 0
        self.depth = 0
        self.done = False
        self.open_quote = 0
        self.carry = b""
        # Member name as GDAL holds it -> whether its value declares a CRS
        # other than WGS 84.
        self.declared: dict[bytes, bool] = {}
        self.capture_key: bytes | None = None
        self.capture = bytearray()
        self.capture_from = 0

    def feed(self, chunk: bytes) -> None:
        data = self.carry + chunk
        consumed = self._consume(data)
        if self.capture_key is not None:
            self.capture += data[self.capture_from : consumed]
            self.capture_from = 0
        self.carry = data[consumed:]
        self.history = (self.history + data[:consumed])[-_HISTORY_BYTES:]
        self.offset += consumed
        if self.offset >= self.stop and self.capture_key is None:
            self.done = True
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
        stop = self.stop - self.offset
        for match in _TOKEN.finditer(data, pos):
            start, end = match.span()
            if start >= stop and self.capture_key is None:
                self.done = True
                break
            first = data[start]
            if first in _QUOTES:
                resume = self._strings(data, start, end)
                if resume is not None:
                    return resume
            elif first == 0x7B:
                self._open_object(data, start)
            elif first == 0x7D:
                self._close_object(data, end)
                if self.done:
                    break
            elif first == 0x2F:
                # JSON has no slash outside a string. GDAL starts a comment
                # at one, and a comment's text can't be told from structure.
                raise _Unreadable
            else:
                if self.depth == 1:
                    self.layer_object = False
                self.depth += data.count(b"[", start, end)
                self.depth -= data.count(b"]", start, end)
                if self.depth < 1:
                    raise _Unreadable
        return len(data)

    def _strings(self, data: bytes, start: int, end: int) -> int | None:
        """Take a string token; return an offset when more bytes are needed."""
        if end - start == 1:
            return self._cut_string(data, start)
        if self._reads_members() and _CRS_NAME.search(data, start, end):
            for string in _STRING.finditer(data, start, end):
                resume = self._root_string(data, *string.span())
                if resume is not None:
                    return resume
        return None

    def _close_object(self, data: bytes, end: int) -> None:
        self.depth -= 1
        if self.depth == 0:
            self.done = True
        elif self.depth == self.capture_depth and self.capture_key is not None:
            self.capture += data[self.capture_from : end]
            if len(self.capture) > _CRS_MEMBER_MAX_BYTES:
                raise _Unreadable
            self._note(self.capture_key, not _declares_wgs84(bytes(self.capture)))
            self.capture_key = None
            self.capture.clear()
        if self.depth == 1:
            self.layer_object = False

    def _open_object(self, data: bytes, start: int) -> None:
        if self.depth == 1:
            context = (
                data[start - _HISTORY_BYTES : start]
                if start >= _HISTORY_BYTES
                else self.history + data[:start]
            )
            self.layer_object = self.capture_key is None and self._is_layer(context)
        self.depth += 1

    def _reads_members(self) -> bool:
        return self.depth == 1 or (self.depth == 2 and self.layer_object)

    def _note(self, key: bytes, other: bool) -> None:
        if self.depth == 1:
            self.declared[key] = other
        else:
            self.nested.append(other)

    def _is_layer(self, context: bytes) -> bool:
        """Whether the object opening after ``context`` is the value of a root
        member that may be the layer: one named ``layer_name``, or any when
        the name is unknown or can't be read."""
        if self.layer_name is None:
            return True
        before = context.rstrip()
        if not before.endswith(b":"):
            return True
        before = before[:-1].rstrip()
        quote = before[-1:]
        if quote not in (b'"', b"'"):
            return True
        body = before[:-1]
        at = len(body)
        while (at := body.rfind(quote, 0, at)) != -1:
            slashes = len(body[:at]) - len(body[:at].rstrip(b"\\"))
            if slashes % 2 == 0:
                break
        if at == -1:
            return True
        try:
            name = json.loads(b'"' + body[at + 1 :] + b'"')
        except ValueError:
            return True
        return name.split("\x00", 1)[0] == self.layer_name

    def _open_root(self, data: bytes) -> int:
        """Enter the root object when ``data`` reaches it; return the offset
        to resume at."""
        if len(data) < len(_BOM) and _BOM.startswith(data):
            return 0
        text = data.removeprefix(_BOM).lstrip()
        held = len(data) - len(text)
        body = text
        for prolog in _PROLOGS:
            if text.startswith(prolog):
                body = text[len(prolog) :]
            elif prolog.startswith(text):
                return held
        if body[:1] == b"{":
            self.depth = 1
            return len(data) - len(body) + 1
        if not body:
            return held
        # GDAL opens a JSON object, bare or in one of the wrappers, and
        # nothing else, so there is no CRS member to find.
        self.done = True
        return len(data)

    def _cut_string(self, data: bytes, start: int) -> int:
        if self._reads_members() and (
            len(data) - start < _CRS_NAME_MAX_BYTES or _CRS_NAME.match(data, start)
        ):
            return start
        # Not the member name looked for, so only its end matters.
        self.open_quote = data[start]
        return _string_end(data, start + 1, self.open_quote)

    def _root_string(self, data: bytes, start: int, end: int) -> int | None:
        """Note a root ``crs`` member; return an offset when more bytes are needed."""
        name = _CRS_NAME.match(data, start, end)
        if name is None:
            return None
        if end - start > _CRS_MEMBER_MAX_BYTES:
            raise _Unreadable
        follows = _MEMBER_VALUE.match(data, end)
        if follows is None or follows.group(2) is None:
            return start
        if follows.group(2) == b"/":
            # A comment between the name and its value, to GDAL.
            raise _Unreadable
        if follows.group(1) is None:
            return None
        key = json.loads(b'"' + name.group(2) + b'"').encode()
        at = follows.start(2)
        if follows.group(2) == b"{":
            self.capture_key = key
            self.capture_from = at
            self.capture_depth = self.depth
            return None
        other = self._scalar_declares_other(data, at)
        if other is None:
            return start
        self._note(key, other)
        return None

    @staticmethod
    def _scalar_declares_other(data: bytes, at: int) -> bool | None:
        """Whether a ``crs`` value that is no object declares another CRS:
        ``null`` declares none, a string may name WGS 84, anything else is a
        declaration GDAL can't use. None when more bytes are needed."""
        if data[at] in _QUOTES:
            string = _STRING.match(data, at)
            if string is None:
                return None
            return not _string_declares_wgs84(string.group())
        if data[at] != 0x6E:
            return True
        null = _NULL.match(data, at)
        if null is None:
            return None if b"null".startswith(data[at:]) else True
        if null.group(1):
            return False
        return None if null.end() == len(data) else True

    def answer(self) -> bool:
        return any(self.nested) or next(iter(self.declared.values()), False)


def _check(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise CrsScanTimedOut


def _last_crs_name_end(chunks: Iterator[bytes], deadline: float) -> int:
    """The offset just past the last text that could be a ``crs`` member
    name, or 0 when the document holds none."""
    last = offset = 0
    tail = b""
    for chunk in chunks:
        _check(deadline)
        data = tail + chunk
        lowered = data.lower()
        # Every spelling holds the three letters together or a \u00 escape,
        # so most chunks are cleared without running the pattern.
        if b"crs" in lowered or b"\\u00" in lowered:
            for match in _CRS_NAME.finditer(data):
                last = offset + match.end()
        tail = data[1 - _CRS_NAME_MAX_BYTES :]
        offset += len(data) - len(tail)
    return last


def _declares_other(
    read: Chunks, deadline: float, layer_name: str | None = None
) -> bool:
    """Whether the document ``read`` yields declares, at its root, a CRS
    other than WGS 84.

    ``read`` is called at most twice and must yield the same bytes each time.
    """
    last = _last_crs_name_end(read(), deadline)
    if not last:
        return False
    scan = _RootScan(last, layer_name)
    try:
        for chunk in read():
            _check(deadline)
            scan.feed(chunk)
            if scan.done:
                return scan.answer()
        raise _Unreadable
    except _Unreadable:
        # GDAL opened this file, so a document that cannot be followed here
        # is one whose CRS member cannot be ruled out.
        return True


def _file_chunks(file_path: str) -> Iterator[bytes]:
    with open(file_path, "rb") as stream:
        while chunk := stream.read(_CHUNK_BYTES):
            yield chunk


def _member_chunks(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, budget: ScanBudget | None
) -> Iterator[bytes]:
    with member_read_errors(info.filename), archive.open(info) as member:
        while chunk := member.read(_CHUNK_BYTES):
            if budget is not None:
                budget.spend(len(chunk), info.filename)
            yield chunk


def _member_reader(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, budget: ScanBudget
) -> Chunks:
    """The member's chunks, charged to ``budget`` on the first read only."""
    budgets = iter((budget,))
    return lambda: _member_chunks(archive, info, next(budgets, None))


def declares_other_crs(
    file_path: str, deadline: float, layer_name: str | None = None
) -> bool:
    """Whether a GeoJSON upload's root ``crs`` member, or that of the object
    below the root that holds layer ``layer_name`` (any such object when None),
    declares anything but WGS 84 longitude and latitude.

    True for a ``link`` or ``url``, a name or code that is not one of the
    listed spellings of WGS 84, and a member of any other shape. False for a
    listed spelling, for ``null`` and for a file with no such member.

    For a file GDAL has opened as GeoJSON, top level or in a zip. A zip is
    held to ``validate_zip_safety`` first. Each member's first read is charged
    to one decompression budget for the archive, and its second read stops
    within the bytes the first one covered. Any member with such a CRS answers
    for the archive. A document that cannot be followed as far as its last
    ``crs`` name answers True, so an unreadable declaration is never taken as
    WGS 84.

    Raises:
        CrsScanTimedOut: when ``deadline``, a ``time.monotonic()`` value,
            passes before the answer is known.
    """
    if not file_path.lower().endswith(".zip"):
        return _declares_other(lambda: _file_chunks(file_path), deadline, layer_name)

    validate_zip_safety(file_path)
    budget = ScanBudget(MAX_DECOMPRESSED_BYTES)
    found = False
    with zipfile.ZipFile(file_path, "r") as archive:
        for info in archive.infolist():
            if not info.is_dir():
                found |= _declares_other(
                    _member_reader(archive, info, budget), deadline, layer_name
                )
    return found


_scan_turn: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None


async def _scan_in_turn(
    file_path: str, layer_name: str | None, deadline: float
) -> bool:
    """``declares_other_crs`` in a thread, one file at a time per process.

    A scan holds the interpreter lock the event loop runs under, so scans side
    by side would starve every other request. The wait for a turn is on the
    event loop and counts against the scan's deadline. A cancelled caller
    keeps its turn until its thread is done.
    """
    global _scan_turn
    loop = asyncio.get_running_loop()
    if _scan_turn is None or _scan_turn[0] is not loop:
        # A lock belongs to the loop that first waits on it.
        _scan_turn = (loop, asyncio.Lock())
    turn = _scan_turn[1]
    try:
        await asyncio.wait_for(turn.acquire(), deadline - time.monotonic())
    except TimeoutError as exc:
        raise CrsScanTurnTimedOut from exc
    try:
        return await run_in_thread_draining(
            declares_other_crs, file_path, deadline, layer_name
        )
    finally:
        turn.release()


def unresolved_from_report(info: OgrinfoResult) -> bool | None:
    """None means GDAL may have silently substituted WGS 84 and a scan is needed."""
    if (
        info.get("driver") != "GeoJSON"
        or info.get("geometry_type") is None
        or info.get("srid") not in GEOJSON_FALLBACK_SRIDS
    ):
        return False
    if (
        "crs_id" in info
        and info.get("srid") is None
        and not _names_wgs84(info["crs_id"])
    ):
        return True
    return None


async def check_sibling_crs(
    file_path: str, info: OgrinfoResult, started: float
) -> None:
    """Use the selected layer's remaining time for at most one ambiguous GeoJSON sibling."""
    if info.get("driver") != "GeoJSON":
        return
    for name, required in info.get("layer_crs_required", {}).items():
        if required is None:
            try:
                info["layer_crs_required"][name] = await _scan_in_turn(
                    file_path, name or None, started + CRS_SCAN_TIMEOUT_SECONDS
                )
            except CrsScanTimedOut:
                # Keep the selected layer usable even when this one remains unchecked.
                pass
            break


async def flag_unresolved_crs(file_path: str, info: OgrinfoResult) -> OgrinfoResult:
    """Report a GeoJSON CRS that GDAL could not resolve as unknown.

    GDAL answers WGS 84, or no EPSG code, for a declared CRS it cannot use: a
    ``link`` it may not fetch, a name it doesn't know, a CRS with no EPSG
    code. When ogrinfo gave one of those answers and the file declares
    anything but WGS 84, or ogrinfo's JSON report gives the layer a CRS with
    no EPSG code and a ``crs_id`` other than OGC CRS84 or CRS84h, the layer
    gets ``srid`` None and
    ``crs_unresolved`` True, so no caller takes the fallback for the file's
    CRS. An answer GDAL resolved to another CRS is trusted. ``info`` is
    ogrinfo's reading of ``file_path``.

    Raises:
        IngestionError: when the file's turn and its scan together take
            longer than ``CRS_SCAN_TIMEOUT_SECONDS``, as an ogrinfo timeout
            does. Its message says which of the two ran out.
    """
    unresolved = unresolved_from_report(info)
    if unresolved is not None:
        if unresolved:
            info["crs_unresolved"] = True
        return info
    try:
        deadline = time.monotonic() + CRS_SCAN_TIMEOUT_SECONDS
        unresolved = await _scan_in_turn(
            file_path, info.get("layer_name") or None, deadline
        )
    except CrsScanTimedOut as exc:
        # Imported here because that module imports this one.
        from app.processing.ingest.ogr import IngestionError

        if isinstance(exc, CrsScanTurnTimedOut):
            # This file was never opened, so the message is about the wait.
            raise IngestionError(
                f"Timed out after {CRS_SCAN_TIMEOUT_SECONDS}s waiting for another "
                "file's CRS to be read; the server was busy, try again"
            ) from exc
        raise IngestionError(
            f"Reading the file's CRS timed out after {CRS_SCAN_TIMEOUT_SECONDS}s; "
            "the file is too slow to read"
        ) from exc
    if unresolved:
        info["srid"] = None
        info["crs_unresolved"] = True
    return info
