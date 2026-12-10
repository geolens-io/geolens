"""FastAPI tile endpoint serving vector tiles via PostGIS ST_AsMVT."""

import asyncio
import functools
import gzip
import math
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal, NamedTuple, NoReturn, TypeVar
from urllib.parse import parse_qs, quote, urlencode

import httpx
import structlog
from cachetools import LRUCache, TTLCache
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from sqlalchemy import Text, cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.db.read_snapshot import read_committed_session
from app.core.url_redaction import redact_exception_text
from app.core.geo import extent_lon_span, extent_to_span_bbox, raster_crs_facts
from app.core.identity import Identity, IdentitySnapshot
from app.core.raster_bands import is_palette_raster
from app.core.record_types import RASTER_FAMILY_RECORD_TYPES, capabilities
from app.core.tile_scope import (
    TILE_PUBLICATION_VERSION_PARAM,
    tile_template_params,
    vector_tile_template,
)
from app.modules.auth.dependencies import (
    capability_declined,
    get_optional_user,
    get_optional_user_fail_open,
    reject_unresolvable_credentials,
)
from app.core.config import settings
from app.core.dependencies import get_db
from app.modules.embed_tokens.service import (
    AcceptedEmbedToken,
    accepted_embed_token,
    embed_token_still_admits,
    validate_embed_token_access,
)
from app.platform.binary_response import binary_response
from app.platform.cache.provider import (
    get_tile_cache,
    register_table_invalidation_listener,
)
from app.platform.cache.scope import is_publicly_cacheable, public_cache_control
from app.platform.extensions import (
    RecordAudienceQuery,
    get_billing_extensions,
    get_data_serving_extension,
    get_permission_extension,
    get_processing_port,
)
from app.platform.service_endpoints import MAX_QUERY_FIELDS
from app.platform.storage.raster_relay import is_relay_url
from app.platform.storage.titiler_url import build_titiler_cog_url
from app.processing.tiles import remote_sources
from app.processing.raster.models import RasterAsset
from app.core.db import release_connection
from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var
from app.core.tenancy import is_multi_tenant
from app.processing.tiles.admission import raster_render_slot, tile_render_slot
from app.processing.tiles import cluster_filter as cluster_filters
from app.processing.tiles.cache_key import (
    generation_table_key as _generation_table_key,
    tile_cache_entry,
    tile_cache_key,
)
from app.processing.tiles.public_access import (
    batch_caller_roles,
    capability_cache_scope,
    public_dataset_cache_scope,
)
from app.processing.tiles.pool import (
    TILE_POOL_ACQUIRE_TIMEOUT_SECONDS,
    get_tile_pool,
    set_tenant_role_for_tile_request,
)
from app.processing.tiles.responses import (
    _cached_tile_response,
    _empty_tile_headers as _empty_tile_headers,
    _if_none_match_satisfied as _if_none_match_satisfied,
    _serving_tile_headers,
    _tile_etag as _tile_etag,
    _tile_headers as _tile_headers,
    _tile_response,
    tile_busy_error,
    tile_unavailable_error,
)
from app.processing.tiles.service import (
    _TABLE_NAME_RE,
    get_cluster_tile,
    get_tile,
    parse_cols_param,
)
from app.platform.ratelimit import limiter
from app.processing.tiles.schemas import (
    RasterTileToken,
    TileTokenBatchRequest,
    TileTokenBatchResponse,
    VectorTileToken,
)
from app.processing.tiles.signing import (
    generate_tile_signature,
    round_expiry,
    verify_tile_signature,
)
from app.standards.ogc.errors import (
    ERROR_RESPONSES_PUBLIC,
    FORBIDDEN_RESPONSE,
    RATE_LIMIT_RESPONSE,
)

logger = structlog.stdlib.get_logger(__name__)

# Provider-neutral data-serving hooks. Community resolves a no-op extension;
# hosted deployments register their implementation through geolens.extensions.


def _get_tile_serving_controls(tenant_id: str):  # type: ignore[no-untyped-def]
    """Return the registered concurrency limiter and cache-policy override."""
    extension = get_data_serving_extension()
    return (
        extension.get_tile_concurrency_limiter(tenant_id),
        extension.get_tile_cache_control(),
    )


async def _emit_tile_usage_event(table_name: str) -> None:
    """Emit a tile-request usage event through the billing-import-free seam.

    Called after a successful vector or cluster tile serve in multi_tenant
    mode. Best-effort: errors are logged and swallowed.
    """
    if not is_multi_tenant():
        return
    tenant_id = current_tenant_var.get(None)
    if tenant_id is None:
        return
    for ext in get_billing_extensions():
        if not hasattr(ext, "on_usage_event"):
            continue
        try:
            await ext.on_usage_event(  # type: ignore[attr-defined]
                tenant_id=str(tenant_id),
                dimension="tile_requests",
                value=1,
                table_name=table_name,
            )
        except Exception:  # broad: billing hook failures must never fail a tile response; varied extension errors
            logger.warning(
                "tile usage event dispatch failed",
                ext=type(ext).__name__,
                table_name=table_name,
                exc_info=True,
            )


async def _check_cold_rehydrate(
    table_name: str,
    record_status: str,
    tenant_id: str,
) -> "Response | None":
    """Prepare a cold table through the provider-neutral serving seam.

    Returns None on the hot path (not cold / not multi-tenant / overlay
    hydrates inline), or a 202 JSON Response when an async rehydrate was
    enqueued. A cold-check failure is logged and returns None; it must never
    fail a tile response.
    """
    import json

    if record_status != "cold":
        return None

    if not is_multi_tenant():
        return None

    try:
        result = await get_data_serving_extension().prepare_table_for_read(
            table_name=table_name,
            tenant_id=tenant_id,
        )
    except Exception:  # broad: cold-check failure must NEVER fail a tile response
        logger.warning(
            "cold_rehydrate_check_failed",
            table_name=table_name,
            tenant_id=tenant_id,
            exc_info=True,
        )
        return None

    if result is None:
        return None

    if result.status == "warming":
        # Over the size gate: async rehydrate enqueued; the client polls.
        return Response(
            content=json.dumps({"status": "warming", "job_id": result.job_id}),
            status_code=202,
            media_type="application/json",
        )

    # status='hydrated': the sync rehydrate completed inline.
    return None


router = APIRouter(prefix="/tiles", tags=["Tiles"], responses=ERROR_RESPONSES_PUBLIC)

# `follow_redirects=True` is safe only while Titiler is internal-only (no
# `ports:` in docker-compose.yml) and every URL here is server-derived;
# otherwise this must move to `make_safe_client`.
_titiler_client = httpx.AsyncClient(
    timeout=httpx.Timeout(30.0, connect=10.0),
    # Idle keep-alive connections count toward Titiler's concurrency cap, so a
    # process never holds more than its raster slots.
    limits=httpx.Limits(
        max_connections=settings.tile_pool_max_size,
        max_keepalive_connections=settings.tile_pool_max_size,
    ),
    follow_redirects=True,
)
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _is_renderer_saturated(resp: httpx.Response) -> bool:
    """True for uvicorn's concurrency-limit 503, which has a plain-text body.

    Titiler's own 503s are JSON, so only the former means "busy, don't retry".
    """
    return resp.status_code == 503 and not resp.headers.get(
        "content-type", ""
    ).lower().startswith("application/json")


# In-memory TTL cache for dataset metadata: one DB read per TTL, not per tile.
_DATASET_CACHE_TTL = 60  # seconds

_NO_TILES_DETAIL = "This dataset has no tiles"


class _DatasetMeta(NamedTuple):
    """Plain data extracted from Dataset+Record for tile serving."""

    dataset_id: uuid.UUID
    record_id: uuid.UUID
    table_name: str
    visibility: str
    record_status: str
    created_by: uuid.UUID
    record_type: str
    geometry_type: str | None
    column_info: list
    tile_cache_ttl: int | None
    # Tile column allowlist (None / [] / list[str]).
    tile_columns: list[str] | None
    # The signed scope binds this, so it is as stale as the `record_status`
    # beside it and no staler.
    publication_version: int
    tile_cache_version: int
    updated_at: datetime
    # The tile cache's purge generation for the table, read before the row;
    # None when it could not be read.
    purge_generation: str | None = None
    # `_column_fingerprint` of the row, which the miss probe compares.
    column_fingerprint: str | None = None


# Bounded LRU so a long-lived tile worker cannot grow one entry per distinct
# table_name forever; the per-entry TTL still bounds staleness.
_dataset_cache: LRUCache[str, tuple[float, _DatasetMeta]] = LRUCache(maxsize=256)
# A threading.Lock is safe: cache reads and writes are synchronous, with no
# await inside the lock.
_dataset_cache_lock = threading.Lock()


def _evict_dataset_meta(table_name: str) -> None:
    """Drop every cached meta entry for a table name.

    This cache decides authorization: visibility, record_status, and
    created_by come from the snapshot, not a re-query. A freed table name is
    retired and `generate_table_name` collides against it, so a surviving
    entry can only describe its own dataset; eviction buys freshness, not the
    authorization boundary.

    Both key shapes are swept, bare ``table_name`` (single-tenant) and
    ``{tid}:{table_name}`` (multi-tenant), since a process can hold entries
    from before a mode transition.
    """
    suffix = f":{table_name}"
    with _dataset_cache_lock:
        stale = [
            key for key in _dataset_cache if key == table_name or key.endswith(suffix)
        ]
        for key in stale:
            _dataset_cache.pop(key, None)


register_table_invalidation_listener(_evict_dataset_meta)


def _evict_outdated_dataset_meta(
    table_name: str, version: int, column_fingerprint: str | None
) -> None:
    """Drop the table's cached meta entries the catalog row has moved past.

    That is an entry read below tile cache ``version`` or holding other column
    facts than ``column_fingerprint``; some writers change the columns without
    rolling the version. An entry a concurrent request already re-read to
    match the row stays, so misses racing on one outdated snapshot don't evict
    each other's re-read.
    """
    suffix = f":{table_name}"
    with _dataset_cache_lock:
        stale = [
            key
            for key, (_read_at, meta) in _dataset_cache.items()
            if (key == table_name or key.endswith(suffix))
            and (
                meta.tile_cache_version < version
                or meta.column_fingerprint != column_fingerprint
            )
        ]
        for key in stale:
            _dataset_cache.pop(key, None)


# Short-TTL cache for raster dataset/asset metadata. The whole row is cached,
# including visibility and record_status, so a dataset made private or
# unpublished is still served anonymously for up to the TTL. Keep it short.
_RASTER_META_CACHE_TTL = 60  # seconds, the same TTL as the vector cache


class _RasterMeta(NamedTuple):
    """Snapshot of raster dataset+record+asset fields for tile serving,
    including the mutable access-control fields; `_RASTER_META_CACHE_TTL`
    states the bounded-staleness tradeoff."""

    visibility: str
    record_status: str
    created_by: uuid.UUID
    record_type: str
    asset_uri: str
    storage_backend: str
    band_count: int | None
    dtype: str | None
    is_dem: bool | None
    band_info: list | None
    nodata: str | None
    tile_cache_version: int
    # The signed scope binds this, not `tile_cache_version` above.
    publication_version: int
    member_sources: dict
    # A mosaic that reaches someone one of its members hides from serves nobody.
    members_beyond_audience: bool = False


# Bounded LRU mirroring the vector `_dataset_cache`; an unbounded dict would
# hold one `_RasterMeta` per distinct raster for the life of the worker.
_raster_meta_cache: LRUCache[str, tuple[float, _RasterMeta]] = LRUCache(maxsize=256)
_raster_meta_cache_lock = threading.Lock()


_DTYPE_MAX = {
    "uint8": 255,
    "uint16": 65535,
    "uint32": 4294967295,
    "int8": 127,
    "int16": 32767,
    "int32": 2147483647,
    "float32": 1.0,
    "float64": 1.0,
}

_FLOAT_DTYPES = frozenset({"float32", "float64"})
# Signed integers have negative values the 0..max dtype rescale would clip, but
# only a single band gets the data range: multi-band signed imagery keeps the
# dtype rescale.
_SIGNED_INT_DTYPES = frozenset({"int8", "int16", "int32"})

# Set by raster_auth_check when the default rescale for a float or signed
# integer raster should come from the data range; the tile proxy reads
# statistics so that work sits behind the tile rate limit and is skipped when
# another stretch replaces it.
_DATA_RANGE_HEADER = "X-GeoLens-Data-Range-Default"

# Set when the raster carries a colour table. Its values are class ids, so the
# proxy sends them to the table unscaled unless a named colormap replaces it.
_PALETTE_HEADER = "X-GeoLens-Palette"

_WEB_MERCATOR_EQUATOR_RESOLUTION_M = 156543.03392804097
_DEFAULT_RASTER_MAXZOOM = 18
_MAX_RASTER_MAXZOOM = 22

# The canonical DEM nodata sentinel, for a DEM COG that declares none. Under
# terrainrgb an undeclared fill of -9999 encodes as an extreme elevation,
# spiking the DEM boundary; -9999 is below any real terrain.
_DEM_DEFAULT_NODATA = "-9999"

# Titiler's nearest default repeats rows and columns when the source grid isn't
# an integer multiple of the tile grid; a hillshade draws each repeat as a stripe.
_DEM_RESAMPLING_PARAMS = "resampling=bilinear&reproject=bilinear"


def _dem_nodata_param(recorded_nodata: str | None) -> str | None:
    """Resolve the Titiler ``nodata=`` value for a DEM terrainrgb tile.

    Prefers the dataset's recorded nodata (captured from the COG at ingest) and
    falls back to the canonical ``-9999`` sentinel. Returns ``None`` only for a
    non-numeric recorded value, where Titiler must rely on the COG's internal
    mask rather than an injected literal.
    """
    raw = (recorded_nodata or "").strip()
    candidate = raw if raw else _DEM_DEFAULT_NODATA
    try:
        value = float(candidate)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        # NaN/inf nodata is handled by the COG's internal mask, not a query param.
        return None
    # An integer literal when the value is integral (-9999, not -9999.0).
    if value.is_integer():
        return str(int(value))
    return repr(value)


def _positive_number(value: Any) -> float | None:
    try:
        number = abs(float(value))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _degrees_resolution_to_meters(
    x_degrees: float | None,
    y_degrees: float | None,
    bounds: list[float] | None,
) -> list[float]:
    """Approximate WGS84 pixel resolution in meters at the raster's latitude."""
    center_lat = 0.0
    if bounds and len(bounds) == 4:
        center_lat = (bounds[1] + bounds[3]) / 2
    lat_factor = 111_320.0
    lon_factor = lat_factor * max(math.cos(math.radians(center_lat)), 0.01)

    values: list[float] = []
    if x_degrees is not None:
        values.append(x_degrees * lon_factor)
    if y_degrees is not None:
        values.append(y_degrees * lat_factor)
    return values


def _native_resolution_meters(
    asset: RasterAsset | None,
    bounds: list[float] | None,
    *,
    lon_span: float | None = None,
) -> float | None:
    """Estimate native raster resolution in meters from stored COG metadata.

    ``lon_span`` is the extent's honest longitudinal width (``extent_lon_span``).
    ``bounds`` is deliberately the monotonic span bbox, which reads
    -180..180 for a seam-crossing extent, so the width has to arrive separately
    or a 10°-wide Pacific raster measures 360° and collapses its own maxzoom.
    """
    if asset is None:
        return None

    res_x = _positive_number(asset.res_x)
    res_y = _positive_number(asset.res_y)
    values: list[float] = []

    if res_x is not None or res_y is not None:
        # "is this resolution in degrees?" is not an EPSG equality
        # test -- 4269, 4258, 4979 and 9518 store degrees too, and reading those
        # as metres would pin maxzoom to the cap (ETOPO would get z22 instead of z7).
        facts = raster_crs_facts(asset)
        geographic = facts["crs_is_geographic"]
        if geographic:
            if facts["crs_has_degree_unit"] is not False:
                values.extend(_degrees_resolution_to_meters(res_x, res_y, bounds))
            # else: geographic with a non-degree angular unit (grads). Neither
            # metres nor degrees, so let the bounds estimate below take over.
        elif geographic is False:
            # Ingest normally stores COGs in metre-based CRSs. For an
            # unsupported projected CRS this still beats a universal z18.
            values.extend(v for v in (res_x, res_y) if v is not None)
        # else: the CRS class is unknown, so the resolution may be degrees or
        # metres; the bounds estimate below (or the default maxzoom) decides.

    if not values and bounds and len(bounds) == 4 and asset.width and asset.height:
        minx, miny, maxx, maxy = bounds
        span_x = _positive_number(lon_span if lon_span is not None else maxx - minx)
        span_y = _positive_number(maxy - miny)
        x_deg = span_x / asset.width if span_x else None
        y_deg = span_y / asset.height if span_y else None
        values.extend(_degrees_resolution_to_meters(x_deg, y_deg, bounds))

    return min(values) if values else None


def _raster_maxzoom_from_metadata(
    asset: RasterAsset | None,
    bounds: list[float] | None,
    *,
    lon_span: float | None = None,
) -> int:
    """Choose raster source maxzoom from native resolution, with legacy fallback."""
    resolution_m = _native_resolution_meters(asset, bounds, lon_span=lon_span)
    if resolution_m is None:
        return _DEFAULT_RASTER_MAXZOOM

    zoom = math.ceil(math.log2(_WEB_MERCATOR_EQUATOR_RESOLUTION_M / resolution_m))
    return max(0, min(_MAX_RASTER_MAXZOOM, zoom))


_MERCATOR_MAX_LAT = 85.0511287798


def _mercator_y(lat: float) -> float:
    lat = max(-_MERCATOR_MAX_LAT, min(_MERCATOR_MAX_LAT, lat))
    return math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def _raster_minzoom_from_metadata(
    asset: RasterAsset | None,
    bounds: list[float] | None,
    maxzoom: int,
    *,
    lon_span: float | None = None,
) -> int:
    """Lowest zoom a raster source requests tiles at.

    A by-reference COG read costs a slow remote request per tile, and far
    below the zoom where the raster fits one tile those tiles show a speck.
    The floor is the zoom where the raster's larger Web Mercator side is one
    256 px tile, less one level, so the layer stays drawn until it is about
    128 px across. A source draws nothing below its minzoom, so managed
    rasters, which read quickly, keep 0, as does a raster without usable
    bounds. ``lon_span`` is the honest width of a seam-crossing extent.
    """
    if asset is None or asset.storage_backend != "remote":
        return 0
    if not bounds or len(bounds) != 4:
        return 0
    west, south, east, north = bounds
    width_deg = lon_span if lon_span is not None else east - west
    height = _mercator_y(north) - _mercator_y(south)
    # Fractions of the world's width and height; a Mercator world is square.
    fraction = max(width_deg / 360.0, height / (2 * math.pi))
    if not math.isfinite(fraction) or fraction <= 0:
        return 0
    one_tile_zoom = math.floor(math.log2(1 / fraction))
    return max(0, min(maxzoom, one_tile_zoom - 1))


def _titiler_render_params(band_count: int | None, dtype: str | None) -> str:
    """Build titiler query string for band selection and rescaling.

    Returns a query string fragment like '&bidx=1&bidx=2&bidx=3&rescale=0,65535'.
    """
    parts: list[str] = []
    bc = band_count or 1

    # Up to 3 bands for RGB rendering, skipping alpha/extra bands.
    if bc >= 3:
        parts.extend(["bidx=1", "bidx=2", "bidx=3"])
    elif bc == 2:
        parts.append("bidx=1")
    # A single band needs no selection.

    dt = (dtype or "uint8").lower()
    if dt != "uint8":
        max_val = _DTYPE_MAX.get(dt, 65535)
        rescale = f"0,{max_val}"
        n_bands = min(bc, 3) if bc >= 3 else (1 if bc == 2 else bc)
        for _ in range(max(n_bands, 1)):
            parts.append(f"rescale={rescale}")

    return "&".join(parts)


# The curated Titiler colormap names, validated against the running Titiler.
_ALLOWED_COLORMAPS: frozenset[str] = frozenset(
    {"gray", "viridis", "inferno", "plasma", "magma", "ylorrd", "bugn", "terrain"}
)

# stddev stretch uses mean ± _STDDEV_SIGMA·σ, clamped to the band [min, max].
_STDDEV_SIGMA = 2.0

# Per-band Titiler statistics cache keyed by (open_path, pmin, pmax): the bounds
# are in the key so a p2/p98 lookup never serves stale stats for a p5/p95
# request. A bounded LRU, so a long-lived tile worker stays bounded.
_band_stats_cache: LRUCache[tuple, list[dict]] = LRUCache(maxsize=256)

# Failed lookups expire quickly so a transient Titiler error does not pin a
# raster to its fallback rescale, while an outage still avoids a call per tile.
_band_stats_inflight: dict[tuple, asyncio.Future] = {}
_BAND_STATS_FAILURE_TTL_S = 60
_band_stats_failures: TTLCache[tuple, None] = TTLCache(
    maxsize=256, ttl=_BAND_STATS_FAILURE_TTL_S
)


def _percentile_key(value: float) -> str:
    """Format a percentile float for use as a Titiler response key.

    Titiler returns ``percentile_2`` (int-like) and ``percentile_5`` rather than
    ``percentile_2.0`` or ``percentile_5.0``. Drop the trailing ``.0`` for whole
    numbers so the key lookup matches the actual response.
    """
    if value == int(value):
        return f"percentile_{int(value)}"
    return f"percentile_{value}"


async def _fetch_band_statistics(
    open_path: str, pmin: float, pmax: float
) -> list[dict] | None:
    """Fetch per-band statistics from Titiler /cog/statistics (cached by open_path + bounds).

    The cache key is ``(open_path, pmin, pmax)``, so different percentile clips
    never serve results from a prior lookup with different bounds. Returns
    per-band stat dicts ordered b1, b2, ... or None when the call fails, in
    which case the caller falls back to minmax. A failure is remembered for
    ``_BAND_STATS_FAILURE_TTL_S`` seconds, then retried.
    """
    cache_key = (open_path, pmin, pmax)
    if cache_key in _band_stats_cache:
        return _band_stats_cache[cache_key]
    if cache_key in _band_stats_failures:
        return None
    # A cold map view requests many tiles at once; they share one scan.
    task = _band_stats_inflight.get(cache_key)
    if task is None:
        task = asyncio.ensure_future(_load_band_statistics(open_path, pmin, pmax))
        _band_stats_inflight[cache_key] = task
        task.add_done_callback(lambda _t: _band_stats_inflight.pop(cache_key, None))
    # Shielded so one cancelled request does not cancel the scan for the others.
    return await asyncio.shield(task)


async def _load_band_statistics(
    open_path: str, pmin: float, pmax: float
) -> list[dict] | None:
    cache_key = (open_path, pmin, pmax)
    # Titiler takes pmin/pmax as repeated p= params (p=5&p=95), with whole
    # numbers as integers.
    pmin_str = str(int(pmin)) if pmin == int(pmin) else str(pmin)
    pmax_str = str(int(pmax)) if pmax == int(pmax) else str(pmax)
    stats_url = build_titiler_cog_url(
        "statistics",
        query={"url": open_path},
        raw_query_suffix=f"p={pmin_str}&p={pmax_str}",
    )
    bands: list[dict] | None = None
    try:
        async with raster_render_slot():
            resp = await _titiler_client.get(stats_url)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data:
                # Titiler keys bands "b1","b2",... — order by the numeric suffix.
                bands = [
                    data[k]
                    for k in sorted(
                        data, key=lambda k: int(k[1:]) if k[1:].isdigit() else 0
                    )
                ]
    except (httpx.TimeoutException, httpx.TransportError, ValueError, KeyError):
        bands = None
    if bands is None:
        _band_stats_failures[cache_key] = None
    else:
        _band_stats_cache[cache_key] = bands
    return bands


def _compute_stretch_rescale(
    bands: list[dict],
    stretch: str,
    n_bands: int,
    *,
    pmin: float,
    pmax: float,
    sigma: float,
) -> list[str]:
    """Compute Titiler ``rescale=lo,hi`` fragments from band statistics.

    percentile → [percentile_<pmin>, percentile_<pmax>]. stddev → [mean ±
    sigma·σ] clamped to [min, max]. One fragment per band; empty unless every
    band has a usable range, since a short list makes Titiler apply band 1's
    range to all bands (caller falls back to minmax).
    """
    pmin_key = _percentile_key(pmin)
    pmax_key = _percentile_key(pmax)
    parts: list[str] = []
    for i in range(n_bands):
        b = bands[i] if i < len(bands) else {}
        if stretch == "percentile":
            lo = b.get(pmin_key)
            hi = b.get(pmax_key)
        else:  # stddev
            mean = b.get("mean")
            std = b.get("std")
            if mean is None or std is None:
                return []
            lo = mean - sigma * std
            hi = mean + sigma * std
            bmin, bmax = b.get("min"), b.get("max")
            if bmin is not None:
                lo = max(lo, bmin)
            if bmax is not None:
                hi = min(hi, bmax)
        if lo is None or hi is None or not (lo < hi):
            return []
        # A literal "+" in an exponent would be read as a space in the query.
        parts.append(f"rescale={quote(str(lo))},{quote(str(hi))}")
    return parts


def _apply_stretch_rescale(render_params: str, rescale_parts: list[str]) -> str:
    """Replace any existing ``rescale=`` fragments in render_params with rescale_parts."""
    kept = [p for p in render_params.split("&") if p and not p.startswith("rescale=")]
    return "&".join(kept + rescale_parts)


def _data_range_rescale(
    bands: list[dict], n_bands: int, dtype: str | None = None
) -> list[str]:
    """Return ``rescale=min,max`` fragments over each band's data range.

    A band without a usable range makes the result empty, so the caller keeps
    the dtype rescale for every band. With an integer ``dtype`` other than
    uint8 that band instead takes the dtype's own range and the others keep
    theirs, because Titiler stretches every band to the first range when given
    fewer values. A uint8 preview draws without a rescale, so uint8 keeps the
    empty result.
    """
    dt = (dtype or "").lower()
    fallback = (
        None
        if dt in _FLOAT_DTYPES or dt == "uint8" or dt not in _DTYPE_MAX
        else _DTYPE_MAX[dt]
    )
    parts: list[str] = []
    measured = 0
    for i in range(n_bands):
        b = bands[i] if i < len(bands) else {}
        lo, hi = b.get("min"), b.get("max")
        if lo is None or hi is None or not (lo < hi):
            if fallback is None:
                return []
            lo, hi = 0, fallback
        else:
            measured += 1
        # A literal "+" in an exponent would be read as a space in the query.
        parts.append(f"rescale={quote(str(lo))},{quote(str(hi))}")
    return parts if measured else []


def _require_tile_tenant_context() -> str | None:
    """Return the resolved tenant id or fail before any multi-tenant tile read.

    RLS remains the database backstop, but an unresolved multi-tenant request
    must not enter a bare metadata cache/query path or fall back to the shared
    ``data`` schema. Single-tenant behavior remains unchanged (``None``).
    """
    if not is_multi_tenant():
        return None
    tenant_id = current_tenant_var.get()
    if tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context is required for tile access",
        )
    return tenant_id


def _cache_key_arg_values(request: Request, name: str) -> list[str]:
    """Every value nginx's ``$arg_<name>`` could resolve, in query order.

    nginx matches an arg name case-insensitively and reads the first
    occurrence, while ``QueryParams.get()`` returns the last occurrence of an
    exact-case name. Both cache-key params are read through here so the edge
    and the api cannot disagree about which value keyed an entry.
    """
    return [
        value
        for arg_name, value in request.query_params.multi_items()
        if arg_name.lower() == name
    ]


def _cache_key_version_mismatch(values: list[str], current: int) -> bool:
    """Whether a cache-key version param disagrees with the row it names.

    An absent param is not a mismatch: an unversioned client (a copied connect
    URL) keys on the empty segment and keeps the bounded staleness. A
    duplicated one is, since the two layers would read different occurrences.
    """
    return bool(values) and (len(values) != 1 or values[0] != str(current))


def _meta_cache_version_segment(raw: str | None) -> str | None:
    """Normalize a request's ``v`` into a ``tile_cache_version`` string, or None.

    ``tile_cache_version`` is a small monotonic integer, so only a short ASCII
    digit run is accepted. Anything else returns None, which serves the
    request the cached snapshot, stale by at most its TTL, never an error.
    """
    if raw is None or not (0 < len(raw) <= 10):
        return None
    if not (raw.isascii() and raw.isdigit()):
        return None
    return raw


async def _read_raster_meta(
    db: AsyncSession, dataset_id: uuid.UUID, tenant_id: str | None
) -> _RasterMeta:
    """Read the raster metadata snapshot for ``dataset_id``, or raise 404."""
    tenant_filter = (
        "\n              AND d.tenant_id = :tenant_id" if tenant_id is not None else ""
    )
    params: dict[str, Any] = {"dataset_id": dataset_id}
    if tenant_id is not None:
        params["tenant_id"] = uuid.UUID(tenant_id)
    result = await db.execute(
        text(
            f"""
            SELECT
                r.id AS record_id,
                r.visibility,
                r.record_status,
                r.created_by,
                r.record_type,
                ra.asset_uri,
                ra.storage_backend,
                ra.band_count,
                ra.dtype,
                ra.is_dem,
                ra.band_info,
                ra.nodata,
                d.tile_cache_version,
                d.publication_version, {remote_sources.MEMBER_SOURCES_COLUMN},
                ARRAY(
                    SELECT vsl.source_dataset_id FROM catalog.vrt_source_links vsl
                    WHERE vsl.vrt_dataset_id = d.id
                ) AS member_ids
            FROM catalog.datasets d
            JOIN catalog.records r ON d.record_id = r.id
            LEFT JOIN catalog.raster_assets ra ON ra.dataset_id = d.id
            WHERE d.id = :dataset_id{tenant_filter}
            """
        ),
        params,
    )
    row = result.mappings().one_or_none()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
        )

    if row["record_type"] not in RASTER_FAMILY_RECORD_TYPES:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Not a raster dataset"
        )

    if row["asset_uri"] is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No raster asset"
        )

    members_beyond_audience = bool(row["member_ids"]) and bool(
        await get_processing_port().vrt_members_beyond_audience(
            db,
            row["member_ids"],
            RecordAudienceQuery(
                dataset_id=dataset_id,
                record_id=row["record_id"],
                owner_id=row["created_by"],
                visibility=row["visibility"],
                record_status=row["record_status"],
            ),
        )
    )
    return _RasterMeta(
        visibility=row["visibility"],
        record_status=row["record_status"],
        created_by=row["created_by"],
        record_type=row["record_type"],
        asset_uri=row["asset_uri"],
        storage_backend=row["storage_backend"] or "local",
        band_count=row["band_count"],
        dtype=row["dtype"],
        is_dem=row["is_dem"],
        band_info=row["band_info"],
        nodata=row["nodata"],
        tile_cache_version=_row_tile_cache_version(row["tile_cache_version"]),
        publication_version=row["publication_version"] or 0,
        member_sources=row["member_sources"] or {},
        members_beyond_audience=members_beyond_audience,
    )


async def _resolve_raster_meta(
    db: AsyncSession,
    dataset_id: uuid.UUID,
    requested_version: str | None = None,
    *,
    reread: bool = False,
) -> _RasterMeta:
    """Look up raster dataset/asset metadata with a short in-memory cache.

    The cached snapshot includes the access-control fields, so a visibility
    or status change takes effect only after the entry expires, at most
    ``_RASTER_META_CACHE_TTL`` seconds. Multi-tenant cache keys carry the
    resolved tenant UUID and filter ``tenant_id`` explicitly; an unresolved
    tenant fails before either.

    Each dataset has one snapshot. A ``requested_version`` newer than it
    re-reads the row as ``_cached_snapshot`` describes, so a replace is picked
    up by the first request that names its version; an equal, older or
    unreadable one is served the snapshot. ``reread`` asks for a snapshot read
    after the call, under the same once-per-interval bound.

    Raises HTTPException(404) when the dataset is missing, is not a raster,
    or has no raster asset.
    """
    tenant_id = _require_tile_tenant_context()
    cache_key = (
        f"{tenant_id}:{dataset_id}" if tenant_id is not None else str(dataset_id)
    )
    version = _meta_cache_version_segment(requested_version)
    return await _cached_snapshot(
        _RASTER_SNAPSHOTS,
        cache_key,
        db,
        names_newer=lambda meta: (
            reread or (version is not None and int(version) > meta.tile_cache_version)
        ),
        read=lambda: _read_raster_meta(db, dataset_id, tenant_id),
    )


async def _reread_raster_meta(db: AsyncSession, dataset_id: uuid.UUID) -> bool:
    """Replace the cached raster snapshot with a fresh read; False if the read failed.

    It decides nothing about access: on True the caller authorizes again
    through the new snapshot. A read that finds the dataset gone leaves none.
    """
    try:
        await _resolve_raster_meta(db, dataset_id, reread=True)
    except HTTPException:
        return False
    return True


async def _signed_template_authorizes(
    db: AsyncSession,
    dataset_id: uuid.UUID,
    resource: str,
    publication_version: int,
    *,
    sig: str | None,
    exp: int | None,
    scope: str | None,
) -> bool:
    """Whether ``sig``/``exp``/``scope`` are a live signed template for the dataset.

    The expected scope is recomputed through the ``tile_signature_scope`` the
    mint site uses, since a divergence is a silent authorization bypass, not a
    test failure. ``publication_version`` is the row's current counter, so a
    signature minted before an unpublish or a move to private no longer
    matches. A template minted through an embed token names it and its origin
    policy in the signed scope and works only while that token is still
    accepted for the dataset under that policy.
    """
    from app.core.tile_scope import split_embed_binding, tile_signature_scope

    if not (sig and exp and scope):
        return False
    unbound, binding = split_embed_binding(scope)
    if unbound != tile_signature_scope(resource, publication_version):
        return False
    if not verify_tile_signature(scope, exp, sig):
        return False
    return binding is None or await embed_token_still_admits(db, *binding, dataset_id)


async def _tile_signature_authorizes(
    request: Request,
    db: AsyncSession,
    dataset_id: uuid.UUID,
    publication_version: int,
) -> bool:
    """Whether the caller presented a valid signed template for this raster.

    A raster dataset has no ``table_name``, so the dataset id is the resource
    string.

    Returns a bool instead of raising: the signature is an additional way in,
    never a restriction on a client that can send headers, so an absent or
    invalid signature falls through to the other branches rather than 403ing
    a valid session whose 15-minute template has aged out.
    """
    params = request.query_params
    try:
        exp = int(params.get("exp") or 0)
    except ValueError:
        return False
    return await _signed_template_authorizes(
        db,
        dataset_id,
        str(dataset_id),
        publication_version,
        sig=params.get("sig"),
        exp=exp,
        scope=params.get("scope"),
    )


def _raster_embed_token_refused() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or expired embed token"
    )


async def _check_raster_reader(
    db: AsyncSession,
    dataset_id: uuid.UUID,
    user: Identity,
    facts: Any,
    dataset: Any = None,
) -> None:
    """Raise 404 "Dataset not found" unless ``user`` may read the dataset.

    ``facts`` carries ``visibility``, ``record_status`` and ``created_by``, from
    the raster metadata snapshot or a dataset's record. ``dataset`` saves a
    lookup when the caller already holds the row.
    """
    port = get_processing_port()
    if facts.visibility != "public":
        # Routed through the permission extension, not an inline policy mirror,
        # so an overlay that denies the creator wins here as on the token path.
        if dataset is None:
            dataset = await port.get_dataset(db, dataset_id)
        if dataset is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )
        await port.check_dataset_access(db, dataset, dataset_id, user)
    elif facts.record_status != "published":
        user_roles = await port.get_user_roles(db, user)
        if "admin" not in user_roles and facts.created_by != user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )


async def _refuse_unseen_raster_lookup(
    request: Request,
    dataset_id: uuid.UUID,
    db: AsyncSession,
    user: Identity | None,
    exc: HTTPException,
) -> None:
    """Refuse a failed raster lookup as ``_resolve_raster_access`` refuses access.

    A caller who could not read the dataset gets the answer a missing id gets,
    so "Not a raster dataset" and "No raster asset" reach only a capability
    for the id or a caller with read access. The checks run in the success
    path's order: an embed token or a signature valid for the live row gets
    ``exc`` whatever other credential the request carries. Returns when
    ``exc`` may stand for the caller's own identity.
    """
    embed_token = request.headers.get("X-Embed-Token")
    if embed_token:
        if not await validate_embed_token_access(embed_token, dataset_id, db, request):
            capability_declined(request, user, _raster_embed_token_refused())
        raise exc
    port = get_processing_port()
    dataset = await port.get_dataset(db, dataset_id)
    if dataset is not None and await _tile_signature_authorizes(
        request, db, dataset_id, dataset.publication_version
    ):
        raise exc
    if user is None:
        if dataset is None or not await get_permission_extension().can_access_dataset(
            db, dataset, dataset_id, None, user_roles=set()
        ):
            _refuse_unseen_tile(request)
        return
    if dataset is None:
        return
    # The permission extension is asked about a public dataset too: what the
    # lookup found is for readers only, whatever the tile routes serve.
    await port.check_dataset_access(db, dataset, dataset_id, user)
    if dataset.record.visibility == "public":
        await _check_raster_reader(db, dataset_id, user, dataset.record, dataset)


async def _resolve_raster_access(
    db: AsyncSession,
    dataset_id: uuid.UUID,
    request: Request,
    user: Identity | None,
    requested_version: str | None = None,
) -> tuple[_RasterMeta, str, str]:
    """Validate RBAC access to a raster dataset and return row metadata, storage
    backend and the response's cache scope.

    Looks up the dataset (cached), validates raster type, and runs the 3
    auth priority branches (embed token / signed template / user RBAC).
    ``requested_version`` only reaches the metadata cache key, never an
    auth decision. Raises HTTPException on any auth or lookup failure.
    """
    # Metadata comes from cache; auth checks always run per-request. A 404 here
    # precedes any capability evaluation, so the credential rule applies to the
    # answer.
    try:
        meta = await _resolve_raster_meta(db, dataset_id, requested_version)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            await _refuse_unseen_raster_lookup(request, dataset_id, db, user, exc)
        capability_declined(request, user, exc)

    storage_backend = meta.storage_backend
    cache_scope = "private"

    # Auth priority 1: embed token.
    embed_token_header = request.headers.get("X-Embed-Token")
    if embed_token_header:
        is_valid = await validate_embed_token_access(
            embed_token_header, dataset_id, db, request
        )
        if not is_valid:
            capability_declined(request, user, _raster_embed_token_refused())
        cache_scope = await capability_cache_scope(
            db, dataset_id, meta.visibility, meta.record_status
        )
    elif await _tile_signature_authorizes(
        request, db, dataset_id, meta.publication_version
    ):
        # Auth priority 2: a signed template, as on the vector path, since
        # MapLibre attaches no header. Checked ahead of the visibility split
        # because the mint endpoint issues one for a draft too.
        cache_scope = await capability_cache_scope(
            db, dataset_id, meta.visibility, meta.record_status
        )
    else:
        # Neither capability authorized the request, so what remains is decided
        # by who is asking, and an unresolvable credential earns the
        # fail-closed 401.
        reject_unresolvable_credentials(request, user)

        # Auth priority 3: the caller's own access. Anonymous callers read only
        # public, published rasters; authenticated non-owners no unpublished one.
        if is_publicly_cacheable(meta.visibility, meta.record_status):
            cache_scope = await public_dataset_cache_scope(db, dataset_id, user)
            if cache_scope is None:
                _refuse_unseen_tile(request)
        elif user is None:
            _refuse_unseen_tile(request)
        else:
            await _check_raster_reader(db, dataset_id, user, meta)

    if meta.members_beyond_audience:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A source of this mosaic is not visible to everyone who can see it",
        )

    # Hand the API-pool connection back before the caller goes upstream, or a
    # handful of concurrent tiles park the pool for three Titiler attempts at a
    # 30s timeout. Read-only, so the rollback discards nothing.
    await db.rollback()

    return meta, storage_backend, cache_scope


# Excluded from the API contract, but the handler is load-bearing:
# `raster_tile_proxy` calls it in-process and reads the `X-GeoLens-*` headers
# off the Response it returns.
@router.get(
    "/raster-auth-check/",
    response_model=None,
    include_in_schema=False,
    dependencies=[Depends(read_committed_session)],
)
@limiter.exempt
async def raster_auth_check(
    request: Request,
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user_fail_open),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Resolve RBAC and the COG open-path for a raster dataset.

    Called in-process by :func:`raster_tile_proxy`, which reads the
    ``X-GeoLens-*`` headers off the returned Response. Not part of the
    public API surface; kept mounted for the raster-RBAC tests.

    Returns 200 with the open-path/cache-status headers, 401 if a supplied
    credential did not resolve, 403 if the embed token or the signature
    parameters did not authorize, 404 if not found/not raster/no asset or not
    visible to the caller, 409 for a mosaic naming a remote member or reaching
    anyone who cannot read one of its members.
    """
    # nginx keys on the first occurrence of `v` and matches the name
    # case-insensitively; `QueryParams.get()` returns the last occurrence of an
    # exact-case name. Read once, because two decisions below use it.
    v_values = _cache_key_arg_values(request, "v")
    meta, storage_backend, cache_status = await _resolve_raster_access(
        db,
        dataset_id,
        request,
        user,
        requested_version=v_values[0] if v_values else None,
    )

    tenant_id = _require_tile_tenant_context()
    open_path = await remote_sources.titiler_open_path(meta, dataset_id, tenant_id)

    # A shared-cache entry may only be written under the current version, or a
    # caller pre-warms the next key with pre-replace bytes: exactly one
    # case-insensitive `v`, or served no-store. The same holds for the
    # publication version, or a mismatched `pv` pre-warms the key the next
    # unpublish makes current.
    if cache_status == "public" and (
        _cache_key_version_mismatch(v_values, meta.tile_cache_version)
        or _cache_key_version_mismatch(
            _cache_key_arg_values(request, TILE_PUBLICATION_VERSION_PARAM),
            meta.publication_version,
        )
    ):
        cache_status = "private"
    float_default_range = False
    if meta.is_dem:
        # DEM terrain: terrainrgb with no rescale, which encodes raw elevation
        # into RGB. The nodata is masked so fill pixels in edge tiles are
        # transparent rather than an extreme elevation.
        render_params = f"algorithm=terrainrgb&{_DEM_RESAMPLING_PARAMS}"
        nodata_param = _dem_nodata_param(meta.nodata)
        if nodata_param is not None:
            render_params = f"{render_params}&nodata={nodata_param}"
    elif storage_backend == "remote" and (
        stats_rescale := _data_range_rescale(
            meta.band_info or [],
            3 if (meta.band_count or 1) >= 3 else 1,
            meta.dtype,
        )
    ):
        # A remote STAC import rescales to the actual data min/max instead of
        # the fixed dtype max, when every band it draws has a range. "uint8"
        # asks the helper for the band selection alone.
        render_params = _apply_stretch_rescale(
            _titiler_render_params(meta.band_count, "uint8"), stats_rescale
        )
    else:
        render_params = _titiler_render_params(meta.band_count, meta.dtype)
        dtype = (meta.dtype or "").lower()
        float_default_range = dtype in _FLOAT_DTYPES or (
            dtype in _SIGNED_INT_DTYPES and (meta.band_count or 1) == 1
        )

    return Response(
        status_code=status.HTTP_200_OK,
        headers={
            **remote_sources.open_path_header(request, open_path, raster_tile_proxy),
            "X-GeoLens-Cache-Status": cache_status,
            "X-GeoLens-Render-Params": render_params,
            "X-GeoLens-Band-Count": str(meta.band_count or 1),
            **({_DATA_RANGE_HEADER: "1"} if float_default_range else {}),
            **(
                {_PALETTE_HEADER: "1"}
                if not meta.is_dem and is_palette_raster(meta.band_info)
                else {}
            ),
        },
    )


@router.get(
    "/raster-proxy/{dataset_id}/{z:int}/{x:int}/{y:int}.{fmt}",
    response_class=Response,
    responses={
        200: binary_response(
            "The raster tile image",
            "image/png",
            "image/jpeg",
            "image/webp",
            "image/tiff",
        ),
        403: {
            **FORBIDDEN_RESPONSE,
            "description": (
                "Forbidden: the embed token or the signature parameters did not "
                "authorize the request, or a multi-tenant request has no tenant "
                "context"
            ),
        },
        429: RATE_LIMIT_RESPONSE,
    },
    summary="Get a raster tile",
    dependencies=[Depends(read_committed_session)],
)
@limiter.exempt
async def raster_tile_proxy(
    request: Request,
    dataset_id: uuid.UUID,
    z: int,
    x: int,
    y: int,
    fmt: str,
    colormap_name: Literal[
        "gray", "viridis", "inferno", "plasma", "magma", "ylorrd", "bugn", "terrain"
    ]
    | None = Query(None, description="Titiler colormap for single-band display"),
    stretch: Literal["minmax", "percentile", "stddev"] | None = Query(
        None, description="Stretch strategy: minmax (default), percentile, stddev"
    ),
    pmin: float | None = Query(
        None,
        description=(
            "Lower percentile clip for stretch=percentile (0–100, default 2). "
            "Absent = current p2 behavior. Must be less than pmax. Ignored, and "
            "not validated, when stretch is not percentile."
        ),
    ),
    pmax: float | None = Query(
        None,
        description=(
            "Upper percentile clip for stretch=percentile (0–100, default 98). "
            "Absent = current p98 behavior. Must be greater than pmin. Ignored, "
            "and not validated, when stretch is not percentile."
        ),
    ),
    sigma: float | None = Query(
        None,
        description=(
            "Standard-deviation multiplier for stretch=stddev (default 2.0). "
            "Absent = current 2.0σ behavior. Must be > 0. Ignored, and not "
            "validated, when stretch is not stddev."
        ),
    ),
    user: Identity | None = Depends(get_optional_user_fail_open),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Render one raster tile and return the image.

    Returns the image itself rather than a redirect: the dataset is
    authorized, then the rendered tile comes back in the response body. Used by
    the development proxy and by deployments that run without nginx in front.

    ``colormap_name`` applies a colormap to a single-band raster. Passing
    ``gray`` leaves the rendering unchanged, and a digital elevation model
    ignores the parameter, because its terrain encoding cannot be recoloured.

    ``stretch`` chooses how pixel values map to the output range. ``minmax``
    keeps the range the dataset already implies: the recorded per-band minimum
    and maximum for a raster imported from a remote source that published
    statistics, the data range read from band statistics for floating-point and
    single-band signed integer data, a range derived from the data type for
    other integer data, and no rescale parameter for 8-bit data, which needs
    none. ``percentile`` and
    ``stddev`` instead derive a range from band statistics read at request
    time, for up to three bands. A digital elevation model ignores the
    parameter, and so does a request whose band statistics cannot be read,
    which falls back to ``minmax`` rather than failing.

    ``pmin`` and ``pmax`` (2 and 98 by default) are read when ``stretch`` is
    ``percentile``, and ``sigma`` (2.0 by default) when it is ``stddev``. A
    parameter that does not apply to the selected stretch is ignored, and its
    default is used in place of the value sent.

    Responds 204 when the tile falls outside the raster, 400 for an
    unsupported format or an out-of-range tile coordinate, 401 when a request that no capability authorized
    carried a credential which did not resolve, 403 when the embed token is
    invalid or expired or a multi-tenant request arrives with no tenant
    context, 422 for an out-of-range stretch parameter, 429 with
    ``Retry-After`` when the per-process capacity for uncached raster renders
    stays full for a short wait, and 503 when the renderer cannot be reached. A
    different failure from the renderer is passed through with its own status.

    404 covers more than a missing dataset. A dataset that is unknown, is not a
    raster or has no image answers 404. Where no capability authorized the
    request, so does a dataset the caller may not read: a non-public raster
    asked for anonymously or by a caller without access, and an unpublished
    raster asked for by a caller who is neither its owner nor an admin. An
    anonymous request whose signature parameters did not authorize gets 403
    instead, for a missing dataset as for one it cannot see. Either way a
    refusal never discloses that the dataset exists.
    """
    # Sanitize `{fmt}` before it reaches the Titiler URL. A proxy rewrite can
    # URL-encode the query string into the path, so `{fmt}` arrives as
    # "png?stretch=..." and the built URL would carry two `?` (Titiler 422s).
    if "?" in fmt:
        # Recover render params that arrived only in the path, so styling is not
        # dropped. Bounded, because `{fmt}` is reachable unauthenticated; a
        # ValueError recovers nothing.
        try:
            _buried = parse_qs(fmt.split("?", 1)[1], max_num_fields=MAX_QUERY_FIELDS)
        except ValueError:
            _buried = {}
        if stretch is None and _buried.get("stretch"):
            _s = _buried["stretch"][0]
            if _s in ("minmax", "percentile", "stddev"):
                stretch = _s  # type: ignore[assignment]
        if colormap_name is None and _buried.get("colormap_name"):
            # Validated by the _ALLOWED_COLORMAPS allowlist below.
            colormap_name = _buried["colormap_name"][0]  # type: ignore[assignment]

        def _buried_float(key: str) -> float | None:
            # pmin/pmax/sigma are validated by the 0<=pmin<pmax<=100 / sigma>0
            # checks below, so an out-of-range recovered value still 422s cleanly.
            if _buried.get(key):
                try:
                    return float(_buried[key][0])
                except ValueError:
                    return None
            return None

        if pmin is None:
            pmin = _buried_float("pmin")
        if pmax is None:
            pmax = _buried_float("pmax")
        if sigma is None:
            sigma = _buried_float("sigma")
    fmt = fmt.split("?", 1)[0].lower()
    if fmt not in ("png", "webp", "jpg", "jpeg", "tif", "tiff"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported tile format: {fmt!r}",
        )
    # Before the access check, like the vector route: the answer depends only on
    # the path, so it cannot reveal whether the dataset exists.
    _validate_tile_coordinates(z, x, y)

    # Effective bounds are resolved once, where activity is decided: an
    # inactive parameter's value is always the absent default. Otherwise
    # `?stretch=stddev&pmin=1e309` sets eff_pmin=inf and 500s on `int(pmin)`.
    _pmin_pmax_active = stretch == "percentile"
    _sigma_active = stretch == "stddev"
    eff_pmin: float = pmin if (_pmin_pmax_active and pmin is not None) else 2.0
    eff_pmax: float = pmax if (_pmin_pmax_active and pmax is not None) else 98.0
    eff_sigma: float = sigma if (_sigma_active and sigma is not None) else _STDDEV_SIGMA

    # Validated before any Titiler call, and only when the active stretch mode
    # reads the value, so a value nginx blanks from the cache key cannot turn a
    # cached 200 into a 422.
    if stretch == "percentile" and (pmin is not None or pmax is not None):
        if (
            not math.isfinite(eff_pmin)
            or not math.isfinite(eff_pmax)
            or not (0 <= eff_pmin < eff_pmax <= 100)
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "pmin/pmax must satisfy 0 <= pmin < pmax <= 100; "
                    f"got pmin={eff_pmin}, pmax={eff_pmax}"
                ),
            )
    if stretch == "stddev" and sigma is not None:
        if not math.isfinite(eff_sigma) or not (eff_sigma > 0):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"sigma must be > 0; got sigma={eff_sigma}",
            )

    # Authorizing rolls the session back, which expires an ORM user, and the
    # check after a replace reads the caller again.
    if user is not None:
        user = IdentitySnapshot.of(user)
    auth_resp = await raster_auth_check(request, dataset_id, user, db)
    open_path = auth_resp.headers.get("X-GeoLens-Asset-OpenPath")
    if not open_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No raster asset"
        )

    tile = functools.partial(
        _fetch_raster_tile,
        dataset_id=dataset_id,
        z=z,
        x=x,
        y=y,
        fmt=fmt,
        colormap_name=colormap_name,
        stretch=stretch,
        eff_pmin=eff_pmin,
        eff_pmax=eff_pmax,
        eff_sigma=eff_sigma,
    )
    resp, cache_status = await tile(auth_resp, open_path)
    # A replace deletes the old managed COG when it commits, while this
    # process's snapshot can still name it for up to its TTL. Titiler answers a
    # missing file with a 500, so the snapshot is re-read and the request
    # authorized again from it; only a snapshot naming another file earns the
    # one further render. A relay address is never stable, so it is not compared.
    if (
        resp.status_code == 500
        and not is_relay_url(open_path)
        and await _reread_raster_meta(db, dataset_id)
    ):
        auth_resp = await raster_auth_check(request, dataset_id, user, db)
        fresh_path = auth_resp.headers.get("X-GeoLens-Asset-OpenPath")
        if fresh_path and fresh_path != open_path:
            resp, cache_status = await tile(auth_resp, fresh_path)

    # Private/restricted rasters must never be retained by the shared nginx
    # cache, whose key carries no auth. `no-store` makes nginx skip caching
    # (frontend/nginx.conf honors it); only public datasets are cacheable.
    if cache_status == "public":
        cache_control = public_cache_control(3600)
    else:
        cache_control = "private, no-store"

    if resp.status_code == 404:
        # A tile outside the raster extent; clients ask for each empty child
        # of an empty parent, so the 204 is cacheable like a tile with data.
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={"Cache-Control": cache_control},
        )
    if resp.status_code != 200:
        # Logged so upstream titiler failures are diagnosable from logs alone.
        logger.warning(
            "Raster tile fetch returned non-200",
            dataset_id=str(dataset_id),
            z=z,
            x=x,
            y=y,
            status_code=resp.status_code,
        )
        raise HTTPException(status_code=resp.status_code, detail="Tile fetch failed")

    return Response(
        content=resp.content,
        media_type=resp.headers.get("content-type", "image/png"),
        headers={"Cache-Control": cache_control},
    )


async def _fetch_raster_tile(
    auth_resp: Response,
    open_path: str,
    *,
    dataset_id: uuid.UUID,
    z: int,
    x: int,
    y: int,
    fmt: str,
    colormap_name: str | None,
    stretch: str | None,
    eff_pmin: float,
    eff_pmax: float,
    eff_sigma: float,
) -> tuple[httpx.Response, str]:
    """Render one tile of ``open_path`` in Titiler with the render parameters
    ``auth_resp`` carries, returning Titiler's response and the cache scope."""
    render_params = auth_resp.headers.get("X-GeoLens-Render-Params", "")
    # Carries the dataset's public/private cache scope through to the tile
    # response so private rasters are never stored by a shared cache; defaults
    # to "private" if the header is absent.
    cache_status = auth_resp.headers.get("X-GeoLens-Cache-Status", "private")

    # band_count comes from the auth response header (emitted by
    # raster_auth_check); absent or non-numeric falls back to 1.
    _raw_band_count = auth_resp.headers.get("X-GeoLens-Band-Count", "1")
    try:
        band_count = int(_raw_band_count) if _raw_band_count else 1
    except (ValueError, TypeError):
        band_count = 1

    # The Literal validates at the FastAPI level; this catches any path that
    # bypasses it.
    if colormap_name is not None and colormap_name not in _ALLOWED_COLORMAPS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"colormap_name must be one of: {sorted(_ALLOWED_COLORMAPS)}",
        )

    # Forwarded only for a non-default colormap (gray is Titiler's single-band
    # default) and never for a DEM layer, whose `algorithm=` must not be
    # overridden.
    if (
        colormap_name
        and colormap_name != "gray"
        and not render_params.startswith("algorithm=")
    ):
        render_params = (
            f"{render_params}&colormap_name={colormap_name}"
            if render_params
            else f"colormap_name={colormap_name}"
        )

    # minmax keeps the default rescale already in render_params, except for a
    # float or single-band signed integer raster, whose data range replaces the
    # dtype rescale. percentile/stddev override it from Titiler band
    # statistics, one fragment per band up to three, falling back to minmax
    # when stats are missing. An embedded colour table takes no rescale at all.
    if auth_resp.headers.get(_PALETTE_HEADER) and "colormap_name=" not in render_params:
        render_params = _apply_stretch_rescale(render_params, [])
    elif stretch and stretch != "minmax" and not render_params.startswith("algorithm="):
        bands = await _fetch_band_statistics(open_path, eff_pmin, eff_pmax)
        # Two bands without a selection are grayscale plus alpha.
        n_bands = render_params.count("bidx=") or (
            1 if band_count == 2 else min(band_count or 1, 3)
        )
        rescale_parts = (
            _compute_stretch_rescale(
                bands, stretch, n_bands, pmin=eff_pmin, pmax=eff_pmax, sigma=eff_sigma
            )
            if bands
            else []
        )
        if not rescale_parts and auth_resp.headers.get(_DATA_RANGE_HEADER):
            rescale_parts = _data_range_rescale(bands or [], n_bands)
        if rescale_parts:
            render_params = _apply_stretch_rescale(render_params, rescale_parts)
        else:
            logger.warning(
                "raster stretch stats unavailable, falling back to minmax",
                stretch=stretch,
                dataset_id=str(dataset_id),
            )
            cache_status = "private"
    elif auth_resp.headers.get(_DATA_RANGE_HEADER):
        # Default bounds share the cache entry a percentile request reads.
        bands = await _fetch_band_statistics(open_path, 2.0, 98.0)
        rescale_parts = _data_range_rescale(
            bands or [], min(band_count, 3) if band_count >= 3 else 1
        )
        if rescale_parts:
            render_params = _apply_stretch_rescale(render_params, rescale_parts)
        else:
            # The dtype fallback must not outlive the statistics outage in a
            # shared cache.
            cache_status = "private"

    titiler_url = build_titiler_cog_url(
        f"tiles/WebMercatorQuad/{z}/{x}/{y}.{fmt}",
        query={"url": open_path},
        raw_query_suffix=render_params or None,
    )

    # Retry with exponential backoff.
    max_retries = 2
    resp: httpx.Response | None = None
    for attempt in range(max_retries + 1):
        try:
            async with raster_render_slot():
                resp = await _titiler_client.get(titiler_url)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            # Once the request is sent, Titiler keeps rendering after we give
            # up, so only a failure that never reached it is retried.
            if attempt == max_retries or not isinstance(exc, _NOT_SENT_ERRORS):
                # Lets operators tell "titiler down" from normal activity.
                logger.warning(
                    "Raster tile proxy could not get a tile from Titiler",
                    dataset_id=str(dataset_id),
                    z=z,
                    x=x,
                    y=y,
                    error=redact_exception_text(exc),
                    exc_info=True,
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Tile service unavailable",
                )
            # Debug level: a flaky upstream is observable in verbose logs
            # without spamming production.
            logger.debug(
                "Raster tile proxy transient failure; retrying",
                attempt=attempt,
                dataset_id=str(dataset_id),
                error=redact_exception_text(exc),
            )
            await asyncio.sleep(0.5 * (2**attempt))
            continue
        else:
            if _is_renderer_saturated(resp):
                raise tile_busy_error()
            if resp.status_code in (500, 503) and attempt < max_retries:
                logger.debug(
                    "Raster tile proxy got a retryable status; retrying",
                    attempt=attempt,
                    status_code=resp.status_code,
                    dataset_id=str(dataset_id),
                )
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            break

    # The loop above cannot leave `resp` unassigned today; this keeps a future
    # edit from raising an AttributeError instead of a 503.
    if resp is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tile service unavailable",
        )

    return resp, cache_status


async def _refused_mosaics(db: AsyncSession, datasets: list["Any"]) -> set[uuid.UUID]:
    """The VRTs among ``datasets`` whose tiles answer 409 because a member is
    beyond their audience, decided for all of them in one port call."""
    vrts = {ds.id: ds for ds in datasets if ds.record.record_type == "vrt_dataset"}
    if not vrts:
        return set()
    rows = await db.execute(
        text(
            "SELECT vrt_dataset_id, array_agg(source_dataset_id) "
            "FROM catalog.vrt_source_links "
            "WHERE vrt_dataset_id = ANY(:ids) GROUP BY vrt_dataset_id"
        ),
        {"ids": list(vrts)},
    )
    members = dict(rows.tuples().all())
    ids = [vrt_id for vrt_id in vrts if members.get(vrt_id)]
    flags = await get_processing_port().vrts_beyond_member_audience(
        db,
        [
            (
                RecordAudienceQuery(
                    dataset_id=vrt_id,
                    record_id=vrts[vrt_id].record.id,
                    owner_id=vrts[vrt_id].record.created_by,
                    visibility=vrts[vrt_id].record.visibility,
                    record_status=vrts[vrt_id].record.record_status,
                ),
                members[vrt_id],
            )
            for vrt_id in ids
        ],
    )
    return {vrt_id for vrt_id, flag in zip(ids, flags, strict=True) if flag}


def _build_tile_token_for_dataset(
    dataset: "Any",
    raster_asset: RasterAsset | None = None,
    *,
    withhold_bounds: bool = False,
    embed_token: AcceptedEmbedToken | None = None,
) -> VectorTileToken | RasterTileToken | None:
    """Build a tile token response for a single already-authorized dataset.

    Shared by the single-dataset and batch endpoints. Performs no auth: the
    caller must ensure the dataset is visible to the current user. Returns None
    for a record type that has no tiles. ``withhold_bounds`` leaves out the
    bounds of a mosaic whose tiles are refused, which would locate a member
    some readers of the mosaic cannot read. ``embed_token`` is the embed token
    that authorized the mint, binding the template to its liveness.
    """
    from app.core.tile_scope import bind_scope_to_embed_token, tile_signature_scope

    def signed_scope(resource: str) -> str:
        scope = tile_signature_scope(resource, dataset.publication_version)
        if embed_token is None:
            return scope
        return bind_scope_to_embed_token(scope, *embed_token)

    tile_token = capabilities(dataset.record.record_type).tile_token
    if tile_token == "raster":
        bounds = None
        lon_span = None
        if dataset.record.spatial_extent is not None and not withhold_bounds:
            # The span, not the RFC 7946 spec bbox: these bounds feed the tile
            # source's own bounds, and a west > east pair would bound the
            # source to nothing. -180..180 is over-broad but never inverted.
            bounds = extent_to_span_bbox(dataset.record.spatial_extent)
            # The honest width alongside it: without it a seam-crossing raster
            # measures 360 degrees wide, understates its resolution 36x, and
            # loses five zoom levels on zoom-in.
            lon_span = extent_lon_span(dataset.record.spatial_extent)
            if bounds is None:
                logger.warning(
                    "Failed to parse spatial extent bounds",
                    dataset_id=str(dataset.id),
                )

        # The raster template is signed too. A raster has no table_name, so the
        # dataset id is the resource string, and it is tenant-bound. Mirrored
        # byte for byte at the verify site in `_resolve_raster_access`.
        raster_maxzoom = _raster_maxzoom_from_metadata(
            raster_asset, bounds, lon_span=lon_span
        )
        raster_exp = round_expiry()
        raster_scope = signed_scope(str(dataset.id))
        raster_sig = generate_tile_signature(raster_scope, raster_exp)
        tile_path = f"/raster-tiles/{dataset.id}/tiles/{{z}}/{{x}}/{{y}}.png"
        # `v` and `pv` ride outside the signature (which binds scope+exp only)
        # and feed nginx's cache-key segments, so a replace or a publication
        # transition rolls the shared tile cache.
        query_params: dict[str, Any] = {
            "sig": raster_sig,
            "exp": raster_exp,
            "scope": raster_scope,
        }
        query_params.update(
            tile_template_params(
                dataset.tile_cache_version, dataset.publication_version
            )
        )
        query = urlencode(query_params)

        return RasterTileToken(
            kind="raster",
            tile_url=f"{tile_path}?{query}",
            sig=raster_sig,
            exp=raster_exp,
            scope=raster_scope,
            expires_in=raster_exp - int(time.time()),
            bounds=bounds,
            minzoom=_raster_minzoom_from_metadata(
                raster_asset, bounds, raster_maxzoom, lon_span=lon_span
            ),
            maxzoom=raster_maxzoom,
            tile_size=256,
            format="png",
        )

    if tile_token != "vector":
        return None

    # In multi_tenant the scope is bound to the active tenant, so a token
    # minted for tenant A cannot be replayed in tenant B even when both share a
    # table_name.
    exp = round_expiry()
    scope = signed_scope(dataset.table_name)
    sig = generate_tile_signature(scope, exp)

    return VectorTileToken(
        kind="vector",
        sig=sig,
        exp=exp,
        scope=scope,
        expires_in=exp - int(time.time()),
        tile_url_template=vector_tile_template(
            dataset.table_name,
            dataset.tile_cache_version,
            dataset.publication_version,
            {"sig": sig, "exp": exp, "scope": scope},
        )
        if dataset.geometry_type is not None
        else None,
    )


async def _enforce_tile_token_access(
    db: AsyncSession,
    dataset: Any,
    dataset_id: uuid.UUID,
    user: Identity | None,
    port: Any,
    user_roles: set[str] | None = None,
) -> None:
    """Status-aware access gate for the tile-token endpoints.

    Mirrors ``_resolve_raster_access`` so vector and raster token minting
    deny identically, and every denial reads as a missing dataset:
    - non-public + anonymous -> 404
    - non-public + authenticated -> full RBAC (404 if denied)
    - public + unpublished + non-owner -> 404 (closes the anon egress leak)
    - public + published -> as the permission extension decides (404 if denied)

    ``user_roles`` saves the role lookup when the caller already holds them.
    Raises HTTPException on denial; returns None on allow.
    """
    record = dataset.record
    if record.visibility != "public":
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )
        await port.check_dataset_access(
            db, dataset, dataset_id, user, user_roles=user_roles
        )
        return

    # Public dataset: still block non-published for non-owners.
    if record.record_status != "published":
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )
        if user_roles is None:
            user_roles = await port.get_user_roles(db, user)
        if "admin" not in user_roles and record.created_by != user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )
    elif (
        await public_dataset_cache_scope(
            db, dataset_id, user, dataset, user_roles=user_roles
        )
        is None
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
        )


@router.get(
    "/token/{dataset_id}/",
    response_model=VectorTileToken | RasterTileToken,
    summary="Create a tile token",
)
@limiter.exempt
async def get_tile_token(
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> VectorTileToken | RasterTileToken:
    """Generate a tile token for a dataset.

    For vector datasets: returns HMAC-signed token (sig, exp, scope, expires_in).
    For raster datasets: returns tile URL template and metadata.

    Both responses include a discriminated ``kind`` field.

    A public, published dataset needs no authentication. Any other dataset
    needs a caller with access to it, and answers 404 to everyone else,
    anonymous callers included, exactly as an unknown dataset does.
    """
    from app.modules.catalog.datasets.domain.models import Dataset as DatasetORM

    port = get_processing_port()
    result = await db.execute(
        select(DatasetORM)
        .options(joinedload(DatasetORM.record))
        .where(DatasetORM.id == dataset_id)
    )
    dataset = result.scalar_one_or_none()

    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
        )

    await _enforce_tile_token_access(db, dataset, dataset_id, user, port)

    raster_asset = None
    if capabilities(dataset.record.record_type).tile_token == "raster":
        raster_asset_result = await db.execute(
            select(RasterAsset).where(RasterAsset.dataset_id == dataset.id)
        )
        raster_asset = raster_asset_result.scalar_one_or_none()

    token = _build_tile_token_for_dataset(
        dataset,
        raster_asset,
        withhold_bounds=dataset.id in await _refused_mosaics(db, [dataset]),
    )
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_NO_TILES_DETAIL
        )
    return token


@router.post(
    "/tokens/",
    response_model=TileTokenBatchResponse,
    summary="Create tile tokens for several datasets",
)
@limiter.exempt
async def get_tile_tokens_batch(
    body: TileTokenBatchRequest,
    request: Request,
    user: Identity | None = Depends(get_optional_user_fail_open),
    embed_token: str | None = Header(default=None, alias="X-Embed-Token"),
    db: AsyncSession = Depends(get_db),
) -> TileTokenBatchResponse:
    """Generate tile tokens for up to 50 datasets in one request.

    The list must hold between 1 and 50 ids, and a request outside that is 422.

    One round trip in place of one request per dataset, which is what a map
    with many layers would otherwise need.

    A dataset that cannot be found or cannot be authorized does not fail the
    batch: that id maps to ``{"error": "..."}`` in the response instead, so
    check each entry for an ``error`` key before using it. Duplicate ids are
    collapsed.

    The request as a whole still fails 401 in one case: a request that carried
    a credential which did not resolve and that no capability authorized
    answers 401 rather than a body of per-dataset errors. A request carrying no
    credential is served normally.

    ``X-Embed-Token`` is accepted as a fallback authorization for the datasets
    inside that token's scope, so an embedded map can build a terrain source
    from real bounds and zoom limits.
    """
    from app.modules.catalog.datasets.domain.models import Dataset as DatasetORM

    port = get_processing_port()
    unique_ids = list(dict.fromkeys(body.dataset_ids))

    result = await db.execute(
        select(DatasetORM)
        .options(joinedload(DatasetORM.record))
        .where(DatasetORM.id.in_(unique_ids))
    )
    datasets_by_id = {ds.id: ds for ds in result.scalars().all()}
    raster_dataset_ids = [
        ds.id
        for ds in datasets_by_id.values()
        if capabilities(ds.record.record_type).tile_token == "raster"
    ]
    raster_assets_by_dataset_id: dict[uuid.UUID, RasterAsset] = {}
    if raster_dataset_ids:
        raster_asset_result = await db.execute(
            select(RasterAsset).where(RasterAsset.dataset_id.in_(raster_dataset_ids))
        )
        raster_assets_by_dataset_id = {
            asset.dataset_id: asset for asset in raster_asset_result.scalars().all()
        }

    user_roles = await batch_caller_roles(db, user, datasets_by_id.values())

    # This handler resolves many ids, so "did a capability authorize this
    # request" is answerable only after the loop: the token authorizes a scope,
    # and the loop works out which ids.
    capability_authorized = False

    tokens: dict[str, VectorTileToken | RasterTileToken | dict] = {}
    authorized = []
    # The datasets only the embed token authorized; their templates name it.
    minted_through: dict[uuid.UUID, AcceptedEmbedToken] = {}
    for dataset_id in unique_ids:
        dataset = datasets_by_id.get(dataset_id)
        key = str(dataset_id)
        if dataset is None:
            tokens[key] = {"error": "Dataset not found"}
            continue

        try:
            await _enforce_tile_token_access(
                db, dataset, dataset_id, user, port, user_roles
            )
        except HTTPException as exc:
            # Embed-token capability fallback (fail-closed).
            accepted = (
                await accepted_embed_token(embed_token, dataset_id, db, request)
                if embed_token
                else None
            )
            if accepted is None:
                tokens[key] = {"error": exc.detail}
                continue
            capability_authorized = True
            minted_through[dataset_id] = accepted
        tokens[key] = {}
        authorized.append(dataset)

    refused_mosaics = await _refused_mosaics(db, authorized)
    for dataset in authorized:
        token = _build_tile_token_for_dataset(
            dataset,
            raster_assets_by_dataset_id.get(dataset.id),
            withhold_bounds=dataset.id in refused_mosaics,
            embed_token=minted_through.get(dataset.id),
        )
        tokens[str(dataset.id)] = (
            token if token is not None else {"error": _NO_TILES_DETAIL}
        )

    # The flag above is only set on the fallback arm, which a batch of public
    # datasets never reaches, so the question is asked again here, still with
    # the real validator against a real id, never header presence.
    if not capability_authorized and embed_token:
        for dataset_id in unique_ids:
            if await validate_embed_token_access(embed_token, dataset_id, db, request):
                capability_authorized = True
                break

    # No capability authorized any part of this batch, so the caller's own
    # credential is load-bearing: an unresolvable one gets the fail-closed 401
    # rather than per-dataset errors reading like an empty catalog.
    if not capability_authorized:
        reject_unresolvable_credentials(request, user)

    return TileTokenBatchResponse(tokens=tokens)


def _parse_vector_tile_table(table_path: str) -> str:
    """Extract and validate the data-table name from a tile route path.

    Every malformed path is 400: it names no dataset, so refusing it discloses
    nothing that the route's 404s keep back.
    """
    if not table_path.startswith("data."):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Table path must start with 'data.'",
        )

    table_name = table_path[5:]  # Strip "data." prefix
    if not table_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Table name is required"
        )
    if not _TABLE_NAME_RE.match(table_name):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid table name"
        )
    return table_name


def _validate_tile_coordinates(z: int, x: int, y: int) -> None:
    if z < 0 or z > 22:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Zoom level must be 0-22"
        )

    max_tile = (1 << z) - 1
    if x < 0 or x > max_tile or y < 0 or y > max_tile:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tile coordinates out of range",
        )


# The product's own tile URLs carry the dataset state their page last read:
# the builder and viewer send `tile_cache_version`, the dataset page its
# record's `updated_at`.
_CLIENT_STATE_PARAM = "_v"

# A caller chooses its own version param (`_v` for vector tiles, `v` for
# raster), so one newer than the cached snapshot re-reads it at most once per
# interval for each cache key. The request that claims a read, forced or not,
# runs it on its own session, needing no connection beyond the one it already
# holds, and requests arriving meanwhile wait on the future it publishes.
_FORCED_REREAD_INTERVAL = 1.0  # seconds
_forced_rereads: LRUCache[str, float] = LRUCache(maxsize=256)
_rereads_in_flight: dict[str, asyncio.Future[_DatasetMeta | None]] = {}
_raster_forced_rereads: LRUCache[str, float] = LRUCache(maxsize=256)
_raster_rereads_in_flight: dict[str, asyncio.Future[_RasterMeta | None]] = {}

_Snapshot = TypeVar("_Snapshot")


class _Snapshots(NamedTuple):
    """A metadata cache with the claims and in-flight reads bounding its refreshes."""

    entries: LRUCache
    lock: Any
    ttl: int
    claims: LRUCache
    in_flight: dict


_VECTOR_SNAPSHOTS = _Snapshots(
    _dataset_cache,
    _dataset_cache_lock,
    _DATASET_CACHE_TTL,
    _forced_rereads,
    _rereads_in_flight,
)
_RASTER_SNAPSHOTS = _Snapshots(
    _raster_meta_cache,
    _raster_meta_cache_lock,
    _RASTER_META_CACHE_TTL,
    _raster_forced_rereads,
    _raster_rereads_in_flight,
)


def _client_saw_newer_state(raw: str | None, meta: _DatasetMeta) -> bool:
    """Whether a request's ``_v`` names a newer dataset state than ``meta``.

    A worker-side swap cannot evict this process's snapshot, and the first
    request for the new tiles usually comes from the page that just read the
    new state. A value that is not newer, or is neither spelling, leaves the
    snapshot to its TTL.
    """
    if raw is None or len(raw) > 64:
        return False
    version = _meta_cache_version_segment(raw)
    if version is not None:
        return int(version) > meta.tile_cache_version
    try:
        seen = datetime.fromisoformat(raw)
    except ValueError:
        return False
    return seen.tzinfo is not None and seen > meta.updated_at


def _purged_since(generation: str | None, meta: _DatasetMeta) -> bool:
    """Whether the tile cache was purged for this table after ``meta`` was read.

    An unreadable ``generation`` leaves the snapshot to its TTL: forcing a
    re-read on every request of an outage would hold each one up to
    ``_FORCED_REREAD_INTERVAL``.
    """
    return generation is not None and generation != meta.purge_generation


async def _read_purge_generation(tile_cache: Any, table_name: str) -> str | None:
    return None if tile_cache is None else await tile_cache.generation(table_name)


def _column_fingerprint(dataset_cls: Any) -> Any:
    """The columns and tile column list a tile may carry, hashed by the database.

    The snapshot and the miss probe both select it, so the two compare equal
    exactly when neither column fact changed, whatever else rolled the row's
    tile cache version.
    """
    facts = func.jsonb_build_array(
        dataset_cls.column_info, func.to_jsonb(dataset_cls.tile_columns)
    )
    return func.md5(cast(facts, Text))


def _row_tile_cache_version(value: int | None) -> int:
    return 1 if value is None else value


async def _read_dataset_meta(
    db: AsyncSession, table_name: str, tid: str | None
) -> _DatasetMeta:
    """Read the metadata snapshot for ``table_name``, or raise 404."""
    from app.modules.catalog.datasets.domain.models import Dataset as DatasetORM

    stmt = (
        select(DatasetORM, _column_fingerprint(DatasetORM))
        .options(joinedload(DatasetORM.record))
        .where(DatasetORM.table_name == table_name)
    )
    if is_multi_tenant() and tid is not None:
        # A bare table_name lookup without scoping could return another
        # tenant's dataset when names collide.
        stmt = stmt.where(DatasetORM.tenant_id == tid)

    row = (await db.execute(stmt)).one_or_none()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
        )
    dataset, column_fingerprint = row

    return _DatasetMeta(
        dataset_id=dataset.id,
        record_id=dataset.record_id,
        table_name=dataset.table_name,
        visibility=dataset.record.visibility,
        record_status=dataset.record.record_status,
        created_by=dataset.record.created_by,
        record_type=dataset.record.record_type,
        geometry_type=dataset.geometry_type,
        column_info=dataset.column_info or [],
        tile_cache_ttl=dataset.tile_cache_ttl,
        tile_columns=dataset.tile_columns,
        publication_version=dataset.publication_version or 0,
        tile_cache_version=_row_tile_cache_version(dataset.tile_cache_version),
        updated_at=dataset.record.updated_at,
        column_fingerprint=column_fingerprint,
    )


async def _lead_reread(
    snapshots: _Snapshots,
    key: str,
    reread: asyncio.Future[Any],
    read: Callable[[], Awaitable[_Snapshot]],
    now: float,
) -> _Snapshot:
    """Run a claimed read on the claimant's session and publish the result.

    A failed read hands every waiting request the same error, and a 404 also
    drops the cached entry. A cancelled one publishes ``None``, so a waiting
    request takes the read over instead of inheriting the cancellation.
    """
    try:
        snapshot = await read()
    except BaseException as exc:  # release the waiters however the read ends
        with snapshots.lock:
            if snapshots.in_flight.get(key) is reread:
                del snapshots.in_flight[key]
            if (
                isinstance(exc, HTTPException)
                and exc.status_code == status.HTTP_404_NOT_FOUND
            ):
                # The entry describes a row that is gone. Kept, it would hold
                # each later request to the interval before the same 404.
                snapshots.entries.pop(key, None)
        if isinstance(exc, Exception):
            reread.set_exception(exc)
            # The claimant raises it too, so a future nobody waited on must
            # not be logged as never retrieved.
            reread.exception()
        else:
            reread.set_result(None)
        raise
    with snapshots.lock:
        snapshots.entries[key] = (now, snapshot)
        if snapshots.in_flight.get(key) is reread:
            del snapshots.in_flight[key]
    reread.set_result(snapshot)
    return snapshot


async def _cached_snapshot(
    snapshots: _Snapshots,
    key: str,
    db: AsyncSession,
    *,
    names_newer: Callable[[_Snapshot], bool],
    read: Callable[[], Awaitable[_Snapshot]],
) -> _Snapshot:
    """Return the snapshot cached for ``key``, reading it when missing or stale.

    A snapshot younger than the TTL is served unless ``names_newer`` says the
    request has already seen a newer state. That request gets a snapshot at
    least as new, or else the result of a read that started after it arrived:
    a read already running, or one run earlier in the interval, is not enough
    on its own. Each key allows one such forced re-read per
    ``_FORCED_REREAD_INTERVAL``. A missing or expired entry is read without
    waiting for the interval, and that read opens the interval as a forced
    one does.

    Each read is run by the request that claims it, through its own ``read``,
    so on its own session. The others wait, for the running read or for the
    next interval's, taking the read over if its claimant is cancelled, and
    then judge its result as above. A waiting request first commits ``db`` to
    give its connection back, unless that would commit pending changes.
    """
    arrived = time.monotonic()
    taking_over = False
    while True:
        now = time.monotonic()
        claimed = None
        cooldown = 0.0
        with snapshots.lock:
            cached = snapshots.entries.get(key)
            fresh = cached is not None and now - cached[0] < snapshots.ttl
            if fresh:
                # An entry's timestamp is when the read behind it started.
                read_at, snapshot = cached
                if read_at > arrived or not names_newer(snapshot):
                    return snapshot
            reread = snapshots.in_flight.get(key)
            if reread is None:
                claimed_at = snapshots.claims.get(key)
                if (
                    not fresh
                    or taking_over
                    or claimed_at is None
                    or now - claimed_at >= _FORCED_REREAD_INTERVAL
                ):
                    snapshots.claims[key] = now
                    reread = claimed = asyncio.get_running_loop().create_future()
                    snapshots.in_flight[key] = reread
                else:
                    cooldown = claimed_at + _FORCED_REREAD_INTERVAL - now
        if claimed is not None:
            return await _lead_reread(snapshots, key, claimed, read, now)
        await release_connection(db)
        if reread is None:
            await asyncio.sleep(cooldown)
        else:
            # A cancelled claimant publishes None; its read is then taken over.
            taking_over = await asyncio.shield(reread) is None


async def _resolve_dataset_meta(
    table_name: str, db: AsyncSession, client_state: str | None = None
) -> _DatasetMeta:
    """Look up dataset metadata with a short in-memory cache.

    In ``multi_tenant`` the cache key is ``{tid}:{table_name}`` and the
    query adds a ``tenant_id`` filter, closing the cross-dataset authz leak
    on the data plane. In ``single_tenant`` the key is the bare
    ``table_name``.

    The tile cache key is derived from THIS snapshot, the same one that
    decides visibility and record_status, so it can never be staler than the
    authorization that admitted the request. Re-reading the counter alone
    would leave that decision on the stale row and fix nothing, so a
    ``client_state`` newer than the cached snapshot re-reads the whole row,
    as ``_cached_snapshot`` describes.

    So does a tile cache purge of the table since the snapshot was read. Every
    edit to the tile column list or the columns purges after it commits, and a
    read records the purge generation before it reads the row, so a snapshot
    that predates the edit never picks the tile key or the columns again,
    wherever the tile cache is shared. That costs one tile cache read per
    request. A miss also checks the snapshot's column facts against the
    catalog before rendering (``_assert_dataset_still_registered``), so a miss
    never starts rendering from a column list older than the catalog's, even
    when the generation fails.
    """
    # Fail before consulting even the in-memory cache: an unresolved request
    # must never reuse a single-tenant bare-key entry after a mode transition.
    tid = _require_tile_tenant_context()
    cache_key = f"{tid}:{table_name}" if tid is not None else table_name
    generation = await _read_purge_generation(get_tile_cache(), table_name)

    async def read() -> _DatasetMeta:
        # The generation this request read is older than the row read below,
        # which is all the comparison needs.
        meta = await _read_dataset_meta(db, table_name, tid)
        return meta._replace(purge_generation=generation)

    return await _cached_snapshot(
        _VECTOR_SNAPSHOTS,
        cache_key,
        db,
        names_newer=lambda meta: (
            _client_saw_newer_state(client_state, meta)
            or _purged_since(generation, meta)
        ),
        read=read,
    )


def _embed_token_refused() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid or expired embed token, or dataset not in scope",
    )


def _refuse_unseen_tile(request: Request) -> NoReturn:
    """Refuse an anonymous caller a dataset it cannot see, as for a missing one.

    A non-public dataset, an unpublished one and a missing table or dataset id
    all answer alike, so a refusal never confirms that the dataset exists.
    Signature parameters that did not authorize get 403, the status map
    clients re-mint a template on once it ages out; a request without them
    gets 404.
    """
    if all(request.query_params.get(k) for k in ("sig", "exp", "scope")):
        code, detail = status.HTTP_403_FORBIDDEN, "Invalid or expired signature"
    else:
        code, detail = status.HTTP_404_NOT_FOUND, "Dataset not found"
    capability_declined(request, None, HTTPException(status_code=code, detail=detail))


async def _resolve_dataset_meta_for_serving(
    request: Request,
    table_name: str,
    db: AsyncSession,
    user: Identity | None,
    seen_version: str | None = None,
) -> _DatasetMeta:
    """Resolve tile metadata, applying the credential rule if the lookup fails.

    ``seen_version``, a tile cache version the catalog has already reported,
    takes the place of the request's ``_v``.

    Must run BEFORE ``_authorize_vector_tile_request`` — a tile URL carries
    a TABLE NAME, and the capability arms need the dataset id only this
    lookup produces. Running it later would reach 404 with the credential
    rule never applied: a dead bearer naming a missing table gets "not
    found" while the raster route answers 401 for the identical shape.

    No capability can be skipped here: an embed token authorizes dataset
    IDs, and this exit is exactly the case where there is no id to authorize.
    A missing table is refused as ``_authorize_vector_tile_request`` refuses
    a dataset the same caller cannot see.
    """
    try:
        return await _resolve_dataset_meta(
            table_name,
            db,
            seen_version or request.query_params.get(_CLIENT_STATE_PARAM),
        )
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            capability_declined(request, user, exc)
        if request.headers.get("X-Embed-Token"):
            capability_declined(request, user, _embed_token_refused())
        if user is None:
            _refuse_unseen_tile(request)
        capability_declined(request, user, exc)


class _SnapshotOutdated(Exception):
    """The catalog row's columns or tile column list differ from the request's snapshot."""

    def __init__(self, tile_cache_version: int) -> None:
        super().__init__(tile_cache_version)
        self.tile_cache_version = tile_cache_version


async def _assert_dataset_still_registered(
    db: AsyncSession,
    *,
    dataset_id: uuid.UUID,
    table_name: str,
    tid: Any,
    snapshot: _DatasetMeta,
) -> None:
    """Refuse a cached authorization the catalog no longer backs.

    ``_resolve_dataset_meta`` answers a cache hit without touching the
    database, so for up to ``_DATASET_CACHE_TTL`` seconds a worker keeps
    authorizing against a row that may already be deleted — and the
    schema's default privileges make a same-named ``CREATE TABLE
    data.roads`` readable by the tile role, so a deleted dataset's cached
    ``public`` visibility could carry a stranger's rows to anonymous
    callers. ``_evict_dataset_meta`` cannot close this alone: it is
    process-local, and every uvicorn worker holds a private LRU.

    Position is exact: the first statement past the tile-byte-cache
    short-circuit, so a cache hit still costs zero round-trips, and before
    anything below acts on the cached authorization.
    ``test_both_tile_endpoints_ask_before_they_act`` pins it.

    Pins id and table_name together: a liveness check, not an existence
    check, so a surviving row repointed at a different relation can't
    authorize a read of the old name. Runs unconditionally, including on a
    cache miss, since threading cache-hit state through would let a caller
    skip the check by getting that flag wrong.

    The same read returns the row's ``_column_fingerprint``. One that differs
    from ``snapshot``'s raises ``_SnapshotOutdated`` with the row's tile cache
    version: the snapshot's column list decides what the tile may carry, and
    the purge generation that otherwise retires it can be unreadable, lost,
    or confined to the editing worker's memory. A version rolled by feature
    writes alone leaves the fingerprint, and the tile, unchanged.

    Scope: every caller reading a ``data``-schema relation off cached
    authorization (vector and cluster, via ``_acquire_and_serve_tile``). The
    raster proxy is not covered: it resolves to an object-storage asset, with
    no relation to substitute.
    """
    from app.modules.catalog.datasets.domain.models import Dataset as DatasetORM

    stmt = select(DatasetORM.tile_cache_version, _column_fingerprint(DatasetORM)).where(
        DatasetORM.id == dataset_id,
        DatasetORM.table_name == table_name,
    )
    if is_multi_tenant() and tid is not None:
        # Mirrors the _resolve_dataset_meta filter so the probe cannot be
        # satisfied by another tenant's row carrying the same table_name.
        stmt = stmt.where(DatasetORM.tenant_id == tid)

    registered = (await db.execute(stmt)).one_or_none()

    # Hand the API-pool connection back before returning, or every tile would
    # occupy one through its PostGIS query and gzip. Read-only, so the rollback
    # discards nothing.
    await db.rollback()

    if registered is not None:
        version, column_fingerprint = registered
        if column_fingerprint == snapshot.column_fingerprint:
            return
        version = _row_tile_cache_version(version)
        _evict_outdated_dataset_meta(table_name, version, column_fingerprint)
        raise _SnapshotOutdated(version)

    # Drop the entry that got us here so the next request re-resolves and 404s
    # in _resolve_dataset_meta, rather than re-paying this probe for the TTL.
    _evict_dataset_meta(table_name)
    logger.warning(
        "Tile refused: cached dataset metadata outlived its catalog row",
        table_name=table_name,
        dataset_id=str(dataset_id),
    )
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
    )


async def _serve_on_current_snapshot(
    serve: Callable[[str | None], Awaitable[Response]],
) -> Response:
    """Run ``serve``, and once more on a re-read snapshot if its own was outdated.

    The probe has evicted every snapshot older than the row or holding other
    column facts, including one whose columns changed without a version roll,
    so the retry reads the row again. It also passes ``serve`` the version the
    catalog reported, so a snapshot cached since must be at least that new. A
    snapshot outdated again during the retry answers the retryable 429.
    """
    try:
        return await serve(None)
    except _SnapshotOutdated as outdated:
        seen_version = str(outdated.tile_cache_version)
    try:
        return await serve(seen_version)
    except _SnapshotOutdated:
        raise tile_busy_error() from None


def _demote_prewarmed_cache_scope(
    request: Request, meta: _DatasetMeta, cache_scope: str
) -> str:
    """Narrow the cache scope to what the request's own version params allow.

    A ``_v`` still newer than the snapshot serving the request means these
    bytes can predate a state the page has already read, so no cache may keep
    them under that URL. The emitted vector template also carries the
    publication version, and a caller supplying the counter an unpublish is
    about to make current would otherwise fill that shared-cache key with
    bytes from before the transition. A key in the query would put the
    credential into a shared cache's key, so that response is never shared.
    """
    if _client_saw_newer_state(request.query_params.get(_CLIENT_STATE_PARAM), meta):
        return "no-store"
    if cache_scope == "public" and (
        _cache_key_arg_values(request, "api_key")
        or _cache_key_version_mismatch(
            _cache_key_arg_values(request, TILE_PUBLICATION_VERSION_PARAM),
            meta.publication_version,
        )
    ):
        return "private"
    return cache_scope


async def _authorize_vector_tile_request(
    request: Request,
    meta: _DatasetMeta,
    db: AsyncSession,
    *,
    sig: str | None,
    exp: int | None,
    scope: str | None,
    user: Identity | None,
) -> str:
    """Authorize direct vector-tile access and return cache scope.

    A valid signature authorizes ahead of the visibility split, so it carries
    the minter's access to an unpublished draft as the raster route does. A
    non-public dataset then admits a resolved caller with access to it, and a
    public, published one a caller the permission extension admits. Only
    public + published is shared, and only when an anonymous caller would be
    admitted.
    """
    embed_token_header = request.headers.get("X-Embed-Token")
    if embed_token_header:
        is_valid = await validate_embed_token_access(
            embed_token_header, meta.dataset_id, db, request
        )
        if not is_valid:
            capability_declined(request, user, _embed_token_refused())
        return "private"

    if await _signed_template_authorizes(
        db,
        meta.dataset_id,
        meta.table_name,
        meta.publication_version,
        sig=sig,
        exp=exp,
        scope=scope,
    ):
        # Ahead of the visibility split, as on the raster route. Every minter
        # gates a draft to its owner or an admin, so a signature for one
        # delegates access its holder already had.
        return await capability_cache_scope(
            db, meta.dataset_id, meta.visibility, meta.record_status
        )

    if meta.visibility != "public":
        if user is not None:
            # As on the raster route, the caller's own access is another way in,
            # so an aged-out signature falls through here. The live row decides,
            # never the snapshot, so a revoked grant applies on the next request.
            port = get_processing_port()
            dataset = await port.get_dataset(db, meta.dataset_id)
            if dataset is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
                )
            await port.check_dataset_access(db, dataset, meta.dataset_id, user)
            return "private"
        _refuse_unseen_tile(request)

    # Both capability arms above have declined, so everything from here is
    # decided by who is asking, and a supplied credential that failed to
    # resolve gets the fail-closed 401.
    reject_unresolvable_credentials(request, user)

    # A public dataset that is not published is hidden from everyone but its
    # owner or an admin.
    if meta.record_status != "published":
        if user is None:
            _refuse_unseen_tile(request)
        port = get_processing_port()
        user_roles = await port.get_user_roles(db, user)
        if "admin" not in user_roles and meta.created_by != user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
            )
        # An owner or admin previewing an unpublished public dataset is
        # authorized, but the tiles must not enter the shared (auth-less)
        # cache or they would replay to anonymous callers.
        return "private"

    cache_scope = await public_dataset_cache_scope(db, meta.dataset_id, user)
    if cache_scope is None:
        _refuse_unseen_tile(request)
    return cache_scope


def _is_point_geometry(geometry_type: str | None) -> bool:
    return "POINT" in (geometry_type or "").upper()


def _ensure_vector_tile_dataset(meta: _DatasetMeta) -> None:
    if capabilities(meta.record_type).tile_token != "vector":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This dataset has no vector tiles",
        )


def _ensure_clusterable_dataset(meta: _DatasetMeta) -> None:
    if meta.record_type != "vector_dataset" or not _is_point_geometry(
        meta.geometry_type
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cluster tiles require a vector point dataset",
        )


def _cluster_cache_table_key(
    table_name: str,
    *,
    dataset_id: uuid.UUID,
    publication_version: int,
    tile_cache_version: int,
    cluster_radius: int,
    cluster_max_zoom: int,
    filter_digest: str | None = None,
) -> str:
    # The version tag pins the cluster SQL semantics and the cache entry
    # layout (cache_key.tile_cache_entry). Bump it whenever either changes, or
    # a deploy keeps serving stale cluster tiles until TTL expiry.
    generation = _generation_table_key(
        table_name, dataset_id, publication_version, tile_cache_version
    )
    key = f"{generation}:cluster:v4:r{cluster_radius}:z{cluster_max_zoom}"
    return f"{key}:f{filter_digest}" if filter_digest else key


async def _acquire_and_serve_tile(
    *,
    request: Request,
    table_name: str,
    z: int,
    x: int,
    y: int,
    tid: Any,
    schema: str,
    query_callable: Any,
    tile_cache: Any,
    cache_key: str,
    cache_ttl: int,
    base_headers: dict[str, str],
    cols_cache_key: str = "",
    mode: str = "vector",
    log_event: str = "tile_access",
    log_extra: dict | None = None,
) -> Response:
    """Shared acquire, bind-role, run-query, gzip, cache and respond core.

    Both the vector and cluster endpoints supply a ``query_callable`` (async
    ``(pool, conn) -> RenderedTile | None``) plus a cache key; this owns the
    shared scaffold: bounded tile-pool acquire, a single-connection
    transaction with per-tenant role/search_path bind, error mapping
    (pool acquire timeout -> 429, query timeout or broad Exception -> 503),
    empty-tile caching (-> 204), gzip offload, cache write, usage event, and
    the ETag/304 response.

    Callers own cache hits, tenant/global admission and cold rehydration.
    """
    try:
        pool = get_tile_pool()
    except RuntimeError as exc:
        logger.warning(
            "Tile pool unavailable",
            table_name=table_name,
            mode=mode,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tile service unavailable",
        )

    # Releasing the connection can itself time out and replace the 503 below.
    query_timed_out = False
    # SET LOCAL role and schema bindings must share the query transaction to
    # survive PgBouncer transaction pooling.
    try:
        # Bounded, so an exhausted pool sheds through the 429 below rather
        # than parking the request until the client gives up.
        async with pool.acquire(timeout=TILE_POOL_ACQUIRE_TIMEOUT_SECONDS) as tile_conn:
            try:
                async with tile_conn.transaction():
                    # Bound before the tile query: geolens_reader in
                    # single_tenant, the tenant reader role in multi_tenant.
                    await set_tenant_role_for_tile_request(tile_conn, tid)
                    tile = await query_callable(pool, tile_conn)
            except asyncio.TimeoutError:
                # A query that outruns the command timeout will again, so a
                # retry hint would only repeat the work.
                query_timed_out = True
                logger.warning(
                    "Tile query timeout",
                    table_name=table_name,
                    mode=mode,
                    z=z,
                    x=x,
                    y=y,
                )
                raise tile_unavailable_error()
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        if query_timed_out:
            raise tile_unavailable_error()
        logger.warning(
            "Tile pool acquire timeout",
            table_name=table_name,
            mode=mode,
            z=z,
            x=x,
            y=y,
        )
        raise tile_busy_error()
    except Exception as exc:  # broad: tile query spans MVT SQL/PostGIS — varied DB errors map to a controlled 503 with logged context
        logger.exception(
            "Tile query failed",
            table_name=table_name,
            mode=mode,
            z=z,
            x=x,
            y=y,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tile service unavailable",
        )

    if tile is None:
        # Empty tiles are cached to avoid repeated PostGIS queries for sparse
        # datasets.
        if tile_cache is not None:
            await tile_cache.set(
                cache_key, z, x, y, b"", ttl=cache_ttl, cols_key=cols_cache_key
            )
        # Reuses the tile's Cache-Control, minus Content-Encoding, because a
        # 204 has no body.
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={k: v for k, v in base_headers.items() if k != "Content-Encoding"},
        )

    logger.debug(log_event, table_name=table_name, z=z, x=x, y=y, **(log_extra or {}))

    await _emit_tile_usage_event(table_name)

    # gzip is CPU-bound, so offload to a thread so the event loop isn't
    # stalled compressing wide low-zoom tiles. mtime=0 makes the gzip stream
    # deterministic so the content-hash ETag is stable across requests.
    compressed = await asyncio.to_thread(gzip.compress, tile.mvt, 6, mtime=0)
    if tile_cache is not None:
        entry = tile_cache_entry(compressed, sampled=tile.sampled)
        await tile_cache.set(
            cache_key, z, x, y, entry, ttl=cache_ttl, cols_key=cols_cache_key
        )

    return _tile_response(request, compressed, base_headers, sampled=tile.sampled)


@router.get(
    "/clusters/{table_path:path}/{z:int}/{x:int}/{y:int}.pbf",
    response_class=Response,
    responses={
        200: binary_response("The vector tile", "application/vnd.mapbox-vector-tile"),
        429: RATE_LIMIT_RESPONSE,
    },
    summary="Get a clustered vector tile",
    dependencies=[Depends(read_committed_session)],
)
@limiter.exempt
async def cluster_tile_endpoint(
    request: Request,
    table_path: str,
    z: int,
    x: int,
    y: int,
    sig: str | None = None,
    exp: int | None = None,
    scope: str | None = None,
    cols: str | None = None,
    cols_only: bool = Query(
        False,
        description="Carry only the columns named by `cols`, at every zoom.",
    ),
    cluster_radius: int = Query(48, ge=1, le=256),
    cluster_max_zoom: int = Query(14, ge=0, le=22),
    layer_filter: str | None = Query(None, alias="filter", max_length=4096),
    db: AsyncSession = Depends(get_db),
    user: Identity | None = Depends(get_optional_user_fail_open),
) -> Response:
    """Serve a server-side clustered vector tile for a point dataset.

    URL pattern: ``/tiles/clusters/data.{table_name}/{z}/{x}/{y}.pbf``

    Authorization matches the plain vector tile route, in three cases. A
    public, published dataset is readable without credentials. A non-public
    dataset needs valid signature parameters (``sig``, ``exp``, ``scope``), an
    embed token scoped to it, or an API key (``X-Api-Key`` header or
    ``api_key`` query parameter) or bearer token for a caller with access to
    it. A public dataset that is not yet published is readable by its owner,
    by an admin, with an embed token, or with valid signature parameters. A
    caller who cannot see the dataset gets the answer an unknown table gets,
    so a refusal never discloses that the table exists: 403 when an embed
    token, or an anonymous request's signature parameters, did not authorize
    it, and 404 otherwise.

    A request that no capability authorized and that carried a credential which
    did not resolve is refused with 401 rather than served as an anonymous
    read, so an expired token is rejected instead of being silently downgraded.
    A request sending no credential is served normally.

    ``cluster_radius`` is a screen-pixel distance, the same units MapLibre's
    ``clusterRadius`` uses, and ``cluster_max_zoom`` is the last zoom at which
    features are grouped. ``filter`` is an optional CQL2-JSON expression over
    the dataset's attribute columns, as the OGC items ``filter`` takes; only the
    points it keeps are clustered. An invalid expression responds 400. ``cols``
    works as it does on the vector route, and
    the named columns are projected onto the unclustered features, so
    data-driven styling and popups keep working here too.

    Requires a vector point dataset; another record type responds 400, as does
    a malformed table path or an out-of-range tile coordinate.

    A tile holding no features answers 204, and a repeat request whose
    ``If-None-Match`` matches answers 304. When more than 100,000 points fall
    in or next to the tile, or it would hold more than 50,000 features, it
    holds a fixed sample and carries ``X-GeoLens-Tile-Sampled: true``. Where a deployment runs cold storage,
    a dataset still being restored answers 202 with a job id to poll. Requests
    answer 429 with ``Retry-After`` when the per-process capacity for uncached
    renders stays full for a short wait, tile-pool acquisition times out, or the
    configured per-tenant concurrency limit is exceeded. A tile query that
    exceeds the pool's per-command timeout answers 503 without ``Retry-After``
    and is not cached, as does any other failure serving the tile.
    """
    # A retry runs after the session rolled back, which expires an ORM user.
    caller = IdentitySnapshot.of(user) if user is not None else None
    return await _serve_on_current_snapshot(
        lambda seen_version: _serve_cluster_tile(
            request,
            table_path,
            z,
            x,
            y,
            sig=sig,
            exp=exp,
            scope=scope,
            cols=cols,
            cols_only=cols_only,
            cluster_radius=cluster_radius,
            cluster_max_zoom=cluster_max_zoom,
            layer_filter=layer_filter,
            db=db,
            user=caller,
            seen_version=seen_version,
        )
    )


async def _serve_cluster_tile(
    request: Request,
    table_path: str,
    z: int,
    x: int,
    y: int,
    *,
    sig: str | None,
    exp: int | None,
    scope: str | None,
    cols: str | None,
    cols_only: bool,
    cluster_radius: int,
    cluster_max_zoom: int,
    layer_filter: str | None,
    db: AsyncSession,
    user: Identity | None,
    seen_version: str | None,
) -> Response:
    """Serve ``cluster_tile_endpoint`` on one metadata snapshot."""
    table_name = _parse_vector_tile_table(table_path)
    _validate_tile_coordinates(z, x, y)
    meta = await _resolve_dataset_meta_for_serving(
        request, table_name, db, user, seen_version
    )
    cache_scope = await _authorize_vector_tile_request(
        request,
        meta,
        db,
        sig=sig,
        exp=exp,
        scope=scope,
        user=user,
    )
    cache_scope = _demote_prewarmed_cache_scope(request, meta, cache_scope)
    # After authorization: "not a point dataset" is a property of the resource,
    # and answering it earlier would tell an unauthorized caller that a private
    # dataset exists and what geometry it holds.
    _ensure_clusterable_dataset(meta)

    # Keyed on the effective projection, so `z`, the allowlist and the mode all
    # reach it; the cluster query emits its own `point_count`/`cluster_id`, so
    # a `cols=` naming one changes nothing.
    additional_columns, cols_cache_key = parse_cols_param(
        cols,
        meta.column_info,
        z,
        tile_columns=meta.tile_columns,
        mode="cluster",
        cols_only=cols_only,
    )

    filter_digest = cluster_filters.validated_digest(layer_filter)

    cache_ttl = meta.tile_cache_ttl or settings.tile_cache_ttl

    # In multi_tenant the cluster cache key is prefixed with the tenant id so
    # two tenants sharing a table_name never share cached cluster tiles.
    _cluster_tid = _require_tile_tenant_context()
    _cluster_tenant_prefix = f"{_cluster_tid}:" if _cluster_tid is not None else ""
    _cluster_limiter, _cluster_cache_control = _get_tile_serving_controls(
        str(_cluster_tid or "anon")
    )
    cluster_cache_key = _cluster_tenant_prefix + _cluster_cache_table_key(
        table_name,
        dataset_id=meta.dataset_id,
        publication_version=meta.publication_version,
        tile_cache_version=meta.tile_cache_version,
        cluster_radius=cluster_radius,
        cluster_max_zoom=cluster_max_zoom,
        filter_digest=filter_digest,
    )

    tile_cache = get_tile_cache()
    if tile_cache is not None:
        cached = await tile_cache.get(
            cluster_cache_key, z, x, y, cols_key=cols_cache_key, label=table_name
        )
        if cached is not None:
            if len(cached) == 0:
                return Response(
                    status_code=status.HTTP_204_NO_CONTENT,
                    headers=_serving_tile_headers(
                        cache_scope,
                        cache_ttl,
                        _cluster_cache_control,
                        empty=True,
                    ),
                )
            return _cached_tile_response(
                request,
                cached,
                _serving_tile_headers(cache_scope, cache_ttl, _cluster_cache_control),
            )

    tenant_sem = _cluster_limiter if is_multi_tenant() else None
    # Authorization is complete; admission waits must not retain an API connection.
    await db.rollback()
    async with tile_render_slot(tenant_sem):
        # Recheck catalog registration before cold storage or rendering acts on
        # cached authorization; byte-cache hits need no database round trip.
        await _assert_dataset_still_registered(
            db,
            dataset_id=meta.dataset_id,
            table_name=table_name,
            tid=_cluster_tid,
            snapshot=meta,
        )

        # Cold storage must be ready before querying; uses the cached status.
        _cluster_cold_result = await _check_cold_rehydrate(
            table_name,
            meta.record_status,
            str(_cluster_tid) if _cluster_tid is not None else "",
        )
        if _cluster_cold_result is not None:
            return _cluster_cold_result

        compiled_filter = await cluster_filters.compile_filter(
            db, table_name, layer_filter, meta.tile_columns
        )
        if compiled_filter:
            await db.rollback()
        tid = _require_tile_tenant_context()
        _schema = tenant_data_schema(tid)

        async def _run_cluster_query(pool: Any, conn: Any) -> bytes | None:
            return await get_cluster_tile(
                pool,
                table_name,
                z,
                x,
                y,
                meta.column_info,
                tile_columns=meta.tile_columns,
                additional_columns=additional_columns,
                cols_only=cols_only,
                cluster_radius=cluster_radius,
                cluster_max_zoom=cluster_max_zoom,
                conn=conn,
                schema=_schema,
                filter_sql=compiled_filter.sql if compiled_filter else None,
                filter_params=compiled_filter.params if compiled_filter else (),
            )

        return await _acquire_and_serve_tile(
            request=request,
            table_name=table_name,
            z=z,
            x=x,
            y=y,
            tid=tid,
            schema=_schema,
            query_callable=_run_cluster_query,
            tile_cache=tile_cache,
            cache_key=cluster_cache_key,
            cache_ttl=cache_ttl,
            base_headers=_serving_tile_headers(
                cache_scope, cache_ttl, _cluster_cache_control
            ),
            mode="cluster",
            log_event="cluster_tile_access",
            log_extra={
                "dataset_id": str(meta.record_id),
                "cluster_radius": cluster_radius,
                "cluster_max_zoom": cluster_max_zoom,
                "scope": scope or cache_scope,
            },
            cols_cache_key=cols_cache_key,
        )


@router.get(
    "/{table_path:path}/{z:int}/{x:int}/{y:int}.pbf",
    response_class=Response,
    responses={
        200: binary_response("The vector tile", "application/vnd.mapbox-vector-tile"),
        429: RATE_LIMIT_RESPONSE,
    },
    summary="Get a vector tile",
    dependencies=[Depends(read_committed_session)],
)
@limiter.exempt
async def tile_endpoint(
    request: Request,
    table_path: str,
    z: int,
    x: int,
    y: int,
    sig: str | None = None,
    exp: int | None = None,
    scope: str | None = None,
    cols: str | None = None,
    cols_only: bool = Query(
        False,
        description="Carry only the columns named by `cols`, at every zoom.",
    ),
    db: AsyncSession = Depends(get_db),
    user: Identity | None = Depends(get_optional_user_fail_open),
) -> Response:
    """Serve a vector tile as gzipped MVT binary.

    URL pattern: ``/tiles/data.{table_name}/{z}/{x}/{y}.pbf``

    A public, published dataset is readable without credentials. A non-public
    dataset needs valid signature parameters (``sig``, ``exp``, ``scope``), an
    embed token scoped to it, or an API key (``X-Api-Key`` header or
    ``api_key`` query parameter) or bearer token for a caller with access to
    it. A tile served on the caller's credentials is marked private, so no
    shared cache stores it, and a tile requested with ``api_key`` in the query
    is never marked public. A public dataset that is not yet published is
    readable by its owner, by an admin, with an embed token, or with valid
    signature parameters. A caller who cannot see the dataset gets the answer
    an unknown table gets, so a refusal never discloses that the table exists:
    403 when an embed token, or an anonymous request's signature parameters,
    did not authorize it, and 404 otherwise. A dataset without vector tiles,
    such as a raster, is 404 once the caller is authorized to see it.

    A request that no capability authorized and that carried a credential which
    did not resolve is refused with 401 rather than served as an anonymous
    read. A request sending no credential is served normally.

    `cols` is a runtime opt-in for additional attribute columns the client
    needs at all zooms (e.g. data-driven styling columns referenced by
    MapLibre paint expressions). Format: comma-separated column names.
    Each name is validated against the dataset column list before it
    flows into the MVT projection; invalid names are silently dropped.
    Does not need to be signed — `sig` already authorizes dataset
    access and `cols` can only project columns the caller already has
    REST access to.

    A malformed table path or an out-of-range tile coordinate answers 400. A
    tile holding no features answers 204, and a repeat request whose
    ``If-None-Match`` matches answers 304. When the tile holds more than 50,000
    features, it carries a fixed sample of them spread across the tile and
    ``X-GeoLens-Tile-Sampled: true``. Where a deployment runs cold storage,
    a dataset still being restored answers 202 with a job id to poll. Requests
    answer 429 with ``Retry-After`` when the per-process capacity for uncached
    renders stays full for a short wait, tile-pool acquisition times out, or the
    configured per-tenant concurrency limit is exceeded. A tile query that
    exceeds the pool's per-command timeout answers 503 without ``Retry-After``
    and is not cached, as does any other failure serving the tile.
    """
    # A retry runs after the session rolled back, which expires an ORM user.
    caller = IdentitySnapshot.of(user) if user is not None else None
    return await _serve_on_current_snapshot(
        lambda seen_version: _serve_vector_tile(
            request,
            table_path,
            z,
            x,
            y,
            sig=sig,
            exp=exp,
            scope=scope,
            cols=cols,
            cols_only=cols_only,
            db=db,
            user=caller,
            seen_version=seen_version,
        )
    )


async def _serve_vector_tile(
    request: Request,
    table_path: str,
    z: int,
    x: int,
    y: int,
    *,
    sig: str | None,
    exp: int | None,
    scope: str | None,
    cols: str | None,
    cols_only: bool,
    db: AsyncSession,
    user: Identity | None,
    seen_version: str | None,
) -> Response:
    """Serve ``tile_endpoint`` on one metadata snapshot."""
    table_name = _parse_vector_tile_table(table_path)
    _validate_tile_coordinates(z, x, y)
    meta = await _resolve_dataset_meta_for_serving(
        request, table_name, db, user, seen_version
    )
    cache_scope = await _authorize_vector_tile_request(
        request,
        meta,
        db,
        sig=sig,
        exp=exp,
        scope=scope,
        user=user,
    )
    cache_scope = _demote_prewarmed_cache_scope(request, meta, cache_scope)
    # After authorization, as in the cluster route, so the refusal never
    # describes a dataset the caller cannot see.
    _ensure_vector_tile_dataset(meta)

    columns = meta.column_info

    # The cache key comes from the effective projection, not the request, so
    # `z` and the allowlist have to reach it. At z >= 10 every valid subset
    # collapses onto one entry.
    additional_columns, cols_cache_key = parse_cols_param(
        cols, columns, z, tile_columns=meta.tile_columns, cols_only=cols_only
    )

    cache_ttl = meta.tile_cache_ttl or settings.tile_cache_ttl

    _tile_tid = _require_tile_tenant_context()
    _tile_cache_key = tile_cache_key(
        table_name,
        meta.dataset_id,
        meta.publication_version,
        meta.tile_cache_version,
        _tile_tid,
    )
    _tile_serving_limiter, _tile_cache_control = _get_tile_serving_controls(
        str(_tile_tid or "anon")
    )

    tile_cache = get_tile_cache()
    if tile_cache is not None:
        cached = await tile_cache.get(
            _tile_cache_key, z, x, y, cols_key=cols_cache_key, label=table_name
        )
        if cached is not None:
            if len(cached) == 0:
                # The empty sentinel: the tile was confirmed empty earlier.
                return Response(
                    status_code=status.HTTP_204_NO_CONTENT,
                    headers=_serving_tile_headers(
                        cache_scope,
                        cache_ttl,
                        _tile_cache_control,
                        empty=True,
                    ),
                )
            return _cached_tile_response(
                request,
                cached,
                _serving_tile_headers(cache_scope, cache_ttl, _tile_cache_control),
            )

    tenant_sem = _tile_serving_limiter if is_multi_tenant() else None
    # Authorization is complete; admission waits must not retain an API connection.
    await db.rollback()
    async with tile_render_slot(tenant_sem):
        # Recheck catalog registration before cold storage or rendering acts on
        # cached authorization; byte-cache hits need no database round trip.
        await _assert_dataset_still_registered(
            db,
            dataset_id=meta.dataset_id,
            table_name=table_name,
            tid=_tile_tid,
            snapshot=meta,
        )

        # Cold-rehydrate seam, before the tile query, on the cached
        # `record_status` (no extra round trip on the hot path). A published or
        # anon-shared dataset is hot, so a public map viewer never sees a 202.
        _cold_result = await _check_cold_rehydrate(
            table_name,
            meta.record_status,
            str(_tile_tid) if _tile_tid is not None else "",
        )
        if _cold_result is not None:
            return _cold_result

        # The shared serving helper binds the tenant role and schema in the
        # query transaction so SET LOCAL survives PgBouncer transaction pooling.
        tid = _require_tile_tenant_context()
        _schema = tenant_data_schema(tid)

        # A serving extension may override Cache-Control for a hosted CDN. The
        # Community default returns None, leaving existing headers unchanged.
        _response_headers = _serving_tile_headers(
            cache_scope, cache_ttl, _tile_cache_control
        )

        async def _run_vector_query(pool: Any, conn: Any) -> bytes | None:
            return await get_tile(
                pool,
                table_name,
                z,
                x,
                y,
                columns,
                tile_columns=meta.tile_columns,
                additional_columns=additional_columns,
                cols_only=cols_only,
                conn=conn,
                schema=_schema,
            )

        return await _acquire_and_serve_tile(
            request=request,
            table_name=table_name,
            z=z,
            x=x,
            y=y,
            tid=tid,
            schema=_schema,
            query_callable=_run_vector_query,
            tile_cache=tile_cache,
            cache_key=_tile_cache_key,
            cache_ttl=cache_ttl,
            base_headers=_response_headers,
            cols_cache_key=cols_cache_key,
            mode="vector",
            log_event="tile_access",
            log_extra={
                "dataset_id": str(meta.record_id),
                "scope": scope or "public",
            },
        )
