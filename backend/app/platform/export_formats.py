"""Bulk export types shared by catalog discovery and file writers."""

from enum import StrEnum


class ExportFormat(StrEnum):
    media_type: str
    requires_geometry: bool

    def __new__(cls, key: str, media_type: str, requires_geometry: bool = True):
        member = str.__new__(cls, key)
        member._value_ = key
        member.media_type = media_type
        member.requires_geometry = requires_geometry
        return member

    gpkg = "gpkg", "application/geopackage+sqlite3"
    geojson = "geojson", "application/geo+json"
    shp = "shp", "application/zip"
    csv = "csv", "text/csv", False
    parquet = "parquet", "application/vnd.apache.parquet"
    fgb = "fgb", "application/vnd.flatgeobuf"
    pmtiles = "pmtiles", "application/vnd.pmtiles"
    kml = "kml", "application/vnd.google-earth.kml+xml"
    kmz = "kmz", "application/vnd.google-earth.kmz"

    def available_for(self, geometry_type: str | None) -> bool:
        return geometry_type is not None or not self.requires_geometry
