"""A registered relation replaced by a file is detached, never dropped, from every version slot."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, event, text

from app.platform.jobs.heartbeat import previous_version_table
from app.platform.jobs.models import IngestJob
from tests.factories import get_user_id
from tests.test_previous_version_2590 import (
    _cleanup,
    _kept,
    _names,
    _relation_exists,
    _replace,
    _restore,
    _seed,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("_init_tile_pool_for_tests")]

_FOLLOWUPS = {"app.processing.ingest.publication.run_publish_followups": AsyncMock()}


@pytest.fixture(autouse=True)
def _replaced_before_the_refusal():
    """Admit the file replacements of a registered table that earlier releases ran.

    This release refuses them, and installs upgraded from one that didn't still
    hold the versions they made.
    """
    with patch(
        "app.processing.ingest.tasks_reupload._refuse_operator_relation",
        new=AsyncMock(),
    ):
        yield


@pytest.fixture(autouse=True)
async def _delete_the_jobs_made(test_db_session):
    """Delete every job the test inserts, once it ends.

    A job whose follow-ups a test patched out still owes them, and a later
    test's sweep would send its notice. Deleting a dataset leaves its jobs
    with no dataset, so they are found by the ids recorded at insert.
    """
    made: list[uuid.UUID] = []

    def _record(mapper, connection, job) -> None:
        made.append(job.id)

    event.listen(IngestJob, "after_insert", _record)
    try:
        yield
    finally:
        event.remove(IngestJob, "after_insert", _record)
        if made:
            await test_db_session.rollback()
            await test_db_session.execute(
                delete(IngestJob).where(IngestJob.id.in_(made))
            )
            await test_db_session.commit()


def _name(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


async def _operator_table(session, name: str) -> None:
    await session.execute(
        text(
            f'CREATE TABLE "data"."{name}" (gid serial PRIMARY KEY, name text, '
            "geom geometry(Point, 4326))"
        )
    )
    await session.execute(
        text(
            f'INSERT INTO "data"."{name}" (name, geom) VALUES '
            "('New York', ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326))"
        )
    )
    await session.commit()


async def _register(client: AsyncClient, headers, relation: str) -> SimpleNamespace:
    response = await client.post(
        "/ingest/register/",
        json={"table_name": relation, "title": relation, "visibility": "private"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return SimpleNamespace(
        id=uuid.UUID(response.json()["dataset_id"]), table_name=relation
    )


async def _delete(client: AsyncClient, headers, session, dataset) -> None:
    # Ends the test's read, which holds the tables the delete locks.
    await session.rollback()
    response = await client.request(
        "DELETE",
        f"/api/datasets/{dataset.id}",
        json={"confirm_title": dataset.table_name},
        headers=headers,
    )
    assert response.status_code == 204, response.text


async def _discard(client: AsyncClient, headers, session, dataset, number: int) -> None:
    await session.rollback()
    response = await client.delete(
        f"/api/datasets/{dataset.id}/previous-versions/{number}", headers=headers
    )
    assert response.status_code == 204, response.text


async def _binding(session, dataset_id):
    return (
        await session.execute(
            text(
                "SELECT source_format, origin_ref FROM catalog.datasets WHERE id = :id"
            ),
            {"id": dataset_id},
        )
    ).one()


async def _drop_all(session, *relations: str) -> None:
    """Drop whatever still holds each name, of any kind, and any dataset rows left."""
    await session.rollback()
    kinds = {"v": "VIEW", "m": "MATERIALIZED VIEW", "r": "TABLE", "p": "TABLE"}
    for relation in relations:
        kind = await session.scalar(
            text(
                "SELECT c.relkind::text FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace WHERE n.nspname = 'data' AND c.relname = :t"
            ),
            {"t": relation},
        )
        if kind is not None:
            await session.execute(
                text(f'DROP {kinds[kind]} "data"."{relation}" CASCADE')
            )
    await session.execute(
        text("DELETE FROM catalog.records WHERE title = ANY(CAST(:t AS text[]))"),
        {"t": list(relations)},
    )
    await session.commit()


async def _audits(session, dataset_id, action: str) -> list:
    await session.rollback()
    rows = await session.execute(
        text(
            "SELECT user_id, details FROM catalog.audit_logs "
            "WHERE resource_id = :id AND action = :action"
        ),
        {"id": dataset_id, "action": action},
    )
    return rows.all()


def _kept_names(dataset, *numbers: int) -> list[str]:
    return [previous_version_table(dataset.table_name, dataset.id, n) for n in numbers]


async def test_deleting_a_replaced_registered_table_leaves_it(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """After a file replaced it, deleting the dataset leaves the operator's table and its rows."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_delete")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    [kept] = _kept_names(dataset, 1)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        assert await _names(session, kept) == ["New York"]

        await _delete(client, admin_auth_header, session, dataset)

        assert await _names(session, kept) == ["New York"]
        assert not await _relation_exists(session, table)
        [(_, details)] = await _audits(session, dataset.id, "dataset.delete")
        assert details["detached_relations"] == [f"data.{kept}"]
        refused = await client.post(
            "/ingest/register/",
            json={"table_name": kept, "title": kept, "visibility": "private"},
            headers=admin_auth_header,
        )
        assert refused.status_code == 400, refused.text
        assert "Rename the table to a new name" in refused.json()["detail"]
    finally:
        await _drop_all(session, table, kept)


async def test_eviction_past_the_limit_leaves_a_registered_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Past the kept limit the registered table stops being a version but stays in place."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_evict")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2, 3, 4)
    try:
        for cities in (["paris"], ["london"], ["paris", "london"], ["london"]):
            await _replace(session, dataset, admin_id, cities)

        assert await _names(session, names[0]) == ["New York"]
        assert await _kept(session, dataset.id) == {
            4: names[3],
            3: names[2],
            2: names[1],
        }
        [(user_id, details)] = await _audits(
            session, dataset.id, "dataset.previous_version_detached"
        )
        assert user_id is None
        assert details == {"version_number": 1, "relation": f"data.{names[0]}"}
    finally:
        await _drop_all(session, table, *names)


async def test_discarding_a_registered_version_leaves_the_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Discarding the kept registered version forgets it and leaves the table."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_discard")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    [kept] = _kept_names(dataset, 1)
    try:
        await _replace(session, dataset, admin_id, ["paris"])

        await _discard(client, admin_auth_header, session, dataset, 1)

        assert await _kept(session, dataset.id) == {}
        assert await _names(session, kept) == ["New York"]
        [(user_id, details)] = await _audits(
            session, dataset.id, "dataset.previous_version_detached"
        )
        assert user_id == admin_id
        assert details == {"version_number": 1, "relation": f"data.{kept}"}
        assert not await _audits(
            session, dataset.id, "dataset.previous_version_dropped"
        )
    finally:
        await _drop_all(session, table, kept)


async def test_restoring_a_registered_version_binds_it_as_registered(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A restored registered table is bound as registered again, so a delete leaves it."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_restore")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)

        assert await _names(session, table) == ["New York"]
        binding = await _binding(session, dataset.id)
        assert binding.source_format is None
        assert binding.origin_ref == {"kind": "postgis", "table_name": f"data.{table}"}

        await _delete(client, admin_auth_header, session, dataset)

        assert await _names(session, table) == ["New York"]
        assert not await _relation_exists(session, names[1])
    finally:
        await _drop_all(session, table, *names)


async def test_a_kept_version_with_a_bare_row_restores_without_dropping_the_operators_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A kept registered table whose row records nothing keeps its upload binding, and a delete still leaves it.

    A bare row could be a file's, so the restore doesn't register it; the
    live row's NULL format keeps a delete from dropping the table.
    """
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_bare_row")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        # The row an upgrade wrote for a version kept before versions had rows.
        await session.execute(
            text(
                "UPDATE catalog.dataset_versions SET source_filename = NULL, "
                "source_format = NULL, feature_count = NULL, srid = NULL, "
                "geometry_type = NULL, file_hash = NULL, original_srid = NULL, "
                "is_3d = NULL, n_dims = NULL, column_info = NULL, "
                "geometry_columns = NULL, uploaded_by = NULL "
                "WHERE dataset_id = :id AND version_number = 1"
            ),
            {"id": dataset.id},
        )
        await session.commit()

        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)

        binding = await _binding(session, dataset.id)
        assert binding.source_format == "geojson"
        assert binding.origin_ref["kind"] == "upload"

        await _delete(client, admin_auth_header, session, dataset)

        assert await _names(session, table) == ["New York"]
    finally:
        await _drop_all(session, table, *names)


async def test_a_delete_that_loaded_the_dataset_before_a_restore_leaves_the_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A delete judges the binding a restore committed while it waited, not the one it loaded."""
    import app.core.db as db_module
    from app.modules.catalog.datasets.domain.service import (
        delete_dataset,
        get_dataset,
    )

    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_stale")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2)
    deleting = db_module.async_session()
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        loaded = await get_dataset(deleting, dataset.id)
        assert (loaded.source_format, loaded.current_version) == ("geojson", 2)
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)

        await delete_dataset(deleting, dataset.id, table)
        await deleting.commit()

        assert await _names(session, table) == ["New York"]
    finally:
        await deleting.rollback()
        await deleting.close()
        await _drop_all(session, table, *names)


async def test_a_delete_after_an_earlier_restore_leaves_the_registered_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A registered table restored without its binding is still left by a delete."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_old_restore")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        # The upload binding a restore used to leave on the dataset.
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

        await _delete(client, admin_auth_header, session, dataset)

        assert await _names(session, table) == ["New York"]
    finally:
        await _drop_all(session, table, *names)


_REGISTERED_CODE = "registered_table_reupload_unsupported"


async def _operators_table_restored(client, headers, session, table: str):
    """A registered dataset a file replaced, restored to the operator's table.

    The file's copy stays kept as version 2.
    """
    admin_id = await get_user_id(session, "admin")
    await _operator_table(session, table)
    dataset = await _register(client, headers, table)
    await _replace(session, dataset, admin_id, ["paris"])
    await _restore(client, headers, session, dataset, 1, **_FOLLOWUPS)
    assert await _names(session, table) == ["New York"]
    binding = await _binding(session, dataset.id)
    assert binding.origin_ref == {"kind": "postgis", "table_name": f"data.{table}"}
    # Ends the read, which holds the table the restore's swap locks.
    await session.rollback()
    return dataset


async def _table_owner(session, table: str) -> str | None:
    await session.rollback()
    return await session.scalar(
        text(
            "SELECT tableowner FROM pg_tables "
            "WHERE schemaname = 'data' AND tablename = :t"
        ),
        {"t": table},
    )


async def _job_count(session, dataset_id) -> int:
    await session.rollback()
    return await session.scalar(
        text("SELECT count(*) FROM catalog.ingest_jobs WHERE dataset_id = :id"),
        {"id": dataset_id},
    )


async def test_restoring_a_kept_file_version_over_the_operators_table_is_refused(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Both restore routes answer 409 with the code, queue nothing, and leave the operator's table."""
    from app.core.upload_errors import REGISTERED_TABLE_REUPLOAD_MESSAGE

    session = test_db_session
    table = _name("reg_restore_back")
    dataset = await _operators_table_restored(client, admin_auth_header, session, table)
    names = _kept_names(dataset, 1, 2, 3)
    try:
        owner = await _table_owner(session, table)
        jobs = await _job_count(session, dataset.id)

        for response in (
            await client.post(
                f"/api/datasets/{dataset.id}/previous-versions/2/restore",
                headers=admin_auth_header,
            ),
            await client.post(
                f"/api/datasets/{dataset.id}/previous-version/restore",
                json={"expected_version_number": 2},
                headers=admin_auth_header,
            ),
        ):
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == {
                "code": _REGISTERED_CODE,
                "message": REGISTERED_TABLE_REUPLOAD_MESSAGE,
            }

        assert await _job_count(session, dataset.id) == jobs
        assert await _names(session, table) == ["New York"]
        assert await _table_owner(session, table) == owner
        assert await _kept(session, dataset.id) == {2: names[1]}
        assert await _names(session, names[1]) == ["Paris"]
        assert not await _relation_exists(session, names[2])
    finally:
        await _drop_all(session, table, *names)


async def test_a_restore_admitted_over_the_operators_table_fails_before_the_swap(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A restore the door let through fails with the code under the live table's lock, and renames nothing."""
    from app.processing.ingest.tasks import restore_previous_version

    session = test_db_session
    table = _name("reg_restore_late")
    dataset = await _operators_table_restored(client, admin_auth_header, session, table)
    names = _kept_names(dataset, 1, 2, 3)
    try:
        deferred = AsyncMock()
        # Admits it at the door, as a restore queued by an earlier release was.
        with (
            patch(
                "app.modules.catalog.datasets.domain.service_previous_version."
                "operator_owns_live_relation",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.modules.catalog.datasets.api.router_previous_version."
                "defer_async_with_tenant",
                deferred,
            ),
        ):
            response = await client.post(
                f"/api/datasets/{dataset.id}/previous-versions/2/restore",
                headers=admin_auth_header,
            )
        assert response.status_code == 202, response.text

        with patch(
            "app.processing.ingest.publication.run_publish_followups", new=AsyncMock()
        ):
            await restore_previous_version(**deferred.await_args.kwargs)

        await session.rollback()
        job = (
            await session.execute(
                text(
                    "SELECT status, error_code FROM catalog.ingest_jobs WHERE id = :id"
                ),
                {"id": response.json()["job_id"]},
            )
        ).one()
        assert tuple(job) == ("failed", _REGISTERED_CODE)
        run = (
            await session.execute(
                text(
                    "SELECT status, error_code FROM catalog.dataset_refresh_runs "
                    "WHERE id = :id"
                ),
                {"id": response.json()["run_id"]},
            )
        ).one()
        assert tuple(run) == ("failed", _REGISTERED_CODE)
        assert await _names(session, table) == ["New York"]
        assert await _kept(session, dataset.id) == {2: names[1]}
        assert await _names(session, names[1]) == ["Paris"]
        assert not await _relation_exists(session, names[2])
        binding = await _binding(session, dataset.id)
        assert binding.origin_ref == {"kind": "postgis", "table_name": f"data.{table}"}
    finally:
        await _drop_all(session, table, *names)


async def test_a_live_version_restored_from_a_bare_row_is_refused_a_later_restore(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """An upload whose live data came from a version kept before versions had rows is refused, and nothing moves.

    That row records no format, the shape a registered table's version has,
    so the live relation can't be shown to be GeoLens's and is left in place.
    """
    session = test_db_session
    admin_id, dataset = await _seed(session)
    names = _kept_names(dataset, 1, 2, 3)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        # The row an upgrade wrote for a version kept before versions had rows.
        await session.execute(
            text(
                "UPDATE catalog.dataset_versions SET source_filename = NULL, "
                "source_format = NULL, feature_count = NULL, srid = NULL, "
                "geometry_type = NULL, file_hash = NULL, original_srid = NULL, "
                "is_3d = NULL, n_dims = NULL, column_info = NULL, "
                "geometry_columns = NULL, uploaded_by = NULL "
                "WHERE dataset_id = :id AND version_number = 1"
            ),
            {"id": dataset.id},
        )
        await session.commit()
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        binding = await _binding(session, dataset.id)
        assert binding.origin_ref["kind"] == "upload"
        jobs = await _job_count(session, dataset.id)

        response = await client.post(
            f"/api/datasets/{dataset.id}/previous-versions/2/restore",
            headers=admin_auth_header,
        )

        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == _REGISTERED_CODE
        assert await _job_count(session, dataset.id) == jobs
        assert await _names(session, dataset.table_name) == ["New York"]
        assert await _kept(session, dataset.id) == {2: names[1]}
        assert not await _relation_exists(session, names[2])
    finally:
        await _cleanup(session, dataset)


async def _operator_view(session, view: str) -> str:
    base = f"{view}_base"
    await _operator_table(session, base)
    await session.execute(
        text(
            f'CREATE VIEW "data"."{view}" AS SELECT gid, name, geom, '
            f'geom AS geom_4326 FROM "data"."{base}"'
        )
    )
    await session.commit()
    return base


@pytest.mark.parametrize("then", ["delete", "discard", "evict"])
async def test_a_replaced_registered_view_is_left_and_cleanup_succeeds(
    client: AsyncClient, test_db_session, admin_auth_header, then
) -> None:
    """A view a file replaced survives delete, discard and eviction, each of which succeeds."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    view = _name("reg_view")
    base = await _operator_view(session, view)
    dataset = await _register(client, admin_auth_header, view)
    names = _kept_names(dataset, 1, 2, 3, 4)
    try:
        await _replace(session, dataset, admin_id, ["paris"])

        if then == "delete":
            await _delete(client, admin_auth_header, session, dataset)
        elif then == "discard":
            await _discard(client, admin_auth_header, session, dataset, 1)
        else:
            for cities in (["london"], ["paris", "london"], ["london"], ["paris"]):
                await _replace(session, dataset, admin_id, cities)
            assert 1 not in await _kept(session, dataset.id)

        assert await _names(session, names[0]) == ["New York"]
    finally:
        await _drop_all(session, view, *names, base)


async def test_a_view_under_an_upload_binding_is_detached_on_delete(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A delete leaves a live view whatever the binding claims, and succeeds."""
    session = test_db_session
    view = _name("bound_view")
    base = await _operator_view(session, view)
    dataset = await _register(client, admin_auth_header, view)
    await session.execute(
        text(
            "UPDATE catalog.datasets SET source_format = 'geojson', "
            "origin_uri = NULL, origin_ref = CAST(:ref AS jsonb) WHERE id = :id"
        ),
        {"ref": '{"kind": "upload", "filename": "a.geojson"}', "id": dataset.id},
    )
    await session.commit()
    try:
        await _delete(client, admin_auth_header, session, dataset)

        assert await _names(session, view) == ["New York"]
    finally:
        await _drop_all(session, view, base)


async def test_replacing_a_registered_partitioned_table_keeps_its_partitions(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """Replace, eviction and delete leave a registered parent and a partition registered on its own."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    parent = _name("reg_parted")
    child = f"{parent}_p0"
    await session.execute(
        text(
            f'CREATE TABLE "data"."{parent}" (gid int NOT NULL, name text, '
            "geom geometry(Point, 4326), PRIMARY KEY (gid)) PARTITION BY RANGE (gid)"
        )
    )
    await session.execute(
        text(
            f'CREATE TABLE "data"."{child}" PARTITION OF "data"."{parent}" '
            "FOR VALUES FROM (0) TO (1000)"
        )
    )
    await session.execute(
        text(
            f'INSERT INTO "data"."{parent}" (gid, name, geom) VALUES '
            "(1, 'New York', ST_SetSRID(ST_MakePoint(-74.0, 40.7), 4326))"
        )
    )
    await session.commit()
    dataset = await _register(client, admin_auth_header, parent)
    partition = await _register(client, admin_auth_header, child)
    names = _kept_names(dataset, 1, 2, 3, 4)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        assert await _names(session, names[0]) == ["New York"]
        assert await _names(session, child) == ["New York"]

        for cities in (["london"], ["paris", "london"], ["london"]):
            await _replace(session, dataset, admin_id, cities)
        assert 1 not in await _kept(session, dataset.id)
        await _delete(client, admin_auth_header, session, dataset)

        assert await _names(session, names[0]) == ["New York"]
        assert await _names(session, child) == ["New York"]
        await _delete(client, admin_auth_header, session, partition)
    finally:
        await _drop_all(session, child, parent, *names)


async def test_restoring_a_kept_spatial_view_publishes_it(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A registered spatial view a file replaced is restored at its name, with no index asked of it."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    view = _name("reg_view_restore")
    base = await _operator_view(session, view)
    dataset = await _register(client, admin_auth_header, view)
    names = _kept_names(dataset, 1, 2)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)

        assert await _names(session, view) == ["New York"]
        assert (await _binding(session, dataset.id)).origin_ref["kind"] == "postgis"
    finally:
        await _drop_all(session, view, *names, base)


async def _return_after_the_read(relation: str, hidden: str):
    """A relation_kind that reads the kept name while it is vacant, then puts the relation back."""
    import app.core.db as db_module
    from app.platform.relations import relation_kind

    async def _read(session, schema, name):
        kind = await relation_kind(session, schema, name)
        if name == relation:
            async with db_module.async_session() as other:
                await other.execute(
                    text(f'ALTER TABLE "data"."{hidden}" RENAME TO "{relation}"')
                )
                await other.commit()
        return kind

    return _read


@pytest.mark.parametrize("via", ["discard", "evict"])
async def test_a_kept_name_vacant_when_read_is_never_dropped(
    client: AsyncClient, test_db_session, admin_auth_header, via
) -> None:
    """A kept name found vacant is only forgotten: a table back under it by the drop survives."""
    from unittest.mock import patch

    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_vacant")
    hidden = f"{table}_away"
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2, 3, 4)
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        if via == "evict":
            for cities in (["london"], ["paris", "london"]):
                await _replace(session, dataset, admin_id, cities)
        await session.execute(
            text(f'ALTER TABLE "data"."{names[0]}" RENAME TO "{hidden}"')
        )
        await session.commit()
        hook = await _return_after_the_read(names[0], hidden)

        if via == "discard":
            with patch(
                "app.modules.catalog.datasets.domain.service_previous_version."
                "relation_kind",
                hook,
            ):
                await _discard(client, admin_auth_header, session, dataset, 1)
        else:
            with patch("app.processing.ingest.previous_version.relation_kind", hook):
                await _replace(session, dataset, admin_id, ["london"])

        assert await _names(session, names[0]) == ["New York"]
        assert 1 not in await _kept(session, dataset.id)
    finally:
        await _drop_all(session, table, hidden, *names)


async def test_a_delete_overtaken_by_a_restore_leaves_the_registered_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A restore that publishes the registered table after the delete took its job rows does not get it dropped."""
    from unittest.mock import patch

    import app.core.db as db_module
    from app.modules.catalog.datasets.domain import service_lifecycle
    from app.modules.catalog.datasets.domain.service import delete_dataset

    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_overtaken")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2)
    read_oid = service_lifecycle._relation_oid
    restored = []

    async def _restore_first(*args, **kwargs):
        if not restored:
            restored.append(True)
            await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
        return await read_oid(*args, **kwargs)

    deleting = db_module.async_session()
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.commit()
        with patch.object(service_lifecycle, "_relation_oid", _restore_first):
            await delete_dataset(deleting, dataset.id, table)
        await deleting.commit()

        assert restored
        assert await _names(session, table) == ["New York"]
    finally:
        await deleting.rollback()
        await deleting.close()
        await _drop_all(session, table, *names)


async def test_a_delete_waiting_on_a_restores_swap_leaves_the_registered_table(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A delete that reaches the live table while a restore holds it drops nothing the restore publishes."""
    import asyncio
    from unittest.mock import patch

    import app.core.db as db_module
    from app.modules.catalog.datasets.domain import service_lifecycle
    from app.modules.catalog.datasets.domain.service import delete_dataset
    from app.processing.ingest.tasks_restore import _RestorePreviousVersion

    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    table = _name("reg_inflight")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    names = _kept_names(dataset, 1, 2)
    read_oid = service_lifecycle._relation_oid
    write = _RestorePreviousVersion.write
    at_decision, swapped = asyncio.Event(), asyncio.Event()
    observer = db_module.async_session()
    deleting = db_module.async_session()

    async def _pause_delete(*args, **kwargs):
        if not swapped.is_set():
            at_decision.set()
            await swapped.wait()
        return await read_oid(*args, **kwargs)

    async def _write_once_the_delete_waits(self, write_session, write_dataset):
        swapped.set()
        for _ in range(200):
            waiting = await observer.scalar(
                text(
                    "SELECT wait_event_type = 'Lock' FROM pg_stat_activity "
                    "WHERE pid = :pid"
                ),
                {"pid": pid},
            )
            # Activity is snapshotted per transaction.
            await observer.rollback()
            if waiting:
                break
            # test-wait: poll interval until the delete waits on the restore's swap
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the delete never waited on the restore's swap")
        return await write(self, write_session, write_dataset)

    task = None
    try:
        await _replace(session, dataset, admin_id, ["paris"])
        await session.commit()
        # Kept open, so the delete runs on this backend.
        pid = await deleting.scalar(text("SELECT pg_backend_pid()"))
        with (
            patch.object(service_lifecycle, "_relation_oid", _pause_delete),
            patch.object(
                _RestorePreviousVersion, "write", _write_once_the_delete_waits
            ),
        ):
            task = asyncio.create_task(delete_dataset(deleting, dataset.id, table))
            await at_decision.wait()
            await _restore(client, admin_auth_header, session, dataset, 1, **_FOLLOWUPS)
            await asyncio.wait_for(task, timeout=60)
        await deleting.commit()

        assert await _names(session, table) == ["New York"]
    finally:
        if task is not None and not task.done():
            task.cancel()
        for opened in (deleting, observer):
            await opened.rollback()
            await opened.close()
        await _drop_all(session, table, *names)


@pytest.mark.parametrize("route", ["single", "bulk"])
async def test_a_second_delete_of_a_deleted_dataset_answers_not_found(
    client: AsyncClient, test_db_session, admin_auth_header, route
) -> None:
    """A delete that loaded the dataset before another delete committed answers not found."""
    from unittest.mock import patch

    import app.core.db as db_module
    import app.platform.catalog_locks as catalog_locks
    from app.modules.catalog.datasets.domain.service import delete_dataset

    session = test_db_session
    table = _name("reg_twice")
    await _operator_table(session, table)
    dataset = await _register(client, admin_auth_header, table)
    lock_jobs = catalog_locks.lock_ingest_jobs
    first = []

    async def _other_delete_first(*args, **kwargs):
        if not first:
            first.append(True)
            async with db_module.async_session() as other:
                await delete_dataset(other, dataset.id, table)
                await other.commit()
        return await lock_jobs(*args, **kwargs)

    try:
        await session.rollback()
        with patch.object(catalog_locks, "lock_ingest_jobs", _other_delete_first):
            if route == "single":
                response = await client.request(
                    "DELETE",
                    f"/api/datasets/{dataset.id}",
                    json={"confirm_title": table},
                    headers=admin_auth_header,
                )
                assert response.status_code == 404, response.text
            else:
                response = await client.post(
                    "/api/datasets/bulk-delete/",
                    json={
                        "datasets": [
                            {"dataset_id": str(dataset.id), "confirm_title": table}
                        ]
                    },
                    headers=admin_auth_header,
                )
                assert response.status_code == 200, response.text
                [item] = response.json()["results"]
                assert item["detail"] == "Dataset not found", item
        assert first
    finally:
        await _drop_all(session, table)


async def _uploaded_live(client, headers, session, prefix: str):
    """A registered table replaced by a file, so the live relation is a GeoLens upload."""
    admin_id = await get_user_id(session, "admin")
    table = _name(prefix)
    await _operator_table(session, table)
    dataset = await _register(client, headers, table)
    await _replace(session, dataset, admin_id, ["paris"])
    await session.commit()
    return dataset, table, _kept_names(dataset, 1, 2)


async def test_a_live_table_dropped_before_the_delete_locks_it_still_deletes(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A live relation dropped between the delete's probe and its lock leaves a delete that succeeds."""
    from unittest.mock import patch

    import app.core.db as db_module
    from app.modules.catalog.datasets.domain import service_lifecycle
    from app.modules.catalog.datasets.domain.service import delete_dataset

    session = test_db_session
    dataset, table, names = await _uploaded_live(
        client, admin_auth_header, session, "reg_gone"
    )
    read_oid = service_lifecycle._relation_oid
    dropped = []

    async def _drop_after_the_probe(*args, **kwargs):
        oid = await read_oid(*args, **kwargs)
        if not dropped:
            dropped.append(True)
            async with db_module.async_session() as other:
                await other.execute(text(f'DROP TABLE "data"."{table}"'))
                await other.commit()
        return oid

    deleting = db_module.async_session()
    try:
        with patch.object(service_lifecycle, "_relation_oid", _drop_after_the_probe):
            await delete_dataset(deleting, dataset.id, table)
        await deleting.commit()

        assert dropped
        await session.rollback()
        assert (
            await session.scalar(
                text("SELECT 1 FROM catalog.datasets WHERE id = :id"),
                {"id": dataset.id},
            )
            is None
        )
    finally:
        await deleting.rollback()
        await deleting.close()
        await _drop_all(session, table, *names)


async def test_a_live_name_vacant_at_the_probe_gets_no_drop(
    client: AsyncClient, test_db_session, admin_auth_header
) -> None:
    """A live name the delete finds vacant is left alone: a table back under it by the drop survives."""
    from unittest.mock import patch

    import app.core.db as db_module
    from app.modules.catalog.datasets.domain import service_lifecycle
    from app.modules.catalog.datasets.domain.service import delete_dataset

    session = test_db_session
    dataset, table, names = await _uploaded_live(
        client, admin_auth_header, session, "reg_empty"
    )
    upload, operator = f"{table}_up", f"{table}_op"
    await session.execute(text(f'ALTER TABLE "data"."{table}" RENAME TO "{upload}"'))
    await session.commit()
    await _operator_table(session, operator)
    read_oid = service_lifecycle._relation_oid
    returned = []

    async def _return_after_the_probe(*args, **kwargs):
        oid = await read_oid(*args, **kwargs)
        if not returned:
            returned.append(True)
            async with db_module.async_session() as other:
                await other.execute(
                    text(f'ALTER TABLE "data"."{operator}" RENAME TO "{table}"')
                )
                await other.commit()
        return oid

    deleting = db_module.async_session()
    try:
        with patch.object(service_lifecycle, "_relation_oid", _return_after_the_probe):
            deletion = await delete_dataset(deleting, dataset.id, table)
        await deleting.commit()

        assert returned
        assert await _names(session, table) == ["New York"]
        assert f"data.{table}" not in deletion.detached_relations
    finally:
        await deleting.rollback()
        await deleting.close()
        await _drop_all(session, table, upload, operator, *names)


@pytest.mark.parametrize("view", [False, True])
async def test_registered_feature_total_tracks_external_writes(
    client: AsyncClient, admin_auth_header, test_db_session, view
) -> None:
    db = test_db_session
    relation = _name("reg_count")
    if view:
        base = await _operator_view(db, relation)
    else:
        base = relation
        await _operator_table(db, base)
    try:
        dataset = await _register(client, admin_auth_header, relation)
        routes = [
            f"/collections/{dataset.id}/items",
            f"/datasets/{dataset.id}/features/",
        ]

        async def check(total: int, **params) -> None:
            for route in routes:
                response = await client.get(
                    route, params=params, headers=admin_auth_header
                )
                assert response.status_code == 200
                data = response.json()
                assert data["numberMatched"] == data["numberReturned"] == total

        await check(1)
        await db.execute(
            text(
                f'INSERT INTO "data"."{base}" (name,geom) VALUES '
                "('Second point', ST_SetSRID(ST_MakePoint(1,2),4326))"
            )
        )
        await db.commit()
        await check(2)
        await check(1, name="Second point")
        await db.execute(text(f'DELETE FROM "data"."{base}"'))
        await db.commit()
        await check(0)
        await check(0, name="Second point")
    finally:
        await _drop_all(db, relation, base)
