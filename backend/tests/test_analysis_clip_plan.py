"""Layer clipping must keep row identity and avoid a full piece scan per row."""

import pytest
from sqlalchemy import text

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
