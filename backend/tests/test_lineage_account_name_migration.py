"""Migration 0119 drops the account name from generated lineage sentences only,
keeping the record's embedding."""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.runtime.migration import MigrationStep
from alembic.script import ScriptDirectory

from app.core.config import settings
from app.processing.analysis.provenance import (
    build_derived_from,
    build_lineage_sentence,
)

from tests.alembic_helpers import (
    enterprise_migrations_present,
    fresh_query,
    run_alembic,
)
from tests.factories import create_dataset

_round_trip = pytest.mark.skipif(
    enterprise_migrations_present(),
    reason=(
        "OSS migration round trip; multi-head under the enterprise overlay — "
        "runs in the no-overlay Pytest Parallel Isolation job instead."
    ),
)

_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "0119_lineage_drop_account_name.py"
)
_SPEC = importlib.util.spec_from_file_location("migration_0119", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)

_DOWN = "0118_refresh_window_indexes"
_SOURCE_ID = str(uuid.uuid4())


async def _migrate() -> None:
    for args in (("downgrade", _DOWN), ("upgrade", "head")):
        result = run_alembic(*args)
        assert result.returncode == 0, (
            f"alembic {' '.join(args)} failed (rc={result.returncode}):\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )


async def _record(
    session, lineage: str, derived_at: str | None, **derived
) -> uuid.UUID:
    dataset = await create_dataset(
        session, created_by=None, name=f"lineage {uuid.uuid4().hex[:8]}"
    )
    reference = {
        "dataset_id": _SOURCE_ID,
        "operation": "buffer",
        "params": {},
        **derived,
        "created_at": derived_at,
    }
    await fresh_query(
        "UPDATE catalog.records SET lineage_summary = :l, "
        "derived_from = CAST(:d AS jsonb) WHERE id = :r",
        {
            "l": lineage,
            "d": json.dumps(reference) if derived_at else None,
            "r": dataset.record_id,
        },
    )
    return dataset.record_id


async def _state(record_id: uuid.UUID, needle: str):
    rows = await fresh_query(
        "SELECT lineage_summary, updated_at, "
        "search_vector @@ plainto_tsquery('english', :n) AS found, "
        "(SELECT count(*) FROM catalog.record_embeddings e "
        " WHERE e.record_id = r.id) AS embeddings "
        "FROM catalog.records r WHERE id = :r",
        {"r": record_id, "n": needle},
    )
    return rows[0]


async def _embed(record_id: uuid.UUID) -> None:
    width = (
        await fresh_query(
            "SELECT atttypmod FROM pg_attribute WHERE attrelid = "
            "'catalog.record_embeddings'::regclass AND attname = 'embedding'"
        )
    )[0][0]
    vector = "[" + ",".join(["0.1"] * (width if width > 0 else 3)) + "]"
    await fresh_query(
        "INSERT INTO catalog.record_embeddings "
        "(record_id, embedding, model_name, content_hash) "
        "VALUES (:r, CAST(:v AS vector), 'probe', 'probe')",
        {"r": record_id, "v": vector},
    )


@pytest.mark.parametrize(
    ("operation", "params", "titles"),
    [
        ("buffer", {"distance_meters": 12345.678}, {}),
        ("buffer", {}, {}),
        ("centroid", {}, {}),
        ("clip", {"mask_source": "layer"}, {"mask_title": 'Zone "A"'}),
        ("clip", {"mask_source": "layer"}, {}),
        ("clip", {"mask_source": "drawn"}, {}),
        ("dissolve", {"by_field": "kind, created by x"}, {}),
        ("dissolve", {}, {}),
        ("spatial_join", {}, {"join_title": "Parcels"}),
        ("intersect", {}, {}),
        ("select_by_location", {"mask_source": "layer"}, {"mask_title": " "}),
        ("select_by_location", {"mask_source": "drawn"}, {}),
        ("measure", {}, {}),
        ("hot_spot", {}, {}),
    ],
)
@pytest.mark.parametrize("source_filter", [None, {"property": "kind"}])
def test_every_generated_form_loses_the_account(
    operation, params, titles, source_filter
) -> None:
    when = datetime(2026, 7, 31, 10, tzinfo=timezone.utc)
    current = build_lineage_sentence(
        operation=operation,
        source_title="Roads, created by me",
        params=params,
        created_at=when,
        source_filter=source_filter,
        **titles,
    )
    derived = build_derived_from(
        source_dataset_id=str(uuid.uuid4()),
        operation=operation,
        params=params,
        created_at=when,
        source_filter=source_filter,
    )
    old = current.replace(", created on ", ", created by Doe, created by Bob on ")
    assert migration._without_account(old, derived) == current


@_round_trip
@pytest.mark.anyio
async def test_only_the_generated_clause_loses_the_account(test_db_session) -> None:
    name = f"acct{uuid.uuid4().hex[:8]}"
    when = "2026-07-31T10:00:00+00:00"
    by_100 = {"params": {"distance_meters": 100}}
    generated = await _record(
        test_db_session,
        f'Buffered from "Roads, created by me" by 100 m, created by {name} on '
        "2026-07-31.",
        when,
        **by_100,
    )
    spaced = await _record(
        test_db_session,
        f'Clipped from "Roads" to a drawn area, created by Doe, {name} Jr on '
        "2026-07-31.",
        when,
        operation="clip",
        params={"mask_source": "drawn"},
    )
    delimited = await _record(
        test_db_session,
        f'Buffered from "Roads" by 100 m, created by {name}, created by Bob on '
        "2026-07-31.",
        when,
        **by_100,
    )
    filtered = await _record(
        test_db_session,
        f'Buffered from "Roads", using its features filtered on kind, created by '
        f"{name} on 2026-07-31.",
        when,
        source_filter={"op": "=", "args": [{"property": "kind"}, "x"]},
    )
    same_day = await _record(
        test_db_session,
        f'Buffered from "Roads", created by {name} on 2026-07-31. Reviewed on '
        "2026-07-31.",
        when,
    )
    edited = await _record(
        test_db_session,
        f'Buffered from "Roads", created by {name} on 2026-07-31. Checked twice.',
        when,
    )
    edited_before = await _record(
        test_db_session,
        f'Buffered from "Roads" after manual review, created by {name} on 2026-07-31.',
        when,
    )
    other_date = await _record(
        test_db_session,
        f'Buffered from "Roads", created by {name} on 2025-01-01.',
        when,
    )
    not_derived = await _record(
        test_db_session,
        f'Buffered from "Roads", created by {name} on 2026-07-31.',
        None,
    )
    typed = await _record(
        test_db_session,
        f"Surveyed in the field, created by {name} on 2026-07-31.",
        when,
    )
    untouched = (same_day, edited, edited_before, other_date, not_derived, typed)
    await _embed(generated)
    before = {r: await _state(r, name) for r in (generated, *untouched)}
    assert before[generated].found

    await test_db_session.commit()
    await _migrate()

    after = await _state(generated, name)
    assert after.lineage_summary == (
        'Buffered from "Roads, created by me" by 100 m, created on 2026-07-31.'
    )
    assert after.updated_at == before[generated].updated_at
    assert not after.found
    assert after.embeddings == 1
    assert (await _state(spaced, name)).lineage_summary == (
        'Clipped from "Roads" to a drawn area, created on 2026-07-31.'
    )
    assert (await _state(delimited, name)).lineage_summary == (
        'Buffered from "Roads" by 100 m, created on 2026-07-31.'
    )
    assert (await _state(filtered, name)).lineage_summary == (
        'Buffered from "Roads", using its features filtered on kind, created on '
        "2026-07-31."
    )

    for record_id in untouched:
        kept = await _state(record_id, name)
        assert kept.lineage_summary == before[record_id].lineage_summary

    await _migrate()
    assert (await _state(generated, name)).lineage_summary == after.lineage_summary


@pytest.fixture
def previous_revision():
    try:
        down = run_alembic("downgrade", _DOWN)
        assert down.returncode == 0, down.stderr
        yield
    finally:
        up = run_alembic("upgrade", "head")
        assert up.returncode == 0, up.stderr


@_round_trip
@pytest.mark.rls
def test_filtered_owner_cannot_stamp_partial_lineage(previous_revision) -> None:
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    generated = 'Buffered from "Roads", created by Lee on 2026-07-31.'
    edited = f"{generated} Checked by hand."
    rewritten = 'Buffered from "Roads", created on 2026-07-31.'
    scripts = ScriptDirectory("alembic")
    revision = scripts.get_revision(migration.revision)
    step = MigrationStep.upgrade_from_script(scripts.revision_map, revision)
    role = f"m0119_{uuid.uuid4().hex}"
    # Keep the records, role and forced policies inside one rollback.
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=sqlalchemy.pool.NullPool
    )
    with engine.connect() as conn:
        sql = conn.exec_driver_sql

        def insert(tenant, lineage):
            return conn.execute(
                sqlalchemy.text(
                    "INSERT INTO catalog.records "
                    "(title, visibility, record_status, tenant_id, lineage_summary, derived_from) "
                    "VALUES ('Roads', 'private', 'draft', :tenant, :lineage, "
                    "jsonb_build_object('operation', 'buffer', 'created_at', '2026-07-31')) "
                    "RETURNING id"
                ),
                {"tenant": tenant, "lineage": lineage},
            ).scalar_one()

        def summaries():
            return dict(
                conn.execute(
                    sqlalchemy.text(
                        "SELECT id, lineage_summary FROM catalog.records "
                        "WHERE tenant_id IN (:a, :b)"
                    ),
                    {"a": tenant_a, "b": tenant_b},
                ).all()
            )

        first = insert(tenant_a, generated)
        second = insert(tenant_b, generated)
        custom = insert(tenant_b, edited)
        sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        sql(f"GRANT USAGE ON SCHEMA catalog TO {role}")
        sql(f"ALTER TABLE catalog.records OWNER TO {role}")
        sql(f"ALTER TABLE catalog.alembic_version OWNER TO {role}")
        sql("ALTER TABLE catalog.records ENABLE ROW LEVEL SECURITY")
        sql("ALTER TABLE catalog.records FORCE ROW LEVEL SECURITY")
        sql(f"SET LOCAL app.current_tenant = '{tenant_a}'")
        sql(f"SET LOCAL ROLE {role}")
        assert summaries() == {first: generated}

        context = MigrationContext.configure(
            conn, opts={"version_table_schema": "catalog", "fn": lambda *_: [step]}
        )
        with Operations.context(context):
            with pytest.raises(
                sqlalchemy.exc.ProgrammingError, match="row-level security"
            ):
                with conn.begin_nested():
                    context.run_migrations()
            assert context.get_current_revision() == _DOWN
            sql("RESET ROLE")
            assert summaries() == {first: generated, second: generated, custom: edited}
            context.run_migrations()
            assert context.get_current_revision() == migration.revision
            assert summaries() == {first: rewritten, second: rewritten, custom: edited}
            late = insert(tenant_a, generated)
            assert summaries()[late] == generated
        sql(f"SET LOCAL ROLE {role}")
        assert sql("SELECT row_security_active('catalog.records')").scalar_one()


@pytest.mark.anyio
async def test_a_row_edited_after_the_read_is_left_alone(test_db_session) -> None:
    name = f"acct{uuid.uuid4().hex[:8]}"
    generated = f'Buffered from "Roads", created by {name} on 2026-07-31.'
    when = "2026-07-31T10:00:00+00:00"
    fresh = await _record(test_db_session, generated, when)
    stale = await _record(test_db_session, generated, when)
    await test_db_session.commit()
    derived = json.dumps(
        {
            "dataset_id": _SOURCE_ID,
            "operation": "buffer",
            "params": {},
            "created_at": when,
        }
    )
    read = [
        SimpleNamespace(id=record_id, lineage_summary=generated, derived=derived)
        for record_id in (fresh, stale)
    ]
    edited = f"{generated} Checked by hand."
    await fresh_query(
        "UPDATE catalog.records SET lineage_summary = :l WHERE id = :r",
        {"l": edited, "r": stale},
    )

    engine = sqlalchemy.create_engine(settings.test_database_url_sync)
    try:
        with engine.begin() as conn:
            migration._rewrite(conn, read)
    finally:
        engine.dispose()

    assert (await _state(fresh, name)).lineage_summary == (
        'Buffered from "Roads", created on 2026-07-31.'
    )
    assert (await _state(stale, name)).lineage_summary == edited
