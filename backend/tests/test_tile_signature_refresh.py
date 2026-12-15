"""A newly minted template must work on workers that cached an earlier grant."""

import time
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException, Request

from app.core import tile_scope
from app.core.tile_scope import (
    bind_scope_to_embed_token,
    tile_signature_scope,
)
from app.processing.tiles import router


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["vector", "cluster", "raster"])
async def test_fresh_scope_refreshes_access_without_a_content_change(monkeypatch, kind):
    dataset_id = uuid.uuid4()
    common = dict(
        visibility="restricted",
        record_status="published",
        created_by=uuid.uuid4(),
        tile_cache_version=1,
        publication_version=2,
    )
    if kind == "raster":
        resource = str(dataset_id)
        current = router._RasterMeta(
            **common,
            record_type="raster_dataset",
            asset_uri="rasters/a.tif",
            storage_backend="local",
            band_count=1,
            dtype="uint8",
            is_dem=False,
            band_info=None,
            nodata=None,
            member_sources={},
        )
        cache, reader = "_RASTER_SNAPSHOTS", "_read_raster_meta"
    else:
        resource = "stations"
        current = router._DatasetMeta(
            **common,
            dataset_id=dataset_id,
            record_id=uuid.uuid4(),
            table_name=resource,
            record_type="vector_dataset",
            geometry_type="Point",
            column_info=[],
            tile_cache_ttl=None,
            tile_columns=None,
            updated_at=datetime.now(timezone.utc),
        )
        cache, reader = "_VECTOR_SNAPSHOTS", "_read_dataset_meta"
        monkeypatch.setattr(router, "get_tile_cache", lambda: None)
        render = AsyncMock()
        monkeypatch.setattr(router, "_serve_authorized_tile", render)

    stale = current._replace(publication_version=0)
    snapshots = getattr(router, cache)._replace(
        entries={resource: (time.monotonic(), stale)}, claims={}, in_flight={}
    )
    monkeypatch.setattr(router, cache, snapshots)
    read = AsyncMock(return_value=current)
    monkeypatch.setattr(router, reader, read)

    async def fetch(version, *, valid=True):
        scope = tile_signature_scope(resource, version)
        exp = router.round_expiry()
        sig = router.generate_tile_signature(scope, exp)
        auth = dict(scope=scope, exp=exp, sig=sig if valid else sig[:-1])
        params = {"v": 1, "pv": version} if kind == "raster" else {"_v": 1}
        request = Request(
            {
                "type": "http",
                "headers": [],
                "query_string": urlencode(auth | params).encode(),
            }
        )
        db = AsyncMock()
        if kind == "raster":
            meta, _, privacy = await router._resolve_raster_access(
                db, dataset_id, request, None, "1"
            )
        else:
            endpoint = router.tile_endpoint
            options = {}
            if kind == "cluster":
                endpoint = router.cluster_tile_endpoint
                options = dict(
                    cluster_radius=48, cluster_max_zoom=14, layer_filter=None
                )
            await endpoint(
                request,
                f"data.{resource}",
                0,
                0,
                0,
                **auth,
                **options,
                cols_only=False,
                user=None,
                db=db,
            )
            meta = render.await_args.args[2]
            privacy = render.await_args.kwargs["cache_scope"]
        assert meta == current
        assert privacy == "private"

    await fetch(2)
    await fetch(2)
    with pytest.raises(HTTPException) as denied:
        await fetch(0)
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as invalid:
        await fetch(2, valid=False)
    assert invalid.value.status_code == 403
    read.assert_awaited_once()


@pytest.mark.parametrize(
    "scope",
    [
        None,
        "other:p2",
        "stations:p02",
        "stations:p２",
        "stations:p12345678901",
        "stations:p2:e0",
    ],
)
def test_only_canonical_scopes_hint_at_a_refresh(scope):
    assert tile_scope.tile_scope_publication_hint("stations", scope) == 0


def test_embedded_scopes_also_hint_at_a_refresh():
    scope = bind_scope_to_embed_token(
        tile_signature_scope("stations", 2), uuid.uuid4(), "a" * 16
    )
    assert tile_scope.tile_scope_publication_hint("stations", scope) == 2
