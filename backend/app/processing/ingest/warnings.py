"""Structured ingest-warning producer contract for ``IngestJob.user_metadata['warnings']``.

These TypedDicts pin the producer side so mypy catches a malformed ``kind``
or ``details`` shape at the call site rather than at client deserialize
time. Matching Pydantic models live in ``app.jobs.schemas``, validated by
the router before ``JobStatusResponse`` goes out.
"""

from collections.abc import Sequence
from typing import Literal, NotRequired, TypedDict

from app.core.failure_reason import INTERNAL_FAILURE_REASON, redact_failure_reason


class ReservedRenameDetail(TypedDict):
    original: str
    renamed: str


class ReservedRenameWarning(TypedDict):
    kind: Literal["reserved_rename"]
    details: list[ReservedRenameDetail]


class DbfTruncationDetail(TypedDict):
    truncated: str
    originals: list[str]


class DbfTruncationCollisionWarning(TypedDict):
    kind: Literal["dbf_truncation_collision"]
    details: list[DbfTruncationDetail]


class MercatorClipDetail(TypedDict):
    dropped_features: int
    clipped_features: int
    polar_only: NotRequired[bool]


class MercatorClipWarning(TypedDict):
    kind: Literal["mercator_clip"]
    details: MercatorClipDetail


class MercatorClipCounts(TypedDict):
    """Return shape of ``clip_to_mercator_bounds``.

    ``shifted_longitudes``: source was 0..360, translated to -180..180
    before the clip ran. ``clip_skipped``: clip didn't run
    because the safe envelope degenerated in the source CRS; the
    longitude shift was still applied. ``polar_only``: the clip trimmed
    geometry and none of it lay outside longitude ±180° or latitude ±90° in
    EPSG:4326, so the source itself is not at fault; omitted otherwise.
    """

    shifted_longitudes: bool
    dropped_features: int
    clipped_features: int
    clip_skipped: NotRequired[bool]
    polar_only: NotRequired[bool]


class ZmDroppedDetail(TypedDict):
    features: int


class ZmDroppedWarning(TypedDict):
    kind: Literal["zm_dropped"]
    details: ZmDroppedDetail


class SourcePartsSkipped(TypedDict):
    empty_layers: list[str]
    ignored_files: list[str]
    attributes_at_risk: bool


IngestJobWarning = (
    ReservedRenameWarning
    | DbfTruncationCollisionWarning
    | MercatorClipWarning
    | ZmDroppedWarning
)


def make_reserved_rename_warning(
    renames: list[dict],
) -> ReservedRenameWarning:
    """Build a ``reserved_rename`` warning from ``rename_reserved_columns`` output."""
    return ReservedRenameWarning(
        kind="reserved_rename",
        details=[
            ReservedRenameDetail(
                original=str(r.get("original", "")),
                renamed=str(r.get("renamed", "")),
            )
            for r in renames
        ],
    )


def make_dbf_truncation_warning(
    collisions: list[dict],
) -> DbfTruncationCollisionWarning:
    """Build a ``dbf_truncation_collision`` warning from the detector output."""
    return DbfTruncationCollisionWarning(
        kind="dbf_truncation_collision",
        details=[
            DbfTruncationDetail(
                truncated=str(c.get("truncated", "")),
                originals=[str(o) for o in c.get("originals", [])],
            )
            for c in collisions
        ],
    )


def make_mercator_clip_warning(
    clip: MercatorClipCounts | None,
) -> MercatorClipWarning | None:
    """Build a ``mercator_clip`` warning, or None when no geometry was lost.

    The Web Mercator clamp can silently empty geometry (a point at lat -89.95
    becomes ``MULTIPOINT EMPTY``); this makes that visible. A skipped clip
    changed nothing, so it gives no warning; the clip logs it. Any shape other
    than the counts dict yields None rather than a malformed warning.
    """
    if not isinstance(clip, dict):
        return None
    dropped = clip.get("dropped_features")
    clipped = clip.get("clipped_features")
    if not isinstance(dropped, int) or not isinstance(clipped, int):
        return None
    if dropped <= 0 and clipped <= 0:
        return None
    details = MercatorClipDetail(
        dropped_features=max(dropped, 0),
        clipped_features=max(clipped, 0),
    )
    if clip.get("polar_only"):
        details["polar_only"] = True
    return MercatorClipWarning(kind="mercator_clip", details=details)


def make_zm_dropped_warning(features: int) -> ZmDroppedWarning | None:
    """Build a ``zm_dropped`` warning, or None when no feature lost Z or M."""
    if features <= 0:
        return None
    return ZmDroppedWarning(
        kind="zm_dropped", details=ZmDroppedDetail(features=features)
    )


def first_names(names: Sequence[str], limit: int = 20) -> list[str]:
    """The first ``limit`` names, fit to store and show, with an ellipsis for the rest."""
    shown = [_shown_name(name) for name in names[:limit]]
    return [*shown, "\u2026"] if len(names) > limit else shown


# Zero-width characters that Persian and Indic spelling needs. They can't
# reorder text, unlike the other unprintable format characters.
_JOINERS = "\u200c\u200d"


def _shown_name(name: str) -> str:
    """A source's own name on one line, without credentials, cut to 200 characters.

    Redaction comes before the cut, since it only knows a credential it sees
    whole. Its cost grows with the square of the length, so a name past 2,000
    characters is shown as an ellipsis.
    """
    if len(name) > 2000:
        return "\u2026"
    line = "".join(
        char if char.isprintable() or char in _JOINERS else "\ufffd"
        for char in " ".join(name.split())
    )
    shown = redact_failure_reason(line)
    if shown == INTERNAL_FAILURE_REASON:
        return "\u2026"
    return shown[:200] + "\u2026" if len(shown) > 200 else shown


def source_parts_skipped(
    *,
    empty_layers: Sequence[str] = (),
    ignored_files: Sequence[str] = (),
    attributes_at_risk: bool = False,
) -> SourcePartsSkipped | None:
    """The job's ``source_parts_skipped`` outcome, or None when nothing was left out."""
    if not (empty_layers or ignored_files or attributes_at_risk):
        return None
    return SourcePartsSkipped(
        empty_layers=first_names(empty_layers),
        ignored_files=first_names(ignored_files),
        attributes_at_risk=attributes_at_risk,
    )
