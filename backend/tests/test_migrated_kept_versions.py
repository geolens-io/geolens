"""The repair command's --kept-versions: a kept version 1 the 1.27 upgrade recorded with no source gets the format the dataset's creation recorded."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from tests.factories import get_user_id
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
    _delete_the_jobs_made,  # noqa: F401
    _drop_all,
    _kept_names,
    _name,
    _operator_table,
    _register,
    _replaced_before_the_refusal,  # noqa: F401
)
from tests.test_restored_upload_binding import (
    _AS_MIGRATION_0088_WROTE_IT,
    HELD_ROWS,
    _audit_insert_fails_for,
    _created_with,
    _delete,
    _run_command,
    _upload_restored_from_a_migrated_version,
    _version_formats,
)

# The command reads every dataset, so one test's run would stamp another's.
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("_init_tile_pool_for_tests"),
    pytest.mark.xdist_group("migrated_kept_versions"),
]


async def _stamp(*, apply: bool):
    import app.core.db as db_module
    from app.processing.ingest.restored_bindings import stamp_migrated_kept_versions

    async with db_module.async_session() as session:
        return await stamp_migrated_kept_versions(session, schema="data", apply=apply)


def _outcome(report, dataset_id) -> str | None:
    for stamped_id, _, _ in report.stamped:
        if stamped_id == dataset_id:
            return "stamped" if report.applied else "would_stamp"
    for reason, ids in report.skipped.items():
        if any(skipped_id == dataset_id for skipped_id, _, _ in ids):
            return reason
    return None


async def _kept_upload(session, *created: str):
    """An upload replaced once, its kept version 1 as 0088 left it, with ``created`` statements run."""
    admin_id, dataset = await _seed(session)
    await _replace(session, dataset, admin_id, ["paris"])
    await session.execute(_AS_MIGRATION_0088_WROTE_IT, {"id": dataset.id})
    for statement in created:
        await session.execute(text(statement), {"id": dataset.id})
    await session.commit()
    return dataset


async def test_a_kept_upload_is_stamped_and_a_delete_drops_it_but_not_a_registered_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """The upload's kept table is dropped on delete; the registered one's is left with its rows."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    # Created from a shapefile and replaced from a GeoJSON file: version 1 is the shapefile's.
    upload = await _kept_upload(session, _created_with("'shapefile'"))
    [upload_kept] = _kept_names(upload, 1)
    table = _name("kept_registered")
    await _operator_table(session, table)
    registered = await _register(client, admin_auth_header, table)
    [registered_kept] = _kept_names(registered, 1)
    try:
        await _replace(session, registered, admin_id, ["paris"])
        await session.execute(_AS_MIGRATION_0088_WROTE_IT, {"id": registered.id})
        await session.commit()
        before = await _version_formats(session, registered.id)

        dry = await _stamp(apply=False)
        assert _outcome(dry, upload.id) == "would_stamp"
        assert _outcome(dry, registered.id) == "registered_at_creation"
        assert (
            f"Would stamp version 1 of dataset {upload.id} as 'shapefile'"
            in dry.format()
        )
        assert (
            f"Left version 1 of dataset {registered.id}, kept in "
            f"data.{registered_kept}: registered_at_creation" in dry.format()
        )
        assert (await _version_formats(session, upload.id))[1] is None

        applied = await _stamp(apply=True)
        assert _outcome(applied, upload.id) == "stamped"
        assert _outcome(applied, registered.id) == "registered_at_creation"
        assert (await _version_formats(session, upload.id))[1] == "shapefile"
        assert await _version_formats(session, registered.id) == before
        [audit] = await _audits(session, upload.id, "dataset.binding_repair")
        assert audit.user_id is None
        assert audit.details == {
            "relation": f"data.{upload_kept}",
            "version_number": 1,
            "kept_version_format": "shapefile",
        }
        assert await _audits(session, registered.id, "dataset.binding_repair") == []

        assert _outcome(await _stamp(apply=True), upload.id) is None

        assert await _relation_exists(session, upload_kept)
        await _delete(client, admin_auth_header, session, upload)
        assert not await _relation_exists(session, upload_kept)

        await _delete(client, admin_auth_header, session, registered)
        assert await _names(session, registered_kept) == ["New York"]
    finally:
        await _cleanup(session, upload)
        await _drop_all(session, table, registered_kept)


# Each: what the record holds besides the bare kept row, and the outcome.
_NOT_SHOWN = {
    "no_create_event": ([], "create_audit_missing"),
    "create_events_disagree": (
        [_created_with("'geojson'"), _created_with("'shapefile'")],
        "create_audit_repeated",
    ),
    "create_event_repeated": (
        [_created_with("'geojson'"), _created_with("'geojson'")],
        "create_audit_repeated",
    ),
    "one_create_event_a_registration": (
        [_created_with("'geojson'"), _created_with("NULL")],
        "registered_at_creation",
    ),
    "not_a_feature_table": (
        [
            _created_with("'geojson'"),
            "UPDATE catalog.records SET record_type = 'raster_dataset' "
            "WHERE id = (SELECT record_id FROM catalog.datasets WHERE id = :id)",
        ],
        None,
    ),
    "create_event_without_a_format": (
        [
            "INSERT INTO catalog.audit_logs (id, action, resource_type, "
            "resource_id, details, created_at) VALUES (gen_random_uuid(), "
            "'dataset.create', 'dataset', :id, "
            "jsonb_build_object('title', 'seed'), now())"
        ],
        "create_audit_unrecorded",
    ),
    "created_as_a_registration": (
        [_created_with("NULL")],
        "registered_at_creation",
    ),
    "created_with_an_empty_format": (
        [_created_with("''")],
        "registered_at_creation",
    ),
    "kept_table_gone": (
        [_created_with("'geojson'"), 'ALTER TABLE "data"."{kept}" RENAME TO "{moved}"'],
        "relation_missing",
    ),
    "kept_name_holds_a_view": (
        [
            _created_with("'geojson'"),
            'ALTER TABLE "data"."{kept}" RENAME TO "{moved}"',
            'CREATE VIEW "data"."{kept}" AS SELECT * FROM "data"."{moved}"',
        ],
        "relation_not_table",
    ),
    # One recorded fact shows GeoLens wrote the row, not the migration.
    "row_records_a_fact": (
        [
            _created_with("'geojson'"),
            "UPDATE catalog.dataset_versions SET srid = 4326 "
            "WHERE dataset_id = :id AND version_number = 1",
        ],
        None,
    ),
}


@pytest.mark.parametrize("case", sorted(_NOT_SHOWN))
async def test_a_kept_version_whose_format_is_not_shown_is_left(
    client: AsyncClient, test_db_session, case: str
) -> None:
    """Each is left with its reason and no change, with or without --apply."""
    session = test_db_session
    statements, outcome = _NOT_SHOWN[case]
    admin_id, dataset = await _seed(session)
    [kept] = _kept_names(dataset, 1)
    moved = f"{dataset.table_name}_moved"
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.execute(_AS_MIGRATION_0088_WROTE_IT, {"id": dataset.id})
        for statement in statements:
            await session.execute(
                text(statement.format(kept=kept, moved=moved)), {"id": dataset.id}
            )
        await session.commit()
        before = await _version_formats(session, dataset.id)

        for apply in (False, True):
            assert _outcome(await _stamp(apply=apply), dataset.id) == outcome
        assert await _version_formats(session, dataset.id) == before
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
    finally:
        await _drop_all(session, kept, moved)
        await _cleanup(session, dataset)


async def test_a_later_kept_version_is_left(
    client: AsyncClient, test_db_session
) -> None:
    """Only version 1 is the data the dataset was created with."""
    session = test_db_session
    admin_id, dataset = await _seed(session)
    try:
        await session.execute(text(_created_with("'geojson'")), {"id": dataset.id})
        await _replace(session, dataset, admin_id, ["paris"])
        await _replace(session, dataset, admin_id, ["london"])
        await session.execute(
            text(
                _AS_MIGRATION_0088_WROTE_IT.text.replace(
                    "version_number = 1", "version_number = 2"
                )
            ),
            {"id": dataset.id},
        )
        await session.commit()

        report = await _stamp(apply=True)
        assert (dataset.id, 2) in [
            (skipped_id, number)
            for skipped_id, number, _ in report.skipped["not_first_version"]
        ]
        assert (await _version_formats(session, dataset.id))[2] is None
    finally:
        await _cleanup(session, dataset)


@pytest.mark.parametrize("held", sorted(HELD_ROWS))
async def test_a_held_dataset_is_left_as_locked(
    client: AsyncClient, test_db_session, held: str
) -> None:
    """--apply gives up on a dataset another change holds, and the exit status asks for a rerun."""
    from app.processing.ingest.restored_bindings import exit_status

    session = test_db_session
    dataset = await _kept_upload(session, _created_with("'geojson'"))
    try:
        locked = await session.execute(text(HELD_ROWS[held]), {"id": dataset.id})
        assert locked.all()
        report = await _stamp(apply=True)
        await session.rollback()
        assert _outcome(report, dataset.id) == "locked"
        assert exit_status(report) == 1
        assert (await _version_formats(session, dataset.id))[1] is None
    finally:
        await _cleanup(session, dataset)


# Each: what another change does while the stamp waits for its locks, and the outcome.
_CHANGED_WHILE_WAITING = {
    "format_recorded": (
        [
            "UPDATE catalog.dataset_versions SET source_format = 'shapefile' "
            "WHERE dataset_id = :id AND version_number = 1"
        ],
        "changed",
    ),
    # Pruning or a version delete detaches a table it doesn't own and forgets it.
    "no_longer_kept": (
        [
            "UPDATE catalog.dataset_versions SET kept_table = NULL, kept_at = NULL, "
            "kept_bytes = NULL, kept_refreshed_at = NULL "
            "WHERE dataset_id = :id AND version_number = 1"
        ],
        "changed",
    ),
    "kept_name_now_a_view": (
        [
            'ALTER TABLE "data"."{kept}" RENAME TO "{moved}"',
            'CREATE VIEW "data"."{kept}" AS SELECT * FROM "data"."{moved}"',
        ],
        "relation_not_table",
    ),
}


@pytest.mark.parametrize("case", sorted(_CHANGED_WHILE_WAITING))
async def test_a_row_changed_before_the_locks_is_left(
    client: AsyncClient, test_db_session, case: str
) -> None:
    """The reads under the locks see the change and write nothing."""
    from unittest.mock import patch

    import app.core.db as db_module
    from app.processing.ingest import restored_bindings

    session = test_db_session
    statements, outcome = _CHANGED_WHILE_WAITING[case]
    dataset = await _kept_upload(session, _created_with("'geojson'"))
    [kept] = _kept_names(dataset, 1)
    moved = f"{dataset.table_name}_moved"
    before = await _version_formats(session, dataset.id)
    real = restored_bindings._lock_dataset

    async def _changed_while_waiting(db, dataset_id, record_id):
        async with db_module.async_session() as other:
            for statement in statements:
                await other.execute(
                    text(statement.format(kept=kept, moved=moved)), {"id": dataset_id}
                )
            await other.commit()
        return await real(db, dataset_id, record_id)

    try:
        with patch.object(restored_bindings, "_lock_dataset", _changed_while_waiting):
            report = await _stamp(apply=True)
        assert _outcome(report, dataset.id) == outcome
        expected = {**before, 1: "shapefile"} if case == "format_recorded" else before
        assert await _version_formats(session, dataset.id) == expected
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
    finally:
        await _drop_all(session, kept, moved)
        await _cleanup(session, dataset)


async def test_the_command_changes_nothing_without_apply(
    client: AsyncClient, test_db_session
) -> None:
    """Run as its own process, --kept-versions prints what it would stamp and --apply stamps it."""
    session = test_db_session
    dataset = await _kept_upload(session, _created_with("'wfs'"))
    try:
        dry = _run_command("--kept-versions")
        assert dry.returncode == 0, dry.stderr
        assert f"Would stamp version 1 of dataset {dataset.id} as 'wfs'" in dry.stdout
        assert (await _version_formats(session, dataset.id))[1] is None

        applied = _run_command("--kept-versions", "--apply")
        assert applied.returncode == 0, applied.stderr
        assert f"Stamped version 1 of dataset {dataset.id} as 'wfs'" in (applied.stdout)
        assert (await _version_formats(session, dataset.id))[1] == "wfs"
    finally:
        await _cleanup(session, dataset)


async def test_an_analysis_outputs_kept_version_is_left_with_its_own_reason(
    client: AsyncClient, test_db_session
) -> None:
    """Its creation records no format, as a registration's does, but it is named as an analysis output."""
    from tests.test_restored_analysis_output import _analysis_output

    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dataset = await _analysis_output(session, "kept_analysis")
    kept = _kept_names(dataset, 1, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.execute(_AS_MIGRATION_0088_WROTE_IT, {"id": dataset.id})
        await session.commit()
        before = await _version_formats(session, dataset.id)

        for apply in (False, True):
            assert _outcome(await _stamp(apply=apply), dataset.id) == "analysis_output"
        assert await _version_formats(session, dataset.id) == before
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
    finally:
        await _drop_all(session, dataset.table_name, *kept)


@pytest.mark.usefixtures("_replaced_before_the_refusal")
@pytest.mark.parametrize("version_1_row", ["kept", "gone"])
async def test_a_kept_restore_of_a_migrated_version_is_listed_and_not_stamped(
    client: AsyncClient, test_db_session, admin_auth_header, version_1_row: str
) -> None:
    """A restored copy replaced again is listed as restored_copy, whether or not version 1 still has a row."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dataset = await _upload_restored_from_a_migrated_version(
        client, admin_auth_header, session
    )
    try:
        await session.execute(text(_created_with("'geojson'")), {"id": dataset.id})
        if version_1_row == "gone":
            await session.execute(
                text(
                    "DELETE FROM catalog.dataset_versions "
                    "WHERE dataset_id = :id AND version_number = 1"
                ),
                {"id": dataset.id},
            )
        await session.commit()
        await _replace(session, dataset, admin_id, ["london"])
        await session.commit()
        before = await _version_formats(session, dataset.id)
        assert before[3] is None

        for apply in (False, True):
            report = await _stamp(apply=apply)
            assert (dataset.id, 3) in [
                (skipped_id, number)
                for skipped_id, number, _ in report.skipped.get("restored_copy", [])
            ]
        assert await _version_formats(session, dataset.id) == before
        assert await _audits(session, dataset.id, "dataset.binding_repair") == []
    finally:
        await _cleanup(session, dataset)


@pytest.mark.usefixtures("_replaced_before_the_refusal")
async def test_a_kept_restore_of_a_registered_version_is_not_listed(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A restore of a registration is the operator's table, which a delete leaves as it should."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("kept_restored_registered")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    kept = _kept_names(dataset, 1, 2, 3)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        await session.rollback()
        await _replace(session, dataset, admin_id, ["london"])
        await session.commit()
        assert (await _version_formats(session, dataset.id))[3] is None

        for apply in (False, True):
            assert _outcome(await _stamp(apply=apply), dataset.id) is None
    finally:
        await _drop_all(session, table, *kept)


async def test_the_stamp_pages_past_one_batch(
    client: AsyncClient, test_db_session
) -> None:
    """Every kept version is stamped when there are more than fit in a batch."""
    import app.core.db as db_module
    from app.processing.ingest.restored_bindings import stamp_migrated_kept_versions

    session = test_db_session
    datasets = [
        await _kept_upload(session, _created_with("'geojson'")) for _ in range(3)
    ]
    try:
        async with db_module.async_session() as other:
            report = await stamp_migrated_kept_versions(
                other, schema="data", apply=True, batch_size=2
            )
        for dataset in datasets:
            assert _outcome(report, dataset.id) == "stamped"
            assert (await _version_formats(session, dataset.id))[1] == "geojson"
    finally:
        for dataset in datasets:
            await _cleanup(session, dataset)


async def test_a_stamp_whose_audit_insert_fails_is_rolled_back_and_the_rest_go_on(
    client: AsyncClient, test_db_session
) -> None:
    """The failed stamp writes nothing and is reported as error, with exit status 1, and a rerun stamps it."""
    from app.processing.ingest.restored_bindings import exit_status

    session = test_db_session
    failing = await _kept_upload(session, _created_with("'geojson'"))
    other = await _kept_upload(session, _created_with("'geojson'"))

    try:
        with _audit_insert_fails_for(failing.id):
            report = await _stamp(apply=True)
        assert _outcome(report, failing.id) == "error"
        assert _outcome(report, other.id) == "stamped"
        assert exit_status(report) == 1
        assert (await _version_formats(session, failing.id))[1] is None
        assert await _audits(session, failing.id, "dataset.binding_repair") == []

        assert _outcome(await _stamp(apply=True), failing.id) == "stamped"
        assert (await _version_formats(session, failing.id))[1] == "geojson"
    finally:
        await _cleanup(session, failing)
        await _cleanup(session, other)
