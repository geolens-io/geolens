"""Platform cache namespace."""

from app.platform.cache.generation import (
    advance_cache_generation,
    cache_generation,
    fenced_cache_key,
    prune_older_generations,
)
from app.platform.cache.provider import CacheProvider, get_cache, init_cache
from app.platform.cache.tenant import tenant_cache_context_available, tenant_cache_key

__all__ = [
    "advance_cache_generation",
    "cache_generation",
    "fenced_cache_key",
    "prune_older_generations",
    "CacheProvider",
    "get_cache",
    "init_cache",
    "tenant_cache_context_available",
    "tenant_cache_key",
]
