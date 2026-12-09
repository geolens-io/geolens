"""The repair command's --as-upload: an upload restored from a version the 1.27 upgrade recorded with no source."""

from __future__ import annotations

import json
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
from tests.test_previous_version_2590 import (
    _cleanup,
    _relation_exists,
    _replace,
    _restore,
    _seed,
)
from tests.test_registered_relation_versions import (
    _FOLLOWUPS,
    _audits,
    _binding,
    _drop_all,
    _kept_names,
    _name,
    _operator_table,
    _register,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("_init_tile_pool_for_tests")]

# What migration 0088 wrote for a version kept before versions recorded their
# source: the kept table's name and size, nothing about the data, and the time
# a later replacement kept it rather than the record's creation time.
_AS_MIGRATION_0088_WROTE_IT = text(
    "UPDATE catalog.dataset_versions SET source_format = NULL, "
    "source_filename = NULL, file_hash = NULL, feature_count = NULL, srid = NULL, "
    "geometry_type = NULL, column_info = NULL, geometry_columns = NULL, "
    "original_srid = NULL, is_3d = NULL, n_dims = NULL, uploaded_by = NULL, "
    "uploaded_at = uploaded_at + interval '1 day' "
    "WHERE dataset_id = :id AND version_number = 1"
)


async def _upload_restored_from_a_migrated_version(client, headers, session):
    """An upload replaced by a file, its kept version 1 as 0088 left it, then restored."""
    admin_id, dataset = await _seed(session)
    await _replace(session, dataset, admin_id, ["paris"])
    await session.execute(_AS_MIGRATION_0088_WROTE_IT, {"id": dataset.id})
    await session.commit()
    await _restore(client, headers, session, dataset, 1, **_FOLLOWUPS)
    await session.rollback()
    return dataset


async def _bind(dataset_id, *, apply: bool):
    import app.core.db as db_module
    from app.processing.ingest.restored_bindings import bind_as_upload

    async with db_module.async_session() as session:
        return await bind_as_upload(session, dataset_id, schema="data", apply=apply)


async def _live_format(session, dataset_id) -> str | None:
    await session.rollback()
    return await session.scalar(
        text(
            "SELECT v.source_format FROM catalog.dataset_versions v "
            "JOIN catalog.datasets d ON d.id = v.dataset_id "
            "AND v.version_number = d.current_version WHERE d.id = :id"
        ),
        {"id": dataset_id},
    )


async def _replace_from_a_file(client, headers, dataset, tmp_path: Path):
    upload = tmp_path / "replacement.geojson"
    upload.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "london"},
                        "geometry": {"type": "Point", "coordinates": [0, 51]},
                    }
                ],
            }
        )
    )
    return await client.post(
        f"/datasets/{dataset.id}/reupload",
        headers=headers,
        files={"file": (upload.name, upload.read_bytes(), "application/geo+json")},
    )


async def _delete(client, headers, session, dataset) -> None:
    await session.rollback()
    title = await session.scalar(
        text(
            "SELECT r.title FROM catalog.records r JOIN catalog.datasets d "
            "ON d.record_id = r.id WHERE d.id = :id"
        ),
        {"id": dataset.id},
    )
    await session.rollback()
    response = await client.request(
        "DELETE",
        f"/api/datasets/{dataset.id}",
        json={"confirm_title": title},
        headers=headers,
    )
    assert response.status_code == 204, response.text


async def test_a_dry_run_then_apply_binds_the_upload_and_replace_and_delete_follow(
    client: AsyncClient, test_db_session, admin_auth_header, tmp_path
) -> None:
    """Replace is refused and the live row has no format until --apply; then both treat it as an upload."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        refused = await _replace_from_a_file(
            client, admin_auth_header, dataset, tmp_path
        )
        assert refused.status_code == 409, refused.text

        dry = await _bind(dataset.id, apply=False)
        assert dry.outcome == "would_bind", dry.message
        assert "can't tell it from a table you registered" in dry.message
        assert (
            "a delete drops it, and a replacement keeps it only until pruning "
            "or a version delete drops it." in dry.message
        )
        assert await _live_format(session, dataset.id) is None

        applied = await _bind(dataset.id, apply=True)
        assert applied.outcome == "bound", applied.message
        assert await _live_format(session, dataset.id) == "geojson"
        [audit] = await _audits(session, dataset.id, "dataset.binding_repair")
        assert audit.user_id is None
        assert audit.details == {
            "relation": f"data.{dataset.table_name}",
            "version_number": 3,
            "restored_from_version": 1,
            "migrated_version": 1,
            "as_upload": "geojson",
        }

        again = await _bind(dataset.id, apply=True)
        assert again.outcome == "already_bound", again.message
        assert len(await _audits(session, dataset.id, "dataset.binding_repair")) == 1

        accepted = await _replace_from_a_file(
            client, admin_auth_header, dataset, tmp_path
        )
        assert accepted.status_code < 300, accepted.text
        await session.rollback()
        await session.execute(
            text("DELETE FROM catalog.ingest_jobs WHERE dataset_id = :id"),
            {"id": dataset.id},
        )
        await session.commit()

        await _delete(client, admin_auth_header, session, dataset)
        assert not await _relation_exists(session, dataset.table_name)
    finally:
        await _cleanup(session, dataset)


def _on_version(number: int, assignment: str) -> list[str]:
    return [
        f"UPDATE catalog.dataset_versions SET {assignment} "
        f"WHERE dataset_id = :id AND version_number = {number}"
    ]


# The table under the dataset's name, moved aside.
_MOVE_TABLE = 'ALTER TABLE "data"."{table}" RENAME TO "{table}_moved"'

# Each: the statements that make the history disagree, and the outcome.
_NOT_FROM_A_MIGRATED_VERSION = {
    # One recorded fact on the root is enough to show GeoLens wrote it from
    # the dataset, as it writes a registered table's version.
    "fact_feature_count_zero": (
        _on_version(1, "feature_count = 0"),
        "registration_recorded",
    ),
    "fact_srid": (_on_version(1, "srid = 4326"), "registration_recorded"),
    "fact_geometry_type": (
        _on_version(1, "geometry_type = 'Point'"),
        "registration_recorded",
    ),
    "fact_column_info": (
        _on_version(1, "column_info = '[]'::jsonb"),
        "registration_recorded",
    ),
    "fact_column_info_json_null": (
        _on_version(1, "column_info = 'null'::jsonb"),
        "registration_recorded",
    ),
    "fact_uploaded_by": (
        _on_version(
            1,
            "uploaded_by = (SELECT id FROM catalog.users WHERE username = 'admin')",
        ),
        "registration_recorded",
    ),
    "fact_source_filename": (
        _on_version(1, "source_filename = 'parcels.shp'"),
        "registration_recorded",
    ),
    "fact_file_hash": (
        _on_version(1, f"file_hash = '{'a' * 64}'"),
        "registration_recorded",
    ),
    # Every fact gone, as a registration's row is once its owner's account is
    # deleted, but dated at the record's creation as GeoLens dates it.
    "dated_at_the_records_creation": (
        _on_version(
            1,
            "uploaded_at = (SELECT r.created_at FROM catalog.records r "
            "JOIN catalog.datasets d ON d.record_id = r.id WHERE d.id = :id)",
        ),
        "registration_recorded",
    ),
    "root_with_a_format": (
        _on_version(1, "source_format = 'shapefile'"),
        "not_migrated",
    ),
    "root_row_missing": (
        [
            "DELETE FROM catalog.dataset_versions "
            "WHERE dataset_id = :id AND version_number = 1"
        ],
        "chain_broken",
    ),
    "restore_loop": (_on_version(1, "restored_from_version = 3"), "chain_broken"),
    "not_restored": (_on_version(3, "restored_from_version = NULL"), "not_restored"),
    "live_row_missing": (
        [
            "DELETE FROM catalog.dataset_versions "
            "WHERE dataset_id = :id AND version_number = 3"
        ],
        "changed",
    ),
    "binding_not_upload": (
        ["UPDATE catalog.datasets SET source_format = NULL WHERE id = :id"],
        "binding_not_upload",
    ),
    "not_a_feature_table": (
        [
            "UPDATE catalog.records SET record_type = 'raster_dataset' "
            "WHERE id = (SELECT record_id FROM catalog.datasets WHERE id = :id)"
        ],
        "not_feature_table",
    ),
    "vacant_name": ([_MOVE_TABLE], "relation_missing"),
    "view": (
        [
            _MOVE_TABLE,
            'CREATE VIEW "data"."{table}" AS SELECT * FROM "data"."{table}_moved"',
        ],
        "relation_not_table",
    ),
    "materialized_view": (
        [
            _MOVE_TABLE,
            'CREATE MATERIALIZED VIEW "data"."{table}" AS '
            'SELECT * FROM "data"."{table}_moved"',
        ],
        "relation_not_table",
    ),
}


@pytest.mark.parametrize("case", sorted(_NOT_FROM_A_MIGRATED_VERSION))
async def test_a_dataset_not_restored_from_a_migrated_version_is_refused(
    client: AsyncClient, test_db_session, admin_auth_header, case: str
) -> None:
    """Each refusal names its reason and changes nothing, with or without --apply."""
    session = test_db_session
    statements, outcome = _NOT_FROM_A_MIGRATED_VERSION[case]
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    table = dataset.table_name
    try:
        for statement in statements:
            await session.execute(
                text(statement.format(table=table)), {"id": dataset.id}
            )
        await session.commit()
        before = await _version_formats(session, dataset.id)

        for apply in (False, True):
            result = await _bind(dataset.id, apply=apply)
            assert result.outcome == outcome, result.message
            assert result.message
        assert await _version_formats(session, dataset.id) == before
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
    finally:
        await _drop_all(session, table, f"{table}_moved")
        await _cleanup(session, dataset)


async def _version_formats(session, dataset_id) -> dict[int, str | None]:
    await session.rollback()
    rows = await session.execute(
        text(
            "SELECT version_number, source_format FROM catalog.dataset_versions "
            "WHERE dataset_id = :id"
        ),
        {"id": dataset_id},
    )
    return dict(rows.all())


async def test_an_unknown_dataset_is_not_found(client: AsyncClient) -> None:
    """``client`` points the command's session factory at this worker's test database."""
    for apply in (False, True):
        result = await _bind(uuid.uuid4(), apply=apply)
        assert result.outcome == "not_found", result.message


async def test_a_held_dataset_answers_locked_and_changes_nothing(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """--apply takes the dataset's row lock like a restore or delete and gives up
    without writing; a dry run takes no lock, so it still answers."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        await session.execute(
            text("SELECT 1 FROM catalog.datasets WHERE id = :id FOR UPDATE"),
            {"id": dataset.id},
        )
        result = await _bind(dataset.id, apply=True)
        assert result.outcome == "locked", result.message
        dry = await _bind(dataset.id, apply=False)
        assert dry.outcome == "would_bind", dry.message
        await session.rollback()
        assert await _live_format(session, dataset.id) is None
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
    finally:
        await _cleanup(session, dataset)


async def test_a_dataset_deleted_before_the_locks_is_not_found(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The read under the locks finds no dataset and answers not_found, writing nothing."""
    from app.processing.ingest import restored_bindings

    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    real = restored_bindings._dataset_for_upload
    reads: list[int] = []

    async def _gone_on_the_second_read(db, dataset_id):
        reads.append(1)
        return await real(db, dataset_id) if len(reads) == 1 else None

    try:
        with patch.object(
            restored_bindings, "_dataset_for_upload", _gone_on_the_second_read
        ):
            result = await _bind(dataset.id, apply=True)
        assert result.outcome == "not_found", result.message
        assert len(reads) == 2
        assert await _live_format(session, dataset.id) is None
    finally:
        await _cleanup(session, dataset)


@pytest.fixture
def _replaced_before_the_refusal():
    """Admit the file replacement of a registered table that earlier releases ran."""
    with patch(
        "app.processing.ingest.tasks_reupload._refuse_operator_relation",
        new=AsyncMock(),
    ):
        yield


@pytest.mark.usefixtures("_replaced_before_the_refusal")
async def test_a_registered_tables_version_recorded_before_1_27_is_refused(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A registration's row written by a real replace is refused even with its
    facts and owner gone: it is still dated at the record's creation."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("as_upload_registered")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    kept = _kept_names(dataset, 1, 2, 3)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        # A non-spatial registration records no measured facts, and deleting
        # its owner's account clears uploaded_by. uploaded_at is the one the
        # replace wrote.
        await session.execute(
            text(
                "UPDATE catalog.dataset_versions SET source_filename = NULL, "
                "file_hash = NULL, feature_count = NULL, srid = NULL, "
                "geometry_type = NULL, column_info = NULL, uploaded_by = NULL "
                "WHERE dataset_id = :id AND version_number = 1"
            ),
            {"id": dataset.id},
        )
        await session.commit()
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        await session.rollback()
        before = await _binding(session, dataset.id)
        assert before.source_format == "geojson"

        for apply in (False, True):
            result = await _bind(dataset.id, apply=apply)
            assert result.outcome == "registration_recorded", result.message
        assert await _live_format(session, dataset.id) is None
        assert await _binding(session, dataset.id) == before
    finally:
        await _drop_all(session, table, *kept)


def _run_command(*args: str) -> subprocess.CompletedProcess:
    """The documented command as a process of its own, against this worker's test database."""
    from tests.conftest import _db_unavailable_reason

    if _db_unavailable_reason is not None:
        pytest.skip(f"Postgres unreachable: {_db_unavailable_reason}")
    backend_dir = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(backend_dir)
    # The command reads settings.database_url, not the test URL; blank
    # overrides read as unset.
    env["POSTGRES_DB"] = os.environ["POSTGRES_DB_TEST"]
    env["DATABASE_URL_OVERRIDE"] = ""
    env["TILE_DATABASE_URL_OVERRIDE"] = ""
    env["STORAGE_PROVIDER"] = "local"
    env["UPLOAD_STAGING_DIR"] = settings.upload_staging_dir
    return subprocess.run(
        [sys.executable, "-m", "scripts.repair_restored_bindings", *args],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


async def test_the_command_changes_nothing_without_apply(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Run as its own process, --as-upload prints the change and --apply makes it."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        dry = _run_command("--as-upload", str(dataset.id))
        assert dry.returncode == 0, dry.stderr
        assert "\nWould record live version 3 as" in dry.stdout, dry.stdout
        assert await _live_format(session, dataset.id) is None

        applied = _run_command("--as-upload", str(dataset.id), "--apply")
        assert applied.returncode == 0, applied.stderr
        assert "\nRecorded live version 3 as" in applied.stdout, applied.stdout
        assert await _live_format(session, dataset.id) == "geojson"
    finally:
        await _cleanup(session, dataset)


async def test_apply_without_a_dataset_is_refused() -> None:
    """--apply only makes sense for one named dataset."""
    result = _run_command("--apply")
    assert result.returncode == 2
    assert "--apply goes with --as-upload" in result.stderr


async def test_a_refusal_exits_1(client: AsyncClient) -> None:
    """The command exits 1 with the reason when it refuses."""
    # The client fixture points the staging directory at a writable path.
    missing = uuid.uuid4()
    result = _run_command("--as-upload", str(missing))
    assert result.returncode == 1, result.stdout
    assert f"No dataset has the id {missing}." in result.stdout
