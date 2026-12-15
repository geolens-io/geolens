"""Materialization preserves source fields across the supported relation kinds."""

import uuid

import pytest
from sqlalchemy import text

from app.modules.catalog.datasets.domain.models import Dataset
from app.platform.relation_columns import relation_column_types
from app.processing.analysis.tasks import _materialize
from tests.factories import create_dataset, get_user_id
from tests.test_analysis_materialize import _create_job


async def _relation(session, kind):
    admin = await get_user_id(session, "admin")
    name = f"ds_{uuid.uuid4().hex[:12]}"
    await session.execute(
        text(
            f"CREATE {kind} data.{name} AS "
            "SELECT i AS gid, 'west'::text AS title, i::smallint AS n,"
            " ARRAY['{}'::json] AS notes, p AS geom, p AS geom_4326"
            " FROM generate_series(1, 2) i"
            " CROSS JOIN LATERAL ST_SetSRID(ST_Point(i, i), 4326) p"
        )
    )
    await session.commit()
    return admin, await create_dataset(
        session,
        created_by=admin,
        table_name=name,
        geometry_type="POINT",
        feature_count=2,
    )


async def _run(session, admin, source, job, operation, **params):
    await _materialize(
        job_id=str(job.id),
        dataset_id=str(source.id),
        user_id=str(admin),
        title=f"Analysis {uuid.uuid4().hex[:8]}",
        operation=operation,
        **params,
    )
    await session.refresh(job)


@pytest.mark.parametrize("kind", ["TABLE", "VIEW", "MATERIALIZED VIEW"])
@pytest.mark.parametrize("operation", ["centroid", "spatial_join", "dissolve"])
async def test_analysis_of_relation(test_db_session, kind, operation):
    session = test_db_session
    admin, source = await _relation(session, kind)
    params = {
        "centroid": {},
        "spatial_join": {"join_dataset_id": str(source.id), "join_fields": ["n"]},
        "dissolve": {"by_field": "title"},
    }
    job = await _create_job(session, admin)
    await _run(session, admin, source, job, operation, **params[operation])
    assert job.status == "complete", job.error_message
    output = await session.get(Dataset, job.dataset_id)
    types = await relation_column_types(session, "data", output.table_name)
    assert types["title"][0] == "text"
    if operation == "dissolve":
        columns = "title, source_count, ST_NumGeometries(geom)"
        expected = [("west", 2, 2)]
    else:
        assert types["n"][0] == "smallint"
        assert types["notes"] == ("ARRAY", "_json")
        columns = "gid, title, n, notes::text"
        expected = [(i, "west", i, '{"{}"}') for i in (1, 2)]
        if operation == "spatial_join":
            assert types["join_n"][0] == "smallint"
            columns += ", join_n, join_count"
            expected = [(*row, row[0], 1) for row in expected]
    rows = await session.execute(
        text(f"SELECT {columns} FROM data.{output.table_name} ORDER BY gid")  # noqa: S608
    )
    assert rows.all() == expected


@pytest.mark.parametrize(
    "change,operation,expected",
    [
        (
            "RENAME COLUMN n TO moved",
            "spatial_join",
            "no longer has a column named 'n'",
        ),
        ("RENAME COLUMN n TO moved", "dissolve", "'n' no longer exists"),
        (None, "dissolve", "type 'json[]'"),
        ("DROP", "centroid", "no longer readable"),
    ],
)
async def test_changed_materialized_view_fails_job(
    test_db_session, change, operation, expected
):
    session = test_db_session
    admin, source = await _relation(session, "MATERIALIZED VIEW")
    job = await _create_job(session, admin)
    if change == "DROP":
        await session.execute(text(f"DROP MATERIALIZED VIEW data.{source.table_name}"))
    elif change:
        await session.execute(
            text(f"ALTER MATERIALIZED VIEW data.{source.table_name} {change}")
        )
    await session.commit()
    params = {
        "spatial_join": {"join_dataset_id": str(source.id), "join_fields": ["n"]},
        "dissolve": {"by_field": "n" if change else "notes"},
        "centroid": {},
    }
    await _run(session, admin, source, job, operation, **params[operation])
    assert job.status == "failed"
    assert expected in job.error_message
    assert job.dataset_id is None
    if change == "DROP":
        assert job.error_code == "analysis_input_unreadable"
