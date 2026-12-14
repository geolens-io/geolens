"""Output limits apply while the worker is still producing rows."""

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.processing.analysis.tasks import _materialize
from tests.factories import create_dataset, get_user_id
from tests.test_analysis_materialize import _create_job


@pytest.mark.parametrize(
    "kind", ["narrow", "compressible", "incompressible", "mixed", "index"]
)
async def test_output_budget_stops_oversized_writes(test_db_session, kind):
    session = test_db_session
    admin = await get_user_id(session, "admin")
    name = f"ds_{uuid.uuid4().hex[:12]}"
    seq = f"data.{name}_seq"
    payload = {
        "narrow": "'ok'::text",
        "index": "'ok'::text",
        "compressible": "repeat('x', 8192)",
        "mixed": (
            "CASE WHEN i = 100 THEN (SELECT string_agg(md5(j::text), '')"
            " FROM generate_series(1,65536) j) ELSE 'ok' END"
        ),
        "incompressible": "(SELECT string_agg(md5(j::text), '') FROM generate_series(1,256) j)",
    }[kind]
    # A sequence keeps its value across rollback, so it reveals whether the
    # failing statement consumed the entire source, even after cleanup.
    await session.execute(text(f"CREATE SEQUENCE {seq}"))
    await session.execute(
        text(
            f"CREATE VIEW data.{name} AS SELECT i AS gid, nextval('{seq}') AS observed,"
            f" {payload} AS payload, ST_SetSRID(ST_Point(i/100.0,1),4326) AS geom_4326"
            " FROM generate_series(1, 300) i"
        )
    )
    await session.commit()
    source = await create_dataset(
        session,
        created_by=admin,
        table_name=name,
        geometry_type="POINT",
        feature_count=300,
    )
    job = await _create_job(session, admin)
    cap = 80 * 1024 if kind == "index" else 256 * 1024
    if kind == "mixed":
        cap = 2 * 1024**2
    with patch("app.processing.analysis.tasks.MAX_OUTPUT_BYTES", cap):
        await _materialize(
            job_id=str(job.id),
            dataset_id=str(source.id),
            user_id=str(admin),
            title=f"Measured {name}",
            operation="centroid",
        )
    await session.refresh(job)
    visited = await session.scalar(text(f"SELECT last_value FROM {seq}"))  # noqa: S608
    if kind in {"narrow", "compressible"}:
        assert job.status == "complete", job.error_message
        assert visited == 300
        assert not await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_class r"
                " ON r.oid = c.conrelid WHERE r.relname LIKE :prefix"
                " AND c.conname = 'analysis_output_budget')"
            ).bindparams(prefix=f"measured_{name}%")
        )
        return
    assert job.status == "failed"
    assert "size limit" in job.error_message
    assert job.dataset_id is None
    if kind == "incompressible":
        assert visited < 50
    elif kind == "mixed":
        # The first out-of-line payload alone exceeds the budget. The very
        # next insert must stop even though the main heap is still tiny.
        assert visited == 101
    else:
        assert visited == 300
    assert not await session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_class WHERE relname LIKE :prefix)"
        ).bindparams(prefix=f"measured_{name}%")
    )
