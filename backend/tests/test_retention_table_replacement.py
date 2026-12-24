"""A managed re-upload can transfer a policy. A kept version lacks a saved column identity."""

import contextlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import Dataset
from app.modules.catalog.features.retention import prune_expired_rows
from app.platform.database_sources import TableGeometry
from app.platform.dataset_origin import KEEP, SourceBinding, restamp
from app.platform.jobs.sweep import fail_stale_jobs
from app.processing.ingest import tasks_database
from app.processing.ingest.tasks_reupload import reupload_service
from tests.test_manifest_dataset_fields import (
    _admin,
    _entry,
    _queue_update,
    _set_record,
    _stage_fixture,
)
from tests.test_manifest_sharing_update import _imported_v2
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

_RULE = {"column": "seen_at", "days": 30}
_FRESH = "now()"
_EXPIRED = "now() - interval '60 days'"


async def _remove(session, dataset) -> None:
    """Drop the dataset's tables and delete its record, which removes the dataset.

    A rule left on a dataset whose table is gone stays due in every later run.
    """
    await _cleanup(session, dataset)
    await session.execute(
        text(
            "DELETE FROM catalog.records WHERE id = "
            "(SELECT record_id FROM catalog.datasets WHERE id = :id)"
        ),
        {"id": dataset.id},
    )
    await session.commit()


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


async def _seed_dated(session, seen_at: str = "'2026-01-01T00:00:00Z'::timestamptz"):
    """A point dataset whose one row, New York, has the SQL value ``seen_at``."""
    admin_id, dataset = await _seed(session)
    await session.execute(
        text(f'ALTER TABLE data."{dataset.table_name}" ADD COLUMN seen_at timestamptz')
    )
    await session.execute(
        text(f'UPDATE data."{dataset.table_name}" SET seen_at = {seen_at}')
    )
    await session.execute(
        text(
            "UPDATE catalog.datasets SET column_info = CAST(:info AS jsonb) "
            "WHERE id = :id"
        ),
        {
            "info": json.dumps(
                [
                    {"name": "name", "type": "text"},
                    {"name": "seen_at", "type": "timestamp with time zone"},
                ]
            ),
            "id": dataset.id,
        },
    )
    await session.commit()
    return admin_id, dataset


async def _seed_with_retention(session):
    """A point dataset whose ``seen_at`` carries stamped retention.

    Returns the admin id, the dataset stub and the stamped attnum.
    """
    admin_id, dataset = await _seed_dated(session)
    stamped = await _attnum(session, dataset.table_name)
    await session.execute(
        text(
            "UPDATE catalog.datasets SET "
            "retention_column = 'seen_at', retention_days = 30, "
            "retention_table_oid = to_regclass(:table)::oid, "
            "retention_column_attnum = :attnum, "
            "retention_column_type = 'timestamp with time zone' WHERE id = :id"
        ),
        {
            "table": f"data.{dataset.table_name}",
            "attnum": stamped,
            "id": dataset.id,
        },
    )
    await session.commit()
    return admin_id, dataset, stamped


async def _save_rule(client, headers, dataset) -> int:
    """Save ``_RULE`` as the dataset page does: a dry run, then its token.

    Returns the rows the dry run counted past the cutoff.
    """
    url = f"/datasets/{dataset.id}/retention/"
    preview = await client.put(
        url, params={"dry_run": "true"}, headers=headers, json={"retention": _RULE}
    )
    assert preview.status_code == 200, preview.text
    saved = await client.put(
        url,
        headers=headers,
        json={"retention": _RULE, "binding_token": preview.json()["binding_token"]},
    )
    assert saved.status_code == 200, saved.text
    return preview.json()["rows_past_cutoff"]


async def _stage_paris(staging_tn: str, seen_at: str) -> None:
    """Create the staging table holding Paris with the SQL value ``seen_at``.

    It carries two columns the seeded table does not, ahead of ``seen_at``,
    so the installed table's attnum for it cannot match a stamp taken before.
    """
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
                f"'note', 'tag', {seen_at})"
            )
        )
        await staging.commit()


async def _retention_state(client, headers, dataset) -> tuple:
    """The active and the paused setting the dataset's detail reports."""
    detail = (await client.get(f"/datasets/{dataset.id}", headers=headers)).json()
    return detail["retention"], detail["paused_retention"]


async def _cleared_reasons(session, dataset) -> list[str]:
    """Why the system turned the dataset's retention off, oldest first."""
    details = await session.scalars(
        select(AuditLog.details)
        .where(AuditLog.action == "metadata.edit", AuditLog.resource_id == dataset.id)
        .order_by(AuditLog.created_at)
    )
    return [
        entry["retention_cleared"]["reason"]
        for entry in details
        if "retention_cleared" in entry
    ]


async def _reported_pause(client, headers, dataset) -> dict | None:
    """What the dataset's latest job says about its rule, by every status route."""
    latest = await client.get(f"/jobs/by-dataset/{dataset.id}", headers=headers)
    job_id = latest.json()["id"]
    single = await client.get(f"/jobs/{job_id}", headers=headers)
    batch = await client.post(
        "/jobs/status/", json={"job_ids": [job_id]}, headers=headers
    )
    (entry,) = batch.json()["jobs"]
    paused = latest.json()["retention_paused"]
    assert single.json()["retention_paused"] == entry["retention_paused"] == paused
    return paused


async def _reupload(session, dataset, admin_id, *, seen_at: str = _FRESH) -> None:
    """Run a file re-upload of Paris whose table numbers ``seen_at`` differently."""
    from app.processing.ingest.tasks import reupload_file

    async def _stage(file_path, staging_tn, db_conn_str, **kwargs):
        await _stage_paris(staging_tn, seen_at)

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


def _later() -> datetime:
    """A run late enough that a row dated today is past the 30-day cutoff."""
    return datetime.now(timezone.utc) + timedelta(days=365)


async def test_a_reupload_keeps_retention_and_restamps_it(test_db_session):
    """The installed table numbers ``seen_at`` afresh and every row is inside
    the window; retention stays on, takes the new table's attnum as its stamp
    and deletes the row once it ages out."""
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
        assert await _cleared_reasons(session, dataset) == []
        assert (await prune_expired_rows(now=_later()))[dataset.id] == 1
        assert await _names(session, dataset.table_name) == []
    finally:
        await _remove(session, dataset)


async def test_a_reupload_of_expired_rows_pauses_retention_until_it_is_saved_again(
    client, admin_auth_header, test_db_session
):
    """A rule saved over rows inside its window does not delete a re-uploaded
    file's older rows: it is paused, and a dry run and save resume it."""
    session = test_db_session
    admin_id, dataset = await _seed_dated(session, _FRESH)
    try:
        assert await _save_rule(client, admin_auth_header, dataset) == 0
        await _reupload(session, dataset, admin_id, seen_at=_EXPIRED)

        assert dataset.id not in await prune_expired_rows()
        assert await _names(session, dataset.table_name) == ["Paris"]
        assert await _retention_state(client, admin_auth_header, dataset) == (
            None,
            _RULE,
        )
        assert await _cleared_reasons(session, dataset) == [
            "retention_replacement_expired"
        ]
        assert await _reported_pause(client, admin_auth_header, dataset) == _RULE

        assert await _save_rule(client, admin_auth_header, dataset) == 1
        assert await _retention_state(client, admin_auth_header, dataset) == (
            _RULE,
            None,
        )
        assert (await prune_expired_rows())[dataset.id] == 1
        assert await _names(session, dataset.table_name) == []
    finally:
        await _remove(session, dataset)


async def _bind(session, dataset, source_format: str, binding: SourceBinding) -> None:
    """Make the dataset one that refreshes from ``binding``."""
    row = await session.get(Dataset, dataset.id)
    row.source_format = source_format
    restamp(
        row, binding, contacted_at=None, refreshed_at=KEEP, health=("healthy", None)
    )
    await session.commit()


def _staging_patches(stack) -> None:
    for target, replacement in (
        ("app.processing.ingest.metadata.grant_reader_access", AsyncMock()),
        ("app.processing.ingest.tasks_staging.get_storage", lambda: AsyncMock()),
    ):
        stack.enter_context(patch(target, new=replacement))


async def _refresh_database(session, dataset, admin_id, *, seen_at: str) -> None:
    """Run a refresh of a database dataset whose table now holds Paris."""
    await _bind(
        session,
        dataset,
        "database",
        SourceBinding.database("gis", schema="dbo", table=f"t_{uuid.uuid4().hex}"),
    )
    job = await _queue(
        session, dataset, admin_id, origin_kind="database", metadata={"refresh": True}
    )

    async def _copy(connection, *, target_table, **kwargs) -> int:
        await _stage_paris(target_table, seen_at)
        return 0

    with contextlib.ExitStack() as stack:
        _staging_patches(stack)
        stack.enter_context(
            patch.object(
                tasks_database,
                "probe_table_geometry",
                AsyncMock(
                    return_value=TableGeometry(column="geom", srid=4326, mixed=False)
                ),
            )
        )
        stack.enter_context(patch.object(tasks_database, "copy_database_table", _copy))
        await tasks_database.refresh_database.func.__wrapped__(
            job_id=str(job.id),
            dataset_id=str(dataset.id),
            user_id=str(admin_id),
            attempt_id=str(job.attempt_id),
        )
    assert await _job_status(session, job.id) == "complete", await session.scalar(
        text("SELECT error_message FROM catalog.ingest_jobs WHERE id = :id"),
        {"id": job.id},
    )


async def _replace_from_service(
    session, dataset, admin_id, *, refresh: bool, seen_at: str
) -> None:
    """Replace a WFS dataset's rows with Paris, as a refresh of its own layer
    or as a re-upload from that service."""
    url = f"https://svc.test/{uuid.uuid4().hex}"
    await _bind(
        session,
        dataset,
        "wfs",
        SourceBinding.service(
            "wfs", url=url, layer_id="cities", enriched_uri=f"{url}/cities"
        ),
    )
    job = await _queue(
        session,
        dataset,
        admin_id,
        origin_kind="service",
        metadata={
            "reupload": True,
            "service_type": "WFS 2.0",
            **({"refresh": True} if refresh else {}),
        },
    )
    job.source_url, job.source_layer = url, "cities"
    await session.commit()

    async def _fetch(*, staging_table, **kwargs):
        await _stage_paris(staging_table, seen_at)
        return 1, None, None

    with contextlib.ExitStack() as stack:
        _staging_patches(stack)
        for target, replacement in (
            ("app.platform.security.validate_url_for_ssrf", AsyncMock()),
            (
                "app.processing.ingest.tasks_reupload."
                "_fetch_service_layer_with_paging_guard",
                _fetch,
            ),
        ):
            stack.enter_context(patch(target, new=replacement))
        await reupload_service.__wrapped__(
            job_id=str(job.id),
            dataset_id=str(dataset.id),
            source_url=url,
            source_layer="cities",
            user_id=str(admin_id),
            attempt_id=str(job.attempt_id),
        )
    assert await _job_status(session, job.id) == "complete", await session.scalar(
        text("SELECT error_message FROM catalog.ingest_jobs WHERE id = :id"),
        {"id": job.id},
    )


@pytest.mark.parametrize("origin", ["database", "service"])
async def test_a_refresh_of_the_same_source_keeps_deleting_expired_rows(
    client, admin_auth_header, test_db_session, origin
):
    """A refresh reads the dataset's own source again, so the rule carries on
    and the next run trims the older rows the source brought back."""
    session = test_db_session
    admin_id, dataset = await _seed_dated(session, _FRESH)
    try:
        assert await _save_rule(client, admin_auth_header, dataset) == 0
        if origin == "database":
            await _refresh_database(session, dataset, admin_id, seen_at=_EXPIRED)
        else:
            await _replace_from_service(
                session, dataset, admin_id, refresh=True, seen_at=_EXPIRED
            )

        assert await _names(session, dataset.table_name) == ["Paris"]
        assert await _retention_state(client, admin_auth_header, dataset) == (
            _RULE,
            None,
        )
        assert await _cleared_reasons(session, dataset) == []
        assert await _reported_pause(client, admin_auth_header, dataset) is None
        assert (await prune_expired_rows())[dataset.id] == 1
        assert await _names(session, dataset.table_name) == []
    finally:
        await _remove(session, dataset)


async def test_a_service_reupload_of_expired_rows_pauses_retention(
    client, admin_auth_header, test_db_session
):
    """A re-upload from a service is not a refresh: nobody saw how many of
    its rows the rule would delete, so the rule is paused."""
    session = test_db_session
    admin_id, dataset = await _seed_dated(session, _FRESH)
    try:
        assert await _save_rule(client, admin_auth_header, dataset) == 0
        await _replace_from_service(
            session, dataset, admin_id, refresh=False, seen_at=_EXPIRED
        )

        assert dataset.id not in await prune_expired_rows()
        assert await _names(session, dataset.table_name) == ["Paris"]
        assert await _retention_state(client, admin_auth_header, dataset) == (
            None,
            _RULE,
        )
        assert await _cleared_reasons(session, dataset) == [
            "retention_replacement_expired"
        ]
        assert await _reported_pause(client, admin_auth_header, dataset) == _RULE
    finally:
        await _remove(session, dataset)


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

        assert dataset.id not in await prune_expired_rows(now=_later())
        assert await _names(session, dataset.table_name) == ["New York"]
        detail = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
        assert detail.json()["retention"] is None
        assert detail.json()["paused_retention"] == {"column": "seen_at", "days": 30}
        assert await _cleared_reasons(session, dataset) == ["retention_table_replaced"]
    finally:
        await _remove(session, dataset)


async def test_a_pause_is_still_reported_after_a_sharing_publish_and_the_job_purge(
    client, admin_auth_header, test_db_session, monkeypatch
):
    session = test_db_session
    monkeypatch.setattr(settings, "ingest_jobs_retention_days", 30)
    admin_id, dataset, _ = await _seed_with_retention(session)
    try:
        _stage_fixture()
        user = await _admin(session)
        entry = _entry(f"pause-{uuid.uuid4().hex[:8]}", visibility="private")
        await _imported_v2(session, user, entry, dataset.id)
        await _reupload(session, dataset, admin_id, seen_at=_EXPIRED)
        await session.execute(
            text(
                "UPDATE catalog.ingest_jobs SET "
                "created_at = created_at - interval '40 days', "
                "completed_at = completed_at - interval '40 days' "
                "WHERE dataset_id = :id"
            ),
            {"id": dataset.id},
        )
        # The faked storage leaves the original's archive owed, which would keep
        # the job whatever the purge picks.
        await session.execute(
            text(
                "UPDATE catalog.ingest_jobs SET user_metadata = jsonb_build_object("
                "'reupload', true, 'retention_paused', user_metadata->'retention_paused') "
                "WHERE dataset_id = :id AND user_metadata ? 'retention_paused'"
            ),
            {"id": dataset.id},
        )
        await _set_record(session, dataset.id, "public", "published")
        assert await _reported_pause(client, admin_auth_header, dataset) == _RULE

        result, _task = await _queue_update(session, user, entry)
        assert (result.action, result.visibility) == ("update", "private"), result
        assert await _reported_pause(client, admin_auth_header, dataset) == _RULE

        await fail_stale_jobs(session)
        assert await _reported_pause(client, admin_auth_header, dataset) == _RULE
    finally:
        await _remove(session, dataset)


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

        assert dataset.id not in await prune_expired_rows(now=_later())
        assert await _names(session, dataset.table_name) == ["Paris"]
        detail = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
        assert detail.json()["retention"] is None
        assert detail.json()["paused_retention"] == {"column": "seen_at", "days": 30}
        assert await _reported_pause(client, admin_auth_header, dataset) is None
    finally:
        await _remove(session, dataset)
