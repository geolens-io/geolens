"""A managed re-upload can transfer a policy. A kept version lacks a saved column identity."""

import contextlib
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.modules.catalog.features.retention import prune_expired_rows
from tests.test_previous_version_2590 import (
    _kept,
    _names,
    _cleanup,
    _job_status,
    _queue,
    _restore,
    _seed,
)

pytestmark = pytest.mark.anyio


async def _attnum(session, table: str) -> int:
    """The live attnum of ``seen_at`` in ``data.<table>``."""
    return await session.scalar(
        text(
            "SELECT a.attnum FROM pg_attribute a "
            "WHERE a.attrelid = to_regclass(:table) "
            "AND a.attname = 'seen_at' AND NOT a.attisdropped"
        ),
        {"table": f"data.{table}"},
    )


async def _retention(session, dataset_id) -> tuple:
    """The stored retention setting and stamp, read fresh."""
    session.expire_all()
    row = (
        await session.execute(
            text(
                "SELECT retention_column, retention_days, "
                "retention_column_attnum, retention_column_type "
                "FROM catalog.datasets WHERE id = :id "
                "AND retention_table_oid = to_regclass(format('data.%I', table_name))::oid"
            ),
            {"id": dataset_id},
        )
    ).one()
    return tuple(row)


async def _seed_with_retention(session):
    """A point dataset whose ``seen_at`` carries stamped retention.

    Returns the admin id, the dataset stub and the stamped attnum.
    """
    admin_id, dataset = await _seed(session)
    await session.execute(
        text(f'ALTER TABLE data."{dataset.table_name}" ADD COLUMN seen_at timestamptz')
    )
    await session.execute(
        text(
            f'UPDATE data."{dataset.table_name}" '
            "SET seen_at = '2026-01-01T00:00:00Z'::timestamptz"
        )
    )
    stamped = await _attnum(session, dataset.table_name)
    await session.execute(
        text(
            "UPDATE catalog.datasets SET column_info = CAST(:info AS jsonb), "
            "retention_column = 'seen_at', retention_days = 30, "
            "retention_table_oid = to_regclass(:table)::oid, "
            "retention_column_attnum = :attnum, "
            "retention_column_type = 'timestamp with time zone' WHERE id = :id"
        ),
        {
            "info": json.dumps(
                [
                    {"name": "name", "type": "text"},
                    {"name": "seen_at", "type": "timestamp with time zone"},
                ]
            ),
            "table": f"data.{dataset.table_name}",
            "attnum": stamped,
            "id": dataset.id,
        },
    )
    await session.commit()
    return admin_id, dataset, stamped


async def _reupload(session, dataset, admin_id) -> None:
    """Run a file re-upload whose table numbers ``seen_at`` differently.

    The staging table carries two columns the live one does not, ahead of
    ``seen_at``, so the installed table's attnum for it cannot match the
    stamp the setting was saved with.
    """
    from app.processing.ingest.tasks import reupload_file

    async def _stage(file_path, staging_tn, db_conn_str, **kwargs):
        import app.core.db as db_module

        async with db_module.async_session() as staging:
            await staging.execute(
                text(
                    f'CREATE TABLE "data"."{staging_tn}" '
                    "(gid serial PRIMARY KEY, geom geometry(Point, 4326), "
                    "name text, note text, tag text, seen_at timestamptz)"
                )
            )
            await staging.execute(
                text(
                    f'INSERT INTO "data"."{staging_tn}" '
                    "(geom, name, note, tag, seen_at) VALUES "
                    "(ST_SetSRID(ST_MakePoint(2.35, 48.85), 4326), 'Paris', "
                    "'note', 'tag', '2026-01-02T00:00:00Z'::timestamptz)"
                )
            )
            await staging.commit()

    job = await _queue(
        session,
        dataset,
        admin_id,
        origin_kind="upload",
        metadata={"reupload": True},
    )
    ogrinfo = {
        "srid": 4326,
        "geometry_type": "Point",
        "layer_name": "update",
        "feature_count": 1,
        "columns": [
            {"name": "name", "type": "String"},
            {"name": "note", "type": "String"},
            {"name": "tag", "type": "String"},
            {"name": "seen_at", "type": "DateTime"},
        ],
    }
    with contextlib.ExitStack() as stack:
        for target, replacement in (
            (
                "app.processing.ingest.service.resolve_file_path",
                AsyncMock(side_effect=lambda path, job_id: path),
            ),
            (
                "app.processing.ingest.tasks_reupload._validate_upload_file_safety",
                AsyncMock(),
            ),
            ("app.processing.ingest.ogr.run_ogrinfo", AsyncMock(return_value=ogrinfo)),
            ("app.processing.ingest.ogr.run_ogr2ogr", AsyncMock(side_effect=_stage)),
            ("app.processing.ingest.metadata.grant_reader_access", AsyncMock()),
            ("app.processing.ingest.tasks_staging.get_storage", lambda: AsyncMock()),
            (
                "app.processing.ingest.tasks_reupload.sha256_file",
                lambda path: "f" * 64,
            ),
            (
                "app.processing.ingest.tasks_reupload.derive_source_format",
                lambda path, layer_name=None: "geojson",
            ),
            (
                "app.processing.ingest.tasks_reupload.UploadedSource."
                "release_file_replacement",
                AsyncMock(),
            ),
        ):
            stack.enter_context(patch(target, new=replacement))
        await reupload_file(
            job_id=str(job.id),
            dataset_id=str(dataset.id),
            file_path=job.file_path,
            user_id=str(admin_id),
            attempt_id=str(job.attempt_id),
        )
    assert await _job_status(session, job.id) == "complete", await session.scalar(
        text("SELECT error_message FROM catalog.ingest_jobs WHERE id = :id"),
        {"id": job.id},
    )


async def test_a_reupload_keeps_retention_and_restamps_it(test_db_session):
    """The installed table numbers ``seen_at`` afresh; retention stays on
    and takes the new table's attnum as its stamp."""
    session = test_db_session
    admin_id, dataset, stamped = await _seed_with_retention(session)
    try:
        await _reupload(session, dataset, admin_id)

        live = await _attnum(session, dataset.table_name)
        assert live != stamped
        assert await _retention(session, dataset.id) == (
            "seen_at",
            30,
            live,
            "timestamp with time zone",
        )
    finally:
        await _cleanup(session, dataset)


@pytest.mark.parametrize("replace_column", [False, True])
async def test_a_restore_pauses_retention_until_the_restored_column_is_confirmed(
    client, admin_auth_header, test_db_session, replace_column
):
    session = test_db_session
    admin_id, dataset, _ = await _seed_with_retention(session)
    try:
        await _reupload(session, dataset, admin_id)
        kept = (await _kept(session, dataset.id))[1]
        if replace_column:
            await session.execute(
                text(f'ALTER TABLE data."{kept}" DROP COLUMN seen_at')
            )
            await session.execute(
                text(
                    f'ALTER TABLE data."{kept}" ADD COLUMN seen_at timestamptz '
                    "DEFAULT '2000-01-01 00:00:00+00'"
                )
            )
        await session.commit()
        await _restore(client, admin_auth_header, session, dataset, 1)

        now = datetime(2026, 10, 1, tzinfo=timezone.utc)
        assert dataset.id not in await prune_expired_rows(now=now)
        assert await _names(session, dataset.table_name) == ["New York"]
        detail = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
        assert detail.json()["retention"] is None
        assert detail.json()["paused_retention"] == {"column": "seen_at", "days": 30}
    finally:
        await _cleanup(session, dataset)


async def test_a_reupload_pauses_a_rule_whose_outgoing_column_was_recreated(
    client, admin_auth_header, test_db_session
):
    session = test_db_session
    admin_id, dataset, _ = await _seed_with_retention(session)
    try:
        await session.execute(
            text(f'ALTER TABLE data."{dataset.table_name}" DROP COLUMN seen_at')
        )
        await session.execute(
            text(
                f'ALTER TABLE data."{dataset.table_name}" ADD COLUMN seen_at timestamptz'
            )
        )
        await session.commit()
        await _reupload(session, dataset, admin_id)

        now = datetime(2026, 10, 1, tzinfo=timezone.utc)
        assert dataset.id not in await prune_expired_rows(now=now)
        assert await _names(session, dataset.table_name) == ["Paris"]
        detail = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
        assert detail.json()["retention"] is None
        assert detail.json()["paused_retention"] == {"column": "seen_at", "days": 30}
    finally:
        await _cleanup(session, dataset)
