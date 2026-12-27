"""The repair command's --as-upload and --as-service: an upload or service copy restored from a version the 1.27 upgrade recorded with no source."""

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
from tests.repo_paths import repo_root
from tests.test_previous_version_2590 import (
    _cleanup,
    _names,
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


def _service_ref(dataset_id: uuid.UUID) -> dict[str, str]:
    # The worker shares the admin's catalog across tests, including source bindings.
    return {
        "kind": "service",
        "service_type": "wfs",
        "url": f"https://example.com/{dataset_id}/wfs",
        "layer_id": "roads",
    }


# A service copy: its binding and the version a refresh brought name the service.
_AS_A_SERVICE_COPY = [
    text(
        "UPDATE catalog.datasets SET source_format = 'wfs', "
        "source_filename = NULL, origin_uri = NULL, "
        "origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
    ),
    text(
        "UPDATE catalog.dataset_versions SET source_format = 'wfs', "
        "source_filename = NULL, file_hash = NULL "
        "WHERE dataset_id = :id AND version_number = 2"
    ),
]


async def _upload_restored_from_a_migrated_version(
    client, headers, session, origin: str = "upload"
):
    """An upload or service copy replaced once, its kept version 1 as 0088 left it, then restored."""
    admin_id, dataset = await _seed(session)
    await _replace(session, dataset, admin_id, ["paris"])
    await session.execute(_AS_MIGRATION_0088_WROTE_IT, {"id": dataset.id})
    if origin == "service":
        for statement in _AS_A_SERVICE_COPY:
            await session.execute(
                statement,
                {"id": dataset.id, "ref": json.dumps(_service_ref(dataset.id))},
            )
    await session.commit()
    await _restore(client, headers, session, dataset, 1, **_FOLLOWUPS)
    await session.rollback()
    return dataset


async def _bind(dataset_id, *, apply: bool, origin: str = "upload"):
    import app.core.db as db_module
    from app.processing.ingest import restored_bindings

    bind = getattr(restored_bindings, f"bind_as_{origin}")
    async with db_module.async_session() as session:
        return await bind(session, dataset_id, schema="data", apply=apply)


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
            "creation record, which shows whether it was registered, was not there to check"
            in dry.message
        )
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


async def test_a_service_copy_is_bound_and_a_delete_then_drops_its_table(
    client: AsyncClient, test_db_session, admin_auth_header, tmp_path
) -> None:
    """--as-service records the service's format on the live row, so a replace is accepted and a delete drops the table."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session, "service"
    )
    try:
        refused = await _replace_from_a_file(
            client, admin_auth_header, dataset, tmp_path
        )
        assert refused.status_code == 409, refused.text

        dry = await _bind(dataset.id, apply=False, origin="service")
        assert dry.outcome == "would_bind", dry.message
        assert "as a copy of the dataset's 'wfs' service" in dry.message
        assert "contradicts a service copy" in dry.message
        assert "https://example.com" not in dry.message
        assert await _live_format(session, dataset.id) is None

        applied = await _bind(dataset.id, apply=True, origin="service")
        assert applied.outcome == "bound", applied.message
        assert await _live_format(session, dataset.id) == "wfs"
        await session.rollback()
        binding = await _binding(session, dataset.id)
        assert (binding.source_format, binding.origin_ref) == (
            "wfs",
            _service_ref(dataset.id),
        )
        [audit] = await _audits(session, dataset.id, "dataset.binding_repair")
        assert audit.user_id is None
        assert audit.details == {
            "relation": f"data.{dataset.table_name}",
            "version_number": 3,
            "restored_from_version": 1,
            "migrated_version": 1,
            "as_service": "wfs",
        }

        again = await _bind(dataset.id, apply=True, origin="service")
        assert again.outcome == "already_bound", again.message

        await _delete(client, admin_auth_header, session, dataset)
        assert not await _relation_exists(session, dataset.table_name)
    finally:
        await _cleanup(session, dataset)


# Each: the format the creation recorded, and the one --as-upload records for
# data restored from version 1 of a dataset a GeoJSON file replaced.
_CREATED_AS = {
    "a_shapefile": ("'shapefile'", "shapefile"),
    "a_service_copy": ("'wfs'", "geojson"),
}


@pytest.mark.parametrize("case", sorted(_CREATED_AS))
async def test_an_upload_is_bound_with_the_upload_format_it_was_created_with(
    client: AsyncClient, test_db_session, admin_auth_header, case: str
) -> None:
    """The creation's upload format is recorded rather than the replacement's; any other format leaves the dataset's own."""
    session = test_db_session
    created, recorded = _CREATED_AS[case]
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        await session.execute(text(_created_with(created)), {"id": dataset.id})
        await session.commit()
        dry = await _bind(dataset.id, apply=False)
        assert dry.outcome == "would_bind", dry.message
        assert "was not there to check" not in dry.message
        assert f"as a {recorded!r} upload" in dry.message
        result = await _bind(dataset.id, apply=True)
        assert result.outcome == "bound", result.message
        assert await _live_format(session, dataset.id) == recorded
        [audit] = await _audits(session, dataset.id, "dataset.binding_repair")
        assert audit.details["as_upload"] == recorded
    finally:
        await _cleanup(session, dataset)


def _audit_insert_fails_for(dataset_id):
    """Make the ``audit_logs`` insert of ``dataset_id``'s events raise."""
    from app.modules.audit import service

    real = service.log_action

    async def log_action(session, **fields):
        if fields.get("resource_id") == dataset_id:
            raise RuntimeError("audit insert failed")
        return await real(session, **fields)

    return patch.object(service, "log_action", log_action)


@pytest.mark.parametrize("origin", ["upload", "service"])
async def test_a_failed_audit_insert_leaves_the_version_to_bind_again(
    client: AsyncClient, test_db_session, admin_auth_header, origin: str
) -> None:
    """The format and its audit row commit together: when the insert fails nothing is recorded, and a rerun binds."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session, origin
    )
    try:
        with _audit_insert_fails_for(dataset.id), pytest.raises(RuntimeError):
            await _bind(dataset.id, apply=True, origin=origin)
        assert await _live_format(session, dataset.id) is None
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []

        result = await _bind(dataset.id, apply=True, origin=origin)
        assert result.outcome == "bound", result.message
        assert len(await _audits(session, dataset.id, "dataset.binding_repair")) == 1
    finally:
        await _cleanup(session, dataset)


_CREATE_EVENT_WITHOUT_A_FORMAT = (
    "INSERT INTO catalog.audit_logs (id, action, resource_type, resource_id, "
    "details, created_at) VALUES (gen_random_uuid(), 'dataset.create', "
    "'dataset', :id, jsonb_build_object('title', 'seed'), now())"
)

# Each: the creation records, and what the dry run says about them.
_CREATION_NOTES = {
    "none": ([], "was not there to check"),
    "two": (
        ["'geojson'", "'geojson'"],
        "has more than one creation record, so none was checked",
    ),
    "without_a_format": (
        [None],
        "creation record names no format, so it can't show",
    ),
    "one_with_a_format": (["'geojson'"], None),
}


@pytest.mark.parametrize("case", sorted(_CREATION_NOTES))
async def test_the_dry_run_says_why_the_creation_record_was_not_checked(
    client: AsyncClient, test_db_session, admin_auth_header, case: str
) -> None:
    """The dry run and the change name a missing, repeated or formatless creation record; one with a format adds no note."""
    session = test_db_session
    formats, note = _CREATION_NOTES[case]
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        for source_format in formats:
            statement = (
                _CREATE_EVENT_WITHOUT_A_FORMAT
                if source_format is None
                else _created_with(source_format)
            )
            await session.execute(text(statement), {"id": dataset.id})
        await session.commit()

        notes = [text_ for _, text_ in _CREATION_NOTES.values() if text_]
        for apply, outcome in ((False, "would_bind"), (True, "bound")):
            result = await _bind(dataset.id, apply=apply)
            assert result.outcome == outcome, result.message
            shown = [text_ for text_ in notes if text_ in result.message]
            assert shown == ([note] if note else []), result.message
    finally:
        await _cleanup(session, dataset)


def _on_version(number: int, assignment: str) -> list[str]:
    return [
        f"UPDATE catalog.dataset_versions SET {assignment} "
        f"WHERE dataset_id = :id AND version_number = {number}"
    ]


# The table under the dataset's name, moved aside.
_MOVE_TABLE = 'ALTER TABLE "data"."{table}" RENAME TO "{table}_moved"'


def _created_with(source_format: str) -> str:
    """The ``dataset.create`` event create_dataset writes, with ``source_format`` as SQL."""
    return (
        "INSERT INTO catalog.audit_logs (id, action, resource_type, "
        "resource_id, details, created_at) VALUES (gen_random_uuid(), "
        "'dataset.create', 'dataset', :id, jsonb_build_object('title', "
        f"'seed', 'source_format', {source_format}), now())"
    )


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
    "bound_as_registered": (
        ["UPDATE catalog.datasets SET source_format = NULL WHERE id = :id"],
        "binding_not_{origin}",
    ),
    # Version 1 is the data the dataset was created with.
    "created_as_a_registration": (
        [_created_with("NULL")],
        "registered_at_creation",
    ),
    "created_with_an_empty_format": (
        [_created_with("''")],
        "registered_at_creation",
    ),
    "created_twice_once_as_a_registration": (
        [_created_with("'geojson'"), _created_with("NULL")],
        "registered_at_creation",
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


# Each: what makes the service a service copy records disagree, and the outcome.
_NOT_A_RECORDED_SERVICE = {
    "no_source_record": (
        ["UPDATE catalog.datasets SET origin_ref = NULL WHERE id = :id"],
        "service_reference_missing",
    ),
    "no_url": (
        ["UPDATE catalog.datasets SET origin_ref = origin_ref - 'url' WHERE id = :id"],
        "service_reference_missing",
    ),
    "no_layer": (
        [
            "UPDATE catalog.datasets SET origin_ref = origin_ref - 'layer_id' "
            "WHERE id = :id"
        ],
        "service_reference_missing",
    ),
    "an_empty_layer": (
        [
            "UPDATE catalog.datasets SET origin_ref = origin_ref || "
            "jsonb_build_object('layer_id', '') WHERE id = :id"
        ],
        "service_reference_missing",
    ),
    "arcgis_without_a_layer": (
        [
            "UPDATE catalog.datasets SET source_format = 'arcgis_featureserver', "
            "origin_ref = origin_ref || jsonb_build_object("
            "'service_type', 'arcgis_featureserver', 'layer_id', '') WHERE id = :id"
        ],
        "service_reference_missing",
    ),
    "another_service_type": (
        [
            "UPDATE catalog.datasets SET origin_ref = origin_ref || "
            "jsonb_build_object('service_type', 'arcgis_featureserver') "
            "WHERE id = :id"
        ],
        "service_reference_disagrees",
    ),
    "an_uploads_source_record": (
        [
            "UPDATE catalog.datasets SET origin_ref = jsonb_build_object("
            "'kind', 'upload', 'filename', 'roads.geojson') WHERE id = :id"
        ],
        "service_reference_disagrees",
    ),
}

_REFUSALS = [
    *(
        (origin, case)
        for origin in ("upload", "service")
        for case in sorted(_NOT_FROM_A_MIGRATED_VERSION)
    ),
    *(("service", case) for case in sorted(_NOT_A_RECORDED_SERVICE)),
]


@pytest.mark.parametrize(("origin", "case"), _REFUSALS)
async def test_a_dataset_not_restored_from_a_migrated_version_is_refused(
    client: AsyncClient, test_db_session, admin_auth_header, origin: str, case: str
) -> None:
    """Each refusal names its reason and changes nothing, with or without --apply."""
    session = test_db_session
    statements, outcome = {
        **_NOT_FROM_A_MIGRATED_VERSION,
        **_NOT_A_RECORDED_SERVICE,
    }[case]
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session, origin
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
            result = await _bind(dataset.id, apply=apply, origin=origin)
            assert result.outcome == outcome.format(origin=origin), result.message
            assert result.message
            if case == "root_row_missing":
                assert "UPGRADING.md shows how to check" in result.message
        assert await _version_formats(session, dataset.id) == before
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
    finally:
        await _drop_all(session, table, f"{table}_moved")
        await _cleanup(session, dataset)


@pytest.mark.parametrize("layer_id", [0, "0"])
async def test_a_copy_of_arcgis_layer_0_is_bound(
    client: AsyncClient, test_db_session, admin_auth_header, layer_id
) -> None:
    """ArcGIS layer 0, stored as a number or as "0", is a layer to copy from."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session, "service"
    )
    try:
        await session.execute(
            text(
                "UPDATE catalog.datasets SET source_format = 'arcgis_featureserver', "
                "origin_ref = origin_ref || jsonb_build_object('service_type', "
                "'arcgis_featureserver', 'layer_id', CAST(:layer AS jsonb)) "
                "WHERE id = :id"
            ),
            {"id": dataset.id, "layer": json.dumps(layer_id)},
        )
        await session.commit()
        result = await _bind(dataset.id, apply=True, origin="service")
        assert result.outcome == "bound", result.message
        assert await _live_format(session, dataset.id) == "arcgis_featureserver"
    finally:
        await _cleanup(session, dataset)


@pytest.mark.parametrize(
    ("bound", "named"), [("upload", "service"), ("service", "upload")]
)
async def test_a_dataset_named_as_the_other_origin_is_refused(
    client: AsyncClient, test_db_session, admin_auth_header, bound: str, named: str
) -> None:
    """--as-upload refuses a service copy and --as-service an upload."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session, bound
    )
    try:
        for apply in (False, True):
            result = await _bind(dataset.id, apply=apply, origin=named)
            assert result.outcome == f"binding_not_{named}", result.message
        assert await _live_format(session, dataset.id) is None
    finally:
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


# A dataset's rows another change can hold, as a restore or delete takes them.
HELD_ROWS = {
    "dataset": "SELECT 1 FROM catalog.datasets WHERE id = :id FOR UPDATE",
    "jobs": "SELECT 1 FROM catalog.ingest_jobs WHERE dataset_id = :id FOR UPDATE",
}


@pytest.mark.parametrize("held", sorted(HELD_ROWS))
async def test_a_held_dataset_answers_locked_and_changes_nothing(
    client: AsyncClient, test_db_session, admin_auth_header, held: str
) -> None:
    """--apply takes the dataset's job and row locks like a restore or delete and
    gives up without writing; a dry run takes no lock, so it still answers."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        locked = await session.execute(text(HELD_ROWS[held]), {"id": dataset.id})
        assert locked.all()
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
    real = restored_bindings._dataset_to_bind
    reads: list[int] = []

    async def _gone_on_the_second_read(db, dataset_id):
        reads.append(1)
        return await real(db, dataset_id) if len(reads) == 1 else None

    try:
        with patch.object(
            restored_bindings, "_dataset_to_bind", _gone_on_the_second_read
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


async def test_the_command_binds_a_service_copy_only_with_apply(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Run as its own process, --as-service prints the change and --apply makes it."""
    session = test_db_session
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session, "service"
    )
    try:
        dry = _run_command("--as-service", str(dataset.id))
        assert dry.returncode == 0, dry.stderr
        assert "\nWould record live version 3 as a copy" in dry.stdout, dry.stdout
        assert await _live_format(session, dataset.id) is None

        applied = _run_command("--as-service", str(dataset.id), "--apply")
        assert applied.returncode == 0, applied.stderr
        assert "\nRecorded live version 3 as a copy" in applied.stdout, applied.stdout
        assert await _live_format(session, dataset.id) == "wfs"
    finally:
        await _cleanup(session, dataset)


def _documented_case_3_statement() -> str:
    """The statement UPGRADING.md gives for an upload restored before 1.27 from a version with no row."""
    try:
        path = repo_root(__file__) / "UPGRADING.md"
    except AssertionError:
        path = None
    if path is None or not path.exists():
        # CI runs the suite from a full checkout, so the statement is always checked there.
        assert not os.environ.get("CI"), "UPGRADING.md is missing from the CI checkout"
        pytest.skip(
            "UPGRADING.md is not in this checkout; the API container does not mount it"
        )
    upgrading = path.read_text()
    [statement] = [
        block.split("```", 1)[0]
        for block in upgrading.split("```sql\n")[1:]
        if "dataset.binding_repair" in block.split("```", 1)[0]
    ]
    return statement


_NO_VERSION_1_ROW = (
    "DELETE FROM catalog.dataset_versions WHERE dataset_id = :id AND version_number = 1"
)

# Each: what the record holds, and the format the documented statement records, if any.
_CASE_3_RECORDS = {
    "an_import": ([_NO_VERSION_1_ROW, _created_with("'geojson'")], "geojson"),
    # Created from a shapefile, then replaced from a GeoJSON file.
    "an_import_of_another_format": (
        [_NO_VERSION_1_ROW, _created_with("'shapefile'")],
        "shapefile",
    ),
    "version_1_has_a_row": ([_created_with("'geojson'")], None),
    "no_create_event": ([_NO_VERSION_1_ROW], None),
    "created_as_a_registration": ([_NO_VERSION_1_ROW, _created_with("NULL")], None),
    "created_with_an_empty_format": (
        [_NO_VERSION_1_ROW, _created_with("''")],
        None,
    ),
    # A refresh reads the service from the dataset row, which the statement doesn't set.
    "created_from_a_service": ([_NO_VERSION_1_ROW, _created_with("'wfs'")], None),
    "created_twice": (
        [_NO_VERSION_1_ROW, _created_with("'geojson'"), _created_with("'geojson'")],
        None,
    ),
    "one_create_event_a_registration": (
        [_NO_VERSION_1_ROW, _created_with("'geojson'"), _created_with("NULL")],
        None,
    ),
    "not_restored_from_version_1": (
        [
            _NO_VERSION_1_ROW,
            _created_with("'geojson'"),
            "UPDATE catalog.dataset_versions SET restored_from_version = 2 "
            "WHERE dataset_id = :id AND version_number = 3",
        ],
        None,
    ),
}


@pytest.mark.parametrize("case", sorted(_CASE_3_RECORDS))
async def test_the_documented_case_3_statement_records_only_an_import(
    client: AsyncClient, test_db_session, admin_auth_header, case: str
) -> None:
    """The UPGRADING.md statement records the format, with an audit event, only when the record shows an import."""
    session = test_db_session
    statements, recorded = _CASE_3_RECORDS[case]
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        for statement in statements:
            await session.execute(text(statement), {"id": dataset.id})
        await session.commit()

        documented = _documented_case_3_statement().replace(
            "<dataset_id>", str(dataset.id)
        )
        result = await session.execute(text(documented))
        assert result.rowcount == int(recorded is not None)
        await session.commit()
        # A second run finds the live row already recorded.
        again = await session.execute(text(documented))
        assert again.rowcount == 0
        await session.commit()

        assert await _live_format(session, dataset.id) == recorded
        audits = await _audits(session, dataset.id, "dataset.binding_repair")
        assert len(audits) == int(recorded is not None)
        if recorded:
            assert audits[0].details == {
                "relation": f"data.{dataset.table_name}",
                "version_number": 3,
                "restored_from_version": 1,
                "recorded_format": recorded,
            }
            await _delete(client, admin_auth_header, session, dataset)
            assert not await _relation_exists(session, dataset.table_name)
    finally:
        await _cleanup(session, dataset)


@pytest.mark.usefixtures("_replaced_before_the_refusal")
@pytest.mark.parametrize("version_1_row", ["kept", "gone"])
async def test_the_documented_case_3_statement_leaves_a_restored_registered_table(
    client: AsyncClient, test_db_session, admin_auth_header, version_1_row: str
) -> None:
    """Pasted for a registered table a 1.35 restore left bound as an upload, the statement changes nothing and a delete leaves the operator's rows."""
    from tests.test_restored_bindings_repair import _restored_under_upload

    session = test_db_session
    dataset, table, kept = await _restored_under_upload(
        client, admin_auth_header, session, "case3_registered"
    )
    try:
        if version_1_row == "gone":
            await session.execute(text(_NO_VERSION_1_ROW), {"id": dataset.id})
            await session.commit()
        assert await _live_format(session, dataset.id) is None

        documented = _documented_case_3_statement().replace(
            "<dataset_id>", str(dataset.id)
        )
        result = await session.execute(text(documented))
        assert result.rowcount == 0
        await session.commit()

        assert await _live_format(session, dataset.id) is None
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
        await _delete(client, admin_auth_header, session, dataset)
        assert await _names(session, table) == ["New York"]
    finally:
        await _drop_all(session, table, *kept)


@pytest.mark.usefixtures("_replaced_before_the_refusal")
@pytest.mark.parametrize("analysis", [True, False])
async def test_only_an_analysis_output_is_bound_when_its_creation_recorded_no_format(
    client: AsyncClient, test_db_session, admin_auth_header, analysis: bool
) -> None:
    """An analysis output is bound and a delete drops its table; an operator's registration is refused and a delete leaves its rows."""
    from tests.test_restored_analysis_output import _analysis_output

    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    if analysis:
        dataset = await _analysis_output(session, "as_upload_analysis")
    else:
        table = _name("as_upload_created_registered")
        await _operator_table(session, table)
        dataset = await _register(client, admin_auth_header, table)
    kept = _kept_names(dataset, 1, 2, 3)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.execute(_AS_MIGRATION_0088_WROTE_IT, {"id": dataset.id})
        await session.commit()
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        await session.rollback()

        for apply, bound in ((False, "would_bind"), (True, "bound")):
            result = await _bind(dataset.id, apply=apply)
            expected = bound if analysis else "registered_at_creation"
            assert result.outcome == expected, result.message
        assert await _live_format(session, dataset.id) == (
            "geojson" if analysis else None
        )

        await _delete(client, admin_auth_header, session, dataset)
        if analysis:
            assert not await _relation_exists(session, dataset.table_name)
        else:
            assert await _names(session, dataset.table_name) == ["New York"]
    finally:
        await _drop_all(session, dataset.table_name, *kept)
