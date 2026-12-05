"""A restored analysis output stays a table GeoLens made, so deleting the dataset drops it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from tests.factories import get_user_id
from tests.test_previous_version_2590 import _relation_exists, _replace, _restore
from tests.test_registered_relation_versions import (
    _FOLLOWUPS,
    _audits,
    _binding,
    _delete,
    _drop_all,
    _kept_names,
    _name,
    _operator_table,
)
from tests.test_restored_bindings_repair import _outcome, _repair

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("_init_tile_pool_for_tests")]


async def _analysis_output(session, prefix: str) -> SimpleNamespace:
    """A table registered as the analysis worker registers its output, with its provenance."""
    from app.processing.ingest.schemas import RegisterRequest
    from app.processing.ingest.service import register_existing_table

    admin_id = await get_user_id(session, "admin")
    table = _name(prefix)
    await _operator_table(session, table)
    dataset = await register_existing_table(
        session,
        RegisterRequest(table_name=table, title=table, visibility="private"),
        SimpleNamespace(id=admin_id),
        managed=True,
    )
    await session.execute(
        text(
            "UPDATE catalog.records SET derived_from = "
            'CAST(\'{"operation": "buffer"}\' AS jsonb) WHERE id = :id'
        ),
        {"id": dataset.record_id},
    )
    await session.commit()
    return SimpleNamespace(id=dataset.id, table_name=table)


def _managed_ref(table: str) -> dict:
    return {"kind": "postgis", "table_name": f"data.{table}", "managed": True}


async def test_a_restored_analysis_output_is_dropped_on_delete(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dataset = await _analysis_output(session, "analysis_restore")
    table = dataset.table_name
    kept = _kept_names(dataset, 1, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)

        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == (
            None,
            _managed_ref(table),
        )

        await _delete(client, admin_auth_header, session, dataset)

        assert not await _relation_exists(session, table)
    finally:
        await _drop_all(session, table, *kept)


async def test_the_repair_binds_a_restored_analysis_output_as_managed(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """An analysis output a 1.35 restore left under an upload binding is bound as GeoLens's table."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dataset = await _analysis_output(session, "analysis_repair")
    table = dataset.table_name
    kept = _kept_names(dataset, 1, 2, 3)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        await session.execute(
            text(
                "UPDATE catalog.datasets SET source_format = 'geojson', "
                "origin_uri = NULL, origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
            ),
            {
                "ref": '{"kind": "upload", "filename": "update.geojson"}',
                "id": dataset.id,
            },
        )
        await session.commit()

        assert _outcome(await _repair(), dataset.id) == "repaired"
        await session.rollback()
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == (
            None,
            _managed_ref(table),
        )
        [audit] = await _audits(session, dataset.id, "dataset.binding_repair")
        assert audit.details["managed"] is True

        await _delete(client, admin_auth_header, session, dataset)

        assert not await _relation_exists(session, table)
    finally:
        await _drop_all(session, table, *kept)
