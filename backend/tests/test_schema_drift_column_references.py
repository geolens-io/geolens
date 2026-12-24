"""A refresh, replace or restore that drops a column takes it out of the tile column list for good, turns off retention that read it, and joins on it read as broken."""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from app.core.config import settings
from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import Dataset, DatasetRelationship
from app.modules.catalog.features import retention
from app.platform.dataset_origin import KEEP, SourceBinding, restamp
from app.platform.refresh import verification as refresh_policy
from app.platform.retention_column import (
    RetentionColumnIdentity,
    retention_column_loss,
    retention_identity_loss,
)
from app.platform.storage.local import LocalStorageProvider
from app.processing.ingest.catalog_projection import project
from app.processing.ingest.tasks_reupload import reupload_file
from tests.factories import create_dataset, get_user_id
from tests.test_postgis_refresh_1265 import _dispatch, _execute, _reload
from tests.test_previous_version_2590 import _cleanup, _restore
from tests.test_replacement_post_commit import _seed_job_and_run

pytestmark = pytest.mark.anyio

_TWO_COLUMNS = [
    {"name": "name", "type": "text", "ordinal_position": 2, "is_nullable": True},
    {"name": "extra", "type": "text", "ordinal_position": 3, "is_nullable": True},
]


@pytest.fixture(autouse=True)
def _quiet_embedding():
    with patch("app.processing.embeddings.helpers.defer_embedding", new=AsyncMock()):
        yield


@pytest.fixture
def storage(tmp_path, monkeypatch) -> LocalStorageProvider:
    provider = LocalStorageProvider(str(tmp_path / "objects"))
    for target in (
        "app.platform.storage.get_storage",
        "app.processing.ingest.tasks_quicklook.get_storage",
        "app.processing.ingest.tasks_staging.get_storage",
    ):
        monkeypatch.setattr(target, lambda: provider, raising=True)
    return provider


@pytest.fixture
async def tables():
    """Table names to drop after the test, with their datasets' records."""
    import app.core.db as db_module

    created: list[str] = []
    yield created
    async with db_module.async_session() as cleanup:
        for table in created:
            await cleanup.execute(
                text(
                    "DELETE FROM catalog.records WHERE id IN "
                    "(SELECT record_id FROM catalog.datasets WHERE table_name = :t)"
                ),
                {"t": table},
            )
            await cleanup.execute(text(f'DROP TABLE IF EXISTS "data"."{table}"'))
        await cleanup.commit()


async def _point_table(session, table: str, columns: str, values: str) -> None:
    await session.execute(
        text(
            f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, {columns}, '
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326))"
        )
    )
    point = "ST_SetSRID(ST_MakePoint(10, 10), 4326)"
    names = ", ".join(c.split()[0] for c in columns.split(", "))
    await session.execute(
        text(
            f'INSERT INTO "data"."{table}" ({names}, geom, geom_4326) '
            f"VALUES ({values}, {point}, {point})"
        )
    )


async def _tile_columns(session, dataset_id: uuid.UUID) -> list[str] | None:
    return (await _reload(session, dataset_id)).tile_columns


@pytest.mark.usefixtures("_init_tile_pool_for_tests")
async def test_a_refresh_drop_then_readd_keeps_the_column_out_of_tiles(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tables
) -> None:
    """A refresh drops the listed column from the list, and its later return publishes nothing."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = f"ds_{uuid.uuid4().hex[:12]}"
    tables.append(table)
    await _point_table(
        session, table, "name text, extra text", "'shown_value', 'kept_value'"
    )
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        geometry_type="POINT",
        feature_count=1,
        column_info=_TWO_COLUMNS,
        source_format=None,
        source_filename=None,
    )
    dataset.tile_columns = ["name", "extra"]
    restamp(
        dataset,
        SourceBinding.postgis(table, schema="data"),
        contacted_at=None,
        refreshed_at=KEEP,
    )
    session.add(
        DatasetRelationship(
            source_dataset_id=dataset.record_id,
            target_dataset_id=dataset.record_id,
            source_column="extra",
            target_column="gid",
        )
    )
    await session.commit()

    await session.execute(text(f'ALTER TABLE "data"."{table}" DROP COLUMN extra'))
    await session.commit()
    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    assert await _tile_columns(session, dataset.id) == ["name"]
    listed = await client.get(
        f"/datasets/{dataset.id}/relationships/", headers=admin_auth_header
    )
    assert listed.status_code == 200, listed.text
    assert [r["broken"] for r in listed.json()["relationships"]] == [True]

    await session.execute(text(f'ALTER TABLE "data"."{table}" ADD COLUMN extra text'))
    await session.execute(
        text(f'UPDATE "data"."{table}" SET extra = \'returned_value\'')
    )
    await session.commit()
    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    assert await _tile_columns(session, dataset.id) == ["name"]
    tile = await client.get(f"/tiles/data.{table}/0/0/0.pbf", headers=admin_auth_header)
    assert tile.status_code == 200, tile.text
    assert b"shown_value" in tile.content
    assert b"returned_value" not in tile.content


async def test_a_refresh_does_not_publish_a_listed_name_the_catalog_never_had(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tables
) -> None:
    """A listed name missing from the stored columns stays off the list when a refresh finds that column."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = f"ds_{uuid.uuid4().hex[:12]}"
    tables.append(table)
    await _point_table(session, table, "name text, extra text", "'a', 'b'")
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        geometry_type="POINT",
        feature_count=1,
        column_info=_TWO_COLUMNS[:1],
        source_format=None,
        source_filename=None,
    )
    dataset.tile_columns = ["name", "extra"]
    restamp(
        dataset,
        SourceBinding.postgis(table, schema="data"),
        contacted_at=None,
        refreshed_at=KEEP,
    )
    await session.commit()

    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    refreshed = await _reload(session, dataset.id)
    assert [c["name"] for c in refreshed.column_info] == ["name", "extra"]
    assert refreshed.tile_columns == ["name"]


def _fake_ogr2ogr(columns: str, values: str):
    async def _stage(file_path, staging_table, db_conn_str, **kwargs):
        import app.core.db as db_module

        async with db_module.async_session() as staging:
            await _point_table(staging, staging_table, columns, values)
            await staging.commit()

    return _stage


def _reviewed(verify):
    """``verify`` as a person who reviewed the detected changes sees it."""

    def _allowed(**kwargs):
        return {**verify(**kwargs), "decision": "allowed"}

    return _allowed


async def _replace(
    session, dataset: Dataset, admin_id: uuid.UUID, columns: str, values: str
) -> None:
    """Run a file replacement whose upload stages a table with ``columns``, as reviewed."""
    upload = Path(settings.upload_staging_dir) / f"{uuid.uuid4().hex}.geojson"
    upload.write_text('{"type":"FeatureCollection","features":[]}')
    job = await _seed_job_and_run(
        session,
        dataset_id=dataset.id,
        created_by=admin_id,
        origin_kind="upload",
        source_filename=upload.name,
        file_path=str(upload),
        user_metadata={"reupload": True, "dataset_id": str(dataset.id)},
    )
    info = {
        "srid": 4326,
        "geometry_type": "Point",
        "layer_name": "update",
        "feature_count": 1,
        "columns": [
            {"name": c.split()[0], "type": "String"} for c in columns.split(", ")
        ],
    }
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "app.processing.ingest.tasks_reupload._validate_upload_file_safety",
                new=AsyncMock(),
            )
        )
        stack.enter_context(
            patch(
                "app.processing.ingest.ogr.run_ogrinfo",
                new=AsyncMock(return_value=info),
            )
        )
        stack.enter_context(
            patch(
                "app.processing.ingest.ogr.run_ogr2ogr",
                new=AsyncMock(side_effect=_fake_ogr2ogr(columns, values)),
            )
        )
        stack.enter_context(
            patch.object(
                refresh_policy,
                "verify_reviewed_replacement",
                side_effect=_reviewed(refresh_policy.verify_reviewed_replacement),
            )
        )
        await reupload_file.func(
            job_id=str(job.id),
            dataset_id=str(dataset.id),
            file_path=str(upload),
            user_id=str(admin_id),
            attempt_id=str(job.attempt_id),
        )
    status = await session.scalar(
        text("SELECT status FROM catalog.ingest_jobs WHERE id = :id"), {"id": job.id}
    )
    assert status == "complete"


async def test_a_replace_drop_then_readd_does_not_republish_the_column(
    test_db_session, storage, tables
) -> None:
    """A replace drops the listed column from the list, and a later replace bringing it back does not relist it."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = f"s2file_{uuid.uuid4().hex[:10]}"
    tables.append(table)
    await _point_table(session, table, "name text, extra text", "'a', 'b'")
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        visibility="private",
        record_type="vector_dataset",
        geometry_type="Point",
        feature_count=1,
        source_format="geojson",
        source_filename="original.geojson",
        column_info=_TWO_COLUMNS,
    )
    dataset.tile_columns = ["extra", "name"]
    await session.commit()

    await _replace(session, dataset, admin_id, "name text", "'a'")
    assert await _tile_columns(session, dataset.id) == ["name"]

    await _replace(session, dataset, admin_id, "name text, extra text", "'a', 'b'")
    assert await _tile_columns(session, dataset.id) == ["name"]


async def test_a_join_repair_takes_the_missing_column_out_of_tile_columns(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tables
) -> None:
    """A related-records read that finds its join column dropped in the database unlists it from tiles."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    columns = [
        {"name": "target_id", "type": "integer"},
        {"name": "name", "type": "text"},
    ]
    source = await create_dataset(
        session, created_by=admin_id, name="Repair Source", column_info=columns
    )
    target = await create_dataset(
        session, created_by=admin_id, name="Repair Target", column_info=columns
    )
    target.tile_columns = ["target_id", "name"]
    for ds in (source, target):
        tables.append(ds.table_name)
        await session.execute(
            text(
                f"CREATE TABLE data.{ds.table_name} "
                "(gid integer PRIMARY KEY, target_id integer, name text)"
            )
        )
    await session.execute(
        text(f"INSERT INTO data.{source.table_name} (gid, target_id) VALUES (1, 42)")
    )
    await session.commit()
    created = await client.post(
        f"/datasets/{source.id}/relationships/",
        json={
            "target_dataset_id": str(target.record_id),
            "source_column": "target_id",
            "target_column": "target_id",
        },
        headers=admin_auth_header,
    )
    assert created.status_code == 201, created.text
    await session.execute(
        text(f"ALTER TABLE data.{target.table_name} DROP COLUMN target_id")
    )
    await session.commit()

    resp = await client.get(
        f"/datasets/{source.id}/features/1/related/{created.json()['id']}/",
        headers=admin_auth_header,
    )

    assert resp.status_code == 409, resp.text
    assert await _tile_columns(session, target.id) == ["name"]


_SEEN_COLUMNS = [
    {"name": "name", "type": "text", "ordinal_position": 2, "is_nullable": True},
    {
        "name": "seen_at",
        "type": "timestamp with time zone",
        "ordinal_position": 3,
        "is_nullable": True,
    },
]
_SEEN = "name text, seen_at timestamptz"
# Far past any retention window, so a run that still read the column would delete it.
_EXPIRED_ROW = "'a', TIMESTAMPTZ '2001-01-01 00:00+00'"
_CLEARED_FOR_MISSING = {
    "retention": None,
    "retention_cleared": {
        "column": "seen_at",
        "days": 30,
        "reason": "retention_column_missing",
    },
}


@pytest.mark.parametrize(
    ("type_name", "reason"),
    [
        ("date", None),
        ("timestamp with time zone", None),
        ("timestamp without time zone", None),
        ("text", "retention_column_not_temporal"),
        ("USER-DEFINED", "retention_column_not_temporal"),
        (None, "retention_column_missing"),
    ],
    ids=["date", "timestamptz", "timestamp", "text", "user-defined", "absent"],
)
def test_retention_survives_only_on_a_date_or_timestamp_base_type(
    type_name, reason
) -> None:
    """Retention is lost exactly when its column is absent or its base type is no date or timestamp."""
    assert retention_column_loss(type_name) == reason


_STAMPED = RetentionColumnIdentity(
    table_oid=123, attnum=7, type_name="timestamp with time zone"
)


@pytest.mark.parametrize(
    ("stored", "live", "reason"),
    [
        (_STAMPED, _STAMPED, None),
        (None, _STAMPED, "retention_column_unverified"),
        (_STAMPED, None, "retention_column_missing"),
        (None, None, "retention_column_missing"),
        (
            _STAMPED,
            RetentionColumnIdentity(
                table_oid=123, attnum=9, type_name="timestamp with time zone"
            ),
            "retention_column_replaced",
        ),
        (
            _STAMPED,
            RetentionColumnIdentity(table_oid=123, attnum=7, type_name="date"),
            "retention_column_retyped",
        ),
        (
            _STAMPED,
            RetentionColumnIdentity(table_oid=123, attnum=7, type_name="text"),
            "retention_column_not_temporal",
        ),
        (
            _STAMPED,
            RetentionColumnIdentity(table_oid=123, attnum=9, type_name="text"),
            "retention_column_not_temporal",
        ),
    ],
    ids=[
        "same-column",
        "unstamped",
        "dropped",
        "unstamped-dropped",
        "recreated-same-type",
        "retyped-temporal",
        "retyped-text",
        "recreated-text",
    ],
)
def test_retention_identity_loss_judges_the_stamped_column(
    stored, live, reason
) -> None:
    assert retention_identity_loss(stored, live) == reason


async def _retention(session, dataset_id: uuid.UUID) -> tuple[str | None, int | None]:
    dataset = await _reload(session, dataset_id)
    return dataset.retention_column, dataset.retention_days


async def _retention_clears(session, dataset_id: uuid.UUID) -> list[dict]:
    """The details of each audit row saying a projection turned retention off."""
    details = await session.scalars(
        select(AuditLog.details)
        .where(AuditLog.action == "metadata.edit", AuditLog.resource_id == dataset_id)
        .order_by(AuditLog.created_at)
    )
    return [d for d in details if d and "retention_cleared" in d]


async def _row_count(session, table: str) -> int:
    count = await session.scalar(text(f'SELECT count(*) FROM "data"."{table}"'))
    # Release the read's lock: the cleanup drops the table from another session.
    await session.commit()
    return count


async def _bind_retention(session, dataset, days):
    identity = await retention.live_identity(session, dataset.table_name, "seen_at")
    assert identity is not None
    dataset.retention_column = "seen_at"
    dataset.retention_days = days
    dataset.retention_table_oid = identity.table_oid
    dataset.retention_column_attnum = identity.attnum
    dataset.retention_column_type = identity.type_name


async def _registered_with_retention(
    session,
    tables: list[str],
    *,
    seen_type: str = "timestamptz",
    stored_type: str = "timestamp with time zone",
) -> Dataset:
    """A registered point table with one expired row, kept 30 days by ``seen_at``.

    ``stored_type`` is the catalog's type for ``seen_at``, as a measurement of
    a ``seen_type`` column reads it.
    """
    admin_id = await get_user_id(session, "admin")
    table = f"ds_{uuid.uuid4().hex[:12]}"
    tables.append(table)
    await _point_table(
        session,
        table,
        f"name text, seen_at {seen_type}, extra text",
        "'a', '2001-01-01', 'b'",
    )
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        geometry_type="POINT",
        feature_count=1,
        column_info=[
            _SEEN_COLUMNS[0],
            {**_SEEN_COLUMNS[1], "type": stored_type},
            {**_TWO_COLUMNS[1], "ordinal_position": 4},
        ],
        source_format=None,
        source_filename=None,
    )
    await _bind_retention(session, dataset, 30)
    restamp(
        dataset,
        SourceBinding.postgis(table, schema="data"),
        contacted_at=None,
        refreshed_at=KEEP,
    )
    await session.commit()
    return dataset


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("DROP COLUMN seen_at", "retention_column_missing"),
        ("ALTER COLUMN seen_at TYPE text", "retention_column_not_temporal"),
    ],
    ids=["dropped", "retyped"],
)
async def test_a_refresh_that_loses_the_retention_column_turns_retention_off(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    tables,
    change: str,
    reason: str,
) -> None:
    """A refresh that finds the retention column dropped or no longer temporal clears both settings and records why."""
    session = test_db_session
    dataset = await _registered_with_retention(session, tables)

    await session.execute(text(f'ALTER TABLE "data"."{dataset.table_name}" {change}'))
    await session.commit()
    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    assert await _retention(session, dataset.id) == (None, None)
    assert await _retention_clears(session, dataset.id) == [
        {
            "retention": None,
            "retention_cleared": {"column": "seen_at", "days": 30, "reason": reason},
        }
    ]


async def test_a_refresh_that_keeps_the_retention_column_keeps_retention(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tables
) -> None:
    """A refresh that drops another column leaves retention on its still-temporal column alone."""
    session = test_db_session
    dataset = await _registered_with_retention(session, tables)

    await session.execute(
        text(f'ALTER TABLE "data"."{dataset.table_name}" DROP COLUMN extra')
    )
    await session.commit()
    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    refreshed = await _reload(session, dataset.id)
    assert [c["name"] for c in refreshed.column_info] == ["name", "seen_at"]
    assert (refreshed.retention_column, refreshed.retention_days) == ("seen_at", 30)
    assert await _retention_clears(session, dataset.id) == []


@pytest.fixture
async def domains():
    """Make chains of ``data`` domains over a base type; dropped afterwards."""
    import app.core.db as db_module

    created: list[str] = []

    async def _make(session, *bases: str) -> str:
        """``bases[0]`` wrapped in one domain per further entry; the outermost type's name."""
        base = bases[0]
        for _ in bases[1:]:
            domain = f"data.ret_{uuid.uuid4().hex[:10]}"
            await session.execute(text(f"CREATE DOMAIN {domain} AS {base}"))
            created.append(domain)
            base = domain
        return base

    yield _make

    async with db_module.async_session() as cleanup:
        for domain in reversed(created):
            await cleanup.execute(text(f"DROP DOMAIN IF EXISTS {domain} CASCADE"))
        await cleanup.commit()


@pytest.mark.parametrize(
    ("chain", "stored_type"),
    [
        (("date",), "date"),
        (("timestamptz", "domain"), "timestamp with time zone"),
        (("date", "domain", "domain"), "USER-DEFINED"),
    ],
    ids=["date", "domain", "domain-over-domain"],
)
async def test_an_unchanged_refresh_keeps_retention_the_run_still_deletes_by(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    tables,
    domains,
    chain: tuple[str, ...],
    stored_type: str,
) -> None:
    """A refresh of an unchanged table keeps retention on a date, a domain over a timestamp and a domain over a domain, and the next run deletes the expired row."""
    session = test_db_session
    seen_type = await domains(session, *chain)
    dataset = await _registered_with_retention(
        session, tables, seen_type=seen_type, stored_type=stored_type
    )

    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    assert await _retention(session, dataset.id) == ("seen_at", 30)
    assert await _retention_clears(session, dataset.id) == []
    await session.commit()
    assert (await retention.prune_expired_rows()).get(dataset.id) == 1
    assert await _row_count(session, dataset.table_name) == 0


async def test_a_retention_column_that_returns_after_a_refresh_dropped_it_deletes_nothing(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tables
) -> None:
    """A column back under the dropped name does not revive retention, and the next run keeps its expired row."""
    session = test_db_session
    dataset = await _registered_with_retention(session, tables)
    table = dataset.table_name

    await session.execute(text(f'ALTER TABLE "data"."{table}" DROP COLUMN seen_at'))
    await session.commit()
    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))
    await session.execute(
        text(f'ALTER TABLE "data"."{table}" ADD COLUMN seen_at timestamptz')
    )
    await session.execute(
        text(f'UPDATE "data"."{table}" SET seen_at = \'2001-01-01 00:00+00\'')
    )
    await session.commit()
    await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    refreshed = await _reload(session, dataset.id)
    assert [c["name"] for c in refreshed.column_info] == ["name", "extra", "seen_at"]
    await session.commit()
    assert dataset.id not in await retention.prune_expired_rows()
    assert await _row_count(session, table) == 1
    assert await _retention(session, dataset.id) == (None, None)
    assert await _retention_clears(session, dataset.id) == [_CLEARED_FOR_MISSING]


async def test_a_retention_column_gone_at_the_measurement_and_back_by_the_write_is_turned_off(
    client: AsyncClient, admin_auth_header: dict, test_db_session, tables
) -> None:
    """A refresh that measured the retention column gone clears retention although a column is back under the name when it writes, and the next run keeps the expired row."""
    import app.core.db as db_module

    session = test_db_session
    dataset = await _registered_with_retention(session, tables)
    table = dataset.table_name
    await session.execute(text(f'ALTER TABLE "data"."{table}" DROP COLUMN seen_at'))
    await session.commit()

    async def _readd_then_project(*args, **kwargs):
        async with db_module.async_session() as ddl:
            await ddl.execute(text("SET LOCAL lock_timeout = '5s'"))
            # The default dates the existing row far past the window.
            await ddl.execute(
                text(
                    f'ALTER TABLE "data"."{table}" ADD COLUMN seen_at timestamptz '
                    "DEFAULT '2001-01-01 00:00+00'"
                )
            )
            await ddl.commit()
        return await project(*args, **kwargs)

    with patch(
        "app.processing.ingest.tasks_postgis_refresh.project", new=_readd_then_project
    ):
        await _execute(session, await _dispatch(client, admin_auth_header, dataset.id))

    refreshed = await _reload(session, dataset.id)
    assert [c["name"] for c in refreshed.column_info] == ["name", "extra"]
    await session.commit()
    assert dataset.id not in await retention.prune_expired_rows()
    assert await _row_count(session, table) == 1
    assert await _retention(session, dataset.id) == (None, None)
    assert await _retention_clears(session, dataset.id) == [_CLEARED_FOR_MISSING]


async def _uploaded(
    session, tables: list[str], columns: str, values: str, *, keep_days: int | None
) -> SimpleNamespace:
    """A private uploaded point dataset whose table holds ``columns``.

    ``keep_days`` sets retention on ``seen_at``. Plain values come back: the
    commits and rollbacks that follow expire the ORM instance.
    """
    admin_id = await get_user_id(session, "admin")
    table = f"s2file_{uuid.uuid4().hex[:10]}"
    tables.append(table)
    await _point_table(session, table, columns, values)
    dataset = await create_dataset(
        session,
        created_by=admin_id,
        table_name=table,
        visibility="private",
        record_type="vector_dataset",
        geometry_type="Point",
        feature_count=1,
        source_format="geojson",
        source_filename="original.geojson",
        column_info=_SEEN_COLUMNS if "seen_at" in columns else _SEEN_COLUMNS[:1],
    )
    if keep_days is not None:
        await _bind_retention(session, dataset, keep_days)
    await session.commit()
    return SimpleNamespace(id=dataset.id, table_name=table)


async def test_a_replace_turns_retention_off_only_when_it_drops_the_column(
    test_db_session, storage, tables
) -> None:
    """A replace keeping the retention column, with rows inside the window, keeps retention; one dropping it clears it, and a later one bringing the name back does not revive it."""
    session = test_db_session
    dataset = await _uploaded(session, tables, _SEEN, _EXPIRED_ROW, keep_days=30)
    admin_id = await get_user_id(session, "admin")
    try:
        await _replace(session, dataset, admin_id, _SEEN, "'a', now()")
        assert await _retention(session, dataset.id) == ("seen_at", 30)
        assert await _retention_clears(session, dataset.id) == []

        await _replace(session, dataset, admin_id, "name text", "'a'")
        assert await _retention(session, dataset.id) == (None, None)

        await _replace(session, dataset, admin_id, _SEEN, _EXPIRED_ROW)
        assert await _retention(session, dataset.id) == (None, None)
        assert await _retention_clears(session, dataset.id) == [_CLEARED_FOR_MISSING]
    finally:
        await _cleanup(session, dataset)


async def test_a_restore_to_a_version_without_the_retention_column_turns_retention_off(
    client: AsyncClient, admin_auth_header: dict, test_db_session, storage, tables
) -> None:
    """Restoring a version that predates the retention column clears retention set on the version it replaces."""
    session = test_db_session
    dataset = await _uploaded(session, tables, "name text", "'a'", keep_days=None)
    admin_id = await get_user_id(session, "admin")
    try:
        await _replace(session, dataset, admin_id, _SEEN, _EXPIRED_ROW)
        saved = await client.put(
            f"/datasets/{dataset.id}/retention/",
            json={"retention": {"column": "seen_at", "days": 30}},
            headers=admin_auth_header,
        )
        assert saved.status_code == 200, saved.text
        # Release the reads' locks: the restore locks the live table exclusively.
        await session.commit()

        await _restore(client, admin_auth_header, session, dataset, 1)

        assert await _retention(session, dataset.id) == (None, None)
        assert await _retention_clears(session, dataset.id) == [_CLEARED_FOR_MISSING]
    finally:
        await _cleanup(session, dataset)
