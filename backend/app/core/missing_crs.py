"""The missing-CRS gate shared by the ingest tasks and the re-upload preview."""

from __future__ import annotations

# File formats whose missing CRS declaration conventionally means EPSG:4326
# (lon/lat). Anything else with geometry but no detectable CRS must fail (or
# carry a user srid_override) instead of silently assuming 4326.
ASSUMES_4326_SUFFIXES = (".csv", ".geojson", ".json", ".xlsx", ".xls")


def assumes_4326(file_path: str, *, driver: str | None, crs_unresolved: bool) -> bool:
    """Whether a source with geometry and no detected CRS is read as EPSG:4326.

    True for a file with one of ``ASSUMES_4326_SUFFIXES`` and for anything GDAL
    opened as GeoJSON, a zip member included, unless ogrinfo flagged its
    declared CRS as one it could not read (``crs_unresolved``).
    """
    if crs_unresolved:
        return False
    return file_path.lower().endswith(ASSUMES_4326_SUFFIXES) or driver == "GeoJSON"


def check_missing_crs(
    *,
    file_path: str,
    has_geometry: bool,
    detected_srid: int | None,
    srid_override: int | None,
    crs_unresolved: bool = False,
    driver: str | None = None,
) -> str | None:
    """Missing-CRS gate: the error message when a spatial source declares no
    CRS and the user gave no override, or None when ingest may proceed.

    ``crs_unresolved`` and ``driver`` are ogrinfo's; ``assumes_4326`` decides
    which sources with no CRS proceed as EPSG:4326.
    """
    if not has_geometry or detected_srid is not None or srid_override is not None:
        return None
    if assumes_4326(file_path, driver=driver, crs_unresolved=crs_unresolved):
        return None
    return (
        "Missing CRS: no coordinate system detected. "
        "Ensure the file includes CRS information "
        "(e.g., .prj file for Shapefiles) or provide an SRID override."
    )
