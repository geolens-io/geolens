"""Check a publishing ref against the version stamped into the tagged tree."""

import os
import re
import sys
import tomllib
from pathlib import Path

from check_version_coherence import main as check_versions


def validate_tag(tag: str, canonical: str | None = None) -> str:
    """Return the GA version for a SemVer tag that also fits an OCI tag."""
    core, separator, suffix = tag.partition("-")
    if len(tag) > 129 or not re.fullmatch(
        r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", core
    ):
        raise ValueError("Expected a release tag vX.Y.Z or vX.Y.Z-rc.1")
    if separator:
        for part in suffix.split("."):
            if not re.fullmatch(r"[0-9A-Za-z-]+", part) or (
                part.isdecimal() and len(part) > 1 and part.startswith("0")
            ):
                raise ValueError("Invalid prerelease identifier")
    if canonical is not None and core[1:] != canonical:
        raise ValueError(f"Tag does not match backend version {canonical}")
    return core[1:]


if __name__ == "__main__":
    tag = os.environ["GITHUB_REF_NAME"]
    if os.environ["GITHUB_REF_TYPE"] != "tag":
        sys.exit("Publishing requires a tag ref")
    canonical = tomllib.loads(Path("backend/pyproject.toml").read_text())["project"][
        "version"
    ]
    validate_tag(tag, canonical)
    if "--package" in sys.argv and "-" in tag:
        sys.exit("A prerelease tag cannot publish GA packages")
    sys.exit(check_versions())
