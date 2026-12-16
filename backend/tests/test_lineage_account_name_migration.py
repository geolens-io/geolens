"""Migration 0119 drops the account name from generated lineage sentences only,
keeping the record's embedding."""

from __future__ import annotations

import json
import uuid

import pytest

from tests.alembic_helpers import (
    enterprise_migrations_present,
    fresh_query,
    run_alembic,
)
from tests.factories import create_dataset

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        enterprise_migrations_present(),
        reason=(
            "OSS migration round trip; multi-head under the enterprise overlay — "
            "runs in the no-overlay Pytest Parallel Isolation job instead."
        ),
    ),
]

_DOWN = "0118_refresh_window_indexes"
_DERIVED = {"dataset_id": str(uuid.uuid4()), "operation": "buffer", "params": {}}


async def _migrate() -> None:
    for args in (("downgrade", _DOWN), ("upgrade", "head")):
        result = run_alembic(*args)
        assert result.returncode == 0, (
            f"alembic {' '.join(args)} failed (rc={result.returncode}):\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )


async def _record(session, lineage: str, derived_at: str | None) -> uuid.UUID:
    dataset = await create_dataset(
        session, created_by=None, name=f"lineage {uuid.uuid4().hex[:8]}"
    )
    derived = json.dumps({**_DERIVED, "created_at": derived_at}) if derived_at else None
    await fresh_query(
        "UPDATE catalog.records SET lineage_summary = :l, "
        "derived_from = CAST(:d AS jsonb) WHERE id = :r",
        {"l": lineage, "d": derived, "r": dataset.record_id},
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


async def test_only_the_generated_clause_loses_the_account(test_db_session) -> None:
    name = f"acct{uuid.uuid4().hex[:8]}"
    when = "2026-07-31T10:00:00+00:00"
    generated = await _record(
        test_db_session,
        f'Buffered from "Roads, created by me" by 100 m, created by {name} on '
        "2026-07-31.",
        when,
    )
    spaced = await _record(
        test_db_session,
        f'Clipped from "Roads", created by Doe, {name} Jr on 2026-07-31.',
        when,
    )
    edited = await _record(
        test_db_session,
        f'Buffered from "Roads", created by {name} on 2026-07-31. Checked twice.',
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
    await _embed(generated)
    before = {r: await _state(r, name) for r in (generated, edited, other_date)}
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
        'Clipped from "Roads", created on 2026-07-31.'
    )

    for record_id in (edited, other_date, not_derived, typed):
        untouched = await _state(record_id, name)
        assert name in untouched.lineage_summary

    await _migrate()
    assert (await _state(generated, name)).lineage_summary == after.lineage_summary
