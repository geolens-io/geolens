"""Anonymous response cache for search hot-path endpoints."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time
from typing import Literal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.modules.catalog.search.service import SearchFilters
from app.platform.cache import (
    fenced_cache_key,
    get_cache,
    tenant_cache_context_available,
)

logger = structlog.stdlib.get_logger(__name__)

SEARCH_CACHE_TTL = 30  # seconds
# Raised when a cached response changes shape or content, so a shared cache
# never serves an entry an older release wrote during a rolling upgrade.
_KEY_VERSION = 4
_COLLECTION_META_CACHE: dict[str, tuple[float, dict]] = {}
_COLLECTION_META_TTL = 60
_COLLECTION_META_MAX_SIZE = 200

EndpointKind = Literal["search", "records", "facets"]


def is_anon_cacheable(user: Identity | None) -> bool:
    """True if ``user`` should use the anon cache: ``user is None`` and the
    tenant cache context is available. API-key-authed users with empty role
    sets are NOT anon and must bypass the cache."""
    return user is None and tenant_cache_context_available()


async def collection_metadata_cache_key(
    session: AsyncSession, identity: str
) -> str | None:
    """Return a tenant-scoped, generation-fenced metadata key, or None to skip
    the cache (unscoped hosts)."""
    if not tenant_cache_context_available():
        return None
    return await fenced_cache_key(
        session, "catalog", f"catalog:collection-meta:{identity}"
    )


def get_collection_metadata_cached(key: str | None) -> dict | None:
    """Return a fresh copy of cached collection metadata."""
    if key is None:
        return None
    cached = _COLLECTION_META_CACHE.get(key)
    if cached is None:
        return None
    timestamp, data = cached
    if time.monotonic() - timestamp >= _COLLECTION_META_TTL:
        _COLLECTION_META_CACHE.pop(key, None)
        return None
    return dict(data)


def set_collection_metadata_cached(key: str | None, data: dict) -> None:
    """Store bounded collection metadata when a verified cache key exists."""
    if key is None:
        return
    _COLLECTION_META_CACHE[key] = (time.monotonic(), data)
    if len(_COLLECTION_META_CACHE) > _COLLECTION_META_MAX_SIZE:
        oldest_key = min(
            _COLLECTION_META_CACHE, key=lambda item: _COLLECTION_META_CACHE[item][0]
        )
        _COLLECTION_META_CACHE.pop(oldest_key, None)


async def build_cache_key(session: AsyncSession, **parts) -> str | None:
    """:func:`search_cache_key` fenced by the catalog cache generation and
    tenant-scoped; None means skip the cache."""
    return await fenced_cache_key(session, "catalog", search_cache_key(**parts))


def search_cache_key(
    *,
    endpoint: EndpointKind,
    filters: SearchFilters,
    user_roles: set[str],
    public_api_url: str | None = None,
    public_app_url: str | None = None,
    semantic_enabled: bool | None = None,
    preferred_languages: tuple[str, ...] = (),
    include_other_collections: bool = False,
) -> str:
    """Build a deterministic ``catalog:search:<endpoint>:<sha1 of canonical JSON>`` key.

    ``default=str`` silently swallows non-determinism outside date/UUID, so
    audit ``SearchFilters`` when adding fields. ``semantic_enabled`` is keyed
    so facets match the results' candidate set; ``public_app_url`` is keyed
    because raster_tiles hrefs use the app origin. ``filters.keywords`` order
    is preserved, not sorted.
    """
    payload: dict[str, object] = {
        "key_version": _KEY_VERSION,
        "filters": dataclasses.asdict(filters),
        "endpoint": endpoint,
        "roles": sorted(user_roles),
        "public_api_url": public_api_url or "",
        "public_app_url": public_app_url or "",
        "preferred_languages": preferred_languages,
    }
    if endpoint == "facets" and filters.collection_id is not None:
        payload["include_other_collections"] = include_other_collections
    if semantic_enabled is not None:
        payload["semantic_enabled"] = bool(semantic_enabled)
    digest = hashlib.sha1(
        json.dumps(payload, default=str, sort_keys=True).encode(),
        usedforsecurity=False,
    ).hexdigest()
    return f"catalog:search:{endpoint}:{digest}"


async def get_cached(key: str) -> dict | None:
    """Return the cached payload for ``key`` or ``None`` on miss."""
    cache = get_cache()
    cached = await cache.get(key)
    if cached is None:
        logger.debug("search_cache_miss", key=key)
    else:
        logger.debug("search_cache_hit", key=key)
    return cached


async def set_cached(key: str, payload: dict) -> None:
    """Store ``payload`` under ``key`` with the search-cache TTL."""
    cache = get_cache()
    await cache.set(key, payload, ttl=SEARCH_CACHE_TTL)
