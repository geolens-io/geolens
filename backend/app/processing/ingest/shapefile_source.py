"""Facts about a zipped or Shapefile source that GDAL needs the caller to supply."""

import os
import xml.parsers.expat
import zipfile
import zlib
from pathlib import PurePosixPath
from typing import NamedTuple

from app.core.failure_reason import FixedReason
from app.core.upload_errors import UnsafeUploadError
from app.processing.ingest.warnings import first_names


_MISSING_PART = FixedReason(
    "This ZIP holds {shapefile} without {missing}. "
    "Add the missing file and upload the ZIP again.",
    code="archive_missing_shapefile_part",
)


def validate_shapefile_parts(archive: zipfile.ZipFile) -> None:
    """Require each Shapefile's index and attributes in its own folder."""
    shapes: list[PurePosixPath] = []
    parts: set[PurePosixPath] = set()
    for name in archive.namelist():
        if name.endswith(("/", "\\")):
            continue
        member = PurePosixPath(name.replace("\\", "/"))
        suffix = member.suffix.lower()
        if suffix in {".shx", ".dbf"}:
            parts.add(member.with_suffix(suffix))
        elif (
            suffix == ".shp"
            and not member.name.startswith(".")
            and "__MACOSX" not in member.parts
            and not _gdb_folder(str(member))
        ):
            shapes.append(member)

    for shape in shapes:
        for suffix in (".shx", ".dbf"):
            if shape.with_suffix(suffix) not in parts:
                stem = first_names([shape.stem])[0]
                values = {"shapefile": stem + shape.suffix, "missing": stem + suffix}
                raise UnsafeUploadError(
                    _MISSING_PART.fill(**values), code=_MISSING_PART.code, values=values
                )


def zip_dataset_root(file_path: str) -> str | None:
    """The folder inside a zip that GDAL has to be pointed at, else None.

    A zip holding one ``.gdb`` folder, at any depth, gets that folder:
    OpenFileGDB opens a zip's root only when the zip is named ``*.gdb.zip``
    or ``*_gdb.zip``. Otherwise it is the one top-level folder every member
    lives in, because GDAL opens ``/vsizip/<archive>`` as a directory listing
    of its root and a Shapefile set packaged inside a folder is only found
    through that folder.
    """
    try:
        with zipfile.ZipFile(file_path) as archive:
            # GDAL lists members without a leading "./".
            members = (
                n.replace("\\", "/").removeprefix("./") for n in archive.namelist()
            )
            names = [n for n in members if not n.startswith("__MACOSX/")]
    except (OSError, zipfile.BadZipFile):
        return None
    gdbs = {folder for n in names if (folder := _gdb_folder(n))}
    if len(gdbs) == 1:
        return gdbs.pop()
    tops = {n.split("/", 1)[0] for n in names if n}
    if len(tops) != 1 or any("/" not in n for n in names if n):
        return None
    (top,) = tops
    return top


class KmzParts(NamedTuple):
    """How a KMZ is read, and what that leaves out."""

    # The member GDAL has to be pointed at; None leaves the KMZ itself to GDAL.
    root: str | None = None
    unread: tuple[str, ...] = ()
    attributes_at_risk: bool = False


def kmz_parts(file_path: str) -> KmzParts:
    """Which KML member GDAL has to be pointed at in a KMZ, and what it misses.

    GDAL drops the ExtendedData of every placemark in a Folder when it opens the
    KMZ itself, and keeps it when it opens the member. A main document that links
    to other members, as GDAL and GeoLens write one, only reads through the KMZ.
    There GDAL starts at the first KML member and skips its own placemarks.
    """
    try:
        with zipfile.ZipFile(file_path) as archive:
            documents = {
                info.filename: info
                for info in archive.infolist()
                if info.filename.lower().endswith(".kml")
                and "__MACOSX" not in info.filename
            }
            if not documents:
                return KmzParts()
            first = next(iter(documents))
            root = next((n for n in documents if _is_doc_kml(n)), first)
            path = root.replace("\\", "/").removeprefix("./")
            if not _linked_members(archive, documents, root) and not (
                path.startswith("/") or ".." in path.split("/")
            ):
                return KmzParts(path, tuple(n for n in documents if n != root))
            linked = _linked_members(archive, documents, first)
            return KmzParts(
                unread=tuple(n for n in documents if n not in {first, *linked}),
                attributes_at_risk=_mentions(
                    archive, documents[first], b"<Placemark" if linked else b"<Folder"
                )
                or any(
                    _mentions(archive, documents[name], tag)
                    for name in linked
                    for tag in (b"<Folder", b"<NetworkLink")
                ),
            )
    except (OSError, RuntimeError, zipfile.BadZipFile, zlib.error):
        return KmzParts()


def _is_doc_kml(name: str) -> bool:
    return name.replace("\\", "/").removeprefix("./").lstrip("/").lower() == "doc.kml"


class _EntityDeclared(Exception):
    pass


def _linked_members(
    archive: zipfile.ZipFile, documents: dict[str, zipfile.ZipInfo], name: str
) -> set[str]:
    """The other members that GDAL follows the document's links to.

    GDAL follows a NetworkLink that sits directly in the outermost Document or
    Folder, and only when its href spells the member's name exactly.
    """
    if len(documents) < 2 or not _mentions(archive, documents[name], b"<NetworkLink"):
        return set()
    open_tags: list[str] = []
    href: list[str] = []
    linked: set[str] = set()

    def start(tag: str, _attributes: dict) -> None:
        open_tags.append(tag)
        href.clear()

    def text(data: str) -> None:
        if open_tags[-1] == "href" and len(href) < 100:
            href.append(data)

    def end(tag: str) -> None:
        open_tags.pop()
        if (
            tag == "href"
            and open_tags[-2:-1] == ["NetworkLink"]
            and sum(t in ("Document", "Folder") for t in open_tags) == 1
        ):
            linked.add("".join(href).split("#", 1)[0])

    def refuse_entity(*_args: object) -> None:
        # Raw expat expands internal entities without a limit.
        raise _EntityDeclared

    parser = xml.parsers.expat.ParserCreate()
    parser.StartElementHandler = start
    parser.CharacterDataHandler = text
    parser.EndElementHandler = end
    parser.EntityDeclHandler = refuse_entity
    try:
        with archive.open(documents[name]) as member:
            while chunk := member.read(1_048_576):
                parser.Parse(chunk, False)
    except (xml.parsers.expat.ExpatError, _EntityDeclared, ValueError, LookupError):
        # GDAL refuses such a document as well, or stops where this did. Python
        # raises the last two for an encoding it can't decode or doesn't know.
        pass
    return (linked & documents.keys()) - {name}


def _mentions(archive: zipfile.ZipFile, info: zipfile.ZipInfo, word: bytes) -> bool:
    """Whether a member holds an ASCII ``word``, also when it is UTF-16."""
    tail = b""
    with archive.open(info) as member:
        while chunk := member.read(1_048_576):
            chunk = chunk.replace(b"\0", b"")
            if word in tail + chunk:
                return True
            tail = chunk[-len(word) :]
    return False


def _gdb_folder(name: str) -> str | None:
    parts = name.split("/")
    for depth, part in enumerate(parts[:-1], start=1):
        if part.lower().endswith(".gdb"):
            return "/".join(parts[:depth])
    return None


def declares_dbf_encoding(file_path: str, layer_name: str | None = None) -> bool:
    """Whether a zipped or loose Shapefile states its text encoding.

    A ``.cpg`` with content, or a nonzero language-driver byte in the ``.dbf``
    header, lets GDAL recode attribute text to UTF-8 itself.
    """
    try:
        if file_path.lower().endswith(".zip"):
            with zipfile.ZipFile(file_path) as archive:
                members = {
                    n.replace("\\", "/").lower(): n
                    for n in archive.namelist()
                    if not n.endswith("/")
                }
                for lower, name in members.items():
                    stem = PurePosixPath(lower).stem
                    if lower.startswith("__macosx/") or stem.startswith("._"):
                        continue
                    if layer_name and stem != layer_name.lower():
                        continue
                    if lower.endswith((".cpg", ".dbf")):
                        with archive.open(name) as member:
                            head = member.read(32)
                        if _head_declares_encoding(lower, head):
                            return True
            return False
        base = os.path.splitext(file_path)[0]
        for ext in (".cpg", ".dbf"):
            if os.path.isfile(base + ext):
                with open(base + ext, "rb") as member:
                    if _head_declares_encoding(ext, member.read(32)):
                        return True
    except (OSError, zipfile.BadZipFile):
        return False
    return False


def _head_declares_encoding(name: str, head: bytes) -> bool:
    if name.endswith(".cpg"):
        return bool(head.strip())
    return len(head) > 29 and head[29] != 0
