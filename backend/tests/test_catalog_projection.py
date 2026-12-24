"""A dataset's catalog facts come from measuring its feature table and projecting the result."""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import joinedload

import app.core.db as db_module
from app.core import record_types
from app.modules.audit import service as audit_service
from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    Record,
    RecordDistribution,
)
from app.modules.catalog.features import retention
from app.modules.catalog.features.router import _require_feature_table
from app.modules.catalog.records.service import (
    create_distribution,
    generate_distributions,
)
from app.modules.catalog.search.service_records import build_assets
from app.platform.catalog_locks import lock_catalog_rows
from app.processing.ingest import catalog_projection
from app.processing.ingest.catalog_projection import (
    Measurement,
    ProjectionRefused,
    _effective_geometry_type,
    measure,
    project,
    scored,
)
from app.processing.ingest.metadata import (
    detect_3d_metadata,
    extract_metadata,
    get_geometry_type,
    refresh_attribute_metadata,
)
from app.processing.ingest.tasks_staging import StagingResult
from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.anyio

_SPATIAL_PAIRS = {
    ("download", "gpkg"),
    ("download", "geojson"),
    ("download", "shp"),
    ("download", "parquet"),
    ("download", "csv"),
    ("download", "fgb"),
    ("download", "pmtiles"),
    ("download", "kml"),
    ("download", "kmz"),
    ("ogc_features", "geojson"),
    ("vector_tiles", "pbf"),
}
_TABULAR_PAIRS = {("download", "csv"), ("ogc_features", "geojson")}
_POINTS = ["POINT(1 1)", "POINT(2 3)"]


async def _dataset(
    session,
    *,
    geometry_type: str | None,
    record_type: str,
    feature_count: int = 2,
    column_info: list[dict] | None = None,
) -> Dataset:
    """A private dataset with its generated distributions and attribute rows."""
    admin_id = await get_user_id(session, "admin")
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        name="Catalog projection",
        visibility="private",
        geometry_type=geometry_type,
        record_type=record_type,
        feature_count=feature_count,
        column_info=column_info or [{"name": "name", "type": "text"}],
        spatial_extent_wkt="POLYGON((10 10, 10 11, 11 11, 11 10, 10 10))",
    )
    await generate_distributions(
        session,
        dataset.id,
        dataset.record_id,
        dataset.table_name,
        geometry_type=geometry_type,
    )
    await refresh_attribute_metadata(
        session,
        dataset.id,
        dataset.column_info,
        geometry_type=geometry_type,
    )
    await session.commit()
    return await _reload(session, dataset.id)


async def _table(
    session,
    name: str,
    *,
    geometry: str | None,
    wkts: list[str] = (),
    columns: str = "name text",
) -> None:
    """``data.<name>`` with ``columns`` and, unless ``geometry`` is None, geom columns."""
    spatial = (
        f", geom geometry({geometry}, 4326), geom_4326 geometry(Geometry, 4326)"
        if geometry is not None
        else ""
    )
    await session.execute(
        sa.text(
            f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, {columns}{spatial})"
        )
    )
    for index, wkt in enumerate(wkts):
        await session.execute(
            sa.text(
                f"INSERT INTO data.{name} (name, geom, geom_4326) VALUES "
                "(:name, ST_GeomFromText(:wkt, 4326), "
                "ST_Force2D(ST_GeomFromText(:wkt, 4326)))"
            ),
            {"name": f"row {index}", "wkt": wkt},
        )
    await session.commit()


async def _drop(session, name: str) -> None:
    await session.rollback()
    await session.execute(sa.text(f"DROP TABLE IF EXISTS data.{name}"))
    await session.commit()


async def _reload(session, dataset_id: uuid.UUID) -> Dataset:
    session.expire_all()
    return (
        await session.execute(
            sa.select(Dataset)
            .options(joinedload(Dataset.record))
            .where(Dataset.id == dataset_id)
        )
    ).scalar_one()


async def _measure_and_project(session, dataset: Dataset, table: str) -> dict:
    """Measure ``table``, then project under the catalog lock, and commit."""
    measurement = await measure(session, dataset, table=table, schema="data")
    await lock_catalog_rows(
        session,
        dataset_cls=Dataset,
        record_cls=Record,
        dataset_id=dataset.id,
        record_id=dataset.record_id,
        lock_timeout=None,
    )
    diff = await project(session, dataset, measurement, field_labels=None)
    await session.commit()
    return diff


async def _pairs(session, record_id: uuid.UUID) -> set[tuple[str, str]]:
    rows = await session.execute(
        sa.select(
            RecordDistribution.distribution_type, RecordDistribution.format
        ).where(RecordDistribution.record_id == record_id)
    )
    return {(row[0], row[1]) for row in rows}


async def _geom_row_is_current(session, dataset_id: uuid.UUID) -> bool | None:
    return await session.scalar(
        sa.text(
            "SELECT is_current FROM catalog.attribute_metadata "
            "WHERE dataset_id = :did AND field_name = 'geom'"
        ),
        {"did": dataset_id},
    )


async def _extent(session, record_id: uuid.UUID) -> str | None:
    return await session.scalar(
        sa.text("SELECT ST_AsText(spatial_extent) FROM catalog.records WHERE id = :id"),
        {"id": record_id},
    )


async def test_an_empty_table_with_a_declared_point_column_stays_a_point_dataset(
    test_db_session,
) -> None:
    """An empty table keeps its declared type and record type, with no extent."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    before = await _pairs(session, dataset.record_id)
    await _table(session, dataset.table_name, geometry="Point")
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.geometry_type == "POINT"
        assert projected.record.record_type == "vector_dataset"
        assert projected.feature_count == 0
        assert await _extent(session, projected.record_id) is None
        assert await _pairs(session, projected.record_id) == before
        assert await _geom_row_is_current(session, projected.id) is True
        _require_feature_table(projected)
    finally:
        await _drop(session, dataset.table_name)


async def test_a_dropped_geometry_column_makes_the_dataset_a_table(
    test_db_session,
) -> None:
    """Without a geometry column the dataset becomes a table and loses its spatial rows."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    mine = await create_distribution(
        session,
        dataset.record_id,
        distribution_type="download",
        format="gpkg",
        url="https://example.org/mine.gpkg",
    )
    mine_id = mine.id
    await session.commit()
    await _table(session, dataset.table_name, geometry=None)
    await session.execute(
        sa.text(f"INSERT INTO data.{dataset.table_name} (name) VALUES ('a'), ('b')")
    )
    await session.commit()
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.geometry_type is None
        assert projected.record.record_type == "table"
        assert await _geom_row_is_current(session, projected.id) is False
        # The user's own row survives on a pair the demote removes.
        assert await _pairs(session, projected.record_id) == _TABULAR_PAIRS | {
            ("download", "gpkg")
        }
        assert await session.get(RecordDistribution, mine_id) is not None
        assert projected.quality_detail["geometry_validity"] is None
        assert projected.quality_detail["crs_defined"] is None
        assets = build_assets(projected, "https://api.test")
        assert "vector_tiles" not in assets and "ogc_features" not in assets
    finally:
        await _drop(session, dataset.table_name)


@pytest.mark.parametrize(
    ("stored", "record_type", "expected"),
    [("POLYGON", "vector_dataset", "POLYGON"), (None, "table", "GEOMETRY")],
)
async def test_an_empty_generic_column_keeps_the_stored_type_or_says_geometry(
    test_db_session, stored: str | None, record_type: str, expected: str
) -> None:
    """An empty untyped column keeps the stored type, or GEOMETRY when none is stored."""
    session = test_db_session
    dataset = await _dataset(session, geometry_type=stored, record_type=record_type)
    await _table(session, dataset.table_name, geometry="Geometry")
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.geometry_type == expected
        assert projected.record.record_type == "vector_dataset"
        _require_feature_table(projected)
    finally:
        await _drop(session, dataset.table_name)


@pytest.mark.parametrize(
    ("wkts", "expected"),
    [
        (
            ["POINT(1 1)", "LINESTRING(0 0, 1 1)", "POLYGON((0 0, 1 0, 1 1, 0 0))"],
            "GEOMETRY",
        ),
        (
            ["POLYGON((0 0, 1 0, 1 1, 0 0))", "MULTIPOLYGON(((2 2, 3 2, 3 3, 2 2)))"],
            "POLYGON",
        ),
        (["POINT EMPTY", "LINESTRING(0 0, 1 1)"], "LINESTRING"),
    ],
)
async def test_a_generic_column_is_cataloged_by_all_its_rows_not_the_first(
    test_db_session, wkts: list[str], expected: str
) -> None:
    """Mixed kinds record the generic type; single and multi forms of one kind stay concrete."""
    session = test_db_session
    dataset = await _dataset(session, geometry_type=None, record_type="table")
    await _table(session, dataset.table_name, geometry="Geometry", wkts=wkts)
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        assert (await _reload(session, dataset.id)).geometry_type == expected
    finally:
        await _drop(session, dataset.table_name)


async def test_a_null_geometry_row_does_not_decide_the_sampled_type(
    test_db_session,
) -> None:
    """The per-helper fallback samples a row that has a geometry, like the single query."""
    session = test_db_session
    name = f"ql_{uuid.uuid4().hex[:12]}"
    await _table(session, name, geometry="Geometry")
    await session.execute(
        sa.text(f"INSERT INTO data.{name} (name) VALUES ('null row')")
    )
    await session.execute(
        sa.text(
            f"INSERT INTO data.{name} (name, geom, geom_4326) VALUES "
            "('pt', ST_GeomFromText('POINT(1 1)', 4326), "
            "ST_GeomFromText('POINT(1 1)', 4326))"
        )
    )
    await session.commit()
    try:
        assert await get_geometry_type(session, name) == "POINT"
    finally:
        await _drop(session, name)


async def test_3d_points_record_their_dimensions_and_z_range(test_db_session) -> None:
    """3D points record is_3d, n_dims and the z range, and no elev column is added."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(
        session,
        dataset.table_name,
        geometry="PointZ",
        wkts=["POINT Z (1 1 100)", "POINT Z (2 2 250.5)"],
    )
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert (projected.is_3d, projected.n_dims) == (True, 3)
        assert (projected.z_min, projected.z_max) == (100.0, 250.5)
        columns = await session.scalars(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'data' AND table_name = :t"
            ),
            {"t": dataset.table_name},
        )
        assert "elev" not in set(columns)
    finally:
        await _drop(session, dataset.table_name)


async def test_an_empty_staged_3d_table_measures_3d_from_its_declaration(
    test_db_session,
) -> None:
    """An empty staged PointZ table measures as 3D, with no z range."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(session, dataset.table_name, geometry="PointZ")
    try:
        staged = StagingResult(
            metadata=await extract_metadata(session, dataset.table_name, schema="data"),
            sample_values={},
            three_d=await detect_3d_metadata(
                session, dataset.table_name, schema="data"
            ),
            has_geometry=True,
            geometry_type=None,
        )
        assert (staged.three_d["is_3d"], staged.three_d["n_dims"]) == (False, 2)

        measurement = await measure(
            session,
            dataset,
            table=dataset.table_name,
            schema="data",
            staged=staged,
            score=False,
        )

        assert measurement.three_d == {
            "is_3d": True,
            "n_dims": 3,
            "z_min": None,
            "z_max": None,
        }
    finally:
        await _drop(session, dataset.table_name)


@pytest.mark.parametrize("wkts", [_POINTS, []], ids=["rows", "empty"])
async def test_a_table_that_gains_geometry_becomes_a_vector_dataset(
    test_db_session, wkts: list[str]
) -> None:
    """A table that gains a point column becomes a vector dataset with spatial rows."""
    session = test_db_session
    dataset = await _dataset(session, geometry_type=None, record_type="table")
    assert await _pairs(session, dataset.record_id) == _TABULAR_PAIRS
    await _table(session, dataset.table_name, geometry="Point", wkts=wkts)
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.geometry_type == "POINT"
        assert projected.record.record_type == "vector_dataset"
        assert await _pairs(session, projected.record_id) == _SPATIAL_PAIRS
        assert await _geom_row_is_current(session, projected.id) is True
        assert projected.quality_detail["geometry_validity"] is not None
        assert "vector_tiles" in build_assets(projected, "https://api.test")
    finally:
        await _drop(session, dataset.table_name)


_POINTS_M = ["POINTM(1 1 5)", "POINTM(2 3 9)"]


@pytest.mark.parametrize("wkts", [_POINTS_M, []], ids=["rows", "empty"])
async def test_a_measured_point_column_records_the_plain_point_type(
    test_db_session, wkts: list[str]
) -> None:
    """A PointM column, sampled or declared-only, records POINT, not POINTM.

    The M ordinate is not a Z: is_3d stays False and n_dims stays 3.
    """
    session = test_db_session
    dataset = await _dataset(session, geometry_type=None, record_type="table")
    await _table(session, dataset.table_name, geometry="PointM", wkts=wkts)
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.geometry_type == "POINT"
        assert projected.record.record_type == "vector_dataset"
        assert (projected.is_3d, projected.n_dims) == (False, 3)
    finally:
        await _drop(session, dataset.table_name)


async def test_a_measured_point_table_gets_no_elev_column(test_db_session) -> None:
    """Promoting a 3D point's Z to elev leaves a PointM table's M alone.

    ``_detect_3d_and_promote_elev`` only adds ``elev`` when is_3d is True;
    an XYM table is not, so ST_Z (which reads NULL off an M-only point)
    never runs.
    """
    from app.processing.ingest.tasks_common import _detect_3d_and_promote_elev

    session = test_db_session
    dataset = await _dataset(session, geometry_type=None, record_type="table")
    await _table(session, dataset.table_name, geometry="PointM", wkts=["POINTM(1 1 5)"])
    try:
        metadata = {"geometry_type": "POINT", "column_info": []}

        three_d = await _detect_3d_and_promote_elev(
            session, dataset.table_name, metadata, schema="data"
        )

        assert (three_d["is_3d"], three_d["n_dims"]) == (False, 3)
        columns = await session.scalars(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'data' AND table_name = :t"
            ),
            {"t": dataset.table_name},
        )
        assert "elev" not in set(columns)
    finally:
        await _drop(session, dataset.table_name)


async def test_an_empty_measured_multilinestring_column_maps_to_the_plain_type(
    test_db_session,
) -> None:
    """An empty MultiLineStringM column records MULTILINESTRING, not the M suffix."""
    session = test_db_session
    dataset = await _dataset(session, geometry_type=None, record_type="table")
    await _table(session, dataset.table_name, geometry="MultiLineStringM")
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.geometry_type == "MULTILINESTRING"
        assert projected.record.record_type == "vector_dataset"
    finally:
        await _drop(session, dataset.table_name)


async def test_an_empty_pointzm_column_stays_a_point_dataset(
    test_db_session,
) -> None:
    """An empty PointZM column keeps recording POINT and its 3D dims."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(session, dataset.table_name, geometry="PointZM")
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.geometry_type == "POINT"
        assert (projected.is_3d, projected.n_dims) == (True, 4)
    finally:
        await _drop(session, dataset.table_name)


async def _assert_refused_without_a_write(
    session,
    dataset: Dataset,
    table: str,
    *,
    score: bool = True,
    error: type[Exception] = ProjectionRefused,
):
    measurement = await measure(
        session, dataset, table=table, schema="data", score=score
    )
    with pytest.raises(error):
        await project(session, dataset, measurement, field_labels=None)
    # Flushed so that anything project assigned before refusing shows below.
    await session.flush()
    row = (
        await session.execute(
            sa.text(
                "SELECT d.geometry_type, d.feature_count, r.record_type "
                "FROM catalog.datasets d JOIN catalog.records r ON r.id = d.record_id "
                "WHERE d.id = :id"
            ),
            {"id": dataset.id},
        )
    ).one()
    return tuple(row), await _geom_row_is_current(session, dataset.id)


@pytest.mark.parametrize(
    "record_type", ["raster_dataset", "vrt_dataset", "tiles3d_dataset"]
)
async def test_a_record_without_a_feature_table_is_refused_before_anything_is_written(
    test_db_session, record_type: str
) -> None:
    """A dataset without a feature table is refused, and nothing about it changes."""
    session = test_db_session
    dataset = await _dataset(session, geometry_type="POINT", record_type=record_type)
    record_id = dataset.record_id
    await _table(session, dataset.table_name, geometry=None)
    try:
        row, geom_current = await _assert_refused_without_a_write(
            session, dataset, dataset.table_name
        )
        assert row == ("POINT", 2, record_type)
        assert geom_current is True
    finally:
        await _drop(session, dataset.table_name)
        # A committed tiles3d_dataset record blocks the downgrade past 0065.
        await session.execute(
            sa.text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
        )
        await session.commit()


async def test_a_record_type_missing_from_the_table_is_refused(
    test_db_session, monkeypatch
) -> None:
    """A record type the capability table does not list is refused, and nothing changes."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(session, dataset.table_name, geometry=None)
    monkeypatch.delitem(record_types._CAPABILITIES, "vector_dataset")
    try:
        row, geom_current = await _assert_refused_without_a_write(
            session, dataset, dataset.table_name
        )
        assert row == ("POINT", 2, "vector_dataset")
        assert geom_current is True
    finally:
        await _drop(session, dataset.table_name)


async def test_an_unscored_measurement_is_refused_before_anything_is_written(
    test_db_session,
) -> None:
    """A measurement taken without scoring is refused, and nothing changes."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(session, dataset.table_name, geometry=None)
    try:
        row, geom_current = await _assert_refused_without_a_write(
            session, dataset, dataset.table_name, score=False, error=ValueError
        )
        assert row == ("POINT", 2, "vector_dataset")
        assert geom_current is True
    finally:
        await _drop(session, dataset.table_name)


async def test_scoring_after_the_measurement_scores_the_measured_table(
    test_db_session,
) -> None:
    """scored() adds the quality of the table measure read and changes nothing else."""
    session = test_db_session
    dataset = await _dataset(session, geometry_type=None, record_type="table")
    await _table(session, dataset.table_name, geometry="Point", wkts=_POINTS)
    try:
        unscored = await measure(
            session, dataset, table=dataset.table_name, schema="data", score=False
        )
        assert unscored.quality_detail is None

        measurement = await scored(
            session, dataset, unscored, table=dataset.table_name, schema="data"
        )

        assert measurement.quality_detail["geometry_validity"] == 100.0
        assert measurement.quality_detail["crs_defined"] == 100.0
        assert replace(measurement, quality_detail=None) == unscored
    finally:
        await _drop(session, dataset.table_name)


async def test_the_diff_compares_stored_columns_with_the_measured_ones(
    test_db_session,
) -> None:
    """The returned diff compares the stored columns and count with the table's."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        feature_count=5,
        column_info=[{"name": "retired", "type": "text"}],
    )
    await _table(
        session,
        dataset.table_name,
        geometry="Point",
        wkts=_POINTS,
        columns="name text, population integer",
    )
    try:
        diff = await _measure_and_project(session, dataset, dataset.table_name)

        assert [c["name"] for c in diff["columns_added"]] == ["name", "population"]
        assert [c["name"] for c in diff["columns_removed"]] == ["retired"]
        assert (diff["row_count_old"], diff["row_count_new"]) == (5, 2)
        projected = await _reload(session, dataset.id)
        assert [c["name"] for c in projected.column_info] == ["name", "population"]
    finally:
        await _drop(session, dataset.table_name)


async def test_a_changed_tile_column_list_advances_the_metadata_token(
    test_db_session,
) -> None:
    """A projection that takes a dropped column off a non-spatial table's tile list advances its record's updated_at."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        name="Token table",
        visibility="private",
        geometry_type=None,
        record_type="table",
        feature_count=0,
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "gone", "type": "text"},
        ],
    )
    dataset.tile_columns = ["name", "gone"]
    await session.commit()
    dataset = await _reload(session, dataset.id)
    token = dataset.record.updated_at
    await _table(session, dataset.table_name, geometry=None)
    try:
        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.tile_columns == ["name"]
        assert projected.record.updated_at > token
    finally:
        await _drop(session, dataset.table_name)


async def test_the_diff_reads_the_stored_values_under_the_lock(test_db_session) -> None:
    """A count committed after the dataset was loaded is the diff's old count."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(session, dataset.table_name, geometry="Point", wkts=_POINTS)
    try:
        measurement = await measure(
            session, dataset, table=dataset.table_name, schema="data"
        )
        async with db_module.async_session() as editor:
            await editor.execute(
                sa.text("UPDATE catalog.datasets SET feature_count = 9 WHERE id = :id"),
                {"id": dataset.id},
            )
            await editor.commit()
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=None,
        )

        diff = await project(session, dataset, measurement, field_labels=None)

        assert (diff["row_count_old"], diff["row_count_new"]) == (9, 2)
    finally:
        await _drop(session, dataset.table_name)


async def _save_retention_elsewhere(dataset_id: uuid.UUID) -> None:
    """Commit retention on ``seen_at``, 30 days, from another session."""
    async with db_module.async_session() as editor:
        await editor.execute(
            sa.text(
                "UPDATE catalog.datasets SET retention_column = 'seen_at', "
                "retention_days = 30 WHERE id = :id"
            ),
            {"id": dataset_id},
        )
        await editor.commit()


async def _stamp_retention_elsewhere(dataset: Dataset) -> int:
    """Commit retention on ``seen_at``, 30 days, stamped with its live identity.

    Returns the stamped attnum.
    """
    async with db_module.async_session() as editor:
        from app.platform.retention_column import column_identity

        identity = await column_identity(
            editor, schema="data", table=dataset.table_name, column="seen_at"
        )
        assert identity is not None
        await editor.execute(
            sa.text(
                "UPDATE catalog.datasets SET retention_column = 'seen_at', "
                "retention_days = 30, retention_column_attnum = :attnum, "
                "retention_table_oid = :oid, retention_column_type = :type "
                "WHERE id = :id"
            ),
            {
                "id": dataset.id,
                "attnum": identity.attnum,
                "oid": identity.table_oid,
                "type": identity.type_name,
            },
        )
        await editor.commit()
    return identity.attnum


async def test_retention_saved_after_the_dataset_was_loaded_is_the_one_judged(
    test_db_session,
) -> None:
    """Retention committed after the dataset was loaded, on a column the table lacks, is cleared and recorded with its stored days."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(session, dataset.table_name, geometry="Point", wkts=_POINTS)
    try:
        measurement = await measure(
            session, dataset, table=dataset.table_name, schema="data"
        )
        await _save_retention_elsewhere(dataset.id)
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=None,
        )

        await project(session, dataset, measurement, field_labels=None)
        await session.commit()

        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (None, None)
        details = await session.scalars(
            sa.select(AuditLog.details).where(
                AuditLog.action == "metadata.edit",
                AuditLog.resource_id == dataset.id,
            )
        )
        assert list(details) == [
            {
                "retention": None,
                "retention_cleared": {
                    "column": "seen_at",
                    "days": 30,
                    "reason": "retention_column_missing",
                },
            }
        ]
    finally:
        await _drop(session, dataset.table_name)


async def test_retention_on_a_column_added_after_the_measurement_is_kept(
    test_db_session,
) -> None:
    """Retention is judged on the live table: a temporal column the older measurement lacks keeps its setting."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    table, record_id = dataset.table_name, dataset.record_id
    await _table(session, dataset.table_name, geometry="Point", wkts=_POINTS)
    try:
        measurement = await measure(
            session, dataset, table=dataset.table_name, schema="data"
        )
        await session.execute(
            sa.text(
                f"ALTER TABLE data.{dataset.table_name} ADD COLUMN seen_at timestamptz"
            )
        )
        await session.commit()
        await _stamp_retention_elsewhere(dataset)
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=None,
        )

        await project(session, dataset, measurement, field_labels=None)
        await session.commit()

        projected = await _reload(session, dataset.id)
        assert [c["name"] for c in projected.column_info] == ["name"]
        assert (projected.retention_column, projected.retention_days) == (
            "seen_at",
            30,
        )
    finally:
        await _drop_with_record(session, table, record_id)


async def _drop_with_record(session, table: str, record_id: uuid.UUID) -> None:
    """Drop ``table`` and delete the record, which removes its dataset."""
    await _drop(session, table)
    await session.execute(
        sa.text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
    )
    await session.commit()


async def _retention_audit(session, dataset_id: uuid.UUID) -> list[dict]:
    return list(
        await session.scalars(
            sa.select(AuditLog.details).where(
                AuditLog.action == "metadata.edit",
                AuditLog.resource_id == dataset_id,
            )
        )
    )


async def test_a_measured_retype_turns_retention_off(test_db_session) -> None:
    """A measurement that saw the retention column retyped to text clears the setting, though the live column is a timestamp again."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    try:
        await _table(
            session,
            dataset.table_name,
            geometry="Point",
            wkts=_POINTS,
            columns="name text, seen_at text",
        )
        await _save_retention_elsewhere(dataset.id)
        dataset = await _reload(session, dataset.id)
        measurement = await measure(
            session, dataset, table=dataset.table_name, schema="data"
        )
        await session.execute(
            sa.text(
                f"ALTER TABLE data.{dataset.table_name} ALTER COLUMN seen_at "
                "TYPE timestamptz USING NULL"
            )
        )
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=None,
        )

        diff = await project(session, dataset, measurement, field_labels=None)
        await session.commit()

        assert [c["name"] for c in diff["type_changes"]] == ["seen_at"]
        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (None, None)
        assert await _retention_audit(session, dataset.id) == [
            {
                "retention": None,
                "retention_cleared": {
                    "column": "seen_at",
                    "days": 30,
                    "reason": "retention_column_not_temporal",
                },
            }
        ]
    finally:
        await _drop_with_record(session, table, record_id)


async def test_a_projection_that_turns_retention_off_credits_no_editor(
    test_db_session,
) -> None:
    """Clearing retention for a removed column leaves the record with no editor named."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    try:
        await _table(session, dataset.table_name, geometry="Point", wkts=_POINTS)
        await session.execute(
            sa.text("UPDATE catalog.records SET updated_by = :uid WHERE id = :id"),
            {"uid": admin_id, "id": dataset.record_id},
        )
        await session.commit()
        await _save_retention_elsewhere(dataset.id)
        dataset = await _reload(session, dataset.id)

        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert projected.retention_column is None
        assert projected.record.updated_by is None
    finally:
        await _drop_with_record(session, table, record_id)


async def test_a_retention_clear_is_kept_when_its_audit_row_fails(
    test_db_session, monkeypatch
) -> None:
    """When the audit row for a retention clear can't be inserted, the projection still commits retention off and no editor on the record, without the row."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    real_log_action = audit_service.log_action

    async def unknown_actor(session, **kwargs) -> None:
        # An actor no user row has, so the insert fails on its foreign key.
        await real_log_action(session, **{**kwargs, "user_id": uuid.UUID(int=1)})

    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    try:
        await _table(session, dataset.table_name, geometry="Point", wkts=_POINTS)
        await session.execute(
            sa.text("UPDATE catalog.records SET updated_by = :uid WHERE id = :id"),
            {"uid": admin_id, "id": dataset.record_id},
        )
        await session.commit()
        await _save_retention_elsewhere(dataset.id)
        dataset = await _reload(session, dataset.id)
        monkeypatch.setattr(audit_service, "log_action", unknown_actor)

        await _measure_and_project(session, dataset, dataset.table_name)

        monkeypatch.undo()
        async with db_module.async_session() as reader:
            stored = (
                await reader.execute(
                    sa.text(
                        "SELECT d.retention_column, d.retention_days, r.updated_by "
                        "FROM catalog.datasets d JOIN catalog.records r "
                        "ON r.id = d.record_id WHERE r.id = :id"
                    ),
                    {"id": record_id},
                )
            ).one()
        assert tuple(stored) == (None, None, None)
        assert await _retention_audit(session, dataset.id) == []
    finally:
        await _drop_with_record(session, table, record_id)


async def test_a_retype_measured_as_a_nested_domain_turns_retention_off(
    test_db_session,
) -> None:
    """A stored timestamp measured as a domain over a domain over a timestamp, which the measurement reads as USER-DEFINED, turns retention off as not temporal."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    inner, outer = f"data.{dataset.table_name}_d1", f"data.{dataset.table_name}_d2"
    try:
        await session.execute(sa.text(f"CREATE DOMAIN {inner} AS timestamptz"))
        await session.execute(sa.text(f"CREATE DOMAIN {outer} AS {inner}"))
        await _table(
            session,
            dataset.table_name,
            geometry="Point",
            wkts=_POINTS,
            columns=f"name text, seen_at {outer}",
        )
        await _save_retention_elsewhere(dataset.id)
        dataset = await _reload(session, dataset.id)

        diff = await _measure_and_project(session, dataset, dataset.table_name)

        assert [c["new_type"] for c in diff["type_changes"]] == ["user-defined"]
        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (None, None)
        assert await _retention_audit(session, dataset.id) == [
            {
                "retention": None,
                "retention_cleared": {
                    "column": "seen_at",
                    "days": 30,
                    "reason": "retention_column_not_temporal",
                },
            }
        ]
    finally:
        await _drop_with_record(session, table, record_id)
        await session.execute(sa.text(f"DROP DOMAIN IF EXISTS {outer}, {inner}"))
        await session.commit()


async def test_a_measured_retype_to_another_temporal_type_keeps_retention(
    test_db_session,
) -> None:
    """A retention column measured as retyped from a timestamp to a date keeps its setting."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    try:
        await _table(
            session,
            dataset.table_name,
            geometry="Point",
            wkts=_POINTS,
            columns="name text, seen_at date",
        )
        await _stamp_retention_elsewhere(dataset)
        dataset = await _reload(session, dataset.id)

        diff = await _measure_and_project(session, dataset, dataset.table_name)

        assert [c["new_type"] for c in diff["type_changes"]] == ["date"]
        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (
            "seen_at",
            30,
        )
        assert await _retention_audit(session, dataset.id) == []
    finally:
        await _drop_with_record(session, table, record_id)


async def test_a_refresh_turns_retention_off_for_a_recreated_column(
    test_db_session,
) -> None:
    """A column dropped and recreated under the same name and type is not the
    stamped column, so a refresh clears the setting instead of inheriting it."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    try:
        await _table(
            session,
            dataset.table_name,
            geometry="Point",
            wkts=_POINTS,
            columns="name text, seen_at timestamptz",
        )
        await _stamp_retention_elsewhere(dataset)
        await session.execute(sa.text(f"ALTER TABLE data.{table} DROP COLUMN seen_at"))
        await session.execute(
            sa.text(f"ALTER TABLE data.{table} ADD COLUMN seen_at timestamptz")
        )
        await session.commit()
        dataset = await _reload(session, dataset.id)

        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (None, None)
        assert (
            projected.retention_column_attnum,
            projected.retention_column_type,
        ) == (None, None)
        assert await _retention_audit(session, dataset.id) == [
            {
                "retention": None,
                "retention_cleared": {
                    "column": "seen_at",
                    "days": 30,
                    "reason": "retention_column_replaced",
                },
            }
        ]
    finally:
        await _drop_with_record(session, table, record_id)


async def test_a_refresh_keeps_retention_saved_on_a_recreated_column(
    test_db_session,
) -> None:
    """Retention saved after a column was dropped and recreated is stamped
    on the recreated column, so a refresh keeps it instead of judging it
    against the column that was dropped."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    try:
        await _table(
            session,
            dataset.table_name,
            geometry="Point",
            wkts=_POINTS,
            columns="name text, seen_at timestamptz",
        )
        await session.execute(sa.text(f"ALTER TABLE data.{table} DROP COLUMN seen_at"))
        await session.execute(
            sa.text(f"ALTER TABLE data.{table} ADD COLUMN seen_at timestamptz")
        )
        await session.commit()
        stamped = await _stamp_retention_elsewhere(dataset)
        dataset = await _reload(session, dataset.id)

        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (
            "seen_at",
            30,
        )
        assert projected.retention_column_attnum == stamped
        assert projected.retention_column_type == "timestamp with time zone"
        assert await _retention_audit(session, dataset.id) == []
    finally:
        await _drop_with_record(session, table, record_id)


async def test_a_replaced_table_restamps_retention_it_keeps(test_db_session) -> None:
    """A publication that installed a new table restamps a surviving setting
    on that table's column, whose attnum cannot match the old table's."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    outgoing = f"kept_{uuid.uuid4().hex}"
    candidate = f"stage_{uuid.uuid4().hex}"
    try:
        await _table(
            session,
            dataset.table_name,
            geometry="Point",
            wkts=_POINTS,
            columns="name text, seen_at timestamptz",
        )
        stamped = await _stamp_retention_elsewhere(dataset)
        await session.execute(
            sa.text(
                f"CREATE TABLE data.{candidate} (gid integer PRIMARY KEY, name text, "
                "extra text, seen_at timestamptz, geom geometry(Point, 4326), geom_4326 geometry(Geometry, 4326))"
            )
        )
        measurement = await measure(session, dataset, table=candidate, schema="data")
        await session.execute(sa.text(f"ALTER TABLE data.{table} RENAME TO {outgoing}"))
        await session.execute(
            sa.text(f"ALTER TABLE data.{candidate} RENAME TO {table}")
        )
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=None,
        )

        await project(
            session, dataset, measurement, field_labels=None, outgoing_table=outgoing
        )
        await session.commit()

        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (
            "seen_at",
            30,
        )
        assert projected.retention_column_attnum != stamped
        assert projected.retention_column_type == "timestamp with time zone"
        assert await _retention_audit(session, dataset.id) == []
    finally:
        await _drop(session, outgoing)
        await _drop_with_record(session, table, record_id)


_SEEN_AT_TYPES = {
    "timestamptz": "timestamp with time zone",
    "timestamp": "timestamp without time zone",
    "date": "date",
}
_SEEN_RULE = {"column": "seen_at", "days": 30}


def _seen_at(instant: datetime, column_type: str) -> datetime | date:
    """``instant`` as a ``column_type`` value, read in UTC as retention reads it."""
    if column_type == "date":
        return instant.date()
    return instant if column_type == "timestamptz" else instant.replace(tzinfo=None)


@contextlib.asynccontextmanager
async def _swapped_onto_dated_rows(
    session, column_type: str, seen_at: datetime | date, *, same_source: bool = False
):
    """Yield a dataset as a swap projected it onto a table dated ``seen_at``.

    Retention is stamped on the outgoing table's ``seen_at``, 30 days. The
    installed table holds one row with ``seen_at`` and one with no date,
    which no cutoff reaches.
    """
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": _SEEN_AT_TYPES[column_type]},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    outgoing = f"kept_{uuid.uuid4().hex}"
    candidate = f"stage_{uuid.uuid4().hex}"
    try:
        await _table(
            session,
            table,
            geometry="Point",
            wkts=_POINTS,
            columns=f"name text, seen_at {column_type}",
        )
        await _stamp_retention_elsewhere(dataset)
        await session.execute(
            sa.text(
                f"CREATE TABLE data.{candidate} (gid serial PRIMARY KEY, name text, "
                f"extra text, seen_at {column_type}, geom geometry(Point, 4326), "
                "geom_4326 geometry(Geometry, 4326))"
            )
        )
        await session.execute(
            sa.text(
                f"INSERT INTO data.{candidate} (name, seen_at, geom, geom_4326) VALUES "
                f"('dated', CAST(:seen AS {column_type}), "
                "ST_GeomFromText('POINT(1 1)', 4326), ST_GeomFromText('POINT(1 1)', 4326)), "
                "('undated', NULL, "
                "ST_GeomFromText('POINT(2 3)', 4326), ST_GeomFromText('POINT(2 3)', 4326))"
            ),
            {"seen": seen_at},
        )
        measurement = await measure(session, dataset, table=candidate, schema="data")
        await session.execute(sa.text(f"ALTER TABLE data.{table} RENAME TO {outgoing}"))
        await session.execute(
            sa.text(f"ALTER TABLE data.{candidate} RENAME TO {table}")
        )
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=dataset.record_id,
            lock_timeout=None,
        )
        await project(
            session,
            dataset,
            measurement,
            field_labels=None,
            outgoing_table=outgoing,
            same_source=same_source,
        )
        await session.commit()
        yield await _reload(session, dataset.id)
    finally:
        await _drop(session, outgoing)
        await _drop_with_record(session, table, record_id)


async def _assert_rule_moved(session, projected: Dataset) -> None:
    """The rule is active and stamped on the dataset's installed table."""
    assert (projected.retention_column, projected.retention_days) == ("seen_at", 30)
    assert projected.retention_table_oid == await session.scalar(
        sa.text("SELECT to_regclass(:table)::oid"),
        {"table": f"data.{projected.table_name}"},
    )
    assert projected.paused_retention is None
    assert await _retention_audit(session, projected.id) == []


async def _assert_rule_paused(session, projected: Dataset) -> None:
    """The rule is paused for the replacement's expired rows, and audited so."""
    assert (projected.retention_column, projected.retention_days) == (None, None)
    assert projected.retention_table_oid is None
    assert projected.paused_retention == _SEEN_RULE
    assert await _retention_audit(session, projected.id) == [
        {
            "retention": None,
            "retention_cleared": {
                **_SEEN_RULE,
                "reason": "retention_replacement_expired",
            },
        }
    ]


@pytest.mark.parametrize(
    ("column_type", "days_old", "same_source", "kept"),
    [
        ("timestamptz", 60, False, False),
        ("timestamp", 60, False, False),
        ("date", 60, False, False),
        ("timestamptz", 60, True, True),
        ("timestamptz", 1, False, True),
    ],
    ids=[
        "expired timestamptz rows",
        "expired timestamp rows",
        "expired date rows",
        "expired rows from the same source",
        "rows inside the window",
    ],
)
async def test_a_replaced_table_pauses_retention_that_would_delete_its_rows(
    test_db_session, column_type, days_old, same_source, kept
) -> None:
    """A rule kept across a swap is paused when the installed table holds a
    row past its cutoff, unless the swap read the dataset's own source again."""
    session = test_db_session
    seen_at = _seen_at(
        datetime.now(timezone.utc) - timedelta(days=days_old), column_type
    )
    async with _swapped_onto_dated_rows(
        session, column_type, seen_at, same_source=same_source
    ) as projected:
        if kept:
            await _assert_rule_moved(session, projected)
        else:
            await _assert_rule_paused(session, projected)


@pytest.mark.parametrize(
    ("column_type", "step"),
    [("timestamptz", timedelta(microseconds=1)), ("date", timedelta(days=1))],
    ids=["timestamptz", "date"],
)
@pytest.mark.parametrize("past", [False, True], ids=["at the cutoff", "just past"])
async def test_a_row_at_the_cutoff_is_judged_as_the_run_judges_it(
    test_db_session, monkeypatch, column_type, step, past
) -> None:
    """A row dated exactly at the cutoff keeps the rule and a run at that
    moment deletes nothing; the next older value the column can hold pauses."""
    session = test_db_session
    now = datetime.now(timezone.utc)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(catalog_projection, "datetime", _Clock)
    cutoff = _seen_at(now - timedelta(days=30), column_type)
    async with _swapped_onto_dated_rows(
        session, column_type, cutoff - step if past else cutoff
    ) as projected:
        if past:
            await _assert_rule_paused(session, projected)
        else:
            await _assert_rule_moved(session, projected)
            assert await retention.prune_dataset(projected.id, now=now) == 0


async def test_a_stamped_nested_domain_column_keeps_retention(test_db_session) -> None:
    """A domain over a domain over a timestamp resolves to the stamped base
    type on the same attnum, so a refresh keeps retention on it."""
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    inner, outer = f"data.{dataset.table_name}_d1", f"data.{dataset.table_name}_d2"
    try:
        await session.execute(sa.text(f"CREATE DOMAIN {inner} AS timestamptz"))
        await session.execute(sa.text(f"CREATE DOMAIN {outer} AS {inner}"))
        await _table(
            session,
            dataset.table_name,
            geometry="Point",
            wkts=_POINTS,
            columns=f"name text, seen_at {outer}",
        )
        await _stamp_retention_elsewhere(dataset)
        dataset = await _reload(session, dataset.id)

        await _measure_and_project(session, dataset, dataset.table_name)

        projected = await _reload(session, dataset.id)
        assert (projected.retention_column, projected.retention_days) == (
            "seen_at",
            30,
        )
        assert await _retention_audit(session, dataset.id) == []
    finally:
        await _drop_with_record(session, table, record_id)
        await session.execute(sa.text(f"DROP DOMAIN IF EXISTS {outer}, {inner}"))
        await session.commit()


async def test_a_staging_result_is_reused_rather_than_read_again(
    test_db_session, monkeypatch
) -> None:
    """With a staging result, measure takes its metadata, samples and 3D facts."""
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    await _table(session, dataset.table_name, geometry="Point", wkts=_POINTS)

    async def _unexpected(*args, **kwargs):
        raise AssertionError("measure read what the staging result already held")

    for name in ("extract_metadata", "get_sample_values", "detect_3d_metadata"):
        monkeypatch.setattr(f"app.processing.ingest.metadata.{name}", _unexpected)
    staged = StagingResult(
        metadata={
            "srid": 4326,
            "geometry_type": "POINT",
            "feature_count": 2,
            "extent_wkt": None,
            "column_info": [{"name": "name", "type": "text"}],
        },
        sample_values={"name": ["row 0", "row 1"]},
        three_d={"is_3d": False, "n_dims": 2, "z_min": None, "z_max": None},
        has_geometry=True,
        geometry_type="POINT",
    )
    try:
        measurement = await measure(
            session, dataset, table=dataset.table_name, schema="data", staged=staged
        )

        assert isinstance(measurement, Measurement)
        assert measurement.metadata is staged.metadata
        assert measurement.sample_values is staged.sample_values
        assert measurement.three_d is staged.three_d
        assert measurement.geometry_type == "POINT"
    finally:
        await _drop(session, dataset.table_name)


@pytest.mark.parametrize(
    ("measured", "declared", "stored", "expected"),
    [
        ("POINT", "GEOMETRY", "MULTIPOLYGON", "POINT"),
        ("POINT", None, None, "POINT"),
        (None, "MULTIPOLYGON", "POINT", "MULTIPOLYGON"),
        (None, "GEOMETRY", "POINT", "POINT"),
        (None, "GEOMETRY", None, "GEOMETRY"),
        (None, None, "POINT", None),
        (None, None, None, None),
    ],
)
def test_the_effective_geometry_type_prefers_a_row_then_the_declaration(
    measured: str | None, declared: str | None, stored: str | None, expected: str | None
) -> None:
    """A sampled row wins, then a specific declaration, then the stored type."""
    assert (
        _effective_geometry_type(measured=measured, declared=declared, stored=stored)
        == expected
    )


@pytest.mark.parametrize("reconfirm", [False, True])
async def test_measured_retype_requires_a_new_confirmation(
    test_db_session, client, admin_auth_header, reconfirm
):
    session = test_db_session
    dataset = await _dataset(
        session,
        geometry_type="POINT",
        record_type="vector_dataset",
        column_info=[
            {"name": "name", "type": "text"},
            {"name": "seen_at", "type": "timestamp with time zone"},
        ],
    )
    table, record_id = dataset.table_name, dataset.record_id
    rule = {"column": "seen_at", "days": 30}

    async def confirm():
        saved = await client.put(
            f"/datasets/{dataset.id}/retention/",
            headers=admin_auth_header,
            json={"retention": rule},
        )
        assert saved.status_code == 200, saved.text

    try:
        await _table(
            session,
            table,
            geometry="Point",
            wkts=_POINTS,
            columns="name text, seen_at timestamptz",
        )
        await confirm()
        await session.execute(
            sa.text(f"ALTER TABLE data.{table} ALTER COLUMN seen_at TYPE text")
        )
        await session.commit()
        measurement = await measure(session, dataset, table=table, schema="data")
        await session.commit()
        await session.execute(
            sa.text(
                f"ALTER TABLE data.{table} ALTER COLUMN seen_at TYPE timestamptz USING NULL"
            )
        )
        await session.commit()
        if reconfirm:
            await confirm()
        await lock_catalog_rows(
            session,
            dataset_cls=Dataset,
            record_cls=Record,
            dataset_id=dataset.id,
            record_id=record_id,
            lock_timeout=None,
        )
        await project(session, dataset, measurement, field_labels=None)
        await session.commit()
        projected = await _reload(session, dataset.id)
        if reconfirm:
            assert (projected.retention_column, projected.retention_days) == (
                "seen_at",
                30,
            )
            assert projected.paused_retention is None
        else:
            assert projected.retention_column is None
            assert projected.paused_retention == rule
    finally:
        await _drop_with_record(session, table, record_id)


async def test_projection_preserves_a_concurrently_resumed_rule_for_review(
    test_db_session, client, admin_auth_header
):
    session = test_db_session
    dataset = await _dataset(
        session, geometry_type="POINT", record_type="vector_dataset"
    )
    table, record_id = dataset.table_name, dataset.record_id
    rule = {"column": "seen_at", "days": 30}
    try:
        await _table(
            session,
            table,
            geometry="Point",
            wkts=_POINTS,
            columns="name text, seen_at timestamptz",
        )
        dataset.paused_retention = rule
        await session.commit()
        dataset = await _reload(session, dataset.id)
        saved = await client.put(
            f"/datasets/{dataset.id}/retention/",
            headers=admin_auth_header,
            json={"retention": rule},
        )
        assert saved.status_code == 200, saved.text
        await session.execute(sa.text(f"ALTER TABLE data.{table} DROP COLUMN seen_at"))
        await session.execute(
            sa.text(f"ALTER TABLE data.{table} ADD COLUMN seen_at timestamptz")
        )
        await _measure_and_project(session, dataset, table)
        projected = await _reload(session, dataset.id)
        assert projected.retention_column is None
        assert projected.paused_retention == rule
    finally:
        await _drop_with_record(session, table, record_id)
