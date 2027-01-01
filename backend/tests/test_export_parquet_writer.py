"""DB-free unit tests for the GeoParquet writer core.

These exercise build_geoparquet_table() directly (no Postgres, no HTTP), so the
risky bits — geo metadata, WKB round-trip, mixed-type fallback — are verified
without infrastructure. The DB-backed endpoint path is covered by
test_export_parquet.py.
"""

import io
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from shapely import wkb as shapely_wkb
from shapely.geometry import Point

from app.processing.export import parquet_rows
from app.processing.export.parquet import (
    _attr_names,
    _geometry_column_name,
    _GeoParquetWriter,
    build_geoparquet_table,
)


def _roundtrip(table):
    buf = io.BytesIO()
    pq.write_table(table, buf)
    buf.seek(0)
    return pq.read_table(buf)


def test_attr_names_strips_internal_geometry_columns():
    column_info = [
        {"name": "gid", "type": "integer"},
        {"name": "geom", "type": "geometry"},
        {"name": "geom_4326", "type": "geometry"},
        {"name": "pop", "type": "integer"},
        {"name": "name", "type": "text"},
    ]
    assert _attr_names(column_info) == ["pop", "name"]


def test_attr_names_keeps_user_geometry_column():
    # A user attribute literally named "geometry" (e.g. a WKT import's original
    # column) must NOT be dropped as if it were internal.
    column_info = [
        {"name": "gid", "type": "integer"},
        {"name": "geom_4326", "type": "geometry"},
        {"name": "geometry", "type": "text"},
        {"name": "pop", "type": "integer"},
    ]
    assert _attr_names(column_info) == ["geometry", "pop"]


def test_user_geometry_column_preserved_without_collision():
    # WKB output column is renamed off "geometry"; the user's "geometry" values
    # survive, and geo metadata points primary_column at the renamed column.
    geom = [Point(0, 0).wkb, Point(1, 1).wkb]
    cols = {"geometry": ["POINT(0 0)", "POINT(1 1)"], "pop": [1, 2]}
    attr_names = ["geometry", "pop"]
    geom_col = _geometry_column_name(attr_names)
    assert geom_col == "geom_wkb"

    table = _roundtrip(build_geoparquet_table(geom, cols, attr_names, geom_col))
    assert table.column("geometry").to_pylist() == ["POINT(0 0)", "POINT(1 1)"]
    geo = json.loads(table.schema.metadata[b"geo"])
    assert geo["primary_column"] == "geom_wkb"
    assert shapely_wkb.loads(table.column("geom_wkb").to_pylist()[0]).x == 0.0


def test_build_table_has_geoparquet_metadata_and_decodes():
    geom = [Point(0, 0).wkb, Point(1, 1).wkb]
    cols = {"pop": [10, 20], "name": ["a", "b"]}
    table = _roundtrip(build_geoparquet_table(geom, cols, ["pop", "name"]))

    assert table.num_rows == 2
    assert table.column_names == ["pop", "name", "geometry"]

    geo = json.loads(table.schema.metadata[b"geo"])
    assert geo["version"] == "1.1.0"
    assert geo["primary_column"] == "geometry"
    assert geo["columns"]["geometry"]["encoding"] == "WKB"

    pt = shapely_wkb.loads(table.column("geometry").to_pylist()[0])
    assert (pt.x, pt.y) == (0.0, 0.0)


def test_build_table_null_geometry_allowed():
    table = _roundtrip(build_geoparquet_table([None], {"pop": [1]}, ["pop"]))
    assert table.column("geometry").to_pylist() == [None]


def test_build_table_mixed_type_column_falls_back_to_string():
    # A column pyarrow cannot unify (int + dict) must not crash the export; it
    # degrades to string so the file still writes.
    geom = [Point(0, 0).wkb, Point(1, 1).wkb]
    cols = {"weird": [1, {"nested": True}]}
    table = _roundtrip(build_geoparquet_table(geom, cols, ["weird"]))
    vals = table.column("weird").to_pylist()
    assert vals[0] == "1"
    assert "nested" in vals[1]


def _data_page_types(path) -> set[int]:
    """The Parquet ``PageType`` of each column chunk's first data page.

    A page header is a Thrift compact struct whose first field is the type, an
    i32: one field byte (0x15), then the value zigzag-encoded.
    """
    data = path.read_bytes()
    meta = pq.ParquetFile(path).metadata
    types = set()
    for g in range(meta.num_row_groups):
        for c in range(meta.num_columns):
            offset = meta.row_group(g).column(c).data_page_offset
            assert data[offset] == 0x15
            types.add(data[offset + 1] >> 1)
    return types


_DATA_PAGE_V1 = 0


@pytest.mark.parametrize(
    "batches",
    [[[1, 2]], [[1, 2], [1.5, 2.5]]],
    ids=["one segment", "merged segments"],
)
def test_a_geoparquet_export_has_v1_data_pages(tmp_path, batches):
    path = tmp_path / "out.parquet"
    writer = _GeoParquetWriter(str(path), ["n"], "geometry")
    for values in batches:
        writer.write([Point(0, 0).wkb, Point(1, 1).wkb], {"n": values})
    assert len(writer._segments) == len(batches)
    writer.close()

    assert _data_page_types(path) == {_DATA_PAGE_V1}


@pytest.mark.anyio
async def test_a_workspace_table_has_v1_data_pages(tmp_path, monkeypatch):
    async def batches(*_args):
        yield [None, None], {"n": [1, 2]}

    monkeypatch.setattr(parquet_rows, "_stream_batches", batches)
    path = tmp_path / "rows.parquet"
    schema = pa.schema([pa.field("n", pa.int64())])
    await parquet_rows.write_rows(None, "", schema, path, geometry=None)

    assert _data_page_types(path) == {_DATA_PAGE_V1}
