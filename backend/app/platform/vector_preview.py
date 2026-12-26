"""The 422 mapping shared by the import preview and the re-upload preview.

In ``platform/`` because the re-upload preview may not import
``app.processing``; each caller passes the preview function it reaches.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import structlog
from fastapi import HTTPException, status

from app.core.async_io import run_in_thread_draining
from app.core.missing_crs import assumes_4326, check_missing_crs
from app.core.upload_errors import (
    IngestCeilingError,
    UnsafeUploadError,
    refusal_detail,
)
from app.platform.archive_contents import left_out_formats, unreadable_archive_refusal

logger = structlog.get_logger(__name__)

PreviewFn = Callable[..., Awaitable[dict[str, Any]]]


def _reads_lonlat(path: str, info: dict[str, Any]) -> bool:
    return info.get("srid") == 4326 or (
        info.get("srid") is None
        and assumes_4326(
            path,
            driver=info.get("driver"),
            crs_unresolved=bool(info.get("crs_unresolved")),
        )
    )


def _valid_extent(box: Any) -> bool:
    return (
        bool(box)
        and len(box) == 4
        and all(
            type(v) is int or (isinstance(v, float) and math.isfinite(v)) for v in box
        )
    )


def needs_sample_extents(path: str, info: dict[str, Any]) -> bool:
    """A known layer box only leaves the shift ambiguous for multiple features."""
    if not _reads_lonlat(path, info):
        return False
    box = info.get("extent")
    return not _valid_extent(box) or (
        info.get("feature_count") != 1
        and 0 <= box[0] < 180 < box[2] <= 360
        and -90 <= box[1] <= box[3] <= 90
    )


def geojson_sample_extents(
    features: list[dict],
) -> list[tuple[float, float, float, float]]:
    """Bound work on ogrinfo's decoded coordinates and omit incomplete boxes."""
    remaining = 8192
    bounds = []

    def visit(node: Any, depth: int) -> bool:
        nonlocal remaining, west, south, east, north
        if remaining == 0 or depth > 16:
            return False
        remaining -= 1
        if isinstance(node, dict):
            return visit(node.get("coordinates", node.get("geometries")), depth + 1)
        if not isinstance(node, list) or len(node) > remaining:
            return False
        if len(node) >= 2 and all(type(v) in (int, float) for v in node[:2]):
            x, y = node[:2]
            west, south = min(west, x), min(south, y)
            east, north = max(east, x), max(north, y)
            return True
        return all(visit(child, depth + 1) for child in node)

    for feature in features:
        west = south = math.inf
        east = north = -math.inf
        if visit(feature.get("geometry"), 0) and west <= east:
            bounds.append((west, south, east, north))
        if not remaining:
            break
    return bounds


def _outside_lonlat(path: str, info: dict[str, Any]) -> bool:
    """Whether data read as EPSG:4326 has coordinates that can't be degrees.

    The importer shifts only whole features east of 180 in a 0..360 layer.
    Layer bounds alone cannot distinguish a crossing line from two points.
    """
    if info.get("geometry_type") is None or not _reads_lonlat(path, info):
        return False
    samples = info.get("sample_extents", [])
    bounds = [box for box in [info.get("extent"), *samples] if _valid_extent(box)]
    if not bounds:
        return False
    west = min(box[0] for box in bounds)
    east = max(box[2] for box in bounds)
    if west < -180 or east > (180 if west < 0 else 360):
        return True
    if any(box[1] < -90 or box[3] > 90 for box in bounds):
        return True
    if not samples and info.get("feature_count") == 1:
        return west < 180 < east
    return any(box[0] < 180 < box[2] for box in samples)


async def _add_review_facts(
    path: str, info: dict[str, Any], layer_name: str | None
) -> None:
    """Add what the review has to say before an import can go well."""
    info["crs_required"] = (
        check_missing_crs(
            file_path=path,
            has_geometry=info.get("geometry_type") is not None,
            detected_srid=info.get("srid"),
            srid_override=None,
            crs_unresolved=bool(info.get("crs_unresolved")),
            driver=info.get("driver"),
        )
        is not None
    )
    info["coordinates_outside_lonlat"] = _outside_lonlat(path, info)
    layers = info.get("all_layers")
    # A named layer read without the list of its neighbours says nothing about
    # them.
    names = (
        [layer["name"] for layer in layers]
        if layers
        else (None if layer_name else [info.get("layer_name") or ""])
    )
    info["left_out_formats"] = await run_in_thread_draining(
        lambda: left_out_formats(path, driver=info.get("driver"), layers=names)
    )


async def preview_vector_file(
    preview: PreviewFn,
    path: str | None,
    layer_name: str | None,
    *,
    job_id: uuid.UUID,
    downloaded: Path | None,
) -> dict[str, Any]:
    """Run ``preview(path, layer_name=layer_name)`` and return what it reads.

    The result also carries ``crs_required``, ``coordinates_outside_lonlat``
    and ``left_out_formats``. A ceiling or content refusal answers 422 with
    its coded detail, and so does a ZIP whose contents explain the failure;
    any other failure answers 422 ``preview_failed``. ``downloaded``, the
    local copy of a stored upload, is removed on every path.
    """
    try:
        info = await preview(path, layer_name=layer_name)
        if path is not None:
            await _add_review_facts(path, info, layer_name)
        return info
    except (IngestCeilingError, UnsafeUploadError) as exc:
        # Server-authored text that names the limit or the blocked content and
        # the way out; the generic answer below would call the file malformed.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=refusal_detail(exc),
        ) from exc
    except Exception as exc:  # broad: GDAL subprocess can raise various errors on unsupported/malformed files
        logger.exception("ogrinfo_preview failed", job_id=str(job_id), error=str(exc))
        refusal = (
            await run_in_thread_draining(unreadable_archive_refusal, path)
            if path is not None
            else None
        )
        if refusal is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=refusal_detail(refusal),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "preview_failed",
                "message": "Unable to preview file. The file may be malformed or unsupported.",
            },
        ) from exc
    finally:
        if downloaded is not None:
            downloaded.unlink(missing_ok=True)
