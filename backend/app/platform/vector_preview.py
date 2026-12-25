"""The 422 mapping shared by the import preview and the re-upload preview.

In ``platform/`` because the re-upload preview may not import
``app.processing``; each caller passes the preview function it reaches.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import structlog
from fastapi import HTTPException, status

from app.core.missing_crs import assumes_4326, check_missing_crs
from app.core.upload_errors import (
    IngestCeilingError,
    UnsafeUploadError,
    refusal_detail,
)

logger = structlog.get_logger(__name__)

PreviewFn = Callable[..., Awaitable[dict[str, Any]]]


def _outside_lonlat(path: str, info: dict[str, Any]) -> bool:
    """Whether data read as EPSG:4326 has coordinates that can't be degrees.

    Longitudes up to 360 pass, since the import shifts them back to -180..180.
    """
    extent = info.get("extent")
    if not extent or info.get("geometry_type") is None:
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
    west, south, east, north = extent[:4]
    return west < -180 or east > 360 or south < -90 or north > 90


def _add_review_facts(path: str, info: dict[str, Any]) -> None:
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


async def preview_vector_file(
    preview: PreviewFn,
    path: str | None,
    layer_name: str | None,
    *,
    job_id: uuid.UUID,
    downloaded: Path | None,
) -> dict[str, Any]:
    """Run ``preview(path, layer_name=layer_name)`` and return what it reads.

    The result also carries ``crs_required`` and
    ``coordinates_outside_lonlat``. A ceiling or content refusal answers 422
    with its coded detail; any other failure answers 422 ``preview_failed``. ``downloaded``, the
    local copy of a stored upload, is removed on every path.
    """
    try:
        info = await preview(path, layer_name=layer_name)
        if path is not None:
            _add_review_facts(path, info)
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
