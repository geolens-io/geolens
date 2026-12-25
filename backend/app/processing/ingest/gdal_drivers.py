"""Which OGR drivers may open a staged upload.

GDAL picks a driver by asking every registered one whether it recognises the
bytes, and several answer yes to a document that is really a set of
instructions: OGR_VRT follows ``<SrcDataSource>`` to an arbitrary path or URL,
and WFS identifies on content alone (``<OGRWFSDataSource>`` bytes, any
filename, any archive depth) then fetches whatever ``<URL>`` names.

So the upload path stops asking: the declared extension becomes repeated
``-if <driver>`` arguments restricting which drivers may even be attempted.
An unlisted extension falls back to ``ARCHIVE_MEMBER_DRIVERS`` (local-file
drivers only, the conservative direction).

This is the primary layer. ``gdal_vector_safe_env``
(``platform/gdal_env.py``) is the independent second layer, catching what an
allowlist can't: a driver short name containing a space can't be named in
``GDAL_SKIP`` at all, and a driver added to a future base image is excluded
here only by omission. Neither reaches SQLite/GPKG (a legitimate upload format
and a database written in full by the uploader), so the third layer there is
a content check, ``validate_content_directives`` in ``ingest/validation.py``.
Every extension mapped to ``GPKG``/``SQLite`` here must also appear in that
module's ``SQLITE_FAMILY_EXTENSIONS`` (``tests/test_rule2_structural.py``
asserts it).
"""

from pathlib import Path

from app.core.pointcloud import (
    LAZ_WITHOUT_KIND,
    POINTCLOUD_FILE_TYPE,
    POINTCLOUD_SUFFIX,
)
from app.core.upload_errors import UnsafeUploadError

# Every driver a legitimate upload can need, none that reaches the network
# or follows a pointer out of the document. A ZIP is the widest case: GDAL
# opens ``/vsizip/<archive>`` and the member could be any of these. Names
# are GDAL driver short names as ``ogrinfo --formats`` prints them; an
# unrecognised name is a WARNING to GDAL, not an error, so
# ``tests/test_gdal_driver_clamp_1846.py`` pins each one against a real GDAL.
ARCHIVE_MEMBER_DRIVERS: tuple[str, ...] = (
    "ESRI Shapefile",
    "OpenFileGDB",
    "GPKG",
    "SQLite",
    "GeoJSON",
    "GeoJSONSeq",
    "ESRIJSON",
    "TopoJSON",
    "JSONFG",
    "CSV",
    "KML",
    "LIBKML",
    "FlatGeobuf",
    "GML",
    "XLSX",
    "XLS",
    "ODS",
    "MapInfo File",
    "DXF",
    "DGN",
    "GPX",
    "OGR_GMT",
    "MVT",
    "PMTiles",
    "GTFS",
)

# Declared upload extension -> the drivers that may be attempted for it,
# shared by every vector GDAL subprocess on the upload path.
#
# ``.kmz`` is a zipped KML, opened by LIBKML or at its root KML member, so it
# gets the KML pair, not the archive union. ``.parquet`` is absent on
# purpose: it never reaches a GDAL subprocess (no Arrow driver on this
# build; ``ingest/parquet.py`` handles it in-process). ``.tif``/``.tiff`` go
# through the raster pipeline's own clamp.
_DRIVERS_BY_EXTENSION: dict[str, tuple[str, ...]] = {
    ".zip": ARCHIVE_MEMBER_DRIVERS,
    ".shz": ("ESRI Shapefile",),
    ".shp": ("ESRI Shapefile",),
    ".gdb": ("OpenFileGDB",),
    ".gpkg": ("GPKG",),
    ".sqlite": ("SQLite",),
    ".sqlite3": ("SQLite",),
    ".db": ("SQLite",),
    ".geojson": ("GeoJSON",),
    ".json": ("GeoJSON", "GeoJSONSeq", "ESRIJSON", "TopoJSON", "JSONFG"),
    ".topojson": ("TopoJSON",),
    ".geojsonl": ("GeoJSONSeq",),
    ".geojsons": ("GeoJSONSeq",),
    ".csv": ("CSV",),
    ".tsv": ("CSV",),
    ".psv": ("CSV",),
    ".kml": ("LIBKML", "KML"),
    ".kmz": ("LIBKML", "KML"),
    ".fgb": ("FlatGeobuf",),
    ".gml": ("GML",),
    ".xlsx": ("XLSX",),
    ".xlsm": ("XLSX",),
    ".xls": ("XLS",),
    ".ods": ("ODS",),
    ".tab": ("MapInfo File",),
    ".mif": ("MapInfo File",),
    ".dxf": ("DXF",),
    ".dgn": ("DGN",),
    ".gpx": ("GPX",),
    ".gmt": ("OGR_GMT",),
    ".mvt": ("MVT",),
    ".pmtiles": ("PMTiles",),
}

GEODATABASE_DRIVER = "OpenFileGDB"
# A file geodatabase keeps a feature class's attachments in `<name>__ATTACH`
# and the link back to it in `<name>__ATTACHREL`; neither is a dataset.
_GDB_ATTACHMENT_SUFFIXES = ("__ATTACH", "__ATTACHREL")
_SQLITE_DRIVERS = ("GPKG", "SQLite")


def offered_layers(driver: str | None, layers: list[dict]) -> list[dict]:
    """The layers to offer: no geodatabase attachment tables, no QGIS tables.

    The suffixes mean attachment only in a geodatabase. A file that holds
    nothing else keeps them all so it still previews.
    """
    if driver == GEODATABASE_DRIVER:
        kept = [
            lyr
            for lyr in layers
            if not lyr.get("name", "").upper().endswith(_GDB_ATTACHMENT_SUFFIXES)
        ]
    elif driver in _SQLITE_DRIVERS:
        kept = [lyr for lyr in layers if not _is_qgis_table(lyr)]
    else:
        return layers
    return kept or layers


def only_layer_with_features(layers: list) -> str | None:
    """The layer to use when none was chosen: the one listed layer with features.

    None when several have features or none has, when any count is unknown, and
    when the name isn't unique, since GDAL would then open the first of them.
    """
    names = [entry.get("name") for entry in layers if isinstance(entry, dict)]
    counts = [entry.get("feature_count") for entry in layers if isinstance(entry, dict)]
    if len(counts) < len(layers) or not all(
        isinstance(count, int) and count >= 0 for count in counts
    ):
        return None
    filled = [name for name, count in zip(names, counts, strict=True) if count]
    return filled[0] if len(filled) == 1 and names.count(filled[0]) == 1 else None


# The tables QGIS keeps its styles and its projects in, with columns that tell
# them from a user's own table of that name.
_QGIS_TABLES = {
    "layer_styles": {"styleQML", "styleSLD"},
    "qgis_projects": {"metadata", "content"},
}


def is_qgis_project_table(info: dict) -> bool:
    """Whether ``run_ogrinfo`` metadata describes the table QGIS keeps projects in."""
    return (
        info["layer_name"] == "qgis_projects"
        and not info["geometry_type"]
        and _QGIS_TABLES["qgis_projects"]
        <= {column["name"] for column in info.get("columns") or ()}
    )


def _is_qgis_table(layer: dict) -> bool:
    columns = _QGIS_TABLES.get(layer.get("name", ""))
    return (
        columns is not None
        and not layer.get("geometryFields")
        and columns <= {field.get("name") for field in layer.get("fields", [])}
    )


def attachments_omitted_unread(driver: str | None, file_path: str) -> bool | None:
    """``attachments_omitted`` for a source whose full layer list wasn't read.

    Unknown (None) for a geodatabase, and when no driver was reported for a
    file whose extension allows one; False for any other format.
    """
    drivers = (driver,) if driver else allowed_input_drivers(file_path)
    return None if GEODATABASE_DRIVER in drivers else False


def allowed_input_drivers(file_path: str) -> tuple[str, ...]:
    """The drivers that may be attempted for a staged upload path.

    A ``.laz`` point cloud is refused rather than given the archive union: no
    GDAL driver may open one.
    """
    suffix = Path(file_path).suffix.lower()
    if suffix == POINTCLOUD_SUFFIX:
        raise UnsafeUploadError(
            LAZ_WITHOUT_KIND,
            code="pointcloud_kind_required",
            values={"file_type": POINTCLOUD_FILE_TYPE},
        )
    return _DRIVERS_BY_EXTENSION.get(suffix, ARCHIVE_MEMBER_DRIVERS)


def local_input_driver_args(file_path: str) -> list[str]:
    """``-if`` arguments restricting ogrinfo/ogr2ogr to the allowed drivers.

    Flat argv fragment for callers to splat into the command being built.
    ``-if`` is repeatable; verified accepted by both tools on GDAL 3.10.3
    and 3.13.0.
    """
    args: list[str] = []
    for driver in allowed_input_drivers(file_path):
        args += ["-if", driver]
    return args
