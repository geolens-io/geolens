"""CLI script to pre-seed the Redis vector tile cache for all (or specific) datasets.

Generates MVT tiles from PostGIS for zoom levels 0-10 within each dataset's
spatial extent and stores them in Redis, eliminating cold-cache latency before
user traffic arrives.

Usage (inside Docker):
    docker compose exec api python -m scripts.seed_tiles

Usage (locally with env vars set):
    cd backend && python -m scripts.seed_tiles

Options:
    --dataset / -d    Seed only this dataset table_name
    --concurrency / -c  Concurrent workers (default: 10)
    --min-zoom        Minimum zoom level to seed (default: 0)
    --max-zoom        Maximum zoom level to seed (default: 10)
    --dry-run         Print tile counts per dataset, skip actual seeding
"""

import argparse
import asyncio
import gzip
import math
import sys
import time

import structlog

logger = structlog.stdlib.get_logger(__name__)

_LAT_MAX = 85.0511
_LAT_MIN = -85.0511


def lng_to_tile_x(lng: float, z: int) -> int:
    """Convert a WGS84 longitude to a tile X index at zoom level z."""
    return int((lng + 180.0) / 360.0 * (1 << z))


def lat_to_tile_y(lat: float, z: int) -> int:
    """Convert a WGS84 latitude to a tile Y index at zoom level z.

    Uses the Slippy Map (Web Mercator) formula where Y=0 is the top (north).
    """
    lat_rad = math.radians(lat)
    n = 1 << z
    return int(
        (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi)
        / 2.0
        * n
    )


def bbox_to_tiles(
    west: float,
    south: float,
    east: float,
    north: float,
    z: int,
):
    """Yield (z, x, y) tuples for all tiles intersecting the bbox at zoom z.

    Latitude is clamped to the Web Mercator valid range [-85.0511, 85.0511]
    before computing tile indices.

    Args:
        west: Western boundary longitude
        south: Southern boundary latitude
        east: Eastern boundary longitude
        north: Northern boundary latitude
        z: Zoom level

    Yields:
        (z, x, y) tuples
    """
    # Clamp to Web Mercator valid range
    south = max(south, _LAT_MIN)
    north = min(north, _LAT_MAX)

    if south >= north:
        return

    n = 1 << z

    x_min = max(0, lng_to_tile_x(west, z))
    x_max = min(n - 1, lng_to_tile_x(east, z))

    # Note: latitude is inverted — north → lower Y, south → higher Y
    y_min = max(0, lat_to_tile_y(north, z))
    y_max = min(n - 1, lat_to_tile_y(south, z))

    if x_min > x_max or y_min > y_max:
        return

    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            yield (z, x, y)


def spec_bbox_to_tiles(
    west: float,
    south: float,
    east: float,
    north: float,
    z: int,
):
    """Yield (z, x, y) tuples for an RFC 7946 §5.2 bbox, which may cross ±180.

    A two-ring antimeridian extent read naively via ST_XMin/ST_XMax
    is -180..180, so a narrow Pacific dataset seeded the whole world at every
    zoom. Read the extent through ``extent_to_bbox`` (west > east for a
    crossing extent) and seed each lobe as its own longitude range.
    """
    if west > east:
        # At low zooms both lobes can resolve to the same
        # tile column (z0 is a single tile for either lobe), so deduplicate —
        # otherwise the same cache key is seeded twice concurrently and the
        # dry-run/summary counts over-report.
        seen: set[tuple[int, int, int]] = set()
        for tile in bbox_to_tiles(west, south, 180.0, north, z=z):
            seen.add(tile)
            yield tile
        for tile in bbox_to_tiles(-180.0, south, east, north, z=z):
            if tile not in seen:
                yield tile
    else:
        yield from bbox_to_tiles(west, south, east, north, z=z)


_DATASET_QUERY = """
    SELECT
        d.id AS dataset_id,
        d.table_name,
        d.column_info,
        d.tile_cache_ttl,
        d.feature_count,
        d.tile_columns,
        d.publication_version,
        d.tile_cache_version,
        ST_AsBinary(r.spatial_extent) AS extent_wkb
    FROM catalog.datasets d
    JOIN catalog.records r ON d.record_id = r.id
    WHERE r.record_type = 'vector_dataset'
      AND r.spatial_extent IS NOT NULL
"""

_DATASET_QUERY_FILTERED = _DATASET_QUERY + "\n      AND d.table_name = $1"

# The COALESCE defaults match what the tile route reads a null counter as.
_STILL_CURRENT = (
    "SELECT true FROM catalog.datasets WHERE id = $1 AND table_name = $2 "
    "AND COALESCE(publication_version, 0) = $3 "
    "AND COALESCE(tile_cache_version, 1) = $4"
)


class _DatasetChanged(Exception):
    """The dataset left the catalog or moved to another cache generation."""


async def _seed_dataset(
    pool,
    cache,
    dataset_id,
    table_name: str,
    publication_version: int,
    tile_cache_version: int,
    columns,
    tile_columns: list[str] | None,
    cache_ttl: int,
    all_tiles,
    concurrency: int,
    dry_run: bool,
    feature_count: int | None = None,
    bounds: list[float] | None = None,
) -> tuple[int, int]:
    """Seed all tiles for a single dataset.

    Returns:
        (seeded_count, error_count)
    """
    from app.processing.tiles.cache_key import tile_cache_entry, tile_cache_key

    cache_key = tile_cache_key(
        table_name, dataset_id, publication_version, tile_cache_version, None
    )
    total = len(all_tiles)
    if dry_run:
        print(f"  [dry-run] {table_name}: {total} tiles (would seed)")
        return 0, 0

    print(f"  Seeding {table_name}: {total} tiles...")

    sem = asyncio.Semaphore(concurrency)
    start = time.monotonic()

    # Shared mutable state via list (avoids nonlocal for compatibility)
    counter = [0]
    errors = [0]
    changed = [False]

    async def ensure_current() -> None:
        if changed[0] or not await pool.fetchval(
            _STILL_CURRENT,
            dataset_id,
            table_name,
            publication_version,
            tile_cache_version,
        ):
            changed[0] = True
            raise _DatasetChanged

    async def seed_one(z: int, x: int, y: int) -> None:
        async with sem:
            try:
                from app.processing.tiles.pool import (
                    set_tenant_role_for_tile_request,
                )
                from app.processing.tiles.service import get_tile, parse_cols_param

                # The tile route asks the catalog the same question before it
                # renders; without it a dataset deleted mid-run, whose name a
                # stranger's table now holds, would be cached under its key.
                # A moved publication or content version means the key is no
                # longer the one the route reads, so the rest is left unseeded.
                await ensure_current()
                additional_columns, cols_key = parse_cols_param(
                    None, columns, z, tile_columns=tile_columns
                )
                # Rendered as geolens_reader, as the tile route renders, so a
                # seeded tile carries nothing a served one couldn't.
                async with pool.acquire() as conn, conn.transaction():
                    await set_tenant_role_for_tile_request(conn, None)
                    tile = await get_tile(
                        pool,
                        table_name,
                        z,
                        x,
                        y,
                        columns,
                        feature_count=feature_count,
                        bounds=bounds,
                        tile_columns=tile_columns,
                        additional_columns=additional_columns,
                        conn=conn,
                    )
                # The check above and the render are separate statements. A
                # dataset id is never reissued, so a second look proves it still
                # existed while its table was read.
                await ensure_current()
                if tile is None:
                    await cache.set(
                        cache_key, z, x, y, b"", ttl=cache_ttl, cols_key=cols_key
                    )
                else:
                    compressed = gzip.compress(tile.mvt, compresslevel=6, mtime=0)
                    await cache.set(
                        cache_key,
                        z,
                        x,
                        y,
                        tile_cache_entry(compressed, sampled=tile.sampled),
                        ttl=cache_ttl,
                        cols_key=cols_key,
                    )
            except _DatasetChanged:
                errors[0] += 1
            except Exception as exc:
                logger.warning(
                    "seed_tile_failed",
                    table=table_name,
                    z=z,
                    x=x,
                    y=y,
                    error=str(exc),
                )
                errors[0] += 1
            finally:
                counter[0] += 1
                # Progress every 100 tiles or every 5 seconds
                if counter[0] % 100 == 0:
                    _print_progress(table_name, counter[0], total, start)

    tasks = [asyncio.create_task(seed_one(z, x, y)) for z, x, y in all_tiles]
    await asyncio.gather(*tasks)

    if changed[0]:
        print(
            f"  Stopped {table_name}: the dataset changed while seeding;"
            f" {errors[0]} tile(s) not seeded. Rerun to warm its new state."
        )

    elapsed = time.monotonic() - start
    rate = counter[0] / elapsed if elapsed > 0 else 0
    print(
        f"  Done {table_name}: {counter[0]}/{total} tiles"
        f" ({errors[0]} errors) in {elapsed:.1f}s ({rate:.0f} tiles/sec)"
    )
    return counter[0] - errors[0], errors[0]


def _print_progress(table_name: str, done: int, total: int, start: float) -> None:
    elapsed = time.monotonic() - start
    pct = done / total * 100 if total > 0 else 0
    rate = done / elapsed if elapsed > 0 else 0
    print(
        f"  [{table_name}] {done}/{total} ({pct:.0f}%) - {rate:.0f} tiles/sec",
        flush=True,
    )


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pre-seed the Redis vector tile cache for all (or specific) datasets.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--dataset",
        "-d",
        metavar="TABLE_NAME",
        default=None,
        help="Seed only this dataset (by table_name). Default: all datasets.",
    )
    parser.add_argument(
        "--concurrency",
        "-c",
        type=int,
        default=10,
        metavar="N",
        help="Number of concurrent tile generation workers.",
    )
    parser.add_argument(
        "--min-zoom",
        type=int,
        default=0,
        metavar="Z",
        help="Minimum zoom level to seed.",
    )
    parser.add_argument(
        "--max-zoom",
        type=int,
        default=10,
        metavar="Z",
        help="Maximum zoom level to seed.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print tile counts per dataset without writing to Redis.",
    )
    args = parser.parse_args()

    from app.core.config import settings
    from app.core.db import async_session
    from app.processing.tiles.cache_key import effective_tile_ttl
    from app.core.tenancy import is_multi_tenant
    from app.processing.tiles.pool import close_tile_pool, init_tile_pool
    from app.platform.cache.provider import shared_cache_prefix
    from app.platform.cache.tile_cache import TileCacheProvider

    if is_multi_tenant():
        print(
            "ERROR: multi-tenant mode is not supported. Tiles would be rendered "
            "from the shared data schema and cached without a tenant prefix, "
            "under keys no tenant's request reads.",
            file=sys.stderr,
        )
        sys.exit(2)

    if not settings.redis_url:
        print(
            "ERROR: redis_url is not configured. Set REDIS_URL env var.",
            file=sys.stderr,
        )
        sys.exit(1)

    print("Initializing tile pool...")
    pool = await init_tile_pool()

    cache = TileCacheProvider(
        url=settings.redis_url, prefix=await shared_cache_prefix()
    )
    print("Redis cache ready.")

    # Query datasets
    if args.dataset:
        rows = await pool.fetch(_DATASET_QUERY_FILTERED, args.dataset)
    else:
        rows = await pool.fetch(_DATASET_QUERY)

    if not rows:
        if args.dataset:
            print(f"No vector dataset found with table_name='{args.dataset}'")
        else:
            print("No vector datasets found.")
        await close_tile_pool()
        return

    print(
        f"Found {len(rows)} dataset(s). Zoom range: z{args.min_zoom}–z{args.max_zoom}."
    )
    if args.dry_run:
        print("DRY RUN — no tiles will be written to Redis.\n")

    grand_total_tiles = 0
    grand_seeded = 0
    grand_errors = 0
    run_start = time.monotonic()

    for row in rows:
        table_name = row["table_name"]
        column_info = row["column_info"]
        # asyncpg returns JSONB as a Python object already
        if isinstance(column_info, str):
            import json

            columns = json.loads(column_info)
        else:
            columns = column_info or []

        async with async_session() as db:
            cache_ttl = await effective_tile_ttl(db, row["tile_cache_ttl"])
        if cache_ttl <= 0:
            print(f"  Skipping {table_name}: tile caching disabled")
            continue

        # Read the extent in spec form (west > east when it crosses
        # the antimeridian) so a Pacific dataset seeds its two lobes instead
        # of the whole world.
        from geoalchemy2.elements import WKBElement

        from app.core.geo import extent_to_bbox

        bbox = extent_to_bbox(WKBElement(row["extent_wkb"]))
        if bbox is None:
            print(f"  Skipping {table_name}: unreadable spatial_extent")
            continue
        west, south, east, north = bbox

        # Compute all tiles across all zoom levels
        all_tiles = []
        for z in range(args.min_zoom, args.max_zoom + 1):
            all_tiles.extend(spec_bbox_to_tiles(west, south, east, north, z=z))

        grand_total_tiles += len(all_tiles)

        seeded, errors = await _seed_dataset(
            pool=pool,
            cache=cache,
            dataset_id=row["dataset_id"],
            table_name=table_name,
            publication_version=row["publication_version"] or 0,
            tile_cache_version=row["tile_cache_version"] or 1,
            columns=columns,
            feature_count=row["feature_count"],
            bounds=bbox,
            tile_columns=row["tile_columns"],
            cache_ttl=cache_ttl,
            all_tiles=all_tiles,
            concurrency=args.concurrency,
            dry_run=args.dry_run,
        )
        grand_seeded += seeded
        grand_errors += errors

    elapsed = time.monotonic() - run_start
    rate = grand_seeded / elapsed if elapsed > 0 and grand_seeded > 0 else 0

    print("\n--- Summary ---")
    if args.dry_run:
        print(f"Total tiles (estimated): {grand_total_tiles}")
    else:
        print(
            f"Seeded: {grand_seeded}/{grand_total_tiles} tiles"
            f" | Errors: {grand_errors}"
            f" | Elapsed: {elapsed:.1f}s"
            f" | {rate:.0f} tiles/sec"
        )

    await close_tile_pool()


if __name__ == "__main__":
    asyncio.run(main())
