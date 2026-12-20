"""Feature rows into one Parquet file whose types the caller fixes.

The public GeoParquet export widens a column, or turns it into text, when a
value doesn't fit; a copy of a table must keep every value or fail. This
writer takes the schema as given and raises instead.
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.async_io import (
    run_in_thread_draining,
    run_in_thread_draining_capture_cancel,
)
from app.processing.export.parquet import _COMPRESSION, _stream_batches


class ValueChanged(Exception):
    """A value the declared type would alter; ``column`` names its column."""

    def __init__(self, column: str):
        super().__init__("a value doesn't fit its column's declared type")
        self.column = column


def _array(values: list, declared: pa.DataType, column: str) -> pa.Array:
    # Inferred first and cast after: pa.array(type=) would truncate 1.75 into
    # an integer column, where a safe cast raises.
    try:
        array = pa.array(values)
        if array.type.equals(declared):
            return array
        if pa.types.is_null(array.type):
            return pa.nulls(len(values), type=declared)
        # A safe cast would parse text into a number or a date.
        if pa.types.is_string(array.type) != pa.types.is_string(declared):
            raise ValueChanged(column)
        return array.cast(declared, safe=True)
    except (
        pa.ArrowInvalid,
        pa.ArrowTypeError,
        pa.ArrowNotImplementedError,
        OverflowError,
    ):
        raise ValueChanged(column) from None


def _encode(
    schema: pa.Schema,
    geometry: str | None,
    geom: list[bytes | None],
    columns: dict[str, list],
) -> pa.Table:
    arrays = [
        _array(columns[field.name], field.type, field.name)
        for field in schema
        if field.name != geometry
    ]
    if geometry is not None:
        arrays.append(pa.array(geom, type=schema.field(geometry).type))
    return pa.Table.from_arrays(arrays, schema=schema)


async def write_rows(
    db: AsyncSession,
    sql: str,
    schema: pa.Schema,
    path: Path | BinaryIO,
    *,
    geometry: str | None,
) -> int:
    """Stream ``sql`` into one Parquet file with exactly ``schema`` and return its row count.

    The query's columns are the schema's, in order, then the WKB, also for a
    table without geometry. A value the declared type would alter raises
    ``ValueChanged``; nothing is widened, inferred or turned into text.

    ``geometry`` names the schema's field that the WKB fills, which is its
    last; with None the WKB column is read and dropped. ``schema``'s metadata
    is written as the file's.
    """
    attributes = [field.name for field in schema if field.name != geometry]
    if geometry is not None and schema.names[-1] != geometry:
        raise ValueError("the geometry field comes last in the schema")
    writer, cancelled = await run_in_thread_draining_capture_cancel(
        lambda: pq.ParquetWriter(path, schema, compression=_COMPRESSION)
    )
    rows = 0
    try:
        if cancelled is not None:
            raise cancelled
        async for geom, columns in _stream_batches(
            db, sql, {}, attributes, len(attributes)
        ):
            table = await run_in_thread_draining(
                _encode, schema, geometry, geom, columns
            )
            del geom, columns
            await run_in_thread_draining(writer.write_table, table)
            rows += table.num_rows
            del table
    finally:
        await run_in_thread_draining(writer.close)
    return rows
