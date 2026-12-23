"""Vector staging works before the writer grants SELECT to the tenant reader."""

import json
import shutil
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import db
from app.core.config import settings
from app.core.db.tenant_schema import (
    deprovision_tenant_data_schema,
    provision_tenant_data_schema,
    tenant_data_schema,
    tenant_reader_role,
    tenant_writer_role,
)
from app.core.db.tenant_session import install_tenant_session_hook, tenant_job_context
from app.processing.ingest import ogr
from app.processing.ingest.arcgis_column_types import apply_arcgis_column_casts
from app.processing.ingest.database_import import (
    _mercator_refuses_m,
    _store_single_points_as_point,
)
from app.processing.ingest.metadata import add_4326_column, rename_reserved_columns
from app.processing.ingest.tasks_common import _detect_and_override_geometry
from app.processing.ingest.tasks_staging import _run_staging_pipeline

pytestmark = pytest.mark.anyio


@pytest.fixture
async def staging(monkeypatch):
    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    tenant = str(uuid.uuid4())
    engine = create_async_engine(settings.test_database_url, poolclass=NullPool)
    install_tenant_session_hook(engine)
    monkeypatch.setattr(db, "async_session", async_sessionmaker(engine))
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO catalog.tenants (id, slug, name) "
                    "VALUES (CAST(:id AS uuid), :slug, 'staging')"
                ),
                {"id": tenant, "slug": f"staging-{tenant[:8]}"},
            )
            await provision_tenant_data_schema(conn, tenant)
        with tenant_job_context(tenant):
            yield (
                tenant_data_schema(tenant),
                tenant_reader_role(tenant),
                tenant_writer_role(tenant),
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM catalog.tenants WHERE id = CAST(:id AS uuid)"),
                {"id": tenant},
            )
            await deprovision_tenant_data_schema(conn, tenant)
        await engine.dispose()


async def _reader_can_see(schema):
    async with db.async_session() as session:
        return await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = :schema AND table_name = 'points')"
            ),
            {"schema": schema},
        )


@pytest.mark.requires_ogr2ogr
@pytest.mark.skipif(not shutil.which("ogr2ogr"), reason="requires GDAL")
async def test_one_marked_geojson_point_without_declared_crs(staging, tmp_path):
    schema, _, _ = staging
    source = tmp_path / "single.geojson"
    source.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [-71, 42]},
                        "properties": {"marker": "sample"},
                    }
                ],
            }
        )
    )
    info = await ogr.run_ogrinfo(str(source))
    assert info["geometry_type"] == "Point"
    await ogr.run_ogr2ogr(
        str(source),
        "points",
        ogr.build_pg_conn_str(),
        source_srid=info["srid"],
        geometry_type=info["geometry_type"],
        schema=schema,
        effective_srid=info["srid"] or 4326,
    )
    assert not await _reader_can_see(schema)
    async with db.async_session.begin() as session:
        result = await _run_staging_pipeline(
            session, table_name="points", has_geometry=True, effective_srid=4326
        )
        assert result.metadata["feature_count"] == 1
        assert (
            await session.execute(
                text(
                    f"SELECT marker, ST_AsEWKT(geom), ST_AsEWKT(geom_4326) FROM {schema}.points"
                )
            )
        ).one() == ("sample", "SRID=4326;POINT(-71 42)", "SRID=4326;POINT(-71 42)")
        assert (
            await session.scalar(
                text(
                    "SELECT n_tup_upd FROM pg_stat_xact_user_tables WHERE schemaname=:schema AND relname='points'"
                ),
                {"schema": schema},
            )
            == 0
        )


@pytest.mark.requires_ogr2ogr
@pytest.mark.skipif(not shutil.which("ogr2ogr"), reason="requires GDAL")
async def test_file_geometry_and_grant_are_atomic(staging, tmp_path):
    schema, reader, writer = staging
    source = tmp_path / "points.geojson"
    source.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [i, i]},
                        "properties": {"station": i},
                    }
                    for i in range(3)
                ],
            }
        )
    )
    await ogr.run_ogr2ogr(
        str(source),
        "points",
        ogr.build_pg_conn_str(),
        geometry_type="Point",
        schema=schema,
    )
    assert not await _reader_can_see(schema)
    async with db.async_session() as session:
        assert (
            await session.scalar(
                text(
                    "SELECT tableowner FROM pg_tables "
                    "WHERE schemaname = :schema AND tablename = 'points'"
                ),
                {"schema": schema},
            )
            == writer
        )
        for commit in (False, True):
            result = await _run_staging_pipeline(
                session, table_name="points", has_geometry=True, effective_srid=4326
            )
            assert result.metadata["feature_count"] == 3
            assert result.geometry_type == "POINT"
            assert result.mercator_clip is not None
            assert (
                await session.scalar(
                    text(f"SELECT current_user FROM {schema}.points LIMIT 1")
                )
                == reader
            )
            assert (
                await session.scalar(
                    text(
                        "SELECT count(*) FROM pg_indexes "
                        "WHERE schemaname = :schema AND tablename = 'points' "
                        "AND indexdef LIKE '%USING gist (geom_4326)%'"
                    ),
                    {"schema": schema},
                )
                == 1
            )
            assert not await _reader_can_see(schema)
            if commit:
                await session.commit()
            else:
                await session.rollback()
                assert not await _reader_can_see(schema)
    assert await _reader_can_see(schema)


async def test_point_render_probe_works_without_login_schema_access(staging):
    schema, _, _ = staging
    async with db.async_session.begin() as session:
        await session.execute(
            text(f"CREATE TABLE {schema}.points (geom geometry(Point, 4326))")
        )
        # The test login owns the database. A restricted role exposes a probe
        # that fails to bind the physical schema and runs as the login.
        await session.execute(text("SET LOCAL ROLE geolens_tenant_control"))
        await add_4326_column(session, "points", 4326, schema=schema, staging=True)
    assert not await _reader_can_see(schema)


async def test_service_counts_and_casts_stay_private(staging):
    schema, _, _ = staging
    async with db.async_session.begin() as session:
        await session.execute(
            text(f"CREATE TABLE {schema}.points (fid text, station text)")
        )
        await session.execute(
            text(f"INSERT INTO {schema}.points VALUES ('sample', '51')")
        )
    assert await ogr.staged_row_count("points", schema) == 1
    assert not await _reader_can_see(schema)
    async with db.async_session.begin() as session:
        await apply_arcgis_column_casts(
            session, "points", {"station": "esriFieldTypeBigInteger"}, schema=schema
        )
        renamed = await rename_reserved_columns(
            session, "points", schema=schema, commit=False
        )
        assert renamed == [{"original": "fid", "renamed": "src_fid"}]
        result = await _run_staging_pipeline(
            session, table_name="points", has_geometry=None, effective_srid=None
        )
        assert not result.has_geometry
        assert await session.scalar(text(f"SELECT station FROM {schema}.points")) == 51


@pytest.mark.parametrize(
    "columns", [{"x_column": "lon", "y_column": "lat"}, {"geom_column": "shape"}]
)
async def test_geometry_override_before_reader_access(staging, columns):
    schema, _, _ = staging
    async with db.async_session.begin() as session:
        await session.execute(
            text(f"CREATE TABLE {schema}.points (lon text, lat text, shape text)")
        )
        await session.execute(
            text(f"INSERT INTO {schema}.points VALUES ('1', '2', 'POINT(1 2)')")
        )
        geometry = await _detect_and_override_geometry(
            session, table_name="points", user_metadata=columns, effective_srid=4326
        )
        assert geometry.lower() == "point"
    assert not await _reader_can_see(schema)


async def test_database_copy_narrows_before_reader_access(staging):
    schema, _, _ = staging
    async with db.async_session.begin() as session:
        await session.execute(
            text(
                f"CREATE TABLE {schema}.points (_geolens_geom geometry(MultiPoint, 4326))"
            )
        )
        await session.execute(
            text(f"INSERT INTO {schema}.points VALUES ('SRID=4326;MULTIPOINT((1 2))')")
        )
    await _store_single_points_as_point(schema, "points")
    assert not await _reader_can_see(schema)
    async with db.async_session() as session:
        result = await _run_staging_pipeline(
            session, table_name="points", has_geometry=True, effective_srid=4326
        )
        assert result.geometry_type == "POINT"


async def test_measured_copy_detects_clipping_before_reader_access(staging):
    schema, _, _ = staging
    async with db.async_session.begin() as session:
        await session.execute(
            text(
                f"CREATE TABLE {schema}.points (_geolens_geom geometry(LineStringM, 4326))"
            )
        )
        await session.execute(
            text(
                f"INSERT INTO {schema}.points VALUES ('SRID=4326;LINESTRING M(0 84 10,0 86 20)')"
            )
        )
    assert await _mercator_refuses_m(schema, "points")
    assert not await _reader_can_see(schema)
    async with db.async_session() as session:
        assert (
            await session.scalar(
                text(
                    "SELECT attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :schema "
                    "AND c.relname = 'points' AND a.attnum > 0 AND NOT a.attisdropped"
                ),
                {"schema": schema},
            )
            == "_geolens_geom"
        )


async def test_writer_read_is_scoped_to_one_statement(staging):
    schema, reader, writer = staging
    probe = text(
        "SELECT current_user FROM pg_namespace WHERE nspname = :schema"
    ).bindparams(schema=schema)
    async with db.async_session() as session:
        login = await session.scalar(text("SELECT current_user"))
        assert await session.scalar(probe) == reader
        assert (
            await session.scalar(probe.execution_options(geolens_writer_read=True))
            == writer
        )
        assert await session.scalar(text("SELECT current_user")) == login
        assert (
            await session.scalar(
                text("SELECT current_user").execution_options(geolens_writer_read=True)
            )
            == login
        )
        assert await session.scalar(probe) == reader


async def test_staging_count_rejects_another_tenants_schema(staging):
    schema, _, _ = staging
    with (
        tenant_job_context(str(uuid.uuid4())),
        pytest.raises(RuntimeError, match="outside the active tenant"),
    ):
        await ogr.staged_row_count("points", schema)


async def test_staging_count_rejects_shared_schema(staging):
    with pytest.raises(RuntimeError, match="shared data schema is forbidden"):
        await ogr.staged_row_count("points", "data")


async def test_staging_count_rejects_missing_context(staging):
    from app.core.db.tenant_session import current_tenant_var

    schema, _, _ = staging
    token = current_tenant_var.set(None)
    try:
        with pytest.raises(RuntimeError, match="tenant context"):
            await ogr.staged_row_count("points", schema)
    finally:
        current_tenant_var.reset(token)


async def test_replacement_records_and_forgets_the_tenants_kept_table(
    staging,
):
    from app.platform.jobs.heartbeat import previous_version_table
    from app.processing.ingest.previous_version import (
        record_live_version,
        stamp_kept_versions,
    )
    from tests.factories import create_dataset

    schema, _, _ = staging
    async with db.async_session() as catalog:
        dataset = await create_dataset(catalog, created_by=None)
    name = previous_version_table(
        dataset.table_name, dataset.id, dataset.current_version
    )
    kept = text(
        "SELECT kept_table, kept_bytes FROM catalog.dataset_versions "
        "WHERE dataset_id = :id AND version_number = :number"
    ).bindparams(id=dataset.id, number=dataset.current_version)
    try:
        async with db.async_session() as session:
            await session.execute(
                text(f"CREATE TABLE {schema}.{name} AS SELECT 1 AS id")
            )
            await record_live_version(session, dataset)
            await stamp_kept_versions(session, dataset, dataset.current_version)
            table, size = (await session.execute(kept)).one()
            assert table == name
            assert size > 0

            await session.execute(text(f"DROP TABLE {schema}.{name}"))
            await stamp_kept_versions(session, dataset, dataset.current_version)
            assert (await session.execute(kept)).one() == (None, None)
    finally:
        async with db.async_session.begin() as catalog:
            await catalog.execute(
                text("DELETE FROM catalog.records WHERE id = :id"),
                {"id": dataset.record_id},
            )


@pytest.fixture
async def restricted_stream(staging):
    schema, reader, _ = staging
    role = f"stream_{uuid.uuid4().hex}"
    engine = create_async_engine(
        settings.test_database_url, pool_size=1, max_overflow=0
    )
    install_tenant_session_hook(engine)
    sessions = async_sessionmaker(engine)
    try:
        async with sessions() as session:
            await session.execute(
                text(
                    f"CREATE TABLE {schema}.points AS SELECT n AS gid, n AS marker "
                    "FROM generate_series(1, 2100) n"
                )
            )
            await session.execute(text(f"GRANT SELECT ON {schema}.points TO {reader}"))
            # Rollback drops the temporary role and restores the pooled login.
            await session.execute(
                text(
                    f"CREATE ROLE {role} NOLOGIN NOINHERIT "
                    "IN ROLE geolens_tenant_writer, geolens_tenant_sandbox"
                )
            )
            await session.execute(text(f"SET LOCAL SESSION AUTHORIZATION {role}"))
            assert not await session.scalar(
                text("SELECT has_schema_privilege(current_user, :name, 'USAGE')"),
                {"name": schema},
            )
            yield session, role, sessions
    finally:
        await engine.dispose()


async def test_restricted_streamed_digest_matches_live_and_staged_content(
    staging, restricted_stream
):
    from app.processing.ingest.metadata import compute_table_content_digest

    schema, _, _ = staging
    session, role, _ = restricted_stream

    async def digest(lock):
        return await compute_table_content_digest(
            session, "points", schema=schema, has_geometry=False, lock=lock
        )

    live = await digest(False)
    assert await session.scalar(text("SELECT current_user")) == role
    assert await digest(True) == live
    await session.execute(
        text(f"UPDATE {schema}.points SET marker = 0 WHERE gid = 2100")
    )
    assert await digest(True) != live
    assert await session.scalar(text("SELECT current_user")) == role


async def test_streamed_role_and_pool_reset(staging, restricted_stream):
    schema, reader, _ = staging
    session, role, sessions = restricted_stream
    pid = await session.scalar(text("SELECT pg_backend_pid()"))
    result = await session.stream(
        text(f"SELECT current_user FROM {schema}.points").execution_options(
            yield_per=500
        )
    )
    try:
        batches = []
        async for rows in result.scalars().partitions(500):
            batches.append(len(rows))
            assert set(rows) == {reader}
            assert await session.scalar(text("SELECT current_user")) == role
        assert batches == [500, 500, 500, 500, 100]
    finally:
        await result.close()
    assert await session.scalar(text("SELECT current_user")) == role
    await session.rollback()
    async with sessions() as next_session:
        assert await next_session.scalar(text("SELECT pg_backend_pid()")) == pid
        assert (
            await next_session.scalar(text("SELECT current_user"))
            == settings.postgres_user
        )


async def test_closing_a_partial_stream_restores_login(staging, restricted_stream):
    schema, reader, _ = staging
    session, role, _ = restricted_stream
    result = await session.stream(text(f"SELECT current_user FROM {schema}.points"))
    try:
        assert await result.scalars().fetchmany(5) == [reader] * 5
    finally:
        await result.close()
    assert await session.scalar(text("SELECT current_user")) == role


async def test_failed_stream_restores_role_after_savepoint(staging, restricted_stream):
    import asyncpg
    from sqlalchemy.exc import DBAPIError

    schema, _, _ = staging
    session, role, _ = restricted_stream
    with pytest.raises((asyncpg.DivisionByZeroError, DBAPIError)) as error:
        async with session.begin_nested():
            result = await session.stream(
                text(f"SELECT 1 / (gid - 1800) FROM {schema}.points")
            )
            try:
                await result.fetchall()
            finally:
                await result.close()
    assert getattr(error.value, "orig", error.value).sqlstate == "22012"
    assert await session.scalar(text("SELECT current_user")) == role


async def test_stream_rejects_a_tenant_switch_between_fetches(
    staging, restricted_stream
):
    schema, _, _ = staging
    session, role, _ = restricted_stream
    result = await session.stream(text(f"SELECT gid FROM {schema}.points"))
    try:
        await result.fetchmany(100)
        with (
            tenant_job_context(str(uuid.uuid4())),
            pytest.raises(RuntimeError, match="outside the active tenant"),
        ):
            await result.fetchmany(100)
    finally:
        await result.close()
    assert await session.scalar(text("SELECT current_user")) == role


async def test_stream_bind_error_restores_login(staging, restricted_stream):
    from sqlalchemy.exc import DBAPIError

    schema, _, _ = staging
    session, role, _ = restricted_stream
    with pytest.raises(DBAPIError, match="invalid input"):
        await session.stream(
            text(f"SELECT CAST(:value AS integer) FROM {schema}.points"),
            {"value": "invalid"},
        )
    assert await session.scalar(text("SELECT current_user")) == role
