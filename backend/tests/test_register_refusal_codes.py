"""A bulk registration refusal carries a stable code that the import form translates, and discovery lists views by kind."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.processing.ingest import service
from app.processing.ingest.schemas import (
    ALREADY_REGISTERED_CODE,
    ANALYSIS_OUTPUT_TABLE_CODE,
    VIEW_GID_UNUSABLE_CODE,
    INVALID_TABLE_NAME_CODE,
    MISNAMED_GEOMETRY_CODE,
    MISSING_TABLE_CODE,
    PREVIOUS_VERSION_TABLE_CODE,
    REGISTER_STEP_FAILED_CODE,
    REGISTRATION_REFUSAL_CODES,
    REPEATED_GID_CODE,
    RETIRED_TABLE_NAME_CODE,
    STAGING_TABLE_CODE,
    UNDECLARED_SRID_CODE,
    UNPOPULATED_MATVIEW_CODE,
    UNUSABLE_GID_CODE,
    CURVED_GEOM_4326_CODE,
    VIEW_GEOM_4326_MISSING_CODE,
    VIEW_GID_MISSING_CODE,
    VIEW_SRID_UNDECLARED_CODE,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("_init_tile_pool_for_tests"),
]

_POINT = "ST_SetSRID(ST_MakePoint(0, 0), 4326)::geometry(Point, 4326)"
_HEX = "0123456789abcdef" * 2
_LOCALES_DIR = Path(__file__).resolve().parents[2] / "frontend/src/i18n/locales"

# (code, relation name template, setup SQL). `{t}` is the unique base name.
_CASES = [
    (INVALID_TABLE_NAME_CODE, "Bad-{t}", []),
    (STAGING_TABLE_CODE, "{t}_staging_" + _HEX, []),
    (PREVIOUS_VERSION_TABLE_CODE, "{t}_previous_" + _HEX, []),
    (MISSING_TABLE_CODE, "{t}", []),
    (
        UNPOPULATED_MATVIEW_CODE,
        "{t}",
        ["CREATE MATERIALIZED VIEW data.{t} AS SELECT 1 AS gid WITH NO DATA"],
    ),
    (
        RETIRED_TABLE_NAME_CODE,
        "{t}",
        [
            "CREATE TABLE data.{t} (gid serial PRIMARY KEY)",
            "INSERT INTO catalog.retired_table_names (table_name) VALUES ('{t}')",
        ],
    ),
    (
        MISNAMED_GEOMETRY_CODE,
        "{t}",
        [
            "CREATE TABLE data.{t} "
            "(gid serial PRIMARY KEY, wkb_geometry geometry(Point, 4326))"
        ],
    ),
    (
        UNDECLARED_SRID_CODE,
        "{t}",
        ["CREATE TABLE data.{t} (gid serial PRIMARY KEY, geom geometry(Point))"],
    ),
    (
        VIEW_GEOM_4326_MISSING_CODE,
        "{t}",
        [f"CREATE VIEW data.{{t}} AS SELECT 1 AS gid, {_POINT} AS geom"],
    ),
    (
        VIEW_SRID_UNDECLARED_CODE,
        "{t}",
        ["CREATE VIEW data.{t} AS SELECT 1 AS gid, ST_MakePoint(0, 0) AS geom"],
    ),
    (
        CURVED_GEOM_4326_CODE,
        "{t}",
        [
            "CREATE TABLE data.{t} (gid serial PRIMARY KEY, "
            "geom geometry(Point, 4326), geom_4326 geometry GENERATED ALWAYS AS "
            "(ST_GeomFromText('CIRCULARSTRING(0 0, 1 1, 2 0)', 4326)) STORED)",
            "INSERT INTO data.{t} (geom) VALUES (ST_SetSRID(ST_MakePoint(0, 0), 4326))",
        ],
    ),
    (
        VIEW_GID_UNUSABLE_CODE,
        "{t}",
        ["CREATE VIEW data.{t} AS SELECT 'a'::text AS gid"],
    ),
    (
        CURVED_GEOM_4326_CODE,
        "{t}",
        [
            "CREATE VIEW data.{t} AS SELECT 1 AS gid, "
            f"{_POINT} AS geom, "
            "ST_GeomFromText('CIRCULARSTRING(0 0, 1 1, 2 0)', 4326) AS geom_4326"
        ],
    ),
    (
        VIEW_GID_MISSING_CODE,
        "{t}",
        [
            "CREATE VIEW data.{t} AS SELECT 1 AS id, "
            f"{_POINT} AS geom, {_POINT} AS geom_4326"
        ],
    ),
    (
        UNUSABLE_GID_CODE,
        "{t}",
        ["CREATE TABLE data.{t} (gid text PRIMARY KEY, geom geometry(Point, 4326))"],
    ),
    (
        REPEATED_GID_CODE,
        "{t}",
        ["CREATE VIEW data.{t} AS SELECT * FROM (VALUES (1), (1)) AS v(gid)"],
    ),
]


async def _drop(session, *relations: str) -> None:
    await session.rollback()
    kinds = {"v": "VIEW", "m": "MATERIALIZED VIEW", "r": "TABLE"}
    for relation in relations:
        kind = await session.scalar(
            text("SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:name)"),
            {"name": f"data.{relation}"},
        )
        if kind is not None:
            await session.execute(text(f'DROP {kinds[kind]} data."{relation}"'))
        await session.execute(
            text("DELETE FROM catalog.retired_table_names WHERE table_name = :n"),
            {"n": relation},
        )
    await session.commit()


async def _bulk(client: AsyncClient, headers: dict, table_name: str) -> dict:
    response = await client.post(
        "/ingest/register/bulk/",
        json={"tables": [{"table_name": table_name, "title": "T"}]},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    [item] = response.json()["results"]
    return item


@pytest.mark.parametrize(
    ("code", "name", "setup"),
    _CASES,
    ids=[f"{case[0]}-{i}" for i, case in enumerate(_CASES)],
)
async def test_a_refused_item_carries_its_code(
    client: AsyncClient, admin_auth_header: dict, test_db_session, code, name, setup
) -> None:
    base = f"rc_{uuid.uuid4().hex[:10]}"
    relation = name.format(t=base)
    for statement in setup:
        await test_db_session.execute(text(statement.format(t=base)))
    await test_db_session.commit()
    try:
        item = await _bulk(client, admin_auth_header, relation)

        assert item["status"] == "error", item
        assert item["refusal_code"] == code
        assert item["error"]
    finally:
        await _drop(test_db_session, base)


async def test_registering_a_table_twice_carries_its_code(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    table = f"rc_{uuid.uuid4().hex[:10]}"
    await test_db_session.execute(
        text(f"CREATE TABLE data.{table} (gid serial PRIMARY KEY, name text)")
    )
    await test_db_session.commit()
    first: dict = {}
    try:
        first = await _bulk(client, admin_auth_header, table)
        assert first["status"] == "success", first

        second = await _bulk(client, admin_auth_header, table)

        assert second["refusal_code"] == ALREADY_REGISTERED_CODE
    finally:
        if first.get("dataset_id"):
            await client.delete(
                f"/datasets/{first['dataset_id']}",
                params={"confirm_title": first["title"]},
                headers=admin_auth_header,
            )
        await _drop(test_db_session, table)


async def test_a_failed_preparation_step_carries_its_code(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
) -> None:
    table = f"rc_{uuid.uuid4().hex[:10]}"
    await test_db_session.execute(
        text(f"CREATE TABLE data.{table} (name text, geom geometry(Point, 4326))")
    )
    await test_db_session.commit()

    async def _fail(*args, **kwargs):
        raise RuntimeError("could not lock relation")

    monkeypatch.setattr(service, "add_gid_column", _fail)
    try:
        item = await _bulk(client, admin_auth_header, table)

        assert item["refusal_code"] == REGISTER_STEP_FAILED_CODE
        assert "could not lock relation" not in item["error"]
    finally:
        await _drop(test_db_session, table)


async def test_a_success_carries_no_code(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    table = f"rc_{uuid.uuid4().hex[:10]}"
    await test_db_session.execute(
        text(f"CREATE TABLE data.{table} (gid serial PRIMARY KEY, name text)")
    )
    await test_db_session.commit()
    item: dict = {}
    try:
        item = await _bulk(client, admin_auth_header, table)

        assert item["status"] == "success"
        assert item["refusal_code"] is None
    finally:
        if item.get("dataset_id"):
            await client.delete(
                f"/datasets/{item['dataset_id']}",
                params={"confirm_title": item["title"]},
                headers=admin_auth_header,
            )
        await _drop(test_db_session, table)


async def test_the_tested_codes_are_every_registration_code() -> None:
    tested = {case[0] for case in _CASES} | {
        ALREADY_REGISTERED_CODE,
        ANALYSIS_OUTPUT_TABLE_CODE,
        REGISTER_STEP_FAILED_CODE,
    }
    assert tested == REGISTRATION_REFUSAL_CODES


@pytest.mark.parametrize("locale", ["en", "es", "fr", "de", "zh"])
async def test_every_registration_code_has_a_sentence_in_every_locale(
    locale: str,
) -> None:
    bundle = json.loads((_LOCALES_DIR / locale / "import.json").read_text("utf-8"))

    assert set(bundle["register"]["failure"]) == REGISTRATION_REFUSAL_CODES


async def test_discovery_lists_views_and_materialized_views_by_kind(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    base = f"rc_{uuid.uuid4().hex[:10]}"
    # Created out of name order, so the listing's own ordering shows.
    for statement in (
        f"CREATE MATERIALIZED VIEW data.{base}_c AS SELECT 1 AS gid",
        f"CREATE TABLE data.{base}_a (gid serial PRIMARY KEY)",
        f"CREATE VIEW data.{base}_b AS SELECT 1 AS gid",
    ):
        await test_db_session.execute(text(statement))
    await test_db_session.commit()
    try:
        response = await client.get(
            "/ingest/discover/", params={"limit": 5000}, headers=admin_auth_header
        )

        assert response.status_code == 200, response.text
        listed = {
            t["table_name"]: t
            for t in response.json()["tables"]
            if t["table_name"].startswith(base)
        }
        assert {name: t["kind"] for name, t in listed.items()} == {
            f"{base}_a": "table",
            f"{base}_b": "view",
            f"{base}_c": "materialized_view",
        }
        assert listed[f"{base}_b"]["estimated_rows"] is None
        assert list(listed) == sorted(listed)
    finally:
        await _drop(test_db_session, f"{base}_a", f"{base}_b", f"{base}_c")


async def _discovered(client: AsyncClient, headers: dict, prefix: str) -> dict:
    response = await client.get(
        "/ingest/discover/", params={"limit": 5000}, headers=headers
    )
    assert response.status_code == 200, response.text
    return {
        t["table_name"]: t
        for t in response.json()["tables"]
        if t["table_name"].startswith(prefix)
    }


async def _analysis_job(session, recorded) -> tuple[uuid.UUID, str]:
    """A job row that records ``recorded`` as its output, as the worker writes it."""
    from app.platform.jobs.models import IngestJob
    from tests.factories import get_user_id

    job = IngestJob(
        source_filename="analysis",
        created_by=await get_user_id(session, "admin"),
        status="running",
    )
    session.add(job)
    await session.flush()
    name = f"rc_{uuid.uuid4().hex[:10]}_{job.id.hex[:8]}{uuid.uuid4().hex[:8]}"
    job.user_metadata = {"analysis_out_table": recorded(name)}
    await session.execute(text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY)"))
    await session.commit()
    return job.id, name


@pytest.mark.parametrize(
    "recorded", [lambda name: [name], lambda name: name], ids=["list", "string"]
)
async def test_an_output_its_job_records_is_refused_and_not_discovered(
    client: AsyncClient, admin_auth_header: dict, test_db_session, recorded
) -> None:
    job_id, output = await _analysis_job(test_db_session, recorded)
    try:
        assert output not in await _discovered(client, admin_auth_header, output)

        item = await _bulk(client, admin_auth_header, output)

        assert item["refusal_code"] == ANALYSIS_OUTPUT_TABLE_CODE
    finally:
        await _drop(test_db_session, output)
        await test_db_session.execute(
            text("DELETE FROM catalog.ingest_jobs WHERE id = :id"), {"id": job_id}
        )
        await test_db_session.commit()


async def test_an_operator_table_shaped_like_an_output_registers(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """With no job recording the name, the shape alone refuses nothing."""
    table = f"rc_{uuid.uuid4().hex[:10]}_{_HEX[:16]}"
    await test_db_session.execute(
        text(f"CREATE TABLE data.{table} (gid serial PRIMARY KEY)")
    )
    await test_db_session.commit()
    item: dict = {}
    try:
        assert table in await _discovered(client, admin_auth_header, table)

        item = await _bulk(client, admin_auth_header, table)

        assert item["status"] == "success", item
    finally:
        if item.get("dataset_id"):
            await client.delete(
                f"/datasets/{item['dataset_id']}",
                params={"confirm_title": item["title"]},
                headers=admin_auth_header,
            )
        await _drop(test_db_session, table)


async def test_a_registered_output_answers_already_registered(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    from types import SimpleNamespace

    from app.processing.ingest.schemas import RegisterRequest
    from tests.factories import get_user_id

    job_id, output = await _analysis_job(test_db_session, lambda name: [name])
    try:
        await service.register_existing_table(
            test_db_session,
            RegisterRequest(table_name=output, title=output),
            SimpleNamespace(id=await get_user_id(test_db_session, "admin")),
            managed=True,
        )
        await test_db_session.commit()

        item = await _bulk(client, admin_auth_header, output)

        assert item["refusal_code"] == ALREADY_REGISTERED_CODE
    finally:
        await test_db_session.execute(
            text("DELETE FROM catalog.records WHERE title = :t"), {"t": output}
        )
        await _drop(test_db_session, output)
        await test_db_session.execute(
            text("DELETE FROM catalog.ingest_jobs WHERE id = :id"), {"id": job_id}
        )
        await test_db_session.commit()


async def test_discovery_flags_the_views_registration_always_refuses(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    base = f"rc_{uuid.uuid4().hex[:10]}"
    statements = {
        "nogid": f"CREATE VIEW data.{base}_nogid AS SELECT 1 AS id",
        "no4326": (
            f"CREATE VIEW data.{base}_no4326 AS SELECT 1 AS gid, {_POINT} AS geom"
        ),
        "srid": (
            f"CREATE VIEW data.{base}_srid AS SELECT 1 AS gid, "
            f"ST_MakePoint(0, 0) AS geom, {_POINT} AS geom_4326"
        ),
        "empty": (
            f"CREATE MATERIALIZED VIEW data.{base}_empty AS "
            "SELECT 1 AS gid WITH NO DATA"
        ),
        "badgid": f"CREATE VIEW data.{base}_badgid AS SELECT 'a'::text AS gid",
        "misnamed": (
            f"CREATE VIEW data.{base}_misnamed AS SELECT "
            "ST_SetSRID(ST_MakePoint(0, 0), 4326)::geometry(Point, 4326) "
            "AS wkb_geometry"
        ),
        "retired": f"CREATE TABLE data.{base}_retired (gid serial PRIMARY KEY)",
        "ok": (
            f"CREATE VIEW data.{base}_ok AS SELECT 1 AS gid, "
            f"{_POINT} AS geom, {_POINT} AS geom_4326"
        ),
    }
    for statement in statements.values():
        await test_db_session.execute(text(statement))
    await test_db_session.execute(
        text("INSERT INTO catalog.retired_table_names (table_name) VALUES (:n)"),
        {"n": f"{base}_retired"},
    )
    await test_db_session.commit()
    try:
        listed = await _discovered(client, admin_auth_header, base)

        assert {k: listed[f"{base}_{k}"]["refusal_reason"] for k in statements} == {
            "nogid": VIEW_GID_MISSING_CODE,
            "no4326": VIEW_GEOM_4326_MISSING_CODE,
            "srid": VIEW_SRID_UNDECLARED_CODE,
            "empty": UNPOPULATED_MATVIEW_CODE,
            "badgid": VIEW_GID_UNUSABLE_CODE,
            "misnamed": MISNAMED_GEOMETRY_CODE,
            "retired": RETIRED_TABLE_NAME_CODE,
            "ok": None,
        }
    finally:
        await _drop(test_db_session, *(f"{base}_{k}" for k in statements))


async def test_discovery_lists_a_foreign_table_by_kind(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    base = f"rc_{uuid.uuid4().hex[:10]}"
    try:
        await test_db_session.execute(text(f"CREATE FOREIGN DATA WRAPPER {base}_w"))
        await test_db_session.execute(
            text(f"CREATE SERVER {base}_s FOREIGN DATA WRAPPER {base}_w")
        )
        await test_db_session.execute(
            text(f"CREATE FOREIGN TABLE data.{base} (gid integer) SERVER {base}_s")
        )
        await test_db_session.commit()
    except Exception as exc:  # broad: creating a foreign table needs superuser rights
        await test_db_session.rollback()
        pytest.skip(f"cannot create a foreign table here: {exc}")
    try:
        listed = await _discovered(client, admin_auth_header, base)

        assert listed[base]["kind"] == "foreign_table"
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text(f"DROP FOREIGN TABLE data.{base}"))
        await test_db_session.execute(text(f"DROP SERVER {base}_s"))
        await test_db_session.execute(text(f"DROP FOREIGN DATA WRAPPER {base}_w"))
        await test_db_session.commit()
