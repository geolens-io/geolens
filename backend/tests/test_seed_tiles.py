"""Unit tests for seed_tiles tile math functions."""

import math
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts.seed_tiles import (
    bbox_to_tiles,
    lat_to_tile_y,
    lng_to_tile_x,
    main,
    spec_bbox_to_tiles,
)


class TestLngToTileX:
    def test_zero_lng_z0(self):
        # At z=0 there is only one tile (x=0); longitude 0 maps to x=0
        assert lng_to_tile_x(0.0, 0) == 0

    def test_negative_180_z1(self):
        # Westmost edge maps to tile x=0
        assert lng_to_tile_x(-180.0, 1) == 0

    def test_positive_180_z1(self):
        # 180° wraps back to tile x=2 at z=1 (tiles are 0 and 1 for 0..1)
        # Standard formula: int((180+180)/360 * 2) = int(2.0) = 2; clamp to n-1=1 done in bbox_to_tiles
        assert lng_to_tile_x(180.0, 1) == 2

    def test_zero_lng_z1(self):
        # 0° at z=1: int((0+180)/360 * 2) = int(1.0) = 1
        assert lng_to_tile_x(0.0, 1) == 1

    def test_known_value_z10(self):
        # New York City approx lng=-74, z=10
        # int((-74+180)/360 * 1024) = int(106/360 * 1024) = int(301.51) = 301
        assert lng_to_tile_x(-74.0, 10) == 301


class TestLatToTileY:
    def test_equator_z0(self):
        # At z=0 there is only tile y=0; equator maps to 0
        assert lat_to_tile_y(0.0, 0) == 0

    def test_north_pole_z1(self):
        # Near north pole at z=1 → tile y=0
        assert lat_to_tile_y(85.0, 1) == 0

    def test_south_pole_z1(self):
        # Near south pole at z=1 → tile y=1 (clamped to 85.0511 before calling)
        assert lat_to_tile_y(-85.0, 1) == 1

    def test_equator_z1(self):
        # 0° lat at z=1 → tile y=1 (middle of 2 tiles)
        assert lat_to_tile_y(0.0, 1) == 1

    def test_known_value_z10(self):
        # New York City approx lat=40.7, z=10
        lat_rad = math.radians(40.7)
        n = 1 << 10
        expected = int(
            (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi)
            / 2.0
            * n
        )
        assert lat_to_tile_y(40.7, 10) == expected


class TestBboxToTiles:
    def test_global_z0_yields_single_tile(self):
        tiles = list(bbox_to_tiles(-180, -85.0511, 180, 85.0511, z=0))
        assert tiles == [(0, 0, 0)]

    def test_global_z1_yields_four_tiles(self):
        tiles = list(bbox_to_tiles(-180, -85.0511, 180, 85.0511, z=1))
        assert len(tiles) == 4
        # All tiles should be at zoom level 1
        assert all(t[0] == 1 for t in tiles)

    def test_small_bbox_z0_yields_single_tile(self):
        # Any bbox at z=0 should return exactly one tile
        tiles = list(bbox_to_tiles(0, 0, 10, 10, z=0))
        assert tiles == [(0, 0, 0)]

    def test_small_city_bbox_z10_reasonable_count(self):
        # A metro-area-sized bbox (~2 degrees) at z=10 should yield ~tens of tiles.
        # A 0.2-degree bbox only spans ~0.57 tiles wide at z=10, so use a larger
        # region (NYC metro area, ~2x1.5 degrees) to get a meaningful count.
        tiles = list(bbox_to_tiles(-75, 40, -73, 41.5, z=10))
        count = len(tiles)
        assert 20 <= count <= 500, f"Expected ~tens of tiles, got {count}"
        # All should be at zoom 10
        assert all(t[0] == 10 for t in tiles)

    def test_latitude_clamped_above_85(self):
        # bbox_to_tiles clamps north to 85.0511 — should not raise
        tiles = list(bbox_to_tiles(-180, -90, 180, 90, z=0))
        assert tiles == [(0, 0, 0)]

    def test_latitude_clamped_below_neg_85(self):
        # Should not raise even with extreme south
        tiles = list(bbox_to_tiles(-10, -90, 10, 10, z=1))
        assert len(tiles) >= 1

    def test_tile_format_is_z_x_y(self):
        tiles = list(bbox_to_tiles(-180, -85.0511, 180, 85.0511, z=1))
        for tile in tiles:
            assert len(tile) == 3
            z, x, y = tile
            assert z == 1

    def test_antimeridian_bbox_z1(self):
        # A bbox that straddles the antimeridian via negative west
        # west > east edge case: treat as normal (no special wrapping required)
        tiles = list(bbox_to_tiles(170, -10, 180, 10, z=1))
        assert len(tiles) >= 1

    def test_northern_polar_bbox(self):
        # High-latitude bbox (near pole)
        tiles = list(bbox_to_tiles(-20, 80, 20, 85, z=1))
        assert len(tiles) >= 1

    def test_no_tiles_for_inverted_bbox(self):
        # east < west (degenerate bbox) should return empty or minimal tiles
        # Our implementation: x_min > x_max → empty range
        tiles = list(bbox_to_tiles(10, 40, 5, 50, z=10))
        assert len(tiles) == 0


class TestSpecBboxToTiles:
    """The spec-form reader seeds a crossing extent per lobe."""

    def test_non_crossing_matches_bbox_to_tiles(self):
        spec = list(spec_bbox_to_tiles(-75, 40, -73, 41.5, z=10))
        naive = list(bbox_to_tiles(-75, 40, -73, 41.5, z=10))
        assert spec == naive

    def test_crossing_bbox_seeds_two_lobes_not_the_world(self):
        # Fiji-style strip: lon 170..-170 at z3 is exactly the two edge
        # columns (x=7 and x=0), not the 0..7 world sweep the old
        # ST_XMin/ST_XMax read produced.
        tiles = list(spec_bbox_to_tiles(170, -10, -170, 10, z=3))
        assert tiles
        xs = {x for _, x, _ in tiles}
        assert xs == {0, 7}

    def test_crossing_lobes_do_not_duplicate_tiles(self):
        tiles = list(spec_bbox_to_tiles(170, -10, -170, 10, z=3))
        assert len(tiles) == len(set(tiles))

    def test_crossing_bbox_at_z0_yields_the_single_world_tile_once(self):
        # Both lobes resolve to (0, 0, 0) at z0; the
        # shared tile must be seeded (and counted) exactly once.
        assert list(spec_bbox_to_tiles(170, -10, -170, 10, z=0)) == [(0, 0, 0)]

    def test_crossing_bbox_low_zoom_shared_column_not_duplicated(self):
        # At z1 both lobes land in adjacent columns 0 and 1 with overlap risk;
        # every tile must still appear exactly once.
        tiles = list(spec_bbox_to_tiles(170, -10, -170, 10, z=1))
        assert len(tiles) == len(set(tiles))

    def test_crossing_bbox_is_much_smaller_than_the_world(self):
        crossing = list(spec_bbox_to_tiles(170, -10, -170, 10, z=6))
        world = list(bbox_to_tiles(-180, -10, 180, 10, z=6))
        assert 0 < len(crossing) < len(world) / 4


class TestMainOutput:
    @pytest.mark.anyio
    async def test_does_not_print_the_redis_url(self, monkeypatch, capsys):
        from app.core.config import settings

        secret = uuid.uuid4().hex
        url = f"redis://seeder:{secret}@cache.internal:6379/0"
        prefix = "geolens:12345:"
        pool = MagicMock()
        pool.fetch = AsyncMock(return_value=[])
        cache_factory = MagicMock()
        monkeypatch.setattr(settings, "redis_url", url)
        monkeypatch.setattr(
            "app.processing.tiles.pool.init_tile_pool", AsyncMock(return_value=pool)
        )
        monkeypatch.setattr("app.processing.tiles.pool.close_tile_pool", AsyncMock())
        monkeypatch.setattr(
            "app.platform.cache.provider.shared_cache_prefix",
            AsyncMock(return_value=prefix),
        )
        monkeypatch.setattr(
            "app.platform.cache.tile_cache.TileCacheProvider", cache_factory
        )
        monkeypatch.setattr(sys, "argv", ["seed_tiles.py", "--dry-run"])

        await main()

        out = capsys.readouterr()
        assert "Redis cache ready" in out.out
        assert secret not in out.out + out.err
        assert "cache.internal" not in out.out + out.err
        cache_factory.assert_called_once_with(url=url, prefix=prefix)
