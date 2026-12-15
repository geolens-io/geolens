"""Layer clipping must bound dense previews and index bulk intersections."""

import json
import uuid

import pytest
from sqlalchemy import text

from app.modules.catalog.datasets.domain.schemas import AnalysisPreviewRequest
from app.modules.catalog.datasets.domain.service import (
    PREVIEW_FEATURE_CAP,
    build_preview_sql,
)
from app.platform.sandbox.executor import _rewrite_logical_data_schema
from app.processing.analysis.tasks import _build_materialize_select


def _clip_sql():
    return _build_materialize_select(
        "clip_inputs",
        "clip",
        distance_meters=None,
        mask=None,
        mask_table_ref="clip_masks",
        by_field=None,
        carry_cols=["label", "notes"],
    )


async def _prepare_clip(session, n):
    for statement in (
        "CREATE TEMP TABLE clip_inputs ON COMMIT DROP AS"
        " SELECT i AS gid, i::text AS label, json_build_object('id', i) AS notes,"
        " ST_SetSRID(ST_Point((i % 1000 + 0.5)/10, i/1000 + 0.5), 4326) AS geom_4326"
        " FROM generate_series(0, 9999) i",
        "CREATE TEMP TABLE clip_masks ON COMMIT DROP AS"
        f" SELECT ST_MakeEnvelope(i % {n // 10} * {1000 // n}, i/{n // 10},"
        f" (i % {n // 10} + 1) * {1000 // n}, i/{n // 10} + 1, 4326) AS geom_4326"
        f" FROM generate_series(0, {n - 1}) i",
        "CREATE INDEX ON clip_inputs USING gist(geom_4326)",
        "CREATE INDEX ON clip_masks USING gist(geom_4326)",
        "ANALYZE clip_inputs",
        "ANALYZE clip_masks",
    ):
        await session.execute(text(statement))


def _nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


def _preview_sql(*, bbox=None):
    request = AnalysisPreviewRequest(
        operation="clip", mask_dataset_id=uuid.uuid4(), bbox=bbox
    )
    sql = build_preview_sql('"data"."clip_inputs"', request, '"data"."clip_masks"')
    return _rewrite_logical_data_schema(sql, "pg_temp")


async def _preview_plan(session):
    sql = _preview_sql()
    limit = PREVIEW_FEATURE_CAP + 1
    result = await session.scalar(
        text(f"EXPLAIN (ANALYZE, FORMAT JSON) SELECT * FROM ({sql}) q LIMIT {limit}")
    )
    plan = result[0]["Plan"]
    assert plan["Actual Rows"] == limit
    return plan


async def test_clip_preview_stops_after_enough_matches(test_db_session):
    session = test_db_session
    for statement in (
        "CREATE TEMP TABLE clip_inputs ON COMMIT DROP AS"
        " SELECT i AS gid, ST_SetSRID(ST_Point(i / 10000.0, 1), 4326) AS geom_4326"
        " FROM generate_series(100000, 1, -1) i",
        "CREATE INDEX ON clip_inputs (gid)",
        "CREATE INDEX ON clip_inputs USING gist(geom_4326)",
        "CREATE TEMP TABLE clip_masks ON COMMIT DROP AS"
        " SELECT ST_MakeEnvelope(0,0,11,2,4326) AS geom_4326",
        "ANALYZE clip_inputs",
        "ANALYZE clip_masks",
    ):
        await session.execute(text(statement))
    plan = await _preview_plan(session)
    # Every source point matches, so the sandbox's extra row ends the scan.
    reads = sum(
        node["Actual Rows"] * node["Actual Loops"]
        for node in _nodes(plan)
        if node.get("Relation Name") == "clip_inputs"
    )
    assert reads == PREVIEW_FEATURE_CAP + 1


async def test_clip_preview_orders_unindexed_sources_before_clipping(test_db_session):
    session = test_db_session
    await _prepare_clip(session, 1000)
    plan = await _preview_plan(session)
    # Sorting may read all 10,000 inputs, but each matches exactly one
    # mask. Work on source/mask pairs should stop at the sandbox limit.
    assert max(node["Actual Loops"] for node in _nodes(plan)) <= PREVIEW_FEATURE_CAP + 1


async def test_clip_preview_filters_before_limit_and_preserves_line_parts(
    test_db_session,
):
    session = test_db_session
    await session.execute(
        text(
            "CREATE TEMP TABLE clip_inputs ON COMMIT DROP AS"
            " SELECT gid, ST_GeomFromText(wkt,4326) AS geom_4326 FROM (VALUES"
            " (1,'POLYGON((-1 0,0 0,0 1,-1 1,-1 0))'),"
            " (2,'POINT(10 10)'), (3,'POINT(3 1)'),"
            " (4,'LINESTRING(0 1,2 1)'), (4,'LINESTRING(0 1,2 1)'),"
            " (NULL,'MULTILINESTRING((0 1,1 1),(1 1,2 1))')"
            " ) AS t(gid,wkt)"
        )
    )
    await session.execute(
        text(
            "CREATE TEMP TABLE clip_masks ON COMMIT DROP AS"
            " SELECT ST_MakeEnvelope(0,0,1,2,4326) AS geom_4326"
            " UNION ALL SELECT ST_MakeEnvelope(1,0,2,2,4326)"
            " UNION ALL SELECT ST_MakeEnvelope(9,9,11,11,4326)"
            " UNION ALL SELECT ST_GeomFromText('LINESTRING(3 0,3 2)',4326)"
        )
    )
    # A boundary touch, an offscreen point and a nonpolygonal mask must
    # leave room for both identical rows and the multipart feature.
    sql = _preview_sql(bbox=[-1, -1, 4, 3])
    rows = await session.execute(text(f"SELECT * FROM ({sql}) q LIMIT 3"))  # noqa: S608
    assert [(gid, json.loads(geom)["type"]) for gid, geom in rows] == [
        (4, "LineString"),
        (4, "LineString"),
        (None, "MultiLineString"),
    ]


@pytest.mark.parametrize("n", [100, 1000])
async def test_clip_uses_spatial_index_for_pieces(test_db_session, n):
    session = test_db_session
    await _prepare_clip(session, n)
    sql = _clip_sql()
    result = await session.scalar(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}"))
    plan = result[0]["Plan"]
    assert plan["Actual Rows"] == 10_000
    # Count rejected pairs across every loop, independent of join strategy.
    discarded = sum(
        (
            node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Join Filter", 0)
        )
        * node["Actual Loops"]
        for node in _nodes(plan)
    )
    assert discarded < 10_000
    assert any("&&" in node.get("Index Cond", "") for node in _nodes(plan))
    equal = await session.scalar(
        text(
            f"SELECT count(*) FROM ({sql}) clipped"  # noqa: S608
            " JOIN clip_inputs i USING(gid, label)"
            " WHERE i.notes::text = clipped.notes::text"
            " AND ST_Equals(i.geom_4326, clipped.geom)"
        )
    )
    assert equal == 10_000


async def test_clip_keeps_repeated_ids_and_attributes(test_db_session):
    session = test_db_session
    await session.execute(
        text(
            "CREATE TEMP TABLE clip_inputs ON COMMIT DROP AS"
            " SELECT CASE WHEN i < 4 THEN 1 END AS gid, i::text AS label, json_build_object('id', i) AS notes,"
            " ST_SetSRID(ST_Point(i % 2, 0), 4326) AS geom_4326 FROM generate_series(1,4) i"
        )
    )
    await session.execute(
        text(
            "CREATE TEMP TABLE clip_masks ON COMMIT DROP AS"
            " SELECT ST_Buffer(ST_SetSRID(ST_Point(0,0),4326), 2, 1024) AS geom_4326"
            " UNION ALL SELECT ST_MakeEnvelope(-1,-1,1,1,4326)"
        )
    )
    rows = await session.execute(
        text(
            "SELECT gid, label, notes->>'id', ST_AsText(geom)"  # noqa: S608
            f" FROM ({_clip_sql()}) clipped ORDER BY label"
        )
    )
    assert rows.all() == [
        (1 if i < 4 else None, str(i), str(i), f"POINT({i % 2} 0)")
        for i in (1, 2, 3, 4)
    ]


async def test_clip_without_a_source_index_does_not_rescan_per_piece(test_db_session):
    session = test_db_session
    await _prepare_clip(session, 100)
    await session.execute(text("DROP INDEX clip_inputs_geom_4326_idx"))
    result = await session.scalar(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {_clip_sql()}"))
    plan = result[0]["Plan"]
    assert plan["Actual Rows"] == 10_000
    # One scan for the intersections, one to restore attributes.
    reads = sum(
        node["Actual Loops"]
        for node in _nodes(plan)
        if node.get("Relation Name") == "clip_inputs"
    )
    assert 0 < reads <= 2
