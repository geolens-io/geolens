"""A view whose gid repeats or is missing is refused at registration and flagged on refresh and by the one-off check."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text

from app.core.db.feature_ids import FEATURE_IDS_REPEAT, FEATURE_IDS_UNVERIFIED
from app.modules.catalog.datasets.api import router_refresh
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.platform.jobs.models import IngestJob
from app.platform.refresh.models import DatasetRefreshRun
from app.processing.ingest import gid_uniqueness
from app.processing.ingest.gid_uniqueness import check_registered_views
from app.processing.ingest.schemas import REPEATED_GID_CODE, UNUSABLE_GID_CODE
from app.processing.ingest.service import REPEATED_GID_REASON
from app.processing.ingest.tasks_postgis_refresh import (
    PostgisRefreshError,
    refresh_postgis,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("_init_tile_pool_for_tests"),
    # The one-off check writes every view dataset in the database.
    pytest.mark.xdist_group("view_feature_ids"),
]

_REPEATED = "SELECT * FROM (VALUES (1), (1), (2)) AS t(gid)"
_UNIQUE = "SELECT * FROM (VALUES (1), (2)) AS t(gid)"
# Enough rows that grouping them always outlasts a one-millisecond limit.
_SLOW = "SELECT g AS gid FROM generate_series(1, 1000000) AS g"


def _name(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


async def _drop(session, *relations: str) -> None:
    await session.rollback()
    kinds = {"v": "VIEW", "m": "MATERIALIZED VIEW", "r": "TABLE"}
    for relation in relations:
        kind = await session.scalar(
            text("SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:name)"),
            {"name": f"data.{relation}"},
        )
        if kind is not None:
            await session.execute(text(f"DROP {kinds[kind]} data.{relation}"))
    await session.commit()


async def _register(client: AsyncClient, headers: dict, relation: str):
    return await client.post(
        "/ingest/register/",
        json={"table_name": relation, "title": relation, "visibility": "private"},
        headers=headers,
    )


async def _issue(session, dataset_id) -> str | None:
    return await session.scalar(
        select(Dataset.feature_id_issue)
        .where(Dataset.id == uuid.UUID(str(dataset_id)))
        .execution_options(populate_existing=True)
    )


async def test_a_view_whose_gid_repeats_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """Registering a view with a repeated gid answers 400 naming the fix, and creates no dataset."""
    view = _name("repeat_view")
    await test_db_session.execute(text(f"CREATE VIEW data.{view} AS {_REPEATED}"))
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == (
            f"'{view}' cannot be registered. {REPEATED_GID_REASON}"
        )
        assert "key of its base table" in REPEATED_GID_REASON
        assert "row_number" not in REPEATED_GID_REASON
        bulk = await client.post(
            "/ingest/register/bulk/",
            json={"tables": [{"table_name": view, "title": "Repeat"}]},
            headers=admin_auth_header,
        )
        [item] = bulk.json()["results"]
        assert item["error"] == response.json()["detail"]
        assert item["refusal_code"] == REPEATED_GID_CODE
        assert (
            await test_db_session.scalar(
                select(Dataset.id).where(Dataset.table_name == view)
            )
            is None
        )
    finally:
        await _drop(test_db_session, view)


async def test_a_view_whose_gid_is_unique_registers_unflagged(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A view whose gid names one row each registers, and its dataset carries no flag."""
    view = _name("unique_view")
    await test_db_session.execute(text(f"CREATE VIEW data.{view} AS {_UNIQUE}"))
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)

        assert response.status_code == 201, response.text
        dataset_id = response.json()["dataset_id"]
        detail = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
        assert detail.status_code == 200, detail.text
        assert detail.json()["feature_id_issue"] is None
    finally:
        await _drop(test_db_session, view)


async def test_a_view_too_slow_to_check_registers_flagged_unverified(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A view whose check outlasts its time limit registers, flagged as not verified, and the limit ends with the check."""
    view = _name("slow_view")
    await test_db_session.execute(text(f"CREATE VIEW data.{view} AS {_SLOW}"))
    await test_db_session.commit()
    try:
        with patch.object(gid_uniqueness, "CHECK_TIMEOUT_MS", 1):
            response = await _register(client, admin_auth_header, view)

        assert response.status_code == 201, response.text
        dataset_id = response.json()["dataset_id"]
        detail = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
        assert detail.json()["feature_id_issue"] == FEATURE_IDS_UNVERIFIED
        assert detail.json()["feature_count"] == 1000000
    finally:
        await _drop(test_db_session, view)


async def test_a_plain_table_is_never_checked(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A table registers unflagged even when a check of it could not finish in time."""
    table = _name("plain_table")
    await test_db_session.execute(text(f"CREATE TABLE data.{table} AS {_SLOW}"))
    await test_db_session.execute(
        text(f"ALTER TABLE data.{table} ADD PRIMARY KEY (gid)")
    )
    await test_db_session.commit()
    try:
        with patch.object(gid_uniqueness, "CHECK_TIMEOUT_MS", 1):
            response = await _register(client, admin_auth_header, table)
            assert response.status_code == 201, response.text
            dataset_id = response.json()["dataset_id"]
            report = await check_registered_views(test_db_session, schema="data")

        assert await _issue(test_db_session, dataset_id) is None
        assert dataset_id not in (
            report.unique + report.repeat + report.unverified + report.failed
        )
    finally:
        await _drop(test_db_session, table)


async def _refresh(
    client: AsyncClient, headers: dict, session, dataset_id: str
) -> DatasetRefreshRun:
    """Dispatch a refresh through the API, run its worker task, and return its run."""
    task = MagicMock()
    task.defer_async = AsyncMock(return_value=None)
    port = MagicMock()
    port.refresh_postgis_task.return_value = task
    with patch.object(router_refresh, "get_catalog_port", return_value=port):
        response = await client.post(f"/datasets/{dataset_id}/refresh", headers=headers)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    job = await session.get(IngestJob, uuid.UUID(job_id))
    attempt_id = str(job.attempt_id)
    await session.rollback()
    try:
        await refresh_postgis.func(
            job_id=job_id, dataset_id=dataset_id, attempt_id=attempt_id
        )
    except PostgisRefreshError:
        pass
    return (
        await session.execute(
            select(DatasetRefreshRun)
            .where(DatasetRefreshRun.ingest_job_id == uuid.UUID(job_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _replace_with_matview(session, relation: str, query: str) -> None:
    await _drop(session, relation)
    await session.execute(text(f"CREATE MATERIALIZED VIEW data.{relation} AS {query}"))
    await session.execute(text(f"GRANT SELECT ON data.{relation} TO geolens_reader"))
    await session.commit()


async def test_a_materialized_view_refresh_that_finds_a_repeat_completes_flagged(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A refresh of a materialized view whose gid repeats succeeds and flags it; a later unique one clears the flag."""
    relation = _name("refreshed_mv")
    await test_db_session.execute(
        text(f"CREATE TABLE data.{relation} (gid integer PRIMARY KEY, name text)")
    )
    await test_db_session.execute(
        text(f"INSERT INTO data.{relation} VALUES (1, 'Alpha')")
    )
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, relation)
        assert response.status_code == 201, response.text
        dataset_id = response.json()["dataset_id"]
        await _replace_with_matview(test_db_session, relation, _REPEATED)

        run = await _refresh(client, admin_auth_header, test_db_session, dataset_id)

        assert (run.status, run.error_code) == ("succeeded", None)
        assert await _issue(test_db_session, dataset_id) == FEATURE_IDS_REPEAT
        detail = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
        assert detail.json()["feature_count"] == 3

        await _replace_with_matview(test_db_session, relation, _UNIQUE)
        run = await _refresh(client, admin_auth_header, test_db_session, dataset_id)

        assert (run.status, run.error_code) == ("succeeded", None)
        assert await _issue(test_db_session, dataset_id) is None
    finally:
        await _drop(test_db_session, relation)


async def test_the_one_off_check_flags_and_clears_registered_views(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """The one-off check sets the flag on a view whose gid now repeats, and clears a stale one."""
    repeating, fixed, slow = (
        _name("later_repeat"),
        _name("later_fixed"),
        _name("later_slow"),
    )
    for view in (repeating, fixed, slow):
        await test_db_session.execute(text(f"CREATE VIEW data.{view} AS {_UNIQUE}"))
    await test_db_session.commit()
    try:
        ids = {}
        for view in (repeating, fixed, slow):
            response = await _register(client, admin_auth_header, view)
            assert response.status_code == 201, response.text
            ids[view] = response.json()["dataset_id"]
        await test_db_session.execute(
            text(f"CREATE OR REPLACE VIEW data.{repeating} AS {_REPEATED}")
        )
        await test_db_session.execute(
            text(f"CREATE OR REPLACE VIEW data.{slow} AS {_SLOW}")
        )
        await test_db_session.execute(
            text(
                "UPDATE catalog.datasets SET feature_id_issue = :issue WHERE id = :id"
            ),
            {"issue": FEATURE_IDS_REPEAT, "id": uuid.UUID(ids[fixed])},
        )
        await test_db_session.commit()

        report = await check_registered_views(test_db_session, schema="data")

        assert ids[repeating] in report.repeat
        assert ids[fixed] in report.unique
        assert await _issue(test_db_session, ids[repeating]) == FEATURE_IDS_REPEAT
        assert await _issue(test_db_session, ids[fixed]) is None

        with patch.object(gid_uniqueness, "CHECK_TIMEOUT_MS", 1):
            report = await check_registered_views(test_db_session, schema="data")

        assert ids[slow] in report.unverified
        assert await _issue(test_db_session, ids[slow]) == FEATURE_IDS_UNVERIFIED
    finally:
        await _drop(test_db_session, repeating, fixed, slow)


async def test_the_check_leaves_the_callers_time_limit_alone(test_db_session) -> None:
    """After a check that finishes, the caller's transaction keeps its own statement time limit."""
    view = _name("limit_view")
    await test_db_session.execute(text(f"CREATE VIEW data.{view} AS {_UNIQUE}"))
    await test_db_session.commit()
    try:
        await test_db_session.execute(text("SET LOCAL statement_timeout = '1h'"))

        issue = await gid_uniqueness.feature_id_issue(
            test_db_session, view, schema="data"
        )

        assert issue is None
        assert await test_db_session.scalar(text("SHOW statement_timeout")) == "1h"
    finally:
        await _drop(test_db_session, view)


_ATTRIBUTED_UNIQUE = "SELECT * FROM (VALUES (1, 'Alpha'), (2, 'Beta')) AS t(gid, name)"
_ATTRIBUTED_REPEATED = (
    "SELECT * FROM (VALUES (1, 'Alpha'), (1, 'Beta'), (2, 'Gamma')) AS t(gid, name)"
)


async def test_a_plain_view_with_an_attribute_registers_with_its_samples(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A plain view with a text column registers, and its column's values are sampled."""
    view = _name("attr_view")
    await test_db_session.execute(
        text(f"CREATE VIEW data.{view} AS {_ATTRIBUTED_UNIQUE}")
    )
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)

        assert response.status_code == 201, response.text
        samples = await test_db_session.scalar(
            select(Dataset.sample_values).where(
                Dataset.id == uuid.UUID(response.json()["dataset_id"])
            )
        )
        assert sorted(samples["name"]) == ["Alpha", "Beta"]
    finally:
        await _drop(test_db_session, view)


async def test_a_plain_view_with_an_attribute_and_a_repeated_gid_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A plain view with a text column and a repeated gid is refused with the 400."""
    view = _name("attr_repeat")
    await test_db_session.execute(
        text(f"CREATE VIEW data.{view} AS {_ATTRIBUTED_REPEATED}")
    )
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == (
            f"'{view}' cannot be registered. {REPEATED_GID_REASON}"
        )
    finally:
        await _drop(test_db_session, view)


async def test_a_registered_plain_view_that_starts_repeating_is_flagged_on_refresh(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A refresh of a plain view with a text column whose gid now repeats succeeds and flags it."""
    view = _name("attr_refresh")
    await test_db_session.execute(
        text(f"CREATE VIEW data.{view} AS {_ATTRIBUTED_UNIQUE}")
    )
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)
        assert response.status_code == 201, response.text
        dataset_id = response.json()["dataset_id"]
        await test_db_session.execute(
            text(f"CREATE OR REPLACE VIEW data.{view} AS {_ATTRIBUTED_REPEATED}")
        )
        await test_db_session.commit()

        run = await _refresh(client, admin_auth_header, test_db_session, dataset_id)

        assert (run.status, run.error_code) == ("succeeded", None)
        assert await _issue(test_db_session, dataset_id) == FEATURE_IDS_REPEAT
    finally:
        await _drop(test_db_session, view)


@pytest.mark.parametrize(
    ("rows", "status"),
    [("(1), (NULL)", 400), ("(NULL), (NULL), (1)", 400), ("(1), (2)", 201)],
    ids=["one_null", "two_nulls", "none"],
)
async def test_a_view_with_a_row_without_a_gid_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session, rows, status
) -> None:
    """A view with any row whose gid is NULL is refused; one with none registers."""
    view = _name("null_gid")
    await test_db_session.execute(
        text(f"CREATE VIEW data.{view} AS SELECT * FROM (VALUES {rows}) AS t(gid)")
    )
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)

        assert response.status_code == status, response.text
        if status == 400:
            assert response.json()["detail"] == (
                f"'{view}' cannot be registered. {REPEATED_GID_REASON}"
            )
    finally:
        await _drop(test_db_session, view)


async def test_a_foreign_table_whose_gid_repeats_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A foreign table with a repeated gid is refused like a view."""
    table = _name("foreign_repeat")
    try:
        async with test_db_session.begin_nested():
            await test_db_session.execute(
                text("CREATE EXTENSION IF NOT EXISTS file_fdw")
            )
    except Exception as exc:  # broad: the extension or the privilege may be missing
        pytest.skip(f"file_fdw is not available: {type(exc).__name__}")
    await test_db_session.execute(
        text(f"CREATE SERVER {table}_srv FOREIGN DATA WRAPPER file_fdw")
    )
    await test_db_session.execute(
        text(
            f"CREATE FOREIGN TABLE data.{table} (gid integer) SERVER {table}_srv "
            "OPTIONS (program 'printf \"1\\n1\\n2\\n\"', format 'csv')"
        )
    )
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, table)

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == (
            f"'{table}' cannot be registered. {REPEATED_GID_REASON}"
        )
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(
            text(f"DROP SERVER IF EXISTS {table}_srv CASCADE")
        )
        await test_db_session.commit()


async def test_the_check_keeps_a_shorter_session_limit(test_db_session) -> None:
    """A session limit shorter than the check's own still applies to the check."""
    view = _name("short_limit")
    await test_db_session.execute(
        text(
            f"CREATE VIEW data.{view} AS "
            "SELECT g AS gid FROM generate_series(1, 3000000) AS g"
        )
    )
    await test_db_session.commit()
    try:
        await test_db_session.execute(text("SET LOCAL statement_timeout = '100ms'"))
        with patch.object(gid_uniqueness, "CHECK_TIMEOUT_MS", 600_000):
            issue = await gid_uniqueness.feature_id_issue(
                test_db_session, view, schema="data"
            )

        assert issue == FEATURE_IDS_UNVERIFIED
    finally:
        await _drop(test_db_session, view)


async def test_a_refresh_whose_check_fails_completes_flagged_unverified(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A database error from the check on refresh flags the dataset unverified and the refresh succeeds."""
    view = _name("check_error")
    await test_db_session.execute(text(f"CREATE VIEW data.{view} AS {_UNIQUE}"))
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)
        assert response.status_code == 201, response.text
        dataset_id = response.json()["dataset_id"]

        with patch.object(
            gid_uniqueness,
            "_qtable",
            lambda *args, **kwargs: '"data"."no_such_relation_for_this_check"',
        ):
            run = await _refresh(client, admin_auth_header, test_db_session, dataset_id)

        assert (run.status, run.error_code) == ("succeeded", None)
        assert await _issue(test_db_session, dataset_id) == FEATURE_IDS_UNVERIFIED
    finally:
        await _drop(test_db_session, view)


async def _registered_flagged_view(client, headers, session, prefix: str):
    """A registered unique view whose dataset carries a repeat flag."""
    view = _name(prefix)
    await session.execute(text(f"CREATE VIEW data.{view} AS {_UNIQUE}"))
    await session.commit()
    response = await _register(client, headers, view)
    assert response.status_code == 201, response.text
    dataset_id = response.json()["dataset_id"]
    await session.execute(
        text("UPDATE catalog.datasets SET feature_id_issue = :issue WHERE id = :id"),
        {"issue": FEATURE_IDS_REPEAT, "id": uuid.UUID(dataset_id)},
    )
    await session.commit()
    return view, dataset_id


async def test_the_one_off_check_keeps_the_flag_of_a_view_that_is_gone(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A view dropped after its kind is read is reported as unreadable and keeps its flag."""
    import app.core.db as db_module

    view, dataset_id = await _registered_flagged_view(
        client, admin_auth_header, test_db_session, "gone_view"
    )
    relkind = gid_uniqueness._relkind

    async def _dropped_after_lookup(session, table_name, *, schema):
        kind = await relkind(session, table_name, schema=schema)
        if table_name == view:
            async with db_module.async_session() as other:
                await other.execute(text(f"DROP VIEW IF EXISTS data.{view}"))
                await other.commit()
        return kind

    try:
        with patch.object(gid_uniqueness, "_relkind", _dropped_after_lookup):
            report = await check_registered_views(test_db_session, schema="data")

        assert dataset_id in report.failed
        assert dataset_id not in report.unique
        assert await _issue(test_db_session, dataset_id) == FEATURE_IDS_REPEAT
    finally:
        await _drop(test_db_session, view)


async def test_the_one_off_check_goes_on_past_a_locked_dataset_row(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A dataset row another transaction holds is reported as failed and keeps its flag."""
    import anyio

    import app.core.db as db_module

    view, dataset_id = await _registered_flagged_view(
        client, admin_auth_header, test_db_session, "locked_row"
    )
    try:
        async with db_module.async_session() as holder:
            await holder.execute(
                text("SELECT 1 FROM catalog.datasets WHERE id = :id FOR UPDATE"),
                {"id": uuid.UUID(dataset_id)},
            )
            with (
                patch.object(gid_uniqueness, "UPDATE_LOCK_TIMEOUT", "200ms"),
                anyio.fail_after(60),
            ):
                report = await check_registered_views(test_db_session, schema="data")
            await holder.rollback()

        assert dataset_id in report.failed
        assert await _issue(test_db_session, dataset_id) == FEATURE_IDS_REPEAT
    finally:
        await _drop(test_db_session, view)


async def test_the_one_off_command_exits_1_when_a_view_could_not_be_read(
    capsys,
) -> None:
    """A dataset the command could not check makes it exit with status 1."""
    import anyio

    for report, code in (
        (gid_uniqueness.ViewCheckReport(failed=["a"]), 1),
        (gid_uniqueness.ViewCheckReport(changed=["c"]), 1),
        (gid_uniqueness.ViewCheckReport(unique=["b"]), 0),
    ):
        with patch.object(
            gid_uniqueness, "check_registered_views", AsyncMock(return_value=report)
        ):
            # The command runs its own event loop.
            assert await anyio.to_thread.run_sync(gid_uniqueness.main, []) == code
    assert "could not be read: dataset a" in capsys.readouterr().out


async def test_a_refresh_whose_kind_lookup_fails_keeps_the_flag(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A database error on the check's kind lookup lets the refresh commit and leaves the flag as it was."""
    view, dataset_id = await _registered_flagged_view(
        client, admin_auth_header, test_db_session, "kind_error"
    )
    try:

        async def _failing_lookup(session, table_name, *, schema):
            await session.execute(text("SELECT 1 / 0"))

        with patch.object(gid_uniqueness, "_relkind", _failing_lookup):
            run = await _refresh(client, admin_auth_header, test_db_session, dataset_id)

        assert (run.status, run.error_code) == ("succeeded", None)
        assert await _issue(test_db_session, dataset_id) == FEATURE_IDS_REPEAT
    finally:
        await _drop(test_db_session, view)


async def test_the_one_off_check_keeps_a_verdict_published_during_its_scan(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A refresh committed between the command's scan and its write keeps its own verdict."""
    import app.core.db as db_module

    view = _name("republished")
    await test_db_session.execute(text(f"CREATE VIEW data.{view} AS {_UNIQUE}"))
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, view)
        assert response.status_code == 201, response.text
        dataset_id = response.json()["dataset_id"]
        scan = gid_uniqueness._scan
        refreshed = False

        async def _refreshed_after_scan(session, table_name, **kwargs):
            nonlocal refreshed
            result = await scan(session, table_name, **kwargs)
            if table_name == view and not refreshed:
                refreshed = True
                async with db_module.async_session() as other:
                    await other.execute(
                        text(f"CREATE OR REPLACE VIEW data.{view} AS {_REPEATED}")
                    )
                    await other.commit()
                    run = await _refresh(client, admin_auth_header, other, dataset_id)
                    assert run.status == "succeeded"
            return result

        with patch.object(gid_uniqueness, "_scan", _refreshed_after_scan):
            report = await check_registered_views(test_db_session, schema="data")

        assert dataset_id in report.changed
        assert dataset_id not in report.unique
        assert await _issue(test_db_session, dataset_id) == FEATURE_IDS_REPEAT
    finally:
        await _drop(test_db_session, view)


async def test_the_one_off_command_refuses_multi_tenant_mode(capsys) -> None:
    """In multi-tenant mode the command exits before touching the database."""
    import app.core.tenancy

    with patch.object(app.core.tenancy, "is_multi_tenant", return_value=True):
        code = gid_uniqueness.main([])

    assert code == 2
    assert "tenant id" in capsys.readouterr().err


# Views, materialized views and foreign tables: nothing written at refresh, and
# registration refusals on both routes.

_POINTS = (
    "SELECT * FROM (VALUES "
    "(1, 'c', ST_SetSRID(ST_MakePoint(2.35, 48.86), 4326)::geometry(Point, 4326)), "
    "(2, 'd', ST_SetSRID(ST_MakePoint(2.36, 48.87), 4326)::geometry(Point, 4326))"
    ") AS t(gid, name, geom)"
)


async def _base_with_view(session, view: str, select_geom_4326: str) -> str:
    """A table of one point whose geom_4326 matches its geom, and a view over it."""
    base = f"{view}_base"
    await session.execute(
        text(
            f"CREATE TABLE data.{base} (gid integer PRIMARY KEY, name text, "
            "geom geometry(Point, 4326), geom_4326 geometry(Geometry, 4326))"
        )
    )
    await session.execute(
        text(
            f"INSERT INTO data.{base} VALUES (1, 'a', "
            "ST_SetSRID(ST_MakePoint(-73.98, 40.75), 4326), "
            "ST_SetSRID(ST_MakePoint(-73.98, 40.75), 4326))"
        )
    )
    await session.execute(
        text(
            f"CREATE VIEW data.{view} AS SELECT gid, name, geom, "
            f"{select_geom_4326} AS geom_4326 FROM data.{base}"
        )
    )
    await session.commit()
    return base


async def test_a_refresh_of_a_pass_through_view_leaves_its_base_table_alone(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A refresh of a view whose base geom_4326 differs from its geom restores the reader's SELECT and leaves the base row as it was."""
    view = _name("pass_view")
    base = await _base_with_view(test_db_session, view, "geom_4326")
    try:
        response = await _register(client, admin_auth_header, view)
        assert response.status_code == 201, response.text
        await test_db_session.execute(
            text(
                f"UPDATE data.{base} SET geom = ST_SetSRID(ST_MakePoint(2.35, 48.86), 4326)"
            )
        )
        await test_db_session.execute(
            text(f"REVOKE SELECT ON data.{view} FROM geolens_reader")
        )
        await test_db_session.commit()

        run = await _refresh(
            client, admin_auth_header, test_db_session, response.json()["dataset_id"]
        )

        assert (run.status, run.error_code) == ("succeeded", None)
        assert await test_db_session.scalar(
            text(f"SELECT ST_X(geom_4326) FROM data.{base}")
        ) == pytest.approx(-73.98)
        assert await test_db_session.scalar(
            text("SELECT has_table_privilege('geolens_reader', :v, 'SELECT')"),
            {"v": f"data.{view}"},
        )
    finally:
        await _drop(test_db_session, view, f"{view}_base")


async def test_a_refresh_of_a_view_with_a_computed_geom_4326_grants_the_reader(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A refresh of a view that computes geom_4326 completes and restores the reader's SELECT."""
    view = _name("computed_view")
    await _base_with_view(
        test_db_session, view, "ST_Force2D(ST_Transform(ST_CurveToLine(geom), 4326))"
    )
    try:
        response = await _register(client, admin_auth_header, view)
        assert response.status_code == 201, response.text
        await test_db_session.execute(
            text(f"REVOKE SELECT ON data.{view} FROM geolens_reader")
        )
        await test_db_session.commit()

        run = await _refresh(
            client, admin_auth_header, test_db_session, response.json()["dataset_id"]
        )

        assert (run.status, run.error_code) == ("succeeded", None)
        assert await test_db_session.scalar(
            text("SELECT has_table_privilege('geolens_reader', :v, 'SELECT')"),
            {"v": f"data.{view}"},
        )
    finally:
        await _drop(test_db_session, view, f"{view}_base")


async def test_a_refresh_of_a_view_that_lost_its_gid_is_refused_without_a_grant(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A refresh of a view recreated without a gid is refused, and the reader is not granted SELECT on it."""
    view = _name("gidless_view")
    base = await _base_with_view(test_db_session, view, "geom_4326")
    try:
        response = await _register(client, admin_auth_header, view)
        assert response.status_code == 201, response.text
        await test_db_session.execute(text(f"DROP VIEW data.{view}"))
        await test_db_session.execute(
            text(
                f"CREATE VIEW data.{view} AS SELECT name, geom, geom_4326 FROM data.{base}"
            )
        )
        await test_db_session.execute(
            text(f"REVOKE SELECT ON data.{view} FROM geolens_reader")
        )
        await test_db_session.commit()

        run = await _refresh(
            client, admin_auth_header, test_db_session, response.json()["dataset_id"]
        )

        assert (run.status, run.error_code) == ("failed", UNUSABLE_GID_CODE)
        assert not await test_db_session.scalar(
            text("SELECT has_table_privilege('geolens_reader', :v, 'SELECT')"),
            {"v": f"data.{view}"},
        )
    finally:
        await _drop(test_db_session, view, f"{view}_base")


async def test_a_refresh_of_a_materialized_view_reports_its_geometry_extent_and_samples(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    """A refresh of a registered materialized view records its rows' geometry type, extent and sample values."""
    relation = _name("geo_mv")
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{relation} (gid integer PRIMARY KEY, name text, "
            "geom geometry(Point, 4326), geom_4326 geometry(Geometry, 4326))"
        )
    )
    await test_db_session.commit()
    try:
        response = await _register(client, admin_auth_header, relation)
        assert response.status_code == 201, response.text
        dataset_id = uuid.UUID(response.json()["dataset_id"])
        await _replace_with_matview(
            test_db_session,
            relation,
            f"SELECT gid, name, geom, geom AS geom_4326 FROM ({_POINTS}) AS p",
        )

        run = await _refresh(
            client, admin_auth_header, test_db_session, str(dataset_id)
        )

        assert (run.status, run.error_code) == ("succeeded", None)
        dataset = (
            await test_db_session.execute(
                select(Dataset)
                .where(Dataset.id == dataset_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert dataset.feature_count == 2
        assert dataset.geometry_type == "POINT"
        assert sorted(dataset.sample_values["name"]) == ["c", "d"]
        xmin = await test_db_session.scalar(
            select(func.ST_XMin(Record.spatial_extent)).where(
                Record.id == dataset.record_id
            )
        )
        assert xmin == pytest.approx(2.35)
    finally:
        await _drop(test_db_session, relation)


_REFUSALS = {
    "no_geom_4326": (
        "CREATE VIEW data.{r} AS SELECT gid, geom FROM ({points}) AS p",
        "GeoLens draws maps from a geom_4326 column",
    ),
    "no_gid": (
        "CREATE MATERIALIZED VIEW data.{r} AS SELECT geom, geom AS geom_4326 "
        "FROM ({points}) AS p",
        "GeoLens identifies features by a column named gid",
    ),
    "curved": (
        "CREATE VIEW data.{r} AS SELECT 1 AS gid, "
        "ST_GeomFromText('CIRCULARSTRING(0 0, 1 1, 2 0)', 4326)"
        "::geometry(Geometry, 4326) AS geom, "
        "ST_GeomFromText('CIRCULARSTRING(0 0, 1 1, 2 0)', 4326) AS geom_4326",
        "Have the view apply ST_CurveToLine to it",
    ),
    "unpopulated": (
        "CREATE MATERIALIZED VIEW data.{r} AS SELECT gid, geom, geom AS geom_4326 "
        "FROM ({points}) AS p WITH NO DATA",
        "Run REFRESH MATERIALIZED VIEW on it",
    ),
}


@pytest.mark.parametrize("case", list(_REFUSALS))
async def test_a_view_registration_refusal_answers_both_routes(
    client: AsyncClient, admin_auth_header: dict, test_db_session, case: str
) -> None:
    """Each view refusal answers 400 on the single route and an error entry on the bulk route, and creates no dataset."""
    relation = _name(f"refused_{case}")
    ddl, phrase = _REFUSALS[case]
    await test_db_session.execute(text(ddl.format(r=relation, points=_POINTS)))
    await test_db_session.commit()
    try:
        single = await _register(client, admin_auth_header, relation)
        bulk = await client.post(
            "/ingest/register/bulk/",
            json={"tables": [{"table_name": relation, "title": relation}]},
            headers=admin_auth_header,
        )

        assert single.status_code == 400, single.text
        detail = single.json()["detail"]
        assert detail.startswith(f"'{relation}' cannot be registered. ")
        assert phrase in detail
        [item] = bulk.json()["results"]
        assert (item["status"], item["error"]) == ("error", detail)
        assert (
            await test_db_session.scalar(
                select(Dataset.id).where(Dataset.table_name == relation)
            )
            is None
        )
    finally:
        await _drop(test_db_session, relation)
