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


def _outside_lonlat(path: str, info: dict[str, Any]) -> bool:
    """Whether data read as EPSG:4326 has coordinates that can't be degrees.

    The importer shifts only whole features east of 180 in a 0..360 layer.
    Layer bounds alone cannot distinguish a crossing line from two points.
    """
    if info.get("geometry_type") is None:
        return False
    if info.get("srid") != 4326 and not (
        info.get("srid") is None
        and assumes_4326(
            path,
            driver=info.get("driver"),
            crs_unresolved=bool(info.get("crs_unresolved")),
        )
    ):
        return False
    samples = info.get("sample_extents", [])
    bounds = [
        box
        for box in [info.get("extent"), *samples]
        if box
        and len(box) == 4
        and all(
            type(v) is int or (isinstance(v, float) and math.isfinite(v)) for v in box
        )
    ]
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
