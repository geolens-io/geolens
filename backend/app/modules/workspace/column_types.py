"""What a workspace package may carry into PostgreSQL: column types and names,
and the values that a CHECK constraint on a catalog column accepts."""

import re
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class ColumnType:
    """A PostgreSQL column type from the list a package may carry."""

    name: str
    args: tuple[int, ...] = ()
    time_zone: bool | None = None
    array: bool = False

    @property
    def sql(self) -> str:
        args = f"({','.join(str(arg) for arg in self.args)})" if self.args else ""
        zone = {None: "", True: " with time zone", False: " without time zone"}
        return f"{self.name}{args}{zone[self.time_zone]}{'[]' if self.array else ''}"


_SIMPLE_TYPES = (
    "smallint|integer|bigint|real|double precision|boolean|text|date|uuid"
    "|jsonb|json|bytea|interval|numeric|character varying"
)
# Names are looked up here, so ColumnType.sql never reuses the input text.
_TYPE_NAMES = {
    name: name for name in (*_SIMPLE_TYPES.split("|"), "character", "time", "timestamp")
}
_TYPE = re.compile(
    rf"(?P<simple>{_SIMPLE_TYPES})"
    r"|numeric\((?P<precision>[0-9]{1,4}),(?P<scale>-?[0-9]{1,4})\)"
    r"|(?P<char>character varying|character)\((?P<length>[0-9]{1,8})\)"
    r"|(?P<time>time|timestamp)(?:\((?P<fraction>[0-6])\))? (?P<zone>with|without) time zone"
)


def parse_column_type(text: str) -> ColumnType | None:
    """Read a ``format_type`` spelling; ``None`` for a type outside the list."""
    array = text.endswith("[]")
    match = _TYPE.fullmatch(text[:-2] if array else text)
    if match is None:
        return None
    if match["simple"]:
        return ColumnType(_TYPE_NAMES[match["simple"]], array=array)
    if match["precision"]:
        precision, scale = int(match["precision"]), int(match["scale"])
        if not (1 <= precision <= 1000 and -1000 <= scale <= 1000):
            return None
        return ColumnType("numeric", (precision, scale), array=array)
    if match["char"]:
        length = int(match["length"])
        if not 1 <= length <= 10_485_760:
            return None
        return ColumnType(_TYPE_NAMES[match["char"]], (length,), array=array)
    fraction = (int(match["fraction"]),) if match["fraction"] else ()
    zone = match["zone"] == "with"
    return ColumnType(_TYPE_NAMES[match["time"]], fraction, zone, array)


_SYSTEM_COLUMNS = ("ctid", "xmin", "xmax", "cmin", "cmax", "tableoid")


def check_column_name(name: str) -> str:
    """A stored column name the importer can create; raises ``ValueError``."""
    if re.search("[\x00\ud800-\udfff]", name) or not 1 <= len(name.encode()) <= 63:
        raise ValueError("a column name is 1 to 63 bytes of text without NUL")
    # PostgreSQL refuses its system column names in CREATE TABLE, even quoted.
    if name in ("gid", "geom", "geom_4326", *_SYSTEM_COLUMNS):
        raise ValueError("the name is taken by GeoLens or PostgreSQL")
    return name


# The lists below copy CHECK constraints and record types that this module
# can't import; a test compares each with its source.
# fmt: off
GEOMETRY_TYPES = ("POINT", "LINESTRING", "POLYGON", "MULTIPOINT", "MULTILINESTRING",
                  "MULTIPOLYGON", "GEOMETRYCOLLECTION", "GEOMETRY")
DatasetKind = Literal["vector_dataset", "raster_dataset", "vrt_dataset", "table",
                      "tiles3d_dataset", "pointcloud_dataset"]
UpdateFrequency = Literal["continual", "daily", "weekly", "monthly", "quarterly",
                          "biannually", "annually", "asNeeded", "irregular",
                          "notPlanned", "unknown"]
Sensitivity = Literal["public", "internal", "confidential", "restricted"]
DistributionType = Literal["download", "api", "ogcService", "ogc_features", "webApp",
                           "offlineAccess", "vector_tiles"]
ContactRole = Literal["resourceProvider", "custodian", "owner", "user", "distributor",
                      "originator", "pointOfContact", "principalInvestigator",
                      "processor", "publisher", "author", "sponsor", "coAuthor",
                      "collaborator", "editor", "mediator", "rightsHolder",
                      "contributor", "funder", "stakeholder"]
KeywordType = Literal["discipline", "place", "stratum", "temporal", "theme",
                      "dataCentre", "featureType", "instrument", "platform", "process",
                      "product", "project", "service", "subTopicCategory", "taxon"]
SourceFormat = Literal["geojson", "shapefile", "shp", "gpkg", "csv", "kml", "gml",
                       "wfs", "arcgis_featureserver", "fgdb", "created", "geotiff",
                       "ogcapi_features", "stac", "parquet", "json", "xlsx", "xls",
                       "fgb", "3dtiles", "copc", "database"]
SemanticRole = Literal["geometry", "identifier", "measure", "temporal", "categorical",
                       "category", "label", "foreign_key", "other"]
DomainType = Literal["continuous", "discrete", "categorical", "coded", "codedValue",
                     "boolean", "text", "date", "temporal", "geometry", "range"]
# fmt: on


def check_geometry_type(value: str) -> str:
    """A geometry type the datasets table accepts; raises ``ValueError``."""
    # The importer writes it into DDL, so only the ASCII spellings pass.
    if not (value.isascii() and value.upper() in GEOMETRY_TYPES):
        raise ValueError("geometry_type isn't one the datasets table accepts")
    return value
