"""Request-level layer_name validation for the ingest endpoints.

A user-supplied ``layer_name`` (preview query param, vector commit
body, fan-out request) reaches GDAL argv as a positional token. These helpers
give the router endpoints clear 4xx responses before any job state changes;
the argv-level backstop is ``ogr.validate_layer_name_argv``.
"""

from typing import TYPE_CHECKING

from fastapi import HTTPException, status

from app.platform.gdal_argv import reject_option_like_layer_name
from app.processing.ingest.gdal_drivers import only_layer_with_features

if TYPE_CHECKING:
    from app.platform.jobs.models import IngestJob

__all__ = [
    "known_layer_names",
    "reject_option_like_layer_name",
    "validate_commit_layer_name",
]


def known_layer_names(job: "IngestJob") -> set[str]:
    """Normalise job.user_metadata['all_layers'] to a set of layer-name strings.

    Entries may be dicts ({name: str, ...}) or plain strings. Empty when the
    preview recorded no layer list (single-layer sources).
    """
    all_layers: list = (job.user_metadata or {}).get("all_layers") or []
    if all_layers and isinstance(all_layers[0], dict):
        return {lay.get("name", "") for lay in all_layers}
    return set(all_layers)


def _require_layer_name(job: "IngestJob") -> None:
    """Refuse a commit that names no layer when the source leaves a choice."""
    # The list, not the set: two layers can share a name.
    layers = (job.user_metadata or {}).get("all_layers") or []
    if len(layers) < 2 or only_layer_with_features(layers):
        return
    names = sorted(known_layer_names(job))
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "code": "layer_required",
            "message": (
                "This file has more than one layer, so nothing was imported. "
                "Send layer_name to choose one, or commit-fan-out to import "
                f"each as its own dataset. Layers: {', '.join(names)}"
            ),
            "available_layers": names,
        },
    )


def validate_commit_layer_name(job: "IngestJob", layer_name: object) -> None:
    """Guard the single-layer commit endpoint's layer_name.

    Rejects option-like names outright, and names absent from the preview's
    all_layers when that list exists. A commit makes one dataset, so a source
    whose preview listed several layers needs a name, unless only one of them
    has features. Sources with no
    all_layers get the dash guard only; the worker checks both again, for a
    commit whose job was never previewed.
    """
    if not isinstance(layer_name, str) or not layer_name:
        _require_layer_name(job)
        return
    reject_option_like_layer_name(layer_name)
    known = known_layer_names(job)
    if known and layer_name not in known:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": "Unknown layer name — not found in the uploaded file",
                "unknown_layers": [layer_name],
                "available_layers": sorted(known),
            },
        )
