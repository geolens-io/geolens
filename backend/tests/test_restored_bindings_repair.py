"""The one-off repair binds a registered table restored under an upload binding as registered again."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from tests.factories import get_user_id
from tests.test_previous_version_2590 import _names, _replace, _restore
from tests.test_registered_relation_versions import (
    _FOLLOWUPS,
    _audits,
    _binding,
    _delete,
    _drop_all,
    _kept_names,
    _name,
    _operator_table,
    _register,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("_init_tile_pool_for_tests")]

_UPLOAD_REF = {"kind": "upload", "filename": "update.geojson"}


@pytest.fixture(autouse=True)
def _replaced_before_the_refusal():
    """Admit the file replacements of a registered table that 1.35 and earlier ran.

    This release refuses them; the datasets this repairs come from installs
    that ran one.
    """
    with patch(
        "app.processing.ingest.tasks_reupload._refuse_operator_relation",
        new=AsyncMock(),
    ):
        yield


async def _restored_under_upload(client: AsyncClient, headers, session, prefix: str):
    """A registered table replaced by a file, restored, then bound as an upload as 1.35 left it."""
    admin_id = await get_user_id(session, "admin")
    table = _name(prefix)
    await _operator_table(session, table)
    dataset = await _register(client, headers, table)
    await _replace(session, dataset, admin_id, ["paris"])
    await _restore(client, headers, session, dataset, 1, **_FOLLOWUPS)
    await session.execute(
        text(
            "UPDATE catalog.datasets SET source_format = 'geojson', "
            "origin_uri = NULL, origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
        ),
        {"ref": '{"kind": "upload", "filename": "update.geojson"}', "id": dataset.id},
    )
    await session.commit()
    return dataset, table, _kept_names(dataset, 1, 2, 3)


async def _repair():
    import app.core.db as db_module
    from app.processing.ingest.restored_bindings import repair_restored_bindings

    async with db_module.async_session() as session:
        return await repair_restored_bindings(session, schema="data")


def _outcome(report, dataset_id) -> str | None:
    if dataset_id in report.repaired:
        return "repaired"
    for reason, ids in report.skipped.items():
        if dataset_id in ids:
            return reason
    return None


async def test_a_restored_registered_table_is_bound_as_registered(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The repair binds it as registered, and a delete then leaves the operator's table."""
    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_restored"
    )
    try:
        report = await _repair()

        assert _outcome(report, dataset.id) == "repaired"
        binding = await _binding(session, dataset.id)
        assert binding.source_format is None
        assert binding.origin_ref == {"kind": "postgis", "table_name": f"data.{table}"}
        [audit] = await _audits(session, dataset.id, "dataset.binding_repair")
        assert audit.user_id is None
        assert audit.details == {
            "relation": f"data.{table}",
            "version_number": 3,
            "restored_from_version": 1,
            "managed": False,
        }

        await _delete(client, admin_auth_header, session, dataset)
        assert await _names(session, table) == ["New York"]
    finally:
        await _drop_all(session, table, *kept)


async def test_a_second_run_changes_nothing(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A dataset the first run repaired is no longer a candidate."""
    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_twice"
    )
    try:
        assert _outcome(await _repair(), dataset.id) == "repaired"
        await session.rollback()
        first = await _binding(session, dataset.id)

        assert _outcome(await _repair(), dataset.id) is None
        await session.rollback()
        assert await _binding(session, dataset.id) == first
    finally:
        await _drop_all(session, table, *kept)


async def test_a_restored_upload_is_left_alone(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A restore of a version a file brought keeps its upload binding."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("repair_upload")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    kept = _kept_names(dataset, 1, 2, 3, 4)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _replace(session, dataset, admin_id, ["london"])
        await _restore(client, admin_auth_header, session, dataset, 2, **_FOLLOWUPS)
        await session.rollback()
        before = await _binding(session, dataset.id)
        assert before.source_format == "geojson"

        assert _outcome(await _repair(), dataset.id) is None
        await session.rollback()
        assert await _binding(session, dataset.id) == before
    finally:
        await _drop_all(session, table, *kept)


_EVIDENCE = {
    "restore_audit_missing": (
        "DELETE FROM catalog.audit_logs WHERE resource_id = :id "
        "AND action = 'dataset.restore'"
    ),
    "restore_audit_disagrees": (
        "UPDATE catalog.audit_logs SET details = jsonb_set(details, "
        "'{restored_from_version}', '2') WHERE resource_id = :id "
        "AND action = 'dataset.restore'"
    ),
    "restored_version_not_registered": (
        "UPDATE catalog.dataset_versions SET source_format = 'geojson' "
        "WHERE dataset_id = :id AND version_number = 1"
    ),
    "restored_version_unrecorded": (
        "UPDATE catalog.dataset_versions SET column_info = NULL "
        "WHERE dataset_id = :id AND version_number = 1"
    ),
    "not_restored": (
        "UPDATE catalog.dataset_versions SET restored_from_version = NULL "
        "WHERE dataset_id = :id AND version_number = 3"
    ),
}


@pytest.mark.parametrize("reason", sorted(_EVIDENCE))
async def test_missing_or_conflicting_evidence_is_skipped(
    client: AsyncClient, test_db_session, admin_auth_header, reason: str
) -> None:
    """Without version rows and a restore audit that agree, the binding is left as it is."""
    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_evidence"
    )
    try:
        await session.execute(text(_EVIDENCE[reason]), {"id": dataset.id})
        await session.commit()

        assert _outcome(await _repair(), dataset.id) == reason
        await session.rollback()
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == ("geojson", _UPLOAD_REF)
    finally:
        await _drop_all(session, table, *kept)


async def test_a_binding_changed_after_the_batch_read_is_skipped(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The binding is read again under the dataset's locks, and a change since the batch skips it."""
    import app.core.db as db_module
    from app.processing.ingest.restored_bindings import _candidates, _repair_one

    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_race"
    )
    try:
        async with db_module.async_session() as repairing:
            [candidate] = [
                row
                for row in await _candidates(repairing, after=uuid.UUID(int=0))
                if row.id == dataset.id
            ]
            await session.execute(
                text(
                    "UPDATE catalog.datasets SET source_format = 'shapefile' "
                    "WHERE id = :id"
                ),
                {"id": dataset.id},
            )
            await session.commit()

            assert await _repair_one(repairing, candidate, schema="data") == "changed"
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == (
            "shapefile",
            _UPLOAD_REF,
        )
    finally:
        await _drop_all(session, table, *kept)


def _run_command() -> subprocess.CompletedProcess:
    """The documented command as a process of its own, against this worker's test database."""
    from tests.conftest import _db_unavailable_reason

    if _db_unavailable_reason is not None:
        pytest.skip(f"Postgres unreachable: {_db_unavailable_reason}")
    backend_dir = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(backend_dir)
    # The command reads settings.database_url, not the test URL. An override
    # wins over POSTGRES_DB, and a dropped one comes back from the repo .env,
    # so blank them: an empty value reads as unset.
    env["POSTGRES_DB"] = os.environ["POSTGRES_DB_TEST"]
    env["DATABASE_URL_OVERRIDE"] = ""
    env["TILE_DATABASE_URL_OVERRIDE"] = ""
    # The worker's bootstrap opens storage, so give it this test's.
    env["STORAGE_PROVIDER"] = "local"
    env["UPLOAD_STAGING_DIR"] = settings.upload_staging_dir
    return subprocess.run(
        [sys.executable, "-m", "scripts.repair_restored_bindings"],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


async def test_the_command_repairs_a_binding_in_a_fresh_process(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Run as its own process, the command binds the restored table as registered."""
    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_process"
    )
    try:
        result = _run_command()

        assert result.returncode == 0, result.stderr
        assert "dataset(s) checked" in result.stdout
        await session.rollback()
        binding = await _binding(session, dataset.id)
        assert binding.source_format is None
        assert binding.origin_ref == {"kind": "postgis", "table_name": f"data.{table}"}
    finally:
        await _drop_all(session, table, *kept)


async def test_the_command_leaves_an_upload_in_a_fresh_process(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Run as its own process with nothing to repair, the command exits 0 and changes nothing."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("repair_process_upload")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    kept = _kept_names(dataset, 1, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.commit()
        before = await _binding(session, dataset.id)
        await session.rollback()

        result = _run_command()

        assert result.returncode == 0, result.stderr
        assert "dataset(s) checked" in result.stdout
        assert await _binding(session, dataset.id) == before
        assert before.source_format == "geojson"
    finally:
        await _drop_all(session, table, *kept)


async def test_a_dataset_whose_table_is_gone_is_skipped(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """With no relation under the dataset's name there is nothing to bind."""
    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_gone"
    )
    moved = f"{table}_moved"
    try:
        await session.execute(text(f'ALTER TABLE "data"."{table}" RENAME TO "{moved}"'))
        await session.commit()

        assert _outcome(await _repair(), dataset.id) == "relation_missing"
        await session.rollback()
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == ("geojson", _UPLOAD_REF)
    finally:
        await _drop_all(session, table, moved, *kept)


async def test_a_restore_chain_rooted_in_a_migrated_row_is_not_registered(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A version first recorded by a migration, with no format and no columns, is never taken for a registration."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("repair_legacy")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    kept = _kept_names(dataset, 1, 2, 3, 4, 5)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        # The row migration 0088 wrote for a version kept before rows
        # recorded their source, as an upload's would read.
        await session.execute(
            text(
                "UPDATE catalog.dataset_versions SET source_filename = NULL, "
                "feature_count = NULL, srid = NULL, geometry_type = NULL, "
                "column_info = NULL, geometry_columns = NULL, "
                "original_srid = NULL, is_3d = NULL, n_dims = NULL "
                "WHERE dataset_id = :id AND version_number = 1"
            ),
            {"id": dataset.id},
        )
        await session.commit()

        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        await session.rollback()
        assert (await _binding(session, dataset.id)).source_format == "geojson"

        await _replace(session, dataset, admin_id, ["london"])
        await _restore(client, admin_auth_header, session, dataset, 3, **_FOLLOWUPS)
        await session.rollback()
        assert (await _binding(session, dataset.id)).source_format == "geojson"

        # The upload binding 1.35 left, whatever the restore above kept.
        await session.execute(
            text(
                "UPDATE catalog.datasets SET origin_uri = NULL, "
                "origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
            ),
            {
                "ref": '{"kind": "upload", "filename": "update.geojson"}',
                "id": dataset.id,
            },
        )
        await session.commit()
        assert _outcome(await _repair(), dataset.id) == "restored_version_unrecorded"
        await session.rollback()
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == ("geojson", _UPLOAD_REF)
    finally:
        await _drop_all(session, table, *kept)


async def test_the_command_exits_1_when_a_dataset_is_held(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A dataset another transaction holds is skipped as locked, and the command asks for a rerun."""
    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_held"
    )
    try:
        await session.execute(
            text("SELECT id FROM catalog.datasets WHERE id = :id FOR UPDATE"),
            {"id": dataset.id},
        )
        result = _run_command()
        await session.rollback()

        assert result.returncode == 1, result.stdout + result.stderr
        assert "locked: " in result.stdout
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == ("geojson", _UPLOAD_REF)
    finally:
        await _drop_all(session, table, *kept)


async def test_a_dataset_whose_repair_raises_does_not_stop_the_rest(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A repair that raises is counted as an error and the next dataset is still repaired."""
    from unittest.mock import patch

    from app.processing.ingest import restored_bindings
    from app.processing.ingest.restored_bindings import exit_status

    session = test_db_session
    one = await _restored_under_upload(client, admin_auth_header, session, "repair_err")
    two = await _restored_under_upload(client, admin_auth_header, session, "repair_err")
    failing, other = sorted([one, two], key=lambda made: made[0].id)
    real = restored_bindings.relation_kind

    async def relation_kind(session, schema, name):
        if name == failing[1]:
            raise RuntimeError("relation read failed")
        return await real(session, schema, name)

    try:
        with patch.object(restored_bindings, "relation_kind", relation_kind):
            report = await _repair()

        assert _outcome(report, failing[0].id) == "error"
        assert _outcome(report, other[0].id) == "repaired"
        assert "error: 1" in report.format()
        assert exit_status(report) == 1
        await session.rollback()
        binding = await _binding(session, failing[0].id)
        assert (binding.source_format, binding.origin_ref) == ("geojson", _UPLOAD_REF)
    finally:
        await _drop_all(session, one[1], *one[2])
        await _drop_all(session, two[1], *two[2])


async def test_a_repair_whose_audit_insert_fails_changes_nothing_and_runs_again(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The binding and its audit row commit together: a failed insert leaves the binding, and a rerun repairs it."""
    from tests.test_restored_upload_binding import _audit_insert_fails_for

    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_audit"
    )
    try:
        with _audit_insert_fails_for(dataset.id):
            assert _outcome(await _repair(), dataset.id) == "error"
        await session.rollback()
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == ("geojson", _UPLOAD_REF)
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []

        assert _outcome(await _repair(), dataset.id) == "repaired"
        assert len(await _audits(session, dataset.id, "dataset.binding_repair")) == 1
    finally:
        await _drop_all(session, table, *kept)


async def test_a_binding_write_that_fails_is_not_reported_as_an_audit_failure(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "repair_flush"
    )
    real_flush = AsyncSession.flush

    async def flush(self, *args, **kwargs):
        if any(getattr(o, "id", None) == dataset.id for o in self.dirty):
            raise RuntimeError("binding write failed")
        return await real_flush(self, *args, **kwargs)

    try:
        with (
            patch.object(AsyncSession, "flush", flush),
            patch("app.platform.audit.report_audit_failure") as reported,
        ):
            assert _outcome(await _repair(), dataset.id) == "error"
        reported.assert_not_called()
    finally:
        await _drop_all(session, table, *kept)
