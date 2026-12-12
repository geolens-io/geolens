"""Bounded, SSRF-safe reachability probes for remote dataset origins.

Distinct from ``probe.py``, which detects what KIND of service a URL is.
This module asks whether a pointer GeoLens already stored is still there,
via :func:`make_safe_client` (Rule 2's sanctioned door).

Answers in a 3-value vocabulary (``missing``/``inaccessible``/``healthy``),
not a boolean: a 401/403 (auth now required) must map to ``inaccessible``,
never ``missing``, or an operator is told to replace data that is still there.

:func:`probe_arcgis_origin` reads past the status code because ArcGIS reports
errors as an envelope inside an HTTP 200 body; every one is ``inaccessible``,
and ``error.code`` ``498``/``499`` is ``auth_required``.

``source_health_detail`` is persisted and served on ordinary dataset reads, so
it must never carry provider text, response bodies, or URLs (which may hold
signed query strings). It is always one member of :data:`DETAIL_CODES`, a
closed, checkable, translatable set.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from app.core.service_tokens import ServiceCredential, build_credential_header
from app.platform.security import (
    SSRFError,
    SSRFResolutionError,
    make_safe_client,
)

# ADR-002's stored source_health values; SOURCE_HEALTH_VALUES in
# app/platform/dataset_origin.py is the schema-facing spelling.
HEALTHY = "healthy"
MISSING = "missing"
INACCESSIBLE = "inaccessible"

PROBE_TIMEOUT_SECONDS = 10.0

# Bounds a hostile origin streaming an endless body; real STAC items run
# under 100 KB.
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024

# The closed detail vocabulary. Every value is GeoLens's own word for a class
# of outcome; none is derived from anything the origin sent us.
NOT_FOUND = "not_found"  # 404/410 on the probed resource
ITEM_WITHDRAWN = "item_withdrawn"  # the STAC item document is gone
UNAUTHORIZED = "unauthorized"  # 401/403 — access lost, not the resource
SERVER_ERROR = "server_error"  # 5xx
UNEXPECTED_STATUS = "unexpected_status"  # any other >= 400
TIMEOUT = "timeout"
NETWORK_ERROR = "network_error"  # connect failure, DNS, TLS, bad redirect chain
BLOCKED_BY_POLICY = "blocked_by_policy"  # SSRF validation refused the target
# Separate from UNAUTHORIZED, whose copy says the source "now requires"
# access, which is wrong for a service org-only since import (the common
# ArcGIS 499 case).
AUTH_REQUIRED = "auth_required"

DETAIL_CODES: frozenset[str] = frozenset(
    {
        NOT_FOUND,
        ITEM_WITHDRAWN,
        UNAUTHORIZED,
        SERVER_ERROR,
        UNEXPECTED_STATUS,
        TIMEOUT,
        NETWORK_ERROR,
        BLOCKED_BY_POLICY,
        AUTH_REQUIRED,
    }
)

# The two ways an origin can demand a credential we lack (ArcGIS's
# 200-wrapped error envelope, and a plain 401/403 from everything else), as
# one set for callers deciding whether to ask for a token.
AUTH_CHALLENGE_DETAILS: frozenset[str] = frozenset({UNAUTHORIZED, AUTH_REQUIRED})

# "The origin answered and the resource is gone." 404 and 410 only.
_GONE_STATUSES = frozenset({404, 410})
# "The origin answered and we are no longer allowed to look." Deliberately
# NOT gone: the resource may be entirely intact behind new authentication.
_DENIED_STATUSES = frozenset({401, 403})


@dataclass(frozen=True)
class OriginProbeResult:
    """Outcome of one origin probe, in ADR-002's health vocabulary."""

    health: str
    detail: str | None = None
    # False ONLY for a pre-flight SSRF policy block, which never puts a
    # packet on the wire and so must not overwrite a real earlier
    # ``last_checked_at``. A timeout/TLS failure still counts as contact.
    contacted: bool = True
    # Body was sub-400 but exceeded `max_bytes` and was never parsed. Not a
    # detail code: the persisted vocabulary is a wire contract every consumer
    # enumerates, and this is internal-only.
    oversized: bool = False

    @property
    def ok(self) -> bool:
        """True only for ``healthy`` — the boolean the VRT flow wants."""
        return self.health == HEALTHY


def _classify_failure(exc: BaseException, *, responded: bool) -> tuple[str, bool]:
    """Classify a transport failure into (detail code, contacted).

    ``SSRFResolutionError`` is an ``SSRFError`` is a ``ValueError`` — check
    the most specific class first. NXDOMAIN is a property of the origin
    (``network_error``); a policy refusal is a property of GeoLens
    (``blocked_by_policy``), and ``contacted`` reflects whether a response
    hop arrived before the refusal.
    """
    if isinstance(exc, SSRFResolutionError):
        return NETWORK_ERROR, responded
    if isinstance(exc, SSRFError):
        return BLOCKED_BY_POLICY, responded
    if isinstance(exc, httpx.TimeoutException):
        return TIMEOUT, True
    # The OUTER deadline can expire during DNS resolution, before any packet
    # goes out, so contact is whatever the response hook proved.
    if isinstance(exc, TimeoutError):
        return TIMEOUT, responded
    # Raised while CONSTRUCTING the request: a malformed stored URL never
    # puts a packet on the wire.
    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return NETWORK_ERROR, responded
    return NETWORK_ERROR, True


def _status_result(status_code: int) -> OriginProbeResult:
    if status_code < 400:
        return OriginProbeResult(HEALTHY)
    if status_code in _GONE_STATUSES:
        return OriginProbeResult(MISSING, NOT_FOUND)
    if status_code in _DENIED_STATUSES:
        return OriginProbeResult(INACCESSIBLE, UNAUTHORIZED)
    if status_code >= 500:
        return OriginProbeResult(INACCESSIBLE, SERVER_ERROR)
    return OriginProbeResult(INACCESSIBLE, UNEXPECTED_STATUS)


async def probe_remote_uri(
    uri: str, *, timeout: float = PROBE_TIMEOUT_SECONDS
) -> OriginProbeResult:
    """Probe *uri* without downloading its body.

    A ranged ``GET`` rather than ``HEAD``: a meaningful minority of origins
    reject ``HEAD`` with 405, which would reintroduce the ambiguity the
    three-value vocabulary exists to remove. Streaming plus the
    context-manager close bounds the body even if the range header is
    ignored.

    Takes no credential, deliberately: its one credentialed caller would be
    the STAC asset probe, which has to ask what Titiler will ask, an
    anonymous read.
    """
    # Records whether ANY response hop arrived, so a mid-chain policy refusal
    # (public origin redirecting to a blocked target) still counts as a
    # contact. First in the hook list so it runs before the revalidation hook
    # can raise.
    responded = False

    async def _mark_responded(_response: httpx.Response) -> None:
        nonlocal responded
        responded = True

    headers = {"Range": "bytes=0-0"}
    try:
        # Hard deadline around the WHOLE op: the guard transport resolves DNS
        # before httpx's phase timeouts apply, so a stalling resolver would
        # otherwise exceed the advertised bound. Doubled because this is a
        # backstop, not the primary bound.
        async with asyncio.timeout(timeout * 2):
            async with make_safe_client(timeout=timeout) as client:
                # Duck-typed clients in tests may not carry event_hooks, and
                # an AttributeError here would masquerade as a probe failure.
                if hasattr(client, "event_hooks"):
                    hooks = client.event_hooks
                    hooks["response"] = [
                        _mark_responded,
                        *hooks.get("response", []),
                    ]
                    client.event_hooks = hooks
                async with client.stream("GET", uri, headers=headers) as response:
                    status_code = response.status_code
    except (
        Exception
    ) as exc:  # broad: every transport failure means "could not determine"
        # Only the classification crosses this boundary. The exception itself
        # is never rendered: httpx puts the full request URL in its messages.
        detail, contacted = _classify_failure(exc, responded=responded)
        return OriginProbeResult(INACCESSIBLE, detail, contacted=contacted)

    return _status_result(status_code)


# ArcGIS reports errors as an envelope inside an HTTP 200, which a status-code
# probe reads as healthy. These two are refusals of the caller: 499 token
# required, 498 token rejected.
_ARCGIS_AUTH_ERROR_CODES = frozenset({498, 499})


def build_arcgis_count_query_url(layer_url: str, query_token: str | None = None) -> str:
    """The bounded count query for one FeatureServer layer.

    *query_token* is the pre-10.5.1 fallback only. On the header transport
    it is ``None``, so the returned URL carries no credential (it is logged
    at INFO by httpx, recorded by proxies, and echoed in error bodies).

    ``<layer>/query?where=1=1&returnCountOnly=true&f=json`` exercises the
    same QUERY operation ``build_gdal_source`` uses, so a probe that
    succeeds here means the worker's own read will too; a deployment can
    serve layer metadata while gating ``/query``. This is the one producer
    of that URL; ``enrich_arcgis_feature_counts`` and the health probe both
    call it.
    """
    # A stored origin_uri is provenance, not a curated endpoint — it may carry
    # a query, fragment, or trailing /query. Strip all three first (like
    # `normalize_arcgis_url`) so this doesn't compose `.../0?f=html/query?...`.
    clean = urlparse(layer_url)._replace(query="", fragment="").geturl().rstrip("/")
    if clean.lower().endswith("/query"):
        clean = clean[: -len("/query")].rstrip("/")
    params: dict[str, str] = {
        "where": "1=1",
        "returnCountOnly": "true",
        "f": "json",
    }
    if query_token:
        params["token"] = query_token
    return f"{clean}/query?{urlencode(params)}"


def build_capabilities_url(url: str) -> str:
    """Build a GetCapabilities URL, preserving existing query params.

    Every caller passes a ``url`` capped upstream, never a value read from a
    third-party response: the periodic health check passes
    ``origin_ref["url"]``, persisted from a probe/preview submission capped
    at 2048 chars (~350 fields of ``a=1&``). That is what makes
    ``# parse_qs: unbounded`` correct here, as in
    ``preview.py::_encode_url_for_gdal``. A ``max_num_fields`` bound would
    raise a ``ValueError`` that callers other than ``_header_auth_probe``
    don't expect, reaching the health-check route as a bare 500.
    """
    parsed = urlparse(url)
    existing_params = parse_qs(parsed.query)  # parse_qs: unbounded

    existing_params["service"] = ["WFS"]
    existing_params["request"] = ["GetCapabilities"]

    new_query = urlencode(
        {k: v[0] for k, v in existing_params.items()},
    )
    return urlunparse(parsed._replace(query=new_query))


async def probe_arcgis_origin(
    uri: str, *, timeout: float = PROBE_TIMEOUT_SECONDS
) -> OriginProbeResult:
    """Probe an ArcGIS FeatureServer layer and read its error envelope.

    Not ``probe_arcgis_service``, the import-time detector in
    ``adapters/arcgis.py``, which answers a different question with layer
    metadata.

    Reads the body, so it inherits ``fetch_json_document``'s size cap; an
    oversized sub-400 answer resolves in the origin's favour (see below).

    Probes ``<layer>/query`` (what the worker fetches), not the layer
    document: a deployment that serves layer metadata publicly but gates the
    query op would otherwise pass probing and fail on ingest.
    """
    try:
        target = build_arcgis_count_query_url(uri)
    except (ValueError, AttributeError):
        # Let the fetch classify a malformed stored URL, rather than raising
        # out of a handler that has already released its DB session.
        target = uri
    result, body, _final_url = await fetch_json_document(target, timeout=timeout)
    if result.oversized:
        # An ArcGIS auth envelope is a few hundred bytes, so an oversized
        # sub-400 body is not a refusal; calling it `inaccessible` would be
        # the false negative mirroring the false positive this probe closes.
        return OriginProbeResult(HEALTHY)
    if not result.ok:
        return result
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return result
    # No provider text: `source_health_detail` is served on every dataset
    # read, and the closed vocabulary is what keeps it leak-proof.
    code = error.get("code")
    if not isinstance(code, int):
        return OriginProbeResult(INACCESSIBLE, UNEXPECTED_STATUS)
    if code in _ARCGIS_AUTH_ERROR_CODES:
        return OriginProbeResult(INACCESSIBLE, AUTH_REQUIRED)
    if code in _DENIED_STATUSES:
        return OriginProbeResult(INACCESSIBLE, UNAUTHORIZED)
    # A removed service answers 404 here and a removed layer 400, the code a
    # malformed query gets, so none of them proves the data is `missing`.
    return OriginProbeResult(
        INACCESSIBLE, SERVER_ERROR if code >= 500 else UNEXPECTED_STATUS
    )


def service_probe_target(origin_ref: Any, origin_uri: str | None) -> str | None:
    """The URL a probe of a service origin should contact, or ``None``.

    Only ArcGIS's ``origin_uri`` (``<base>/<numeric id>``) addresses a real
    HTTP resource directly. WFS and OGC API address layers through a
    typename/collection parameter, so their enriched URI is a non-endpoint
    whose 404 would be a false verdict; those two probe the canonical
    service base instead (WFS via ``build_capabilities_url``, since many
    servers 4xx a bare base).

    No fallback to ``origin_uri`` on the WFS/OGC API branches: migration
    0036's legacy branch can leave ``url`` unset, and probing the
    non-endpoint would still be a false verdict. ``None`` means "nothing
    safe to probe".

    Shared by the health endpoint and the refresh door so both decide what
    to contact the same way. Takes the two stored columns rather than a
    ``Dataset`` to keep this module independent of the catalog ORM.
    """
    ref = origin_ref if isinstance(origin_ref, dict) else {}
    service_type = ref.get("service_type")
    if service_type in ("wfs", "ogcapi_features"):
        target = ref.get("url")
        if target and service_type == "wfs":
            target = build_capabilities_url(target)
    else:
        target = origin_uri or ref.get("url")
    return target or None


async def probe_service_origin(
    target: str, service_type: str | None, *, timeout: float = PROBE_TIMEOUT_SECONDS
) -> OriginProbeResult:
    """Probe a service origin with the probe its service type needs.

    One place decides which probe answers for which service, so the health
    endpoint and the refresh door cannot disagree about whether an ArcGIS
    200 was healthy.
    """
    if service_type == "arcgis_featureserver":
        return await probe_arcgis_origin(target, timeout=timeout)
    return await probe_remote_uri(target, timeout=timeout)


# "Too big to parse" and "not JSON" say different things about whether an
# ArcGIS auth envelope could have been in there (only the size case can be
# ruled out by arithmetic), so two constants, though the persisted health
# value and detail code are identical.
_UNREADABLE_DOCUMENT = OriginProbeResult(INACCESSIBLE, UNEXPECTED_STATUS)
_OVERSIZED_DOCUMENT = OriginProbeResult(INACCESSIBLE, UNEXPECTED_STATUS, oversized=True)


async def fetch_json_document(
    uri: str,
    *,
    method: str = "GET",
    json_body: Any | None = None,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    credential: ServiceCredential | None = None,
) -> tuple[OriginProbeResult, Any | None, str]:
    """Fetch *uri* and return its verdict, its parsed body, and its final URL.

    Like :func:`probe_remote_uri` but keeps the body, for a re-resolved STAC
    item document that names where its assets live now. Goes through
    :func:`make_safe_client` like everything else here, so the SSRF contract
    has one place to rot.

    Body is returned ONLY for a sub-400 response that parses as JSON inside
    ``max_bytes``; otherwise ``None`` plus ``unexpected_status`` (the closed
    vocabulary, since ``source_health_detail`` is persisted and served).

    The third element is the URL the document actually CAME from, after any
    redirect: STAC hrefs are legally relative, so resolving them against the
    requested URL instead would point a redirected catalog's assets at the
    wrong host. The SSRF transport restores the hostname after each
    pinned hop, so this is never the pinned IP.

    ``credential`` arrives already bound to its service format. Its header is
    composed here rather than passed in finished, so
    ``build_credential_header`` stays the only producer of one, and declared
    to the client so a 302 cannot carry it to the origin the Location names.
    """
    responded = False
    final_url = uri

    async def _mark_responded(_response: httpx.Response) -> None:
        nonlocal responded
        responded = True

    headers = {"Accept": "application/geo+json, application/json"}
    pair: tuple[str, str] | None = None
    if credential is not None:
        pair = build_credential_header(credential)
        if pair is not None:
            headers[pair[0]] = pair[1]
    raw = bytearray()
    try:
        # The same doubled hard deadline probe_remote_uri takes, and for the
        # same reason: httpx's phase timeouts do not cover the guard
        # transport's DNS resolution.
        async with asyncio.timeout(timeout * 2):
            async with make_safe_client(
                timeout=timeout, credential_header=None if pair is None else pair[0]
            ) as client:
                if hasattr(client, "event_hooks"):
                    hooks = client.event_hooks
                    hooks["response"] = [_mark_responded, *hooks.get("response", [])]
                    client.event_hooks = hooks
                async with client.stream(
                    method,
                    uri,
                    json=json_body,
                    headers=headers,
                ) as response:
                    status_code = response.status_code
                    final_url = str(response.url)
                    if status_code < 400:
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw) > max_bytes:
                                # Leaving the context manager closes the
                                # response, so nothing keeps arriving.
                                return _OVERSIZED_DOCUMENT, None, final_url
    except (
        Exception
    ) as exc:  # broad: every transport failure means "could not determine"
        detail, contacted = _classify_failure(exc, responded=responded)
        return (
            OriginProbeResult(INACCESSIBLE, detail, contacted=contacted),
            None,
            final_url,
        )

    result = _status_result(status_code)
    if not result.ok:
        return result, None, final_url
    try:
        return result, json.loads(raw), final_url
    except (ValueError, RecursionError):
        # Not folded into the transport handler above: a non-JSON body is
        # not a transport failure. A JSON depth bomb well under `max_bytes`
        # (300k nested `[` is ~600 KB) raises `RecursionError`, which would
        # otherwise go unclassified and 500 `GET /datasets/{id}/health`.
        return _UNREADABLE_DOCUMENT, None, final_url


async def remote_asset_exists(asset_uri: str) -> bool:
    """Boolean form of :func:`probe_remote_uri`, for the VRT member flow.

    Remote STAC assets are deliberately not passed to the configured object
    storage provider: the safe client pins validated public IPs and
    revalidates redirects, which no storage backend does for an arbitrary
    HTTP(S) href.
    """
    return (await probe_remote_uri(asset_uri)).ok
