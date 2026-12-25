"""Dataset exports read their table as geolens_reader, or as the login when they can't.

Most layers here are views with a ``read_as`` column holding ``current_user``,
so an exported file says which role read its rows, and a filter on that column
selects nothing when any other role runs it.
"""

import asyncio
import json
import os
import shutil
import subprocess
import uuid
from typing import NamedTuple

import pytest
from fastapi import Request
from sqlalchemy import URL, event, make_url, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from structlog.testing import capture_logs

import app.core.db as db_module

# Before the export router, which closes an import cycle with it.
from app.api.main import app
from app.core.config import settings
from app.core.db.read_snapshot import request_session
from app.core.db.sqlstate import sqlstate
from app.core.dependencies import get_db
from app.processing.export import ogr as export_ogr
from app.processing.export import parquet, router, selection
from app.processing.export.reader import export_reader
from app.processing.export.schemas import ExportFormat
from app.processing.ingest import ogr as ingest_ogr
from tests.factories import create_dataset, get_user_id
from tests.test_export_text_formats import _make_table

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.requires_ogr2ogr,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="ogr2ogr not available"),
]

_READER = "geolens_reader"
_AS_READER = f"read_as = '{_READER}'"
_BOWTIE = "MULTIPOLYGON (((0 0, 1 1, 1 0, 0 1, 0 0)))"
_ROWS = [
    ("alpha", "MULTIPOLYGON (((10 10, 11 10, 11 11, 10 10)))"),
    ("beta", "MULTIPOLYGON (((20 20, 21 20, 21 21, 20 20)))"),
]
_NAMES = {name for name, _wkt in _ROWS}


async def _run(session, *statements: str) -> None:
    for statement in statements:
        await session.execute(text(statement))
    await session.commit()


class Login(NamedTuple):
    """Who the app and ogr2ogr connect as."""

    name: str
    url: URL


def _sessions(url: URL) -> async_sessionmaker:
    engine = create_async_engine(
        url, poolclass=NullPool, connect_args=settings.database_connect_args
    )
    return async_sessionmaker(engine, expire_on_commit=False)


def _connect_app(monkeypatch, url: URL) -> None:
    """Point the export route's sessions and ogr2ogr at ``url``."""
    factory = _sessions(url)

    async def _get_db(request: Request = None):
        async with request_session(factory, request) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, _get_db)
    conn = (
        f"PG:host={url.host} port={url.port} dbname={url.database} "
        f"user={url.username} password={url.password}"
    )
    monkeypatch.setattr(ingest_ogr, "build_pg_conn_str", lambda: conn)


@pytest.fixture
def superuser(client) -> Login:
    """The test database's own login."""
    return Login(settings.postgres_user, make_url(settings.test_database_url))


@pytest.fixture
async def app_login(test_db_session, monkeypatch):
    """The app connects as a login that isn't a superuser but may assume the reader."""
    login, password = f"exp_login_{uuid.uuid4().hex[:10]}", uuid.uuid4().hex
    url = make_url(settings.test_database_url).set(username=login, password=password)
    await _run(
        test_db_session,
        f"CREATE ROLE {login} LOGIN NOSUPERUSER NOINHERIT PASSWORD '{password}'",
        f'GRANT CONNECT ON DATABASE "{url.database}" TO {login}',
        f"GRANT USAGE ON SCHEMA catalog, data TO {login}",
        f"GRANT ALL ON ALL TABLES IN SCHEMA catalog TO {login}",
        f"GRANT ALL ON ALL SEQUENCES IN SCHEMA catalog TO {login}",
        f"GRANT {_READER} TO {login}",
    )
    _connect_app(monkeypatch, url)
    yield Login(login, url)
    await test_db_session.rollback()
    await _run(test_db_session, f"DROP OWNED BY {login}", f"DROP ROLE {login}")


@pytest.fixture(params=["superuser", "app_login"])
def login(request) -> Login:
    return request.getfixturevalue(request.param)


@pytest.fixture
async def make_layer(test_db_session):
    """Create a registered dataset over ``rows``, owned by ``owner``.

    The dataset is a view adding the ``extra`` columns to the table, or the
    table itself when that is empty. Returns the dataset and the table's name.
    """
    tables: list[str] = []

    async def _make(
        rows=_ROWS,
        *,
        owner: Login,
        extra="current_user::text AS read_as",
        options="",
        where="true",
        source_format=None,
    ):
        table = await _make_table(test_db_session, "MultiPolygon", 4326, rows)
        tables.append(table)
        relation = f"{table}_v" if extra else table
        if extra:
            await _run(
                test_db_session,
                f"CREATE VIEW data.{relation} {options} AS "
                f"SELECT t.*, {extra} FROM data.{table} AS t WHERE {where}",
                f"ALTER VIEW data.{relation} OWNER TO {owner.name}",
            )
        await _run(test_db_session, f"ALTER TABLE data.{table} OWNER TO {owner.name}")
        dataset = await create_dataset(
            test_db_session,
            created_by=await get_user_id(test_db_session, "admin"),
            name="Reader",
            table_name=relation,
            source_format=source_format,
            feature_count=len(rows),
        )
        return dataset, table

    yield _make
    await test_db_session.rollback()
    for table in tables:
        await _run(test_db_session, f"DROP TABLE IF EXISTS data.{table} CASCADE")


@pytest.fixture
def ogr_spawns(monkeypatch):
    """Argv of every ogr2ogr the export spawns, less its connection string."""
    real = asyncio.create_subprocess_exec
    spawned: list[tuple[str, ...]] = []

    async def _spy(*args, **kwargs):
        spawned.append(tuple(a for a in args if not a.startswith("PG:")))
        return await real(*args, **kwargs)

    monkeypatch.setattr(export_ogr.asyncio, "create_subprocess_exec", _spy)
    return spawned


async def _export(client, dataset, fmt, *, where=None, method="GET"):
    params = {"format": fmt} | ({"where": where} if where else {})
    return await client.request(method, f"/datasets/{dataset.id}/export", params=params)


def _features(fmt: str, content: bytes, tmp_path) -> list[dict]:
    """The exported rows as GeoJSON features, GeoParquet's without geometry."""
    if fmt == "parquet":
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = pq.read_table(pa.BufferReader(content)).to_pylist()
        return [{"properties": row, "geometry": None} for row in rows]
    path = tmp_path / f"{uuid.uuid4().hex}.{'zip' if fmt == 'shp' else fmt}"
    path.write_bytes(content)
    source = f"/vsizip/{path}" if fmt == "shp" else str(path)
    out = f"{path}.json"
    read = subprocess.run(
        ["ogr2ogr", "-f", "GeoJSON", out, source], capture_output=True, text=True
    )
    assert read.returncode == 0, read.stderr
    with open(out, encoding="utf-8") as handle:
        return json.load(handle)["features"]


def _read_by(features: list[dict]) -> set[tuple[str, str]]:
    """Each row's name and the role that read it, None in a table without the column."""
    return {
        (row.get("name") or row["Name"], row.get("read_as"))
        for row in (f["properties"] for f in features)
    }


def _failed_checks(logs) -> list[str]:
    return [
        entry["check"]
        for entry in logs
        if entry["event"] == "export_reader_unavailable"
        and entry["log_level"] == "warning"
    ]


@pytest.mark.parametrize("where", [None, _AS_READER], ids=["all", "filtered"])
@pytest.mark.parametrize("fmt", list(ExportFormat))
async def test_every_format_reads_as_the_reader(
    client, login, make_layer, tmp_path, fmt, where
):
    dataset, _table = await make_layer(owner=login)
    with capture_logs() as logs:
        resp = await _export(client, dataset, fmt, where=where)
    assert resp.status_code == 200, resp.text
    assert _read_by(_features(fmt, resp.content, tmp_path)) == {
        (name, _READER) for name in _NAMES
    }
    assert _failed_checks(logs) == []


@pytest.mark.parametrize("where", [None, _AS_READER], ids=["all", "filtered"])
@pytest.mark.parametrize("fmt", ["kml", "kmz"])
async def test_a_repaired_kml_reads_as_the_reader(
    client, login, make_layer, tmp_path, ogr_spawns, fmt, where
):
    dataset, _table = await make_layer([*_ROWS, ("bowtie", _BOWTIE)], owner=login)
    resp = await _export(client, dataset, fmt, where=where)
    assert resp.status_code == 200, resp.text
    features = _features(fmt, resp.content, tmp_path)
    assert _read_by(features) == {(name, _READER) for name in _NAMES | {"bowtie"}}
    (bowtie,) = [f for f in features if f["properties"]["Name"] == "bowtie"]
    assert len(bowtie["geometry"]["coordinates"]) == 2
    (argv,) = ogr_spawns
    assert any("CREATE TEMP VIEW" in arg for arg in argv)


async def test_a_flatgeobuf_rerun_still_reads_as_the_reader(
    client, login, make_layer, tmp_path, ogr_spawns
):
    dataset, _table = await make_layer([*_ROWS, ("nowhere", None)], owner=login)
    resp = await _export(client, dataset, "fgb")
    assert resp.status_code == 200, resp.text
    assert len(ogr_spawns) == 2
    assert _read_by(_features("fgb", resp.content, tmp_path)) == {
        (name, _READER) for name in _NAMES | {"nowhere"}
    }


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("fmt", ["geojson", "parquet"])
async def test_the_cap_counts_as_the_reader(
    client, login, make_layer, monkeypatch, fmt, method
):
    """Only the reader sees rows here, so only its count is over the cap."""
    for module in (selection, parquet):
        monkeypatch.setattr(module, "_MAX_EXPORT_FEATURES", 1)
    dataset, _table = await make_layer(owner=login)
    resp = await _export(client, dataset, fmt, where=_AS_READER, method=method)
    assert resp.status_code == 413


@pytest.mark.parametrize("fmt", ["geojson", "parquet"])
async def test_the_audit_entry_is_written_as_the_login(
    client, login, make_layer, monkeypatch, fmt
):
    from app.modules.audit.models import AuditLog

    dataset, _table = await make_layer(owner=login)
    writers: list[str] = []
    real = router._emit_export_audit

    async def _emit(db, *args, **kwargs):
        writers.append(await db.scalar(text("SELECT current_user")))
        await real(db, *args, **kwargs)

    monkeypatch.setattr(router, "_emit_export_audit", _emit)
    assert (await _export(client, dataset, fmt)).status_code == 200
    assert writers == [login.name]
    async with db_module.async_session() as session:
        logged = await session.scalars(
            select(AuditLog.action).where(AuditLog.resource_id == dataset.id)
        )
        assert logged.all() == ["dataset.export"]


async def test_the_switched_session_reads_no_catalog_and_writes_nothing(
    client, login, make_layer, monkeypatch
):
    dataset, table = await make_layer(owner=login)
    attempts = {
        "catalog": "SELECT 1 FROM catalog.oauth_providers",
        "insert": f"INSERT INTO data.{table} (name) VALUES ('x')",
        "update": f"UPDATE data.{table} SET name = 'x'",
        "delete": f"DELETE FROM data.{table}",
    }
    outcomes: dict[str, str | None] = {}
    real = selection.check_selection

    async def _check(db, *args, **kwargs):
        for name, statement in attempts.items():
            outcomes[name] = None
            try:
                async with db.begin_nested():
                    await db.execute(text(statement))
            except DBAPIError as exc:
                outcomes[name] = sqlstate(exc)
        return await real(db, *args, **kwargs)

    monkeypatch.setattr(selection, "check_selection", _check)
    assert (await _export(client, dataset, "geojson", method="HEAD")).status_code == 200
    assert outcomes == dict.fromkeys(attempts, "42501")


async def _login_and_timeout(db) -> tuple[str, str]:
    row = await db.execute(
        text("SELECT current_user, current_setting('statement_timeout')")
    )
    return tuple(row.one())


@pytest.mark.parametrize("end", ["success", "error", "statement_timeout"])
async def test_the_login_is_back_in_the_same_transaction(login, make_layer, end):
    dataset, _table = await make_layer(owner=login)
    statement = {
        "success": "SELECT 1",
        "error": "SELECT 1 / 0",
        "statement_timeout": "SELECT pg_sleep(30)",
    }[end]
    failed = None
    async with _sessions(login.url)() as db:
        await db.execute(text("SET LOCAL statement_timeout = '7s'"))
        try:
            async with export_reader(db, dataset.table_name) as as_reader:
                assert as_reader is True
                assert await _login_and_timeout(db) == (_READER, "7s")
                await db.execute(text("SET LOCAL statement_timeout = '200ms'"))
                await db.execute(text(statement))
        except DBAPIError as exc:
            failed = sqlstate(exc)
        assert await _login_and_timeout(db) == (login.name, "7s")
    assert failed == {"error": "22012", "statement_timeout": "57014"}.get(end)


@pytest.mark.parametrize("end", ["asyncio_timeout", "cancel"])
async def test_an_interrupted_read_leaves_no_role_on_the_pooled_connection(
    login, make_layer, end
):
    dataset, _table = await make_layer(owner=login)
    engine = create_async_engine(login.url, pool_size=1, max_overflow=0)

    async def _read(db):
        async with export_reader(db, dataset.table_name) as as_reader:
            assert as_reader is True
            await db.execute(text("SELECT pg_sleep(30)"))

    try:
        async with async_sessionmaker(engine)() as db:
            if end == "asyncio_timeout":
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(_read(db), timeout=2)
            else:
                task = asyncio.ensure_future(_read(db))
                # Long enough for the sleep to reach PostgreSQL.
                done, _pending = await asyncio.wait({task}, timeout=2)
                assert not done, task.exception()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await db.rollback()
            assert (await _login_and_timeout(db))[0] == login.name
        async with async_sessionmaker(engine)() as db:
            assert (await _login_and_timeout(db))[0] == login.name
    finally:
        await engine.dispose()


@pytest.fixture
def missing_role(client):
    """PostgreSQL is asked for a role it doesn't have.

    The shared role stays, because other databases on the server use it.
    """

    def _rename(conn, cursor, statement, parameters, context, executemany):
        renamed = statement.replace(
            f"SET LOCAL ROLE {_READER}", f"SET LOCAL ROLE {_READER}_missing"
        )
        return renamed, parameters

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _rename, retval=True)
    yield
    event.remove(engine, "before_cursor_execute", _rename)


_FALLBACK_FORMATS = ["geojson", "parquet", "kml"]
# A repaired KML reads the table on both connections, and through its own view.
_FALLBACK_ROWS = [*_ROWS, ("bowtie", _BOWTIE)]


async def _assert_exported_by_the_login(
    client, dataset, fmt, tmp_path, *, login: Login | None, check: str
):
    with capture_logs() as logs:
        resp = await _export(client, dataset, fmt)
    assert resp.status_code == 200, resp.text
    features = _features(fmt, resp.content, tmp_path)
    assert len(features) == len(_FALLBACK_ROWS)
    reader = login.name if login else None
    assert _read_by(features) == {(name, reader) for name, _wkt in _FALLBACK_ROWS}
    assert _failed_checks(logs) == [check]


@pytest.mark.parametrize("fmt", _FALLBACK_FORMATS)
async def test_a_missing_role_falls_back_to_the_login(
    client, superuser, missing_role, make_layer, tmp_path, fmt
):
    dataset, _table = await make_layer(_FALLBACK_ROWS, owner=superuser)
    await _assert_exported_by_the_login(
        client, dataset, fmt, tmp_path, login=superuser, check="role"
    )


@pytest.mark.parametrize("fmt", _FALLBACK_FORMATS)
async def test_a_login_outside_the_reader_role_falls_back(
    client, app_login, make_layer, test_db_session, tmp_path, fmt
):
    dataset, _table = await make_layer(_FALLBACK_ROWS, owner=app_login)
    await _run(test_db_session, f"REVOKE {_READER} FROM {app_login.name}")
    await _assert_exported_by_the_login(
        client, dataset, fmt, tmp_path, login=app_login, check="role"
    )


@pytest.mark.parametrize("fmt", _FALLBACK_FORMATS)
@pytest.mark.parametrize(
    "on", ["dataset", "table_below_an_invoker_view", "plain_table"]
)
async def test_a_missing_grant_falls_back_to_the_login(
    client, login, make_layer, test_db_session, tmp_path, fmt, on
):
    below = on == "table_below_an_invoker_view"
    plain = on == "plain_table"
    dataset, table = await make_layer(
        _FALLBACK_ROWS,
        owner=login,
        options="WITH (security_invoker)" if below else "",
        extra="" if plain else "current_user::text AS read_as",
    )
    refused = table if below else dataset.table_name
    await _run(test_db_session, f"REVOKE SELECT ON data.{refused} FROM {_READER}")
    await _assert_exported_by_the_login(
        client,
        dataset,
        fmt,
        tmp_path,
        login=None if plain else login,
        check="select",
    )


@pytest.mark.parametrize("fmt", _FALLBACK_FORMATS)
@pytest.mark.parametrize("on", ["dataset", "table_below_an_invoker_view"])
async def test_row_level_security_falls_back_to_the_login(
    client, login, make_layer, test_db_session, tmp_path, fmt, on
):
    """The policy shows the reader one row, so a file read as the reader is short."""
    below = on != "dataset"
    dataset, table = await make_layer(
        _FALLBACK_ROWS,
        owner=login,
        options="WITH (security_invoker)" if below else "",
        extra="current_user::text AS read_as" if below else "",
    )
    await _run(
        test_db_session,
        f"ALTER TABLE data.{table} ENABLE ROW LEVEL SECURITY",
        f"CREATE POLICY one_row ON data.{table} USING (name = 'alpha')",
    )
    await _assert_exported_by_the_login(
        client,
        dataset,
        fmt,
        tmp_path,
        login=login if below else None,
        check="row_security",
    )


@pytest.mark.parametrize("fmt", ["geojson", "kml"])
async def test_a_policy_enabled_after_the_checks_fails_the_export(
    client, login, make_layer, test_db_session, monkeypatch, fmt
):
    """An export never leaves the policy's rows out of a file it calls complete."""
    dataset, table = await make_layer(
        _FALLBACK_ROWS, owner=login, options="WITH (security_invoker)"
    )
    real = asyncio.create_subprocess_exec

    async def _spawn(*args, **kwargs):
        await _run(
            test_db_session, f"ALTER TABLE data.{table} ENABLE ROW LEVEL SECURITY"
        )
        return await real(*args, **kwargs)

    monkeypatch.setattr(export_ogr.asyncio, "create_subprocess_exec", _spawn)
    with capture_logs() as logs:
        resp = await _export(client, dataset, fmt)
    assert resp.status_code == 500
    (failure,) = [entry for entry in logs if entry["event"] == "export_failed"]
    assert "row-level security policy" in failure["reason"]


async def test_a_policy_enabled_after_the_geoparquet_plan_fails_the_export(
    client, login, make_layer, test_db_session, monkeypatch
):
    dataset, table = await make_layer(owner=login, options="WITH (security_invoker)")
    real = parquet.export_parquet

    async def _stream(*args, **kwargs):
        await _run(
            test_db_session, f"ALTER TABLE data.{table} ENABLE ROW LEVEL SECURITY"
        )
        return await real(*args, **kwargs)

    monkeypatch.setattr(parquet, "export_parquet", _stream)
    with pytest.raises(DBAPIError, match="row-level security policy"):
        await _export(client, dataset, "parquet")


@pytest.fixture
async def no_temporary_views(superuser, test_db_session):
    """Only the database's owner and superusers may create temporary views."""
    database = superuser.url.database
    await _run(
        test_db_session, f'REVOKE TEMPORARY ON DATABASE "{database}" FROM PUBLIC'
    )
    yield
    await test_db_session.rollback()
    await _run(test_db_session, f'GRANT TEMPORARY ON DATABASE "{database}" TO PUBLIC')


@pytest.mark.parametrize("rows", [_ROWS, _FALLBACK_ROWS], ids=["valid", "repaired"])
@pytest.mark.parametrize("fmt", ["kml", "kmz", "geojson"])
async def test_kml_falls_back_when_the_reader_cannot_create_temporary_views(
    client, superuser, no_temporary_views, make_layer, tmp_path, fmt, rows
):
    dataset, _table = await make_layer(rows, owner=superuser)
    with capture_logs() as logs:
        resp = await _export(client, dataset, fmt)
    assert resp.status_code == 200, resp.text
    kml = fmt != "geojson"
    assert _read_by(_features(fmt, resp.content, tmp_path)) == {
        (name, superuser.name if kml else _READER) for name, _wkt in rows
    }
    assert _failed_checks(logs) == (["temporary"] if kml else [])


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_the_cap_counts_the_rows_a_kml_fallback_exports(
    client, superuser, no_temporary_views, make_layer, monkeypatch, method
):
    """The login sees three rows here and the reader one, which needs repair."""
    monkeypatch.setattr(selection, "_MAX_EXPORT_FEATURES", 2)
    dataset, _table = await make_layer(
        _FALLBACK_ROWS,
        owner=superuser,
        where=f"t.name = 'bowtie' OR current_user <> '{_READER}'",
    )
    resp = await _export(client, dataset, "kml", method=method)
    assert resp.status_code == 413


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("fmt", ["geojson", "parquet"])
async def test_a_bad_filter_is_refused_as_before(
    client, login, make_layer, fmt, method
):
    dataset, _table = await make_layer(owner=login)
    resp = await _export(client, dataset, fmt, where="name > 5", method=method)
    assert resp.status_code == 400
    if method == "GET":
        assert resp.json()["detail"] == (
            "Filter 'name > 5' does not fit the column types of this dataset"
        )


async def test_a_table_that_is_gone_fails_as_before(
    client, login, make_layer, test_db_session
):
    dataset, table = await make_layer(owner=login, source_format="geojson")
    await _run(test_db_session, f"DROP TABLE data.{table} CASCADE")
    with capture_logs() as logs:
        head = await _export(client, dataset, "geojson", method="HEAD")
        get = await _export(client, dataset, "geojson")
    assert (head.status_code, get.status_code) == (200, 500)
    assert get.json()["detail"] == "Export failed"
    assert _failed_checks(logs) == []


async def test_the_statement_timeout_stops_a_long_ogr2ogr_read(
    client, login, make_layer, monkeypatch, ogr_spawns
):
    dataset, _table = await make_layer(
        owner=login, source_format="geojson", extra="pg_sleep(60)::text AS nap"
    )
    real = export_ogr._communicate_with_timeout

    async def _patient(proc, _timeout, *, tool_name):
        return await real(proc, 45, tool_name=tool_name)

    # Only the database's own timeout can end this before the row sleeps out.
    monkeypatch.setattr(export_ogr, "_communicate_with_timeout", _patient)
    monkeypatch.setattr(
        export_ogr, "export_subprocess_timeout_seconds", lambda _deadline: 1
    )
    with capture_logs() as logs:
        resp = await _export(client, dataset, "geojson")
    assert resp.status_code == 500
    assert resp.json()["detail"] == "Export failed"
    (failure,) = [entry for entry in logs if entry["event"] == "export_failed"]
    assert "statement timeout" in failure["reason"]
    (argv,) = ogr_spawns
    assert any(f"SET LOCAL ROLE {_READER}" in arg for arg in argv)


async def test_the_layer_keeps_its_name_when_the_reader_starts_in_data(
    client, superuser, make_layer, test_db_session, tmp_path
):
    """GDAL names a layer without its schema when that is the current schema."""
    database = superuser.url.database
    dataset, _table = await make_layer(owner=superuser)
    await _run(
        test_db_session,
        f'ALTER DATABASE "{database}" SET search_path TO catalog, data, public',
    )
    try:
        resp = await _export(client, dataset, "fgb")
    finally:
        await _run(test_db_session, f'ALTER DATABASE "{database}" RESET search_path')
    assert resp.status_code == 200, resp.text
    assert _read_by(_features("fgb", resp.content, tmp_path)) == {
        (name, _READER) for name in _NAMES
    }
    path = tmp_path / "named.fgb"
    path.write_bytes(resp.content)
    listed = subprocess.run(
        ["ogrinfo", "-so", "-al", str(path)], check=True, capture_output=True, text=True
    ).stdout
    assert f"Layer name: data.{dataset.table_name}\n" in listed


async def test_a_tenant_export_keeps_its_own_reader_and_the_timeout(
    test_db_session, monkeypatch, tmp_path
):
    from app.core.db.tenant_session import current_tenant_var

    tenant = "00000000-0000-0000-0000-000000000001"
    suffix = tenant.replace("-", "_")
    schema, view = f"data_t_{suffix}", f"exp_tenant_{uuid.uuid4().hex[:12]}"
    await _run(
        test_db_session,
        f"CREATE VIEW {schema}.{view} AS SELECT 1 AS gid, current_user::text AS read_as, "
        "current_setting('statement_timeout') AS budget",
    )
    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    monkeypatch.setattr(
        export_ogr, "export_subprocess_timeout_seconds", lambda _deadline: 90
    )
    token = current_tenant_var.set(tenant)
    out = tmp_path / "tenant.csv"
    try:
        await export_ogr.run_ogr2ogr_export(
            view, str(out), "CSV", schema=schema, format_key="csv"
        )
    finally:
        current_tenant_var.reset(token)
        await test_db_session.rollback()
        await _run(test_db_session, f"DROP VIEW {schema}.{view}")
    header, row = out.read_text().splitlines()
    values = dict(zip(header.split(","), row.split(","), strict=True))
    assert values["read_as"] == f"geolens_reader_t_{suffix}"
    assert values["budget"] == "90s"


_POOLER_PORT = os.environ.get("GEOLENS_TEST_PGBOUNCER_PORT")


@pytest.mark.skipif(
    _POOLER_PORT is None,
    reason="GEOLENS_TEST_PGBOUNCER_PORT names no transaction-mode PgBouncer",
)
class TestThroughPgBouncer:
    """One server connection, so anything an export left on it shows afterwards."""

    @pytest.fixture
    def pooled(self, client, superuser, monkeypatch) -> async_sessionmaker:
        url = superuser.url.set(port=int(_POOLER_PORT))
        monkeypatch.setattr(settings, "db_use_external_pooler", True)
        _connect_app(monkeypatch, url)
        return _sessions(url)

    @pytest.mark.parametrize("fmt", list(ExportFormat))
    async def test_an_export_works_and_leaves_nothing_on_the_server_connection(
        self, client, superuser, pooled, make_layer, tmp_path, fmt
    ):
        state = text(
            "SELECT current_user, current_setting('statement_timeout'), "
            "current_setting('search_path'), current_setting('row_security')"
        )
        async with pooled() as session:
            before = (await session.execute(state)).one()
        # The bow tie makes a KML export go through its temporary view.
        rows = _FALLBACK_ROWS if fmt in ("kml", "kmz") else _ROWS
        dataset, _table = await make_layer(rows, owner=superuser)
        resp = await _export(client, dataset, fmt, where=_AS_READER)
        assert resp.status_code == 200, resp.text
        assert _read_by(_features(fmt, resp.content, tmp_path)) == {
            (name, _READER) for name, _wkt in rows
        }
        async with pooled() as session:
            assert (await session.execute(state)).one() == before
