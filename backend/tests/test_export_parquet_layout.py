"""The GeoParquet export's file layout, which readers fetching byte ranges
(DuckDB, GDAL over HTTP) rely on: spatial row order, a declared ``bbox``
covering with row-group statistics, bounded row groups and zstd pages.

Requires the Docker database (docker compose up db) with migrations applied.
"""

import itertools
import json
import math
import shutil
import uuid
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from shapely import wkb as shapely_wkb
from sqlalchemy import text

from app.processing.export import parquet as parquet_module
from app.processing.export.parquet import (
    _GeoParquetWriter,
    export_parquet,
    plan_parquet_export,
)

# Two clusters far apart, inserted alternately so gid order (and heap order)
# interleaves them: points near (0, 0), and small squares near (50, 50).
_WEST = [f"POINT({i * 0.01} {i * 0.02})" for i in range(6)]
_EAST = [
    f"POLYGON(({50 + i * 0.01} 50, {50.5 + i * 0.01} 50, "
    f"{50.5 + i * 0.01} {50.25 + i * 0.01}, {50 + i * 0.01} 50))"
    for i in range(6)
]


@pytest.fixture
def staging(monkeypatch, tmp_path):
    monkeypatch.setattr(parquet_module.settings, "upload_staging_dir", str(tmp_path))


@pytest.fixture
async def make_table(test_db_session):
    created: list[str] = []

    async def _make(rows: list[tuple[str, str | None]], *, extra: str = "") -> str:
        """A table of (cluster, wkt) rows; ``extra`` adds a column definition."""
        table_name = f"exp_pql_{uuid.uuid4().hex[:12]}"
        created.append(table_name)
        await test_db_session.execute(
            text(
                f"CREATE TABLE data.{table_name} (gid serial PRIMARY KEY, "
                f"cluster text, {extra + ', ' if extra else ''}"
                "geom geometry(Geometry, 4326), geom_4326 geometry(Geometry, 4326))"
            )
        )
        for cluster, wkt in rows:
            await test_db_session.execute(
                text(
                    f"INSERT INTO data.{table_name} (cluster, geom, geom_4326) "
                    "VALUES (:cluster, ST_GeomFromText(:wkt, 4326), "
                    "ST_GeomFromText(:wkt, 4326))"
                ).bindparams(cluster=cluster, wkt=wkt)
            )
        await test_db_session.commit()
        return table_name

    yield _make
    # The export's stream and table lock live in the session's transaction.
    await test_db_session.rollback()
    for table_name in created:
        await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table_name}"))
    await test_db_session.commit()


def _interleaved() -> list[tuple[str, str | None]]:
    # The NULL geometry comes first in gid order, so the export has to move it.
    rows: list[tuple[str, str | None]] = [("none", None)]
    for west, east in zip(_WEST, _EAST):
        rows += [("west", west), ("east", east)]
    return rows


async def _export(session, table_name, *, where=None, ordered=False):
    plan = await plan_parquet_export(session, table_name, schema="data", where=where)
    path, _name, _media = await export_parquet(
        session, table_name, "Layout", schema="data", plan=plan, ordered=ordered
    )
    return path


@pytest.fixture
def cleanup():
    paths: list[str] = []
    yield paths.append
    for path in paths:
        shutil.rmtree(Path(path).parent, ignore_errors=True)


class TestSpatialOrder:
    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("where", "ordered"),
        [(None, True), (None, False), ("cluster <> 'nobody'", False)],
        ids=["keyed", "unkeyed", "filtered"],
    )
    async def test_nearby_features_come_out_together(
        self, test_db_session, make_table, staging, cleanup, where, ordered
    ):
        """Each cluster is one run of rows, and the row with no geometry is
        last, although gid order alternates the clusters."""
        table_name = await make_table(_interleaved())
        path = await _export(test_db_session, table_name, where=where, ordered=ordered)
        cleanup(path)

        clusters = pq.read_table(path).column("cluster").to_pylist()
        runs = [key for key, _ in itertools.groupby(clusters)]
        assert sorted(runs[:2]) == ["east", "west"]
        assert runs[2:] == ["none"]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("limit_offset", "max_bytes", "spatial"),
        [(0, 2**30, True), (-1, 2**30, False), (0, 1, False)],
        ids=["at-the-limit", "one-row-over", "too-many-bytes"],
    )
    async def test_spatial_order_stops_above_the_limits(
        self,
        test_db_session,
        make_table,
        staging,
        cleanup,
        monkeypatch,
        limit_offset,
        max_bytes,
        spatial,
    ):
        """A selection within both limits is sorted spatially; one over either
        keeps gid order, which alternates the clusters."""
        rows = _interleaved()
        monkeypatch.setattr(
            parquet_module, "_SPATIAL_ORDER_MAX_ROWS", len(rows) + limit_offset
        )
        monkeypatch.setattr(parquet_module, "_SPATIAL_ORDER_MAX_BYTES", max_bytes)
        table_name = await make_table(rows)
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)

        clusters = pq.read_table(path).column("cluster").to_pylist()
        if spatial:
            assert len([key for key, _ in itertools.groupby(clusters)]) == 3
        else:
            assert clusters == [cluster for cluster, _ in rows]

    @pytest.mark.anyio
    async def test_equal_geometries_keep_gid_order(
        self, test_db_session, make_table, staging, cleanup
    ):
        """An ordered export breaks ties by gid, so an UPDATE that moves rows
        in the heap can't change the bytes."""
        table_name = await make_table([(str(i), _WEST[0]) for i in range(8)])
        await test_db_session.execute(
            text(f"UPDATE data.{table_name} SET cluster = cluster WHERE gid <= 4")
        )
        await test_db_session.commit()
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)

        assert pq.read_table(path).column("cluster").to_pylist() == [
            str(i) for i in range(8)
        ]

    @pytest.mark.anyio
    async def test_a_z_row_sorts_by_the_geometry_written(
        self, test_db_session, make_table, staging, cleanup
    ):
        """A Z row whose geom_4326 is stale sorts by the geometry the file
        holds, not by geom_4326."""
        table_name = await make_table(_interleaved())
        await test_db_session.execute(
            text(f"ALTER TABLE data.{table_name} ALTER COLUMN geom TYPE geometry")
        )
        await test_db_session.execute(
            text(
                f"INSERT INTO data.{table_name} (cluster, geom, geom_4326) VALUES "
                "('z', ST_GeomFromText('POINT Z(50.1 50.1 3)', 4326), "
                "ST_GeomFromText('POINT(-170 -80)', 4326))"
            )
        )
        await test_db_session.commit()
        written = (
            (
                await test_db_session.execute(
                    text(
                        f"SELECT cluster FROM data.{table_name} ORDER BY CASE "
                        "WHEN ST_Zmflag(geom) > 0 THEN ST_Transform(geom, 4326) "
                        "ELSE geom_4326 END NULLS LAST, gid"
                    )
                )
            )
            .scalars()
            .all()
        )
        stale = (
            (
                await test_db_session.execute(
                    text(
                        f"SELECT cluster FROM data.{table_name} "
                        "ORDER BY geom_4326 NULLS LAST, gid"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert written != stale
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)

        assert pq.read_table(path).column("cluster").to_pylist() == written


class TestSpatialOrderBudget:
    @pytest.mark.anyio
    async def test_a_view_is_not_sorted(self, test_db_session, make_table):
        """PostgreSQL can't size a view's rows, so its export keeps the
        dataset's order."""
        table_name = await make_table(_interleaved())
        view = f"{table_name}_v"
        await test_db_session.execute(
            text(f"CREATE VIEW data.{view} AS SELECT * FROM data.{table_name}")
        )
        await test_db_session.commit()
        try:
            table_plan = await plan_parquet_export(
                test_db_session, table_name, schema="data"
            )
            view_plan = await plan_parquet_export(test_db_session, view, schema="data")
        finally:
            await test_db_session.rollback()
            await test_db_session.execute(text(f"DROP VIEW data.{view}"))
            await test_db_session.commit()
        assert table_plan.spatial_order
        assert not view_plan.spatial_order

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("max_bytes", "spatial"), [(2**30, True), (8192, False)], ids=["fits", "over"]
    )
    async def test_a_partitioned_table_is_sized_by_its_partitions(
        self, test_db_session, monkeypatch, max_bytes, spatial
    ):
        monkeypatch.setattr(parquet_module, "_SPATIAL_ORDER_MAX_BYTES", max_bytes)
        name = f"exp_pqp_{uuid.uuid4().hex[:12]}"
        await test_db_session.execute(
            text(
                f"CREATE TABLE data.{name} (gid int, part int, "
                "geom_4326 geometry(Geometry, 4326)) PARTITION BY LIST (part)"
            )
        )
        for part in (1, 2):
            await test_db_session.execute(
                text(
                    f"CREATE TABLE data.{name}_{part} PARTITION OF data.{name} "
                    f"FOR VALUES IN ({part})"
                )
            )
        await test_db_session.execute(
            text(
                f"INSERT INTO data.{name} SELECT i, i % 2 + 1, "
                "ST_Buffer(ST_MakePoint(i, 0), 1, 4)::geometry(Geometry, 4326) "
                "FROM generate_series(1, 400) i"
            )
        )
        await test_db_session.commit()
        try:
            plan = await plan_parquet_export(test_db_session, name, schema="data")
        finally:
            await test_db_session.rollback()
            await test_db_session.execute(text(f"DROP TABLE data.{name}"))
            await test_db_session.commit()
        assert plan.spatial_order is spatial

    @pytest.mark.anyio
    @pytest.mark.parametrize("partitioned", [False, True], ids=["plain", "partitioned"])
    async def test_the_size_query_walks_the_partition_tree_once(
        self, test_db_session, partitioned
    ):
        """The estimate sums each leaf once, listing the tree once rather
        than once per catalog row."""
        name = f"exp_pqs_{uuid.uuid4().hex[:12]}"
        leaves = [f"{name}_1", f"{name}_2"] if partitioned else [name]
        await test_db_session.execute(
            text(
                f"CREATE TABLE data.{name} (gid int, part int, "
                "geom_4326 geometry(Geometry, 4326))"
                + (" PARTITION BY LIST (part)" if partitioned else "")
            )
        )
        if partitioned:
            for part, leaf in enumerate(leaves, start=1):
                await test_db_session.execute(
                    text(
                        f"CREATE TABLE data.{leaf} PARTITION OF data.{name} "
                        f"FOR VALUES IN ({part})"
                    )
                )
        await test_db_session.execute(
            text(
                f"INSERT INTO data.{name} SELECT i, i % 2 + 1, "
                "ST_MakePoint(i, 0)::geometry(Geometry, 4326) "
                "FROM generate_series(1, 400) i"
            )
        )
        await test_db_session.commit()

        statements = []

        class _Recording:
            async def execute(self, statement):
                statements.append(statement)
                return await test_db_session.execute(statement)

        try:
            estimate = await parquet_module._estimated_bytes(
                _Recording(), name, "data", 400
            )
            (sizing,) = statements
            params = {k: v.value for k, v in sizing._bindparams.items()}
            explained = (
                await test_db_session.execute(
                    text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sizing.text}").bindparams(
                        **params
                    )
                )
            ).scalar_one()
            expected = (
                await test_db_session.execute(
                    text(
                        "SELECT sum(pg_table_size(oid))::float8 FROM pg_class "
                        "WHERE relnamespace = 'data'::regnamespace "
                        "AND relname = ANY(:leaves)"
                    ).bindparams(leaves=leaves)
                )
            ).scalar_one()
        finally:
            await test_db_session.rollback()
            await test_db_session.execute(text(f"DROP TABLE data.{name}"))
            await test_db_session.commit()

        def _tree_loops(node: dict) -> int:
            own = (
                node["Actual Loops"]
                if node.get("Function Name") == "pg_partition_tree"
                else 0
            )
            return own + sum(_tree_loops(child) for child in node.get("Plans", []))

        plan_json = explained if isinstance(explained, list) else json.loads(explained)
        assert _tree_loops(plan_json[0]["Plan"]) == 1
        assert estimate == expected

    @pytest.mark.anyio
    async def test_an_empty_table_exports(
        self, test_db_session, make_table, staging, cleanup
    ):
        table_name = await make_table([])
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)
        assert pq.read_table(path).num_rows == 0

    @pytest.mark.anyio
    async def test_the_sorted_read_outlasts_the_statement_timeout(
        self, test_db_session, make_table, staging, cleanup
    ):
        """The sort holds the first fetch for the whole read, so the request's
        statement timeout gives way to the export's budget, then comes back."""
        table_name = await make_table(_interleaved() * 10)
        plan = await plan_parquet_export(test_db_session, table_name, schema="data")
        assert plan.spatial_order
        slow = plan._replace(where_sql="pg_sleep(0.01) IS NOT NULL")
        await test_db_session.execute(text("SET LOCAL statement_timeout = 500"))
        path, _name, _media = await export_parquet(
            test_db_session, table_name, "Layout", schema="data", plan=slow
        )
        cleanup(path)
        assert pq.read_table(path).num_rows == len(_interleaved()) * 10
        assert (
            await test_db_session.execute(text("SHOW statement_timeout"))
        ).scalar_one() == "500ms"


class TestBboxCovering:
    @pytest.mark.anyio
    async def test_covering_is_declared_and_matches_each_geometry(
        self, test_db_session, make_table, staging, cleanup
    ):
        table_name = await make_table(_interleaved())
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)

        table = pq.read_table(path)
        geo = json.loads(table.schema.metadata[b"geo"])
        assert geo["columns"]["geometry"]["covering"] == {
            "bbox": {
                "xmin": ["bbox", "xmin"],
                "ymin": ["bbox", "ymin"],
                "xmax": ["bbox", "xmax"],
                "ymax": ["bbox", "ymax"],
            }
        }
        for wkb, box in zip(
            table.column("geometry").to_pylist(), table.column("bbox").to_pylist()
        ):
            if wkb is None:
                assert box is None
                continue
            xmin, ymin, xmax, ymax = shapely_wkb.loads(wkb).bounds
            assert box == {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax}

    @pytest.mark.anyio
    async def test_each_row_group_carries_bbox_statistics(
        self, test_db_session, make_table, staging, cleanup, monkeypatch
    ):
        """A reader skips row groups by the min/max of the covering's fields,
        so every row group must carry them."""
        monkeypatch.setattr(parquet_module, "_BATCH_MAX_ROWS", 4)
        table_name = await make_table(_interleaved())
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)

        pf = pq.ParquetFile(path)
        assert pf.metadata.num_row_groups == 4
        paths = [pf.schema.column(i).path for i in range(len(pf.schema))]
        for group in range(pf.metadata.num_row_groups):
            boxes = [
                b for b in pf.read_row_group(group).column("bbox").to_pylist() if b
            ]
            meta = pf.metadata.row_group(group)
            for field in ("xmin", "ymin", "xmax", "ymax"):
                stats = meta.column(paths.index(f"bbox.{field}")).statistics
                if not boxes:  # the last group holds only the NULL geometry
                    continue
                assert stats is not None and stats.has_min_max
                assert stats.min == min(b[field] for b in boxes)
                assert stats.max == max(b[field] for b in boxes)

    @pytest.mark.anyio
    async def test_covering_follows_the_written_z_geometry(
        self, test_db_session, make_table, staging, cleanup
    ):
        """A Z source is written from ``geom``, so its covering is too, even
        while geom_4326 still holds an older shape."""
        table_name = await make_table([("west", _WEST[0])])
        await test_db_session.execute(
            text(
                f"ALTER TABLE data.{table_name} "
                "ALTER COLUMN geom TYPE geometry(GeometryZ, 4326) USING NULL"
            )
        )
        await test_db_session.execute(
            text(
                f"UPDATE data.{table_name} SET geom = "
                "ST_GeomFromText('LINESTRING Z(10 20 1, 11 22 2)', 4326)"
            )
        )
        await test_db_session.commit()
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)

        table = pq.read_table(path)
        assert shapely_wkb.loads(table.column("geometry")[0].as_py()).has_z
        assert table.column("bbox").to_pylist() == [
            {"xmin": 10.0, "ymin": 20.0, "xmax": 11.0, "ymax": 22.0}
        ]

    @pytest.mark.anyio
    async def test_only_a_null_geometry_has_no_box(
        self, test_db_session, make_table, staging, cleanup
    ):
        """An empty geometry gets NaN bounds, which row-group statistics leave
        out, so the groups still bound the other rows."""
        table_name = await make_table(
            [("empty", "POLYGON EMPTY"), ("none", None), ("west", _WEST[1])]
        )
        path = await _export(test_db_session, table_name, ordered=True)
        cleanup(path)

        table = pq.read_table(path)
        boxes = dict(
            zip(table.column("cluster").to_pylist(), table.column("bbox").to_pylist())
        )
        assert boxes["none"] is None
        assert all(math.isnan(v) for v in boxes["empty"].values())
        assert boxes["west"] == {"xmin": 0.01, "ymin": 0.02, "xmax": 0.01, "ymax": 0.02}
        pf = pq.ParquetFile(path)
        paths = [pf.schema.column(i).path for i in range(len(pf.schema))]
        stats = pf.metadata.row_group(0).column(paths.index("bbox.xmin")).statistics
        assert (stats.min, stats.max) == (0.01, 0.01)

    @pytest.mark.anyio
    async def test_a_user_column_named_bbox_in_any_case_survives(
        self, test_db_session, make_table, staging, cleanup
    ):
        table_name = await make_table([("west", _WEST[0])], extra='"BBOX" text')
        path = await _export(test_db_session, table_name)
        cleanup(path)

        table = pq.read_table(path)
        assert "bbox" not in table.column_names
        covering = json.loads(table.schema.metadata[b"geo"])["columns"]["geometry"][
            "covering"
        ]["bbox"]
        assert covering["xmin"] == ["geom_bbox", "xmin"]

    @pytest.mark.anyio
    async def test_a_user_column_named_bbox_survives(
        self, test_db_session, make_table, staging, cleanup
    ):
        table_name = await make_table([("west", _WEST[0])], extra="bbox text")
        await test_db_session.execute(
            text(f"UPDATE data.{table_name} SET bbox = 'user value'")
        )
        await test_db_session.commit()
        path = await _export(test_db_session, table_name)
        cleanup(path)

        table = pq.read_table(path)
        assert table.column("bbox").to_pylist() == ["user value"]
        covering = json.loads(table.schema.metadata[b"geo"])["columns"]["geometry"][
            "covering"
        ]["bbox"]
        column = covering["xmin"][0]
        assert column != "bbox"
        assert table.column(column).to_pylist() == [
            {"xmin": 0.0, "ymin": 0.0, "xmax": 0.0, "ymax": 0.0}
        ]


class TestFileEncoding:
    @pytest.mark.anyio
    async def test_every_column_is_zstd_compressed(
        self, test_db_session, make_table, staging, cleanup
    ):
        table_name = await make_table(_interleaved())
        path = await _export(test_db_session, table_name)
        cleanup(path)

        meta = pq.ParquetFile(path).metadata
        codecs = {
            meta.row_group(g).column(c).compression
            for g in range(meta.num_row_groups)
            for c in range(meta.num_columns)
        }
        assert codecs == {"ZSTD"}

    def test_no_row_group_exceeds_the_batch_cap(self, monkeypatch, tmp_path):
        """Even a write larger than a batch is split at the cap."""
        monkeypatch.setattr(parquet_module, "_BATCH_MAX_ROWS", 10)
        path = tmp_path / "out.parquet"
        writer = _GeoParquetWriter(str(path), ["n"], "geometry")
        writer.write([b"\x01"] * 25, {"n": list(range(25))})
        writer.close()

        meta = pq.ParquetFile(str(path)).metadata
        sizes = [meta.row_group(g).num_rows for g in range(meta.num_row_groups)]
        assert sizes == [10, 10, 5]

    def test_the_batch_cap_is_within_the_row_group_limit(self):
        # Cloud-native GeoParquet profiles cap a row group at 150,000 rows.
        assert parquet_module._BATCH_MAX_ROWS <= 150_000
