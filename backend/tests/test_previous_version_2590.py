"""A replacement keeps the data it replaced, and a restore publishes it again."""

import contextlib
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.platform.jobs.heartbeat import (
    PREVIOUS_VERSION_NAME_PATTERN,
    is_previous_version_table,
    previous_version_table,
)
from app.platform.jobs.models import IngestJob
from tests.factories import create_dataset, create_raster_dataset, get_user_id

pytestmark = pytest.mark.anyio

_CITIES = {
    "new_york": "(ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), 'New York')",
    "paris": "(ST_SetSRID(ST_MakePoint(2.35, 48.85), 4326), 'Paris')",
    "london": "(ST_SetSRID(ST_MakePoint(-0.13, 51.51), 4326), 'London')",
}


async def _seed(session, *, visibility: str = "public", generated_4326: bool = False):
    """A point dataset holding New York, owned by the admin."""
    admin_id = await get_user_id(session, "admin")
    table = f"prev2590_{uuid.uuid4().hex[:10]}"
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        visibility=visibility,
        record_type="vector_dataset",
        geometry_type="Point",
        feature_count=1,
        column_info=[{"name": "name", "type": "text"}],
    )
    # Plain values: the commits below expire the ORM instance.
    dataset = SimpleNamespace(id=dataset.id, table_name=table)
    if generated_4326:
        await session.execute(
            text(
                f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, '
                "geom geometry(Point, 4326), name text)"
            )
        )
        from app.processing.ingest.metadata_projection import add_4326_column

        await add_4326_column(session, table, 4326, generated=True)
        await session.execute(
            text(
                f'INSERT INTO "data"."{table}" (geom, name) VALUES '
                "(ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), 'New York')"
            )
        )
    else:
        await session.execute(
            text(
                f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, '
                "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), name text)"
            )
        )
        await session.execute(
            text(
                f'INSERT INTO "data"."{table}" (geom, geom_4326, name) VALUES '
                "(ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), "
                "ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), 'New York')"
            )
        )
    await session.commit()
    return admin_id, dataset


async def _queue(
    session,
    dataset,
    admin_id,
    *,
    origin_kind: str,
    metadata: dict,
    filename: str = "update.geojson",
):
    from app.platform.refresh.service import create_pending_run

    job = IngestJob(
        dataset_id=dataset.id,
        status="pending",
        attempt_id=uuid.uuid4(),
        source_filename=filename,
        file_path=f"/tmp/{filename}",
        created_by=admin_id,
        user_metadata={"dataset_id": str(dataset.id), **metadata},
    )
    session.add(job)
    await session.flush()
    await create_pending_run(
        session,
        dataset_id=dataset.id,
        origin_kind=origin_kind,
        trigger="manual",
        triggered_by=admin_id,
        ingest_job_id=job.id,
        feature_count_before=1,
    )
    await session.commit()
    await session.refresh(job)
    return job


def _stager(cities: list[str]):
    async def _stage(file_path, staging_tn, db_conn_str, **kwargs):
        import app.core.db as db_module

        async with db_module.async_session() as session:
            await session.execute(
                text(
                    f'CREATE TABLE "data"."{staging_tn}" '
                    "(gid serial PRIMARY KEY, geom geometry(Point, 4326), name text)"
                )
            )
            rows = ", ".join(_CITIES[city] for city in cities)
            await session.execute(
                text(f'INSERT INTO "data"."{staging_tn}" (geom, name) VALUES {rows}')
            )
            await session.commit()

    return _stage


async def _replace(
    session,
    dataset,
    admin_id,
    cities: list[str],
    *,
    filename: str = "update.geojson",
    file_hash: str = "f" * 64,
    source_format: str = "geojson",
    srid: int = 4326,
) -> IngestJob:
    """Run a file replacement of the dataset with ``cities`` through the worker."""
    from app.processing.ingest.tasks import reupload_file

    job = await _queue(
        session,
        dataset,
        admin_id,
        origin_kind="upload",
        metadata={"reupload": True},
        filename=filename,
    )
    ogrinfo = {
        "srid": srid,
        "geometry_type": "Point",
        "layer_name": "update",
        "feature_count": len(cities),
        "columns": [{"name": "name", "type": "String"}],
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
            (
                "app.processing.ingest.ogr.run_ogr2ogr",
                AsyncMock(side_effect=_stager(cities)),
            ),
            ("app.processing.ingest.metadata.grant_reader_access", AsyncMock()),
            ("app.processing.ingest.tasks_staging.get_storage", lambda: AsyncMock()),
            (
                "app.processing.ingest.tasks_reupload.sha256_file",
                lambda path: file_hash,
            ),
            (
                "app.processing.ingest.tasks_reupload.derive_source_format",
                lambda path, layer_name=None: source_format,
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
    return job


async def _restore(client, headers, session, dataset, expected: int, **patches):
    """Admit a restore through the API, then run the task it deferred."""
    from app.processing.ingest.tasks import restore_previous_version

    deferred = AsyncMock()
    with patch(
        "app.modules.catalog.datasets.api.router_previous_version."
        "defer_async_with_tenant",
        deferred,
    ):
        response = await client.post(
            f"/api/datasets/{dataset.id}/previous-version/restore",
            json={"expected_version_number": expected},
            headers=headers,
        )
    assert response.status_code == 202, response.text
    kwargs = deferred.await_args.kwargs
    with contextlib.ExitStack() as stack:
        for target, replacement in patches.items():
            stack.enter_context(patch(target, new=replacement))
        await restore_previous_version(**kwargs)
    return response.json()


async def _job_status(session, job_id) -> str:
    return await session.scalar(
        text("SELECT status FROM catalog.ingest_jobs WHERE id = :id"), {"id": job_id}
    )


async def _names(session, table: str) -> list[str]:
    rows = await session.execute(
        text(f'SELECT name FROM "data"."{table}" ORDER BY name')
    )
    return [row[0] for row in rows]


async def _dataset_row(session, dataset_id):
    """The dataset's version fields, with its newest kept version's."""
    return (
        await session.execute(
            text(
                "SELECT d.current_version, d.tile_cache_version, "
                "k.version_number AS previous_version_number, "
                "k.kept_bytes AS previous_version_bytes, "
                "k.kept_at AS previous_version_retained_at, "
                "d.scheduled_refresh_hold FROM catalog.datasets d "
                "LEFT JOIN LATERAL (SELECT v.version_number, v.kept_bytes, v.kept_at "
                "FROM catalog.dataset_versions v WHERE v.dataset_id = d.id "
                "AND v.kept_table IS NOT NULL ORDER BY v.version_number DESC "
                "LIMIT 1) k ON true WHERE d.id = :id"
            ),
            {"id": dataset_id},
        )
    ).one()


async def _kept(session, dataset_id) -> dict[int, str]:
    """The dataset's kept versions and the tables they are kept in."""
    rows = await session.execute(
        text(
            "SELECT version_number, kept_table FROM catalog.dataset_versions "
            "WHERE dataset_id = :id AND kept_table IS NOT NULL"
        ),
        {"id": dataset_id},
    )
    return dict(rows.all())


async def _mark_kept(session, dataset_id, number: int, table: str) -> None:
    """Record ``table`` as keeping version ``number`` with the dataset's format, as a swap does."""
    await session.execute(
        text(
            "INSERT INTO catalog.dataset_versions "
            "(dataset_id, version_number, source_format, kept_table, kept_at) "
            "SELECT :id, :n, d.source_format, :t, now() FROM catalog.datasets d "
            "WHERE d.id = :id ON CONFLICT (dataset_id, version_number) "
            "DO UPDATE SET kept_table = EXCLUDED.kept_table, kept_at = now()"
        ),
        {"id": dataset_id, "n": number, "t": table},
    )


async def _relation_exists(session, table: str) -> bool:
    # A pg_class read takes the statement's snapshot, unlike to_regclass's cache.
    return await session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'data' AND c.relname = :t)"
        ),
        {"t": table},
    )


async def _cleanup(session, dataset) -> None:
    await session.rollback()
    kept = await session.scalars(
        text(
            "SELECT c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'data' AND c.relkind IN ('r', 'p') "
            "AND c.relname ~ ('_previous_([0-9]+_)?' || :hex || '$')"
        ),
        {"hex": dataset.id.hex},
    )
    for table in (dataset.table_name, *kept):
        await session.execute(text(f'DROP TABLE IF EXISTS "data"."{table}"'))
    await session.commit()


def test_the_producer_and_the_recognizer_agree() -> None:
    """Whatever name the producer makes, the recognizer knows, within 63 characters."""
    for base in ("parcels", "a", "x" * 80):
        for number in (1, 12345):
            name = previous_version_table(base, uuid.uuid4(), number)
            assert is_previous_version_table(name), name
            assert len(name) <= 63
    # The name a dataset kept its one previous version under before it could keep several.
    assert is_previous_version_table(f"parcels_previous_{uuid.uuid4().hex}")
    assert not is_previous_version_table("parcels_previous")


@pytest.mark.parametrize("dataset_id", [uuid.uuid4() for _ in range(3)])
def test_kept_and_key_names_are_distinct_and_fit(dataset_id) -> None:
    """Every version of one dataset gets its own table and key name within 63 characters."""
    for base in ("a" * 63, "ab_" * 21, "x"):
        names = [previous_version_table(base, dataset_id, n) for n in range(1, 120)]
        names += [previous_version_table(base, dataset_id, 2**31 - 1)]
        assert all(len(n) <= 63 for n in names)
        assert len(set(names)) == len(names)
        assert len({f"{n[:58]}_pkey" for n in names}) == len(names)


async def test_a_replacement_keeps_the_replaced_table(
    test_db_session, admin_auth_header
) -> None:
    """The replaced rows stay in the previous-version table, hidden and unregisterable."""
    from app.processing.ingest.schemas import RegisterRequest
    from app.processing.ingest.service import (
        discover_unregistered_tables,
        register_existing_table,
    )

    session = test_db_session
    admin_id, dataset = await _seed(session)
    previous = previous_version_table(dataset.table_name, dataset.id, 1)
    try:
        await _replace(session, dataset, admin_id, ["paris", "london"])

        assert await _names(session, dataset.table_name) == ["London", "Paris"]
        assert await _names(session, previous) == ["New York"]
        row = await _dataset_row(session, dataset.id)
        assert row.current_version == 2
        assert row.previous_version_number == 1
        assert row.previous_version_bytes > 0
        assert row.previous_version_retained_at is not None

        found = {
            table.table_name
            for table in await discover_unregistered_tables(session, limit=5000)
        }
        assert previous not in found
        matched = await session.scalar(
            text("SELECT :name ~ :pattern"),
            {"name": previous, "pattern": PREVIOUS_VERSION_NAME_PATTERN},
        )
        assert matched is True

        with pytest.raises(ValueError, match="previous version"):
            await register_existing_table(
                session,
                RegisterRequest(table_name=previous, title="Kept"),
                SimpleNamespace(id=admin_id),
            )
    finally:
        await _cleanup(session, dataset)


async def test_a_restore_publishes_the_previous_version(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The restore republishes version 1 as version 3 and keeps version 2 restorable."""
    from app.platform.refresh.execution import (
        RefreshAdmissionRequest,
        ScheduledRefreshHeld,
        prepare_admitted_refresh,
        release_scheduled_refresh_hold,
    )

    session = test_db_session
    admin_id, dataset = await _seed(session)
    previous = previous_version_table(dataset.table_name, dataset.id, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris", "london"])
        tiles_before = (await _dataset_row(session, dataset.id)).tile_cache_version

        admitted = await _restore(
            client,
            admin_auth_header,
            session,
            dataset,
            1,
            # Leaves the job's follow-up record as the terminal commit wrote it.
            **{"app.processing.ingest.publication.run_publish_followups": AsyncMock()},
        )

        assert await _names(session, dataset.table_name) == ["New York"]
        assert await _names(session, previous) == ["London", "Paris"]
        assert await _kept(session, dataset.id) == {2: previous}
        row = await _dataset_row(session, dataset.id)
        assert row.current_version == 3
        assert row.previous_version_number == 2
        assert row.tile_cache_version > tiles_before
        assert row.scheduled_refresh_hold == "restored"

        version = (
            await session.execute(
                text(
                    "SELECT restored_from_version, feature_count "
                    "FROM catalog.dataset_versions "
                    "WHERE dataset_id = :id AND version_number = 3"
                ),
                {"id": dataset.id},
            )
        ).one()
        assert version.restored_from_version == 1
        assert version.feature_count == 1

        run = (
            await session.execute(
                text(
                    "SELECT origin_kind, status FROM catalog.dataset_refresh_runs "
                    "WHERE id = :id"
                ),
                {"id": admitted["run_id"]},
            )
        ).one()
        assert (run.origin_kind, run.status) == ("restore", "succeeded")
        metadata = await session.scalar(
            text("SELECT user_metadata FROM catalog.ingest_jobs WHERE id = :id"),
            {"id": admitted["job_id"]},
        )
        owed = metadata["publish_obligations"]
        assert owed["task"] == "restore_previous_version"
        assert owed["tile_cache"] == dataset.table_name

        request = RefreshAdmissionRequest(
            source_binding_fingerprint="fp",
            local_edit_baseline=None,
            origin_kind="service",
        )
        with pytest.raises(ScheduledRefreshHeld) as held:
            await prepare_admitted_refresh(
                session,
                dataset=dataset,
                actor=SimpleNamespace(id=admin_id),
                request=request,
                trigger="scheduled",
                scheduled_for=row.previous_version_retained_at,
                occurrence_key="occ",
            )
        assert held.value.reason == "restored"
        await release_scheduled_refresh_hold(session, dataset.id)
        await session.commit()
        assert (await _dataset_row(session, dataset.id)).scheduled_refresh_hold is None
    finally:
        await _cleanup(session, dataset)


async def test_a_generated_geom_4326_does_not_block_replace_and_restore(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A stored generated geom_4326 is the table's own column, not an outside dependent."""
    session = test_db_session
    admin_id, dataset = await _seed(session, generated_4326=True)
    kept_v1 = previous_version_table(dataset.table_name, dataset.id, 1)
    kept_v2 = previous_version_table(dataset.table_name, dataset.id, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris", "london"])
        assert await _names(session, dataset.table_name) == ["London", "Paris"]
        assert await _names(session, kept_v1) == ["New York"]
        # Release the reads' locks: the restore locks the live table exclusively.
        await session.commit()

        await _restore(
            client,
            admin_auth_header,
            session,
            dataset,
            1,
            # Leaves the job's follow-up record as the terminal commit wrote it.
            **{"app.processing.ingest.publication.run_publish_followups": AsyncMock()},
        )
        assert await _names(session, dataset.table_name) == ["New York"]
        assert await _names(session, kept_v2) == ["London", "Paris"]
        assert await _kept(session, dataset.id) == {2: kept_v2}
        row = await _dataset_row(session, dataset.id)
        assert row.current_version == 3
        assert row.previous_version_number == 2
        generated = await session.scalar(
            text(
                "SELECT is_generated FROM information_schema.columns "
                "WHERE table_schema = 'data' AND table_name = :t "
                "AND column_name = 'geom_4326'"
            ),
            {"t": dataset.table_name},
        )
        assert generated == "ALWAYS"
    finally:
        await _cleanup(session, dataset)


async def test_three_cycles_keep_the_index_and_key_names(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Replace, replace, restore: each table keeps its own key name and the live one its GIST index."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    table = dataset.table_name
    previous = previous_version_table(table, dataset.id, 3)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _replace(session, dataset, admin_id, ["london"])
        await _restore(client, admin_auth_header, session, dataset, 2)

        assert await _names(session, table) == ["Paris"]
        assert await _names(session, previous) == ["London"]
        original = previous_version_table(table, dataset.id, 1)
        assert await _kept(session, dataset.id) == {3: previous, 1: original}
        assert await _names(session, original) == ["New York"]
        keys = dict(
            (
                await session.execute(
                    text(
                        "SELECT c.relname, con.conname FROM pg_constraint con "
                        "JOIN pg_class c ON c.oid = con.conrelid "
                        "WHERE con.contype = 'p' AND c.relname IN (:live, :prev)"
                    ),
                    {"live": table, "prev": previous},
                )
            ).all()
        )
        assert keys == {table: f"{table}_pkey", previous: f"{previous[:58]}_pkey"}
        gist = await session.scalar(
            text(
                "SELECT count(*) FROM pg_indexes WHERE schemaname = 'data' "
                "AND tablename = :t AND indexdef LIKE '%USING gist (geom_4326)%'"
            ),
            {"t": table},
        )
        assert gist >= 1
    finally:
        await _cleanup(session, dataset)


async def test_dropping_the_previous_version(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A stale version or an active run refuses the drop; otherwise the table goes."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    previous = previous_version_table(dataset.table_name, dataset.id, 1)
    url = f"/api/datasets/{dataset.id}/previous-version"
    try:
        await _replace(session, dataset, admin_id, ["paris"])

        stale = await client.delete(
            url, params={"expected_version_number": 7}, headers=admin_auth_header
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"]["code"] == "previous_version_changed"

        job = await _queue(
            session, dataset, admin_id, origin_kind="upload", metadata={}
        )
        busy = await client.delete(
            url, params={"expected_version_number": 1}, headers=admin_auth_header
        )
        assert busy.status_code == 409, busy.text
        assert busy.json()["detail"]["code"] == "dataset_busy"
        assert await _relation_exists(session, previous)
        await session.execute(
            text(
                "UPDATE catalog.dataset_refresh_runs SET status = 'cancelled' "
                "WHERE ingest_job_id = :id"
            ),
            {"id": job.id},
        )
        await session.commit()

        dropped = await client.delete(
            url, params={"expected_version_number": 1}, headers=admin_auth_header
        )
        assert dropped.status_code == 204, dropped.text
        assert not await _relation_exists(session, previous)
        row = await _dataset_row(session, dataset.id)
        assert row.previous_version_number is None
        assert row.previous_version_bytes is None

        gone = await client.delete(
            url, params={"expected_version_number": 1}, headers=admin_auth_header
        )
        assert gone.status_code == 404
        assert gone.json()["detail"]["code"] == "no_previous_version"
    finally:
        await _cleanup(session, dataset)


async def test_deleting_the_dataset_drops_its_previous_version(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """No previous-version relation outlives its dataset."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    previous = previous_version_table(dataset.table_name, dataset.id, 1)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        assert await _relation_exists(session, previous)

        deleted = await client.request(
            "DELETE",
            f"/api/datasets/{dataset.id}",
            json={"confirm_title": "Test Dataset"},
            headers=admin_auth_header,
        )
        assert deleted.status_code == 204, deleted.text
        assert not await _relation_exists(session, previous)
    finally:
        await _cleanup(session, dataset)


@pytest.mark.parametrize(
    ("visibility", "expected"), [("public", 403), ("private", 404)]
)
async def test_a_non_writer_can_neither_restore_nor_drop(
    client: AsyncClient,
    test_db_session,
    editor_auth_header,
    visibility: str,
    expected: int,
) -> None:
    """An editor who does not own the dataset is refused, and nothing is admitted."""
    session = test_db_session
    _, dataset = await _seed(session, visibility=visibility)
    await _mark_kept(
        session,
        dataset.id,
        1,
        previous_version_table(dataset.table_name, dataset.id, 1),
    )
    await session.commit()
    try:
        restore = await client.post(
            f"/api/datasets/{dataset.id}/previous-version/restore",
            json={"expected_version_number": 1},
            headers=editor_auth_header,
        )
        drop = await client.delete(
            f"/api/datasets/{dataset.id}/previous-version",
            params={"expected_version_number": 1},
            headers=editor_auth_header,
        )
        assert (restore.status_code, drop.status_code) == (expected, expected)
        runs = await session.scalar(
            text(
                "SELECT count(*) FROM catalog.dataset_refresh_runs WHERE dataset_id = :id"
            ),
            {"id": dataset.id},
        )
        assert runs == 0
    finally:
        await _cleanup(session, dataset)


async def test_restore_admission_refusals(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """No previous version, a raster, a stale version and an active run are each refused."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    url = f"/api/datasets/{dataset.id}/previous-version/restore"
    try:
        none = await client.post(
            url, json={"expected_version_number": 1}, headers=admin_auth_header
        )
        assert none.status_code == 404, none.text
        assert none.json()["detail"]["code"] == "no_previous_version"

        await _replace(session, dataset, admin_id, ["paris"])
        stale = await client.post(
            url, json={"expected_version_number": 5}, headers=admin_auth_header
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"]["code"] == "previous_version_changed"

        await _queue(session, dataset, admin_id, origin_kind="upload", metadata={})
        busy = await client.post(
            url, json={"expected_version_number": 1}, headers=admin_auth_header
        )
        assert busy.status_code == 409, busy.text
        assert busy.json()["detail"]["code"] == "dataset_busy"

        raster = await create_raster_dataset(session, created_by=admin_id)
        not_vector = await client.post(
            f"/api/datasets/{raster.id}/previous-version/restore",
            json={"expected_version_number": 1},
            headers=admin_auth_header,
        )
        assert not_vector.status_code == 422, not_vector.text
        assert not_vector.json()["detail"]["code"] == "restore_not_applicable"
    finally:
        await _cleanup(session, dataset)


async def test_the_detail_and_versions_name_the_previous_version(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The dataset detail summarizes the previous version and the history names a restore's source."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        await _replace(session, dataset, admin_id, ["paris", "london"])
        await _replace(session, dataset, admin_id, ["paris"])

        detail = await client.get(
            f"/api/datasets/{dataset.id}", headers=admin_auth_header
        )
        assert detail.status_code == 200, detail.text
        summary = detail.json()["previous_version"]
        assert summary["version_number"] == 2
        assert summary["feature_count"] == 2
        assert summary["size_bytes"] > 0

        await _restore(client, admin_auth_header, session, dataset, 2)
        versions = await client.get(
            f"/api/datasets/{dataset.id}/versions/", headers=admin_auth_header
        )
        restored = {
            v["version_number"]: v["restored_from_version"]
            for v in versions.json()["versions"]
        }
        assert restored == {1: None, 2: None, 3: None, 4: 2}
    finally:
        await _cleanup(session, dataset)


async def _admission_waits_on_a_lock(observer) -> bool:
    waiting = await observer.scalar(
        text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND state = 'active' AND wait_event_type = 'Lock'"
        )
    )
    # Activity is snapshotted per transaction, so each poll needs a new one.
    await observer.rollback()
    return waiting > 0


async def test_a_scheduled_admission_waiting_on_a_restore_sees_its_hold(
    test_db_session,
) -> None:
    """An admission that read no hold before a restore committed refuses once the run is reserved."""
    import asyncio

    import app.core.db as db_module
    from app.platform.refresh.execution import (
        RefreshAdmissionRequest,
        ScheduledRefreshHeld,
        prepare_admitted_refresh,
    )

    assert db_module.engine.url.database.startswith("geolens_test")
    session = test_db_session
    admin_id, dataset = await _seed(session)
    restore_job = await _queue(
        session, dataset, admin_id, origin_kind="restore", metadata={"refresh": True}
    )
    await session.execute(
        text(
            "UPDATE catalog.dataset_refresh_runs SET status = 'running' "
            "WHERE ingest_job_id = :id"
        ),
        {"id": restore_job.id},
    )
    await session.commit()

    publication = db_module.async_session()
    admission = db_module.async_session()
    observer = db_module.async_session()
    scheduler = None
    try:
        # The restore's publishing transaction, as the seam leaves it before
        # its commit: the dataset row held, the hold set, the run ended.
        await publication.execute(
            text("SELECT 1 FROM catalog.datasets WHERE id = :id FOR UPDATE"),
            {"id": dataset.id},
        )
        await publication.execute(
            text(
                "UPDATE catalog.datasets SET scheduled_refresh_hold = 'restored' "
                "WHERE id = :id"
            ),
            {"id": dataset.id},
        )
        await publication.execute(
            text(
                "UPDATE catalog.dataset_refresh_runs SET status = 'succeeded', "
                "finished_at = now() WHERE ingest_job_id = :id"
            ),
            {"id": restore_job.id},
        )

        async def _admit():
            try:
                return await prepare_admitted_refresh(
                    admission,
                    dataset=dataset,
                    actor=SimpleNamespace(id=admin_id),
                    request=RefreshAdmissionRequest(
                        source_binding_fingerprint="fp",
                        local_edit_baseline=None,
                        origin_kind="service",
                    ),
                    trigger="scheduled",
                    scheduled_for=datetime.now(timezone.utc),
                    occurrence_key=f"occ-{uuid.uuid4().hex}",
                )
            finally:
                await admission.commit()

        scheduler = asyncio.create_task(_admit())
        for _ in range(200):
            if await _admission_waits_on_a_lock(observer):
                break
            assert not scheduler.done(), "the admission did not wait on the restore"
            # test-wait: poll interval until the admission waits on the restore
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the admission never waited on the restore")
        await publication.commit()

        with pytest.raises(ScheduledRefreshHeld):
            await asyncio.wait_for(scheduler, timeout=30)

        pending = await session.scalar(
            text(
                "SELECT count(*) FROM catalog.dataset_refresh_runs "
                "WHERE dataset_id = :id AND status IN ('pending', 'running')"
            ),
            {"id": dataset.id},
        )
        jobs = await session.scalar(
            text("SELECT count(*) FROM catalog.ingest_jobs WHERE dataset_id = :id"),
            {"id": dataset.id},
        )
        assert (pending, jobs) == (0, 1)
    finally:
        if scheduler is not None and not scheduler.done():
            scheduler.cancel()
        for opened in (publication, admission, observer):
            await opened.rollback()
            await opened.close()
        await _cleanup(session, dataset)


async def test_a_held_dataset_refuses_an_admitted_scheduled_run_at_execution(
    test_db_session,
) -> None:
    """A scheduled run already admitted fails before its task runs once the dataset is held."""
    from app.platform.refresh.execution import execute_admitted_refresh
    from tests.test_scheduled_refresh_execution import _scheduled_run

    session = test_db_session
    run, job = await _scheduled_run(session)
    run_id, job_id, key = run.id, job.id, run.execution_key
    await session.execute(
        text(
            "UPDATE catalog.datasets SET scheduled_refresh_hold = 'restored' "
            "WHERE id = :id"
        ),
        {"id": run.dataset_id},
    )
    await session.commit()

    task = AsyncMock()
    with patch(
        "app.platform.extensions.get_catalog_port",
        return_value=SimpleNamespace(
            verified_refresh_service_task=lambda: SimpleNamespace(func=task)
        ),
    ):
        result = await execute_admitted_refresh(job_id, str(key))

    assert result.status == "rejected"
    task.assert_not_called()
    settled = (
        await session.execute(
            text(
                "SELECT r.status, r.error_code, j.status AS job_status "
                "FROM catalog.dataset_refresh_runs r "
                "JOIN catalog.ingest_jobs j ON j.id = r.ingest_job_id WHERE r.id = :id"
            ),
            {"id": run_id},
        )
    ).one()
    assert (settled.status, settled.error_code, settled.job_status) == (
        "failed",
        "scheduled_refresh_held",
        "failed",
    )


async def _squat(session, victim) -> SimpleNamespace:
    """Another dataset whose own table has the victim's previous-version name."""
    admin_id = await get_user_id(session, "admin")
    name = previous_version_table(victim.table_name, victim.id, 1)
    squatter = await create_dataset(
        session, created_by=admin_id, name="Squatter", table_name=name
    )
    await session.execute(
        text(f'CREATE TABLE "data"."{name}" (gid serial PRIMARY KEY, name text)')
    )
    await session.execute(text(f'INSERT INTO "data"."{name}" (name) VALUES (\'Mine\')'))
    await session.commit()
    return SimpleNamespace(id=squatter.id, table_name=name)


async def test_a_replacement_leaves_another_datasets_table_under_the_reserved_name(
    test_db_session,
) -> None:
    """A dataset holding the previous-version name keeps its table, and the replacement publishes nothing."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    squatter = await _squat(session, dataset)
    try:
        from app.processing.ingest.previous_version import PreviousVersionNameTaken

        with pytest.raises(PreviousVersionNameTaken):
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _names(session, squatter.table_name) == ["Mine"]
        assert await _names(session, dataset.table_name) == ["New York"]
        row = await _dataset_row(session, dataset.id)
        assert (row.current_version, row.previous_version_number) == (1, None)
    finally:
        await _cleanup(session, dataset)


async def test_deleting_a_dataset_leaves_another_datasets_table_under_the_reserved_name(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Dataset delete drops only a previous version the dataset recorded."""
    session = test_db_session
    _, dataset = await _seed(session)
    squatter = await _squat(session, dataset)
    try:
        deleted = await client.request(
            "DELETE",
            f"/api/datasets/{dataset.id}",
            json={"confirm_title": "Test Dataset"},
            headers=admin_auth_header,
        )
        assert deleted.status_code == 204, deleted.text
        assert await _names(session, squatter.table_name) == ["Mine"]
    finally:
        await _cleanup(session, dataset)


@pytest.mark.parametrize("shape", ["previous", "staging"])
async def test_generated_table_names_avoid_derived_shapes(
    test_db_session, shape
) -> None:
    """A title shaped like a previous-version or staging name gets a name of neither shape."""
    from app.platform.jobs.heartbeat import is_attempt_scoped_staging_table
    from app.processing.ingest.service import generate_table_name

    title = f"roads_{shape}_{uuid.uuid4().hex}"
    name, warning = await generate_table_name(title, test_db_session)

    assert not is_previous_version_table(name)
    assert not is_attempt_scoped_staging_table(name)
    assert warning is not None


async def test_repeated_restores_keep_each_versions_own_freshness(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Restoring data back and forth reinstates the freshness each copy had when it was kept."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    original = datetime(2001, 1, 1, tzinfo=timezone.utc)
    await session.execute(
        text("UPDATE catalog.datasets SET last_refreshed_at = :at WHERE id = :id"),
        {"at": original, "id": dataset.id},
    )
    await session.commit()

    async def _freshness():
        return await session.scalar(
            text("SELECT last_refreshed_at FROM catalog.datasets WHERE id = :id"),
            {"id": dataset.id},
        )

    try:
        await _replace(session, dataset, admin_id, ["paris"])
        replaced = await _freshness()
        assert replaced > original

        await _restore(client, admin_auth_header, session, dataset, 1)
        assert await _freshness() == original
        await _restore(client, admin_auth_header, session, dataset, 2)
        assert await _freshness() == replaced
        await _restore(client, admin_auth_header, session, dataset, 3)
        assert await _freshness() == original
        assert await _names(session, dataset.table_name) == ["New York"]
    finally:
        await _cleanup(session, dataset)


async def test_a_delete_waiting_on_a_first_replacement_drops_what_it_kept(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A delete that waited for a replacement's commit drops the previous version that replacement kept."""
    import asyncio

    import app.core.db as db_module

    assert db_module.engine.url.database.startswith("geolens_test")
    session = test_db_session
    admin_id, dataset = await _seed(session)
    previous = previous_version_table(dataset.table_name, dataset.id, 1)
    job = IngestJob(
        dataset_id=dataset.id,
        status="running",
        attempt_id=uuid.uuid4(),
        created_by=admin_id,
        user_metadata={"reupload": True, "dataset_id": str(dataset.id)},
    )
    session.add(job)
    await session.commit()
    job_id = job.id

    publication = db_module.async_session()
    observer = db_module.async_session()
    deleting = None
    try:
        # A first replacement's publishing transaction before its commit: its
        # job row held, the replaced table kept, the dataset row stamped.
        await publication.execute(
            text("SELECT 1 FROM catalog.ingest_jobs WHERE id = :id FOR UPDATE"),
            {"id": job_id},
        )
        await publication.execute(text(f'CREATE TABLE "data"."{previous}" (gid int)'))
        await _mark_kept(publication, dataset.id, 1, previous)

        deleting = asyncio.create_task(
            client.request(
                "DELETE",
                f"/api/datasets/{dataset.id}",
                json={"confirm_title": "Test Dataset"},
                headers=admin_auth_header,
            )
        )
        for _ in range(200):
            if await _admission_waits_on_a_lock(observer):
                break
            assert not deleting.done(), "the delete did not wait on the job row"
            # test-wait: poll interval until the delete waits on the job row
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the delete never waited on the replacement")
        await publication.commit()

        deleted = await asyncio.wait_for(deleting, timeout=30)
        assert deleted.status_code == 204, deleted.text
        assert not await _relation_exists(session, previous)
    finally:
        if deleting is not None and not deleting.done():
            deleting.cancel()
        for opened in (publication, observer):
            await opened.rollback()
            await opened.close()
        await _cleanup(session, dataset)


async def _view_over(session, table: str) -> str:
    view = f"view_{uuid.uuid4().hex[:10]}"
    await session.execute(
        text(f'CREATE VIEW "data"."{view}" AS SELECT gid, name FROM "data"."{table}"')
    )
    await session.commit()
    return view


async def _drop_view(session, view: str) -> None:
    await session.rollback()
    await session.execute(text(f'DROP VIEW IF EXISTS "data"."{view}"'))
    await session.commit()


async def test_a_view_over_the_live_table_refuses_the_replacement(
    test_db_session,
) -> None:
    """A replacement refuses while a view reads the live table, naming the view and leaving both as they were."""
    from app.processing.ingest.previous_version import DependentRelationsBlockSwap

    session = test_db_session
    admin_id, dataset = await _seed(session)
    view = await _view_over(session, dataset.table_name)
    previous = previous_version_table(dataset.table_name, dataset.id, 1)
    try:
        with pytest.raises(DependentRelationsBlockSwap, match=view):
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _names(session, dataset.table_name) == ["New York"]
        assert await _names(session, view) == ["New York"]
        assert not await _relation_exists(session, previous)
        row = await _dataset_row(session, dataset.id)
        assert (row.current_version, row.previous_version_number) == (1, None)
    finally:
        await _drop_view(session, view)
        await _cleanup(session, dataset)


async def test_a_view_over_the_live_table_refuses_a_restore(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A restore refuses while a view reads the live table, leaving the live data in place."""
    from app.processing.ingest.previous_version import DependentRelationsBlockSwap

    session = test_db_session
    admin_id, dataset = await _seed(session)
    view = None
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        view = await _view_over(session, dataset.table_name)

        with pytest.raises(DependentRelationsBlockSwap, match=view):
            await _restore(client, admin_auth_header, session, dataset, 1)

        assert await _names(session, dataset.table_name) == ["Paris"]
        assert await _names(session, view) == ["Paris"]
        assert (await _dataset_row(session, dataset.id)).current_version == 2
    finally:
        if view is not None:
            await _drop_view(session, view)
        await _cleanup(session, dataset)


async def test_a_view_over_the_previous_version_refuses_its_drop(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Dropping the previous version answers 409 naming the view that reads it, and keeps the table."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    previous = previous_version_table(dataset.table_name, dataset.id, 1)
    view = None
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        view = await _view_over(session, previous)

        refused = await client.delete(
            f"/api/datasets/{dataset.id}/previous-version",
            params={"expected_version_number": 1},
            headers=admin_auth_header,
        )
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "previous_version_in_use"
        assert view in detail["message"]
        assert await _names(session, previous) == ["New York"]
    finally:
        if view is not None:
            await _drop_view(session, view)
        await _cleanup(session, dataset)


async def _partition_live(session, table: str) -> str:
    """Rebuild the seeded live table as a partitioned one holding New York; returns its partition."""
    child = f"{table}_p0"
    await session.execute(text(f'DROP TABLE "data"."{table}"'))
    await session.execute(
        text(
            f'CREATE TABLE "data"."{table}" (gid int NOT NULL, '
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), name text, "
            "PRIMARY KEY (gid)) PARTITION BY RANGE (gid)"
        )
    )
    await session.execute(
        text(
            f'CREATE TABLE "data"."{child}" PARTITION OF "data"."{table}" '
            "FOR VALUES FROM (0) TO (1000)"
        )
    )
    await session.execute(
        text(
            f'INSERT INTO "data"."{table}" (gid, geom, geom_4326, name) VALUES '
            "(1, ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), "
            "ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), 'New York')"
        )
    )
    await session.commit()
    return child


async def test_a_view_over_a_partition_of_the_live_table_refuses_the_replacement(
    test_db_session,
) -> None:
    """A view reading a partition under the live table blocks the swap like one over the table."""
    from app.processing.ingest.previous_version import DependentRelationsBlockSwap

    session = test_db_session
    admin_id, dataset = await _seed(session)
    table = dataset.table_name
    child = await _partition_live(session, table)
    view = await _view_over(session, child)
    try:
        with pytest.raises(DependentRelationsBlockSwap, match=view):
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _names(session, table) == ["New York"]
        assert await _names(session, view) == ["New York"]
    finally:
        await _drop_view(session, view)
        await _cleanup(session, dataset)


async def test_a_replacement_does_not_keep_a_partitioned_table(test_db_session) -> None:
    """A partitioned live table is dropped as before, so no partition outlives it under its own name."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    child = await _partition_live(session, dataset.table_name)
    try:
        await _replace(session, dataset, admin_id, ["paris"])

        assert await _names(session, dataset.table_name) == ["Paris"]
        assert not await _relation_exists(
            session, previous_version_table(dataset.table_name, dataset.id, 1)
        )
        assert not await _relation_exists(session, child)
        assert (await _dataset_row(session, dataset.id)).previous_version_number is None
    finally:
        await _cleanup(session, dataset)


async def test_restoring_an_empty_generic_layer_keeps_it_open_to_any_geometry(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """An empty generic table restored over typed data takes no type from the data it replaced."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = f"prev2590_{uuid.uuid4().hex[:10]}"
    created = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        geometry_type="GEOMETRY",
        feature_count=0,
        column_info=[{"name": "name", "type": "text"}],
    )
    dataset = SimpleNamespace(id=created.id, table_name=table)
    await session.execute(
        text(
            f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, '
            "geom geometry(Geometry, 4326), geom_4326 geometry(Geometry, 4326), "
            "name text)"
        )
    )
    await session.commit()
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1)

        assert (
            await session.scalar(
                text("SELECT geometry_type FROM catalog.datasets WHERE id = :id"),
                {"id": dataset.id},
            )
        ) == "GEOMETRY"
        line = await client.post(
            f"/api/datasets/{dataset.id}/features/",
            json={
                "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
                "properties": {"name": "Road"},
            },
            headers=admin_auth_header,
        )
        assert line.status_code == 201, line.text
    finally:
        await _cleanup(session, dataset)


async def test_a_routine_reading_the_live_table_refuses_the_replacement(
    test_db_session,
) -> None:
    """A SQL-standard routine over the live table blocks the swap, naming the routine."""
    from app.processing.ingest.previous_version import DependentRelationsBlockSwap

    session = test_db_session
    admin_id, dataset = await _seed(session)
    routine = f"count_{uuid.uuid4().hex[:10]}"
    await session.execute(
        text(
            f'CREATE FUNCTION "data"."{routine}"() RETURNS bigint LANGUAGE sql '
            f'BEGIN ATOMIC SELECT count(*) FROM "data"."{dataset.table_name}"; END'
        )
    )
    await session.commit()
    try:
        with pytest.raises(DependentRelationsBlockSwap, match=routine):
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _names(session, dataset.table_name) == ["New York"]
    finally:
        await session.rollback()
        await session.execute(text(f'DROP FUNCTION IF EXISTS "data"."{routine}"()'))
        await session.commit()
        await _cleanup(session, dataset)


async def test_a_policy_reading_the_live_table_refuses_the_replacement(
    test_db_session,
) -> None:
    """A row-security policy elsewhere that reads the live table blocks the swap, naming the policy."""
    from app.processing.ingest.previous_version import DependentRelationsBlockSwap

    session = test_db_session
    admin_id, dataset = await _seed(session)
    other = f"grants_{uuid.uuid4().hex[:10]}"
    await session.execute(text(f'CREATE TABLE "data"."{other}" (gid int)'))
    await session.execute(
        text(f'ALTER TABLE "data"."{other}" ENABLE ROW LEVEL SECURITY')
    )
    await session.execute(
        text(
            f'CREATE POLICY "{other}_read" ON "data"."{other}" USING '
            f'(gid IN (SELECT gid FROM "data"."{dataset.table_name}"))'
        )
    )
    await session.commit()
    try:
        with pytest.raises(DependentRelationsBlockSwap, match=f"{other}_read"):
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _names(session, dataset.table_name) == ["New York"]
    finally:
        await session.rollback()
        await session.execute(text(f'DROP TABLE IF EXISTS "data"."{other}"'))
        await session.commit()
        await _cleanup(session, dataset)


async def test_a_routine_returning_the_row_type_refuses_the_replacement(
    test_db_session,
) -> None:
    """A routine typed by the live table's row type blocks the swap, naming the routine."""
    from app.processing.ingest.previous_version import DependentRelationsBlockSwap

    session = test_db_session
    admin_id, dataset = await _seed(session)
    routine = f"rows_{uuid.uuid4().hex[:10]}"
    table = f'"data"."{dataset.table_name}"'
    await session.execute(
        text(
            f'CREATE FUNCTION "data"."{routine}"() RETURNS SETOF {table} '
            f"LANGUAGE sql AS 'SELECT * FROM {table}'"
        )
    )
    await session.commit()
    try:
        with pytest.raises(DependentRelationsBlockSwap, match=routine):
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _names(session, dataset.table_name) == ["New York"]
    finally:
        await session.rollback()
        await session.execute(text(f'DROP FUNCTION IF EXISTS "data"."{routine}"()'))
        await session.commit()
        await _cleanup(session, dataset)


async def test_a_restore_points_the_source_fields_at_the_kept_file(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """After a restore the dataset names the file that produced the data now live."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    await session.execute(
        text(
            "UPDATE catalog.datasets SET source_filename = 'a.geojson', "
            "origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
        ),
        {"ref": '{"kind": "upload", "filename": "a.geojson"}', "id": dataset.id},
    )
    await session.commit()
    try:
        await _replace(
            session,
            dataset,
            admin_id,
            ["paris"],
            filename="b.gpkg",
            file_hash="b" * 64,
            source_format="gpkg",
        )
        await _replace(
            session,
            dataset,
            admin_id,
            ["london"],
            filename="c.geojson",
            file_hash="c" * 64,
        )

        await _restore(client, admin_auth_header, session, dataset, 2)

        row = (
            await session.execute(
                text(
                    "SELECT source_filename, source_format, origin_ref FROM catalog.datasets "
                    "WHERE id = :id"
                ),
                {"id": dataset.id},
            )
        ).one()
        assert row.source_filename == "b.gpkg"
        assert row.source_format == "gpkg"
        assert row.origin_ref == {
            "kind": "upload",
            "filename": "b.gpkg",
            "file_hash": "b" * 64,
        }
    finally:
        await _cleanup(session, dataset)


async def test_a_restore_of_service_data_leaves_the_upload_binding_alone(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A kept version that came from a service is not described by upload fields."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    await session.execute(
        text(
            "UPDATE catalog.datasets SET source_format = 'wfs', "
            "source_filename = 'roads' WHERE id = :id"
        ),
        {"id": dataset.id},
    )
    await session.commit()
    try:
        await _replace(
            session,
            dataset,
            admin_id,
            ["paris"],
            filename="b.gpkg",
            source_format="gpkg",
        )
        await session.execute(
            text(
                "UPDATE catalog.dataset_versions SET source_format = 'wfs', "
                "source_filename = 'roads' "
                "WHERE dataset_id = :id AND version_number = 2"
            ),
            {"id": dataset.id},
        )
        await session.commit()
        await _replace(
            session,
            dataset,
            admin_id,
            ["london"],
            filename="c.gpkg",
            source_format="gpkg",
        )

        await _restore(client, admin_auth_header, session, dataset, 2)

        row = (
            await session.execute(
                text(
                    "SELECT source_filename, source_format FROM catalog.datasets "
                    "WHERE id = :id"
                ),
                {"id": dataset.id},
            )
        ).one()
        assert (row.source_filename, row.source_format) == ("c.gpkg", "gpkg")
    finally:
        await _cleanup(session, dataset)


async def test_a_restore_of_an_upload_replaces_a_service_binding(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The kept upload's file, not the service that replaced it, is what the dataset names."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        await _replace(
            session,
            dataset,
            admin_id,
            ["paris"],
            filename="b.gpkg",
            source_format="gpkg",
        )
        await _replace(session, dataset, admin_id, ["london"], filename="c.gpkg")
        await session.execute(
            text(
                "UPDATE catalog.datasets SET source_format = 'wfs', "
                "source_filename = 'roads', "
                "origin_uri = 'https://svc.example/wfs', "
                "origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
            ),
            {
                "ref": '{"kind": "service", "service_type": "wfs", '
                '"url": "https://svc.example/wfs"}',
                "id": dataset.id,
            },
        )
        await session.commit()

        await _restore(client, admin_auth_header, session, dataset, 2)

        row = (
            await session.execute(
                text(
                    "SELECT source_filename, source_format, origin_uri, origin_ref "
                    "FROM catalog.datasets WHERE id = :id"
                ),
                {"id": dataset.id},
            )
        ).one()
        assert (row.source_filename, row.source_format) == ("b.gpkg", "gpkg")
        assert row.origin_uri is None
        assert row.origin_ref["kind"] == "upload"
    finally:
        await _cleanup(session, dataset)


async def _source_row(session, dataset_id):
    return (
        await session.execute(
            text(
                "SELECT source_filename, source_format, original_srid, origin_ref, "
                "is_3d, n_dims FROM catalog.datasets WHERE id = :id"
            ),
            {"id": dataset_id},
        )
    ).one()


async def test_restoring_the_first_import_reinstates_its_source_and_crs(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Version 1 comes back with the file, format, hash and source CRS it was imported from."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    await session.execute(
        text(
            "UPDATE catalog.datasets SET source_filename = 'a.gpkg', "
            "source_format = 'gpkg', original_srid = 2263, "
            "origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
        ),
        {
            "ref": '{"kind": "upload", "filename": "a.gpkg", "file_hash": "'
            + "a" * 64
            + '"}',
            "id": dataset.id,
        },
    )
    await session.commit()
    try:
        await _replace(
            session, dataset, admin_id, ["paris"], filename="b.geojson", srid=4326
        )
        await _restore(client, admin_auth_header, session, dataset, 1)

        row = await _source_row(session, dataset.id)
        assert (row.source_filename, row.source_format) == ("a.gpkg", "gpkg")
        assert row.original_srid == 2263
        assert row.origin_ref == {
            "kind": "upload",
            "filename": "a.gpkg",
            "file_hash": "a" * 64,
        }
        restored = (
            await session.execute(
                text(
                    "SELECT source_filename, original_srid, restored_from_version "
                    "FROM catalog.dataset_versions "
                    "WHERE dataset_id = :id AND version_number = 3"
                ),
                {"id": dataset.id},
            )
        ).one()
        assert tuple(restored) == ("a.gpkg", 2263, 1)
    finally:
        await _cleanup(session, dataset)


async def test_replace_and_restore_keep_the_portal_item_link(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The file swap and the restore each restamp the origin without dropping the item link."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    item = "b" * 32
    await session.execute(
        text(
            "UPDATE catalog.datasets SET source_filename = 'a.gpkg', "
            "source_format = 'gpkg', original_srid = 2263, "
            "origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
        ),
        {
            "ref": '{"kind": "upload", "filename": "a.gpkg", "item_id": "'
            + item
            + '"}',
            "id": dataset.id,
        },
    )
    await session.commit()
    try:
        await _replace(
            session, dataset, admin_id, ["paris"], filename="b.geojson", srid=4326
        )
        replaced = await _source_row(session, dataset.id)
        assert replaced.origin_ref["filename"] == "b.geojson"
        assert replaced.origin_ref["item_id"] == item

        await _restore(client, admin_auth_header, session, dataset, 1)

        restored = await _source_row(session, dataset.id)
        assert restored.origin_ref["filename"] == "a.gpkg"
        assert restored.origin_ref["item_id"] == item
    finally:
        await _cleanup(session, dataset)


async def test_restoring_a_replacement_reinstates_its_source_crs(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A kept replacement's source CRS replaces the CRS of the file that replaced it."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        await _replace(
            session,
            dataset,
            admin_id,
            ["paris"],
            filename="b.gpkg",
            source_format="gpkg",
            srid=2263,
        )
        await _replace(
            session, dataset, admin_id, ["london"], filename="c.geojson", srid=4326
        )
        assert (await _source_row(session, dataset.id)).original_srid == 4326

        await _restore(client, admin_auth_header, session, dataset, 2)

        assert (await _source_row(session, dataset.id)).original_srid == 2263
    finally:
        await _cleanup(session, dataset)


async def test_restoring_a_created_generic_layer_keeps_it_open_to_any_geometry(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A drawn layer restored over a file is a drawn layer again, so edits take any geometry."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = f"prev2590_{uuid.uuid4().hex[:10]}"
    created = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        geometry_type="GEOMETRY",
        source_format="created",
        source_filename=None,
        feature_count=1,
        column_info=[{"name": "name", "type": "text"}],
    )
    dataset = SimpleNamespace(id=created.id, table_name=table)
    await session.execute(
        text(
            f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, '
            "geom geometry(Geometry, 4326), geom_4326 geometry(Geometry, 4326), "
            "name text)"
        )
    )
    await session.execute(
        text(
            f'INSERT INTO "data"."{table}" (geom, geom_4326, name) VALUES '
            "(ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), "
            "ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326), 'New York')"
        )
    )
    await session.commit()
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1)

        row = await _source_row(session, dataset.id)
        assert (row.source_format, row.source_filename) == ("created", None)
        line = await client.post(
            f"/api/datasets/{dataset.id}/features/",
            json={
                "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
                "properties": {"name": "Road"},
            },
            headers=admin_auth_header,
        )
        assert line.status_code == 201, line.text
    finally:
        await _cleanup(session, dataset)


async def test_restoring_an_empty_unconstrained_table_keeps_its_dimensionality(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """With no rows or typmod to read, the kept version's recorded 3D facts come back."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = f"prev2590_{uuid.uuid4().hex[:10]}"
    created = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        geometry_type="GEOMETRY",
        feature_count=0,
        column_info=[{"name": "name", "type": "text"}],
    )
    dataset = SimpleNamespace(id=created.id, table_name=table)
    await session.execute(
        text("UPDATE catalog.datasets SET is_3d = false, n_dims = 2 WHERE id = :id"),
        {"id": dataset.id},
    )
    await session.execute(
        text(
            f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, '
            "geom geometry CONSTRAINT enforce_srid_geom CHECK (ST_SRID(geom) = 4326), "
            "geom_4326 geometry, name text)"
        )
    )
    await session.commit()
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1)

        row = await _source_row(session, dataset.id)
        assert (row.is_3d, row.n_dims) == (False, 2)
    finally:
        await _cleanup(session, dataset)


def _keeping(limit: int):
    """Patch the instance's kept-version setting to ``limit``."""
    return patch(
        "app.core.persistent_config.PREVIOUS_VERSIONS_KEPT.get_uncached",
        AsyncMock(return_value=limit),
    )


async def test_replacements_keep_three_versions_by_default_and_drop_the_oldest(
    test_db_session,
) -> None:
    """Each replacement keeps the replaced data; past three kept versions the oldest table goes."""
    session = test_db_session
    admin_id, dataset = await _seed(session)

    def table(number: int) -> str:
        return previous_version_table(dataset.table_name, dataset.id, number)

    try:
        for cities in (["paris"], ["london"], ["new_york", "paris"]):
            await _replace(session, dataset, admin_id, cities)
        assert await _kept(session, dataset.id) == {
            3: table(3),
            2: table(2),
            1: table(1),
        }
        assert await _names(session, table(1)) == ["New York"]

        await _replace(session, dataset, admin_id, ["london"])

        assert await _kept(session, dataset.id) == {
            4: table(4),
            3: table(3),
            2: table(2),
        }
        assert not await _relation_exists(session, table(1))
        assert await _names(session, table(4)) == ["New York", "Paris"]
        assert await _names(session, table(3)) == ["London"]
        assert await _names(session, table(2)) == ["Paris"]
    finally:
        await _cleanup(session, dataset)


async def test_lowering_the_setting_drops_versions_on_the_next_replacement_only(
    test_db_session,
) -> None:
    """Kept versions past a lowered setting stay until the dataset's next replacement drops them."""
    session = test_db_session
    admin_id, dataset = await _seed(session)

    def table(number: int) -> str:
        return previous_version_table(dataset.table_name, dataset.id, number)

    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _replace(session, dataset, admin_id, ["london"])
        with _keeping(1):
            assert await _kept(session, dataset.id) == {2: table(2), 1: table(1)}
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _kept(session, dataset.id) == {3: table(3)}
        assert not await _relation_exists(session, table(1))
        assert not await _relation_exists(session, table(2))
        assert await _names(session, table(3)) == ["London"]
    finally:
        await _cleanup(session, dataset)


async def _restore_version(client, headers, dataset, number: int, **patches):
    """Admit a restore of kept version ``number`` through the API, then run its task."""
    from app.processing.ingest.tasks import restore_previous_version

    deferred = AsyncMock()
    with patch(
        "app.modules.catalog.datasets.api.router_previous_version."
        "defer_async_with_tenant",
        deferred,
    ):
        response = await client.post(
            f"/api/datasets/{dataset.id}/previous-versions/{number}/restore",
            headers=headers,
        )
    if response.status_code != 202:
        return response
    with contextlib.ExitStack() as stack:
        for target, replacement in patches.items():
            stack.enter_context(patch(target, new=replacement))
        await restore_previous_version(**deferred.await_args.kwargs)
    return response


async def test_restoring_an_older_version_keeps_the_data_it_replaces(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Restoring the first version publishes it and keeps the replaced data; the other kept version stays."""
    session = test_db_session
    admin_id, dataset = await _seed(session)

    def table(number: int) -> str:
        return previous_version_table(dataset.table_name, dataset.id, number)

    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _replace(session, dataset, admin_id, ["london"])

        restored = await _restore_version(client, admin_auth_header, dataset, 1)
        assert restored.status_code == 202, restored.text

        assert await _names(session, dataset.table_name) == ["New York"]
        assert await _kept(session, dataset.id) == {3: table(3), 2: table(2)}
        assert await _names(session, table(3)) == ["London"]
        assert await _names(session, table(2)) == ["Paris"]
        assert not await _relation_exists(session, table(1))
        row = await _dataset_row(session, dataset.id)
        assert row.current_version == 4
        source = await session.scalar(
            text(
                "SELECT restored_from_version FROM catalog.dataset_versions "
                "WHERE dataset_id = :id AND version_number = 4"
            ),
            {"id": dataset.id},
        )
        assert source == 1
        await session.commit()

        again = await _restore_version(client, admin_auth_header, dataset, 3)
        assert again.status_code == 202, again.text
        assert await _names(session, dataset.table_name) == ["London"]
        assert await _kept(session, dataset.id) == {4: table(4), 2: table(2)}
        assert await _names(session, table(4)) == ["New York"]
    finally:
        await _cleanup(session, dataset)


async def test_kept_versions_by_number_refuse_what_is_not_kept(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Restore and delete answer 404 for a version the dataset does not keep; the old routes act on the newest only."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    base = f"/api/datasets/{dataset.id}"
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _replace(session, dataset, admin_id, ["london"])

        for number in (3, 7):
            missing = await _restore_version(client, admin_auth_header, dataset, number)
            assert missing.status_code == 404, missing.text
            assert missing.json()["detail"]["code"] == "no_previous_version"
            gone = await client.delete(
                f"{base}/previous-versions/{number}", headers=admin_auth_header
            )
            assert gone.status_code == 404, gone.text

        older = await client.post(
            f"{base}/previous-version/restore",
            json={"expected_version_number": 1},
            headers=admin_auth_header,
        )
        assert older.status_code == 409, older.text
        assert older.json()["detail"]["code"] == "previous_version_changed"
        older_drop = await client.delete(
            f"{base}/previous-version",
            params={"expected_version_number": 1},
            headers=admin_auth_header,
        )
        assert older_drop.status_code == 409, older_drop.text
        assert set(await _kept(session, dataset.id)) == {2, 1}
    finally:
        await _cleanup(session, dataset)


async def test_deleting_one_kept_version_leaves_the_others(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Deleting a kept version by number drops its table only, and the detail stops listing it."""
    session = test_db_session
    admin_id, dataset = await _seed(session)

    def table(number: int) -> str:
        return previous_version_table(dataset.table_name, dataset.id, number)

    try:
        for cities in (["paris"], ["london"], ["paris", "london"]):
            await _replace(session, dataset, admin_id, cities)

        detail = (
            await client.get(f"/api/datasets/{dataset.id}", headers=admin_auth_header)
        ).json()
        listed = detail["previous_versions"]
        assert [v["version_number"] for v in listed] == [3, 2, 1]
        assert [v["feature_count"] for v in listed] == [1, 1, 1]
        assert all(v["size_bytes"] > 0 and v["retained_at"] for v in listed)
        assert detail["previous_version"] == listed[0]

        dropped = await client.delete(
            f"/api/datasets/{dataset.id}/previous-versions/2",
            headers=admin_auth_header,
        )
        assert dropped.status_code == 204, dropped.text
        assert await _kept(session, dataset.id) == {3: table(3), 1: table(1)}
        assert not await _relation_exists(session, table(2))
        assert await _names(session, table(1)) == ["New York"]

        detail = (
            await client.get(f"/api/datasets/{dataset.id}", headers=admin_auth_header)
        ).json()
        assert [v["version_number"] for v in detail["previous_versions"]] == [3, 1]
    finally:
        await _cleanup(session, dataset)


async def test_deleting_the_dataset_drops_every_kept_version(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """No kept table outlives its dataset."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        for cities in (["paris"], ["london"], ["paris"]):
            await _replace(session, dataset, admin_id, cities)
        tables = list((await _kept(session, dataset.id)).values())
        assert len(tables) == 3

        deleted = await client.request(
            "DELETE",
            f"/api/datasets/{dataset.id}",
            json={"confirm_title": "Test Dataset"},
            headers=admin_auth_header,
        )
        assert deleted.status_code == 204, deleted.text
        for kept in tables:
            assert not await _relation_exists(session, kept)
    finally:
        await _cleanup(session, dataset)


async def test_admin_storage_counts_kept_versions(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The admin stats report the kept versions' size, and the total includes it."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    size = text(
        "SELECT pg_total_relation_size(to_regclass(format('data.%I', CAST(:t AS text))))"
    )
    try:
        before = (await client.get("/admin/stats/", headers=admin_auth_header)).json()
        live_before = await session.scalar(size, {"t": dataset.table_name})
        await session.commit()
        await _replace(session, dataset, admin_id, ["paris"])
        kept_bytes = (await _dataset_row(session, dataset.id)).previous_version_bytes
        live_after = await session.scalar(size, {"t": dataset.table_name})
        after = (await client.get("/admin/stats/", headers=admin_auth_header)).json()

        assert kept_bytes > 0
        assert (
            after["previous_versions_bytes"] - before["previous_versions_bytes"]
            == kept_bytes
        )
        assert after["total_storage_bytes"] - before["total_storage_bytes"] == (
            kept_bytes + live_after - live_before
        )
    finally:
        await _cleanup(session, dataset)


@pytest.mark.parametrize("value", [0, 51, 1.5])
async def test_the_setting_keeps_at_least_one_version(
    client: AsyncClient, admin_auth_header, value
) -> None:
    """The kept-version setting refuses values that would keep none or an unbounded number."""
    response = await client.put(
        "/settings/",
        json={"settings": {"previous_versions_kept": value}},
        headers=admin_auth_header,
    )
    assert response.status_code == 422, response.text


async def test_restore_at_one_kept_version_is_reversible(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Keeping one version, a restore keeps the data it replaces, so restoring again goes back."""
    session = test_db_session
    admin_id, dataset = await _seed(session)

    def table(number: int) -> str:
        return previous_version_table(dataset.table_name, dataset.id, number)

    try:
        with _keeping(1):
            await _replace(session, dataset, admin_id, ["paris"])
            assert await _kept(session, dataset.id) == {1: table(1)}
            await session.commit()

            first = await _restore_version(client, admin_auth_header, dataset, 1)
            assert first.status_code == 202, first.text
            assert await _names(session, dataset.table_name) == ["New York"]
            assert await _kept(session, dataset.id) == {2: table(2)}
            assert await _names(session, table(2)) == ["Paris"]
            await session.commit()

            back = await _restore_version(client, admin_auth_header, dataset, 2)
            assert back.status_code == 202, back.text
            assert await _names(session, dataset.table_name) == ["Paris"]
            assert await _kept(session, dataset.id) == {3: table(3)}
            assert await _names(session, table(3)) == ["New York"]
    finally:
        await _cleanup(session, dataset)


async def _claimant(session, dataset, number: int) -> tuple[str, uuid.UUID]:
    """Another dataset whose own table has the name ``dataset`` keeps ``number`` under."""
    name = previous_version_table(dataset.table_name, dataset.id, number)
    other = await create_dataset(
        session,
        created_by=await get_user_id(session, "admin"),
        name="Claimant",
        table_name=name,
    )
    await session.execute(
        text(f'CREATE TABLE "data"."{name}" (gid serial PRIMARY KEY, name text)')
    )
    await session.execute(text(f'INSERT INTO "data"."{name}" (name) VALUES (\'Mine\')'))
    await _mark_kept(session, dataset.id, number, name)
    await session.commit()
    return name, other.id


async def _drop_claimant(session, other_id) -> None:
    await session.rollback()
    await session.execute(
        text("DELETE FROM catalog.datasets WHERE id = :id"), {"id": other_id}
    )
    await session.commit()


async def test_a_replacement_leaves_a_kept_table_another_dataset_claims(
    test_db_session,
) -> None:
    """Past the limit, a kept name another dataset uses as its own table is forgotten, not dropped."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    name, other_id = await _claimant(session, dataset, 0)
    try:
        with _keeping(1):
            await _replace(session, dataset, admin_id, ["paris"])
        assert await _names(session, name) == ["Mine"]
        assert 0 not in await _kept(session, dataset.id)
    finally:
        await _drop_claimant(session, other_id)
        await _cleanup(session, dataset)


@pytest.mark.parametrize("via", ["dataset_delete", "version_delete"])
async def test_drops_leave_a_kept_name_another_dataset_claims(
    client: AsyncClient, test_db_session, admin_auth_header, via
) -> None:
    """Deleting the dataset or the kept version leaves another dataset's table under that name."""
    session = test_db_session
    _, dataset = await _seed(session)
    name, other_id = await _claimant(session, dataset, 1)
    try:
        if via == "dataset_delete":
            response = await client.request(
                "DELETE",
                f"/api/datasets/{dataset.id}",
                json={"confirm_title": "Test Dataset"},
                headers=admin_auth_header,
            )
        else:
            response = await client.delete(
                f"/api/datasets/{dataset.id}/previous-versions/1",
                headers=admin_auth_header,
            )
        assert response.status_code == 204, response.text
        assert await _names(session, name) == ["Mine"]
    finally:
        await _drop_claimant(session, other_id)
        await _cleanup(session, dataset)


@pytest.mark.parametrize(
    ("visibility", "expected"), [("public", 403), ("private", 404)]
)
async def test_numbered_routes_refuse_a_non_writer(
    client: AsyncClient,
    test_db_session,
    editor_auth_header,
    visibility: str,
    expected: int,
) -> None:
    """An editor who does not own the dataset can neither restore nor delete a kept version by number."""
    session = test_db_session
    _, dataset = await _seed(session, visibility=visibility)
    kept = previous_version_table(dataset.table_name, dataset.id, 1)
    await session.execute(text(f'CREATE TABLE "data"."{kept}" (gid int)'))
    await _mark_kept(session, dataset.id, 1, kept)
    await session.commit()
    try:
        base = f"/api/datasets/{dataset.id}/previous-versions/1"
        restore = await client.post(f"{base}/restore", headers=editor_auth_header)
        drop = await client.delete(base, headers=editor_auth_header)
        assert (restore.status_code, drop.status_code) == (expected, expected)
        assert await _relation_exists(session, kept)
        runs = await session.scalar(
            text(
                "SELECT count(*) FROM catalog.dataset_refresh_runs WHERE dataset_id = :id"
            ),
            {"id": dataset.id},
        )
        assert runs == 0
    finally:
        await _cleanup(session, dataset)


async def test_the_detail_never_names_a_kept_table(
    client: AsyncClient, test_db_session, admin_auth_header, editor_auth_header
) -> None:
    """A reader sees kept versions by number only, never the table that keeps them."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        kept = previous_version_table(dataset.table_name, dataset.id, 1)
        detail = await client.get(
            f"/api/datasets/{dataset.id}", headers=editor_auth_header
        )
        assert detail.status_code == 200, detail.text
        assert kept not in detail.text
        assert "kept_table" not in detail.text
        versions = await client.get(
            f"/api/datasets/{dataset.id}/versions/", headers=editor_auth_header
        )
        assert kept not in versions.text
    finally:
        await _cleanup(session, dataset)


async def test_a_raised_limit_holds_at_the_very_next_replacement(
    test_db_session,
) -> None:
    """The swap reads the saved limit, so a lower value still cached elsewhere drops nothing."""
    session = test_db_session
    admin_id, dataset = await _seed(session)

    def table(number: int) -> str:
        return previous_version_table(dataset.table_name, dataset.id, number)

    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _replace(session, dataset, admin_id, ["london"])
        await session.execute(
            text(
                "INSERT INTO catalog.app_settings (key, value) "
                "VALUES ('previous_versions_kept', '{\"v\": 3}') "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            )
        )
        await session.commit()
        with patch(
            "app.core.persistent_config.PREVIOUS_VERSIONS_KEPT.get",
            AsyncMock(return_value=1),
        ):
            await _replace(session, dataset, admin_id, ["paris"])

        assert await _kept(session, dataset.id) == {
            3: table(3),
            2: table(2),
            1: table(1),
        }
    finally:
        await session.rollback()
        await session.execute(
            text(
                "DELETE FROM catalog.app_settings WHERE key = 'previous_versions_kept'"
            )
        )
        await session.commit()
        await _cleanup(session, dataset)


async def test_a_restore_clears_the_feature_id_flag(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Restoring a kept table clears the feature id flag the live relation carried."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.execute(
            text(
                "UPDATE catalog.datasets SET feature_id_issue = :issue WHERE id = :id"
            ),
            {"issue": "feature_ids_repeat", "id": dataset.id},
        )
        await session.commit()

        await _restore(
            client,
            admin_auth_header,
            session,
            dataset,
            1,
            **{"app.processing.ingest.publication.run_publish_followups": AsyncMock()},
        )

        assert await _names(session, dataset.table_name) == ["New York"]
        assert (
            await session.scalar(
                text("SELECT feature_id_issue FROM catalog.datasets WHERE id = :id"),
                {"id": dataset.id},
            )
            is None
        )
    finally:
        await _cleanup(session, dataset)


async def test_a_restored_view_is_checked_for_repeated_feature_ids(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A nonspatial view a replacement kept, restored after its gid started repeating, is flagged."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    base = f"{dataset.table_name}_base"
    await session.execute(
        text(f'ALTER TABLE "data"."{dataset.table_name}" RENAME TO "{base}"')
    )
    await session.execute(
        text(
            f'CREATE VIEW "data"."{dataset.table_name}" AS '
            f'SELECT 1 AS gid, name FROM "data"."{base}"'
        )
    )
    await session.commit()
    try:
        # A view at the live name is refused now; earlier releases kept it.
        with patch(
            "app.processing.ingest.tasks_reupload._refuse_operator_relation",
            new=AsyncMock(),
        ):
            await _replace(session, dataset, admin_id, ["paris"])
        kept = previous_version_table(dataset.table_name, dataset.id, 1)
        assert (
            await session.scalar(
                text("SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:t)"),
                {"t": f'"data"."{kept}"'},
            )
            == "v"
        )
        await session.execute(
            text(
                f'INSERT INTO "data"."{base}" (geom, geom_4326, name) SELECT geom, geom_4326, name FROM "data"."{base}"'
            )
        )
        await session.commit()

        await _restore(
            client,
            admin_auth_header,
            session,
            dataset,
            1,
            **{"app.processing.ingest.publication.run_publish_followups": AsyncMock()},
        )

        assert (
            await session.scalar(
                text("SELECT feature_id_issue FROM catalog.datasets WHERE id = :id"),
                {"id": dataset.id},
            )
            == "feature_ids_repeat"
        )
    finally:
        await session.rollback()
        await session.execute(text(f'DROP TABLE IF EXISTS "data"."{base}" CASCADE'))
        await session.commit()
        await _cleanup(session, dataset)


async def test_a_restored_table_whose_kind_cannot_be_read_stays_unflagged(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A restore whose feature id check cannot read the relation kind leaves the cleared flag cleared."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.execute(
            text(
                "UPDATE catalog.datasets SET feature_id_issue = :issue WHERE id = :id"
            ),
            {"issue": "feature_ids_repeat", "id": dataset.id},
        )
        await session.commit()

        async def _failing_lookup(session, table_name, *, schema):
            await session.execute(text("SELECT 1 / 0"))

        await _restore(
            client,
            admin_auth_header,
            session,
            dataset,
            1,
            **{
                "app.processing.ingest.publication.run_publish_followups": AsyncMock(),
                "app.processing.ingest.gid_uniqueness._relkind": _failing_lookup,
            },
        )

        assert await _names(session, dataset.table_name) == ["New York"]
        assert (
            await session.scalar(
                text("SELECT feature_id_issue FROM catalog.datasets WHERE id = :id"),
                {"id": dataset.id},
            )
            is None
        )
    finally:
        await _cleanup(session, dataset)
