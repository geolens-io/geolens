"""Which data formats a ZIP upload holds, read from its member names alone.

Format names are the only thing that leaves this module: a member's name or
folder is the uploader's own text and isn't repeated in a message.
"""

from __future__ import annotations

import zipfile
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from app.core.tiles3d import TILESET_ARCHIVE_SUFFIX, TILESET_ENTRY_POINT
from app.core.upload_errors import UnsafeUploadError

SHAPEFILE = "Shapefile"
DBF = "DBF"
GEODATABASE = "File geodatabase"
TILESET = "3D Tiles"
GEOTIFF = "GeoTIFF"

# zipfile raises NotImplementedError for a member that asks for a newer ZIP
# version than it supports.
_UNREADABLE = (OSError, zipfile.BadZipFile, NotImplementedError, UnicodeError)

_FORMAT_BY_SUFFIX = {
    ".shp": SHAPEFILE,
    ".shz": SHAPEFILE,
    ".dbf": DBF,
    ".gpkg": "GeoPackage",
    ".geojson": "GeoJSON",
    ".geojsonl": "GeoJSON",
    ".geojsons": "GeoJSON",
    ".topojson": "TopoJSON",
    ".json": "JSON",
    ".kml": "KML",
    ".kmz": "KMZ",
    ".csv": "CSV",
    ".tsv": "CSV",
    ".psv": "CSV",
    ".fgb": "FlatGeobuf",
    ".parquet": "GeoParquet",
    ".gml": "GML",
    ".gpx": "GPX",
    ".dxf": "DXF",
    ".dgn": "DGN",
    ".gmt": "GMT",
    ".mvt": "MVT",
    ".pmtiles": "PMTiles",
    ".tab": "MapInfo",
    ".mif": "MapInfo",
    ".xlsx": "Excel",
    ".xlsm": "Excel",
    ".xls": "Excel",
    ".ods": "ODS",
    ".sqlite": "SQLite",
    ".sqlite3": "SQLite",
    ".tif": GEOTIFF,
    ".tiff": GEOTIFF,
    ".laz": "LAZ",
    ".las": "LAS",
    TILESET_ARCHIVE_SUFFIX: TILESET,
    ".zip": "ZIP",
}

# GDAL driver -> the formats above that it reads. A driver absent here leaves
# out nothing we can name.
_FORMATS_BY_DRIVER = {
    "ESRI Shapefile": {SHAPEFILE, DBF},
    "OpenFileGDB": {GEODATABASE},
    "GPKG": {"GeoPackage"},
    "SQLite": {"SQLite"},
    "GeoJSON": {"GeoJSON", "JSON"},
    "GeoJSONSeq": {"GeoJSON", "JSON"},
    "ESRIJSON": {"GeoJSON", "JSON"},
    "JSONFG": {"GeoJSON", "JSON"},
    "TopoJSON": {"TopoJSON", "GeoJSON", "JSON"},
    "CSV": {"CSV"},
    "KML": {"KML", "KMZ"},
    "LIBKML": {"KML", "KMZ"},
    "FlatGeobuf": {"FlatGeobuf"},
    "GML": {"GML"},
    "XLSX": {"Excel"},
    "XLS": {"Excel"},
    "ODS": {"ODS"},
    "MapInfo File": {"MapInfo"},
    "DXF": {"DXF"},
    "DGN": {"DGN"},
    "GPX": {"GPX"},
    "OGR_GMT": {"GMT"},
    "MVT": {"MVT"},
    "PMTiles": {"PMTiles"},
}
# One file is one layer in these, named after the file, so a file without its
# layer was not read.
_ONE_LAYER_PER_FILE = {"ESRI Shapefile", "CSV"}

_SHAPEFILE_PARTS = {
    ".shx", ".prj", ".cpg", ".qix", ".sbn", ".sbx", ".qpj", ".qmd",
}  # fmt: skip


def _read_members(path: str) -> tuple[dict[str, list[PurePosixPath]], int]:
    """The data files per format, and how many other files the archive holds."""
    with zipfile.ZipFile(path) as archive:
        names = [
            name.replace("\\", "/")
            for name in archive.namelist()
            if not name.endswith(("/", "\\"))
        ]
    formats: dict[str, list[PurePosixPath]] = defaultdict(list)
    geodatabases: set[PurePosixPath] = set()
    csv_types: list[PurePosixPath] = []
    others = 0
    for name in names:
        member = PurePosixPath(name)
        if "__MACOSX" in member.parts or member.name.startswith("."):
            continue
        depth = next(
            (i for i, p in enumerate(member.parts[:-1]) if p.lower().endswith(".gdb")),
            None,
        )
        if depth is not None:
            geodatabases.add(PurePosixPath(*member.parts[: depth + 1]))
            continue
        suffix = member.suffix.lower()
        if member.name.lower() == TILESET_ENTRY_POINT:
            formats[TILESET].append(member)
        elif label := _FORMAT_BY_SUFFIX.get(suffix):
            formats[label].append(member)
        elif suffix == ".csvt":
            csv_types.append(member)
        elif suffix not in _SHAPEFILE_PARTS and not member.name.lower().endswith(
            ".shp.xml"
        ):
            others += 1
    if csv_types:
        csv_files = {
            (m.parent, m.stem.casefold())
            for m in formats.get("CSV", [])
            if m.suffix.lower() == ".csv"
        }
        others += sum((m.parent, m.stem.casefold()) not in csv_files for m in csv_types)
    if DBF in formats and SHAPEFILE in formats:
        shapes = {
            (m.parent, m.stem.casefold())
            for m in formats[SHAPEFILE]
            if m.suffix.lower() == ".shp"
        }
        for table in formats.pop(DBF):
            if (table.parent, table.stem.casefold()) not in shapes:
                formats[DBF].append(table)
    if geodatabases:
        formats[GEODATABASE] = sorted(geodatabases)
    return dict(formats), others


def unreadable_archive_refusal(path: str) -> UnsafeUploadError | None:
    """Why a ZIP that GDAL could not open was refused, from what it holds.

    None when the archive holds one dataset and nothing else, or isn't a
    readable ZIP: its content is then no reason for the failure.
    """
    if not path.lower().endswith(".zip"):
        return None
    try:
        formats, others = _read_members(path)
    except _UNREADABLE:
        return None
    if TILESET in formats:
        if not any(m.name.lower() == TILESET_ENTRY_POINT for m in formats[TILESET]):
            return UnsafeUploadError(
                "Unpack this ZIP and upload each .3tz file as a 3D Tiles tileset. "
                "Upload any other datasets separately.",
                code="archive_mixed_content",
                values={"formats": ", ".join(sorted(formats))},
            )
        return UnsafeUploadError(
            "This ZIP holds a 3D Tiles tileset. Upload it again as a 3D Tiles "
            "tileset instead of as geospatial files.",
            code="archive_holds_tileset",
        )
    if not formats:
        return UnsafeUploadError(
            "This ZIP holds no data file that GeoLens can import. Add a "
            "Shapefile, GeoPackage, GeoJSON or another supported file, then "
            "upload it again.",
            code="archive_no_data",
        )
    if set(formats) == {GEOTIFF}:
        return UnsafeUploadError(
            "This ZIP holds GeoTIFF files. GeoLens imports those without a "
            "ZIP: unpack it and upload the .tif files themselves.",
            code="archive_holds_rasters",
        )
    if sum(map(len, formats.values())) == 1 and not others:
        return None
    found = ", ".join(sorted(formats))
    return UnsafeUploadError(
        f"GeoLens can't read this ZIP as one dataset. Data found in it: {found}. "
        "Upload each data file on its own, or make one ZIP per dataset with no "
        "other files in it. If one still fails on its own, that file may be "
        "damaged.",
        code="archive_mixed_content",
        values={"formats": found},
    )


def _missing_layers(
    files: list[tuple[PurePosixPath, str]], layers: list[str]
) -> set[str]:
    # GDAL lists the directory it opens without descending into subfolders.
    # Give a name shared by a table and a shape to the shallower file first.
    remaining = Counter(layers)
    missing = set()
    uncertain = []
    for member, label in sorted(files, key=lambda item: len(item[0].parts)):
        if remaining[member.stem]:
            remaining[member.stem] -= 1
        elif member.stem.isascii():
            missing.add(label)
        else:
            uncertain.append(label)
    # The ZIP encoding may have changed a non-ASCII name on the way to GDAL.
    missing.update(uncertain[remaining.total() :])
    return missing


def left_out_formats(
    path: str, *, driver: str | None, layers: list[str] | None
) -> list[str]:
    """The formats in a ZIP that ``driver`` left unread, sorted by name.

    ``layers`` names the layers the driver found, or is None when they aren't
    known. A format it does read is listed too when one of its files gave no
    layer: there are more files than layers, or more files of one name than
    layers of that name. A standalone .dbf is a layer as well. For unmatched
    names outside ASCII only the counts are reliable.
    """
    read = _FORMATS_BY_DRIVER.get(driver or "")
    if read is None or not path.lower().endswith(".zip"):
        return []
    try:
        formats, _others = _read_members(path)
    except _UNREADABLE:
        return []
    left = {label for label in formats if label not in read}
    # A directory of vector tiles can carry its layer definitions in metadata.json.
    if driver == "MVT" and all(
        m.name.lower() == "metadata.json" for m in formats.get("JSON", [])
    ):
        left.discard("JSON")
    if driver in _ONE_LAYER_PER_FILE and layers is not None:
        files = [(m, label) for label in read for m in formats.get(label, [])]
        left.update(_missing_layers(files, layers))
    return sorted(left)
