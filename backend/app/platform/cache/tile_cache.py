"""Binary tile cache: Redis-backed primary + in-memory LRU fallback.

Stores gzip-compressed MVT tile bytes with configurable TTL, using
``decode_responses=False`` for binary-safe storage (unlike the JSON-based
RedisCacheProvider). All Redis errors are caught and logged, never
propagated to callers.

When ``REDIS_URL`` is unset, ``InMemoryTileCacheProvider`` gives an
LRU fallback bounded by bytes with matching TTL semantics (default 300s,
per-call override).

Hit/miss counters carry a ``table_name`` label; ``_safe_label``
bounds cardinality by collapsing anything not matching the documented
``data.*`` shape to ``"_other"``.

The ``table`` argument is the tile router's composite segment
(tenant id, dataset id, cluster params) and never matches ``_safe_label``'s
shape, so readers pass the bare table name separately as ``label``.
Inside the deployment namespace the dataset id follows the table segment,
so a table purge reaches every dataset version and leaves other deployments
alone.
"""

import re
import time
import uuid

import redis.asyncio as redis_async
import structlog
from cachetools import LRUCache
from prometheus_client import Counter

from app.platform.redis_protocol import REDIS_PROTOCOL

logger = structlog.stdlib.get_logger(__name__)

tile_cache_hits = Counter(
    "geolens_tile_cache_hits_total",
    "Total tile cache hits",
    labelnames=["table_name"],
)
tile_cache_misses = Counter(
    "geolens_tile_cache_misses_total",
    "Total tile cache misses",
    labelnames=["table_name"],
)


# PostgreSQL identifier shape used for `data.*` dataset tables in this repo.
# Lowercase, starts with a letter, only [a-z0-9_], up to 63 chars (PG limit).
_SAFE_TABLE_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _safe_label(table: str) -> str:
    """Bound Prometheus label cardinality: ``table`` if it matches
    the documented dataset-table shape, else ``"_other"`` so an unsanitized
    identifier can't pollute the Prometheus label index.
    """
    return table if _SAFE_TABLE_RE.match(table) else "_other"


def _record_lookup(label: str, data: bytes | None) -> None:
    counter = tile_cache_misses if data is None else tile_cache_hits
    counter.labels(table_name=_safe_label(label)).inc()


def _invalidation_table_segment(table: str) -> str:
    """Return the exact cache-table segment visible to this tenant context."""
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.db.tenant_session import current_tenant_var
    from app.core.tenancy import is_multi_tenant

    if not is_multi_tenant():
        return table
    tenant_id = current_tenant_var.get()
    tenant_data_schema(tenant_id)
    assert tenant_id is not None
    return f"{tenant_id.lower()}:{table}"


# Far past the 60 s dataset snapshot, so no snapshot outlives the token it was
# measured against, and past the admin setting's one-day tile TTL cap, so
# volatile-ttl usually evicts tile bytes before tokens.
_GENERATION_TTL_SECONDS = 7 * 24 * 3600


def _generation_key(table: str) -> str:
    # Outside the ``tile:`` namespace so a purge's SCAN never deletes it.
    return f"tilegen:{_invalidation_table_segment(table)}"


class TileCacheProvider:
    """Binary tile cache backed by Redis.

    The deployment prefix precedes ``tile:{table}:{z}:{x}:{y}``. The tile
    router builds the composite table segment.
    """

    _prefix = ""

    def __init__(self, url: str, *, prefix: str = "") -> None:
        self._prefix = prefix
        self._client = redis_async.from_url(
            url, decode_responses=False, protocol=REDIS_PROTOCOL
        )

    async def get(
        self,
        table: str,
        z: int,
        x: int,
        y: int,
        cols_key: str = "",
        label: str | None = None,
        *,
        record_metrics: bool = True,
    ) -> bytes | None:
        """Return cached tile bytes or None on miss/error.

        `cols_key` differentiates tiles for the same table/z/x/y with
        different column projections. `label` is the bare table name for the
        metric. Set `record_metrics=False` for a recheck on the same request.
        """
        suffix = f":{cols_key}" if cols_key else ""
        key = f"tile:{table}:{z}:{x}:{y}{suffix}"
        try:
            data = await self._client.get(self._prefix + key)
        except Exception:  # broad: redis client surfaces pool/timeout/io errors as varied types; cache miss is non-fatal
            logger.warning("tile_cache_get_failed", key=key, exc_info=True)
            data = None
        if record_metrics:
            _record_lookup(table if label is None else label, data)
        return data

    async def set(
        self,
        table: str,
        z: int,
        x: int,
        y: int,
        data: bytes,
        ttl: int = 300,
        cols_key: str = "",
    ) -> None:
        """Store tile bytes with TTL. Silent on failure.

        Takes no ``label``: writes emit no Prometheus metric, only reads do.
        """
        suffix = f":{cols_key}" if cols_key else ""
        key = f"tile:{table}:{z}:{x}:{y}{suffix}"
        try:
            await self._client.set(self._prefix + key, data, ex=ttl)
        except Exception:  # broad: redis client surfaces pool/timeout/io errors as varied types; cache write is non-fatal
            logger.warning("tile_cache_set_failed", key=key, exc_info=True)

    async def generation(self, table: str) -> str | None:
        """The token the last purge of ``table`` left, ``""`` before any, None if unreadable.

        Scoped to the active tenant as ``invalidate_table`` is.
        """
        key = _generation_key(table)
        try:
            token = await self._client.get(self._prefix + key)
            return "" if token is None else token.decode("ascii")
        except Exception:  # broad: redis client surfaces pool/timeout/io errors as varied types; an unreadable generation is reported, not raised
            logger.warning("tile_cache_generation_get_failed", key=key, exc_info=True)
            return None

    async def invalidate_table(self, table: str) -> bool:
        """Delete all cached tiles for a table; returns False on failure, never raises.

        A new generation token is written first, so a tile worker whose
        dataset snapshot predates the purge sees it even if the deletes fail,
        and the deletes run even if the token write fails. Uses the exact
        active-tenant prefix; scanning ``tile:*:{table}:*`` would let one
        tenant evict another's same-named dataset.
        """
        try:
            scoped_table = _invalidation_table_segment(table)
        except Exception:  # broad: an unresolved tenant context purges nothing rather than guessing a prefix
            logger.warning("tile_cache_invalidate_failed", table=table, exc_info=True)
            return False
        rolled = True
        try:
            await self._client.set(
                self._prefix + _generation_key(table),
                uuid.uuid4().hex,
                ex=_GENERATION_TTL_SECONDS,
            )
        except Exception:  # broad: redis client surfaces pool/timeout/io/OOM errors as varied types; the byte purge below still runs
            logger.warning(
                "tile_cache_generation_set_failed", table=table, exc_info=True
            )
            rolled = False
        try:
            pattern = f"tile:{scoped_table}:*"
            cursor = 0
            while True:
                cursor, keys = await self._client.scan(
                    cursor=cursor, match=self._prefix + pattern, count=500
                )
                if keys:
                    await self._client.delete(*keys)
                if cursor == 0:
                    break
        except Exception:  # broad: redis SCAN/DELETE can throw varied pool/timeout errors; invalidation is non-fatal
            logger.warning("tile_cache_invalidate_failed", table=table, exc_info=True)
            return False
        if rolled:
            logger.info("tile_cache_invalidated", table=table)
        return rolled


# Tiles run from a few KB to several hundred KB on wide tables, so the budget
# is in bytes: a count bound could hold tens of gigabytes.
_MEMORY_TILE_BUDGET_BYTES = 256 * 1024 * 1024
_TILE_ENTRY_OVERHEAD_BYTES = 256


def _tile_entry_size(entry: tuple[bytes, float]) -> int:
    return len(entry[0]) + _TILE_ENTRY_OVERHEAD_BYTES


class InMemoryTileCacheProvider:
    """In-memory LRU fallback for tile cache when REDIS_URL is unset.

    LRU bounded by tile bytes + per-entry TTL, with the same interface as
    ``TileCacheProvider``.

    ``cachetools`` has no per-key TTL (``TTLCache`` is one global TTL), so
    entries are stored as ``(value, expires_at_monotonic)`` and checked on
    read; ``maxsize`` bounds bytes, expired entries drop lazily. A tile larger
    than the whole budget is not cached.
    """

    def __init__(self, max_bytes: int = _MEMORY_TILE_BUDGET_BYTES) -> None:
        self._cache: LRUCache[str, tuple[bytes, float]] = LRUCache(
            maxsize=max_bytes, getsizeof=_tile_entry_size
        )
        # Token and its expiry, reclaimed on the next purge after it lapses.
        self._generations: dict[str, tuple[str, float]] = {}

    async def get(
        self,
        table: str,
        z: int,
        x: int,
        y: int,
        cols_key: str = "",
        label: str | None = None,
        *,
        record_metrics: bool = True,
    ) -> bytes | None:
        """Return cached tile bytes or None on miss / TTL expiry."""
        suffix = f":{cols_key}" if cols_key else ""
        key = f"tile:{table}:{z}:{x}:{y}{suffix}"
        entry = self._cache.get(key)
        data = None
        if entry is not None:
            data, expires_at = entry
            if time.monotonic() > expires_at:
                self._cache.pop(key, None)
                data = None
        if record_metrics:
            _record_lookup(table if label is None else label, data)
        return data

    async def set(
        self,
        table: str,
        z: int,
        x: int,
        y: int,
        data: bytes,
        ttl: int = 300,
        cols_key: str = "",
    ) -> None:
        """Store tile bytes with TTL. LRU evicts oldest when at capacity."""
        suffix = f":{cols_key}" if cols_key else ""
        key = f"tile:{table}:{z}:{x}:{y}{suffix}"
        entry = (data, time.monotonic() + ttl)
        if _tile_entry_size(entry) > self._cache.maxsize:
            self._cache.pop(key, None)
            return
        self._cache[key] = entry

    async def generation(self, table: str) -> str | None:
        """The token the last purge of ``table`` left, or ``""`` before any or once lapsed."""
        token, expires_at = self._generations.get(_generation_key(table), ("", 0.0))
        return token if time.monotonic() <= expires_at else ""

    async def invalidate_table(self, table: str) -> bool:
        """Delete all cached tiles for a table and roll its generation token.

        Hosted invalidation is restricted to the active tenant's exact prefix;
        single-tenant deployments use the bare table name.
        """
        scoped_table = _invalidation_table_segment(table)
        now = time.monotonic()
        lapsed = [k for k, (_, exp) in self._generations.items() if exp < now]
        for k in lapsed:
            del self._generations[k]
        self._generations[_generation_key(table)] = (
            uuid.uuid4().hex,
            now + _GENERATION_TTL_SECONDS,
        )
        prefix = f"tile:{scoped_table}:"
        keys = [key for key in self._cache if key.startswith(prefix)]
        for k in keys:
            self._cache.pop(k, None)
        logger.info("tile_cache_invalidated", table=table)
        return True
