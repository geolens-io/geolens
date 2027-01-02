"""Export orchestration: validate params, run ogr2ogr, package output."""

import os
import re
import shutil
import uuid
import zipfile
from urllib.parse import quote

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.async_io import run_in_thread_draining
from app.core.config import settings
from app.core.csv_safety import numeric_column_names
from app.core.db.compiled_cache import UNCACHED
from app.processing.export.ogr import (
    FORMAT_MAP,
    KML_FORMATS,
    PARQUET_MEDIA_TYPE,
    KmlRepair,
    run_ogr2ogr_export,
)
from app.processing.export.where_validator import canonical_where
from app.processing.ingest.metadata import _qtable
from app.platform.sql_text import sql_for_text
from app.core.runtime.staging import ensure_staging_ready

logger = structlog.stdlib.get_logger(__name__)


# Every export format must produce identical bytes for two conversions of
# unchanged data. The artifact cache keys on that digest, so a writer that
# stamps the conversion moment makes every rebuild look new: the selection
# stays permanently `contested`, and a contested selection refuses every range.
# `test_export_artifact_cache_1532.py` pins it per format.

# The DOS epoch, the earliest a ZIP directory entry can represent; like the
# GeoPackage constant below, it reads as "deliberately not a time".
_ZIP_FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)

# Regular file, 0644. Pinned rather than copied from the member's own stat so
# the archive can't move with the worker's umask. The DEFLATE level is not
# pinned: zlib's default already resolves to a fixed level, and level 6 output
# can itself change between zlib releases, so pinning would guarantee nothing.
_ZIP_FIXED_EXTERNAL_ATTR = 0o100644 << 16

# dBASE III header: byte 0 is the version, bytes 1..3 are the date of last
# update as (year-1900, month, day). ogr2ogr writes today's date, so two
# shapefile exports differ across a midnight boundary; it is rewritten to
# 1970-01-01. Nothing reads this field (verified with ogrinfo), and it's three
# bytes at a fixed offset, so it's patched in place rather than reopened via GDAL.
_DBF_LAST_UPDATE_OFFSET = 1
_DBF_FIXED_LAST_UPDATE = bytes((70, 1, 1))


def _normalize_dbf_date(path: str) -> None:
    """Blank the dBASE last-update date so it cannot vary by build day."""
    with open(path, "r+b") as handle:
        handle.seek(_DBF_LAST_UPDATE_OFFSET)
        handle.write(_DBF_FIXED_LAST_UPDATE)


# dBASE header layout: its length at byte 8, then from byte 32 one 32-byte
# descriptor per field, each starting with a zero-padded name.
_DBF_HEADER_LENGTH = slice(8, 10)
_DBF_DESCRIPTOR_BYTES = 32
_DBF_NAME_BYTES = 10


def _repair_dbf_field_names(path: str) -> None:
    """Make every field name whole UTF-8 characters, and unique.

    GDAL shortens a name to 10 bytes even in the middle of a character, and
    tells two names apart by the broken bytes that dropping them removes.
    """
    size = _DBF_DESCRIPTOR_BYTES
    with open(path, "r+b") as handle:
        header = bytearray(handle.read(size))
        header += handle.read(
            int.from_bytes(header[_DBF_HEADER_LENGTH], "little") - size
        )
        fields = range(size, len(header) - size + 1, size)
        raw = [bytes(header[at : at + 11]).split(b"\0")[0] for at in fields]
        names = [name.decode(errors="ignore") for name in raw]
        taken = {
            name.casefold()
            for name, stored in zip(names, raw, strict=True)
            if name.encode() == stored
        }
        for at, name, stored in zip(fields, names, raw, strict=True):
            if name.encode() == stored:
                continue
            unique, count = name, 0
            while not unique or unique.casefold() in taken:
                count += 1
                suffix = f"_{count}"
                stem = name.encode()[: _DBF_NAME_BYTES - len(suffix)]
                unique = stem.decode(errors="ignore") + suffix
            taken.add(unique.casefold())
            header[at : at + 11] = unique.encode().ljust(11, b"\0")
        handle.seek(0)
        handle.write(header)


def _zip_export_files(temp_dir: str, zip_path: str) -> None:
    """DEFLATE every ``export.*`` sidecar in *temp_dir* into *zip_path*.

    Byte-deterministic for unchanged data: sorted member order (not the
    filesystem's), a fixed ``date_time`` instead of mtime, and stated
    mode/compression level. Blocking; call via ``run_in_thread_draining``.
    """
    members = sorted(f for f in os.listdir(temp_dir) if f.startswith("export."))
    for fname in members:
        if fname.endswith(".dbf"):
            _normalize_dbf_date(os.path.join(temp_dir, fname))
            _repair_dbf_field_names(os.path.join(temp_dir, fname))

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname in members:
            member = os.path.join(temp_dir, fname)
            info = zipfile.ZipInfo(fname, date_time=_ZIP_FIXED_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = _ZIP_FIXED_EXTERNAL_ATTR
            # ZipFile.open() decides ZIP64 from `file_size` alone (normally
            # filled by ZipFile.write() from stat); without it a >2 GiB member
            # raises instead of writing.
            info.file_size = os.path.getsize(member)
            with open(member, "rb") as src, zf.open(info, "w") as dest:
                # Streamed rather than read whole, for the same size reason.
                shutil.copyfileobj(src, dest)


def normalize_kmz_archive(path: str) -> None:
    """Rewrite a KMZ so its zip directory carries no conversion-time stamps.

    LIBKML records each member's mtime; sorted order, a fixed date and mode
    make unchanged data hash the same. Blocking; call via
    ``run_in_thread_draining``.
    """
    rewritten = path + ".normalized"
    try:
        with (
            zipfile.ZipFile(path) as src,
            zipfile.ZipFile(rewritten, "w", zipfile.ZIP_DEFLATED) as dst,
        ):
            for name in sorted(src.namelist()):
                info = zipfile.ZipInfo(name, date_time=_ZIP_FIXED_DATE_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = _ZIP_FIXED_EXTERNAL_ATTR
                info.file_size = src.getinfo(name).file_size
                with src.open(name) as member, dst.open(info, "w") as out:
                    shutil.copyfileobj(member, out)
        os.replace(rewritten, path)
    except BaseException:
        if os.path.exists(rewritten):
            os.unlink(rewritten)
        raise


# The timestamp ogr2ogr stamps into every GeoPackage is rewritten to this. Any
# constant works; the epoch reads as "deliberately not a time".
_GPKG_FIXED_LAST_CHANGE = "1970-01-01T00:00:00.000Z"

# Tables the GeoPackage spec gives a timestamp column. `gpkg_contents` is always
# present; the metadata one only when the driver wrote metadata, so both are
# attempted and a missing table is not an error.
_GPKG_TIMESTAMP_COLUMNS = (
    ("gpkg_contents", "last_change"),
    ("gpkg_metadata_reference", "timestamp"),
)

# SQLite header fields the row-level UPDATEs can't reach: offset 24-27 (change
# counter, bumped per write txn) and offset 92-95 ("version-valid-for")
# diverge between otherwise-identical builds because ogr2ogr's write path
# commits a different transaction count under load. A fixed value would defeat
# what SQLite uses the pair for (detecting another connection's write), so it
# is derived from the normalized content instead.
_GPKG_HEADER_CHANGE_COUNTER_OFFSET = 24
_GPKG_HEADER_VERSION_VALID_FOR_OFFSET = 92
# Never write a change counter of 0: a brand-new SQLite file starts at 1, so 0
# doesn't read as a real counter value even though the format allows it.
_GPKG_HEADER_COUNTER_FALLBACK_WHEN_ZERO = 1
# Read/hash size for _stamp_gpkg_header_counters. `export_dataset` supports
# multi-GB GeoPackages under a 2 GiB container memory cap, so loading the whole
# file into a bytearray (then hashlib copying it again) could OOM. Both header
# offsets sit inside byte 0..99, so only the first chunk needs the zeroing.
_GPKG_HASH_CHUNK_SIZE = 1024 * 1024


def _stamp_gpkg_header_counters(path: str) -> None:
    """Derive the SQLite change-counter pair from the file's own content.

    A fixed value would defeat detection of a different connection's write;
    the digest of the file with both counter fields zeroed keeps unchanged
    data on one counter and changed data on another. Streamed in chunks, with
    the same digest as hashing whole.

    Must run after the sqlite3 connection that did the row-level normalize
    is closed, or writing through it would re-bump the counter it just set.
    """
    import hashlib
    import struct

    zero = b"\x00\x00\x00\x00"
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        first_chunk = True
        while chunk := handle.read(_GPKG_HASH_CHUNK_SIZE):
            if first_chunk:
                chunk = bytearray(chunk)
                chunk[
                    _GPKG_HEADER_CHANGE_COUNTER_OFFSET : _GPKG_HEADER_CHANGE_COUNTER_OFFSET
                    + 4
                ] = zero
                chunk[
                    _GPKG_HEADER_VERSION_VALID_FOR_OFFSET : _GPKG_HEADER_VERSION_VALID_FOR_OFFSET
                    + 4
                ] = zero
                first_chunk = False
            hasher.update(chunk)
    digest = hasher.digest()
    counter = (
        struct.unpack(">I", digest[:4])[0] or _GPKG_HEADER_COUNTER_FALLBACK_WHEN_ZERO
    )
    stamped = struct.pack(">I", counter)

    with open(path, "r+b") as handle:
        handle.seek(_GPKG_HEADER_CHANGE_COUNTER_OFFSET)
        handle.write(stamped)
        handle.seek(_GPKG_HEADER_VERSION_VALID_FOR_OFFSET)
        handle.write(stamped)


def normalize_gpkg_timestamps(path: str) -> None:
    """Make a GeoPackage byte-deterministic for unchanged data.

    ogr2ogr stamps ``gpkg_contents.last_change`` with the conversion moment,
    so identical data produces different bytes, and the artifact cache keys on
    that digest: every rebuild would look like a different representation,
    `contested` would never clear and ranges would never work.

    This fixes the digest, not the rule (distinct bytes should refuse ranges).
    Uses stdlib sqlite3, not GDAL: the columns are spec-defined, and the driver
    would mean a second full open and rewrite.

    Also derives the SQLite header's change-counter pair from the normalized
    content (see `_stamp_gpkg_header_counters`), since that counter is bumped
    by transaction count, not content.
    """
    import sqlite3

    conn = sqlite3.connect(path)
    normalized = False
    try:
        for table, column in _GPKG_TIMESTAMP_COLUMNS:
            try:
                conn.execute(
                    f"UPDATE {table} SET {column} = ?",  # noqa: S608 - spec-fixed names
                    (_GPKG_FIXED_LAST_CHANGE,),
                )
            except sqlite3.OperationalError:
                # The table is optional in the spec; its absence is not an error.
                continue
        conn.commit()
        normalized = True
    except sqlite3.DatabaseError:
        # Not a SQLite file at all ("file is not a database"). This step is
        # for cache determinism, not validation: an unopenable GeoPackage is
        # served exactly as ogr2ogr wrote it, and the cache degrades to whole
        # responses on a contested selection rather than a wrong one.
        logger.warning("gpkg_timestamp_normalize_skipped", path=path, exc_info=True)
    finally:
        # Closed explicitly: sqlite3's context manager commits but doesn't
        # close, and an open handle can leave the rollback journal beside the
        # file the caller is about to hash.
        conn.close()

    if normalized:
        # The DatabaseError branch leaves an invalid file untouched.
        _stamp_gpkg_header_counters(path)


def file_response_content_disposition(filename: str) -> str:
    """Restate starlette ``FileResponse``'s Content-Disposition rule.

    HEAD has no file to hand ``FileResponse``, so the rule (quoted
    ``filename=``, or RFC 5987 ``filename*=`` when percent-encoding changes
    it) is restated here rather than using ``safe_content_disposition()``,
    which always appends ``filename*`` and would disagree with GET.
    """
    quoted = quote(filename)
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


def validate_where_clause(where: str, column_info: list[dict] | None) -> str:
    """Validate a WHERE condition and return the text to run in its place.

    Args:
        where: SQL WHERE expression string.
        column_info: List of column dicts, each with a "name" key.

    Returns:
        ``canonical_where(where, columns)``: the server's render of the
        validated condition. Callers run this, never ``where`` itself.

    Raises:
        ValueError: If column_info is missing or an unknown column is referenced.
    """
    if not column_info:
        raise ValueError("Cannot filter: no column info available")

    # Refused anywhere in the text, inside a quoted value or name too, with
    # a clearer error than the parser's.
    if ";" in where:
        raise ValueError("WHERE clause must not contain statement terminator ';'")
    if "--" in where:
        raise ValueError("WHERE clause must not contain SQL line comment '--'")
    if "/*" in where or "*/" in where:
        raise ValueError("WHERE clause must not contain SQL block comment '/* */'")

    # Every name must resolve to one of this dataset's columns; the render
    # names each by its real column name.
    return canonical_where(where, [str(col["name"]) for col in column_info])


async def reject_ill_typed_filter(
    db: AsyncSession, *, table_name: str, schema: str, where: str, safe_where: str
) -> None:
    """Plan the canonical filter without running it; refuse one PostgreSQL types out.

    Args:
        where: the caller's filter text, named in the error.
        safe_where: ``validate_where_clause``'s render, the only text sent.

    Raises:
        ValueError: PostgreSQL refuses the filter on type grounds (SQLSTATE
            class 42 or 22, except a missing table, privilege, column or object).
            Other database errors propagate unchanged.
    """
    await read_filter_strings_as_rendered(db)
    sql = f"EXPLAIN SELECT 1 FROM {_qtable(table_name, schema=schema)} t WHERE ({sql_for_text(safe_where)})"
    try:
        await db.execute(text(sql), execution_options=UNCACHED)
    except DBAPIError as e:
        state = getattr(e.orig, "sqlstate", None) or getattr(
            e.orig.__cause__, "sqlstate", None
        )
        # A missing table, privilege, column or foreign server user mapping is
        # the server's fault, not the filter's.
        if (
            state
            and state[:2] in ("42", "22")
            and state not in ("42P01", "42501", "42703", "42704")
        ):
            raise ValueError(
                f"Filter '{where}' does not fit the column types of this dataset"
            ) from e
        raise


async def read_filter_strings_as_rendered(db: AsyncSession) -> None:
    """Read string literals without backslash escapes for this transaction.

    A validated filter writes a backslash in a string as itself, which is how
    ogr2ogr's connection reads it. A role or database that defaults
    ``standard_conforming_strings`` to off would read it as an escape, and so
    run a different condition from the one validated.
    """
    await db.execute(text("SET LOCAL standard_conforming_strings = on"))


_DOWNLOAD_STEM_MAX_BYTES = 150


def export_descriptor(dataset_name: str, format_key: str) -> tuple[str, str]:
    """The download's ``(filename, media_type)``, derived without exporting.

    HEAD and GET both read this so they can't advertise different
    Content-Type/Disposition.

    Raises:
        ValueError: If format_key is not a supported export format.
    """
    safe_name = re.sub(r"[^\w\-.]", "_", dataset_name)
    # A long title would otherwise grow the percent-encoded Content-Disposition
    # past the proxy's response-header buffer. Cut on a character boundary.
    safe_name = safe_name.encode()[:_DOWNLOAD_STEM_MAX_BYTES].decode(errors="ignore")

    if format_key == "parquet":
        return f"{safe_name}.parquet", PARQUET_MEDIA_TYPE

    if format_key not in FORMAT_MAP:
        raise ValueError(f"Unsupported export format: {format_key}")

    fmt = FORMAT_MAP[format_key]
    # Shapefile is multi-file: ogr2ogr writes the export.* sidecars and the
    # caller ships the zip, so the download's extension is .zip while
    # fmt["ext"] stays the driver's .shp.
    ext = ".zip" if format_key == "shp" else fmt["ext"]
    return f"{safe_name}{ext}", fmt["media"]


async def export_dataset(
    table_name: str,
    dataset_name: str,
    format_key: str,
    *,
    schema: str,
    target_srs: str | None = None,
    bbox: list[float] | None = None,
    where: str | None = None,
    column_info: list[dict] | None = None,
    pmtiles_maxzoom: int | None = None,
    deadline: float | None = None,
    xy: bool = False,
    kml_repair: KmlRepair | None = None,
    as_reader: bool = False,
) -> tuple[str, str, str]:
    """Export a dataset table to a file.

    Args:
        table_name: PostGIS table name (without schema prefix).
        dataset_name: Human-readable dataset name for the output filename.
        format_key: One of the FORMAT_MAP keys (gpkg, geojson, shp, csv).
        schema: PostgreSQL schema containing ``table_name``.
        target_srs: Optional target CRS (e.g. "EPSG:3857").
        bbox: [minx, miny, maxx, maxy] in WGS84.
        where: Optional SQL WHERE expression.
        column_info: The columns ``where`` is checked against and a CSV export
            takes its numeric columns from. They must be the table's live
            columns for either, and are required with ``where``.
        deadline: ``time.monotonic()`` stamp by which the whole request must
            be answered; passed to the ogr2ogr subprocess, which reads what
            is left of it at spawn time.
        xy: CSV only; add WGS 84 ``longitude`` and ``latitude`` columns.
        kml_repair: KML and KMZ only; given when a selected row's geometry
            needs repair before LIBKML will write it.
        as_reader: read the table as ``geolens_reader``, as ``export_reader``
            answered for this request.

    Returns:
        Tuple of (file_path, download_filename, media_type).

    Raises:
        ValueError: If format_key is invalid or where clause references unknown columns.
        ExportError: If ogr2ogr fails.
    """
    if format_key not in FORMAT_MAP:
        raise ValueError(f"Unsupported export format: {format_key}")

    if where is not None:
        where = validate_where_clause(where, column_info)

    fmt = FORMAT_MAP[format_key]
    driver = fmt["driver"]
    ext = fmt["ext"]
    target_srs = "EPSG:4326" if format_key in KML_FORMATS else target_srs
    if format_key == "geojson" and target_srs is None:
        # RFC 7946 GeoJSON is WGS 84 longitude/latitude; GDAL would otherwise
        # write the table's own CRS. An explicit target still wins.
        target_srs = "EPSG:4326"
    filename, media_type = export_descriptor(dataset_name, format_key)

    exports_root = ensure_staging_ready(
        os.path.join(settings.upload_staging_dir, "exports")
    )

    export_id = uuid.uuid4().hex
    temp_dir_path = exports_root / export_id
    temp_dir_path.mkdir(parents=False, exist_ok=False)
    temp_dir = str(temp_dir_path)

    # Own the temp directory until a path is handed back to the caller; a
    # failure or cancelled request would otherwise leave it behind.
    try:
        if format_key == "shp":
            # ogr2ogr outputs multiple files, which are then zipped.
            ogr_output = os.path.join(temp_dir, f"export{ext}")
            await run_ogr2ogr_export(
                table_name,
                ogr_output,
                driver,
                schema=schema,
                target_srs=target_srs,
                bbox=bbox,
                where=where,
                filter_columns=column_info,
                format_key=format_key,
                pmtiles_maxzoom=pmtiles_maxzoom,
                deadline=deadline,
                as_reader=as_reader,
            )

            # DEFLATE of a multi-GB shapefile is CPU-bound, so it runs off the
            # event loop, drained on cancellation so the `except BaseException`
            # rmtree below can't delete temp_dir while the zip thread still
            # writes into it.
            zip_path = os.path.join(temp_dir, "archive.zip")
            await run_in_thread_draining(_zip_export_files, temp_dir, zip_path)

            return zip_path, filename, media_type

        # Single-file formats
        # The title can exceed the filesystem name limit, so it only names the
        # download, never the file on disk.
        output_path = os.path.join(temp_dir, f"export{ext}")
        await run_ogr2ogr_export(
            table_name,
            output_path,
            driver,
            schema=schema,
            target_srs=target_srs,
            bbox=bbox,
            where=where,
            filter_columns=column_info,
            format_key=format_key,
            # Pmtiles is single-file, so this call carries the extent-budgeted
            # cap; the shp branch above is never pmtiles.
            pmtiles_maxzoom=pmtiles_maxzoom,
            deadline=deadline,
            # CSV formula hardening exempts a leading sign only in columns the
            # database calls numeric, so it needs types, not values. Empty for
            # other formats or missing column_info.
            numeric_columns=numeric_column_names(column_info),
            layer_name=dataset_name,
            xy=xy,
            tileset_name=os.path.splitext(filename)[0],
            kml_repair=kml_repair,
            as_reader=as_reader,
        )
        if format_key == "gpkg":
            # Off the event loop: a SQLite write over a file that can be
            # gigabytes.
            await run_in_thread_draining(normalize_gpkg_timestamps, output_path)

        if format_key == "kmz":
            await run_in_thread_draining(normalize_kmz_archive, output_path)

        return output_path, filename, media_type
    except BaseException:
        # BaseException: a client disconnect cancels this task, and
        # asyncio.CancelledError inherits from BaseException.
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
