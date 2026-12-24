"""The version of the running GeoLens release."""

from importlib import metadata

# Images and uv checkouts install no backend distribution, so this is the
# version they report. `make bump` rewrites it and `make version-check` holds it
# to the other version sites.
_FALLBACK_APP_VERSION = "1.38.0"


def app_version() -> str:
    """The installed backend distribution's version, else the release's."""
    try:
        return metadata.version("geolens-backend")
    except metadata.PackageNotFoundError:
        return _FALLBACK_APP_VERSION
