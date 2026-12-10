"""Catalog cache invalidation helpers."""

import structlog

logger = structlog.get_logger()


async def invalidate_catalog_cache() -> bool:
    """Advance the catalog cache generation and delete all catalog cache keys
    after data mutations have committed; returns whether both the advance
    committed and the delete reached the store."""
    from app.platform.cache import advance_cache_generation

    advanced = await advance_cache_generation("catalog")
    try:
        from app.platform.cache import get_cache, tenant_cache_key

        cache = get_cache()
        deleted = await cache.delete_pattern(tenant_cache_key("catalog:*"))
    except Exception:  # broad: cache invalidation must not break callers; redis can throw varied pool/timeout errors
        logger.warning("catalog_cache_invalidation_failed", exc_info=True)
        return False
    if deleted is False:
        logger.warning("catalog_cache_invalidation_skipped")
        return False
    logger.info("catalog_cache_invalidated")
    return advanced
