from collections.abc import Iterable
import hashlib
import json
import math
import re
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException, Request, status

from app.core.public_urls import get_env_public_api_url, join_public_url

_LANGUAGE_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_DCAT_ROUTE_SEGMENTS = {"dcat", "dcat-us", "geodcat-ap"}


def standards_api_path(path: str, *, root_path: str = "") -> str | None:
    """Return a normalized standards API path, or ``None`` for native APIs.

    DCAT exports live below the native ``/datasets`` router, both as catalog
    feeds (``/datasets/dcat``) and record exports
    (``/datasets/{id}/dcat``).  Keeping this classifier shared prevents the
    error, CORS, and OpenAPI contracts from drifting for those nested routes.
    """
    normalized_root = root_path.rstrip("/")
    if normalized_root and path.startswith(normalized_root):
        path = path[len(normalized_root) :] or "/"

    if path in ("/", "/conformance"):
        return path
    if path == "/collections" or path.startswith("/collections/"):
        return path
    if path == "/stac" or path.startswith("/stac/"):
        return path

    segments = [segment for segment in path.split("/") if segment]
    if len(segments) >= 2 and segments[0] == "datasets":
        if segments[1] in _DCAT_ROUTE_SEGMENTS:
            return path
        if len(segments) >= 3 and segments[2] in _DCAT_ROUTE_SEGMENTS:
            return path
    return None


def build_url(
    path: str,
    request: Request | None = None,
    *,
    base_url: str | None = None,
) -> str:
    """Build an absolute API URL for OGC and distribution links."""
    resolved_base = base_url or get_env_public_api_url(request=request)
    return join_public_url(resolved_base, path)


def parse_accept_languages(request: Request) -> list[str]:
    """Return accepted language tags in quality and header order.

    Standards endpoints use it to negotiate any language for which a record has
    stored localized metadata.
    """
    header = request.headers.get("accept-language", "")
    entries: list[tuple[float, int, str]] = []
    for order, raw_part in enumerate(header.split(",")):
        pieces = [piece.strip() for piece in raw_part.split(";") if piece.strip()]
        if not pieces:
            continue
        language = pieces[0].replace("_", "-")
        if language == "*":
            continue
        quality = 1.0
        for parameter in pieces[1:]:
            key, separator, value = parameter.partition("=")
            if separator and key.strip().lower() == "q":
                try:
                    quality = float(value.strip())
                except ValueError:
                    quality = 0.0
        if not math.isfinite(quality) or quality <= 0 or quality > 1:
            continue
        normalized = normalize_language_tag(language)
        if normalized is not None:
            entries.append((quality, order, normalized))
    entries.sort(key=lambda item: (-item[0], item[1]))
    return [language for _, _, language in entries]


def normalize_language_tag(
    language: str | None, fallback: str | None = None
) -> str | None:
    """Normalize a stored language value for standards response headers."""
    if language is None:
        return fallback

    tag = language.strip().replace("_", "-")
    if not tag or not _LANGUAGE_TAG_RE.fullmatch(tag):
        return fallback

    parts = [part for part in tag.split("-") if part]
    if not parts:
        return fallback

    normalized = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            normalized.append(part.title())
        elif (len(part) == 2 and part.isalpha()) or (len(part) == 3 and part.isdigit()):
            normalized.append(part.upper())
        else:
            normalized.append(part.lower())
    return "-".join(normalized)


def content_language_for_record_languages(
    languages: list[str | None],
    *,
    fallback: str | None = "en",
) -> str | None:
    """Return a truthful Content-Language value for serialized OGC records.

    OGC record content is currently single-language metadata. A collection page
    gets a header only when the serialized records are homogeneous; mixed pages
    omit the header instead of advertising the request's preferred language.
    """
    normalized = {
        tag
        for tag in (normalize_language_tag(language) for language in languages)
        if tag is not None
    }
    if not normalized:
        return fallback
    if len(normalized) == 1:
        return next(iter(normalized))
    return None


# Proxies hold all response headers in one buffer, 4 or 8 KB by default in
# nginx. A page has a handful of links, so this bound keeps the header a few KB;
# a longer link (a GET URL carrying a long filter) stays in the JSON body only.
_LINK_HEADER_MAX_LINK_BYTES = 1024


def link_header_value(links: Iterable[object]) -> str | None:
    """Serialize body links as an RFC 8288 ``Link`` header value.

    Standards responses already carry typed links in their JSON bodies.  This
    helper keeps HTTP navigation aligned with those bodies without making
    callers depend on a particular Pydantic link model. Links that need a
    method other than GET, and links longer than
    ``_LINK_HEADER_MAX_LINK_BYTES``, appear only in the body.
    """

    values: list[str] = []
    for link in links:
        if isinstance(link, dict):
            href = link.get("href")
            rel = link.get("rel")
            media_type = link.get("type")
            method = link.get("method")
        else:
            href = getattr(link, "href", None)
            rel = getattr(link, "rel", None)
            media_type = getattr(link, "type", None)
            method = getattr(link, "method", None)

        if not isinstance(href, str) or not isinstance(rel, str):
            continue
        # A header link can only say "GET this URL"; a POST link's body
        # cannot be expressed there.
        if method is not None and str(method).upper() != "GET":
            continue

        # hrefs are generated by build_url/urlencode.  Encode angle brackets
        # defensively because they delimit a URI reference in RFC 8288.
        safe_href = href.replace("<", "%3C").replace(">", "%3E")
        safe_rel = rel.replace("\\", "\\\\").replace('"', '\\"')
        value = f'<{safe_href}>; rel="{safe_rel}"'
        if isinstance(media_type, str):
            safe_type = media_type.replace("\\", "\\\\").replace('"', '\\"')
            value += f'; type="{safe_type}"'
        if len(value.encode()) > _LINK_HEADER_MAX_LINK_BYTES:
            continue
        values.append(value)

    return ", ".join(values) if values else None


_ITEMS_ETAG_EXCLUDED_PARAMS = frozenset({"api_key", "limit", "offset", "startindex"})


def _items_revision(dataset) -> list:
    return [
        str(dataset.id),
        dataset.current_version,
        dataset.tile_cache_version,
        dataset.data_revision,
        dataset.table_name,
        dataset.geometry_type,
        dataset.feature_count,
    ]


def items_count_key(request: Request, dataset, tenant_id) -> bytes:
    """Key a managed dataset's filtered total independently of the page."""
    params = [
        (k, v)
        for k, v in request.query_params.items()
        if k not in _ITEMS_ETAG_EXCLUDED_PARAMS and k != "after_gid"
    ]
    material = json.dumps([str(tenant_id), *_items_revision(dataset), sorted(params)])
    return hashlib.sha256(material.encode()).digest()


def items_validator_headers(
    request: Request,
    dataset,
    *,
    base_url: str,
    limit: int,
    offset: int,
    after_gid: int | None,
    carries_credentials: bool,
    sorted_page: bool = False,
) -> dict[str, str]:
    """ETag, Cache-Control and Vary for an OGC items page.

    The tag is weak because the gzip middleware re-encodes the body. It covers
    the dataset's write counters and the row fields the page is built from, the
    page window, every other query parameter and the base URL of the links. The
    body does not vary by caller once access is granted, so no identity enters
    the tag; ``Vary`` keeps a shared cache from replaying one credential's
    response to another. Sort and count markers prevent revalidation of a
    page in id order or with an estimated total under the same parameters.
    """
    # Original order, so repeated parameters whose last value wins never
    # collide two different pages.
    params = [
        (k, v)
        for k, v in request.query_params.multi_items()
        if k not in _ITEMS_ETAG_EXCLUDED_PARAMS
    ]
    material = json.dumps(
        [
            *_items_revision(dataset),
            # The links' own base, which carries the desktop entry's path there.
            build_url("/", base_url=base_url),
            limit,
            offset,
            after_gid,
            params,
            *(["sorted"] if sorted_page else []),
            *(["exact"] if params or dataset.feature_count is None else []),
        ],
        separators=(",", ":"),
    )
    digest = hashlib.sha256(material.encode()).hexdigest()[:32]
    return {
        "ETag": f'W/"{digest}"',
        "Cache-Control": "private, no-cache" if carries_credentials else "no-cache",
        "Vary": "Authorization, X-Api-Key",
    }


# RFC 3339 date-time as required by STAC and OGC API Features: full date + time with a
# Z or numeric UTC offset. The shared parse_ogc_datetime is deliberately more
# lenient (day-granular, bare dates), so callers validate syntax first.
_RFC3339_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt](?:[01]\d|2[0-3]):[0-5]\d:\d{2}(\.\d+)?([Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)$"
)


_FULL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# RFC 3339 allows year 0000 and Python dates start at year 1. Year 0000 is
# parsed as year 0004, also a leap year, then moved back the 1461 days between.
_YEAR_ZERO_STANDIN = "0004"
_YEAR_ZERO_SHIFT = timedelta(days=1461)


def _utc_position(parsed: datetime, year_zero: bool) -> timedelta:
    """Time from 0001-01-01T00:00Z to ``parsed``, negative before it."""
    position = parsed.replace(tzinfo=None) - datetime.min - parsed.utcoffset()
    return position - _YEAR_ZERO_SHIFT if year_zero else position


def validate_rfc3339_datetime(datetime_str: str, *, allow_date: bool = False) -> str:
    """Enforce the strict RFC 3339 datetime syntax, returning a normalized
    value (empty open-interval ends become ``..``) for the shared parser.

    ``allow_date`` also accepts a bare RFC 3339 full-date as an endpoint.
    """

    def _end_of_day(midnight: tuple[timedelta, Decimal]) -> tuple[timedelta, Decimal]:
        # A date end spans its day, so it sorts at the next midnight, before
        # any instant that begins that day.
        return midnight[0] + timedelta(days=1), Decimal(-2)

    def _parse_side(
        part: str, *, end: bool = False
    ) -> tuple[timedelta, Decimal] | None:
        if part in ("", ".."):
            return None
        sent = part
        bare_date = allow_date and bool(_FULL_DATE_RE.match(part))
        if bare_date:
            part += "T00:00:00Z"
        if not _RFC3339_DATETIME_RE.match(part):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid RFC 3339 datetime: {part!r}",
            )
        year_zero = part.startswith("0000")
        try:
            # RFC 3339 allows lowercase t/z and a leap second; fromisoformat
            # allows neither. Second 60 is read as 59.999999, with its own
            # fraction as the tie-break key, so it orders after every 59.x and
            # among other 60.x; whether the leap second really exists is not
            # checked.
            normalized = part.upper()
            if year_zero:
                normalized = _YEAR_ZERO_STANDIN + normalized[4:]
            leap = re.search(r"T\d{2}:\d{2}:60", normalized)
            if not leap:
                parsed = datetime.fromisoformat(normalized)
                result = _utc_position(parsed, year_zero), Decimal(-1)
                return _end_of_day(result) if bare_date and end else result
            fraction = re.search(r":60(\.\d+)", normalized)
            normalized = re.sub(r"(T\d{2}:\d{2}:)60(\.\d+)?", r"\g<1>59", normalized)
            parsed = datetime.fromisoformat(normalized).replace(microsecond=999999)
            tie_break = Decimal("0" + fraction.group(1)) if fraction else Decimal(0)
            return _utc_position(parsed, year_zero), tie_break
        except ValueError as e:
            # The stand-in year would name year 4 in the error.
            reason = repr(sent) if year_zero else str(e)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid RFC 3339 datetime: {reason}",
            )

    if "/" in datetime_str:
        parts = datetime_str.split("/")
        if len(parts) != 2:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid datetime interval: expected exactly one '/'",
            )
        start, end = _parse_side(parts[0]), _parse_side(parts[1], end=True)
        if start is None and end is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid datetime interval: both ends are open",
            )
        if start is not None and end is not None and start > end:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid datetime interval: start is after end",
            )
        return f"{parts[0] or '..'}/{parts[1] or '..'}"

    _parse_side(datetime_str)
    if datetime_str == "":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid datetime: value is empty",
        )
    if datetime_str == "..":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid datetime: '..' is only valid inside an interval",
        )
    return datetime_str
