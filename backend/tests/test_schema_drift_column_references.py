"""A refresh or replace that drops a column takes it out of the tile column list for good, and joins on it read as broken."""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.modules.catalog.datasets.domain.models import Dataset, DatasetRelationship
from app.platform.dataset_origin import KEEP, SourceBinding, restamp
from app.platform.refresh import verification as refresh_policy
from app.platform.storage.local import LocalStorageProvider
from app.processing.ingest.tasks_reupload import reupload_file
from tests.factories import create_dataset, get_user_id
from tests.test_postgis_refresh_1265 import _dispatch, _execute, _reload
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
